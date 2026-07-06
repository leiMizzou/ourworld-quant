"""服务端安全加固回归测试(不起 HTTP 服务,直接测处理器方法与模块函数)。

覆盖:
1. client_ip / request_scheme 默认不信任转发头(CF-Connecting-IP / X-Forwarded-For /
   X-Forwarded-Proto / CF-Visitor 客户端可伪造),仅 OWQ_TRUST_PROXY_HEADERS=1 时读取;
2. legacy v1({id}:{sig})会话 Cookie 无过期时间,即使签名合法也必须被拒绝;
3. RATE_LIMIT_BUCKETS 周期性清理:过期 key 会被回收,不会无限增长。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import unittest
from unittest.mock import patch

from src.app import server as app_server
from src.app.server import SECRET, AppHandler, sign_user, verify_cookie, verify_session_cookie


class _FakeRequest:
    """最小请求替身:只提供 client_ip / request_scheme 需要的属性。"""

    def __init__(self, headers=None, client_address=("10.0.0.9", 12345), public=False):
        self.headers = headers or {}
        self.client_address = client_address
        self._public = public

    def is_public_request(self):
        return self._public


class ClientIpTrustTest(unittest.TestCase):
    def test_forwarded_headers_ignored_by_default(self):
        # 未开启 OWQ_TRUST_PROXY_HEADERS:伪造转发头不能改变 client_ip。
        req = _FakeRequest(headers={
            "CF-Connecting-IP": "1.2.3.4",
            "X-Forwarded-For": "5.6.7.8, 9.9.9.9",
        })
        with patch.dict(os.environ, {"OWQ_TRUST_PROXY_HEADERS": ""}, clear=False):
            self.assertEqual(AppHandler.client_ip(req), "10.0.0.9")

    def test_forwarded_headers_used_when_trust_enabled(self):
        req = _FakeRequest(headers={"CF-Connecting-IP": "1.2.3.4"})
        with patch.dict(os.environ, {"OWQ_TRUST_PROXY_HEADERS": "1"}, clear=False):
            self.assertEqual(AppHandler.client_ip(req), "1.2.3.4")
        req = _FakeRequest(headers={"X-Forwarded-For": "5.6.7.8, 9.9.9.9"})
        with patch.dict(os.environ, {"OWQ_TRUST_PROXY_HEADERS": "1"}, clear=False):
            self.assertEqual(AppHandler.client_ip(req), "5.6.7.8")

    def test_socket_address_used_without_headers(self):
        with patch.dict(os.environ, {"OWQ_TRUST_PROXY_HEADERS": "1"}, clear=False):
            self.assertEqual(AppHandler.client_ip(_FakeRequest()), "10.0.0.9")


class RequestSchemeTrustTest(unittest.TestCase):
    def test_forwarded_proto_ignored_by_default(self):
        req = _FakeRequest(headers={"X-Forwarded-Proto": "https"})
        with patch.dict(
            os.environ,
            {"OWQ_TRUST_PROXY_HEADERS": "", "OWQ_PUBLIC_BASE_URL": ""},
            clear=False,
        ):
            self.assertEqual(AppHandler.request_scheme(req), "http")

    def test_cf_visitor_ignored_by_default(self):
        req = _FakeRequest(headers={"CF-Visitor": '{"scheme":"https"}'})
        with patch.dict(
            os.environ,
            {"OWQ_TRUST_PROXY_HEADERS": "", "OWQ_PUBLIC_BASE_URL": ""},
            clear=False,
        ):
            self.assertEqual(AppHandler.request_scheme(req), "http")

    def test_forwarded_proto_used_when_trust_enabled(self):
        req = _FakeRequest(headers={"X-Forwarded-Proto": "https"})
        with patch.dict(
            os.environ,
            {"OWQ_TRUST_PROXY_HEADERS": "1", "OWQ_PUBLIC_BASE_URL": ""},
            clear=False,
        ):
            self.assertEqual(AppHandler.request_scheme(req), "https")


class LegacySessionCookieTest(unittest.TestCase):
    def test_v1_two_part_cookie_rejected_even_with_valid_signature(self):
        # 构造签名合法的 legacy v1 cookie({id}:{sig}):无过期时间,必须被拒。
        sig = hmac.new(SECRET.encode(), b"42", hashlib.sha256).hexdigest()
        legacy = f"42:{sig}"
        self.assertIsNone(verify_session_cookie(legacy))
        self.assertIsNone(verify_cookie(legacy))

    def test_v3_cookie_still_accepted(self):
        session = verify_session_cookie(sign_user(7, ttl_seconds=60, session_version=3))
        self.assertIsNotNone(session)
        self.assertEqual(session["user_id"], 7)
        self.assertEqual(session["session_version"], 3)


class RateLimitBucketCleanupTest(unittest.TestCase):
    def setUp(self):
        app_server.RATE_LIMIT_BUCKETS.clear()
        app_server.RATE_LIMIT_EXPIRES.clear()
        app_server._RATE_LIMIT_LAST_CLEANUP = 0.0

    tearDown = setUp

    def test_expired_keys_are_swept(self):
        handler = _FakeRequest()
        with patch.object(app_server, "RATE_LIMIT_CLEANUP_INTERVAL_SECONDS", 0.0):
            # 窗口 0 秒:命中即过期。
            AppHandler.rate_limit_subject(handler, "scope-a", "burner-ip", 5, 0)
            self.assertIn(("scope-a", "burner-ip"), app_server.RATE_LIMIT_BUCKETS)
            # 下一次调用(另一个 key)触发全局清扫,过期 key 被回收。
            AppHandler.rate_limit_subject(handler, "scope-b", "other-ip", 5, 600)
        self.assertNotIn(("scope-a", "burner-ip"), app_server.RATE_LIMIT_BUCKETS)
        self.assertNotIn(("scope-a", "burner-ip"), app_server.RATE_LIMIT_EXPIRES)
        self.assertIn(("scope-b", "other-ip"), app_server.RATE_LIMIT_BUCKETS)

    def test_cleanup_is_throttled(self):
        handler = _FakeRequest()
        with patch.object(app_server, "RATE_LIMIT_CLEANUP_INTERVAL_SECONDS", 3600.0):
            AppHandler.rate_limit_subject(handler, "scope-a", "burner-ip", 5, 0)
            AppHandler.rate_limit_subject(handler, "scope-b", "other-ip", 5, 600)
            # 节流窗口内不再全扫:过期 key 暂时保留(可接受,下个周期回收)。
            self.assertIn(("scope-a", "burner-ip"), app_server.RATE_LIMIT_BUCKETS)

    def test_clear_subject_also_drops_expiry_entry(self):
        handler = _FakeRequest()
        AppHandler.rate_limit_subject(handler, "scope-a", "ip", 5, 600)
        AppHandler.clear_rate_limit_subject(handler, "scope-a", "ip")
        self.assertNotIn(("scope-a", "ip"), app_server.RATE_LIMIT_BUCKETS)
        self.assertNotIn(("scope-a", "ip"), app_server.RATE_LIMIT_EXPIRES)


if __name__ == "__main__":
    unittest.main()

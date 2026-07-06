"""生产环境签名密钥启动闸门。

回归点:此前即使 OWQ_SECRET 缺失/为内置默认值,server.main() 在生产模式下也会照常
绑定端口并用一个公开已知的密钥签发 session / CSRF Cookie。/readyz 只是"事后"告警,
服务仍在用可被伪造的密钥对外服务。现在 main() 在真正 serve 之前直接拒绝启动。

doctor.secret_is_safe 同时被 /readyz 的 app_secret 体检和这里的启动闸门使用,确保两处
判定一致。--doctor / --backup 等子命令在闸门之前就已返回,坏密钥下仍可诊断与备份。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.app import doctor, server
from src.app.server import main


class _ReachedServe(Exception):
    """哨兵:表示 main() 通过了启动闸门,走到了真正的端口绑定。"""


PROD_ENV = {
    "OWQ_ENV": "production",
    "OWQ_PUBLIC_BASE_URL": "https://quant.example",
    "OWQ_SECRET_FILE": "",  # 不要让 refresh_runtime_secret 从真实文件补齐密钥
    "OWQ_HOST": "",  # 不要让环境里的 OWQ_HOST 改写绑定地址
}

# 纯本地开发:所有生产/公网信号都关闭,默认绑定 loopback。
DEV_ENV = {
    "OWQ_ENV": "",
    "OWQ_PUBLIC_BASE_URL": "",
    "OWQ_ENV_PRODUCTION": "",
    "OWQ_SECRET_FILE": "",
    "OWQ_HOST": "",
}


class SecretIsSafeTest(unittest.TestCase):
    def test_predicate_rejects_missing_default_and_short_secrets(self):
        self.assertFalse(doctor.secret_is_safe(None))
        self.assertFalse(doctor.secret_is_safe(""))
        self.assertFalse(doctor.secret_is_safe("   "))
        self.assertFalse(doctor.secret_is_safe(doctor.DEFAULT_SECRET))
        self.assertFalse(doctor.secret_is_safe("x" * (doctor.MIN_SECRET_LENGTH - 1)))

    def test_predicate_accepts_strong_secret(self):
        self.assertTrue(doctor.secret_is_safe("x" * doctor.MIN_SECRET_LENGTH))
        self.assertTrue(doctor.secret_is_safe("  " + "y" * doctor.MIN_SECRET_LENGTH + "  "))


class ProductionSecretGuardTest(unittest.TestCase):
    def setUp(self):
        # main() 会调用 refresh_runtime_secret(),它会改写 server.SECRET 全局与
        # os.environ["OWQ_SECRET"];测试结束后必须还原,避免污染其它用例的 Cookie 签名。
        original_secret = server.SECRET
        self.addCleanup(lambda: setattr(server, "SECRET", original_secret))

    def _run_main(self, env: dict[str, str], extra_args: list[str] | None = None):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "app.sqlite")
            argv = ["--db", db_path, *(extra_args or [])]
            with patch.dict("os.environ", env, clear=False):
                return main(argv)

    def test_refuses_to_serve_production_with_empty_secret(self):
        self.assertEqual(self._run_main({**PROD_ENV, "OWQ_SECRET": ""}), 2)

    def test_refuses_to_serve_production_with_default_secret(self):
        self.assertEqual(self._run_main({**PROD_ENV, "OWQ_SECRET": doctor.DEFAULT_SECRET}), 2)

    def test_refuses_to_serve_production_with_short_secret(self):
        self.assertEqual(self._run_main({**PROD_ENV, "OWQ_SECRET": "short-secret"}), 2)

    def test_owq_env_production_flag_also_guards(self):
        # doctor.production_mode() 不看 OWQ_ENV_PRODUCTION,但 server 的公网判定看;闸门取二者并集。
        env = {
            "OWQ_ENV": "",
            "OWQ_PUBLIC_BASE_URL": "",
            "OWQ_ENV_PRODUCTION": "1",
            "OWQ_SECRET_FILE": "",
            "OWQ_SECRET": "",
        }
        self.assertEqual(self._run_main(env), 2)

    def test_production_with_strong_secret_passes_guard(self):
        # 强密钥应通过闸门,继续到端口绑定(用哨兵替换 server 避免真的对外 serve)。
        with patch.object(server, "ThreadingHTTPServer", side_effect=_ReachedServe):
            with self.assertRaises(_ReachedServe):
                self._run_main({**PROD_ENV, "OWQ_SECRET": "x" * 40})

    def test_dev_default_secret_is_allowed(self):
        # 非生产(无 OWQ_ENV / 无 https):默认密钥不触发闸门,本地开发照常启动。
        env = {**DEV_ENV, "OWQ_SECRET": doctor.DEFAULT_SECRET}
        with patch.object(server, "ThreadingHTTPServer", side_effect=_ReachedServe):
            with self.assertRaises(_ReachedServe):
                self._run_main(env)

    def test_refuses_non_loopback_bind_with_default_secret(self):
        # 回归:即便没有任何生产环境标记,--host 0.0.0.0 也让远程可达 => 视为公网,
        # 默认密钥必须被拒(此前闸门只看 env 标记,漏掉了非 loopback 绑定这一分支)。
        env = {**DEV_ENV, "OWQ_SECRET": doctor.DEFAULT_SECRET}
        self.assertEqual(self._run_main(env, ["--host", "0.0.0.0"]), 2)

    def test_refuses_owq_host_non_loopback_override_with_default_secret(self):
        # OWQ_HOST 会在闸门之前改写绑定地址,同样必须被覆盖。
        env = {**DEV_ENV, "OWQ_HOST": "0.0.0.0", "OWQ_SECRET": doctor.DEFAULT_SECRET}
        self.assertEqual(self._run_main(env), 2)

    def test_non_loopback_bind_with_strong_secret_is_allowed(self):
        env = {**DEV_ENV, "OWQ_SECRET": "z" * 40}
        with patch.object(server, "ThreadingHTTPServer", side_effect=_ReachedServe):
            with self.assertRaises(_ReachedServe):
                self._run_main(env, ["--host", "0.0.0.0"])

    def test_explicit_loopback_bind_default_secret_is_allowed(self):
        env = {**DEV_ENV, "OWQ_SECRET": doctor.DEFAULT_SECRET}
        with patch.object(server, "ThreadingHTTPServer", side_effect=_ReachedServe):
            with self.assertRaises(_ReachedServe):
                self._run_main(env, ["--host", "127.0.0.1"])


if __name__ == "__main__":
    unittest.main()

"""AI orchestration tests against a mocked provider (no network, no real key)."""
from __future__ import annotations

import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from src.app import db, services
from src.app.ai import guardrail, service

SECRET = "unit-test-server-secret"
LEAK = ["unit-test-server-secret", "sk-realserversecret"]


class AiServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self.tmp.name) / "app.sqlite"
        self.con = db.bootstrap(self.db_file)
        token = services.create_wechat_session(self.con)
        self.uid = services.confirm_wechat_session(self.con, token, "AI用户")

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def _save_key(self, key="sk-userkey1234567890"):
        service.save_key(self.con, self.uid, SECRET, key, "https://api.deepseek.com", "deepseek-chat")

    def test_key_roundtrip_and_masking(self):
        self._save_key("sk-abcdef1234567890")
        row = service.get_key_row(self.con, self.uid)
        self.assertEqual(row["masked_hint"], "sk-…7890")
        self.assertNotIn(b"sk-abcdef", bytes(row["ciphertext"]))  # never plaintext at rest
        plaintext, base, model, cap = service.resolve_key(self.con, self.uid, SECRET)
        self.assertEqual(plaintext, "sk-abcdef1234567890")

    def test_no_key_returns_friendly_prompt(self):
        out = service.ai_complete(self.con, self.uid, kind="review", user_message="hi",
                                  secret=SECRET, leak_check_secrets=LEAK)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "no_key")

    def test_kill_switch(self):
        self._save_key()
        with patch.dict("os.environ", {"OWQ_AI_DISABLED": "1"}, clear=False):
            out = service.ai_complete(self.con, self.uid, kind="review", user_message="hi",
                                      secret=SECRET, leak_check_secrets=LEAK)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "ai_disabled")

    def test_success_appends_disclaimer_and_records(self):
        self._save_key()
        fake = {"text": "反转因子要注意流动性风险。", "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18}, "model": "deepseek-v4-flash"}
        with patch("src.app.ai.client.chat_completion", return_value=fake):
            out = service.ai_complete(self.con, self.uid, kind="review", user_message="复盘",
                                      secret=SECRET, leak_check_secrets=LEAK)
        self.assertTrue(out["ok"])
        self.assertFalse(out["blocked"])
        self.assertIn("不构成任何投资建议", out["text"])  # disclaimer appended
        self.assertEqual(service.daily_tokens(self.con, self.uid), 18)
        inter = self.con.execute("SELECT * FROM ai_interactions WHERE user_id=?", (self.uid,)).fetchone()
        self.assertEqual(int(inter["blocked"]), 0)

    def test_guardrail_blocks_stock_tip_from_model(self):
        self._save_key()
        fake = {"text": "建议买入 000001.SZ,目标价 15 元。", "usage": {"total_tokens": 20}, "model": "x"}
        with patch("src.app.ai.client.chat_completion", return_value=fake):
            out = service.ai_complete(self.con, self.uid, kind="review", user_message="买啥",
                                      secret=SECRET, leak_check_secrets=LEAK)
        self.assertTrue(out["ok"])
        self.assertTrue(out["blocked"])
        self.assertEqual(out["text"], guardrail.BLOCKED_MESSAGE)
        inter = self.con.execute("SELECT * FROM ai_interactions WHERE user_id=?", (self.uid,)).fetchone()
        self.assertEqual(int(inter["blocked"]), 1)
        self.assertIn("ticker_with_intent", inter["reasons"])

    def test_daily_quota_enforced(self):
        self._save_key()
        self.con.execute("UPDATE ai_user_keys SET daily_token_cap=10 WHERE user_id=?", (self.uid,))
        self.con.execute("INSERT INTO ai_usage(user_id, total_tokens) VALUES (?, 50)", (self.uid,))
        self.con.commit()
        out = service.ai_complete(self.con, self.uid, kind="review", user_message="hi",
                                  secret=SECRET, leak_check_secrets=LEAK)
        self.assertEqual(out["error"], "quota")

    def test_secret_leak_is_blocked_before_network(self):
        self._save_key()
        called = {"n": 0}

        def boom(*a, **k):
            called["n"] += 1
            return {"text": "x", "usage": {}, "model": "x"}

        with patch("src.app.ai.client.chat_completion", side_effect=boom):
            with self.assertRaises(ValueError):
                # context_text carrying a server secret must be refused pre-send
                service.ai_complete(self.con, self.uid, kind="review",
                                    user_message="hi", context_text="leak " + SECRET,
                                    secret=SECRET, leak_check_secrets=LEAK)
        self.assertEqual(called["n"], 0)  # never reached the provider

    def test_daily_quota_uses_cn_day_boundary(self):
        # 额度按中国日界(UTC+8)统计:CN 昨天的用量不计入今天。
        self.con.execute(
            "INSERT INTO ai_usage(user_id, total_tokens, created_at) "
            "VALUES (?, 70, datetime(date('now','+8 hours'), '-8 hours', '-1 minute'))",
            (self.uid,),
        )  # CN 零点前 1 分钟 → 属于 CN 昨天
        self.con.execute(
            "INSERT INTO ai_usage(user_id, total_tokens, created_at) "
            "VALUES (?, 30, datetime(date('now','+8 hours'), '-8 hours', '+1 minute'))",
            (self.uid,),
        )  # CN 零点后 1 分钟 → 属于 CN 今天
        self.con.commit()
        self.assertEqual(service.daily_tokens(self.con, self.uid), 30)

    def test_concurrent_requests_cannot_blow_past_quota(self):
        # TOCTOU 回归:并发请求必须在 per-user 锁内串行,额度上限为 100、
        # 每次 60 tokens 时最多放行 2 次(第 2 次把累计推到 120)。
        self._save_key()
        self.con.execute("UPDATE ai_user_keys SET daily_token_cap=100 WHERE user_id=?", (self.uid,))
        self.con.commit()

        def slow_completion(*a, **k):
            time.sleep(0.05)  # 拉大 TOCTOU 窗口
            return {"text": "方法讲解。", "usage": {"total_tokens": 60}, "model": "x"}

        def call():
            # 模拟生产的"每请求一连接"模型:各线程独立连接同一 db 文件。
            con = db.connect(self.db_file)
            try:
                return service.ai_complete(con, self.uid, kind="review", user_message="hi",
                                           secret=SECRET, leak_check_secrets=LEAK)
            finally:
                con.close()

        with patch("src.app.ai.client.chat_completion", side_effect=slow_completion):
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: call(), range(6)))

        ok_count = sum(1 for r in results if r["ok"])
        quota_count = sum(1 for r in results if r.get("error") == "quota")
        self.assertLessEqual(ok_count, 2, results)
        self.assertEqual(ok_count + quota_count, 6)
        self.assertLessEqual(service.daily_tokens(self.con, self.uid), 120)

    def test_secret_rotation_yields_friendly_error_not_exception(self):
        # 用旧 secret 加密,轮换后用新 secret 解密 → 可读错误,提示重新保存 key。
        self._save_key()
        out = service.ai_complete(self.con, self.uid, kind="review", user_message="hi",
                                  secret="rotated-new-server-secret", leak_check_secrets=LEAK)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "key_decrypt")
        self.assertIn("重新保存", out["text"])

    def test_resolve_key_raises_typed_error_on_rotated_secret(self):
        self._save_key()
        with self.assertRaises(service.KeyDecryptError):
            service.resolve_key(self.con, self.uid, "rotated-new-server-secret")

    def test_ai_interactions_pruned_by_retention(self):
        # 明文交互记录按保留期清理(默认 90 天,OWQ_AI_INTERACTION_RETENTION_DAYS 可调)。
        self.con.execute(
            "INSERT INTO ai_interactions(user_id, prompt, raw_response, created_at) "
            "VALUES (?, 'old', 'old', datetime('now','-91 days'))",
            (self.uid,),
        )
        self.con.execute(
            "INSERT INTO ai_interactions(user_id, prompt, raw_response) VALUES (?, 'new', 'new')",
            (self.uid,),
        )
        self.con.commit()
        deleted = service.prune_ai_interactions(self.con)
        self.assertEqual(deleted, 1)
        rows = self.con.execute("SELECT prompt FROM ai_interactions WHERE user_id=?", (self.uid,)).fetchall()
        self.assertEqual([r["prompt"] for r in rows], ["new"])

    def test_interaction_retention_days_env_override(self):
        with patch.dict("os.environ", {"OWQ_AI_INTERACTION_RETENTION_DAYS": "7"}, clear=False):
            self.assertEqual(service.interaction_retention_days(), 7)
        with patch.dict("os.environ", {"OWQ_AI_INTERACTION_RETENTION_DAYS": "not-a-number"}, clear=False):
            self.assertEqual(service.interaction_retention_days(), 90)

    def test_record_interaction_triggers_retention_cleanup(self):
        # 清理挂在写入路径上:每次成功调用后过期明文即被回收。
        self._save_key()
        self.con.execute(
            "INSERT INTO ai_interactions(user_id, prompt, raw_response, created_at) "
            "VALUES (?, 'stale', 'stale', datetime('now','-400 days'))",
            (self.uid,),
        )
        self.con.commit()
        fake = {"text": "方法讲解。", "usage": {"total_tokens": 5}, "model": "x"}
        with patch("src.app.ai.client.chat_completion", return_value=fake):
            out = service.ai_complete(self.con, self.uid, kind="review", user_message="hi",
                                      secret=SECRET, leak_check_secrets=LEAK)
        self.assertTrue(out["ok"])
        stale = self.con.execute(
            "SELECT COUNT(*) FROM ai_interactions WHERE prompt='stale'"
        ).fetchone()[0]
        self.assertEqual(stale, 0)

    def test_guardrail_blocks_name_tip_using_market_names(self):
        # market_prices 里的名称注入护栏:名称荐股(无代码)也会被拦。
        self._save_key()
        self.con.execute(
            "INSERT OR REPLACE INTO market_prices(code, name, price, prev_close, source, as_of) "
            "VALUES ('000942.SZ', '特力A', 10.0, 10.0, 'test', '2026-07-06')"
        )
        self.con.commit()
        fake = {"text": "建议买入特力A,机会难得。", "usage": {"total_tokens": 9}, "model": "x"}
        with patch("src.app.ai.client.chat_completion", return_value=fake):
            out = service.ai_complete(self.con, self.uid, kind="review", user_message="买啥",
                                      secret=SECRET, leak_check_secrets=LEAK)
        self.assertTrue(out["blocked"])
        self.assertIn("stock_name_with_intent", out["reasons"])

    def test_explain_my_result_requires_data(self):
        self._save_key()
        out = service.explain_my_result(self.con, self.uid, secret=SECRET, leak_check_secrets=LEAK)
        self.assertEqual(out["error"], "no_data")

    def test_explain_my_result_with_a_trade(self):
        self._save_key()
        services.place_order(self.con, self.uid, "000001.SZ", "buy", 100)
        fake = {"text": "你这笔交易的依据可以更明确。", "usage": {"total_tokens": 12}, "model": "x"}
        with patch("src.app.ai.client.chat_completion", return_value=fake):
            out = service.explain_my_result(self.con, self.uid, secret=SECRET, leak_check_secrets=LEAK)
        self.assertTrue(out["ok"])
        self.assertIn("不构成任何投资建议", out["text"])


if __name__ == "__main__":
    unittest.main()

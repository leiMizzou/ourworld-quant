from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

# The public market-sync script is zsh; the syntax check is skipped where zsh is absent
# (e.g. Linux CI) and runs on the maintainer's macOS host.
HAS_ZSH = shutil.which("zsh") is not None


class DeployScriptsTest(unittest.TestCase):
    @unittest.skipUnless(HAS_ZSH, "requires zsh on PATH")
    def test_public_market_sync_script_is_executable_and_valid_zsh(self):
        script = ROOT / "deploy" / "sync-market-public.sh"

        self.assertTrue(script.exists())
        self.assertTrue(os.stat(script).st_mode & stat.S_IXUSR)
        result = subprocess.run(["zsh", "-n", str(script)], cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_market_sync_runs_sqlite_maintenance_before_doctor(self):
        script = ROOT / "deploy" / "sync-market-public.sh"
        text = script.read_text(encoding="utf-8")

        maintenance_pos = text.index("--sqlite-maintenance")
        audit_prune_pos = text.index("--prune-audit-log")
        email_prune_pos = text.index("--prune-email-login-sessions")
        success_pos = text.index("record_sync_status succeeded 0")
        doctor_pos = min(text.index("--doctor-strict"), text.index("--doctor"))
        self.assertLess(maintenance_pos, doctor_pos)
        self.assertLess(audit_prune_pos, doctor_pos)
        self.assertLess(email_prune_pos, doctor_pos)
        self.assertLess(success_pos, doctor_pos)

    def test_public_market_sync_records_start_success_and_failure_status(self):
        script = ROOT / "deploy" / "sync-market-public.sh"
        text = script.read_text(encoding="utf-8")

        self.assertIn("record_sync_status started 0", text)
        self.assertIn("trap on_exit EXIT", text)
        self.assertIn("record_sync_status succeeded", text)
        self.assertIn("record_sync_status failed", text)
        self.assertIn("--record-market-sync-status", text)
        self.assertIn("--market-sync-exit-code", text)
        self.assertNotIn("local status=", text)

    def test_public_market_sync_keeps_non_strict_doctor_diagnostic_only(self):
        script = ROOT / "deploy" / "sync-market-public.sh"
        text = script.read_text(encoding="utf-8")

        self.assertIn('"$PYTHON" -m src.app.server --doctor-strict', text)
        self.assertIn('"$PYTHON" -m src.app.server --doctor || true', text)

    def test_public_market_sync_keeps_research_report_on_adjusted_data(self):
        script = ROOT / "deploy" / "sync-market-public.sh"
        text = script.read_text(encoding="utf-8")

        self.assertIn('REPORT_ADJUST="${OWQ_REPORT_ADJUST:-hfq}"', text)
        self.assertIn('REPORT_MIN_CODES="${OWQ_REPORT_MIN_REPRESENTATIVE_CODES:-${OWQ_MARKET_MIN_REAL_CODES:-300}}"', text)
        self.assertIn('REPORT_SOURCE="${OWQ_REPORT_SOURCE:-$DATA_SOURCE}"', text)
        self.assertIn('SYNC_REPORT_DATA="${OWQ_SYNC_REPORT_DATA:-0}"', text)
        self.assertIn('REPORT_MARKET_LIMIT="${OWQ_REPORT_MARKET_LIMIT:-$(( REPORT_MIN_CODES + 100 ))}"', text)
        self.assertIn('PREDICTIONS_CSV="${OWQ_PREDICTIONS_CSV:-reports/predictions.csv}"', text)
        self.assertIn('UNIVERSE_MODE="${OWQ_MARKET_UNIVERSE_MODE:-representative}"', text)
        self.assertIn('DATA_UNIVERSE_STATUS="${OWQ_MARKET_DATA_UNIVERSE_STATUS:-L}"', text)
        self.assertIn('REPORT_UNIVERSE_STATUS="${OWQ_REPORT_UNIVERSE_STATUS:-all}"', text)
        self.assertIn('OWQ_REPORT_ADJUST=none', text)
        self.assertIn('--source "$REPORT_SOURCE"', text)
        self.assertIn('--adjust "$REPORT_ADJUST"', text)
        self.assertIn('--status "$DATA_UNIVERSE_STATUS"', text)
        self.assertIn('--status "$REPORT_UNIVERSE_STATUS"', text)
        self.assertIn('--universe-mode "$UNIVERSE_MODE"', text)
        self.assertIn('--codes-csv "$PREDICTIONS_CSV"', text)
        self.assertIn('--min-representative-codes "$REPORT_MIN_CODES"', text)
        self.assertIn('--limit "$REPORT_MARKET_LIMIT"', text)
        self.assertIn('--predictions-csv "$PREDICTIONS_CSV"', text)
        self.assertIn('--market-include-codes-csv "$PREDICTIONS_CSV"', text)
        self.assertIn("--strict-representative-codes", text)
        self.assertIn('"$SYNC_REPORT_DATA" == "1"', text)
        self.assertIn('"$REPORT_ADJUST" != "$DATA_ADJUST" || "$REPORT_UNIVERSE_STATUS" != "$DATA_UNIVERSE_STATUS"', text)
        self.assertNotIn('--adjust "${OWQ_REPORT_ADJUST:-$APP_ADJUST}"', text)

    def test_public_market_sync_sends_best_effort_failure_alert(self):
        text = (ROOT / "deploy" / "sync-market-public.sh").read_text(encoding="utf-8")
        # opt-in config knobs
        self.assertIn('ALERT_WEBHOOK_URL="${OWQ_ALERT_WEBHOOK_URL:-}"', text)
        self.assertIn('ALERT_ON_SUCCESS="${OWQ_ALERT_ON_SUCCESS:-0}"', text)
        # a bounded, best-effort notifier that can never break the sync
        self.assertIn("notify_alert()", text)
        self.assertIn("--max-time", text)
        # failure always alerts; success only when opted in; both live in the EXIT trap
        on_exit_pos = text.index("on_exit()")
        self.assertGreater(text.index("notify_alert failed"), on_exit_pos)
        self.assertGreater(text.index("notify_alert succeeded"), on_exit_pos)
        # the alert payload must not carry secrets, tokens, or env-file contents
        payload_line = next(line for line in text.splitlines() if line.strip().startswith("payload="))
        for forbidden in ("OWQ_SECRET", "OWQ_ENV_FILE", "TUSHARE", "SMTP", "$(cat"):
            self.assertNotIn(forbidden, payload_line)

    def test_public_market_sync_rotates_logs_before_doctor(self):
        text = (ROOT / "deploy" / "sync-market-public.sh").read_text(encoding="utf-8")
        self.assertIn("deploy/rotate-logs.sh", text)
        rotate_pos = text.index("deploy/rotate-logs.sh")
        doctor_pos = min(text.index("--doctor-strict"), text.index("--doctor"))
        self.assertLess(rotate_pos, doctor_pos)

    @unittest.skipUnless(HAS_ZSH, "requires zsh on PATH")
    def test_rotate_logs_copy_truncates_oversized_logs_and_retains_recent(self):
        script = ROOT / "deploy" / "rotate-logs.sh"
        self.assertTrue(script.exists())
        self.assertTrue(os.stat(script).st_mode & stat.S_IXUSR)
        self.assertEqual(
            subprocess.run(["zsh", "-n", str(script)], cwd=ROOT, capture_output=True, text=True).returncode,
            0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmpd = Path(tmp)
            big = tmpd / "app.out.log"
            small = tmpd / "app.err.log"
            big.write_text("x" * 5000, encoding="utf-8")
            small.write_text("keep-me\n", encoding="utf-8")
            for i in range(1, 6):  # pre-existing archives that retention must trim
                (tmpd / f"app.out.log.2026010{i}-000000.gz").write_bytes(b"old")
            env = {
                **os.environ,
                "OWQ_LOG_DIR": str(tmpd),
                "OWQ_LOG_MAX_BYTES": "1000",
                "OWQ_LOG_KEEP": "2",
            }
            result = subprocess.run(["zsh", str(script)], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            # copy-truncate: the live file keeps its inode but is emptied
            self.assertEqual(big.read_text(encoding="utf-8"), "")
            # under-threshold log is left completely alone
            self.assertEqual(small.read_text(encoding="utf-8"), "keep-me\n")
            # retention keeps exactly KEEP archives (the fresh one plus the newest old)
            self.assertEqual(len(sorted(tmpd.glob("app.out.log.*.gz"))), 2)


if __name__ == "__main__":
    unittest.main()

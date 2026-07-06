from __future__ import annotations

import unittest
from unittest.mock import patch

from src.data import config, utils
from src.data.utils import normalize_code, retry


class NormalizeCodeTest(unittest.TestCase):
    def test_bare_code_gets_exchange_suffix(self):
        self.assertEqual(normalize_code("000001"), "000001.SZ")
        self.assertEqual(normalize_code("600000"), "600000.SH")
        self.assertEqual(normalize_code("430047"), "430047.BJ")
        self.assertEqual(normalize_code("830001"), "830001.BJ")

    def test_ss_suffix_maps_to_sh(self):
        self.assertEqual(normalize_code("600000.SS"), "600000.SH")
        self.assertEqual(normalize_code("600000.ss"), "600000.SH")

    def test_known_alias_suffixes(self):
        self.assertEqual(normalize_code("600000.XSHG"), "600000.SH")
        self.assertEqual(normalize_code("000001.XSHE"), "000001.SZ")
        self.assertEqual(normalize_code("sz000001"), "000001.SZ")

    def test_unknown_suffix_raises(self):
        with self.assertRaises(ValueError):
            normalize_code("600000.XX")
        with self.assertRaises(ValueError):
            normalize_code("600000.HK")


class RetryTest(unittest.TestCase):
    def _make(self, exc, succeed_after=None):
        calls = {"n": 0}

        @retry
        def fn():
            calls["n"] += 1
            if succeed_after is not None and calls["n"] > succeed_after:
                return "ok"
            raise exc

        return fn, calls

    def test_transient_error_retries_up_to_max_without_extra_final_sleep(self):
        fn, calls = self._make(ConnectionError("net down"))
        with patch.object(config, "MAX_RETRY", 3):
            with patch.object(utils.time, "sleep") as sleep:
                with self.assertRaises(ConnectionError):
                    fn()
        self.assertEqual(calls["n"], 3)
        # 最后一次失败后不应再多 sleep 一个退避周期
        self.assertEqual(sleep.call_count, 2)

    def test_transient_error_recovers_after_retry(self):
        fn, calls = self._make(TimeoutError("slow"), succeed_after=1)
        with patch.object(config, "MAX_RETRY", 3):
            with patch.object(utils.time, "sleep") as sleep:
                self.assertEqual(fn(), "ok")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sleep.call_count, 1)

    def test_non_transient_error_raises_immediately(self):
        for exc in (ValueError("bad arg"), KeyError("missing")):
            fn, calls = self._make(exc)
            with patch.object(config, "MAX_RETRY", 3):
                with patch.object(utils.time, "sleep") as sleep:
                    with self.assertRaises(type(exc)):
                        fn()
            self.assertEqual(calls["n"], 1)  # 程序性错误不重试
            self.assertEqual(sleep.call_count, 0)


if __name__ == "__main__":
    unittest.main()

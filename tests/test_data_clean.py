from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.data.clean import add_flags, ohlc_inconsistent, quality_report, standardize_bars
from src.data.utils import normalize_code


def _bar(code, date, o, h, low, c, vol=100, amt=1000, adjust="hfq"):
    return {
        "code": code, "date": date, "open": o, "high": h, "low": low, "close": c,
        "volume": vol, "amount": amt, "adjust": adjust, "source": "test",
    }


class DataCleanTest(unittest.TestCase):
    def test_normalize_code(self):
        self.assertEqual(normalize_code("1"), "000001.SZ")
        self.assertEqual(normalize_code("sh600000"), "600000.SH")
        self.assertEqual(normalize_code("430047"), "430047.BJ")

    def test_standardize_bars_drops_bad_rows_and_duplicates(self):
        raw = pd.DataFrame(
            [
                {
                    "code": "000001.SZ",
                    "date": "2024-01-02",
                    "open": 10,
                    "high": 11,
                    "low": 9,
                    "close": 10,
                    "volume": 100,
                    "amount": 1000,
                    "adjust": "hfq",
                    "source": "test",
                },
                {
                    "code": "000001.SZ",
                    "date": "2024-01-02",
                    "open": 10,
                    "high": 11,
                    "low": 9,
                    "close": 10,
                    "volume": 100,
                    "amount": 1000,
                    "adjust": "hfq",
                    "source": "test",
                },
                {
                    "code": "000001.SZ",
                    "date": "bad",
                    "open": 0,
                    "high": 0,
                    "low": 0,
                    "close": 0,
                    "volume": 0,
                    "amount": 0,
                    "adjust": "hfq",
                    "source": "test",
                },
            ]
        )
        cleaned = standardize_bars(raw)
        report = quality_report(cleaned)
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(report["dup_rows"], 0)
        self.assertEqual(report["nonpos_close"], 0)


class AddFlagsTest(unittest.TestCase):
    def test_ret_prev_close_and_limit_hit_values(self):
        df = pd.DataFrame(
            [
                _bar("000001.SZ", pd.Timestamp("2024-01-02"), 10, 10, 10, 10),
                _bar("000001.SZ", pd.Timestamp("2024-01-03"), 11, 11, 11, 11),   # +10% 主板触板
                _bar("000001.SZ", pd.Timestamp("2024-01-04"), 11.5, 11.5, 11.5, 11.5),  # +4.5% 未触板
            ]
        )
        out = add_flags(df)
        self.assertTrue(pd.isna(out["prev_close"].iloc[0]))
        self.assertEqual(out["prev_close"].iloc[1], 10)
        self.assertAlmostEqual(out["ret"].iloc[1], 0.10)
        self.assertEqual(list(out["limit_hit"]), [False, True, False])

    def test_limit_hit_thresholds_are_tiered_by_board(self):
        # 创业板 300xxx:+10% 不算触板(阈值 19.5%),+20% 才算
        cyb = pd.DataFrame(
            [
                _bar("300750.SZ", pd.Timestamp("2024-01-02"), 10, 10, 10, 10),
                _bar("300750.SZ", pd.Timestamp("2024-01-03"), 11, 11, 11, 11),
                _bar("300750.SZ", pd.Timestamp("2024-01-04"), 13.2, 13.2, 13.2, 13.2),
            ]
        )
        out = add_flags(cyb)
        self.assertEqual(list(out["limit_hit"]), [False, False, True])
        # 北交所 8xxxxx:+20% 不触板(阈值 29.5%),+30% 触板
        bj = pd.DataFrame(
            [
                _bar("830001.BJ", pd.Timestamp("2024-01-02"), 10, 10, 10, 10),
                _bar("830001.BJ", pd.Timestamp("2024-01-03"), 12, 12, 12, 12),
                _bar("830001.BJ", pd.Timestamp("2024-01-04"), 15.6, 15.6, 15.6, 15.6),
            ]
        )
        out = add_flags(bj)
        self.assertEqual(list(out["limit_hit"]), [False, False, True])
        # 显式传阈值时全表统一
        out = add_flags(cyb, limit_threshold=0.095)
        self.assertEqual(list(out["limit_hit"]), [False, True, True])

    def test_multi_stock_frame_does_not_leak_prev_close_across_codes(self):
        df = pd.DataFrame(
            [
                _bar("000001.SZ", pd.Timestamp("2024-01-02"), 10, 10, 10, 10),
                _bar("000001.SZ", pd.Timestamp("2024-01-03"), 11, 11, 11, 11),
                _bar("600000.SH", pd.Timestamp("2024-01-02"), 100, 100, 100, 100),
                _bar("600000.SH", pd.Timestamp("2024-01-03"), 101, 101, 101, 101),
            ]
        )
        out = add_flags(df)
        first_of_each = out.groupby("code").head(1)
        self.assertTrue(first_of_each["prev_close"].isna().all())  # 不串股票
        sh = out[out["code"] == "600000.SH"]
        self.assertEqual(sh["prev_close"].iloc[1], 100)
        self.assertAlmostEqual(sh["ret"].iloc[1], 0.01)
        self.assertEqual(list(out["limit_hit"]), [False, True, False, False])

    def test_susp_gap_tolerates_long_holidays(self):
        df = pd.DataFrame(
            [
                _bar("A", pd.Timestamp("2024-09-30"), 10, 10, 10, 10),
                _bar("A", pd.Timestamp("2024-10-09"), 10, 10, 10, 10),  # 国庆 9 个自然日:不误报
                _bar("A", pd.Timestamp("2024-11-01"), 10, 10, 10, 10),  # 23 天:疑似停牌
            ]
        )
        out = add_flags(df)
        self.assertEqual(list(out["susp_gap"]), [False, False, True])

    def test_quality_report_tolerates_dirty_dates_and_close(self):
        df = pd.DataFrame(
            [
                _bar("A", "2024-01-02", 10, 11, 9, 10),
                _bar("A", "not-a-date", 10, 11, 9, "oops"),  # 脏日期 + 脏收盘价
            ]
        )
        rep = quality_report(df)  # 不应抛异常
        self.assertEqual(rep["rows"], 2)
        self.assertEqual(rep["date_min"], "2024-01-02")
        self.assertEqual(rep["null_close"], 1)   # coerce 后 'oops' → NaN


class OhlcConsistencyTest(unittest.TestCase):
    def test_flags_impossible_bars_and_ignores_missing_ohlc(self):
        df = pd.DataFrame(
            [
                {"open": 10, "high": 11, "low": 9, "close": 10},      # valid
                {"open": 10, "high": 8, "low": 9, "close": 10},       # high < low
                {"open": 12, "high": 11, "low": 9, "close": 10},      # open above high
                {"open": 10, "high": 11, "low": 9, "close": 8.5},     # close below low
                {"open": np.nan, "high": np.nan, "low": np.nan, "close": 10},  # suspension: not flagged
            ]
        )
        self.assertEqual(list(ohlc_inconsistent(df)), [False, True, True, True, False])

    def test_standardize_drop_invalid_ohlc_is_opt_in(self):
        raw = pd.DataFrame(
            [
                _bar("000001.SZ", "2024-01-02", 10, 11, 9, 10),
                _bar("000001.SZ", "2024-01-03", 10, 8, 9, 10),  # high < low, physically impossible
            ]
        )
        # default: keep everything with close>0 (existing backtest data unchanged)
        self.assertEqual(len(standardize_bars(raw)), 2)
        # opt-in: drop the impossible bar
        self.assertEqual(len(standardize_bars(raw, drop_invalid_ohlc=True)), 1)

    def test_quality_report_counts_ohlc_and_nonpositive_liquidity(self):
        df = pd.DataFrame(
            [
                _bar("A", "2024-01-02", 10, 11, 9, 10, vol=100, amt=1000),
                _bar("A", "2024-01-03", 10, 8, 9, 10, vol=0, amt=0),  # bad ohlc + zero vol/amount
            ]
        )
        rep = quality_report(df)
        self.assertEqual(rep["ohlc_inconsistent"], 1)
        self.assertEqual(rep["nonpos_volume"], 1)
        self.assertEqual(rep["nonpos_amount"], 1)

    def test_add_flags_marks_ohlc_bad_rows(self):
        df = pd.DataFrame(
            [
                _bar("A", pd.Timestamp("2024-01-02"), 10, 11, 9, 10),
                _bar("A", pd.Timestamp("2024-01-03"), 10, 8, 9, 10),  # bad
            ]
        )
        flagged = add_flags(df)
        self.assertEqual(list(flagged["ohlc_bad"]), [False, True])

    def test_add_flags_empty_still_has_ohlc_bad_column(self):
        empty = pd.DataFrame(columns=["code", "date", "open", "high", "low", "close", "volume", "amount"])
        self.assertIn("ohlc_bad", add_flags(empty).columns)


if __name__ == "__main__":
    unittest.main()


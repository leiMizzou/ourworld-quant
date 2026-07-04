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


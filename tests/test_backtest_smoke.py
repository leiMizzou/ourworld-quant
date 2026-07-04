from __future__ import annotations

import unittest

import pandas as pd

from src.backtest.engine import ST_LIMIT, default_limit, make_limit_fn, run_backtest
from src.backtest.strategies.cross_sectional import cross_sectional_weights


class BacktestSmokeTest(unittest.TestCase):
    def test_cross_sectional_strategy_runs_on_synthetic_panel(self):
        dates = pd.bdate_range("2024-01-01", periods=80)
        rows = []
        for j, code in enumerate(["000001.SZ", "600000.SH", "300001.SZ", "688001.SH", "000002.SZ"]):
            for i, date in enumerate(dates):
                close = (10 + j) * (1 + 0.001 * (i + 1) + 0.01 * j)
                rows.append({"date": date, "code": code, "open": close * 0.999, "close": close})
        panel = pd.DataFrame(rows)

        weights = cross_sectional_weights(panel, signal="momentum", lookback=20, top_n=2, freq="M")
        result = run_backtest(panel, weights, init_cash=100_000)

        self.assertFalse(weights.empty)
        self.assertEqual(len(result["equity"]), len(dates))
        self.assertIn("total_return", result["metrics"])

    def test_delisted_holding_is_force_closed_not_zeroed(self):
        # A held name whose price series ends mid-backtest must be liquidated at its last
        # valid close (carried into cash), NOT silently marked to 0 by fillna(0). Otherwise
        # equity collapses to a phantom value and survivorship bias is hidden.
        dates = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"])
        rows = []
        for i, d in enumerate(dates):
            rows.append({"date": d, "code": "STAY.SZ", "open": 10.0, "close": 10.0})
            if i <= 2:  # GONE.SZ trades through 2024-01-03 (last close 20) then delists
                rows.append({"date": d, "code": "GONE.SZ", "open": 20.0, "close": 20.0})
            else:
                rows.append({"date": d, "code": "GONE.SZ", "open": float("nan"), "close": float("nan")})
        panel = pd.DataFrame(rows)
        weights = pd.DataFrame({"STAY.SZ": [0.0], "GONE.SZ": [1.0]}, index=[dates[0]])

        result = run_backtest(panel, weights, init_cash=100_000.0, cash_buffer=0.0)

        surv = result["survivorship"]
        self.assertEqual(surv["delisted_positions_closed"], 1)
        self.assertGreater(surv["delist_proceeds"], 0)
        self.assertTrue((result["trades"]["side"] == "delist").any())
        self.assertTrue(result["positions_end"].empty)  # nothing lingering as a phantom
        # Equity after delisting stays at the cashed-out value, it does not collapse to ~0.
        self.assertGreater(result["equity"].iloc[-1], 90_000.0)


class LimitFnTest(unittest.TestCase):
    def test_default_limit_by_board(self):
        self.assertEqual(default_limit("000001.SZ"), 0.10)   # 主板
        self.assertEqual(default_limit("300001.SZ"), 0.20)   # 创业板
        self.assertEqual(default_limit("688001.SH"), 0.20)   # 科创板
        self.assertEqual(default_limit("830001.BJ"), 0.30)   # 北交所

    def test_make_limit_fn_applies_st_only_to_listed_codes(self):
        limit = make_limit_fn({"000001.SZ"})
        self.assertEqual(limit("000001.SZ"), ST_LIMIT)       # ST → 5%
        self.assertEqual(limit("600000.SH"), 0.10)           # 非 ST 主板不变
        self.assertEqual(limit("300001.SZ"), 0.20)           # 非 ST 创业板不变

    def test_empty_st_set_matches_default_limit(self):
        limit = make_limit_fn(set())
        for code in ("000001.SZ", "300001.SZ", "688001.SH", "830001.BJ"):
            self.assertEqual(limit(code), default_limit(code))


class StLimitBlocksTradeTest(unittest.TestCase):
    def test_st_5pct_blocks_buy_that_10pct_would_allow(self):
        # 执行日开盘较昨收 +6%:主板 ±10% 不算涨停(可买),ST ±5% 算涨停(买不进)。
        dates = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
        rows = []
        for i, d in enumerate(dates):
            openp = 100.0 if i == 0 else 106.0     # day1 起开盘 +6% vs 昨收 100
            rows.append({"date": d, "code": "000001.SZ", "open": openp, "close": 100.0 if i == 0 else 106.0})
        panel = pd.DataFrame(rows)
        weights = pd.DataFrame({"000001.SZ": [1.0]}, index=[dates[0]])

        allowed = run_backtest(panel, weights, init_cash=100_000.0)
        blocked = run_backtest(panel, weights, init_cash=100_000.0, get_limit=make_limit_fn({"000001.SZ"}))

        self.assertTrue((allowed["trades"]["side"] == "buy").any())  # default 10%: buy fills
        self.assertTrue(blocked["trades"].empty)                     # ST 5%: near-limit, no fill


if __name__ == "__main__":
    unittest.main()


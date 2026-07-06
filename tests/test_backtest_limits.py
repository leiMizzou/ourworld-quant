"""涨跌停 / ST / 停牌 / 现金守恒 的引擎行为测试(锁死 review findings)。"""
from __future__ import annotations

import unittest

import pandas as pd

from src.backtest.costs import CostModel
from src.backtest.engine import ST_LIMIT, default_limit, make_limit_fn, run_backtest


def _panel(rows):
    return pd.DataFrame(rows)


class BoardPrefixTest(unittest.TestCase):
    def test_new_prefixes_302_and_920(self):
        self.assertEqual(default_limit("302001.SZ"), 0.20)  # 创业板新段(2024 起)
        self.assertEqual(default_limit("920001.BJ"), 0.30)  # 北交所新段


class StOnlyDowngradesMainBoardTest(unittest.TestCase):
    def test_st_on_gem_board_stays_20pct(self):
        limit = make_limit_fn({"300001.SZ", "688001.SH", "000001.SZ"})
        self.assertEqual(limit("300001.SZ"), 0.20)   # 创业板 ST 仍 ±20%
        self.assertEqual(limit("688001.SH"), 0.20)   # 科创板 ST 仍 ±20%
        self.assertEqual(limit("000001.SZ"), ST_LIMIT)  # 主板 ST 才降为 ±5%

    def test_st_gem_stock_not_blocked_by_5pct_in_engine(self):
        # 创业板 300xxx 即使在 ST 名单里,+6% 开盘也不该被 5% 拦截(阈值仍 20%)。
        dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
        panel = _panel([
            {"date": dates[0], "code": "300001.SZ", "open": 7.53, "close": 7.53},
            {"date": dates[1], "code": "300001.SZ", "open": round(7.53 * 1.06, 2), "close": 8.0},
        ])
        weights = pd.DataFrame({"300001.SZ": [1.0]}, index=[dates[0]])
        res = run_backtest(panel, weights, init_cash=100_000.0,
                           get_limit=make_limit_fn({"300001.SZ"}))
        self.assertTrue((res["trades"]["side"] == "buy").any())


class RoundedLimitPriceTest(unittest.TestCase):
    """真实停板价是 round(昨收×(1±thr), 2),绝对容差 1e-6 会漏检约半数停板。"""

    def test_st_rounded_up_limit_blocks_buy(self):
        # 昨收 7.53,ST 涨停价 = round(7.53*1.05, 2) = 7.91(< 7.53*1.05=7.9065+1e-6? 否,7.91>7.9065,
        # 但如 round 向下的情形才漏检;此处锁死相对容差逻辑对两侧 round 都命中)
        dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
        panel = _panel([
            {"date": dates[0], "code": "000001.SZ", "open": 7.53, "close": 7.53},
            {"date": dates[1], "code": "000001.SZ", "open": 7.91, "close": 7.91},
        ])
        weights = pd.DataFrame({"000001.SZ": [1.0]}, index=[dates[0]])
        res = run_backtest(panel, weights, init_cash=100_000.0,
                           get_limit=make_limit_fn({"000001.SZ"}))
        self.assertTrue(res["trades"].empty)

    def test_10pct_rounded_up_limit_blocks_buy(self):
        # 昨收 7.53,主板涨停价 = round(7.53*1.10, 2) = 8.28 < 7.53*1.1 = 8.283 → 旧绝对容差漏检
        dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
        panel = _panel([
            {"date": dates[0], "code": "000001.SZ", "open": 7.53, "close": 7.53},
            {"date": dates[1], "code": "000001.SZ", "open": 8.28, "close": 8.28},
        ])
        weights = pd.DataFrame({"000001.SZ": [1.0]}, index=[dates[0]])
        res = run_backtest(panel, weights, init_cash=100_000.0)
        self.assertTrue(res["trades"].empty)

    def test_normal_gap_up_is_not_blocked(self):
        # +6% 跳空远离停板,不应被相对容差误伤
        dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
        panel = _panel([
            {"date": dates[0], "code": "000001.SZ", "open": 7.53, "close": 7.53},
            {"date": dates[1], "code": "000001.SZ", "open": round(7.53 * 1.06, 2), "close": 8.0},
        ])
        weights = pd.DataFrame({"000001.SZ": [1.0]}, index=[dates[0]])
        res = run_backtest(panel, weights, init_cash=100_000.0)
        self.assertTrue((res["trades"]["side"] == "buy").any())


class DownLimitBlocksSellTest(unittest.TestCase):
    def test_down_limit_open_blocks_sell(self):
        # d2 开盘买入,d3 开盘 = round(10*0.90, 2) = 9.00 跌停 → 卖不出,持仓保留
        dates = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
        panel = _panel([
            {"date": dates[0], "code": "000001.SZ", "open": 10.0, "close": 10.0},
            {"date": dates[1], "code": "000001.SZ", "open": 10.0, "close": 10.0},
            {"date": dates[2], "code": "000001.SZ", "open": 9.0, "close": 9.0},
        ])
        weights = pd.DataFrame({"000001.SZ": [1.0, 0.0]}, index=[dates[0], dates[1]])
        res = run_backtest(panel, weights, init_cash=100_000.0)
        self.assertTrue((res["trades"]["side"] == "buy").any())
        self.assertFalse((res["trades"]["side"] == "sell").any())  # 跌停禁卖
        self.assertIn("000001.SZ", res["positions_end"].index)


class DateAwareStTest(unittest.TestCase):
    def test_st_only_within_interval(self):
        # 000001.SZ 仅在 d2 当天 ST:d2 开盘 +6% 被 5% 拦;d3 已摘帽,+6% 按 10% 放行。
        dates = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
        panel = _panel([
            {"date": dates[0], "code": "000001.SZ", "open": 100.0, "close": 100.0},
            {"date": dates[1], "code": "000001.SZ", "open": 106.0, "close": 106.0},
            {"date": dates[2], "code": "000001.SZ", "open": round(106.0 * 1.06, 2), "close": 113.0},
        ])
        weights = pd.DataFrame({"000001.SZ": [1.0, 1.0]}, index=[dates[0], dates[1]])
        limit = make_limit_fn({dates[1]: {"000001.SZ"}})  # 日期→ST 集合 映射
        res = run_backtest(panel, weights, init_cash=100_000.0, get_limit=limit)
        buys = res["trades"][res["trades"]["side"] == "buy"] if not res["trades"].empty else pd.DataFrame()
        self.assertEqual(len(buys), 1)
        self.assertEqual(pd.Timestamp(buys.iloc[0]["date"]), dates[2])  # 仅 d3 成交

    def test_callable_is_st_also_supported(self):
        limit = make_limit_fn(lambda code, date: str(code) == "000001.SZ")
        self.assertEqual(limit("000001.SZ", pd.Timestamp("2024-01-02")), ST_LIMIT)
        self.assertEqual(limit("600000.SH", pd.Timestamp("2024-01-02")), 0.10)


class SuspensionMarkTest(unittest.TestCase):
    def test_multiday_suspended_holding_not_zeroed_in_eq_open(self):
        # A 持仓停牌多日后调仓:eq_open 应含 A 的前收估值,否则 B 的目标金额会被腰斩。
        dates = pd.bdate_range("2024-01-01", periods=6)
        rows = []
        for i, d in enumerate(dates):
            if i in (2, 3):  # A 在 d3、d4 停牌(之后复牌,非退市)
                rows.append({"date": d, "code": "AAA.SZ", "open": float("nan"), "close": float("nan")})
            else:
                rows.append({"date": d, "code": "AAA.SZ", "open": 10.0, "close": 10.0})
            rows.append({"date": d, "code": "BBB.SZ", "open": 10.0, "close": 10.0})
        panel = _panel(rows)
        weights = pd.DataFrame(
            {"AAA.SZ": [0.5, 0.5], "BBB.SZ": [0.0, 0.4]}, index=[dates[0], dates[2]])
        res = run_backtest(panel, weights, init_cash=100_000.0, cash_buffer=0.0)

        buys_b = res["trades"][(res["trades"]["code"] == "BBB.SZ") & (res["trades"]["side"] == "buy")]
        self.assertEqual(len(buys_b), 1)
        # eq_open ≈ 10 万(含停牌的 A 前收估值)→ B 目标 ~4 万 ≈ 3900+ 股;
        # 若 A 被 fillna(0) 抹掉,eq_open ≈ 5 万现金 → B 只买 ~1900 股。
        self.assertGreaterEqual(float(buys_b.iloc[0]["qty"]), 3000)
        # 停牌期间净值不塌陷
        self.assertGreater(res["equity"].min(), 90_000.0)


class CashConservationTest(unittest.TestCase):
    def test_cash_and_positions_reconcile_with_trades(self):
        dates = pd.bdate_range("2024-01-01", periods=30)
        rows = []
        for j, code in enumerate(["000001.SZ", "600000.SH", "300001.SZ"]):
            for i, d in enumerate(dates):
                px = (10 + j) * (1 + 0.002 * i * (1 if j % 2 == 0 else -1))
                rows.append({"date": d, "code": code, "open": px * 0.999, "close": px})
        panel = _panel(rows)
        weights = pd.DataFrame(
            {"000001.SZ": [0.4, 0.0, 0.3], "600000.SH": [0.3, 0.5, 0.0], "300001.SZ": [0.2, 0.3, 0.5]},
            index=[dates[4], dates[14], dates[24]])
        cm = CostModel()
        res = run_backtest(panel, weights, cost_model=cm, init_cash=1_000_000.0)

        # 1) 逐笔重放现金流:init_cash - Σ(买入 amt+fee) + Σ(卖出 amt-fee) == final_cash
        cash = 1_000_000.0
        for t in res["trades"].itertuples():
            amt = t.qty * t.price
            if t.side == "buy":
                cash -= amt + cm.buy_cost(amt)
            elif t.side == "sell":
                cash += amt - cm.sell_cost(amt, trade_date=t.date)
            elif t.side == "delist":
                cash += amt
        self.assertAlmostEqual(cash, res["final_cash"], places=4)

        # 2) 期末:cash + 持仓收盘市值 == equity
        closes = panel.pivot(index="date", columns="code", values="close")
        last_close = closes.iloc[-1]
        pos_val = float((res["positions_end"] * last_close.reindex(res["positions_end"].index)).sum())
        self.assertAlmostEqual(res["final_cash"] + pos_val, float(res["equity"].iloc[-1]), places=4)


class RebalanceCalendarWarningTest(unittest.TestCase):
    def test_rebalance_date_outside_calendar_warns(self):
        dates = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
        panel = _panel([
            {"date": d, "code": "000001.SZ", "open": 10.0, "close": 10.0} for d in dates
        ])
        # 2024-01-06 是周六,不在行情日历里
        weights = pd.DataFrame({"000001.SZ": [1.0]}, index=[pd.Timestamp("2024-01-06")])
        with self.assertLogs("src.backtest.engine", level="WARNING"):
            run_backtest(panel, weights, init_cash=100_000.0)


if __name__ == "__main__":
    unittest.main()

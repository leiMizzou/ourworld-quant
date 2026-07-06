"""成本模型单元测试:佣金/印花税/过户费对账、印花税分段、最低佣金、滑点方向。"""
from __future__ import annotations

import unittest

import pandas as pd

from src.backtest.costs import CostModel


class CostModelTest(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()  # 万2.5 佣金 / 最低5元 / 印花 0.05% / 过户 万0.1 / 滑点 5bp

    def test_sell_cost_reconciles_component_by_component(self):
        amt = 100_000.0
        commission = max(amt * 0.00025, 5.0)   # 25
        stamp = amt * 0.0005                   # 50
        transfer = amt * 0.00001               # 1
        self.assertAlmostEqual(self.cm.sell_cost(amt), commission + stamp + transfer)

    def test_stamp_duty_regime_split_at_2023_08_28(self):
        amt = 100_000.0
        base = max(amt * 0.00025, 5.0) + amt * 0.00001
        # 2023-08-28 之前:印花税 0.1%
        self.assertAlmostEqual(
            self.cm.sell_cost(amt, trade_date=pd.Timestamp("2023-08-25")), base + amt * 0.001)
        # 分界日当天起:0.05%
        self.assertAlmostEqual(
            self.cm.sell_cost(amt, trade_date=pd.Timestamp("2023-08-28")), base + amt * 0.0005)
        self.assertAlmostEqual(
            self.cm.sell_cost(amt, trade_date=pd.Timestamp("2024-06-03")), base + amt * 0.0005)
        # 不传日期:向后兼容,用当前档
        self.assertAlmostEqual(self.cm.sell_cost(amt), base + amt * 0.0005)

    def test_min_commission_kicks_in_on_small_orders(self):
        amt = 1_000.0  # 万2.5 佣金仅 0.25 元 < 最低 5 元
        self.assertAlmostEqual(self.cm.buy_cost(amt), 5.0 + amt * 0.00001)
        self.assertAlmostEqual(self.cm.sell_cost(amt), 5.0 + amt * 0.0005 + amt * 0.00001)

    def test_slippage_buy_high_sell_low(self):
        self.assertAlmostEqual(self.cm.fill_price(10.0, "buy"), 10.0 * 1.0005)
        self.assertAlmostEqual(self.cm.fill_price(10.0, "sell"), 10.0 * 0.9995)


if __name__ == "__main__":
    unittest.main()

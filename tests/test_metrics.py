"""绩效指标单元测试:用手工可算的净值序列锁死 Sharpe / 最大回撤 / 年化(243 交易日)。"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.backtest.metrics import TRADING_DAYS, compute_metrics, drawdown_series


class MetricsTest(unittest.TestCase):
    def test_trading_days_is_243(self):
        # A 股年均约 243 个交易日(而非美股 252)
        self.assertEqual(TRADING_DAYS, 243)

    def test_hand_computed_series(self):
        rets = [0.01, -0.02, 0.03]
        eq_vals = [100.0]
        for r in rets:
            eq_vals.append(eq_vals[-1] * (1 + r))
        idx = pd.bdate_range("2024-01-01", periods=len(eq_vals))
        equity = pd.Series(eq_vals, index=idx)

        m = compute_metrics(equity)

        total = (1.01 * 0.98 * 1.03) - 1.0
        years = 4 / 243
        cagr = (1 + total) ** (1 / years) - 1
        ann_vol = np.std(rets, ddof=1) * np.sqrt(243)
        sharpe = (np.mean(rets) * 243) / ann_vol
        # 最大回撤:峰值 101 → 谷底 98.98
        mdd = 98.98 / 101.0 - 1.0

        self.assertAlmostEqual(m["total_return"], round(total, 4))
        self.assertAlmostEqual(m["cagr"], round(cagr, 4))
        self.assertAlmostEqual(m["ann_vol"], round(ann_vol, 4))
        self.assertAlmostEqual(m["sharpe"], round(sharpe, 3))
        self.assertAlmostEqual(m["max_drawdown"], round(mdd, 4))
        self.assertEqual(m["days"], 4)

    def test_drawdown_series_shape(self):
        eq = pd.Series([100.0, 110.0, 99.0, 121.0])
        dd = drawdown_series(eq)
        self.assertAlmostEqual(dd.iloc[2], 99.0 / 110.0 - 1.0)
        self.assertAlmostEqual(dd.iloc[3], 0.0)


if __name__ == "__main__":
    unittest.main()

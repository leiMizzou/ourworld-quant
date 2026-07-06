"""无前视滚动 IC 加权(walk-forward)的单元测试。

核心断言:d 时刻的合成分只依赖 d 及之前的数据 —— 把面板截断到 d 再算,d 处的合成分必须
与用整段数据算得的完全一致。这正是把"全窗挑因子"改成"逐期只用过去"要保证的性质。
"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.research.walkforward import walk_forward_composite, walk_forward_weights

SPECS = [("momentum", 5, +1), ("volatility", 5, -1)]


def _panels(n_days: int = 60, seed: int = 7):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-01", periods=n_days)
    codes = ["000001.SZ", "600000.SH", "300001.SZ", "000002.SZ", "600001.SH", "300002.SZ"]
    close, amount = {}, {}
    for j, c in enumerate(codes):
        r = rng.normal(0.0005 * (j - 2), 0.02, size=n_days)
        close[c] = 20.0 * np.cumprod(1 + r)
        amount[c] = np.abs(rng.normal(1e7, 1e6, size=n_days))
    return {"close": pd.DataFrame(close, index=dates), "amount": pd.DataFrame(amount, index=dates)}, dates


def _mean_reverting_panels(n_blocks: int = 12, block: int = 5):
    """构造严格均值回复的面板:价格按块交替涨跌,幅度随代码递增。

    在块边界上,过去 5 日动量与未来一期收益的截面秩相关恒为 -1(反转恒为 +1)——
    用来锁死"历史 IC 为负的因子权重必须为 0"。
    """
    dates = pd.bdate_range("2024-01-01", periods=n_blocks * block)
    codes = ["000001.SZ", "600000.SH", "300001.SZ", "000002.SZ", "600001.SH", "300002.SZ"]
    close, amount = {}, {}
    for j, c in enumerate(codes):
        base, amp = 10.0 * (j + 1), 0.02 * (j + 1)
        close[c] = [base * (1 + amp if (i // block) % 2 == 0 else 1 - amp) for i in range(len(dates))]
        amount[c] = [1e7] * len(dates)
    return {"close": pd.DataFrame(close, index=dates), "amount": pd.DataFrame(amount, index=dates)}, dates


class NoLookAheadTest(unittest.TestCase):
    def test_composite_is_unchanged_by_future_data_at_every_trained_date(self):
        # 遍历所有"攒够历史"的调仓日(不只抽查倒数第二个):把面板截断到 d 再算,
        # d 处的合成分必须与全量计算完全一致。
        panels, dates = _panels()
        rebal = dates[::3]
        min_train = 4
        full, _ = walk_forward_composite(panels, rebal, specs=SPECS, min_train=min_train)
        self.assertGreaterEqual(len(full), 6)

        trained = list(full.index[min_train + 1:])
        self.assertGreaterEqual(len(trained), 5)
        for d in trained:
            trunc_panels = {"close": panels["close"].loc[:d], "amount": panels["amount"].loc[:d]}
            trunc_rebal = [r for r in rebal if r <= d]
            trunc, _ = walk_forward_composite(trunc_panels, trunc_rebal, specs=SPECS, min_train=min_train)
            with self.subTest(date=str(d.date())):
                pd.testing.assert_series_equal(
                    full.loc[d].dropna(), trunc.loc[d].dropna(), check_names=False
                )


class WeightingBehaviourTest(unittest.TestCase):
    def test_cold_start_periods_use_equal_weight(self):
        panels, dates = _panels()
        rebal = dates[::3]
        _, weights_log = walk_forward_composite(panels, rebal, specs=SPECS, min_train=4)
        # 前 min_train 个调仓日历史 IC 不足 → 等权(两个因子各 0.5)。
        early = sorted(weights_log)[:4]
        for d in early:
            self.assertEqual(set(weights_log[d].values()), {0.5})

    def test_weights_sum_to_one_each_period(self):
        panels, dates = _panels()
        _, weights_log = walk_forward_composite(panels, dates[::3], specs=SPECS, min_train=4)
        for d, w in weights_log.items():
            self.assertAlmostEqual(sum(w.values()), 1.0, places=6)

    def test_later_periods_can_diverge_from_equal_weight(self):
        # 攒够历史后,至少某个调仓日的权重应偏离等权(否则加权没起作用)。
        panels, dates = _panels()
        _, weights_log = walk_forward_composite(panels, dates[::3], specs=SPECS, min_train=4)
        diverged = any(set(w.values()) != {0.5} for w in weights_log.values())
        self.assertTrue(diverged)

    def test_adversarial_negative_ic_factor_gets_zero_weight(self):
        # 故意反向的因子:均值回复市场里动量的历史 IC 恒为 -1。旧实现按 |IC| 加权会给它
        # 最大权重(方向还错着);修复后它的权重必须是 0,反转因子拿满 1。
        panels, dates = _mean_reverting_panels()
        rebal = dates[::5]
        specs = [("momentum", 5, +1), ("reversal", 5, +1)]
        _, weights_log = walk_forward_composite(panels, rebal, specs=specs, min_train=3)
        trained = sorted(weights_log)[5:]
        self.assertGreaterEqual(len(trained), 3)
        for d in trained:
            self.assertEqual(weights_log[d]["momentum"], 0.0, msg=f"{d}: {weights_log[d]}")
            self.assertEqual(weights_log[d]["reversal"], 1.0, msg=f"{d}: {weights_log[d]}")

    def test_min_t_gate_falls_back_to_equal_weight_when_nothing_passes(self):
        # min_t 高到没人能过 → 每期都退回等权(准入门槛只做剔除,不引入新权重)。
        panels, dates = _panels()
        _, weights_log = walk_forward_composite(panels, dates[::3], specs=SPECS, min_train=4, min_t=100.0)
        for d, w in weights_log.items():
            self.assertEqual(set(w.values()), {0.5}, msg=f"{d}: {w}")


class TargetWeightsTest(unittest.TestCase):
    def test_walk_forward_weights_are_valid_long_only_book(self):
        panels, dates = _panels()
        target, _ = walk_forward_weights(panels, dates[::3], specs=SPECS, top_n=3, min_train=4)
        self.assertFalse(target.empty)
        self.assertTrue((target >= 0).all().all())          # 纯多头
        self.assertTrue((target.sum(axis=1) <= 1.0 + 1e-9).all())   # 行和 <= 1
        self.assertTrue((target > 0).sum(axis=1).le(3).all())       # 每期至多 top_n 只


if __name__ == "__main__":
    unittest.main()

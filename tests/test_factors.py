"""单因子计算的单元测试。

覆盖:每个因子的精确数值、成交额为 0 时的除零保护、无前视性质,以及 compute 分发。
此前 src/factors/factors.py 只有经研究流水线的间接覆盖,数学核心没有直接断言。
"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.factors import factors as F


def _frame(values, cols=("A",)):
    idx = pd.date_range("2024-01-01", periods=len(values), freq="D")
    return pd.DataFrame({c: values for c in cols}, index=idx)


class MomentumReversalTest(unittest.TestCase):
    def test_momentum_is_trailing_return_with_leading_nans(self):
        close = _frame([10.0, 11.0, 12.0, 13.0])
        mom = F.momentum(close, window=2)
        # 前 window 行无历史 → NaN;此后为 close[t]/close[t-window]-1。
        self.assertTrue(np.isnan(mom["A"].iloc[0]))
        self.assertTrue(np.isnan(mom["A"].iloc[1]))
        self.assertAlmostEqual(mom["A"].iloc[2], 12.0 / 10.0 - 1.0)
        self.assertAlmostEqual(mom["A"].iloc[3], 13.0 / 11.0 - 1.0)

    def test_reversal_is_exact_negation_of_momentum(self):
        close = _frame([10.0, 11.0, 9.0, 12.0, 8.0])
        pd.testing.assert_frame_equal(
            F.reversal(close, window=2), -F.momentum(close, window=2)
        )


class VolatilityTest(unittest.TestCase):
    def test_constant_returns_give_zero_volatility(self):
        # 恒定 10% 日收益 → 滚动标准差为 0。
        close = _frame([10.0, 11.0, 12.1, 13.31])
        vol = F.volatility(close, window=2)
        self.assertTrue(np.isnan(vol["A"].iloc[0]))
        self.assertTrue(np.isnan(vol["A"].iloc[1]))
        self.assertAlmostEqual(vol["A"].iloc[2], 0.0)
        self.assertAlmostEqual(vol["A"].iloc[3], 0.0)

    def test_volatility_is_nonnegative(self):
        rng = np.random.default_rng(0)
        prices = 100 * np.cumprod(1 + rng.normal(0, 0.02, size=60))
        vol = F.volatility(_frame(list(prices)), window=10)
        self.assertTrue((vol.dropna() >= 0).all().all())


class AmihudTest(unittest.TestCase):
    def test_zero_amount_becomes_nan_not_inf(self):
        close = _frame([10.0, 11.0, 12.1])
        amount = _frame([100.0, 200.0, 0.0])
        illiq = F.amihud_illiq(close, amount, window=1)
        # |ret|/amount,成交额 0 被换成 NaN,绝不产生 inf。
        self.assertTrue(np.isnan(illiq["A"].iloc[0]))
        self.assertAlmostEqual(illiq["A"].iloc[1], 0.1 / 200.0)
        self.assertTrue(np.isnan(illiq["A"].iloc[2]))
        self.assertFalse(np.isinf(illiq.to_numpy()).any())


class MaBiasTest(unittest.TestCase):
    def test_ma_bias_is_close_over_rolling_mean_minus_one(self):
        close = _frame([10.0, 12.0, 14.0])
        bias = F.ma_bias(close, window=2)
        self.assertTrue(np.isnan(bias["A"].iloc[0]))
        self.assertAlmostEqual(bias["A"].iloc[1], 12.0 / 11.0 - 1.0)
        self.assertAlmostEqual(bias["A"].iloc[2], 14.0 / 13.0 - 1.0)


class NoLookAheadTest(unittest.TestCase):
    """无前视:t 时刻的因子值只依赖 t 及之前的数据。

    把序列截断到 t 再算,t 处的值必须与用整段数据算得的一致 —— 这能挡住未来若不慎引入
    居中窗口 / 反向 shift 等前视错误。
    """

    def _assert_no_lookahead(self, fn, close, window):
        full = fn(close, window=window)
        for k in range(window, len(close)):
            truncated = fn(close.iloc[: k + 1], window=window)
            a, b = full["A"].iloc[k], truncated["A"].iloc[k]
            self.assertTrue(
                (np.isnan(a) and np.isnan(b)) or np.isclose(a, b),
                msg=f"{fn.__name__} 在第 {k} 行存在前视:{a} != {b}",
            )

    def test_price_factors_have_no_lookahead(self):
        rng = np.random.default_rng(42)
        prices = 50 * np.cumprod(1 + rng.normal(0, 0.02, size=40))
        close = _frame(list(prices))
        for fn in (F.momentum, F.reversal, F.volatility, F.ma_bias):
            with self.subTest(factor=fn.__name__):
                self._assert_no_lookahead(fn, close, window=5)

    def test_amihud_has_no_lookahead(self):
        # amihud 吃双面板(close+amount),截断时两个面板必须一起截。
        rng = np.random.default_rng(7)
        n, window = 40, 5
        close = _frame(list(50 * np.cumprod(1 + rng.normal(0, 0.02, size=n))))
        amount = _frame(list(np.abs(rng.normal(1e7, 2e6, size=n))))
        full = F.amihud_illiq(close, amount, window=window)
        for k in range(window, n):
            trunc = F.amihud_illiq(close.iloc[: k + 1], amount.iloc[: k + 1], window=window)
            a, b = full["A"].iloc[k], trunc["A"].iloc[k]
            self.assertTrue(
                (np.isnan(a) and np.isnan(b)) or np.isclose(a, b),
                msg=f"amihud_illiq 在第 {k} 行存在前视:{a} != {b}",
            )


class ComputeDispatchTest(unittest.TestCase):
    def setUp(self):
        self.close = _frame([10.0, 11.0, 12.0, 13.0], cols=("A", "B"))
        self.amount = _frame([100.0, 200.0, 300.0, 400.0], cols=("A", "B"))

    def test_compute_matches_direct_call_and_passes_window(self):
        pd.testing.assert_frame_equal(
            F.compute("momentum", {"close": self.close}, window=3),
            F.momentum(self.close, window=3),
        )
        pd.testing.assert_frame_equal(
            F.compute("amihud", {"close": self.close, "amount": self.amount}, window=2),
            F.amihud_illiq(self.close, self.amount, window=2),
        )

    def test_unknown_factor_raises_valueerror(self):
        with self.assertRaises(ValueError):
            F.compute("not_a_factor", {"close": self.close})

    def test_amihud_without_amount_panel_raises_keyerror(self):
        with self.assertRaises(KeyError):
            F.compute("amihud", {"close": self.close})

    def test_registry_and_funcs_stay_in_sync(self):
        # 每个已注册因子都要有实现,反之亦然 —— 防止加因子时漏改一处。
        self.assertEqual(set(F.REGISTRY), set(F._FUNCS))


if __name__ == "__main__":
    unittest.main()

"""单因子检验层(src/factors/evaluate.py)的直接单元测试。

重点锁死几类历史缺陷:
- IC 对齐:因子必须预测【下一期】收益;若与当期收益对齐(off-by-one 前视)必须被抓住。
- 年化口径:periods_per_year = 365.25/日历日中位间隔——月频≈12、周频≈52(旧口径用
  252/日历日会把月频错算成 ~8)。
- 退市/停牌:下一调仓日缺价时按区间内最后可得收盘价计收益,不再整体 dropna 造成幸存者倾斜。
- qcut 掉组:实际组数 < q 的日子跳过并计数,避免多空价差语义漂移。
"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.factors import evaluate as E


def _random_close(n_days=36, n_codes=8, seed=11):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-01", periods=n_days)
    codes = [f"C{i}" for i in range(n_codes)]
    close = pd.DataFrame(
        {c: 20.0 * np.cumprod(1 + rng.normal(0, 0.02, size=n_days)) for c in codes},
        index=dates,
    )
    return close, dates


class IcAlignmentTest(unittest.TestCase):
    """因子 = 下期收益的排名 → IC≈1;因子 = 当期(同期)收益 → IC 明显≠1。"""

    def test_factor_equal_to_next_period_return_gives_ic_one(self):
        close, dates = _random_close()
        rebal = dates[::3]
        fwd = E.forward_returns(close, rebal)
        factor = fwd.copy()          # 完美预知下一期收益
        ic = E.ic_series(factor, fwd)
        self.assertGreaterEqual(len(ic), 5)
        np.testing.assert_allclose(ic.to_numpy(), 1.0, atol=1e-9)

    def test_factor_equal_to_current_period_return_is_not_ic_one(self):
        # 抓 off-by-one 前视:若有人把"截至 d 的收益"当成"预测 d 之后收益"的完美因子,
        # IC 应显著低于 1(随机数据下应在 0 附近)。
        close, dates = _random_close()
        rebal = dates[::3]
        fwd = E.forward_returns(close, rebal)
        lagged = fwd.shift(1).dropna(how="all")   # 行 d 放的是【上一期→d】的收益(当期已实现)
        ic = E.ic_series(lagged, fwd)
        self.assertGreaterEqual(len(ic), 5)
        self.assertLess(float(ic.mean()), 0.5)
        self.assertLess(float(ic.abs().min()), 1.0 - 1e-9)


class AnnualizationTest(unittest.TestCase):
    def test_monthly_index_annualizes_to_about_12(self):
        idx = pd.date_range("2024-01-31", periods=14, freq="ME")   # 月末调仓
        self.assertAlmostEqual(E.periods_per_year(idx), 12.0, delta=0.7)

    def test_weekly_index_annualizes_to_about_52(self):
        idx = pd.date_range("2024-01-05", periods=30, freq="W-FRI")
        self.assertAlmostEqual(E.periods_per_year(idx), 52.18, delta=1.0)

    def test_evaluate_factor_uses_calendar_annualization_for_monthly(self):
        # 月频多空均值 1% → 年化应≈12%(旧口径 252/30≈8.3 会给出 ~8.3%)。
        dates = pd.date_range("2024-01-31", periods=13, freq="ME")
        codes = [f"C{i}" for i in range(10)]
        close = {}
        for j, c in enumerate(codes):
            # 每期收益随因子(=j)线性递增:组间差稳定,长短差 = 0.09-0.00 ... 取数值断言宽松些
            close[c] = [10.0 * (1 + 0.01 * j) ** i for i in range(len(dates))]
        close = pd.DataFrame(close, index=dates)
        factor = pd.DataFrame({c: [float(j)] * len(dates) for j, c in enumerate(codes)}, index=dates)
        rep = E.evaluate_factor(close, factor, list(dates), q=5)["report"]
        ratio = rep["long_short_ann"] / rep["long_short_mean"]
        self.assertAlmostEqual(ratio, 12.0, delta=0.7)


class QuantileReturnsTest(unittest.TestCase):
    def _one_date(self):
        d0, d1 = pd.Timestamp("2026-01-05"), pd.Timestamp("2026-02-05")
        codes = [f"C{i}" for i in range(10)]
        close = pd.DataFrame(
            {c: [10.0, 10.0 * (1 + 0.01 * j)] for j, c in enumerate(codes)}, index=[d0, d1]
        )
        factor = pd.DataFrame({c: [float(j)] for j, c in enumerate(codes)}, index=[d0])
        return close, factor, d0, d1

    def test_quantile_group_means_are_exact(self):
        close, factor, d0, d1 = self._one_date()
        fwd = E.forward_returns(close, [d0, d1])
        qr = E.quantile_returns(factor, fwd, q=5)
        # 因子=j,收益=0.01j → 5 组每组 2 只:组均值 0.005,0.025,...,0.085
        expected = [0.005, 0.025, 0.045, 0.065, 0.085]
        np.testing.assert_allclose(qr.loc[d0].to_numpy(), expected, atol=1e-12)

    def test_monotonicity_and_long_short_report(self):
        close, factor, d0, d1 = self._one_date()
        rep = E.evaluate_factor(close, factor, [d0, d1], q=5)["report"]
        self.assertAlmostEqual(rep["monotonicity"], 1.0)
        self.assertAlmostEqual(rep["long_short_mean"], 0.08)
        self.assertAlmostEqual(rep["long_short_cum"], 0.08)
        self.assertEqual(rep["quantile_skipped_days"], 0)

    def test_day_with_collapsed_bins_is_skipped_and_counted(self):
        d0, d1, d2 = pd.to_datetime(["2026-01-05", "2026-02-05", "2026-03-05"])
        codes = [f"C{i}" for i in range(10)]
        close = pd.DataFrame({c: [10.0, 11.0, 12.0] for c in codes}, index=[d0, d1, d2])
        # d0:因子全相同 → qcut 只剩 1 组 → 跳过;d1:因子各不相同 → 正常 2 组。
        factor = pd.DataFrame(
            {c: [1.0, float(j)] for j, c in enumerate(codes)}, index=[d0, d1]
        )
        fwd = E.forward_returns(close, [d0, d1, d2])
        qr = E.quantile_returns(factor, fwd, q=2)
        self.assertEqual(list(qr.index), [d1])
        self.assertEqual(qr.attrs["n_skipped_days"], 1)


class ForwardReturnsTest(unittest.TestCase):
    def test_rebal_dates_are_sorted_inside(self):
        close, dates = _random_close()
        rebal = list(dates[::4])
        a = E.forward_returns(close, rebal)
        b = E.forward_returns(close, list(reversed(rebal)))
        pd.testing.assert_frame_equal(a, b)

    def test_delisted_stock_uses_last_available_close(self):
        dates = pd.bdate_range("2026-01-05", periods=6)
        # B 在第 4 天(dates[3])之后退市:d1=dates[5] 缺价 → 用 dates[3] 收盘价计收益。
        close = pd.DataFrame(
            {
                "A": [10.0, 10.5, 11.0, 11.5, 12.0, 12.5],
                "B": [20.0, 19.0, 18.0, 16.0, np.nan, np.nan],
                "C": [8.0, np.nan, np.nan, np.nan, np.nan, np.nan],  # 区间内完全无价 → 仍 NaN
            },
            index=dates,
        )
        fwd = E.forward_returns(close, [dates[0], dates[5]])
        self.assertAlmostEqual(fwd.loc[dates[0], "A"], 12.5 / 10.0 - 1.0)
        self.assertAlmostEqual(fwd.loc[dates[0], "B"], 16.0 / 20.0 - 1.0)   # 最后可得收盘价 16
        self.assertTrue(np.isnan(fwd.loc[dates[0], "C"]))
        self.assertEqual(fwd.attrs["n_fallback_last_close"], 1)

    def test_evaluate_factor_reports_fallback_count(self):
        dates = pd.bdate_range("2026-01-05", periods=6)
        codes = [f"C{i}" for i in range(6)]
        data = {c: list(np.linspace(10 + i, 11 + i, 6)) for i, c in enumerate(codes)}
        close = pd.DataFrame(data, index=dates)
        close.loc[dates[4]:, "C0"] = np.nan   # 一只退市
        factor = pd.DataFrame({c: [float(i)] for i, c in enumerate(codes)}, index=[dates[0]])
        rep = E.evaluate_factor(close, factor, [dates[0], dates[5]], q=2)["report"]
        self.assertEqual(rep["n_fallback_last_close"], 1)


if __name__ == "__main__":
    unittest.main()

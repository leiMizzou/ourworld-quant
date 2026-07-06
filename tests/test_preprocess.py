"""因子预处理的单元测试:MAD 去极值、z-score、截面标准化、OLS 中性化。

此前 src/factors/preprocess.py 没有直接单元测试。重点覆盖退化/边界分支(MAD=0、
标准差=0、样本不足)与"中性化确实剥离了暴露"这一核心性质。
"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.factors import preprocess as P

MAD_SCALE = 1.4826


class WinsorizeMadTest(unittest.TestCase):
    def test_clips_outlier_to_mad_bound(self):
        row = pd.Series([1.0, 2.0, 3.0, 4.0, 100.0])
        out = P.winsorize_mad(row, k=3.0)
        med, mad = 3.0, 1.0  # |dev| = [2,1,0,1,97] -> median 1
        hi = med + 3.0 * MAD_SCALE * mad
        self.assertAlmostEqual(out.iloc[4], hi)          # outlier clipped down to the bound
        self.assertEqual(list(out.iloc[:4]), [1.0, 2.0, 3.0, 4.0])  # in-range untouched

    def test_zero_mad_constant_row_unchanged(self):
        row = pd.Series([5.0, 5.0, 5.0, 5.0])
        pd.testing.assert_series_equal(P.winsorize_mad(row), row)

    def test_zero_mad_falls_back_to_quantile_clipping(self):
        # 过半数值相同 → MAD=0,但孤立极端值仍要被压掉:退化为 1%/99% 分位截断。
        row = pd.Series([5.0] * 200 + [100.0])
        out = P.winsorize_mad(row, k=3.0)
        self.assertAlmostEqual(out.iloc[-1], row.quantile(0.99))
        self.assertLess(out.iloc[-1], 100.0)
        self.assertTrue((out.iloc[:200] == 5.0).all())

    def test_all_nan_row_survives_zero_mad_path(self):
        row = pd.Series([np.nan, np.nan, np.nan])
        pd.testing.assert_series_equal(P.winsorize_mad(row), row)

    def test_symmetric_clipping_on_low_outlier(self):
        row = pd.Series([-100.0, 1.0, 2.0, 3.0, 4.0])
        out = P.winsorize_mad(row, k=3.0)
        med, mad = 2.0, 1.0
        lo = med - 3.0 * MAD_SCALE * mad
        self.assertAlmostEqual(out.iloc[0], lo)


class ZScoreTest(unittest.TestCase):
    def test_standardizes_to_zero_mean_unit_std(self):
        row = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
        out = P.zscore(row)
        self.assertAlmostEqual(out.mean(), 0.0, places=12)
        self.assertAlmostEqual(out.std(ddof=1), 1.0, places=12)

    def test_zero_std_returns_all_zeros(self):
        row = pd.Series([3.0, 3.0, 3.0])
        out = P.zscore(row)
        self.assertTrue((out == 0.0).all())

    def test_single_element_nan_std_returns_zero(self):
        # 单元素 std(ddof=1)=NaN,应返回 0 而不是 NaN。
        out = P.zscore(pd.Series([5.0]))
        self.assertTrue((out == 0.0).all())


class StandardizeTest(unittest.TestCase):
    def test_preserves_shape_index_columns_and_nan_positions(self):
        idx = pd.date_range("2024-01-01", periods=2, freq="D")
        factor = pd.DataFrame(
            [[1.0, 2.0, 3.0, 4.0, 5.0], [10.0, np.nan, 30.0, 40.0, 50.0]],
            index=idx,
            columns=list("ABCDE"),
        )
        out = P.standardize(factor)
        self.assertEqual(out.shape, factor.shape)
        self.assertTrue(out.index.equals(factor.index))
        self.assertTrue(out.columns.equals(factor.columns))
        # 输入的 NaN 位置在输出里仍是 NaN(reindex 回原列)。
        self.assertTrue(np.isnan(out.loc[idx[1], "B"]))

    def test_each_cross_section_is_standardized(self):
        idx = pd.date_range("2024-01-01", periods=2, freq="D")
        factor = pd.DataFrame(
            [[1.0, 2.0, 3.0, 4.0, 5.0], [10.0, np.nan, 30.0, 40.0, 50.0]],
            index=idx,
            columns=list("ABCDE"),
        )
        out = P.standardize(factor)
        for d in idx:
            vals = out.loc[d].dropna()
            self.assertAlmostEqual(vals.mean(), 0.0, places=9)
            self.assertAlmostEqual(vals.std(ddof=1), 1.0, places=9)


class NeutralizeTest(unittest.TestCase):
    def _dates(self, n=1):
        return pd.date_range("2024-01-01", periods=n, freq="D")

    def test_empty_exposures_is_identity(self):
        idx = self._dates(1)
        factor = pd.DataFrame([[1.0, 2.0, 3.0]], index=idx, columns=list("ABC"))
        pd.testing.assert_frame_equal(P.neutralize(factor, {}), factor)

    def test_residual_removes_linear_exposure(self):
        idx = self._dates(1)
        cols = list("ABCDE")
        mktcap = pd.DataFrame([[1.0, 2.0, 3.0, 4.0, 5.0]], index=idx, columns=cols)
        # factor 与 mktcap 完全线性相关 → 中性化后残差应≈0。
        factor = 2.0 * mktcap + 5.0
        out = P.neutralize(factor, {"mktcap": mktcap})
        np.testing.assert_allclose(out.loc[idx[0]].to_numpy(dtype=float), 0.0, atol=1e-9)

    def test_residual_is_orthogonal_to_exposure(self):
        idx = self._dates(1)
        cols = list("ABCDE")
        mktcap = pd.DataFrame([[1.0, 2.0, 3.0, 4.0, 5.0]], index=idx, columns=cols)
        factor = pd.DataFrame([[3.0, 1.0, 4.0, 1.0, 5.0]], index=idx, columns=cols)
        out = P.neutralize(factor, {"mktcap": mktcap})
        resid = out.loc[idx[0]].to_numpy(dtype=float)
        expo = mktcap.loc[idx[0]].to_numpy(dtype=float)
        # OLS 残差与回归自变量截面相关性≈0。
        self.assertAlmostEqual(float(np.corrcoef(resid, expo)[0, 1]), 0.0, places=9)

    def test_insufficient_points_falls_back_to_raw_factor(self):
        idx = self._dates(1)
        cols = list("ABCDE")
        mktcap = pd.DataFrame([[1.0, 2.0, 3.0, 4.0, 5.0]], index=idx, columns=cols)
        # 只有 2 个非空点 < len(names)+2=3 → 该日直接返回原始因子,不做回归。
        factor = pd.DataFrame([[1.0, 2.0, np.nan, np.nan, np.nan]], index=idx, columns=cols)
        out = P.neutralize(factor, {"mktcap": mktcap})
        pd.testing.assert_series_equal(
            out.loc[idx[0]], factor.loc[idx[0]], check_names=False
        )


if __name__ == "__main__":
    unittest.main()

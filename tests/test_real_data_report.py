from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from src.app import db
from src.research import real_data_report
from src.research.real_data_report import bonferroni_threshold, build_preview_payload, write_report


class RealDataReportTest(unittest.TestCase):
    def test_unadjusted_research_is_rejected_by_default(self):
        stderr = io.StringIO()

        with redirect_stderr(stderr):
            status = real_data_report.main(["--adjust", "none"])

        self.assertEqual(status, 2)
        self.assertIn("--adjust none", stderr.getvalue())

    def test_strict_representative_codes_rejects_tiny_adjusted_universe(self):
        dates = pd.bdate_range("2026-01-01", periods=5)
        close = pd.DataFrame(
            {
                "000001.SZ": [10, 11, 12, 13, 14],
                "600000.SH": [8, 8.1, 8.2, 8.3, 8.4],
                "300001.SZ": [20, 20.1, 20.2, 20.3, 20.4],
            },
            index=dates,
        )
        panels = {"close": close}
        long_panel = pd.DataFrame()
        stderr = io.StringIO()

        with patch("src.research.real_data_report.load_panels", return_value=(panels, long_panel)):
            with redirect_stderr(stderr):
                status = real_data_report.main(
                    [
                        "--adjust",
                        "hfq",
                        "--min-representative-codes",
                        "30",
                        "--strict-representative-codes",
                    ]
                )

        self.assertEqual(status, 2)
        self.assertIn("样本过小", stderr.getvalue())
        self.assertIn("仅加载到 3 只标的", stderr.getvalue())

    def test_predictions_are_limited_to_app_tradeable_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_path = Path(tmp) / "app.sqlite"
            con = db.bootstrap(app_path)
            try:
                con.execute("DELETE FROM market_prices")
                con.executemany(
                    """
                    INSERT INTO market_prices(code, name, price, prev_close, source, as_of)
                    VALUES (?, ?, 10, 9.8, 'csv', date('now'))
                    """,
                    [
                        ("000001.SZ", "平安银行"),
                        ("000002.SZ", "万科A"),
                    ],
                )
                con.commit()
            finally:
                con.close()

            pred = pd.DataFrame(
                [
                    {"code": "920001.SH", "prediction": 0.10},
                    {"code": "000001.SZ", "prediction": 0.05},
                    {"code": "600000.SH", "prediction": 0.04},
                    {"code": "000002.SZ", "prediction": 0.03},
                ]
            )

            eligible = real_data_report.app_tradeable_codes(app_path)
            filtered = real_data_report.filter_predictions_for_app_market(pred, eligible, top_n=2)

        self.assertEqual(list(filtered["code"]), ["000001.SZ", "000002.SZ"])


class MultipleTestingAndDisclosureTest(unittest.TestCase):
    def test_bonferroni_threshold_for_five_factors_is_about_2_58(self):
        self.assertAlmostEqual(bonferroni_threshold(5), 2.5758, places=3)
        self.assertAlmostEqual(bonferroni_threshold(1), 1.9600, places=3)

    def test_report_renders_bonferroni_footnote_and_in_sample_note(self):
        factors = [
            {
                "factor": "momentum_60", "ic_mean": 0.02, "icir": 0.3, "t_stat": 3.1,
                "ic_pos_rate": 0.6, "n_periods": 24, "long_short_ann": 0.1, "monotonicity": 1.0,
                "n_tests": 5, "bonferroni_threshold": 2.58, "bonferroni_significant": True,
            },
            {
                "factor": "reversal_20", "ic_mean": 0.01, "icir": 0.2, "t_stat": 2.1,
                "ic_pos_rate": 0.55, "n_periods": 24, "long_short_ann": 0.05, "monotonicity": 0.8,
                "n_tests": 5, "bonferroni_threshold": 2.58, "bonferroni_significant": False,
            },
        ]
        bt = {
            "factor_weights": {}, "n_rebalance": 3, "metrics": {}, "survivorship": {},
            "benchmark": {},
            "in_sample_note": "回测窗口与因子选择窗口重叠(DEFAULT_SPECS 为全窗选定),绝对绩效属样本内展示,不能当作可复现的样本外结论。",
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.md"
            write_report(
                out,
                source_df=pd.DataFrame(),
                app_df=pd.DataFrame(),
                probes=[],
                quality={},
                factors=factors,
                model={"error": "回归样本不足"},
                predictions=pd.DataFrame(),
                bt=bt,
                app_db_path=Path(tmp) / "app.sqlite",
                survivorship={"error": "无数据"},
            )
            text = out.read_text(encoding="utf-8")
        # 多重检验脚注 + 逐行 Bonferroni 标注
        self.assertIn("Bonferroni", text)
        self.assertIn("N=2", text)          # 检验族大小 = 因子数
        self.assertIn("| Bonf |", text)
        self.assertIn("| 过 |", text)
        self.assertIn("| 未过 |", text)
        # 回测窗口与因子选择窗口重叠的样本内标注
        self.assertIn("样本内", text)
        self.assertIn("因子选择窗口重叠", text)

    def test_preview_payload_discloses_unadjusted_price_basis(self):
        dates = pd.bdate_range("2026-01-05", periods=10)
        codes = ["000001.SZ", "600000.SH", "300001.SZ"]
        close = pd.DataFrame({c: [10.0 + i * 0.1 for i in range(len(dates))] for c in codes}, index=dates)
        amount = pd.DataFrame({c: [1e7] * len(dates) for c in codes}, index=dates)
        payload = build_preview_payload({"close": close, "amount": amount}, pd.DataFrame(), top_n=3, freq="M")
        self.assertEqual(payload["price_basis"], "none")
        self.assertTrue(any("不复权" in n for n in payload["notes"]))
        self.assertTrue(any("仅供演示" in n for n in payload["notes"]))
        self.assertTrue(any("同一不复权口径" in n for n in payload["notes"]))


if __name__ == "__main__":
    unittest.main()

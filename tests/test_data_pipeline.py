from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from src.data import config, pipeline, storage


def _bar_row(code, date, close=10.0, adjust="hfq"):
    return {
        "code": code, "date": date, "open": close, "high": close, "low": close,
        "close": close, "volume": 100, "amount": 1000, "adjust": adjust, "source": "fake",
    }


def _bars_df(code, dates, close=10.0, adjust="hfq"):
    return pd.DataFrame([_bar_row(code, d, close=close, adjust=adjust) for d in dates])


class FakeSource:
    """注入用假数据源:记录每次调用的 (code, start, adjust),可指定失败代码。"""

    def __init__(self, frames=None, fail_codes=()):
        self.frames = frames or {}
        self.fail_codes = set(fail_codes)
        self.calls = []
        self.closed = False

    def get_daily_bars(self, code, start, end=None, adjust="hfq"):
        self.calls.append((code, start, adjust))
        if code in self.fail_codes:
            raise RuntimeError("fake source boom")
        df = self.frames.get(code)
        if df is None:
            return pd.DataFrame(columns=[
                "code", "date", "open", "high", "low", "close",
                "volume", "amount", "adjust", "source",
            ])
        return df.copy()

    def get_stock_list(self):  # pragma: no cover - 接口占位
        raise NotImplementedError

    def close(self):
        self.closed = True


class SyncDailyTest(unittest.TestCase):
    def _run(self, tmp, fake, codes, **kwargs):
        with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
            with patch.object(pipeline, "get_source", return_value=fake):
                return pipeline.sync_daily(codes, **kwargs)

    def test_incremental_restart_refetches_last_day_for_self_heal(self):
        """增量起点应为库内最后一天本身(而非 +1),覆盖盘中残缺 K 线。"""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                # 最后一天 2026-01-06 是盘中残缺行:close=9(真实应为 10)
                storage.upsert_bars(_bars_df("000001.SZ", ["2026-01-05"], close=8))
                storage.upsert_bars(_bars_df("000001.SZ", ["2026-01-06"], close=9))
            fake = FakeSource(frames={"000001.SZ": _bars_df("000001.SZ", ["2026-01-06", "2026-01-07"], close=10)})
            stats = self._run(tmp, fake, ["000001.SZ"], adjust="hfq", incremental=True)
            self.assertEqual(fake.calls, [("000001.SZ", "20260106", "hfq")])
            self.assertEqual(stats["ok"], 1)
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                df = storage.load_bars("000001.SZ", adjust="hfq")
        # 最后一天被 REPLACE 自愈为 10;更早的 8 保留
        self.assertEqual(df.set_index(df["date"].dt.strftime("%Y-%m-%d"))["close"].to_dict(),
                         {"2026-01-05": 8.0, "2026-01-06": 10.0, "2026-01-07": 10.0})

    def test_qfq_forces_full_refetch_and_deletes_stale_rows(self):
        """qfq 增量会混杂复权基准:必须强制全量,且先删旧 qfq 行。"""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                storage.upsert_bars(_bars_df("000001.SZ", ["2026-01-05", "2026-01-06"], close=20, adjust="qfq"))
                # 同一股票的 hfq 行不应被 qfq 全量误删
                storage.upsert_bars(_bars_df("000001.SZ", ["2026-01-05"], close=30, adjust="hfq"))
            fake = FakeSource(frames={"000001.SZ": _bars_df("000001.SZ", ["2026-01-06"], close=5, adjust="qfq")})
            self._run(tmp, fake, ["000001.SZ"], adjust="qfq", incremental=True, start="20200101")
            # 全量:起点应为 --start 而非库内最后一天
            self.assertEqual(fake.calls, [("000001.SZ", "20200101", "qfq")])
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                qfq = storage.load_bars("000001.SZ", adjust="qfq")
                hfq = storage.load_bars("000001.SZ", adjust="hfq")
        # 旧基准的 2026-01-05 qfq 行已删除,只剩新全量结果
        self.assertEqual(len(qfq), 1)
        self.assertEqual(qfq["close"].iloc[0], 5.0)
        self.assertEqual(len(hfq), 1)  # hfq 不受影响

    def test_single_code_failure_does_not_abort_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeSource(
                frames={"600000.SH": _bars_df("600000.SH", ["2026-01-05"])},
                fail_codes={"000001.SZ"},
            )
            stats = self._run(tmp, fake, ["000001.SZ", "600000.SH"], adjust="hfq", incremental=True)
        self.assertEqual(stats["fail"], 1)
        self.assertEqual(stats["ok"], 1)
        self.assertGreater(stats["rows"], 0)
        self.assertTrue(fake.closed)

    def test_up_to_date_code_counted_as_skipped_not_ok(self):
        today = pd.Timestamp.now(tz="Asia/Shanghai").strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                storage.upsert_bars(_bars_df("000001.SZ", [today]))
            fake = FakeSource()
            stats = self._run(tmp, fake, ["000001.SZ"], adjust="hfq", incremental=True)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["ok"], 0)
        self.assertEqual(fake.calls, [])  # 已最新,不应再打数据源

    def test_bare_code_is_normalized_so_incremental_hits_db(self):
        """裸代码 000001 应规范化为 000001.SZ,增量才能命中库内记录。"""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                storage.upsert_bars(_bars_df("000001.SZ", ["2026-01-06"]))
            fake = FakeSource(frames={"000001.SZ": _bars_df("000001.SZ", ["2026-01-06"])})
            self._run(tmp, fake, ["000001", "000001.SZ"], adjust="hfq",
                      incremental=True, start="20200101")
        # 去重后只剩一只,且增量起点=库内最后一天(说明规范化后命中)
        self.assertEqual(fake.calls, [("000001.SZ", "20260106", "hfq")])


class UpsertBarsTest(unittest.TestCase):
    def test_upsert_is_idempotent_and_dedups_batch_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                dup = pd.DataFrame([
                    _bar_row("000001.SZ", "2026-01-05", close=9),
                    _bar_row("000001.SZ", "2026-01-05", close=10),  # 批内同主键
                ])
                storage.upsert_bars(dup)  # 不应抛 ConstraintError
                storage.upsert_bars(dup)  # 幂等:重复跑不翻倍
                df = storage.load_bars("000001.SZ", adjust="hfq")
        self.assertEqual(len(df), 1)
        self.assertEqual(df["close"].iloc[0], 10.0)  # keep="last"

    def test_latest_dates_bulk_matches_single_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                storage.upsert_bars(_bars_df("000001.SZ", ["2026-01-05", "2026-01-06"]))
                storage.upsert_bars(_bars_df("600000.SH", ["2026-01-04"]))
                ranges = storage.latest_dates("hfq")
                self.assertEqual(set(ranges), {"000001.SZ", "600000.SH"})
                self.assertEqual(str(ranges["000001.SZ"][1]), str(storage.latest_date("000001.SZ", "hfq")))
                self.assertEqual(str(ranges["000001.SZ"][0]), "2026-01-05")
                self.assertEqual(storage.latest_dates("qfq"), {})


class DataPipelineTest(unittest.TestCase):
    def test_latest_date_returns_none_for_missing_adjust_without_duckdb_aggregate_bug(self):
        stock_basic = pd.DataFrame(
            [("600532.SH", "测试股票", "", "", "L", "test")],
            columns=["code", "name", "list_date", "delist_date", "status", "source"],
        )
        bars = pd.DataFrame(
            [
                {
                    "code": "600532.SH",
                    "date": "2026-01-02",
                    "open": 10,
                    "high": 10,
                    "low": 10,
                    "close": 10,
                    "volume": 1000,
                    "amount": 10000,
                    "adjust": "none",
                    "source": "test",
                }
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                storage.upsert_stock_basic(stock_basic)
                storage.upsert_bars(bars)

                self.assertIsNone(storage.latest_date("600532.SH", "hfq"))
                self.assertEqual(str(storage.latest_date("600532.SH", "none")), "2026-01-02")

    def test_representative_universe_avoids_code_prefix_limit_bias(self):
        stock_basic = pd.DataFrame(
            [
                ("000001.SZ", "深主 1", "", "", "L", "test"),
                ("000002.SZ", "深主 2", "", "", "L", "test"),
                ("300001.SZ", "创业 1", "", "", "L", "test"),
                ("300002.SZ", "创业 2", "", "", "L", "test"),
                ("600000.SH", "沪主 1", "", "", "L", "test"),
                ("600001.SH", "沪主 2", "", "", "L", "test"),
                ("688001.SH", "科创 1", "", "", "L", "test"),
                ("688002.SH", "科创 2", "", "", "L", "test"),
                ("430047.BJ", "北交 1", "", "", "L", "test"),
                ("830001.BJ", "北交 2", "", "", "L", "test"),
                ("000003.SZ", "退深", "", "", "D", "test"),
                ("600002.SH", "退沪", "", "", "D", "test"),
            ],
            columns=["code", "name", "list_date", "delist_date", "status", "source"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "DB_PATH", Path(tmp) / "market.duckdb"):
                storage.init_db()
                storage.upsert_stock_basic(stock_basic)

                ordered = pipeline.codes_from_db(limit=4, status="L", universe_mode="ordered")
                representative = pipeline.codes_from_db(limit=7, status="all", universe_mode="representative")

        self.assertEqual(ordered, ["000001.SZ", "000002.SZ", "300001.SZ", "300002.SZ"])
        self.assertEqual(len(representative), 7)
        self.assertTrue(any(code.endswith(".BJ") for code in representative))
        self.assertTrue(any(code.startswith("688") for code in representative))
        self.assertTrue(any(code in {"000003.SZ", "600002.SH"} for code in representative))
        self.assertFalse(all(code.startswith(("000", "300")) for code in representative))

    def test_codes_from_csv_normalizes_and_deduplicates_prediction_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "predictions.csv"
            path.write_text(
                "date,code,score\n"
                "2026-01-03,000001.sz,0.2\n"
                "2026-01-03,000001.SZ,0.1\n"
                "2026-01-03,600000.SH,0.3\n",
                encoding="utf-8",
            )

            codes = pipeline.codes_from_csv(path)

        self.assertEqual(codes, ["000001.SZ", "600000.SH"])


if __name__ == "__main__":
    unittest.main()

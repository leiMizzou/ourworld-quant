from __future__ import annotations

import unittest
from unittest.mock import patch

import pandas as pd

from src.data import config
from src.data.sources.akshare_source import AkShareSource


class _AkStub:
    """假 akshare 模块:只实现 stock_zh_a_hist,记录调用参数。"""

    def __init__(self, frame):
        self.frame = frame
        self.calls = []

    def stock_zh_a_hist(self, **kwargs):
        self.calls.append(kwargs)
        return self.frame.copy()


def _make_source(frame) -> tuple[AkShareSource, _AkStub]:
    src = object.__new__(AkShareSource)  # 绕过 __init__ 的 import akshare
    stub = _AkStub(frame)
    src._ak = stub
    return src, stub


_CN_FRAME = pd.DataFrame(
    {
        "日期": ["2024-01-02", "2024-01-03"],
        "开盘": [10.0, 10.5],
        "收盘": [10.5, 11.0],
        "最高": [10.6, 11.1],
        "最低": [9.9, 10.4],
        "成交量": [1234, 2345],   # 单位:手
        "成交额": [1.3e7, 2.5e7],  # 单位:元
    }
)


class AkShareSourceTest(unittest.TestCase):
    def test_chinese_columns_mapped_and_volume_converted_to_shares(self):
        src, stub = _make_source(_CN_FRAME)
        with patch.object(config, "REQUEST_SLEEP", 0):
            df = src.get_daily_bars("000001", start="20240101", adjust="hfq")
        self.assertEqual(
            list(df.columns),
            ["code", "date", "open", "high", "low", "close", "volume", "amount", "adjust", "source"],
        )
        self.assertEqual(df["code"].iloc[0], "000001.SZ")  # 裸代码规范化
        self.assertEqual(df["adjust"].iloc[0], "hfq")
        self.assertEqual(df["close"].iloc[0], 10.5)
        self.assertEqual(df["volume"].iloc[0], 123400)  # 手 → 股 ×100
        self.assertEqual(df["amount"].iloc[1], 2.5e7)
        # 传给 akshare 的是 6 位裸代码与映射后的 adjust
        self.assertEqual(stub.calls[0]["symbol"], "000001")
        self.assertEqual(stub.calls[0]["adjust"], "hfq")

    def test_none_adjust_maps_to_empty_string_for_akshare(self):
        src, stub = _make_source(_CN_FRAME)
        with patch.object(config, "REQUEST_SLEEP", 0):
            df = src.get_daily_bars("600000.SH", start="20240101", adjust="none")
        self.assertEqual(stub.calls[0]["adjust"], "")  # akshare 的不复权是空串
        self.assertEqual(df["adjust"].iloc[0], "none")  # 但落库标签保持标准口径

    def test_invalid_adjust_raises_instead_of_silently_mapping(self):
        src, stub = _make_source(_CN_FRAME)
        with self.assertRaises(ValueError):
            src.get_daily_bars("000001.SZ", start="20240101", adjust="pre")
        self.assertEqual(stub.calls, [])  # 未打到底层接口


if __name__ == "__main__":
    unittest.main()

"""清洗与质检。回测可信度的第一道关:类型、排序、去重、停牌缺口、涨跌停标记。"""
from __future__ import annotations

import pandas as pd

from .sources.base import BAR_COLUMNS

_NUMERIC = ["open", "high", "low", "close", "volume", "amount"]
_OHLC = ["open", "high", "low", "close"]


def ohlc_inconsistent(df: pd.DataFrame) -> pd.Series:
    """标记 OHLC 关系不成立的行(按行返回布尔 Series,index 对齐 df)。

    规则:最高价必须 ≥ 最低价,且开盘/收盘价必须落在 [low, high] 区间内。只在相关价格
    都存在时判定 —— 停牌等 OHLC 缺失的行不会被误判为异常。
    """
    if df is None or df.empty or not all(c in df.columns for c in _OHLC):
        return pd.Series(False, index=df.index if df is not None else None, dtype=bool)
    o, h, low, c = (pd.to_numeric(df[x], errors="coerce") for x in _OHLC)
    have_hl = h.notna() & low.notna()
    bad = have_hl & (h < low)
    for price in (o, c):
        bad = bad | (have_hl & price.notna() & ((price > h) | (price < low)))
    return bad.fillna(False)


def standardize_bars(df: pd.DataFrame, drop_invalid_ohlc: bool = False) -> pd.DataFrame:
    """统一类型、排序、去重、剔除无效行(价格<=0 或缺失)。

    drop_invalid_ohlc=True 时,额外剔除 OHLC 关系不成立(如 high<low)的物理不可能行;
    默认关闭以保持既有回测/研究数据不变,只在需要更严格清洗时开启。
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=BAR_COLUMNS)
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in _NUMERIC:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["date", "close"])
    df = df[df["close"] > 0]                     # 剔除异常价
    if drop_invalid_ohlc:
        df = df[~ohlc_inconsistent(df)]
    df = df.drop_duplicates(["code", "date", "adjust"], keep="last")
    df = df.sort_values(["code", "date"]).reset_index(drop=True)
    return df[BAR_COLUMNS]


def add_flags(df: pd.DataFrame, limit_threshold: float = 0.095, susp_gap_days: int = 7) -> pd.DataFrame:
    """给【单只股票】的日线加派生标记(回测里很关键):
    - prev_close / ret:昨收与日收益
    - limit_hit:近似涨跌停(|ret|>=阈值)。注意:主板≈10%、创业板/科创板≈20%、ST≈5%,
      这里用统一阈值做*近似*标记,精确判定需结合板块与 ST 状态。
    - susp_gap:与上一根的自然日间隔过大(疑似停牌复牌)。
    """
    if df.empty:
        return df.assign(prev_close=pd.NA, ret=pd.NA, limit_hit=False, susp_gap=False, ohlc_bad=False)
    df = df.sort_values("date").copy()
    df["prev_close"] = df["close"].shift(1)
    df["ret"] = df["close"] / df["prev_close"] - 1
    df["limit_hit"] = df["ret"].abs() >= limit_threshold
    gap = df["date"].diff().dt.days
    df["susp_gap"] = gap > susp_gap_days
    df["ohlc_bad"] = ohlc_inconsistent(df).to_numpy()
    return df


def quality_report(df: pd.DataFrame) -> dict:
    """快速体检:行数、日期范围、重复、缺失、非正价格、负收益异常等。"""
    if df is None or df.empty:
        return {"rows": 0}
    vol = pd.to_numeric(df["volume"], errors="coerce") if "volume" in df else None
    amt = pd.to_numeric(df["amount"], errors="coerce") if "amount" in df else None
    rep = {
        "rows": int(len(df)),
        "codes": int(df["code"].nunique()) if "code" in df else 1,
        "date_min": str(pd.to_datetime(df["date"]).min().date()),
        "date_max": str(pd.to_datetime(df["date"]).max().date()),
        "dup_rows": int(df.duplicated(["code", "date", "adjust"]).sum()) if "adjust" in df else int(df.duplicated(["code", "date"]).sum()),
        "null_close": int(df["close"].isna().sum()),
        "nonpos_close": int((pd.to_numeric(df["close"], errors="coerce") <= 0).sum()),
        "ohlc_inconsistent": int(ohlc_inconsistent(df).sum()),
        "nonpos_volume": int((vol <= 0).sum()) if vol is not None else 0,
        "nonpos_amount": int((amt <= 0).sum()) if amt is not None else 0,
    }
    return rep

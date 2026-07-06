"""单因子检验:前向收益对齐、IC 序列、ICIR/t 值、分层回测、多空组合。

无前视:因子在调仓日 d 用截至 d 的数据算出,前向收益是 d→下一个调仓日。
年化口径:periods_per_year = 365.25 / 调仓日历日中位间隔(月频≈12、周频≈52),
不用交易日常数除日历日间隔(那会把月频错算成 ~8)。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# 与 backtest.metrics 同口径的年交易日数(A 股约 243)。此处仅作参考常数保留,
# 年化统一用日历日:365.25 / 调仓间隔中位数。
TRADING_DAYS = 243
CALENDAR_DAYS_PER_YEAR = 365.25


def forward_returns(close: pd.DataFrame, rebal_dates) -> pd.DataFrame:
    """每个调仓日到下一个调仓日的收益。index=rebal_dates[:-1], columns=code。

    - rebal_dates 在函数内排序,乱序输入不改变结果。
    - 退市/长期停牌:d1 缺收盘价时,回退用 (d0, d1] 区间内该股最后可得收盘价计算收益
      (与回测端"退市按最后收盘价强制平仓"口径一致),避免 dropna 造成幸存者倾斜;
      区间内完全无价则仍为 NaN。回退观测数记录在返回值 attrs["n_fallback_last_close"]。
    """
    rd = sorted(d for d in pd.to_datetime(list(rebal_dates)) if d in close.index)
    rows: dict = {}
    n_fallback = 0
    for d0, d1 in zip(rd[:-1], rd[1:]):
        start_px = close.loc[d0]
        end_px = close.loc[d1].copy()
        missing = end_px.isna() & start_px.notna()
        if missing.any():
            window = close.loc[(close.index > d0) & (close.index <= d1), missing[missing].index]
            if len(window):
                last_px = window.ffill().iloc[-1].dropna()   # 区间内最后可得收盘价
                end_px.loc[last_px.index] = last_px
                n_fallback += int(len(last_px))
        rows[d0] = end_px / start_px - 1.0
    out = pd.DataFrame(rows).T
    out.attrs["n_fallback_last_close"] = n_fallback
    return out


def _avg_period_days(index) -> float:
    """调仓间隔的日历日中位数(月频≈30、周频≈7)。"""
    idx = pd.DatetimeIndex(sorted(index))
    if len(idx) < 2:
        return 21.0
    return float(np.median(np.diff(idx.values).astype("timedelta64[D]").astype(int)))


def periods_per_year(index) -> float:
    """按调仓索引推断的年化期数:365.25 / 日历日中位间隔(月频≈12、周频≈52)。"""
    return CALENDAR_DAYS_PER_YEAR / _avg_period_days(index)


def ic_series(factor_s: pd.DataFrame, fwd_ret: pd.DataFrame, method: str = "spearman") -> pd.Series:
    """逐调仓日的截面 IC(默认 Spearman 秩相关 = RankIC)。"""
    common = factor_s.index.intersection(fwd_ret.index)
    ics = {}
    for d in common:
        df = pd.concat([factor_s.loc[d].rename("f"), fwd_ret.loc[d].rename("r")], axis=1).dropna()
        if len(df) >= 5:
            f, r = (df["f"].rank(), df["r"].rank()) if method == "spearman" else (df["f"], df["r"])
            ics[d] = f.corr(r)   # 秩相关 = 对排名做 Pearson,免 scipy 依赖
    return pd.Series(ics).sort_index()


def summarize_ic(ic: pd.Series) -> dict:
    ic = ic.dropna()
    n = len(ic)
    if n < 2:
        return {"n_periods": n}
    mean, std = ic.mean(), ic.std()
    icir = mean / std if std > 0 else np.nan
    return {
        "ic_mean": round(float(mean), 4),
        "ic_std": round(float(std), 4),
        "icir": round(float(icir), 3),
        "t_stat": round(float(icir * np.sqrt(n)), 2),
        "ic_pos_rate": round(float((ic > 0).mean()), 3),
        "n_periods": int(n),
    }


def quantile_returns(factor_s: pd.DataFrame, fwd_ret: pd.DataFrame, q: int = 5) -> pd.DataFrame:
    """每个调仓日按因子分 q 组,算各组前向收益均值。返回 date×group。

    某日因子重复值过多导致实际组数 < q 时,跳过该日(不计入结果),避免"最高组-最低组"
    在不同日子里语义漂移;被跳过的天数记录在返回值 attrs["n_skipped_days"]。
    """
    common = factor_s.index.intersection(fwd_ret.index)
    rows = {}
    n_skipped = 0
    for d in common:
        df = pd.concat([factor_s.loc[d].rename("f"), fwd_ret.loc[d].rename("r")], axis=1).dropna()
        if len(df) < q * 2:
            continue
        try:
            df["g"] = pd.qcut(df["f"], q, labels=False, duplicates="drop")
        except ValueError:
            n_skipped += 1
            continue
        if df["g"].nunique() < q:      # 掉组:该日分层与其它日不可比,跳过
            n_skipped += 1
            continue
        rows[d] = df.groupby("g")["r"].mean()
    out = pd.DataFrame(rows).T.sort_index()
    out.attrs["n_skipped_days"] = n_skipped
    return out


def evaluate_factor(close: pd.DataFrame, factor: pd.DataFrame, rebal_dates,
                    q: int = 5, method: str = "spearman") -> dict:
    """完整单因子检验,返回 {report, ic_series, quantile_returns}。

    report 附加计数:n_fallback_last_close(退市/停牌回退按最后收盘价计收益的观测数)、
    quantile_skipped_days(qcut 掉组被跳过的调仓日数)。long_short_cum 为多空价差按
    复利累积(NaN 期跳过),仅供展示,不代表可交易组合净值。
    """
    fwd = forward_returns(close, rebal_dates)
    fs = factor.loc[factor.index.intersection(fwd.index)]
    ic = ic_series(fs, fwd, method)
    report = {"ic": summarize_ic(ic)}
    report["n_fallback_last_close"] = int(fwd.attrs.get("n_fallback_last_close", 0))

    qr = quantile_returns(fs, fwd, q)
    report["quantile_skipped_days"] = int(qr.attrs.get("n_skipped_days", 0))
    if not qr.empty:
        qmean = qr.mean().sort_index()
        report["quantile_mean_return"] = {int(k): round(float(v), 4) for k, v in qmean.items()}
        ls = qr[qr.columns.max()] - qr[qr.columns.min()]      # 最高组 - 最低组
        ppy = periods_per_year(qr.index)
        report["long_short_mean"] = round(float(ls.mean()), 4)
        report["long_short_ann"] = round(float(ls.mean() * ppy), 4)
        # 多空价差按复利累积,NaN 期跳过,仅供展示(非可交易净值)。
        report["long_short_cum"] = round(float((1 + ls).prod() - 1.0), 4)
        # 单调性:分位顺序 与 各组平均收益 的秩相关(免 scipy)
        report["monotonicity"] = round(
            float(pd.Series(qmean.values).rank().corr(pd.Series(range(len(qmean))))), 3)
    return {"report": report, "ic_series": ic, "quantile_returns": qr}

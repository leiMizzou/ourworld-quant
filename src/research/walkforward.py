"""无前视的滚动 IC 加权多因子合成(walk-forward)。

multifactor.composite_score(ic_weight=True) 用【全样本】IC 加权 —— 有前视,只能当演示。
本模块在每个调仓日 d,只用【截至 d 已完成】的调仓期 IC 做扩张窗加权:某因子的权重 ∝
max(历史(方向调整后)IC 均值, 0)——历史 IC 为负的因子权重置零,不会因 |IC| 大反而拿到
大权重;全部为零或样本不足 min_train 时退回等权。因此在 d 时刻的合成分只依赖 d 及之前
的数据。

如实说明修复范围:本模块仅把【权重】改为逐期只用过去;【因子池】(specs,默认
DEFAULT_SPECS)仍是在全窗证据上挑选的,这部分数据窥探并未消除——用默认因子池回测的
绝对绩效仍属样本内展示。可选的逐期因子准入(min_t:历史 IC 均值 t 值低于阈值则该期
剔除)默认不启用。默认合成/报告行为不变:本模块是可选构件,未接入 multifactor.run。
"""
from __future__ import annotations

import pandas as pd

from ..factors import factors as F
from ..factors.evaluate import forward_returns, ic_series
from ..factors.preprocess import standardize
from .multifactor import DEFAULT_SPECS, to_target_weights


def _factor_panels(panels: dict, specs) -> dict:
    """按方向标准化各因子(与 multifactor.composite_score 一致:统一成"越大越买")。"""
    return {name: standardize(F.compute(name, panels, window=window)) * sign
            for name, window, sign in specs}


def walk_forward_composite(panels: dict, rebal_dates, specs=DEFAULT_SPECS, min_train: int = 6,
                           min_t: float | None = None):
    """逐调仓日用扩张窗 IC 加权合成因子。返回 (composite[date×code], weights_log[date→{因子:权重}])。

    在调仓日 d,只用满足"调仓期在 d 之前已完成"的 IC(即起始日严格早于 d 的期);每个因子
    都攒够 min_train 个历史 IC 后才按 max(历史 IC 均值, 0) 加权(负 IC 置零),否则该日退回
    等权;加权后权重全为零也退回等权。权重无前视;因子池 specs 本身仍是全窗选定(见模块
    docstring)。

    min_t: 可选逐期因子准入阈值——历史(方向调整后)IC 均值的 t 值 < min_t 的因子当期权重
    置零。默认 None 不启用(负 IC 剔除已由置零覆盖,保持默认行为简单)。
    """
    close = panels["close"]
    rebal = pd.DatetimeIndex(sorted(d for d in pd.to_datetime(list(rebal_dates)) if d in close.index))
    comps = _factor_panels(panels, specs)
    names = [s[0] for s in specs]

    fwd = forward_returns(close, rebal)                       # 每个调仓期的前向收益(未来)
    ics = {name: ic_series(comps[name].reindex(fwd.index), fwd) for name in names}

    rows, weights_log = {}, {}
    for d in rebal:
        # 只取"起始日 < d"的 IC —— 这些期在 d 时已实现,不含未来。
        hist = {name: ics[name].loc[ics[name].index < d].dropna() for name in names}
        if all(len(hist[name]) >= min_train for name in names):
            raw = {}
            for name in names:
                h = hist[name]
                mean = float(h.mean())
                w = max(mean, 0.0)                     # 历史 IC 为负 → 置零,不给反向因子权重
                if min_t is not None and w > 0:        # 可选准入:t 值不达标也置零
                    sd = float(h.std())
                    t = mean / sd * len(h) ** 0.5 if sd > 0 else 0.0
                    if t < min_t:
                        w = 0.0
                raw[name] = w
            total = sum(raw.values())
        else:
            raw, total = {}, 0.0
        if total > 0:
            weights = {name: raw[name] / total for name in names}
        else:
            weights = {name: 1.0 / len(names) for name in names}   # 冷启动 / IC 全非正 → 等权
        weights_log[d] = {name: round(weights[name], 4) for name in names}
        rows[d] = sum(comps[name].loc[d] * weights[name] for name in names)

    composite = pd.DataFrame(rows).T.sort_index() if rows else pd.DataFrame()
    return composite, weights_log


def walk_forward_weights(panels: dict, rebal_dates, specs=DEFAULT_SPECS,
                         top_n: int = 30, min_train: int = 6, min_t: float | None = None):
    """在无前视滚动加权的合成分上取每期 top_n 等权,得到可回测的目标权重。"""
    close = panels["close"]
    composite, weights_log = walk_forward_composite(panels, rebal_dates, specs, min_train, min_t)
    if composite.empty:
        return pd.DataFrame(), weights_log
    target = to_target_weights(composite, close, list(composite.index), top_n=top_n)
    return target, weights_log

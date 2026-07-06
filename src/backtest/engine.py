"""事件驱动回测引擎(组合级,日频)。

核心约束(A 股):
- **T+1**:权重在某日收盘决定,**次一交易日开盘**成交;不卖出当日买入。
- **涨跌停**:开盘价触及 round(昨收×(1±阈值), 2) 的停板价(按半个 tick 的相对容差判定)
  → 涨停**买不进** / 跌停**卖不出**。阈值按板块近似:创业板(300/301/302)/科创板(688/689)
  =20%,北交所(4/8/920)=30%,其余=10%。主板 ST 的 ±5% 通过 make_limit_fn 提供
  (支持带日期维度的 ST 名单)。
- **停牌**:当日无开盘价→不可交易,持仓按最后已知收盘价(前向填充)估值。
- **成本/滑点/整手**:见 costs.CostModel,100 股为单位;卖出印花税按交易日期分段。
- **已知近似**:涨停被拦的买单当日作废、不在后续交易日重试(现实中常挂单排队);
  换手率为**单边**口径(成交额双边合计 / 2)。

用法见 strategies/ 与 run.py。
"""
from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping

import numpy as np
import pandas as pd

from .costs import CostModel
from .metrics import TRADING_DAYS

logger = logging.getLogger(__name__)


ST_LIMIT = 0.05


def default_limit(code: str) -> float:
    """按代码前缀给涨跌停阈值(近似)。"""
    num = str(code).split(".")[0]
    if num[:3] in ("300", "301", "302", "688", "689"):  # 创业板(含 302 新段)/科创板 20%
        return 0.20
    if num[:3] == "920" or num.startswith(("4", "8")):  # 北交所 30%(含 920 新段)
        return 0.30
    return 0.10


def make_limit_fn(st_codes=frozenset(), base=default_limit):
    """构造 get_limit(code, date=None) 回调:主板 ST 股用 ±5%,其余按板块(base,默认 default_limit)。

    传给 run_backtest(..., get_limit=make_limit_fn(st_codes)) 即可让 ST 股走 5% 涨跌停。

    st_codes 支持三种形式:
    - **集合**(set/frozenset):静态 ST 名单。⚠️ ST 状态随时间变化,静态名单只是**近似**——
      把当前名单套到历史回测本身就是一种前视偏差,有点时数据请用下面两种带日期的形式。
    - **映射**(dict 等 Mapping):{交易日(可被 pd.Timestamp 解析)→ 该日 ST 代码集合},
      按 (date, code) 精确判定;date 为 None 时视为非 ST。
    - **可调用对象**:is_st(code, date) -> bool,完全自定义(如区间表查询)。

    注意:±5% 风险警示涨跌幅仅适用**主板**(base 阈值为 10% 的代码);创业板/科创板的
    ST 股仍是 ±20%,北交所 ±30%,不做降档。
    """
    if callable(st_codes):
        _user_fn = st_codes

        def is_st(code, date):
            return bool(_user_fn(code, date))
    elif isinstance(st_codes, Mapping):
        by_date = {pd.Timestamp(k): {str(c) for c in v} for k, v in st_codes.items()}

        def is_st(code, date):
            if date is None:
                return False
            return str(code) in by_date.get(pd.Timestamp(date), ())
    else:
        st = {str(c) for c in st_codes}

        def is_st(code, date):
            return str(code) in st

    def _limit(code: str, date=None) -> float:
        b = base(code)
        # 仅主板(10%)的 ST 才降为 ±5%;创业板/科创板/北交所 ST 不降档
        if b == 0.10 and is_st(str(code), date):
            return ST_LIMIT
        return b

    return _limit


def _limit_fn_accepts_date(fn) -> bool:
    """get_limit 是否接受 (code, date) 两个参数(带日期维度)。"""
    try:
        return len(inspect.signature(fn).parameters) >= 2
    except (TypeError, ValueError):
        return False


def run_backtest(
    panel: pd.DataFrame,
    weights: pd.DataFrame,
    cost_model: CostModel | None = None,
    init_cash: float = 1_000_000.0,
    lot: int = 100,
    cash_buffer: float = 0.005,
    get_limit=default_limit,
) -> dict:
    """
    panel:   长表,列 [date, code, open, close]。
    weights: index=调仓日(交易日),columns=code,值=目标权重(>=0,行和<=1)。
             权重在该日**收盘后**决定,**次一交易日开盘**执行(T+1,无前视)。
    get_limit: 涨跌停阈值回调,get_limit(code) 或 get_limit(code, date)(带日期维度,
             如 make_limit_fn 的返回值,可表达随时间变化的 ST 状态)。
    返回 dict:equity(Series)、trades(DataFrame)、metrics(dict)、positions_end(Series)。

    已知近似:涨停被拦的买单当日作废、不重试;metrics 中 annual_turnover 为**单边**口径
    (买+卖成交额合计 / 2,再除以平均净值与年数)。
    """
    from .metrics import compute_metrics

    cost_model = cost_model or CostModel()
    panel = panel.copy()
    panel["date"] = pd.to_datetime(panel["date"])
    opens = panel.pivot(index="date", columns="code", values="open").sort_index()
    closes = panel.pivot(index="date", columns="code", values="close").sort_index()
    prev_close = closes.shift(1)

    dates = list(closes.index)
    codes = list(closes.columns)
    # get_limit 可带日期维度(ST 状态随时间变化);不带日期的旧回调只算一次
    limit_by_date = _limit_fn_accepts_date(get_limit)
    thr_static = None if limit_by_date else pd.Series({c: get_limit(c) for c in codes})
    weights = weights.reindex(columns=codes).fillna(0.0)
    rebal = set(pd.to_datetime(weights.index))
    missing_rebal = rebal - set(dates)
    if missing_rebal:
        logger.warning(
            "有 %d 个调仓日不在行情日历中,将被跳过(未对齐到下一交易日): %s",
            len(missing_rebal),
            ", ".join(str(pd.Timestamp(x).date()) for x in sorted(missing_rebal)[:5]),
        )

    # 退市/停牌盯市:用前向填充的收盘价给无行情的持仓估值(而不是静默归零),并记录每个
    # code 最后一次有效收盘的日期,用于在行情永久结束(退市)后按最后收盘价强制平仓。
    closes_ffill = closes.ffill()
    prev_close_ffill = closes_ffill.shift(1)  # 开盘前的"最后已知收盘价"(多日停牌不归零)
    last_valid_idx = {c: closes[c].last_valid_index() for c in codes}

    cash = float(init_cash)
    holdings = pd.Series(0.0, index=codes)
    equity_curve: dict[pd.Timestamp, float] = {}
    trades: list[dict] = []
    pending: pd.Series | None = None
    traded_notional = 0.0
    delisted_closed = 0
    delist_proceeds = 0.0

    for i, d in enumerate(dates):
        op, cl, pc = opens.loc[d], closes.loc[d], prev_close.loc[d]

        # ---- 1) 次日开盘执行昨日收盘决定的目标(T+1)----
        if pending is not None:
            thr = pd.Series({c: get_limit(c, d) for c in codes}) if limit_by_date else thr_static
            tradable = op.notna()                       # 停牌(无开盘)不可交易
            # 停板判定:真实停板价是 round(昨收×(1±thr), 2),用覆盖半个 tick(0.005 元)
            # 的**相对**容差,避免绝对容差 1e-6 漏检四舍五入后的停板价。
            # pc<=0/NaN(首日/长停牌)时不判停板(比较结果为 NaN → False)。
            pc_safe = pc.where(pc > 0)
            ratio = op / pc_safe - 1.0
            tol = 0.005 / pc_safe + 1e-6
            up_block = (ratio >= thr - tol).fillna(False)     # 近涨停买不进
            down_block = (ratio <= -(thr - tol)).fillna(False)  # 近跌停卖不出
            # 以开盘市值为基准定目标股数(持仓按开盘价,停牌按前向填充收盘价,
            # 与收盘盯市 closes_ffill 同口径,多日停牌不会被 fillna(0) 抹掉)
            mark = op.where(tradable, prev_close_ffill.loc[d])
            eq_open = cash + float((holdings * mark).fillna(0).sum())
            tgt_val = pending * eq_open
            with np.errstate(invalid="ignore", divide="ignore"):
                tgt_shares = np.floor(tgt_val / (op * lot)) * lot
            tgt_shares = tgt_shares.where(tradable, holdings)  # 不可交易则维持原仓

            delta = tgt_shares - holdings

            # 先卖(回笼现金):跌停/停牌不可卖
            for c in codes:
                dq = delta[c]
                if dq < 0 and op.notna()[c] and not down_block[c]:
                    qty = -dq
                    px = cost_model.fill_price(op[c], "sell")
                    amt = qty * px
                    cash += amt - cost_model.sell_cost(amt, trade_date=d)  # 印花税按日期分段
                    holdings[c] += dq
                    traded_notional += amt
                    trades.append({"date": d, "code": c, "side": "sell", "qty": qty, "price": px})

            # 再买:涨停/停牌不可买(当日作废、不重试,已知近似);现金不足则按比例缩量
            buy_codes = [c for c in codes if delta[c] > 0 and op.notna()[c] and not up_block[c]]
            if buy_codes:
                want = {c: delta[c] for c in buy_codes}
                # 预算估计含最低佣金:max(amt×费率, 最低佣金),避免小单低估费用
                est = 0.0
                for c in buy_codes:
                    amt = want[c] * cost_model.fill_price(op[c], "buy")
                    est += amt + cost_model.buy_cost(amt)
                budget = cash * (1 - cash_buffer)
                scale = min(1.0, budget / est) if est > 0 else 0.0
                for c in buy_codes:
                    qty = np.floor(want[c] * scale / lot) * lot
                    if qty <= 0:
                        continue
                    px = cost_model.fill_price(op[c], "buy")
                    amt = qty * px
                    fee = cost_model.buy_cost(amt)
                    if amt + fee > cash:
                        continue
                    cash -= amt + fee
                    holdings[c] += qty
                    traded_notional += amt
                    trades.append({"date": d, "code": c, "side": "buy", "qty": qty, "price": px})
            pending = None

        # ---- 2) 收盘盯市 ----
        # 2a) 退市强制平仓:行情已永久结束(此后再无有效收盘)的持仓,按最后有效收盘价
        #     折现进现金。否则下面的盯市 fillna(0) 会把消失的持仓静默当成 0、凭空抹掉其
        #     价值 —— 这正是幸存者偏差的表现之一。(本数据集仅含极少量退市股,真实偏差更大。)
        for c in codes:
            if holdings[c] != 0 and pd.isna(cl[c]):
                lvi = last_valid_idx[c]
                if lvi is not None and d > lvi:
                    px = float(closes.loc[lvi, c])
                    amt = float(holdings[c]) * px
                    cash += amt
                    delist_proceeds += amt
                    delisted_closed += 1
                    trades.append({"date": d, "code": c, "side": "delist", "qty": float(holdings[c]), "price": px})
                    holdings[c] = 0.0
        # 2b) 盯市:停牌持仓按最后已知收盘价(前向填充)估值,不归零。
        equity_curve[d] = cash + float((holdings * closes_ffill.loc[d]).fillna(0).sum())

        # ---- 3) 调仓日:用截至今日收盘的信息定目标,挂到次日执行 ----
        if d in rebal and i < len(dates) - 1:
            pending = weights.loc[d]

    equity = pd.Series(equity_curve).sort_index()
    mean_eq = equity.mean()
    years = max(len(equity) / TRADING_DAYS, 1e-9)  # 年化基准与 metrics 共用 243 交易日
    # 单边换手:traded_notional 为买+卖双边合计,除以 2 换算为单边口径
    annual_turnover = (traded_notional / 2.0 / mean_eq / years) if mean_eq > 0 else 0.0

    return {
        "equity": equity,
        "trades": pd.DataFrame(trades),
        "positions_end": holdings[holdings != 0],
        "metrics": compute_metrics(equity, turnover=annual_turnover),
        "final_cash": cash,
        "survivorship": {
            "delisted_positions_closed": delisted_closed,
            "delist_proceeds": round(delist_proceeds, 2),
            "note": (
                "退市持仓按最后有效收盘价强制平仓;数据集仅含少量退市股、未含无行情的退市名单,"
                "真实幸存者偏差被低估。"
            ),
        },
    }

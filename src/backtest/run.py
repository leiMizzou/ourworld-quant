"""回测运行入口。从 DuckDB 读日线 → 生成横截面信号 → 跑引擎 → 打印指标。

用法(仓库根目录,需先用 src.data 取数):
    python -m src.backtest.run --signal reversal --lookback 20 --top 20 --start 20200101
    python -m src.backtest.run --signal momentum --save data/equity.csv
    python -m src.backtest.run --st-csv data/st_intervals.csv   # 主板 ST 按 ±5% 涨跌停

⚠️ 复权口径的结构性近似:默认 adjust=hfq(后复权)在**复权价**上做整手(100 股)、
最低佣金与停板判定,均为近似(真实撮合发生在未复权价上);adjust=none 用原始价,
但除权除息日的跳空缺口会**误触发**停板判定。二者取舍请知情选择,不在引擎层修正。
"""
from __future__ import annotations

import argparse

import pandas as pd

from ..data import storage
from .costs import CostModel
from .engine import default_limit, make_limit_fn, run_backtest
from .strategies.cross_sectional import cross_sectional_weights


def load_st_intervals(path: str):
    """读取 ST 区间表 csv(列:code,start,end),返回 is_st(code, date) 判定函数。

    - code:证券代码(与行情面板一致,如 000001.SZ)
    - start:ST 开始日,YYYYMMDD 或任何 pd.to_datetime 可解析的格式
    - end:ST 结束日(含);留空表示持续至今
    一只股票可占多行(多次戴帽/摘帽)。
    """
    df = pd.read_csv(path, dtype={"code": str})

    def _ts(v):
        if pd.isna(v):
            return None
        if isinstance(v, float):
            v = int(v)  # csv 里 20230828 被读成浮点时还原
        return pd.to_datetime(str(v))

    intervals: dict[str, list[tuple[pd.Timestamp, pd.Timestamp]]] = {}
    for r in df.itertuples(index=False):
        start = _ts(r.start)
        end = _ts(getattr(r, "end", None)) or pd.Timestamp.max
        intervals.setdefault(str(r.code), []).append((start, end))

    def is_st(code, date) -> bool:
        if date is None:
            return False
        d = pd.Timestamp(date)
        return any(s <= d <= e for s, e in intervals.get(str(code), ()))

    return is_st


def load_panel(codes=None, start=None, end=None, adjust="hfq") -> pd.DataFrame:
    df = storage.load_bars(codes=codes, start=start, end=end, adjust=adjust)
    if df.empty:
        return df
    return df[["date", "code", "open", "close"]]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser("owq-backtest", description="OurWorlds Quant Lab 回测")
    p.add_argument("--signal", default="reversal", choices=["reversal", "momentum"])
    p.add_argument("--lookback", type=int, default=20)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--start", default="20180101")
    p.add_argument("--adjust", default="hfq", choices=["hfq", "qfq", "none"],
                   help="复权方式。⚠️ 复权价下整手/最低佣金/停板判定为近似;"
                        "adjust=none 时除权跳空会误触发停板判定(默认 hfq)")
    p.add_argument("--st-csv",
                   help="ST 区间表 csv,列:code,start,end(YYYYMMDD;end 留空=持续至今,"
                        "一股可多行)。提供后主板 ST 股按 ±5% 涨跌停判定,创业板/科创板 ST 不降档")
    p.add_argument("--cash", type=float, default=1_000_000.0)
    p.add_argument("--codes", nargs="*", help="限定股票池;不填用库内全部")
    p.add_argument("--save", help="把净值序列保存为 csv")
    a = p.parse_args(argv)

    panel = load_panel(codes=a.codes, start=a.start, adjust=a.adjust)
    if panel.empty:
        print("⚠️ 库内无数据。请先取数,例如:python -m src.data.cli daily --limit 200")
        return 1
    n_codes = panel["code"].nunique()
    print(f"载入 {len(panel)} 行 / {n_codes} 只 / {panel['date'].min().date()}~{panel['date'].max().date()}")

    weights = cross_sectional_weights(panel, signal=a.signal, lookback=a.lookback, top_n=a.top)
    if weights.empty:
        print("⚠️ 信号为空(数据太短或股票太少)。")
        return 1

    get_limit = default_limit
    if a.st_csv:
        get_limit = make_limit_fn(load_st_intervals(a.st_csv))
        print(f"已载入 ST 区间表: {a.st_csv}(主板 ST 按 ±5% 涨跌停)")

    res = run_backtest(panel, weights, cost_model=CostModel(), init_cash=a.cash,
                       get_limit=get_limit)
    print(f"\n策略={a.signal} lookback={a.lookback} top={a.top} 调仓次数={len(weights)}")
    print("绩效:")
    for k, v in res["metrics"].items():
        print(f"  {k:>16}: {v}")
    if a.save:
        res["equity"].rename("equity").to_csv(a.save, header=True)
        print(f"净值已保存: {a.save}")
    print("\n提示:把 CostModel(slippage_bps=0, commission_rate=0, stamp_rate=0) 再跑一次,"
          "对比『有无成本』的差距——高换手策略的真实损耗就藏在这里。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

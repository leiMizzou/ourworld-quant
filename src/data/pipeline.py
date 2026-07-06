"""编排:取股票列表 → 取日线(增量/重试/限流)→ 清洗 → 落库 DuckDB。"""
from __future__ import annotations

import csv
import hashlib
from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd

from . import clean, config, storage
from .sources import get_source
from .utils import log, normalize_code


def sync_stock_list(source_name: str = "akshare") -> pd.DataFrame:
    """拉取并入库股票列表(含退市,缓解幸存者偏差)。"""
    storage.init_db()
    src = get_source(source_name)
    try:
        df = src.get_stock_list()
    finally:
        src.close()
    n = storage.upsert_stock_basic(df)
    by_status = df["status"].value_counts().to_dict() if not df.empty else {}
    log.info("股票列表[%s]:取得 %d,入库 %d,分布=%s", source_name, len(df), n, by_status)
    return df


def _stable_code_rank(code: str) -> str:
    return hashlib.sha256(str(code).encode("utf-8")).hexdigest()


def normalize_codes(codes: Iterable[str]) -> list[str]:
    """去空、去重,并统一成带交易所后缀的标准代码(000001 → 000001.SZ)。

    不加后缀会导致增量查询打不到库内的 000001.SZ(增量失效),
    且 000001 与 000001.SZ 同批会触发主键冲突中断整个 run。
    """
    seen = set()
    normalized = []
    for raw in codes:
        code = str(raw or "").strip()
        if not code:
            continue
        code = normalize_code(code)
        if code in seen:
            continue
        seen.add(code)
        normalized.append(code)
    return normalized


def codes_from_csv(path: str | Path, column: str = "code") -> list[str]:
    csv_path = Path(path)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or column not in reader.fieldnames:
            raise ValueError(f"CSV 需要包含 {column} 字段")
        return normalize_codes(row.get(column, "") for row in reader)


def _universe_bucket(code: str, status: str) -> str:
    num, _, suffix = str(code).partition(".")
    if suffix == "SZ" and num.startswith(("300", "301")):
        board = "SZ_CHINEXT"
    elif suffix == "SZ":
        board = "SZ_MAIN"
    elif suffix == "SH" and num.startswith(("688", "689")):
        board = "SH_STAR"
    elif suffix == "SH":
        board = "SH_MAIN"
    elif suffix == "BJ":
        board = "BJ"
    else:
        board = suffix or "UNKNOWN"
    return f"{status or 'UNKNOWN'}:{board}"


def _representative_codes(rows: list[tuple[str, str]], limit: int | None = None) -> list[str]:
    """Deterministic stratified sample across status/exchange/board buckets."""
    if not rows:
        return []
    dedup = {}
    for code, status in rows:
        dedup[str(code)] = str(status or "")
    items = [(code, dedup[code]) for code in sorted(dedup)]
    if not limit or limit >= len(items):
        return normalize_codes(code for code, _ in sorted(items, key=lambda item: (_stable_code_rank(item[0]), item[0])))

    limit = max(1, int(limit))
    buckets: dict[str, list[str]] = {}
    for code, status_value in items:
        buckets.setdefault(_universe_bucket(code, status_value), []).append(code)
    for codes in buckets.values():
        codes.sort(key=lambda c: (_stable_code_rank(c), c))

    total = sum(len(codes) for codes in buckets.values())
    allocs: dict[str, int] = {}
    remainders: list[tuple[float, str]] = []
    for bucket, codes in buckets.items():
        exact = limit * len(codes) / total
        base = min(len(codes), int(exact))
        allocs[bucket] = base
        remainders.append((exact - base, bucket))

    remaining = limit - sum(allocs.values())
    for _, bucket in sorted(remainders, reverse=True):
        if remaining <= 0:
            break
        if allocs[bucket] < len(buckets[bucket]):
            allocs[bucket] += 1
            remaining -= 1

    statuses = sorted({status_value for _, status_value in items if status_value})
    if limit >= len(statuses):
        for status_value in statuses:
            status_buckets = [bucket for bucket in buckets if bucket.startswith(f"{status_value}:")]
            if not status_buckets or sum(allocs[bucket] for bucket in status_buckets) > 0:
                continue
            donor = max(
                (bucket for bucket in buckets if allocs[bucket] > 1 and not bucket.startswith(f"{status_value}:")),
                key=lambda bucket: allocs[bucket],
                default="",
            )
            if donor:
                target = max(status_buckets, key=lambda bucket: len(buckets[bucket]))
                allocs[donor] -= 1
                allocs[target] += 1

    selected: list[str] = []
    for bucket in sorted(buckets):
        selected.extend(buckets[bucket][: allocs[bucket]])
    if len(selected) < limit:
        chosen = set(selected)
        rest = [code for codes in buckets.values() for code in codes if code not in chosen]
        selected.extend(sorted(rest, key=lambda c: (_stable_code_rank(c), c))[: limit - len(selected)])
    return sorted(selected[:limit], key=lambda c: (_stable_code_rank(c), c))


def codes_from_db(
    limit: int | None = None,
    status: str | None = "L",
    universe_mode: str = "ordered",
) -> list[str]:
    """从已入库的 stock_basic 取代码列表。"""
    if not config.DB_PATH.exists():
        return []
    q, params = "SELECT code, status FROM stock_basic", []
    normalized_status = (status or "").strip().upper()
    if normalized_status in {"", "ALL", "*"}:
        normalized_status = ""
    if normalized_status:
        q += " WHERE status=?"
        params.append(normalized_status)
    q += " ORDER BY code"
    # representative 模式需要全量行做分层抽样,不能先 LIMIT 截断(也避免白查一次)
    if limit and universe_mode != "representative":
        q += f" LIMIT {int(limit)}"
    with storage.connect(read_only=True) as con:
        try:
            rows = con.execute(q, params).fetchall()
        except duckdb.CatalogException:  # 表还没建
            return []
    if universe_mode == "representative":
        return _representative_codes([(r[0], r[1]) for r in rows], limit=limit)
    return normalize_codes(r[0] for r in rows)


def _progress(seq):
    try:
        from tqdm import tqdm
        return tqdm(list(seq), ncols=80)
    except Exception:  # noqa: BLE001
        return seq


def sync_daily(
    codes: Iterable[str],
    source_name: str = "akshare",
    start: str | None = None,
    adjust: str | None = None,
    incremental: bool = True,
    flush_rows: int = 20000,
) -> dict:
    """同步一批代码的日线。

    - incremental=True 时只补每只股票库里最新日期起(含当天)的数据:
      增量起点取库内最后一天本身(而非 +1),重取最后一天以自愈盘中抓到的残缺 K 线,
      靠 (code, date, adjust) 主键 REPLACE 覆盖。
    - adjust='qfq' 时强制全量:前复权价格随每次分红送转整体重算,增量续接会混杂
      不同复权基准;全量前先事务性删除该股票的旧 qfq 行。
    - 全量模式(incremental=False)同样先按 (code, adjust) 事务性删除旧行再插入。
    - stats:ok=成功取数,empty=返回空,fail=取数/入库失败,skipped=已最新跳过;
      rows 为提交入库的行数(含对已有行的覆盖,不等于净新增)。
    """
    start = start or config.DEFAULT_START
    adjust = adjust or config.DEFAULT_ADJUST
    storage.init_db()
    codes = normalize_codes(codes)
    force_full = adjust == "qfq"
    if force_full and incremental:
        log.info("adjust=qfq 复权基准随分红重算,增量续接会混杂基准 —— 已强制全量重取。")
    effective_incremental = incremental and not force_full
    replace_old = not effective_incremental  # 全量:先删旧 (code, adjust) 行再插入
    date_ranges = storage.latest_dates(adjust) if effective_incremental else {}
    src = get_source(source_name)
    buf: list[pd.DataFrame] = []
    rows_in_buf = 0
    stats = {"ok": 0, "empty": 0, "fail": 0, "skipped": 0, "rows": 0}
    today = pd.Timestamp.now(tz="Asia/Shanghai").strftime("%Y%m%d")

    if effective_incremental:
        n_backfill = sum(
            1 for code in codes
            if code in date_ranges and start < pd.Timestamp(date_ranges[code][0]).strftime("%Y%m%d")
        )
        if n_backfill:
            log.warning(
                "增量模式下 %d 只股票的库内最早日期晚于 --start=%s,早期缺口不会回补;"
                "如需回补请加 --full 全量重取。", n_backfill, start,
            )

    def _flush() -> None:
        """单批入库失败只记错误,不中断整个 run。"""
        nonlocal buf, rows_in_buf
        if not buf:
            return
        batch = pd.concat(buf, ignore_index=True)
        buf, rows_in_buf = [], 0
        try:
            stats["rows"] += storage.upsert_bars(batch, replace=replace_old)
        except Exception as exc:  # noqa: BLE001
            stats["fail"] += 1
            log.error("批量入库失败(跳过该批 %d 行): %s", len(batch), exc)

    try:
        for code in _progress(codes):
            s = start
            if effective_incremental:
                rng = date_ranges.get(code)
                if rng is not None:
                    last = pd.Timestamp(rng[1]).strftime("%Y%m%d")
                    if last >= today:  # 已是最新
                        stats["skipped"] += 1
                        continue
                    # 从最后一天(含)重取:覆盖盘中抓到的残缺 K 线
                    s = last
            try:
                df = clean.standardize_bars(src.get_daily_bars(code, start=s, adjust=adjust))
                if df.empty:
                    stats["empty"] += 1
                else:
                    buf.append(df)
                    rows_in_buf += len(df)
                    stats["ok"] += 1
            except Exception as exc:  # noqa: BLE001
                stats["fail"] += 1
                log.warning("取 %s 失败: %s", code, exc)
            if rows_in_buf >= flush_rows:
                _flush()
        _flush()
    finally:
        src.close()
    log.info("日线[%s/%s]完成:成功 %d 空 %d 失败 %d 跳过 %d,提交 %d 行(含覆盖已有行)",
             source_name, adjust, stats["ok"], stats["empty"], stats["fail"],
             stats["skipped"], stats["rows"])
    return stats

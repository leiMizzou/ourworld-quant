"""AI orchestration: the single entry point every AI feature calls.

Flow: resolve the user's encrypted key -> enforce kill-switch / enabled / daily cap
-> assemble grounded context -> assert no secret leak -> call provider -> run the
deterministic guardrail filter -> record usage + a full interaction row for audit.

Append-only writes (ai_usage / ai_interactions) are concurrency-safe without the
global POST write lock, so the slow network call must NOT be made under it.

数据留存:ai_interactions 明文记录 prompt / raw_response(仅本地 SQLite,用于合规
审计与拦截复查),按保留期自动清理 —— 默认 90 天,可用环境变量
OWQ_AI_INTERACTION_RETENTION_DAYS 调整;清理在每次写入交互记录时顺带执行。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time

from .. import services
from . import client, context, crypto, guardrail

DEFAULT_DAILY_TOKEN_CAP = 200_000
MAX_USER_MESSAGE_CHARS = 2000
DEFAULT_AI_INTERACTION_RETENTION_DAYS = 90

# per-user 额度锁:额度检查 + 供应商调用 + 记账必须在同一把锁内串行,
# 否则并发请求会在 TOCTOU 窗口内同时通过额度检查而超额。简单可靠优先。
_QUOTA_LOCKS: dict[int, threading.Lock] = {}
_QUOTA_LOCKS_GUARD = threading.Lock()


def _user_quota_lock(user_id: int) -> threading.Lock:
    with _QUOTA_LOCKS_GUARD:
        lock = _QUOTA_LOCKS.get(int(user_id))
        if lock is None:
            lock = threading.Lock()
            _QUOTA_LOCKS[int(user_id)] = lock
        return lock


class KeyDecryptError(Exception):
    """已存密文解密失败(通常是 OWQ_SECRET 轮换),用户需要重新保存 API key。"""


def ai_disabled() -> bool:
    return os.getenv("OWQ_AI_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def realdata_enabled() -> bool:
    """Gate for AI features that cite real IC/backtest/prediction numbers. Default OFF
    until the hfq + delisted-universe data rebuild lands."""
    return os.getenv("OWQ_AI_REALDATA_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


# ---- key storage ---------------------------------------------------------

def get_key_row(con: sqlite3.Connection, user_id: int):
    return con.execute("SELECT * FROM ai_user_keys WHERE user_id=?", (int(user_id),)).fetchone()


def save_key(con: sqlite3.Connection, user_id: int, secret: str, plaintext: str,
             base_url: str, model: str, status: str = "") -> None:
    base_url = client.validate_base_url(base_url or client.DEFAULT_BASE_URL)
    model = (model or client.DEFAULT_MODEL).strip()[:64]
    ciphertext, nonce = crypto.encrypt_api_key(secret, user_id, plaintext)
    hint = crypto.mask_key(plaintext)
    con.execute(
        """
        INSERT INTO ai_user_keys(user_id, ciphertext, nonce, key_version, base_url, model,
                                 masked_hint, enabled, status, updated_at, last_validated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP, CASE WHEN ?<>'' THEN CURRENT_TIMESTAMP ELSE '' END)
        ON CONFLICT(user_id) DO UPDATE SET
            ciphertext=excluded.ciphertext, nonce=excluded.nonce, key_version=excluded.key_version,
            base_url=excluded.base_url, model=excluded.model, masked_hint=excluded.masked_hint,
            enabled=1, status=excluded.status, updated_at=CURRENT_TIMESTAMP,
            last_validated_at=excluded.last_validated_at
        """,
        (int(user_id), ciphertext, nonce, crypto.KEY_VERSION, base_url, model, hint, status, status),
    )
    con.commit()


def set_enabled(con: sqlite3.Connection, user_id: int, enabled: bool) -> None:
    con.execute("UPDATE ai_user_keys SET enabled=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                (1 if enabled else 0, int(user_id)))
    con.commit()


def delete_key(con: sqlite3.Connection, user_id: int) -> None:
    con.execute("DELETE FROM ai_user_keys WHERE user_id=?", (int(user_id),))
    con.commit()


def resolve_key(con: sqlite3.Connection, user_id: int, secret: str):
    """Return (plaintext, base_url, model, cap) for an enabled key, else None."""
    row = get_key_row(con, user_id)
    if row is None or not int(row["enabled"]):
        return None
    try:
        plaintext = crypto.decrypt_api_key(secret, user_id, row["ciphertext"], row["nonce"], int(row["key_version"]))
    except Exception as exc:  # InvalidTag 等:OWQ_SECRET 轮换后旧密文必然解密失败
        raise KeyDecryptError("已保存的 API key 无法解密(服务端密钥可能已轮换)") from exc
    cap = int(row["daily_token_cap"] or DEFAULT_DAILY_TOKEN_CAP)
    return plaintext, row["base_url"], row["model"], cap


# ---- accounting ----------------------------------------------------------

def daily_tokens(con: sqlite3.Connection, user_id: int) -> int:
    # 额度日界按中国时区(UTC+8):date('now','+8 hours') 是 CN 今天的日期,
    # 再减 8 小时得到 CN 零点对应的 UTC 时刻(created_at 存的是 UTC)。
    row = con.execute(
        "SELECT COALESCE(SUM(total_tokens),0) AS t FROM ai_usage "
        "WHERE user_id=? AND created_at >= datetime(date('now','+8 hours'), '-8 hours')",
        (int(user_id),),
    ).fetchone()
    return int(row["t"] if row else 0)


def _record_usage(con, user_id, kind, model, usage, status, latency_ms):
    con.execute(
        """INSERT INTO ai_usage(user_id, request_kind, model, prompt_tokens, completion_tokens,
               total_tokens, status, latency_ms) VALUES (?,?,?,?,?,?,?,?)""",
        (int(user_id), kind[:32], (model or "")[:64], int(usage.get("prompt_tokens", 0) or 0),
         int(usage.get("completion_tokens", 0) or 0), int(usage.get("total_tokens", 0) or 0),
         status[:16], int(latency_ms)),
    )
    con.commit()


def interaction_retention_days() -> int:
    """ai_interactions 明文留存天数(默认 90 天,OWQ_AI_INTERACTION_RETENTION_DAYS 可调)。"""
    raw = os.getenv("OWQ_AI_INTERACTION_RETENTION_DAYS", "").strip()
    try:
        days = int(raw) if raw else DEFAULT_AI_INTERACTION_RETENTION_DAYS
    except ValueError:
        days = DEFAULT_AI_INTERACTION_RETENTION_DAYS
    return max(1, days)


def prune_ai_interactions(con: sqlite3.Connection, days: int | None = None) -> int:
    """按保留期删除过期的 ai_interactions(prompt/raw_response 属敏感明文,只做本地
    留存供审计,不应无限期保存)。返回删除行数。"""
    keep = interaction_retention_days() if days is None else max(1, int(days))
    cur = con.execute(
        "DELETE FROM ai_interactions WHERE created_at < datetime('now', ?)",
        (f"-{keep} days",),
    )
    con.commit()
    return int(cur.rowcount or 0)


def _record_interaction(con, user_id, kind, model, prompt, raw, filtered, blocked, reasons):
    con.execute(
        """INSERT INTO ai_interactions(user_id, request_kind, model, prompt, raw_response,
               filtered_response, blocked, reasons) VALUES (?,?,?,?,?,?,?,?)""",
        (int(user_id), kind[:32], (model or "")[:64], prompt, raw, filtered,
         1 if blocked else 0, ",".join(reasons)[:300]),
    )
    con.commit()
    # 顺带执行保留期清理:AI 调用低频且已在慢路径上,挂在这里即可保证过期明文
    # 不会一直积累(与 audit / email session 的"用时清理"机制同一思路)。
    try:
        prune_ai_interactions(con)
    except Exception:
        pass  # 清理失败不影响主流程


def market_stock_names(con: sqlite3.Connection) -> list[str]:
    """从 data_bridge 同步的 market_prices 表取股票名称,供护栏识别名称荐股。
    表不存在/为空时返回 [],护栏退回内置高频简称词典兜底。"""
    try:
        rows = con.execute("SELECT DISTINCT name FROM market_prices WHERE name<>''").fetchall()
        return [str(row["name"]).strip() for row in rows if str(row["name"] or "").strip()]
    except Exception:
        return []


# ---- the single entry point ----------------------------------------------

def ai_complete(
    con: sqlite3.Connection,
    user_id: int,
    *,
    kind: str,
    user_message: str,
    secret: str,
    leak_check_secrets: list[str],
    context_text: str = "",
) -> dict:
    """Run one grounded, guarded completion. Returns:
    {'ok', 'text', 'blocked', 'reasons', 'error'}. Never raises on provider errors."""
    if ai_disabled():
        return {"ok": False, "error": "ai_disabled", "text": "AI 功能当前已关闭。", "blocked": False, "reasons": []}

    try:
        resolved = resolve_key(con, user_id, secret)
    except KeyDecryptError:
        # 与"未配置 key"同一条可恢复路径:提示用户重新保存,不冒泡 500。
        return {"ok": False, "error": "key_decrypt",
                "text": "已保存的 API key 无法解密(服务端密钥可能已更换),请在 账户 → AI 教练配置 里重新保存你的 API key。",
                "blocked": False, "reasons": []}
    if resolved is None:
        return {"ok": False, "error": "no_key",
                "text": "请先在 账户 → AI 教练配置 里填入你自己的 DeepSeek API key 并启用。", "blocked": False, "reasons": []}
    api_key, base_url, model, cap = resolved

    # 额度检查 + 调用 + 记账整体串行(per-user 锁),堵住并发 TOCTOU 超额窗口。
    with _user_quota_lock(user_id):
        if daily_tokens(con, user_id) >= cap:
            return {"ok": False, "error": "quota", "text": "今日 AI 用量已达上限,请明天再试或调高额度。", "blocked": False, "reasons": []}

        user_message = (user_message or "").strip()[:MAX_USER_MESSAGE_CHARS]
        parts = [context.METHODOLOGY_SNIPPET]
        if context_text:
            parts.append(guardrail.wrap_untrusted("我的记录", context_text))
        parts.append("我的问题:" + (user_message or "请帮我复盘我的模拟盘表现,指出方法上的问题和可以学习的点。"))
        composed = "\n\n".join(parts)

        # Hard stop: never let a server secret go out to the third-party provider.
        context.assert_no_secret_leak(composed, leak_check_secrets)

        messages = [{"role": "system", "content": guardrail.SYSTEM_PROMPT},
                    {"role": "user", "content": composed}]

        started = time.monotonic()
        try:
            out = client.chat_completion(api_key, messages, model=model, base_url=base_url)
        except client.EgressError as exc:
            _record_usage(con, user_id, kind, model, {}, "egress_error", (time.monotonic() - started) * 1000)
            return {"ok": False, "error": "egress", "text": str(exc), "blocked": False, "reasons": []}
        except client.ProviderError as exc:
            _record_usage(con, user_id, kind, model, {}, "error:" + exc.category, (time.monotonic() - started) * 1000)
            msg = "AI 服务暂时不可用,请稍后再试。" if exc.category in {"transient", "network"} else "AI 调用失败,请检查你的 API key 与额度。"
            return {"ok": False, "error": exc.category, "text": msg, "blocked": False, "reasons": []}

        latency_ms = (time.monotonic() - started) * 1000
        raw = out["text"]
        # 名称荐股同样要拦:把 market_prices 里的股票名称注入护栏(拿不到就用内置词典)。
        verdict = guardrail.filter_output(raw, extra_names=market_stock_names(con))
        safe_text = verdict["text"]
        if not verdict["blocked"]:
            safe_text = safe_text.rstrip() + "\n\n— " + guardrail.DISCLAIMER

        status = "blocked" if verdict["blocked"] else "ok"
        _record_usage(con, user_id, kind, out.get("model", model), out.get("usage", {}), status, latency_ms)
        _record_interaction(con, user_id, kind, out.get("model", model), composed, raw, safe_text,
                            verdict["blocked"], verdict["reasons"])
        return {"ok": True, "text": safe_text, "blocked": verdict["blocked"], "reasons": verdict["reasons"], "error": ""}


def explain_my_result(con, user_id, *, secret, leak_check_secrets, question: str = "") -> dict:
    """Phase-2 feature: grounded 'explain MY own paper-trading result' (data-free safe)."""
    ctx = context.review_context(con, user_id)
    if not ctx["has_data"]:
        return {"ok": False, "error": "no_data",
                "text": "你还没有模拟盘记录。先去下单或记录一个策略演练计划,我再帮你复盘。", "blocked": False, "reasons": []}
    return ai_complete(con, user_id, kind="review", user_message=question, secret=secret,
                       leak_check_secrets=leak_check_secrets, context_text=ctx["text"])


def coach_learning_goal(
    con,
    user_id,
    *,
    secret,
    leak_check_secrets,
    goal: str,
    difficulty: str = "beginner",
    template: str = "reversal",
) -> dict:
    """Create an education-only coaching answer for a beginner learning task."""
    goal = " ".join((goal or "").split())[:500]
    if not goal:
        return {"ok": False, "error": "empty_goal", "text": "请先写下你想学习或练习的目标。", "blocked": False, "reasons": []}
    difficulty = services.normalize_learning_difficulty(difficulty)
    template = services.normalize_learning_template(template)
    difficulty_label = services.LEARNING_DIFFICULTIES[difficulty]
    template_label = services.LEARNING_TEMPLATES[template]
    prompt = (
        "请以一对一量化学习教练的方式,帮新手把目标拆成可学习、可演练、可复盘的步骤。\n"
        f"用户目标:{goal}\n"
        f"用户水平:{difficulty_label}\n"
        f"偏好的练习模板:{template_label}\n\n"
        "请严格按以下结构输出,不要给任何具体股票/标的的买卖建议,不要预测价格或收益:\n"
        "1. 先用三句话解释这个目标对应的量化投资问题。\n"
        "2. 拆成 3-5 个学习步骤,每步说明要理解的概念和为什么重要。\n"
        "3. 给出一个模拟盘演练方案:只描述模板、观察指标、仓位约束、记录内容和复盘问题。"
        "具体候选标的由系统稍后根据行情确定,你不要列代码或名称。\n"
        "4. 给出可调整范围:候选数、每个候选的股数、观察周期、停止继续练习的条件。\n"
        "5. 给出下一步行动,引导用户先预览草稿,确认后保存为待执行演练计划。"
    )
    return ai_complete(
        con,
        user_id,
        kind="learning_coach",
        user_message=prompt,
        secret=secret,
        leak_check_secrets=leak_check_secrets,
        context_text="这是一个新手学习任务。AI 只能做方法教学和草稿说明,不能选择具体标的或替用户下单。",
    )

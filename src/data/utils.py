"""通用工具:股票代码规范化、重试、日志。"""
from __future__ import annotations

import logging
import time
from functools import wraps
from typing import Callable, TypeVar

from . import config

T = TypeVar("T")


def get_logger(name: str = "owq.data") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
        logger.propagate = False  # 避免与 root logger 重复输出
    return logger


log = get_logger()


def normalize_code(code: str) -> str:
    """把各种写法的 A 股代码统一成 '600000.SH' / '000001.SZ' / '430047.BJ'。

    规则(够用即可):6/9 开头 → 上交所;0/2/3 开头 → 深交所;4/8 开头 → 北交所。
    已带后缀的(600000.SH / sh600000 / SH600000)也能识别。
    """
    c = str(code).strip().upper().replace(" ", "")
    # 已是标准后缀(SS 为部分行情源对上交所的写法,映射到 SH;未知后缀直接报错)
    if "." in c:
        num, suf = c.split(".", 1)
        suf = {"XSHG": "SH", "XSHE": "SZ", "SS": "SH"}.get(suf, suf)
        if suf not in ("SH", "SZ", "BJ"):
            raise ValueError(f"无法识别的交易所后缀: {code!r}")
        return f"{num.zfill(6)}.{suf}"
    # 前缀写法 sh600000 / SZ000001
    if c[:2] in ("SH", "SZ", "BJ"):
        return f"{c[2:].zfill(6)}.{c[:2]}"
    num = c.zfill(6)
    head = num[0]
    if head in ("6", "9"):
        suf = "SH"
    elif head in ("0", "2", "3"):
        suf = "SZ"
    else:  # 4, 8
        suf = "BJ"
    return f"{num}.{suf}"


def bare_code(code: str) -> str:
    """取 6 位数字部分(AkShare 等很多接口只要数字)。"""
    return normalize_code(code).split(".")[0]


def to_baostock_code(code: str) -> str:
    """'000001.SZ' -> 'sz.000001'(BaoStock 格式)。"""
    num, suf = normalize_code(code).split(".")
    return f"{suf.lower()}.{num}"


def to_tushare_code(code: str) -> str:
    """'000001.SZ' -> '000001.SZ'(Tushare 即标准后缀,北交所为 .BJ)。"""
    return normalize_code(code)


def _is_transient(exc: Exception) -> bool:
    """只对网络/限流类瞬态错误重试;ValueError/KeyError 等程序性错误立即抛出。"""
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    # requests/urllib3 等第三方网络异常按类名/模块名判断,避免硬依赖
    mro_names = {klass.__name__ for klass in type(exc).__mro__}
    if mro_names & {"RequestException", "HTTPError", "Timeout", "ReadTimeout",
                    "ConnectTimeout", "ConnectionError", "ChunkedEncodingError", "URLError"}:
        return True
    module = type(exc).__module__ or ""
    return module.startswith(("requests", "urllib3", "urllib.error", "http.client"))


def retry(fn: Callable[..., T]) -> Callable[..., T]:
    """简单指数退避重试,用于包裹会触发限流/抖动的网络调用。

    仅重试瞬态网络类异常;最后一次失败后不再多 sleep 一个退避周期。
    """

    @wraps(fn)
    def wrapper(*args, **kwargs) -> T:
        last_exc: Exception | None = None
        for attempt in range(1, config.MAX_RETRY + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 网络层什么都可能抛
                if not _is_transient(exc):
                    raise
                last_exc = exc
                wait = config.RETRY_BACKOFF ** attempt
                if attempt < config.MAX_RETRY:
                    log.warning("%s 第 %d 次失败: %s — %.1fs 后重试", fn.__name__, attempt, exc, wait)
                    time.sleep(wait)
                else:
                    log.warning("%s 第 %d 次失败(已达上限): %s", fn.__name__, attempt, exc)
        assert last_exc is not None
        raise last_exc

    return wrapper


def polite_sleep() -> None:
    """每次请求后礼貌 sleep,降低被限流概率。"""
    time.sleep(config.REQUEST_SLEEP)

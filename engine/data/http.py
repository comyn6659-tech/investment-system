"""联网请求与有限重试：全项目唯一一份（只用标准库 urllib）。

- `retry_call`：可重试的网络错误（超时、连接中断、5xx、429）才重试；
  编程错误、4xx（429 除外）与 567 直接抛出；
- `get_json` / `get_text`：带节流、超时与默认重试的 GET，供行情、指数序列、
  监测与建池共用；失败一律写清原因（URL、重试次数、最后一次错误）。
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Sequence, TypeVar

T = TypeVar("T")

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

# 首次 + 3 次重试；与施工单 B4 的“重试 3 次，间隔约 2s、5s、10s”对应。
RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0)
# 批量接口的默认重试：首次 + 2 次，间隔 0.8s、1.6s。
BATCH_DELAYS: tuple[float, ...] = (0.8, 1.6)

RATE_LIMITED = 429   # 对端限流：等得更久再试
BLOCKED = 567        # 对端封禁：重试只会更长，直接抛出

# 同一进程内的请求最小间隔，避免批量接口被判为刷库。
_MIN_INTERVAL = 0.18
_THROTTLE_LOCK = threading.Lock()
_LAST_REQUEST = [0.0]


def _status(exc: BaseException) -> int | None:
    """异常里能看出的 HTTP 状态码；不是 HTTP 错误返回 None。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code
    for token in (RATE_LIMITED, BLOCKED):
        if str(token) in str(exc):
            return token
    return None


def retryable(exc: BaseException) -> bool:
    """是否属于可以重试的网络错误；编程错误不重试。"""
    seen: set[int] = set()

    def walk(item: BaseException | None) -> bool:
        if item is None or id(item) in seen:
            return False
        seen.add(id(item))
        if isinstance(item, urllib.error.HTTPError):
            # 5xx 与 429 是服务端临时问题；4xx 与 567 是请求本身或封禁，重试没有意义。
            return item.code == RATE_LIMITED or (item.code >= 500 and item.code != BLOCKED)
        if isinstance(
            item,
            (
                TimeoutError,
                socket.timeout,
                ConnectionError,
                http.client.IncompleteRead,
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                ssl.SSLError,
                urllib.error.URLError,
                json.JSONDecodeError,
            ),
        ):
            return True
        if walk(item.__cause__) or walk(item.__context__):
            return True
        reason = getattr(item, "reason", None)
        return isinstance(reason, BaseException) and walk(reason)

    return walk(exc)


def retry_call(
    func: Callable[[], T],
    *,
    attempts: int = len(RETRY_DELAYS) + 1,
    delays: Sequence[float] | Callable[[BaseException, int], float] = RETRY_DELAYS,
    sleep: Callable[[float], None] | None = None,
    retry_when: Callable[[BaseException], bool] = retryable,
) -> T:
    """执行 `func`；默认只重试可重试的网络错误，其余原样抛给调用方。

    `delays` 可以是每次重试前的等待秒数，也可以是 `(异常, 第几次) -> 秒数` 的函数
    —— 后者用于「429 要等更久」这类与异常有关的等待策略。
    `retry_when` 决定哪些异常值得再试，默认 `retryable`。
    """
    sleeper = sleep or time.sleep
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - 是否重试由 retry_when 决定，其余原样抛
            last = exc
            if not retry_when(exc) or attempt == attempts - 1:
                raise
            sleeper(delays(exc, attempt) if callable(delays) else delays[attempt])
    raise RuntimeError(f"请求连续 {attempts} 次失败：{last}")  # pragma: no cover


def _throttle() -> None:
    """两次请求之间至少间隔 _MIN_INTERVAL 秒。"""
    with _THROTTLE_LOCK:
        wait = _MIN_INTERVAL - (time.monotonic() - _LAST_REQUEST[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST[0] = time.monotonic()


def _batch_delay(exc: BaseException, attempt: int) -> float:
    """批量接口的等待：429 每小时等得更久，其余网络错误按 0.8s、1.6s。"""
    unit = 4.0 if _status(exc) == RATE_LIMITED else 0.8
    return unit * (attempt + 1)


def _request(url: str, *, timeout: int) -> bytes:
    _throttle()
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def get_json(
    url: str,
    params: dict[str, str],
    *,
    timeout: int = 30,
    tries: int = 3,
) -> dict[str, Any]:
    """抓取 JSON 对象；服务端临时错误重试，429 等更久，567 与 4xx 直接失败。"""
    target = f"{url}?{urllib.parse.urlencode(params)}"

    def load() -> dict[str, Any]:
        payload = json.loads(_request(target, timeout=timeout).decode("utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError(f"接口返回不是对象：{url}")
        return payload

    try:
        return retry_call(load, attempts=tries, delays=_batch_delay)
    except Exception as exc:  # noqa: BLE001 - 统一附上 URL 与重试次数后抛出
        raise RuntimeError(f"请求失败（重试 {tries} 次）：{url}：{exc}") from exc


def get_text(url: str, *, timeout: int = 45, tries: int = 3, encoding: str = "utf-8") -> str:
    """抓取网页文本；重试与节流与 get_json 共用。"""

    def load() -> str:
        return _request(url, timeout=timeout).decode(encoding, errors="ignore")

    try:
        return retry_call(load, attempts=tries, delays=_batch_delay)
    except Exception as exc:  # noqa: BLE001 - 统一附上 URL 与重试次数后抛出
        raise RuntimeError(f"请求失败（重试 {tries} 次）：{url}：{exc}") from exc


__all__ = [
    "BATCH_DELAYS",
    "RETRY_DELAYS",
    "UA",
    "get_json",
    "get_text",
    "retry_call",
    "retryable",
]

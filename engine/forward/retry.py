"""联网请求的有限重试。

前向更新只依赖公开接口，网络抖动（超时、半截响应、对端断开）不应把一次更新
直接判死。同一请求最多尝试 4 次：首次失败后间隔约 2s、5s、10s 再试；四次都
失败才把异常抛给调用方，由更新编排记为 `failed`。
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import time
import urllib.error
from typing import Callable, Iterable, TypeVar

T = TypeVar("T")

# 首次 + 3 次重试；与施工单 B4 的“重试 3 次，间隔约 2s、5s、10s”对应。
RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0)


def retryable(exc: BaseException) -> bool:
    """是否属于可以重试的网络错误；编程错误不重试。"""
    seen: set[int] = set()

    def walk(item: BaseException | None) -> bool:
        if item is None or id(item) in seen:
            return False
        seen.add(id(item))
        if isinstance(item, urllib.error.HTTPError):
            # 5xx 与 429 是服务端临时问题；4xx 是请求本身有问题，重试没有意义。
            return item.code >= 500 or item.code == 429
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
    delays: Iterable[float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> T:
    """执行 `func`；网络错误按 delays 重试，每次重试前等待。"""
    waits = tuple(delays if delays is not None else RETRY_DELAYS)
    sleeper = sleep or time.sleep
    attempts = len(waits) + 1
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - 只重试网络类，其他原样抛
            last = exc
            if not retryable(exc) or attempt == attempts - 1:
                raise
            sleeper(waits[attempt])
    raise RuntimeError(f"请求连续 {attempts} 次失败：{last}")  # pragma: no cover


__all__ = ["RETRY_DELAYS", "retry_call", "retryable"]

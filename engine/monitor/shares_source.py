"""除权当天重抓股本用的总股本取数：东方财富 F10 股本结构（最新一期总股本）。

与监测质押换算同源；`engine.monitor.shares_refresh` 在识别到 XR / DR 当天调用。
取数失败异常交给调用方记录原因，不在这里吞掉。
"""

from __future__ import annotations

from typing import Any, Callable

from engine.data import http

TOTAL_SHARES_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/CapitalStockStructure/PageAjax"


def _symbol(code: str) -> str:
    return ("SH" if str(code).zfill(6).startswith("6") else "SZ") + str(code).zfill(6)


def fetch_total_shares(
    code: str, *, timeout: int = 20, get_json: Callable[..., Any] | None = None,
) -> float | None:
    """最新一期总股本（股）；接口没有该字段返回 None，字段不是数值时抛 ValueError。"""
    code = str(code).zfill(6)
    fetch = get_json or http.get_json
    payload = fetch(TOTAL_SHARES_URL, {"code": _symbol(code)}, timeout=timeout)
    rows = payload.get("gbjg") or []
    if not rows or not rows[0].get("TOTAL_SHARES"):
        return None
    raw = rows[0]["TOTAL_SHARES"]
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{code} 总股本不是数值：{raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{code} 总股本不是正数：{raw!r}")
    return value


__all__ = ["TOTAL_SHARES_URL", "fetch_total_shares"]

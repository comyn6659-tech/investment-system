"""银行历史位置：用「今天的市净率」在已完成月份的月末序列里算分位（v3.0 修订 1）。

序列文件 `data/bank-pool/valuation-v2/history.csv.gz`：旧段来自东方财富，新段由每日更新
每月追加（`engine/monitor/bank_inputs.py`）。分位 ＝ 序列中严格低于今天市净率的月数 ÷ 月数；
取最近 max_months 个月，少于 min_months 个月不给分位。序列最后一个月比今天早
stale_months 个月以上算过期。股息率与股息率分位同源（序列最新 12 个月每股分红 ÷ 今天股价），
只展示。本模块只读表、只做描述性统计，不写账本。
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from typing import Any

from engine.pools.tables import read_table
from engine.valuation.bank_table import current_history
from engine.valuation.numbers import to_float


def _month_index(month: str) -> int | None:
    try:
        year, mon = str(month)[:7].split("-")
        return int(year) * 12 + int(mon)
    except (ValueError, TypeError):
        return None


@lru_cache(maxsize=1)
def _rows() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in read_table(current_history()):
        grouped.setdefault(str(row.get("code")).zfill(6), []).append(dict(row))
    for items in grouped.values():
        items.sort(key=lambda item: str(item.get("month") or ""))
    return grouped


def series(code: str) -> list[dict[str, Any]]:
    """一家银行的月末序列（按月份升序）；没有时返回空列表。"""
    return _rows().get(str(code).zfill(6), [])


def history_digest(*, before_month: str | None) -> str:
    """从序列起点到 before_month 之前的行哈希：月末补一行时旧记录仍可复算。

    同一口径在写账本追溯与复算校验两边用；缺失（比 before_month 新的）行不算在内。
    """
    rows = [
        row for row in read_table(current_history())
        if before_month is None or str(row.get("month") or "") < before_month
    ]
    payload = [
        [
            str(row.get("code")).zfill(6), str(row.get("month") or ""),
            str(row.get("date") or ""), str(row.get("close") or ""),
            str(row.get("pb") or ""), str(row.get("trailing_dps") or ""),
            str(row.get("dividend_yield") or ""),
        ]
        for row in rows
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=False).encode("utf-8")
    ).hexdigest()


def _completed(items: list[dict[str, Any]], price_month: str, max_months: int) -> list[dict[str, Any]]:
    """价格月份之前、有市净率的最近 max_months 个月；未完成的当月不算。"""
    usable = [
        row for row in items
        if str(row.get("month") or "") < price_month and to_float(row.get("pb")) is not None
    ]
    return usable[-max_months:]


def _percentile(values: list[float], current: float) -> float:
    """严格低于当前值的占比（百分数）。"""
    return 100.0 * sum(1 for value in values if value < current) / len(values)


def _latest_series_month(items: list[dict[str, Any]]) -> str | None:
    """最后一个有市净率的月份；没有数的空行不算，过期判断看它。"""
    months = [
        str(row.get("month") or "") for row in items
        if row.get("month") and to_float(row.get("pb")) is not None
    ]
    return max(months) if months else None


def position(
    code: str, *, price: float | None, bvps: float | None, price_date: str | None,
    today_month: str, min_months: int, max_months: int, stale_months: int,
) -> dict[str, Any]:
    """一家银行的历史位置：今天的市净率、分位、股息率与分位；缺数时写清状态。"""
    items = series(code)
    if not items:
        return {
            "status": "missing", "months": 0, "start": None, "end": None,
            "pb": None, "pb_percentile": None, "dy": None, "dy_percentile": None,
            "dy_month": None, "detail": "没有月末市净率序列",
        }
    pb = (price / bvps) if price is not None and bvps else None
    price_month = str(price_date or today_month)[:7]
    completed = _completed(items, price_month, max_months)
    months = len(completed)
    start = str(completed[0]["month"]) if completed else None
    end = str(completed[-1]["month"]) if completed else None
    latest_month = _latest_series_month(items)
    gap = (
        _month_index(today_month) - _month_index(latest_month)
        if latest_month and _month_index(today_month) is not None else None
    )
    detail = None
    status = "ok"
    if months < min_months:
        status = "insufficient"
        detail = f"可用月末序列 {months} 个月，不足 {min_months} 个月"
    elif gap is not None and gap > stale_months:
        status = "stale"
        detail = f"序列最后一个月 {latest_month}，比今天早 {gap} 个月（上限 {stale_months} 个月）"
    elif pb is None:
        detail = "缺现价或每股净资产，算不出今天的市净率"
    pb_percentile = None
    if status == "ok" and pb is not None:
        pb_percentile = _percentile([float(to_float(row["pb"])) for row in completed], pb)
    dy = dy_percentile = None
    dy_month = None
    if status == "ok" and price:
        dividend_row = next(
            (row for row in reversed(completed)
             if to_float(row.get("trailing_dps")) is not None),
            None,
        )
        if dividend_row is not None:
            dividend = to_float(dividend_row.get("trailing_dps"))
            dy = dividend / float(price)
            dy_month = str(dividend_row.get("month") or "")
            yields = [to_float(row.get("dividend_yield")) for row in completed]
            usable = [float(value) for value in yields if value is not None]
            if usable:
                dy_percentile = _percentile(usable, dy)
    return {
        "status": status, "months": months, "start": start, "end": end,
        "pb": pb, "pb_percentile": pb_percentile, "dy": dy, "dy_percentile": dy_percentile,
        "dy_month": dy_month, "detail": detail,
    }


def window_text(item: dict[str, Any]) -> str:
    """分位窗口的写法：起始年月与实际月数（如「2018-01 以来（106 个月）」）。"""
    start = str(item.get("start") or "")
    months = int(item.get("months") or 0)
    if not start or not months:
        return "可得月末序列"
    return f"{start} 以来（{months} 个月）"


def percentile_line(item: dict[str, Any], *, low: float, high: float) -> str:
    """卡片上的一行分位：市净率分位参与结论，股息率与分位只展示。"""
    if item.get("status") == "ok" and item.get("pb_percentile") is not None:
        pb = to_float(item.get("pb"))
        dy = item.get("dy")
        dy_pct = item.get("dy_percentile")
        text = (
            f"市净率 {pb:.2f} 倍，处于 {window_text(item)}{item['pb_percentile']:.1f}% 分位"
            f"（低于 {low:.0f}% 为低位、高于 {high:.0f}% 为高位）"
        )
        if dy is not None:
            cutoff = f"，分红截至 {item['dy_month']}" if item.get("dy_month") else ""
            text += f"；股息率 {dy:.2%}{cutoff}" + (
                f"（{dy_pct:.1f}% 分位，只展示）" if dy_pct is not None else "（只展示）"
            )
        return text
    if item.get("status") == "insufficient":
        return f"分位：{item.get('detail') or '月末序列不足'}，未计算分位（不给结论）"
    if item.get("status") == "stale":
        return f"分位：{item.get('detail') or '序列过期'}（不给结论）"
    if item.get("detail"):
        return f"分位：{item['detail']}"
    return "分位：暂无可用历史估值序列（不给结论）"


__all__ = [
    "history_digest", "percentile_line", "position", "series", "window_text",
]

"""前向数据的缺口窗口：交易日、已结束自然周与已结束月份。

施工单 B1 要求回看最近 30 个交易日。这里只做“应有哪些日期”的纯日期计算，
不读账本、不联网；各数据模块拿它与已有记录比较。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from engine.forward.calendar import is_trading_day, previous_trading_day

TZ = ZoneInfo("Asia/Singapore")
LOOKBACK_TRADING_DAYS = 30


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(TZ)


def latest_completed_trading_day(now: datetime | None = None, *, cutoff_hour: int = 17) -> date:
    """最近一个已收盘、且官方数据通常已发布的交易日。

    交易日 17:00 后算当天，否则算上一个交易日；周末/节假日回退。
    """
    clock = _now(now)
    day = clock.date()
    if is_trading_day(day) and clock.hour >= cutoff_hour:
        return day
    return previous_trading_day(day - timedelta(days=1))


def trading_days(start: date, end: date) -> list[date]:
    if end < start:
        return []
    output: list[date] = []
    cursor = start
    while cursor <= end:
        if is_trading_day(cursor):
            output.append(cursor)
        cursor += timedelta(days=1)
    return output


def last_n_trading_days(end: date, count: int = LOOKBACK_TRADING_DAYS) -> list[date]:
    output: list[date] = []
    cursor = end
    # 日历只版本化到 2026 年；继续向前的年份按周末判断即可。
    while len(output) < count and cursor >= date(1990, 1, 1):
        if is_trading_day(cursor):
            output.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(output)


def trading_day_window(
    end: date, *, first: str | date | None = None, count: int = LOOKBACK_TRADING_DAYS
) -> list[date]:
    """回看窗口内的交易日。

    有已有记录时，窗口从“最早记录”与“30 个交易日前”的较晚者开始：首次建档前的
    日期属于尚未纳入记录的历史，不当作本系统的缺口；建档后缺的每一天都算。
    没有已有记录时只要求最新一个已完成交易日（首次运行不回溯 30 天）。
    """
    if first is None:
        return [end]
    first_day = first if isinstance(first, date) else date.fromisoformat(str(first)[:10])
    start = last_n_trading_days(end, count)[0]
    return trading_days(max(start, first_day), end)


def completed_weeks(end: date, *, first: str | date | None = None) -> list[dict[str, str]]:
    """窗口内已结束的自然周（以该周最后一个交易日收盘为准）。"""
    days = trading_day_window(end, first=first)
    grouped: dict[str, date] = {}
    for day in days:
        iso = day.isocalendar()
        key = f"{iso.year}-W{iso.week:02d}"
        grouped[key] = day
    output = []
    for key in sorted(grouped):
        last = grouped[key]
        # 自然周以周五结束（周五逢节假日则用该周最后一个交易日）。
        # 周三、周四运行时不能把当周当成“已结束”。
        friday = last + timedelta(days=4 - last.weekday())
        if friday <= end:
            output.append({"week": key, "date": last.isoformat()})
    return output


def completed_months(end: date, *, first: str | date | None = None) -> list[dict[str, str]]:
    """窗口内已经结束的自然月（当月不算）。"""
    days = trading_day_window(end, first=first)
    if not days:
        return []
    start = days[0]
    output: list[dict[str, str]] = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        if cursor.month == 12:
            next_month = date(cursor.year + 1, 1, 1)
        else:
            next_month = date(cursor.year, cursor.month + 1, 1)
        month_end = next_month - timedelta(days=1)
        if month_end <= end:
            output.append({"month": f"{cursor.year:04d}-{cursor.month:02d}", "end": month_end.isoformat()})
        cursor = next_month
    return output


def gap(
    kind: str,
    key: str,
    *,
    label: str,
    detail: str,
    reason: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"kind": kind, "key": key, "label": label, "detail": detail}
    if reason:
        item["reason"] = reason
    return item


def key_set(items: Iterable[dict[str, Any]]) -> set[str]:
    return {str(item.get("key")) for item in items}


__all__ = [
    "LOOKBACK_TRADING_DAYS",
    "completed_months",
    "completed_weeks",
    "gap",
    "last_n_trading_days",
    "latest_completed_trading_day",
    "trading_day_window",
    "trading_days",
]

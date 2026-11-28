"""复盘取数：个股后复权日 K（东方财富 fqt=2）与中证全收益指数日线。

只供复盘命令使用：按代码一次取一段区间的收盘价，返回按日期排序的 (日期, 收盘价)；
联网失败由调用方记录原因，不静默跳过。纯取数，不在本模块算任何回报。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable

from engine.data.http import get_json

KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
CSI_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
KLINE_FIELDS = "f51,f52,f53,f54,f55,f56,f57,f58"


class MarketHistoryError(RuntimeError):
    """复盘取数失败：代码、区间与失败原因。"""


def secid(code: str) -> str:
    """东方财富行情代码：沪市 1.xxxxxx，深市与创业板 0.xxxxxx。"""
    text = str(code).zfill(6)
    return f"1.{text}" if text.startswith(("6", "9")) else f"0.{text}"


def _payload_rows(payload: dict[str, Any], *, url: str) -> list[Any]:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise MarketHistoryError(f"接口没有返回数据：{url}")
    rows = data.get("klines")
    if not isinstance(rows, list):
        raise MarketHistoryError(f"接口缺少日 K 列表：{url}")
    return rows


def fetch_adjusted_closes(
    code: str, *, start: str, end: str, timeout: int = 30,
) -> tuple[tuple[str, float], ...]:
    """东方财富后复权（fqt=2）日 K 收盘价；start/end 为 YYYYMMDD。"""
    payload = get_json(
        KLINE_URL,
        {
            "secid": secid(code), "klt": "101", "fqt": "2",
            "beg": start.replace("-", ""), "end": end.replace("-", ""),
            "lmt": "1000000", "fields1": "f1,f2,f3,f4,f5,f6", "fields2": KLINE_FIELDS,
        },
        timeout=timeout,
    )
    closes: dict[str, float] = {}
    for row in _payload_rows(payload, url=KLINE_URL):
        parts = str(row).split(",")
        if len(parts) < 3:
            continue
        day = parts[0].strip()
        try:
            closes[day] = float(parts[2])
        except (TypeError, ValueError):
            continue
    if not closes:
        raise MarketHistoryError(f"{code} 在 {start}–{end} 没有后复权日 K")
    return tuple(sorted(closes.items()))


def fetch_index_closes(
    index_code: str, *, start: str, end: str, timeout: int = 40,
) -> tuple[tuple[str, float], ...]:
    """中证指数官网全收益指数日线收盘价；start/end 为 YYYYMMDD。"""
    payload = get_json(
        CSI_PERF_URL,
        {
            "indexCode": index_code,
            "startDate": start.replace("-", ""),
            "endDate": end.replace("-", ""),
        },
        timeout=timeout,
    )
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise MarketHistoryError(f"中证指数官网没有返回 {index_code} 的日线")
    closes: dict[str, float] = {}
    for row in rows:
        raw_day = str(row.get("tradeDate") or "")
        if len(raw_day) != 8:
            continue
        day = f"{raw_day[:4]}-{raw_day[4:6]}-{raw_day[6:]}"
        raw = row.get("close")
        if raw is None:
            continue
        try:
            closes[day] = float(raw)
        except (TypeError, ValueError):
            continue
    if not closes:
        raise MarketHistoryError(f"{index_code} 在 {start}–{end} 没有收盘价")
    return tuple(sorted(closes.items()))


def fetch_codes(
    codes: Iterable[str], *, start: date, end: date, note: Any = None,
) -> tuple[dict[str, tuple[tuple[str, float], ...]], dict[str, str]]:
    """逐只抓后复权日 K；返回（成功序列, 失败原因）。失败不中断整批复盘。"""
    series: dict[str, tuple[tuple[str, float], ...]] = {}
    failures: dict[str, str] = {}
    ordered = sorted({str(code).zfill(6) for code in codes})
    for index, code in enumerate(ordered, start=1):
        try:
            series[code] = fetch_adjusted_closes(
                code, start=start.isoformat(), end=end.isoformat()
            )
        except Exception as exc:  # noqa: BLE001 - 单只失败记原因，由报告如实列出
            failures[code] = f"{type(exc).__name__}: {exc}"
        if note is not None and (index % 25 == 0 or index == len(ordered)):
            note(f"个股日 K：{index}/{len(ordered)}（失败 {len(failures)}）")
    return series, failures


__all__ = [
    "CSI_PERF_URL",
    "KLINE_URL",
    "MarketHistoryError",
    "fetch_adjusted_closes",
    "fetch_codes",
    "fetch_index_closes",
    "secid",
]

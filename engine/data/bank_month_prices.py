"""银行月 K 取数（东方财富 klt=103、fqt=0）：只取每年 12 月最后一个交易日的收盘价。

供 `./update --bank-k-anchor` 反解银行板块隐含资金成本；纯取数，不改任何结论。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from engine.data.http import get_json
from engine.data.market_history import KLINE_URL, secid

KLINE_FIELDS = "f51,f52,f53,f54,f55,f56,f57,f58"


class MonthPriceError(RuntimeError):
    """月 K 取数失败：代码、缺的年份与原因。"""


def year_end_closes(klines: Iterable[Any], years: Iterable[int]) -> dict[int, float]:
    """从月 K 行里挑出每年 12 月最后一个交易日的收盘价（行格式：日期,开,收,…）。"""
    wanted = {int(year) for year in years}
    picked: dict[int, tuple[str, float]] = {}
    for row in klines:
        parts = str(row).split(",")
        if len(parts) < 3:
            continue
        day = parts[0].strip()
        try:
            year, price = int(day[:4]), float(parts[2])
        except (TypeError, ValueError):
            continue
        if day[5:7] != "12" or year not in wanted or price <= 0:
            continue
        if year not in picked or day > picked[year][0]:
            picked[year] = (day, price)
    return {year: price for year, (_day, price) in picked.items()}


def fetch_year_end_closes(
    code: str,
    years: Iterable[int],
    *,
    get: Callable[..., Any] | None = None,
    timeout: int = 60,
) -> dict[int, float]:
    """东方财富不复权月 K：取指定年份每年 12 月最后一个交易日收盘价。

    上市晚的银行早年没有行情，只返回已上市的年份；一根都取不到才报错。
    """
    ordered = sorted({int(year) for year in years})
    fetch = get or get_json
    payload = fetch(
        KLINE_URL,
        {
            "secid": secid(code),
            "klt": "103",
            "fqt": "0",
            "beg": f"{ordered[0]}0101",
            "end": f"{ordered[-1]}1231",
            "lmt": "1000000",
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": KLINE_FIELDS,
        },
        timeout=timeout,
    )
    rows = (payload.get("data") or {}).get("klines")
    if not isinstance(rows, list) or not rows:
        raise MonthPriceError(f"{code} 没有返回月 K（{ordered[0]}–{ordered[-1]}）")
    closes = year_end_closes(rows, ordered)
    if not closes:
        raise MonthPriceError(f"{code} 没有 {ordered[0]}–{ordered[-1]} 年的 12 月月末收盘价")
    return closes


__all__ = ["KLINE_FIELDS", "MonthPriceError", "fetch_year_end_closes", "year_end_closes"]

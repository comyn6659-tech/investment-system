"""质押红线的取数口径：已提交基准、明细日期解析、新公告与基准日的新旧比较。

纯计算、不联网：质押明细与总股本由 `engine.monitor.sources` 取来后传进来。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any


@dataclass(frozen=True)
class PledgeBaseline:
    """已提交质押表的基准：主体、比例、报告期、基准日与来源。"""

    committed: dict
    subject: str
    ratio: float | None
    report_date: str
    base_day: date | None
    base_text: str
    source_id: str


@dataclass(frozen=True)
class NewPledge:
    """基准日后新公告算出的质押率，以及说明文字要用的原始数字。"""

    ratio: float
    accum: Any
    holdings: float


def parse_day(value: Any, *, as_of: date | None = None) -> date | None:
    """明细里的日期：完整日期直接用，只有年份按 12-31 且不超过扫描日。"""
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}", text):
        day = date(int(text), 12, 31)
        return min(day, as_of) if as_of else day
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def normalize_holder_name(name: str | None) -> str:
    """股东名去掉空白、统一全角括号与连字符后比较。"""
    text = str(name or "").upper().replace(" ", "").replace("\u3000", "")
    return (
        text.replace("（", "(")
        .replace("）", ")")
        .replace("－", "-")
        .replace("—", "-")
        .replace("–", "-")
    )


def pledge_base_day(
    report_date: str,
    *,
    source_url: str = "",
    snapshot_date: str = "",
    as_of: date | None = None,
) -> date | None:
    """已提交质押表的基准日。

    report_date 是完整日期时直接使用；只有年份时按公告日期推断报告期
    （10 月后公告视为三季报 09-30，4 月前后公告视为上年年报 12-31，其余按半年报 06-30）。
    report_date 缺失时用该池快照的取数日期；仍无则退回扫描日。
    """
    text = str(report_date or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return date.fromisoformat(text)
    if re.fullmatch(r"\d{4}", text):
        year = int(text)
        match = re.search(r"AN(\d{4})(\d{2})(\d{2})", str(source_url or ""))
        if match:
            published = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            if published.month >= 10:
                return date(year, 9, 30)
            if published.month <= 4:
                return date(year, 12, 31)
            return date(year, 6, 30)
        return date(year, 1, 1)
    for fallback in (snapshot_date, as_of.isoformat() if as_of else ""):
        if fallback:
            try:
                return date.fromisoformat(str(fallback)[:10])
            except ValueError:
                continue
    return None


def pledge_baseline(
    committed: dict, *, snapshot_date: str, as_of: date
) -> PledgeBaseline:
    """把已提交质押表的原始行整理成基准；比例为空或非数值时记为 None。"""
    report_date = str(committed.get("report_date") or "")
    ratio = None
    try:
        if committed.get("pledge_ratio") not in (None, ""):
            ratio = float(committed["pledge_ratio"])
    except (TypeError, ValueError):
        ratio = None
    base_day = pledge_base_day(
        report_date,
        source_url=str(committed.get("source_url") or ""),
        snapshot_date=snapshot_date,
        as_of=as_of,
    )
    base_text = base_day.isoformat() if base_day else (report_date or snapshot_date)
    return PledgeBaseline(
        committed=committed,
        subject=str(committed.get("subject") or ""),
        ratio=ratio,
        report_date=report_date,
        base_day=base_day,
        base_text=base_text,
        source_id=str(committed.get("source_id") or "governance.snapshot"),
    )


def new_rows_after(
    rows: list[dict], *, base_day: date | None, as_of: date
) -> list[tuple[date, dict]]:
    """明细里晚于基准日的公告；没有基准日就无法判断新旧，返回空。"""
    output: list[tuple[date, dict]] = []
    for row in rows:
        day = parse_day(row.get("NOTICE_DATE"), as_of=as_of)
        if day is not None and base_day is not None and day > base_day:
            output.append((day, row))
    return output


__all__ = [
    "NewPledge",
    "PledgeBaseline",
    "new_rows_after",
    "normalize_holder_name",
    "parse_day",
    "pledge_base_day",
    "pledge_baseline",
]

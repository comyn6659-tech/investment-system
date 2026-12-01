"""送转除权识别：只认行情名称开头的交易所标记「XR」（送转）与「DR」（送转并分红）。

不按价差猜：大额现金分红（名称带「XD」）也会让昨收与上一交易日收盘价差很多，
按价差判断会把现金除息误记成送转，这些公司会一直「无法判断」到下个财报季。
识别结果只追加到 `data/pool-valuation/ex-rights.jsonl`；估值层按「股本日期早于最近
一次除权日」拒绝给结论，除权当天重抓股本的步骤见 `engine.monitor.shares_refresh`。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from engine.clock import now as clock_now

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
EX_RIGHTS_PATH = ROOT / "data" / "pool-valuation" / "ex-rights.jsonl"
# 交易所除权标记：XR 送转、DR 送转并分红；XD 只分红，不是送转。
EX_RIGHTS_MARKS = ("XR", "DR")


class ExRightsError(RuntimeError):
    """除权记录读写失败：消息里带文件与原因。"""


def detect(rows: Iterable[dict[str, Any]], *, price_date: str) -> list[dict[str, Any]]:
    """识别某日除权：行情名称以 XR / DR 开头就记一笔；XD 与普通名称不记。"""
    output: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("name") or "").strip()
        if name[:2].upper() not in EX_RIGHTS_MARKS:
            continue
        code = str(row.get("code") or "").zfill(6)
        if not code.strip("0"):
            continue
        output.append({"date": str(price_date)[:10], "code": code, "name": name})
    return output


def _existing_keys(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    keys = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ExRightsError(f"{path} 第 {number} 行不是合法 JSON：{exc}") from exc
        keys.add((str(payload.get("code")), str(payload.get("date"))))
    return keys


def append(records: Iterable[dict[str, Any]], *, path: Path | None = None) -> int:
    """只追加除权记录；同一股票同一日期只记一条。返回新增条数。"""
    target = Path(path or EX_RIGHTS_PATH)
    rows = [dict(row) for row in records]
    if not rows:
        return 0
    keys = _existing_keys(target)
    fresh = [row for row in rows if (str(row.get("code")), str(row.get("date"))) not in keys]
    if not fresh:
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        for row in fresh:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(fresh)


def detect_and_append(
    rows: Iterable[dict[str, Any]], *, price_date: str,
    now: datetime | None = None, path: Path | None = None,
) -> int:
    """识别并追加；返回新增条数。"""
    clock = clock_now(default=now)
    records = detect(rows, price_date=price_date)
    for record in records:
        record["detected_at"] = clock.isoformat(timespec="seconds")
    return append(records, path=path)


def annotate_result(result: dict[str, Any], *, now: datetime, latest: Any) -> dict[str, Any]:
    """把「识别并追加除权」的结果写进调用方的步骤结果；失败写原因，不静默跳过。

    `latest` 是返回最新行情快照（含 rows 与 price_date）的函数，由行情层传入；
    识别到的记录一并带回，供每日更新里「重抓股本」一步使用。
    """
    try:
        payload = latest()
        if payload is None:
            result["ex_rights_detected"] = 0
            result["ex_rights_records"] = []
            return result
        records = detect(payload["rows"], price_date=str(payload["price_date"]))
        clock = clock_now(default=now)
        for record in records:
            record["detected_at"] = clock.isoformat(timespec="seconds")
        result["ex_rights_detected"] = append(records)
        result["ex_rights_records"] = records
    except Exception as exc:  # noqa: BLE001 - 除权识别失败要如实记录，不阻断行情刷新
        result["ex_rights_error"] = f"{type(exc).__name__}: {exc}"
    return result


def latest_dates(*, path: Path | None = None) -> dict[str, str]:
    """每只股票最近一次除权日；没有记录返回空字典。"""
    target = Path(path or EX_RIGHTS_PATH)
    if not target.exists():
        return {}
    latest: dict[str, str] = {}
    for number, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ExRightsError(f"{target} 第 {number} 行不是合法 JSON：{exc}") from exc
        code = str(payload.get("code") or "").zfill(6)
        day = str(payload.get("date") or "")
        if code and day and day > latest.get(code, ""):
            latest[code] = day
    return latest


def latest_date(code: str, *, path: Path | None = None) -> str | None:
    return latest_dates(path=path).get(str(code).zfill(6))


def share_stale(code: str, shares_date: str | None, *, path: Path | None = None) -> str | None:
    """股本日期早于最近一次除权日时返回该除权日；否则返回 None。"""
    day = latest_date(code, path=path)
    if not day:
        return None
    if not shares_date or str(shares_date) < day:
        return day
    return None


__all__ = [
    "EX_RIGHTS_MARKS",
    "EX_RIGHTS_PATH",
    "ExRightsError",
    "LIVE_DIR",
    "append",
    "detect",
    "detect_and_append",
    "latest_date",
    "latest_dates",
    "share_stale",
]

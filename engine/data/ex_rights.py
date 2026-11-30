"""送转除权识别：行情里的「昨收」与系统上一交易日收盘价差超过容差就记一笔。

比较只用系统自己记录的收盘价，不拿不同口径的价格互相比较。识别结果只追加到
`data/pool-valuation/ex-rights.jsonl`；估值层按「股本日期早于最近一次除权日」拒绝给结论，
直到财报季刷新股本。2026-11-13 那份行情不是收盘价，明确跳过（审查新 1-5）。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from engine.clock import now as clock_now
from engine.data.trading_calendar import previous_trading_day

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
EX_RIGHTS_PATH = ROOT / "data" / "pool-valuation" / "ex-rights.jsonl"
POLICY_PATH = ROOT / "data" / "policies" / "equity-policy-v2.0.json"
# 11-13 那份行情不是收盘价（与 11-16 的昨收大规模对不上），不参与比较。
UNTRUSTED_CLOSE_DATES = frozenset({"2026-11-13"})


class ExRightsError(RuntimeError):
    """除权记录读写失败：消息里带文件与原因。"""


def policy_tolerance(path: Path | None = None) -> float:
    """识别容差只从个股规则文件读，代码里不另写一份。"""
    node = Path(path or POLICY_PATH)
    try:
        payload = json.loads(node.read_text(encoding="utf-8"))
        value = (payload.get("runtime_parameters") or {})["ex_rights_tolerance"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ExRightsError(f"读不到 ex_rights_tolerance：{node}：{type(exc).__name__}: {exc}") from exc
    return float(value)


def _snapshot_rows(price_date: str, *, live_dir: Path | None = None) -> dict[str, float] | None:
    """系统在某个价格日记录的收盘价；没有快照、或不信任该日价格时返回 None。"""
    if price_date in UNTRUSTED_CLOSE_DATES:
        return None
    base = Path(live_dir or LIVE_DIR)
    manifest_path = base / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = next(
        (item for item in manifest.get("snapshots") or []
         if str(item.get("price_date")) == str(price_date)),
        None,
    )
    if entry is None:
        return None
    payload = json.loads((base / str(entry["file"])).read_text(encoding="utf-8"))
    output = {}
    for row in payload.get("rows") or []:
        try:
            output[str(row["code"]).zfill(6)] = float(row["price"])
        except (KeyError, TypeError, ValueError):
            continue
    return output


def _previous_price_date(price_date: str) -> str | None:
    try:
        day = date.fromisoformat(str(price_date)[:10])
    except ValueError:
        return None
    return previous_trading_day(day - timedelta(days=1)).isoformat()


def detect(
    rows: Iterable[dict[str, Any]], *, price_date: str, tolerance: float,
    live_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """识别某日除权：昨收 ÷ 系统上一交易日收盘 − 1 的绝对值超过容差。"""
    previous_date = _previous_price_date(price_date)
    if previous_date is None:
        return []
    recorded = _snapshot_rows(previous_date, live_dir=live_dir)
    if not recorded:
        return []
    output: list[dict[str, Any]] = []
    for row in rows:
        code = str(row.get("code") or "").zfill(6)
        previous_close = row.get("previous_close")
        recorded_close = recorded.get(code)
        if previous_close in (None, "") or recorded_close is None or recorded_close <= 0:
            continue
        difference = float(previous_close) / recorded_close - 1.0
        if abs(difference) <= float(tolerance):
            continue
        output.append({
            "date": str(price_date)[:10],
            "code": code,
            "name": str(row.get("name") or ""),
            "previous_close": float(previous_close),
            "recorded_close": recorded_close,
            "difference": round(difference, 6),
            "tolerance": float(tolerance),
        })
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
    rows: Iterable[dict[str, Any]], *, price_date: str, tolerance: float,
    now: datetime | None = None, path: Path | None = None, live_dir: Path | None = None,
) -> int:
    """识别并追加；返回新增条数。"""
    clock = clock_now(default=now)
    records = detect(rows, price_date=price_date, tolerance=tolerance, live_dir=live_dir)
    for record in records:
        record["detected_at"] = clock.isoformat(timespec="seconds")
    return append(records, path=path)


def annotate_result(
    result: dict[str, Any], *, tolerance: float | None, now: datetime,
    latest: Any, live_dir: Path | None = None,
) -> dict[str, Any]:
    """把「识别并追加除权」的结果写进调用方的步骤结果；失败写原因，不静默跳过。

    `latest` 是返回最新行情快照（含 rows 与 price_date）的函数，由行情层传入。
    """
    if tolerance is None:
        return result
    try:
        payload = latest()
        if payload is None:
            result["ex_rights_detected"] = 0
            return result
        result["ex_rights_detected"] = detect_and_append(
            payload["rows"], price_date=str(payload["price_date"]),
            tolerance=float(tolerance), now=now, live_dir=live_dir,
        )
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
    "EX_RIGHTS_PATH",
    "ExRightsError",
    "LIVE_DIR",
    "UNTRUSTED_CLOSE_DATES",
    "append",
    "detect",
    "detect_and_append",
    "latest_date",
    "latest_dates",
    "policy_tolerance",
    "share_stale",
]

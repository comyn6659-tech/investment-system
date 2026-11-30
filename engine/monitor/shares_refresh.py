"""除权当天重抓股本：对当天新记的 XR / DR 公司取一次总股本，写进 live 股本更新。

个股的估值从 `engine.data.live_shares` 读这份更新（股本与股本日期），银行还要把
输入表里的股本、每股净资产与市净率一起重算（`engine.monitor.bank_share_updates`）。
取不到的不写，估值层照旧「无法判断（[日期] 除权，股本未更新）」；失败原因写进步骤结果。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from engine.clock import now as clock_now
from engine.data import live_shares
from engine.monitor.bank_share_updates import apply_share_updates
from engine.monitor.shares_source import fetch_total_shares

SOURCE_ID = "eastmoney.f10.equity"


def _latest_dates(records: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """本次识别到的除权公司 → 最近一次除权日（同一天重复识别只算一次）。"""
    output: dict[str, str] = {}
    for record in records:
        code = str(record.get("code") or "").zfill(6)
        day = str(record.get("date") or "")[:10]
        if code and day and day > output.get(code, ""):
            output[code] = day
    return output


def _pending(
    dates: Mapping[str, str], *, live_path: Path | None,
) -> dict[str, str]:
    """还没更新过股本的除权公司；live 股本日期已不早于除权日的不再重抓。"""
    current = live_shares.latest(path=live_path)
    output: dict[str, str] = {}
    for code, day in dates.items():
        updated = current.get(code)
        if updated is not None and str(updated["shares_date"]) >= day:
            continue
        output[code] = day
    return output


def refresh_ex_rights_shares(
    records: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    source: Callable[[str], float | None] | None = None,
    dry_run: bool = False,
    live_path: Path | None = None,
    bank_dir: Path | None = None,
) -> dict[str, Any]:
    """对当天新记的除权公司重抓总股本；返回更新的代码与取不到的原因。"""
    clock = clock_now(default=now)
    dates = _latest_dates(records)
    if not dates:
        return {"status": "skipped", "reason": "当天没有新记的除权"}
    pending = _pending(dates, live_path=live_path)
    if not pending:
        return {"status": "skipped", "reason": "除权股本已更新过"}
    if dry_run:
        return {
            "status": "skipped", "reason": "dry-run 不重抓股本",
            "codes": sorted(pending),
        }
    from engine.valuation.bank_table import bank_pool_codes

    fetch = source or fetch_total_shares
    stamp = clock.isoformat(timespec="seconds")
    shares_date = clock.date().isoformat()
    updates: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, str]] = []
    for code, day in sorted(pending.items()):
        try:
            shares = fetch(code)
        except Exception as exc:  # noqa: BLE001 - 单家取不到记原因，不静默跳过
            failures.append({"code": code, "date": day, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if not shares or float(shares) <= 0:
            failures.append({"code": code, "date": day, "reason": "接口没有总股本"})
            continue
        updates[code] = {
            "code": code, "total_shares": float(shares), "shares_date": shares_date,
            "source": SOURCE_ID, "fetched_at": stamp,
        }
    added = live_shares.append(list(updates.values()), path=live_path) if updates else 0
    pool_codes = bank_pool_codes()
    bank_updates = {code: row for code, row in updates.items() if code in pool_codes}
    bank = apply_share_updates(bank_updates, bank_dir=bank_dir, now=clock) if bank_updates else {
        "updated": [], "failures": [], "file": None,
    }
    failures += [{"code": "", "date": "", "reason": item} for item in bank["failures"]]
    result: dict[str, Any] = {
        "status": "error" if failures else "ok",
        "codes": sorted(updates),
        "updated": added,
        "bank_codes": list(bank["updated"]),
        "failures": failures,
    }
    if failures:
        result["reason"] = "；".join(
            f"{item['code'] or '银行输入表'} {item['reason']}" for item in failures[:4]
        )
    return result


__all__ = ["SOURCE_ID", "refresh_ex_rights_shares"]

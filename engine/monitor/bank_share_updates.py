"""除权当天重抓股本后刷新银行估值输入：股本、每股净资产、市净率与股本日期。

输入表写成新的不可变文件，清单 `current_inputs` 指向它；旧表保留。
个股不走这里（估值的股本从 `engine.data.live_shares` 读）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from engine.clock import now as clock_now
from engine.data.jsonio import write_json
from engine.data.numeric import optional_float
from engine.pools.tables import read_table, write_table
from engine.valuation.bank_table import current_inputs, input_rows

ROOT = Path(__file__).resolve().parent.parent.parent


def _xr_row(
    row: dict[str, Any], *, record: dict[str, Any], stamp: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """按重抓的股本重算一行银行输入；返回（新行, 失败原因）。"""
    code = str(row.get("code") or "").zfill(6)
    shares = optional_float(record.get("total_shares"))
    equity = optional_float(row.get("parent_equity"))
    if shares is None or shares <= 0:
        return None, f"{code} 重抓的总股本无效"
    if equity is None:
        return None, f"{code} 输入表缺归母净资产，无法重算每股净资产"
    item = dict(row)
    other = optional_float(item.get("other_equity_tool")) or 0.0
    item["shares"] = shares
    item["bvps"] = (equity - other) / shares
    item["shares_date"] = str(record.get("shares_date") or stamp)[:10]
    price = optional_float(item.get("price"))
    item["pb_current"] = (price / float(item["bvps"])) if price and item["bvps"] else None
    return item, None


def apply_share_updates(
    updates: dict[str, dict[str, Any]],
    *,
    bank_dir: Path | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """除权当天重抓股本后，刷新命中银行的股本、每股净资产与市净率（只改这几家）。

    输入表写成新的不可变文件，清单 `current_inputs` 指向它；旧表保留。表里没有的代码
    （个股）跳过，不在银行这一步报失败。
    """
    clock = clock_now(default=now)
    if not updates:
        return {"updated": [], "failures": [], "file": None}
    valuation_dir = Path(bank_dir or ROOT / "data" / "bank-pool") / "valuation-v2"
    rows = read_table(current_inputs(valuation_dir))
    positions = {str(row.get("code") or "").zfill(6): index for index, row in enumerate(rows)}
    columns = list(rows[0].keys()) if rows else []
    if "shares_date" not in columns:
        columns.append("shares_date")
    stamp = clock.isoformat(timespec="seconds")
    updated: list[str] = []
    failures: list[str] = []
    for code, record in sorted(updates.items()):
        position = positions.get(str(code).zfill(6))
        if position is None:
            continue
        item, problem = _xr_row(rows[position], record=record, stamp=stamp)
        if problem:
            failures.append(problem)
            continue
        rows[position] = item
        updated.append(str(code).zfill(6))
    if not updated:
        return {"updated": [], "failures": failures, "file": None}
    target = valuation_dir / f"inputs-{clock.date().isoformat()}-xr.csv.gz"
    if dry_run:
        return {"updated": updated, "failures": failures, "file": str(target)}
    meta = write_table(
        target,
        rows,
        columns,
        metadata={
            "table_id": f"inputs-{clock.date().isoformat()}-xr",
            "kind": "bank_valuation_inputs",
            "source_id": "bank.valuation.inputs",
            "publisher": "东方财富（股本结构）",
            "definition_note": "除权当天按重抓的总股本刷新股本、每股净资产与市净率；其它字段不动。",
            "generated_at": stamp,
        },
    )
    manifest_path = valuation_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tables = [entry for entry in manifest.get("tables") or [] if entry.get("file") != target.name]
    manifest.update({
        "generated_at": meta["generated_at"],
        "current_inputs": target.name,
        "current_history": manifest.get("current_history") or "history.csv.gz",
        "inputs_rows": len(rows),
        "in_scope": sum(1 for row in rows if str(row.get("in_scope")) == "True"),
        "tables": [*tables, dict(meta)],
    })
    write_json(manifest_path, manifest)
    input_rows.cache_clear()
    return {"updated": updated, "failures": failures, "file": str(target)}


__all__ = ["apply_share_updates"]

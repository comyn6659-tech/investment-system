"""财报季刷新银行估值输入表（v2.2）。

只更新由财报/行情决定的字段：报告期、归母净资产、每股净资产、市净率、股本、价格，
以及年报季的 ROE 序列（净利润 ÷ 平均归母净资产）。不良率、拨备覆盖率仍来自银行池
年度快照，不在财报季内改动。

新表写成 `inputs-<报告期>.csv.gz`，旧 `inputs.csv.gz` 不动；清单 `current_inputs`
指向新表，历史账本记录仍按旧路径与哈希复算。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from engine.clock import now as clock_now
from engine.data.jsonio import write_json
from engine.data.numeric import optional_float
from engine.pools.tables import read_table, write_table
from engine.valuation.bank import current_inputs
from engine.valuation.batch import BatchStore

ROOT = Path(__file__).resolve().parent.parent.parent
ROE_EXTRA_COLUMNS = ("roe_latest", "financial_period")


@dataclass(frozen=True)
class RefreshResult:
    period: str
    file: Path
    rows_updated: int
    roe_years: list[int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "file": str(self.file),
            "rows_updated": self.rows_updated,
            "roe_years": list(self.roe_years),
        }


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _roe_series(annual: dict[int, dict[str, Any]]) -> dict[int, float]:
    """逐年 ROE：当年净利润 ÷ （上年与当年归母净资产的平均）。"""
    output: dict[int, float] = {}
    years = sorted(annual)
    for index, year in enumerate(years):
        row = annual[year]
        profit = optional_float(row.get("PARENT_NETPROFIT"))
        equity = optional_float(row.get("TOTAL_PARENT_EQUITY"))
        if profit is None or equity is None:
            continue
        previous = None
        if index:
            previous = optional_float(annual[years[index - 1]].get("TOTAL_PARENT_EQUITY"))
        if previous is None:
            continue
        average = (previous + equity) / 2.0
        if average <= 0:
            continue
        output[year] = profit / average
    return output


def _write_roe_fields(
    item: dict[str, Any],
    *,
    annual: dict[int, dict[str, Any]],
    columns: list[str],
    roe_years: set[int],
) -> None:
    """把年度 ROE 序列与最近 3/5 年均值写进一行；新增年份列记在 columns 里。"""
    series = _roe_series(annual)
    if not series:
        return
    for year, value in series.items():
        key = f"roe_{year}"
        if key not in columns:
            columns.append(key)
        item[key] = round(value, 6)
        roe_years.add(year)
    latest = series[max(series)]
    recent = [series[year] for year in sorted(series)[-3:]]
    five = [series[year] for year in sorted(series)[-5:]]
    item["roe_latest"] = round(latest, 6)
    item["roe_3y_avg"] = round(_mean(recent) or latest, 6)
    item["roe_5y_avg"] = round(_mean(five) or latest, 6)
    item["roe_5y_min"] = round(min(five), 6)
    item["loss_years_7"] = sum(
        1
        for year in sorted(series)[-7:]
        if (optional_float((annual.get(year) or {}).get("PARENT_NETPROFIT")) or 0) < 0
    )


def _refresh_row(
    item: dict[str, Any],
    *,
    batch: BatchStore,
    period: str,
    columns: list[str],
    roe_years: set[int],
) -> bool:
    """按最新财报刷新一行；该行缺新报表或缺关键字段时原样保留，返回是否更新。"""
    code = str(item.get("code") or "").zfill(6)
    if not batch.has_period(code, period):
        return False
    balance = batch.balance.get(period, {}).get(code) or {}
    equity = optional_float(balance.get("TOTAL_PARENT_EQUITY"))
    shares = batch.shares_for(code) or optional_float(item.get("shares"))
    other = optional_float(item.get("other_equity_tool")) or 0.0
    price, price_date = batch.price_for(code)
    if equity is None or not shares or shares <= 0:
        return False
    item["report_date"] = period
    item["parent_equity"] = equity
    item["shares"] = shares
    if price is not None:
        item["price"] = price
    item["price_date"] = price_date or str(item.get("price_date") or "")
    item["bvps"] = (equity - other) / shares
    if price is not None and item["bvps"]:
        item["pb_current"] = price / float(item["bvps"])
    _write_roe_fields(
        item, annual=batch.annual_rows(code), columns=columns, roe_years=roe_years
    )
    item["financial_period"] = period
    return True


def _write_inputs(
    valuation_dir: Path,
    *,
    target: Path,
    output: list[dict[str, Any]],
    columns: list[str],
    period: str,
    clock: datetime,
) -> None:
    """写新输入表并把清单 `current_inputs` 指向它；旧表与历史记录保留。"""
    meta = write_table(
        target,
        output,
        columns,
        metadata={
            "table_id": f"inputs-{period}",
            "kind": "bank_valuation_inputs",
            "report_date": period,
            "source_id": "bank.valuation.inputs",
            "publisher": "东方财富",
            "definition_note": "银行 v2.2 估值输入；财报季刷新资产负债表口径与 ROE 序列。",
            "generated_at": clock.isoformat(timespec="seconds"),
        },
    )
    manifest_path = valuation_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    periods = [
        entry for entry in manifest.get("periods") or [] if str(entry.get("period")) != period
    ]
    periods.append({"period": period, "file": target.name, "generated_at": meta["generated_at"]})
    tables = [entry for entry in manifest.get("tables") or [] if entry.get("file") != target.name]
    tables.append(dict(meta))
    manifest.update(
        {
            "generated_at": meta["generated_at"],
            "current_inputs": target.name,
            "current_history": manifest.get("current_history") or "history.csv.gz",
            "financial_period": period,
            "inputs_rows": len(output),
            "in_scope": sum(1 for row in output if str(row.get("in_scope")) == "True"),
            "periods": periods,
            "tables": tables,
        }
    )
    write_json(manifest_path, manifest)


def refresh_inputs(
    *,
    batch: BatchStore | None = None,
    bank_dir: Path | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> RefreshResult:
    """按最新批量快照刷新全部银行行的估值输入；`dry_run` 只算不写。"""
    clock = clock_now(default=now)
    valuation_dir = Path(bank_dir or ROOT / "data" / "bank-pool") / "valuation-v2"
    inputs_path = current_inputs(valuation_dir)
    rows = read_table(inputs_path)
    if not rows:
        raise RuntimeError(f"银行估值输入为空：{inputs_path}")
    batch = batch or BatchStore()
    period = str(
        batch.earnings_latest_period or (batch.report_periods[-1] if batch.report_periods else "")
    )
    if not period:
        raise RuntimeError("批量快照没有可用的报告期")
    columns = list(rows[0].keys())
    for extra in ROE_EXTRA_COLUMNS:
        if extra not in columns:
            columns.append(extra)

    updated = 0
    roe_years: set[int] = set()
    output: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if _refresh_row(item, batch=batch, period=period, columns=columns, roe_years=roe_years):
            updated += 1
        output.append(item)

    target = valuation_dir / f"inputs-{period}.csv.gz"
    if not dry_run:
        _write_inputs(
            valuation_dir,
            target=target,
            output=output,
            columns=columns,
            period=period,
            clock=clock,
        )
    return RefreshResult(
        period=period, file=target, rows_updated=updated, roe_years=sorted(roe_years)
    )


__all__ = ["RefreshResult", "refresh_inputs"]

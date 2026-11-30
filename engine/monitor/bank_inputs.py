"""财报季刷新银行估值输入表；每月追加月末市净率序列。

财报季只更新由财报/行情决定的字段：报告期、归母净资产、每股净资产、市净率、股本、价格，
以及年报季的 ROE 序列（净利润 ÷ 平均归母净资产）。不良率、拨备覆盖率仍来自银行池
年度快照，不在财报季内改动。

每月第一次每日更新时，给 42 家银行写上个月月末一行市净率序列（v3.0 修订 1）：
月末收盘价取系统自己的日行情记录，pb ＝ 收盘价 ÷ 普通股每股净资产，trailing_dps 沿用
上一行，并把 `source` 标成 system（旧段 eastmoney）。取不到收盘价的月份留空，不估算。
该月已有的行如果日期早于系统该月最后一个行情日（东方财富的月中行就是这种），视为
未完成月份，用月末行整体替换；已经到月末的月份不重写。
表写成不可变的新文件，清单 `current_history` 指向它；旧表不动，历史账本按旧段哈希复算。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from engine.clock import now as clock_now
from engine.data.jsonio import write_json
from engine.data.numeric import optional_float
from engine.pools.tables import read_table, write_table
from engine.valuation.bank import current_inputs
from engine.valuation.bank_table import current_history
from engine.valuation.batch import BatchStore

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
ROE_EXTRA_COLUMNS = ("roe_latest", "financial_period")
HISTORY_SOURCE_EASTMONEY = "eastmoney"
HISTORY_SOURCE_SYSTEM = "system"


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
            "definition_note": "银行估值输入；财报季刷新资产负债表口径与 ROE 序列。",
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


@dataclass(frozen=True)
class HistoryAppend:
    """月末序列追加结果：目标月份、写入行数、取不到收盘价的行数。"""

    month: str
    rows_written: int
    rows_without_price: int
    file: Path | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "month": self.month, "rows_written": self.rows_written,
            "rows_without_price": self.rows_without_price,
            "file": str(self.file) if self.file else None,
        }


def _previous_month(day: date) -> str:
    year, month = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    return f"{year:04d}-{month:02d}"


def _month_end_quotes(month: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    """该月最后一个系统行情快照：code → 行情行；没有快照返回空字典。"""
    manifest_path = LIVE_DIR / "manifest.json"
    if not manifest_path.exists():
        return {}, None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = [
        entry for entry in manifest.get("snapshots") or []
        if str(entry.get("price_date") or "")[:7] == month
    ]
    if not entries:
        return {}, None
    entry = max(entries, key=lambda item: str(item.get("price_date") or ""))
    payload = json.loads((LIVE_DIR / str(entry["file"])).read_text(encoding="utf-8"))
    return {
        str(row.get("code")).zfill(6): row for row in payload.get("rows") or []
    }, str(entry.get("price_date") or "")


def _last_trailing_dividend(rows: list[dict[str, Any]]) -> dict[str, str]:
    """每家银行序列里最新的近 12 个月每股分红；新行沿用上一行。"""
    output: dict[str, str] = {}
    for row in rows:
        code = str(row.get("code") or "").zfill(6)
        if row.get("trailing_dps") not in (None, ""):
            output[code] = str(row["trailing_dps"])
    return output


def _month_rows_done(
    rows: list[dict[str, Any]], month: str, quote_date: str | None,
) -> bool:
    """该月已有行且已到系统该月最后一个行情日（或没有系统行情可比）→ 不必再写。"""
    existing = [row for row in rows if str(row.get("month") or "") == month]
    if not existing:
        return False
    if quote_date is None:
        return True
    return all(str(row.get("date") or "") >= quote_date for row in existing)


def _month_end_rows(
    *,
    inputs: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    quote_date: str | None,
    dividends: dict[str, str],
    month: str,
) -> tuple[list[dict[str, Any]], int]:
    """按该月最后一个行情快照算每家的月末行；返回行与取不到收盘价的家数（留空，不估算）。"""
    appended: list[dict[str, Any]] = []
    without_price = 0
    for code, item in sorted(inputs.items()):
        close = optional_float((quotes.get(code) or {}).get("price"))
        bvps = optional_float(item.get("bvps"))
        pb = close / bvps if close is not None and bvps else None
        dps = dividends.get(code)
        dy = (optional_float(dps) / close) if dps and close else None
        if pb is None:
            without_price += 1
        appended.append({
            "code": code, "month": month, "date": quote_date or "",
            "close": close, "pb": pb, "trailing_dps": dps, "dividend_yield": dy,
            "source": HISTORY_SOURCE_SYSTEM,
        })
    return appended, without_price


def append_month_history(
    *, bank_dir: Path | None = None, now: datetime | None = None, dry_run: bool = False,
) -> HistoryAppend:
    """给 42 家银行写上个月月末一行；该月已有的中途行换成月末行，已到月末则不重写。

    月末收盘价取系统自己的日行情记录；pb ＝ 收盘价 ÷ 当前输入表的普通股每股净资产；
    trailing_dps 沿用上一行；取不到收盘价的月份留空，不估算。
    """
    clock = clock_now(default=now)
    month = _previous_month(clock.date())
    valuation_dir = Path(bank_dir or ROOT / "data" / "bank-pool") / "valuation-v2"
    history_path = current_history(valuation_dir)
    rows = read_table(history_path)
    columns = list(rows[0].keys()) if rows else [
        "code", "month", "date", "close", "pb", "trailing_dps", "dividend_yield",
    ]
    if "source" not in columns:
        columns.append("source")
    for row in rows:
        row.setdefault("source", HISTORY_SOURCE_EASTMONEY)
    quotes, quote_date = _month_end_quotes(month)
    if _month_rows_done(rows, month, quote_date):
        return HistoryAppend(month=month, rows_written=0, rows_without_price=0, file=history_path)
    # 未完成月份的旧行整月替换；其余月份原样保留。
    kept = [row for row in rows if str(row.get("month") or "") != month]
    inputs = {str(row["code"]).zfill(6): row for row in read_table(current_inputs(valuation_dir))}
    appended, without_price = _month_end_rows(
        inputs=inputs, quotes=quotes, quote_date=quote_date,
        dividends=_last_trailing_dividend(kept), month=month,
    )
    target = valuation_dir / f"history-{month}.csv.gz"
    if dry_run:
        return HistoryAppend(
            month=month, rows_written=len(appended), rows_without_price=without_price,
            file=target,
        )
    meta = write_table(
        target, [*kept, *appended], columns,
        metadata={
            "table_id": f"history-{month}",
            "kind": "bank-valuation-history",
            "source_id": "bank.valuation.history",
            "publisher": "本系统（新行）／东方财富（旧行）",
            "definition_note": (
                "月末市净率序列；旧行 source=eastmoney，追加或替换未完成月份的月末行"
                " source=system。"
            ),
            "generated_at": clock.isoformat(timespec="seconds"),
        },
    )
    manifest_path = valuation_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tables = [entry for entry in manifest.get("tables") or [] if entry.get("file") != target.name]
    manifest.update({
        "generated_at": meta["generated_at"],
        "current_history": target.name,
        "history": target.name,
        "history_rows": meta["rows"],
        "tables": [*tables, dict(meta)],
    })
    write_json(manifest_path, manifest)
    return HistoryAppend(
        month=month, rows_written=len(appended), rows_without_price=without_price, file=target,
    )


__all__ = ["HistoryAppend", "RefreshResult", "append_month_history", "refresh_inputs"]

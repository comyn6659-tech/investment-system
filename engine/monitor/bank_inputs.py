"""财报季刷新银行估值输入表；每月追加月末市净率序列。

财报季只更新由财报/行情决定的字段：报告期、归母净资产、每股净资产、市净率、股本、价格，
以及年报季的 ROE 序列（净利润 ÷ 平均归母净资产）。不良率、拨备覆盖率仍来自银行池
年度快照，不在财报季内改动。

每月第一次每日更新时，补齐从最后一个有市净率的月份到上个月之间缺的所有月份：
月末收盘价取系统自己的日行情记录，pb ＝ 收盘价 ÷ 普通股每股净资产，trailing_dps 沿用
上一行，并把 `source` 标成 system（旧段 eastmoney）。取不到价的银行不写空行；
已有市净率的旧行不被空行替换。该月已有的行如果日期早于系统该月最后一个行情日
（东方财富的月中行就是这种），视为未完成月份，用月末行替换；已经到月末的月份不重写。
表写成不可变的新文件，清单 `current_history` 指向它；旧表不动，历史账本按旧段哈希复算。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from engine.clock import now as clock_now
from engine.data.bank_balance import SOURCE_ID as BANK_BALANCE_SOURCE
from engine.data.bank_balance import EastmoneyBankBalanceSource
from engine.data.jsonio import write_json
from engine.data.numeric import optional_float
from engine.pools.tables import read_table, write_table
from engine.valuation.bank import current_inputs
from engine.valuation.bank_table import current_history
from engine.valuation.batch import BatchStore

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
EXTRA_COLUMNS = ("roe_latest", "financial_period", "balance_source", "shares_date")
HISTORY_SOURCE_EASTMONEY = "eastmoney"
HISTORY_SOURCE_SYSTEM = "system"


class BankInputsRefreshError(RuntimeError):
    """银行估值输入刷新失败：应更新家数没到齐，消息里列出缺哪几家。"""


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


def latest_report_period(clock: datetime) -> str:
    """按交易所披露期限推最近一个应已披露的银行报告期（5/1 一季报、9/1 半年报、11/1 三季报）。"""
    year = clock.year
    if clock.month >= 11:
        return f"{year}-09-30"
    if clock.month >= 9:
        return f"{year}-06-30"
    if clock.month >= 5:
        return f"{year}-03-31"
    return f"{year - 1}-09-30"


def _bank_row_problems(record: dict[str, Any]) -> list[str]:
    """取到的银行资产负债表里，哪些估值必需字段是空的。"""
    problems = []
    if optional_float(record.get("parent_equity")) is None:
        problems.append("归母净资产")
    if optional_float(record.get("share_capital")) in (None, 0):
        problems.append("股本")
    return problems


def _refresh_row(
    item: dict[str, Any],
    *,
    record: dict[str, Any],
    batch: BatchStore,
    columns: list[str],
    roe_years: set[int],
) -> None:
    """用取到的银行资产负债表刷新一行；调用方已保证必需字段齐全。"""
    code = str(item.get("code") or "").zfill(6)
    period = str(record["report_date"])
    equity = float(record["parent_equity"])
    shares = float(record["share_capital"])
    other = optional_float(record.get("other_equity_tool")) or 0.0
    price, price_date = batch.price_for(code)
    item["report_date"] = period
    item["parent_equity"] = equity
    item["other_equity_tool"] = other
    item["shares"] = shares
    if price is not None:
        item["price"] = price
    item["price_date"] = price_date or str(item.get("price_date") or "")
    item["bvps"] = (equity - other) / shares
    item["shares_date"] = period
    if price is not None and item["bvps"]:
        item["pb_current"] = price / float(item["bvps"])
    _write_roe_fields(
        item, annual=batch.annual_rows(code), columns=columns, roe_years=roe_years
    )
    item["financial_period"] = period
    item["balance_source"] = BANK_BALANCE_SOURCE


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


def _fetch_bank_balances(
    rows: list[dict[str, Any]], *, period: str, batch: BatchStore, source: Any,
    columns: list[str], roe_years: set[int],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """逐家取银行资产负债表；返回新行与失败原因（代码 → 原因）。

    必需字段（归母净资产、股本）取不到、接口没有该期数据、或请求异常都算失败，
    不沿用旧值——旧值会让市净率的分母一直停在过去。
    """
    output: list[dict[str, Any]] = []
    failures: dict[str, str] = {}
    for row in rows:
        item = dict(row)
        code = str(item.get("code") or "").zfill(6)
        try:
            record = source.fetch_balance(code, period)
        except Exception as exc:  # noqa: BLE001 - 单家失败记原因，最后统一报 failed
            failures[code] = f"{type(exc).__name__}: {exc}"
            output.append(item)
            continue
        if record is None:
            failures[code] = f"接口没有 {period} 资产负债表"
            output.append(item)
            continue
        problems = _bank_row_problems(record)
        if problems:
            failures[code] = "缺" + "、".join(problems)
            output.append(item)
            continue
        _refresh_row(item, record=record, batch=batch, columns=columns, roe_years=roe_years)
        output.append(item)
    return output, failures


def refresh_inputs(
    *,
    batch: BatchStore | None = None,
    bank_dir: Path | None = None,
    now: datetime | None = None,
    period: str | None = None,
    source: Any = None,
    dry_run: bool = False,
) -> RefreshResult:
    """刷新全部银行行的普通股每股净资产与报告期；缺一家就报 failed 并列出缺哪几家。

    `period` 是本次要刷新的银行报告期（由财报季传入）；不传时按披露期限取最近一期。
    取数只走 `source.fetch_balance`（测试用假 source，联网时用东方财富银行模板）。
    """
    clock = clock_now(default=now)
    valuation_dir = Path(bank_dir or ROOT / "data" / "bank-pool") / "valuation-v2"
    inputs_path = current_inputs(valuation_dir)
    rows = read_table(inputs_path)
    if not rows:
        raise RuntimeError(f"银行估值输入为空：{inputs_path}")
    batch = batch or BatchStore()
    period = str(period or latest_report_period(clock))
    columns = list(rows[0].keys())
    for extra in EXTRA_COLUMNS:
        if extra not in columns:
            columns.append(extra)
    target = valuation_dir / f"inputs-{period}.csv.gz"
    if dry_run:
        return RefreshResult(period=period, file=target, rows_updated=0, roe_years=[])

    source = source or EastmoneyBankBalanceSource()
    roe_years: set[int] = set()
    output, failures = _fetch_bank_balances(
        rows, period=period, batch=batch, source=source, columns=columns, roe_years=roe_years,
    )
    updated = len(rows) - len(failures)
    if updated < len(rows):
        missing = "；".join(
            f"{code}（{failures[code]}）" for code in sorted(failures)
        )
        raise BankInputsRefreshError(
            f"银行估值输入刷新失败：应更新 {len(rows)} 家，实际 {updated} 家；"
            f"缺 {missing}"
        )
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
    """该月已有行且都已是该月最后一个行情日（或没有系统行情可比）→ 不必再写。"""
    existing = [row for row in rows if str(row.get("month") or "") == month]
    if not existing:
        return False
    if quote_date is None:
        return True
    return all(str(row.get("date") or "") >= quote_date for row in existing)


def _number(value: Any) -> float | None:
    return optional_float(value)


def _has_pb(row: dict[str, Any]) -> bool:
    return _number(row.get("pb")) is not None


def _last_pb_month(rows: list[dict[str, Any]]) -> str | None:
    """序列里最后一个有市净率的月份；空行不算。"""
    months = [
        str(row.get("month") or "") for row in rows
        if row.get("month") and _has_pb(row)
    ]
    return max(months) if months else None


def _month_after(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year + 1}-01" if mon == 12 else f"{year}-{mon + 1:02d}"


def _month_range(start: str, end: str) -> list[str]:
    """从 start 到 end（含两端）的月份列表。"""
    output = []
    current = start
    while current <= end:
        output.append(current)
        current = _month_after(current)
    return output


def _month_end_rows(
    *,
    inputs: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    quote_date: str,
    dividends: dict[str, str],
    month: str,
    existing: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    """按该月最后一个行情快照算每家的月末行。

    取不到收盘价或每股净资产的银行不写空行；该月已有市净率的旧行保留（source=eastmoney），
    不用空行替换。返回（行, 写出的新行数, 取不到价的家数）。
    """
    appended: list[dict[str, Any]] = []
    without_price = 0
    written = 0
    for code, item in sorted(inputs.items()):
        close = optional_float((quotes.get(code) or {}).get("price"))
        bvps = optional_float(item.get("bvps"))
        pb = close / bvps if close is not None and bvps else None
        if pb is None:
            without_price += 1
            previous = existing.get(code)
            if previous is not None and _has_pb(previous):
                appended.append(previous)
            continue
        dps = dividends.get(code)
        dy = (optional_float(dps) / close) if dps and close else None
        appended.append({
            "code": code, "month": month, "date": quote_date,
            "close": close, "pb": pb, "trailing_dps": dps, "dividend_yield": dy,
            "source": HISTORY_SOURCE_SYSTEM,
        })
        written += 1
    known = {str(row.get("code")).zfill(6) for row in appended}
    for code, previous in existing.items():
        if code not in known:
            appended.append(previous)
    appended.sort(key=lambda row: str(row.get("code") or "").zfill(6))
    return appended, written, without_price


def _fill_month_rows(
    rows: list[dict[str, Any]], *,
    inputs: dict[str, dict[str, Any]], targets: list[str], dividends: dict[str, str],
) -> tuple[list[dict[str, Any]], bool, int, int, str]:
    """逐个目标月份补月末行；返回（行, 是否有改动, 新写行数, 缺价家数, 最后处理月份）。"""
    changed = False
    written_total = 0
    without_price_total = 0
    last_month = targets[-1]
    for month in targets:
        quotes, quote_date = _month_end_quotes(month)
        if quote_date is None:
            continue
        existing_rows = [row for row in rows if str(row.get("month") or "") == month]
        if _month_rows_done(existing_rows, month, quote_date):
            continue
        existing = {str(row.get("code")).zfill(6): row for row in existing_rows}
        month_rows, written, without_price = _month_end_rows(
            inputs=inputs, quotes=quotes, quote_date=quote_date,
            dividends=dividends, month=month, existing=existing,
        )
        if not any(_has_pb(row) for row in month_rows):
            continue
        positions = [
            index for index, row in enumerate(rows)
            if str(row.get("month") or "") == month
        ]
        if positions:
            first = positions[0]
            rows = [row for row in rows if str(row.get("month") or "") != month]
            rows[first:first] = month_rows
        else:
            rows.extend(month_rows)
        changed = True
        written_total += written
        without_price_total += without_price
        last_month = month
    return rows, changed, written_total, without_price_total, last_month


def append_month_history(
    *, bank_dir: Path | None = None, now: datetime | None = None, dry_run: bool = False,
) -> HistoryAppend:
    """补齐从最后一个有市净率的月份到上个月之间缺的所有月份（不只上一个月）。

    月末收盘价取系统自己的日行情记录；pb ＝ 收盘价 ÷ 当前输入表的普通股每股净资产；
    trailing_dps 沿用上一行。取不到价的银行不写空行；已有市净率的旧行不被空行替换；
    已到月末的月份不重写。
    """
    clock = clock_now(default=now)
    previous = _previous_month(clock.date())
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
    last_pb = _last_pb_month(rows)
    targets = [previous] if last_pb is None else _month_range(min(last_pb, previous), previous)
    inputs = {str(row["code"]).zfill(6): row for row in read_table(current_inputs(valuation_dir))}
    rows, changed, written, without_price, last_month = _fill_month_rows(
        rows, inputs=inputs, targets=targets, dividends=_last_trailing_dividend(rows),
    )
    target = valuation_dir / f"history-{last_month}.csv.gz"
    if not changed:
        return HistoryAppend(
            month=last_month, rows_written=0, rows_without_price=0, file=history_path,
        )
    if dry_run:
        return HistoryAppend(
            month=last_month, rows_written=written,
            rows_without_price=without_price, file=target,
        )
    meta = write_table(
        target, rows, columns,
        metadata={
            "table_id": f"history-{last_month}",
            "kind": "bank-valuation-history",
            "source_id": "bank.valuation.history",
            "publisher": "本系统（新行）／东方财富（旧行）",
            "definition_note": (
                "月末市净率序列；旧行 source=eastmoney，追加或替换未完成月份的月末行"
                " source=system。取不到价的银行不写空行，已有市净率的旧行不被空行替换；"
                "补齐最后一个有市净率的月份到上个月之间缺的月份。"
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
        month=last_month, rows_written=written,
        rows_without_price=without_price, file=target,
    )


__all__ = ["HistoryAppend", "RefreshResult", "append_month_history", "refresh_inputs"]

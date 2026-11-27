"""银行周期表取数：最近 11 个年报的损失、利润、贷款质量与每股指标（只取数，不参与正式结论）。

数据源（东方财富，验收方 2026-11-24 实测可取）：
- 银行利润表 F10 `lrbAjaxNew`：`CREDIT_IMPAIRMENT_LOSS`（没有才取 `ASSET_IMPAIRMENT_LOSS`，
  各家换准则的年份不一样）；另有 `OPERATE_PROFIT`、`INCOME_TAX`、`PARENT_NETPROFIT`；
- 银行资产负债表 F10 `zcfzbAjaxNew`：`LOAN_ADVANCE`、`PREFERRED_SHARES`、`PERPETUAL_BOND`；
- 主要指标 `RPT_F10_FINANCE_MAINFINADATA`：`OVERDUE_LOANS`、`NON_PERFORMING_LOAN`、
  `LOAN_PROVISION_RATIO`、`GROSSLOANS`，以及 v2.2 修订 3 用的 `EPSJB`（基本每股收益）、
  `ROEJQ`（加权 ROE）。

F10 年度报表接口的 `dates` 一次最多返回 5 个日期，所以 11 个年报按每批 ≤5 个分批请求
再合并（见 `_date_batches`）。

表 `data/bank-pool/credit-cycle.csv.gz` 只追加表里还没取到数据的年份、不覆盖已有数据的行；
上次留下的空年份（例如接口单次只回 5 个日期那次）重跑时会补上。取不到的格子留空，原因写在
同一行的 `missing` 列，不填补、不猜。银行名单取自同目录 `valuation-inputs.csv.gz`
（42 家，含池外）。本模块只供银行估值 v2.2 影子使用，不改任何正式结论。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from engine.clock import now as clock_now
from engine.data.http import get_json
from engine.pools.tables import read_table, write_table

ROOT = Path(__file__).resolve().parents[2]
BANK_DIR = ROOT / "data" / "bank-pool"
TABLE_NAME = "credit-cycle.csv.gz"
INPUTS_NAME = "valuation-inputs.csv.gz"
# 10 个年度平均贷款要“当年 + 上一年”，所以抓 11 个年报。
YEARS = 11
# 2019 年起新金融工具准则把“资产减值损失”改成“信用减值损失”，但各家换的时间不一：
# 每年先取信用减值，没有再取资产减值（见 `_impairment`）。
IMPAIRMENT_FIELDS = ("CREDIT_IMPAIRMENT_LOSS", "ASSET_IMPAIRMENT_LOSS")
# F10 年度报表接口的 `dates` 一次最多返回 5 个日期（验收方 2026-11-25 实测）。
DATES_PER_REQUEST = 5
F10_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/{statement}AjaxNew"
INDICATOR_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
COMPANY_TYPE_BANK = "3"

COLUMNS = [
    "code", "fiscal_year", "impairment_loss", "impairment_item", "operate_profit",
    "income_tax", "parent_netprofit", "gross_loans", "npl", "overdue_loans",
    "loan_provision_ratio", "preferred_shares", "perpetual_bond", "loan_advance",
    "eps_basic", "weighted_roe", "missing",
]
INCOME_FIELDS = {
    "operate_profit": "OPERATE_PROFIT",
    "income_tax": "INCOME_TAX",
    "parent_netprofit": "PARENT_NETPROFIT",
}
BALANCE_FIELDS = {
    "preferred_shares": "PREFERRED_SHARES",
    "perpetual_bond": "PERPETUAL_BOND",
    "loan_advance": "LOAN_ADVANCE",
}
INDICATOR_FIELDS = {
    "gross_loans": "GROSSLOANS",
    "npl": "NON_PERFORMING_LOAN",
    "overdue_loans": "OVERDUE_LOANS",
    "loan_provision_ratio": "LOAN_PROVISION_RATIO",
    "eps_basic": "EPSJB",
    "weighted_roe": "ROEJQ",
}
# 判断“这一年是否已取到数据”的关键列；优先股、永续债不在其中（取不到不算缺）。
# eps_basic 必须取到（正常化利润要用基本每股收益口径）；weighted_roe 只用于“近 3 年 ROE
# 是否下滑”的趋势外推，取不到不算缺，重抓时顺带补上。
REQUIRED_COLUMNS = (
    "impairment_loss", "operate_profit", "income_tax", "parent_netprofit", "loan_advance",
    "gross_loans", "npl", "overdue_loans", "loan_provision_ratio", "eps_basic",
)


def fiscal_years(now: datetime, count: int = YEARS) -> list[int]:
    """最近 count 个可能已披露的年报年份：5 月起含上年年报，否则再往前退一年。"""
    latest = now.year - 1 if now.month >= 5 else now.year - 2
    return list(range(latest, latest - count, -1))


def _date_batches(years: list[int], size: int = DATES_PER_REQUEST) -> list[list[int]]:
    """把年份按接口单次上限切成若干批（11 个年报 → 5 + 5 + 1 三批）。"""
    ordered = sorted(years)
    return [ordered[index : index + size] for index in range(0, len(ordered), size)]


def bank_codes(bank_dir: Path | None = None) -> list[str]:
    """银行名单：估值输入表里的全部银行（含池外），不按是否在银行池过滤。"""
    path = Path(bank_dir or BANK_DIR) / INPUTS_NAME
    if not path.exists():
        raise FileNotFoundError(f"银行估值输入不存在：{path}")
    codes = [
        str(row.get("code") or "").strip().zfill(6)
        for row in read_table(path)
        if str(row.get("code") or "").strip()
    ]
    if not codes:
        raise ValueError(f"银行估值输入里没有代码：{path}")
    return codes


def _symbol(code: str) -> str:
    return ("SH" if code.startswith("6") else "SZ") + code


def _year_of(value: Any) -> int | None:
    """接口的 REPORT_DATE 形如 `2025-12-31 00:00:00`；只认年报（12-31）。"""
    day = str(value or "")[:10]
    if len(day) == 10 and day[5:] == "12-31" and day[:4].isdigit():
        return int(day[:4])
    return None


def _annual_rows(rows: Iterable[Mapping[str, Any]]) -> dict[int, Mapping[str, Any]]:
    """把接口行按年报年份索引；非年报行与没有日期的行直接跳过。"""
    output: dict[int, Mapping[str, Any]] = {}
    for row in rows:
        year = _year_of(row.get("REPORT_DATE"))
        if year is not None:
            output[year] = row
    return output


def _statements(
    statement: str, code: str, years: list[int], get: Callable[..., Any]
) -> dict[int, Mapping]:
    """分批请求 F10 年度报表（银行口径 companyType=3）再合并成 {年份: 行}。

    接口的 `dates` 一次最多返回 5 个日期（验收方 2026-11-25 实测：传 7 个只回最近 5 个），
    所以 11 个年报要按每批 ≤5 个分批请求；分批只在这里实现一次，利润表与资产负债表共用。
    """
    rows: dict[int, Mapping[str, Any]] = {}
    for batch in _date_batches(years):
        payload = get(
            F10_URL.format(statement=statement),
            {
                "companyType": COMPANY_TYPE_BANK,
                "reportDateType": "1",
                "reportType": "1",
                "dates": ",".join(f"{year}-12-31" for year in batch),
                "code": _symbol(code),
            },
            timeout=60,
        )
        rows.update(_annual_rows(payload.get("data") or []))
    return rows


def _indicators(code: str, years: list[int], get: Callable[..., Any]) -> dict[int, Mapping]:
    """主要指标接口的年度行：逾期贷款、不良贷款、拨贷比、贷款总额、基本每股收益、加权 ROE。"""
    payload = get(
        INDICATOR_URL,
        {
            "reportName": "RPT_F10_FINANCE_MAINFINADATA",
            "columns": "SECURITY_CODE,REPORT_DATE," + ",".join(INDICATOR_FIELDS.values()),
            "pageSize": "500",
            "pageNumber": "1",
            "source": "WEB",
            "client": "WEB",
            "filter": f'(SECURITY_CODE="{code}")(REPORT_DATE>=\'{min(years)}-01-01\')',
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
        },
        timeout=60,
    )
    return _annual_rows((payload.get("result") or {}).get("data") or [])


def _cell(
    row: Mapping[str, Any] | None,
    field: str,
    column: str,
    *,
    what: str,
    missing: list[str],
) -> Any:
    """取一格：整行缺失或字段为空都留空，并在 missing 里写清是哪种情况。"""
    if row is None:
        missing.append(f"{column}：未取到 {what}")
        return ""
    value = row.get(field)
    if value is None or str(value).strip() == "":
        missing.append(f"{column}：接口未返回 {field}")
        return ""
    return value


def _impairment(
    income: Mapping[str, Any] | None, *, what: str, missing: list[str]
) -> tuple[Any, str]:
    """先取信用减值损失、没有再取资产减值损失；返回值和实际用到的科目。

    不按年份猜：有的银行 2018 年就提前执行新准则给 `CREDIT_IMPAIRMENT_LOSS`，
    有的银行 2019–2022 仍给 `ASSET_IMPAIRMENT_LOSS`；两个都没有才留空。
    """
    if income is None:
        missing.append(f"impairment_loss：未取到 {what}")
        return "", ""
    for field in IMPAIRMENT_FIELDS:
        value = income.get(field)
        if value is not None and str(value).strip() != "":
            return value, field
    missing.append(f"impairment_loss：接口未返回 {' / '.join(IMPAIRMENT_FIELDS)}")
    return "", ""


def _year_row(
    code: str,
    year: int,
    *,
    income: Mapping[str, Any] | None,
    balance: Mapping[str, Any] | None,
    indicator: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """一家银行一个财年的一行；缺的格子留空，原因写进 missing 列。"""
    missing: list[str] = []
    loss, item = _impairment(income, what=f"{year} 年报利润表", missing=missing)
    row: dict[str, Any] = {
        "code": code,
        "fiscal_year": str(year),
        "impairment_loss": loss,
        "impairment_item": item,
    }
    for column, field in INCOME_FIELDS.items():
        row[column] = _cell(income, field, column, what=f"{year} 年报利润表", missing=missing)
    for column, field in BALANCE_FIELDS.items():
        row[column] = _cell(balance, field, column, what=f"{year} 年报资产负债表", missing=missing)
    for column, field in INDICATOR_FIELDS.items():
        row[column] = _cell(indicator, field, column, what=f"{year} 年主要指标", missing=missing)
    row["missing"] = "；".join(missing)
    return row


def collect_rows(code: str, years: list[int], *, get: Callable[..., Any]) -> list[dict[str, Any]]:
    """取一家银行指定年份的周期数据；三个接口各请求一次，新的年份排在前面。"""
    income = _statements("lrb", code, years, get)
    balance = _statements("zcfzb", code, years, get)
    indicator = _indicators(code, years, get)
    return [
        _year_row(
            code,
            year,
            income=income.get(year),
            balance=balance.get(year),
            indicator=indicator.get(year),
        )
        for year in sorted(years, reverse=True)
    ]


def _filled_count(row: Mapping[str, Any]) -> int:
    """这一行在关键列上取到了几格；用来判断新取的数据是否比旧行更全。"""
    return sum(1 for column in REQUIRED_COLUMNS if str(row.get(column) or "").strip())


def _year_number(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _row_key(row: Mapping[str, Any]) -> tuple[str, int]:
    """一行的键：代码 + 财年。"""
    return str(row.get("code") or "").strip(), _year_number(row.get("fiscal_year"))


def _years_with_data(rows: Iterable[Mapping[str, Any]]) -> dict[str, set[int]]:
    """已有数据的年份：按代码归集，用来判断哪些年份还需要抓。

    只有关键列都取到才算“有数据”；上次留下的空行（例如接口只回 5 个日期那次）
    不算，下次会重抓并补上。优先股、永续债取不到不算缺（v2.2 不用这两列）；
    加权 ROE 取不到也不算缺，但基本每股收益取不到必须重抓。
    """
    known: dict[str, set[int]] = {}
    for row in rows:
        code = str(row.get("code") or "").strip()
        if code and _filled_count(row) == len(REQUIRED_COLUMNS):
            known.setdefault(code, set()).add(_year_number(row.get("fiscal_year")))
    return known


def _write_table(
    path: Path,
    rows: list[dict[str, Any]],
    *,
    clock: datetime,
    years: list[int],
    failures: Mapping[str, str],
) -> None:
    """写周期表与来源 meta；失败清单也写进 meta，便于验收方核对。"""
    write_table(
        path,
        rows,
        COLUMNS,
        metadata={
            "kind": "bank_credit_cycle",
            "source_id": "eastmoney.f10.bank_cycle",
            "publisher": "东方财富",
            "interface": (
                "lrbAjaxNew / zcfzbAjaxNew（companyType=3）+ RPT_F10_FINANCE_MAINFINADATA"
            ),
            "url": F10_URL.format(statement="lrb"),
            "fetched_at": clock.isoformat(timespec="seconds"),
            "fiscal_years": list(years),
            "failures": dict(failures),
            "definition_note": (
                "最近 11 个年报：信用减值损失（年度先取 CREDIT_IMPAIRMENT_LOSS，没有再取"
                "ASSET_IMPAIRMENT_LOSS，实际科目见 impairment_item）、营业利润、所得税、"
                "归母净利润、贷款总额（GROSSLOANS）、不良贷款、逾期贷款、拨贷比、优先股、"
                "永续债；eps_basic 为基本每股收益 EPSJB（元/股），weighted_roe 为加权 ROE"
                "（ROEJQ，百分数，与 loan_provision_ratio 同口径，如 9.2 表示 9.2%），"
                "都取主要指标接口的年度值；loan_advance 为发放贷款及垫款（净值，仅供核对）。"
                "只追加还没取到数据的年份，已有数据的行不覆盖；取不到的格子留空并在 missing"
                "列写原因；不参与任何正式结论。"
            ),
        },
    )


def update_credit_cycle(
    *,
    bank_dir: Path | None = None,
    now: datetime | None = None,
    get: Callable[..., Any] | None = None,
    note: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """补齐周期表：只取表里还没数据的年份；单家失败记原因并继续，取不到就留空。

    上次留下的空行（接口只回 5 个日期那次）重跑时会重抓：新数据比旧行更全才替换，
    已有数据的行一律不动。
    """
    clock = clock_now(default=now)
    fetch = get or get_json
    say = note or (lambda message: None)
    directory = Path(bank_dir or BANK_DIR)
    path = directory / TABLE_NAME
    years = fiscal_years(clock)
    codes = bank_codes(directory)
    existing = read_table(path) if path.exists() else []
    known = _years_with_data(existing)
    say(f"银行名单：{len(codes)} 家（含池外），目标年份 {years[-1]}–{years[0]}")
    fetched: list[dict[str, Any]] = []
    failures: dict[str, str] = {}
    for index, code in enumerate(codes, start=1):
        wanted = [year for year in years if year not in known.get(code, set())]
        if not wanted:
            continue
        say(f"取数 {index}/{len(codes)}：{code}（{len(wanted)} 个年份）")
        try:
            fetched.extend(collect_rows(code, wanted, get=fetch))
        except Exception as exc:  # noqa: BLE001 - 单家失败记原因，继续其余（取不到就留空）
            failures[code] = f"{type(exc).__name__}: {exc}"
            say(f"取数失败 {code}：{failures[code]}")
    merged = {_row_key(row): dict(row) for row in existing}
    added = filled = 0
    for row in fetched:
        key = _row_key(row)
        previous = merged.get(key)
        if previous is None:
            merged[key] = row
            added += 1
        elif _filled_count(row) > _filled_count(previous):
            merged[key] = row
            filled += 1
    rows = sorted(
        merged.values(),
        key=lambda row: (str(row.get("code") or ""), _year_number(row.get("fiscal_year"))),
    )
    written = False
    if added or filled:
        _write_table(path, rows, clock=clock, years=years, failures=failures)
        written = True
    say(
        f"银行周期表：写入 {added + filled} 行（其中补齐往年空行 {filled}），"
        f"共 {len(rows)} 行{'（未写盘）' if not written else ''}"
    )
    return {
        "file": str(path),
        "banks": len(codes),
        "years": years,
        "rows_added": added + filled,
        "rows_filled": filled,
        "rows_total": len(rows),
        "written": written,
        "failures": failures,
    }


__all__ = [
    "BANK_DIR",
    "COLUMNS",
    "TABLE_NAME",
    "bank_codes",
    "collect_rows",
    "fiscal_years",
    "update_credit_cycle",
]

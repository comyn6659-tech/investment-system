"""银行池专项指标：加权 ROE、不良率、拨备覆盖率、核心一级资本充足率与分红。

数据来自快照中的银行主要指标表；共用算术（治理、分红、缺数据标注）在
`common.py`。所有阈值、观察年数都从政策 JSON 读取。
"""

from __future__ import annotations

from typing import Any

from engine.pools.common import (
    MISSING_ANNUAL_REPORT,
    MISSING_BANK_METRIC,
    MISSING_NPL_COMPARISON,
    _add,
    _dividend_missing_years,
    _dividend_window,
    _governance_metrics,
    _loss_years_with,
    _payout_metric,
    _roe_average,
    _roe_recent,
)
from engine.pools.models import Company, MetricValue
from engine.pools.policy import PoolPolicy


def _bank_number(row: dict | None, key: str) -> float | None:
    if row is None:
        return None
    value = row.get(key)
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bank_date(row: dict) -> str:
    return str(row.get("report_date") or "")[:10]


def _bank_reports(company: Company) -> list[dict]:
    return sorted((dict(item) for item in company.bank_reports), key=_bank_date)


def _bank_annual(company: Company) -> dict[int, dict]:
    output: dict[int, dict] = {}
    for row in _bank_reports(company):
        if str(row.get("report_type") or "") != "年报":
            continue
        day = _bank_date(row)
        if len(day) >= 4 and day[4:10] == "-12-31":
            output[int(day[:4])] = row
    return output


def _bank_latest_with(company: Company, key: str) -> dict | None:
    rows = [row for row in _bank_reports(company) if _bank_number(row, key) is not None]
    return rows[-1] if rows else None


def _bank_roe(company: Company, annual: dict[int, dict]) -> tuple[list[dict], list[str]]:
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for year in company.window_years:
        if year not in company.years:
            _add(missing, MISSING_ANNUAL_REPORT)
            continue
        row = annual.get(year)
        if row is None:
            _add(missing, MISSING_BANK_METRIC)
            continue
        roe = _bank_number(row, "roe_weighted")
        if roe is None:
            _add(missing, MISSING_BANK_METRIC)
            continue
        rows.append({"fiscal_year": year, "roe": roe})
    return rows, missing


def _bank_loss_years(company: Company, annual: dict[int, dict]) -> MetricValue:
    def profit_for_year(year: int) -> tuple[float | None, str | None]:
        if year not in company.years:
            return None, MISSING_ANNUAL_REPORT
        row = annual.get(year)
        profit = _bank_number(row, "parent_netprofit")
        if profit is None:
            return None, MISSING_BANK_METRIC
        return profit, None

    return _loss_years_with(company.window_years, profit_for_year)


def _bank_five_years_before(day: str) -> str | None:
    parts = day.split("-")
    if len(parts) != 3:
        return None
    try:
        year, month, day_of_month = (int(part) for part in parts)
    except ValueError:
        return None
    return f"{year - 5:04d}-{month:02d}-{day_of_month:02d}"


def _bank_asset_metrics(company: Company) -> dict[str, MetricValue]:
    latest_npl_row = _bank_latest_with(company, "npl_ratio")
    latest_provision_row = _bank_latest_with(company, "provision_coverage")
    latest_core_row = _bank_latest_with(company, "core_tier1_ratio")
    if latest_npl_row is None:
        npl_ratio = MetricValue(None, (MISSING_BANK_METRIC,), "无银行专项指标")
        npl_change = MetricValue(None, (MISSING_NPL_COMPARISON,), "无最新不良率")
    else:
        latest_date = _bank_date(latest_npl_row)
        latest_npl = _bank_number(latest_npl_row, "npl_ratio")
        npl_ratio = MetricValue(
            latest_npl,
            (),
            f"{latest_date} {latest_npl_row.get('report_type') or ''}".strip(),
        )
        prior_date = _bank_five_years_before(latest_date)
        prior = None
        if prior_date:
            prior = next(
                (row for row in _bank_reports(company) if _bank_date(row) == prior_date), None
            )
        prior_npl = _bank_number(prior, "npl_ratio") if prior else None
        if prior_npl is None:
            npl_change = MetricValue(
                None, (MISSING_NPL_COMPARISON,), f"缺 {prior_date} 不良率"
            )
        else:
            npl_change = MetricValue(latest_npl - prior_npl, note=f"{latest_date} − {prior_date}")
    provision = (
        MetricValue(None, (MISSING_BANK_METRIC,), "无拨备覆盖率")
        if latest_provision_row is None
        else MetricValue(
            _bank_number(latest_provision_row, "provision_coverage"),
            (),
            _bank_date(latest_provision_row),
        )
    )
    core_tier1 = (
        MetricValue(None, (MISSING_BANK_METRIC,), "无核心一级资本充足率")
        if latest_core_row is None
        else MetricValue(
            _bank_number(latest_core_row, "core_tier1_ratio"), (), _bank_date(latest_core_row)
        )
    )
    nim_row = _bank_latest_with(company, "net_interest_margin")
    return {
        "npl_ratio": npl_ratio,
        "npl_change_5y": npl_change,
        "provision_coverage": provision,
        "core_tier1_ratio": core_tier1,
        "net_interest_margin": _bank_number(nim_row, "net_interest_margin") if nim_row else None,
    }


def _bank_dividend_metrics(
    company: Company, policy: PoolPolicy
) -> tuple[MetricValue, MetricValue, float | None, float | None]:
    annual = _bank_annual(company)

    def profit_for_year(year: int) -> tuple[float | None, str | None]:
        if year not in company.years:
            return None, MISSING_ANNUAL_REPORT
        row = annual.get(year)
        profit = _bank_number(row, "parent_netprofit")
        if profit is None:
            return None, MISSING_BANK_METRIC
        return profit, None

    total, profit, missing, ok = _dividend_window(
        company,
        policy,
        profit_for_year=profit_for_year,
        check_availability=True,
    )
    return (
        _payout_metric(total, profit, missing, ok),
        _dividend_missing_years(company),
        total if ok else None,
        profit if ok else None,
    )


def bank_metrics(company: Company, policy: PoolPolicy) -> dict[str, Any]:
    years = list(company.window_years)
    annual = _bank_annual(company)
    rows, missing = _bank_roe(company, annual)
    payout, missing_years, total, profit = _bank_dividend_metrics(company, policy)
    metrics: dict[str, Any] = {
        "roe_rows": rows,
        "roe_average": _roe_average(rows, years, missing, note_suffix="（加权 ROE）"),
        "roe_recent_average": _roe_recent(rows, years, missing, policy),
        "loss_years": _bank_loss_years(company, annual),
        "dividend_missing_years": missing_years,
        "dividend_payout": payout,
        "dividend_total": total,
        "dividend_profit_total": profit,
    }
    metrics.update(_bank_asset_metrics(company))
    metrics.update(_governance_metrics(company, policy))
    return metrics

"""好公司池与稳定收息池的指标计算：只做算术与缺数据标注，不判断是否入池。

共用算术在 `common.py`，银行专项指标在 `bank_metrics.py`；本模块只保留
普通企业（好公司池、收息池）的口径与按池分派入口。
"""

from __future__ import annotations

from statistics import fmean
from typing import Any

from engine.pools.bank_metrics import bank_metrics
from engine.pools.common import (
    MISSING_ANNUAL_REPORT,
    MISSING_DIVIDEND_DATA,
    MISSING_FIELD,
    NEGATIVE_PROFIT_SUM,
    ZERO_DIVIDEND_TOTAL,
    _add,
    _dividend_missing_years,
    _dividend_totals,
    _governance_metrics,
    _loss_years,
    _net_debt_ratio,
    _payout_metric,
    _roe_rows,
)
from engine.pools.models import Company, MetricValue
from engine.pools.policy import PoolPolicy

def _quality_roe(company: Company, policy: PoolPolicy) -> dict[str, Any]:
    years = list(company.window_years)
    rows, roe_missing = _roe_rows(company)
    complete_roe = len(rows) == len(years) and bool(rows)
    roe_values = [row["roe"] for row in rows]
    roe_average = MetricValue(
        value=fmean(roe_values) if complete_roe else None,
        missing=tuple(roe_missing) if not complete_roe else (),
        note=f"{len(rows)}/{len(years)} 个财年可计算",
    )
    threshold = float(policy.value("roe_year_threshold"))
    if not complete_roe:
        roe_above_share = MetricValue(
            None, tuple(roe_missing), f"{len(rows)}/{len(years)} 个财年可计算"
        )
    else:
        roe_above_share = MetricValue(
            sum(1 for value in roe_values if value >= threshold) / len(roe_values),
            note=f"分母为窗口 {len(roe_values)} 年",
        )
    recent_n = int(policy.value("roe_recent_years"))
    recent_years = years[-recent_n:]
    recent_rows = [row for row in rows if row["fiscal_year"] in recent_years]
    roe_recent = MetricValue(
        value=(
            fmean(row["roe"] for row in recent_rows)
            if len(recent_rows) == len(recent_years)
            else None
        ),
        missing=tuple(roe_missing) if len(recent_rows) != len(recent_years) else (),
        note=f"最近 {recent_n} 个财年",
    )
    return {
        "roe_years": rows,
        "roe_average": roe_average,
        "roe_above_share": roe_above_share,
        "roe_recent_average": roe_recent,
    }


def _quality_cash(company: Company, policy: PoolPolicy) -> MetricValue:
    window = list(company.window_years)[-int(policy.value("cash_conversion_years")) :]
    cash_np = 0.0
    cash_ocf = 0.0
    cash_missing: list[str] = []
    cash_ok = True
    for year in window:
        item = company.years.get(year)
        if item is None:
            _add(cash_missing, MISSING_ANNUAL_REPORT)
            cash_ok = False
            continue
        if item.parent_netprofit is None or item.operating_cashflow is None:
            _add(cash_missing, MISSING_FIELD)
            cash_ok = False
            continue
        cash_np += item.parent_netprofit
        cash_ocf += item.operating_cashflow
    if not cash_ok:
        return MetricValue(None, tuple(cash_missing), "最近 5 年")
    if cash_np <= 0:
        return MetricValue(None, (NEGATIVE_PROFIT_SUM,), "归母净利润合计 ≤ 0，比值无意义")
    return MetricValue(cash_ocf / cash_np, note="经营现金流合计 ÷ 归母净利润合计")


def _quality_fcf(company: Company, policy: PoolPolicy) -> MetricValue:
    window = list(company.window_years)[-int(policy.value("fcf_years")) :]
    fcf_total = 0.0
    fcf_missing: list[str] = []
    fcf_ok = True
    for year in window:
        item = company.years.get(year)
        if item is None:
            _add(fcf_missing, MISSING_ANNUAL_REPORT)
            fcf_ok = False
            continue
        if item.operating_cashflow is None or item.capex is None:
            _add(fcf_missing, MISSING_FIELD)
            fcf_ok = False
            continue
        fcf_total += item.operating_cashflow - item.capex
    return MetricValue(
        fcf_total if fcf_ok else None,
        tuple(fcf_missing) if not fcf_ok else (),
        "经营现金流 − 资本开支，最近 5 年合计",
    )


def _quality_metrics(company: Company, policy: PoolPolicy) -> dict[str, Any]:
    metrics = _quality_roe(company, policy)
    total, profit, dividend_missing, dividend_ok = _dividend_totals(
        company, policy, check_availability=False
    )
    metrics.update(
        {
            "cash_conversion": _quality_cash(company, policy),
            "fcf_total": _quality_fcf(company, policy),
            "loss_years": _loss_years(company),
            "net_debt_to_ebitda": _net_debt_ratio(company),
            "dividend_payout": _payout_metric(total, profit, dividend_missing, dividend_ok),
            "dividend_total": total if dividend_ok else None,
            "dividend_profit_total": profit if dividend_ok else None,
        }
    )
    metrics.update(_governance_metrics(company, policy))
    return metrics


def _income_roe(company: Company) -> tuple[list[dict[str, Any]], MetricValue, MetricValue]:
    years = list(company.window_years)
    rows, roe_missing = _roe_rows(company)
    complete_roe = len(rows) == len(years) and bool(rows)
    roe_average = MetricValue(
        value=fmean(row["roe"] for row in rows) if complete_roe else None,
        missing=tuple(roe_missing) if not complete_roe else (),
        note=f"{len(rows)}/{len(years)} 个财年可计算",
    )
    roe_min = MetricValue(
        value=min(row["roe"] for row in rows) if complete_roe else None,
        missing=tuple(roe_missing) if not complete_roe else (),
        note=f"{len(rows)}/{len(years)} 个财年可计算",
    )
    return rows, roe_average, roe_min


def _profit_decline(company: Company, policy: PoolPolicy) -> MetricValue:
    years = list(company.window_years)
    threshold = float(policy.value("profit_decline_threshold"))
    decline_count = 0
    decline_missing: list[str] = []
    decline_available = True
    for index in range(1, len(years)):
        current = company.years.get(years[index])
        previous = company.years.get(years[index - 1])
        if current is None or previous is None:
            _add(decline_missing, MISSING_ANNUAL_REPORT)
            decline_available = False
            continue
        if current.parent_netprofit is None or previous.parent_netprofit is None:
            _add(decline_missing, MISSING_FIELD)
            decline_available = False
            continue
        prior = previous.parent_netprofit
        if prior <= 0:
            _add(decline_missing, MISSING_FIELD)
            decline_available = False
            continue
        if (current.parent_netprofit - prior) / abs(prior) < -threshold:
            decline_count += 1
    return MetricValue(
        decline_count if decline_available else None,
        tuple(decline_missing) if not decline_available else (),
        note="只比较窗口内有上一年数据的财年",
    )


def _income_fcf(
    company: Company, policy: PoolPolicy, dividend_total: float
) -> tuple[MetricValue, float | None]:
    window = list(company.window_years)[-int(policy.value("fcf_years")) :]
    available = set(company.dividend_available_years)
    fcf_total = 0.0
    fcf_missing: list[str] = []
    fcf_ok = True
    for year in window:
        if available and year not in available:
            _add(fcf_missing, MISSING_DIVIDEND_DATA)
            fcf_ok = False
            continue
        item = company.years.get(year)
        if item is None:
            _add(fcf_missing, MISSING_ANNUAL_REPORT)
            fcf_ok = False
            continue
        if item.operating_cashflow is None or item.capex is None:
            _add(fcf_missing, MISSING_FIELD)
            fcf_ok = False
            continue
        fcf_total += item.operating_cashflow - item.capex
    if not fcf_ok:
        return MetricValue(None, tuple(fcf_missing), "最近 5 年"), None
    if dividend_total <= 0:
        return (
            MetricValue(None, (ZERO_DIVIDEND_TOTAL,), "最近 5 年现金分红合计 ≤ 0，比值无意义"),
            fcf_total,
        )
    return (
        MetricValue(fcf_total / dividend_total, note="自由现金流合计 ÷ 现金分红合计"),
        fcf_total,
    )


def _income_metrics(company: Company, policy: PoolPolicy) -> dict[str, Any]:
    rows, roe_average, roe_min = _income_roe(company)
    total, profit, dividend_missing, dividend_ok = _dividend_totals(
        company, policy, check_availability=True
    )
    fcf_to_dividend, fcf_total = _income_fcf(company, policy, total)
    metrics: dict[str, Any] = {
        "roe_rows": rows,
        "roe_average": roe_average,
        "roe_min": roe_min,
        "loss_years": _loss_years(company),
        "profit_decline_years": _profit_decline(company, policy),
        "dividend_missing_years": _dividend_missing_years(company),
        "dividend_payout": _payout_metric(total, profit, dividend_missing, dividend_ok),
        "fcf_to_dividend": fcf_to_dividend,
        "net_debt_to_ebitda": _net_debt_ratio(company),
        "dividend_total": total if dividend_ok else None,
        "dividend_profit_total": profit if dividend_ok else None,
    }
    metrics["fcf_total"] = fcf_total
    metrics.update(_governance_metrics(company, policy))
    return metrics


def compute_metrics(company: Company, policy: PoolPolicy) -> dict[str, Any]:
    """按规则文件的池别计算指标；三池共用同一入口。"""
    pool = policy.pool
    if pool == "bank":
        return bank_metrics(company, policy)
    if pool == "income":
        return _income_metrics(company, policy)
    return _quality_metrics(company, policy)

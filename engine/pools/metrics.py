"""好公司池与稳定收息池的指标计算：只做算术与缺数据标注，不判断是否入池。

共用算术在 `common.py`，银行专项指标在 `bank_metrics.py`；本模块只保留
普通企业（好公司池、收息池）的口径与按池分派入口。
"""

from __future__ import annotations

from typing import Any

from engine.pools.bank_metrics import bank_metrics
from engine.pools.common import (
    MISSING_ANNUAL_REPORT,
    MISSING_FIELD,
    NEGATIVE_PROFIT_SUM,
    ZERO_DIVIDEND_TOTAL,
    _dividend_missing_years,
    _dividend_totals,
    _governance_metrics,
    _loss_years,
    _net_debt_ratio,
    _payout_metric,
    _roe_average,
    _roe_recent,
    _roe_rows,
    _window_values,
)
from engine.pools.models import Company, MetricValue
from engine.pools.policy import PoolPolicy


def _quality_roe(company: Company, policy: PoolPolicy) -> dict[str, Any]:
    years = list(company.window_years)
    rows, missing = _roe_rows(company)
    roe_values = [row["roe"] for row in rows]
    threshold = float(policy.value("roe_year_threshold"))
    complete = len(rows) == len(years) and bool(rows)
    above_share = (
        MetricValue(
            sum(1 for value in roe_values if value >= threshold) / len(roe_values),
            note=f"分母为窗口 {len(roe_values)} 年",
        )
        if complete
        else MetricValue(None, tuple(missing), f"{len(rows)}/{len(years)} 个财年可计算")
    )
    return {
        "roe_years": rows,
        "roe_average": _roe_average(rows, years, missing),
        "roe_above_share": above_share,
        "roe_recent_average": _roe_recent(rows, years, missing, policy),
    }


def _quality_cash(company: Company, policy: PoolPolicy) -> MetricValue:
    window = list(company.window_years)[-int(policy.value("cash_conversion_years")) :]
    rows, missing, ok = _window_values(
        company, window, ("parent_netprofit", "operating_cashflow")
    )
    if not ok:
        return MetricValue(None, tuple(missing), "最近 5 年")
    profit = 0.0
    cash = 0.0
    for parent_netprofit, operating_cashflow in rows:
        profit += parent_netprofit
        cash += operating_cashflow
    if profit <= 0:
        return MetricValue(None, (NEGATIVE_PROFIT_SUM,), "归母净利润合计 ≤ 0，比值无意义")
    return MetricValue(cash / profit, note="经营现金流合计 ÷ 归母净利润合计")


def _quality_fcf(company: Company, policy: PoolPolicy) -> MetricValue:
    window = list(company.window_years)[-int(policy.value("fcf_years")) :]
    rows, missing, ok = _window_values(company, window, ("operating_cashflow", "capex"))
    total = 0.0
    for operating_cashflow, capex in rows:
        total += operating_cashflow - capex
    return MetricValue(
        total if ok else None,
        tuple(missing) if not ok else (),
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
    rows, missing = _roe_rows(company)
    complete = len(rows) == len(years) and bool(rows)
    roe_min = MetricValue(
        value=min(row["roe"] for row in rows) if complete else None,
        missing=tuple(missing) if not complete else (),
        note=f"{len(rows)}/{len(years)} 个财年可计算",
    )
    return rows, _roe_average(rows, years, missing), roe_min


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
            decline_missing.append(MISSING_ANNUAL_REPORT)
            decline_available = False
            continue
        if current.parent_netprofit is None or previous.parent_netprofit is None:
            decline_missing.append(MISSING_FIELD)
            decline_available = False
            continue
        prior = previous.parent_netprofit
        if prior <= 0:
            decline_missing.append(MISSING_FIELD)
            decline_available = False
            continue
        if (current.parent_netprofit - prior) / abs(prior) < -threshold:
            decline_count += 1
    return MetricValue(
        decline_count if decline_available else None,
        tuple(dict.fromkeys(decline_missing)) if not decline_available else (),
        note="只比较窗口内有上一年数据的财年",
    )


def _income_fcf(
    company: Company, policy: PoolPolicy, dividend_total: float
) -> tuple[MetricValue, float | None]:
    window = list(company.window_years)[-int(policy.value("fcf_years")) :]
    rows, missing, ok = _window_values(
        company,
        window,
        ("operating_cashflow", "capex"),
        check_dividend_available=True,
    )
    total = 0.0
    for operating_cashflow, capex in rows:
        total += operating_cashflow - capex
    if not ok:
        return MetricValue(None, tuple(missing), "最近 5 年"), None
    if dividend_total <= 0:
        return (
            MetricValue(None, (ZERO_DIVIDEND_TOTAL,), "最近 5 年现金分红合计 ≤ 0，比值无意义"),
            total,
        )
    return (
        MetricValue(total / dividend_total, note="自由现金流合计 ÷ 现金分红合计"),
        total,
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

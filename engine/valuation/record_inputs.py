"""把快照、年报与分红账本整理成记录字段：输入比率、基期变动、批次指标与现价事实。"""

from __future__ import annotations

import statistics
from typing import Any

from engine.data.financials_annual import FinancialHistory
from engine.data.financials_dividends import DividendBook
from engine.data.financials_bridge import build_fcff_bridge
from engine.data.snapshot import Snapshot
from engine.valuation.company import CompanyInputs
from engine.valuation.errors import ValuationError
from engine.valuation.evidence import SelectionMetrics


def usable_number(snapshot: Snapshot | None, fact_id: str) -> float | None:
    """快照里可用数值事实；缺失或不可用时返回 None。"""
    if snapshot is None:
        return None
    fact = snapshot.fact(fact_id)
    if fact is None or not fact.is_usable_number:
        return None
    return float(fact.value)


def inputs_payload(inputs: CompanyInputs) -> dict[str, Any]:
    """写进记录的输入快照：每个数字都能与年报逐项核对。"""
    payload = {
        'revenue_fy': inputs.revenue_fy, 'revenue_ttm': inputs.revenue_ttm,
        'ytd_revenue_yoy': inputs.ytd_revenue_yoy,
        'ebit_fy': inputs.ebit_fy, 'ebit_ttm': inputs.ebit_ttm,
        'tax_rate': inputs.tax_rate, 'tax_rate_years': list(inputs.tax_rate_years),
        'roe_5y': inputs.roe_5y, 'roe_ttm': inputs.roe_ttm,
        'revenue_cagr5': inputs.revenue_cagr5,
        'debt': inputs.debt, 'debt_components': inputs.debt_components,
        'missing_debt_components': list(inputs.missing_debt_components),
        'average_debt': inputs.average_debt, 'interest_expense': inputs.interest_expense,
        'interest_missing': inputs.interest_missing,
        'cash_equivalents': inputs.cash_equivalents,
        'cash_operating_share': inputs.cash_operating_share,
        'interim_period': inputs.interim_period, 'ytd_ebit_yoy': inputs.ytd_ebit_yoy,
        'available_cash': inputs.available_cash,
        'minority_equity': inputs.minority_equity, 'net_profit': inputs.net_profit,
        'net_profit_parent': inputs.net_profit_parent, 'minority_profit': inputs.minority_profit,
        'ocf_5y': inputs.ocf_5y, 'profit_5y': inputs.profit_5y,
        'loss_years': inputs.loss_years, 'loss_years_7': inputs.loss_years_7,
        'loss_missing_10': list(inputs.loss_missing_10),
        'loss_missing_7': list(inputs.loss_missing_7),
        'ocf_missing_years': list(inputs.ocf_missing_years),
        'dividend_3y_total': inputs.dividend_3y_total,
        'ocf_capex_3y_total': inputs.ocf_capex_3y_total,
        'dividend_missing_years': list(inputs.dividend_missing_years),
        'available_years': inputs.available_years, 'ebitda': inputs.ebitda,
        'notes': list(inputs.notes),
    }
    if inputs.interim_prior_missing:
        payload['interim_prior_missing'] = True
    return payload


def _payout_stats(
    book: DividendBook, history: FinancialHistory,
) -> tuple[float | None, float | None, int, float | None]:
    from engine.data.financials_dividends import par_value, year_shares
    base_year = history.latest.fiscal_year if history.latest is not None else None
    par = par_value(history, base_year) if base_year is not None else None
    pays: list[float] = []
    for entry in book.years:
        if not entry.has_annual_final or entry.ordinary_per_share <= 0:
            continue
        annual = history.year(entry.fiscal_year)
        if annual is None:
            continue
        profit = annual.number('net_profit_parent')
        if profit is None or profit <= 0:
            continue
        count = year_shares(annual, par)
        if count is None or count <= 0:
            continue
        pays.append(entry.ordinary_per_share * count / profit)
    if not pays:
        return (None, None, 0, None)
    latest = pays[0]
    mean3 = statistics.fmean(pays[:3]) if len(pays) >= 3 else statistics.fmean(pays)
    cv = None
    if len(pays) >= 2 and statistics.fmean(pays) > 0:
        cv = statistics.pstdev(pays[:3]) / statistics.fmean(pays[:3])
    return (latest, mean3, len(pays), cv)


def compute_selection_metrics(
    snapshot: Snapshot | None, history: FinancialHistory | None, book: DividendBook | None,
) -> SelectionMetrics | None:
    """最近财年经营指标：资本开支强度、现金转化与派息统计。"""
    if snapshot is None or history is None:
        return None
    latest = history.latest
    if latest is None:
        return None
    capex = latest.number('capex')
    revenue = latest.number('revenue')
    profit = latest.number('net_profit_parent')
    capex_intensity = capex / revenue if capex is not None and revenue else None
    conversion = None
    try:
        bridge = build_fcff_bridge(history, latest.fiscal_year)
        if profit and profit > 0:
            conversion = bridge.fcff / profit
    except ValuationError:
        conversion = None
    payout_latest = payout_mean = cv = None
    years_observed = 0
    if book is not None:
        payout_latest, payout_mean, years_observed, cv = _payout_stats(book, history)
    return SelectionMetrics(
        capex_intensity=capex_intensity, cash_conversion=conversion, payout_latest=payout_latest,
        payout_mean_3y=payout_mean, dividend_years_observed=years_observed,
        dividend_stability_cv=cv,
    )


def price_fact(snapshot: Snapshot | None) -> dict[str, Any] | None:
    """只有「已收盘 + 数值可用」的价格才允许用于现价比较。"""
    if snapshot is None:
        return None
    fact = snapshot.fact('price.close')
    if fact is None or not fact.is_usable_number:
        return None
    bar = snapshot.fact('price.bar_status')
    if bar is not None and str(bar.value) != 'closed':
        return None
    return {
        'value': float(fact.value), 'unit': 'CNY_per_share', 'currency': fact.currency or 'CNY',
        'as_of': fact.period, 'price_type': 'close_unadjusted', 'available_at': fact.available_at,
        'source': fact.source.to_dict() if fact.source else None,
        'bar_status': str(bar.value) if bar is not None else None,
    }


__all__ = ["compute_selection_metrics", "inputs_payload", "price_fact", "usable_number"]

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
    return {
        'revenue': inputs.revenue, 'ebit_margin': inputs.ebit_margin, 'tax_rate': inputs.tax_rate,
        'payout': inputs.payout, 'payout_years': list(inputs.payout_years),
        'payout_missing_years': list(inputs.payout_missing_years), 'roe_latest': inputs.roe_latest,
        'roe_5y': inputs.roe_5y, 'revenue_cagr5': inputs.revenue_cagr5,
        'year1_growth': inputs.year1_growth, 'year1_basis': inputs.year1_basis,
        'debt': inputs.debt, 'debt_components': inputs.debt_components,
        'missing_debt_components': list(inputs.missing_debt_components),
        'average_debt': inputs.average_debt, 'interest_expense': inputs.interest_expense,
        'interest_missing': inputs.interest_missing, 'monetary_funds': inputs.monetary_funds,
        'cash_equivalents_end': inputs.cash_equivalents_end,
        'cash_equivalents_component': inputs.cash_equivalents_component,
        'non_cash_equivalents': inputs.non_cash_equivalents,
        'operating_cash_need': inputs.operating_cash_need, 'available_cash': inputs.available_cash,
        'minority_equity': inputs.minority_equity, 'net_profit': inputs.net_profit,
        'net_profit_parent': inputs.net_profit_parent, 'minority_profit': inputs.minority_profit,
        'loan_advance': inputs.loan_advance,
        'accept_deposit_interbank': inputs.accept_deposit_interbank,
        'total_assets': inputs.total_assets, 'ocf_5y': inputs.ocf_5y, 'profit_5y': inputs.profit_5y,
        'loss_years': inputs.loss_years, 'loss_years_7': inputs.loss_years_7,
        'loss_missing_10': list(inputs.loss_missing_10),
        'loss_missing_7': list(inputs.loss_missing_7),
        'ocf_missing_years': list(inputs.ocf_missing_years),
        'dividend_3y_total': inputs.dividend_3y_total,
        'ocf_capex_3y_total': inputs.ocf_capex_3y_total,
        'dividend_missing_years': list(inputs.dividend_missing_years),
        'available_years': inputs.available_years, 'ebitda': inputs.ebitda,
        'ebit_margin_ttm': inputs.ebit_margin_ttm,
        'ytd_revenue_yoy': inputs.ytd_revenue_yoy, 'ytd_profit_yoy': inputs.ytd_profit_yoy,
        'operating_occupation': inputs.operating_occupation,
        'operating_fields_missing': inputs.operating_fields_missing,
        'notes': list(inputs.notes),
    }


def base_year_change(
    record: dict[str, Any], inputs: CompanyInputs, history: FinancialHistory, base_year: int,
) -> tuple[float | None, float | None]:
    """基期与上一财年的营业收入、归母净利润同比；写入记录的 base_year_change。"""
    prior_year = history.year(base_year - 1)
    prior_revenue = prior_year.number('revenue') if prior_year is not None else None
    prior_profit = prior_year.number('net_profit_parent') if prior_year is not None else None
    revenue_yoy = (
        inputs.revenue / prior_revenue - 1.0
        if prior_revenue not in (None, 0) and prior_revenue > 0 else None
    )
    profit_yoy = (
        inputs.net_profit_parent / prior_profit - 1.0
        if prior_profit not in (None, 0) and prior_profit > 0
        and (inputs.net_profit_parent is not None) else None
    )
    record['base_year_change'] = {
        'fiscal_year': base_year, 'revenue': inputs.revenue, 'prior_revenue': prior_revenue,
        'revenue_yoy': revenue_yoy, 'net_profit_parent': inputs.net_profit_parent,
        'prior_net_profit_parent': prior_profit, 'profit_yoy': profit_yoy,
    }
    return revenue_yoy, profit_yoy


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


__all__ = [
    "base_year_change", "compute_selection_metrics", "inputs_payload", "price_fact",
    "usable_number",
]

"""把财务事实整理成政策需要的比率。

基准财年、利润率、税率、资本开支、营运资本、派息、负债、现金与亏损窗口都在这里
从年报和分红账本算出来；缺哪一项就报出哪一项，不做默认填充。
"""

from __future__ import annotations

import statistics
from typing import Any, Callable

from engine.data.financials_annual import AnnualFinancials, FinancialHistory
from engine.data.financials_dividends import DividendBook, par_value, year_shares
from engine.valuation.company import CompanyInputs
from engine.valuation.errors import PolicyModelError
from engine.valuation.policy import EquityPolicy



def _annual(history: FinancialHistory, fiscal_year: int) -> AnnualFinancials | None:
    return history.year(fiscal_year)


def _average_over_years(
    history: FinancialHistory, base_year: int, window: int,
    fn: Callable[[AnnualFinancials], float | None],
) -> tuple[float | None, list[str]]:
    values: list[float] = []
    used: list[str] = []
    for offset in range(window):
        year = base_year - offset
        annual = _annual(history, year)
        if annual is None:
            continue
        value = fn(annual)
        if value is None:
            continue
        values.append(value)
        used.append(str(year))
    if not values:
        return None, []
    return statistics.fmean(values), used


def _ebit(annual: AnnualFinancials) -> float | None:
    pretax = annual.number("pretax_profit")
    if pretax is None:
        return None
    finance = annual.number("finance_expense")
    return pretax + (finance if finance is not None else 0.0)


def _da(annual: AnnualFinancials) -> float:
    parts = ("depreciation", "amortization_intangible", "amortization_lt_prepaid", "amortization_right_of_use")
    return sum(annual.number(name) or 0.0 for name in parts)


def _payout_stats(
    book: DividendBook | None, history: FinancialHistory, shares: float,
    base_year: int, window: int,
) -> tuple[float, tuple[int, ...], tuple[int, ...], list[str]]:
    """某财年派息率 = 每股派息 ÷ 该财年基本每股收益（等价于分红总额 ÷ 归母净利润，R10）。"""
    if book is None:
        return 0.0, (), (), ["没有分红账本：派息率按 0 处理"]
    notes: list[str] = []
    par = par_value(history, base_year)
    if par is None:
        notes.append("无法由股本与每股收益推出面值：派息率退回「每股派息 ÷ 基本每股收益」口径")
    by_year = {entry.fiscal_year: entry for entry in book.years}
    pays: list[float] = []
    years: list[int] = []
    missing: list[int] = []
    for offset in range(window):
        year = base_year - offset
        entry = by_year.get(year)
        annual = _annual(history, year)
        if entry is None or annual is None or not entry.has_annual_final or entry.ordinary_per_share <= 0:
            missing.append(year)
            continue
        profit = annual.number("net_profit_parent")
        shares_year = year_shares(annual, par)
        if profit is None or profit <= 0 or shares_year is None or shares_year <= 0:
            missing.append(year)
            continue
        pays.append(entry.ordinary_per_share * shares_year / profit)
        years.append(year)
    if not pays:
        notes.append("近 3 个财年没有可用的年度现金分红：派息率按 0 处理")
        return 0.0, (), tuple(missing), notes
    if missing:
        notes.append(
            "派息率窗口缺少年份（该年无年度分红、无归母净利润或基本每股收益）："
            + "、".join(str(y) for y in missing)
        )
    return statistics.fmean(pays), tuple(years), tuple(missing), notes


def _base_annual(history: FinancialHistory, base_year: int) -> tuple[AnnualFinancials, float]:
    base = _annual(history, base_year)
    if base is None:
        raise PolicyModelError(f"没有 {base_year} 年年报，无法作为基准财年")
    revenue = base.number("revenue")
    if revenue is None or revenue <= 0:
        raise PolicyModelError(f"{base_year} 年营业收入不可用或非正")
    return base, revenue


def _statement_ratios(
    history: FinancialHistory, base_year: int, window: int, policy: EquityPolicy,
) -> tuple[float, list[str], float, list[str]]:
    """EBIT 利润率与实际税率（同一窗口均值）。"""
    ebit_margin, ebit_years = _average_over_years(
        history, base_year, window,
        lambda a: (_ebit(a) / a.number("revenue")) if a.number("revenue") else None,
    )
    if ebit_margin is None:
        raise PolicyModelError("缺少 EBIT 利润率（利润总额/财务费用/营业收入）")
    tax_node = policy.node("forecast.tax_rate")
    tax_cap = float(tax_node["cap"])
    tax_floor = float(tax_node["floor"])

    def _tax(a: AnnualFinancials) -> float | None:
        pretax = a.number("pretax_profit")
        tax = a.number("income_tax")
        if pretax is None or tax is None or pretax == 0:
            return None
        return max(tax_floor, min(tax / pretax, tax_cap))

    tax_rate, tax_years = _average_over_years(history, base_year, window, _tax)
    if tax_rate is None:
        raise PolicyModelError("缺少实际税率（所得税费用/利润总额）")
    return ebit_margin, ebit_years, tax_rate, tax_years


def _ebit_fact(snapshot: Any, period: str) -> float | None:
    """快照里指定报告期的 EBIT ＝ 利润总额 ＋ 财务费用。"""
    pretax = _fact_number(snapshot, period, "pretax_profit")
    if pretax is None:
        return None
    finance = _fact_number(snapshot, period, "finance_expense")
    return pretax + (finance or 0.0)


def _rolling_12m_margin(
    history: FinancialHistory, snapshot: Any, base_year: int, average_margin: float,
) -> tuple[float, float | None, float | None, float | None, str]:
    """最近 12 个月 EBIT 利润率；返回（采用值, 12 个月值, 今年营收同比, 今年归母净利润同比, 说明）。

    最近 12 个月 ＝ 最近年报 ＋ 今年前三季度 − 去年前三季度（营收与 EBIT 同样滚动）。
    """
    latest_period = f"{base_year + 1}-09-30"
    prior_period = f"{base_year}-09-30"
    base = _annual(history, base_year)
    prior_revenue = _fact_number(snapshot, prior_period, "revenue")
    latest_revenue = _fact_number(snapshot, latest_period, "revenue")
    ytd_revenue_yoy = (
        latest_revenue / prior_revenue - 1.0
        if latest_revenue is not None and prior_revenue not in (None, 0) and prior_revenue > 0
        else None
    )
    current_profit = _fact_number(snapshot, latest_period, "net_profit_parent")
    prior_profit = _fact_number(snapshot, prior_period, "net_profit_parent")
    ytd_profit_yoy = (
        current_profit / prior_profit - 1.0
        if current_profit is not None and prior_profit not in (None, 0) and prior_profit > 0
        else None
    )
    fiscal_revenue = base.number("revenue") if base is not None else None
    parts = (
        _ebit(base) if base is not None else None,
        _ebit_fact(snapshot, latest_period), _ebit_fact(snapshot, prior_period),
        fiscal_revenue, latest_revenue, prior_revenue,
    )
    if any(part is None for part in parts) or (latest_revenue or 0) <= 0 or (prior_revenue or 0) <= 0:
        return average_margin, None, ytd_revenue_yoy, ytd_profit_yoy, (
            "缺今年三季报或去年同期数据：EBIT 利润率只用近 3 年平均"
        )
    fiscal_ebit, latest_ebit, prior_ebit = parts[:3]
    rolling_revenue = float(fiscal_revenue) + float(latest_revenue) - float(prior_revenue)
    if rolling_revenue <= 0:
        return average_margin, None, ytd_revenue_yoy, ytd_profit_yoy, (
            "滚动 12 个月营业收入非正：EBIT 利润率只用近 3 年平均"
        )
    rolling_margin = (float(fiscal_ebit) + float(latest_ebit) - float(prior_ebit)) / rolling_revenue
    return min(average_margin, rolling_margin), rolling_margin, ytd_revenue_yoy, ytd_profit_yoy, ""


def _operating_occupation(base: AnnualFinancials) -> tuple[float | None, bool]:
    """经营占用了客户和供应商的钱：未被经营性资产抵掉的应付、合同负债与预收。

    返回（占用额, 是否缺经营性科目）。5 个经营性科目在旧快照里没有时返回 (None, True)。
    """
    new_fields = ("contract_liability", "advance_receipts", "prepayment", "contract_asset", "finance_receivables")
    values = {name: base.number(name) for name in new_fields}
    if all(value is None for value in values.values()):
        return None, True
    notes_receivable = base.number("receivables_notes")
    accounts_receivable = base.number("receivables")
    receivables = notes_receivable if notes_receivable is not None else (accounts_receivable or 0.0)
    operating_assets = (
        receivables
        + (values["finance_receivables"] or 0.0)
        + (values["prepayment"] or 0.0)
        + (values["contract_asset"] or 0.0)
        + (base.number("inventory") or 0.0)
    )
    notes_payable = base.number("notes_payable")
    payables = notes_payable if notes_payable is not None else (base.number("accounts_payable") or 0.0)
    advanced = (values["contract_liability"] or 0.0) + (values["advance_receipts"] or 0.0)
    return max(0.0, payables + advanced - operating_assets), False


def _roe_profile(
    history: FinancialHistory, base: AnnualFinancials, base_year: int, policy: EquityPolicy,
) -> tuple[float | None, float | None]:
    equity = base.number("equity_parent")
    profit_parent = base.number("net_profit_parent")
    roe_latest = profit_parent / equity if profit_parent is not None and equity else None
    roe_window = int(policy.value("competitive_advantage.roic_start_window"))
    roe_values: list[float] = []
    for offset in range(roe_window):
        annual = _annual(history, base_year - offset)
        if annual is None:
            continue
        prior = _annual(history, base_year - offset - 1)
        profit = annual.number("net_profit_parent")
        equity = annual.number("equity_parent")
        prior_equity = prior.number("equity_parent") if prior is not None else None
        if profit is None or equity is None or equity <= 0:
            continue
        average_equity = (
            (equity + prior_equity) / 2.0
            if prior_equity is not None and prior_equity > 0
            else equity
        )
        roe_values.append(profit / average_equity)
    roe_5y = statistics.fmean(roe_values) if roe_values else None
    return roe_latest, roe_5y


def _growth_inputs(
    history: FinancialHistory, snapshot: Any, base_year: int, revenue: float, policy: EquityPolicy,
) -> tuple[float | None, float, str]:
    growth_window = int(policy.value("forecast.growth_window"))
    cagr5 = None
    five_years_ago = _annual(history, base_year - growth_window)
    if five_years_ago is not None:
        old_revenue = five_years_ago.number("revenue")
        if old_revenue is not None and old_revenue > 0 and revenue > 0:
            cagr5 = (revenue / old_revenue) ** (1.0 / growth_window) - 1.0
    cap = policy.value("forecast.growth_cap")
    year1_growth, year1_basis = _year1_growth(history, snapshot, base_year, cap, growth_window=growth_window)
    return cagr5, year1_growth, year1_basis


def _debt_profile(
    history: FinancialHistory, base: AnnualFinancials, base_year: int, policy: EquityPolicy,
) -> tuple[float, dict[str, float], list[str], float, float | None, bool]:
    debt_components: dict[str, float] = {}
    missing_debt: list[str] = []
    for name in policy.node("discount_rate.cost_of_debt")["interest_bearing_debt"]:
        value = base.number(name)
        if value is None:
            missing_debt.append(name)
            continue
        debt_components[name] = value
    debt = sum(debt_components.values())
    previous = _annual(history, base_year - 1)
    previous_debt = 0.0
    if previous is not None:
        for name in policy.node("discount_rate.cost_of_debt")["interest_bearing_debt"]:
            previous_debt += previous.number(name) or 0.0
    average_debt = (debt + previous_debt) / 2.0
    interest = base.number("interest_expense")
    if interest is None:
        interest = base.number("finance_expense")
    interest_missing = interest is None
    if interest is not None:
        interest = abs(interest)
    return debt, debt_components, missing_debt, average_debt, interest, interest_missing


def _cash_profile(
    base: AnnualFinancials, revenue: float, policy: EquityPolicy,
) -> tuple[float | None, float | None, float | None, float | None, float, float]:
    monetary = base.number("cash")
    # R3：期末现金余额只用 END_CCE（旧字段 cash_flow_end_cce 是同一口径的备份）。
    cash_equiv = base.number("cash_equivalents_end")
    if cash_equiv is None:
        cash_equiv = base.number("cash_flow_end_cce")
    if cash_equiv is not None and cash_equiv <= 0:
        cash_equiv = None
    component = base.number("cash_equivalents_component")
    # R4：非现金等价物货币资金 = 货币资金 − END_CCE；只披露，仍从可抵扣现金中扣除。
    non_cash = None
    if monetary is not None and cash_equiv is not None:
        non_cash = max(0.0, monetary - cash_equiv)
    operating_need = revenue * policy.value("quality.cash.operating_cash_need")
    if monetary is not None:
        available_cash = max(0.0, monetary - (non_cash or 0.0) - operating_need)
    else:
        available_cash = 0.0
    return monetary, cash_equiv, component, non_cash, operating_need, available_cash


def _operating_windows(
    history: FinancialHistory, base_year: int, policy: EquityPolicy,
) -> tuple[float, float, list[int], int, int, list[int], int, list[int]]:
    """经营现金流/利润窗口、亏损年份窗口与可得财年数。"""
    ocf_window = int(policy.node("grade.A")["ocf_window_years"])
    ocf_sum = 0.0
    profit_sum = 0.0
    ocf_years = 0
    ocf_missing: list[int] = []
    for offset in range(ocf_window):
        year = base_year - offset
        annual = _annual(history, year)
        ocf = annual.number("ocf") if annual is not None else None
        p = annual.number("net_profit_parent") if annual is not None else None
        if ocf is None or p is None:
            ocf_missing.append(year)
            continue
        ocf_sum += ocf
        profit_sum += p
        ocf_years += 1
    available_years = len(history.years)
    lookback = int(policy.node("grade.A")["lookback_fiscal_years"])
    loss_years = 0
    loss_missing_10: list[int] = []
    for offset in range(lookback):
        year = base_year - offset
        annual = _annual(history, year)
        p = annual.number("net_profit_parent") if annual is not None else None
        if p is None:
            loss_missing_10.append(year)
            continue
        if p < 0:
            loss_years += 1
    seven_year_window = int(policy.node("grade.B")["lookback_fiscal_years"])
    loss_years_7 = 0
    loss_missing_7: list[int] = []
    for offset in range(seven_year_window):
        year = base_year - offset
        annual = _annual(history, year)
        p = annual.number("net_profit_parent") if annual is not None else None
        if p is None:
            loss_missing_7.append(year)
            continue
        if p < 0:
            loss_years_7 += 1
    return ocf_sum, profit_sum, ocf_missing, available_years, loss_years, loss_missing_10, loss_years_7, loss_missing_7


def _ebitda(base: AnnualFinancials) -> float | None:
    """EBITDA ＝ 基准年 EBIT ＋ 折旧摊销；等级条件用它算净负债/EBITDA。"""
    ebit_base = _ebit(base)
    return (ebit_base + _da(base)) if ebit_base is not None else None


def _dividend_totals(
    history: FinancialHistory, book: DividendBook | None, base: AnnualFinancials, base_year: int,
    policy: EquityPolicy,
) -> tuple[float | None, float | None, list[int]]:
    """近 3 年分红与（经营现金流 − 资本开支）合计：只用于卡片警示（条目五第 3 条）。"""
    coverage_window = int(policy.node("reporting.dividend_warning")["window_years"])
    par = par_value(history, base_year)
    dividend_total = 0.0
    ocf_capex_total = 0.0
    dividend_missing: list[int] = []
    for offset in range(coverage_window):
        year = base_year - offset
        annual = _annual(history, year)
        entry = book.year(year) if book is not None else None
        profit = annual.number("net_profit_parent") if annual is not None else None
        ocf = annual.number("ocf") if annual is not None else None
        capex = annual.number("capex") if annual is not None else None
        shares_year = year_shares(annual, par)
        if (
            annual is None or entry is None or not entry.has_annual_final
            or profit is None or profit <= 0 or shares_year is None
            or ocf is None or capex is None
        ):
            dividend_missing.append(year)
            continue
        dividend_total += entry.ordinary_per_share * shares_year
        ocf_capex_total += ocf - capex
    dividend_3y_total = None if dividend_missing else dividend_total
    ocf_capex_3y_total = None if dividend_missing else ocf_capex_total
    return dividend_3y_total, ocf_capex_3y_total, dividend_missing


def _extraction_notes(
    *, payout_notes: list[str], missing_debt: list[str], cagr5: float | None,
    non_cash: float | None, interest_missing: bool, margin_note: str = "",
    operating_fields_missing: bool = False,
) -> list[str]:
    notes = list(payout_notes)
    if margin_note:
        notes.append(margin_note)
    if operating_fields_missing:
        notes.append(
            "快照缺经营性科目（合同负债、预收款项、预付款项、合同资产、应收款项融资）："
            "现金未扣经营性占用，列为无法量化的计入项（按政策不能给 A/B 级）"
        )
    if missing_debt:
        notes.append("报表未列示的有息负债科目按零处理：" + "、".join(missing_debt))
    if cagr5 is None:
        notes.append("缺 5 年前营业收入：起始增速按 0")
    if non_cash is None:
        notes.append("缺货币资金或期末现金及现金等价物：非现金等价物货币资金无法估算")
    if interest_missing:
        notes.append("利息费用缺失，债务成本取下限（R13，报告中列出）")
    return notes


def extract_inputs(
    *, instrument_id: str, snapshot: Any, history: FinancialHistory,
    book: DividendBook | None, shares: float, price: float, base_year: int,
    policy: EquityPolicy,
) -> CompanyInputs:
    """把财务事实整理成政策需要的比率；缺哪项就报出哪项，不做默认填充。"""
    base, revenue = _base_annual(history, base_year)
    window = int(policy.value("forecast.statement_ratios_window"))
    ebit_margin_3y, ebit_years, tax_rate, tax_years = _statement_ratios(
        history, base_year, window, policy,
    )
    ebit_margin, ebit_margin_ttm, ytd_revenue_yoy, ytd_profit_yoy, margin_note = (
        _rolling_12m_margin(history, snapshot, base_year, ebit_margin_3y)
    )
    payout_window = int(policy.value("forecast.payout_window"))
    payout, payout_years, payout_missing, payout_notes = _payout_stats(
        book, history, shares, base_year, payout_window,
    )
    roe_latest, roe_5y = _roe_profile(history, base, base_year, policy)
    cagr5, year1_growth, year1_basis = _growth_inputs(history, snapshot, base_year, revenue, policy)
    debt, debt_components, missing_debt, average_debt, interest, interest_missing = _debt_profile(
        history, base, base_year, policy,
    )
    monetary, cash_equiv, component, non_cash, operating_need, available_cash = _cash_profile(
        base, revenue, policy,
    )
    operating_occupation, operating_fields_missing = _operating_occupation(base)
    if operating_occupation is not None:
        available_cash = max(0.0, available_cash - operating_occupation)
    minority = base.number("minority_equity") or 0.0
    profit_parent = base.number("net_profit_parent")
    net_profit = base.number("net_profit")
    minority_profit = net_profit - profit_parent if net_profit is not None and profit_parent is not None else None
    (
        ocf_sum, profit_sum, ocf_missing, available_years,
        loss_years, loss_missing_10, loss_years_7, loss_missing_7,
    ) = _operating_windows(history, base_year, policy)
    ebitda = _ebitda(base)
    dividend_3y_total, ocf_capex_3y_total, dividend_missing = _dividend_totals(
        history, book, base, base_year, policy,
    )
    notes = _extraction_notes(
        payout_notes=payout_notes, missing_debt=missing_debt, cagr5=cagr5,
        non_cash=non_cash, interest_missing=interest_missing,
        margin_note=margin_note, operating_fields_missing=operating_fields_missing,
    )
    return CompanyInputs(
        instrument_id=instrument_id, base_year=base_year, shares=shares, price=price, revenue=revenue,
        ebit_margin=ebit_margin, ebit_margin_years=tuple(ebit_years), tax_rate=tax_rate,
        tax_rate_years=tuple(tax_years), payout=payout, payout_years=payout_years,
        roe_latest=roe_latest, roe_5y=roe_5y, revenue_cagr5=cagr5,
        year1_growth=year1_growth, year1_basis=year1_basis,
        debt=debt, debt_components=debt_components,
        missing_debt_components=tuple(missing_debt), average_debt=average_debt,
        interest_expense=interest, monetary_funds=monetary, cash_equivalents_end=cash_equiv,
        cash_equivalents_basis="END_CCE" if cash_equiv is not None else None,
        non_cash_equivalents=non_cash, operating_cash_need=operating_need,
        available_cash=available_cash, minority_equity=minority,
        net_profit=net_profit, net_profit_parent=profit_parent, minority_profit=minority_profit,
        loan_advance=base.number("loan_advance"),
        accept_deposit_interbank=base.number("accept_deposit_interbank"),
        total_assets=base.number("total_assets"),
        ocf_5y=ocf_sum, profit_5y=profit_sum, loss_years=loss_years, available_years=available_years,
        ebitda=ebitda, notes=tuple(notes),
        loss_years_7=loss_years_7, cash_equivalents_component=component,
        loss_missing_10=tuple(loss_missing_10), loss_missing_7=tuple(loss_missing_7),
        ocf_missing_years=tuple(ocf_missing),
        dividend_3y_total=dividend_3y_total, ocf_capex_3y_total=ocf_capex_3y_total,
        dividend_missing_years=tuple(dividend_missing), payout_missing_years=payout_missing,
        interest_missing=interest_missing,
        ebit_margin_ttm=ebit_margin_ttm, ytd_revenue_yoy=ytd_revenue_yoy,
        ytd_profit_yoy=ytd_profit_yoy, operating_occupation=operating_occupation,
        operating_fields_missing=operating_fields_missing,
    )


def _year1_growth(history: FinancialHistory, snapshot: Any, base_year: int, cap: float, *, growth_window: int) -> tuple[float, str]:
    """第 1 年增速：优先最近一期累计营收同比；取不到退回受上限约束的复合增速。"""
    latest_period = f"{base_year + 1}-09-30"
    base_period = f"{base_year}-09-30"
    latest = _fact_number(snapshot, latest_period, "revenue")
    base = _fact_number(snapshot, base_period, "revenue")
    if latest is not None and base is not None and base > 0:
        raw = latest / base - 1.0
        capped = min(raw, cap)
        suffix = f"；受 {cap:.0%} 上限约束" if capped < raw else ""
        return capped, (f"{latest_period} 累计营业收入 / {base_period} 累计营业收入 − 1" + suffix)
    # 退回 5 年复合增速（受上限约束）
    five_years_ago = history.year(base_year - growth_window)
    current = history.year(base_year)
    if five_years_ago is not None and current is not None:
        old = five_years_ago.number("revenue")
        new = current.number("revenue")
        if old is not None and old > 0 and new is not None and new > 0:
            cagr = (new / old) ** (1.0 / growth_window) - 1.0
            return min(cagr, cap), "未取得同期累计营收：退回受上限约束的 5 年复合增速"
    return 0.0, "未取得同期累计营收且无 5 年复合增速：第 1 年增速按 0"


def _fact_number(snapshot: Any, period: str, suffix: str) -> float | None:
    """直接读快照里的指定报告期事实（含非年报期）。"""
    if snapshot is None:
        return None
    fact = snapshot.fact(f"fin.{period}.{suffix}")
    if fact is None or not fact.is_usable_number:
        return None
    return float(fact.value)


__all__ = ["CompanyInputs", "PolicyModelError", "extract_inputs"]

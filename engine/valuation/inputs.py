"""把财务事实整理成政策需要的比率。

四个输入（正常经营利润、可用现金、起始回报、增长起点）在这里从年报、今年三季报与
资产负债表算出来；评级要用的现金流、杠杆与亏损窗口也在这里。缺哪一项就报出哪一项，
不做默认填充；每个数字都能与年报逐项核对。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

from engine.data.financials_annual import AnnualFinancials, FinancialHistory
from engine.data.financials_dividends import DividendBook, par_value, year_shares
from engine.valuation.company import CompanyInputs
from engine.valuation.errors import PolicyModelError
from engine.valuation.policy import EquityPolicy

CURRENT_YTD = "09-30"


@dataclass(frozen=True)
class Rolling12M:
    """最近 12 个月 ＝ 最近年报 ＋ 今年前三季度 − 去年前三季度（营收、EBIT、归母净利润）。"""

    revenue_fy: float
    ebit_fy: float
    revenue_ttm: float | None
    ebit_ttm: float | None
    net_profit_ttm: float | None
    ytd_revenue_yoy: float | None

    @property
    def has_interim(self) -> bool:
        """有今年三季报且去年前三季度可比：最近 12 个月才有独立口径。"""
        return self.revenue_ttm is not None


def _annual(history: FinancialHistory, fiscal_year: int) -> AnnualFinancials | None:
    return history.year(fiscal_year)


def _ebit(annual: AnnualFinancials) -> float | None:
    """EBIT ＝ 利润总额 ＋ 财务费用。"""
    pretax = annual.number("pretax_profit")
    if pretax is None:
        return None
    finance = annual.number("finance_expense")
    return pretax + (finance if finance is not None else 0.0)


def _da(annual: AnnualFinancials) -> float:
    parts = ("depreciation", "amortization_intangible", "amortization_lt_prepaid", "amortization_right_of_use")
    return sum(annual.number(name) or 0.0 for name in parts)


def _fact_number(snapshot: Any, period: str, suffix: str) -> float | None:
    """直接读快照里的指定报告期事实（含非年报期）。"""
    if snapshot is None:
        return None
    fact = snapshot.fact(f"fin.{period}.{suffix}")
    if fact is None or not fact.is_usable_number:
        return None
    return float(fact.value)


def _ebit_fact(snapshot: Any, period: str) -> float | None:
    """快照里指定报告期的 EBIT ＝ 利润总额 ＋ 财务费用。"""
    pretax = _fact_number(snapshot, period, "pretax_profit")
    if pretax is None:
        return None
    return pretax + (_fact_number(snapshot, period, "finance_expense") or 0.0)


def _rolling_12m(history: FinancialHistory, snapshot: Any, base_year: int) -> Rolling12M:
    """把年报与两个三季报期滚在一起；缺今年三季报或去年同期时只保留财年口径。"""
    base = _annual(history, base_year)
    revenue_fy = base.number("revenue") if base is not None else None
    ebit_fy = _ebit(base) if base is not None else None
    profit_fy = base.number("net_profit_parent") if base is not None else None
    if revenue_fy is None or ebit_fy is None:
        raise PolicyModelError(f"{base_year} 年营业收入或 EBIT 不可用")
    latest = f"{base_year + 1}-{CURRENT_YTD}"
    prior = f"{base_year}-{CURRENT_YTD}"
    latest_revenue = _fact_number(snapshot, latest, "revenue")
    prior_revenue = _fact_number(snapshot, prior, "revenue")
    latest_ebit = _ebit_fact(snapshot, latest)
    prior_ebit = _ebit_fact(snapshot, prior)
    latest_profit = _fact_number(snapshot, latest, "net_profit_parent")
    prior_profit = _fact_number(snapshot, prior, "net_profit_parent")

    def rolling(fiscal: float | None, current: float | None, previous: float | None) -> float | None:
        if fiscal is None or current is None or previous is None:
            return None
        return float(fiscal) + float(current) - float(previous)

    ytd_revenue_yoy = (
        latest_revenue / prior_revenue - 1.0
        if latest_revenue is not None and prior_revenue not in (None, 0)
        else None
    )
    return Rolling12M(
        revenue_fy=float(revenue_fy), ebit_fy=float(ebit_fy),
        revenue_ttm=rolling(revenue_fy, latest_revenue, prior_revenue),
        ebit_ttm=rolling(ebit_fy, latest_ebit, prior_ebit),
        net_profit_ttm=rolling(profit_fy, latest_profit, prior_profit),
        ytd_revenue_yoy=ytd_revenue_yoy,
    )


def _tax_rate(
    history: FinancialHistory, base_year: int, policy: EquityPolicy,
) -> tuple[float, tuple[str, ...]]:
    """近 3 年平均实际税率（所得税费用 ÷ 利润总额），按政策上下限截断。"""
    window = int(policy.value("forecast.tax_window"))
    node = policy.node("forecast.tax_rate")
    floor, cap = float(node["floor"]), float(node["cap"])
    values: list[float] = []
    years: list[str] = []
    for offset in range(window):
        annual = _annual(history, base_year - offset)
        if annual is None:
            continue
        pretax, tax = annual.number("pretax_profit"), annual.number("income_tax")
        if pretax is None or tax is None or pretax == 0:
            continue
        values.append(max(floor, min(tax / pretax, cap)))
        years.append(str(base_year - offset))
    if not values:
        raise PolicyModelError("缺少实际税率（所得税费用/利润总额）")
    return statistics.fmean(values), tuple(years)


def _operating_occupation(base: AnnualFinancials) -> tuple[float, tuple[str, ...]]:
    """经营性占用：未被经营性资产抵掉的应付、合同负债与预收（McKinsey 超额现金口径）。

    应付票据及应付账款缺时用应付账款（快照没有单列应付票据）；应收票据及应收账款缺时用
    应收账款；单个科目缺按 0，并把缺的科目名字带出来写进卡片「局限」。
    """
    missing: list[str] = []
    receivables = base.number("receivables_notes")
    if receivables is None:
        receivables = base.number("receivables")
        if receivables is None:
            missing.append("应收票据及应收账款")
            receivables = 0.0
    payables = base.number("notes_payable")
    if payables is None:
        payables = base.number("accounts_payable")
        if payables is None:
            missing.append("应付票据及应付账款")
            payables = 0.0
    operating_assets = float(receivables)
    operating_liabilities = float(payables)
    for name, label, liability in (
        ("finance_receivables", "应收款项融资", False),
        ("prepayment", "预付款项", False),
        ("contract_asset", "合同资产", False),
        ("inventory", "存货", False),
        ("contract_liability", "合同负债", True),
        ("advance_receipts", "预收款项", True),
    ):
        value = base.number(name)
        if value is None:
            missing.append(label)
            continue
        if liability:
            operating_liabilities += float(value)
        else:
            operating_assets += float(value)
    return max(0.0, operating_liabilities - operating_assets), tuple(missing)


def _available_cash(monetary: float | None, occupation: float) -> float:
    """可用现金 ＝ max（0，货币资金 − 经营性占用）；缺货币资金按 0。"""
    if monetary is None:
        return 0.0
    return max(0.0, float(monetary) - float(occupation))


def _roe_profile(
    history: FinancialHistory, base: AnnualFinancials, base_year: int, policy: EquityPolicy,
    net_profit_ttm: float | None,
) -> tuple[float | None, float | None]:
    """近 5 年平均 ROE（每年用平均归母净资产）与最近 12 个月 ROE（÷ 最近财年末归母净资产）。"""
    window = int(policy.value("competitive_advantage.roic_start_window"))
    roe_values: list[float] = []
    for offset in range(window):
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
    equity_latest = base.number("equity_parent")
    roe_ttm = (
        net_profit_ttm / equity_latest
        if net_profit_ttm is not None and equity_latest not in (None, 0)
        else None
    )
    return roe_5y, roe_ttm


def _revenue_cagr5(
    history: FinancialHistory, base_year: int, revenue_fy: float, policy: EquityPolicy,
) -> float | None:
    """过去 5 个财年的营业收入复合增速（营业收入取最近财年，与增长起点同一口径）。"""
    window = int(policy.value("forecast.growth_window"))
    old = _annual(history, base_year - window)
    old_revenue = old.number("revenue") if old is not None else None
    if old_revenue is None or old_revenue <= 0:
        return None
    return (float(revenue_fy) / float(old_revenue)) ** (1.0 / window) - 1.0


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


def _operating_windows(
    history: FinancialHistory, base_year: int, policy: EquityPolicy,
) -> tuple[float, float, list[int], int, int, list[int], int, list[int]]:
    """经营现金流/利润窗口、亏损年份窗口与可得财年数。"""
    ocf_window = int(policy.node("grade.A")["ocf_window_years"])
    ocf_sum = 0.0
    profit_sum = 0.0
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
    *, missing_debt: list[str], cagr5: float | None, monetary: float | None,
    operating_missing: tuple[str, ...], interest_missing: bool, interim_note: str = "",
) -> list[str]:
    notes: list[str] = []
    if interim_note:
        notes.append(interim_note)
    if operating_missing:
        notes.append("经营性占用缺科目，按 0 处理：" + "、".join(operating_missing))
    if missing_debt:
        notes.append("报表未列示的有息负债科目按零处理：" + "、".join(missing_debt))
    if cagr5 is None:
        notes.append("缺 5 年前营业收入：起始增速按 0")
    if monetary is None:
        notes.append("缺货币资金：可用现金按 0")
    if interest_missing:
        notes.append("利息费用缺失，债务成本取下限（R13，报告中列出）")
    return notes


def extract_inputs(
    *, instrument_id: str, snapshot: Any, history: FinancialHistory,
    book: DividendBook | None, shares: float, price: float, base_year: int,
    policy: EquityPolicy,
) -> CompanyInputs:
    """把财务事实整理成政策需要的比率；缺哪项就报出哪项，不做默认填充。"""
    base = _annual(history, base_year)
    if base is None:
        raise PolicyModelError(f"没有 {base_year} 年年报，无法作为基准财年")
    rolling = _rolling_12m(history, snapshot, base_year)
    tax_rate, tax_years = _tax_rate(history, base_year, policy)
    occupation, operating_missing = _operating_occupation(base)
    monetary = base.number("cash")
    available_cash = _available_cash(monetary, occupation)
    roe_5y, roe_ttm = _roe_profile(history, base, base_year, policy, rolling.net_profit_ttm)
    cagr5 = _revenue_cagr5(history, base_year, rolling.revenue_fy, policy)
    debt, debt_components, missing_debt, average_debt, interest, interest_missing = _debt_profile(
        history, base, base_year, policy,
    )
    minority = base.number("minority_equity") or 0.0
    profit_parent = base.number("net_profit_parent")
    net_profit = base.number("net_profit")
    minority_profit = net_profit - profit_parent if net_profit is not None and profit_parent is not None else None
    (
        ocf_sum, profit_sum, ocf_missing, available_years,
        loss_years, loss_missing_10, loss_years_7, loss_missing_7,
    ) = _operating_windows(history, base_year, policy)
    dividend_3y_total, ocf_capex_3y_total, dividend_missing = _dividend_totals(
        history, book, base, base_year, policy,
    )
    interim_note = "" if rolling.has_interim else "今年还没有定期报告：最近 12 个月＝最近财年"
    notes = _extraction_notes(
        missing_debt=missing_debt, cagr5=cagr5, monetary=monetary,
        operating_missing=operating_missing, interest_missing=interest_missing,
        interim_note=interim_note,
    )
    return CompanyInputs(
        instrument_id=instrument_id, base_year=base_year, shares=shares, price=price,
        revenue_fy=rolling.revenue_fy,
        revenue_ttm=rolling.revenue_ttm if rolling.revenue_ttm is not None else rolling.revenue_fy,
        ytd_revenue_yoy=rolling.ytd_revenue_yoy,
        ebit_fy=rolling.ebit_fy, ebit_ttm=rolling.ebit_ttm,
        tax_rate=tax_rate, tax_rate_years=tax_years,
        roe_5y=roe_5y, roe_ttm=roe_ttm, revenue_cagr5=cagr5,
        debt=debt, debt_components=debt_components,
        missing_debt_components=tuple(missing_debt), average_debt=average_debt,
        interest_expense=interest, interest_missing=interest_missing,
        monetary_funds=monetary, operating_occupation=occupation,
        operating_missing_fields=operating_missing,
        available_cash=available_cash, minority_equity=minority,
        net_profit=net_profit, net_profit_parent=profit_parent, minority_profit=minority_profit,
        ocf_5y=ocf_sum, profit_5y=profit_sum, loss_years=loss_years, available_years=available_years,
        ebitda=_ebitda(base), notes=tuple(notes),
        loss_years_7=loss_years_7,
        loss_missing_10=tuple(loss_missing_10), loss_missing_7=tuple(loss_missing_7),
        ocf_missing_years=tuple(ocf_missing),
        dividend_3y_total=dividend_3y_total, ocf_capex_3y_total=ocf_capex_3y_total,
        dividend_missing_years=tuple(dividend_missing),
    )


__all__ = ["CompanyInputs", "PolicyModelError", "Rolling12M", "extract_inputs"]

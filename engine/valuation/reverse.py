"""反向估值「市场在赌什么」：用正式两层模型反解竞争优势期（非银行）。

v1.3（审查 2-2）：不再用 Mauboussin & Rappaport 的 CAP 老公式，而是把正式模型的
同一个 NOPAT₀、WACC、ROIC₀、g₀ 与回落方式原样搬过来，只把竞争优势期 N 当未知数，
反解「现价相当于高回报还能维持几年」（0–60 年，按整年）。

这里只算数、只报缺了哪项，不排卡片文字，也不改任何结论、买点与账本；
银行的市场隐含 ROE 在 engine/valuation/bank.py 里算。
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from typing import Any, Mapping

from engine.data.financials_annual import load_annual_history
from engine.valuation.numbers import to_float
from engine.valuation.two_layer import ParentAllocation, value_chain

MAX_YEARS = 60
ROE_LOOKBACK_YEARS = 10
ROE_MIN_YEARS = 5


def qualified_years(
    roe_rows: tuple[tuple[int, float], ...], threshold: float,
) -> int | None:
    """最近连续 M 年 ROE ≥ 门槛（只看已有且连续的年报）。"""
    if not roe_rows:
        return None
    streak = 0
    for _year, roe in sorted(roe_rows, reverse=True):
        if roe < threshold:
            break
        streak += 1
    return streak


@dataclass(frozen=True)
class ImpliedCap:
    """一家非银行公司的反推结果与用到的每个数；missing 非空时不计算。"""

    status: str
    years: int | None = None
    current_years: int | None = None
    value_zero: float | None = None
    value_at_max: float | None = None
    price: float | None = None
    wacc: float | None = None
    roic_start: float | None = None
    growth_start: float | None = None
    terminal_growth: float | None = None
    nopat0: float | None = None
    deduction: float | None = None
    missing: tuple[str, ...] = ()
    qualified_years: int | None = None
    roe_threshold: float | None = None
    average_roe: float | None = None
    roe_rows: tuple[tuple[int, float], ...] = ()


def _history_roe_rows(snapshot: Any, base_year: int | None) -> tuple[tuple[int, float], ...]:
    """近 10 年平均 ROE（归母净利润 ÷ 归母净资产）与连续达标年数用的逐年值。"""
    if snapshot is None or base_year is None:
        return ()
    history = load_annual_history(snapshot)
    rows: list[tuple[int, float]] = []
    for offset in range(ROE_LOOKBACK_YEARS):
        annual = history.year(base_year - offset)
        if annual is None:
            continue
        profit = annual.number("net_profit_parent")
        equity = annual.number("equity_parent")
        if profit is None or equity is None or equity <= 0:
            continue
        rows.append((base_year - offset, profit / equity))
    return tuple(rows)


def _per_share(
    nopat0: float, *, wacc: float, roic0: float, growth0: float, years: int,
    terminal_growth: float, parent: ParentAllocation, deduction: float,
) -> float:
    chain = value_chain(
        nopat0, wacc=wacc, roic0=roic0, growth0=growth0, years=years,
        terminal_growth=terminal_growth,
    )
    return parent.per_share(chain.enterprise_value) - deduction


def _parent_from_record(record: Mapping[str, Any]) -> ParentAllocation | None:
    """从记录的两层价值桥接块还原母公司分摊口径。"""
    bridge = ((record.get("two_layer") or {}).get("bridge")) or {}
    shares = to_float(bridge.get("shares"))
    cash = to_float(bridge.get("available_cash"))
    debt = to_float(bridge.get("debt"))
    if shares is None or cash is None or debt is None:
        return None
    from engine.valuation.model import EquityBridge

    return ParentAllocation(
        bridge=EquityBridge(debt=debt, cash=cash, shares=shares),
        profit_share=to_float(bridge.get("parent_profit_share")),
        minority_equity=to_float(bridge.get("minority_equity")) or 0.0,
    )


def _missing(record: Mapping[str, Any], price: float | None) -> list[str]:
    two = record.get("two_layer") or {}
    missing: list[str] = []
    for key, label in (
        ("wacc", "资金成本"), ("terminal_growth", "终值增长"),
        ("normalized_nopat", "正常化经营利润"), ("roic_start", "起始回报"),
        ("growth_start", "起始增速"), ("competitive_years", "竞争优势期"),
    ):
        if two.get(key) is None:
            missing.append(label)
    if (two.get("bridge") or {}).get("shares") in (None, ""):
        missing.append("总股本")
    if price is None:
        missing.append("现价")
    return missing


def equity_reverse(
    record: Mapping[str, Any], snapshot: Any, *, in_pool: bool, roe_threshold: float | None,
) -> ImpliedCap:
    """反解「现价相当于高回报还能维持几年」；不满足条件时只回状态与原因。"""
    price = to_float(record.get("price"))
    missing = _missing(record, price)
    if missing:
        return ImpliedCap(status="not_computed", price=price, missing=tuple(missing))
    two = record.get("two_layer") or {}
    inputs = record.get("inputs") or {}
    parent = _parent_from_record(record)
    if parent is None:
        return ImpliedCap(status="not_computed", price=price, missing=("两层价值的桥接数据",))
    nopat0 = float(two["normalized_nopat"])
    wacc = float(two["wacc"])
    roic0 = float(two["roic_start"])
    growth0 = float(two["growth_start"])
    terminal_growth = float(two["terminal_growth"])
    current_years = int(two["competitive_years"])
    deduction = float((record.get("approximations") or {}).get("counted_total_per_share") or 0.0)
    base_year = record.get("base_year")
    roe_rows = _history_roe_rows(snapshot, int(base_year) if base_year is not None else None)
    average_roe = fmean(value for _year, value in roe_rows) if len(roe_rows) >= ROE_MIN_YEARS else None
    streak = (
        qualified_years(roe_rows, float(roe_threshold))
        if in_pool and roe_threshold is not None and roe_rows
        else None
    )
    common = dict(
        price=price, wacc=wacc, roic_start=roic0, growth_start=growth0,
        terminal_growth=terminal_growth, nopat0=nopat0,
        deduction=deduction, current_years=current_years, qualified_years=streak,
        roe_threshold=float(roe_threshold) if in_pool and roe_threshold is not None else None,
        average_roe=average_roe, roe_rows=roe_rows,
    )
    value_zero = _per_share(
        nopat0, wacc=wacc, roic0=roic0, growth0=growth0, years=0,
        terminal_growth=terminal_growth, parent=parent, deduction=deduction,
    )
    if roic0 <= wacc:
        return ImpliedCap(status="roe_not_above_cost", value_zero=value_zero, **common)
    if price <= value_zero:
        return ImpliedCap(status="below_zero_growth", value_zero=value_zero, **common)
    value_max = _per_share(
        nopat0, wacc=wacc, roic0=roic0, growth0=growth0, years=MAX_YEARS,
        terminal_growth=terminal_growth, parent=parent, deduction=deduction,
    )
    if value_max < price:
        return ImpliedCap(
            status="over_model", value_zero=value_zero, value_at_max=value_max, **common,
        )
    low, high = 0, MAX_YEARS
    while high - low > 1:
        middle = (low + high) // 2
        value = _per_share(
            nopat0, wacc=wacc, roic0=roic0, growth0=growth0, years=middle,
            terminal_growth=terminal_growth, parent=parent, deduction=deduction,
        )
        if value < price:
            low = middle
        else:
            high = middle
    return ImpliedCap(
        status="computed", years=high, value_zero=value_zero, value_at_max=value_max, **common,
    )


__all__ = ["ImpliedCap", "MAX_YEARS", "equity_reverse", "qualified_years"]

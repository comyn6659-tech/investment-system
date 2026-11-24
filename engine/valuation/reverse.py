"""反向估值：按现价反推市场默认的竞争优势期（非银行）与隐含减值（银行）。

出处：Mauboussin & Rappaport《Expectations Investing》的市场隐含竞争优势期（CAP）公式
价值 ＝ 盈利 ÷ 资金成本 ＋ 每年新投入 ×（回报率 − 资金成本）× N ÷ [资金成本 ×（1＋资金成本）]。
本模块按股权口径反解 N；银行按现行 v2.1 基准情景的合理市净率反解市场隐含减值。这里只算数、
只报缺了哪项，不排卡片文字，也不改任何结论、买点与账本。
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from typing import Any, Iterable, Mapping, Sequence

from engine.data.financials_annual import FinancialHistory, load_annual_history
from engine.valuation.numbers import to_float

# 展示口径（任务清单 T10）：N 超过 50 年只写「超过 50 年」；ROE 最多回看 10 年、至少 5 年。
CAP_YEARS_DISPLAY_MAX = 50.0
ROE_LOOKBACK_YEARS = 10
ROE_MIN_YEARS = 5
EARNINGS_YEARS = 3


@dataclass(frozen=True)
class CapCalculation:
    """公式结果；status 见 `cap_years`。"""

    status: str
    years: float | None = None
    zero_growth_value: float | None = None


def cap_years(
    *, earnings: float | None, cost_of_equity: float | None, roe: float | None,
    investment: float | None, market_cap: float | None,
) -> CapCalculation:
    """按 CAP 公式反解隐含竞争优势期；不满足公式条件时只回状态，不抛异常。

    status：computed（正常）／over_cap（超过展示上限）／below_zero_growth
    （总市值不高于零增长价值）／roe_not_above_cost（回报不高于资金成本）／not_computed。
    """
    values = (earnings, cost_of_equity, roe, investment, market_cap)
    if any(value is None for value in values):
        return CapCalculation("not_computed")
    if earnings <= 0 or investment <= 0 or cost_of_equity <= 0:
        return CapCalculation("not_computed")
    zero_growth_value = earnings / cost_of_equity
    if market_cap <= zero_growth_value:
        return CapCalculation("below_zero_growth", None, zero_growth_value)
    if roe <= cost_of_equity:
        return CapCalculation("roe_not_above_cost", None, zero_growth_value)
    years = (
        (market_cap - zero_growth_value) * cost_of_equity * (1.0 + cost_of_equity)
        / (investment * (roe - cost_of_equity))
    )
    status = "over_cap" if years > CAP_YEARS_DISPLAY_MAX else "computed"
    return CapCalculation(status, years, zero_growth_value)


@dataclass(frozen=True)
class ImpliedCap:
    """一家非银行公司的反推结果与用到的每个数；missing 非空时不计算。"""

    status: str
    years: float | None = None
    missing: tuple[str, ...] = ()
    earnings: float | None = None
    earnings_rows: tuple[tuple[int, float], ...] = ()
    roe: float | None = None
    roe_rows: tuple[tuple[int, float], ...] = ()
    payout: float | None = None
    payout_years: tuple[int, ...] = ()
    investment: float | None = None
    market_cap: float | None = None
    zero_growth_value: float | None = None
    price: float | None = None
    price_date: str | None = None
    shares: float | None = None
    cost_of_equity: float | None = None
    qualified_years: int | None = None
    roe_threshold: float | None = None


@dataclass(frozen=True)
class ImpliedImpairment:
    """一家银行的反推结果与用到的每个数；no_inputs 表示没有 v2.1 银行估值输入。"""

    status: str
    impairment: float | None = None
    bvps: float | None = None
    fair_pb: float | None = None
    fair_value: float | None = None
    price: float | None = None
    price_date: str | None = None
    implied_return: float | None = None
    cost_of_equity: float | None = None
    missing: tuple[str, ...] = ()


def _base_year(record: Mapping[str, Any], history: FinancialHistory | None) -> int | None:
    """基准财年：优先用估值记录里的基准年，没有就用最新年报年。"""
    year = record.get("base_year")
    if isinstance(year, int):
        return year
    latest = history.latest if history is not None else None
    return latest.fiscal_year if latest is not None else None


def _earnings_rows(
    history: FinancialHistory, base_year: int,
) -> tuple[tuple[tuple[int, float], ...], tuple[int, ...]]:
    """最近 3 个财年的归母净利润；返回（年与值，缺失年份）。"""
    rows: list[tuple[int, float]] = []
    missing: list[int] = []
    for offset in range(EARNINGS_YEARS):
        year = base_year - offset
        annual = history.year(year)
        profit = annual.number("net_profit_parent") if annual is not None else None
        if profit is None:
            missing.append(year)
            continue
        rows.append((year, profit))
    return tuple(rows), tuple(missing)


def _roe_rows(
    history: FinancialHistory, base_year: int,
) -> tuple[tuple[int, float], ...]:
    """近 10 年逐年 ROE ＝ 归母净利润 ÷ 平均归母净资产（与三池口径一致）。"""
    rows: list[tuple[int, float]] = []
    for offset in range(ROE_LOOKBACK_YEARS):
        year = base_year - offset
        annual = history.year(year)
        previous = history.year(year - 1)
        if annual is None or previous is None:
            continue
        profit = annual.number("net_profit_parent")
        equity = annual.number("equity_parent")
        prior = previous.number("equity_parent")
        if profit is None or equity is None or prior is None:
            continue
        average = (equity + prior) / 2.0
        if average <= 0:
            continue
        rows.append((year, profit / average))
    return tuple(rows)


def qualified_years(roe_rows: Sequence[tuple[int, float]], threshold: float) -> int:
    """从最近一个财年往回数连续达到门槛的年数（行按财年降序）。"""
    count = 0
    for _year, roe in roe_rows:
        if roe < threshold:
            break
        count += 1
    return count


def _payout_missing(inputs: Mapping[str, Any], payout: float | None) -> list[str]:
    """近 3 年平均分红率可用吗：缺年份就写缺哪几年，没有记录就写没有。"""
    years = tuple(inputs.get("payout_years") or ())
    missing_years = tuple(inputs.get("payout_missing_years") or ())
    if payout is None or not years:
        return [f"没有近 {EARNINGS_YEARS} 年年度分红记录"]
    if missing_years or len(years) < EARNINGS_YEARS:
        return [f"近 {EARNINGS_YEARS} 年平均分红率缺 {_join_years(missing_years)}"]
    return []


def _join_years(years: Iterable[Any]) -> str:
    return "、".join(str(year) for year in years) if years else "年份"


def _missing_inputs(
    *, earnings_missing: Sequence[int], roe: float | None, roe_rows: Sequence[tuple[int, float]],
    inputs: Mapping[str, Any], payout: float | None, cost_of_equity: float | None,
    price: float | None, shares: float | None, earnings: float | None,
    investment: float | None,
) -> list[str]:
    """凑不齐公式要的数时逐项写清缺什么，不做默认填充。"""
    missing: list[str] = []
    if earnings_missing:
        missing.append(f"近 {EARNINGS_YEARS} 年归母净利润缺 {_join_years(earnings_missing)}")
    if roe is None and not roe_rows:
        missing.append(
            f"近 {ROE_LOOKBACK_YEARS} 年平均 ROE 无法计算（年报缺归母净利润或归母净资产）"
        )
    elif roe is None:
        missing.append(
            f"近 {ROE_LOOKBACK_YEARS} 年平均 ROE 只有 {len(roe_rows)} 年可算"
            f"（至少 {ROE_MIN_YEARS} 年）"
        )
    missing += _payout_missing(inputs, payout)
    if cost_of_equity is None:
        missing.append("股权成本未算出（估值政策模型未执行）")
    elif cost_of_equity <= 0:
        missing.append("股权成本不为正")
    if price is None:
        missing.append("现价")
    if shares is None:
        missing.append("总股本")
    if earnings is not None and earnings <= 0:
        missing.append("近 3 年归母净利润平均为负")
    elif investment is not None and investment <= 0:
        missing.append(f"近 3 年平均分红率 {payout:.1%}，没有留存新投入")
    return missing


def equity_reverse(
    record: Mapping[str, Any],
    snapshot: Any,
    *,
    in_pool: bool,
    roe_threshold: float | None,
) -> ImpliedCap:
    """非银行：从估值记录与快照凑齐 CAP 公式要的数，再按现价反推 N。

    in_pool 指在好公司池或稳定收息池（M 只在池内显示，池外只说明没有连续达标记录）；
    roe_threshold 是规则文件里的单年 ROE 门槛（15%），只在池内使用。
    """
    history = load_annual_history(snapshot) if snapshot is not None else None
    base_year = _base_year(record, history)
    if history is None or base_year is None:
        return ImpliedCap(status="not_computed", missing=("没有可用的年报数据",))
    inputs = record.get("inputs") or {}
    discount = record.get("discount") or {}
    earnings_rows, earnings_missing = _earnings_rows(history, base_year)
    roe_rows = _roe_rows(history, base_year)
    earnings = (
        fmean(value for _year, value in earnings_rows)
        if len(earnings_rows) == EARNINGS_YEARS
        else None
    )
    roe = fmean(value for _year, value in roe_rows) if len(roe_rows) >= ROE_MIN_YEARS else None
    payout = to_float(inputs.get("payout"))
    price = to_float(record.get("price"))
    shares = to_float(record.get("shares"))
    cost_of_equity = to_float(discount.get("cost_of_equity"))
    investment = earnings * (1.0 - payout) if earnings is not None and payout is not None else None
    market_cap = price * shares if price is not None and shares is not None else None
    missing = _missing_inputs(
        earnings_missing=earnings_missing, roe=roe, roe_rows=roe_rows, inputs=inputs,
        payout=payout, cost_of_equity=cost_of_equity, price=price, shares=shares,
        earnings=earnings, investment=investment,
    )
    calculation = (
        cap_years(
            earnings=earnings, cost_of_equity=cost_of_equity, roe=roe,
            investment=investment, market_cap=market_cap,
        )
        if not missing
        else CapCalculation("not_computed")
    )
    return ImpliedCap(
        status="not_computed" if missing else calculation.status,
        years=calculation.years,
        missing=tuple(missing),
        earnings=earnings,
        earnings_rows=earnings_rows,
        roe=roe,
        roe_rows=roe_rows,
        payout=payout,
        payout_years=tuple(int(year) for year in inputs.get("payout_years") or ()),
        investment=investment,
        market_cap=market_cap,
        zero_growth_value=calculation.zero_growth_value,
        price=price,
        price_date=str(record.get("price_as_of") or "") or None,
        shares=shares,
        cost_of_equity=cost_of_equity,
        qualified_years=(
            qualified_years(roe_rows, float(roe_threshold))
            if in_pool and roe_threshold is not None and roe_rows
            else None
        ),
        roe_threshold=float(roe_threshold) if in_pool and roe_threshold is not None else None,
    )


def bank_reverse(valuation: Mapping[str, Any] | None) -> ImpliedImpairment:
    """银行：用 v2.1 基准情景的合理市净率反解市场隐含减值 h ＝ 1 − 现价 ÷（每股净资产 × 合理市净率）。"""
    if not valuation:
        return ImpliedImpairment(status="no_inputs", missing=("暂无银行估值输入",))
    bvps = to_float(valuation.get("bvps"))
    fair_pb = to_float((valuation.get("multiples") or {}).get("base"))
    price = to_float(valuation.get("price"))
    missing: list[str] = []
    if bvps is None:
        missing.append("普通股口径每股净资产")
    if fair_pb is None:
        missing.append("基准情景合理市净率")
    if price is None:
        missing.append("现价")
    if missing:
        return ImpliedImpairment(status="not_computed", missing=tuple(missing))
    fair_value = bvps * fair_pb
    if fair_value <= 0:
        return ImpliedImpairment(status="not_computed", missing=("基准情景合理市净率不为正",))
    impairment = 1.0 - price / fair_value
    return ImpliedImpairment(
        status="no_impairment" if impairment <= 0 else "computed",
        impairment=impairment,
        bvps=bvps,
        fair_pb=fair_pb,
        fair_value=fair_value,
        price=price,
        price_date=str(valuation.get("price_date") or "") or None,
        implied_return=to_float(valuation.get("implicit_return")),
        cost_of_equity=to_float(valuation.get("cost_of_equity")),
    )


__all__ = [
    "CAP_YEARS_DISPLAY_MAX",
    "CapCalculation",
    "ImpliedCap",
    "ImpliedImpairment",
    "bank_reverse",
    "cap_years",
    "equity_reverse",
    "qualified_years",
]

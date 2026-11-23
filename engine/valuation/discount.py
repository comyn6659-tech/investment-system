"""折现率：净有息负债、WACC 与杠杆护栏（R9、R14）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from engine.valuation.company import CompanyInputs
from engine.valuation.errors import PolicyModelError
from engine.valuation.policy import EquityPolicy


@dataclass(frozen=True)
class DiscountBuild:
    risk_free: float; equity_risk_premium: float; company_premium: float; cost_of_equity: float; cost_of_debt: float
    cost_of_debt_display: str; tax_rate: float; debt: float; net_debt: float; market_cap: float
    equity_weight: float; debt_weight: float; wacc: float; interest_expense: float | None; net_cash: bool
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk_free": self.risk_free, "equity_risk_premium": self.equity_risk_premium,
            "company_specific_premium": self.company_premium, "cost_of_equity": self.cost_of_equity,
            "cost_of_debt": self.cost_of_debt, "cost_of_debt_display": self.cost_of_debt_display,
            "tax_rate": self.tax_rate, "debt": self.debt, "net_debt": self.net_debt,
            "market_cap": self.market_cap, "equity_weight": self.equity_weight,
            "debt_weight": self.debt_weight, "wacc": self.wacc,
            "interest_expense": self.interest_expense, "net_cash": self.net_cash,
            "notes": list(self.notes),
        }


def net_interest_bearing_debt(policy: EquityPolicy, inputs: CompanyInputs) -> float:
    """R9：净有息负债 = max(0, 有息负债 − 可抵扣现金)。"""
    floor = float(policy.node("grade.net_debt")["floor"])
    return max(floor, inputs.debt - inputs.available_cash)


def build_discount(policy: EquityPolicy, inputs: CompanyInputs, *, risk_free: float) -> DiscountBuild:
    erp = policy.value("discount_rate.equity_risk_premium")
    company = policy.value("discount_rate.company_specific_premium")
    ke = risk_free + erp + company
    notes: list[str] = []
    if inputs.average_debt > 0 and inputs.interest_expense is not None:
        raw_kd = inputs.interest_expense / inputs.average_debt
    else:
        raw_kd = risk_free
        notes.append("平均有息负债为零或利息费用缺失：债务成本取下限（规范化无风险利率）")
    kd = max(raw_kd, risk_free)
    if kd > raw_kd:
        notes.append(f"观测债务成本 {raw_kd:.2%} 低于无风险利率，按政策下限取 {risk_free:.2%}")
    market_cap = inputs.price * inputs.shares
    net_debt = net_interest_bearing_debt(policy, inputs)
    total = market_cap + net_debt
    if total <= 0:
        raise PolicyModelError("权益市值与净有息负债合计非正，无法计算资本权重")
    equity_weight = market_cap / total
    debt_weight = net_debt / total
    wacc = equity_weight * ke + debt_weight * kd * (1.0 - inputs.tax_rate)
    # R14：债务权重 < 1% 时只改显示，不改计算。
    display_node = policy.node("discount_rate.cost_of_debt.display")
    threshold = float(display_node["weight_threshold"])
    cost_of_debt_display = str(display_node["text_below_threshold"]) if debt_weight < threshold else f"{kd:.2%}"
    if net_debt == 0:
        notes.append("净现金公司：债务权重为 0，WACC = 股权成本（R9）")
    return DiscountBuild(
        risk_free=risk_free, equity_risk_premium=erp, company_premium=company,
        cost_of_equity=ke, cost_of_debt=kd, cost_of_debt_display=cost_of_debt_display,
        tax_rate=inputs.tax_rate, debt=inputs.debt, net_debt=net_debt, market_cap=market_cap,
        equity_weight=equity_weight, debt_weight=debt_weight, wacc=wacc,
        interest_expense=inputs.interest_expense, net_cash=net_debt == 0, notes=tuple(notes),
    )


def leverage_ratio(net_debt: float, market_cap: float) -> float:
    """净有息负债占（净有息负债 + 权益市值）的比例；合计非正时返回 0。"""
    total = float(net_debt) + float(market_cap)
    if total <= 0:
        return 0.0
    return float(net_debt) / total


def leverage_guardrail(policy: EquityPolicy, ratio: float) -> dict[str, Any]:
    """政策护栏：超过比例上限时不给正式结论（只做研究参考）。"""
    node = policy.node("quality.leverage_guardrail")
    limit = policy.value("quality.leverage_guardrail")
    return {
        "rule": node["rule"], "ratio": ratio, "limit": limit, "exceeded": ratio > limit,
        "note": "研究价值仅供研究参考，不用于结论" if ratio > limit else "未超过杠杆护栏",
    }


__all__ = [
    "DiscountBuild", "build_discount", "leverage_guardrail", "leverage_ratio",
    "net_interest_bearing_debt",
]

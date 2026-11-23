"""预测期增速、稳态增速与终值口径（R1、R7）：只按政策参数做封顶与线性过渡。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from engine.valuation.company import CompanyInputs
from engine.valuation.errors import PolicyModelError
from engine.valuation.policy import EquityPolicy

SCENARIO_NAMES = ("pessimistic", "base", "optimistic")


@dataclass(frozen=True)
class TerminalSpec:
    growth: float; new_investment_return: float; reinvestment_rate: float; payout_rate: float
    requested_growth: float; capped_by: tuple[str, ...]; consistency_cap: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "growth": self.growth, "new_investment_return": self.new_investment_return,
            "reinvestment_rate": self.reinvestment_rate, "terminal_payout_rate": self.payout_rate,
            "requested_growth": self.requested_growth, "capped_by": list(self.capped_by),
            "consistency_cap": self.consistency_cap,
        }


def growth_paths(policy: EquityPolicy, inputs: CompanyInputs) -> dict[str, list[float]]:
    """R7：第 1 年封顶；稳态 = min(10%, 5 年 CAGR, 3 年 CAGR)；第 2–5 年线性过渡。"""
    horizon = int(policy.value("forecast.horizon_years"))
    if horizon < 2:
        raise PolicyModelError("预测期少于 2 年，无法做增速过渡")
    cap = policy.value("forecast.growth_cap")
    if inputs.revenue_cagr5 is None:
        raise PolicyModelError("缺 5 年复合增速，无法按政策约束预测期增长")
    bounds = [inputs.revenue_cagr5, cap]
    if inputs.revenue_cagr3 is not None:
        bounds.append(inputs.revenue_cagr3)
    steady = min(bounds)
    year1 = min(inputs.year1_growth, cap)
    base_path = [year1 + (steady - year1) * index / (horizon - 1) for index in range(horizon)]
    adjustments = {name: float(policy.node(f"scenarios.{name}")["growth_adjustment"]) for name in SCENARIO_NAMES}
    return {name: [rate + adjustments[name] for rate in base_path] for name in SCENARIO_NAMES}


def steady_growth(policy: EquityPolicy, inputs: CompanyInputs) -> float:
    cap = policy.value("forecast.growth_cap")
    bounds = [inputs.revenue_cagr5, cap]
    if inputs.revenue_cagr3 is not None:
        bounds.append(inputs.revenue_cagr3)
    if inputs.revenue_cagr5 is None:
        raise PolicyModelError("缺 5 年复合增速，无法计算稳态增速")
    return min(bounds)


def terminal_spec(
    policy: EquityPolicy, inputs: CompanyInputs, *, scenario: str, risk_free: float,
    cost_of_equity: float, discount_rate: float | None = None,
    model_id: str = "equity_dcf_fcff", growth_override: float | None = None,
) -> TerminalSpec:
    node = policy.node(f"scenarios.{scenario}")
    requested = float(node["terminal_growth"])
    if growth_override is not None:
        requested = growth_override
    cap = policy.value("terminal.growth_cap")
    caps: list[str] = []
    growth = requested
    upper = min(cap, risk_free)
    if growth > upper:
        growth = upper
        caps.append("growth_cap")
    retention = 1.0 - inputs.payout
    consistency = inputs.roe_latest * retention if inputs.roe_latest is not None else None
    if consistency is not None and growth > consistency:
        growth = consistency
        caps.append("roe_retention")
    if growth < 0:
        growth = 0.0
        caps.append("non_negative")
    # R1：FCFF 路线基准/悲观的新投资回报率取 WACC（与折现率同口径）；股息路线取股权成本；乐观情景取近 5 年平均 ROE。
    route = "fcff" if model_id == "equity_dcf_fcff" else "dividend"
    mapping = policy.node("terminal.reinvestment")["new_investment_return"][route]
    roi_name = node.get("new_investment_return")
    if roi_name in (None, "same_as_base"):
        roi_name = mapping[scenario]
    if roi_name == "5y_average_roe":
        roi = inputs.roe_5y if inputs.roe_5y is not None else cost_of_equity
        if inputs.roe_5y is None:
            caps.append("roe_5y_missing_use_cost_of_equity")
    elif roi_name == "wacc":
        roi = discount_rate if discount_rate is not None else cost_of_equity
    else:
        roi = cost_of_equity
    if roi <= 0:
        raise PolicyModelError(f"{scenario} 情景的新投资回报率非正（{roi}）")
    if roi <= growth:
        # 新投资回报率不高于终值增长时再投资率会超过 100%，退回基准折现率并记录该退化。
        roi = discount_rate if discount_rate is not None else cost_of_equity
        caps.append("roi_not_above_growth_use_discount_rate")
    reinvestment = growth / roi
    return TerminalSpec(
        growth=growth, new_investment_return=roi, reinvestment_rate=reinvestment,
        payout_rate=1.0 - reinvestment, requested_growth=requested,
        capped_by=tuple(caps), consistency_cap=consistency,
    )


__all__ = [
    "SCENARIO_NAMES", "TerminalSpec", "growth_paths", "steady_growth", "terminal_spec",
]

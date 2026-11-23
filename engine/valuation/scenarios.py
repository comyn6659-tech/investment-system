"""按政策计算单情景与三档每股价值：FCFF 与股息两条路线共用同一份输入。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from engine.valuation.company import CompanyInputs
from engine.valuation.discount import DiscountBuild
from engine.valuation.errors import PolicyModelError
from engine.valuation.forecast import SCENARIO_NAMES, TerminalSpec, growth_paths, terminal_spec
from engine.valuation.model import (
    DividendDrivers, EquityBridge, FcffDrivers, TerminalValue,
    discount_stream, project_dividends, project_fcff, value_fcff,
)
from engine.valuation.policy import EquityPolicy


@dataclass(frozen=True)
class ScenarioValue:
    scenario: str; model: str; value_per_share: float; terminal_share: float | None
    discount_rate: float; terminal: TerminalSpec; detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario, "model": self.model, "value_per_share": self.value_per_share,
            "terminal_share_of_value": self.terminal_share, "discount_rate": self.discount_rate,
            "terminal": self.terminal.to_dict(), "detail": self.detail,
        }


def _scenario_rate(model_id: str, discount: DiscountBuild, override: float | None) -> float:
    """FCFF 路线用 WACC；股息路线用股权成本；政策试运行只支持这三种模型。"""
    if model_id == "equity_dcf_fcff":
        return discount.wacc if override is None else override
    if model_id in ("equity_dividend_discount", "bank_dividend_discount"):
        return discount.cost_of_equity if override is None else override
    raise PolicyModelError(f"政策试运行不支持的模型 {model_id!r}")


def _fcff_drivers(inputs: CompanyInputs, growth: list[float], *, ebit_margin: float | None = None) -> FcffDrivers:
    horizon = len(growth)
    margin = inputs.ebit_margin if ebit_margin is None else ebit_margin
    return FcffDrivers(
        base_year=inputs.base_year, base_revenue=inputs.revenue, revenue_growth=tuple(growth),
        ebit_margin=tuple([margin] * horizon), tax_rate=tuple([inputs.tax_rate] * horizon),
        da_pct_revenue=tuple([inputs.da_pct] * horizon), capex_pct_revenue=tuple([inputs.capex_pct] * horizon),
        nwc_pct_incremental_revenue=inputs.nwc_intensity,
    )


def _fcff_scenario(
    inputs: CompanyInputs, *, scenario: str, model_id: str, growth: list[float],
    rate: float, terminal: TerminalSpec,
) -> ScenarioValue:
    """FCFF 路线：显式期自由现金流 + 再投资一致性终值 + 股权桥。"""
    # R8：悲观情景的 EBIT 利润率取近 5 个财年最低值。
    margin = inputs.ebit_margin
    margin_basis = "3y_average"
    if scenario == "pessimistic" and inputs.ebit_margin_min_5y is not None:
        margin = inputs.ebit_margin_min_5y
        margin_basis = "min_last_5_fy"
    drivers = _fcff_drivers(inputs, growth, ebit_margin=margin)
    years = project_fcff(drivers)
    nopat_last = years[-1].nopat
    terminal_cash = nopat_last * (1.0 + terminal.growth) * (1.0 - terminal.reinvestment_rate)
    if terminal_cash <= 0:
        raise PolicyModelError(f"末期 NOPAT={nopat_last:,.0f}，按再投资一致性计算的终值现金流非正，不能永续化")
    tv = TerminalValue(
        method="zero_growth_perpetuity" if terminal.growth == 0 else "growing_perpetuity",
        growth=terminal.growth, next_period_cash_flow=terminal_cash,
        basis=(
            "终值现金流 = 末期 NOPAT × (1+g) × (1 − g/新投资回报率)；"
            f"新投资回报率 {terminal.new_investment_return:.2%}"
        ),
        terminal_year=years[-1].year,
    )
    bridge = EquityBridge(
        debt=inputs.debt, cash=inputs.available_cash, non_operating_assets=0.0,
        minority_interest=max(0.0, inputs.minority_equity), preferred_equity=0.0, shares=inputs.shares,
    )
    valuation = value_fcff(years, discount_rate=rate, terminal=tv, bridge=bridge)
    detail = {
        "model": "equity_dcf_fcff",
        "drivers": {
            "revenue_growth": growth, "ebit_margin": margin, "ebit_margin_basis": margin_basis,
            "tax_rate": inputs.tax_rate, "da_pct_revenue": inputs.da_pct,
            "capex_pct_revenue": inputs.capex_pct, "nwc_pct_incremental_revenue": inputs.nwc_intensity,
        },
        "years": [y.to_dict() for y in years],
        "enterprise_value": valuation.enterprise_value,
        "equity_value": valuation.equity_value,
        "bridge": {
            "debt": inputs.debt, "cash": inputs.available_cash,
            "minority_interest": max(0.0, inputs.minority_equity),
            "minority_reported": inputs.minority_equity, "shares": inputs.shares,
        },
        "terminal_cash_flow": terminal_cash,
        "explicit_fcff_sum": sum(y.fcff for y in years),
        "explicit_fcff_negative_years": sum(1 for y in years if y.fcff <= 0),
        "discounting": valuation.stream.to_dict(),
    }
    return ScenarioValue(
        scenario=scenario, model=model_id, value_per_share=valuation.value_per_share,
        terminal_share=valuation.stream.to_dict()["terminal_share_of_total"],
        discount_rate=rate, terminal=terminal, detail=detail,
    )


def _dividend_scenario(
    inputs: CompanyInputs, *, scenario: str, model_id: str, growth: list[float],
    rate: float, terminal: TerminalSpec,
) -> ScenarioValue:
    """股息路线：显式期每股分配 + 再投资一致性终值。"""
    if inputs.net_profit_parent is None or inputs.net_profit_parent <= 0:
        raise PolicyModelError("基期归母净利润非正，股息路线不适用")
    base_eps = inputs.net_profit_parent / inputs.shares
    eps_margin_ratio = 1.0
    eps_margin_basis = "base"
    if (
        scenario == "pessimistic"
        and inputs.net_margin_min_5y is not None
        and inputs.net_margin_base is not None
        and inputs.net_margin_base > 0
    ):
        eps_margin_ratio = min(1.0, inputs.net_margin_min_5y / inputs.net_margin_base)
        eps_margin_basis = "min_last_5_fy"
        base_eps = base_eps * eps_margin_ratio
    horizon = len(growth)
    drivers = DividendDrivers(
        base_year=inputs.base_year, base_eps=base_eps, eps_growth=tuple(growth),
        payout=tuple([inputs.payout] * horizon), cost_of_equity=rate,
        terminal_growth=terminal.growth, roe=inputs.roe_latest,
    )
    years = project_dividends(drivers)
    eps_last = years[-1].eps
    terminal_dps = eps_last * (1.0 + terminal.growth) * (1.0 - terminal.reinvestment_rate)
    if terminal_dps <= 0:
        raise PolicyModelError("按再投资一致性计算的终值每股分配非正，不能永续化")
    tv = TerminalValue(
        method="zero_growth_perpetuity" if terminal.growth == 0 else "growing_perpetuity",
        growth=terminal.growth, next_period_cash_flow=terminal_dps,
        basis=(
            "终值每股分配 = 末期 EPS × (1+g) × (1 − g/新投资回报率)；"
            f"新投资回报率 {terminal.new_investment_return:.2%}"
        ),
        terminal_year=years[-1].year,
    )
    stream = discount_stream([y.dps for y in years], rate, terminal=tv, last_period_year=years[-1].year)
    detail = {
        "model": model_id,
        "drivers": {
            "eps_growth": growth, "payout": inputs.payout, "base_eps": base_eps,
            "eps_margin_ratio": eps_margin_ratio, "eps_margin_basis": eps_margin_basis, "roe": inputs.roe_latest,
        },
        "years": [y.to_dict() for y in years],
        "terminal_dps": terminal_dps,
        "discounting": stream.to_dict(),
    }
    return ScenarioValue(
        scenario=scenario, model=model_id, value_per_share=stream.total_present_value,
        terminal_share=stream.to_dict()["terminal_share_of_total"],
        discount_rate=rate, terminal=terminal, detail=detail,
    )


def value_scenario(
    policy: EquityPolicy, *, model_id: str, inputs: CompanyInputs, discount: DiscountBuild,
    scenario: str, growth: list[float], risk_free: float,
    discount_rate_override: float | None = None,
    terminal_growth_override: float | None = None,
) -> ScenarioValue:
    """按政策计算一个情景的每股价值（FCFF 或股息路线）。"""
    rate = _scenario_rate(model_id, discount, discount_rate_override)
    terminal = terminal_spec(
        policy, inputs, scenario=scenario, risk_free=risk_free, cost_of_equity=discount.cost_of_equity,
        discount_rate=rate, model_id=model_id, growth_override=terminal_growth_override,
    )
    if rate <= terminal.growth:
        raise PolicyModelError(f"折现率 {rate:.4%} 不大于终值增长 {terminal.growth:.4%}，终值口径不成立")
    if model_id == "equity_dcf_fcff":
        return _fcff_scenario(inputs, scenario=scenario, model_id=model_id, growth=growth, rate=rate, terminal=terminal)
    return _dividend_scenario(inputs, scenario=scenario, model_id=model_id, growth=growth, rate=rate, terminal=terminal)


def value_all_scenarios(
    policy: EquityPolicy, *, model_id: str, inputs: CompanyInputs,
    discount: DiscountBuild, risk_free: float,
) -> dict[str, ScenarioValue]:
    paths = growth_paths(policy, inputs)
    return {
        name: value_scenario(
            policy, model_id=model_id, inputs=inputs, discount=discount,
            scenario=name, growth=paths[name], risk_free=risk_free,
        )
        for name in SCENARIO_NAMES
    }


__all__ = ["ScenarioValue", "value_all_scenarios", "value_scenario"]

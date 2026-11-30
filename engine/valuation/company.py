"""单家公司的估值输入比率集合：政策模型只读这些字段，不再回读报表。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CompanyInputs:
    instrument_id: str; base_year: int; shares: float; price: float
    revenue_fy: float; revenue_ttm: float | None; ytd_revenue_yoy: float | None
    ebit_fy: float; ebit_ttm: float | None
    tax_rate: float; tax_rate_years: tuple[str, ...]
    roe_5y: float | None; roe_ttm: float | None; revenue_cagr5: float | None
    debt: float; debt_components: dict[str, float]; missing_debt_components: tuple[str, ...]; average_debt: float
    interest_expense: float | None
    available_cash: float; minority_equity: float
    net_profit: float | None; net_profit_parent: float | None; minority_profit: float | None
    ocf_5y: float; profit_5y: float; loss_years: int; available_years: int; ebitda: float | None
    notes: tuple[str, ...] = field(default_factory=tuple)
    loss_years_7: int = 0
    loss_missing_10: tuple[int, ...] = (); loss_missing_7: tuple[int, ...] = (); ocf_missing_years: tuple[int, ...] = ()
    dividend_3y_total: float | None = None; ocf_capex_3y_total: float | None = None
    dividend_missing_years: tuple[int, ...] = ()
    interest_missing: bool = False
    cash_equivalents: float | None = None
    cash_operating_share: float = 0.02
    interim_period: str | None = None
    ytd_ebit_yoy: float | None = None
    interim_prior_missing: bool = False
    operating_occupation: float = 0.0
    operating_occupation_items: dict[str, float] = field(default_factory=dict)


__all__ = ["CompanyInputs"]

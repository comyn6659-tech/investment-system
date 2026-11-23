"""单家公司的估值输入比率集合：政策模型只读这些字段，不再回读报表。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CompanyInputs:
    instrument_id: str; base_year: int; shares: float; price: float; revenue: float
    ebit_margin: float; ebit_margin_years: tuple[str, ...]; tax_rate: float; tax_rate_years: tuple[str, ...]
    da_pct: float; capex_pct: float; nwc_intensity: float; payout: float; payout_years: tuple[int, ...]
    roe_latest: float | None; roe_5y: float | None; revenue_cagr5: float | None
    year1_growth: float; year1_basis: str
    debt: float; debt_components: dict[str, float]; missing_debt_components: tuple[str, ...]; average_debt: float
    interest_expense: float | None; monetary_funds: float | None; cash_equivalents_end: float | None
    cash_equivalents_basis: str | None; non_cash_equivalents: float | None
    operating_cash_need: float; available_cash: float; minority_equity: float
    net_profit: float | None; net_profit_parent: float | None; minority_profit: float | None
    loan_advance: float | None; accept_deposit_interbank: float | None; total_assets: float | None
    ocf_5y: float; profit_5y: float; loss_years: int; available_years: int; ebitda: float | None
    notes: tuple[str, ...] = field(default_factory=tuple)
    loss_years_7: int = 0; revenue_cagr3: float | None = None; ebit_margin_min_5y: float | None = None
    net_margin_base: float | None = None; net_margin_min_5y: float | None = None
    cash_equivalents_component: float | None = None
    loss_missing_10: tuple[int, ...] = (); loss_missing_7: tuple[int, ...] = (); ocf_missing_years: tuple[int, ...] = ()
    dividend_3y_total: float | None = None; ocf_capex_3y_total: float | None = None
    dividend_missing_years: tuple[int, ...] = (); payout_missing_years: tuple[int, ...] = ()
    nwc_missing: bool = False; interest_missing: bool = False


__all__ = ["CompanyInputs"]

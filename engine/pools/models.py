"""三池共用的数据模型：公司、财年、治理记录、条件结果与整次运行结果。

所有字段都来自固定快照；本模块不做政策判断，也不补默认值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

# 公司层状态
STATUS_IN_POOL = "in_pool"
STATUS_NOT_IN_POOL = "not_in_pool"
STATUS_PENDING = "pending"
STATUS_OUT_OF_SCOPE = "out_of_scope"

# 条件层状态
CONDITION_PASS = "pass"
CONDITION_FAIL = "fail"
CONDITION_PENDING = "pending"
CONDITION_UNTESTED = "untested"

OUT_OF_SCOPE_ST = "ST"
OUT_OF_SCOPE_FINANCIAL = "FINANCIAL_INDUSTRY"
OUT_OF_SCOPE_SHORT_HISTORY = "SHORT_HISTORY"
OUT_OF_SCOPE_MARKET = "OUT_OF_SCOPE_MARKET"
OUT_OF_SCOPE_NON_BANK = "NON_BANK"


@dataclass(frozen=True)
class FinancialYear:
    fiscal_year: int
    parent_netprofit: float | None = None
    revenue: float | None = None
    parent_equity: float | None = None
    operating_cashflow: float | None = None
    capex: float | None = None
    total_profit: float | None = None
    interest_expense: float | None = None
    depreciation: float | None = None
    amortization: float | None = None
    interest_debt: float | None = None
    monetary_funds: float | None = None

    @property
    def ebitda(self) -> float | None:
        if self.total_profit is None or self.interest_expense is None:
            return None
        return (
            self.total_profit
            + self.interest_expense
            + (self.depreciation or 0.0)
            + (self.amortization or 0.0)
        )

    @property
    def net_debt(self) -> float | None:
        if self.interest_debt is None or self.monetary_funds is None:
            return None
        return self.interest_debt - self.monetary_funds


@dataclass(frozen=True)
class GovernancePenalty:
    date: str
    event_type: str
    title: str
    reason: str | None = None
    doc_no: str | None = None
    url: str | None = None
    info_disclosure: bool = False
    counted: bool = False
    subject: str | None = None
    subject_role: str | None = None
    subject_basis: str | None = None

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "GovernancePenalty":
        return cls(
            date=str(payload.get("date") or payload.get("event_date") or ""),
            event_type=str(payload.get("event_type") or ""),
            title=str(payload.get("title") or ""),
            reason=payload.get("reason"),
            doc_no=payload.get("doc_no"),
            url=payload.get("url"),
            info_disclosure=str(payload.get("info_disclosure")).lower() in ("true", "1", "yes"),
            counted=str(payload.get("counted")).lower() in ("true", "1", "yes"),
            subject=payload.get("subject"),
            subject_role=payload.get("subject_role"),
            subject_basis=payload.get("subject_basis"),
        )


@dataclass(frozen=True)
class Company:
    code: str
    name: str
    exchange: str
    board: str
    industry: str | None
    listing_date: str | None
    is_st: bool
    financial_excluded: bool
    financial_exclusion_reason: str | None
    expected_years: tuple[int, ...]
    years: Mapping[int, FinancialYear]
    dividends: Mapping[int, float | None]
    pledge_company_ratio: float | None = None
    audit_opinions: Mapping[int, str] = field(default_factory=dict)
    audit_available: bool = False
    penalties: tuple[GovernancePenalty, ...] = ()
    penalty_available: bool = False
    controlling_shareholder: str | None = None
    controlling_pledge_ratio: float | None = None
    pledge_report_date: str | None = None
    pledge_available: bool = False
    pledge_note: str | None = None
    pledge_subject_role: str | None = None
    pledge_detail: str | None = None
    pledge_source_url: str | None = None
    penalty_subject_unknown: bool = False
    governance_in_scope: bool = False
    dividend_available_years: tuple[int, ...] = ()
    ownership: str | None = None
    ownership_holder: str | None = None
    ownership_basis: str | None = None
    ownership_source: str | None = None
    bank_reports: tuple[Mapping[str, Any], ...] = ()

    @property
    def window_years(self) -> tuple[int, ...]:
        return self.expected_years

@dataclass
class MetricValue:
    value: float | int | None
    missing: tuple[str, ...] = ()
    note: str | None = None

    @property
    def available(self) -> bool:
        return self.value is not None


@dataclass
class ConditionResult:
    condition_id: str
    group_id: str
    label: str
    status: str
    value: float | int | None = None
    threshold: float | int | None = None
    distance_abs: float | None = None
    distance_rel: float | None = None
    reason: str | None = None
    missing: tuple[str, ...] = ()
    unit: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "condition_id": self.condition_id,
            "group_id": self.group_id,
            "label": self.label,
            "status": self.status,
            "value": self.value,
            "threshold": self.threshold,
            "distance_abs": self.distance_abs,
            "distance_rel": self.distance_rel,
            "reason": self.reason,
            "missing": list(self.missing),
            "unit": self.unit,
        }


@dataclass
class CompanyResult:
    code: str
    name: str
    exchange: str
    board: str
    industry: str | None
    listing_date: str | None
    status: str
    reason: str | None
    window_years: tuple[int, ...]
    available_years: tuple[int, ...]
    missing_years: tuple[int, ...]
    conditions: list[ConditionResult] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    financial_excluded: bool = False

    @property
    def failing(self) -> list[ConditionResult]:
        return [item for item in self.conditions if item.status == CONDITION_FAIL]

    @property
    def pending(self) -> list[ConditionResult]:
        return [item for item in self.conditions if item.status == CONDITION_PENDING]

    @property
    def untested(self) -> list[ConditionResult]:
        return [item for item in self.conditions if item.status == CONDITION_UNTESTED]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "exchange": self.exchange,
            "board": self.board,
            "industry": self.industry,
            "listing_date": self.listing_date,
            "status": self.status,
            "reason": self.reason,
            "financial_excluded": self.financial_excluded,
            "window_years": list(self.window_years),
            "available_years": list(self.available_years),
            "missing_years": list(self.missing_years),
            "metrics": self.metrics,
            "conditions": [item.to_dict() for item in self.conditions],
        }


@dataclass
class PoolRun:
    as_of: str
    policy_id: str
    policy_digest: str
    snapshot_id: str
    generated_at: str
    counts: dict[str, int]
    results: list[CompanyResult]
    untested_conditions: list[dict[str, Any]]
    funnel: list[dict[str, Any]]
    near_misses: list[dict[str, Any]]
    sensitivity: dict[str, Any]
    industry_distribution: list[dict[str, Any]]
    test_set: list[dict[str, Any]]

    @property
    def in_pool(self) -> list[CompanyResult]:
        return [item for item in self.results if item.status == STATUS_IN_POOL]

    @property
    def pending(self) -> list[CompanyResult]:
        return [item for item in self.results if item.status == STATUS_PENDING]

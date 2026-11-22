"""估值模型内核：折现、FCFF 与股息折现的纯数学实现。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

from engine.valuation import errors as e
from engine.valuation.errors import ValuationError

def _require_finite(value: float, *, code: str, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValuationError(code, f"{field} 必须是数值，实际 {value!r}")
    out = float(value)
    if out != out or out in (float("inf"), float("-inf")):
        raise ValuationError(code, f"{field} 必须有限，实际 {value!r}")
    return out

def check_rate(rate: float, *, field: str = "rate") -> float:
    """校验折现率：有限且大于 -100%。"""
    value = _require_finite(rate, code=e.RATE_NOT_FINITE, field=field)
    if value <= -1.0:
        raise ValuationError(e.RATE_OUT_OF_RANGE, f"{field} 必须大于 -100%，实际 {value!r}")
    return value

def check_series(cash_flows: Sequence[float], *, field: str = "cash_flow") -> list[float]:
    """校验现金流序列非空且元素有限。"""
    if not cash_flows:
        raise ValuationError(e.EMPTY_CASH_FLOW_SERIES, f"{field} 序列为空")
    return [_require_finite(cf, code=e.CASH_FLOW_NOT_FINITE, field=f"{field}[{i}]") for i, cf in enumerate(cash_flows)]

def discount_factor(rate: float, period: int) -> float:
    """第 period 期折现因子 1/(1+r)^period。"""
    rate = check_rate(rate)
    if not isinstance(period, int) or period < 0:
        raise ValuationError(e.HORIZON_INVALID, f"period 必须是非负整数，实际 {period!r}")
    return 1.0 / (1.0 + rate) ** period

def present_value(cash_flows: Sequence[float], rate: float) -> float:
    """有限期现金流现值，首期 t=1。"""
    rate = check_rate(rate)
    flows = check_series(cash_flows)
    total = 0.0
    for index, flow in enumerate(flows, start=1):
        total += flow / (1.0 + rate) ** index
    return total

@dataclass(frozen=True)
class PeriodValue:
    """带期号的分期现值明细。"""
    period: int
    cash_flow: float
    discount_factor: float
    present_value: float
    def to_dict(self) -> dict[str, float | int]:
        return {"period": self.period, "cash_flow": self.cash_flow, "discount_factor": self.discount_factor, "present_value": self.present_value,}

def present_value_schedule(cash_flows: Sequence[float], rate: float) -> list[PeriodValue]:
    rate = check_rate(rate)
    flows = check_series(cash_flows)
    schedule: list[PeriodValue] = []
    for index, flow in enumerate(flows, start=1):
        factor = 1.0 / (1.0 + rate) ** index
        schedule.append(PeriodValue(period=index, cash_flow=flow, discount_factor=factor, present_value=flow * factor))
    return schedule

def annuity_present_value(payment: float, rate: float, periods: int) -> float:
    """等额年金现值。"""
    payment = _require_finite(payment, code=e.CASH_FLOW_NOT_FINITE, field="payment")
    rate = check_rate(rate)
    if not isinstance(periods, int) or periods <= 0:
        raise ValuationError(e.HORIZON_INVALID, f"periods 必须是正整数，实际 {periods!r}")
    if rate == 0.0:
        return payment * periods
    return payment * (1.0 - (1.0 + rate) ** -periods) / rate

def perpetuity_present_value(payment: float, rate: float) -> float:
    """零增长永续年金现值 payment/r。"""
    payment = _require_finite(payment, code=e.CASH_FLOW_NOT_FINITE, field="payment")
    rate = check_rate(rate)
    if rate <= 0.0:
        raise ValuationError(e.RATE_OUT_OF_RANGE, f"零增长永续要求折现率大于 0，实际 {rate!r}")
    return payment / rate

def growing_perpetuity_present_value(next_period_cash_flow: float, rate: float, growth: float) -> float:
    """增长型永续现值 CF_(N+1)/(r-g)，要求 r > g。"""
    flow = _require_finite(next_period_cash_flow, code=e.CASH_FLOW_NOT_FINITE, field="next_period_cash_flow")
    rate = check_rate(rate)
    growth_value = _require_finite(growth, code=e.GROWTH_NOT_FINITE, field="growth")
    if rate <= growth_value:
        raise ValuationError(e.RATE_NOT_GREATER_THAN_GROWTH, f"增长型永续要求 r > g，实际 r={rate!r}，g={growth_value!r}",)
    return flow / (rate - growth_value)

@dataclass(frozen=True)
class TerminalValue:
    """显式终值口径：CF_(N+1)、增长率与方法。"""
    method: str
    growth: float
    next_period_cash_flow: float
    basis: str
    terminal_year: int
    def value(self, rate: float) -> float:
        if self.method == "growing_perpetuity":
            return growing_perpetuity_present_value(self.next_period_cash_flow, rate, self.growth)
        if self.method == "zero_growth_perpetuity":
            if self.growth != 0.0:
                raise ValuationError(e.TERMINAL_BASIS_MISSING, "zero_growth_perpetuity 的 growth 必须为 0",)
            return perpetuity_present_value(self.next_period_cash_flow, rate)
        raise ValuationError(e.TERMINAL_BASIS_MISSING, f"未知的终值方法 {self.method!r}")
    def to_dict(self, rate: float) -> dict[str, object]:
        return {
            "method": self.method,
            "growth": self.growth,
            "next_period_cash_flow": self.next_period_cash_flow,
            "terminal_year": self.terminal_year,
            "basis": self.basis,
            "terminal_value": self.value(rate),
        }

@dataclass(frozen=True)
class DiscountedStream:
    """折现结果：分期明细、有限期现值、终值现值与合计。"""
    rate: float
    schedule: tuple[PeriodValue, ...]
    explicit_present_value: float
    terminal: TerminalValue | None
    terminal_present_value: float
    total_present_value: float
    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "rate": self.rate,
            "explicit_present_value": self.explicit_present_value,
            "terminal_present_value": self.terminal_present_value,
            "terminal_share_of_total": (
                self.terminal_present_value / self.total_present_value
                if self.total_present_value
                else None
            ),
            "total_present_value": self.total_present_value,
            "schedule": [p.to_dict() for p in self.schedule],
        }
        if self.terminal is not None:
            payload["terminal"] = self.terminal.to_dict(self.rate)
        else:
            payload["terminal"] = None
        return payload

def discount_stream(
    cash_flows: Iterable[float],
    rate: float,
    *,
    terminal: TerminalValue | None = None,
    last_period_year: int | None = None,
) -> DiscountedStream:
    """折现整条现金流序列，可选附加显式终值。"""
    rate = check_rate(rate)
    flows = check_series(list(cash_flows))
    schedule = tuple(present_value_schedule(flows, rate))
    explicit = sum(item.present_value for item in schedule)
    terminal_pv = 0.0
    if terminal is not None:
        if last_period_year is not None and terminal.terminal_year != last_period_year:
            raise ValuationError(e.TERMINAL_BASIS_MISSING, f"终值年份 {terminal.terminal_year} 与现金流末期 {last_period_year} 不一致",)
        terminal_pv = terminal.value(rate) / (1.0 + rate) ** len(flows)
    return DiscountedStream(
        rate=rate,
        schedule=schedule,
        explicit_present_value=explicit,
        terminal=terminal,
        terminal_present_value=terminal_pv,
        total_present_value=explicit + terminal_pv,
    )

@dataclass(frozen=True)
class FcffDrivers:
    """FCFF 的显式研究假设，长度必须等于预测期年数。"""
    base_year: int
    base_revenue: float
    revenue_growth: tuple[float, ...]
    ebit_margin: tuple[float, ...]
    tax_rate: tuple[float, ...]
    da_pct_revenue: tuple[float, ...]
    capex_pct_revenue: tuple[float, ...]
    nwc_pct_incremental_revenue: float
    def __post_init__(self) -> None:
        horizon = len(self.revenue_growth)
        if horizon <= 0:
            raise ValuationError(e.HORIZON_INVALID, "预测期必须至少 1 年")
        for name in ("ebit_margin", "tax_rate", "da_pct_revenue", "capex_pct_revenue"):
            if len(getattr(self, name)) != horizon:
                raise ValuationError(e.HORIZON_INVALID, f"{name} 长度 {len(getattr(self, name))} 与预测期 {horizon} 不一致",)
        if self.base_revenue <= 0:
            raise ValuationError(e.MODEL_INPUT_MISSING, f"基期营业收入必须为正，实际 {self.base_revenue!r}")
        for name in ("nwc_pct_incremental_revenue",):
            value = getattr(self, name)
            if value != value or value in (float("inf"), float("-inf")):
                raise ValuationError(e.CASH_FLOW_NOT_FINITE, f"{name} 必须有限")

@dataclass(frozen=True)
class FcffYear:
    """一年的 FCFF 构成。"""
    year: int
    revenue: float
    ebit: float
    tax_rate: float
    nopat: float
    depreciation_amortization: float
    capex: float
    change_in_nwc: float
    fcff: float
    def to_dict(self) -> dict[str, float | int]:
        return {
            "year": self.year,
            "revenue": self.revenue,
            "ebit": self.ebit,
            "tax_rate": self.tax_rate,
            "nopat": self.nopat,
            "depreciation_amortization": self.depreciation_amortization,
            "capex": self.capex,
            "change_in_nwc": self.change_in_nwc,
            "fcff": self.fcff,
        }

def project_fcff(drivers: FcffDrivers) -> tuple[FcffYear, ...]:
    """按显式驱动项生成年度 FCFF 序列。"""
    years: list[FcffYear] = []
    revenue = float(drivers.base_revenue)
    for index, growth in enumerate(drivers.revenue_growth):
        prior_revenue = revenue
        revenue = prior_revenue * (1.0 + growth)
        ebit = revenue * drivers.ebit_margin[index]
        tax = drivers.tax_rate[index]
        nopat = ebit * (1.0 - tax)
        da = revenue * drivers.da_pct_revenue[index]
        capex = revenue * drivers.capex_pct_revenue[index]
        change_nwc = (revenue - prior_revenue) * drivers.nwc_pct_incremental_revenue
        fcff = nopat + da - capex - change_nwc
        years.append(
            FcffYear(
                year=drivers.base_year + 1 + index,
                revenue=revenue,
                ebit=ebit,
                tax_rate=tax,
                nopat=nopat,
                depreciation_amortization=da,
                capex=capex,
                change_in_nwc=change_nwc,
                fcff=fcff,
            )
        )
    return tuple(years)

@dataclass(frozen=True)
class EquityBridge:
    """企业价值 → 归属普通股东价值的桥接项。"""
    debt: float = 0.0
    cash: float = 0.0
    non_operating_assets: float = 0.0
    minority_interest: float = 0.0
    preferred_equity: float = 0.0
    shares: float = 0.0
    def __post_init__(self) -> None:
        for name in ("debt", "cash", "non_operating_assets", "minority_interest", "preferred_equity",):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValuationError(e.BRIDGE_ITEM_INVALID, f"{name} 必须是数值，实际 {value!r}")
            if value != value or value in (float("inf"), float("-inf")):
                raise ValuationError(e.BRIDGE_ITEM_INVALID, f"{name} 必须有限，实际 {value!r}")
            if value < 0:
                raise ValuationError(e.BRIDGE_ITEM_INVALID, f"{name} 不能为负（{value!r}）：符号由桥接公式固定，负值请检查口径",)
        if self.shares is None or self.shares != self.shares:
            raise ValuationError(e.SHARE_COUNT_INVALID, "股数缺失")
        if not isinstance(self.shares, (int, float)) or self.shares <= 0:
            raise ValuationError(e.SHARE_COUNT_INVALID, f"股数必须为正，实际 {self.shares!r}")
    @property
    def net_debt(self) -> float:
        return self.debt - self.cash
    def equity_value(self, enterprise_value: float) -> float:
        return (enterprise_value - self.debt + self.cash + self.non_operating_assets - self.minority_interest - self.preferred_equity)
    def value_per_share(self, enterprise_value: float) -> float:
        return self.equity_value(enterprise_value) / self.shares
    def to_rows(self, enterprise_value: float) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = [
            {
                "item": "enterprise_value",
                "label": "企业价值（EV，折现结果）",
                "sign": 1,
                "amount": enterprise_value,
                "note": "有限期现值 + 终值现值",
            },
            {
                "item": "debt",
                "label": "减：有息负债",
                "sign": -1,
                "amount": self.debt,
                "note": "短期借款 + 长期借款 + 应付债券 + 一年内到期非流动负债（含租赁负债时另行说明）",
            },
            {
                "item": "cash",
                "label": "加：货币资金",
                "sign": 1,
                "amount": self.cash,
                "note": "非经营性现金；若含受限资金需另行扣除",
            },
            {
                "item": "non_operating_assets",
                "label": "加：非经营性资产",
                "sign": 1,
                "amount": self.non_operating_assets,
                "note": "未纳入 FCFF 预测的长期股权投资等；本轮样本取 0 并说明原因",
            },
            {
                "item": "minority_interest",
                "label": "减：少数股东权益",
                "sign": -1,
                "amount": self.minority_interest,
                "note": "按账面权益扣除，未按公允价值重估",
            },
            {
                "item": "preferred_equity",
                "label": "减：其他权益工具（优先股/永续债）",
                "sign": -1,
                "amount": self.preferred_equity,
                "note": "归属普通股东之前需先扣除",
            },
        ]
        return rows

@dataclass(frozen=True)
class FcffValuation:
    """FCFF 路线估值结果。"""
    years: tuple[FcffYear, ...]
    stream: DiscountedStream
    bridge: EquityBridge
    enterprise_value: float
    equity_value: float
    value_per_share: float
    warnings: tuple[str, ...] = field(default_factory=tuple)
    def to_dict(self) -> dict[str, object]:
        return {
            "model": "fcff",
            "years": [y.to_dict() for y in self.years],
            "discounting": self.stream.to_dict(),
            "enterprise_value": self.enterprise_value,
            "bridge_rows": self.bridge.to_rows(self.enterprise_value),
            "equity_value": self.equity_value,
            "value_per_share": self.value_per_share,
            "shares": self.bridge.shares,
            "net_debt": self.bridge.net_debt,
        }

def terminal_from_last_year(years: Sequence[FcffYear], *, growth: float, basis: str,) -> TerminalValue:
    """以末期 FCFF 构造终值；拒绝永续化非正现金流。"""
    if not years:
        raise ValuationError(e.EMPTY_CASH_FLOW_SERIES, "没有可用于终值的年度现金流")
    last = years[-1]
    if last.fcff <= 0:
        raise ValuationError(e.TERMINAL_BASIS_MISSING, f"末期 FCFF={last.fcff:.4f} 为负或为零，不能直接永续化；" "请改用明确的不启用终值口径，或先修正末期假设",)
    return TerminalValue(
        method="zero_growth_perpetuity" if growth == 0.0 else "growing_perpetuity",
        growth=growth,
        next_period_cash_flow=last.fcff * (1.0 + growth),
        basis=basis,
        terminal_year=last.year,
    )

def value_fcff(years: Sequence[FcffYear], *, discount_rate: float, terminal: TerminalValue | None, bridge: EquityBridge,) -> FcffValuation:
    """折现 FCFF 序列并桥接到每股普通股价值。"""
    schedule = [y.fcff for y in years]
    if not schedule:
        raise ValuationError(e.EMPTY_CASH_FLOW_SERIES, "FCFF 序列为空")
    stream = discount_stream(schedule, discount_rate, terminal=terminal, last_period_year=years[-1].year,)
    enterprise_value = stream.total_present_value
    equity_value = bridge.equity_value(enterprise_value)
    warnings: list[str] = []
    if equity_value <= 0:
        warnings.append("折现得到的股权价值不为正：研究结果不能用于任何价格比较")
    if stream.terminal_present_value < 0:
        raise ValuationError(e.TERMINAL_BASIS_MISSING, "终值现值为负，口径不成立")
    return FcffValuation(
        years=tuple(years),
        stream=stream,
        bridge=bridge,
        enterprise_value=enterprise_value,
        equity_value=equity_value,
        value_per_share=equity_value / bridge.shares,
        warnings=tuple(warnings),
    )
EXCESS_DISTRIBUTION_TERMINAL_SPLIT = "EXCESS_DISTRIBUTION_TERMINAL_SPLIT"

@dataclass(frozen=True)
class DividendDrivers:
    """股息折现的显式研究假设。"""
    base_year: int
    base_eps: float
    eps_growth: tuple[float, ...]
    payout: tuple[float, ...]
    cost_of_equity: float
    terminal_growth: float | None
    roe: float | None = None
    growth_consistency_tolerance: float = 0.0
    eps_is_ordinary: bool = True
    def __post_init__(self) -> None:
        horizon = len(self.eps_growth)
        if horizon <= 0:
            raise ValuationError(e.HORIZON_INVALID, "预测期必须至少 1 年")
        if len(self.payout) != horizon:
            raise ValuationError(e.HORIZON_INVALID, f"payout 长度 {len(self.payout)} 与预测期 {horizon} 不一致",)
        if self.base_eps <= 0:
            raise ValuationError(e.MODEL_INPUT_MISSING, f"基期每股收益必须为正，实际 {self.base_eps!r}；亏损期无法由盈利外推股息",)

@dataclass(frozen=True)
class DividendYear:
    """一年的每股收益、派息率与每股分配。"""
    year: int
    eps: float
    payout: float
    dps: float
    retained_eps: float
    def to_dict(self) -> dict[str, float | int]:
        return {"year": self.year, "eps": self.eps, "payout": self.payout, "dps": self.dps, "retained_eps": self.retained_eps,}

@dataclass(frozen=True)
class DividendIssue:
    """增长/分配一致性问题（可阻断或仅提示）。"""
    code: str
    message: str
    blocking: bool
    def to_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message, "blocking": self.blocking}

def project_dividends(drivers: DividendDrivers) -> tuple[DividendYear, ...]:
    """按 EPS 增长与派息率生成每股分配序列。"""
    out: list[DividendYear] = []
    eps = float(drivers.base_eps)
    for index, growth in enumerate(drivers.eps_growth):
        eps = eps * (1.0 + growth)
        payout = drivers.payout[index]
        if payout < 0:
            raise ValuationError(e.MODEL_INPUT_MISSING, f"{drivers.base_year + 1 + index} 年派息率不能为负")
        dps = eps * payout
        out.append(DividendYear(year=drivers.base_year + 1 + index, eps=eps, payout=payout, dps=dps, retained_eps=eps * (1.0 - payout),))
    return tuple(out)

def check_growth_consistency(
    drivers: DividendDrivers,
    years: tuple[DividendYear, ...],
    *,
    terminal_growth: float | None = None,
    terminal_dps: float | None = None,
    terminal_basis: str | None = None,
) -> list[DividendIssue]:
    """校验留存、超额分配与终值增长是否互相解释。"""
    issues: list[DividendIssue] = []
    last = years[-1]
    growth = terminal_growth if terminal_growth is not None else drivers.terminal_growth
    excess = last.dps > last.eps + 1e-9
    if last.payout > 1.0 + 1e-9:
        issues.append(
            DividendIssue(
                code=e.DISTRIBUTION_NOT_COVERED_BY_EARNINGS,
                message=(
                    f"{last.year} 年派息率 {last.payout:.2%} 超过当年每股收益，"
                    "属于超额分配：需要以存量现金或新增融资支撑"
                ),
                blocking=False,
            )
        )
    if terminal_dps is not None:
        if growth is None:
            raise ValuationError(e.TERMINAL_BASIS_MISSING, "未启用终值却给出了可持续终值分配：两者不能同时成立",)
        if not (terminal_basis or "").strip():
            raise ValuationError(e.TERMINAL_BASIS_MISSING, "显式给出可持续终值分配时必须说明资金来源与口径",)
        if last.eps <= 0:
            raise ValuationError(e.MODEL_INPUT_MISSING, "末期每股收益非正，无法校验可持续终值分配")
        if terminal_dps > last.eps + 1e-9:
            raise ValuationError(e.TERMINAL_DISTRIBUTION_UNFUNDED, f"声明的可持续终值分配 {terminal_dps:.4f} 超过末期每股收益 {last.eps:.4f}：" "超过盈利的分配不能作为永续首期",)
        effective_payout = terminal_dps / last.eps
        if excess:
            issues.append(
                DividendIssue(
                    code=EXCESS_DISTRIBUTION_TERMINAL_SPLIT,
                    message=(
                        f"末期每股分配 {last.dps:.4f} 超过每股收益 {last.eps:.4f}，"
                        f"终值改用显式可持续分配 {terminal_dps:.4f}（依据：{terminal_basis}）；"
                        "超额部分只计入明确预测期，不进入永续项"
                    ),
                    blocking=False,
                )
            )
    else:
        effective_payout = last.payout
    if growth is not None and growth > 0:
        if effective_payout >= 1.0:
            raise ValuationError(e.GROWTH_NOT_FUNDED_BY_RETENTION, f"末期派息率 {effective_payout:.2%} 没有留存收益，却假设终值增长 {growth:.2%}",)
        if drivers.roe is not None:
            sustainable = drivers.roe * (1.0 - effective_payout)
            if growth > sustainable + drivers.growth_consistency_tolerance:
                raise ValuationError(
                    e.GROWTH_NOT_FUNDED_BY_RETENTION,
                    f"终值增长 {growth:.2%} 超过可持续增长 {sustainable:.2%}"
                    f"（ROE {drivers.roe:.2%} × 留存率 {1 - effective_payout:.2%}）",
                )
        elif last.retained_eps <= 0:
            raise ValuationError(e.GROWTH_NOT_FUNDED_BY_RETENTION, "没有留存收益却假设正终值增长")
    if growth is not None and excess and terminal_dps is None:
        raise ValuationError(
            e.TERMINAL_DISTRIBUTION_UNFUNDED,
            (
                f"末期每股分配 {last.dps:.4f} 超过当年每股收益 {last.eps:.4f}，"
                "但本次要求使用永续终值：没有持续资金来源的证据，不能把超额分配无限延续。"
                "若确有资金支持，请显式给出可持续终值分配（sustainable_terminal_dps）及其依据；"
                "否则应改为不启用终值，只计算明确预测期。"
            ),
        )
    return issues

@dataclass(frozen=True)
class DividendValuation:
    """股息折现路线估值结果。"""
    years: tuple[DividendYear, ...]
    stream: object
    value_per_share: float
    issues: tuple[DividendIssue, ...] = field(default_factory=tuple)
    def to_dict(self) -> dict[str, object]:
        return {
            "model": "dividend_discount",
            "years": [y.to_dict() for y in self.years],
            "discounting": self.stream.to_dict(),
            "value_per_share": self.value_per_share,
            "issues": [i.to_dict() for i in self.issues],
        }

def value_dividend(
    drivers: DividendDrivers,
    *,
    terminal_basis: str | None = None,
    terminal_dps: float | None = None,
    issues: list[DividendIssue] | None = None,
) -> DividendValuation:
    """折现每股分配序列并返回股息估值结果。"""
    years = project_dividends(drivers)
    found = list(issues or [])
    found.extend(check_growth_consistency(drivers, years, terminal_growth=drivers.terminal_growth, terminal_dps=terminal_dps, terminal_basis=terminal_basis,))
    terminal: TerminalValue | None = None
    if drivers.terminal_growth is not None:
        growth = drivers.terminal_growth
        next_dps = terminal_dps if terminal_dps is not None else years[-1].dps * (1.0 + growth)
        if next_dps <= 0:
            raise ValuationError(e.TERMINAL_BASIS_MISSING, f"终值期每股分配 {next_dps:.4f} 不为正，不能用永续增长终值",)
        if terminal_dps is not None and not terminal_basis:
            raise ValuationError(e.TERMINAL_BASIS_MISSING, "显式给出终值 DPS 时必须说明其口径来源")
        terminal = TerminalValue(
            method="zero_growth_perpetuity" if growth == 0.0 else "growing_perpetuity",
            growth=growth,
            next_period_cash_flow=next_dps,
            basis=terminal_basis or "末期每股分配按终值增长率外推",
            terminal_year=years[-1].year,
        )
    stream = discount_stream([y.dps for y in years], drivers.cost_of_equity, terminal=terminal, last_period_year=years[-1].year,)
    return DividendValuation(years=years, stream=stream, value_per_share=stream.total_present_value, issues=tuple(found),)

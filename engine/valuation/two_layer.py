"""个股两层价值：盈利能力价值 ＋ 按竞争优势期回落的增长价值，以及三档、买点线与敏感度。

出处：Greenwald《Value Investing》盈利能力价值／增长价值；McKinsey《Valuation》
价值驱动公式（增长只有在新投资回报高于资金成本时才创造价值，高回报随竞争优势期回落到
资金成本）。税率分两段：前 N 年用实际税率，之后用法定税率（Damodaran 的做法，修订 1）。
这里只算数、只报缺了哪项，不排卡片文字，也不改任何结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from engine.valuation.company import CompanyInputs
from engine.valuation.discount import DiscountBuild
from engine.valuation.errors import PolicyModelError
from engine.valuation.model import EquityBridge, present_value
from engine.valuation.policy import EquityPolicy

POOL_QUALITY = "quality"
POOL_INCOME = "income"
TIER_NAMES = ("pessimistic", "base", "optimistic")
FIVE_YEAR_WINDOW = 5
_DECIMAL = 6


@dataclass(frozen=True)
class TaxSchedule:
    """两段税率：前 explicit_years 年用实际税率，之后用法定税率（修订 1）。"""

    effective: float
    statutory: float
    explicit_years: int

    @property
    def uplift_factor(self) -> float:
        """第 t 年现金流要乘的倍数减 1：实际税率与法定税率之差带来的差额。"""
        return (1.0 - self.effective) / (1.0 - self.statutory) - 1.0

    def statutory_nopat(self, nopat_effective: float) -> float:
        """把按实际税率算的 NOPAT₀ 换成按法定税率算的同一个 NOPAT。"""
        return float(nopat_effective) * (1.0 - self.statutory) / (1.0 - self.effective)


def tax_schedule(policy: EquityPolicy, effective_rate: float) -> TaxSchedule:
    """从规则文件读法定税率与显性期年数，配上这家公司的实际税率。"""
    return TaxSchedule(
        effective=float(effective_rate),
        statutory=policy.value("forecast.statutory_tax_rate"),
        explicit_years=int(policy.value("forecast.tax_explicit_years")),
    )


def _tax_uplift(
    nopat_statutory: float, rows: list[dict[str, Any]], wacc: float,
    terminal_growth: float, tax: TaxSchedule,
) -> float:
    """加回前 N 年「实际税率 − 法定税率」的现金流现值（照修订 1 原型 adjust）。"""
    factor = tax.uplift_factor
    if factor == 0.0:
        return 0.0
    total = 0.0
    for year in range(1, tax.explicit_years + 1):
        if year <= len(rows):
            flow = float(rows[year - 1]["free_cash_flow"])
        elif rows:
            last = rows[-1]
            nopat = float(last["nopat"]) * (1.0 + terminal_growth) ** (year - len(rows))
            flow = nopat * (1.0 - terminal_growth / wacc)
        else:
            flow = float(nopat_statutory)
        total += flow * factor / (1.0 + wacc) ** year
    return total


@dataclass(frozen=True)
class ParentAllocation:
    """合并股权价值 → 归母股权价值：按利润占比分给母公司，缺比例时按账面扣少数股东。"""

    bridge: EquityBridge
    profit_share: float | None
    minority_equity: float
    note: str = ""

    def per_share(self, enterprise_value: float) -> float:
        """先算合并口径股权价值，再按归母净利润占净利润的比例分给母公司。"""
        equity = self.bridge.equity_value(enterprise_value)
        if self.profit_share is None:
            equity -= max(0.0, self.minority_equity)
        else:
            equity *= self.profit_share
        return equity / self.bridge.shares

    def to_dict(self) -> dict[str, Any]:
        return {
            'available_cash': self.bridge.cash, 'debt': self.bridge.debt,
            'minority_equity': self.minority_equity, 'shares': self.bridge.shares,
            'parent_profit_share': self.profit_share,
            'minority_basis': 'profit_share' if self.profit_share is not None else 'book_value',
        }


@dataclass(frozen=True)
class ValueChain:
    """一条增长路径的企业价值；rows 是逐年明细，years＝0 表示只算盈利能力价值。"""

    years: int
    growth_start: float
    roic_start: float
    enterprise_value: float
    beyond_five_years: float
    rows: tuple[dict[str, Any], ...]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "years": self.years, "growth_start": self.growth_start,
            "roic_start": self.roic_start, "enterprise_value": self.enterprise_value,
            "beyond_five_years": self.beyond_five_years, "rows": [dict(row) for row in self.rows],
            "note": self.note,
        }


@dataclass(frozen=True)
class TwoLayerValues:
    """一家公司两层价值的全部数字与中间量。"""

    wacc: float
    terminal_growth: float
    competitive_years: int
    normalized_nopat: float
    roic_start: float
    growth_start: float
    parent: ParentAllocation
    pessimistic: ValueChain
    base: ValueChain
    optimistic: ValueChain
    values: dict[str, float]
    growth_value: float
    buy_line: float
    growth_value_share: float | None
    tax: "TaxSchedule | None" = None
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "wacc": self.wacc, "terminal_growth": self.terminal_growth,
            "competitive_years": self.competitive_years,
            "normalized_nopat": self.normalized_nopat,
            "roic_start": self.roic_start, "growth_start": self.growth_start,
            "bridge": self.parent.to_dict(),
            "tiers": {name: chain.to_dict() for name, chain in (
                ("pessimistic", self.pessimistic), ("base", self.base),
                ("optimistic", self.optimistic),
            )},
            "values": dict(self.values), "growth_value": self.growth_value,
            "buy_line": self.buy_line, "growth_value_share": self.growth_value_share,
            "tax": (
                {"effective": self.tax.effective, "statutory": self.tax.statutory,
                 "explicit_years": self.tax.explicit_years}
                if self.tax is not None else None
            ),
            "notes": list(self.notes),
        }


def normalized_nopat(policy: EquityPolicy, inputs: CompanyInputs) -> tuple[float, str]:
    """NOPAT₀ ＝ min（最近财年 EBIT，最近 12 个月 EBIT）×（1 − 近 3 年平均实际税率）。"""
    window = int(policy.value("forecast.tax_window"))
    ebit_fy = float(inputs.ebit_fy)
    if inputs.ebit_ttm is None:
        ebit = ebit_fy
        candidates = f"{inputs.base_year} 年报 EBIT {ebit_fy:,.0f} 元（今年还没有定期报告）"
    else:
        ebit = min(ebit_fy, float(inputs.ebit_ttm))
        candidates = (
            f"min（{inputs.base_year} 年报 EBIT {ebit_fy:,.0f} 元，"
            f"最近 12 个月 EBIT {float(inputs.ebit_ttm):,.0f} 元）＝ {ebit:,.0f} 元"
        )
    nopat = ebit * (1.0 - inputs.tax_rate)
    source = (
        f"{candidates} ×（1 − 税率 {inputs.tax_rate:.2%}，最近 {window} 个财年平均实际税率）"
        f"＝ {nopat:,.0f} 元；前 {int(policy.value('forecast.tax_explicit_years'))} 年用实际税率，"
        f"之后用法定 {policy.value('forecast.statutory_tax_rate'):.0%}"
    )
    return nopat, source


def competitive_years(policy: EquityPolicy, pools: Iterable[str]) -> tuple[int, str]:
    """竞争优势期按池子证据：好公司池 10 年、只在稳定收息池 5 年、池外 0 年。"""
    node = policy.node("competitive_advantage.years_by_pool")
    names = {str(name) for name in pools}
    if POOL_QUALITY in names:
        key, label = "quality", "好公司池（连续多年 ROE ≥ 15%）"
    elif POOL_INCOME in names:
        key, label = "income", "稳定收息池"
    else:
        key, label = "outside", "池外（没有连续高回报证据）"
    years = int(node[key])
    return years, f"{label}：竞争优势期 {years} 年"


def _missing_interim_note(inputs: CompanyInputs, tail: str) -> str:
    """缺最近 12 个月时的说明：有本期、缺去年同期时不能再说「今年还没有定期报告」。"""
    if inputs.interim_period and inputs.interim_prior_missing:
        from engine.valuation.batch import period_label

        return f"有 {period_label(inputs.interim_period)}，缺去年同期：{tail}"
    prefix = "今年还没有累计营业收入" if "增速" in tail else "今年还没有定期报告"
    return f"{prefix}：{tail}"


def growth_inputs(policy: EquityPolicy, inputs: CompanyInputs) -> tuple[float, float, list[str]]:
    """起始回报 ROIC₀（近 5 年平均与最近 12 个月 ROE 取低）与起始增速 g₀（两个候选取低）。"""
    notes: list[str] = []
    roe_candidates = [value for value in (inputs.roe_5y, inputs.roe_ttm) if value is not None]
    if not roe_candidates:
        roic0 = 0.0
        notes.append("缺近 5 年平均 ROE：起始回报按 0，增长不创造价值")
    else:
        roic0 = min(float(value) for value in roe_candidates)
        if inputs.roe_ttm is None:
            notes.append(_missing_interim_note(inputs, "起始回报只用近 5 年平均 ROE"))
    floor = policy.value("competitive_advantage.growth_floor")
    cap = policy.value("forecast.growth_cap")
    if inputs.revenue_cagr5 is None:
        growth0 = 0.0
        notes.append("缺近 5 年营业收入：起始增速按 0")
    else:
        growth0 = min(cap, max(floor, float(inputs.revenue_cagr5)))
        if inputs.ytd_revenue_yoy is None:
            notes.append(_missing_interim_note(inputs, "起始增速只用 5 年复合增速"))
        else:
            growth0 = min(growth0, max(floor, float(inputs.ytd_revenue_yoy)))
    return roic0, growth0, notes


def _zero_growth_value(nopat0: float, wacc: float) -> tuple[float, float]:
    """盈利能力价值＝NOPAT₀ ÷ WACC；返回（企业价值，五年以后的现值）。"""
    value = nopat0 / wacc
    first_five = present_value([nopat0] * FIVE_YEAR_WINDOW, wacc)
    return value, value - first_five


def _profitability_value(nopat0: float, wacc: float, tax: TaxSchedule | None = None) -> ValueChain:
    """盈利能力价值：不含任何增长，是悲观档，也是买点线的起点。"""
    nopat = tax.statutory_nopat(nopat0) if tax is not None else nopat0
    enterprise_value, beyond = _zero_growth_value(nopat, wacc)
    if tax is not None:
        enterprise_value += _tax_uplift(nopat, [], wacc, 0.0, tax)
    return ValueChain(
        years=0, growth_start=0.0, roic_start=0.0, enterprise_value=enterprise_value,
        beyond_five_years=beyond, rows=(), note="盈利能力价值：不含任何增长",
    )


def _growth_chain(
    nopat0: float, *, wacc: float, roic0: float, growth0: float, years: int,
    terminal_growth: float,
) -> tuple[float, float, list[dict[str, Any]]]:
    """按竞争优势期逐年的两层增长：增速与新增投资回报都线性回落到稳态。"""
    rows: list[dict[str, Any]] = []
    nopat = nopat0
    total_pv = 0.0
    first_five_pv = 0.0
    for year in range(1, years + 1):
        step = (year - 1) / max(years - 1, 1)
        growth = growth0 + (terminal_growth - growth0) * step
        roic = roic0 + (wacc - roic0) * year / years
        if roic <= 0:
            raise PolicyModelError(f"第 {year} 年的新投资回报率非正（{roic!r}）")
        nopat *= 1.0 + growth
        flow = nopat * (1.0 - growth / roic)
        pv = flow / (1.0 + wacc) ** year
        total_pv += pv
        if year <= FIVE_YEAR_WINDOW:
            first_five_pv += pv
        rows.append({
            "year": year, "growth": growth, "new_investment_return": roic,
            "nopat": nopat, "free_cash_flow": flow, "present_value": pv,
        })
    terminal_value = nopat * (1.0 + terminal_growth) / wacc
    terminal_pv = terminal_value / (1.0 + wacc) ** years
    enterprise_value = total_pv + terminal_pv
    return enterprise_value, enterprise_value - first_five_pv, rows


def value_chain(
    nopat0: float, *, wacc: float, roic0: float, growth0: float, years: int,
    terminal_growth: float, tax: TaxSchedule | None = None,
) -> ValueChain:
    """一条增长路径的企业价值；回报不高于资金成本或竞争优势期为 0 时只有盈利能力价值。

    tax 非空时按两段税率算：链内现金流用法定税率，再在价值上加回前 N 年实际税率的差额。
    """
    if wacc <= terminal_growth:
        raise PolicyModelError(
            f"资金成本 {wacc:.2%} 不大于终值增长 {terminal_growth:.2%}，终值口径不成立"
        )
    nopat_stat = tax.statutory_nopat(nopat0) if tax is not None else nopat0
    if years <= 0 or roic0 <= wacc:
        enterprise_value, beyond = _zero_growth_value(nopat_stat, wacc)
        if tax is not None:
            enterprise_value += _tax_uplift(nopat_stat, [], wacc, terminal_growth, tax)
        note = (
            "池外公司：只算盈利能力价值"
            if years <= 0
            else "起始回报不高于资金成本：增长价值为 0"
        )
        return ValueChain(
            years=max(years, 0), growth_start=growth0, roic_start=roic0,
            enterprise_value=enterprise_value, beyond_five_years=beyond, rows=(), note=note,
        )
    enterprise_value, beyond, rows = _growth_chain(
        nopat_stat, wacc=wacc, roic0=roic0, growth0=growth0, years=years,
        terminal_growth=terminal_growth,
    )
    if tax is not None:
        enterprise_value += _tax_uplift(nopat_stat, rows, wacc, terminal_growth, tax)
    return ValueChain(
        years=years, growth_start=growth0, roic_start=roic0,
        enterprise_value=enterprise_value, beyond_five_years=beyond, rows=tuple(rows),
    )


def parent_allocation(inputs: CompanyInputs) -> ParentAllocation:
    """母公司口径：合并股权价值按利润占比分给母公司，少数股东不再单独扣差额。"""
    bridge = EquityBridge(debt=inputs.debt, cash=inputs.available_cash, shares=inputs.shares)
    net_profit, parent_profit = inputs.net_profit, inputs.net_profit_parent
    if net_profit is not None and net_profit > 0 and parent_profit is not None:
        share = parent_profit / net_profit
        note = (
            f"少数股东：母公司按利润占比分得合并股权价值 {share:.1%}"
            f"（归母净利润 {parent_profit:,.0f} 元 ÷ 净利润 {net_profit:,.0f} 元）"
        )
        return ParentAllocation(
            bridge=bridge, profit_share=share,
            minority_equity=inputs.minority_equity, note=note,
        )
    reason = (
        "缺净利润或归母净利润"
        if net_profit is None or parent_profit is None
        else f"净利润 {net_profit:,.0f} 元 ≤ 0"
    )
    note = (
        f"少数股东：{reason}，按账面扣少数股东权益 "
        f"{max(0.0, inputs.minority_equity):,.0f} 元（负值按 0）"
    )
    return ParentAllocation(
        bridge=bridge, profit_share=None,
        minority_equity=inputs.minority_equity, note=note,
    )


def _has_minority(inputs: CompanyInputs) -> bool:
    """有少数股东权益或少数股东损益时，才在详情里说明母公司口径。"""
    return inputs.minority_equity != 0 or (inputs.minority_profit or 0) != 0


def buy_line_value(policy: EquityPolicy, values: dict[str, float]) -> float:
    """买点线＝盈利能力价值 ＋ 50% × 增长价值（为增长只付一半的钱）。"""
    weight = policy.value("two_layer.buy_line_growth_weight")
    return values["pessimistic"] + weight * (values["base"] - values["pessimistic"])


def profit_drop_to_lose_candidate(
    *, price: float, buy_line: float, nopat0: float, parent: ParentAllocation,
) -> float | None:
    """经营利润要再降多少（比例）才不再是候选：买点线对 NOPAT₀ 是线性的，直接解出来。

    买点线（nopat）＝ 斜率 × nopat ＋ 母公司分到的现金减负债（利润为 0 时的地板）；
    令买点线 ＝ 现价，得到盈亏平衡时的 NOPAT，再除以当前 NOPAT₀ 求降幅。
    现价不高于地板时降幅 ≥ 100%（利润降到 0 也仍是候选）。
    """
    if nopat0 <= 0:
        return None
    floor = parent.per_share(0.0)
    slope = (buy_line - floor) / nopat0
    if slope <= 0:
        return None
    break_even = (price - floor) / slope
    return 1.0 - break_even / nopat0


def _three_chains(
    policy: EquityPolicy, *, nopat0: float, wacc: float, roic0: float, growth0: float,
    years: int, terminal_growth: float, tax: TaxSchedule | None = None,
) -> tuple[ValueChain, ValueChain, ValueChain]:
    """三档的增长链（未乘母公司占比）：池外公司（N＝0）乐观档也不计增长。"""
    optimistic_delta = policy.value("competitive_advantage.optimistic_growth_delta")
    optimistic_years = int(policy.value("competitive_advantage.optimistic_years_add"))
    growth_cap = policy.value("forecast.growth_cap")
    pessimistic = _profitability_value(nopat0, wacc, tax)
    base = value_chain(
        nopat0, wacc=wacc, roic0=roic0, growth0=growth0, years=years,
        terminal_growth=terminal_growth, tax=tax,
    )
    optimistic = value_chain(
        nopat0, wacc=wacc, roic0=roic0, growth0=min(growth_cap, growth0 + optimistic_delta),
        years=years + optimistic_years, terminal_growth=terminal_growth, tax=tax,
    )
    if years == 0:
        # 审查 3-4：池外公司（没有连续高回报证据）乐观档也不计增长。
        optimistic = pessimistic
    return pessimistic, base, optimistic


def two_layer_values(
    policy: EquityPolicy, inputs: CompanyInputs, discount: DiscountBuild,
    pools: Iterable[str],
) -> TwoLayerValues:
    """算三档每股价值、增长价值、买点线与远期占比；拒绝时抛 PolicyModelError。"""
    years, years_note = competitive_years(policy, pools)
    nopat0, source = normalized_nopat(policy, inputs)
    if nopat0 <= 0:
        raise PolicyModelError(
            f"正常化经营利润 {nopat0:,.0f} 元 ≤ 0（{source}）：两层价值不成立"
        )
    wacc = discount.wacc
    roic0, growth0, notes = growth_inputs(policy, inputs)
    terminal_growth = policy.value("competitive_advantage.terminal_growth")
    tax = tax_schedule(policy, inputs.tax_rate)
    pessimistic, base, optimistic = _three_chains(
        policy, nopat0=nopat0, wacc=wacc, roic0=roic0, growth0=growth0,
        years=years, terminal_growth=terminal_growth, tax=tax,
    )
    parent = parent_allocation(inputs)
    values = {
        "pessimistic": parent.per_share(pessimistic.enterprise_value),
        "base": parent.per_share(base.enterprise_value),
        "optimistic": parent.per_share(optimistic.enterprise_value),
    }
    growth_value = values["base"] - values["pessimistic"]
    buy_line = buy_line_value(policy, values)
    growth_share = 0.5 * growth_value / buy_line if buy_line > 0 else None
    allocation_note = (parent.note,) if _has_minority(inputs) else ()
    outside_note = (
        ("池外公司：乐观档也不计增长",) if years == 0 else ()
    )
    return TwoLayerValues(
        wacc=wacc, terminal_growth=terminal_growth, competitive_years=years,
        normalized_nopat=nopat0,
        roic_start=roic0, growth_start=growth0, parent=parent,
        pessimistic=pessimistic, base=base, optimistic=optimistic,
        values=values, growth_value=growth_value, buy_line=buy_line,
        growth_value_share=growth_share, tax=tax,
        notes=(years_note, source, *notes, *outside_note, *allocation_note),
    )


def _tier_values(
    policy: EquityPolicy, *, nopat0: float, wacc: float, roic0: float, growth0: float,
    years: int, terminal_growth: float, parent: ParentAllocation,
    tax: TaxSchedule | None = None,
) -> dict[str, float]:
    """一组假设下的三档每股价值（未扣近似项）：复用同一条三档增长链。"""
    pessimistic, base, optimistic = _three_chains(
        policy, nopat0=nopat0, wacc=wacc, roic0=roic0, growth0=growth0,
        years=years, terminal_growth=terminal_growth, tax=tax,
    )
    return {
        "pessimistic": parent.per_share(pessimistic.enterprise_value),
        "base": parent.per_share(base.enterprise_value),
        "optimistic": parent.per_share(optimistic.enterprise_value),
    }


def sensitivities(
    policy: EquityPolicy, inputs: CompanyInputs, discount: DiscountBuild,
    pools: Iterable[str],
) -> list[dict[str, Any]]:
    """两组敏感度各重算整套三档与买点线，供临界判断；顺序为 +1pp/−1pp/+5 年/−5 年。"""
    base = two_layer_values(policy, inputs, discount, pools)
    years, _note = competitive_years(policy, pools)
    wacc_delta = policy.value("sensitivity.discount_rate_delta")
    years_delta = int(policy.value("sensitivity.competitive_years_delta"))
    tax = tax_schedule(policy, inputs.tax_rate)
    rows: list[dict[str, Any]] = []
    for delta in (wacc_delta, -wacc_delta):
        values = _tier_values(
            policy, nopat0=base.normalized_nopat, wacc=base.wacc + delta,
            roic0=base.roic_start, growth0=base.growth_start, years=years,
            terminal_growth=base.terminal_growth, parent=base.parent, tax=tax,
        )
        rows.append({
            "variable": "discount_rate", "delta": delta, "values": values,
            "value_per_share": values["base"], "note": "",
        })
    for delta in (years_delta, -years_delta):
        target = years + delta
        if target < 0:
            rows.append({
                "variable": "competitive_years", "delta": delta, "values": None,
                "value_per_share": None, "note": "不适用（竞争优势期不能为负）",
            })
            continue
        values = _tier_values(
            policy, nopat0=base.normalized_nopat, wacc=base.wacc,
            roic0=base.roic_start, growth0=base.growth_start, years=target,
            terminal_growth=base.terminal_growth, parent=base.parent, tax=tax,
        )
        rows.append({
            "variable": "competitive_years", "delta": delta, "values": values,
            "value_per_share": values["base"], "note": "",
        })
    return rows

__all__ = [
    "POOL_INCOME", "POOL_QUALITY", "TIER_NAMES", "ParentAllocation", "TaxSchedule",
    "TwoLayerValues", "ValueChain", "buy_line_value", "competitive_years", "growth_inputs",
    "normalized_nopat", "parent_allocation", "profit_drop_to_lose_candidate", "sensitivities",
    "tax_schedule", "two_layer_values", "value_chain",
]

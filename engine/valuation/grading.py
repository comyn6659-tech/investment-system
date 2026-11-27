"""确定性等级与结论映射（政策 §5、§6，条目三）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from engine.valuation.company import CompanyInputs
from engine.valuation.policy import EquityPolicy
from engine.valuation.two_layer import buy_line_value

GRADE_ORDER = ("A", "B", "C")
UNDETERMINED_RULES = "grade == C or status in (partial, insufficient_data, unsupported, engine_error)"


@dataclass(frozen=True)
class Condition:
    name: str
    required: str
    observed: Any
    passed: bool
    note: str = ""
    distance: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "required": self.required, "observed": self.observed,
            "passed": self.passed, "note": self.note, "distance": self.distance,
        }


@dataclass(frozen=True)
class GradeResult:
    grade: str
    conditions_a: tuple[Condition, ...]
    conditions_b: tuple[Condition, ...]
    unmet: tuple[str, ...]
    notes: tuple[str, ...] = ()
    nearest: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade": self.grade,
            "conditions_A": [c.to_dict() for c in self.conditions_a],
            "conditions_B": [c.to_dict() for c in self.conditions_b],
            "unmet_conditions": list(self.unmet), "notes": list(self.notes),
            "nearest_condition": self.nearest,
        }


def _ocf_ratio(inputs: CompanyInputs) -> float | None:
    if inputs.profit_5y <= 0:
        return None
    return inputs.ocf_5y / inputs.profit_5y


def _net_debt_ebitda(inputs: CompanyInputs) -> float | None:
    if inputs.ebitda is None or inputs.ebitda <= 0:
        return None
    debt = max(0.0, inputs.debt - inputs.available_cash)
    return debt / inputs.ebitda


def _relative_distance(observed: float | None, threshold: float, *, upper: bool) -> float | None:
    if observed is None or threshold == 0:
        return None
    if upper:
        return (threshold - observed) / abs(threshold)
    return (observed - threshold) / abs(threshold)


def _missing_note(missing: tuple[int, ...]) -> str:
    return "窗口内缺少年份：" + "、".join(str(y) for y in missing)


def _approx_condition(
    limit: float, *, approx_pct: float | None, total: float | None, unquantified: tuple[str, ...],
) -> Condition:
    if unquantified:
        return Condition(
            "approximation_impact", f"< 每股价值 {limit:.0%}", None, False,
            "存在无法量化的「计入等级」近似项：" + "、".join(unquantified),
        )
    if approx_pct is None:
        return Condition(
            "approximation_impact", f"< 每股价值 {limit:.0%}", None, False, "没有可用的每股价值"
        )
    return Condition(
        "approximation_impact", f"< 每股价值 {limit:.0%}", approx_pct, approx_pct < limit,
        f"计入等级的近似项合计 {total:,.2f} 元/股",
        distance=_relative_distance(approx_pct, limit, upper=True),
    )


def _coverage_condition(
    inputs: CompanyInputs, dividend_node: dict[str, Any], *, applies: bool,
) -> Condition | None:
    if not applies:
        return None
    window = dividend_node["window_years"]
    required = f"近 {window} 年现金分红合计 ≤（经营现金流 − 资本开支）合计"
    if inputs.dividend_missing_years:
        return Condition(
            "dividend_coverage", required, None, False,
            _missing_note(inputs.dividend_missing_years),
        )
    assert inputs.dividend_3y_total is not None and inputs.ocf_capex_3y_total is not None
    gap = inputs.ocf_capex_3y_total - inputs.dividend_3y_total
    base = abs(inputs.ocf_capex_3y_total) if inputs.ocf_capex_3y_total else None
    return Condition(
        "dividend_coverage", required,
        {"dividends": inputs.dividend_3y_total, "ocf_minus_capex": inputs.ocf_capex_3y_total, "gap": gap},
        gap >= 0 and not inputs.dividend_missing_years,
        "分红总额与（经营现金流 − 资本开支）均按同一 3 个财年合计",
        distance=(gap / base) if base else None,
    )


def _common_conditions(
    node: dict[str, Any], inputs: CompanyInputs, *,
    loss_years: int, missing: tuple[int, ...], label: str,
    ocf_ratio: float | None, leverage: float | None,
    approx_pct: float | None, approximation_total_per_share: float | None,
    approximation_unquantified: tuple[str, ...], dividend_node: dict[str, Any],
    coverage_applies: bool,
) -> tuple[Condition, ...]:
    """A/B 两级共用的条件清单：可得财年、亏损、现金转化、杠杆、近似项与分红覆盖。"""
    minimum_years = node.get("min_available_fiscal_years", node["lookback_fiscal_years"])
    items: list[Condition] = [
        Condition(
            "available_fiscal_years", f">= {minimum_years}", inputs.available_years,
            inputs.available_years >= minimum_years,
            "可得财年不足时不能声称「无亏损」",
            distance=_relative_distance(inputs.available_years, float(minimum_years), upper=False),
        ),
        Condition(
            "loss_years",
            f"最近 {node['lookback_fiscal_years']} 年至多 {node['max_loss_years']} 年亏损",
            loss_years if not missing else None,
            not missing and loss_years <= node["max_loss_years"],
            _missing_note(missing) if missing else ("亏损年份数按可得年报统计" if label == "A" else "B 级 7 年窗口"),
            distance=None if missing or node["max_loss_years"] == 0
            else _relative_distance(loss_years, float(node["max_loss_years"]), upper=True),
        ),
        Condition(
            "ocf_to_profit",
            f">= {node['ocf_to_profit_min']:.2f}（近 {node['ocf_window_years']} 年合计）",
            ocf_ratio,
            not inputs.ocf_missing_years and ocf_ratio is not None and ocf_ratio >= node["ocf_to_profit_min"],
            _missing_note(inputs.ocf_missing_years) if inputs.ocf_missing_years else "经营现金流合计 / 归母净利润合计",
            distance=None if inputs.ocf_missing_years else _relative_distance(ocf_ratio, float(node["ocf_to_profit_min"]), upper=False),
        ),
        Condition(
            "net_debt_to_ebitda", f"< {node['net_debt_to_ebitda_max']:.1f}", leverage,
            leverage is not None and leverage < node["net_debt_to_ebitda_max"],
            "（有息负债 − 可抵扣现金）/ EBITDA，净口径",
            distance=_relative_distance(leverage, float(node["net_debt_to_ebitda_max"]), upper=True),
        ),
        _approx_condition(
            node["approximation_impact_max"], approx_pct=approx_pct,
            total=approximation_total_per_share, unquantified=approximation_unquantified,
        ),
    ]
    coverage = _coverage_condition(inputs, dividend_node, applies=coverage_applies)
    if coverage is not None:
        items.append(coverage)
    return tuple(items)


def _nearest(
    policy: EquityPolicy, conditions: tuple[Condition, ...], *, only_unmet: bool,
) -> dict[str, Any] | None:
    if only_unmet:
        candidates = [c for c in conditions if not c.passed and c.distance is not None]
    else:
        candidates = [c for c in conditions if c.passed and c.distance is not None]
    if not candidates:
        return None
    item = min(candidates, key=lambda c: abs(c.distance or 0.0))
    distance = abs(item.distance or 0.0)
    alert = float(policy.node("grade.threshold_distance")["alert_below"])
    return {
        "condition": item.name, "distance": distance, "alert": distance < alert,
        "label": policy.node("grade.threshold_distance")["label"] if distance < alert else None,
    }


def evaluate_grade(
    policy: EquityPolicy, *, inputs: CompanyInputs, base_value: float | None,
    approximation_total_per_share: float | None,
    approximation_unquantified: tuple[str, ...] = (), model_id: str | None = None,
) -> GradeResult:
    a = policy.node("grade.A")
    b = policy.node("grade.B")
    notes: list[str] = []
    approx_pct = (
        approximation_total_per_share / base_value
        if base_value and approximation_total_per_share is not None else None
    )
    dividend_node = policy.node("grade.dividend_coverage")
    coverage_applies = model_id in set(dividend_node.get("applies_to") or ())
    shared = dict(
        ocf_ratio=_ocf_ratio(inputs), leverage=_net_debt_ebitda(inputs), approx_pct=approx_pct,
        approximation_total_per_share=approximation_total_per_share,
        approximation_unquantified=approximation_unquantified, dividend_node=dividend_node,
        coverage_applies=coverage_applies,
    )
    conditions_a = _common_conditions(
        a, inputs, loss_years=inputs.loss_years, missing=inputs.loss_missing_10, label="A", **shared,
    )
    conditions_b = _common_conditions(
        b, inputs, loss_years=inputs.loss_years_7, missing=inputs.loss_missing_7, label="B", **shared,
    )
    if all(c.passed for c in conditions_a):
        return GradeResult(
            grade="A", conditions_a=conditions_a, conditions_b=conditions_b, unmet=(),
            notes=tuple(notes), nearest=_nearest(policy, conditions_a, only_unmet=False),
        )
    if all(c.passed for c in conditions_b):
        notes.append("A 级条件未全部满足，但满足 B 级条件")
        return GradeResult(
            grade="B", conditions_a=conditions_a, conditions_b=conditions_b,
            unmet=tuple(c.name for c in conditions_a if not c.passed), notes=tuple(notes),
            nearest=_nearest(policy, conditions_b, only_unmet=False),
        )
    combined: list[str] = []
    for name in [c.name for c in conditions_a if not c.passed] + [
        c.name for c in conditions_b if not c.passed
    ]:
        if name not in combined:
            combined.append(name)
    return GradeResult(
        grade="C", conditions_a=conditions_a, conditions_b=conditions_b,
        unmet=tuple(combined), notes=tuple(notes),
        nearest=_nearest(policy, conditions_b, only_unmet=True),
    )


def force_grade_c(result: GradeResult, name: str, *, note: str = "") -> GradeResult:
    unmet: list[str] = [name]
    for item in result.unmet:
        if item not in unmet:
            unmet.append(item)
    notes = list(result.notes)
    if note:
        notes.append(note)
    return GradeResult(
        grade="C", conditions_a=result.conditions_a, conditions_b=result.conditions_b,
        unmet=tuple(unmet), notes=tuple(notes), nearest=result.nearest,
    )


def conclude(
    policy: EquityPolicy, *, grade: str, status: str, price: float | None,
    values: dict[str, float] | None,
) -> dict[str, Any]:
    """结论只看现价与买点线、乐观价值（条目三）：不再按等级打折、不再与悲观价值取低。"""
    node = policy.node("conclusion")
    if status != "complete":
        return {
            "conclusion": "undetermined", "reason": f"结果状态为 {status}：按政策不给正式结论",
            "rule": node["undetermined"]["rule"], "thresholds": None,
        }
    if grade not in ("A", "B") or not values or price is None:
        return {
            "conclusion": "undetermined", "reason": f"确定性等级 {grade}：按政策不给正式结论",
            "rule": node["undetermined"]["rule"], "thresholds": None,
        }
    base = values["base"]
    pessimistic = values["pessimistic"]
    optimistic = values["optimistic"]
    buy_line = buy_line_value(policy, values)
    thresholds = {
        "price": price, "buy_line": buy_line, "candidate_entry_price": buy_line,
        "profitability_value": pessimistic, "base_value": base, "optimistic_value": optimistic,
        "binding_condition": "buy_line",
        "binding_condition_text": "买点线（盈利能力价值 ＋ 一半增长价值）",
        "binding_price": buy_line, "avoid_requires_price_above": optimistic,
    }
    if price <= buy_line:
        return {
            "conclusion": "candidate_buy_point",
            "reason": "现价不高于买点线（盈利能力价值 ＋ 一半增长价值）",
            "rule": node["candidate_buy_point"]["rule"], "thresholds": thresholds,
        }
    if price > optimistic:
        return {
            "conclusion": "avoid", "reason": "价格高于乐观情景价值",
            "rule": node["avoid"]["rule"], "thresholds": thresholds,
        }
    return {
        "conclusion": "wait", "reason": "现价高于买点线，也未高于乐观情景价值",
        "rule": node["wait"]["rule"], "thresholds": thresholds,
    }


__all__ = [
    "Condition", "GRADE_ORDER", "GradeResult", "UNDETERMINED_RULES", "conclude",
    "evaluate_grade", "force_grade_c",
]

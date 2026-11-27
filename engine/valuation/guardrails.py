"""个股两层价值的护栏：默认路线、远期占比、非正盈利能力价值、杠杆与基期异常。

护栏只决定「能不能给正式结论」与状态，不改变任何价值数字。
"""

from __future__ import annotations

from typing import Any

from engine.valuation import grading, reason_codes as rc


def route_guardrail(route_conclusions: list[str | None]) -> list[dict[str, str]]:
    """适用性规则没选中、按机制默认路线试算的公司：研究数字不用于结论。"""
    if any(str(item).endswith("_by_default") for item in route_conclusions if item):
        return [{
            "code": rc.ROUTE_DEFAULTED_GENERIC,
            "reason": "这家公司不是按通用方法选中的，系统只能用默认参数试算，不能作为结论",
        }]
    return []


def far_value_share_guardrail(share: float | None, *, limit: float) -> list[dict[str, str]]:
    """五年以后的价值占企业价值达到上限：远期假设主导，按 partial、无法判断。"""
    if share is None or share < limit:
        return []
    return [{
        "code": rc.FAR_VALUE_SHARE_GUARDRAIL,
        "reason": f"五年以后的价值占企业价值 {share:.1%} ≥ {limit:.0%}：长期假设主导，不用于结论",
    }]


def profitability_guardrail(profitability_value: float | None) -> list[dict[str, str]]:
    """盈利能力价值（悲观档）非正：负的股权价值不可解释，不用于结论。"""
    if profitability_value is None or profitability_value > 0:
        return []
    return [{
        "code": rc.PESSIMISTIC_VALUE_NONPOSITIVE,
        "reason": f"盈利能力价值 {profitability_value:,.2f} 元 ≤ 0：负价值不可解释，不用于结论",
    }]


def base_year_anomaly(
    policy: Any, *, revenue_yoy: float | None, profit_yoy: float | None,
) -> list[str]:
    """R11：基期营业收入或归母净利润同比超过政策阈值时列出触发项。"""
    node = policy.node("reporting.base_year_anomaly")
    parts: list[str] = []
    if revenue_yoy is not None and abs(revenue_yoy) > float(node["revenue_yoy_abs"]["value"]):
        parts.append(f"营业收入同比 {revenue_yoy:.1%}")
    if profit_yoy is not None and abs(profit_yoy) > float(node["profit_yoy_abs"]["value"]):
        parts.append(f"归母净利润同比 {profit_yoy:.1%}")
    return parts


def _hits(
    policy: Any, *, leverage: dict[str, Any], route_conclusions: list[str | None],
    far_value_share: float | None, values: dict[str, float], revenue_yoy: float | None,
    profit_yoy: float | None,
) -> list[dict[str, str]]:
    """全部护栏命中项；顺序即状态原因的书写顺序。"""
    hits: list[dict[str, str]] = []
    if leverage["exceeded"]:
        hits.append({
            "code": rc.LEVERAGE_GUARDRAIL_EXCEEDED,
            "reason": f"净有息负债占比 {leverage['ratio']:.1%} 超过杠杆护栏 {leverage['limit']:.0%}",
        })
    hits.extend(route_guardrail(route_conclusions))
    share_limit = policy.value("two_layer.far_value_share_max")
    hits.extend(far_value_share_guardrail(far_value_share, limit=share_limit))
    hits.extend(profitability_guardrail(values.get("pessimistic")))
    anomaly = base_year_anomaly(policy, revenue_yoy=revenue_yoy, profit_yoy=profit_yoy)
    if anomaly:
        hits.append({
            "code": rc.BASE_YEAR_ANOMALY,
            "reason": "基期异常变动（" + "、".join(anomaly) + "）",
        })
    return hits


def apply_guardrails(
    policy: Any, *, grade: grading.GradeResult, status: str, status_reason: str,
    reason_codes: list[str], leverage: dict[str, Any], values: dict[str, float],
    route_conclusions: list[str | None], far_value_share: float | None,
    revenue_yoy: float | None, profit_yoy: float | None,
) -> tuple[grading.GradeResult, str, str]:
    """触发任一项即强制 C 级、状态 partial；状态原因写清触发了什么。"""
    hits = _hits(
        policy, leverage=leverage, route_conclusions=route_conclusions,
        far_value_share=far_value_share, values=values,
        revenue_yoy=revenue_yoy, profit_yoy=profit_yoy,
    )
    if not hits:
        return grade, status, status_reason
    notes: list[str] = []
    for hit in hits:
        reason_codes.append(hit["code"])
        notes.append(hit["reason"])
    grade = grading.force_grade_c(
        grade, hits[0]["code"],
        note="；".join(notes) + "。研究价值仅供研究参考，不用于结论",
    )
    if status == "complete":
        status = "partial"
    return grade, status, "；".join(notes) + "。研究价值仅供研究参考，不用于结论"


__all__ = [
    "apply_guardrails", "base_year_anomaly", "far_value_share_guardrail",
    "profitability_guardrail", "route_guardrail",
]

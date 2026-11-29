"""个股两层价值的护栏：盈利能力价值非正与杠杆。

护栏只决定「能不能给正式结论」与状态，不改变任何价值数字。
"""

from __future__ import annotations

from typing import Any

from engine.valuation import grading, reason_codes as rc


def profitability_guardrail(profitability_value: float | None) -> list[dict[str, str]]:
    """盈利能力价值（悲观档）非正：负的股权价值不可解释，不用于结论。"""
    if profitability_value is None or profitability_value > 0:
        return []
    return [{
        "code": rc.PESSIMISTIC_VALUE_NONPOSITIVE,
        "reason": f"盈利能力价值 {profitability_value:,.2f} 元 ≤ 0：负价值不可解释，不用于结论",
    }]


def _hits(*, leverage: dict[str, Any], values: dict[str, float]) -> list[dict[str, str]]:
    """全部护栏命中项；顺序即状态原因的书写顺序。"""
    hits: list[dict[str, str]] = []
    if leverage["exceeded"]:
        hits.append({
            "code": rc.LEVERAGE_GUARDRAIL_EXCEEDED,
            "reason": f"净有息负债占比 {leverage['ratio']:.1%} 超过杠杆护栏 {leverage['limit']:.0%}",
        })
    hits.extend(profitability_guardrail(values.get("pessimistic")))
    return hits


def apply_guardrails(
    *, grade: grading.GradeResult, status: str, status_reason: str,
    reason_codes: list[str], leverage: dict[str, Any], values: dict[str, float],
) -> tuple[grading.GradeResult, str, str]:
    """触发任一项即强制 C 级、状态 partial；状态原因写清触发了什么。"""
    hits = _hits(leverage=leverage, values=values)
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


__all__ = ["apply_guardrails", "profitability_guardrail"]

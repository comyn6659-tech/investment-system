"""个股两层价值的护栏：非正盈利能力价值、杠杆与基期异常（含今年大幅下滑）。

护栏只决定「能不能给正式结论」与状态，不改变任何价值数字；v1.3 删除远期占比护栏。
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


def base_year_anomaly(
    policy: Any, *, revenue_yoy: float | None, profit_yoy: float | None,
    ytd_revenue_yoy: float | None = None, ytd_profit_yoy: float | None = None,
) -> list[str]:
    """R11＋v1.3：基期或今年累计营收/归母净利润超过政策阈值时列出触发项。

    基期沿用绝对值阈值；今年只看下滑（今年大涨不会进入估值，营收和利润率都只往下调）。
    """
    node = policy.node("reporting.base_year_anomaly")
    revenue_limit = float(node["revenue_yoy_abs"]["value"])
    profit_limit = float(node["profit_yoy_abs"]["value"])
    parts: list[str] = []
    if revenue_yoy is not None and abs(revenue_yoy) > revenue_limit:
        parts.append(f"营业收入同比 {revenue_yoy:.1%}")
    if profit_yoy is not None and abs(profit_yoy) > profit_limit:
        parts.append(f"归母净利润同比 {profit_yoy:.1%}")
    if ytd_revenue_yoy is not None and ytd_revenue_yoy < -revenue_limit:
        parts.append(f"今年累计营业收入同比 {ytd_revenue_yoy:.1%}")
    if ytd_profit_yoy is not None and ytd_profit_yoy < -profit_limit:
        parts.append(f"今年累计归母净利润同比 {ytd_profit_yoy:.1%}")
    return parts


def _hits(
    policy: Any, *, leverage: dict[str, Any], values: dict[str, float],
    revenue_yoy: float | None, profit_yoy: float | None,
    ytd_revenue_yoy: float | None = None, ytd_profit_yoy: float | None = None,
) -> list[dict[str, str]]:
    """全部护栏命中项；顺序即状态原因的书写顺序。"""
    hits: list[dict[str, str]] = []
    if leverage["exceeded"]:
        hits.append({
            "code": rc.LEVERAGE_GUARDRAIL_EXCEEDED,
            "reason": f"净有息负债占比 {leverage['ratio']:.1%} 超过杠杆护栏 {leverage['limit']:.0%}",
        })
    hits.extend(profitability_guardrail(values.get("pessimistic")))
    anomaly = base_year_anomaly(
        policy, revenue_yoy=revenue_yoy, profit_yoy=profit_yoy,
        ytd_revenue_yoy=ytd_revenue_yoy, ytd_profit_yoy=ytd_profit_yoy,
    )
    if anomaly:
        hits.append({
            "code": rc.BASE_YEAR_ANOMALY,
            "reason": "基期异常变动（" + "、".join(anomaly) + "）",
        })
    return hits


def apply_guardrails(
    policy: Any, *, grade: grading.GradeResult, status: str, status_reason: str,
    reason_codes: list[str], leverage: dict[str, Any], values: dict[str, float],
    revenue_yoy: float | None, profit_yoy: float | None,
    ytd_revenue_yoy: float | None = None, ytd_profit_yoy: float | None = None,
) -> tuple[grading.GradeResult, str, str]:
    """触发任一项即强制 C 级、状态 partial；状态原因写清触发了什么。"""
    hits = _hits(
        policy, leverage=leverage, values=values,
        revenue_yoy=revenue_yoy, profit_yoy=profit_yoy,
        ytd_revenue_yoy=ytd_revenue_yoy, ytd_profit_yoy=ytd_profit_yoy,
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
    "apply_guardrails", "base_year_anomaly", "profitability_guardrail",
]

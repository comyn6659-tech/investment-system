"""个股卡片的两句固定说明：今年累计同比、候选的利润降幅（盈亏平衡）。"""

from __future__ import annotations

from typing import Any

from engine.app.formatting import conclusion_label, pct_number, scale


def ytd_line(record: dict[str, Any], snapshot: Any = None) -> str:
    """结论句下固定一行：今年累计（截至最新一期）营收与经营利润同比，所有公司都写。

    正常评估用记录里的输入；路线被拒、没有完整输入时直接从快照读最新一期与去年同期。
    """
    from engine.valuation.batch import period_label
    from engine.valuation.inputs import interim_change

    inputs = record.get("inputs") or {}
    if inputs:
        period = inputs.get("interim_period")
        revenue_value = inputs.get("ytd_revenue_yoy")
        profit_value = inputs.get("ytd_ebit_yoy")
    else:
        years = (record.get("snapshot") or {}).get("annual_years") or []
        period, revenue_value, profit_value = (
            interim_change(snapshot, max(int(year) for year in years)) if snapshot and years
            else (None, None, None)
        )
    if not period:
        return "今年累计（截至最近一期）：今年还没有定期报告，只用年报"
    revenue = pct_number(None if revenue_value is None else float(revenue_value) * 100.0)
    profit = pct_number(None if profit_value is None else float(profit_value) * 100.0)
    return f"今年累计（截至 {period_label(period)}）：营收 {revenue}，经营利润 {profit}"


def profit_drop_line(record: dict[str, Any], conclusion: str) -> str | None:
    """候选卡片：从卡片用的经营利润算起，再降多少就翻成等待/回避（审查 2-4）。"""
    if conclusion != "candidate_buy_point":
        return None
    drop = record.get("candidate_profit_drop")
    if drop is None:
        return None
    if float(drop) >= 1.0:
        return "利润降到 0 时，买点线全部来自可用现金（见上一行「现金按 0 时」）"
    ebit = record.get("candidate_profit_drop_ebit")
    target = record.get("candidate_drop_target")
    if ebit is None or target is None:
        return f"经营利润再降 {float(drop):.0%} 就不再是候选"
    return (
        f"从卡片所用的经营利润 {scale(ebit)}算起，再降 {float(drop):.0%} "
        f"就变成 {conclusion_label(target)}"
    )


__all__ = ["profit_drop_line", "ytd_line"]

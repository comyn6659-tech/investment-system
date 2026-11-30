"""卡片的数字与标签格式化：金额、百分比、结论与池名称、条件标签；只做显示，不改含义。"""

from __future__ import annotations

from typing import Any

from engine.valuation.batch import period_label


# 1.01 修补期间（决策⑧）的临时提示：只在规则文件不是 approved 时出现（读状态，不写死）；
# 个股 v2.0、银行 v3.0 生效任务撤掉这两句。
CANDIDATE_REVIEW_NOTE = "估值规则修补中，候选只作研究线索，不作买入依据"
AVOID_NOT_SELL_NOTE = "回避＝现在偏贵、不建议新买，不等于该卖"

CONCLUSION_LABELS = {
    "candidate_buy_point": "候选买点",
    "wait": "等待",
    "avoid": "回避",
    "undetermined": "无法判断",
}
POOL_LABELS = {"quality": "好公司池", "income": "稳定收息池", "bank": "银行池"}


def money(value: Any) -> str:
    """金额或价格；缺失写「—」，非数值原样回显。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return str(value)


def pct(value: Any, digits: int = 1) -> str:
    """按小数比例显示百分比（0.1234 → 12.3%）。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}%}"
    except (TypeError, ValueError):
        return str(value)


def pct_number(value: Any, digits: int = 1) -> str:
    """已经是百分数的数值，带正负号显示（1.2 → +1.2%）。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):+.{digits}f}%"
    except (TypeError, ValueError):
        return str(value)


def scale(value: float | None) -> str:
    """把元金额换成带万亿/亿/万的读法；缺失写「—」。"""
    if value is None:
        return "—"
    for unit, size in (("万亿元", 1e12), ("亿元", 1e8), ("万元", 1e4)):
        if abs(value) >= size:
            return f"{value / size:,.2f} {unit}"
    return f"{value:,.0f} 元"


def conclusion_label(conclusion: str | None) -> str:
    """结论代码转成卡片里的四种中文结论。"""
    return CONCLUSION_LABELS.get(str(conclusion), "无法判断")


def conclusion_note(conclusion: str | None, *, approved: bool = False) -> str | None:
    """结论行下面的临时提示：规则已批准时不出现；待审查时候选一句、回避一句。"""
    if approved:
        return None
    if conclusion == "candidate_buy_point":
        return CANDIDATE_REVIEW_NOTE
    if conclusion == "avoid":
        return AVOID_NOT_SELL_NOTE
    return None


def financial_period_text(annual_years: Any, interim_period: str | None) -> str:
    """卡片底部的财务报告期：最新年报 ＋ 最新季报，不写行情日、也不写快照 id。"""
    years = [int(year) for year in annual_years or ()]
    text = f"{max(years)} 年报" if years else "年报"
    return text + (f"＋{period_label(interim_period)}" if interim_period else "")


def plain_condition_label(text: str) -> str:
    """条款标签转成股东能读的中文，不改变条件含义。"""
    return str(text).replace("ROE", "净资产收益率")


__all__ = [
    "AVOID_NOT_SELL_NOTE",
    "CANDIDATE_REVIEW_NOTE",
    "CONCLUSION_LABELS",
    "POOL_LABELS",
    "conclusion_label",
    "conclusion_note",
    "financial_period_text",
    "money",
    "pct",
    "pct_number",
    "plain_condition_label",
    "scale",
]

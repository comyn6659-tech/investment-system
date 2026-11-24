"""卡片的数字与标签格式化：金额、百分比、结论与池名称、条件标签；只做显示，不改含义。"""

from __future__ import annotations

from typing import Any


ETF_REPLY = "系统不分析 ETF，可以问它跟踪的指数，例如沪深300。"

# 《大修目标.md》A1/A2 修好前的临时提示（batch10b §4）；批准切换新版估值后整段删除。
BANK_VALUATION_REVIEW_NOTE = "银行估值复核中，候选仅供参考，不要直接据此买入"
AVOID_REVIEW_NOTE = "估值规则复核中，'回避'不作为卖出依据"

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


def conclusion_label(conclusion: str | None) -> str:
    """结论代码转成卡片里的四种中文结论。"""
    return CONCLUSION_LABELS.get(str(conclusion), "无法判断")


def plain_condition_label(text: str) -> str:
    """条款标签转成股东能读的中文，不改变条件含义。"""
    return str(text).replace("ROE", "净资产收益率")


__all__ = [
    "AVOID_REVIEW_NOTE",
    "BANK_VALUATION_REVIEW_NOTE",
    "CONCLUSION_LABELS",
    "ETF_REPLY",
    "POOL_LABELS",
    "conclusion_label",
    "money",
    "pct",
    "pct_number",
    "plain_condition_label",
]

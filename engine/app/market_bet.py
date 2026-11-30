"""个股卡片的「市场在赌什么」一行与详情：按正式两层模型反解竞争优势期。

本模块只排文字，不算数；反推结果由 `engine/valuation/reverse.py` 给出。
"""

from __future__ import annotations

from typing import Any

from engine.app.formatting import money, pct, scale
from engine.valuation.reverse import MAX_YEARS, ImpliedCap

MARKET_BET_PREFIX = "市场在赌什么："


def market_bet_line(
    reverse: ImpliedCap | None, *, bank_without_inputs: bool = False,
    income_pool: bool = False,
) -> str:
    """「市场在赌什么」一行：按正式模型反解竞争优势期，只排算好的数。"""
    if bank_without_inputs:
        return f"{MARKET_BET_PREFIX}暂无银行估值输入，不给价值数字。"
    if reverse is None:
        return f"{MARKET_BET_PREFIX}数据不足，不计算。"
    if reverse.status == "roe_not_above_cost":
        if reverse.roe_ttm is not None:
            return (
                f"{MARKET_BET_PREFIX}最近 12 个月回报 {pct(reverse.roe_ttm)} 低于资金成本 "
                f"{pct(reverse.wacc)}，增长不创造价值，不计算。"
            )
        return (
            f"{MARKET_BET_PREFIX}起始回报 {pct(reverse.roic_start)} 低于资金成本 "
            f"{pct(reverse.wacc)}，增长不创造价值，不计算。"
        )
    if reverse.status == "below_zero_growth":
        return (
            f"{MARKET_BET_PREFIX}现价不高于零增长的盈利能力价值 "
            f"{money(reverse.value_zero)} 元：市场没有为增长付钱。"
        )
    if reverse.status == "over_model":
        return (
            f"{MARKET_BET_PREFIX}即使竞争优势期拉到 {MAX_YEARS} 年也到不了现价"
            f"（{money(reverse.value_at_max)} 元）：模型假设利润停在现在的水平，"
            "现价在赌利润恢复或长期高增长。"
        )
    if reverse.status != "computed" or reverse.years is None:
        return f"{MARKET_BET_PREFIX}{'；'.join(reverse.missing) or '数据不足'}，不计算。"
    roe_text = (
        f"近 10 年平均 ROE {pct(reverse.average_roe)}，股权成本 {pct(reverse.wacc)}"
        if reverse.average_roe is not None
        else f"股权成本 {pct(reverse.wacc)}"
    )
    if reverse.qualified_years is not None:
        streak = f"；它已连续 {reverse.qualified_years} 年 ROE ≥ 15%。"
    elif income_pool:
        streak = "。"
    else:
        streak = "（池外公司，没有连续达标记录）。"
    return (
        f"{MARKET_BET_PREFIX}按现价，相当于假设公司还能保持约 {reverse.years} 年高回报"
        f"（当前按 {reverse.current_years} 年算；{roe_text}）{streak}"
    )


def reverse_detail_lines(reverse: ImpliedCap | None) -> list[str]:
    """--detail：列出反推用到的每个数和出处。"""
    if reverse is None:
        return []
    lines = [f"- {MARKET_BET_PREFIX}（按正式两层模型反解竞争优势期）"]
    if reverse.missing:
        lines.append(f"  - 未计算原因：{'；'.join(reverse.missing)}")
    if reverse.nopat0 is not None:
        lines.append(
            f"  - 正常经营利润 {scale(reverse.nopat0)}"
            "＝min（最近财年 EBIT，最近 12 个月 EBIT）×（1 − 税率）"
        )
    if reverse.wacc is not None:
        lines.append(
            f"  - WACC {pct(reverse.wacc, 2)}；ROIC₀ {pct(reverse.roic_start, 2)}"
            f"；g₀ {pct(reverse.growth_start)}；终值增长 {pct(reverse.terminal_growth)}"
        )
    if reverse.current_years is not None:
        lines.append(f"  - 当前模型的竞争优势期 {reverse.current_years} 年")
    if reverse.value_zero is not None:
        lines.append(
            f"  - 现价 {money(reverse.price)} 元；不含增长的盈利能力价值 {money(reverse.value_zero)} 元"
        )
    if reverse.status == "computed" and reverse.years is not None:
        lines.append(
            f"  - 反解结果：竞争优势期约 {reverse.years} 年时，正式模型每股价值≈现价"
            f"（在 0–{MAX_YEARS} 年之间按整年二分搜索）"
        )
    elif reverse.status == "over_model":
        lines.append(
            f"  - 反解结果：{MAX_YEARS} 年时模型每股价值 {money(reverse.value_at_max)} 元仍低于现价"
        )
    if reverse.roe_rows:
        parts = "、".join(
            f"{year} 年 {pct(value)}" for year, value in reversed(reverse.roe_rows)
        )
        lines.append(f"  - 逐年 ROE（归母净利润 ÷ 归母净资产）：{parts}")
    if reverse.qualified_years is None:
        lines.append("  - 连续 ROE ≥ 15% 的年数：—（不在好公司池或稳定收息池，池子不记这一项）")
    else:
        lines.append(
            f"  - 连续 ROE ≥ 15% 的年数：{reverse.qualified_years} 年"
            f"（单年门槛 {pct(reverse.roe_threshold, 0)}，来自好公司池规则）"
        )
    return lines


__all__ = ["MARKET_BET_PREFIX", "market_bet_line", "reverse_detail_lines"]

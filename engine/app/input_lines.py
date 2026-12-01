"""个股卡片的四个输入行：正常经营利润、可用现金、起始回报、增长起点。

每行写出两个候选值和取了哪个，口径见个股政策 v2.0 修订 1；本模块只排文字，不算数。
"""

from __future__ import annotations

from typing import Any

from engine.app.formatting import conclusion_label, pct, scale
from engine.valuation.batch import period_label


def _missing_interim_text(inputs: dict[str, Any]) -> str:
    """缺最近 12 个月时的卡片说法：有本期、缺去年同期时如实写，不说「今年还没有定期报告」。"""
    period = inputs.get("interim_period")
    if period and inputs.get("interim_prior_missing"):
        return f"有 {period_label(period)}，缺去年同期，最近 12 个月只用年报"
    return "今年还没有定期报告"


def _nopat_line(record: dict[str, Any]) -> str:
    """正常经营利润：两个候选 EBIT、取了哪个，以及前 N 年实际税率／之后法定税率两段。"""
    inputs = record.get("inputs") or {}
    tax_block = (record.get("two_layer") or {}).get("tax") or {}
    ebit_fy, ebit_ttm = inputs.get("ebit_fy"), inputs.get("ebit_ttm")
    tax = inputs.get("tax_rate") or 0.0
    year = record.get("base_year") or inputs.get("base_year")
    label = f"{year} 年报 EBIT" if year else "最近财年 EBIT"
    if ebit_ttm is None:
        value = (ebit_fy or 0.0) * (1.0 - tax)
        head = (
            f"正常经营利润：{label} {scale(ebit_fy)}（{_missing_interim_text(inputs)}） "
            f"×（1 − 实际税率 {pct(tax)}）＝ {scale(value)}"
        )
    else:
        used = min(float(ebit_fy), float(ebit_ttm))
        head = (
            f"正常经营利润：min（{label} {scale(ebit_fy)}，"
            f"最近 12 个月 EBIT {scale(ebit_ttm)}）＝ {scale(used)} "
            f"×（1 − 实际税率 {pct(tax)}）＝ {scale(used * (1.0 - tax))}"
        )
    statutory = tax_block.get("statutory")
    years = tax_block.get("explicit_years")
    if statutory is None or years is None:
        return head
    return f"{head}（前 {int(years)} 年；之后法定 {pct(statutory, 0)}）"


def _cash_line(record: dict[str, Any]) -> str:
    """可用现金：期末现金及现金等价物 − 2% × 最近 12 个月营收（日期写年报日）。"""
    inputs = record.get("inputs") or {}
    cash = inputs.get("cash_equivalents")
    year = record.get("base_year") or inputs.get("base_year")
    date_text = f"（{int(year)}-12-31）" if year else ""
    if cash is None:
        return f"可用现金{date_text}：缺期末现金及现金等价物，按 0"
    share = float(inputs.get("cash_operating_share") or 0.0)
    revenue = inputs.get("revenue_ttm")
    required = share * float(revenue or 0.0)
    return (
        f"可用现金{date_text}：现金及现金等价物 {scale(cash)} − "
        f"{pct(share, 0)} × 营收 {scale(revenue)}（{scale(required)}）"
        f" ＝ {scale(inputs.get('available_cash'))}"
    )


def _roic_line(record: dict[str, Any]) -> str:
    """起始回报：近 5 年平均 ROE 与最近 12 个月 ROE 取低。"""
    inputs = record.get("inputs") or {}
    roe_5y, roe_ttm = inputs.get("roe_5y"), inputs.get("roe_ttm")
    if roe_5y is None and roe_ttm is None:
        return "起始回报：缺 ROE，按 0（增长不创造价值）"
    if roe_ttm is None:
        return (
            f"起始回报：近 5 年平均 ROE {pct(roe_5y, 2)}"
            f"（{_missing_interim_text(inputs)}，只用 5 年平均）"
        )
    if roe_5y is None:
        return f"起始回报：最近 12 个月 ROE {pct(roe_ttm, 2)}（缺 5 年平均）"
    return (
        f"起始回报：min（近 5 年平均 ROE {pct(roe_5y, 2)}，"
        f"最近 12 个月 {pct(roe_ttm, 2)}）＝ {pct(min(roe_5y, roe_ttm), 2)}"
    )


def _growth_line(record: dict[str, Any]) -> str:
    """增长起点：5 年复合增速与今年累计营收同比取低，限在 0–10%。"""
    inputs = record.get("inputs") or {}
    cagr, ytd = inputs.get("revenue_cagr5"), inputs.get("ytd_revenue_yoy")
    if cagr is None:
        return "增长起点：缺近 5 年营业收入，按 0"
    if ytd is None:
        used = min(0.10, max(0.0, float(cagr)))
        return (
            f"增长起点：5 年复合 {pct(cagr)}"
            f"（{_missing_interim_text(inputs)}，只用 5 年复合增速）→ {pct(used)}"
        )
    used = min(0.10, max(0.0, float(cagr)), max(0.0, float(ytd)))
    return (
        f"增长起点：min（5 年复合 {pct(cagr)}，今年累计营收同比 {pct(ytd)}）"
        f"→ {pct(used)}"
    )


def _cash_sensitivity_lines(record: dict[str, Any]) -> list[str]:
    """可用现金下面两行：现金按 0 时的结论；有经营占用时再列净占用。"""
    cash = record.get("cash_sensitivity") or {}
    zero = cash.get("zero_conclusion")
    if not zero:
        return []
    lines = [f"现金按 0 时，结论是 {conclusion_label(zero)}"]
    occupation = float(cash.get("operating_occupation") or 0.0)
    if occupation > 0:
        items = cash.get("items") or {}
        lines.append(
            f"应付 {scale(items.get('payables'))}、合同负债 "
            f"{scale(items.get('contract_liability'))}，净经营占用 {scale(occupation)}"
        )
    return lines


def input_lines(record: dict[str, Any]) -> list[str]:
    """卡片上的四个输入各一行：写出两个候选值和取了哪个。"""
    lines = [_nopat_line(record), _cash_line(record)]
    lines += _cash_sensitivity_lines(record)
    lines += [_roic_line(record), _growth_line(record)]
    return lines


__all__ = ["input_lines"]

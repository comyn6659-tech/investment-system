"""个股卡片的四个输入行：正常经营利润、可用现金、起始回报、增长起点。

每行写出两个候选值和取了哪个，口径见个股政策 v2.0；本模块只排文字，不算数。
"""

from __future__ import annotations

from typing import Any

from engine.app.formatting import pct, scale


def _nopat_line(record: dict[str, Any]) -> str:
    """正常经营利润：两个候选 EBIT 与取了哪个。"""
    inputs = record.get("inputs") or {}
    ebit_fy, ebit_ttm = inputs.get("ebit_fy"), inputs.get("ebit_ttm")
    tax = inputs.get("tax_rate") or 0.0
    year = record.get("base_year") or inputs.get("base_year")
    label = f"{year} 年报 EBIT" if year else "最近财年 EBIT"
    if ebit_ttm is None:
        value = (ebit_fy or 0.0) * (1.0 - tax)
        return (
            f"正常经营利润：{label} {scale(ebit_fy)}（今年还没有定期报告）"
            f"×（1 − 税率 {pct(tax)}）＝ {scale(value)}"
        )
    used = min(float(ebit_fy), float(ebit_ttm))
    return (
        f"正常经营利润：min（{label} {scale(ebit_fy)}，"
        f"最近 12 个月 EBIT {scale(ebit_ttm)}）＝ {scale(used)}"
        f" ×（1 − 税率 {pct(tax)}）＝ {scale(used * (1.0 - tax))}"
    )


def _cash_line(record: dict[str, Any]) -> str:
    """可用现金：货币资金减经营性占用（缺的科目按 0，缺了哪几项写在卡片「局限」）。"""
    inputs = record.get("inputs") or {}
    monetary = inputs.get("monetary_funds")
    if monetary is None:
        return "可用现金：缺货币资金，按 0"
    occupation = inputs.get("operating_occupation") or 0.0
    return (
        f"可用现金：货币资金 {scale(monetary)} − 经营性占用 {scale(occupation)}"
        f" ＝ {scale(inputs.get('available_cash'))}"
    )


def _roic_line(record: dict[str, Any]) -> str:
    """起始回报：近 5 年平均 ROE 与最近 12 个月 ROE 取低。"""
    inputs = record.get("inputs") or {}
    roe_5y, roe_ttm = inputs.get("roe_5y"), inputs.get("roe_ttm")
    if roe_5y is None and roe_ttm is None:
        return "起始回报：缺 ROE，按 0（增长不创造价值）"
    if roe_ttm is None:
        return f"起始回报：近 5 年平均 ROE {pct(roe_5y, 2)}（今年还没有定期报告，只用 5 年平均）"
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
        return f"增长起点：5 年复合 {pct(cagr)}（今年还没有累计数，只用 5 年复合增速）→ {pct(used)}"
    used = min(0.10, max(0.0, float(cagr)), max(0.0, float(ytd)))
    return (
        f"增长起点：min（5 年复合 {pct(cagr)}，今年累计营收同比 {pct(ytd)}）"
        f"→ {pct(used)}"
    )


def input_lines(record: dict[str, Any]) -> list[str]:
    """卡片上的四个输入各一行：写出两个候选值和取了哪个。"""
    return [
        _nopat_line(record), _cash_line(record), _roic_line(record), _growth_line(record),
    ]


__all__ = ["input_lines"]

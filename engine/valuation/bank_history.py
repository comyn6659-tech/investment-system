"""银行历史位置：读银行估值输入里的月末市净率与股息率序列，算分位。

市净率分位参与 v3.0 结论（低于 20% 算低位），股息率分位只展示；序列不足 5 年不给分位。
本模块只读固定表、只做描述性统计，不写账本。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from engine.pools.tables import read_table
from engine.valuation.bank_table import current_inputs
from engine.valuation.numbers import to_float

LOW_PERCENTILE = 20.0
HIGH_PERCENTILE = 80.0


@lru_cache(maxsize=1)
def _rows() -> dict[str, dict[str, Any]]:
    return {str(row["code"]).zfill(6): row for row in read_table(current_inputs())}


def position(code: str) -> dict[str, Any]:
    """一家银行的历史位置原始数；没有输入表行时 status=missing。"""
    row = _rows().get(str(code).zfill(6)) or {}
    if not row:
        return {"status": "missing", "months": 0, "pb_percentile": None, "dy_percentile": None}
    months = int(float(row["history_months"])) if row.get("history_months") not in (None, "") else 0
    return {
        "status": row.get("history_status") or "missing",
        "months": months,
        "start": row.get("history_start"),
        "end": row.get("history_end"),
        "pb_current": to_float(row.get("pb_current")),
        "pb_percentile": to_float(row.get("pb_percentile")),
        "dy_current": to_float(row.get("dy_current")),
        "dy_percentile": to_float(row.get("dy_percentile")),
    }


def window_text(item: dict[str, Any]) -> str:
    """分位窗口的写法：起始年与实际月数（如「2018 年以来（106 个月）」）。

    东方财富序列实际只有 2018-01 起 106 个月，不能写「近 10 年」。
    """
    start = str(item.get("start") or "")
    months = int(item.get("months") or 0)
    if not start or not months:
        return "可得月末序列"
    return f"{start[:4]} 年以来（{months} 个月）"


def percentile_line(item: dict[str, Any]) -> str:
    """卡片上的一行分位：市净率分位参与结论、股息率分位只展示；没有序列时写明原因。"""
    if item["status"] == "ok" and item["pb_percentile"] is not None:
        dy = item["dy_percentile"]
        dy_text = f"，股息率 {dy:.1f}% 分位（只展示）" if dy is not None else ""
        return (
            f"市净率处于 {window_text(item)}{item['pb_percentile']:.1f}% 分位"
            f"（低于 {LOW_PERCENTILE:.0f}% 为低位、高于 {HIGH_PERCENTILE:.0f}% 为高位）{dy_text}"
            f"；序列 {item['start'] or '—'}–{item['end'] or '—'}，{item['months']} 个月月末"
        )
    if item["status"] == "insufficient":
        return f"分位：可用月末序列 {item['months']} 个月，不足 5 年，未计算分位（不给结论）"
    return "分位：暂无可用历史估值序列（不给结论）"


__all__ = [
    "HIGH_PERCENTILE", "LOW_PERCENTILE", "percentile_line", "position", "window_text",
]

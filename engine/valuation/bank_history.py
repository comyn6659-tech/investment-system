"""银行历史位置：读银行估值输入里的近 10 年月末市净率与股息率序列，算分位并排一行说明。

本模块只读固定表、只做描述性统计，不给买点、不参与结论、不写账本。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from engine.pools.tables import read_table
from engine.valuation.bank import current_inputs
from engine.valuation.numbers import to_float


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


def one_line(code: str) -> str:
    """卡片上的一行历史位置；序列不足或没有序列时写明原因，不补数。"""
    item = position(code)
    if item["status"] == "ok" and item["pb_percentile"] is not None and item["dy_percentile"] is not None:
        return (
            f"历史位置：市净率处于近 10 年 {item['pb_percentile']:.0f}% 分位，"
            f"股息率处于 {item['dy_percentile']:.0f}% 分位"
            f"（历史分位用东方财富市场市净率与分红数据，可用 {item['months']} 个月月末序列；"
            "市场市净率与卡片普通股口径可能略有差异，未做换算，只作描述，不给买点）。"
        )
    if item["status"] == "insufficient":
        return f"历史位置：可用月末序列 {item['months']} 个月，不足 5 年，未计算分位。"
    return "历史位置：暂无可用历史估值序列。"


__all__ = ["one_line", "position"]

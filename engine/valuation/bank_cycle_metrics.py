"""银行周期表里只取「最近年报 ROE」：PB-ROE 用它做分子，不做任何正常化。

银行 v3.0 只保留这一项；损失率、末日 ROE、PPOP 等随损失率正常化与压力情景一起删掉。
"""

from __future__ import annotations

import csv
import gzip
from functools import lru_cache
from pathlib import Path
from typing import Any

from engine.pools.tables import read_table

ROOT = Path(__file__).resolve().parent.parent.parent
CYCLE_TABLE = ROOT / "data" / "bank-pool" / "credit-cycle.csv.gz"


def _percent(value: Any) -> float | None:
    """周期表里以百分数存的比率（加权 ROE，如 9.15 表示 9.15%）换成小数。"""
    if value in (None, ""):
        return None
    try:
        return float(value) / 100.0
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=1)
def _rows() -> dict[str, list[dict[str, str]]]:
    grouped: dict[str, list[dict[str, str]]] = {}
    for row in read_table(CYCLE_TABLE):
        grouped.setdefault(str(row["code"]).zfill(6), []).append(row)
    return {
        code: sorted(rows, key=lambda item: int(item["fiscal_year"]))
        for code, rows in grouped.items()
    }


def latest_reported_roe(code: str) -> tuple[float | None, int | None]:
    """最近年报的加权平均净资产收益率（原值）与年份；缺数据时返回 (None, None)。"""
    rows = _rows().get(str(code).zfill(6)) or []
    if not rows:
        return None, None
    latest = rows[-1]
    return _percent(latest.get("weighted_roe")), int(latest["fiscal_year"])


__all__ = ["CYCLE_TABLE", "latest_reported_roe"]

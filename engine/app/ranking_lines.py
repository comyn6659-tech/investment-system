"""排行行的共用渲染：按类型分组、分行渲染与「距买点线最近」一段；池排行与银行排行共用。"""

from __future__ import annotations

from typing import Any, Callable

from engine.app.company_type import ordered_types
from engine.app.formatting import conclusion_label, money, pct_number


def grouped_ranking_lines(rows, *, limit, render: Callable[[dict], str]) -> list[str]:
    """按类型分组显示，组内保持传入顺序（距买点线升序）。"""
    selected = rows if limit is None else rows[:limit]
    lines: list[str] = []
    for company_type in ordered_types([row["type"] for row in selected]):
        group = [row for row in selected if row["type"] == company_type]
        lines.append(f"【{company_type}】（{len(group)} 家）")
        lines.extend(render(row) for row in group)
    return lines


def distance_line(row: dict[str, Any]) -> str:
    """「现价｜买点线｜距买点线｜结论」一行。"""
    return (
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
        f"｜买点线 {money(row['entry'])}｜{pct_number(row['distance'])}"
        f"｜{conclusion_label(row['conclusion'])}"
    )


def closest_block(rows: list[dict[str, Any]], *, detail: bool) -> list[str]:
    """「距买点线最近（尚未到买点）」一段；没有可列的行时返回空列表。"""
    closest = [
        row for row in rows if row["conclusion"] != "candidate_buy_point"
    ][: (20 if detail else 5)]
    if not closest:
        return []
    return ["", "距买点线最近（尚未到买点）："] + grouped_ranking_lines(
        closest, limit=None, render=distance_line
    )


__all__ = ["closest_block", "distance_line", "grouped_ranking_lines"]

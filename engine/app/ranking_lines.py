"""排行行的共用渲染：按类型分组、候选分段（非临界／深折扣／临界）与「距买点线最近」一段。"""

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


DEEP_DISCOUNT_PCT = -30.0
DEEP_DISCOUNT_MARK = "折扣异常深，先查数据口径"
DEFAULT_NONCRITICAL_LIMIT = 10
DEFAULT_CRITICAL_LIMIT = 5


def _is_critical(row: dict[str, Any]) -> bool:
    return bool((row.get("critical") or {}).get("items"))


def candidate_section(
    rows: list[dict[str, Any]], *, detail: bool, render: Callable[[dict], str],
    noncritical_limit: int = DEFAULT_NONCRITICAL_LIMIT,
    critical_limit: int = DEFAULT_CRITICAL_LIMIT,
) -> tuple[list[str], int]:
    """候选买点分两段：非临界在前（深折扣排在非临界之后并标口径），临界另列在最后。

    返回（行列表, 实际列出家数）；detail 时列出全部。
    """
    normal: list[dict[str, Any]] = []
    deep: list[dict[str, Any]] = []
    critical: list[dict[str, Any]] = []
    for row in rows:
        if _is_critical(row):
            critical.append(row)
        elif row.get("distance") is not None and float(row["distance"]) <= DEEP_DISCOUNT_PCT:
            deep.append(row)
        else:
            normal.append(row)
    lines: list[str] = []
    shown = 0
    ordered = normal + deep
    if ordered:
        picked = ordered if detail else ordered[:noncritical_limit]
        more = "" if len(picked) == len(ordered) else f"，列前 {len(picked)} 家"
        lines.append(f"候选买点（非临界 {len(ordered)} 家{more}）：")
        for row in picked:
            line = render(row)
            if any(row is item for item in deep):
                line += f"｜{DEEP_DISCOUNT_MARK}"
            lines.append(line)
            shown += 1
    if critical:
        picked = critical if detail else critical[:critical_limit]
        more = "" if len(picked) == len(critical) else f"，列前 {len(picked)} 家"
        lines.append(f"候选买点（临界 {len(critical)} 家{more}）——结论会随敏感度变化：")
        for row in picked:
            items = "；".join((row.get("critical") or {}).get("items") or [])
            lines.append(render(row) + f"｜临界：{items}")
            shown += 1
    return lines, shown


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


__all__ = [
    "DEEP_DISCOUNT_MARK", "DEEP_DISCOUNT_PCT", "candidate_section",
    "closest_block", "distance_line", "grouped_ranking_lines",
]

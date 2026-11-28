"""银行排行：按现价距买点线排序（银行专用估值 v2.3，待独立审查）。"""

from __future__ import annotations

from typing import Any

from engine.app.bank_data import bank_ownership
from engine.app.company_type import TYPE_BANK
from engine.app.formatting import CANDIDATE_REVIEW_NOTE, money, pct_number
from engine.app.plain import cycle_text
from engine.app.ranking_lines import candidate_section, closest_block, grouped_ranking_lines
from engine.valuation.bank import valuation_for as bank_valuation_for

FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")
POLICY_STATUS_TEXT = "待独立审查"


def _formal_row(service, code: str) -> dict[str, Any] | None:
    quote = service.market.quote_for(code)
    valuation = bank_valuation_for(
        code, price=quote.get("price"), price_date=quote.get("price_date"),
        analysis_date=service.analysis_date,
    )
    if valuation is None or valuation.get("conclusion") not in FORMAL_CONCLUSIONS:
        return None
    threshold = valuation.get("threshold_price")
    price = valuation.get("price")
    distance = (
        (float(price) / float(threshold) - 1.0) * 100.0
        if price is not None and threshold is not None and threshold > 0
        else None
    )
    return {
        "code": code,
        "name": valuation["name"],
        "price": price,
        "price_date": valuation.get("price_date"),
        "entry": threshold,
        "distance": distance,
        "conclusion": valuation["conclusion"],
        "values": valuation.get("values") or {},
        "type": TYPE_BANK,
        "industry": "银行",
        "ownership": bank_ownership(service, code) or "未标记",
        "cycle": cycle_text("bank"),
        "critical": valuation.get("critical") or {},
    }


def bank_ranking_rows(service) -> list[dict[str, Any]]:
    """银行池逐家一行：只排有正式结论（候选买点/等待/回避）的银行。"""
    rows = [row for code in sorted(service.pool_sets["bank"]) if (row := _formal_row(service, code))]
    rows.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0.0))
    return rows


def _candidate_render(row: dict[str, Any]) -> str:
    return (
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
        f"｜买点线 {money(row['entry'])}｜距买点线 {pct_number(row['distance'])}"
    )


def bank_pool_ranking(service, *, detail: bool = False) -> dict[str, Any]:
    rows = bank_ranking_rows(service)
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    blocks, shown = candidate_section(candidates, detail=detail, render=_candidate_render)
    headline = (
        f"**结论：银行池有 {len(candidates)} 个候选买点（共 {len(candidates)} 家，列 {shown} 家）**"
        if candidates
        else "**结论：银行池当前没有候选买点**"
    ) + " — 按银行专用估值的现价距买点线排序。"
    price_dates = sorted({row["price_date"] for row in rows if row.get("price_date")})
    data_date = price_dates[-1] if price_dates else service.analysis_date.isoformat()
    lines = [
        headline,
        CANDIDATE_REVIEW_NOTE,
        "",
        *(blocks or ["银行池当前没有同时满足安全边际与悲观价值约束的标的。"]),
        *closest_block(rows, detail=detail),
        "",
        "入池不等于买入：银行池只说明通过质量筛选，不代表现在便宜。",
        "说明：排序只按「现价距买点线」，不代表公司质量或收益预期；无法判断的标的不参与排行。",
        f"来源与日期：价格 腾讯财经（{data_date}）；银行专用估值政策 v2.3（{POLICY_STATUS_TEXT}）。",
        "不构成投资建议。",
    ]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "pool": "bank",
            "count": len(rows),
            "candidates": candidates,
            "ranking": rows,
            "bank_ranking": rows,
            "data_date": data_date,
        },
    }


__all__ = ["bank_pool_ranking", "bank_ranking_rows"]

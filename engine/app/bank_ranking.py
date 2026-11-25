"""银行排行：银行池按现价距买点线排序，只排银行专用估值给出正式结论的行。"""

from __future__ import annotations

from typing import Any

from engine.app.bank_cards import bank_ownership
from engine.app.company_type import TYPE_BANK
from engine.app.formatting import BANK_VALUATION_REVIEW_NOTE, money, pct_number
from engine.app.plain import cycle_text
from engine.app.ranking_lines import closest_block, grouped_ranking_lines
from engine.valuation.bank import valuation_for as bank_valuation_for

FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")


def bank_ranking_rows(service) -> list[dict[str, Any]]:
    rows = []
    for code in sorted(service.pool_sets["bank"]):
        quote = service.market.quote_for(code)
        valuation = bank_valuation_for(
            code, price=quote.get("price"), price_date=quote.get("price_date")
        )
        if valuation is None or valuation.get("conclusion") not in FORMAL_CONCLUSIONS:
            continue
        threshold = valuation.get("threshold_price")
        price = valuation.get("price")
        # 正常化 ROE ≤ k 时悲观价值可能为负；负的买点线无法用百分比表示距买点线。
        distance = (
            (float(price) / float(threshold) - 1.0) * 100.0
            if price is not None and threshold is not None and threshold > 0
            else None
        )
        rows.append(
            {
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
            }
        )
    rows.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0.0))
    return rows


def _candidate_lines(candidates: list[dict[str, Any]]) -> list[str]:
    if not candidates:
        return ["银行池当前没有同时满足安全边际与悲观价值约束的标的。"]
    return ["候选买点（现价不高于买点线＝悲观价值）："] + grouped_ranking_lines(
        candidates,
        limit=None,
        render=lambda row: (
            f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
            f"｜买点线 {money(row['entry'])}｜距买点线 {pct_number(row['distance'])}"
            f"｜{BANK_VALUATION_REVIEW_NOTE}"
        ),
    )


def bank_pool_ranking(service, *, detail: bool = False) -> dict[str, Any]:
    rows = bank_ranking_rows(service)
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    lines = [
        f"**结论：银行池{'有 ' + str(len(candidates)) + ' 个候选买点' if candidates else '当前没有候选买点'}**"
        " — 按银行专用估值的现价距买点线排序。",
        "",
    ]
    lines += _candidate_lines(candidates)
    lines += closest_block(rows, detail=detail)
    price_dates = sorted({row["price_date"] for row in rows if row.get("price_date")})
    data_date = price_dates[-1] if price_dates else service.analysis_date.isoformat()
    lines += [
        "",
        "入池不等于买入：银行池只说明通过质量筛选，不代表现在便宜。",
        "说明：排序只按「现价距买点线」，不代表公司质量或收益预期；无法判断的标的不参与排行。",
        f"来源与日期：价格 腾讯财经（{data_date}）；银行专用估值政策 v2.2（2026-11-25 起用；股东决定直接替换，AI 审查后确认）。",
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

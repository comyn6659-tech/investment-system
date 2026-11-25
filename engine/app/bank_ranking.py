"""银行排行：政策已批准时按现价距买点线排序；草案未批准时只列报表事实，不排行、不给价值。"""

from __future__ import annotations

from typing import Any

from engine.app.bank_cards import (
    BANK_PENDING_CONCLUSION,
    BANK_PENDING_NOTE,
)
from engine.app.bank_data import bank_basics, bank_inputs, bank_ownership
from engine.app.company_type import TYPE_BANK
from engine.app.formatting import BANK_VALUATION_REVIEW_NOTE, money, pct, pct_number
from engine.app.plain import cycle_text
from engine.app.ranking_lines import closest_block, grouped_ranking_lines
from engine.ledger.records import bank_formal_enabled
from engine.valuation.bank import valuation_for as bank_valuation_for

FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")
POLICY_APPROVED_TEXT = "已批准"
FACT_FIELDS = ("市净率", "净资产收益率", "不良率", "拨备覆盖率", "核心一级", "股息率")


def _name_for(service, code: str, inputs: dict | None) -> str:
    return str((inputs or {}).get("name") or service.market.batch.name_for(code) or code)


def _fact_row(service, code: str, inputs: dict | None) -> dict[str, Any]:
    """一家银行的报表事实：价格、市净率、ROE、不良率、拨备覆盖率、核心一级、股息率。"""
    basics = bank_basics(service, code, inputs, True)
    return {
        "code": code,
        "name": _name_for(service, code, inputs),
        "price": basics["price"],
        "price_date": basics["price_date"],
        "conclusion": "undetermined",
        "type": TYPE_BANK,
        "industry": "银行",
        "ownership": basics["ownership"],
        "cycle": cycle_text("bank"),
        "pb": basics["pb"],
        "dividend_yield": basics["dividend_yield"],
        "roe": basics["roe"],
        "npl": basics["npl"],
        "provision": basics["provision"],
        "cet1": basics["cet1"],
    }


def _formal_row(service, code: str) -> dict[str, Any] | None:
    quote = service.market.quote_for(code)
    valuation = bank_valuation_for(
        code, price=quote.get("price"), price_date=quote.get("price_date")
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
    }


def bank_ranking_rows(service) -> list[dict[str, Any]]:
    """银行池逐家一行：政策未批准时只返回报表事实，不含任何 v2.2 价值字段。"""
    if not bank_formal_enabled():
        inputs_map = bank_inputs(service)
        return [
            _fact_row(service, code, inputs_map.get(code))
            for code in sorted(service.pool_sets["bank"])
        ]
    rows = [row for code in sorted(service.pool_sets["bank"]) if (row := _formal_row(service, code))]
    rows.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0.0))
    return rows


def _point(value: Any) -> str:
    """已经是百分数的数值（不良率等）按两位小数显示；缺失写「—」。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):.2f}%"
    except (TypeError, ValueError):
        return str(value)


def _times(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.2f} 倍"
    except (TypeError, ValueError):
        return str(value)


def fact_line(row: dict[str, Any]) -> str:
    """报表事实一行；缺的字段写「—」。比率中 ROE、股息率是小数口径，其余已是百分数。"""
    return (
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
        f"｜市净率 {_times(row.get('pb'))}"
        f"｜净资产收益率 {pct(row.get('roe'))}"
        f"｜不良率 {_point(row.get('npl'))}"
        f"｜拨备覆盖率 {_point(row.get('provision'))}"
        f"｜核心一级 {_point(row.get('cet1'))}"
        f"｜股息率 {pct(row.get('dividend_yield'))}"
    )


def _fact_lines(rows: list[dict[str, Any]]) -> list[str]:
    return ["银行池报表事实："] + [fact_line(row) for row in rows]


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
    formal = bank_formal_enabled()
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    if formal:
        headline = (
            f"**结论：银行池{'有 ' + str(len(candidates)) + ' 个候选买点' if candidates else '当前没有候选买点'}**"
            " — 按银行专用估值的现价距买点线排序。"
        )
        body = _candidate_lines(candidates) + closest_block(rows, detail=detail)
        source = (
            f"来源与日期：价格 腾讯财经；银行专用估值政策 v2.2（{POLICY_APPROVED_TEXT}）。"
        )
    else:
        headline = f"**结论：{BANK_PENDING_CONCLUSION}** — 银行池只列报表事实，暂不做买点排行。"
        body = _fact_lines(rows)
        source = f"来源与日期：价格 腾讯财经；财务 东方财富 2025 年报 / 2026 三季报。{BANK_PENDING_NOTE}"
    price_dates = sorted({row["price_date"] for row in rows if row.get("price_date")})
    data_date = price_dates[-1] if price_dates else service.analysis_date.isoformat()
    lines = [headline, "", *body, ""]
    lines += [
        "入池不等于买入：银行池只说明通过质量筛选，不代表现在便宜。",
        "说明：排序只按「现价距买点线」，不代表公司质量或收益预期；无法判断的标的不参与排行。"
        if formal else "说明：银行估值重做中，暂不显示价值、买点线、敏感度与结论；报表事实只作描述。",
        source,
        "不构成投资建议。",
    ]
    data: dict[str, Any] = {
        "pool": "bank",
        "count": len(rows),
        "candidates": candidates,
        "ranking": rows,
        "bank_ranking": rows,
        "data_date": data_date,
    }
    if not formal:
        data["conclusion"] = "undetermined"
        data["pending"] = BANK_PENDING_CONCLUSION
    return {"markdown": "\n".join(lines), "data": data}


__all__ = ["bank_pool_ranking", "bank_ranking_rows", "fact_line"]

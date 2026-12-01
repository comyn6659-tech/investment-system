"""银行排行：按市净率历史分位从低到高（v3.0 修订 1，PB-ROE 理论价不参与排行）。

银行只排有正式结论的池内银行；排序只说明「处在自己历史的什么位置」，
不是买点线，也不代表公司质量。
"""

from __future__ import annotations

from typing import Any

from engine.app.bank_cards import policy_texts
from engine.app.bank_data import bank_ownership
from engine.app.company_type import TYPE_BANK
from engine.app.formatting import conclusion_label, conclusion_note, money
from engine.app.plain import cycle_text
from engine.valuation import bank_history
from engine.valuation.bank import FORMAL_CONCLUSIONS, valuation_for as bank_valuation_for


def _formal_row(service, code: str) -> dict[str, Any] | None:
    quote = service.market.quote_for(code)
    valuation = bank_valuation_for(
        code, price=quote.get("price"), price_date=quote.get("price_date"),
        analysis_date=service.analysis_date,
    )
    if valuation is None or valuation.get("conclusion") not in FORMAL_CONCLUSIONS:
        return None
    return {
        "code": code,
        "name": valuation["name"],
        "price": valuation.get("price"),
        "price_date": valuation.get("price_date"),
        "report_date": valuation.get("report_date"),
        "roe_year": valuation.get("roe_year"),
        "history_end": valuation.get("history_end"),
        "history_months": valuation.get("history_months"),
        "percentile_window": bank_history.window_text(valuation.get("history") or {}),
        "pb": valuation.get("pb"),
        "pb_percentile": valuation.get("pb_percentile"),
        "conclusion": valuation["conclusion"],
        "type": TYPE_BANK,
        "industry": "银行",
        "ownership": bank_ownership(service, code) or "未标记",
        "cycle": cycle_text("bank"),
        "critical": valuation.get("critical") or {},
    }


def bank_ranking_rows(service) -> list[dict[str, Any]]:
    """银行池逐家一行：只排有正式结论的银行，市净率分位低的在前。"""
    rows = [row for code in sorted(service.pool_sets["bank"]) if (row := _formal_row(service, code))]
    rows.sort(key=lambda item: (
        item["pb_percentile"] is None, item["pb_percentile"] or 0.0,
    ))
    return rows


def _bank_line(row: dict[str, Any]) -> str:
    pb = f"｜市净率 {row['pb']:.2f} 倍" if row.get("pb") is not None else ""
    percentile = (
        f"｜{row['percentile_window']}{row['pb_percentile']:.1f}% 分位"
        if row["pb_percentile"] is not None else "｜分位 —"
    )
    critical = (row.get("critical") or {}).get("items") or []
    return (
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
        f"（{row.get('price_date') or '日期未知'}）{pb}{percentile}"
        f"｜{conclusion_label(row['conclusion'])}"
        + (f"｜临界：{'；'.join(critical)}" if critical else "")
    )


def _joined(values: set[str], suffix: str = "") -> str:
    """把各行日期去重后排成一行；没有就写「—」。"""
    return "、".join(f"{value}{suffix}" for value in sorted(values)) if values else "—"


def _source_line(rows: list[dict[str, Any]], data_date: str) -> str:
    """排行底部与银行卡片同一写法：净资产报告期、ROE 年报年份、行情日、分位截止月各写各的。"""
    report_dates = {str(row["report_date"]) for row in rows if row.get("report_date")}
    roe_years = {str(row["roe_year"]) for row in rows if row.get("roe_year")}
    history_ends = {str(row["history_end"]) for row in rows if row.get("history_end")}
    return (
        f"来源与日期：每股净资产 {_joined(report_dates)}｜ROE {_joined(roe_years, ' 年报')}｜"
        f"行情 腾讯财经 {data_date}｜分位序列截至 {_joined(history_ends)}；"
        f"银行专用估值政策 v3.0（{policy_texts()[0]}）。"
    )


def _candidate_lines(rows: list[dict[str, Any]]) -> tuple[list[str], int]:
    """候选分两段：非临界在前、临界另列在最后；候选全部列出，不截断。"""
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    normal = [row for row in candidates if not (row.get("critical") or {}).get("items")]
    critical = [row for row in candidates if (row.get("critical") or {}).get("items")]
    lines: list[str] = []
    for title, group in (("候选买点", normal), ("候选买点（临界）", critical)):
        if not group:
            continue
        lines.append(f"{title}（{len(group)} 家）：")
        lines += [_bank_line(row) for row in group]
    return lines, len(candidates)


def bank_pool_ranking(service, *, detail: bool = False) -> dict[str, Any]:
    rows = bank_ranking_rows(service)
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    blocks, shown = _candidate_lines(rows)
    headline = (
        f"**结论：银行池有 {len(candidates)} 个候选买点（共 {len(candidates)} 家，列 {shown} 家）**"
        if candidates
        else "**结论：银行池当前没有候选买点**"
    ) + " — 候选只看一条：市净率分位低于 20%（处在自己历史低位）。"
    price_dates = sorted({row["price_date"] for row in rows if row.get("price_date")})
    data_date = price_dates[-1] if price_dates else service.analysis_date.isoformat()
    others = [row for row in rows if row["conclusion"] != "candidate_buy_point"]
    other_lines = (
        ["", f"其余银行（按分位从低到高，共 {len(others)} 家）："]
        + [_bank_line(row) for row in others]
    ) if others else []
    note = conclusion_note("candidate_buy_point", approved=policy_texts()[0] == "已批准")
    lines = [
        headline,
        *([note] if note else []),
        "",
        *(blocks or ["银行池当前没有市净率分位低于 20% 的标的。"]),
        *other_lines,
        "",
        "入池不等于买入：银行池只说明通过质量筛选，不代表现在便宜。",
        "说明：排序只按市净率分位，不代表公司质量或收益预期；无法判断的标的不参与排行。"
        "分位只说明「比自己过去便宜」，银行市净率长期下行。",
        _source_line(rows, data_date),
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

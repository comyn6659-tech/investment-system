"""池名单与排行：入池、出池、按类型分组的排行与评分表。"""

from __future__ import annotations

import json
from typing import Any

from engine.app.bank_ranking import bank_pool_ranking, bank_ranking_rows
from engine.app.cards import out_of_scope_card
from engine.app.company_type import classify as classify_company_type
from engine.app.formatting import (
    CANDIDATE_REVIEW_NOTE,
    POOL_LABELS,
    financial_period_text,
    money,
    pct,
    pct_number,
)
from engine.app.intent import Intent
from engine.app.paths import BANK_REPORT, INCOME_REPORT, QUALITY_REPORT
from engine.app.ranking_lines import candidate_section, closest_block, grouped_ranking_lines
from engine.app.resolve import Target
from engine.app.stock_cards import company_result, evaluate_stock

POOL_TEXT = {"all": "两个池（去重、非银行）", "quality": "好公司池", "income": "稳定收息池"}


def _policy_source_text(service) -> str:
    """排行卡的来源行：政策标识与批准状态都从政策文件读，不在卡片里另写一份。"""
    policy = service.policy
    return f"政策 {policy.policy_id}（{policy.approval_label}）"


def _finance_period_text(service) -> str:
    """总览底部的财务报告期：与个股卡片同一写法（最新年报＋最新季报，不写快照日期）。"""
    batch = service.market.batch
    years = [int(str(period)[:4]) for period in batch.report_periods if str(period)[5:7] == "12"]
    return financial_period_text(years, batch.latest_interim_period())


def pool_codes(service, pool: str | None) -> list[str]:
    if pool == "quality":
        return sorted(service.pool_sets["quality"] - service.pool_sets["bank"])
    if pool == "income":
        return sorted(service.pool_sets["income"] - service.pool_sets["bank"])
    return sorted((service.pool_sets["quality"] | service.pool_sets["income"]) - service.pool_sets["bank"])


def _equity_ranking_rows(service, codes: list[str]) -> list[dict[str, Any]]:
    """逐家重算，只留正式结论且状态完整、等级 A/B 的行，按距买点线升序。"""
    rows = []
    for code in codes:
        result = evaluate_stock(service, code)
        block = result["block"]
        conclusion = block.get("conclusion")
        if conclusion not in ("candidate_buy_point", "wait", "avoid"):
            continue
        if (result["record"].get("grade") or {}).get("grade") not in ("A", "B"):
            continue
        if result["record"].get("status") != "complete":
            continue
        distance = block.get("distance_to_candidate_pct")
        if distance is None:
            continue
        rows.append(
            {
                "code": code,
                "name": result["name"],
                "price": result["price"],
                "price_date": result["price_date"],
                "entry": (block.get("candidate_entry_price") or {}).get("value"),
                "distance": distance,
                "conclusion": conclusion,
                "grade": (result["record"].get("grade") or {}).get("grade"),
                "pools": result["pools"],
                "binding": (block.get("binding_condition") or {}).get("label"),
                "type": classify_company_type(code, service.pool_sets),
                "industry": result.get("industry"),
                "ownership": result.get("ownership"),
                "cycle": result.get("cycle_label"),
                "critical": result["record"].get("critical") or {},
            }
        )
    rows.sort(key=lambda item: item["distance"])
    return rows


def _candidate_render(row: dict[str, Any]) -> str:
    return (
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
        f"｜买点线 {money(row['entry'])}｜距买点线 {pct_number(row['distance'])}"
        f"｜等级 {row['grade']}"
    )


def _bank_render(row: dict[str, Any]) -> str:
    ratio = row["price"] / row["theory"] if row.get("theory") else None
    return (
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
        f"｜PB-ROE 理论价 {money(row.get('theory'))} 元"
        f"｜现价/理论价 {ratio:.2f}｜市净率分位 "
        f"{row['pb_percentile']:.1f}%｜候选买点"
        if ratio is not None and row.get("pb_percentile") is not None else
        f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元｜候选买点"
    )


def _bank_section(bank_rows: list[dict[str, Any]], *, detail: bool) -> list[str]:
    """买点总览里的银行部分：银行专用估值单独一段，不与个股混排；默认列前 3 家。"""
    bank_candidates = [row for row in bank_rows if row["conclusion"] == "candidate_buy_point"]
    lines = ["", "银行部分（PB-ROE 理论价 ＋ 市净率分位）"]
    if not bank_candidates:
        lines.append("银行池当前没有候选买点。")
        return lines
    blocks, shown = candidate_section(
        bank_candidates, detail=detail, render=_bank_render,
        noncritical_limit=3, critical_limit=3,
    )
    lines[0] += f"：银行候选买点共 {len(bank_candidates)} 家，列 {shown} 家"
    return lines + blocks


def _candidate_title(count: int, shown: int) -> str:
    if not count:
        return "**结论：当前没有候选买点**"
    return f"**结论：有 {count} 个候选买点（共 {count} 家，列 {shown} 家）**"


def ranking(service, intent: Intent, *, detail: bool = False) -> dict[str, Any]:
    pool = intent.pool or "all"
    if pool == "bank":
        return bank_pool_ranking(service, detail=detail)
    codes = pool_codes(service, pool)
    rows = _equity_ranking_rows(service, codes)
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    price_dates = sorted({row["price_date"] for row in rows if row["price_date"]})
    data_date = price_dates[-1] if price_dates else service.analysis_date.isoformat()
    blocks, shown = candidate_section(candidates, detail=detail, render=_candidate_render)
    lines = [
        _candidate_title(len(candidates), shown)
        + f" — 基于 {data_date} 行情，对{POOL_TEXT.get(pool, POOL_TEXT['all'])} {len(codes)} 家重算；"
        "只列状态完整、等级 A/B 的正式结论。",
        CANDIDATE_REVIEW_NOTE,
        "",
    ]
    lines += blocks or ["当前没有现价不高于买点线的标的。"]
    lines += closest_block(rows, detail=detail)
    bank_rows: list[dict[str, Any]] = []
    if pool == "all":
        bank_rows = bank_ranking_rows(service)
        lines += _bank_section(bank_rows, detail=detail)
    lines += [
        "",
        "入池不等于买入：池名单只说明历史公开数据满足规则，不代表现在值得买。",
        "说明：排序只按「现价距买点线」，不代表公司质量或收益预期；无法判断的标的不参与排行。",
        f"来源与日期：财务：{_finance_period_text(service)}（东方财富）｜"
        f"行情 腾讯财经 {data_date}；{_policy_source_text(service)}。",
        "不构成投资建议。",
    ]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "pool": pool,
            "count": len(codes),
            "candidates": candidates,
            "ranking": rows,
            "bank_ranking": bank_rows,
            "data_date": data_date,
        },
    }


def _pool_sections(
    service, pool: str, ownership: str | None
) -> list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]]:
    """三池名单分节：池名、规则版本、报告原文、筛过的入池行。"""
    quality = json.loads(QUALITY_REPORT.read_text(encoding="utf-8"))
    income = json.loads(INCOME_REPORT.read_text(encoding="utf-8"))
    bank = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
    sections = []
    if pool in ("quality", "all"):
        rows = [
            row
            for row in quality["in_pool"]
            if str(row.get("code")).zfill(6) in service.pool_sets["quality"]
        ]
        if ownership:
            rows = [row for row in rows if ownership in str(row.get("ownership") or "")]
        sections.append(("好公司池", "quality-pool-v1.2", quality, rows))
    if pool in ("income", "all"):
        rows = [
            row
            for row in income["in_pool"]
            if str(row.get("code")).zfill(6) in service.pool_sets["income"]
        ]
        if ownership:
            rows = [row for row in rows if ownership in str(row.get("ownership") or "")]
        sections.append(("稳定收息池", "income-pool-v1", income, rows))
    if pool in ("bank", "all"):
        rows = [
            row
            for row in bank["in_pool"]
            if str(row.get("code")).zfill(6) in service.pool_sets["bank"]
        ]
        sections.append(("银行池", "bank-pool-v1", bank, rows))
    return sections


def _pool_headline(
    sections: list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]],
    ownership: str | None,
    total: int,
) -> list[str]:
    headline = (
        f"**结论：{sections[0][0]}共 {total} 家**"
        if len(sections) == 1
        else f"**结论：三池名单共 {total} 家**"
    )
    return [
        headline
        + f"{'（所有制筛选：' + ownership + '）' if ownership else ''}"
        + " — 名单来自已批准规则与固定快照，不构成买入建议。",
        "",
    ]


def _pool_section_lines(
    name: str,
    policy_id: str,
    report: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    ownership: str | None,
    detail: bool,
) -> list[str]:
    meta = report.get("meta") or {}
    lines = [
        f"{name}：{len(rows)} 家｜规则 {policy_id}（{meta.get('policy_status') or 'approved'}）"
        f"｜快照 {meta.get('snapshot_id')}（{meta.get('as_of')}）"
    ]
    if ownership:
        lines.append(
            "  "
            + (
                "、".join(f"{row['code']} {row['name']}" for row in rows[:30])
                or "没有符合条件的公司"
            )
        )
    elif name == "银行池":
        for row in rows:
            lines.append(
                f"  - {row['code']} {row['name']}：ROE {float(row.get('roe_recent_average') or 0):.2f}%"
                f"｜不良 {row.get('npl_ratio')}%｜拨备 {row.get('provision_coverage')}%"
                f"｜核心一级 {row.get('core_tier1_ratio')}%"
            )
    else:
        sample = rows if detail else rows[:12]
        lines.append("  " + "、".join(f"{row['code']} {row['name']}" for row in sample))
        if len(rows) > len(sample):
            lines.append(f"  ……共 {len(rows)} 家；加 --detail 查看全部名单")
    return lines


def _excluded_lines(service, pool: str) -> tuple[list[str], int]:
    """因红线出池的公司提示行与家数（只提示，不改旧记录与名单）。"""
    pool_keys = set()
    if pool in ("quality", "all"):
        pool_keys.add("quality")
    if pool in ("income", "all"):
        pool_keys.add("income")
    if pool in ("bank", "all"):
        pool_keys.add("bank")
    excluded_names = [
        item for item in service.exclusions.values() if set(item.get("pools") or []) & pool_keys
    ]
    if not excluded_names:
        return [], 0
    return [
        "",
        f"另有 {len(excluded_names)} 家因红线出池（已从名单移除，旧记录不改）："
        + "、".join(
            f"{str(item.get('code')).zfill(6)} {item.get('name')}" for item in excluded_names[:12]
        )
        + ("……" if len(excluded_names) > 12 else "")
        + "；问「最近有什么变动」查看事由。",
    ], len(excluded_names)


def pool_list(service, intent: Intent, *, detail: bool = False) -> dict[str, Any]:
    pool = intent.pool or "all"
    ownership = intent.ownership
    sections = _pool_sections(service, pool, ownership)
    total = sum(len(item[3]) for item in sections)
    lines = _pool_headline(sections, ownership, total)
    for name, policy_id, report, rows in sections:
        lines += _pool_section_lines(
            name, policy_id, report, rows, ownership=ownership, detail=detail
        )
    if detail:
        lines += ["", "【详情】完整名单："]
        for name, _policy_id, _report, rows in sections:
            lines.append(
                f"{name}（{len(rows)} 家）："
                + "、".join(f"{row['code']} {row['name']}" for row in rows)
            )
    for name, _policy_id, _report, _rows in sections:
        if name == "银行池":
            lines.append("银行池排行按现价/理论价：可问：银行池里谁离买点最近。")
        else:
            lines.append(f"想看哪些现在离买点最近，可问：{name}里谁离买点最近")
    excluded_lines, excluded_count = _excluded_lines(service, pool)
    lines += excluded_lines
    lines += [
        "",
        "入池不等于买入：入池只说明历史公开数据满足规则，不说明现在便宜；名单每年复盘。",
        "不构成投资建议。",
    ]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "pool": pool,
            "ownership": ownership,
            "counts": {item[0]: len(item[3]) for item in sections},
            "excluded": excluded_count,
        },
    }


def scorecard_rows(service, pool: str, code: str, result) -> list[tuple[str, str]]:
    """成绩单指标（标签 + 数值文本）：卡片与页面共用同一取数与格式。"""
    rows: list[tuple[str, str]] = []
    for key, label_text in service.SCORECARD_FIELDS:
        value = service.pool_rows[pool].get(code, {}).get(key)
        if value is None and isinstance(getattr(result, "metrics", None), dict):
            raw = result.metrics.get(key)
            value = raw.get("value") if isinstance(raw, dict) else raw
        if value is None:
            continue
        if pool == "bank" and key in (
            "npl_ratio",
            "provision_coverage",
            "core_tier1_ratio",
            "roe_average",
            "roe_recent_average",
        ):
            rows.append((label_text, f"{float(value):.2f}%"))
        elif key == "net_debt_to_ebitda":
            rows.append((label_text, f"{float(value):.2f} 倍"))
        else:
            rows.append((label_text, pct(value)))
    return rows


def membership(service, intent: Intent, *, detail: bool = False) -> dict[str, Any]:
    target = intent.target
    if target is None or target.kind != "stock":
        return {
            "markdown": out_of_scope_card(
                service, Intent("out_of_scope", reason="池名单只针对 A 股个股")
            ),
            "data": {},
        }
    pool = intent.pool or "quality"
    if pool == "all":
        pool = "quality"
    label = POOL_LABELS.get(pool, "好公司池")
    exclusion = service.exclusions.get(str(target.code).zfill(6))
    if exclusion:
        return excluded_membership(service, target, label, pool, exclusion, detail=detail)
    result = company_result(service, pool, target.code)
    if result is None:
        return {
            "markdown": "\n".join(
                [
                    f"**结论：不在{label}** — 批量快照中没有该公司的池规则评估记录。",
                    "",
                    "说明：该公司可能不在池规则覆盖范围（例如金融业、ST、上市不足 7 年），"
                    "或代码不在全市场清单中。",
                    "",
                    "不构成投资建议。",
                ]
            ),
            "data": {},
        }
    in_pool = result.status == "in_pool"
    failing = result.failing
    if in_pool:
        headline = f"**结论：在{label}** — 全部条件通过。"
    elif result.status == "out_of_scope":
        headline = f"**结论：不在{label}** — 范围外：{result.reason}"
    else:
        headline = f"**结论：不在{label}** — 未通过 {len(failing)} 条条件。"
    lines = [headline, "", f"标的：{result.name}（{target.code}）｜行业 {result.industry or '—'}｜板块 {result.board or '—'}"]
    if failing:
        lines.append("成绩单（未通过条件）：")
        for item in failing[: (10 if detail else 5)]:
            lines.append(f"- {item.label}：{item.reason}")
    if result.reason and not in_pool and not failing:
        lines.append(f"原因：{result.reason}")
    if in_pool:
        bits = scorecard_rows(service, pool, target.code, result)
        if bits:
            lines.append("成绩单：" + "｜".join(f"{label} {text}" for label, text in bits))
    lines += [
        "",
        f"规则：{label} {service._pool_policy(pool).policy_id}（已批准）；快照 2026-11-12；"
        "入池结果见 data/quality-pool/report.json 等固定文件。",
        "说明：未入池只说明历史公开数据未满足规则，不代表公司质量差；入池不等于买入。",
        "不构成投资建议。",
    ]
    if detail:
        lines += ["", "【详情】逐条条件："]
        for item in result.conditions:
            lines.append(f"- {item.label}：{item.status}（{item.reason}）")
    return {"markdown": "\n".join(lines), "data": {"pool": pool, "in_pool": in_pool, "status": result.status, "failing": [item.condition_id for item in failing]}}


def excluded_membership(
    service,
    target: Target,
    label: str,
    pool: str,
    exclusion: dict[str, Any],
    *,
    detail: bool = False,
) -> dict[str, Any]:
    code = str(target.code).zfill(6)
    pools = "、".join(POOL_LABELS.get(item, item) for item in exclusion.get("pools") or [])
    lines = [
        f"**结论：已出池（红线）** — {exclusion.get('name') or target.name}（{code}）"
        f"于 {exclusion.get('as_of')} 从{pools or '池'}出池。",
        "",
        f"状态：{exclusion.get('status')}",
    ]
    for hit in exclusion.get("red_lines") or []:
        reference = hit.get("doc_no") or hit.get("url") or "文号缺失"
        lines.append(f"- 红线：{hit.get('label')}（{hit.get('date')}，{reference}）")
    lines += [
        "- 处置：即时剔除，只追加池账本记录；不在年中自动回池，"
        "回池只在年度重跑时按全部条件重新判定。",
        "",
    ]
    result = company_result(service, pool, code)
    if result is not None and getattr(result, "status", "") == "in_pool":
        bits = scorecard_rows(service, pool, code, result)
        if bits:
            lines.append(
                "历史成绩单（出池前的规则结果）："
                + "｜".join(f"{name} {text}" for name, text in bits)
            )
            lines.append("")
    lines += [
        "规则：好公司池 quality-pool-v1.2 / 收息池 income-pool-v1 / 银行池 bank-pool-v1；"
        "红线监测 pool-monitoring-v1（决策⑤，2026-11-17 批准）。",
        "说明：出池只说明触发红线，不改写旧记录，也不代表对股价的判断。",
        "不构成投资建议。",
    ]
    if detail:
        lines += ["", "【详情】红线原文："]
        for hit in exclusion.get("red_lines") or []:
            lines.append(f"- {hit.get('evidence') or hit.get('label')}（{hit.get('url') or '—'}）")
    return {
        "markdown": "\n".join(lines),
        "data": {
            "pool": pool,
            "in_pool": False,
            "status": "excluded",
            "exclusion": exclusion,
        },
    }


__all__ = [
    "excluded_membership",
    "membership",
    "pool_codes",
    "pool_list",
    "ranking",
    "scorecard_rows",
]

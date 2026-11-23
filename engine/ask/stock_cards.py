"""个股卡片：取数、结论记录、详情与卡片文字；所有函数第一个参数是服务对象。"""

from __future__ import annotations

from typing import Any

from engine.ask.cards import help_card
from engine.ask.company_type import classify as classify_company_type, hint_line, type_line
from engine.ask.formatting import POOL_LABELS, conclusion_label, money, pct_number
from engine.ask.intent import Intent
from engine.ask.paths import POLICY
from engine.ask.plain import (
    condition_labels,
    cycle_text,
    reason_plain,
    record_reasons,
    route_reason,
    unmet_plain,
)
from engine.ask.resolve import Target
from engine.ledger import trace as policy_trace
from engine.ledger.conclusions import ConclusionConflict, ConclusionLedger
from engine.pools import evaluate_company as evaluate_pool_company
from engine.valuation.batch import build_snapshot, load_evidence, period_label
from engine.valuation.conclusion import build_policy_conclusion
from engine.valuation.freshness import check_freshness
from engine.valuation.pipeline import evaluate_company


def evaluate_stock(service, code: str, *, write_ledger: bool = True) -> dict[str, Any]:
    code = str(code).zfill(6)
    quote = (service.quote_rows.get(code) or {}) if service.use_live_quotes else {}
    price = quote.get("price")
    price_date = quote.get("price_date")
    snapshot = build_snapshot(
        service.batch,
        code,
        price_override=price if price is not None else None,
        price_date_override=price_date if price is not None else None,
    )
    evidence = load_evidence(
        code,
        name=service.batch.name_for(code),
        industry=service.batch.industry_for(code),
        snapshot=snapshot,
        as_of=service.batch.manifest["as_of"],
    )
    record = evaluate_company(
        service.policy, snapshot=snapshot, evidence=evidence, macro=service.macro, code=code
    )
    hits = check_freshness(service.policy, snapshot, analysis_date=service.analysis_date)
    if hits and record.get("values"):
        import copy

        record = copy.deepcopy(record)
        record["status"] = "partial"
        record["status_reason"] = "；".join(hit.detail for hit in hits)
        record["grade"] = {
            "grade": "C",
            "margin_of_safety": None,
            "unmet_conditions": [hit.code for hit in hits],
        }
        record["trial_conclusion"] = {"conclusion": "undetermined", "reason": "数据新鲜度护栏触发"}
        record["reason_codes"] = [hit.code for hit in hits]
    quote_ref = None
    if service.use_live_quotes and price_date:
        quote_ref = policy_trace.live_quote_reference(str(price_date))
    if quote_ref is None:
        quote_ref = policy_trace.batch_price_reference(service.batch)
        quote_ref["price_date"] = str(price_date or "")
    record["trace"] = policy_trace.stock_trace(
        policy_path=POLICY,
        financial=policy_trace.batch_reference(service.batch),
        quote=quote_ref,
    )
    block = build_policy_conclusion(
        record, policy=service.policy, analysis_date=service.analysis_date.isoformat()
    )
    pools = [
        POOL_LABELS[name]
        for name in ("quality", "income", "bank")
        if code in service.pool_sets.get(name, set())
    ]
    ownership = service.ownership.get(code) or "未标记"
    family = (record.get("route") or {}).get("family")
    result = {
        "record": record,
        "block": block,
        "snapshot": snapshot,
        "price": record.get("price"),
        "price_date": record.get("price_as_of"),
        "pools": pools,
        "ownership": ownership,
        "family": family,
        "cycle_label": cycle_text(family),
        "industry": service.batch.industry_for(code) or (evidence.industry_clue or ""),
        "name": service.batch.name_for(code),
        "ledger": None,
    }
    if write_ledger and service.write_ledger:
        result["ledger"] = write_conclusion(service, record, code)
    return result


def write_conclusion(service, record: dict[str, Any], code: str) -> dict[str, Any]:
    from engine.valuation.conclusion import append_evaluation

    try:
        outcome = append_evaluation(
            ConclusionLedger(service.write_ledger_path),
            record,
            policy=service.policy,
            analysis_date=service.analysis_date.isoformat(),
        )
    except ConclusionConflict as exc:
        return {"status": "conflict", "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "detail": f"{type(exc).__name__}: {exc}"}
    if outcome.get("type") == "reversal":
        return {
            "status": "reversal",
            "detail": "改判为无法判断（旧记录不改）",
            "added": outcome.get("added") or [],
            "reversal_of": outcome.get("reversal_of"),
        }
    return {
        "status": "added" if outcome.get("added") else "skipped",
        "added": outcome.get("added") or [],
        "skipped": outcome.get("skipped") or [],
    }


def stock_reason(service, result: dict[str, Any]) -> str:
    block = result["block"]
    conclusion = block.get("conclusion")
    price = block.get("price", {}).get("value")
    entry = block.get("candidate_entry_price", {}).get("value") if block.get("candidate_entry_price") else None
    pessimism = (block.get("values") or {}).get("pessimistic") or {}
    optimistic = (block.get("values") or {}).get("optimistic") or {}
    if conclusion == "candidate_buy_point":
        return (
            f"现价 {money(price)} 元（{block.get('price_date')}）不高于买点线 "
            f"{money(entry)} 元，也不高于悲观情景价值 {money(pessimism.get('value'))} 元。"
        )
    if conclusion == "wait":
        distance = block.get("distance_to_candidate_pct")
        tail = f"，高出 {distance:.1f}%" if distance is not None else ""
        return (
            f"现价 {money(price)} 元（{block.get('price_date')}）仍高于买点线 "
            f"{money(entry)} 元{tail}；未同时满足安全边际与悲观价值约束。"
        )
    if conclusion == "avoid":
        return (
            f"现价 {money(price)} 元（{block.get('price_date')}）高于乐观情景价值 "
            f"{money(optimistic.get('value'))} 元，按政策判「回避」。"
        )
    return plain_headline(service, result)


def plain_headline(service, result: dict[str, Any]) -> str:
    record = result["record"]
    route = record.get("route") or {}
    if route.get("status") == "family_not_implemented":
        return route_reason(record)
    reasons = record_reasons(record, headline_only=True)
    if reasons:
        return reasons[0]
    status = record.get("status")
    if status == "insufficient_data":
        return "这家公司缺必要的资料，系统无法判断。"
    if status == "partial":
        return "部分数据没有对上，系统只给部分结果，不给正式结论。"
    return "按已批准政策，这次评估不给正式结论。"


def plain_extras(service, result: dict[str, Any]) -> list[str]:
    record = result["record"]
    route = record.get("route") or {}
    if route.get("status") == "family_not_implemented":
        return []
    headline = plain_headline(service, result)
    reasons = record_reasons(record)
    extras = [text for text in reasons if text != headline]
    if "五年以后" in headline:
        extras = [text for text in extras if "五年以后" not in text]
    return extras


def company_result(service, pool: str, code: str):
    companies = service._companies_for(pool)
    company = companies.get(code)
    if company is None:
        return None
    policy = service._pool_policy(pool)
    return evaluate_pool_company(company, policy)


def limitation(service, result: dict[str, Any]) -> str:
    record = result["record"]
    unmet = set((record.get("grade") or {}).get("unmet_conditions") or [])
    parts = []
    terminal = (record.get("terminal_share") or {}).get("base")
    if terminal is not None and terminal >= 0.5 and "terminal_continuity_guardrail" not in unmet:
        parts.append(f"价值中有 {terminal:.1%} 来自五年以后的假设，对长期假设敏感")
    approximations = record.get("approximations") or {}
    impact = approximations.get("total_impact_per_share")
    if impact and "approximation_impact" not in unmet:
        parts.append(f"少量近似处理影响了等级（合计 {impact:.2f} 元/股）")
    cross = record.get("cross_check") or {}
    divergence = cross.get("divergence")
    if (
        divergence is not None
        and abs(divergence) >= 0.25
        and "cross_check_divergence" not in unmet
    ):
        parts.append(f"两种算法结果差异 {divergence:+.1%}")
    if not parts:
        parts.append("更多原始数字与条件见 --detail")
    return "；".join(parts) + "。"


def sources_line(service, result: dict[str, Any]) -> str:
    record = result["record"]
    block = result["block"]
    policy = block.get("policy") or {}
    snapshot = record.get("snapshot") or {}
    years = snapshot.get("annual_years") or []
    year_text = f"{max(years)} 年报" if years else "年报"
    latest_interim = service.batch.latest_interim_period()
    interim = (
        " + " + period_label(latest_interim)
        if latest_interim
        and any(
            str(fact.period or "") == latest_interim
            for fact in result["snapshot"].facts
            if fact.metric == "revenue"
        )
        else ""
    )
    price_date = block.get("price_date") or record.get("price_as_of") or "日期未知"
    return (
        f"来源与日期：行情 腾讯财经（{price_date}）；财务 东方财富（{year_text}{interim}）；"
        f"政策 {policy.get('policy_id')}（已批准 {policy.get('approved_at')}，复核 {policy.get('review_date')}）；"
        f"批量快照 {record.get('snapshot_id')}（数据截至 {record.get('as_of')}）。"
    )


def stock_detail(service, result: dict[str, Any]) -> list[str]:
    record = result["record"]
    block = result["block"]
    lines = ["", "【详情】", f"- 状态：{record.get('status')}；等级：{(record.get('grade') or {}).get('grade')}"]
    if record.get("status_reason"):
        lines.append(f"- 状态原因：{record['status_reason']}")
    if block.get("reason_codes") or record.get("reason_codes"):
        codes = record.get("reason_codes") or []
        lines.append(f"- 原因码：{'、'.join(codes) if codes else '无'}")
    conditions = (record.get("grade") or {}).get("conditions_A") or []
    if conditions:
        lines.append("- A 级条件：")
        for item in conditions:
            mark = "通过" if item.get("passed") else "未通过"
            lines.append(
                f"  - {condition_labels([item.get('name')])[0]}：{mark}"
                f"（要求 {item.get('required')}，观测 {item.get('observed')}）"
            )
    sensitivity = record.get("sensitivity") or []
    if sensitivity:
        lines.append("- 敏感性（折现率/终值增长 ±0.5pp）：")
        for item in sensitivity:
            lines.append(
                f"  - {item.get('variable')} {item.get('delta')}: 每股价值 {money(item.get('value_per_share'))}"
            )
    approximations = record.get("approximations") or {}
    items = approximations.get("items") or []
    if items:
        lines.append("- 近似项：")
        for item in items:
            lines.append(
                f"  - {item.get('name') or item.get('label')}：{money(item.get('impact_per_share'))} 元/股"
            )
    ledger = result.get("ledger")
    if ledger:
        lines.append(
            f"- 结论账本：{ledger.get('status')} {ledger.get('detail') or ''}".rstrip()
        )
    return lines


def stock_data(service, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": result["record"].get("code"),
        "name": result["name"],
        "conclusion": (result["block"] or {}).get("conclusion"),
        "price": result["price"],
        "price_date": result["price_date"],
        "pools": result["pools"],
        "ownership": result["ownership"],
        "cycle_label": result["cycle_label"],
        "grade": (result["record"].get("grade") or {}).get("grade"),
        "status": result["record"].get("status"),
        "values": result["record"].get("values"),
        "ledger": result.get("ledger"),
        "snapshot_id": result["record"].get("snapshot_id"),
        "reason_codes": list(result["record"].get("reason_codes") or []),
        "reason_explanations": [
            reason_plain(code) for code in (result["record"].get("reason_codes") or [])
        ],
    }


def stock_card(service, target: Target | None, *, detail: bool = False) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    result = evaluate_stock(service, target.code)
    block = result["block"]
    conclusion = block.get("conclusion") or "undetermined"
    pools = result["pools"]
    pool_text = "、".join(pools) if pools else "不在任何池中"
    values = block.get("values") or {}
    usage = values.get("usage") or {}
    price = block.get("price") or {}
    entry = block.get("candidate_entry_price") or {}
    grade = block.get("grade") or {}
    grade_value = grade.get("grade") or "—"
    margin = grade.get("margin_of_safety")
    label = (
        "正式结论（政策 equity-policy-v1.1，已批准）"
        if conclusion in ("candidate_buy_point", "wait", "avoid")
        else "政策结果（政策 equity-policy-v1.1，已批准）：无法判断"
    )
    company_type = classify_company_type(target.code, service.pool_sets)
    lines = [
        type_line(company_type),
        hint_line(),
        "",
        f"**结论：{conclusion_label(conclusion)}** — {stock_reason(service, result)}",
        f"{label}",
        "",
        f"现价 {money(price.get('value'))} 元（{block.get('price_date') or '日期未知'}）"
        f"｜买点线 {money(entry.get('value'))} 元"
        f"｜距买点线 {pct_number(block.get('distance_to_candidate_pct'))}",
    ]
    report_note = service.batch.report_note(target.code)
    if report_note:
        lines.append(report_note)
    formal = conclusion in ("candidate_buy_point", "wait", "avoid")
    if formal and (values.get("pessimistic") or values.get("base") or values.get("optimistic")):
        lines.append(
            "三档价值（元/股）："
            f"悲观 {money((values.get('pessimistic') or {}).get('value'))}（最悲观假设下每股值多少）"
            f"｜合理价（基准） {money((values.get('base') or {}).get('value'))}（安全边际的计算依据）"
            f"｜乐观 {money((values.get('optimistic') or {}).get('value'))}（高于它就判回避）"
        )
    else:
        lines.append("三档价值：无（本次不给三档价值）")
    binding = block.get("binding_condition") or {}
    unmet_names = grade.get("unmet_conditions") or []
    unmet = list(dict.fromkeys(unmet_plain(name) for name in unmet_names))
    binding_name = str(binding.get("name") or "")
    binding_label = {
        "margin_of_safety": "安全边际（现价需低于合理价打折后的价格）",
        "pessimistic_value": "悲观情景价值",
    }.get(binding_name, str(binding.get("label") or "—"))
    binding_text = (
        f"{binding_label}：{money((binding.get('price') or {}).get('value'))} 元"
        if formal
        else "不适用（无法判断）"
    )
    if formal:
        why_text = (
            f"起约束条件 {binding_text}"
            f"｜主要未满足条件：{'、'.join(unmet) if unmet else '无'}"
        )
    else:
        extras = [text.rstrip("。") for text in plain_extras(service, result)]
        why_text = (
            "；".join(extras) + "。"
            if extras
            else "没有更多原因；加 --detail 可看原始原因码与条件。"
        )
    lines += [
        f"为什么：{why_text}",
        f"它是什么：{pool_text}｜所有制 {result['ownership']}｜周期属性 {result['cycle_label']}"
        f"｜等级 {grade_value}（{grade.get('meaning') or '数据完整度与模型稳定性，不是公司质量'}）",
        f"局限：本结果只按已批准政策与固定输入计算，不预测股价，也不保证收益。{limitation(service, result)}",
        sources_line(service, result),
        "不构成投资建议。",
    ]
    if detail:
        lines = lines[:-1] + stock_detail(service, result) + [lines[-1]]
    return {
        "markdown": "\n".join(lines),
        "data": {
            **stock_data(service, result),
            "company_type": company_type,
            "detail": detail,
        },
    }


__all__ = [
    "company_result",
    "evaluate_stock",
    "limitation",
    "plain_extras",
    "plain_headline",
    "sources_line",
    "stock_card",
    "stock_data",
    "stock_detail",
    "stock_reason",
    "write_conclusion",
]

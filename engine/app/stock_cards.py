"""个股卡片：取数、结论记录、详情与卡片文字；所有函数第一个参数是服务对象。"""

from __future__ import annotations

from typing import Any, Sequence

from engine.app.cards import help_card
from engine.app.company_type import classify as classify_company_type, hint_line, type_line
from engine.app.formatting import POOL_LABELS, conclusion_label, money, pct, pct_number
from engine.app.formatting import conclusion_note
from engine.app.intent import Intent
from engine.app.plain import (
    condition_labels,
    cycle_text,
    reason_plain,
    record_reasons,
    route_reason,
    unmet_plain,
)
from engine.app.resolve import Target
from engine.ledger.records import record_equity
from engine.pools import evaluate_company as evaluate_pool_company
from engine.valuation.batch import period_label
from engine.valuation.equity import evaluate_equity
from engine.valuation.reverse import MAX_YEARS, ImpliedCap, equity_reverse

MARKET_BET_PREFIX = "市场在赌什么："
# 池内才显示的连续达标年数口径：好公司池与稳定收息池成员都按池子已有的 ROE 年数数。
POOLS_WITH_ROE_YEARS = ("好公司池", "稳定收息池")


def evaluate_stock(service, code: str, *, write_ledger: bool = True) -> dict[str, Any]:
    """取该公司的行情、评估结论与池/所有制标签；需要时把正式结论写进账本。"""
    code = str(code).zfill(6)
    quote = service.market.quote_for(code)
    result = evaluate_equity(
        code,
        batch=service.market.batch,
        policy=service.policy,
        macro=service.macro,
        analysis_date=service.analysis_date,
        price=quote.get("price"),
        price_date=quote.get("price_date"),
        use_live_quotes=service.market.use_live_quotes,
        pools=tuple(
            name for name in ("quality", "income", "bank")
            if code in service.pool_sets.get(name, set())
        ),
    )
    result["pools"] = [
        POOL_LABELS[name]
        for name in ("quality", "income", "bank")
        if code in service.pool_sets.get(name, set())
    ]
    result["ownership"] = service.ownership.get(code) or "未标记"
    result["cycle_label"] = cycle_text(result["family"])
    result["ledger"] = None
    if write_ledger and service.write_ledger:
        result["ledger"] = record_equity(
            result["record"],
            ledger_path=service.write_ledger_path,
            policy=service.policy,
            analysis_date=service.analysis_date.isoformat(),
        )
    return result


def stock_reason(service, result: dict[str, Any]) -> str:
    block = result["block"]
    conclusion = block.get("conclusion")
    price = block.get("price", {}).get("value")
    entry = block.get("candidate_entry_price", {}).get("value") if block.get("candidate_entry_price") else None
    optimistic = (block.get("values") or {}).get("optimistic") or {}
    if conclusion == "candidate_buy_point":
        return (
            f"现价 {money(price)} 元（{block.get('price_date')}）不高于买点线 "
            f"{money(entry)} 元（＝盈利能力价值 ＋ 一半增长价值）。"
        )
    if conclusion == "wait":
        distance = block.get("distance_to_candidate_pct")
        tail = f"，高出 {distance:.1f}%" if distance is not None else ""
        return (
            f"现价 {money(price)} 元（{block.get('price_date')}）仍高于买点线 "
            f"{money(entry)} 元{tail}；未到买点，也未高于乐观价值 "
            f"{money(optimistic.get('value'))} 元。"
        )
    if conclusion == "avoid":
        return (
            f"现价 {money(price)} 元（{block.get('price_date')}）高于乐观价值 "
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
    return f"按政策（{service.policy.approval_label}），这次评估不给正式结论。"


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
    parts = []
    growth_share = (record.get("two_layer") or {}).get("growth_value_share")
    if growth_share is not None:
        parts.append(
            f"买点线里来自增长的部分 {growth_share:.1%}"
            "（增长受增速上限、竞争优势期与回报回落三道封顶）"
        )
    approximations = record.get("approximations") or {}
    deduction = approximations.get("counted_total_per_share")
    conclusion = (result.get("block") or {}).get("conclusion")
    if deduction and conclusion in ("candidate_buy_point", "wait", "avoid"):
        parts.append(f"价值已扣减已量化的近似项（合计 {deduction:.2f} 元/股）")
    if not parts:
        parts.append("更多原始数字与条件见 --detail")
    return "；".join(parts) + "。"


def dividend_warning_line(record: dict[str, Any]) -> str | None:
    """分红超过经营现金流减资本开支：只做卡片警示，不参与等级（条目五第 3 条）。"""
    warning = record.get("dividend_warning") or {}
    if not warning:
        return None
    window = int(warning.get("window_years") or 0)
    excess = warning.get("excess")
    return (
        f"分红警示：近 {window} 年分红合计超过经营现金流减资本开支 {excess / 1e8:,.2f} 亿元，"
        "分红可能难以维持。"
    )


def sources_line(service, result: dict[str, Any]) -> str:
    record = result["record"]
    block = result["block"]
    policy = block.get("policy") or {}
    snapshot = record.get("snapshot") or {}
    years = snapshot.get("annual_years") or []
    year_text = f"{max(years)} 年报" if years else "年报"
    latest_interim = service.market.batch.latest_interim_period()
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
    approval = service.policy.data.get("approval") or {}
    approval_text = service.policy.approval_label
    if service.policy.approved and approval.get("approved_at"):
        approval_text += f" {approval.get('approved_at')}"
    review = approval.get("review_date")
    review_text = f"，复核 {review}" if review else ""
    return (
        f"来源与日期：行情 腾讯财经（{price_date}）；财务 东方财富（{year_text}{interim}）；"
        f"政策 {policy.get('policy_id')}（{approval_text}{review_text}）；"
        f"批量快照 {record.get('snapshot_id')}（数据截至 {record.get('as_of')}）。"
    )


def stock_detail(
    service, result: dict[str, Any], reverse: ImpliedCap | None = None
) -> list[str]:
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
    lines += _two_layer_detail_lines(record)
    sensitivity = record.get("sensitivity") or []
    if sensitivity:
        lines.append("- 敏感性（合理价）：")
        for item in sensitivity:
            lines.append(f"  - {_sensitivity_item_text(item)}")
    approximations = record.get("approximations") or {}
    items = approximations.get("items") or []
    if items:
        lines.append("- 近似项：")
        for item in items:
            lines.append(
                f"  - {item.get('name') or item.get('label')}：{money(item.get('impact_per_share'))} 元/股"
                f"（{item.get('direction')}）"
            )
    warning = record.get("dividend_warning") or {}
    if warning:
        lines.append(
            f"- 分红与现金流（近 {warning.get('window_years')} 年）：分红合计 "
            f"{_scale(warning.get('dividends'))}，经营现金流减资本开支合计 "
            f"{_scale(warning.get('ocf_minus_capex'))}，超出 "
            f"{float(warning.get('excess') or 0.0) / 1e8:,.2f} 亿元"
        )
    lines += _reverse_detail_lines(reverse)
    ledger = result.get("ledger")
    if ledger:
        lines.append(
            f"- 结论账本：{ledger.get('status')} {ledger.get('detail') or ''}".rstrip()
        )
    return lines


_SENSITIVITY_LABELS = {
    "discount_rate": ("资金成本", "pp"),
    "competitive_years": ("竞争优势期", "年"),
}


def _amount(block_value: Any) -> float | None:
    """卡片里的价值块是 {value, unit, currency}；取数值，缺失返回 None。"""
    if isinstance(block_value, dict):
        return block_value.get("value")
    return block_value


def _delta_text(item: dict[str, Any]) -> str:
    """敏感度档位的读法：资金成本 ±1pp、竞争优势期 ±5 年。"""
    _label, unit = _SENSITIVITY_LABELS.get(str(item.get("variable")), ("参数", ""))
    delta = float(item.get("delta") or 0.0)
    sign = "+" if delta > 0 else "−"
    if unit == "pp":
        return f"{sign}{abs(delta) * 100:.0f}pp"
    return f"{sign}{abs(delta):.0f} 年"


def _sensitivity_item_text(item: dict[str, Any]) -> str:
    value = item.get("value_per_share")
    if value is None:
        return f"{_delta_text(item)} → {item.get('note') or '不适用'}"
    return f"{_delta_text(item)} → 合理价 {money(value)} 元"


def _sensitivity_line(record: dict[str, Any], variable: str) -> str:
    label, _unit = _SENSITIVITY_LABELS.get(variable, ("参数", ""))
    rows = [item for item in (record.get("sensitivity") or []) if item.get("variable") == variable]
    parts = []
    for item in rows:
        value = item.get("value_per_share")
        parts.append(
            f"{_delta_text(item)} → {money(value)} 元" if value is not None
            else f"{_delta_text(item)} → {item.get('note') or '不适用'}"
        )
    return f"{label} " + "；".join(parts)


def _bridge_lines(two: dict[str, Any], occupation: float | None) -> list[str]:
    """桥接与少数股东：合并口径股权价值 → 按利润占比分给母公司，与估值口径一致。"""
    bridge = two.get("bridge") or {}
    shares = float(bridge.get("shares") or 0.0)
    base = (two.get("tiers") or {}).get("base") or {}
    consolidated = None
    if shares > 0 and base.get("enterprise_value") is not None:
        consolidated = (float(base["enterprise_value"]) + float(bridge.get("available_cash") or 0.0)
                        - float(bridge.get("debt") or 0.0)) / shares
    share = bridge.get("parent_profit_share")
    book = float(bridge.get("minority_equity") or 0.0)
    if share is None:
        parent = None if consolidated is None else consolidated - max(0.0, book) / shares
        note = f"缺净利润或净利润 ≤ 0，按账面扣少数股东权益 {_scale(book)}（负值按 0）"
        value = f"母公司价值 {money(parent)} 元/股"
    else:
        parent = None if consolidated is None else consolidated * float(share)
        note = f"归母净利润 ÷ 净利润 ＝ {pct(share)}"
        value = (f"母公司价值 ＝ 合并股权价值 × 占比 ＝ {money(parent)} 元/股；"
                 f"账面少数股东权益 {_scale(book)} 只作参考")
    occupancy = (
        f"（已扣经营性占用 {_scale(occupation)}）" if occupation else ""
    )
    return [
        f"  - 桥接：可抵扣现金 {_scale(bridge.get('available_cash'))}{occupancy}"
        f" − 有息负债 {_scale(bridge.get('debt'))}"
        f" ＝ 合并股权价值（基准档，扣近似项前）{money(consolidated)} 元/股；"
        f"股本 {shares / 1e8:,.2f} 亿股",
        f"  - 少数股东：{note}；{value}",
    ]


def _two_layer_detail_lines(record: dict[str, Any]) -> list[str]:
    """--detail：两层价值用到的每个数与出处。"""
    two = record.get("two_layer") or {}
    if not two:
        return []
    lines = [
        "- 两层价值用到的数：",
        f"  - 正常化营收 {_scale(two.get('normalized_revenue'))}"
        "（最近财年营收按今年累计营收同比只往下调）",
        f"  - 正常化经营利润 {_scale(two.get('normalized_nopat'))}"
        "（近 3 年平均与最近 12 个月实际取低 ×（1 − 实际税率））",
        f"  - 起始回报 {pct(two.get('roic_start'), 2)}（近 5 年平均 ROE，平均归母净资产口径）"
        f"；起始增速 {pct(two.get('growth_start'))}（5 年营收复合与正常化营收复合取低，已封顶）",
        f"  - 竞争优势期 {two.get('competitive_years')} 年；资金成本 {pct(two.get('wacc'), 2)}"
        f"；终值增长 {pct(two.get('terminal_growth'))}",
        *_bridge_lines(two, record.get("inputs", {}).get("operating_occupation")),
        f"  - 买点线里来自增长的部分 {pct(two.get('growth_value_share'))}",
    ]
    # 少数股东口径已在上面的桥接行列出，不再重复同一条说明。
    lines += [
        f"  - {note}" for note in two.get("notes") or [] if not str(note).startswith("少数股东：")
    ]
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


def _why_text(service, result: dict[str, Any], *, formal: bool) -> str:
    """「为什么」一行：正式结论写起约束条件与未满足条件，无法判断写已有原因。"""
    block = result["block"]
    grade = block.get("grade") or {}
    binding = block.get("binding_condition") or {}
    unmet = list(
        dict.fromkeys(unmet_plain(name) for name in grade.get("unmet_conditions") or [])
    )
    if not formal:
        extras = [text.rstrip("。") for text in plain_extras(service, result)]
        return (
            "；".join(extras) + "。" if extras else "没有更多原因；加 --detail 可看原始原因码与条件。"
        )
    binding_label = str(binding.get("label") or "—")
    return (
        f"起约束条件 {binding_label}：{money((binding.get('price') or {}).get('value'))} 元"
        f"｜主要未满足条件：{'、'.join(unmet) if unmet else '无'}"
    )


def market_bet(service, result: dict[str, Any]) -> ImpliedCap:
    """把记录与快照交给反向估值：按现价反推隐含竞争优势期要用的数。"""
    in_pool = bool(set(result["pools"]) & set(POOLS_WITH_ROE_YEARS))
    threshold = service._pool_policy("quality").value("roe_average_min") if in_pool else None
    return equity_reverse(
        result["record"], result.get("snapshot"), in_pool=in_pool, roe_threshold=threshold
    )


def _market_bet_line(reverse: ImpliedCap | None, *, bank_without_inputs: bool = False) -> str:
    """「市场在赌什么」一行：按正式模型反解竞争优势期，只排算好的数。"""
    if bank_without_inputs:
        return f"{MARKET_BET_PREFIX}暂无银行估值输入，不给价值数字。"
    if reverse is None:
        return f"{MARKET_BET_PREFIX}数据不足，不计算。"
    if reverse.status == "roe_not_above_cost":
        return f"{MARKET_BET_PREFIX}近 10 年回报不高于股权成本，增长不创造价值，不计算。"
    if reverse.status == "below_zero_growth":
        return (
            f"{MARKET_BET_PREFIX}现价不高于零增长的盈利能力价值 "
            f"{money(reverse.value_zero)} 元：市场没有为增长付钱。"
        )
    if reverse.status == "over_model":
        return (
            f"{MARKET_BET_PREFIX}按正式模型，竞争优势期 {MAX_YEARS} 年也只值 "
            f"{money(reverse.value_at_max)} 元：现价高于模型能解释的范围。"
        )
    if reverse.status != "computed" or reverse.years is None:
        return f"{MARKET_BET_PREFIX}{'；'.join(reverse.missing) or '数据不足'}，不计算。"
    roe_text = (
        f"近 10 年平均 ROE {pct(reverse.average_roe)}，股权成本 {pct(reverse.wacc)}"
        if reverse.average_roe is not None
        else f"股权成本 {pct(reverse.wacc)}"
    )
    streak = (
        f"；它已连续 {reverse.qualified_years} 年 ROE ≥ 15%。"
        if reverse.qualified_years is not None
        else "（池外公司，没有连续达标记录）。"
    )
    return (
        f"{MARKET_BET_PREFIX}按现价，相当于假设公司还能保持约 {reverse.years} 年高回报"
        f"（当前按 {reverse.current_years} 年算；{roe_text}）{streak}"
    )


def _scale(value: float | None) -> str:
    """把元金额换成带万亿/亿/万的读法；缺失写「—」。"""
    if value is None:
        return "—"
    for unit, size in (("万亿元", 1e12), ("亿元", 1e8), ("万元", 1e4)):
        if abs(value) >= size:
            return f"{value / size:,.2f} {unit}"
    return f"{value:,.0f} 元"


def _year_span(rows: Sequence[tuple[int, float]]) -> str:
    years = [year for year, _value in rows]
    if not years:
        return "—"
    return str(min(years)) if min(years) == max(years) else f"{min(years)}–{max(years)}"


def _reverse_detail_lines(reverse: ImpliedCap | None) -> list[str]:
    """--detail：列出反推用到的每个数和出处。"""
    if reverse is None:
        return []
    lines = [f"- {MARKET_BET_PREFIX}（按正式两层模型反解竞争优势期）"]
    if reverse.missing:
        lines.append(f"  - 未计算原因：{'；'.join(reverse.missing)}")
    if reverse.nopat0 is not None:
        lines.append(
            f"  - NOPAT₀ {_scale(reverse.nopat0)}＝正常化营收 × 正常化 EBIT 利润率 ×（1 − 税率）"
        )
    if reverse.wacc is not None:
        lines.append(
            f"  - WACC {pct(reverse.wacc, 2)}；ROIC₀ {pct(reverse.roic_start, 2)}"
            f"；g₀ {pct(reverse.growth_start)}；终值增长 {pct(reverse.terminal_growth)}"
        )
    if reverse.current_years is not None:
        lines.append(f"  - 当前模型的竞争优势期 {reverse.current_years} 年")
    if reverse.deduction:
        lines.append(f"  - 已扣近近似项 {money(reverse.deduction)} 元/股")
    if reverse.value_zero is not None:
        lines.append(f"  - 现价 {money(reverse.price)} 元；不含增长的盈利能力价值 {money(reverse.value_zero)} 元")
    if reverse.status == "computed" and reverse.years is not None:
        lines.append(
            f"  - 反解结果：竞争优势期约 {reverse.years} 年时，正式模型每股价值≈现价"
            f"（在 0–{MAX_YEARS} 年之间按整年二分搜索）"
        )
    elif reverse.status == "over_model":
        lines.append(
            f"  - 反解结果：{MAX_YEARS} 年时模型每股价值 {money(reverse.value_at_max)} 元仍低于现价"
        )
    if reverse.roe_rows:
        parts = "、".join(
            f"{year} 年 {pct(value)}" for year, value in reversed(reverse.roe_rows)
        )
        lines.append(f"  - 逐年 ROE（归母净利润 ÷ 归母净资产）：{parts}")
    if reverse.qualified_years is None:
        lines.append("  - 连续 ROE ≥ 15% 的年数：—（不在好公司池或稳定收息池，池子不记这一项）")
    else:
        lines.append(
            f"  - 连续 ROE ≥ 15% 的年数：{reverse.qualified_years} 年"
            f"（单年门槛 {pct(reverse.roe_threshold, 0)}，来自好公司池规则）"
        )
    return lines


def _stock_card_lines(
    service, target: Target, result: dict[str, Any], company_type: str,
    reverse: ImpliedCap | None, *, bank_without_inputs: bool = False,
) -> list[str]:
    """个股卡片正文（不含详情与免责声明之外的收尾）。"""
    block = result["block"]
    record = result["record"]
    conclusion = block.get("conclusion") or "undetermined"
    formal = conclusion in ("candidate_buy_point", "wait", "avoid")
    pool_text = "、".join(result["pools"]) if result["pools"] else "不在任何池中"
    values = block.get("values") or {}
    price = block.get("price") or {}
    entry = block.get("candidate_entry_price") or {}
    grade = block.get("grade") or {}
    policy_id = (block.get("policy") or {}).get("policy_id") or "—"
    approval_label = service.policy.approval_label
    approved = service.policy.approved and approval_label == "已批准"
    if formal and approved:
        label = f"正式结论（政策 {policy_id}，已批准）"
    elif formal:
        label = f"待审查结论（政策 {policy_id}，{approval_label}）"
    else:
        label = f"政策结果（政策 {policy_id}，{approval_label}）：无法判断"
    warning = dividend_warning_line(record)
    # 1.01 修补期间的临时提示：候选与回避各有固定一句，位置在结论行下面。
    note = conclusion_note(conclusion)
    critical_items = (record.get("critical") or {}).get("items") or []
    lines = [
        type_line(company_type),
        hint_line(),
        "",
        f"**结论：{conclusion_label(conclusion)}** — {stock_reason(service, result)}",
        *([note] if note else []),
        *([f"临界：{'；'.join(critical_items)}"] if critical_items else []),
        *([warning] if warning else []),
        _market_bet_line(reverse, bank_without_inputs=bank_without_inputs),
        f"{label}",
        "",
        f"现价 {money(price.get('value'))} 元（{block.get('price_date') or '日期未知'}）"
        f"｜买点线 {money(entry.get('value'))} 元"
        f"｜距买点线 {pct_number(block.get('distance_to_candidate_pct'))}",
    ]
    report_note = service.market.batch.report_note(target.code)
    if report_note:
        lines.append(report_note)
    if formal and values:
        growth_value = (record.get("two_layer") or {}).get("growth_value")
        lines.append(
            "两层价值（元/股）："
            f"盈利能力价值 {money(_amount(values.get('pessimistic')))}（把公司当成不再增长）"
            f"｜增长价值 {money(growth_value)}"
            f"｜合理价（基准） {money(_amount(values.get('base')))}"
            f"｜乐观 {money(_amount(values.get('optimistic')))}（高于它就判回避）"
        )
        lines.append(
            f"买点线 {money(entry.get('value'))} 元/股（＝盈利能力价值 ＋ 一半增长价值）"
        )
        if record.get("sensitivity"):
            lines.append(f"敏感度（合理价）：{_sensitivity_line(record, 'discount_rate')}")
            lines.append(f"敏感度（合理价）：{_sensitivity_line(record, 'competitive_years')}")
    else:
        lines.append("两层价值：无（本次不给研究数字）")
    lines += [
        f"为什么：{_why_text(service, result, formal=formal)}",
        f"它是什么：{pool_text}｜所有制 {result['ownership']}｜周期属性 {result['cycle_label']}"
        f"｜等级 {grade.get('grade') or '—'}（{grade.get('meaning') or '数据完整度与模型稳定性，不是公司质量'}）",
        f"局限：本结果只按政策（{approval_label}）与固定输入计算，不预测股价，也不保证收益。{limitation(service, result)}",
        sources_line(service, result),
        "不构成投资建议。",
    ]
    return lines


def stock_card(
    service,
    target: Target | None,
    *,
    detail: bool = False,
    bank_without_inputs: bool = False,
) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    result = evaluate_stock(service, target.code)
    company_type = classify_company_type(target.code, service.pool_sets)
    # 银行没有银行估值输入时只写一句「暂无银行估值输入」，不套用个股的反推公式。
    reverse = None if bank_without_inputs else market_bet(service, result)
    lines = _stock_card_lines(
        service, target, result, company_type, reverse,
        bank_without_inputs=bank_without_inputs,
    )
    if detail:
        lines = lines[:-1] + stock_detail(service, result, reverse) + [lines[-1]]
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
    "dividend_warning_line",
    "evaluate_stock",
    "limitation",
    "market_bet",
    "plain_extras",
    "plain_headline",
    "sources_line",
    "stock_card",
    "stock_data",
    "stock_detail",
    "stock_reason",
]

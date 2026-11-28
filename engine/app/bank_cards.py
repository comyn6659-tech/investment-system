"""银行卡片：银行专用估值与报表事实排成文字；所有函数第一个参数是服务对象。

结论由 engine/valuation/bank.py 算，记账由 engine/ledger/records.py 写；
银行数据读取见 engine/app/bank_data.py。银行估值 v2.3 待审查（决策⑧）：
银行池 11 家照常给候选买点/等待/回避并标注「待审查」，批准前不写正式账本；
池外银行只列数字，写「未通过入池筛选，数字不构成买点」。
"""

from __future__ import annotations

from typing import Any

from engine.app.bank_data import bank_basics, bank_inputs
from engine.app.cards import help_card
from engine.app.company_type import classify as classify_company_type
from engine.app.company_type import hint_line, type_line
from engine.app.formatting import (
    conclusion_note,
    money,
    pct,
    pct_number,
    plain_condition_label,
)
from engine.app.intent import Intent
from engine.app.plain import cycle_text
from engine.app.resolve import Target
from engine.app.stock_cards import company_result, stock_card
from engine.valuation import bank_history

FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")
FORMAL_HEADLINES = {
    "candidate_buy_point": ("候选买点", "现价不高于买点线（悲观价值）。"),
    "wait": ("等待", "现价高于买点线、不高于乐观价值。"),
    "avoid": ("回避", "现价高于乐观价值，按规则判回避。"),
}
MARKET_BET_PREFIX = "市场在赌什么："
NO_PRICE_TEXT = "正常化后不盈利，不给价"
POLICY_NAME = "银行专用估值政策 v2.3"
POLICY_STATUS_TEXT = "待审查"
POLICY_LABEL = "待审查结论（银行专用估值政策 v2.3，待独立审查）"


def is_bank(service, target: Target | None) -> bool:
    """代码在银行池、有银行估值输入，或行业名带「银行」。"""
    if target is None:
        return False
    if target.code in service.pool_sets["bank"]:
        return True
    if target.code in bank_inputs(service):
        return True
    industry = service.market.batch.industry_for(target.code)
    return "银行" in (industry or "")


def _market_bet_line(valuation: dict[str, Any]) -> str:
    """「市场在赌什么」一行：按现价反推市场要求的长期 ROE，与基准 ROE、最新报告 ROE 并排。"""
    implied = valuation.get("implied_roe")
    if implied is None:
        if valuation.get("cost_of_equity") is None:
            return f"{MARKET_BET_PREFIX}算不出市场隐含 ROE（缺资金成本锚定）。"
        missing = (valuation.get("cycle") or {}).get("missing") or ["普通股每股净资产或现价"]
        return f"{MARKET_BET_PREFIX}算不出市场隐含 ROE（缺 {'、'.join(missing)}）。"
    pb = valuation.get("pb_current")
    pb_text = f"市净率 {pb:.2f} 倍" if pb is not None else "市净率 —"
    implied_cost = valuation.get("implied_cost_of_equity")
    return (
        f"{MARKET_BET_PREFIX}按现价，市场隐含的长期 ROE {pct(implied)}"
        f"（{pb_text}，g {pct(valuation.get('growth'))}）；"
        f"隐含资金成本 {pct(implied_cost)}；"
        f"基准 ROE {pct((valuation.get('roe') or {}).get('base'))}，"
        f"最新报告 ROE {pct(valuation.get('reported_roe'))}。"
        "只做对照，不参与结论。"
    )


def _loss_ratio_text(cycle: dict[str, Any]) -> str:
    """逐年损失率一行（信用减值损失 ÷ 拨备前利润）；没有数据时写原因。"""
    rows = cycle.get("loss_ratios") or []
    if not rows:
        return "逐年损失率：—（" + "；".join(cycle.get("missing") or ["周期表没有数据"]) + "）"
    return "逐年损失率（损失 ÷ 拨备前利润）：" + "、".join(
        f"{int(year)} {value:.2%}" for year, value in rows
    )


def _sensitivity_texts(
    valuation: dict[str, Any], sensitivity: dict[str, Any]
) -> tuple[str, str]:
    """两组敏感度：k ±1pp 与回落期 5/15 年；无法计算时写明原因。"""
    base_roe = (valuation.get("roe") or {}).get("base")
    if valuation.get("cost_of_equity") is None:
        cost = "k −1pp / +1pp → 缺资金成本锚定"
    elif base_roe is not None and base_roe <= 0:
        cost = f"k −1pp / +1pp → {NO_PRICE_TEXT}"
    else:
        cost = (f"k −1pp → {money(sensitivity.get('k_low'))} 元；"
                f"k +1pp → {money(sensitivity.get('k_high'))} 元")
    if base_roe is None:
        falloff = "回落期 5 年 / 15 年 → 不适用（基准 ROE 缺失）"
    elif not valuation.get("falloff_applicable"):
        falloff = "回落期 5 年 / 15 年 → 不适用（回报低于资金成本，不假设回升）"
    else:
        falloff = (f"回落期 5 年 → {money(sensitivity.get('falloff_short'))} 元；"
                   f"15 年 → {money(sensitivity.get('falloff_long'))} 元")
    return cost, falloff


def _tier_text(valuation: dict[str, Any], name: str, *, with_unit: bool = False) -> str:
    """一档价值：该档 ROE ≤ 0 时不给价并写明原因；其余缺数写「—」。"""
    value = (valuation.get("values") or {}).get(name)
    if value is not None:
        return f"{money(value)} 元" if with_unit else money(value)
    roe = (valuation.get("roe") or {}).get(name)
    return NO_PRICE_TEXT if roe is not None and roe <= 0 else "—"


def _entry_or_value_line(valuation: dict[str, Any], *, in_pool: bool) -> str:
    """池内写「买点线」（＝悲观价值）；池外只写「悲观价值」，不出现买点线。

    买点线＝悲观价值（按悲观 ROE 算出的价值 − 一次性压力损失）；悲观档不给价时不存在。
    """
    if in_pool:
        label = "买点线"
        detail = "（＝悲观价值：悲观 ROE 算出的价值 − 人行重度压力一次性损失）"
    else:
        label = "悲观价值"
        detail = "（悲观 ROE 算出的价值 − 人行重度压力一次性损失）"
    threshold = valuation.get("threshold_price")
    if threshold is not None:
        return f"{label} {money(threshold)} 元/股{detail}"
    pessimistic_roe = (valuation.get("roe") or {}).get("pessimistic")
    if pessimistic_roe is not None and pessimistic_roe <= 0:
        return f"{label}不存在（悲观档{NO_PRICE_TEXT}）"
    return f"{label} — 元/股{detail}"


def _floor_phrase(valuation: dict[str, Any]) -> str | None:
    """基准 ROE 最差年下限的一句说明（草案第一节第 2 条）；未触发返回 None。"""
    floor = valuation.get("base_roe_floor") or {}
    if floor.get("latest_is_worst"):
        return "最近一年就是 10 年最低，基准不再往下调"
    if floor.get("applied") and floor.get("worst_reported") is not None:
        return f"基准 ROE 抬到过去 10 年最差年 {pct(floor.get('worst_reported'), 2)}"
    return None


def _floor_note(valuation: dict[str, Any]) -> str:
    """挂在基准 ROE 数字后面的最差年下限说明（带分隔符）；未触发写空。"""
    phrase = _floor_phrase(valuation)
    return f"；{phrase}" if phrase else ""


def _cost_of_equity_line(valuation: dict[str, Any]) -> str:
    """「资金成本 k」一行：锚定值＋出处；缺锚定时写要先跑的取数命令。"""
    anchor = valuation.get("k_anchor")
    if anchor is None or valuation.get("cost_of_equity") is None:
        return "资金成本 k：缺资金成本锚定，先跑 ./update --bank-k-anchor"
    return (
        f"资金成本 k：锚定 {pct(valuation.get('cost_of_equity'), 2)}"
        f"（出处 k-anchor.json：{anchor.get('sample_count')} 个「家·年」隐含 k 中位数；"
        f"价格 {anchor.get('price_source')}；取数 {anchor.get('fetched_at')}）"
    )


def _cost_of_equity_detail_line(valuation: dict[str, Any]) -> str:
    """--detail 的 k 锚定：锚定值、样本、四分位、口径与价格来源。"""
    anchor = valuation.get("k_anchor")
    if anchor is None or valuation.get("cost_of_equity") is None:
        return "- 资金成本 k：缺资金成本锚定，先跑 ./update --bank-k-anchor（不回退旧 k）"
    low, high = anchor.get("quartiles") or [None, None]
    return (
        f"- 资金成本 k：锚定 {pct(valuation.get('cost_of_equity'), 2)}"
        f"（样本 {anchor.get('sample_count')} 个「家·年」，四分位 {pct(low, 2)}–{pct(high, 2)}，"
        f"取数 {anchor.get('fetched_at')}）；口径：{anchor.get('method')}；"
        f"价格来源：{anchor.get('price_source')}；锚定文件 data/bank-pool/k-anchor.json"
    )


def _freshness_line(valuation: dict[str, Any]) -> str:
    """行情新鲜度：过期/缺日期写原因，正常写已过交易日与上限。"""
    fresh = valuation.get("price_freshness") or {}
    if fresh.get("status") == "stale":
        return fresh.get("detail") or "行情过期"
    if fresh.get("status") == "missing":
        return fresh.get("detail") or "缺行情日期"
    if fresh.get("elapsed") is None:
        return "—"
    return (
        f"行情 {valuation.get('price_date') or '—'}，距分析日 {fresh.get('elapsed')} 个交易日"
        f"（上限 {fresh.get('limit')} 个）；分析日用 engine.clock.today()"
    )


def _value_number_lines(valuation: dict[str, Any], *, in_pool: bool) -> list[str]:
    """数字区：普通股每股净资产、基准 ROE（含最差年下限）、三档价值、k 锚定与两组敏感度。"""
    cycle = valuation.get("cycle") or {}
    roe = valuation.get("roe") or {}
    cost, falloff = _sensitivity_texts(valuation, valuation.get("sensitivities") or {})
    insufficient = (
        f"；周期数据不足（可算 {cycle.get('years')} 年，至少 7 年），按可得年份平均"
        if cycle.get("insufficient") else ""
    )
    trend = "（近 3 年 ROE 下滑，按比例再外推）" if valuation.get("pessimistic_trend_applied") else (
        "（ROE 历史缺，悲观未外推）" if valuation.get("pessimistic_trend_missing") else "")
    return [
        f"普通股每股净资产 {money(valuation.get('bvps'))} 元"
        "（＝（归母净资产 − 优先股 − 永续债）÷ 股本）",
        f"基准净资产收益率（正常化）{pct(roe.get('base'))}{_floor_note(valuation)}"
        f"（10 年平均损失率 {pct(cycle.get('average_loss_ratio'))}"
        f"；损失率最差一年 {pct(cycle.get('worst_loss_ratio'))}{insufficient}）",
        "三档价值（元/股）："
        f"悲观 {_tier_text(valuation, 'pessimistic')}"
        f"（悲观 ROE {pct(roe.get('pessimistic'))}{trend}；"
        f"压力损失 {money(valuation.get('stress_loss_per_share'))} 元/股，全额从悲观价值扣）"
        f"｜基准 {_tier_text(valuation, 'base')}（基准 ROE）"
        f"｜乐观 {_tier_text(valuation, 'optimistic')}（最新报告 ROE）",
        _entry_or_value_line(valuation, in_pool=in_pool),
        _cost_of_equity_line(valuation),
        "敏感度（基准价值）：" + cost + "｜" + falloff,
    ]


def _normalized_detail_line(valuation: dict[str, Any], cycle: dict[str, Any]) -> str:
    """基准 ROE 的中间数：正常化税前利润与「报告 ROE × 正常化税前 ÷ 营业利润」。"""
    normalized = valuation.get("normalized") or {}
    roe = valuation.get("roe") or {}
    return (
        f"- 正常化税前利润 {money(normalized.get('pretax'))} 元"
        f"（min（PPOP {money(cycle.get('ppop'))} ×（1 − 平均损失率），最新营业利润 {money(cycle.get('operate_profit'))}））；"
        f"基准 ROE {pct(roe.get('base'), 2)}"
        f"（＝最新报告 ROE {pct(valuation.get('reported_roe'), 2)} × 正常化税前 ÷ 最新营业利润）"
    )


def _pessimistic_detail_line(valuation: dict[str, Any]) -> str:
    """悲观档的两个来源：近 3 年 ROE 按比例外推与一次性信用冲击。"""
    if valuation.get("pessimistic_trend_applied"):
        trend = "最新报告 ROE 低于 3 年前，悲观 ROE ＝ 基准 ROE ×（最新 ÷ 3 年前）"
    elif valuation.get("pessimistic_trend_missing"):
        trend = "ROE 历史缺，悲观未外推（悲观 ROE 等于基准 ROE）"
    else:
        trend = "ROE 未下滑，悲观 ROE 等于基准 ROE"
    return (
        f"- 悲观档：{trend}；悲观 ROE {pct((valuation.get('roe') or {}).get('pessimistic'), 2)}；"
        f"一次性压力损失 {money(valuation.get('stress_loss_per_share'))} 元/股"
        "（8.25% 不良 × 45% LGD − 拨贷比 × 贷款总额，税后；从悲观价值全额扣，不调整 B）"
    )


def _valuation_detail_lines(valuation: dict[str, Any], *, in_pool: bool) -> list[str]:
    """--detail：v2.3 的每个中间数与出处；池外银行不把悲观价值叫买点线。"""
    cycle = valuation.get("cycle") or {}
    roe = valuation.get("roe") or {}
    cost, falloff = _sensitivity_texts(valuation, valuation.get("sensitivities") or {})
    base_roe = roe.get("base")
    growth = pct(valuation.get("growth"))
    entry_label = "（买点线）" if in_pool else ""
    if base_roe is not None and base_roe <= 0:
        formula = f"- 每股价值公式：基准 ROE ≤ 0，不给价（正常化后不盈利）；g {growth}"
    elif valuation.get("falloff_applicable"):
        formula = (
            f"- 每股价值公式：B ＋ Σ 超额回报现值；回落期 {valuation.get('falloff_years')} 年"
            f"（第 1 年的超额回报线性回落到第 T 年的 0）；g {growth}"
        )
    else:
        formula = (
            f"- 每股价值公式：B × 基准 ROE ÷ k（基准 ROE ≤ k，增长不计价值）；g {growth}"
        )
    return [
        f"- 普通股净资产：{money(valuation.get('common_equity'))} 元（归母净资产 − 其他权益工具）",
        f"- 普通股每股净资产 B：{money(valuation.get('bvps'))} 元",
        f"- 最新财年：PPOP＝营业利润＋减值损失＝{money(cycle.get('ppop'))} 元；"
        f"基本每股收益 {money(cycle.get('eps_basic'))} 元；"
        f"加权 ROE（最新）{pct(cycle.get('weighted_roe'), 2)}、"
        f"（{cycle.get('prior_year')} 年）{pct(cycle.get('prior_weighted_roe'), 2)}",
        _loss_ratio_text(cycle),
        _normalized_detail_line(valuation, cycle),
        f"- 基准 ROE {pct(base_roe, 2)}（最差年下限：{_floor_phrase(valuation) or '未触发'}）；"
        f"最新报告 ROE {pct(valuation.get('reported_roe'), 2)}；"
        f"过去 10 年最差年 {pct((valuation.get('base_roe_floor') or {}).get('worst_reported'), 2)}",
        _pessimistic_detail_line(valuation),
        formula,
        f"- 基准价值 {_tier_text(valuation, 'base', with_unit=True)}；"
        f"悲观 {_tier_text(valuation, 'pessimistic', with_unit=True)}{entry_label}；"
        f"乐观 {_tier_text(valuation, 'optimistic', with_unit=True)}",
        _cost_of_equity_detail_line(valuation),
        f"- 行情新鲜度：{_freshness_line(valuation)}",
        f"- 市场隐含 ROE：{pct(valuation.get('implied_roe'), 2)}"
        "（解 价值（B，ROE）＝ 现价；ROE ≤ k 时即市净率 × k）",
        f"- 市场隐含资金成本：{pct(valuation.get('implied_cost_of_equity'), 2)}"
        "（解 价值（B，基准 ROE，k）＝ 现价）",
        f"- 敏感度：{cost}；{falloff}",
    ]


def _indicator_facts_line(basics: dict[str, Any]) -> str:
    """报表事实一行：股息率、ROE、不良率、拨备覆盖率、核心一级。"""
    return (
        f"股息率 {pct(basics['dividend_yield'])}｜净资产收益率 {pct(basics['roe'])}"
        f"｜不良率 {basics['npl'] if basics['npl'] is not None else '—'}%"
        f"｜拨备覆盖率 {basics['provision'] if basics['provision'] is not None else '—'}%"
        f"｜核心一级 {basics['cet1'] if basics['cet1'] is not None else '—'}%"
    )


def _fact_detail_lines(basics: dict[str, Any]) -> list[str]:
    """--detail：报表事实（股本、归母净资产、派息率），不含估值中间数。"""
    inputs = basics["inputs"]
    return [
        f"- 总股本：{basics['shares']:,.0f}" if basics["shares"] else "- 总股本：—",
        f"- 快照 2025 年报归母净资产（仅参考）：{basics['equity']:,.0f} 元（{basics['equity_basis']}）"
        if basics["equity"] else "- 快照 2025 年报归母净资产（仅参考）：—",
        f"- 近 3 年派息率：{float(inputs['payout_3y']):.1%}" if inputs and inputs.get("payout_3y") else "- 近 3 年派息率：—",
    ]


def _bank_formal_lines(
    service, code: str, valuation: dict[str, Any], basics: dict[str, Any],
) -> list[str]:
    """银行池正式结论卡片的正文（结论、价格、指标、v2.3 数字、来源）；v2.3 待审查，不写账本。"""
    price = valuation.get("price")
    price_date = valuation.get("price_date")
    threshold = valuation.get("threshold_price")
    conclusion = valuation.get("conclusion")
    distance = ((float(price) / float(threshold) - 1.0) * 100.0
                if price is not None and threshold is not None and threshold > 0 else None)
    headline, reason = FORMAL_HEADLINES[conclusion]
    note = conclusion_note(conclusion)
    critical_items = (valuation.get("critical") or {}).get("items") or []
    indicator = basics["indicator"]
    pb_text = f"{basics['pb']:.2f} 倍" if basics["pb"] is not None else "—"
    return [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：{headline}** — {reason}",
        *([note] if note else []),
        *([f"临界：{'；'.join(critical_items)}"] if critical_items else []),
        _market_bet_line(valuation),
        "",
        f"现价 {money(price)} 元（{price_date or '日期未知'}）｜买点线 {money(threshold)} 元｜距买点线 {pct_number(distance)}",
        *([service.market.batch.report_note(code)] if service.market.batch.report_note(code) else []),
        POLICY_LABEL,
        "关键指标："
        f"市净率 {pb_text}｜股息率 {pct(basics['dividend_yield'])}｜"
        f"不良率 {indicator.get('npl_ratio') or '—'}%｜拨备覆盖率 {indicator.get('provision_coverage') or '—'}%｜"
        f"核心一级 {indicator.get('core_tier1_ratio') or '—'}%",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；"
        "每股净资产 =（归母净资产 − 其他权益工具）÷ 股本（与银行 v2.3 估值同口径）。",
        *_value_number_lines(valuation, in_pool=True),
        "说明：三档价值（包括买点线＝悲观价值）都直接受资金成本 k 影响；k 的取法正在修补。",
        f"为什么：买点线＝悲观价值（不再另打安全边际折扣）；{reason}",
        bank_history.one_line(code),
        f"它是什么：银行池成员｜所有制 {basics['ownership']}｜周期属性 {cycle_text('bank')}｜等级 B（银行池最高等级）",
        "局限：关注类、房地产与城投敞口暂无结构化数据；损失率含非贷款资产减值，结果偏保守；报表坏账可能低估；只能前向验证。",
        f"来源与日期：财务截至 2025-12-31（2025 年报 / 2026 三季报）"
        f"｜行情 腾讯财经（{price_date or '—'}）；"
        f"{POLICY_NAME}（{POLICY_STATUS_TEXT}）。",
        "不构成投资建议。",
    ]


def _detail_lines(
    basics: dict[str, Any], valuation: dict[str, Any]
) -> list[str]:
    """--detail：共享的银行明细（报表事实与 v2.3 估值中间数）。"""
    return [
        "",
        "【详情】",
        *_fact_detail_lines(basics),
        *_valuation_detail_lines(valuation, in_pool=basics["in_pool"]),
    ]


def bank_formal_card(
    service,
    target: Target,
    valuation: dict[str, Any],
    basics: dict[str, Any],
    *,
    detail: bool = False,
) -> dict[str, Any]:
    """银行池正式结论卡片；有机械档位时使用（v2.3 待审查，不写正式账本）。"""
    code = target.code
    lines = _bank_formal_lines(service, code, valuation, basics)
    if detail:
        lines += _detail_lines(basics, valuation)
    return {
        "markdown": "\n".join(lines),
        "data": {
            "code": code,
            "conclusion": valuation.get("conclusion"),
            "company_type": basics["company_type"],
            "in_bank_pool": True,
            "price": valuation.get("price"),
            "price_date": valuation.get("price_date"),
            "threshold_price": valuation.get("threshold_price"),
            "values": valuation.get("values") or {},
            "implied_roe": valuation.get("implied_roe"),
        },
    }


def bank_pool_condition_lines(service, code: str) -> list[str]:
    """非银行池银行：逐条给出未通过/待定/未检验的银行池条件（条件、实际值、阈值、状态）。"""
    try:
        result = company_result(service, "bank", code)
    except Exception:  # noqa: BLE001 - 评估失败时不给条件，避免编造
        return []
    if result is None:
        return []
    failing = [item for item in result.conditions if item.status == "fail"]
    pending = [item for item in result.conditions if item.status == "pending"]
    untested = [item for item in result.conditions if item.status == "untested"]
    lines: list[str] = []
    if failing:
        lines.append(f"未通过银行池条件（{len(failing)} 项）：")
        for item in failing[:8]:
            lines.append(f"- {plain_condition_label(item.label)}：{item.reason}")
    elif result.status == "out_of_scope" and result.reason:
        lines.append(f"未通过银行池条件：范围外——{result.reason}")
    if pending:
        lines.append(
            "待定银行池条件："
            + "；".join(
                f"{plain_condition_label(item.label)}（{item.reason}）" for item in pending
            )
        )
    if untested:
        lines.append(
            "未检验银行池条件："
            + "、".join(plain_condition_label(item.label) for item in untested)
        )
    return lines


def _undetermined_card_data(service, code: str, basics: dict[str, Any]) -> dict[str, Any]:
    """没有正式结论的银行卡片 data：结论为无法判断，只带报表事实。"""
    return {
        "code": code,
        "conclusion": "undetermined",
        "company_type": classify_company_type(code, service.pool_sets),
        "in_bank_pool": basics["in_pool"],
        "pb": basics["pb"],
        "dividend_yield": basics["dividend_yield"],
        "roe": basics["roe"],
        "npl": basics["npl"],
        "provision": basics["provision"],
        "cet1": basics["cet1"],
        "ownership": basics["ownership"],
    }


def _bank_value_only_lines(
    service, code: str, basics: dict[str, Any]
) -> list[str]:
    """池外或没有正式结论的银行：只给公开指标与 v2.3 价值数字，结论「无法判断」并写明原因。"""
    valuation = basics["valuation"]
    in_pool = basics["in_pool"]
    freshness = valuation.get("price_freshness") or {}
    if not in_pool:
        conclusion_text = "池外，未通过入池筛选，数字不构成买点。"
        why_text = "为什么：非银行池未通过银行池规则，只展示公开指标与 v2.3 价值数字，不给买卖结论。"
    elif valuation.get("cost_of_equity") is None:
        conclusion_text = "缺资金成本锚定，暂不给正式结论。"
        why_text = "为什么：银行资金成本 k 还没锚定，先跑 ./update --bank-k-anchor（不回退旧 k）。"
    elif freshness.get("status") == "stale":
        conclusion_text = "行情过期，暂不给正式结论。"
        why_text = "为什么：行情日期距分析日超过个股同一新鲜度规则的交易日上限，只展示数字、不给结论。"
    elif not valuation.get("data_complete"):
        conclusion_text = "银行数据不完整，暂不给正式结论。"
        why_text = "为什么：银行证据不齐全或周期数据不足，只展示公开指标与 v2.3 价值数字，不给买卖结论。"
    else:
        conclusion_text = "银行价值不可解释，暂不给正式结论。"
        why_text = "为什么：银行估值按现行规则算不出可解释的价值，只展示公开指标与 v2.3 价值数字，不给买卖结论。"
    pb = basics["pb"]
    return [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：无法判断** — {conclusion_text}",
        *(_undetermined_reason_lines(valuation) if in_pool else []),
        _market_bet_line(valuation),
        "",
        f"是否在银行池：{'是' if in_pool else '否'}（银行池共 {len(service.pool_sets['bank'])} 家）"
        f"｜现价 {money(basics['price'])} 元（{basics['price_date'] or '日期未知'}）",
        f"关键指标：市净率 {pb:.2f} 倍" if pb is not None else "关键指标：市净率 —",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；每股净资产 =（归母净资产 − 其他权益工具）÷ 股本"
        + ("（与银行 v2.3 估值同口径）。" if pb is not None else "；该行普通股每股净资产缺失，市净率暂不展示。"),
        _indicator_facts_line(basics),
        *_value_number_lines(valuation, in_pool=in_pool),
        bank_history.one_line(code),
        why_text,
        *bank_pool_condition_lines(service, code),
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {basics['ownership']}"
        f"｜周期属性 {cycle_text('bank')}｜{'等级 B（银行池最高等级）' if in_pool else '等级 —（非银行池不评等级）'}",
        "局限：关注类、房地产与城投敞口暂无结构化数据；损失率含非贷款资产减值，结果偏保守；报表坏账可能低估；只能前向验证。",
        f"来源与日期：财务截至 2025-12-31（2025 年报 / 2026 三季报）"
        f"｜行情 腾讯财经（{basics['price_date'] or '—'}）；"
        f"{POLICY_NAME}（{POLICY_STATUS_TEXT}）。",
        "不构成投资建议。",
    ]


def _undetermined_reason_lines(valuation: dict[str, Any]) -> list[str]:
    """池内银行无法判断时写明原因（如悲观档正常化后不盈利，买点线不存在）。"""
    reasons = [str(reason) for reason in valuation.get("reasons") or []]
    return [f"无法判断原因：{'；'.join(reasons)}"] if reasons else []


def _bank_value_only_card(
    service, code: str, basics: dict[str, Any], *, detail: bool
) -> dict[str, Any]:
    """池外、缺锚定、行情过期或数据不足的银行：只列数字，结论「无法判断」并写明原因。"""
    valuation = basics["valuation"]
    lines = _bank_value_only_lines(service, code, basics)
    if detail:
        lines += _detail_lines(basics, valuation)
    return {
        "markdown": "\n".join(lines),
        "data": _undetermined_card_data(service, code, basics),
    }


def bank_card(service, target: Target | None, *, detail: bool = False) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    code = target.code
    inputs = bank_inputs(service).get(code)
    in_pool = code in service.pool_sets["bank"]
    if inputs is None and not in_pool:
        return stock_card(service, target, detail=detail, bank_without_inputs=True)
    basics = bank_basics(service, code, inputs, in_pool)
    basics["company_type"] = classify_company_type(code, service.pool_sets)
    valuation = basics["valuation"]
    if in_pool and valuation and valuation.get("conclusion") in FORMAL_CONCLUSIONS:
        return bank_formal_card(service, target, valuation, basics, detail=detail)
    return _bank_value_only_card(service, code, basics, detail=detail)


__all__ = [
    "bank_card",
    "bank_formal_card",
    "bank_pool_condition_lines",
    "is_bank",
]

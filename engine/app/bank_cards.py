"""银行卡片：银行专用估值与报表事实排成文字；所有函数第一个参数是服务对象。

结论由 engine/valuation/bank.py 算，记账由 engine/ledger/records.py 写；
银行数据读取见 engine/app/bank_data.py。银行估值政策未批准（草案）时卡片只展示
报表事实（市净率、ROE、不良率、拨备覆盖率、股息率、核心一级），不展示 v2.2 的
价值、买点线、敏感度与「市场在赌什么」，也不写正式账本。
"""

from __future__ import annotations

from typing import Any

from engine.app.bank_data import bank_basics, bank_inputs
from engine.app.cards import help_card
from engine.app.company_type import classify as classify_company_type
from engine.app.company_type import hint_line, type_line
from engine.app.formatting import (
    BANK_VALUATION_REVIEW_NOTE,
    money,
    pct,
    pct_number,
    plain_condition_label,
)
from engine.app.intent import Intent
from engine.app.plain import cycle_text
from engine.app.resolve import Target
from engine.app.stock_cards import company_result, stock_card
from engine.ledger.records import bank_formal_enabled, record_bank
from engine.valuation import bank as bank_history
from engine.valuation.reverse import ImpliedImpairment, bank_reverse

FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")
FORMAL_HEADLINES = {
    "candidate_buy_point": ("候选买点", "现价不高于买点线（悲观价值）。"),
    "wait": ("等待", "现价高于买点线、不高于乐观价值。"),
    "avoid": ("回避", "现价高于乐观价值，按规则判回避。"),
}
MARKET_BET_PREFIX = "市场在赌什么："
NO_PRICE_TEXT = "正常化后不盈利，不给价"
POLICY_NAME = "银行专用估值政策 v2.2"
POLICY_APPROVED_TEXT = "已批准"
BANK_PENDING_CONCLUSION = "银行估值重做中，暂不给价值与结论"
BANK_PENDING_NOTE = (
    "说明：银行估值 v2.2 草案 2026-11-25 独立审查未通过，按修订 3 重做；"
    "重做并审查通过前只展示报表事实，不展示价值、买点线与敏感度。"
)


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


def _provision_gap_text(valuation: dict[str, Any]) -> str:
    """按披露数据算的拨备缺口；算不出时写缺哪几项，不填空数。"""
    per_share = valuation.get("provision_gap_per_share")
    if per_share is None:
        missing = valuation.get("cycle", {}).get("missing") or ["拨备数据"]
        return f"按披露数据算的拨备缺口 —（缺 {'、'.join(missing)}）"
    suffix = "（按披露数据已覆盖）" if per_share == 0 else ""
    return f"按披露数据算的拨备缺口 {money(per_share)} 元/股{suffix}"


def _market_bet_line(reverse: ImpliedImpairment, valuation: dict[str, Any]) -> str:
    """「市场在赌什么」一行：v2.2 基准价值反推隐含减值，并排写按披露数据算的拨备缺口。"""
    gap_text = _provision_gap_text(valuation)
    if reverse.status == "no_inputs":
        return f"{MARKET_BET_PREFIX}暂无银行估值输入，不给价值数字。"
    base_roe = (valuation.get("roe") or {}).get("base")
    if reverse.status == "not_computed" and base_roe is not None and base_roe <= 0:
        return f"{MARKET_BET_PREFIX}基准档{NO_PRICE_TEXT}，无法反推市场隐含减值；{gap_text}。"
    if reverse.status == "not_computed":
        return f"{MARKET_BET_PREFIX}{'；'.join(reverse.missing) or '数据不足'}，不计算。"
    returns = (
        f"按现价隐含回报 {pct(reverse.implied_return)}，"
        f"模型资金成本 {pct(reverse.cost_of_equity)}"
    )
    if reverse.status == "no_impairment":
        return f"{MARKET_BET_PREFIX}现价不低于模型合理价，市场没有要求减值；{gap_text}；{returns}。"
    impairment = round(reverse.impairment * 100)
    return (
        f"{MARKET_BET_PREFIX}按现价，账面净资产只按约 {100 - impairment}% 算才值这个价"
        f"（市场隐含减值 {impairment}%）；{gap_text}；{returns}。"
    )


def _reverse_detail_lines(reverse: ImpliedImpairment) -> list[str]:
    """--detail：列出反推用到的每个数和出处。"""
    lines = [f"- {MARKET_BET_PREFIX}（按现价反推）"]
    if reverse.status == "no_inputs":
        return lines + ["  - 这家银行没有银行估值输入：不给价值数字。"]
    if reverse.missing:
        lines.append(f"  - 未计算原因：{'；'.join(reverse.missing)}")
    if reverse.bvps is not None:
        lines.append(
            f"  - 普通股口径每股净资产 {money(reverse.bvps)} 元"
            "（=（归母净资产 − 其他权益工具）÷ 股本）"
        )
    if reverse.fair_value is not None:
        pb_text = f"，对应市净率 {reverse.fair_pb:.2f} 倍" if reverse.fair_pb is not None else ""
        lines.append(
            f"  - 基准价值 {money(reverse.fair_value)} 元/股（政策 bank-valuation-v2.2{pb_text}）"
        )
    if reverse.price is not None:
        lines.append(
            f"  - 现价 {money(reverse.price)} 元（腾讯财经 {reverse.price_date or '日期未知'}）"
        )
    if reverse.impairment is not None:
        lines.append(f"  - 隐含减值 h＝1 − 现价 ÷ 基准价值＝{reverse.impairment:.1%}")
    lines.append(
        f"  - 按现价隐含回报 {pct(reverse.implied_return)}"
        "（v2.2 模型：正常化净资产收益率保持、按现价买入，描述性）；"
        f"模型资金成本 k {pct(reverse.cost_of_equity, 2)}"
    )
    return lines


def _credit_cost_text(cycle: dict[str, Any]) -> str:
    """逐年信用成本一行；没有数据时写原因。"""
    rows = cycle.get("credit_costs") or []
    if not rows:
        return "逐年信用成本：—（" + "；".join(cycle.get("missing") or ["周期表没有数据"]) + "）"
    parts = [f"{int(year)} {value:.2%}" for year, value in rows]
    return f"逐年信用成本：{'、'.join(parts)}"


def _sensitivity_texts(
    valuation: dict[str, Any], sensitivity: dict[str, Any]
) -> tuple[str, str]:
    """两组敏感度：银行溢价照算；回落期在正常化 ROE ≤ k 时没有意义，写不适用。"""
    base_roe = (valuation.get("roe") or {}).get("base")
    if base_roe is not None and base_roe <= 0:
        premium = f"银行溢价 1pp / 3pp → {NO_PRICE_TEXT}"
    else:
        premium = (f"银行溢价 1pp → {money(sensitivity.get('premium_low'))} 元；"
                   f"3pp → {money(sensitivity.get('premium_high'))} 元")
    if base_roe is None:
        falloff = "回落期 5 年 / 15 年 → 不适用（正常化 ROE 缺失）"
    elif not valuation.get("falloff_applicable"):
        falloff = "回落期 5 年 / 15 年 → 不适用（回报低于资金成本，不假设回升）"
    else:
        falloff = (f"回落期 5 年 → {money(sensitivity.get('falloff_short'))} 元；"
                   f"15 年 → {money(sensitivity.get('falloff_long'))} 元")
    return premium, falloff


def _tier_text(valuation: dict[str, Any], name: str, *, with_unit: bool = False) -> str:
    """一档价值：正常化 ROE ≤ 0 时不给价并写明原因；其余缺数写「—」。"""
    value = (valuation.get("values") or {}).get(name)
    if value is not None:
        return f"{money(value)} 元" if with_unit else money(value)
    roe = (valuation.get("roe") or {}).get(name)
    return NO_PRICE_TEXT if roe is not None and roe <= 0 else "—"


def _buy_point_line(valuation: dict[str, Any]) -> str:
    """买点线＝悲观价值；悲观档不给价（正常化后不盈利）时买点线不存在。"""
    threshold = valuation.get("threshold_price")
    if threshold is not None:
        return f"买点线 {money(threshold)} 元/股（＝悲观价值，最差连续 3 年信用成本）"
    pessimistic_roe = (valuation.get("roe") or {}).get("pessimistic")
    if pessimistic_roe is not None and pessimistic_roe <= 0:
        return f"买点线不存在（悲观档{NO_PRICE_TEXT}）"
    return "买点线 — 元/股（＝悲观价值，最差连续 3 年信用成本）"


def _v22_number_lines(valuation: dict[str, Any]) -> list[str]:
    """v2.2 的数字区：调整后净资产、正常化净资产收益率、三档价值、买点线与两组敏感度。"""
    cycle = valuation.get("cycle") or {}
    roe = valuation.get("roe") or {}
    premium, falloff = _sensitivity_texts(valuation, valuation.get("sensitivities") or {})
    insufficient = (f"；周期数据不足（可用 {cycle.get('years')} 年，至少 7 年），基准情景用可得年份平均"
                    if cycle.get("insufficient") else "")
    return [
        f"调整后每股净资产 {money(valuation.get('adjusted_bvps'))} 元"
        f"（普通股每股净资产 {money(valuation.get('bvps'))} 元 − 拨备缺口 ×（1 − 25%）÷ 股本）",
        f"正常化净资产收益率 {pct(roe.get('base'))}（10 年平均信用成本 {pct(cycle.get('average_credit_cost'))}"
        f"；最差连续 3 年 {pct(cycle.get('worst_three_credit_cost'))}；最好连续 3 年 {pct(cycle.get('best_three_credit_cost'))}{insufficient}）",
        "三档价值（元/股，按不同信用成本）："
        f"悲观 {_tier_text(valuation, 'pessimistic')}（最差连续 3 年信用成本）｜基准 {_tier_text(valuation, 'base')}（10 年平均信用成本）"
        f"｜乐观 {_tier_text(valuation, 'optimistic')}（最好连续 3 年信用成本）",
        _buy_point_line(valuation),
        "敏感度（基准价值）：" + premium,
        "敏感度（基准价值）：" + falloff,
    ]


def _valuation_detail_lines(valuation: dict[str, Any]) -> list[str]:
    """--detail：v2.2 的每个中间数与出处。"""
    cycle = valuation.get("cycle") or {}
    roe = valuation.get("roe") or {}
    premium, falloff = _sensitivity_texts(valuation, valuation.get("sensitivities") or {})
    base_roe = roe.get("base")
    growth = pct(valuation.get("growth"))
    if base_roe is not None and base_roe <= 0:
        formula = f"- 每股价值公式：正常化 ROE ≤ 0，不给价（正常化后不盈利）；g {growth}"
    elif valuation.get("falloff_applicable"):
        formula = (f"- 每股价值公式：调整后每股净资产＋Σ 超额回报现值；回落期 {valuation.get('falloff_years')} 年"
                   f"（第 1 年的超额回报线性回落到第 T 年的 0）；g {growth}")
    else:
        formula = (f"- 每股价值公式：调整后每股净资产 × 正常化 ROE ÷ k"
                   f"（正常化 ROE ≤ k，增长不计价值）；g {growth}")
    return [
        f"- 普通股净资产：{money(valuation.get('common_equity'))} 元（归母净资产 − 其他权益工具）",
        f"- 普通股口径每股净资产：{money(valuation.get('bvps'))} 元（=（归母净资产 − 其他权益工具）÷ 股本）",
        f"- 拨备缺口：{money(valuation.get('provision_gap'))} 元（＝问题贷款 max（不良，逾期）× 45% − 拨贷比 × 贷款总额，缺口小于 0 记 0）"
        f"；每股 {money(valuation.get('provision_gap_per_share'))} 元",
        f"- 不良贷款 {money(cycle.get('latest_npl'))} 元；逾期贷款 {money(cycle.get('latest_overdue'))} 元；"
        f"拨贷比 {pct(float(cycle.get('latest_provision_ratio') or 0) / 100.0, 2)}",
        _credit_cost_text(cycle),
        f"- 拨备前利润 PPOP＝营业利润＋减值损失＝{money(cycle.get('ppop'))} 元；"
        f"最新财年税率 {pct(cycle.get('tax_rate'))}；归母比例 {pct(cycle.get('parent_ratio'))}",
        f"- 正常化归母净利润（基准/悲观/乐观）：{money((valuation.get('normalized_profit') or {}).get('base'))}"
        f"／{money((valuation.get('normalized_profit') or {}).get('pessimistic'))}"
        f"／{money((valuation.get('normalized_profit') or {}).get('optimistic'))} 元",
        f"- 正常化净资产收益率（基准/悲观/乐观）：{pct(roe.get('base'), 2)}／{pct(roe.get('pessimistic'), 2)}／{pct(roe.get('optimistic'), 2)}",
        formula,
        f"- 基准价值 {_tier_text(valuation, 'base', with_unit=True)}；"
        f"悲观 {_tier_text(valuation, 'pessimistic', with_unit=True)}（买点线）；乐观 {_tier_text(valuation, 'optimistic', with_unit=True)}",
        f"- 敏感度：{premium}；{falloff}",
    ]


def _indicator_facts_line(basics: dict[str, Any]) -> str:
    """报表事实一行：股息率、ROE、不良率、拨备覆盖率、核心一级。"""
    return (
        f"股息率 {pct(basics['dividend_yield'])}｜净资产收益率 {pct(basics['roe'])}"
        f"｜不良率 {basics['npl'] if basics['npl'] is not None else '—'}%"
        f"｜拨备覆盖率 {basics['provision'] if basics['provision'] is not None else '—'}%"
        f"｜核心一级 {basics['cet1'] if basics['cet1'] is not None else '—'}%"
    )


def _pb_rule_line(basics: dict[str, Any]) -> str:
    """市净率口径：只有口径，不引用 v2.2。"""
    pb = basics["pb"]
    return (
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；"
        "每股净资产 =（归母净资产 − 其他权益工具）÷ 股本"
        + ("。" if pb is not None else "；该行普通股每股净资产缺失，市净率暂不展示。")
    )


def _fact_detail_lines(basics: dict[str, Any]) -> list[str]:
    """--detail：报表事实（股本、归母净资产、派息率），不含 v2.2 中间数。"""
    inputs = basics["inputs"]
    return [
        f"- 总股本：{basics['shares']:,.0f}" if basics["shares"] else "- 总股本：—",
        f"- 快照 2025 年报归母净资产（仅参考）：{basics['equity']:,.0f} 元（{basics['equity_basis']}）"
        if basics["equity"] else "- 快照 2025 年报归母净资产（仅参考）：—",
        f"- 近 3 年派息率：{float(inputs['payout_3y']):.1%}" if inputs and inputs.get("payout_3y") else "- 近 3 年派息率：—",
    ]


def _bank_formal_lines(
    service, code: str, valuation: dict[str, Any], basics: dict[str, Any],
    reverse: ImpliedImpairment,
) -> list[str]:
    """银行池正式结论卡片的正文（结论、价格、指标、v2.2 数字、来源）。仅在政策已批准时使用。"""
    price = valuation.get("price")
    price_date = valuation.get("price_date")
    threshold = valuation.get("threshold_price")
    conclusion = valuation.get("conclusion")
    distance = ((float(price) / float(threshold) - 1.0) * 100.0
                if price is not None and threshold is not None and threshold > 0 else None)
    headline, reason = FORMAL_HEADLINES[conclusion]
    indicator = basics["indicator"]
    pb_text = f"{basics['pb']:.2f} 倍" if basics["pb"] is not None else "—"
    return [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：{headline}** — {reason}",
        _market_bet_line(reverse, valuation),
        "",
        f"现价 {money(price)} 元（{price_date or '日期未知'}）｜买点线 {money(threshold)} 元｜距买点线 {pct_number(distance)}",
        *([service.market.batch.report_note(code)] if service.market.batch.report_note(code) else []),
        f"正式结论（{POLICY_NAME}，{POLICY_APPROVED_TEXT}）",
        f"提示：{BANK_VALUATION_REVIEW_NOTE}。",
        "关键指标："
        f"市净率 {pb_text}｜股息率 {pct(basics['dividend_yield'])}｜"
        f"不良率 {indicator.get('npl_ratio') or '—'}%｜拨备覆盖率 {indicator.get('provision_coverage') or '—'}%｜"
        f"核心一级 {indicator.get('core_tier1_ratio') or '—'}%",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；"
        "每股净资产 =（归母净资产 − 其他权益工具）÷ 股本（与银行 v2.2 估值同口径）。",
        *_v22_number_lines(valuation),
        f"为什么：买点线＝悲观价值（不再另打安全边际折扣）；{reason}",
        bank_history.one_line(code),
        f"它是什么：银行池成员｜所有制 {basics['ownership']}｜周期属性 {cycle_text('bank')}｜等级 B（银行池最高等级）",
        "局限：关注类：暂无结构化数据；信用减值含非贷款资产减值，结果偏保守；报表坏账可能低估；只能前向验证。",
        f"来源与日期：行情 腾讯财经（{price_date or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        f"{POLICY_NAME}（{POLICY_APPROVED_TEXT}）。",
        "不构成投资建议。",
    ]


def _detail_lines(
    basics: dict[str, Any], valuation: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    """--detail：共享的银行明细（报表事实、v2.2 中间数、反推）。"""
    return [
        "",
        "【详情】",
        *_fact_detail_lines(basics),
        *_valuation_detail_lines(valuation),
        *_reverse_detail_lines(reverse),
    ]


def bank_formal_card(
    service,
    target: Target,
    valuation: dict[str, Any],
    basics: dict[str, Any],
    *,
    detail: bool = False,
) -> dict[str, Any]:
    """银行池正式结论卡片；只在银行估值政策已批准时调用。"""
    code = target.code
    reverse = bank_reverse(valuation)
    lines = _bank_formal_lines(service, code, valuation, basics, reverse)
    if detail:
        lines += _detail_lines(basics, valuation, reverse)
    ledger = None
    if service.write_ledger:
        ledger = record_bank(
            valuation,
            ledger_path=service.write_ledger_path,
            analysis_date=service.analysis_date.isoformat(),
            price_date=basics["price_date"],
            use_live_quotes=service.market.use_live_quotes,
        )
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
            "implicit_return": valuation.get("implicit_return"),
            "ledger": ledger,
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


def _bank_fact_lines(service, code: str, basics: dict[str, Any]) -> list[str]:
    """草案未批准时的银行卡片：只展示报表事实，不展示 v2.2 价值、买点线与「市场在赌什么」。"""
    in_pool = basics["in_pool"]
    pb = basics["pb"]
    return [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：{BANK_PENDING_CONCLUSION}** — 只展示报表事实，不作买卖依据。",
        *([f"提示：{BANK_VALUATION_REVIEW_NOTE}。"] if in_pool else []),
        "",
        f"是否在银行池：{'是' if in_pool else '否'}（银行池共 {len(service.pool_sets['bank'])} 家）"
        f"｜现价 {money(basics['price'])} 元（{basics['price_date'] or '日期未知'}）",
        f"关键指标：市净率 {pb:.2f} 倍" if pb is not None else "关键指标：市净率 —",
        _pb_rule_line(basics),
        _indicator_facts_line(basics),
        *bank_pool_condition_lines(service, code),
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {basics['ownership']}"
        f"｜周期属性 {cycle_text('bank')}｜{'等级 B（银行池最高等级）' if in_pool else '等级 —（非银行池不评等级）'}",
        "局限：关注类：暂无结构化数据；报表坏账可能低估；只能前向验证。",
        BANK_PENDING_NOTE,
        f"来源与日期：行情 腾讯财经（{basics['price_date'] or '—'}）；财务 东方财富 2025 年报 / 2026 三季报。",
        "不构成投资建议。",
    ]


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


def _bank_fact_card(
    service, code: str, basics: dict[str, Any], *, detail: bool
) -> dict[str, Any]:
    """草案未批准时的银行卡片结果；data 里结论为无法判断，不含任何 v2.2 数字。"""
    lines = _bank_fact_lines(service, code, basics)
    if detail:
        lines += ["", "【详情】", *_fact_detail_lines(basics)]
    return {
        "markdown": "\n".join(lines),
        "data": _undetermined_card_data(service, code, basics),
    }


def _bank_value_only_lines(
    service, code: str, basics: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    """政策已批准时的非正式结论（不在银行池或数据不完整）：只给公开指标与 v2.2 价值数字。"""
    valuation = basics["valuation"]
    in_pool = basics["in_pool"]
    if not in_pool:
        conclusion_text = "池外，不给正式结论（银行池外只展示价值数字与敏感度）。"
        why_text = "为什么：非银行池未通过银行池规则，只展示公开指标与 v2.2 价值数字，不给买卖结论。"
    elif not valuation.get("data_complete"):
        conclusion_text = "银行数据不完整，暂不给正式结论。"
        why_text = "为什么：银行证据不齐全或周期数据不足，只展示公开指标与 v2.2 价值数字，不给买卖结论。"
    else:
        conclusion_text = "银行价值不可解释，暂不给正式结论。"
        why_text = "为什么：银行估值按现行规则算不出可解释的价值，只展示公开指标与 v2.2 价值数字，不给买卖结论。"
    pb = basics["pb"]
    return [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：无法判断** — {conclusion_text}",
        *(_undetermined_reason_lines(valuation) if in_pool else []),
        _market_bet_line(reverse, valuation),
        *([f"提示：{BANK_VALUATION_REVIEW_NOTE}。"] if in_pool else []),
        "",
        f"是否在银行池：{'是' if in_pool else '否'}（银行池共 {len(service.pool_sets['bank'])} 家）"
        f"｜现价 {money(basics['price'])} 元（{basics['price_date'] or '日期未知'}）",
        f"关键指标：市净率 {pb:.2f} 倍" if pb is not None else "关键指标：市净率 —",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；每股净资产 =（归母净资产 − 其他权益工具）÷ 股本"
        + ("（与银行 v2.2 估值同口径）。" if pb is not None else "；该行普通股每股净资产缺失，市净率暂不展示。"),
        _indicator_facts_line(basics),
        *_v22_number_lines(valuation),
        bank_history.one_line(code),
        why_text,
        *bank_pool_condition_lines(service, code),
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {basics['ownership']}"
        f"｜周期属性 {cycle_text('bank')}｜{'等级 B（银行池最高等级）' if in_pool else '等级 —（非银行池不评等级）'}",
        "局限：关注类：暂无结构化数据；信用减值含非贷款资产减值，结果偏保守；报表坏账可能低估；只能前向验证。",
        f"来源与日期：行情 腾讯财经（{basics['price_date'] or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        f"{POLICY_NAME}（{POLICY_APPROVED_TEXT}）。",
        "不构成投资建议。",
    ]


def _undetermined_reason_lines(valuation: dict[str, Any]) -> list[str]:
    """池内银行无法判断时写明原因（如悲观档正常化后不盈利，买点线不存在）。"""
    reasons = [str(reason) for reason in valuation.get("reasons") or []]
    return [f"无法判断原因：{'；'.join(reasons)}"] if reasons else []


def _bank_value_only_card(
    service, code: str, basics: dict[str, Any], *, detail: bool
) -> dict[str, Any]:
    if not bank_formal_enabled():
        return _bank_fact_card(service, code, basics, detail=detail)
    valuation = basics["valuation"]
    reverse = bank_reverse(valuation)
    lines = _bank_value_only_lines(service, code, basics, reverse)
    if detail:
        lines += _detail_lines(basics, valuation, reverse)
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
    if (
        bank_formal_enabled()
        and in_pool
        and valuation
        and valuation.get("conclusion") in FORMAL_CONCLUSIONS
    ):
        return bank_formal_card(service, target, valuation, basics, detail=detail)
    return _bank_value_only_card(service, code, basics, detail=detail)


__all__ = [
    "BANK_PENDING_CONCLUSION",
    "bank_card",
    "bank_formal_card",
    "bank_pool_condition_lines",
    "is_bank",
]

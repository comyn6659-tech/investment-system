"""银行卡片：银行数据读取、银行专用估值取数、卡片文字；所有函数第一个参数是服务对象。

结论由 engine/valuation/bank.py 算，记账由 engine/ledger/records.py 写，本模块只把结果排成文字。
"""

from __future__ import annotations

from typing import Any

from engine.app.cards import help_card
from engine.app.company_type import (
    classify as classify_company_type,
    hint_line,
    type_line,
)
from engine.app.formatting import (
    BANK_VALUATION_REVIEW_NOTE,
    money,
    pct,
    pct_number,
    plain_condition_label,
)
from engine.app.intent import Intent
from engine.app.paths import (
    BANK_INDICATORS,
    BANK_INPUTS,
    BANK_OWNERSHIP,
    BANK_SNAPSHOT,
)
from engine.app.plain import cycle_text
from engine.app.resolve import Target
from engine.app.stock_cards import company_result, stock_card
from engine.ledger.records import record_bank
from engine.pools import read_table
from engine.valuation import bank as bank_history
from engine.valuation.bank import valuation_for as bank_valuation_for
from engine.valuation.numbers import to_float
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
POLICY_APPROVAL = "2026-11-25 起用；股东决定直接替换，AI 审查后确认"


def is_bank(service, target: Target | None) -> bool:
    if target is None:
        return False
    if target.code in service.pool_sets["bank"]:
        return True
    if target.code in bank_inputs(service):
        return True
    industry = service.market.batch.industry_for(target.code)
    return "银行" in (industry or "")


def bank_equity(service, code: str) -> float | None:
    if not hasattr(service, "_bank_balance"):
        service._bank_balance = {
            str(row["SECURITY_CODE"]).zfill(6): row
            for row in read_table(BANK_SNAPSHOT / "balance-2025.csv.gz")
        }
    row = service._bank_balance.get(code) or {}
    value = row.get("TOTAL_PARENT_EQUITY")
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def bank_indicator(service, code: str) -> dict[str, Any]:
    if not hasattr(service, "_bank_indicator_rows"):
        grouped: dict[str, list[dict]] = {}
        for row in read_table(BANK_INDICATORS):
            grouped.setdefault(str(row.get("code")).zfill(6), []).append(row)
        latest: dict[str, dict] = {}
        fill_fields = ("npl_ratio", "provision_coverage", "core_tier1_ratio")
        for key, items in grouped.items():
            items.sort(key=lambda row: str(row.get("report_date") or ""))
            current = dict(items[-1])
            for field in fill_fields:
                if current.get(field) not in (None, ""):
                    continue
                for previous in reversed(items[:-1]):
                    if previous.get(field) not in (None, ""):
                        current[field] = previous[field]
                        current[f"{field}_fallback_date"] = previous.get("report_date")
                        break
            latest[key] = current
        service._bank_indicator_rows = latest
    return service._bank_indicator_rows.get(code) or {}


def bank_ownership(service, code: str) -> str | None:
    if not hasattr(service, "_bank_ownership_map"):
        service._bank_ownership_map = {
            str(row["code"]).zfill(6): str(row.get("ownership") or "")
            for row in read_table(BANK_OWNERSHIP)
        }
    return service._bank_ownership_map.get(code)


def bank_inputs(service) -> dict[str, dict]:
    import csv
    import gzip

    if not hasattr(service, "_bank_rows"):
        with gzip.open(BANK_INPUTS, "rt", encoding="utf-8") as handle:
            service._bank_rows = {str(row["code"]).zfill(6): row for row in csv.DictReader(handle)}
    return service._bank_rows


def _bank_equity_basis(service, code: str, inputs: dict | None) -> tuple[float | None, str]:
    """归属母公司净资产；缺年报数时按「净利润 ÷ 加权 ROE」推算并注明口径。"""
    equity = bank_equity(service, code)
    if equity is not None or not inputs:
        return equity, "2025 年报归母净资产"
    net_profit = to_float(inputs.get("base_net_profit"))
    roe = to_float(inputs.get("roe_latest"))
    if net_profit is None or roe is None or roe <= 0:
        return None, "2025 年报归母净资产"
    return net_profit / roe, "2025 归母净利润 ÷ 加权净资产收益率推算"


def _bank_return_metrics(
    inputs: dict | None, *, price: float | None, shares: float | None
) -> tuple[float | None, float | None]:
    """股息率与最新 ROE：输入不全就留空，不做近似，也不吞掉说不清的错误。"""
    dividend_yield = None
    roe = None
    if not inputs:
        return dividend_yield, roe
    net_profit = to_float(inputs.get("base_net_profit"))
    payout = to_float(inputs.get("payout_3y"))
    if net_profit is None or payout is None:
        return dividend_yield, roe
    roe = to_float(inputs.get("roe_latest"))
    if price and shares:
        dividend_yield = (net_profit / shares) * payout / price
    return dividend_yield, roe


def _bank_basics(service, code: str, inputs: dict | None, in_pool: bool) -> dict[str, Any]:
    """一张卡片要用的全部银行数字：价格、股本、净资产、v2.2 估值、市净率、股息率与关键指标。"""
    quote = service.market.quote_for(code)
    price = quote.get("price") or (float(inputs["price"]) if inputs and inputs.get("price") else None)
    price_date = quote.get("price_date") or (inputs.get("price_date") if inputs else None)
    shares = (
        float(inputs["shares"])
        if inputs and inputs.get("shares")
        else service.market.batch.shares_for(code)
    )
    equity, equity_basis = _bank_equity_basis(service, code, inputs)
    dividend_yield, roe = _bank_return_metrics(inputs, price=price, shares=shares)
    valuation = bank_valuation_for(code, price=price, price_date=price_date)
    bank_row = service.pool_rows["bank"].get(code) or {}
    indicator = bank_indicator(service, code)
    ownership = (
        bank_ownership(service, code)
        or bank_row.get("ownership")
        or service.ownership.get(code)
        or "未标记"
    )
    return {
        "inputs": inputs,
        "in_pool": in_pool,
        "price": price,
        "price_date": price_date,
        "shares": shares,
        "equity": equity,
        "equity_basis": equity_basis,
        "valuation": valuation,
        "bvps": (valuation or {}).get("bvps") or to_float((inputs or {}).get("bvps")),
        "pb": (
            price / float((valuation or {}).get("bvps"))
            if price is not None and (valuation or {}).get("bvps") else None
        ),
        "dividend_yield": dividend_yield,
        "roe": roe,
        "indicator": indicator,
        "npl": indicator.get("npl_ratio") or bank_row.get("npl_ratio"),
        "provision": indicator.get("provision_coverage") or bank_row.get("provision_coverage"),
        "cet1": indicator.get("core_tier1_ratio") or bank_row.get("core_tier1_ratio"),
        "ownership": ownership,
    }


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


def _bank_formal_lines(
    service, code: str, valuation: dict[str, Any], basics: dict[str, Any],
    reverse: ImpliedImpairment,
) -> list[str]:
    """银行池正式结论卡片的正文（结论、价格、指标、v2.2 数字、来源）。"""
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
        f"正式结论（{POLICY_NAME}，{POLICY_APPROVAL}）",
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
        f"{POLICY_NAME}（{POLICY_APPROVAL}）。",
        "不构成投资建议。",
    ]


def _detail_lines(
    basics: dict[str, Any], valuation: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    """--detail：共享的银行明细（股本、净资产、派息、v2.2 中间数、反推）。"""
    inputs = basics["inputs"]
    return [
        "",
        "【详情】",
        f"- 总股本：{basics['shares']:,.0f}" if basics["shares"] else "- 总股本：—",
        f"- 快照 2025 年报归母净资产（仅参考）：{basics['equity']:,.0f} 元（{basics['equity_basis']}）"
        if basics["equity"] else "- 快照 2025 年报归母净资产（仅参考）：—",
        f"- 近 3 年派息率：{float(inputs['payout_3y']):.1%}" if inputs and inputs.get("payout_3y") else "- 近 3 年派息率：—",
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


def _undetermined_reason_lines(valuation: dict[str, Any]) -> list[str]:
    """池内银行无法判断时写明原因（如悲观档正常化后不盈利，买点线不存在）。"""
    reasons = [str(reason) for reason in valuation.get("reasons") or []]
    return [f"无法判断原因：{'；'.join(reasons)}"] if reasons else []


def _bank_value_only_lines(
    service, code: str, basics: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    """非正式结论（不在银行池、数据不完整或价值不可解释）：只给公开指标与 v2.2 价值数字。"""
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
        f"股息率 {pct(basics['dividend_yield'])}｜净资产收益率 {pct(basics['roe'])}"
        f"｜不良率 {basics['npl'] if basics['npl'] is not None else '—'}%"
        f"｜拨备覆盖率 {basics['provision'] if basics['provision'] is not None else '—'}%"
        f"｜核心一级 {basics['cet1'] if basics['cet1'] is not None else '—'}%",
        *_v22_number_lines(valuation),
        bank_history.one_line(code),
        why_text,
        *bank_pool_condition_lines(service, code),
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {basics['ownership']}"
        f"｜周期属性 {cycle_text('bank')}｜{'等级 B（银行池最高等级）' if in_pool else '等级 —（非银行池不评等级）'}",
        "局限：关注类：暂无结构化数据；信用减值含非贷款资产减值，结果偏保守；报表坏账可能低估；只能前向验证。",
        f"来源与日期：行情 腾讯财经（{basics['price_date'] or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        f"{POLICY_NAME}（{POLICY_APPROVAL}）。",
        "不构成投资建议。",
    ]


def _bank_value_only_card(
    service, code: str, basics: dict[str, Any], *, detail: bool
) -> dict[str, Any]:
    valuation = basics["valuation"]
    reverse = bank_reverse(valuation)
    lines = _bank_value_only_lines(service, code, basics, reverse)
    if detail:
        lines += _detail_lines(basics, valuation, reverse)
    company_type = classify_company_type(code, service.pool_sets)
    return {
        "markdown": "\n".join(lines),
        "data": {
            "code": code,
            "conclusion": "undetermined",
            "company_type": company_type,
            "in_bank_pool": basics["in_pool"],
            "pb": basics["pb"],
            "dividend_yield": basics["dividend_yield"],
            "roe": basics["roe"],
            "npl": basics["npl"],
            "provision": basics["provision"],
            "cet1": basics["cet1"],
            "ownership": basics["ownership"],
        },
    }


def bank_card(service, target: Target | None, *, detail: bool = False) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    code = target.code
    inputs = bank_inputs(service).get(code)
    in_pool = code in service.pool_sets["bank"]
    if inputs is None and not in_pool:
        return stock_card(service, target, detail=detail, bank_without_inputs=True)
    basics = _bank_basics(service, code, inputs, in_pool)
    basics["company_type"] = classify_company_type(code, service.pool_sets)
    valuation = basics["valuation"]
    if in_pool and valuation and valuation.get("conclusion") in FORMAL_CONCLUSIONS:
        return bank_formal_card(service, target, valuation, basics, detail=detail)
    return _bank_value_only_card(service, code, basics, detail=detail)


__all__ = [
    "bank_card",
    "bank_equity",
    "bank_formal_card",
    "bank_indicator",
    "bank_inputs",
    "bank_ownership",
    "bank_pool_condition_lines",
    "is_bank",
]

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
MARKET_BET_PREFIX = "市场在赌什么："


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
    return net_profit / roe, "2025 归母净利润 ÷ 加权 ROE 推算"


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
    """一张卡片要用的全部银行数字：价格、股本、净资产、v2.1 估值、市净率、股息率与关键指标。"""
    quote = service.market.quote_for(code)
    price = quote.get("price") or (float(inputs["price"]) if inputs and inputs.get("price") else None)
    price_date = quote.get("price_date") or (inputs.get("price_date") if inputs else None)
    shares = (
        float(inputs["shares"])
        if inputs and inputs.get("shares")
        else service.market.batch.shares_for(code)
    )
    equity, equity_basis = _bank_equity_basis(service, code, inputs)
    valuation = bank_valuation_for(code, price=price, price_date=price_date)
    # 市净率与估值使用同一普通股口径：BVPS =（归母净资产 − 其他权益工具）÷ 股本。
    bvps = (valuation or {}).get("bvps")
    if bvps is None and inputs:
        bvps = to_float(inputs.get("bvps"))
    pb = price / float(bvps) if price is not None and bvps else None
    dividend_yield, roe = _bank_return_metrics(inputs, price=price, shares=shares)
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
        "bvps": bvps,
        "pb": pb,
        "dividend_yield": dividend_yield,
        "roe": roe,
        "indicator": indicator,
        "npl": indicator.get("npl_ratio") or bank_row.get("npl_ratio"),
        "provision": indicator.get("provision_coverage") or bank_row.get("provision_coverage"),
        "cet1": indicator.get("core_tier1_ratio") or bank_row.get("core_tier1_ratio"),
        "ownership": ownership,
    }


def _bank_metrics_lines(basics: dict[str, Any]) -> list[str]:
    """市净率口径与关键指标两行（缺项写「—」，不隐藏口径）。"""
    pb = basics["pb"]
    return [
        f"关键指标：市净率 {pb:.2f} 倍" if pb is not None else "关键指标：市净率 —",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；"
        "每股净资产 =（归母净资产 − 其他权益工具）÷ 股本"
        + ("（与银行 v2.1 估值同口径）。" if pb is not None else "；该行普通股每股净资产缺失，市净率暂不展示。"),
        f"股息率 {pct(basics['dividend_yield'])}｜净资产收益率 {pct(basics['roe'])}"
        f"｜不良率 {basics['npl'] if basics['npl'] is not None else '—'}%"
        f"｜拨备覆盖率 {basics['provision'] if basics['provision'] is not None else '—'}%"
        f"｜核心一级 {basics['cet1'] if basics['cet1'] is not None else '—'}%",
    ]


def _market_bet_line(reverse: ImpliedImpairment) -> str:
    """「市场在赌什么」一行：只排 v2.1 反推出的隐含减值，不在这里另算。"""
    if reverse.status == "no_inputs":
        return f"{MARKET_BET_PREFIX}暂无银行估值输入，v2.2 补"
    if reverse.status == "not_computed":
        return f"{MARKET_BET_PREFIX}{'；'.join(reverse.missing) or '数据不足'}，不计算。"
    returns = (
        f"按现价隐含回报 {pct(reverse.implied_return)}，"
        f"模型资金成本 {pct(reverse.cost_of_equity)}"
    )
    if reverse.status == "no_impairment":
        return f"{MARKET_BET_PREFIX}现价不低于模型合理价，市场没有要求减值；{returns}。"
    impairment = round(reverse.impairment * 100)
    return (
        f"{MARKET_BET_PREFIX}按现价，账面净资产只按约 {100 - impairment}% 算才值这个价"
        f"（市场隐含减值 {impairment}%）；{returns}。"
    )


def _reverse_detail_lines(reverse: ImpliedImpairment) -> list[str]:
    """--detail：列出反推用到的每个数和出处。"""
    lines = [f"- {MARKET_BET_PREFIX}（按现价反推）"]
    if reverse.status == "no_inputs":
        return lines + ["  - 这家银行没有 v2.1 银行估值输入：等 v2.2 补。"]
    if reverse.missing:
        lines.append(f"  - 未计算原因：{'；'.join(reverse.missing)}")
    if reverse.bvps is not None:
        lines.append(
            f"  - 普通股口径每股净资产 {money(reverse.bvps)} 元"
            "（=（归母净资产 − 其他权益工具）÷ 股本，银行估值 v2.1）"
        )
    if reverse.fair_pb is not None:
        lines.append(
            f"  - 基准情景合理市净率 {reverse.fair_pb:.2f} 倍（政策 bank-valuation-v2.1）"
            f" → 合理价（基准）{money(reverse.fair_value)} 元/股"
        )
    if reverse.price is not None:
        lines.append(
            f"  - 现价 {money(reverse.price)} 元（腾讯财经 {reverse.price_date or '日期未知'}）"
        )
    if reverse.impairment is not None:
        lines.append(
            f"  - 隐含减值 h＝1 − 现价 ÷（每股净资产 × 合理市净率）＝{reverse.impairment:.1%}"
        )
    lines.append(
        f"  - 按现价隐含回报 {pct(reverse.implied_return)}"
        "（v2.1 模型：净资产收益率保持最新水平、按现价买入，描述性）；"
        f"模型资金成本 k {pct(reverse.cost_of_equity, 2)}"
    )
    return lines


def _bank_formal_lines(
    service, code: str, valuation: dict[str, Any], basics: dict[str, Any],
    reverse: ImpliedImpairment,
) -> list[str]:
    """银行池正式结论卡片的正文（结论、价格、指标、三档价值、来源）。"""
    price = valuation.get("price")
    price_date = valuation.get("price_date")
    threshold = valuation.get("threshold_price")
    values = valuation.get("values") or {}
    roe = valuation.get("roe") or {}
    conclusion = valuation.get("conclusion")
    binding = (
        "安全边际（合理价打折后的价格）"
        if valuation.get("binding_condition") == "margin_of_safety"
        else "悲观价值"
    )
    distance = (
        (float(price) / float(threshold) - 1.0) * 100.0
        if price is not None and threshold not in (None, 0)
        else None
    )
    if conclusion == "candidate_buy_point":
        headline, reason = "候选买点", "现价不高于买点线，也不高于悲观价值。"
    elif conclusion == "wait":
        headline, reason = "等待", "现价仍高于买点线，未同时满足安全边际与悲观价值约束。"
    elif conclusion == "avoid":
        headline, reason = "回避", "现价高于乐观价值，按规则判回避。"
    else:
        headline, reason = "无法判断", "银行数据不完整，暂不给正式结论。"
    implicit = valuation.get("implicit_return")
    company_type = classify_company_type(code, service.pool_sets)
    indicator = basics["indicator"]
    pb_text = f"{basics['pb']:.2f} 倍" if basics["pb"] is not None else "—"
    return [
        type_line(company_type),
        hint_line(),
        "",
        f"**结论：{headline}** — {reason}",
        _market_bet_line(reverse),
        "",
        f"现价 {money(price)} 元（{price_date or '日期未知'}）｜买点线 {money(threshold)} 元"
        f"｜距买点线 {pct_number(distance)}",
        *([service.market.batch.report_note(code)] if service.market.batch.report_note(code) else []),
        "正式结论（银行专用估值政策，已批准 2026-11-14）",
        f"提示：{BANK_VALUATION_REVIEW_NOTE}。",
        "关键指标："
        f"市净率 {pb_text}｜"
        f"股息率 {pct(basics['dividend_yield'])}｜"
        f"不良率 {indicator.get('npl_ratio') or '—'}%｜拨备覆盖率 "
        f"{indicator.get('provision_coverage') or '—'}%｜核心一级 "
        f"{indicator.get('core_tier1_ratio') or '—'}%",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；"
        "每股净资产 =（归母净资产 − 其他权益工具）÷ 股本（与银行 v2.1 估值同口径）。",
        "三档价值（元/股）："
        f"悲观 {money(values.get('pessimistic'))}（最悲观假设下每股值多少）"
        f"｜合理价（基准） {money(values.get('base'))}（安全边际的计算依据）"
        f"｜乐观 {money(values.get('optimistic'))}（高于它就判回避）",
        f"为什么：起约束条件 {binding}；{reason}",
        "三档净资产收益率："
        f"中间 {pct(roe.get('base'))}（假设停在最近一年）"
        f"｜悲观 {pct(roe.get('pessimistic'))}（再按近 3 年速度下滑 3 年）"
        f"｜乐观 {pct(roe.get('optimistic'))}（近 3 年平均）",
        bank_history.one_line(code),
        *(
            [f"隐含长期回报率：约 {implicit:.1%}（假设净资产收益率保持最新水平、按现价买入；描述性，不参与结论）。"]
            if implicit is not None
            else []
        ),
        f"它是什么：银行池成员｜所有制 {basics['ownership']}｜周期属性 {cycle_text('bank')}｜等级 B（银行池最高等级）",
        "局限：净资产收益率仍在下滑；报表坏账可能低估；只能前向验证。",
        "来源与日期：行情 腾讯财经（"
        f"{price_date or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        "银行专用估值政策（已批准 2026-11-14，复核 2027-05-31）。",
        "不构成投资建议。",
    ]


def _bank_formal_detail_lines(
    valuation: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    return [
        "",
        "【详情】",
        f"- 普通股口径每股净资产：{money(valuation.get('bvps'))} 元"
        "（=（归母净资产 − 其他权益工具）÷ 股本）",
        f"- 银行股权成本 k：{pct(valuation.get('cost_of_equity'), 2)}；银行溢价：{pct(valuation.get('bank_premium'), 1)}",
        f"- 合理价（基准）对应合理市净率：{money((valuation.get('multiples') or {}).get('base'))}",
        f"- 资产质量扣减：{'是' if valuation.get('asset_quality_deduction') else '否'}",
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
        lines += _bank_formal_detail_lines(valuation, reverse)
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


def _bank_value_only_lines(
    service, code: str, basics: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    """非正式结论（不在银行池或数据不完整）：只给公开指标与 v2.1 试算价值。"""
    valuation = basics["valuation"]
    in_pool = basics["in_pool"]
    implicit_line = bank_history.implicit_return_line(code, basics["price"])
    if in_pool:
        conclusion_text = "银行数据不完整，暂不给正式结论。"
    else:
        conclusion_text = "不在银行池（未通过：银行池规则）；只给价值数字，不给买卖结论。"
    company_type = classify_company_type(code, service.pool_sets)
    return [
        type_line(company_type),
        hint_line(),
        "",
        f"**结论：无法判断** — {conclusion_text}",
        _market_bet_line(reverse),
        *([f"提示：{BANK_VALUATION_REVIEW_NOTE}。"] if in_pool else []),
        "",
        f"是否在银行池：{'是' if in_pool else '否'}（银行池共 {len(service.pool_sets['bank'])} 家）"
        f"｜现价 {money(basics['price'])} 元（{basics['price_date'] or '日期未知'}）",
        *_bank_metrics_lines(basics),
        *(
            [
                "三档价值（元/股）："
                f"悲观 {money(valuation['values'].get('pessimistic'))}"
                f"｜合理价（基准） {money(valuation['values'].get('base'))}"
                f"｜乐观 {money(valuation['values'].get('optimistic'))}"
                "（v2.1 试算，只给数字）"
            ]
            if valuation and valuation.get("values")
            else []
        ),
        bank_history.one_line(code),
        *([implicit_line] if implicit_line else []),
        "为什么：非银行池未通过银行池规则，只展示公开指标与 v2.1 试算价值，不给买卖结论。",
        *bank_pool_condition_lines(service, code),
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {basics['ownership']}"
        f"｜周期属性 {cycle_text('bank')}｜等级 —（非银行池不评等级）",
        "局限：净资产收益率仍在下滑；报表坏账可能低估；只能前向验证。",
        f"来源与日期：行情 腾讯财经（{basics['price_date'] or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        "银行专用估值政策（已批准 2026-11-14，复核 2027-05-31）。",
        "不构成投资建议。",
    ]


def _bank_value_only_detail_lines(
    basics: dict[str, Any], reverse: ImpliedImpairment
) -> list[str]:
    inputs = basics["inputs"]
    shares = basics["shares"]
    equity = basics["equity"]
    bvps = basics["bvps"]
    return [
        "",
        "【详情】",
        f"- 总股本：{shares:,.0f}" if shares else "- 总股本：—",
        f"- 归属母公司净资产：{equity:,.0f} 元（{basics['equity_basis']}）" if equity else "- 归属母公司净资产：—",
        f"- 普通股口径每股净资产：{float(bvps):,.2f} 元" if bvps else "- 普通股口径每股净资产：—",
        f"- 近 3 年派息率：{float(inputs['payout_3y']):.1%}" if inputs and inputs.get("payout_3y") else "- 近 3 年派息率：—",
        f"- 数据完整：{inputs.get('data_complete') if inputs else '—'}",
        *_reverse_detail_lines(reverse),
    ]


def _bank_value_only_card(
    service, code: str, basics: dict[str, Any], *, detail: bool
) -> dict[str, Any]:
    reverse = bank_reverse(basics["valuation"])
    lines = _bank_value_only_lines(service, code, basics, reverse)
    if detail:
        lines += _bank_value_only_detail_lines(basics, reverse)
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

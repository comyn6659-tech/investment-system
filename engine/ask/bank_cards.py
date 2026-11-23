"""银行卡片：银行专用估值、池条件与卡片文字；所有函数第一个参数是服务对象。"""

from __future__ import annotations

from typing import Any

from engine.ask.cards import help_card
from engine.ask.company_type import (
    TYPE_BANK,
    classify as classify_company_type,
    hint_line,
    type_line,
)
from engine.ask.formatting import conclusion_label, money, pct, pct_number, plain_condition_label
from engine.ask.intent import Intent
from engine.ask.paths import (
    BANK_INDICATORS,
    BANK_INPUTS,
    BANK_OWNERSHIP,
    BANK_SNAPSHOT,
    BANK_VALUATION_POLICY,
)
from engine.ask.plain import cycle_text
from engine.ask.pool_cards import grouped_ranking_lines
from engine.ask.resolve import Target
from engine.ask.stock_cards import company_result, stock_card
from engine.ledger import trace as policy_trace
from engine.pools import read_table
from engine.valuation import bank as bank_history
from engine.valuation.bank import append_bank_formal, valuation_for as bank_valuation_for


def is_bank(service, target: Target | None) -> bool:
    if target is None:
        return False
    if target.code in service.pool_sets["bank"]:
        return True
    if target.code in bank_inputs(service):
        return True
    industry = service.batch.industry_for(target.code)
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


def bank_formal_card(
    service,
    target: Target,
    valuation: dict[str, Any],
    *,
    detail: bool = False,
    pb: float | None = None,
    dividend_yield: float | None = None,
) -> dict[str, Any]:
    code = target.code
    price = valuation.get("price")
    price_date = valuation.get("price_date")
    threshold = valuation.get("threshold_price")
    values = valuation.get("values") or {}
    roe = valuation.get("roe") or {}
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
    conclusion = valuation.get("conclusion")
    headline = {
        "candidate_buy_point": "候选买点",
        "wait": "等待",
        "avoid": "回避",
    }.get(conclusion, "无法判断")
    if conclusion == "candidate_buy_point":
        reason = "现价不高于买点线，也不高于悲观价值。"
    elif conclusion == "wait":
        reason = "现价仍高于买点线，未同时满足安全边际与悲观价值约束。"
    elif conclusion == "avoid":
        reason = "现价高于乐观价值，按规则判回避。"
    else:
        reason = "银行数据不完整，暂不给正式结论。"
    indicator = bank_indicator(service, code) or {}
    ownership = bank_ownership(service, code) or "未标记"
    implicit = valuation.get("implicit_return")
    company_type = classify_company_type(code, service.pool_sets)
    lines = [
        type_line(company_type),
        hint_line(),
        "",
        f"**结论：{headline}** — {reason}",
        "",
        f"现价 {money(price)} 元（{price_date or '日期未知'}）｜买点线 {money(threshold)} 元"
        f"｜距买点线 {pct_number(distance)}",
        *([service.batch.report_note(code)] if service.batch.report_note(code) else []),
        "正式结论（银行专用估值政策，已批准 2026-11-14）",
        "关键指标："
        f"市净率 {f'{pb:.2f} 倍' if pb is not None else '—'}｜股息率 {pct(dividend_yield)}｜"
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
        f"它是什么：银行池成员｜所有制 {ownership}｜周期属性 {cycle_text('bank')}｜等级 B（银行池最高等级）",
        "局限：净资产收益率仍在下滑；报表坏账可能低估；只能前向验证。",
        "来源与日期：行情 腾讯财经（"
        f"{price_date or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        "银行专用估值政策（已批准 2026-11-14，复核 2027-05-31）。",
        "不构成投资建议。",
    ]
    if detail:
        lines += [
            "",
            "【详情】",
            f"- 普通股口径每股净资产：{money(valuation.get('bvps'))} 元"
            "（=（归母净资产 − 其他权益工具）÷ 股本）",
            f"- 银行股权成本 k：{pct(valuation.get('cost_of_equity'), 2)}；银行溢价：{pct(valuation.get('bank_premium'), 1)}",
            f"- 合理价（基准）对应合理市净率：{money((valuation.get('multiples') or {}).get('base'), 3)}",
            f"- 资产质量扣减：{'是' if valuation.get('asset_quality_deduction') else '否'}",
        ]
    ledger = None
    if service.write_ledger:
        quote_ref = None
        if service.use_live_quotes and price_date:
            quote_ref = policy_trace.live_quote_reference(str(price_date))
        if quote_ref is None:
            inputs = policy_trace.bank_financial_reference()
            quote_ref = {
                "kind": "bank_inputs_price",
                "snapshot_id": inputs["snapshot_id"],
                "path": inputs["path"],
                "sha256": inputs["sha256"],
                "price_date": str(price_date or ""),
            }
        ledger = append_bank_formal(
            valuation,
            ledger_path=service.write_ledger_path,
            analysis_date=service.analysis_date.isoformat(),
            trace=policy_trace.bank_trace(
                policy_path=BANK_VALUATION_POLICY,
                price_date=str(price_date or ""),
                quote=quote_ref,
            ),
        )
    return {
        "markdown": "\n".join(lines),
        "data": {
            "code": code,
            "conclusion": conclusion,
            "company_type": company_type,
            "in_bank_pool": True,
            "price": price,
            "price_date": price_date,
            "threshold_price": threshold,
            "values": values,
            "implicit_return": implicit,
            "ledger": ledger,
        },
    }


def bank_ranking_rows(service) -> list[dict[str, Any]]:
    rows = []
    for code in sorted(service.pool_sets["bank"]):
        quote = (service.quote_rows.get(code) or {}) if service.use_live_quotes else {}
        price = quote.get("price")
        price_date = quote.get("price_date")
        valuation = bank_valuation_for(code, price=price, price_date=price_date)
        if valuation is None or valuation.get("conclusion") not in (
            "candidate_buy_point",
            "wait",
            "avoid",
        ):
            continue
        threshold = valuation.get("threshold_price")
        price = valuation.get("price")
        distance = (
            (float(price) / float(threshold) - 1.0) * 100.0
            if price is not None and threshold not in (None, 0)
            else None
        )
        if distance is None:
            continue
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
    rows.sort(key=lambda item: item["distance"])
    return rows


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


def bank_card(service, target: Target | None, *, detail: bool = False) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    code = target.code
    inputs = bank_inputs(service).get(code)
    in_pool = code in service.pool_sets["bank"]
    if inputs is None and not in_pool:
        return stock_card(service, target, detail=detail)
    quote = (service.quote_rows.get(code) or {}) if service.use_live_quotes else {}
    price = quote.get("price") or (float(inputs["price"]) if inputs and inputs.get("price") else None)
    price_date = quote.get("price_date") or (inputs.get("price_date") if inputs else None)
    shares = float(inputs["shares"]) if inputs and inputs.get("shares") else service.batch.shares_for(code)
    equity = bank_equity(service, code)
    equity_basis = "2025 年报归母净资产"
    if equity is None and inputs:
        try:
            net_profit_for_equity = float(inputs["base_net_profit"])
            roe_for_equity = float(inputs["roe_latest"])
            if roe_for_equity > 0:
                equity = net_profit_for_equity / roe_for_equity
                equity_basis = "2025 归母净利润 ÷ 加权 ROE 推算"
        except (TypeError, ValueError, KeyError):
            equity = None
    valuation = bank_valuation_for(code, price=price, price_date=price_date)
    # 市净率与估值使用同一普通股口径：BVPS =（归母净资产 − 其他权益工具）÷ 股本。
    bvps = (valuation or {}).get("bvps")
    if bvps is None and inputs:
        try:
            bvps = float(inputs["bvps"])
        except (TypeError, ValueError, KeyError):
            bvps = None
    pb = price / float(bvps) if price is not None and bvps else None
    dividend_yield = None
    roe = None
    if inputs:
        try:
            net_profit = float(inputs["base_net_profit"])
            payout = float(inputs["payout_3y"])
            roe = float(inputs["roe_latest"])
            if price and shares and net_profit:
                dividend_yield = (net_profit / shares) * payout / price
        except (TypeError, ValueError, KeyError, ZeroDivisionError):
            pass
    bank_row = service.pool_rows["bank"].get(code) or {}
    indicator = bank_indicator(service, code)
    npl = indicator.get("npl_ratio") or bank_row.get("npl_ratio")
    provision = indicator.get("provision_coverage") or bank_row.get("provision_coverage")
    cet1 = indicator.get("core_tier1_ratio") or bank_row.get("core_tier1_ratio")
    ownership = (
        bank_ownership(service, code)
        or bank_row.get("ownership")
        or service.ownership.get(code)
        or "未标记"
    )
    if in_pool and valuation and valuation.get("conclusion") in (
        "candidate_buy_point",
        "wait",
        "avoid",
    ):
        return bank_formal_card(service, 
            target, valuation, detail=detail, pb=pb, dividend_yield=dividend_yield
        )
    implicit_line = bank_history.implicit_return_line(code, price)
    if in_pool:
        conclusion_text = "银行数据不完整，暂不给正式结论。"
    else:
        conclusion_text = "不在银行池（未通过：银行池规则）；只给价值数字，不给买卖结论。"
    company_type = classify_company_type(code, service.pool_sets)
    lines = [
        type_line(company_type),
        hint_line(),
        "",
        f"**结论：无法判断** — {conclusion_text}",
        "",
        f"是否在银行池：{'是' if in_pool else '否'}（银行池共 {len(service.pool_sets['bank'])} 家）"
        f"｜现价 {money(price)} 元（{price_date or '日期未知'}）",
        f"关键指标：市净率 {pb:.2f} 倍" if pb is not None else "关键指标：市净率 —",
        "市净率口径：普通股口径 = 价格 ÷ 每股净资产；"
        "每股净资产 =（归母净资产 − 其他权益工具）÷ 股本"
        + ("（与银行 v2.1 估值同口径）。" if pb is not None else "；该行普通股每股净资产缺失，市净率暂不展示。"),
        f"股息率 {pct(dividend_yield)}｜净资产收益率 {pct(roe)}"
        f"｜不良率 {npl if npl is not None else '—'}%"
        f"｜拨备覆盖率 {provision if provision is not None else '—'}%"
        f"｜核心一级 {cet1 if cet1 is not None else '—'}%",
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
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {ownership}"
        f"｜周期属性 {cycle_text('bank')}｜等级 —（非银行池不评等级）",
        "局限：净资产收益率仍在下滑；报表坏账可能低估；只能前向验证。",
        f"来源与日期：行情 腾讯财经（{price_date or '—'}）；财务 东方财富 2025 年报 / 2026 三季报；"
        "银行专用估值政策（已批准 2026-11-14，复核 2027-05-31）。",
        "不构成投资建议。",
    ]
    if detail:
        lines += [
            "",
            "【详情】",
            f"- 总股本：{shares:,.0f}" if shares else "- 总股本：—",
            f"- 归属母公司净资产：{equity:,.0f} 元（{equity_basis}）" if equity else "- 归属母公司净资产：—",
            f"- 普通股口径每股净资产：{float(bvps):,.2f} 元" if bvps else "- 普通股口径每股净资产：—",
            f"- 近 3 年派息率：{float(inputs['payout_3y']):.1%}" if inputs and inputs.get("payout_3y") else "- 近 3 年派息率：—",
            f"- 数据完整：{inputs.get('data_complete') if inputs else '—'}",
        ]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "code": code,
            "conclusion": "undetermined",
            "company_type": company_type,
            "in_bank_pool": in_pool,
            "pb": pb,
            "dividend_yield": dividend_yield,
            "roe": roe,
            "npl": npl,
            "provision": provision,
            "cet1": cet1,
            "ownership": ownership,
        },
    }


def bank_pool_ranking(service, *, detail: bool = False) -> dict[str, Any]:
    rows = bank_ranking_rows(service)
    candidates = [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    lines = [
        f"**结论：银行池{'有 ' + str(len(candidates)) + ' 个候选买点' if candidates else '当前没有候选买点'}**"
        " — 按银行专用估值的现价距买点线排序。",
        "",
    ]
    if candidates:
        lines.append("候选买点（现价不高于买点线，且不高于悲观价值）：")
        lines += grouped_ranking_lines(
            candidates,
            limit=None,
            render=lambda row: (
                f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
                f"｜买点线 {money(row['entry'])}｜距买点线 {pct_number(row['distance'])}"
            ),
        )
    else:
        lines.append("银行池当前没有同时满足安全边际与悲观价值约束的标的。")
    closest = [row for row in rows if row["conclusion"] != "candidate_buy_point"][: (20 if detail else 5)]
    if closest:
        lines += ["", "距买点线最近（尚未到买点）："]
        lines += grouped_ranking_lines(
            closest,
            limit=None,
            render=lambda row: (
                f"- {row['code']} {row['name']}：现价 {money(row['price'])} 元"
                f"｜买点线 {money(row['entry'])}｜{pct_number(row['distance'])}"
                f"｜{conclusion_label(row['conclusion'])}"
            ),
        )
    price_dates = sorted({row["price_date"] for row in rows if row.get("price_date")})
    data_date = price_dates[-1] if price_dates else service.analysis_date.isoformat()
    lines += [
        "",
        "入池不等于买入：银行池只说明通过质量筛选，不代表现在便宜。",
        "说明：排序只按「现价距买点线」，不代表公司质量或收益预期；无法判断的标的不参与排行。",
        f"来源与日期：价格 腾讯财经（{data_date}）；银行专用估值政策（已批准 2026-11-14，复核 2027-05-31）。",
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


__all__ = [
    "bank_card",
    "bank_equity",
    "bank_formal_card",
    "bank_indicator",
    "bank_inputs",
    "bank_ownership",
    "bank_pool_condition_lines",
    "bank_pool_ranking",
    "bank_ranking_rows",
    "is_bank",
]

"""银行卡片：市净率历史分位、股息率与报表事实排成文字；所有函数第一个参数是服务对象。

结论由 engine/valuation/bank.py 算（v3.0 修订 1：只看分位）；数据读取见 engine/app/bank_data.py。
银行池 11 家给候选买点/等待/回避并标注「待审查」，批准前不写正式账本；
池外银行照算分位，结论固定「池外，不给正式结论」。
PB-ROE 理论价不参与结论、不上首屏，只在 --detail 里作「按 ROE 推的参考倍数」一行。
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
    plain_condition_label,
    scale,
)
from engine.app.intent import Intent
from engine.app.plain import cycle_text
from engine.app.resolve import Target
from engine.app.stock_cards import company_result, stock_card
from engine.valuation import bank, bank_history

POLICY_NAME = "银行专用估值政策 v3.0"


def policy_texts() -> tuple[str, str]:
    """（状态短标签, 结论标签）读政策文件：批准后只改 status，卡片文字自动跟上。"""
    payload = bank.load_policy(bank.POLICY)
    if payload.get("status") == "approved" and payload.get("approved") is True:
        return "已批准", f"正式结论（{POLICY_NAME}，已批准）"
    return "待审查", f"待审查结论（{POLICY_NAME}，待独立审查）"


HEADLINES = {
    "candidate_buy_point": ("候选买点", "市净率处于自己的历史低位。"),
    "wait": ("等待", "市净率不在低位，也不在高位。"),
    "avoid": ("回避", "市净率处于自己的历史高位。"),
}
PERCENTILE_NOTE = (
    "候选＝市净率处在自己 {year} 年以来的低位，不等于便宜；"
    "银行市净率长期下行，分位只说明比自己过去便宜。"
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


def percentile_note(valuation: dict[str, Any]) -> str:
    """结论句后固定一行：候选/等待/回避都写，说明分位只说明比自己过去便宜。"""
    history = valuation.get("history") or {}
    year = str(history.get("start") or "")[:4] or "序列起始"
    return PERCENTILE_NOTE.format(year=year)


def _freshness_line(valuation: dict[str, Any]) -> str | None:
    fresh = valuation.get("price_freshness") or {}
    if fresh.get("status") == "ok":
        return None
    return str(fresh.get("detail") or "缺行情日期")


def _asset_lines(valuation: dict[str, Any]) -> list[str]:
    """每股净资产与 ROE 各写各的日期：净资产写报告期、ROE 写年报年份。"""
    report_date = valuation.get("report_date") or "报告期未知"
    roe = valuation.get("reported_roe")
    roe_year = valuation.get("roe_year")
    roe_text = (
        f"净资产收益率 {pct(roe, 2)}（{roe_year} 年报加权）" if roe is not None
        else "净资产收益率 —（缺最近年报）"
    )
    return [
        f"普通股每股净资产 {money(valuation.get('bvps'))} 元（报告期 {report_date}）；{roe_text}",
    ]


def _price_line(valuation: dict[str, Any]) -> str:
    """现价与今天的市净率：不写理论价。"""
    pb = valuation.get("pb")
    pb_text = f"｜市净率 {pb:.2f} 倍（现价 ÷ 普通股每股净资产）" if pb is not None else "｜市净率 —"
    return (
        f"现价 {money(valuation.get('price'))} 元"
        f"（{valuation.get('price_date') or '日期未知'}）{pb_text}"
    )


def _percentile_line(valuation: dict[str, Any]) -> str:
    return bank_history.percentile_line(
        valuation.get("history") or {"status": "missing"},
        low=float(valuation.get("percentile_low") or 0.0),
        high=float(valuation.get("percentile_high") or 0.0),
    )


def _indicator_line(basics: dict[str, Any]) -> str:
    """关键指标一行：股息率（与分位同源，写分红截至月）、不良率、拨备覆盖率、核心一级。"""
    indicator = basics["indicator"]
    cutoff = (
        f"（分红截至 {basics['dividend_as_of']}）" if basics.get("dividend_as_of") else ""
    )
    return (
        f"关键指标：股息率 {pct(basics['dividend_yield'])}{cutoff}｜"
        f"不良率 {indicator.get('npl_ratio') or '—'}%｜拨备覆盖率 {indicator.get('provision_coverage') or '—'}%｜"
        f"核心一级 {indicator.get('core_tier1_ratio') or '—'}%"
    )


def _why_text(valuation: dict[str, Any]) -> str:
    """「为什么」一行：只写分位这一个条件与阈值；参考倍数不参与结论。"""
    low = float(valuation.get("percentile_low") or 0.0)
    high = float(valuation.get("percentile_high") or 0.0)
    return (
        "为什么：候选＝市净率分位低于 "
        f"{low:.0f}%；回避＝高于 {high:.0f}%；其余等待。"
        "按 ROE 推的参考倍数市场长期不认，不参与结论。"
    )


def _limitation() -> str:
    return (
        "局限：分位只说明「比自己过去便宜」，不等于便宜；银行市净率长期下行，"
        "序列越长分位越高；各家可得窗口不同，不能横向直接比较；只能前向验证。"
    )


def _source_line(valuation: dict[str, Any], status_text: str) -> str:
    """底部日期各写各的：每股净资产写报告期、ROE 写年报年份、行情写价格日、分位写截止月。"""
    report_date = str(valuation.get("report_date") or "—")
    roe_year = valuation.get("roe_year")
    history_end = str((valuation.get("history") or {}).get("end") or "—")
    bvps_text = "—" if valuation.get("bvps") is None else report_date
    return (
        f"来源与日期：每股净资产 {bvps_text}｜ROE {f'{roe_year} 年报' if roe_year else '—'}｜"
        f"行情 腾讯财经 {valuation.get('price_date') or '—'}｜分位序列截至 {history_end}；"
        f"{POLICY_NAME}（{status_text}）。"
    )


def _critique_lines(valuation: dict[str, Any]) -> list[str]:
    items = (valuation.get("critical") or {}).get("items") or []
    return [f"临界：{'；'.join(items)}"] if items else []


def _bank_number_lines(valuation: dict[str, Any], basics: dict[str, Any]) -> list[str]:
    """数字区：现价与市净率、关键指标、每股净资产与 ROE、分位一行、行情新鲜度。"""
    lines = [
        _price_line(valuation),
        _indicator_line(basics),
        "市净率口径：价格 ÷ 普通股每股净资产（每股净资产 =（归母净资产 − 其他权益工具）÷ 股本）。",
        *_asset_lines(valuation),
        _percentile_line(valuation),
    ]
    freshness = _freshness_line(valuation)
    if freshness:
        lines.append(f"行情新鲜度：{freshness}（距分析日超过个股同一上限，不给正式结论）")
    return lines


def _bank_membership_line(valuation: dict[str, Any], basics: dict[str, Any], *, in_pool: bool) -> str:
    return (
        f"它是什么：{'银行池成员' if in_pool else '银行（不在银行池）'}｜所有制 {basics['ownership']}"
        f"｜周期属性 {cycle_text('bank')}｜"
        f"{'等级 B（银行池最高等级）' if in_pool else '等级 —（非银行池不评等级）'}"
    )


def bank_formal_card(
    service,
    target: Target,
    valuation: dict[str, Any],
    basics: dict[str, Any],
    *,
    detail: bool = False,
) -> dict[str, Any]:
    """银行池正式结论卡片（v3.0 修订 1 待审查，不写正式账本）。"""
    code = target.code
    conclusion = valuation.get("conclusion")
    status_text, policy_label = policy_texts()
    headline, fallback = HEADLINES[conclusion]
    reason = valuation.get("reason") or fallback
    note = conclusion_note(conclusion, approved=status_text == "已批准")
    lines = [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：{headline}** — {reason}。",
        *([note] if note else []),
        percentile_note(valuation),
        *_critique_lines(valuation),
        "",
        *_bank_number_lines(valuation, basics),
        policy_label,
        "",
        _why_text(valuation),
        _bank_membership_line(valuation, basics, in_pool=True),
        _limitation(),
        _source_line(valuation, status_text),
        "不构成投资建议。",
    ]
    if detail:
        lines = lines[:-1] + _detail_lines(basics, valuation) + [lines[-1]]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "code": code, "conclusion": conclusion,
            "company_type": basics["company_type"], "in_bank_pool": True,
            "price": valuation.get("price"), "price_date": valuation.get("price_date"),
            "pb": valuation.get("pb"), "pb_percentile": valuation.get("pb_percentile"),
            "history_months": valuation.get("history_months"),
            "history_end": valuation.get("history_end"),
        },
    }


def _undetermined_card(service, code: str, basics: dict[str, Any], *, detail: bool) -> dict[str, Any]:
    """池外或缺数的银行：只列分位与报表事实，结论「无法判断」并写清原因。"""
    valuation = basics["valuation"]
    in_pool = basics["in_pool"]
    status_text, policy_label = policy_texts()
    reasons = "；".join(valuation.get("reasons") or ["数据不足"])
    note = conclusion_note("undetermined", approved=status_text == "已批准")
    lines = [
        type_line(classify_company_type(code, service.pool_sets)),
        hint_line(),
        "",
        f"**结论：无法判断** — {reasons}。",
        *([note] if note else []),
        *_critique_lines(valuation),
        "",
        f"是否在银行池：{'是' if in_pool else '否'}（银行池共 {len(service.pool_sets['bank'])} 家）",
        *_bank_number_lines(valuation, basics),
        policy_label,
        "",
        _why_text(valuation),
        *bank_pool_condition_lines(service, code),
        _bank_membership_line(valuation, basics, in_pool=in_pool),
        _limitation(),
        _source_line(valuation, status_text),
        "不构成投资建议。",
    ]
    if detail:
        lines = lines[:-1] + _detail_lines(basics, valuation) + [lines[-1]]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "code": code, "conclusion": "undetermined",
            "company_type": basics["company_type"], "in_bank_pool": in_pool,
            "pb": basics["pb"], "dividend_yield": basics["dividend_yield"],
            "roe": valuation.get("reported_roe"), "npl": basics["npl"],
            "provision": basics["provision"], "cet1": basics["cet1"],
            "ownership": basics["ownership"],
        },
    }


def _pct_point(value: Any) -> str:
    """分位已经是百分数（18.9 表示 18.9%），直接带 % 显示。"""
    return "—" if value is None else f"{float(value):.1f}%"


def _reference_line(valuation: dict[str, Any]) -> str:
    """详情里唯一一处理论价：按 ROE 推的参考倍数，明确不参与结论。"""
    fair_pb = valuation.get("fair_pb")
    theory = valuation.get("theory_price")
    if fair_pb is None or theory is None:
        return "参考：按 ROE 推的参考倍数算不出（ROE ≤ g 或 r ≤ g，或缺 ROE / 每股净资产），不参与结论"
    return (
        f"参考：按 ROE 推的参考倍数 {fair_pb:.2f} 倍（参考价 {money(theory)} 元，"
        "市场长期不认，不参与结论）"
    )


def _detail_lines(basics: dict[str, Any], valuation: dict[str, Any]) -> list[str]:
    """--detail：输入表口径、参考倍数、分位序列与结论判定。"""
    history = valuation.get("history") or {}
    critical = (valuation.get("critical") or {}).get("items") or []
    freshness_text = _freshness_line(valuation) or f"正常（{valuation.get('price_date')}）"
    low = float(valuation.get("percentile_low") or 0.0)
    high = float(valuation.get("percentile_high") or 0.0)
    return [
        "",
        "【详情】",
        f"- 输入表报告期：{valuation.get('report_date') or '—'}；"
        f"普通股每股净资产 {money(valuation.get('bvps'))} 元",
        f"- 股本：{scale(basics.get('shares'))}",
        f"- 最近年报加权 ROE：{pct(valuation.get('reported_roe'), 2)}（{valuation.get('roe_year')} 年）",
        f"- {_reference_line(valuation)}",
        f"- r（股权成本）{pct(valuation.get('cost_of_equity'), 3)}；g {pct(valuation.get('growth'), 2)}"
        "（只用于参考倍数）",
        f"- 市净率 {money(valuation.get('pb'))} 倍；{bank_history.window_text(history)}"
        f"{_pct_point(valuation.get('pb_percentile'))} 分位"
        f"；股息率 {pct(valuation.get('dy'))}（{_pct_point(valuation.get('dy_percentile'))} 分位，只展示）",
        f"- 分位序列：{history.get('start') or '—'}–{history.get('end') or '—'}，"
        f"{history.get('months') or 0} 个月月末（状态 {history.get('status') or 'missing'}）",
        f"- 结论规则：候选 = 市净率分位 < {low:.0f}%；回避 = 分位 > {high:.0f}%；其余等待",
        f"- 临界项：{'；'.join(critical) if critical else '无'}",
        f"- 行情新鲜度：{freshness_text}",
    ]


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
        return stock_card(service, target, detail=detail, bank_without_inputs=True)
    basics = bank_basics(service, code, inputs, in_pool)
    basics["company_type"] = classify_company_type(code, service.pool_sets)
    valuation = basics["valuation"]
    if in_pool and valuation and valuation.get("conclusion") in HEADLINES:
        return bank_formal_card(service, target, valuation, basics, detail=detail)
    return _undetermined_card(service, code, basics, detail=detail)


__all__ = [
    "bank_card",
    "bank_formal_card",
    "bank_pool_condition_lines",
    "is_bank",
    "percentile_note",
]

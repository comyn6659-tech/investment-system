"""对话入口的「大白话」映射：默认卡片不出现内部术语，术语与原始数字留在 --detail。"""

from __future__ import annotations

from typing import Any

# 默认卡片禁止出现的内部术语（W4 扫描）
BANNED_TERMS = (
    "FCFF",
    "DCF",
    "WACC",
    "EBIT",
    "EBITDA",
    "NOPAT",
    "ROIC",
    "EPV",
    "主模型",
    "机制默认",
    "by_default",
    "approximation_impact",
    "cross_check_divergence",
    "route_not_evaluable",
)

FAMILY_PLAIN = {
    "non_financial": "非周期",
    "cyclical": "明显周期",
    "bank": "非周期（银行）",
    "insurance": "非周期（保险）",
    "broker": "非周期（证券）",
    "holding": "非周期（控股平台）",
    "distressed": "非周期（困境）",
}

REASON_PLAIN = {
    "NORMALIZED_PROFIT_NONPOSITIVE": (
        "正常化之后的经营利润不为正（按最近一年营收只往下调算），两层价值不成立，系统不给结论。"
    ),
    "FAR_VALUE_SHARE_GUARDRAIL": (
        "价值主要来自五年以后的假设，长期假设稍有变化结论就会变，系统不给结论。"
    ),
    "PESSIMISTIC_VALUE_NONPOSITIVE": (
        "按盈利能力算出的每股价值不为正，负价值无法解释，系统不给结论。"
    ),
    "BASE_YEAR_ANOMALY": (
        "最近一年的营业收入或利润同比变化过大，口径可能断裂，系统不给结论。"
    ),
    "LEVERAGE_GUARDRAIL_EXCEEDED": "有息负债占比较高，超过政策护栏，系统不给结论。",
    "POLICY_GRADE_C": "数据完整度或模型稳定性只到 C 级，系统只展示研究数字，不给正式结论。",
    "POLICY_STATUS_PARTIAL": "部分数据没有对上（例如护栏或数据缺口），本次只算部分完成。",
    "MODEL_FAMILY_NOT_IMPLEMENTED": "这类公司需要专门的估值方法，本版还没有实现，系统不给结论。",
    "CYCLICAL_INDUSTRY_LIST_MATCH": "行业属于明显周期行业，本版还没有实现周期位置判断，系统不给结论。",
    "MISSING_BUSINESS_EVIDENCE": "缺少判断所需的业务资料。",
    "MISSING_BANK_RISK_EVIDENCE": "银行的资本充足、不良率或拨备资料不足。",
    "STALE_PRICE": "价格数据太旧，不能用来给结论。",
    "STALE_FINANCIALS": "财务数据太旧，不能用来给结论。",
    "MISSING_POLICY_FIELD": "缺少政策计算需要的字段。",
}

UNMET_PLAIN = {
    "pessimistic_value_nonpositive": "按盈利能力算出的价值不为正",
    "far_value_share_guardrail": "价值太依赖五年以后的假设",
    "normalized_profit_nonpositive": "正常化经营利润不为正",
    "approximation_impact": "存在无法量化的近似项",
    "ocf_to_profit": "经营现金流与利润的匹配程度",
    "net_debt_to_ebitda": "有息负债相对经营利润偏高",
    "loss_years": "有亏损年份",
    "available_fiscal_years": "可用年报年份",
    "route_not_evaluable": "缺少判断所需的业务资料",
    "leverage_guardrail": "有息负债超过护栏",
    "base_year_anomaly": "最近一年同比变化过大",
    "data_freshness": "数据太旧",
    "price_missing": "缺现价",
    "shares_missing": "缺总股本",
}

_PRIORITY = (
    "NORMALIZED_PROFIT_NONPOSITIVE",
    "FAR_VALUE_SHARE_GUARDRAIL",
    "PESSIMISTIC_VALUE_NONPOSITIVE",
    "BASE_YEAR_ANOMALY",
    "LEVERAGE_GUARDRAIL_EXCEEDED",
    "STALE_PRICE",
    "STALE_FINANCIALS",
    "MISSING_BUSINESS_EVIDENCE",
    "POLICY_GRADE_C",
    "POLICY_STATUS_PARTIAL",
)


def cycle_text(family: str | None) -> str:
    return FAMILY_PLAIN.get(str(family or ""), "非周期")


def reason_plain(code: str) -> str:
    return REASON_PLAIN.get(str(code), "这次评估有未满足的条件，按政策不给正式结论。")


def unmet_plain(name: str) -> str:
    return UNMET_PLAIN.get(str(name), "有一项条件没有满足")


_CATEGORY = {
    "NORMALIZED_PROFIT_NONPOSITIVE": "pessimistic",
    "FAR_VALUE_SHARE_GUARDRAIL": "terminal",
    "PESSIMISTIC_VALUE_NONPOSITIVE": "pessimistic",
    "BASE_YEAR_ANOMALY": "base",
    "LEVERAGE_GUARDRAIL_EXCEEDED": "leverage",
    "normalized_profit_nonpositive": "pessimistic",
    "pessimistic_value_nonpositive": "pessimistic",
    "far_value_share_guardrail": "terminal",
    "approximation_impact": "approx",
    "ocf_to_profit": "bridge",
    "base_year_anomaly": "base",
    "leverage_guardrail": "leverage",
}


def record_reasons(record: dict[str, Any], *, headline_only: bool = False) -> list[str]:
    """从评估记录提取不重复的大白话原因；按严重程度排序。"""
    codes = [str(code) for code in (record.get("reason_codes") or []) if code]
    ordered = [code for code in _PRIORITY if code in codes] + [
        code for code in codes if code not in _PRIORITY
    ]
    texts: list[str] = []
    seen_text: set[str] = set()
    seen_category: set[str] = set()
    for code in ordered:
        text = reason_plain(code)
        category = _CATEGORY.get(code)
        if text in seen_text or (category and category in seen_category):
            continue
        texts.append(text)
        seen_text.add(text)
        if category:
            seen_category.add(category)
    grade = (record.get("grade") or {}).get("unmet_conditions") or []
    route = record.get("route") or {}
    for name in grade:
        text = (
            route_reason(record)
            if name == "route_not_evaluable" and route.get("status") == "family_not_implemented"
            else unmet_plain(name)
        )
        category = _CATEGORY.get(name)
        if text in seen_text or (category and category in seen_category):
            continue
        texts.append(text)
        seen_text.add(text)
        if category:
            seen_category.add(category)
    if headline_only:
        return texts[:1]
    return texts


def undetermined_reason(record: dict[str, Any]) -> str:
    """「无法判断」的一句话原因：路线不支持按实际原因，其余取第一条原因或状态原因。"""
    route = record.get("route") or {}
    if route.get("status") == "family_not_implemented":
        return route_reason(record)
    reasons = record_reasons(record)
    if reasons:
        return reasons[0]
    return str(record.get("status_reason") or "未给出原因")


def route_reason(record: dict[str, Any]) -> str:
    """路线不支持时的具体原因：周期股如实说明，不再写成「这条路线资料不齐」。"""
    route = record.get("route") or {}
    family = route.get("family")
    if family == "cyclical":
        industry = str(record.get("industry") or "未分类")
        return f"强周期行业（{industry}），系统不对周期股定价。"
    family_text = {
        "insurance": "保险公司",
        "broker": "证券公司",
        "holding": "控股平台",
        "distressed": "亏损或困境企业",
        "bank": "银行",
    }.get(str(family), "这类公司")
    return f"{family_text}需要专门的估值方法，本版还没有实现，系统不给结论。"


# --- 中文标签（原 reporting/labels.py，随着报告包一起并入）-------------------
CONDITION_LABELS = {
    "available_fiscal_years": "可得财年数",
    "loss_years": "亏损年数",
    "ocf_to_profit": "经营现金流/净利润",
    "net_debt_to_ebitda": "净有息负债/EBITDA",
    "approximation_impact": "近似项影响",
    "bank_risk_evidence": "银行资本与资产质量证据",
    "leverage_guardrail": "杠杆护栏",
    "data_freshness": "数据新鲜度",
    "route_not_evaluable": "路线判断资料",
    "price_missing": "缺现价",
    "shares_missing": "缺总股本",
}

FAMILY_LABELS_ZH = {
    "non_financial": "非金融企业",
    "bank": "银行",
    "insurance": "保险",
    "broker": "证券",
    "holding": "控股平台",
    "cyclical": "明显周期",
    "distressed": "亏损/困境",
}


def condition_label(name: str) -> str:
    return CONDITION_LABELS.get(name, f"{name}（内部名）")


def condition_labels(names) -> list[str]:
    return [condition_label(str(name)) for name in names or []]


def family_label(name: str | None) -> str:
    if not name:
        return "未判定"
    return FAMILY_LABELS_ZH.get(name, name)



__all__ = [
    "BANNED_TERMS",
    "CONDITION_LABELS",
    "FAMILY_LABELS_ZH",
    "FAMILY_PLAIN",
    "REASON_PLAIN",
    "UNMET_PLAIN",
    "condition_label",
    "condition_labels",
    "cycle_text",
    "family_label",
    "reason_plain",
    "record_reasons",
    "route_reason",
    "undetermined_reason",
    "unmet_plain",
]


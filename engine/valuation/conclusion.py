"""把政策试运行结果转成 CLI 的正式结论载荷（估值 + 账本记录）。"""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

from engine import clock
from engine.valuation import reason_codes as rc
from engine.valuation.evidence import FAMILY_LABELS
from engine.ledger.conclusions import (
    FORMAL_CONCLUSIONS, ConclusionLedger, ConclusionRecord, latest_for_instrument,
)
from engine.valuation.policy import EquityPolicy

TZ = ZoneInfo("Asia/Singapore")
POLICY_CONCLUSION_VERSION = "equity-policy-conclusion/1"
_GRADE_MEANING = "A/B/C 衡量的是数据完整度与模型稳定性，不是公司质量。"
_VALUE_USAGE = {
    "pessimistic": "盈利能力价值（悲观档）：不含任何增长，是买点线的起点",
    "base": "合理价（基准）：买点线的计算依据（买点线 ＝ 盈利能力价值 ＋ 一半增长价值）",
    "optimistic": "乐观档：现价高于它就判「回避」",
}


def _amount(value: float | None, unit: str = "CNY_per_share") -> dict[str, Any] | None:
    if value is None:
        return None
    return {"value": float(value), "unit": unit, "currency": "CNY"}


DECISION_UNDETERMINED = "undetermined"
_VALUATION_STATE = {"candidate": "attractive", "wait": "neutral", "avoid": "expensive"}


def decision_for(record: dict[str, Any]) -> str:
    conclusion = (record.get("trial_conclusion") or {}).get("conclusion")
    return {"candidate_buy_point": "candidate", "wait": "wait", "avoid": "avoid"}.get(conclusion, DECISION_UNDETERMINED)


def _binding(record: dict[str, Any]) -> dict[str, Any] | None:
    thresholds = (record.get("trial_conclusion") or {}).get("thresholds") or {}
    if not thresholds:
        return None
    return {"name": thresholds.get("binding_condition"), "label": thresholds.get("binding_condition_text"),
            "price": _amount(thresholds.get("binding_price"))}


def build_policy_conclusion(
    record: dict[str, Any], *, policy: EquityPolicy, analysis_date: str
) -> dict[str, Any]:
    """构造 CLI 的 `policy_conclusion` 载荷（正式与无法判断都带）。"""
    grade_node = record.get("grade") or {}; grade = grade_node.get("grade", "C")
    values = record.get("values") or {}; price = record.get("price")
    thresholds = (record.get("trial_conclusion") or {}).get("thresholds") or {}
    entry = thresholds.get("candidate_entry_price")
    distance = None
    if price is not None and entry not in (None, 0):
        distance = (price / entry - 1.0) * 100.0
    conclusion_name = (record.get("trial_conclusion") or {}).get("conclusion") or "undetermined"
    decision = decision_for(record); usage = {key: text for key, text in _VALUE_USAGE.items()}
    pessimistic = values.get("pessimistic"); value_note = None
    if pessimistic is not None and pessimistic <= 0:
        pessimistic = None
        value_note = "盈利能力价值非正，负价值不可解释，按政策不展示"
    return {
        "payload_version": POLICY_CONCLUSION_VERSION,
        "analysis_date": analysis_date,
        "policy": {
            "policy_id": policy.policy_id,
            "policy_digest": policy.policy_digest,
            "status": policy.status,
            "approved_at": (policy.data.get("approval") or {}).get("approved_at"),
            "review_date": (policy.data.get("approval") or {}).get("review_date"),
        },
        "grade": {
            "grade": grade,
            "meaning": _GRADE_MEANING,
            "unmet_conditions": list(grade_node.get("unmet_conditions") or []),
        },
        "values": {
            "pessimistic": _amount(pessimistic),
            "base": _amount(values.get("base")),
            "optimistic": _amount(values.get("optimistic")),
            "usage": usage,
            "note": value_note,
        },
        "price": _amount(price),
        "price_date": record.get("price_as_of"),
        "candidate_entry_price": _amount(entry),
        "distance_to_candidate_pct": distance,
        "binding_condition": _binding(record) if decision != DECISION_UNDETERMINED else None,
        "conclusion": conclusion_name,
        "status": record.get("status"),
        "status_reason": record.get("status_reason"),
        "snapshot_id": record.get("snapshot_id"),
        "as_of": record.get("as_of"),
        "disclaimer": "本结果不构成投资建议，也不保证收益。",
    }


__all__ = [
    "POLICY_CONCLUSION_VERSION",
    "append_evaluation",
    "build_formal_record",
    "build_policy_conclusion",
    "build_start_record",
    "decision_for",
]


def _reversal_codes(record: dict[str, Any]) -> list[str]:
    codes = [str(code) for code in (record.get("reason_codes") or []) if code]
    route = record.get("route") or {}
    if route.get("status") == "family_not_implemented":
        codes.append(rc.MODEL_FAMILY_NOT_IMPLEMENTED)
    if route.get("family") == "cyclical":
        codes.append(rc.CYCLICAL_INDUSTRY_LIST_MATCH)
    if not codes:
        status = record.get("status")
        if status == "partial":
            codes.append(rc.POLICY_STATUS_PARTIAL)
        elif status == "insufficient_data":
            codes.append(rc.MISSING_BUSINESS_EVIDENCE)
        else:
            codes.append(rc.POLICY_GRADE_C)
    return list(dict.fromkeys(codes))


# 改判原因里的条件名：历史卡片只给股东看中文，不写内部字段名。
_CONDITION_PLAIN = {
    "available_fiscal_years": "可得财年数",
    "loss_years": "亏损年数",
    "ocf_to_profit": "经营现金流与利润的匹配",
    "net_debt_to_ebitda": "有息负债水平",
    "route_not_evaluable": "缺少判断所需的业务资料",
}


def _grade_reason(record: dict[str, Any]) -> str:
    """等级 C / 状态 partial 的改判原因：用未满足条件与观察值拼成中文。"""
    grade_node = record.get("grade") or {}
    unmet = [str(name) for name in (grade_node.get("unmet_conditions") or [])]
    conditions = {
        str(item.get("name")): item
        for item in (grade_node.get("conditions_A") or []) + (grade_node.get("conditions_B") or [])
    }
    parts: list[str] = []
    for name in unmet:
        label = _CONDITION_PLAIN.get(name)
        condition = conditions.get(name) or {}
        if label is None:
            continue
        note = str(condition.get("note") or "").strip()
        parts.append(f"{label}（{note}）" if note and note not in ("无",) else label)
    if not parts:
        return "确定性等级 C，按政策不给正式结论"
    return "确定性等级 C：未满足 " + "、".join(parts)


def _reversal_reason(record: dict[str, Any]) -> str:
    route = record.get("route") or {}
    if route.get("status") == "family_not_implemented":
        family = FAMILY_LABELS.get(route.get("family"), route.get("family") or "该企业族")
        category = route.get("applicable_model_category") or "对应专用口径"
        if route.get("family") == "cyclical":
            industry = str(record.get("industry") or "—")
            match = next(
                (
                    (reason.get("observed") or {}).get("cyclical_list")
                    for reason in (route.get("reasons") or [])
                    if (reason.get("observed") or {}).get("cyclical_list")
                ),
                None,
            ) or {}
            group = match.get("group") or "周期行业"
            return (
                f"强周期行业（{industry}），系统不对周期股定价"
                f"（命中周期行业清单 {group}，{category}路线首版未实现）；"
                "按已批准政策改判为无法判断。"
            )
        return f"{family}路线首版未实现（{category}）；按已批准政策改判为无法判断。"
    status = str(record.get("status") or "")
    if status == "complete" and (record.get("grade") or {}).get("grade") == "C":
        return _grade_reason(record)
    reason = str(record.get("status_reason") or "").strip()
    if reason:
        return reason
    grade = (record.get("grade") or {}).get("grade")
    return f"本次评估等级 {grade}，按政策改判为无法判断。" if grade else "本次评估无法给出正式结论。"


def build_formal_record(
    record: dict[str, Any], *, policy: EquityPolicy, analysis_date: str,
) -> ConclusionRecord | None:
    """按评估结果构造正式结论记录；不满足正式条件时返回 None（不改任何东西）。"""
    conclusion = str((record.get("trial_conclusion") or {}).get("conclusion") or "undetermined")
    values = record.get("values") or {}
    grade = (record.get("grade") or {}).get("grade")
    if not (
        conclusion in FORMAL_CONCLUSIONS and record.get("status") == "complete"
        and grade in ("A", "B") and record.get("price") is not None and values
    ):
        return None
    return ConclusionRecord(
        instrument_id=record["instrument_id"], code=str(record["code"]),
        analysis_date=analysis_date, policy_version=policy.policy_id,
        policy_digest=policy.policy_digest, snapshot_id=record["snapshot_id"],
        price=float(record["price"]),
        price_date=str(record.get("price_as_of") or ""),
        values={key: float(values[key]) for key in ("pessimistic", "base", "optimistic")},
        grade=str(grade),
        margin_of_safety=None,
        conclusion=conclusion,
        binding_condition=str(
            ((record.get("trial_conclusion") or {}).get("thresholds") or {}).get(
                "binding_condition_text"
            )
            or ""
        ),
        recorded_at=clock.now().isoformat(timespec="seconds"),
        trace=record.get("trace") if isinstance(record.get("trace"), dict) else None,
    )


def _undetermined_record(
    record: dict[str, Any], *, policy: EquityPolicy, analysis_date: str,
    record_type: str, reversal_of: str = "",
) -> ConclusionRecord:
    """无法判断记录（起点或改判）：共用同一套字段与原因，不改旧记录。"""
    return ConclusionRecord(
        instrument_id=record["instrument_id"], code=str(record["code"]),
        analysis_date=analysis_date, policy_version=policy.policy_id,
        policy_digest=policy.policy_digest, snapshot_id=record["snapshot_id"],
        price=None, price_date="", values={}, grade="", margin_of_safety=None,
        conclusion="undetermined", binding_condition="",
        recorded_at=clock.now().isoformat(timespec="seconds"),
        record_type=record_type,
        reason_codes=tuple(_reversal_codes(record)),
        reason=_reversal_reason(record),
        reversal_of=reversal_of,
    )


def build_start_record(
    record: dict[str, Any], *, policy: EquityPolicy, analysis_date: str,
) -> ConclusionRecord:
    """规则切换当天的起点记录：无法判断的公司各写一条，不改判、不覆盖旧记录。"""
    return _undetermined_record(
        record, policy=policy, analysis_date=analysis_date, record_type="start",
    )


def append_evaluation(
    ledger: ConclusionLedger,
    record: dict[str, Any],
    *,
    policy: EquityPolicy,
    analysis_date: str,
) -> dict[str, Any]:
    """按评估结果追加正式结论或改判记录；返回写入结果（不覆盖历史）。"""
    formal = build_formal_record(record, policy=policy, analysis_date=analysis_date)
    if formal is not None:
        outcome = ledger.append([formal])
        return {
            "type": "formal",
            "status": "added" if outcome.get("added") else "skipped",
            "added": outcome.get("added") or [],
            "skipped": outcome.get("skipped") or [],
            "record_id": formal.record_id,
        }

    conclusion = str((record.get("trial_conclusion") or {}).get("conclusion") or "undetermined")
    if conclusion != "undetermined":
        return {"type": "none", "reason": "非正式结论且非无法判断"}

    latest = latest_for_instrument(ledger.load(), str(record["instrument_id"]))
    if latest is None:
        return {"type": "none", "reason": "从未有过正式结论"}
    if latest.get("conclusion") not in FORMAL_CONCLUSIONS:
        return {"type": "none", "reason": "账本最新记录不是正式结论"}
    if latest.get("record_type") in ("reversal", "start"):
        return {"type": "none", "reason": "账本最新记录已是无法判断"}

    reversal = _undetermined_record(
        record, policy=policy, analysis_date=analysis_date, record_type="reversal",
        reversal_of=str(latest["record_id"]),
    )
    outcome = ledger.append([reversal])
    return {
        "type": "reversal",
        "status": "added" if outcome.get("added") else "skipped",
        "added": outcome.get("added") or [],
        "skipped": outcome.get("skipped") or [],
        "record_id": reversal.record_id,
        "reversal_of": reversal.reversal_of,
    }

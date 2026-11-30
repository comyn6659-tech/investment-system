"""把评估结果写进结论账本：个股与银行共用；每日更新从这里记账。

银行 v3.0 修订 1 记录写分位、市净率与结论，只有政策文件 status 为 approved 且
approved 为 true 时才写；未批准（当前 pending_review）只返回原因、不写。本模块只管「算好的结论怎么落账」，
不含任何计算，也不排卡片文字。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.clock import now as clock_now
from engine.ledger.conclusions import (
    FORMAL_CONCLUSIONS, REVERSAL_TYPE, ConclusionConflict, ConclusionLedger,
    ConclusionRecord, latest_for_instrument,
)
from engine.valuation import reason_codes as rc
from engine.valuation.bank_ledger import instrument_id_for, ledger_record, snapshot_id
from engine.valuation.conclusion import append_evaluation

BANK_FORMAL_PAUSED_REASON = "银行估值政策待独立审查：暂不给正式结论，不写银行正式账本"


def bank_formal_enabled(policy: dict[str, Any]) -> bool:
    """银行正式结论只在规则文件 status 为 approved 时写入（待审查一律不写）。"""
    return policy.get("status") == "approved" and policy.get("approved") is True


def record_equity(
    record: dict[str, Any],
    *,
    ledger_path: str | Path,
    policy: Any,
    analysis_date: str,
) -> dict[str, Any]:
    """追加个股正式结论或改判记录；冲突与异常折成状态，不覆盖旧记录。"""
    try:
        outcome = append_evaluation(
            ConclusionLedger(ledger_path),
            record,
            policy=policy,
            analysis_date=analysis_date,
        )
    except ConclusionConflict as exc:
        return {"status": "conflict", "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 写账本失败不阻断回答，状态里写清原因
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


def _bank_reversal_codes(valuation: dict[str, Any]) -> tuple[str, ...]:
    """银行改判原因码：行情过期、缺数、其余按不满足正式结论条件。"""
    if (valuation.get("price_freshness") or {}).get("status") == "stale":
        return (rc.STALE_PRICE,)
    if any(str(reason).startswith("缺") for reason in valuation.get("reasons") or []):
        return (rc.MISSING_POLICY_FIELD,)
    return (rc.POLICY_GRADE_C,)


def _bank_reversal_record(
    valuation: dict[str, Any],
    *,
    analysis_date: str,
    policy: dict[str, Any],
    policy_digest: str,
    reversal_of: str,
) -> ConclusionRecord:
    """银行正式结论变无法判断时的改判记录：不写三档，只写原因与政策引用。"""
    code = str(valuation["code"]).zfill(6)
    return ConclusionRecord(
        instrument_id=instrument_id_for(code),
        code=code,
        analysis_date=analysis_date,
        policy_version=str(policy["policy_id"]),
        policy_digest=policy_digest,
        snapshot_id=snapshot_id(valuation, policy_digest=policy_digest, trace=None),
        price=None,
        price_date="",
        values={},
        grade="",
        margin_of_safety=None,
        conclusion="undetermined",
        binding_condition="",
        recorded_at=clock_now().isoformat(timespec="seconds"),
        record_type=REVERSAL_TYPE,
        reason_codes=_bank_reversal_codes(valuation),
        reason="；".join(valuation.get("reasons") or ()) or "银行估值数据不足",
        reversal_of=reversal_of,
    )


def record_bank(
    valuation: dict[str, Any],
    *,
    ledger_path: str | Path,
    analysis_date: str,
    policy: dict[str, Any],
    policy_digest: str,
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """追加银行 v3.0 正式结论或改判记录；未批准时只返回原因，不写账本。"""
    if not bank_formal_enabled(policy):
        return {"status": "skipped", "reason": BANK_FORMAL_PAUSED_REASON}
    ledger = ConclusionLedger(ledger_path)
    try:
        if valuation.get("conclusion") not in FORMAL_CONCLUSIONS:
            latest = latest_for_instrument(ledger.load(), instrument_id_for(str(valuation["code"])))
            if latest is None or latest.get("conclusion") not in FORMAL_CONCLUSIONS:
                return {"status": "skipped", "reason": "从未有过银行正式结论：无法判断不写账本"}
            if latest.get("record_type") == REVERSAL_TYPE:
                return {"status": "skipped", "reason": "账本最新记录已是改判"}
            record = _bank_reversal_record(
                valuation, analysis_date=analysis_date, policy=policy,
                policy_digest=policy_digest, reversal_of=str(latest["record_id"]),
            )
        else:
            record = ledger_record(
                valuation,
                analysis_date=analysis_date,
                policy_version=str(policy["policy_id"]),
                policy_digest=policy_digest,
                trace=trace,
            )
        outcome = ledger.append([record])
    except ConclusionConflict as exc:
        return {"status": "conflict", "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 单家写账本失败不阻断，状态里写清原因
        return {"status": "error", "detail": f"{type(exc).__name__}: {exc}"}
    if record.record_type == REVERSAL_TYPE:
        return {
            "status": "reversal" if outcome.get("added") else "skipped",
            "added": outcome.get("added") or [],
            "reversal_of": record.reversal_of,
        }
    return {
        "status": "added" if outcome.get("added") else "skipped",
        "added": outcome.get("added") or [],
        "skipped": outcome.get("skipped") or [],
    }


__all__ = [
    "BANK_FORMAL_PAUSED_REASON", "bank_formal_enabled", "record_bank", "record_equity",
]

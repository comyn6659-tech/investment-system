"""把评估结果写进结论账本：个股与银行共用；问答卡片与监测都从这里记账。

本模块只管「算好的结论怎么落账」，不含任何计算，也不排卡片文字。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.ledger import trace as policy_trace
from engine.ledger.conclusions import ConclusionConflict, ConclusionLedger
from engine.valuation.bank import POLICY as BANK_VALUATION_POLICY
from engine.valuation.bank import load_policy as load_bank_policy
from engine.valuation.bank_ledger import append_bank_formal
from engine.valuation.conclusion import append_evaluation

BANK_FORMAL_PAUSED_REASON = (
    "银行估值 v2.2 草案未通过审查（2026-11-25 独立审查未通过，按修订 3 重做），"
    "暂不给正式结论：不写银行正式账本"
)


def bank_formal_enabled() -> bool:
    """银行正式结论只在政策已批准时有效；草案阶段卡片与排行都只展示报表事实。"""
    policy = load_bank_policy(BANK_VALUATION_POLICY)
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


def record_bank(
    valuation: dict[str, Any],
    *,
    ledger_path: str | Path,
    analysis_date: str,
    price_date: str | None,
    use_live_quotes: bool = True,
) -> dict[str, Any]:
    """追加银行正式结论；政策未批准（草案）时只返回原因，不写账本。"""
    if not bank_formal_enabled():
        return {"status": "skipped", "reason": BANK_FORMAL_PAUSED_REASON}
    quote_ref = policy_trace.live_quote_reference(str(price_date)) if (
        use_live_quotes and price_date
    ) else None
    if quote_ref is None:
        inputs = policy_trace.bank_financial_reference()
        quote_ref = {
            "kind": "bank_inputs_price",
            "snapshot_id": inputs["snapshot_id"],
            "path": inputs["path"],
            "sha256": inputs["sha256"],
            "price_date": str(price_date or ""),
        }
    return append_bank_formal(
        valuation,
        ledger_path=ledger_path,
        analysis_date=analysis_date,
        trace=policy_trace.bank_trace(
            policy_path=BANK_VALUATION_POLICY,
            price_date=str(price_date or ""),
            quote=quote_ref,
        ),
    )


__all__ = [
    "BANK_FORMAL_PAUSED_REASON",
    "bank_formal_enabled",
    "record_bank",
    "record_equity",
]

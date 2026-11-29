"""把个股评估结果写进结论账本：问答卡片与监测都从这里记账。

银行 v3.0 没有三档价值，正式账本写入待政策批准后另出任务恢复；当前只跳过并写原因。
本模块只管「算好的结论怎么落账」，不含任何计算，也不排卡片文字。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.ledger.conclusions import ConclusionConflict, ConclusionLedger
from engine.valuation.conclusion import append_evaluation

BANK_FORMAL_PAUSED_REASON = "银行估值政策待独立审查：暂不给正式结论，不写银行正式账本"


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


__all__ = ["BANK_FORMAL_PAUSED_REASON", "record_equity"]

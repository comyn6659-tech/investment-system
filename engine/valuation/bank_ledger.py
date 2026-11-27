"""银行正式结论的账本记录：把 engine/valuation/bank.py 算好的结果排成记录并追加。

本模块只管「算好的银行结论怎么落账」，不含任何计算；账本写入与政策哈希引用沿用
engine/ledger 与 engine/ledger/trace 的现有约定。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from engine.ledger.conclusions import ConclusionLedger
from engine.valuation.bank import BINDING_TEXT, POLICY
from engine.valuation.conclusion import append_evaluation


class BankPolicyRef:
    """账本记录引用的银行政策文件与哈希。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        self.policy_id = self.data["policy_id"]
        self.policy_digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.status = self.data["status"]


def ledger_record(
    valuation: dict[str, Any], *, analysis_date: str, trace: dict[str, Any] | None = None
) -> dict[str, Any]:
    """一条银行正式结论记录：三档价值、买点线与政策哈希都在这里定。"""
    code = str(valuation["code"]).zfill(6)
    return {
        "instrument_id": f"EQUITY:{code}.{'SH' if code.startswith('6') else 'SZ'}",
        "code": code,
        "analysis_date": analysis_date,
        "price": valuation["price"],
        "price_as_of": valuation["price_date"],
        "values": valuation["values"],
        "grade": {"grade": "B", "margin_of_safety": None},
        "status": "complete",
        "snapshot_id": f"bank-valuation-v2.2:{hashlib.sha256(POLICY.read_bytes()).hexdigest()[:12]}",
        "trial_conclusion": {
            "conclusion": valuation["conclusion"],
            "thresholds": {
                "binding_condition_text": BINDING_TEXT.get(valuation.get("binding_condition"), ""),
                "binding_price": valuation.get("threshold_price"),
            },
        },
        "reason_codes": [],
        "trace": trace or None,
    }


def append_bank_formal(
    valuation: dict[str, Any],
    *,
    ledger_path: Path,
    analysis_date: str,
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """追加一条银行正式结论；同一标的/日期/快照内容一致则跳过，冲突由账本报错。"""
    record = ledger_record(valuation, analysis_date=analysis_date, trace=trace)
    return append_evaluation(
        ConclusionLedger(ledger_path),
        record,
        policy=BankPolicyRef(POLICY),
        analysis_date=analysis_date,
    )


__all__ = ["BankPolicyRef", "append_bank_formal", "ledger_record"]

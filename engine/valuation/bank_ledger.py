"""银行 v3.0 正式结论的账本记录：把算好的理论价、分位与结论排成一条只追加记录。

本模块只管「算好的银行结论怎么落账」，不含任何计算；是否允许写入（政策 status 为
approved）由 `engine/ledger/records.py` 判断。记录字段与卡片、`--bank-report` 同一份。
"""

from __future__ import annotations

from typing import Any

from engine.clock import now as clock_now
from engine.data.snapshot import stable_digest
from engine.ledger.conclusions import ConclusionRecord
from engine.valuation.bank import BINDING_TEXT

BANK_BINDING_TEXT = BINDING_TEXT["theory_price"]


def ledger_fields(valuation: dict[str, Any]) -> dict[str, Any]:
    """一条银行记录要写的 v3.0 字段：数值原样，日期与分位窗口取实际值。"""
    return {
        "bvps": valuation.get("bvps"),
        "report_date": valuation.get("report_date"),
        "reported_roe": valuation.get("reported_roe"),
        "roe_year": valuation.get("roe_year"),
        "cost_of_equity": valuation.get("cost_of_equity"),
        "growth": valuation.get("growth"),
        "fair_pb": valuation.get("fair_pb"),
        "theory_price": valuation.get("theory_price"),
        "pb": valuation.get("pb"),
        "pb_percentile": valuation.get("pb_percentile"),
        "history_end": (valuation.get("history") or {}).get("end"),
        "critical": list((valuation.get("critical") or {}).get("items") or []),
    }


def instrument_id_for(code: str) -> str:
    """账本里的标的标识：与个股同一写法（交易所后缀按 6 开头猜）。"""
    return f"EQUITY:{str(code).zfill(6)}.{'SH' if str(code).startswith('6') else 'SZ'}"


def snapshot_id(
    valuation: dict[str, Any], *, policy_digest: str, trace: dict[str, Any] | None,
) -> str:
    """银行记录的「快照」标识：政策、估值输入、现价与价格日的哈希。

    同一分析日价格变了会得到不同标识，账本才能在同一日追加不同结论而不是报冲突。
    """
    payload = {
        "policy": str(policy_digest),
        "inputs": ((trace or {}).get("financial") or {}).get("sha256"),
        "price": valuation.get("price"),
        "price_date": valuation.get("price_date"),
    }
    return f"bank-valuation-v3.0:{stable_digest(payload)}"


def ledger_record(
    valuation: dict[str, Any],
    *,
    analysis_date: str,
    policy_version: str,
    policy_digest: str,
    trace: dict[str, Any] | None = None,
) -> ConclusionRecord:
    """一条银行正式结论记录；字段齐全、只引用可复算的输入。"""
    code = str(valuation["code"]).zfill(6)
    return ConclusionRecord(
        instrument_id=instrument_id_for(code),
        code=code,
        analysis_date=analysis_date,
        policy_version=policy_version,
        policy_digest=policy_digest,
        snapshot_id=snapshot_id(valuation, policy_digest=policy_digest, trace=trace),
        price=valuation["price"],
        price_date=str(valuation.get("price_date") or ""),
        values={},
        grade="",
        margin_of_safety=None,
        conclusion=str(valuation["conclusion"]),
        binding_condition=BANK_BINDING_TEXT,
        recorded_at=clock_now().isoformat(timespec="seconds"),
        trace=trace,
        bank=ledger_fields(valuation),
    )


__all__ = [
    "BANK_BINDING_TEXT", "instrument_id_for", "ledger_fields", "ledger_record", "snapshot_id",
]

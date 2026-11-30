"""银行 v3.0 正式结论的账本记录：把算好的分位、市净率与结论排成一条只追加记录。

本模块只管「算好的银行结论怎么落账」，不含任何计算；是否允许写入（政策 status 为
approved 且 approved 为 true）由 `engine/ledger/records.py` 判断。
记录字段与卡片、`--bank-report` 同一份：删除理论价相关必填项，写今天市净率、
分位、序列月数与序列截止月。
"""

from __future__ import annotations

from typing import Any

from engine.clock import now as clock_now
from engine.data.snapshot import stable_digest
from engine.ledger.conclusions import REVERSAL_TYPE, START_TYPE, ConclusionRecord
from engine.valuation import reason_codes as rc
from engine.valuation.bank import BINDING_TEXT

BANK_BINDING_TEXT = BINDING_TEXT["percentile"]


def ledger_fields(valuation: dict[str, Any]) -> dict[str, Any]:
    """一条银行记录要写的 v3.0 修订 1 字段：分位、市净率与序列窗口取实际值。"""
    return {
        "bvps": valuation.get("bvps"),
        "report_date": valuation.get("report_date"),
        "pb": valuation.get("pb"),
        "pb_percentile": valuation.get("pb_percentile"),
        "history_months": valuation.get("history_months"),
        "history_end": valuation.get("history_end"),
        "dy": valuation.get("dy"),
        "dy_percentile": valuation.get("dy_percentile"),
        "critical": list((valuation.get("critical") or {}).get("items") or []),
    }


def reason_codes(valuation: dict[str, Any]) -> tuple[str, ...]:
    """无法判断/起点记录的原因码：行情过期、缺数、其余按不满足正式结论条件。"""
    if (valuation.get("price_freshness") or {}).get("status") == "stale":
        return (rc.STALE_PRICE,)
    if any(str(reason).startswith("缺") or "过期" in str(reason)
           for reason in valuation.get("reasons") or []):
        return (rc.MISSING_POLICY_FIELD,)
    return (rc.POLICY_GRADE_C,)


def undetermined_record(
    valuation: dict[str, Any], *, analysis_date: str, policy_version: str,
    policy_digest: str, record_type: str, reversal_of: str = "",
) -> ConclusionRecord:
    """无法判断记录（起点或改判）：共用同一套字段与原因，不改旧记录。"""
    code = str(valuation["code"]).zfill(6)
    return ConclusionRecord(
        instrument_id=instrument_id_for(code),
        code=code,
        analysis_date=analysis_date,
        policy_version=policy_version,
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
        record_type=record_type,
        reason_codes=reason_codes(valuation),
        reason="；".join(valuation.get("reasons") or ()) or "银行估值数据不足",
        reversal_of=reversal_of,
    )


def start_record(
    valuation: dict[str, Any], *, analysis_date: str, policy_version: str,
    policy_digest: str,
) -> ConclusionRecord:
    """规则切换当天的银行起点记录：无法判断的银行各写一条。"""
    return undetermined_record(
        valuation, analysis_date=analysis_date, policy_version=policy_version,
        policy_digest=policy_digest, record_type=START_TYPE,
    )


def reversal_record(
    valuation: dict[str, Any], *, analysis_date: str, policy_version: str,
    policy_digest: str, reversal_of: str,
) -> ConclusionRecord:
    """银行正式结论改判为无法判断的记录。"""
    return undetermined_record(
        valuation, analysis_date=analysis_date, policy_version=policy_version,
        policy_digest=policy_digest, record_type=REVERSAL_TYPE, reversal_of=reversal_of,
    )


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
    "BANK_BINDING_TEXT", "instrument_id_for", "ledger_fields", "ledger_record", "reason_codes",
    "reversal_record", "snapshot_id", "start_record", "undetermined_record",
]

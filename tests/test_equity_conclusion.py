"""个股结论与账本：批准落地、模型状态、新鲜度护栏、只追加账本。"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from engine.contracts import reason_codes as rc
from engine.data.snapshot import Snapshot
from engine.models.registry import MODELS, MODELS_BY_ID, VALIDATED_MODEL_IDS
from engine.policy.conclusion_ledger import (
    ConclusionConflict,
    ConclusionLedger,
    ConclusionLedgerError,
    ConclusionRecord,
)
from engine.policy.equity import load_policy
from engine.policy.freshness import check_freshness
from engine.version import POLICY_VERSION

ROOT = Path(__file__).resolve().parent.parent
APPROVED = ROOT / "data" / "policies" / "equity-policy-v1.1.json"
SNAPSHOT_600519 = ROOT / "data" / "snapshots" / "snap-791670f4b3c68cab.json"
LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"


@pytest.fixture(scope="module")
def approved():
    return load_policy(APPROVED)


# --- P1 ---------------------------------------------------------------------
def test_p1_approved_policy_has_approval_record(approved):
    assert approved.status == "approved"
    assert approved.approved is True
    assert approved.policy_id == "equity-policy-v1.1"
    approval = approved.data["approval"]
    assert approval["approved_by"] == "股东"
    assert approval["approved_at"] == "2026-11-12"
    assert approval["review_date"] > approval["approved_at"]
    assert approval["decision"] == "决策②"
    assert approval["basis"]


def test_p1_policy_version_uses_approved_identifier(approved):
    assert POLICY_VERSION == approved.policy_id == "equity-policy-v1.1"


# --- P2 ---------------------------------------------------------------------
def test_p2_only_policy_routes_are_validated():
    validated = {m.model_id for m in MODELS if m.status == "validated"}
    assert validated == set(VALIDATED_MODEL_IDS)
    assert validated == {
        "equity_dcf_fcff",
        "equity_dividend_discount",
        "bank_valuation_v2",
    }
    for model_id in (
        "bank_dividend_discount",
        "index_valuation_profile",
        "index_strategy_a_valuation_reversion",
        "etf_execution_check",
    ):
        assert MODELS_BY_ID[model_id].status != "validated"
    assert MODELS_BY_ID["bank_valuation_v2"].status == "validated"
    assert MODELS_BY_ID["bank_dividend_discount"].status == "research"


# --- P5：新鲜度护栏 ---------------------------------------------------------
def _snapshot_copy() -> Snapshot:
    return Snapshot.from_dict(json.loads(SNAPSHOT_600519.read_text(encoding="utf-8")))


def _with_facts(snapshot: Snapshot, facts: list) -> Snapshot:
    return Snapshot(
        instrument_id=snapshot.instrument_id,
        asset_class=snapshot.asset_class,
        as_of=snapshot.as_of,
        available_at=snapshot.available_at,
        fetched_at=snapshot.fetched_at,
        facts=facts,
        coverage=copy.deepcopy(snapshot.coverage),
        producers=list(snapshot.producers),
        notes=snapshot.notes,
    )


def test_p5_stale_price_hits(approved):
    snapshot = _snapshot_copy()
    facts = [
        replace(f, period="2026-11-04") if f.fact_id == "price.close" else f
        for f in snapshot.facts
    ]
    hits = check_freshness(
        approved, _with_facts(snapshot, facts), analysis_date=date(2026, 11, 12)
    )
    assert any(hit.code == rc.STALE_PRICE for hit in hits)


def test_p5_stale_financials_hits(approved):
    snapshot = _snapshot_copy()
    facts = [f for f in snapshot.facts if not (f.period or "").startswith("2025-")]
    hits = check_freshness(
        approved, _with_facts(snapshot, facts), analysis_date=date(2026, 11, 12)
    )
    assert any(hit.code == rc.STALE_FINANCIALS for hit in hits)


def test_p5_missing_policy_field_hits(approved):
    snapshot = _snapshot_copy()
    facts = [f for f in snapshot.facts if f.fact_id != "fin.2025-12-31.eps_basic"]
    hits = check_freshness(
        approved, _with_facts(snapshot, facts), analysis_date=date(2026, 11, 12)
    )
    assert any(hit.code == rc.MISSING_POLICY_FIELD for hit in hits)


def test_p5_fresh_snapshot_passes(approved):
    assert (
        check_freshness(approved, _snapshot_copy(), analysis_date=date(2026, 11, 12)) == []
    )


# --- P6：只追加账本 ---------------------------------------------------------
def _record(conclusion: str = "wait", *, price: float = 1402.3) -> ConclusionRecord:
    return ConclusionRecord(
        instrument_id="EQUITY:600519.SH",
        code="600519",
        analysis_date="2026-11-12",
        policy_version="equity-policy-v1.1",
        policy_digest="pol-test",
        snapshot_id="snap-test",
        price=price,
        price_date="2026-11-11",
        values={"pessimistic": 1038.2, "base": 1144.66, "optimistic": 1558.7},
        grade="B",
        margin_of_safety=0.4,
        conclusion=conclusion,
        binding_condition="安全边际",
        recorded_at="2026-11-12T12:00:00+08:00",
    )


def test_p6_ledger_append_skip_conflict_and_check(tmp_path):
    ledger = ConclusionLedger(tmp_path / "ledger.jsonl")
    first = ledger.append([_record()])
    assert len(first["added"]) == 1
    second = ledger.append([_record()])
    assert second["added"] == [] and len(second["skipped"]) == 1
    with pytest.raises(ConclusionConflict):
        ledger.append([_record(price=1.0)])
    assert ledger.check() == []


def test_p6_ledger_detects_tampering(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    ledger.append([_record()])
    data = json.loads(path.read_text(encoding="utf-8"))
    data["price"] = 1.0
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    problems = ledger.check()
    assert problems and "改写" in problems[0]


def test_p6_undetermined_cannot_be_written(tmp_path):
    ledger = ConclusionLedger(tmp_path / "ledger.jsonl")
    with pytest.raises(ConclusionLedgerError):
        ledger.append([_record("undetermined")])


def test_p6_repository_ledger_has_formal_conclusions():
    rows = ConclusionLedger(LEDGER).load()
    assert len(rows) >= 7
    assert ConclusionLedger(LEDGER).check() == []


# --- P7：研究信号账本 -------------------------------------------------------
def test_p7_index_and_signal_ledger_unchanged():
    from engine.signals.ledger import SignalLedger

    signal = SignalLedger(ROOT / "data" / "ledger" / "candidate-a-signals.jsonl")
    # 只追加：2026-11-06 的三条原始信号不变；后续周记录可以新增
    original = [row for row in signal.load() if row.get("date") == "2026-11-06"]
    assert len(original) == 3
    assert signal.check() == []

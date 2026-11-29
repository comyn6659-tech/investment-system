"""固定池快照与已提交报告：快照校验、600519 实时评估与已提交账本不被改写。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.valuation.batch import BatchStore, build_snapshot, load_evidence
from engine.valuation.macro import load_macro_series
from engine.valuation.pipeline import evaluate_company

ROOT = Path(__file__).resolve().parent.parent


# --- 固定池估值与账本 -------------------------------------------------------
def test_pool_snapshot_and_live_600519_evaluation(policy, project_root):
    batch = BatchStore()
    manifest = batch.manifest
    assert manifest["schema_version"].startswith("quality-pool-snapshot/") and len(manifest["tables"]) >= 40
    assert manifest["total_bytes"] <= 200 * 1024 * 1024
    assert {"price", "shares"} <= {entry["kind"] for entry in manifest["tables"]}
    again = BatchStore()
    assert again.manifest["snapshot_id"] == manifest["snapshot_id"]
    snapshot = build_snapshot(batch, "600519")
    assert build_snapshot(again, "600519").snapshot_id == snapshot.snapshot_id
    for fact_id in ("fin.2025-12-31.revenue", "fin.2025-12-31.cash_equivalents_end", "profile.total_shares"):
        assert snapshot.fact(fact_id) is not None
    assert snapshot.fact("price.close").is_usable_number
    evidence = load_evidence("600519", name=batch.name_for("600519"),
                             industry=batch.industry_for("600519"), snapshot=snapshot)
    record = evaluate_company(
        policy, snapshot=snapshot, evidence=evidence, code="600519",
        pools=("quality", "income"),
        macro=load_macro_series(project_root / "data/macro/cn-10y-yield.json"))
    assert record["status"] in ("complete", "partial", "insufficient_data", "unsupported")
    if record["status"] in ("complete", "partial"):
        assert record["values"]["base"] > 0
        assert record["inputs"]["available_cash"] >= 0
        assert record["inputs"]["ebit_fy"] > 0
        assert record["two_layer"]["normalized_nopat"] > 0
    assert record["trial_conclusion"]["is_trial_only"] is True
    assert record["trial_conclusion"]["label"] == "待审查结论（政策 equity-policy-v2.0，待独立审查）"


def test_committed_reports_and_ledger_are_unchanged(project_root):
    data = json.loads((project_root / "data/pool-valuation/pool-member-valuation.json")
                      .read_text(encoding="utf-8"))
    assert data["counts"]["pool_members"] == 221 and len(data["results"]) == 221
    banks = {str(row["code"]).zfill(6) for row in json.loads(
        (project_root / "data/bank-pool/report.json").read_text(encoding="utf-8"))["in_pool"]}
    assert not banks & {row["code"] for row in data["results"]}
    assert sum(data["counts"]["conclusions"].values()) == 221 and data["ranking"] and data["undetermined"]
    for row in data["ranking"]:
        assert row["distance"] is not None and row["grade"] in ("A", "B") and row["pools"]
    assert (data["ledger"]["eligible"], data["ledger"]["baseline_before"],
            data["ledger"]["conflicts"]) == (88, 7, 0)
    assert data["ledger"]["existing_before"] >= 95
    regression = json.loads(
        (project_root / "data/pool-valuation/regression-30.json").read_text(encoding="utf-8"))
    assert (regression["summary"]["total"], regression["summary"]["passed"]) == (30, 30)
    assert regression["summary"]["base_diff_max"] <= 0.01
    for row in regression["rows"]:
        assert row["same_status"] and row["same_grade"] and row["same_conclusion"]
        assert row["base_old"] is None and row["base_new"] is None or row["base_rel_diff"] <= 0.01
    ledger = project_root / "data/ledger/equity-conclusions.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["record_id"] for row in rows[:7]] == [
        "concl-88c210a0d4d016ad", "concl-402f8110bf6c09c4", "concl-9957b79d595a05ee",
        "concl-ee16b991cc71c1d4", "concl-15b01838a5625ad4", "concl-338475441bcaa58b",
        "concl-74cec2debd853d5d",
    ]
    assert len(rows) >= 7



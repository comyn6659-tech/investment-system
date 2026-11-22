"""第四阶段第十批：池成员批量估值（R1–R7）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.valuation.batch import BatchStore, build_snapshot, load_evidence
from engine.valuation.policy import load_policy
from engine.valuation.pipeline import evaluate_company
from engine.valuation.inputs import load_macro_series

ROOT = Path(__file__).resolve().parent.parent
POOL_DIR = ROOT / "data" / "pool-valuation"
MANIFEST = POOL_DIR / "manifest.json"
REGRESSION = POOL_DIR / "regression-30.json"
REPORT_JSON = POOL_DIR / "pool-member-valuation.json"
POLICY = ROOT / "data" / "policies" / "equity-policy-v1.1.json"
MACRO = ROOT / "data" / "macro" / "cn-10y-yield.json"


@pytest.fixture(scope="module")
def batch():
    if not MANIFEST.exists():
        pytest.skip("池成员批量快照尚未构建")
    return BatchStore()


def test_batch_snapshot_size_and_replay(batch):
    manifest = batch.manifest
    assert manifest["schema_version"].startswith("quality-pool-snapshot/")
    assert manifest["total_bytes"] <= 200 * 1024 * 1024
    assert len(manifest["tables"]) >= 40
    assert any(entry["kind"] == "price" for entry in manifest["tables"])
    assert any(entry["kind"] == "shares" for entry in manifest["tables"])
    again = BatchStore()
    assert again.manifest["snapshot_id"] == manifest["snapshot_id"]
    snapshot = build_snapshot(batch, "600519")
    rebuilt = build_snapshot(again, "600519")
    assert snapshot.snapshot_id == rebuilt.snapshot_id
    assert snapshot.fact("fin.2025-12-31.revenue") is not None
    assert snapshot.fact("fin.2025-12-31.cash_equivalents_end") is not None
    assert snapshot.fact("profile.total_shares") is not None
    assert snapshot.fact("price.close").is_usable_number


def test_regression_30_matches_original_paths():
    if not REGRESSION.exists():
        pytest.skip("30 只回归尚未运行")
    data = json.loads(REGRESSION.read_text(encoding="utf-8"))
    assert data["summary"]["total"] == 30
    assert data["summary"]["passed"] == 30, [
        row for row in data["rows"] if row["code"] not in {r["code"] for r in data["rows"] if r["same_status"] and r["same_grade"] and r["same_conclusion"] and (r["base_rel_diff"] or 0) <= 0.01}
    ]
    assert data["summary"]["base_diff_max"] <= 0.01
    for row in data["rows"]:
        assert row["same_status"] and row["same_grade"] and row["same_conclusion"]
        assert (
            row["base_old"] is None
            and row["base_new"] is None
        ) or row["base_rel_diff"] <= 0.01


def test_batch_snapshot_600519_recomputes_policy_inputs(batch):
    policy = load_policy(POLICY)
    macro = load_macro_series(MACRO)
    snapshot = build_snapshot(batch, "600519")
    evidence = load_evidence("600519", name="贵州茅台", industry="白酒", snapshot=snapshot)
    record = evaluate_company(policy, snapshot=snapshot, evidence=evidence, macro=macro, code="600519")
    assert record["status"] in ("complete", "partial", "insufficient_data", "unsupported")
    if record["status"] in ("complete", "partial"):
        assert record["values"]["base"] > 0
        assert record["inputs"]["cash_equivalents_end"] is not None


def test_pool_report_contains_all_members_and_sections():
    if not REPORT_JSON.exists():
        pytest.skip("池成员估值报告尚未生成")
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    assert data["counts"]["pool_members"] == 221
    assert len(data["results"]) == 221
    banks = {
        str(row["code"]).zfill(6)
        for row in json.loads((ROOT / "data" / "bank-pool" / "report.json").read_text(encoding="utf-8"))["in_pool"]
    }
    assert not banks & {row["code"] for row in data["results"]}
    assert data["counts"]["conclusions"]["candidate_buy_point"] >= 0
    assert sum(data["counts"]["conclusions"].values()) == 221
    assert data["ranking"]
    for row in data["ranking"]:
        assert row["distance"] is not None
        assert row["grade"] in ("A", "B")
        assert row["pools"]
    assert data["undetermined"]
    assert data["ledger"]["eligible"] == 88
    assert data["ledger"]["baseline_before"] == 7
    assert data["ledger"]["existing_before"] >= 95
    assert data["ledger"]["conflicts"] == 0


def test_existing_conclusion_records_unchanged():
    ledger = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    expected = [
        "concl-88c210a0d4d016ad",
        "concl-402f8110bf6c09c4",
        "concl-9957b79d595a05ee",
        "concl-ee16b991cc71c1d4",
        "concl-15b01838a5625ad4",
        "concl-338475441bcaa58b",
        "concl-74cec2debd853d5d",
    ]
    assert [row["record_id"] for row in rows[:7]] == expected
    assert len(rows) >= 7



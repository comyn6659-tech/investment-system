"""影子运行与对照报告：只追加、与正式账本分开、出错不影响正式更新、报告在夹具上正确。"""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from engine.app import update_cli
from engine.data import daily_update
from engine.ledger.conclusions import ConclusionLedger, ConclusionRecord
from engine.valuation import shadow
from engine.valuation.macro import load_macro_series
from engine.valuation.market import MACRO_PATH, MarketContext
from engine.valuation.policy import load_policy

ANALYSIS_DATE = date(2026, 11, 20)


@pytest.fixture(scope="module")
def draft_policy(project_root):
    return load_policy(project_root / "data" / "policies" / "equity-policy-v1.2-draft.json")


@pytest.fixture(scope="module")
def macro():
    return load_macro_series(MACRO_PATH)


@pytest.fixture(scope="module")
def market():
    """离线行情：与正式运行同一份批量财务快照，不用实时价。"""
    return MarketContext(use_live_quotes=False)


def _run_shadow(market, policy, macro, ledger, codes):
    return shadow.run_shadow(
        market=market, analysis_date=ANALYSIS_DATE, codes=codes,
        policy=policy, macro=macro, ledger_path=ledger,
    )


def test_shadow_ledger_is_separate_and_only_appends_changes(
    tmp_path, draft_policy, macro, market
):
    ledger = tmp_path / shadow.SHADOW_LEDGER_NAME
    assert ledger.name != shadow.FORMAL_LEDGER_NAME
    first = _run_shadow(market, draft_policy, macro, ledger, ["600519", "000333"])
    assert first["errors"] == [] and first["evaluated"] == 2
    assert len(first["added"]) == 2 and ledger.exists()

    rows = shadow.load_shadow_rows(ledger)
    assert len(rows) == 2
    required = {
        "analysis_date", "code", "instrument_id", "policy_id", "policy_file",
        "policy_file_sha256", "conclusion", "grade", "candidate_entry_price", "base_value",
        "price", "reason_codes",
    }
    assert required <= set(rows[0])
    assert rows[0]["policy_id"] == draft_policy.policy_id
    assert rows[0]["analysis_date"] == ANALYSIS_DATE.isoformat()
    assert rows[0]["conclusion"] in {
        "candidate_buy_point", "wait", "avoid", "undetermined",
    }
    assert len(rows[0]["policy_file_sha256"]) == 64

    second = _run_shadow(market, draft_policy, macro, ledger, ["600519", "000333"])
    assert second["added"] == [] and len(second["skipped"]) == 2
    assert len(shadow.load_shadow_rows(ledger)) == 2
    assert "已批准" not in ledger.read_text(encoding="utf-8")


def test_shadow_appends_when_conclusion_or_grade_changes(
    tmp_path, draft_policy, macro, market
):
    ledger = tmp_path / "shadow.jsonl"
    seeded = {
        "schema_version": shadow.SHADOW_SCHEMA_VERSION, "record_id": "shdw-seed",
        "instrument_id": "EQUITY:600519.SH", "code": "600519", "name": "贵州茅台",
        "analysis_date": "2026-11-01", "policy_id": draft_policy.policy_id,
        "policy_file": draft_policy.path, "policy_file_sha256": "0" * 64,
        "policy_digest": "pol-seed", "conclusion": "candidate_buy_point", "grade": "A",
        "candidate_entry_price": 1.0, "base_value": 2.0, "price": 1.0,
        "price_date": "2026-10-31", "reason_codes": [],
    }
    ledger.write_text(json.dumps(seeded, ensure_ascii=False) + "\n", encoding="utf-8")

    result = _run_shadow(market, draft_policy, macro, ledger, ["600519"])
    assert len(result["added"]) == 1
    rows = shadow.load_shadow_rows(ledger)
    assert len(rows) == 2 and rows[-1]["instrument_id"] == "EQUITY:600519.SH"


def test_shadow_records_company_error_and_continues(
    tmp_path, draft_policy, macro, market, monkeypatch
):
    original = shadow.evaluate_equity

    def flaky(code, **kwargs):
        if code == "000333":
            raise RuntimeError("boom")
        return original(code, **kwargs)

    monkeypatch.setattr(shadow, "evaluate_equity", flaky)
    ledger = tmp_path / "shadow.jsonl"
    result = _run_shadow(market, draft_policy, macro, ledger, ["000333", "600519"])
    assert [item["code"] for item in result["errors"]] == ["000333"]
    assert "boom" in result["errors"][0]["error"]
    assert result["evaluated"] == 1 and len(result["added"]) == 1


class _Store:
    """替代监测账本：池名单固定，便于核对影子运行只取非银行公司。"""

    def effective_sets(self, report_sets):
        return {
            "quality": {"600519", "600036"}, "income": {"000333"}, "bank": {"600036"},
        }


def _clock() -> datetime:
    return datetime(2026, 11, 24, 18, 30)


def test_shadow_step_excludes_banks_and_failure_does_not_fail_update(monkeypatch, market):
    captured = {}

    def fake_run_shadow(**kwargs):
        captured.update(kwargs)
        return {"evaluated": 0, "added": [], "skipped": [], "errors": []}

    monkeypatch.setattr(shadow, "run_shadow", fake_run_shadow)
    step = daily_update._shadow_step(_clock(), market, _Store())
    assert step["step"] == daily_update.SHADOW_STEP and step["status"] == "ok"
    assert captured["codes"] == {"600519", "000333"}
    assert captured["analysis_date"] == date(2026, 11, 24)

    def boom(**kwargs):
        raise RuntimeError("影子坏了")

    monkeypatch.setattr(shadow, "run_shadow", boom)
    failed = daily_update._shadow_step(_clock(), market, _Store())
    assert failed["status"] == "error" and "影子坏了" in failed["error"]
    assert daily_update._overall_status([failed]) == "ok"


def test_shadow_step_dry_run_does_not_run(monkeypatch, market):
    def fail(**kwargs):
        raise AssertionError("dry-run 不应运行影子")

    monkeypatch.setattr(shadow, "run_shadow", fail)
    step = daily_update._shadow_step(_clock(), market, _Store(), dry_run=True)
    assert step["status"] == "skipped" and "dry-run" in step["reason"]


def test_update_summary_shows_shadow_step_details():
    payload = {
        "status": "ok", "run_at": "2026-11-24T18:30:00+08:00",
        "steps": [{
            "step": daily_update.SHADOW_STEP, "status": "ok", "evaluated": 221,
            "added": ["a", "b", "c"], "skipped": ["d", "e"], "errors": [],
            "gap_summary": "发现缺口 0 个、补上 0 个、无法补 0 个",
        }],
    }
    text = daily_update.summary_text(payload)
    assert "影子运行：ok 评估 221 家，追加 3 条，未变 2 家，出错 0 家" in text
    assert "发现缺口" not in text


def _formal_record(*, instrument_id, code, conclusion, grade) -> ConclusionRecord:
    return ConclusionRecord(
        instrument_id=instrument_id, code=code, analysis_date="2026-11-20",
        policy_version="equity-policy-v1.1", policy_digest="pol-test",
        snapshot_id="snap-test", price=10.0, price_date="2026-11-19",
        values={"pessimistic": 5.0, "base": 10.0, "optimistic": 15.0},
        grade=grade, margin_of_safety=0.4, conclusion=conclusion,
        binding_condition="安全边际", recorded_at="2026-11-20T12:00:00+08:00",
    )


def _shadow_row(*, instrument_id, code, name, conclusion, grade, reason_codes=()) -> dict:
    return {
        "schema_version": shadow.SHADOW_SCHEMA_VERSION, "record_id": f"shdw-{code}",
        "instrument_id": instrument_id, "code": code, "name": name,
        "analysis_date": "2026-11-20", "policy_id": "equity-policy-v1.2-draft",
        "policy_file": "data/policies/equity-policy-v1.2-draft.json",
        "policy_file_sha256": "a" * 64, "policy_digest": "pol-test",
        "conclusion": conclusion, "grade": grade, "candidate_entry_price": 8.0,
        "base_value": 10.0, "price": 9.0, "price_date": "2026-11-19",
        "reason_codes": list(reason_codes),
    }


def test_shadow_report_counts_and_differences_on_fixture(tmp_path):
    formal = tmp_path / "formal.jsonl"
    ConclusionLedger(formal).append([
        _formal_record(
            instrument_id="EQUITY:600519.SH", code="600519", conclusion="wait", grade="B",
        ),
        _formal_record(
            instrument_id="EQUITY:000333.SZ", code="000333", conclusion="avoid", grade="A",
        ),
    ])
    shadow_ledger = tmp_path / "shadow.jsonl"
    rows = [
        _shadow_row(
            instrument_id="EQUITY:600519.SH", code="600519", name="贵州茅台",
            conclusion="candidate_buy_point", grade="A", reason_codes=["POLICY_GRADE_C"],
        ),
        _shadow_row(
            instrument_id="EQUITY:000333.SZ", code="000333", name="美的集团",
            conclusion="avoid", grade="A",
        ),
        _shadow_row(
            instrument_id="EQUITY:000858.SZ", code="000858", name="五粮液",
            conclusion="candidate_buy_point", grade="A",
        ),
    ]
    shadow_ledger.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    before = shadow_ledger.read_text(encoding="utf-8")
    formal_before = formal.read_text(encoding="utf-8")

    payload = shadow.shadow_report(formal_path=formal, shadow_ledger_path=shadow_ledger)
    assert payload["status"] == "ok" and payload["covered"] == 3
    assert payload["missing_formal"] == 1
    assert payload["formal_conclusions"]["wait"] == 1
    assert payload["formal_conclusions"]["avoid"] == 1
    assert payload["formal_conclusions"][shadow.FORMAL_MISSING] == 1
    assert payload["shadow_conclusions"]["candidate_buy_point"] == 2
    assert [item["code"] for item in payload["differences"]] == ["600519"]
    assert payload["differences"][0]["formal"] == "wait"
    assert payload["differences"][0]["shadow"] == "candidate_buy_point"

    text = shadow.report_text(payload)
    assert "600519" in text and "等待 → 候选买点" in text and "POLICY_GRADE_C" in text
    assert "000858" not in text
    assert shadow_ledger.read_text(encoding="utf-8") == before
    assert formal.read_text(encoding="utf-8") == formal_before


def test_shadow_report_empty_ledger(tmp_path):
    payload = shadow.shadow_report(
        formal_path=tmp_path / "none.jsonl", shadow_ledger_path=tmp_path / "none2.jsonl",
    )
    assert payload["status"] == "empty" and payload["covered"] == 0
    assert "还没有记录" in shadow.report_text(payload)


def test_update_cli_shadow_report_is_read_only(capsys):
    assert update_cli.main(["--shadow-report"]) == 0
    assert "影子运行对照" in capsys.readouterr().out


def test_v1_2_draft_metadata_is_unapproved(project_root):
    path = project_root / "data" / "policies" / "equity-policy-v1.2-draft.json"
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["status"] == "draft_unapproved" and data["approved"] is False
    assert data["version_date"] == "2026-11-24"
    assert "草案" in data["label"] and "未批准" in data["label"]
    assert "已批准" not in text
    assert data["scope"]["decision_use"] == "shadow_only"
    assert data["scope"]["approval"]["approved"] is False
    assert data["approval"]["approved_at"] is None
    assert data["approval"]["approved_by"] is None
    assert data["approval"]["review_date"] is None
    policy = load_policy(path)
    assert policy.approved is False and policy.status == "draft_unapproved"


def test_draft_policy_selection_and_app_does_not_read_shadow(project_root, draft_policy):
    policies = shadow.draft_policy_paths(project_root / "data" / "policies")
    assert [path.name for path in policies] == ["equity-policy-v1.2-draft.json"]
    assert shadow.load_draft_policy(project_root / "data" / "policies").policy_id == (
        draft_policy.policy_id
    )
    app_files = sorted(
        path for path in (project_root / "engine" / "app").rglob("*.py")
        if path.name != "update_cli.py"  # 只有只读对照命令提到影子运行
    )
    assert app_files
    for path in app_files:
        assert "shadow" not in path.read_text(encoding="utf-8").lower(), path.name

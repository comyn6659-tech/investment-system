"""影子运行与对照报告：只追加、与正式账本分开、出错不影响正式更新、对照按同一批输入现算。"""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from engine.app import update_cli
from engine.data import daily_update
from engine.valuation import shadow
from engine.valuation.macro import load_macro_series
from engine.valuation.market import MACRO_PATH, MarketContext
from engine.valuation.policy import load_policy

ANALYSIS_DATE = date(2026, 11, 20)
FORMAL_LEDGER_FILE = "equity-conclusions.jsonl"


@pytest.fixture(scope="module")
def draft_policy(project_root):
    return load_policy(project_root / "data" / "policies" / "equity-policy-v1.2-draft.json")


@pytest.fixture(scope="module")
def approved_policy(project_root):
    return load_policy(project_root / "data" / "policies" / "equity-policy-v1.1.json")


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
    assert ledger.name == shadow.SHADOW_LEDGER_NAME != FORMAL_LEDGER_FILE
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


# --- 对照报告：同一批输入下 v1.1 与草案各算一遍（不读正式账本） ---------------

# 代码 → 两边各自的（名称、结论、等级、状态、原因码）；002027 是只有等级不同的组。
_FAKE_OUTCOMES = {
    "000333": {
        "formal": ("美的集团", "avoid", "A", "complete", ()),
        "draft": ("美的集团", "avoid", "B", "complete", ()),
    },
    "002027": {
        "formal": ("分众传媒", "undetermined", "C", "partial", ("BRIDGE_RECONCILIATION_GAP",)),
        "draft": ("分众传媒", "undetermined", "B", "partial", ("BRIDGE_RECONCILIATION_GAP",)),
    },
    "600519": {
        "formal": ("贵州茅台", "wait", "B", "complete", ()),
        "draft": ("贵州茅台", "candidate_buy_point", "A", "complete", ()),
    },
    "601019": {
        "formal": ("山东出版", "undetermined", "C", "complete", ()),
        "draft": ("山东出版", "candidate_buy_point", "A", "complete", ()),
    },
    "000858": {
        "formal": ("五粮液", "undetermined", "C", "complete", ()),
        "draft": ("五粮液", "undetermined", "C", "complete", ()),
    },
}


def _evaluation(code: str, spec) -> dict:
    name, conclusion, grade, status, reason_codes = spec
    return {
        "name": name,
        "record": {
            "code": code, "instrument_id": f"EQUITY:{code}.SH",
            "trial_conclusion": {"conclusion": conclusion},
            "grade": {"grade": grade}, "status": status,
            "reason_codes": list(reason_codes),
            "route": {"family": "non_financial", "status": "selected"},
        },
    }


def _patch_compare_evaluator(monkeypatch, approved_policy):
    """按政策 id 返回夹具结果，并记录每家公司实际用过的政策。"""
    calls: list[tuple[str, str]] = []

    def fake(market, policy, macro, code, analysis_date):
        calls.append((code, policy.policy_id))
        side = "formal" if policy.policy_id == approved_policy.policy_id else "draft"
        return _evaluation(code, _FAKE_OUTCOMES[code][side])

    monkeypatch.setattr(shadow, "_evaluate", fake)
    return calls


def test_compare_uses_fresh_v1_1_and_lists_all_conclusion_or_grade_changes(
    monkeypatch, market, macro, approved_policy, draft_policy
):
    calls = _patch_compare_evaluator(monkeypatch, approved_policy)
    ledger_path = shadow.shadow_path()
    before = ledger_path.read_bytes() if ledger_path.exists() else None

    payload = shadow.compare_equity_policies(
        market=market, analysis_date=ANALYSIS_DATE, codes=list(_FAKE_OUTCOMES),
        formal_policy=approved_policy, draft_policy=draft_policy, macro=macro,
    )

    assert {(code, policy_id) for code, policy_id in calls} == {
        (code, policy.policy_id)
        for code in _FAKE_OUTCOMES
        for policy in (approved_policy, draft_policy)
    }
    assert payload["status"] == "ok" and payload["covered"] == 5
    assert payload["conclusion_changed"] == 2 and payload["grade_changed"] == 4
    assert [item["code"] for item in payload["differences"]] == [
        "000333", "002027", "600519", "601019",
    ]
    assert payload["formal_conclusions"] == {
        "candidate_buy_point": 0, "wait": 1, "avoid": 1, "undetermined": 3,
    }
    assert payload["draft_conclusions"] == {
        "candidate_buy_point": 2, "wait": 0, "avoid": 1, "undetermined": 2,
    }
    assert payload["formal_grades"] == {"A": 1, "B": 1, "C": 3}
    assert payload["draft_grades"] == {"A": 2, "B": 2, "C": 1}
    assert payload["errors"] == []

    text = shadow.report_text(payload)
    assert "结论不同 2 家、等级不同 4 家，合计列出 4 家" in text
    assert "000333 美的集团：回避/A → 回避/B" in text
    assert "002027 分众传媒：无法判断/C → 无法判断/B" in text
    assert "原因码 v1.1：BRIDGE_RECONCILIATION_GAP；草案：BRIDGE_RECONCILIATION_GAP" in text
    assert "600519 贵州茅台：等待/B → 候选买点/A" in text
    assert "601019 山东出版：无法判断/C → 候选买点/A（原因码 v1.1：POLICY_GRADE_C；草案：—）" in text
    assert "000858" not in text

    after = ledger_path.read_bytes() if ledger_path.exists() else None
    assert after == before


def test_compare_requires_approved_baseline(monkeypatch, market, macro, draft_policy):
    with pytest.raises(shadow.ShadowError, match="已批准"):
        shadow.compare_equity_policies(
            market=market, analysis_date=ANALYSIS_DATE, codes=["600519"],
            formal_policy=draft_policy, draft_policy=draft_policy, macro=macro,
        )


def test_compare_records_company_error_and_continues(
    monkeypatch, market, macro, approved_policy, draft_policy
):
    _patch_compare_evaluator(monkeypatch, approved_policy)
    patched = shadow._evaluate

    def flaky(market, policy, macro, code, analysis_date):
        if code == "000333":
            raise RuntimeError("boom")
        return patched(market, policy, macro, code, analysis_date)

    monkeypatch.setattr(shadow, "_evaluate", flaky)
    payload = shadow.compare_equity_policies(
        market=market, analysis_date=ANALYSIS_DATE, codes=["000333", "600519"],
        formal_policy=approved_policy, draft_policy=draft_policy, macro=macro,
    )

    assert [item["code"] for item in payload["errors"]] == ["000333"]
    assert "boom" in payload["errors"][0]["error"]
    assert payload["covered"] == 1 and len(payload["differences"]) == 1
    assert "评估出错 1 家：000333 RuntimeError: boom" in shadow.report_text(payload)


def test_compare_empty_scope(project_root, market, macro, approved_policy, draft_policy):
    payload = shadow.compare_equity_policies(
        market=market, analysis_date=ANALYSIS_DATE, codes=[],
        formal_policy=approved_policy, draft_policy=draft_policy, macro=macro,
    )
    assert payload["status"] == "empty" and payload["covered"] == 0
    assert "没有可比较的公司" in shadow.report_text(payload)


def _patch_scope(monkeypatch, codes=("600519",)) -> date:
    scope_date = date(2026, 11, 18)
    monkeypatch.setattr(
        update_cli, "_shadow_scope",
        lambda: (MarketContext(use_live_quotes=False), scope_date, set(codes)),
    )
    return scope_date


def test_update_cli_shadow_report_is_read_only(monkeypatch, capsys):
    _patch_scope(monkeypatch)
    ledger_path = shadow.shadow_path()
    before = ledger_path.read_bytes() if ledger_path.exists() else None

    assert update_cli.main(["--shadow-report"]) == 0
    out = capsys.readouterr().out
    assert "影子对照" in out and "分析日：2026-11-18" in out and "覆盖 1 家" in out
    after = ledger_path.read_bytes() if ledger_path.exists() else None
    assert after == before


def test_update_cli_shadow_runs_offline_and_prints_report(monkeypatch, capsys):
    scope_date = _patch_scope(monkeypatch)
    ledger_path = shadow.shadow_path()

    assert update_cli.main(["--shadow"]) == 0
    out = capsys.readouterr().out
    assert "影子运行：" in out and "影子对照" in out
    rows = shadow.load_shadow_rows(ledger_path)
    assert rows and rows[-1]["analysis_date"] == scope_date.isoformat()
    assert "已批准" not in ledger_path.read_text(encoding="utf-8")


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
        if path.name != "update_cli.py"  # 只有影子命令提到影子运行
    )
    assert app_files
    for path in app_files:
        assert "shadow" not in path.read_text(encoding="utf-8").lower(), path.name

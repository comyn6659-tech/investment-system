"""账本测试：只追加、改判、追溯复算、新鲜度与测试隔离。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine import clock
from engine.app.service import AskService
from engine.ledger import paths as ledger_paths
from engine.ledger import trace as policy_trace
from engine.ledger.conclusions import (
    ConclusionConflict,
    ConclusionLedger,
    ConclusionLedgerError,
    ConclusionRecord,
)
from engine.ledger.recompute import recompute
from engine.ledger.records import record_bank, record_equity
from engine.app import stock_cards
from engine.valuation import bank as bank_module
from engine.valuation import reason_codes as rc
from engine.valuation.batch import BatchStore, build_snapshot
from engine.valuation.conclusion import append_evaluation
from engine.valuation.freshness import check_freshness

ROOT = Path(__file__).resolve().parent.parent
REAL_LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"
APPROVED_POLICY = ROOT / "data" / "policies" / "equity-policy-v2.0.json"
BATCH = BatchStore()
POLICY = SimpleNamespace(policy_id="equity-policy-v2.0", policy_digest="pol-test")
FORMAL = ("candidate_buy_point", "wait", "avoid")


# --- 公共构造 ---------------------------------------------------------------
def _formal(
    conclusion: str = "wait", *, code: str = "600519", price: float = 1402.3,
    snapshot: str = "snap-test",
) -> ConclusionRecord:
    return ConclusionRecord(
        instrument_id=f"EQUITY:{code}.SH",
        code=code,
        analysis_date="2026-11-12",
        policy_version="equity-policy-v2.0",
        policy_digest="pol-test",
        snapshot_id=snapshot,
        price=price,
        price_date="2026-11-11",
        values={"pessimistic": 1038.2, "base": 1144.66, "optimistic": 1558.7},
        grade="B",
        margin_of_safety=0.4,
        conclusion=conclusion,
        binding_condition="安全边际",
        recorded_at="2026-11-12T12:00:00+08:00",
    )


def _reversal(reversal_of: str, **overrides) -> ConclusionRecord:
    fields = dict(
        instrument_id="EQUITY:601216.SH",
        code="601216",
        analysis_date="2026-11-13",
        policy_version="equity-policy-v2.0",
        policy_digest="pol-test",
        snapshot_id="snap-b",
        price=None,
        price_date="",
        values={},
        grade="",
        margin_of_safety=None,
        conclusion="undetermined",
        binding_condition="",
        record_type="reversal",
        reason_codes=("MODEL_FAMILY_NOT_IMPLEMENTED",),
        reason="测试原因",
        reversal_of=reversal_of,
    )
    fields.update(overrides)
    return ConclusionRecord(**fields)


def _undetermined() -> dict:
    return {
        "instrument_id": "EQUITY:601216.SH",
        "code": "601216",
        "status": "unsupported",
        "status_reason": "企业族 cyclical 首版未实现路线",
        "snapshot_id": "snap-b",
        "price": None,
        "price_as_of": None,
        "values": {},
        "grade": {"grade": "C"},
        "trial_conclusion": {"conclusion": "undetermined"},
        "route": {
            "family": "cyclical",
            "status": "family_not_implemented",
            "applicable_model_category": "周期位置判断 + 正常化现金流折现",
            "reasons": [{"observed": {"cyclical_list": {"group": "基础化工"}}}],
        },
        "reason_codes": [],
    }


def _tampered_base(row: dict, value: float) -> dict:
    """复制记录并改写基准价值，record_id 按新内容重算。"""
    data = json.loads(json.dumps(row))
    data["values"]["base"] = value
    data["record_id"] = ConclusionRecord.from_dict(data).record_id
    return data


def _legacy(row: dict) -> dict:
    data = json.loads(json.dumps(row))
    data.pop("trace", None)
    data["snapshot_id"] = "snap-missing-legacy"
    data["record_id"] = ConclusionRecord.from_dict(data).record_id
    return data


@pytest.fixture(scope="module")
def new_records(tmp_path_factory) -> list[dict]:
    """离线生成一条新个股结论（带完整追溯字段）：正式账本只由「每日更新」写。"""
    ledger_path = tmp_path_factory.mktemp("new-conclusions") / "equity-conclusions.jsonl"
    service = AskService(
        allow_update=False, ledger_path=ledger_path,
        use_live_quotes=True, analysis_date=date(2026, 11, 15),
    )
    result = stock_cards.evaluate_stock(service, "603337")
    record_equity(
        result["record"], ledger_path=ledger_path, policy=service.policy,
        analysis_date=date(2026, 11, 15).isoformat(),
    )
    return ConclusionLedger(ledger_path).load()


@pytest.fixture(scope="module")
def snapshot():
    return build_snapshot(BATCH, "600519")


# --- 追溯与复算 -------------------------------------------------------------
def test_new_conclusions_carry_trace_and_recompute_consistently(new_records):
    rows = new_records
    assert {row["code"] for row in rows} == {"603337"}
    for row in rows:
        trace = row["trace"]
        assert trace["schema_version"] == "conclusion-trace/1"
        policy = trace["policy"]
        assert policy["policy_id"] == row["policy_version"]
        assert policy["sha256"] == ledger_paths.file_sha256(ROOT / policy["path"])
        financial = trace["financial"]
        assert financial["kind"] == "batch_snapshot"
        assert (ROOT / financial["path"]).exists()
        for item in financial.get("files") or []:
            assert (ROOT / item["path"]).exists()
        quote = trace["quote"]
        assert quote["sha256"] and quote["price_date"] == row["price_date"]
        assert (ROOT / quote["path"]).exists()
        result = recompute(row)
        assert result["status"] == "consistent", result
        assert result["mismatched_fields"] == []
        for item in result["fields"]:
            assert item["ok"]
            if item["relative_difference"] is not None:
                assert item["relative_difference"] <= 1e-9


def _approved_bank_policy(tmp_path: Path):
    """把仓库里的待审查银行政策复制成临时 approved 文件（只改状态，数字不动）。"""
    payload = json.loads(
        (ROOT / "data/policies/bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    payload["status"] = "approved"
    payload["approved"] = True
    path = tmp_path / "bank-valuation-v3.0-approved.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path, bank_module.load_policy(path)


def _bank_valuation(day: date = date(2026, 11, 16)) -> dict:
    valuation = bank_module.valuation_for("600036", analysis_date=day)
    assert valuation is not None
    return valuation


def test_bank_v30_formal_record_fields_chain_and_recompute(tmp_path):
    """批准后一条银行记录：v3.0 字段齐全、上同一链、`--recompute` 逐项一致。"""
    path, approved = _approved_bank_policy(tmp_path)
    digest = ledger_paths.file_sha256(path)
    valuation = _bank_valuation()
    trace = policy_trace.bank_trace(
        policy_path=bank_module.POLICY, price_date=valuation["price_date"],
        use_live_quotes=False,
    )
    ledger_path = tmp_path / "equity-conclusions.jsonl"
    outcome = record_bank(
        valuation, ledger_path=ledger_path, analysis_date="2026-11-16",
        policy=approved, policy_digest=digest, trace=trace,
    )
    assert outcome["status"] == "added"
    ledger = ConclusionLedger(ledger_path)
    rows = ledger.load()
    assert len(rows) == 1
    row = rows[0]
    assert row["instrument_id"] == "EQUITY:600036.SH"
    assert row["policy_version"] == "bank-valuation-v3.0" and row["policy_digest"] == digest
    assert row["price"] == valuation["price"] and row["price_date"] == valuation["price_date"]
    assert row["conclusion"] == valuation["conclusion"] == "wait"
    assert row["binding_condition"] == "市净率历史分位" and row["values"] == {}
    bank_fields = row["bank"]
    for key in ("bvps", "report_date", "pb", "pb_percentile", "history_months",
                "history_end", "critical"):
        assert key in bank_fields, key
    assert bank_fields["pb_percentile"] == valuation["pb_percentile"]
    assert bank_fields["pb"] == pytest.approx(valuation["pb"])
    assert bank_fields["report_date"] == "2026-09-30"
    assert bank_fields["history_end"] == "2026-10" and bank_fields["history_months"] == 106
    assert bank_fields["critical"] == valuation["critical"]["items"]
    assert row["prev_hash"] == "0" * 64
    assert ledger.chain_report()["problems"] == []
    assert ledger.read_anchor()["lines"] == 1

    result = recompute(row)
    assert result["status"] == "consistent" and result["mismatched_fields"] == []

    tampered = json.loads(json.dumps(row))
    tampered["bank"]["pb_percentile"] = float(tampered["bank"]["pb_percentile"]) + 1.0
    tampered["record_id"] = ConclusionRecord.from_dict(tampered).record_id
    bad = recompute(tampered)
    assert bad["status"] == "inconsistent"
    assert "bank.pb_percentile" in bad["mismatched_fields"]

    run = subprocess.run(
        [sys.executable, "-m", "engine.app", "--recompute", row["record_id"],
         "--ledger", str(ledger_path)],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    assert run.returncode == 0, run.stderr[-500:]
    assert json.loads(run.stdout)["status"] == "consistent"


def test_bank_v30_pending_policy_does_not_write(tmp_path):
    """规则未批准（pending_review，现状不是）：record_bank 不写银行正式账本，只返回原因。"""
    pending = dict(bank_module.load_policy())
    pending["status"] = "pending_review"
    pending["approved"] = False
    outcome = record_bank(
        _bank_valuation(), ledger_path=tmp_path / "equity-conclusions.jsonl",
        analysis_date="2026-11-16", policy=pending,
        policy_digest="pending-digest",
    )
    assert outcome["status"] == "skipped" and "待独立审查" in outcome["reason"]
    assert not (tmp_path / "equity-conclusions.jsonl").exists()


def test_bank_v21_records_are_read_only(project_root):
    """v2.1 代码已删；历史记录只读，不报错也不复算。"""
    path = project_root / "data/ledger/equity-conclusions.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    legacy = [row for row in rows if row.get("policy_version") == "bank-valuation-v2.1"]
    assert legacy, "账本里应有 v2.1 历史记录"
    result = recompute(legacy[0])
    assert result["status"] == "not_recomputable"
    assert "只读" in result["reason"] and "不再复算" in result["reason"]


def test_tampered_and_legacy_records_cannot_be_consistent(new_records):
    rows = new_records
    tampered = _tampered_base(rows[0], float(rows[0]["values"]["base"]) * 1.01)
    result = recompute(tampered)
    assert result["status"] == "inconsistent"
    assert "values.base" in result["mismatched_fields"]

    result = recompute(_legacy(rows[0]))
    assert result["status"] == "not_recomputable"
    assert "未记录批量财务快照 ID" in result["reason"]
    assert "无法证明" in result["reason"]


def test_recompute_command_exit_codes(tmp_path, new_records):
    rows = new_records
    consistent = rows[0]
    inconsistent = _tampered_base(rows[0], 1.0)
    legacy = _legacy(rows[0])
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        "".join(
            json.dumps(row, ensure_ascii=False) + "\n"
            for row in (consistent, inconsistent, legacy)
        ),
        encoding="utf-8",
    )

    def run(record_id: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "engine.app", "--recompute", record_id, "--ledger", str(ledger)],
            cwd=ROOT, capture_output=True, text=True, timeout=180,
        )

    ok = run(consistent["record_id"])
    assert ok.returncode == 0, ok.stderr[-500:]
    assert json.loads(ok.stdout)["status"] == "consistent"
    bad = run(inconsistent["record_id"])
    assert bad.returncode == 1, bad.stderr[-500:]
    assert json.loads(bad.stdout)["status"] == "inconsistent"
    old = run(legacy["record_id"])
    assert old.returncode == 2, old.stderr[-500:]
    payload = json.loads(old.stdout)
    assert payload["status"] == "not_recomputable"
    assert "无法证明" in payload["reason"]


# --- 只追加与篡改检测 -------------------------------------------------------
def test_ledger_is_append_only_and_detects_tampering(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    added = ledger.append([_formal()])
    assert len(added["added"]) == 1 and added["skipped"] == []

    duplicate = ledger.append([_formal()])
    assert duplicate["added"] == [] and duplicate["skipped"] == added["added"]
    with pytest.raises(ConclusionConflict):
        ledger.append([_formal(price=1.0)])
    with pytest.raises(ConclusionLedgerError):
        ledger.append([_formal("undetermined")])
    assert ledger.check() == []

    data = json.loads(path.read_text(encoding="utf-8"))
    data["price"] = 1.0
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    problems = ledger.check()
    assert problems and "改写" in problems[0]


def test_repository_ledger_is_structurally_valid():
    rows = ConclusionLedger(REAL_LEDGER).load()
    assert {row["code"] for row in rows} >= {"600519", "600036"}
    assert all(row.get("record_id") for row in rows)
    assert ConclusionLedger(REAL_LEDGER).check() == []

    by_id = {row["record_id"]: row for row in rows}
    reversals = [row for row in rows if row.get("record_type") == "reversal"]
    assert {row["code"] for row in reversals} >= {"601216", "600486"}
    for row in reversals:
        assert row["conclusion"] == "undetermined"
        assert row["reason_codes"] and row["reason"]
        target = by_id[row["reversal_of"]]
        assert target.get("record_type", "formal") == "formal"
        assert target["conclusion"] in FORMAL


# --- 改判 -------------------------------------------------------------------
def test_reversal_targets_latest_formal_and_is_not_duplicated(tmp_path):
    ledger = ConclusionLedger(tmp_path / "ledger.jsonl")
    older = _formal(code="601216", snapshot="snap-a", conclusion="candidate_buy_point")
    latest = _formal(code="601216", snapshot="snap-a2")
    ledger.append([older, latest])

    outcome = append_evaluation(ledger, _undetermined(), policy=POLICY, analysis_date="2026-11-13")
    assert outcome["type"] == "reversal" and outcome["status"] == "added"
    rows = ledger.load()
    assert len(rows) == 3
    reversal = rows[-1]
    assert reversal["record_type"] == "reversal"
    assert reversal["conclusion"] == "undetermined"
    assert reversal["reversal_of"] == latest.record_id
    assert reversal["analysis_date"] == "2026-11-13"
    assert reversal["snapshot_id"] == "snap-b"
    assert reversal["policy_version"] == "equity-policy-v2.0"
    assert reversal["reason_codes"] == [
        "MODEL_FAMILY_NOT_IMPLEMENTED", "CYCLICAL_INDUSTRY_LIST_MATCH",
    ]
    assert "强周期行业" in reversal["reason"] and "系统不对周期股定价" in reversal["reason"]
    assert ledger.check() == []

    again = append_evaluation(ledger, _undetermined(), policy=POLICY, analysis_date="2026-11-13")
    assert again["type"] == "none"
    assert len(ledger.load()) == 3


def test_reversal_without_prior_formal_writes_nothing(tmp_path):
    ledger = ConclusionLedger(tmp_path / "ledger.jsonl")
    outcome = append_evaluation(ledger, _undetermined(), policy=POLICY, analysis_date="2026-11-13")
    assert outcome["type"] == "none"
    assert ledger.load() == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"reason_codes": (), "reason": ""}, "必须带原因码"),
        ({"reversal_of": "concl-not-exist"}, "找不到被改判记录"),
    ],
)
def test_reversal_record_requires_reason_and_existing_target(tmp_path, overrides, message):
    ledger = ConclusionLedger(tmp_path / "ledger.jsonl")
    formal = _formal(code="601216", snapshot="snap-a", conclusion="candidate_buy_point")
    ledger.append([formal])
    overrides = {"reversal_of": formal.record_id, **overrides}
    with pytest.raises(ConclusionLedgerError, match=message):
        ledger.append([_reversal(**overrides)])


@pytest.mark.parametrize(
    ("question", "code"),
    [("君正集团以前的结论", "601216"), ("扬农化工以前的结论", "600486")],
)
def test_history_question_renders_reversal_and_reason(question, code):
    assert code in {row["code"] for row in ConclusionLedger(REAL_LEDGER).load()}
    service = AskService(
        allow_update=False, use_live_quotes=False,
        analysis_date=date(2026, 11, 14),
    )
    text = service.ask(question).markdown
    assert "账本记录共 " in text
    assert "无法判断（改判）" in text
    assert "改判原因：" in text


# --- 新鲜度护栏 -------------------------------------------------------------
def test_freshness_guard_reports_stale_and_missing_inputs(policy):
    quote = BATCH.price.get("600519") or {}
    stale = build_snapshot(
        BATCH, "600519", price_override=quote.get("price"), price_date_override="2026-11-04",
    )
    facts = [
        fact for fact in stale.facts
        if not (fact.period or "").startswith("2025-")
        and fact.fact_id != "fin.2024-12-31.eps_basic"
    ]
    hits = check_freshness(
        policy, replace(stale, facts=facts), analysis_date=date(2026, 11, 12),
    )
    assert {hit.code for hit in hits} >= {
        rc.STALE_PRICE, rc.STALE_FINANCIALS, rc.MISSING_POLICY_FIELD,
    }


def test_freshness_guard_passes_fresh_snapshot(policy, snapshot):
    assert check_freshness(policy, snapshot, analysis_date=date(2026, 11, 12)) == []


# --- 测试隔离守护 -----------------------------------------------------------
def test_ledger_writes_are_redirected_to_test_environment():
    directory = Path(os.environ[ledger_paths.LEDGER_DIR_ENV])
    write_path = directory / "equity-conclusions.jsonl"
    assert directory.is_dir()
    assert not str(directory.resolve()).startswith(str(ROOT.resolve()))
    assert ledger_paths.ledger_dir() == directory
    assert ledger_paths.write_path("equity-conclusions.jsonl") == write_path
    assert ledger_paths.read_path("equity-conclusions.jsonl") == REAL_LEDGER
    service = AskService(allow_update=False)
    assert service.ledger_path == REAL_LEDGER


def test_clock_injection_changes_default_analysis_date(monkeypatch):
    monkeypatch.setenv(clock.TODAY_ENV, "2027-06-01")
    assert clock.today() == date(2027, 6, 1)
    assert clock.now().hour == 12
    service = AskService(allow_update=False)
    assert service.analysis_date == date(2027, 6, 1)


def test_ask_does_not_write_formal_ledger():
    """v1.3 §5：./ask 不再写正式账本（只有每日更新写），真实账本与政策文件不变。"""
    ledger_before = ledger_paths.ledger_hashes()
    policy_before = ledger_paths.file_sha256(APPROVED_POLICY)
    service = AskService(allow_update=False, use_live_quotes=False, analysis_date=date(2026, 11, 14))
    rows_before = len(ConclusionLedger(REAL_LEDGER).load())
    service.ask("杰克科技怎么样")
    service.ask("招商银行怎么样")
    assert ledger_paths.ledger_hashes() == ledger_before
    assert ledger_paths.file_sha256(APPROVED_POLICY) == policy_before
    assert len(ConclusionLedger(REAL_LEDGER).load()) == rows_before


def _write_legacy(path: Path, records: list[ConclusionRecord]) -> None:
    """按旧格式写没有 prev_hash 的行（模拟上链之前的历史）。"""
    path.write_text(
        "\n".join(json.dumps(row.to_dict(), ensure_ascii=False, sort_keys=True) for row in records)
        + "\n",
        encoding="utf-8",
    )


def test_first_chained_record_seals_legacy_segment(tmp_path):
    """第一条带 prev_hash 的记录同时写旧段总哈希与旧行数；之后删旧行会被查出。"""
    from engine.ledger.conclusions import LEGACY_HASH_FIELD, LEGACY_LINES_FIELD, lines_digest

    path = tmp_path / "ledger.jsonl"
    _write_legacy(path, [ConclusionRecord(**{**_formal().__dict__, "snapshot_id": "snap-old-1"}),
                         ConclusionRecord(**{**_formal().__dict__, "snapshot_id": "snap-old-2"})])
    ledger = ConclusionLedger(path)
    ledger.append([_formal(snapshot="snap-new")])
    lines = path.read_text(encoding="utf-8").splitlines()
    first_chained = json.loads(lines[2])
    assert first_chained[LEGACY_LINES_FIELD] == 2
    assert first_chained[LEGACY_HASH_FIELD] == lines_digest(lines[:2])
    report = ledger.chain_report()
    assert (report["chained"], report["total"], report["problems"]) == (1, 3, [])

    path.write_text(lines[0] + "\n" + lines[2] + "\n", encoding="utf-8")
    problems = ledger.chain_report()["problems"]
    assert any("旧段行数不一致" in item for item in problems)


def test_chain_detects_deleted_old_line_before_first_chain(tmp_path):
    """还没有上链记录时，删掉旧段一行靠链头锚点的旧段总哈希查出。"""
    path = tmp_path / "ledger.jsonl"
    rows = [_formal(snapshot=f"snap-{index}") for index in range(3)]
    _write_legacy(path, rows)
    ledger = ConclusionLedger(path)
    ledger.write_anchor()
    assert ledger.chain_report()["problems"] == []
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:1] + lines[2:]) + "\n", encoding="utf-8")
    problems = ledger.chain_report()["problems"]
    assert any("旧段行数不一致" in item for item in problems)
    assert any("旧段总哈希" in item for item in problems)


def test_prev_hash_chain_detects_deleted_middle_line(tmp_path):
    """删掉中间一行，后一行的 prev_hash 对不上。"""
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    rows = [
        _formal(price=10.0 + index, snapshot=f"snap-{index}") for index in range(3)
    ]
    for row in rows:
        ledger.append([row])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert all("prev_hash" in line for line in lines)
    assert ledger.chain_report()["problems"] == []
    path.write_text(lines[0] + "\n" + lines[2] + "\n", encoding="utf-8")
    problems = ledger.chain_report()["problems"]
    assert problems and "prev_hash" in problems[0] and "删行或改行" in problems[0]


def test_chain_detects_deleted_last_line(tmp_path):
    """删掉最后一行：链头锚点的总行数与最后一行哈希对不上。"""
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    for index in range(2):
        ledger.append([_formal(price=10.0 + index, snapshot=f"snap-{index}")])
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    problems = ledger.chain_report()["problems"]
    assert any("最后一行" in item for item in problems)


def test_chain_detects_whole_ledger_deleted(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    ledger.append([_formal()])
    path.write_text("", encoding="utf-8")
    problems = ledger.chain_report()["problems"]
    assert any("整份删除" in item for item in problems)


def test_committed_ledger_anchor_matches(tmp_path):
    """仓库里的结论账本与链头锚点一致（已链 0 行 / 共 178 行）。"""
    ledger = ConclusionLedger(REAL_LEDGER)
    report = ledger.chain_report()
    assert report["problems"] == []
    assert report["total"] == len(ledger.load())
    anchor = ledger.read_anchor()
    assert anchor is not None and anchor["lines"] == report["total"]
    assert anchor["legacy_lines"] == report["total"] - report["chained"]


def test_bank_v30_undetermined_after_formal_appends_reversal(tmp_path):
    """银行正式结论变无法判断：按个股同一规则追加改判记录（旧记录不改）。"""
    path, approved = _approved_bank_policy(tmp_path)
    digest = ledger_paths.file_sha256(path)
    valuation = _bank_valuation()
    ledger_path = tmp_path / "equity-conclusions.jsonl"
    record_bank(
        valuation, ledger_path=ledger_path, analysis_date="2026-11-16",
        policy=approved, policy_digest=digest,
    )
    first = ConclusionLedger(ledger_path).load()[0]
    stale = dict(valuation)
    stale.update({
        "conclusion": "undetermined",
        "reasons": ["行情过期（2026-11-13）"],
        "price_freshness": {"status": "stale"},
    })
    outcome = record_bank(
        stale, ledger_path=ledger_path, analysis_date="2026-11-20",
        policy=approved, policy_digest=digest,
    )
    assert outcome["status"] == "reversal"
    ledger = ConclusionLedger(ledger_path)
    rows = ledger.load()
    assert len(rows) == 2
    assert rows[-1]["record_type"] == "reversal"
    assert rows[-1]["conclusion"] == "undetermined"
    assert rows[-1]["reversal_of"] == first["record_id"]
    assert rows[-1]["reason_codes"] == ["STALE_PRICE"]
    assert "行情过期" in rows[-1]["reason"]
    assert ledger.chain_report()["problems"] == []


# --- §4 链头锚点重建与批准字段 ----------------------------------------------
def test_rebuild_anchor_allows_normal_growth(tmp_path):
    """账本比锚点多一行（正常增长）：校验内部链通过后按当前账本重写锚点。"""
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    ledger.append([_formal(snapshot="snap-1")])
    old_anchor = ledger.anchor_path.read_text(encoding="utf-8")
    ledger.append([_formal(snapshot="snap-2", price=99.0)])
    ledger.anchor_path.write_text(old_anchor, encoding="utf-8")
    assert any("最后一行" in item for item in ledger.chain_report()["problems"])
    payload = ledger.rebuild_anchor()
    assert payload["status"] == "rebuilt"
    assert payload["lines"] == 2 and payload["previous_lines"] == 1
    assert ledger.chain_report()["problems"] == []
    assert ledger.read_anchor()["lines"] == 2


def test_rebuild_anchor_refuses_deleted_line_or_rewrite(tmp_path):
    """账本被删行或改写时拒绝重建，锚点保持原样。"""
    path = tmp_path / "ledger.jsonl"
    ledger = ConclusionLedger(path)
    for index in range(3):
        ledger.append([_formal(snapshot=f"snap-{index}", price=10.0 + index)])
    anchor_before = ledger.anchor_path.read_text(encoding="utf-8")
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    with pytest.raises(ConclusionLedgerError, match="少于锚点"):
        ledger.rebuild_anchor()
    assert ledger.anchor_path.read_text(encoding="utf-8") == anchor_before

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    altered = dict(lines[-1] and json.loads(lines[-1]))
    altered["price"] = 1.0
    path.write_text("\n".join(lines[:-1] + [json.dumps(altered, ensure_ascii=False)]) + "\n",
                    encoding="utf-8")
    with pytest.raises(ConclusionLedgerError, match="最后一行哈希不同"):
        ledger.rebuild_anchor()

    path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
    with pytest.raises(ConclusionLedgerError, match="校验失败"):
        ledger.rebuild_anchor()


def _legacy_ledger(tmp_path, count: int = 178) -> tuple[Path, ConclusionLedger]:
    """全旧行（没有 prev_hash）的账本：每行一条正式记录，外加与行数一致的链头锚点。"""
    path = tmp_path / "ledger.jsonl"
    lines = [
        json.dumps(
            _formal(snapshot=f"snap-{index}").to_dict(), ensure_ascii=False, sort_keys=True,
        )
        for index in range(count)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ledger = ConclusionLedger(path)
    ledger.write_anchor()
    return path, ledger


def test_rebuild_anchor_accepts_legacy_growth(tmp_path):
    """178 行锚点 + 179 行全旧行账本（合并场景）：前 178 行一致就算正常增长，重建成功。"""
    path, ledger = _legacy_ledger(tmp_path)
    growth = json.dumps(
        _formal(snapshot="snap-growth", price=99.0).to_dict(), ensure_ascii=False, sort_keys=True,
    )
    path.write_text(path.read_text(encoding="utf-8") + growth + "\n", encoding="utf-8")
    assert any("链头锚点记录 178 行，实际 179 行" in item for item in ledger.chain_report()["problems"])
    payload = ledger.rebuild_anchor()
    assert payload["status"] == "rebuilt"
    assert payload["lines"] == 179 and payload["previous_lines"] == 178
    assert ledger.read_anchor()["lines"] == 179
    assert ledger.read_anchor()["legacy_lines"] == 179
    assert ledger.chain_report()["problems"] == []


def test_rebuild_anchor_refuses_legacy_prefix_change(tmp_path):
    """删掉或改写锚点所记的前 178 行任意一行：拒绝重建，锚点不动。"""
    path, ledger = _legacy_ledger(tmp_path)
    growth = json.dumps(
        _formal(snapshot="snap-growth", price=99.0).to_dict(), ensure_ascii=False, sort_keys=True,
    )
    original = path.read_text(encoding="utf-8") + growth + "\n"
    anchor_before = ledger.anchor_path.read_text(encoding="utf-8")

    lines = original.splitlines()
    path.write_text("\n".join(lines[:99] + lines[100:]) + "\n", encoding="utf-8")
    with pytest.raises(ConclusionLedgerError, match="哈希|少于锚点"):
        ledger.rebuild_anchor()
    assert ledger.anchor_path.read_text(encoding="utf-8") == anchor_before

    changed = json.loads(lines[99])
    changed["price"] = 1.0
    lines[99] = json.dumps(changed, ensure_ascii=False, sort_keys=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ConclusionLedgerError, match="旧段前 178 行总哈希"):
        ledger.rebuild_anchor()
    assert ledger.anchor_path.read_text(encoding="utf-8") == anchor_before


def test_approval_fields_documented_are_enough(tmp_path):
    """照文档列全的批准字段改一份临时规则，能通过加载校验（审查 3-2）。"""
    from engine.valuation.policy import load_policy

    payload = json.loads(APPROVED_POLICY.read_text(encoding="utf-8"))
    payload["status"] = "approved"
    payload["approved"] = True
    payload["approval"].update({
        "approved_by": "股东", "approved_at": "2026-12-01", "review_date": "2027-06-01",
    })
    path = tmp_path / "policy-approved.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    policy = load_policy(path)
    assert policy.status == "approved" and policy.approved is True
    assert policy.approval_label == "已批准"


def test_daily_summary_reports_ledger_write_failure():
    """账本写入失败：摘要写「账本写入失败 N 家：原因」，整次更新 failed（审查新 1-2）。"""
    from engine.data.daily_update import summary_text

    payload = {
        "status": "failed", "run_at": "2026-12-01T18:30:00+08:00",
        "steps": [{
            "step": "conclusion_changes", "status": "failed",
            "errors": [{"code": "600519", "error": "账本写入失败：链校验失败，拒绝写入"}],
        }],
    }
    text = summary_text(payload)
    assert "结论变化：failed" in text
    assert "账本写入失败 1 家" in text and "链校验失败" in text

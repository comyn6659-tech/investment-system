"""第四阶段第九批：三套标准批准落地 + 恒生科技指数可行性（Q1–Q6）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from engine.contracts.enums import ResolutionStatus
from engine.identity.catalog import IdentityCatalog
from engine.identity.resolver import resolve
from engine.pipeline import Analyzer, AnalyzerConfig
from engine.quality.policy import load_policy
from engine.series.models import (
    FREQ_DAILY,
    FREQ_DAILY_SHORT,
    METRIC_OFFICIAL_CLOSE,
    METRIC_OFFICIAL_PE_1,
    METRIC_TOTAL_RETURN_CLOSE,
    SeriesStore,
)
from engine.series.profile import build_index_profile
from engine.signals.candidate_a import build_candidate_a_signal
from engine.signals.ledger import SignalLedger

ROOT = Path(__file__).resolve().parent.parent
POLICIES = ROOT / "data" / "policies"
SERIES_DIR = ROOT / "data" / "series"
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
HSTECH = "INDEX:HSTECH.HKEX"
CANDIDATE_LEDGER = ROOT / "data" / "ledger" / "candidate-a-signals.jsonl"
OFFICIAL_LEDGER = ROOT / "data" / "ledger" / "official-valuation-daily.jsonl"
EQUITY_LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"

# --- Q2 三池以 approved 规则重跑 ---------------------------------------------
def test_annual_rerun_command_orders_build_then_run_for_three_pools():
    from tools.run_annual_pools import STEPS

    assert len(STEPS) == 6
    assert [label for label, _ in STEPS] == [
        "重建好公司池快照",
        "好公司池按已批准规则重跑并追加账本",
        "重建稳定收息池快照",
        "稳定收息池按已批准规则重跑并追加账本",
        "重建银行池快照",
        "银行池按已批准规则重跑并追加账本",
    ]


# --- Q3 银行估值不启用 -------------------------------------------------------
def test_bank_valuation_v21_enabled():
    approved = json.loads((ROOT / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    assert approved["status"] == "approved" and approved["approved"] is True
    run = subprocess.run(
        [sys.executable, "-m", "engine.ask", "--no-update", "--json", "招商银行怎么样"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0
    payload = json.loads(run.stdout)
    assert payload["data"]["conclusion"] == "candidate_buy_point"
    rows = [
        json.loads(line)
        for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 110  # 账本只追加
    assert any(str(row.get("code")) == "600036" for row in rows)


# --- Q4 HSTECH 可行性 --------------------------------------------------------
def test_hstech_series_and_snapshot_are_official_only():
    store = SeriesStore(SERIES_DIR)
    close = store.find(HSTECH, METRIC_OFFICIAL_CLOSE, frequency=FREQ_DAILY)
    tr = store.find(HSTECH, METRIC_TOTAL_RETURN_CLOSE, frequency=FREQ_DAILY)
    pe = store.find(HSTECH, METRIC_OFFICIAL_PE_1, frequency=FREQ_DAILY_SHORT)
    assert close and tr and pe
    assert close.source.source_id == "hsi.official_history"
    assert tr.source.source_id == "hsi.official_history"
    assert pe.source.source_id == "hsi.factsheet"
    assert close.start_date == "2021-11-11"
    assert close.end_date == "2026-11-12"
    assert len(close.observations) == 1230
    assert pe.observations == (("2026-10-30", pytest.approx(25.43)),)

    from engine.data.snapshot import SnapshotStore

    snapshot_store = SnapshotStore(SNAPSHOT_DIR)
    latest = snapshot_store.latest_for(HSTECH)
    assert latest
    snapshot = snapshot_store.load(latest)
    assert snapshot.instrument_id == HSTECH
    assert snapshot.as_of == "2026-11-12"
    assert {fact.source.source_id for fact in snapshot.facts} == {"hsi.official_history", "hsi.factsheet"}
    assert snapshot.coverage["market"] == "HK"
    assert snapshot.coverage["currency"] == "HKD"
    assert snapshot.coverage["valuation_history"]["available"] is False
    assert snapshot.coverage["supports_5y_window"] is False


# --- Q5 共用代码与名称识别 ---------------------------------------------------
def test_hstech_name_resolution_and_other_hang_seng_out_of_scope():
    catalog = IdentityCatalog.load(ROOT / "data" / "registry" / "instruments.json")
    for text in ("恒生科技", "恒生科技指数", "HSTECH"):
        resolution = resolve(text, catalog)
        assert resolution.status == ResolutionStatus.RESOLVED.value
        assert resolution.instrument is not None
        assert resolution.instrument.instrument_id == HSTECH
    assert resolve("恒生指数", catalog).status == ResolutionStatus.OUT_OF_SCOPE.value
    assert resolve("恒生国企", catalog).status == ResolutionStatus.OUT_OF_SCOPE.value
    assert resolve("恒生科技ETF", catalog).status == ResolutionStatus.OUT_OF_SCOPE.value


def test_hstech_uses_shared_profile_and_signal(monkeypatch):
    import engine.pipeline as pipeline

    calls = {}
    original_profile = pipeline.build_index_profile
    original_signal = pipeline.build_candidate_a_signal

    def profile_wrapper(*args, **kwargs):
        calls["profile"] = kwargs
        return original_profile(*args, **kwargs)

    def signal_wrapper(*args, **kwargs):
        calls["signal"] = (args, kwargs)
        return original_signal(*args, **kwargs)

    monkeypatch.setattr(pipeline, "build_index_profile", profile_wrapper)
    monkeypatch.setattr(pipeline, "build_candidate_a_signal", signal_wrapper)
    result = Analyzer(AnalyzerConfig()).analyze("恒生科技")
    assert result.instrument_id == HSTECH
    assert result.analysis_status == "insufficient_data"
    assert result.decision == "undetermined"
    assert calls["profile"]["instrument_id"] == HSTECH
    assert calls["profile"]["official_only"] is True
    assert calls["signal"][1]["as_of"] == "2026-11-12"
    profile = result.payload["valuation_profile"]
    assert profile["status"] == "insufficient_data"
    assert len(profile["official_short_history"]) == 1
    signal = result.payload["candidate_a_signal"]
    assert signal["status"] == "insufficient_data"
    assert signal["signal"] == "not_evaluable"
    assert signal["series_ids"]["close"]
    assert signal["series_ids"]["pe"] is None
    assert signal["series_ids"]["total_return"]


# --- Q6 既有结果不变 ---------------------------------------------------------
def test_existing_indices_and_ledgers_unchanged():
    store = SeriesStore(SERIES_DIR)
    for instrument_id in ("INDEX:000300.SH", "INDEX:000905.SH", "INDEX:000852.SH"):
        signal = build_candidate_a_signal(store, instrument_id, as_of="2026-11-11")
        assert signal["status"] == "complete"
        assert signal["signal"] == "exit"
    ledger = SignalLedger(CANDIDATE_LEDGER)
    assert ledger.check() == []
    # 账本只追加：2026-11-06 的三条原始记录必须原样保留；之后新增周记录不改变历史
    original = [row for row in ledger.load() if row.get("date") == "2026-11-06"]
    assert len(original) == 3
    assert {row["instrument_id"] for row in original} == {
        "INDEX:000300.SH",
        "INDEX:000905.SH",
        "INDEX:000852.SH",
    }
    official = [
        json.loads(line)
        for line in OFFICIAL_LEDGER.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # 官方估值账本只追加：前 4 条（2026-11-11 三只宽基 + 创业板指）不变即可
    assert len(official) >= 4
    assert {row.get("index_code") for row in official[:4]} == {
        "000300",
        "000905",
        "000852",
        "399006",
    }
    assert not any(row.get("index_code") == "HSTECH" for row in official)
    equity = [
        json.loads(line)
        for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(equity) >= 7

"""第四阶段第九批：三套标准批准落地 + 恒生科技指数（Q1–Q6）。

大修第二批（batch10a）后：指数线只做估值位置，ETF 只回一句范围说明；
本文件保留与已批准规则、恒生科技官方月度估值、既有账本相关的验收点。
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from engine.app import index_line
from engine.app.formatting import ETF_REPLY
from engine.app.service import AskService
from engine.data.series_store import FREQ_DAILY, METRIC_OFFICIAL_PE_ROLLING, SeriesStore

ROOT = Path(__file__).resolve().parent.parent
POLICIES = ROOT / "data" / "policies"
SERIES_DIR = ROOT / "data" / "series"
HSTECH = "INDEX:HSTECH.HKEX"
HSTECH_LEDGER = ROOT / "data" / "ledger" / "hstech-monthly-valuation.jsonl"
EQUITY_LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"


def _service() -> AskService:
    return AskService(
        allow_update=False,
        write_ledger=False,
        analysis_date=date(2026, 11, 22),
    )


# --- Q2 三池以 approved 规则重跑 ---------------------------------------------
def test_annual_rerun_steps_cover_fetch_snapshot_screen_report_ledger():
    from engine.pools import runner

    steps = runner.annual_steps()
    assert len(steps) == 5
    for line, keyword in zip(
        steps,
        ("抓取最新数据", "生成新快照目录", "筛选三池", "写三池报告", "追加三本账本"),
    ):
        assert keyword in line


# --- Q3 银行估值不启用 -------------------------------------------------------
def test_bank_valuation_v21_enabled():
    approved = json.loads((ROOT / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    assert approved["status"] == "approved" and approved["approved"] is True
    run = subprocess.run(
        [sys.executable, "-m", "engine.app", "--no-update", "--json", "招商银行怎么样"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["data"]["company_type"] == "银行池"
    assert payload["data"]["in_bank_pool"] is True


# --- Q4 恒生科技官方月度估值 -------------------------------------------------
def test_hstech_monthly_valuation_is_official_only():
    rows = [
        json.loads(line)
        for line in HSTECH_LEDGER.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    latest = rows[-1]
    assert latest["index_code"] == "HSTECH"
    assert latest["date"] == "2026-10-30"
    assert latest["pe"] == pytest.approx(25.43)
    assert latest["source_id"] == "hsi.factsheet"
    result = index_line.position(HSTECH, as_of=date(2026, 11, 22))
    assert result["status"] == "insufficient"
    assert result["pe"] == pytest.approx(25.43)
    assert result["percentile"] is None


# --- Q5 共用代码与名称识别 ---------------------------------------------------
def test_hstech_name_resolution():
    service = _service()
    for text in ("恒生科技", "恒生科技指数", "HSTECH"):
        target = service.target_index.match(text)
        assert target is not None and not target.ambiguous
        assert target.instrument_id == HSTECH
    other = service.target_index.match("恒生指数")
    assert other is not None and (other.scope or {}).get("status") == "out_of_scope"
    assert service.ask("恒生指数 现在什么位置").intent.name == "out_of_scope"


def test_hstech_index_card_is_new_position_format():
    card = _service().ask("恒生科技")
    assert card.intent.name == "index"
    assert card.markdown.splitlines()[0] == "估值位置：历史不足，暂不给位置"
    assert "- 当前市盈率：25.43（2026-10-30）" in card.markdown
    assert "历史不足，暂不给位置" in card.markdown
    assert "不构成投资建议" in card.markdown


def test_etf_only_answers_with_scope_sentence():
    for question in ("159915 能买吗", "510300 能买吗", "纳指ETF国泰"):
        card = _service().ask(question)
        assert card.intent.name == "etf"
        assert card.markdown == ETF_REPLY


# --- Q6 既有结果不变 ---------------------------------------------------------
def test_csi_pe_series_unchanged():
    store = SeriesStore(SERIES_DIR)
    expected = {
        "INDEX:000300.SH": ("ser-fae323efcbec5163", "2026-11-20"),
        "INDEX:000905.SH": ("ser-b630c21a6043c109", "2026-11-20"),
        "INDEX:000852.SH": ("ser-80ea1c1b8613079d", "2026-11-20"),
    }
    for instrument_id, (series_id, end) in expected.items():
        series = store.find(instrument_id, METRIC_OFFICIAL_PE_ROLLING, frequency=FREQ_DAILY)
        assert series is not None
        assert series.series_id == series_id
        assert series.end_date == end


def test_equity_ledger_records_are_kept():
    rows = [
        json.loads(line)
        for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 7
    assert all(row.get("record_id") for row in rows)
    assert {row["code"] for row in rows} >= {"600519", "600036", "601398"}

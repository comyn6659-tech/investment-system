"""大修第二批：指数线只做估值位置（当前 PE、近 5 年百分位、位置分档）。

覆盖：官方滚动市盈率日序列的分位口径、5 年覆盖要求、恒生科技「历史不足」、
指数卡片新格式、ETF 只回一句范围说明。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from engine.app import index_line
from engine.app.index_bands import band_for
from engine.app.formatting import ETF_REPLY
from engine.app.service import AskService
from engine.data.series_store import FREQ_DAILY, METRIC_OFFICIAL_PE_ROLLING, SeriesStore

ROOT = Path(__file__).resolve().parent.parent
SERIES_DIR = ROOT / "data" / "series"
HSTECH_LEDGER = ROOT / "data" / "ledger" / "hstech-monthly-valuation.jsonl"


def _service() -> AskService:
    return AskService(
        allow_update=False,
        write_ledger=False,
        analysis_date=date(2026, 11, 22),
    )


# --- 序列口径 ---------------------------------------------------------------
def test_three_csi_indices_have_official_pe_series_only():
    store = SeriesStore(SERIES_DIR)
    for item in index_line.INDEXES[:3]:
        series = store.find(item["instrument_id"], METRIC_OFFICIAL_PE_ROLLING, frequency=FREQ_DAILY)
        assert series is not None
        assert series.source.source_id == "csindex.indicators"
        assert series.end_date == "2026-11-20"


def test_position_uses_five_year_daily_window_and_band():
    result = index_line.position("INDEX:000300.SH", as_of=date(2026, 11, 22))
    assert result["status"] == "ok"
    assert result["pe"] == pytest.approx(13.09)
    assert result["pe_date"] == "2026-11-20"
    assert result["window_start"] == "2021-11-20"
    assert result["window_count"] > 1000
    assert 0 <= result["percentile"] <= 100
    band = band_for(result["percentile"])
    assert result["band"]["label"] == band["label"]
    assert result["band"]["band_id"] == "index-position-bands-v1"


def test_percentile_formula_counts_less_and_half_equal():
    # 100 ×（小于 + 0.5 × 等于）/ 观测数：10 比 20 小，两个 20 相等
    assert index_line._percentile([10.0, 20.0, 20.0], 20.0) == pytest.approx(100 * 2 / 3)


def test_short_series_is_insufficient_even_with_a_value():
    observations = [("2022-01-03", 10.0), ("2023-01-03", 20.0), ("2024-01-03", 20.0)]
    result = index_line._series_result(index_line.INDEXES[0], observations, source="test")
    # 5 年窗口要求序列覆盖到 2019 年以前；这里从 2022 才开始，判历史不足
    assert result["status"] == "insufficient"
    assert result["percentile"] is None
    assert result["pe"] == pytest.approx(20.0)


def test_hstech_monthly_history_is_insufficient():
    result = index_line.position("INDEX:HSTECH.HKEX", as_of=date(2026, 11, 22))
    assert result["status"] == "insufficient"
    assert result["pe"] == pytest.approx(25.43)
    assert result["pe_date"] == "2026-10-30"
    assert result["percentile"] is None
    assert "历史不足" in index_line.describe(result)


def test_unknown_index_is_reported():
    assert index_line.position("INDEX:399006.SZ")["status"] == "unknown_index"


# --- 卡片 -------------------------------------------------------------------
def test_csi_index_card_has_sentence_and_three_numbers():
    card = _service().ask("沪深300 现在什么位置")
    assert card.intent.name == "index"
    assert card.data["conclusion"] == "undetermined"
    lines = card.markdown.splitlines()
    assert lines[0] == "估值位置：较高（沪深300 滚动市盈率 13.09，近 5 年第 68 百分位）"
    assert "近 5 年百分位" in card.markdown
    assert "位置：" in card.markdown
    assert "买点" in card.markdown  # 说明行明确不给买点
    assert "不构成投资建议" in card.markdown
    assert len(lines) <= 25


def test_hstech_card_says_history_insufficient():
    card = _service().ask("恒生科技")
    assert card.intent.name == "index"
    assert card.markdown.splitlines()[0] == "估值位置：历史不足，暂不给位置"
    assert "- 当前市盈率：25.43（2026-10-30）" in card.markdown
    assert "历史不足，暂不给位置" in card.markdown
    assert card.data["percentile"] is None
    assert card.data["position"] is None


def test_etf_question_returns_one_sentence():
    card = _service().ask("510300 能买吗")
    assert card.intent.name == "etf"
    assert card.markdown == ETF_REPLY


def test_out_of_scope_index_names_stay_out_of_scope():
    card = _service().ask("创业板指")
    assert card.intent.name == "out_of_scope"
    assert "不在本版已接入的研究范围" in card.markdown

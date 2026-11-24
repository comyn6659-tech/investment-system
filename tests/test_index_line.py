"""指数卡片：只给估值位置（当前 PE、近 5 年百分位、位置分档），历史不足如实说明，ETF 只回一句。

序列口径（官方滚动市盈率分位、5 年覆盖）在 tests/test_data.py。
"""

from __future__ import annotations

from datetime import date

from engine.app.formatting import ETF_REPLY
from engine.app.service import AskService


def _service() -> AskService:
    return AskService(
        allow_update=False,
        write_ledger=False,
        analysis_date=date(2026, 11, 22),
    )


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

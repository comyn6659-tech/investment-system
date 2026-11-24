"""固定样例：20 个常用问题的回答全文逐字比对。

样例文件 `tests/golden/cards.txt`（分析日 2026-11-14，价格用仓库内已提交的批量快照）。
「最近有什么变动」「数据状态」两张卡片的取数来源（变动账本、行情清单、更新日志）
每天都会随每日更新变化，样例用 `tests/golden/state.json` 冻结这两处取数，
避免固定样例随数据推进天天失效；其余卡片直接按仓库数据重算。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.app import status_cards

ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIR = ROOT / "tests" / "golden"


def _load_cards() -> list[tuple[str, str]]:
    cards = []
    for block in (GOLDEN_DIR / "cards.txt").read_text(encoding="utf-8").split("\n===== ")[1:]:
        question, _, body = block.partition("\n")
        cards.append((question.strip(), body[:-1] if body.endswith("\n") else body))
    return cards


CARDS = _load_cards()


@pytest.fixture(scope="module", autouse=True)
def frozen_daily_state():
    """冻结每日都会变的取数，样例才叫固定样例。"""
    state = json.loads((GOLDEN_DIR / "state.json").read_text(encoding="utf-8"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(status_cards, "status_data", lambda _service: state["status"])
        patch.setattr(status_cards, "changes_data", lambda _store, now=None: state["changes"])
        yield state


def test_golden_samples_cover_required_questions():
    questions = [question for question, _text in CARDS]
    assert len(questions) == 20 and len(set(questions)) == 20
    for question in ("招商银行怎么样", "平安银行怎么样", "沪深300 现在什么位置", "中证500 现在什么位置",
                     "中证1000 现在什么位置", "恒生科技", "哪些到了买点", "好公司池有哪些",
                     "银行池里谁离买点最近", "最近有什么变动", "数据状态", "星河科技怎么样", "510300 能买吗"):
        assert question in questions, question
    assert [text for question, text in CARDS if question == "510300 能买吗"][0].count("\n") == 0


@pytest.mark.parametrize(("question", "expected"), CARDS, ids=[question for question, _ in CARDS])
def test_golden_card_matches_verbatim(service, question, expected):
    assert service.ask(question).markdown == expected

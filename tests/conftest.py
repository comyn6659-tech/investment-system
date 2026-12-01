"""测试夹具：全部离线，只读仓库内的注册表与固定快照。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXED_QUOTES = Path(__file__).resolve().parent / "fixtures" / "quotes-2026-11-27.json"


@pytest.fixture(scope="session")
def project_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def policy(project_root):
    """个股政策（equity-policy-v2.0，已批准），估值与账本测试共用。"""
    from engine.valuation.policy import load_policy

    return load_policy(project_root / "data" / "policies" / "equity-policy-v2.0.json")


@pytest.fixture
def fixed_quotes(monkeypatch):
    """把当日行情固定到 2026-11-27 的测试夹具，不随 data/ 每日行情更新变化。

    行情快照每天新增一份，`quotes.latest_quotes()` 的结果会变；核对具体数字
    （分位、候选家数）的测试一律用这份夹具，固定复现 11-27 的原型结果。
    """
    rows = {
        row["code"]: row
        for row in json.loads(FIXED_QUOTES.read_text(encoding="utf-8"))["rows"]
    }
    monkeypatch.setattr("engine.data.quotes.latest_quotes", lambda: rows)
    return rows


# --- 问答服务：每个测试文件共用一个（232 家口径，重建一次约 1 秒） -----------
@pytest.fixture(scope="module")
def service():
    from datetime import date

    from engine.app.service import AskService

    return AskService(
        allow_update=False, use_live_quotes=False,
        analysis_date=date(2026, 11, 14),
    )


@pytest.fixture(scope="module")
def card(service):
    """问题 → 卡片；同一问题只算一次（排行逐家重算最慢）。"""
    cache = {}

    def _card(question: str, *, detail: bool = False):
        key = (question, detail)
        if key not in cache:
            cache[key] = service.ask(question, detail=detail)
        return cache[key]

    return _card


# --- 第五阶段收尾 D1/D2：测试隔离与日期无关 ---------------------------------
import os

from engine import clock
from engine.ledger import paths as ledger_paths

BASELINE_TODAY = "2026-11-14"
TEST_ANALYSIS_DATE = "2026-11-14"


@pytest.fixture(scope="session", autouse=True)
def isolated_runtime(tmp_path_factory):
    """全部测试的默认设置：
    - 账本「写入」指向临时目录（读仍用仓库内已提交账本，历史查询行为不变）；
    - 「今天」默认固定为 BASELINE_TODAY；外部可用 INVESTMENT_SYSTEM_TODAY 覆盖
      （用于 2026-11-15 / 2026-12-31 / 2027-06-01 等模拟日期）；
    - 测试前后真实 data/ledger/ 的哈希必须相同（守护测试）。
    """
    ledger_dir = tmp_path_factory.mktemp("ledger-writes")
    old_ledger_dir = os.environ.get(ledger_paths.LEDGER_DIR_ENV)
    old_today = os.environ.get(clock.TODAY_ENV)
    os.environ[ledger_paths.LEDGER_DIR_ENV] = str(ledger_dir)
    if not old_today:
        os.environ[clock.TODAY_ENV] = BASELINE_TODAY
    before = ledger_paths.ledger_hashes()
    try:
        yield ledger_dir
    finally:
        after = ledger_paths.ledger_hashes()
        if old_ledger_dir is None:
            os.environ.pop(ledger_paths.LEDGER_DIR_ENV, None)
        else:
            os.environ[ledger_paths.LEDGER_DIR_ENV] = old_ledger_dir
        if old_today is None:
            os.environ.pop(clock.TODAY_ENV, None)
        else:
            os.environ[clock.TODAY_ENV] = old_today
    changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
    assert not changed, f"测试写入了真实账本（前后哈希不同）：{changed}"

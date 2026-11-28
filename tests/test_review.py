"""A4 复盘：事件提取、全池对照、持有期回报与报告排版（全部夹具，不联网）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from engine.app import update_cli
from engine.app.update_reports import review_command
from engine.valuation.review import (
    HORIZON_DAYS, PRIMARY_BENCHMARK, RULE_BASELINE, SECONDARY_BENCHMARK, PriceSeries,
    approved_pool_ids, build_review, horizon_stats, ledger_events, pool_cohorts,
    registry_names, render_markdown,
)

ROOT = Path(__file__).resolve().parent.parent


def _row(code, conclusion, date, *, policy="equity-policy-v1.2", grade="A", record_type=None):
    return {
        "code": code, "instrument_id": f"EQUITY:{code}.SH", "conclusion": conclusion,
        "analysis_date": date, "policy_version": policy, "grade": grade,
        "price": 10.0, "record_id": f"concl-{code}-{date}",
        **({"record_type": record_type} if record_type else {}),
    }


def _series(values):
    return PriceSeries(values)


class _Store:
    """三池账本的最小替身：只返回预设记录。"""

    def __init__(self, records):
        self._records = records

    def pool_records(self, pool):
        return list(self._records.get(pool) or [])


def _policy_ids():
    return {"quality": "q-1", "income": "i-1", "bank": "b-1"}


def _ledger():
    return [
        _row("600000", "wait", "2026-11-12"),
        _row("600000", "candidate_buy_point", "2026-11-13"),
        _row("600000", "candidate_buy_point", "2026-11-14"),   # 同一结论重复：不算新事件
        _row("600000", "avoid", "2026-11-20"),
        _row("600000", "candidate_buy_point", "2026-11-25"),   # 再次进入：新事件
        _row("600036", "candidate_buy_point", "2026-11-13", policy="bank-valuation-v2.2"),
        _row("600036", "undetermined", "2026-11-18", policy="bank-valuation-v2.2",
             record_type="reversal"),
        _row("000001", "avoid", "2026-11-13", policy="bank-valuation-v2.1"),
    ]


def _pool_records():
    return {
        "quality": [
            {"as_of": "2026-11-12", "policy_id": "q-1", "pool_codes": ["000002", "000003"]},
            {"as_of": "2026-11-12", "policy_id": "q-0-draft", "pool_codes": ["000002"]},
        ],
        "income": [
            {"as_of": "2026-11-12", "policy_id": "i-1", "pool_codes": ["000003", "000004"]},
        ],
        "bank": [
            {"as_of": "2026-11-12", "policy_id": "b-1", "pool_codes": ["600036"]},
        ],
    }


def _flat_series(days, start=100.0, step=0.0):
    values, price = [], start
    for day in days:
        values.append((day, price))
        price *= 1.0 + step
    return _series(values)


# --- 事件与对照组 -----------------------------------------------------------
def test_ledger_events_track_each_entry_and_split_bank_from_equity():
    events = ledger_events(_ledger(), names={"600000": "浦发测试"})
    keys = [(item["code"], item["date"], item["kind"]) for item in events]
    assert keys == [
        ("600000", "2026-11-13", "candidate"),
        ("600036", "2026-11-13", "candidate"),
        ("000001", "2026-11-13", "avoid"),
        ("600000", "2026-11-20", "avoid"),
        ("600000", "2026-11-25", "candidate"),
    ]
    groups = {item["code"] + item["date"]: item["group"] for item in events}
    assert groups["6000362026-11-13"] == "bank" and groups["0000012026-11-13"] == "bank"
    assert groups["6000002026-11-13"] == "equity"
    assert events[0]["name"] == "浦发测试"
    assert events[0]["previous_conclusion"] == "wait"
    assert events[0]["pre_rule"] is True
    assert next(item for item in events if item["date"] > RULE_BASELINE)["pre_rule"] is False


def test_pool_cohorts_only_use_approved_membership_and_dedupe():
    cohorts = pool_cohorts(_Store(_pool_records()), policy_ids=_policy_ids())
    assert len(cohorts) == 1
    assert cohorts[0]["date"] == "2026-11-12"
    assert cohorts[0]["codes"] == ["000002", "000003", "000004", "600036"]
    assert cohorts[0]["pools"] == {"bank": 1, "income": 2, "quality": 2}


def test_approved_pool_ids_come_from_approved_policy_files():
    ids = approved_pool_ids(ROOT / "data" / "policies")
    assert ids["quality"] == "quality-pool-v1.2"
    assert ids["income"] == "income-pool-v1"
    assert ids["bank"] == "bank-pool-v1"


def test_registry_names_reads_committed_registry():
    names = registry_names(ROOT / "data" / "registry" / "cn_a_equities.json")
    assert names["600519"] == "贵州茅台"


# --- 持有期回报 -------------------------------------------------------------
def test_holding_uses_last_trading_close_before_target_and_marks_incomplete():
    series = _flat_series(["2026-11-12", "2026-11-16", "2027-11-12"], start=10.0, step=0.5)
    report = build_review(
        events=[{"code": "600000", "date": "2026-11-13", "kind": "candidate",
                 "label": "进入候选买点", "group": "equity", "grade": "A",
                 "pre_rule": False, "name": "测试"}],
        cohorts=[],
        series={"600000": series},
        benchmarks={PRIMARY_BENCHMARK: _flat_series(["2026-11-13", "2027-11-12"], 100.0, 0.0)},
        exclusions={}, conclusion_rows=[], as_of="2026-11-20",
    )
    group = report["groups"][0]
    assert group["count"] == 1
    # 数据只到 2026-11-20，一年期只能报「至今」且不下结论
    stats = group["stats"][1]
    assert stats["complete"] is False and stats["basis"] == "至今"
    assert stats["median_return"] > 0
    assert group["stats"][3]["basis"] == "至今"


def test_holding_period_counts_natural_days_and_complete_after_one_year():
    start = "2026-11-13"
    target = "2027-11-13"  # 365 天后；非交易日就用之前最近收盘
    series = _flat_series([start, "2027-11-12", "2027-11-15"], start=10.0, step=1.0)
    report = build_review(
        events=[{"code": "600000", "date": start, "kind": "avoid",
                 "label": "进入回避", "group": "equity", "grade": "B",
                 "pre_rule": False, "name": "测试"}],
        cohorts=[], series={"600000": series},
        benchmarks={
            PRIMARY_BENCHMARK: _flat_series([start, "2027-11-12"], start=100.0, step=0.0),
            SECONDARY_BENCHMARK: _flat_series([start, "2027-11-12"], start=200.0, step=0.0),
        },
        exclusions={}, conclusion_rows=[], as_of=target,
    )
    stats = report["groups"][3]["stats"][1]  # avoid_equity
    assert stats["complete"] is True and stats["basis"] == "1 年"
    # 起点 10.0，终点取 2027-11-12 的 20.0：+100%；基准 0% → 超额 +100%
    assert stats["median_return"] == pytest.approx(1.0)
    assert stats["median_excess"] == pytest.approx(1.0)
    assert HORIZON_DAYS[1] == 365


def test_horizon_stats_uses_complete_rows_and_reports_win_ratio():
    rows = [
        {"horizons": {1: {"ok": True, "complete": True, "return": 0.2,
                          "excess": {PRIMARY_BENCHMARK: 0.1, SECONDARY_BENCHMARK: 0.05}}}},
        {"horizons": {1: {"ok": True, "complete": True, "return": -0.1,
                          "excess": {PRIMARY_BENCHMARK: -0.2, SECONDARY_BENCHMARK: -0.15}}}},
        {"horizons": {1: {"ok": True, "complete": False, "return": 0.5,
                          "excess": {PRIMARY_BENCHMARK: 0.4}}}},
        {"horizons": {1: {"ok": False, "reason": "没有行情"}}},
    ]
    stats = horizon_stats(rows, 1, PRIMARY_BENCHMARK)
    assert (stats["count"], stats["excluded"], stats["complete"]) == (2, 2, True)
    assert stats["median_return"] == pytest.approx(0.05)
    assert stats["median_excess"] == pytest.approx(-0.05)
    assert stats["win_ratio"] == pytest.approx(0.5)


def test_group_comparison_and_worst_five_reasons():
    days = ["2026-11-12", "2027-11-12"]
    benchmark = _flat_series(days, 100.0, 0.0)
    losers = _flat_series(days, 20.0, -0.5)
    winners = _flat_series(days, 10.0, 1.0)
    report = build_review(
        events=[
            {"code": "600001", "date": days[0], "kind": "candidate", "label": "进入候选买点",
             "group": "equity", "grade": "A", "pre_rule": True, "name": "跌的"},
            {"code": "600002", "date": days[0], "kind": "candidate", "label": "进入候选买点",
             "group": "equity", "grade": "A", "pre_rule": False, "name": "涨的"},
        ],
        cohorts=[{"date": days[0], "codes": ["600002"], "pools": {"quality": 1}}],
        series={"600001": losers, "600002": winners},
        benchmarks={PRIMARY_BENCHMARK: benchmark, SECONDARY_BENCHMARK: benchmark},
        exclusions={"600001": [{"date": "2027-01-02", "status": "出池（红线：测试）"}]},
        conclusion_rows=[
            _row("600001", "candidate_buy_point", days[0]),
            _row("600001", "avoid", "2027-01-03"),
        ],
        as_of=days[-1], names={"600001": "跌的", "600002": "涨的"},
    )
    candidate = next(group for group in report["groups"] if group["key"] == "candidate_all")
    pool = next(group for group in report["groups"] if group["key"] == "pool")
    assert candidate["count"] == 2 and pool["count"] == 1
    assert candidate["stats"][1]["median_return"] == pytest.approx(0.25)
    assert pool["stats"][1]["median_return"] == pytest.approx(1.0)
    worst = candidate["worst"][0]
    assert worst["code"] == "600001"
    assert worst["reason"].startswith("进入候选买点时等级 A")
    assert "期间出池" in worst["reason"] and "期间结论变为 avoid" in worst["reason"]
    assert "规则写死前的记录" in worst["reason"]
    text = render_markdown(report)
    assert "候选组（合计）：2 笔" in text and "全池组" in text
    assert "候选组与全池组对照" in text
    assert "最差 5 笔" in text
    assert "取数问题" not in text


def test_render_marks_short_history_as_not_conclusive_and_lists_failures():
    report = build_review(
        events=[{"code": "600000", "date": "2026-11-20", "kind": "candidate",
                 "label": "进入候选买点", "group": "equity", "grade": "A",
                 "pre_rule": False, "name": "测试"}],
        cohorts=[], series={"600000": _flat_series(["2026-11-20", "2026-11-21"])},
        benchmarks={PRIMARY_BENCHMARK: _flat_series(["2026-11-20", "2026-11-21"])},
        exclusions={}, conclusion_rows=[], as_of="2026-11-21",
    )
    text = render_markdown(report)
    assert "至今（不足 1 年，不下结论）" in text
    # 三个持有期都不足 1 年时只写一行「至今」，不把同一组数字重复三遍
    assert "至今（不足 3 年，不下结论）" not in text
    assert "至今（不足 5 年，不下结论）" not in text
    assert text.count("| 至今（不足 1 年，不下结论） |") == 2
    assert text.count("| 至今 |") == 2
    assert "事件不足 20 笔" in text
    assert "生成日期" in text
    failed = render_markdown({**report, "failed": {"600999": "接口超时"}})
    assert "## 取数问题" in failed and "600999" in failed


# --- 命令 -------------------------------------------------------------------
def test_review_dry_run_lists_six_steps_and_writes_nothing(capfd, tmp_path, monkeypatch):
    monkeypatch.setattr(update_cli, "ROOT", tmp_path)
    assert review_command(dry_run=True, as_json=False) == 0
    out = capfd.readouterr().out
    for line in ("[1/6]", "[2/6]", "[3/6]", "[4/6]", "[5/6]", "[6/6]"):
        assert line in out
    assert "dry-run：未执行" in out
    assert not (tmp_path / "data" / "reviews").exists()


def test_review_command_help_mentions_the_flag():
    parser_text = (ROOT / "engine" / "app" / "update_cli.py").read_text(encoding="utf-8")
    assert '"--review"' in parser_text and "data/reviews" in parser_text

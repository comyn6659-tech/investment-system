"""银行专用估值 v3.0（待审查）测试：PB-ROE 理论价、可得月末分位、两个条件的结论与卡片口径。

主体用手算夹具核对公式与判定；另有一组用仓库真实输入与已提交行情（2026-11-27）核对
原型数字（验收工具/银行v3-原型结果.json）。全部离线。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from engine.app.bank_data import bank_indicator, bank_inputs, bank_ownership
from engine.valuation import bank as bank_module
from engine.valuation.macro import load_macro_series, resolve_policy_series_file
from engine.valuation.policy import load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent


def _fixture(monkeypatch, *, bvps=9.0, price=8.0, roe=0.11, percentile=10.0,
             history_status="ok", months=106, price_date="2026-11-13"):
    """夹具：ROE 11%、B 9 元、现价 8 元、市净率分位 10% → 合理市净率 1.525、理论价 13.73。"""
    from engine.valuation.bank import BankValuationInputs

    equity_policy = load_equity_policy(ROOT / "data/policies/equity-policy-v2.0.json")
    series = equity_policy.node("discount_rate.risk_free")["series_file"]
    macro = load_macro_series(resolve_policy_series_file(series, root=ROOT))
    policy = bank_module.load_policy()
    monkeypatch.setattr(bank_module, "latest_reported_roe", lambda code: (roe, 2025))
    monkeypatch.setattr(bank_module, "position", lambda code: {
        "status": history_status, "months": months, "start": "2018-01", "end": "2026-10",
        "pb_current": 0.9, "pb_percentile": percentile, "dy_current": 0.05, "dy_percentile": 74.5,
    })
    inputs = BankValuationInputs(
        code="600036", name="夹具银行", in_scope=True, bvps=bvps, price=price,
        price_date=price_date, report_date="2026-09-30", in_bank_pool=True,
    )
    return bank_module, policy, equity_policy, macro, inputs


def test_fair_pb_and_theory_price_hand_calculation(monkeypatch):
    """合理市净率 ＝（ROE − g）÷（r − g）；理论价 ＝ 合理市净率 × 每股净资产。

    手算（r ＝ 7.9029%）：（0.11 − 0.02）÷（0.079029 − 0.02）＝ 0.09 ÷ 0.059029 ≈ 1.5247 倍；
    理论价 ＝ 1.5247 × 9.00 元 ≈ 13.72 元；现价 8.00 元 → 现价/理论价 ≈ 0.583。
    """
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    r = out["cost_of_equity"]
    expected_pb = (0.11 - 0.02) / (r - 0.02)
    assert out["fair_pb"] == pytest.approx(expected_pb)
    assert out["theory_price"] == pytest.approx(expected_pb * 9.0)
    assert out["pb"] == pytest.approx(8.0 / 9.0)
    assert out["price_to_theory"] == pytest.approx(8.0 / (expected_pb * 9.0))
    assert out["conclusion"] == "candidate_buy_point"
    assert "市净率分位 10.0% 低于 20%" in out["reason"]


def test_roe_not_above_growth_means_pb_roe_not_applicable(monkeypatch):
    """ROE 1.5% ≤ g 2% → 分母（r − g）还能算、分子非正，PB-ROE 不适用：不给理论价、结论无法判断。"""
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, roe=0.015)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["fair_pb"] is None and out["theory_price"] is None
    assert out["conclusion"] == "undetermined"
    assert any("PB-ROE 不适用" in reason for reason in out["reasons"])


def test_candidate_requires_both_price_and_percentile(monkeypatch):
    """两个条件同时满足才是候选；只满足一条（或都不满足）按规则给等待/回避。

    手算：现价 8.00 元 < 理论价 13.72 元、分位 45% → 只满足价格 → 等待；
    现价 20 元 > 理论价、分位 95% → 回避（两条都触发，写价格那条）；
    现价 8.00 元 < 理论价、分位 90% → 只满足价格 → 仍判回避（分位 > 80）。
    """
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=45.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "wait" and "还没低于 20%" in out["reason"]

    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, price=20.0, percentile=95.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "avoid" and "高于 PB-ROE 理论价" in out["reason"]

    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=90.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "avoid" and "高于 80%" in out["reason"]


def test_percentile_and_price_near_lines_are_marked_critical(monkeypatch):
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=21.5)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["critical"]["is_critical"] is True
    assert any("距低位线 20% 不到 5 个点" in item for item in out["critical"]["items"])

    # 现价离理论价不到 5%：同样标临界（分位离 20 / 80 都远）。
    theory = (0.11 - 0.02) / (
        (bank_module.cost_of_equity(equity_policy, macro) - 0.02)
    ) * 9.0
    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, price=theory * 0.98, percentile=50.0,
    )
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert any("距理论价" in item for item in out["critical"]["items"])


def test_missing_inputs_and_short_history_leave_numbers_blank(monkeypatch):
    """缺每股净资产、分位序列不足 5 年、行情过期：写清原因，不硬给价。"""
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, bvps=None)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["theory_price"] is None and out["conclusion"] == "undetermined"
    assert "缺普通股每股净资产" in out["reasons"]

    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, history_status="insufficient", months=58, percentile=None,
    )
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "undetermined"
    assert any("不足 60 个月" in reason for reason in out["reasons"])

    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 25))
    assert out["price_freshness"]["status"] == "stale"
    assert any("行情过期" in reason for reason in out["reasons"])
    assert out["theory_price"] is not None  # 数字照算，只是不给结论


def test_outside_pool_bank_keeps_numbers_but_no_formal_conclusion(monkeypatch):
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    outside = bank_module.BankValuationInputs(
        **{**inputs.__dict__, "in_bank_pool": False},
    )
    out = module.value_bank(outside, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["theory_price"] is not None and out["pb_percentile"] == 10.0
    assert out["conclusion"] == "undetermined"
    assert module.OUTSIDE_POOL_REASON in out["reasons"]


# --- 真实输入与原型数字（行情 2026-11-27） -----------------------------------
def _committed_rows():
    from engine.valuation.market import MarketContext

    return bank_module.valuation_rows(MarketContext().quote_for)


def test_pingan_numbers_match_prototype():
    """平安：理论价 29.77、合理市净率 1.212、分位 18.9%（原型 r 取 7.9%，实现用精确值 7.9029%）。"""
    row = next(item for item in _committed_rows() if item["code"] == "000001")
    assert row["reported_roe"] == pytest.approx(0.0915)
    assert row["fair_pb"] == pytest.approx(1.212, abs=0.002)
    assert row["theory_price"] == pytest.approx(29.77, abs=0.05)
    assert row["pb_percentile"] == pytest.approx(18.9)
    assert row["conclusion"] == "undetermined" and bank_module.OUTSIDE_POOL_REASON in row["reasons"]
    assert row["critical"]["is_critical"] is True


def test_bank_pool_conclusions_match_prototype_distribution():
    """银行池 11 家：候选 1（张家港行）/ 等待 7 / 回避 3；临界 6 家。"""
    rows = [item for item in _committed_rows() if item["in_bank_pool"]]
    counts = {"candidate_buy_point": 0, "wait": 0, "avoid": 0}
    for row in rows:
        counts[row["conclusion"]] += 1
    assert counts == {"candidate_buy_point": 1, "wait": 7, "avoid": 3}
    candidate = next(row for row in rows if row["conclusion"] == "candidate_buy_point")
    assert candidate["name"] == "张家港行" and candidate["pb_percentile"] < 20
    assert sum(1 for row in rows if row["critical"]["is_critical"]) == 6
    assert next(row for row in rows if row["code"] == "601288")["conclusion"] == "avoid"


def test_sector_median_counts_36_banks_about_half():
    from engine.valuation.market import MarketContext

    rows = _committed_rows()
    count, median = bank_module.sector_median(MarketContext().quote_for)
    assert count == 36 and median == pytest.approx(0.4668, abs=0.001)
    assert all(row["sector_count"] == count for row in rows)


def test_price_freshness_same_three_trading_day_rule():
    fresh = bank_module.valuation_for("600036", analysis_date=date(2026, 11, 16))
    boundary = bank_module.valuation_for("600036", analysis_date=date(2026, 11, 18))
    stale = bank_module.valuation_for("600036", analysis_date=date(2026, 11, 19))
    assert fresh["price_freshness"] == {
        "status": "ok", "detail": None, "elapsed": 1, "limit": 3,
    }
    assert boundary["price_freshness"]["status"] == "ok"
    assert stale["price_freshness"]["status"] == "stale"
    assert any("行情过期" in reason for reason in stale["reasons"])


def test_valuation_rows_accepts_same_day_quotes():
    rows = bank_module.valuation_rows(
        lambda code: {"price": 999.0, "price_date": "2026-11-14"},
        analysis_date=date(2026, 11, 14),
    )
    assert all(row["price"] == 999.0 for row in rows)
    pool = [row for row in rows if row["in_bank_pool"]]
    assert pool and all(row["conclusion"] == "avoid" for row in pool)


def test_bank_policy_v30_is_pending_review():
    payload = json.loads(
        (ROOT / "data/policies/bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    assert payload["policy_id"] == "bank-valuation-v3.0"
    assert payload["status"] == "pending_review" and payload["approved"] is False
    assert "待独立审查" in payload["approval"]["status"]
    node = payload["parameters"]["percentile"]
    assert (node["low"], node["high"], node["min_months"], node["window_months"]) == (20.0, 80.0, 60, 120)
    assert node["window_rule"] == "取可得月末序列，至少 60 个月，最长 120 个月"
    assert payload["parameters"]["critical"]["percentile_points"] == 5.0
    assert payload["parameters"]["critical"]["distance_threshold"] == 0.05
    assert not (ROOT / "data/policies/bank-valuation-v2.3.json").exists()
    assert not (ROOT / "data/bank-pool/k-anchor.json").exists()


def test_bank_report_lists_all_banks_with_pingan_first(capsys):
    from engine.app.update_cli import bank_report_command

    assert bank_report_command(as_json=False) == 0
    text = capsys.readouterr().out
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[0].startswith("银行估值 v3.0")
    assert "r 7.90%" in text and "g 2.00%" in text and "中位数 0.47" in text
    assert "银行池候选买点：1 家（张家港行）" in text
    body = [line for line in lines if line[0:6].isdigit()]
    assert len(body) == 42 and body[0].startswith("000001")
    assert "理论价 29.75 元" in body[0] and "结论 无法判断（池外，不给正式结论）" in body[0]


def test_bank_history_position_uses_same_source():
    from engine.valuation import bank_history

    item = bank_history.position("002839")
    assert item["status"] == "ok" and item["months"] >= 60
    assert item["pb_percentile"] is not None and item["dy_percentile"] is not None
    line = bank_history.percentile_line(item)
    assert "低于 20% 为低位" in line and "只展示" in line


def test_all_in_scope_banks_have_indicator_and_ownership(service):
    rows = [row for row in bank_module.valuation_rows(lambda code: {}) if row["in_scope"]]
    assert len(rows) == 36
    for row in rows:
        assert bank_indicator(service, row["code"])
        assert bank_ownership(service, row["code"])


def test_bank_card_uses_v30_wording_and_no_old_tier_words(card):
    text = card("招商银行怎么样").markdown
    for label in ("PB-ROE 理论价", "现价/理论价", "市净率处于 2018 年以来（106 个月）", "市场普遍只给理论价的一半左右",
                  "净资产收益率", "不良率", "拨备覆盖率", "核心一级"):
        assert label in text, label
    for banned in ("买点线", "三档", "悲观", "基准价值", "乐观价值", "资金成本 k", "v2.3", "k 锚定"):
        assert banned not in text, banned
    assert "银行专用估值政策 v3.0" in text and "待审查" in text


def test_outside_pool_bank_card_lists_numbers_without_conclusion(card):
    text = card("平安银行怎么样").markdown
    assert "**结论：无法判断**" in text and "池外，不给正式结论" in text
    assert "PB-ROE 理论价" in text and "市净率处于 2018 年以来（106 个月）18.9% 分位" in text
    for banned in ("买点线", "三档", "候选买点", "等待", "回避"):
        assert banned not in text, banned


def test_bank_card_dates_are_separate_and_only_one_nav_number(card):
    """底部日期各写各的；「局限」不再出现另一套每股净资产口径。"""
    text = card("招商银行怎么样").markdown
    assert "来源与日期：每股净资产 2026-09-30｜ROE 2025 年报｜行情 腾讯财经 2026-11-12｜" in text
    assert "分位序列截至 2026-10；银行专用估值政策 v3.0（待审查）。" in text
    assert "财务截至" not in text
    assert "普通股每股净资产口径" not in text
    assert "归母净利润 ÷ 加权净资产收益率推算" not in text
    detail = card("招商银行怎么样", detail=True).markdown
    assert "- 归母净资产：" not in detail and "2025 年报归母净资产" not in detail
    assert "- 股本：" in detail


def test_bank_history_window_uses_actual_start_and_months():
    """分位窗口写实际起始年与月数：苏州银行 2019-08 起 87 个月，不能写「近 10 年」。"""
    from engine.valuation import bank_history

    item = bank_history.position("002966")
    assert (item["start"], item["months"]) == ("2019-08", 87)
    line = bank_history.percentile_line(item)
    assert "2019 年以来（87 个月）" in line and "近 10 年" not in line


def test_bank_report_and_ranking_write_percentile_window(capsys, card):
    """--bank-report 与银行池排行也写实际分位窗口。"""
    from engine.app.update_cli import bank_report_command

    assert bank_report_command(as_json=False) == 0
    text = capsys.readouterr().out
    assert "2018 年以来（106 个月）18.9% 分位" in text
    ranking = card("银行池里谁离买点最近").markdown
    assert "市净率 2018 年以来（106 个月）5.7% 分位" in ranking
    assert "来源与日期：每股净资产 2026-09-30｜ROE 2025 年报｜行情 腾讯财经 2026-11-13｜" in ranking


def test_bank_card_label_follows_policy_status(monkeypatch):
    """批准后只改政策 status：卡片的结论标签与底部状态自动变「已批准」，不用改代码。"""
    from engine.app.service import AskService

    payload = json.loads(
        (ROOT / "data/policies/bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    payload["status"] = "approved"
    payload["approved"] = True
    monkeypatch.setattr(bank_module, "load_policy", lambda path=None: payload)
    service = AskService(allow_update=False, use_live_quotes=False, analysis_date=date(2026, 11, 14))
    text = service.ask("招商银行怎么样").markdown
    assert "正式结论（银行专用估值政策 v3.0，已批准）" in text
    assert "银行专用估值政策 v3.0（已批准）。" in text
    assert "待审查" not in text

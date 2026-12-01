"""银行 v3.0 修订 1 测试：分位按当天股价重算、结论只看分位、月度序列追加与报告口径。

主体用手算夹具核对分位与判定；另有一组用仓库真实输入与固定行情夹具
（`tests/fixtures/quotes-2026-11-27.json`，来自已提交的 2026-11-27 快照）核对
修订 1 原型数字（验收工具/银行v3修订1-原型结果.json）。全部离线，不写仓库数据。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from engine.app.bank_data import bank_indicator, bank_ownership
from engine.valuation import bank as bank_module
from engine.valuation import bank_history
from engine.valuation.macro import load_macro_series, resolve_policy_series_file
from engine.valuation.policy import load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent


def _series_rows(count: int = 106, *, start: tuple[int, int] = (2018, 1)) -> list[dict]:
    """合成月末序列：pb 从 0.50 起每月 +0.01（第 1 个月 0.50，第 106 个月 1.55）。"""
    rows = []
    year, month = start
    for index in range(count):
        rows.append({
            "code": "600036", "month": f"{year:04d}-{month:02d}",
            "date": f"{year:04d}-{month:02d}-28", "close": "10", "pb": f"{0.50 + 0.01 * index:.2f}",
            "trailing_dps": "0.20", "dividend_yield": f"{0.20 / 10:.6f}",
            "source": "eastmoney",
        })
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return rows


def _position(monkeypatch, rows, *, price=5.0, bvps=10.0, today="2026-11",
              min_months=60, max_months=120, stale_months=2):
    monkeypatch.setattr(bank_history, "series", lambda code: rows)
    return bank_history.position(
        "600036", price=price, bvps=bvps, price_date=f"{today}-27", today_month=today,
        min_months=min_months, max_months=max_months, stale_months=stale_months,
    )


def test_percentile_uses_todays_pb_and_changes_with_price(monkeypatch):
    """分位 ＝ 严格低于今天市净率的月数 ÷ 月数；只改股价，分位必须变（审查 1-1）。

    手算：序列 pb 0.50–1.55。现价 5.00、每股净资产 10 → pb 0.50，
    严格低于 0.50 的月份 0 个 → 0%；现价 10.00 → pb 1.00，
    0.50–0.99 共 50 个月 → 50/106 ＝ 47.17%；现价 16.00 → pb 1.60，全部月份低于它 → 100%。
    """
    rows = _series_rows()
    first = _position(monkeypatch, rows, price=5.0)
    assert first["status"] == "ok" and first["months"] == 106
    assert first["pb"] == pytest.approx(0.50)
    assert first["pb_percentile"] == pytest.approx(0.0)
    middle = _position(monkeypatch, rows, price=10.0)
    assert middle["pb_percentile"] == pytest.approx(100.0 * 50 / 106)
    high = _position(monkeypatch, rows, price=16.0)
    assert high["pb_percentile"] == pytest.approx(100.0)


def test_window_uses_last_120_months_and_minimum_60(monkeypatch):
    """窗口取已完成月份的最近 120 个月；少于 60 个月不给分位。"""
    rows = _series_rows(130, start=(2016, 1))
    item = _position(monkeypatch, rows, price=10.0, today="2026-11")
    assert item["months"] == 120
    assert (item["start"], item["end"]) == ("2016-11", "2026-10")
    short = _position(monkeypatch, _series_rows(59), price=10.0)
    assert short["status"] == "insufficient" and short["pb_percentile"] is None
    assert "59 个月，不足 60 个月" in short["detail"]


def test_series_expires_after_two_months(monkeypatch):
    """序列最后一个月比今天早 2 个月以上：序列过期，无法判断。"""
    rows = _series_rows(100, start=(2018, 1))  # 最后一个月 2026-04
    fresh = _position(monkeypatch, rows, today="2026-06")
    assert fresh["status"] == "ok"
    stale = _position(monkeypatch, rows, today="2026-07")
    assert stale["status"] == "stale" and stale["pb_percentile"] is None
    assert "2026-04" in stale["detail"] and "上限 2 个月" in stale["detail"]


def test_dividend_yield_and_percentile_share_the_same_series(monkeypatch):
    """股息率 ＝ 序列最新 trailing_dps ÷ 今天股价；分位同源（只展示）。"""
    rows = _series_rows()
    rows[-1]["trailing_dps"] = "0.30"
    item = _position(monkeypatch, rows, price=10.0)
    assert item["dy"] == pytest.approx(0.03)
    assert item["dy_percentile"] is not None and 0.0 <= item["dy_percentile"] <= 100.0


def _fixture(monkeypatch, *, bvps=9.0, price=8.0, roe=0.11, percentile=10.0,
             history_status="ok", months=106, price_date="2026-11-13", detail=None,
             report_date="2026-09-30", shares_date="2026-09-30"):
    """夹具：分位 10% → 候选；理论价照算（ROE 11%、B 9 元）但不参与结论。"""
    from engine.valuation.bank import BankValuationInputs

    equity_policy = load_equity_policy(ROOT / "data/policies/equity-policy-v2.0.json")
    series = equity_policy.node("discount_rate.risk_free")["series_file"]
    macro = load_macro_series(resolve_policy_series_file(series, root=ROOT))
    policy = bank_module.load_policy()
    monkeypatch.setattr(bank_module, "latest_reported_roe", lambda code: (roe, 2025))
    monkeypatch.setattr(
        bank_module.bank_history, "position",
        lambda code, **kwargs: {
            "status": history_status, "months": months, "start": "2018-01", "end": "2026-10",
            "pb": price / bvps if bvps else None, "pb_percentile": percentile,
            "dy": 0.05, "dy_percentile": 74.5,
            "detail": detail or (
                f"可用月末序列 {months} 个月，不足 60 个月"
                if history_status == "insufficient" else None
            ),
        },
    )
    inputs = BankValuationInputs(
        code="600036", name="夹具银行", in_scope=True, bvps=bvps, price=price,
        price_date=price_date, report_date=report_date, in_bank_pool=True,
        shares_date=shares_date,
    )
    return bank_module, policy, equity_policy, macro, inputs


def test_conclusion_uses_percentile_only(monkeypatch):
    """结论只看分位：< 20% 候选、> 80% 回避、其余等待；现价高低不改变结论。

    手算阈值来自规则文件：低位 20、高位 80。
    """
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=10.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "candidate_buy_point"
    assert "低于 20%" in out["reason"] and "理论价" not in out["reason"]

    # 现价是理论价的两倍多，但分位低 → 仍是候选（理论价不参与结论）。
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, price=30.0, percentile=10.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["theory_price"] < out["price"]
    assert out["conclusion"] == "candidate_buy_point"

    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=45.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "wait"
    assert "不低也不高" in out["reason"]

    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=90.0)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "avoid" and "高于 80%" in out["reason"]


def test_thresholds_come_from_policy_not_code(monkeypatch):
    """改规则文件里的 20 / 80，结论跟着变：代码里没有第二份阈值。"""
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=15.0)
    changed = json.loads(json.dumps(policy))
    changed["parameters"]["percentile"]["low"] = 10.0
    out = module.value_bank(inputs, changed, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "wait"


def test_critical_only_marks_percentile_near_20_or_80(monkeypatch):
    """临界只看分位离 20 / 80 不到 5 个点；现价离理论价再近也不标临界。"""
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, percentile=21.5)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["critical"]["is_critical"] is True
    assert any("距低位线 20% 不到 5 个点" in item for item in out["critical"]["items"])

    theory = out["theory_price"]
    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, price=theory * 0.99, percentile=50.0,
    )
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["critical"]["is_critical"] is False


def test_missing_inputs_short_history_and_stale_sequence(monkeypatch):
    """缺每股净资产、分位不足、序列过期、行情过期：写清原因，不硬给结论。"""
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, bvps=None)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "undetermined" and "缺普通股每股净资产" in out["reasons"]

    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, history_status="insufficient", months=58, percentile=None,
    )
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "undetermined"
    assert any("不足 60 个月" in reason for reason in out["reasons"])

    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, history_status="stale", percentile=None,
        detail="序列最后一个月 2026-04，比今天早 7 个月（上限 2 个月）",
    )
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["conclusion"] == "undetermined"
    assert any("序列过期" in reason for reason in out["reasons"])

    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    out = module.value_bank(inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 25))
    assert out["price_freshness"]["status"] == "stale"
    assert any("行情过期" in reason for reason in out["reasons"])
    assert out["conclusion"] == "undetermined"


def test_book_value_older_than_8_months_blocks_conclusion(monkeypatch):
    """每股净资产报告期超过 8 个月：无法判断，原因写清报告期（新 1-1）。

    手算：2026-09-30 + 8 个月 = 2027-05-30；2027-05-29 还没过期，2027-06-01 过期。
    """
    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, price_date="2027-05-29", report_date="2026-09-30",
    )
    fresh = module.value_bank(
        inputs, policy, equity_policy, macro, analysis_date=date(2027, 5, 29),
    )
    assert fresh["book_value_freshness"]["status"] == "ok"
    assert fresh["conclusion"] == "candidate_buy_point"

    stale = module.value_bank(
        inputs, policy, equity_policy, macro, analysis_date=date(2027, 6, 1),
    )
    assert stale["book_value_freshness"]["status"] == "stale"
    assert stale["conclusion"] == "undetermined"
    assert any("每股净资产过期" in reason and "2026-09-30" in reason
               for reason in stale["reasons"])


def test_outdated_shares_block_bank_conclusion(monkeypatch):
    """股本日期早于最近一次除权日：银行也无法判断，原因写清除权日（新 1-5）。"""
    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, shares_date="2026-06-30",
    )
    monkeypatch.setattr(module.ex_rights, "latest_date", lambda code, **kwargs: "2026-10-20")
    out = module.value_bank(
        inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14),
    )
    assert out["conclusion"] == "undetermined"
    assert any("2026-10-20 除权，股本未更新" in reason for reason in out["reasons"])

    module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, shares_date="2026-12-31",
    )
    monkeypatch.setattr(module.ex_rights, "latest_date", lambda code, **kwargs: "2026-10-20")
    out = module.value_bank(
        inputs, policy, equity_policy, macro, analysis_date=date(2026, 11, 14),
    )
    assert out["conclusion"] == "candidate_buy_point"


def test_series_expiry_ignores_empty_rows(monkeypatch):
    """序列过期按最后一个有市净率的月份算；后面的空行不能把过期保护弄失效（新 2-1）。"""
    rows = _series_rows(100, start=(2018, 1))  # 最后一个有数月份 2026-04
    rows += [
        {"code": "600036", "month": "2026-06", "date": "2026-06-30", "close": "",
         "pb": "", "trailing_dps": "0.20", "dividend_yield": "", "source": "system"},
    ]
    item = _position(monkeypatch, rows, today="2026-07")
    assert item["status"] == "stale"
    assert "2026-04" in item["detail"]


def test_outside_pool_bank_keeps_numbers_but_no_formal_conclusion(monkeypatch):
    module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    outside = bank_module.BankValuationInputs(**{**inputs.__dict__, "in_bank_pool": False})
    out = module.value_bank(outside, policy, equity_policy, macro, analysis_date=date(2026, 11, 14))
    assert out["pb_percentile"] == 10.0 and out["theory_price"] is not None
    assert out["conclusion"] == "undetermined"
    assert module.OUTSIDE_POOL_REASON in out["reasons"]


# --- 真实输入与修订 1 原型数字（固定行情夹具 2026-11-27） ---------------------
def _committed_rows():
    from engine.valuation.market import MarketContext

    return bank_module.valuation_rows(MarketContext().quote_for)


def test_pingan_numbers_match_revision_one_prototype(fixed_quotes):
    """平安：今天市净率 0.50 倍、分位 18.9%（106 个月），池外不给结论；参考价照算不入结论。"""
    row = next(item for item in _committed_rows() if item["code"] == "000001")
    assert row["pb"] == pytest.approx(0.4979, abs=0.001)
    assert row["pb_percentile"] == pytest.approx(18.87, abs=0.01)
    assert row["history_months"] == 106 and row["history_end"] == "2026-10"
    assert row["conclusion"] == "undetermined"
    assert bank_module.OUTSIDE_POOL_REASON in row["reasons"]
    assert row["theory_price"] == pytest.approx(29.75, abs=0.05)
    assert row["critical"]["is_critical"] is True


def test_bank_pool_conclusions_match_revision_one_distribution(fixed_quotes):
    """银行池 11 家：候选 2（张家港行 3.8%、招商银行 19.8% 临界）/ 等待 5 / 回避 4；临界 5。"""
    rows = [item for item in _committed_rows() if item["in_bank_pool"]]
    counts = {"candidate_buy_point": 0, "wait": 0, "avoid": 0}
    for row in rows:
        counts[row["conclusion"]] += 1
    assert counts == {"candidate_buy_point": 2, "wait": 5, "avoid": 4}
    by_code = {row["code"]: row for row in rows}
    assert by_code["002839"]["pb_percentile"] == pytest.approx(3.77, abs=0.01)
    assert by_code["600036"]["conclusion"] == "candidate_buy_point"
    assert by_code["600036"]["critical"]["is_critical"] is True
    assert by_code["601288"]["conclusion"] == "avoid"
    assert sum(1 for row in rows if row["critical"]["is_critical"]) == 5


def test_bank_policy_v30_revision_one_is_approved():
    payload = json.loads(
        (ROOT / "data/policies/bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    assert payload["policy_id"] == "bank-valuation-v3.0"
    assert payload["status"] == "approved" and payload["approved"] is True
    assert payload["approval"]["approved_by"] == "股东"
    assert payload["approval"]["approved_at"] == "2026-12-01"
    assert payload["approval"]["review_date"] == "2027-05-31"
    node = payload["parameters"]["percentile"]
    assert (node["low"], node["high"], node["min_months"], node["window_months"],
            node["stale_months"]) == (20.0, 80.0, 60, 120, 2)
    assert payload["parameters"]["critical"]["percentile_points"] == 5.0
    assert "参考" in payload["parameters"]["fair_pb"]["usage"]
    assert "不参与结论" in payload["parameters"]["fair_pb"]["usage"]
    assert not (ROOT / "data/policies/bank-valuation-v2.3.json").exists()
    assert not (ROOT / "data/bank-pool/k-anchor.json").exists()


def test_bank_report_lists_all_banks_with_pingan_first(capsys, fixed_quotes):
    from engine.app.update_cli import bank_report_command

    assert bank_report_command(as_json=False) == 0
    text = capsys.readouterr().out
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[0].startswith("银行估值 v3.0")
    assert "r 7.90%" in text and "g 2.00%" in text
    assert "中位数" not in text and "现价/理论价" not in text
    assert "银行池候选买点：2 家" in text and "张家港行" in text
    body = [line for line in lines if line[0:6].isdigit()]
    assert len(body) == 42 and body[0].startswith("000001")
    assert "今天市净率 0.50 倍｜序列 2018-01–2026-10，106 个月" in body[0]
    assert "结论 无法判断（池外，不给正式结论）" in body[0]
    assert "参考 1.21 倍／29.75 元（不参与结论）" in body[0]


def test_bank_history_position_uses_committed_series(fixed_quotes):
    from engine.valuation.market import MarketContext

    rows = _committed_rows()
    row = next(item for item in rows if item["code"] == "002839")
    assert row["history"]["status"] == "ok" and row["history_months"] >= 60
    assert "低于 20% 为低位" in bank_history.percentile_line(
        row["history"], low=20.0, high=80.0
    )


def test_all_in_scope_banks_have_indicator_and_ownership(service):
    rows = [row for row in bank_module.valuation_rows(lambda code: {}) if row["in_scope"]]
    assert len(rows) == 36
    for row in rows:
        assert bank_indicator(service, row["code"])
        assert bank_ownership(service, row["code"])


def test_bank_card_wording_has_no_theory_price_on_first_screen(card):
    text = card("张家港行怎么样").markdown
    for label in ("候选＝市净率处在自己 2018 年以来的低位，不等于便宜",
                  "市净率长期下行，分位只说明比自己过去便宜",
                  "市净率 0.56 倍，处于 2018-01 以来（106 个月）5.7% 分位",
                  "净资产收益率", "不良率", "拨备覆盖率", "核心一级"):
        assert label in text, label
    for banned in ("PB-ROE 理论价", "现价/理论价", "市场普遍只给理论价的一半左右",
                   "买点线", "三档", "悲观", "乐观价值", "资金成本 k", "v2.3", "k 锚定"):
        assert banned not in text, banned
    assert "银行专用估值政策 v3.0" in text and "已批准" in text
    assert "待审查" not in text and "修补中" not in text
    detail = card("招商银行怎么样", detail=True).markdown
    assert "按 ROE 推的参考倍数 1.94 倍（参考价 90.83 元，市场长期不认，不参与结论）" in detail
    assert "结论规则：候选 = 市净率分位 < 20%；回避 = 分位 > 80%" in detail


def test_outside_pool_bank_card_lists_numbers_without_conclusion(card):
    text = card("平安银行怎么样").markdown
    assert "**结论：无法判断**" in text and "池外，不给正式结论" in text
    assert "市净率 0.49 倍，处于 2018-01 以来（106 个月）18.9% 分位" in text
    for banned in ("PB-ROE 理论价", "买点线", "三档", "**结论：候选买点**",
                   "**结论：等待**", "**结论：回避**"):
        assert banned not in text, banned


def test_bank_card_dates_are_separate_and_only_one_nav_number(card):
    """底部日期各写各的；「局限」不再出现另一套每股净资产口径。"""
    text = card("招商银行怎么样").markdown
    assert "来源与日期：每股净资产 2026-09-30｜ROE 2025 年报｜行情 腾讯财经 2026-11-13｜" in text
    assert "分位序列截至 2026-10；银行专用估值政策 v3.0（已批准）。" in text
    assert "财务截至" not in text
    assert "普通股每股净资产口径" not in text
    assert "归母净利润 ÷ 加权净资产收益率推算" not in text
    detail = card("招商银行怎么样", detail=True).markdown
    assert "- 归母净资产：" not in detail and "2025 年报归母净资产" not in detail
    assert "- 股本：" in detail


def test_bank_history_window_uses_actual_start_and_months(fixed_quotes):
    """分位窗口写实际起始年月与月数：苏州银行 2019-08 起 87 个月，不能写「近 10 年」。"""
    from engine.valuation.market import MarketContext

    row = next(item for item in _committed_rows() if item["code"] == "002966")
    assert (row["history"]["start"], row["history_months"]) == ("2019-08", 87)
    line = bank_history.percentile_line(row["history"], low=20.0, high=80.0)
    assert "2019-08 以来（87 个月）" in line and "近 10 年" not in line


def test_bank_report_and_ranking_write_percentile_window(capsys, card, fixed_quotes):
    """--bank-report 与银行池排行也写实际分位窗口。"""
    from engine.app.update_cli import bank_report_command

    assert bank_report_command(as_json=False) == 0
    text = capsys.readouterr().out
    assert "2018-01 以来（106 个月）18.9% 分位" in text
    ranking = card("银行池里谁离买点最近").markdown
    assert "2018-01 以来（106 个月）5.7% 分位" in ranking
    assert "来源与日期：每股净资产 2026-09-30｜ROE 2025 年报｜行情 腾讯财经 2026-11-13｜" in ranking


def test_bank_card_label_follows_policy_status(monkeypatch):
    """批准后只改政策 status 与 approved：卡片的结论标签与底部状态自动变「已批准」。"""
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


# --- 月末序列追加（每日更新，每月第一次） -------------------------------------
def _make_bank_dir(tmp_path: Path, *, november_date: str | None = None) -> Path:
    """临时银行估值目录：两张表 + 清单；历史序列到 2026-10，可按需加一行 2026-11 旧行。"""
    from engine.pools.tables import write_table

    base = tmp_path / "valuation-v2"
    base.mkdir()
    history_rows = [
        {"code": code, "month": month, "date": f"{month}-28", "close": "10",
         "pb": "0.50", "trailing_dps": "0.20", "dividend_yield": "0.02"}
        for code in ("600036", "601398") for month in ("2026-09", "2026-10")
    ]
    if november_date:
        history_rows += [
            {"code": code, "month": "2026-11", "date": november_date, "close": "10",
             "pb": "0.50", "trailing_dps": "0.20", "dividend_yield": "0.02"}
            for code in ("600036", "601398")
        ]
    write_table(
        base / "history.csv.gz", history_rows,
        ["code", "month", "date", "close", "pb", "trailing_dps", "dividend_yield"],
        metadata={"table_id": "history", "kind": "bank-valuation-history"},
    )
    inputs = [
        {"code": "600036", "name": "招商银行", "bvps": "20", "report_date": "2026-09-30"},
        {"code": "601398", "name": "工商银行", "bvps": "10", "report_date": "2026-09-30"},
    ]
    write_table(
        base / "inputs.csv.gz", inputs, ["code", "name", "bvps", "report_date"],
        metadata={"table_id": "inputs", "kind": "bank-valuation-inputs"},
    )
    (base / "manifest.json").write_text(json.dumps({
        "current_inputs": "inputs.csv.gz", "current_history": "history.csv.gz",
    }), encoding="utf-8")
    return base


def _write_live(live: Path, snapshots: list[tuple[str, list[dict]]]) -> Path:
    live.mkdir(exist_ok=True)
    entries = []
    for price_date, rows in snapshots:
        name = f"quotes-{price_date}.json"
        payload = {"schema_version": "live-quotes/1", "price_date": price_date, "rows": rows}
        (live / name).write_text(json.dumps(payload), encoding="utf-8")
        entries.append({"file": name, "price_date": price_date})
    (live / "manifest.json").write_text(json.dumps({
        "schema_version": "live-quotes-manifest/1", "snapshots": entries,
    }), encoding="utf-8")
    return live


def _make_live_dir(tmp_path: Path) -> Path:
    """系统行情快照：2026-11 只给招商银行一条收盘价，工商银行取不到。"""
    return _write_live(tmp_path / "live", [(
        "2026-11-27", [{"code": "600036", "price": 30.0, "price_date": "2026-11-27"}],
    )])


def test_append_month_history_writes_month_end_row_once(tmp_path, monkeypatch):
    """新月份第一次运行追加上个月月末一行：pb ＝ 收盘价 ÷ 每股净资产；缺价的留空；重复运行跳过。"""
    from engine.monitor import bank_inputs
    from engine.pools.tables import read_table

    base = _make_bank_dir(tmp_path)
    live = _make_live_dir(tmp_path)
    monkeypatch.setattr(bank_inputs, "LIVE_DIR", live)
    result = bank_inputs.append_month_history(
        bank_dir=base.parent, now=datetime(2026, 12, 1, 18, 30),
    )
    assert result.month == "2026-11" and result.rows_written == 1
    assert result.rows_without_price == 1
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["current_history"] == "history-2026-11.csv.gz"
    rows = read_table(base / "history-2026-11.csv.gz")
    old = [row for row in rows if row["month"] != "2026-11"]
    new = {row["code"]: row for row in rows if row["month"] == "2026-11"}
    assert all(row["source"] == "eastmoney" for row in old)
    # 招商银行：收盘价 30 ÷ 每股净资产 20 ＝ 1.50 倍；分红沿用上一行 0.20。
    assert new["600036"]["source"] == "system"
    assert float(new["600036"]["pb"]) == pytest.approx(1.50)
    assert new["600036"]["trailing_dps"] == "0.20"
    assert float(new["600036"]["dividend_yield"]) == pytest.approx(0.20 / 30.0)
    # 工商银行取不到收盘价：不写空行，这一月没有它的新行。
    assert "601398" not in new
    again = bank_inputs.append_month_history(bank_dir=base.parent, now=datetime(2026, 12, 2, 9, 0))
    assert again.rows_written == 0 and again.file == base / "history-2026-11.csv.gz"


def test_append_month_history_replaces_unfinished_month_row(tmp_path, monkeypatch):
    """该月已有月中行（东方财富 11-13 那种）→ 有收盘价的换成月末行；没新价的旧行保留。"""
    from engine.monitor import bank_inputs
    from engine.pools.tables import read_table

    base = _make_bank_dir(tmp_path, november_date="2026-11-13")
    monkeypatch.setattr(bank_inputs, "LIVE_DIR", _make_live_dir(tmp_path))
    result = bank_inputs.append_month_history(
        bank_dir=base.parent, now=datetime(2026, 12, 1, 18, 30),
    )
    assert result.month == "2026-11" and result.rows_written == 1
    assert result.rows_without_price == 1
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["current_history"] == "history-2026-11.csv.gz"
    rows = read_table(base / "history-2026-11.csv.gz")
    november = {row["code"]: row for row in rows if row["month"] == "2026-11"}
    assert len(november) == 2, "月中行不能被空行替换，也不能两份并存"
    # 招商银行：月末收盘价 30 ÷ 每股净资产 20 ＝ 1.50 倍；日期换成系统最后一个行情日。
    assert november["600036"]["source"] == "system"
    assert november["600036"]["date"] == "2026-11-27"
    assert float(november["600036"]["close"]) == 30.0
    assert float(november["600036"]["pb"]) == pytest.approx(1.50)
    # 工商银行没有新收盘价：11-13 的旧行（有市净率）原样保留，不用空行替换。
    assert november["601398"]["source"] == "eastmoney"
    assert november["601398"]["date"] == "2026-11-13"
    assert float(november["601398"]["pb"]) == pytest.approx(0.50)
    # 其他月份的东方财富旧行原样保留。
    assert sum(1 for row in rows if row["month"] == "2026-10") == 2
    assert all(row["source"] == "eastmoney" for row in rows if row["month"] != "2026-11")


def test_append_month_history_keeps_month_already_at_month_end(tmp_path, monkeypatch):
    """该月已有的行已是月末（不早于系统该月最后一个行情日）→ 原样不动、不追加。"""
    from engine.monitor import bank_inputs
    from engine.pools.tables import read_table

    base = _make_bank_dir(tmp_path, november_date="2026-11-30")
    monkeypatch.setattr(bank_inputs, "LIVE_DIR", _make_live_dir(tmp_path))
    result = bank_inputs.append_month_history(
        bank_dir=base.parent, now=datetime(2026, 12, 1, 18, 30),
    )
    assert result.rows_written == 0 and result.file == base / "history.csv.gz"
    assert not (base / "history-2026-11.csv.gz").exists()
    rows = read_table(base / "history.csv.gz")
    assert len(rows) == 6
    assert all(row["date"] == "2026-11-30" for row in rows if row["month"] == "2026-11")


def test_history_digest_only_covers_months_before_cutoff(tmp_path, monkeypatch):
    """月末追加新行后，旧记录引用的「价格月之前」哈希不变，--recompute 才复得出来。"""
    from engine.monitor import bank_inputs

    base = _make_bank_dir(tmp_path)
    monkeypatch.setattr(bank_inputs, "LIVE_DIR", _make_live_dir(tmp_path))
    monkeypatch.setattr(
        bank_history, "current_history", lambda _base=None: base / "history.csv.gz"
    )
    before = bank_history.history_digest(before_month="2026-11")
    bank_inputs.append_month_history(bank_dir=base.parent, now=datetime(2026, 12, 1, 18, 30))
    monkeypatch.setattr(
        bank_history, "current_history", lambda _base=None: base / "history-2026-11.csv.gz"
    )
    assert bank_history.history_digest(before_month="2026-11") == before
    assert bank_history.history_digest(before_month=None) != before


def test_append_month_history_fills_all_missing_months(tmp_path, monkeypatch):
    """补齐最后一个有市净率的月份到上个月之间缺的所有月份（不只上一个月）（新 2-1）。"""
    from engine.monitor import bank_inputs
    from engine.pools.tables import read_table

    base = _make_bank_dir(tmp_path)
    # 把 2026-10、2026-11 的行删掉，模拟连续两个月没运行。
    rows = read_table(base / "history.csv.gz")
    rows = [row for row in rows if row["month"] != "2026-10"]
    from engine.pools.tables import write_table
    write_table(
        base / "history.csv.gz", rows,
        ["code", "month", "date", "close", "pb", "trailing_dps", "dividend_yield"],
        metadata={"table_id": "history", "kind": "bank-valuation-history"},
    )
    live = _write_live(tmp_path / "live", [
        ("2026-10-30", [
            {"code": "600036", "price": 25.0, "price_date": "2026-10-30"},
            {"code": "601398", "price": 12.0, "price_date": "2026-10-30"},
        ]),
        ("2026-11-27", [
            {"code": "600036", "price": 30.0, "price_date": "2026-11-27"},
            {"code": "601398", "price": 13.0, "price_date": "2026-11-27"},
        ]),
    ])
    monkeypatch.setattr(bank_inputs, "LIVE_DIR", live)
    result = bank_inputs.append_month_history(
        bank_dir=base.parent, now=datetime(2026, 12, 1, 18, 30),
    )
    assert result.month == "2026-11" and result.rows_written == 4
    written = read_table(base.parent / "valuation-v2" / "history-2026-11.csv.gz")
    october = {row["code"]: row for row in written if row["month"] == "2026-10"}
    november = {row["code"]: row for row in written if row["month"] == "2026-11"}
    assert float(october["600036"]["pb"]) == pytest.approx(25.0 / 20.0)
    assert float(november["601398"]["pb"]) == pytest.approx(13.0 / 10.0)


# --- T19-补：除权当天重抓股本后，银行输入表的股本与每股净资产一起重算 ------------
def test_apply_share_updates_recomputes_bank_bvps(tmp_path):
    """XR 重抓股本后，银行输入的股本、每股净资产、市净率与股本日期一起更新。"""
    from engine.monitor import bank_share_updates
    from engine.pools.tables import read_table, write_table

    base = tmp_path / "valuation-v2"
    base.mkdir()
    columns = [
        "code", "name", "in_scope", "report_date", "parent_equity", "other_equity_tool",
        "bvps", "shares", "price", "price_date", "pb_current",
    ]
    write_table(
        base / "inputs.csv.gz",
        [{"code": "600036", "name": "招商银行", "in_scope": "True",
          "report_date": "2026-09-30", "parent_equity": "500000000000",
          "other_equity_tool": "0", "bvps": "50", "shares": "10000000000",
          "price": "40", "price_date": "2026-11-16", "pb_current": "0.8"}],
        columns,
        metadata={"table_id": "inputs", "kind": "bank-valuation-inputs"},
    )
    (base / "manifest.json").write_text(json.dumps({
        "current_inputs": "inputs.csv.gz", "current_history": "history.csv.gz",
    }), encoding="utf-8")
    result = bank_share_updates.apply_share_updates(
        {"600036": {"total_shares": 12000000000.0, "shares_date": "2026-11-20"}},
        bank_dir=tmp_path, now=datetime(2026, 11, 20, 18, 30),
    )
    assert result["updated"] == ["600036"] and result["failures"] == []
    row = read_table(Path(result["file"]))[0]
    assert float(row["shares"]) == pytest.approx(12000000000.0)
    assert float(row["bvps"]) == pytest.approx(500000000000 / 12000000000)
    assert row["shares_date"] == "2026-11-20"
    assert float(row["pb_current"]) == pytest.approx(40 / (500000000000 / 12000000000))
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["current_inputs"] == Path(result["file"]).name

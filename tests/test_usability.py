"""第第十一批第二次收尾（可用性）测试：V1–V5 / W2–W4。"""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine.app.plain import BANNED_TERMS, REASON_PLAIN, reason_plain
from engine.app.bank_cards import bank_indicator, bank_inputs, bank_ownership
from engine.app.service import AskService
from engine.data import daily_update as update
from engine.data.trading_calendar import is_trading_day
from engine.pools.tables import read_table

ROOT = Path(__file__).resolve().parent.parent
QUESTIONS = ROOT / "data" / "ask" / "questions.json"
TZ = ZoneInfo("Asia/Singapore")


@pytest.fixture(scope="module")
def service() -> AskService:
    return AskService(
        allow_update=False, write_ledger=False, use_live_quotes=False,
        analysis_date=date(2026, 11, 14),
    )


@pytest.fixture(scope="module")
def question_set() -> list[dict]:
    return json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]


def test_v1_claude_md_requires_ask_and_verbatim():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "./ask" in text
    assert "原样" in text
    assert "SKILL.md" in text
    assert "不得用自身知识" in text or "不得用你自己的知识" in text
    for word in ("好公司池", "收息池", "银行池", "指数", "ETF"):
        assert word in text


def test_v2_recommendation_questions_are_ranking(service):
    for question in ("A股有哪些值得投资的公司", "有什么好股票", "推荐几只股票"):
        result = service.ask(question)
        assert result.intent.name == "ranking", question
        assert "入池不等于买入" in result.markdown, question
        assert "候选买点" in result.markdown, question


def test_v2_byd_membership_questions_are_scorecards(service):
    for question in ("为什么比亚迪不是好公司", "比亚迪算不算好公司", "比亚迪是好公司吗"):
        result = service.ask(question)
        assert result.intent.name == "membership", question
        assert result.target.code == "002594"
        assert "不在好公司池" in result.markdown, question
        assert "成绩单" in result.markdown, question
        assert "未通过" in result.markdown, question
        assert "三档价值" not in result.markdown, question


def test_v3_default_update_budget_is_ten_seconds():
    assert AskService(allow_update=True, write_ledger=False).update_timeout == 10.0


def test_v3_calendar_weekend_and_holiday():
    assert is_trading_day(datetime(2026, 11, 14).date()) is False
    assert is_trading_day(datetime(2026, 10, 1).date()) is False
    assert is_trading_day(datetime(2026, 11, 13).date()) is True


def test_v3_non_trading_day_skips_update_and_is_fast(monkeypatch):
    def _unexpected(**kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("非交易日不应调用 update")

    monkeypatch.setattr(update, "run", _unexpected)
    service = AskService(
        allow_update=True,
        write_ledger=False,
        use_live_quotes=False,
        now=datetime(2026, 11, 14, 10, 0, tzinfo=TZ),
    )
    started = time.monotonic()
    result = service.ask("茅台怎么样")
    elapsed = time.monotonic() - started
    assert elapsed < 15
    assert "非交易日" in result.markdown
    assert "数据截至" in result.markdown


def test_v3_already_updated_skips_network(tmp_path, monkeypatch):
    log = tmp_path / "update-log.jsonl"
    log.write_text(
        json.dumps(
            {"run_at": "2026-11-13T18:30:00+08:00", "status": "ok", "steps": []},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(update, "LOG", log)

    def _unexpected(**kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("当天已成功更新，不应再次联网")

    monkeypatch.setattr(update, "run", _unexpected)
    service = AskService(
        allow_update=True,
        write_ledger=False,
        use_live_quotes=False,
        now=datetime(2026, 11, 13, 16, 0, tzinfo=TZ),
    )
    started = time.monotonic()
    result = service.ask("茅台怎么样")
    assert time.monotonic() - started < 15
    assert "自动更新失败" not in result.markdown
    assert re.search(r"20\d\d-\d\d-\d\d", result.markdown)


def test_v3_update_timeout_returns_existing_data(monkeypatch):
    monkeypatch.setattr(update, "should_attempt", lambda now=None: True)

    def _slow(**kwargs):
        time.sleep(1.0)
        return {"status": "ok", "run_at": "2026-11-13T16:00:00+08:00", "steps": []}

    monkeypatch.setattr(update, "run", _slow)
    service = AskService(
        allow_update=True,
        write_ledger=False,
        use_live_quotes=False,
        now=datetime(2026, 11, 13, 16, 0, tzinfo=TZ),
        update_timeout=0.2,
    )
    started = time.monotonic()
    result = service.ask("茅台怎么样")
    elapsed = time.monotonic() - started
    assert elapsed < 15
    assert "本次未能更新" in result.markdown
    assert "数据截至" in result.markdown


def test_v4_default_cards_have_no_banned_terms(service, question_set):
    problems = []
    for item in question_set:
        text = service.ask(item["question"]).markdown
        for term in BANNED_TERMS:
            if term in text:
                problems.append(f"{item['id']} 出现 {term!r}")
    assert not problems, "\n".join(problems)


def test_v4_reason_codes_all_have_plain_explanations(service, question_set):
    codes: set[str] = set()
    for item in question_set:
        result = service.ask(item["question"])
        codes.update(result.data.get("reason_codes") or [])
    # 覆盖端到端 30 只测试股
    report = json.loads((ROOT / "data" / "quality-pool" / "report.json").read_text(encoding="utf-8"))
    for row in report["test_set"]:
        result = service.ask(f"{row['name']}怎么样")
        codes.update(result.data.get("reason_codes") or [])
    missing = sorted(code for code in codes if code not in REASON_PLAIN)
    assert not missing, missing
    for code in codes:
        text = reason_plain(code)
        assert text and text != code


def test_v4_byd_card_does_not_repeat_reason(service):
    text = service.ask("比亚迪怎么样").markdown
    assert text.count("未来五年预计自由现金流为负") == 1
    assert text.count("按最悲观的经营假设算出的每股价值为负") == 1
    assert text.count("三档价值：无") == 1
    assert "FCFF" not in text
    assert "主模型" not in text
    assert "机制默认" not in text
    assert "终值连续性护栏" not in text


def test_v5_cycle_label(service):
    assert "周期属性 非周期" in service.ask("茅台怎么样").markdown
    assert "非金融企业" not in service.ask("茅台怎么样").markdown
    assert "周期属性 明显周期" in service.ask("中国神华怎么样").markdown
    assert "周期属性 非周期（保险）" in service.ask("中国平安").markdown


def test_claude_md_present_and_short():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 100
    assert "投资分析系统" in text
    assert "先原样贴出系统卡片" in text
    assert "Claude 质疑（非系统结论）" in text


# --- r3：X1–X7 -------------------------------------------------------------
def test_x1_pool_and_price_words_go_ranking(service):
    questions = (
        "收息池有哪些公司现在的价格很合适",
        "好公司池里哪些现在便宜",
        "好公司池哪些划算",
        "收息池里哪些低估",
        "好公司池里现在哪些值得买",
        "收息池哪些能买",
        "好公司池里价格合适的公司",
        "收息池离买点最近的公司",
        "银行池里哪些便宜",
    )
    for question in questions:
        result = service.ask(question)
        assert result.intent.name == "ranking", question
        if "银行池" in question:
            assert "银行池" in result.markdown, question
            assert ("候选买点" in result.markdown) or ("距买点线" in result.markdown), question
        else:
            assert "入池不等于买入" in result.markdown, question


def test_x2_pool_list_has_price_question_hint(service):
    quality = service.ask("好公司池有哪些").markdown
    income = service.ask("收息池有哪些公司").markdown
    assert "想看哪些现在离买点最近，可问：好公司池里谁离买点最近" in quality
    assert "想看哪些现在离买点最近，可问：稳定收息池里谁离买点最近" in income


def test_x3_x4_x5_bank_card_for_banks_outside_pool(service):
    for question, ownership in (("平安银行怎么样", "民企"), ("宁波银行怎么样", "地方国企")):
        result = service.ask(question)
        text = result.markdown
        assert "是否在银行池：否" in text, question
        for label in ("不良率", "拨备覆盖率", "核心一级", "所有制"):
            assert label in text, (question, label)
        assert ownership in text, (question, ownership)
        assert "不在银行池" in text and "只给价值数字" in text
        for internal in ("bank-check", "draft", "bank-pool", "equity-policy", "ROE"):
            assert internal not in text, (question, internal)


def test_x6_index_card_sources_uses_and_three_numbers(service):
    for question in ("沪深300 现在什么位置", "中证500 贵不贵", "中证1000 什么位置"):
        text = service.ask(question).markdown
        assert "中证指数有限公司官方历史行情" in text, question
        assert "当前市盈率" in text, question
        assert "近 5 年百分位" in text and "有效观测" in text, question
        assert "位置：" in text, question
        assert "不给买点" in text, question
        for term in ("entry", "exit", "研究画像", "候选 A", "研究信号"):
            assert term not in text, (question, term)


def test_x6_hstech_card_plain(service):
    text = service.ask("恒生科技").markdown
    assert "恒生指数有限公司官方指数单张（月度市盈率" in text
    assert "历史不足，暂不给位置" in text
    assert "- 当前市盈率：25.43（2026-10-30）" in text
    for term in ("entry", "exit", "研究画像", "候选 A", "研究信号"):
        assert term not in text, term


def test_x7_index_position_bands():
    from engine.app.index_bands import band_for

    expected = {
        0: "偏低",
        19.9: "偏低",
        20: "较低",
        39.9: "较低",
        40: "居中",
        59.9: "居中",
        60: "较高",
        79.9: "较高",
        80: "偏高",
        100: "偏高",
    }
    for percentile, label in expected.items():
        band = band_for(percentile)
        assert band is not None
        assert band["label"] == label, percentile
        assert "目前估值处于近 5 年" in band["summary"]


def test_x7_index_conclusion_has_position_summary(service):
    for question in ("沪深300 现在什么位置", "中证500 贵不贵", "中证1000 什么位置"):
        first = service.ask(question).markdown.splitlines()[0]
        assert first.startswith("估值位置：")
        assert "滚动市盈率" in first
        assert "近 5 年第" in first and "百分位）" in first


def test_x7_bands_config_is_versioned():
    import json

    path = ROOT / "data" / "policies" / "index-position-bands-v1.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "index-position-bands/1"
    assert len(payload["bands"]) == 5
    assert [band["label"] for band in payload["bands"]] == ["偏低", "较低", "居中", "较高", "偏高"]


def test_x3_all_in_scope_banks_have_indicator_and_ownership():
    service = AskService(allow_update=False, write_ledger=False)
    inputs = bank_inputs(service)
    checked = 0
    for code, row in inputs.items():
        if str(row.get("in_scope")) != "True":
            continue
        checked += 1
        indicator = bank_indicator(service, code)
        for key in ("npl_ratio", "provision_coverage", "core_tier1_ratio"):
            assert indicator.get(key) not in (None, ""), (code, key)
        assert bank_ownership(service, code), code
    assert checked == 36


# --- batch4l：银行估值 v2 试运行 + 历史位置 --------------------------------
def _bank_v2_fixture():
    from engine.valuation.bank import BankValuationInputs, load_policy, value_bank
    from engine.valuation.policy import load_policy as load_equity_policy
    from engine.valuation.macro import load_macro_series
    from engine.pools.tables import read_table
    from pathlib import Path

    policy = load_policy()
    equity_policy = load_equity_policy("data/policies/equity-policy-v1.1.json")
    macro = load_macro_series(
        Path(equity_policy.node("discount_rate.risk_free")["series_file"])
    )
    rows = {
        row["code"]: row
        for row in read_table(Path("data/bank-pool/valuation-v2/inputs.csv.gz"))
    }
    pool_codes = {"600036", "601398", "601166"}
    inputs = {
        code: BankValuationInputs.from_row(rows[code], in_bank_pool=code in pool_codes)
        for code in ("600036", "601398", "601166")
    }
    return policy, equity_policy, macro, inputs, value_bank


def test_zr1_cmb_hand_calculation_with_decline():
    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs["600036"], policy, equity_policy, macro)
    # 最新 13.44%、近 3 年平均 14.7167%、近 5 年平均 15.634%：基准取最新
    assert abs(out["roe"]["base"] - 0.1344) < 1e-12
    # 2022 17.06% -> 2025 13.44%，3 年年均下滑 1.2067pp；外推 3 年 = 9.82%
    assert abs(out["decline_annual"] - (0.1706 - 0.1344) / 3) < 1e-12
    assert abs(out["decline_extrapolated"] - 0.0982) < 1e-12
    assert abs(out["roe"]["pessimistic"] - 0.0982) < 1e-12
    assert abs(out["roe"]["optimistic"] - (0.1449 + 0.1622 + 0.1344) / 3) < 1e-12
    k = out["risk_free"] + out["equity_risk_premium"] + 0.02
    bvps = 46.867733
    expected = {
        "pessimistic": bvps * (0.0982 - 0.015) / (k - 0.015),
        "base": bvps * (0.1344 - 0.02) / (k - 0.02),
        "optimistic": bvps * (((0.1449 + 0.1622 + 0.1344) / 3) - 0.025) / (k - 0.025),
    }
    for name, value in expected.items():
        assert abs(out["values"][name] - value) < 0.02, name
    assert out["conclusion"] == "candidate_buy_point"
    assert out["binding_condition"] == "pessimistic_value"


def test_zr1_industrial_bank_hand_calculation_with_decline():
    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs["601166"], policy, equity_policy, macro)
    assert abs(out["roe"]["base"] - 0.0915) < 1e-12
    assert abs(out["decline_annual"] - (0.1385 - 0.0915) / 3) < 1e-12
    assert abs(out["decline_extrapolated"] - 0.0445) < 1e-12
    assert abs(out["roe"]["pessimistic"] - 0.0445) < 1e-12
    assert abs(out["roe"]["optimistic"] - (0.1064 + 0.0989 + 0.0915) / 3) < 1e-12
    k = out["risk_free"] + out["equity_risk_premium"] + 0.02
    bvps = 40.20864
    expected = {
        "pessimistic": bvps * (0.0445 - 0.015) / (k - 0.015),
        "base": bvps * (0.0915 - 0.02) / (k - 0.02),
        "optimistic": bvps * (((0.1064 + 0.0989 + 0.0915) / 3) - 0.025) / (k - 0.025),
    }
    for name, value in expected.items():
        assert abs(out["values"][name] - value) < 0.02, name
    assert out["conclusion"] == "wait"


def test_zr2_implicit_return_formula_and_card_line(monkeypatch):
    from engine.data import quotes

    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs["600036"], policy, equity_policy, macro)
    expected = 0.02 + (0.1344 - 0.02) / (42.93 / 46.867733)
    assert abs(out["implicit_return"] - expected) < 1e-12
    assert abs(out["implicit_return_vs_k"] - (expected - out["cost_of_equity"])) < 1e-12
    # 固定 2026-11-13 收盘价，避免每日行情推进改变卡片回归数字
    monkeypatch.setattr(
        quotes,
        "latest_snapshot",
        lambda: {
            "price_date": "2026-11-13",
            "rows": [
                {
                    "code": "600036",
                    "name": "招商银行",
                    "price": 42.93,
                    "price_date": "2026-11-13",
                    "previous_close": 42.80,
                }
            ],
        },
    )
    text = AskService(allow_update=False, write_ledger=False).ask("招商银行怎么样").markdown
    assert "隐含长期回报率：约 14.5%" in text
    assert "描述性，不参与结论" in text


def test_zr3_report_has_comparison_and_3x3_matrix():
    payload = json.loads((ROOT / "data" / "bank-pool" / "valuation-v2.1.json").read_text(encoding="utf-8"))
    assert payload["meta"]["policy"] == "bank-valuation-v2.1-draft"
    assert len(payload["banks"]) == 36
    assert len(payload["comparison_v2"]) == 36
    assert len(payload["comparison_v1"]) == 36
    assert len(payload["matrix"]) == 3
    assert all(len(row) == 3 for row in payload["matrix"])
    for row in payload["matrix"]:
        for cell in row:
            assert cell["candidate_count"] == len(cell["candidates"])
            assert cell["candidate_count"] >= 0


def test_zr3_policy_has_basis_for_every_parameter():
    policy = json.loads((ROOT / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    for name, node in policy["parameters"].items():
        assert "basis" in node, name
    assert policy["parameters"]["roe_base"]["mode"] == "min_latest_3y_5y"
    assert policy["parameters"]["roe_pessimistic"]["mode"] == "min5y_deduction_or_decline_extrapolation"
    assert policy["parameters"]["roe_optimistic"]["mode"] == "3y_avg"
    assert policy["parameters"]["implicit_return"]["growth"] == 0.02
    assert policy["method"]["formula"]


def test_zr3_non_bank_pool_banks_only_values_and_undetermined():
    payload = json.loads((ROOT / "data" / "bank-pool" / "valuation-v2.1.json").read_text(encoding="utf-8"))
    pool_codes = {
        "002839", "002966", "600036", "601009", "601166",
        "601288", "601328", "601398", "601658", "601939", "601998",
    }
    non_pool = [item for item in payload["banks"] if item["code"] not in pool_codes]
    assert len(non_pool) == 25
    for item in non_pool:
        assert item["conclusion"] == "undetermined"
        for name in ("pessimistic", "base", "optimistic"):
            assert item["values"][name] is not None
        assert any("不在已批准银行池" in reason for reason in item["reasons"])


def test_z4_history_position_same_source_and_card_line(service):
    manifest = json.loads(
        (ROOT / "data" / "bank-pool" / "valuation-v2" / "manifest.json").read_text(encoding="utf-8")
    )
    assert any("value_analysis" in source for source in manifest["sources"])
    assert any("dividend" in source for source in manifest["sources"])
    assert "同源" in manifest["tables"][1]["definition_note"]
    inputs = read_table(ROOT / "data" / "bank-pool" / "valuation-v2" / "inputs.csv.gz")
    assert len(inputs) == 42
    ok = [row for row in inputs if row["history_status"] == "ok"]
    assert len(ok) == 41
    for row in ok:
        assert int(float(row["history_months"])) >= 60
        assert row["history_start"] and row["history_end"]
    text = service.ask("招商银行怎么样").markdown
    assert "市净率处于近 10 年" in text
    assert "股息率处于" in text
    assert "东方财富市场市净率" in text
    assert "未做换算" in text
    insufficient = service.ask("兰州银行怎么样").markdown
    assert "不足 5 年" in insufficient


# --- batch4m：银行买点批准落地 ---------------------------------------------
def test_b1_approved_policy_has_approval_record():
    approved = json.loads((ROOT / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    assert approved["status"] == "approved" and approved["approved"] is True
    assert approved["method"]["formula"]
    approval = approved["approval"]
    assert approval["approved_at"] == "2026-11-14"
    assert approval["next_review"] == "2027-05-31"
    assert "决策④" in approval["decision"]
    assert approved["known_gaps"] and approved["remediation"]


def test_b3_cli_bank_conclusions_match_v21_and_ledger_has_11(service):
    ledger = [
        json.loads(line)
        for line in (ROOT / "data" / "ledger" / "equity-conclusions.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # 账本只追加：允许之后有新增记录（例如每日更新），但前 99 条与银行 v2.1 首批 11 条不变。
    assert len(ledger) >= 110
    assert len(ledger[:99]) == 99
    assert all(str(row["code"]).zfill(6) not in {
        "002839", "002966", "600036", "601009", "601166", "601288",
        "601328", "601398", "601658", "601939", "601998",
    } for row in ledger[:99])
    bank_rows = ledger[99:110]
    assert len(bank_rows) == 11
    assert all(row.get("record_type", "formal") == "formal" for row in bank_rows)
    assert all(row.get("policy_version") == "bank-valuation-v2.1" for row in bank_rows)
    payload = json.loads((ROOT / "data" / "bank-pool" / "valuation-v2.1.json").read_text(encoding="utf-8"))
    expected = {
        item["code"]: item["conclusion"]
        for item in payload["banks"]
        if item["code"] in {
            "002839", "002966", "600036", "601009", "601166", "601288",
            "601328", "601398", "601658", "601939", "601998",
        }
    }
    assert len(expected) == 11
    labels = {"candidate_buy_point": "候选买点", "wait": "等待", "avoid": "回避"}
    for code, conclusion in expected.items():
        text = service.ask(f"{next(item['name'] for item in payload['banks'] if item['code'] == code)}怎么样").markdown
        assert f"**结论：{labels[conclusion]}**" in text
        assert f"**结论：{labels[conclusion]}**" in text
    assert sum(1 for value in expected.values() if value == "candidate_buy_point") == 3


def test_b4_non_bank_pool_has_no_formal_conclusion_and_rank_includes_bank(service):
    for question in ("平安银行怎么样", "宁波银行怎么样", "上海银行怎么样"):
        text = service.ask(question).markdown
        assert "**结论：无法判断**" in text
        for label in ("候选买点", "等待", "回避"):
            assert label not in text, (question, label)
        assert "三档价值" in text and "隐含长期回报率" in text
    ranked = service.ask("银行池里谁离买点最近").markdown
    assert "银行池" in ranked and "候选买点" in ranked and "距买点线" in ranked
    all_rank = service.ask("现在有哪些候选买点").markdown
    assert "银行部分" in all_rank and "银行候选买点" in all_rank
    bank_rank = service.ask("银行里有哪些买点").markdown
    assert "银行池" in bank_rank and "候选买点" in bank_rank


def test_b5_bank_question_set_terms_and_limits(service):
    questions = json.loads((ROOT / "data" / "ask" / "questions.json").read_text(encoding="utf-8"))["questions"]
    bank_questions = [item for item in questions if item["category"] == "银行"]
    assert len(bank_questions) >= 5
    banned = set(BANNED_TERMS) | {
        "bank-check", "draft", "bank-pool", "equity-policy", "ROE", "研究画像", "entry", "exit"
    }
    for question in ("招商银行怎么样", "工商银行怎么样", "平安银行怎么样", "张家港行怎么样"):
        text = service.ask(question).markdown
        for term in banned:
            assert term not in text, (question, term)
        assert "局限：净资产收益率仍在下滑；报表坏账可能低估；只能前向验证。" in text


def test_t5b_review_notes_and_launchd_status(service):
    """T5b：银行/回避临时提示、买点总览银行行提示与定时任务实际状态。"""
    from engine.app.formatting import AVOID_REVIEW_NOTE, BANK_VALUATION_REVIEW_NOTE
    from engine.data import launchd

    bank = service.ask("招商银行怎么样").markdown
    assert f"提示：{BANK_VALUATION_REVIEW_NOTE}。" in bank
    for question in ("平安银行怎么样", "兰州银行怎么样"):
        assert BANK_VALUATION_REVIEW_NOTE not in service.ask(question).markdown
    overview = service.ask("现在有哪些候选买点").markdown
    bank_lines = [line for line in overview.splitlines() if line.startswith("- 600036 招商银行")]
    assert bank_lines and all(BANK_VALUATION_REVIEW_NOTE in line for line in bank_lines)

    avoid = service.ask("杰克科技怎么样").markdown
    assert "**结论：回避**" in avoid
    assert f"提示：{AVOID_REVIEW_NOTE}。" in avoid
    for question in ("贵州茅台怎么样", "招商银行怎么样"):
        assert AVOID_REVIEW_NOTE not in service.ask(question).markdown

    status = service.ask("数据状态").markdown
    assert "每日定时任务需股东手动安装一次" not in status
    state = launchd.check_launchd(ROOT)["status"]
    expected = {
        "ok": "已安装且路径正确",
        "missing": "未安装",
        "mismatch": "路径不对",
        "invalid": "路径不对",
    }[state]
    assert f"每日定时任务：{expected}" in status

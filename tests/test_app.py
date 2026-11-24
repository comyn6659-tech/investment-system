"""问答卡片测试：意图分派、类型标注、排行分组、个股/银行/指数卡片、
账本写入与自动更新、两处临时提示。

价格固定用批量快照（analysis_date=2026-11-14）；服务与卡片夹具见 conftest.py。
固定样例的逐字比对见 test_golden.py。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine.app.company_type import (
    MOAT_HINT,
    TYPE_BANK,
    TYPE_INCOME,
    TYPE_MEANINGS,
    TYPE_ORDER,
    TYPE_OUTSIDE,
    TYPE_QUALITY,
    TYPE_QUALITY_INCOME,
    classify,
    hint_line,
    ordered_types,
    type_line,
)
from engine.app.formatting import AVOID_REVIEW_NOTE, BANK_VALUATION_REVIEW_NOTE, ETF_REPLY
from engine.app.index_bands import band_for
from engine.app.intent import SUPPORTED_QUESTIONS
from engine.app.plain import BANNED_TERMS, REASON_PLAIN, reason_plain
from engine.app.service import AskService
from engine.data import daily_update as update
from engine.data.trading_calendar import is_trading_day

ROOT = Path(__file__).resolve().parent.parent
REPORTS = {
    "quality": ROOT / "data" / "quality-pool" / "report.json",
    "income": ROOT / "data" / "income-pool" / "report.json",
    "bank": ROOT / "data" / "bank-pool" / "report.json",
}
EQUITY_LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"
TZ = ZoneInfo("Asia/Singapore")
FORMAL_LABEL = "正式结论（政策 equity-policy-v1.1，已批准）"
FORBIDDEN = ("建议买入", "建议卖出", "推荐买入", "推荐卖出", "强烈推荐", "建议加仓", "建议减仓")
INTERNAL_TERMS = ("bank-check", "draft", "bank-pool", "equity-policy", "ROE", "研究画像", "entry", "exit")
GROUP_RE = re.compile(r"^【(?P<type>.+?)】（(?P<count>\d+) 家）$")
ITEM_RE = re.compile(r"^- (?P<code>\d{6}) .+：现价")
DISTANCE_RE = re.compile(r"(?:距买点线\s*)?([+-]\d+\.\d+)%")


@pytest.fixture(scope="module")
def pool_sets() -> dict[str, set[str]]:
    sets = {}
    for name, path in REPORTS.items():
        payload = json.loads(path.read_text(encoding="utf-8"))
        sets[name] = {str(row["code"]).zfill(6) for row in payload["in_pool"]}
    return sets


def _intent(service: AskService, question: str) -> str:
    return service._intent(question, service.target_index.match(question)).name


# --- 意图与问题集 -----------------------------------------------------------
def _card_contract(intent: str, name: str, markdown: str) -> list[str]:
    """每张默认卡片的共同约定：首行、长度、免责声明、数据日期与来源。"""
    problems, lines = [], markdown.splitlines()
    first = lines[0] if lines else ""
    if intent == "etf":  # ETF 不分析：只有一句范围说明，没有日期/来源/免责声明
        return [] if markdown == ETF_REPLY else [f"{name} ETF 不是一句范围说明"]
    prefix = {"index": "估值位置："}.get(intent, "类型：" if intent in ("stock", "bank") else "**结论：")
    if not first.startswith(prefix):
        problems.append(f"{name} 首行不是「{prefix}」：{first!r}")
    if intent in ("stock", "bank") and (len(lines) < 2 or lines[1] != hint_line()):
        problems.append(f"{name} 第二行不是护城河提示")
    if len(lines) > 25:
        problems.append(f"{name} 超过 25 行")
    if "不构成投资建议" not in markdown:
        problems.append(f"{name} 缺免责声明")
    if not re.search(r"20\d\d-\d\d-\d\d", markdown):
        problems.append(f"{name} 缺数据日期")
    if not any(term in markdown for term in ("来源", "快照", "账本", "规则")):
        problems.append(f"{name} 缺来源")
    return problems


def test_ranking_words_route_to_ranking_without_rendering(service):
    questions = (
        "收息池有哪些公司现在的价格很合适", "好公司池里哪些现在便宜", "好公司池哪些划算",
        "收息池里哪些低估", "好公司池里现在哪些值得买", "收息池哪些能买",
        "好公司池里价格合适的公司", "收息池离买点最近的公司", "银行池里哪些便宜",
        "A股有哪些值得投资的公司", "有什么好股票", "推荐几只股票",
    )
    for question in questions:
        assert _intent(service, question) == "ranking", question


def _ranking_blocks(markdown: str) -> list[list[tuple[str, list[tuple[str, float | None]]]]]:
    """把卡片拆成「区块」，每个区块内是按类型分组的连续段落。

    排行卡片有两个区块：候选买点、距买点线最近（问「现在有哪些候选买点」时
    还有银行部分）；区块之间组内顺序各自独立。
    """
    blocks: list[list[tuple[str, list[tuple[str, float | None]]]]] = []
    current: list[tuple[str, list[tuple[str, float | None]]]] | None = None
    group: list[tuple[str, float | None]] | None = None
    for line in markdown.splitlines():
        match = GROUP_RE.match(line)
        if match:
            if current is None:
                current = []
                blocks.append(current)
            group = []
            current.append((match.group("type"), group))
            continue
        item = ITEM_RE.match(line)
        if item and group is not None:
            distance = DISTANCE_RE.search(line)
            group.append((item.group("code"), float(distance.group(1)) if distance else None))
            continue
        if line.strip() and not line.startswith("-"):
            current = group = None
    return [block for block in blocks if block]


@pytest.mark.parametrize("question", [
    "现在有哪些候选买点", "好公司里谁离买点最近", "收息池里谁离买点最近", "银行池里谁离买点最近",
])
def test_ranking_is_grouped_by_type_and_sorted_inside_group(card, pool_sets, question):
    text = card(question).markdown
    assert not _card_contract("ranking", question, text), _card_contract("ranking", question, text)
    blocks = _ranking_blocks(text)
    assert blocks, f"{question} 没有按类型分组"
    for block in blocks:
        order = [TYPE_ORDER.index(company_type) for company_type, _items in block]
        assert order == sorted(order), f"{question} 分组顺序与施工单不一致"
        for company_type, items in block:
            assert items, f"{question} 的 {company_type} 分组没有条目"
            for code, _distance in items:
                assert classify(code, pool_sets) == company_type, (question, code, company_type)
            distances = [distance for _code, distance in items if distance is not None]
            assert distances == sorted(distances), f"{question} 的 {company_type} 组内没有按距买点线排序"


def test_ranking_cards_cover_every_shown_row_and_the_bank_section(card):
    overall = card("现在有哪些候选买点").markdown
    item_codes = {match.group("code") for line in overall.splitlines() if (match := ITEM_RE.match(line))}
    grouped_codes = {code for block in _ranking_blocks(overall) for _t, items in block for code, _d in items}
    assert item_codes == grouped_codes and "【银行池】" in overall
    assert "银行部分" in overall and "银行候选买点" in overall
    assert "入池不等于买入" in overall
    bank_lines = [line for line in overall.splitlines() if line.startswith("- 600036 招商银行")]
    assert bank_lines and all(BANK_VALUATION_REVIEW_NOTE in line for line in bank_lines)
    bank_card_text = card("银行池里谁离买点最近").markdown
    for word in ("银行池", "候选买点", "距买点线", BANK_VALUATION_REVIEW_NOTE):
        assert word in bank_card_text, word


# --- 类型先行 ---------------------------------------------------------------
def test_type_meaning_table_matches_construction_order():
    assert TYPE_ORDER == (TYPE_QUALITY, TYPE_QUALITY_INCOME, TYPE_INCOME, TYPE_BANK, TYPE_OUTSIDE)
    assert TYPE_MEANINGS[TYPE_QUALITY].startswith("过去十年持续高回报")
    assert "利润稳、分红稳" in TYPE_MEANINGS[TYPE_QUALITY_INCOME]
    assert TYPE_MEANINGS[TYPE_INCOME].startswith("利润稳、分红稳")
    assert (TYPE_MEANINGS[TYPE_BANK], TYPE_MEANINGS[TYPE_OUTSIDE].startswith("不在任何池")) == ("按银行专用标准", True)
    assert MOAT_HINT == "系统不判断护城河是否仍然存在，请自行研究其生意"
    assert type_line(TYPE_BANK) == f"类型：{TYPE_BANK}｜按银行专用标准"
    assert hint_line() == f"提示：{MOAT_HINT}。"
    assert ordered_types([TYPE_INCOME, TYPE_BANK, TYPE_QUALITY]) == [TYPE_QUALITY, TYPE_INCOME, TYPE_BANK]


def test_five_types_classified_from_approved_pool_lists(pool_sets):
    quality, income, bank = pool_sets["quality"], pool_sets["income"], pool_sets["bank"]
    quality_only, income_only = sorted(quality - income - bank), sorted(income - quality - bank)
    both = sorted(quality & income - bank)
    assert quality_only and income_only and both
    assert classify(quality_only[0], pool_sets) == TYPE_QUALITY
    assert classify(income_only[0], pool_sets) == TYPE_INCOME
    assert classify(both[0], pool_sets) == TYPE_QUALITY_INCOME
    assert classify("600036", pool_sets) == TYPE_BANK
    # 平安银行是银行但不在银行池；比亚迪不在任何池 → 池外
    assert (classify("000001", pool_sets), classify("002594", pool_sets)) == (TYPE_OUTSIDE, TYPE_OUTSIDE)


@pytest.mark.parametrize(("name", "expected_type"), [
    ("贵州茅台", TYPE_QUALITY_INCOME), ("招商银行", TYPE_BANK),
    ("平安银行", TYPE_OUTSIDE), ("比亚迪", TYPE_OUTSIDE),
])
def test_stock_and_bank_cards_start_with_type(card, name, expected_type):
    result = card(f"{name}怎么样")
    assert result.intent.name in ("stock", "bank"), (name, result.intent.name)
    lines = result.markdown.splitlines()
    assert lines[0].startswith(f"类型：{expected_type}｜"), (name, lines[0])
    assert lines[1] == hint_line(), (name, lines[1])
    assert lines[2] == ""
    assert any(line.startswith("**结论：") for line in lines), name
    assert result.data["company_type"] == expected_type
    assert result.markdown.count(f"提示：{MOAT_HINT}") == 1


def test_non_stock_cards_keep_conclusion_first(card):
    for question in ("沪深300 现在什么位置", "恒生科技", "好公司池有哪些",
                     "数据是哪天的", "茅台以前的结论"):
        text = card(question).markdown
        first = text.splitlines()[0]
        if question in ("沪深300 现在什么位置", "恒生科技"):
            assert first.startswith("估值位置："), question
        else:
            assert first.startswith("**结论："), question
        assert "类型：" not in text, question
        assert f"提示：{MOAT_HINT}" not in text, question
    assert card("510300 能买吗").markdown == ETF_REPLY
    assert "可问：好公司池里谁离买点最近" in card("好公司池有哪些").markdown
    assert "可问：稳定收息池里谁离买点最近" in card("收息池有哪些公司").markdown


def test_unknown_name_and_missing_subject_hints(card):
    for question in ("星河科技怎么样", "请问星河科技贵不贵", "查一下星河科技能买吗"):
        text = card(question).markdown
        assert "没找到叫『星河科技』的上市公司，请用证券简称或 6 位代码" in text, question
        assert text.splitlines()[0].startswith("**结论：无法判断**")
        assert "支持的问法" in text and "不构成投资建议" in text
    help_text = card("帮我看看").markdown
    assert "没找到叫" not in help_text and "支持的问法" in help_text
    assert "没有识别出问题里的标的或问法" in help_text


# --- 个股、银行、指数卡片 ---------------------------------------------------
def test_stock_card_structure_and_detail(card):
    default = card("茅台怎么样")
    lines = default.markdown.splitlines()
    assert lines[0].startswith("类型：好公司型＋收息型")
    assert lines[1].startswith("提示：系统不判断护城河")
    assert "**结论：等待**" in default.markdown
    assert FORMAL_LABEL in default.markdown
    for prefix in ("现价 ", "为什么：", "它是什么：", "局限：", "来源与日期："):
        assert any(line.startswith(prefix) for line in lines), prefix
    assert any("三档价值（元/股）" in line for line in lines)
    assert lines[-1] == "不构成投资建议。"
    detail = card("茅台怎么样", detail=True).markdown
    assert len(detail.splitlines()) > len(lines) and "【详情】" in detail
    assert detail.rstrip().endswith("不构成投资建议。")


def test_bank_card_metrics_and_outside_pool_wording(card):
    text = card("招商银行怎么样").markdown
    limit_note = "局限：净资产收益率仍在下滑；报表坏账可能低估；只能前向验证。"
    for label in ("市净率", "股息率", "净资产收益率", "不良率", "拨备覆盖率", "核心一级", limit_note,
                  f"提示：{BANK_VALUATION_REVIEW_NOTE}。"):
        assert label in text
    for term in set(BANNED_TERMS) | set(INTERNAL_TERMS):
        assert term not in text, term

    for question, ownership in (("平安银行怎么样", "民企"), ("宁波银行怎么样", "地方国企")):
        outside = card(question).markdown
        assert "**结论：无法判断**" in outside, question
        assert "是否在银行池：否" in outside, question
        for label in ("不良率", "拨备覆盖率", "核心一级", "所有制", "三档价值", "隐含长期回报率"):
            assert label in outside, (question, label)
        assert ownership in outside and "不在银行池" in outside and "只给价值数字" in outside, question
        for label in ("候选买点", "等待", "回避"):
            assert label not in outside, (question, label)
        for term in INTERNAL_TERMS + (BANK_VALUATION_REVIEW_NOTE,):
            assert term not in outside, (question, term)


def test_bank_pool_cards_match_policy_and_first_ledger_batch(card):
    ledger = [json.loads(line) for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(ledger) >= 110
    bank_codes = {"002839", "002966", "600036", "601009", "601166", "601288", "601328", "601398", "601658", "601939", "601998"}
    assert all(str(row["code"]).zfill(6) not in bank_codes for row in ledger[:99])
    bank_rows = ledger[99:110]
    assert len(bank_rows) == 11
    assert all(row.get("record_type", "formal") == "formal" and row.get("policy_version") == "bank-valuation-v2.1" for row in bank_rows)

    payload = json.loads((ROOT / "data" / "bank-pool" / "valuation-v2.1.json").read_text(encoding="utf-8"))
    expected = {item["code"]: item["conclusion"] for item in payload["banks"] if item["code"] in bank_codes}
    labels = {"candidate_buy_point": "候选买点", "wait": "等待", "avoid": "回避"}
    assert len(expected) == 11
    for item in payload["banks"]:
        if item["code"] in expected:
            assert f"**结论：{labels[expected[item['code']]]}**" in card(f"{item['name']}怎么样").markdown
    assert sum(1 for value in expected.values() if value == "candidate_buy_point") == 3


def test_index_cards_positions_bands_and_etf_reply(card):
    csi = card("沪深300 现在什么位置")
    assert csi.intent.name == "index"
    assert csi.data["conclusion"] == "undetermined"
    first = csi.markdown.splitlines()[0]
    assert first.startswith(f"估值位置：{csi.data['position']}（沪深300 滚动市盈率 ")
    assert f"{csi.data['pe']:,.2f}" in first
    assert f"近 5 年第 {csi.data['percentile']:.0f} 百分位）" in first
    for word in ("当前市盈率", "近 5 年百分位", "有效观测", "位置：", "不给买点", "不构成投资建议"):
        assert word in csi.markdown, word
    assert "中证指数有限公司官方历史行情" in csi.markdown
    for term in ("正式结论", "entry", "研究画像", "候选 A", "研究信号"):
        assert term not in csi.markdown, term

    hstech = card("恒生科技")
    assert hstech.markdown.splitlines()[0] == "估值位置：历史不足，暂不给位置"
    assert f"- 当前市盈率：{hstech.data['pe']:,.2f}（{hstech.data['pe_date']}）" in hstech.markdown
    assert "恒生指数有限公司官方指数单张（月度市盈率" in hstech.markdown and "正式结论" not in hstech.markdown
    assert hstech.data["percentile"] is None and hstech.data["position"] is None

    out_of_scope = card("创业板指")
    assert out_of_scope.intent.name == "out_of_scope"
    assert "不在本版已接入的研究范围" in out_of_scope.markdown

    for percentile, label in {0: "偏低", 19.9: "偏低", 20: "较低", 39.9: "较低", 40: "居中",
                              59.9: "居中", 60: "较高", 79.9: "较高", 80: "偏高", 100: "偏高"}.items():
        band = band_for(percentile)
        assert band is not None and band["label"] == label, percentile
        assert "目前估值处于近 5 年" in band["summary"]
    bands = json.loads((ROOT / "data" / "policies" / "index-position-bands-v1.json").read_text(encoding="utf-8"))
    assert bands["schema_version"] == "index-position-bands/1"
    assert [b["label"] for b in bands["bands"]] == ["偏低", "较低", "居中", "较高", "偏高"]


def test_byd_reason_text_is_explained_once(service, card):
    text = card("比亚迪怎么样").markdown
    assert text.count("未来五年预计自由现金流为负") == 1
    assert text.count("按最悲观的经营假设算出的每股价值为负") == 1
    assert text.count("三档价值：无") == 1
    for term in ("FCFF", "主模型", "机制默认", "终值连续性护栏"):
        assert term not in text
    for question in ("为什么比亚迪不是好公司", "比亚迪算不算好公司", "比亚迪是好公司吗"):
        result = card(question)
        assert result.intent.name == "membership", question
        assert result.target.code == "002594"
        assert "不在好公司池" in result.markdown and "成绩单" in result.markdown
        assert "未通过" in result.markdown and "三档价值" not in result.markdown
    # 不适用当前模型的行业要写清原因，不用内部术语
    insurance = card("中国平安").markdown
    assert "保险公司需要专门的估值方法" in insurance and "保险" in insurance
    assert "cyclical" not in insurance
    bridge = card("格力电器现在能买吗").markdown
    assert "经营现金流" in bridge and "partial" not in bridge


def test_cycle_labels(card):
    assert "周期属性 非周期" in card("茅台怎么样").markdown
    assert "非金融企业" not in card("茅台怎么样").markdown
    assert "周期属性 明显周期" in card("中国神华怎么样").markdown
    assert "周期属性 非周期（保险）" in card("中国平安").markdown


def test_reason_codes_all_have_plain_explanations(card):
    questions = ("贵州茅台怎么样", "华荣股份怎么样", "杰克科技怎么样", "长江电力怎么样", "云南白药怎么样",
                 "招商银行怎么样", "平安银行怎么样", "比亚迪怎么样", "京东方A怎么样")
    codes = {code for question in questions for code in (card(question).data.get("reason_codes") or [])}
    missing = sorted(code for code in codes if code not in REASON_PLAIN)
    assert not missing, missing
    for code in codes:
        assert reason_plain(code) not in (None, "", code)


# --- 账本写入与自动更新 -----------------------------------------------------
def test_ledger_write_is_append_only_and_deduped(tmp_path):
    ledger = tmp_path / "equity.jsonl"
    service = AskService(allow_update=False, write_ledger=True, ledger_path=ledger,
                         use_live_quotes=False, analysis_date=date(2026, 11, 14))
    assert service.ask("茅台怎么样").data["ledger"]["status"] == "added"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert service.ask("茅台怎么样").data["ledger"]["status"] == "skipped"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    # 无法判断不写入
    service.ask("京东方A怎么样")
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_update_budget_and_trading_calendar():
    assert AskService(allow_update=True, write_ledger=False).update_timeout == 10.0
    assert [is_trading_day(datetime(2026, month, day).date()) for month, day in ((11, 14), (10, 1), (11, 13))] == [False, False, True]


def test_non_trading_day_and_completed_day_skip_network(monkeypatch, tmp_path):
    def unexpected(**kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("不应调用 update")

    monkeypatch.setattr(update, "run", unexpected)
    weekend = AskService(allow_update=True, write_ledger=False, use_live_quotes=False,
                         now=datetime(2026, 11, 14, 10, 0, tzinfo=TZ))
    started = time.monotonic()
    result = weekend.ask("茅台怎么样")
    assert time.monotonic() - started < 15
    assert "非交易日" in result.markdown and "数据截至" in result.markdown

    log = tmp_path / "update-log.jsonl"
    log.write_text(json.dumps({"run_at": "2026-11-13T18:30:00+08:00", "status": "ok", "steps": []}) + "\n",
                   encoding="utf-8")
    monkeypatch.setattr(update, "LOG", log)
    ready = AskService(allow_update=True, write_ledger=False, use_live_quotes=False,
                       now=datetime(2026, 11, 13, 16, 0, tzinfo=TZ))
    started = time.monotonic()
    text = ready.ask("茅台怎么样").markdown
    assert time.monotonic() - started < 15
    assert "自动更新失败" not in text
    assert re.search(r"20\d\d-\d\d-\d\d", text)


def test_update_timeout_returns_existing_data(monkeypatch):
    monkeypatch.setattr(update, "should_attempt", lambda now=None: True)
    monkeypatch.setattr(update, "run", lambda **kwargs: time.sleep(0.5) or {"status": "ok", "run_at": "2026-11-13T16:00:00+08:00", "steps": []})
    service = AskService(allow_update=True, write_ledger=False, use_live_quotes=False,
                         now=datetime(2026, 11, 13, 16, 0, tzinfo=TZ), update_timeout=0.2)
    started = time.monotonic()
    text = service.ask("茅台怎么样").markdown
    assert time.monotonic() - started < 15
    assert "本次未能更新" in text and "数据截至" in text


def test_claude_md_and_cli_contract():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 100
    for needle in ("./ask", "原样", "SKILL.md", "不得用自身知识", "先原样贴出系统卡片",
                   "Claude 质疑（非系统结论）", "不构成投资建议", "--detail"):
        assert needle in text, needle
    for word in ("好公司池", "收息池", "银行池", "指数", "ETF"):
        assert word in text, word

    wrapper = ROOT / "ask"
    assert wrapper.exists() and wrapper.stat().st_mode & 0o111
    run = subprocess.run([sys.executable, "-m", "engine.app", "--no-update", "--json", "数据是哪天的"],
                         cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["intent"]["intent"] == "status"
    assert "行情" in payload["markdown"]


def test_help_lists_supported_questions(card):
    text = card("今天天气怎么样").markdown
    assert "支持的问法" in text
    for item in SUPPORTED_QUESTIONS[:3]:
        assert item.split("：")[0] in text



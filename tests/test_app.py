"""问答与页面测试：意图与问题集、类型与卡片结构、排行分组、银行/指数卡片、
账本写入与自动更新、银行估值 v2.1、本地页面接口与页面/命令行一致。

卡片价格固定用批量快照（analysis_date=2026-11-14），页面用同一引擎的实时行情；
真实账本由 conftest 守护，页面提问的写入只到临时账本。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest

from engine.app.bank_cards import bank_indicator, bank_inputs, bank_ownership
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
from engine.app.formatting import (
    AVOID_REVIEW_NOTE,
    BANK_VALUATION_REVIEW_NOTE,
    ETF_REPLY,
)
from engine.app.index_bands import band_for
from engine.app.intent import SUPPORTED_QUESTIONS
from engine.app.plain import BANNED_TERMS, REASON_PLAIN, reason_plain
from engine.app.server import DEFAULT_PORT, HOST, STATIC_DIR, create_server, start_in_thread
from engine.app.service import AskService
from engine.app.web import WebApp
from engine.data import daily_update as update, launchd
from engine.data.trading_calendar import is_trading_day
from engine.ledger import paths as ledger_paths
from engine.pools.tables import read_table

ROOT = Path(__file__).resolve().parent.parent
QUESTIONS = ROOT / "data" / "ask" / "questions.json"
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


# --- 夹具：整个文件共用一个问答服务（232 家口径，重建一次约 1 秒） ---------
@pytest.fixture(scope="module")
def service() -> AskService:
    return AskService(
        allow_update=False, write_ledger=False, use_live_quotes=False,
        analysis_date=date(2026, 11, 14),
    )


@pytest.fixture(scope="module")
def question_set() -> list[dict]:
    return json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]


@pytest.fixture(scope="module")
def pool_sets() -> dict[str, set[str]]:
    sets = {}
    for name, path in REPORTS.items():
        payload = json.loads(path.read_text(encoding="utf-8"))
        sets[name] = {str(row["code"]).zfill(6) for row in payload["in_pool"]}
    return sets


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


def _intent(service: AskService, question: str) -> str:
    return service._intent(question, service.target_index.match(question)).name


@pytest.fixture(scope="module")
def question_cards(service, question_set, card) -> dict[str, object]:
    """问题集里除排行外的卡片：意图都不贵，只有卡片文字需要真的算一次。"""
    return {
        item["id"]: card(item["question"])
        for item in question_set
        if _intent(service, item["question"]) != "ranking"
    }


# --- 意图与问题集 -----------------------------------------------------------
def test_question_set_is_complete_and_covers_every_intent(question_set):
    assert len(question_set) >= 40
    counts: dict[str, int] = {}
    for item in question_set:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    assert len(counts) >= 10
    minimums = {"单只个股": 3, "银行": 3, "指数": 3, "ETF": 3, "池名单": 3, "是否在池": 3,
                "排行": 3, "历史": 3, "状态": 3, "范围外/歧义": 3}
    for category, minimum in minimums.items():
        assert counts.get(category, 0) >= minimum, category


def test_every_question_card_matches_its_expectation(service, question_set, question_cards):
    problems: list[str] = []
    for item in question_set:
        expect = item["expect"]
        intent = _intent(service, item["question"])
        if intent != expect["intent"]:
            problems.append(f"{item['id']} 意图 {intent} ≠ {expect['intent']}")
        if intent == "ranking":
            continue  # 排行卡片在下面按池抽查
        result = question_cards[item["id"]]
        markdown = result.markdown
        code = result.target.code if result.target else None
        if expect.get("code") and code != expect["code"]:
            problems.append(f"{item['id']} 代码 {code} ≠ {expect['code']}")
        if expect.get("conclusion") and result.data.get("conclusion") != expect["conclusion"]:
            problems.append(f"{item['id']} 结论 {result.data.get('conclusion')}")
        for needle in expect.get("contains") or []:
            if needle not in markdown:
                problems.append(f"{item['id']} 缺 {needle!r}")
        if expect.get("label") and expect["label"] not in markdown:
            problems.append(f"{item['id']} 缺标签 {expect['label']!r}")
        problems += _card_contract(intent, item["id"], markdown)
    assert not problems, "\n".join(problems)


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


def test_reason_codes_all_have_plain_explanations(question_cards, card):
    codes = {code for result in question_cards.values() for code in (result.data.get("reason_codes") or [])}
    codes.update(card("比亚迪怎么样").data.get("reason_codes") or [])  # 覆盖两种终值护栏口径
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


def test_question_set_data_and_help_cover_supported_questions(card, question_set):
    text = card("今天天气怎么样").markdown
    assert "支持的问法" in text
    for item in SUPPORTED_QUESTIONS[:3]:
        assert item.split("：")[0] in text
    data = json.loads((ROOT / "data" / "ask" / "acceptance.json").read_text(encoding="utf-8"))
    assert data["all_passed"] is True
    assert data["question_count"] == len(question_set) >= 40
    assert data["question_passed"] == data["question_count"]
    sections = data["sections"]
    assert (len(sections["stocks"]), len(sections["indices"]), len(sections["banks"]), len(sections["etfs"])) == (30, 4, 2, 3)


# --- 银行估值 v2.1（公式、政策、历史位置） ---------------------------------
def _bank_v2_fixture():
    from engine.valuation.bank import BankValuationInputs, load_policy, value_bank
    from engine.valuation.policy import load_policy as load_equity_policy
    from engine.valuation.macro import load_macro_series

    policy = load_policy()
    equity_policy = load_equity_policy("data/policies/equity-policy-v1.1.json")
    macro = load_macro_series(Path(equity_policy.node("discount_rate.risk_free")["series_file"]))
    rows = {row["code"]: row for row in read_table(Path("data/bank-pool/valuation-v2/inputs.csv.gz"))}
    pool_codes = {"600036", "601398", "601166"}
    inputs = {code: BankValuationInputs.from_row(rows[code], in_bank_pool=code in pool_codes)
              for code in ("600036", "601398", "601166")}
    return policy, equity_policy, macro, inputs, value_bank


@pytest.mark.parametrize(("code", "roe", "decline_to", "optimistic", "bvps", "conclusion", "binding"), [
    ("600036", 0.1344, 0.0982, (0.1449 + 0.1622 + 0.1344) / 3, 46.867733, "candidate_buy_point", "pessimistic_value"),
    ("601166", 0.0915, 0.0445, (0.1064 + 0.0989 + 0.0915) / 3, 40.20864, "wait", None),
])
def test_bank_hand_calculation_with_roe_decline(code, roe, decline_to, optimistic, bvps, conclusion, binding):
    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs[code], policy, equity_policy, macro)
    assert abs(out["roe"]["base"] - roe) < 1e-12
    assert abs(out["decline_extrapolated"] - decline_to) < 1e-12
    assert abs(out["roe"]["pessimistic"] - decline_to) < 1e-12
    assert abs(out["roe"]["optimistic"] - optimistic) < 1e-12
    k = out["risk_free"] + out["equity_risk_premium"] + 0.02
    expected = {
        "pessimistic": bvps * (decline_to - 0.015) / (k - 0.015),
        "base": bvps * (roe - 0.02) / (k - 0.02),
        "optimistic": bvps * (optimistic - 0.025) / (k - 0.025),
    }
    for name, value in expected.items():
        assert abs(out["values"][name] - value) < 0.02, name
    assert out["conclusion"] == conclusion
    if binding:
        assert out["binding_condition"] == binding


def test_bank_implicit_return_and_card_line(monkeypatch):
    from engine.data import quotes

    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs["600036"], policy, equity_policy, macro)
    expected = 0.02 + (0.1344 - 0.02) / (42.93 / 46.867733)
    assert abs(out["implicit_return"] - expected) < 1e-12
    assert abs(out["implicit_return_vs_k"] - (expected - out["cost_of_equity"])) < 1e-12
    # 固定 2026-11-13 收盘价，避免每日行情推进改变卡片回归数字
    monkeypatch.setattr(quotes, "latest_snapshot", lambda: {
        "price_date": "2026-11-13",
        "rows": [{"code": "600036", "name": "招商银行", "price": 42.93,
                  "price_date": "2026-11-13", "previous_close": 42.80}],
    })
    text = AskService(allow_update=False, write_ledger=False).ask("招商银行怎么样").markdown
    assert "隐含长期回报率：约 14.5%" in text
    assert "描述性，不参与结论" in text


def test_bank_policy_is_approved_and_every_parameter_has_basis():
    policy = json.loads((ROOT / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    assert policy["status"] == "approved" and policy["approved"] is True
    approval = policy["approval"]
    assert (approval["approved_at"], approval["next_review"]) == ("2026-11-14", "2027-05-31")
    assert "决策④" in approval["decision"] and policy["known_gaps"] and policy["remediation"]
    for name, node in policy["parameters"].items():
        assert "basis" in node, name
    parameters = policy["parameters"]
    assert parameters["roe_base"]["mode"] == "min_latest_3y_5y"
    assert parameters["roe_pessimistic"]["mode"] == "min5y_deduction_or_decline_extrapolation"
    assert parameters["roe_optimistic"]["mode"] == "3y_avg"
    assert parameters["implicit_return"]["growth"] == 0.02 and policy["method"]["formula"]


def test_bank_history_position_uses_same_source(card):
    manifest = json.loads((ROOT / "data" / "bank-pool" / "valuation-v2" / "manifest.json").read_text(encoding="utf-8"))
    assert any("value_analysis" in source for source in manifest["sources"])
    assert any("dividend" in source for source in manifest["sources"]) and "同源" in manifest["tables"][1]["definition_note"]
    inputs = read_table(ROOT / "data" / "bank-pool" / "valuation-v2" / "inputs.csv.gz")
    ok = [row for row in inputs if row["history_status"] == "ok"]
    assert ok and all(int(float(row["history_months"])) >= 60 and row["history_start"] and row["history_end"] for row in ok)
    text = card("招商银行怎么样").markdown
    for word in ("市净率处于近 10 年", "股息率处于", "东方财富市场市净率", "未做换算"):
        assert word in text, word
    assert "不足 5 年" in card("兰州银行怎么样").markdown


def test_all_in_scope_banks_have_indicator_and_ownership(service):
    checked = 0
    for code, row in bank_inputs(service).items():
        if str(row.get("in_scope")) != "True":
            continue
        checked += 1
        indicator = bank_indicator(service, code)
        for key in ("npl_ratio", "provision_coverage", "core_tier1_ratio"):
            assert indicator.get(key) not in (None, ""), (code, key)
        assert bank_ownership(service, code), code
    assert checked > 0


# --- 允许的输出变化：复核提示与定时任务实际状态 ----------------------------
def test_review_notes_and_launchd_status(card):
    bank = card("招商银行怎么样").markdown
    assert f"提示：{BANK_VALUATION_REVIEW_NOTE}。" in bank
    for question in ("平安银行怎么样", "兰州银行怎么样"):
        assert BANK_VALUATION_REVIEW_NOTE not in card(question).markdown
    overview = card("现在有哪些候选买点").markdown
    bank_lines = [line for line in overview.splitlines() if line.startswith("- 600036 招商银行")]
    assert bank_lines and all(BANK_VALUATION_REVIEW_NOTE in line for line in bank_lines)

    avoid = card("杰克科技怎么样").markdown
    assert "**结论：回避**" in avoid
    assert f"提示：{AVOID_REVIEW_NOTE}。" in avoid
    for question in ("贵州茅台怎么样", "招商银行怎么样"):
        assert AVOID_REVIEW_NOTE not in card(question).markdown

    status = card("数据状态").markdown
    assert "每日定时任务需股东手动安装一次" not in status
    state = launchd.check_launchd(ROOT)["status"]  # 按本机实际安装状态显示
    expected = {"ok": "已安装且路径正确", "missing": "未安装", "mismatch": "路径不对", "invalid": "路径不对"}[state]
    assert f"每日定时任务：{expected}" in status


# --- 本地页面 ---------------------------------------------------------------
def _request(url: str, *, method: str = "GET", payload: dict | None = None, timeout: int = 180):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"content-type": "application/json"} if body else {}
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.headers.get("Content-Type") or "", response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type") or "", exc.read().decode("utf-8")


def get_json(url: str):
    status, _ctype, body = _request(url)
    return status, json.loads(body) if body else {}


def post_json(url: str, payload: dict):
    status, _ctype, body = _request(url, method="POST", payload=payload)
    return status, json.loads(body) if body else {}


def get_text(url: str):
    return _request(url)


def _api(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


@pytest.fixture(scope="module")
def web():
    app = WebApp(allow_update=False, analysis_date=date(2026, 11, 14), write_ledger=False)
    server, url, _thread = start_in_thread(app)
    try:
        yield {"app": app, "server": server, "url": url}
    finally:
        server.shutdown()
        server.server_close()


def _ledger_rows() -> list[dict]:
    return [json.loads(line) for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_web_entrypoint_defaults_and_non_loopback_refused(web):
    path = ROOT / "web"
    assert path.is_file() and os.access(path, os.X_OK)
    assert "engine.app.server" in path.read_text(encoding="utf-8")
    assert HOST == "127.0.0.1" and DEFAULT_PORT == 8765
    with pytest.raises(ValueError):
        create_server(web["app"], host="0.0.0.0", port=0)


def test_server_listens_on_loopback_only(web):
    host, port = web["server"].server_address[0], web["server"].server_address[1]
    assert host == "127.0.0.1"
    assert web["url"] == f"http://127.0.0.1:{port}/"
    status, payload = get_json(_api(web["url"], "api/health"))
    assert (status, payload) == (200, {"status": "ok", "host": "127.0.0.1"})


def test_web_command_starts_and_prints_local_url():
    """`./web` 一条命令启动：打印本机地址、只监听 127.0.0.1、无需其它参数。"""
    venv_python = ROOT / ".venv" / "bin" / "python"
    args = ["--no-browser", "--no-update", "--port", "0"]
    command = [str(ROOT / "web")] + args if venv_python.exists() else [sys.executable, "-m", "engine.app.server"] + args
    env = os.environ.copy()
    env.setdefault("INVESTMENT_SYSTEM_TODAY", "2026-11-14")
    process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    holder: dict[str, str] = {}
    reader = threading.Thread(target=lambda: holder.update(line=process.stdout.readline() if process.stdout else ""),
                              daemon=True)
    reader.start()
    reader.join(60)
    try:
        assert not reader.is_alive(), "启动超时（./web 没有打印地址）"
        line = holder.get("line", "")
        match = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
        assert match, f"没有打印本机地址：{line!r}"
        status, payload = get_json(f"http://127.0.0.1:{match.group(1)}/api/health")
        assert (status, payload["host"]) == (200, "127.0.0.1")
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
            process.wait(timeout=15)


def test_page_has_six_sections_assets_and_no_external_resources(web):
    status, ctype, body = get_text(web["url"])
    assert status == 200 and "text/html" in ctype
    for label in ("提问", "买点总览", "三个池", "指数", "账本", "数据状态"):
        assert label in body
    for panel in ("ask", "overview", "pools", "indices", "ledger", "status"):
        assert f'id="panel-{panel}"' in body
    for element in ('id="pool-search"', 'id="pool-industry"', 'id="pool-ownership"', 'id="pool-cycle"',
                    'id="overview-pool"', 'id="overview-industry"', 'id="overview-ownership"',
                    'id="ledger-input"', 'id="modal"'):
        assert element in body, element
    assert "http://" not in body and "https://" not in body
    expected_types = {"app.js": "javascript", "style.css": "text/css"}
    for name, content_type in expected_types.items():
        status, ctype, asset = get_text(_api(web["url"], f"static/{name}"))
        assert status == 200 and content_type in ctype and asset
        assert "http://" not in asset and "https://" not in asset
    script = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    for token in ("pool-search", "data-key", "data-code", "ledger-companies", "/api/recompute", "/api/company"):
        assert token in script, token
    for label in ("买点线", "合理价", "现价/合理价", "距买点线", "按已批准规则估出的每股价值，含假设，不是精确值；",
                  "买点线 = 合理价打折后与悲观价值取低者。", "data-sort=", "overviewSortHeader(", "price_over_fair_value"):
        assert label in script, label


def test_overview_payload_groups_by_type_and_carries_filters(web):
    status, payload = get_json(_api(web["url"], "api/overview"))
    assert status == 200
    rows, types = payload["rows"], payload["types"]
    assert rows and types == [item for item in TYPE_ORDER if item in types]
    assert {"好公司型", "好公司型＋收息型", "收息型", "银行池"} <= set(types)
    for row in rows:
        assert re.fullmatch(r"\d{6}", row["code"])
        assert row["conclusion"] in ("candidate_buy_point", "wait", "avoid")
        assert row["conclusion_label"]
        assert "industry" in row and "ownership" in row and "cycle" in row
        assert row["type"] in TYPE_ORDER
        assert "fair_value" in row and "price_over_fair_value" in row
    assert [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    assert payload["data_date"] and payload["card_markdown"].splitlines()[0].startswith("**结论：")


def test_overview_fair_value_equals_latest_formal_conclusion(web):
    status, payload = get_json(_api(web["url"], "api/overview"))
    assert status == 200
    latest: dict[str, dict] = {}
    for record in _ledger_rows():
        latest[str(record.get("code")).zfill(6)] = record
    for row in payload["rows"]:
        record = latest.get(row["code"])
        expected = None
        if record is not None and record.get("record_type") != "reversal" \
                and record.get("conclusion") in ("candidate_buy_point", "wait", "avoid"):
            expected = (record.get("values") or {}).get("base")
        assert row["fair_value"] == expected, row["code"]
        if expected is None or row["price"] is None:
            assert row["price_over_fair_value"] is None, row["code"]
        else:
            assert row["price_over_fair_value"] == pytest.approx(row["price"] / expected * 100.0), row["code"]
    # 没有正式结论时，合理价与现价/合理价都留空
    blank = web["app"]._overview_row(
        {"code": "600486", "name": "扬农化工", "price": 10.0, "entry": None,
         "distance": None, "conclusion": "undetermined"},
        fair_value=None,
    )
    assert blank["fair_value"] is None and blank["price_over_fair_value"] is None


def test_pools_payload_matches_reports_and_has_columns(web):
    status, payload = get_json(_api(web["url"], "api/pools"))
    assert status == 200
    expected_counts = {name: len(json.loads(path.read_text(encoding="utf-8"))["in_pool"]) for name, path in REPORTS.items()}
    for key in ("quality", "income", "bank"):
        pool = payload["pools"][key]
        assert pool["count"] == expected_counts[key]
        assert len(pool["rows"]) == pool["count"]
        assert pool["columns"]
        labels = {metric["label"] for row in pool["rows"] for metric in row["metrics"]}
        for column in pool["columns"]:
            assert column in labels
        for row in pool["rows"]:
            assert re.fullmatch(r"\d{6}", row["code"])
            assert row["name"] and row["industry"] and row["ownership"] and row["cycle"]
            assert set(row) >= {"code", "name", "industry", "ownership", "cycle", "metrics"}
    bank_labels = {metric["label"] for row in payload["pools"]["bank"]["rows"] for metric in row["metrics"]}
    assert {"不良率", "拨备覆盖率", "核心一级"} <= bank_labels


def test_company_endpoint_returns_card_and_scorecard(web):
    reference = web["app"].service
    status, payload = get_json(_api(web["url"], "api/company?code=002594&pool=quality"))
    assert status == 200 and payload["ok"] is True
    assert payload["company_type"] == "池外"
    assert payload["card"]["markdown"] == reference.ask("比亚迪怎么样").markdown
    assert payload["scorecard"]["markdown"] == reference.ask("比亚迪在不在好公司池", detail=True).markdown
    assert payload["scorecard"]["in_pool"] is False
    assert "不在好公司池" in payload["scorecard"]["markdown"]
    assert "成绩单" in payload["scorecard"]["markdown"]

    status, in_pool = get_json(_api(web["url"], "api/company?code=600519&pool=quality"))
    assert status == 200 and in_pool["company_type"] == "好公司型＋收息型"
    assert in_pool["scorecard"]["in_pool"] is True
    assert in_pool["scorecard"]["markdown"] == reference.ask("贵州茅台在不在好公司池", detail=True).markdown


def test_indices_payload_has_four_rows_and_position_columns(web):
    status, payload = get_json(_api(web["url"], "api/indices"))
    assert status == 200
    assert [item["name"] for item in payload["indices"]] == ["沪深300", "中证500", "中证1000", "恒生科技"]
    for item in payload["indices"][:3]:
        assert item["status"] == "ok" and item["pe"] > 0
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", item["pe_date"])
        assert 0 <= item["percentile"] <= 100
        assert item["position"] in ("偏低", "较低", "居中", "较高", "偏高")
        assert "中证指数有限公司" in item["source"] and "trend" not in item
    hstech = payload["indices"][3]
    assert hstech["status"] == "insufficient"
    assert hstech["percentile"] is None and hstech["position"] is None
    assert "恒生指数有限公司" in hstech["source"]
    assert "只做估值位置" in payload["note"]


def test_ledger_endpoint_lists_and_filters_with_reversals(web):
    status, payload = get_json(_api(web["url"], "api/ledger"))
    assert status == 200 and payload["total"] >= 110
    assert payload["returned"] == payload["total"] and payload["companies"]

    status, filtered = get_json(_api(web["url"], "api/ledger?q=600486"))
    assert status == 200 and filtered["returned"] >= 2
    assert all(row["code"] == "600486" for row in filtered["rows"])
    reversals = [row for row in filtered["rows"] if row["record_type"] == "reversal"]
    assert reversals and all(row["conclusion_label"] == "无法判断（改判）" for row in reversals)

    status, by_name = get_json(_api(web["url"], "api/ledger?q=" + quote("贵州茅台")))
    assert status == 200 and by_name["returned"] >= 1
    assert all(row["name"] == "贵州茅台" for row in by_name["rows"])


def test_status_endpoint_reports_data_date_update_and_reviews(web):
    status, payload = get_json(_api(web["url"], "api/status"))
    assert status == 200
    data = payload["status"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["quote_date"])
    assert data["equity_policy"]["policy_id"] == "equity-policy-v1.1"
    assert data["equity_policy"]["approved_at"] == "2026-11-12"
    assert data["pool_rules"]["next_review_date"] == "2027-11-13"
    assert data["bank_valuation"]["review_date"] == "2027-05-31"
    assert payload["next_review_date"] == "2027-05-31"
    assert data["update"]["run_at"]


def test_page_answers_match_the_engine_and_expand_detail(web):
    service = web["app"].service
    for question in ("贵州茅台怎么样", "招商银行怎么样", "沪深300 现在什么位置", "好公司池有哪些",
                     "恒生科技", "510300 能买吗"):
        status, payload = post_json(_api(web["url"], "api/ask"), {"question": question})
        expected = service.ask(question)
        assert status == 200, question
        assert payload["markdown"] == expected.markdown, question
        assert payload["intent"]["intent"] == expected.intent.name, question
    status, payload = post_json(_api(web["url"], "api/ask"), {"question": "贵州茅台怎么样", "detail": True})
    assert status == 200 and payload["detail"] is True
    assert "【详情】" in payload["markdown"]
    assert payload["markdown"].rstrip().endswith("不构成投资建议。")


@pytest.mark.parametrize("question", ("贵州茅台怎么样", "现在有哪些候选买点"))
def test_page_cards_match_cli_output(web, question):
    status, payload = post_json(_api(web["url"], "api/ask"), {"question": question})
    assert status == 200
    run = subprocess.run([sys.executable, "-m", "engine.app", "--no-update", question],
                         cwd=ROOT, capture_output=True, text=True, timeout=180)
    assert run.returncode == 0, run.stderr[-400:]
    assert payload["markdown"] == run.stdout.rstrip("\n"), question


def test_page_ask_writes_ledger_like_ask_and_skips_repeat():
    app = WebApp(allow_update=False, analysis_date=date(2026, 11, 14), write_ledger=True)
    server, url, _thread = start_in_thread(app)
    try:
        real_before = ledger_paths.ledger_hashes()
        status, first = post_json(_api(url, "api/ask"), {"question": "贵州茅台怎么样"})
        status2, second = post_json(_api(url, "api/ask"), {"question": "贵州茅台怎么样"})
        assert (status, status2) == (200, 200)
        assert first["data"]["ledger"]["status"] in ("added", "skipped")
        assert second["data"]["ledger"]["status"] == "skipped"
        assert ledger_paths.ledger_hashes() == real_before

        ledger = ledger_paths.ledger_dir() / "equity-conclusions.jsonl"
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        matching = [row for row in rows
                    if str(row.get("code")) == "600519" and row.get("analysis_date") == "2026-11-14"]
        assert matching, "页面提问没有写账本"
        assert len({row["snapshot_id"] for row in matching}) == len(matching)
        record = matching[-1]
        assert record["policy_version"] == "equity-policy-v1.1"
        assert record["snapshot_id"] and record["values"]["base"]
        trace = record.get("trace") or {}
        assert trace.get("policy", {}).get("sha256")
        assert trace.get("quote", {}).get("price_date") == record["price_date"]
    finally:
        server.shutdown()
        server.server_close()


def test_recompute_button_matches_cli_and_reports_unknown(web):
    rows = _ledger_rows()
    record = next((row for row in rows if row.get("trace")), None) or rows[0]
    status, payload = post_json(_api(web["url"], "api/recompute"), {"record_id": record["record_id"]})
    assert status == 200
    run = subprocess.run([sys.executable, "-m", "engine.app", "--recompute", record["record_id"]],
                         cwd=ROOT, capture_output=True, text=True, timeout=240)
    assert run.returncode in (0, 1, 2), run.stderr[-400:]
    assert json.loads(run.stdout) == payload
    assert payload["status"] in ("consistent", "inconsistent", "not_recomputable")

    reversal = next((row for row in rows if row.get("record_type") == "reversal"), None)
    if reversal is not None:
        status, payload = post_json(_api(web["url"], "api/recompute"), {"record_id": reversal["record_id"]})
        assert status == 200 and payload["status"] == "not_recomputable"
    status, payload = post_json(_api(web["url"], "api/recompute"), {"record_id": "concl-doesnotexist"})
    assert status == 200 and payload["status"] == "not_found"


def test_banned_terms_absent_from_cards_static_assets_and_list(web, question_cards, question_set):
    problems = []
    for item in question_set:
        if item["id"] not in question_cards:
            continue
        text = question_cards[item["id"]].markdown
        for term in tuple(BANNED_TERMS) + FORBIDDEN:
            if term in text:
                problems.append(f"{item['id']} 出现 {term!r}")
    assert not problems, "\n".join(problems)
    for name in ("index.html", "app.js", "style.css"):
        text = (STATIC_DIR / name).read_text(encoding="utf-8")
        for word in FORBIDDEN:
            assert word not in text, (name, word)
    for question in ("招商银行怎么样", "平安银行怎么样", "星河科技怎么样"):
        status, payload = post_json(_api(web["url"], "api/ask"), {"question": question})
        assert status == 200
        for word in FORBIDDEN:
            assert word not in payload["markdown"], (question, word)


def test_bad_requests_are_rejected(web):
    status, payload = post_json(_api(web["url"], "api/ask"), {"question": ""})
    assert status == 400 and payload["error"]
    assert get_json(_api(web["url"], "api/company"))[0] == 400
    status, _payload = get_json(_api(web["url"], "api/not-exist"))
    assert status == 404

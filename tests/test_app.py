"""问答卡片测试：意图分派、类型标注、排行分组、个股/银行/范围外卡片、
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
from engine.app.bank_cards import BANK_PENDING_CONCLUSION
from engine.app.formatting import AVOID_REVIEW_NOTE, BANK_VALUATION_REVIEW_NOTE
from engine.app.intent import INDEX_ETF_REMOVED, SUPPORTED_QUESTIONS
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
ITEM_RE = re.compile(r"^- (?P<code>\d{6}) .+：现价(?!.*市净率)")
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
    prefix = "类型：" if intent in ("stock", "bank") else "**结论："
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
    "现在有哪些候选买点", "好公司里谁离买点最近", "收息池里谁离买点最近",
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


BANK_V22_HIDDEN = (
    "调整后每股净资产", "正常化净资产收益率", "三档价值", "敏感度（基准价值）",
    "市场在赌什么", "按现价隐含回报", "拨备缺口", "距买点线",
)


def _assert_no_v22_bank_numbers(text: str) -> None:
    """银行卡片只许出现报表事实：v2.2 的价值、买点线、敏感度、正常化 ROE、拨备缺口都不许有。"""
    for term in BANK_V22_HIDDEN:
        assert term not in text, term
    assert not re.search(r"买点线 \d", text)


def test_ranking_cards_cover_every_shown_row_and_the_bank_section(card):
    overall = card("现在有哪些候选买点").markdown
    item_codes = {match.group("code") for line in overall.splitlines() if (match := ITEM_RE.match(line))}
    grouped_codes = {code for block in _ranking_blocks(overall) for _t, items in block for code, _d in items}
    assert item_codes == grouped_codes
    assert f"银行部分（银行专用估值）：{BANK_PENDING_CONCLUSION}" in overall
    # 银行行只许有报表事实，不许出现 v2.2 数字。
    bank_lines = [
        line for line in overall.splitlines()
        if line.startswith("- ") and "市净率" in line and "不良率" in line
    ]
    assert len(bank_lines) == 3
    for line in bank_lines:
        _assert_no_v22_bank_numbers(line)
        assert "拨备覆盖率" in line and "核心一级" in line and "股息率" in line
    assert "入池不等于买入" in overall
    bank_card_text = card("银行池里谁离买点最近").markdown
    for word in ("银行池", BANK_PENDING_CONCLUSION, "报表事实", "市净率", "不良率"):
        assert word in bank_card_text, word
    _assert_no_v22_bank_numbers(bank_card_text)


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
    for question in ("好公司池有哪些", "数据是哪天的", "茅台以前的结论",
                     "沪深300 现在什么位置", "510300 能买吗"):
        text = card(question).markdown
        first = text.splitlines()[0]
        assert first.startswith("**结论："), question
        assert "类型：" not in text, question
        assert f"提示：{MOAT_HINT}" not in text, question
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
    limit_note = "局限：关注类：暂无结构化数据；报表坏账可能低估；只能前向验证。"
    for label in ("市净率", "股息率", "净资产收益率", "不良率", "拨备覆盖率", "核心一级", limit_note,
                  BANK_PENDING_CONCLUSION, "报表事实"):
        assert label in text
    # 银行池卡片上重复的旧临时提示已删（T11d），只留「银行估值重做中」与政策说明。
    assert f"提示：{BANK_VALUATION_REVIEW_NOTE}。" not in text
    _assert_no_v22_bank_numbers(text)
    for word in ("已批准", "起用"):
        assert word not in text, word
    for term in set(BANNED_TERMS) | set(INTERNAL_TERMS):
        assert term not in text, term

    for question, ownership in (("平安银行怎么样", "民企"), ("宁波银行怎么样", "地方国企")):
        outside = card(question).markdown
        assert BANK_PENDING_CONCLUSION in outside, question
        assert "是否在银行池：否" in outside, question
        for label in ("不良率", "拨备覆盖率", "核心一级", "所有制", "报表事实"):
            assert label in outside, (question, label)
        assert ownership in outside and "池外" in outside, question
        _assert_no_v22_bank_numbers(outside)
        for label in ("候选买点", "等待", "回避"):
            assert label not in outside, (question, label)
        for term in INTERNAL_TERMS + (BANK_VALUATION_REVIEW_NOTE,):
            assert term not in outside, (question, term)


# --- 反向估值「市场在赌什么」（只展示，不改结论） ---------------------------
def test_cap_years_hand_computed_and_boundaries():
    """手算核对 CAP 公式；四种边界：超过上限、零增长价值、回报不高于成本、缺数或无新投入。"""
    from engine.valuation.reverse import cap_years

    normal = cap_years(
        earnings=100.0, cost_of_equity=0.10, roe=0.20, investment=50.0, market_cap=2000.0
    )
    assert normal.status == "computed"
    assert normal.zero_growth_value == pytest.approx(1000.0)
    assert normal.years == pytest.approx(22.0)  # (2000−1000) × 0.1 × 1.1 ÷ (50 × 0.1)

    over = cap_years(
        earnings=100.0, cost_of_equity=0.10, roe=0.20, investment=50.0, market_cap=10000.0
    )
    assert over.status == "over_cap" and over.years == pytest.approx(198.0)

    below = cap_years(
        earnings=100.0, cost_of_equity=0.10, roe=0.20, investment=50.0, market_cap=900.0
    )
    assert below.status == "below_zero_growth" and below.years is None

    weak = cap_years(
        earnings=100.0, cost_of_equity=0.10, roe=0.08, investment=50.0, market_cap=2000.0
    )
    assert weak.status == "roe_not_above_cost" and weak.years is None

    no_investment = cap_years(
        earnings=100.0, cost_of_equity=0.10, roe=0.20, investment=0.0, market_cap=2000.0
    )
    assert no_investment.status == "not_computed"
    missing = cap_years(
        earnings=None, cost_of_equity=0.10, roe=0.20, investment=50.0, market_cap=2000.0
    )
    assert missing.status == "not_computed"


def test_stock_card_market_bet_line_and_pool_streak(card):
    inside = card("茅台怎么样").markdown
    assert "市场在赌什么：按现价，相当于假设公司还能保持约 " in inside
    assert "（近 10 年平均 ROE " in inside and "，股权成本 " in inside
    assert "它已连续 10 年 ROE ≥ 15%" in inside  # 好公司池：池子已有的连续达标年数
    outside = card("比亚迪怎么样").markdown
    assert "（池外公司，没有连续达标记录）" in outside  # 池外不写「— 年」
    assert "它已连续" not in outside
    boundary = card("京东方A怎么样").markdown
    assert "市场在赌什么：近 10 年回报不高于股权成本，增长不创造价值，不计算。" in boundary
    detail = card("茅台怎么样", detail=True).markdown
    for label in ("隐含竞争优势期 N＝", "零增长价值 E/k＝", "连续 ROE ≥ 15% 的年数：10 年"):
        assert label in detail, label


def test_market_bet_line_sits_right_below_conclusion(card):
    lines = card("贵州茅台怎么样").markdown.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("**结论："))
    assert lines[index + 1].startswith("市场在赌什么：")
    assert "结论" not in lines[index + 1].replace("市场在赌什么", "")


def test_bank_card_hides_v22_numbers_and_market_bet(card):
    """银行估值重做中：卡片与 --detail 都不出现 v2.2 数字，也不出现「市场在赌什么」。"""
    for question in ("招商银行怎么样", "平安银行怎么样"):
        text = card(question).markdown
        assert "市场在赌什么" not in text, question
        _assert_no_v22_bank_numbers(text)
    detail = card("招商银行怎么样", detail=True).markdown
    assert "【详情】" in detail and "总股本" in detail and "归母净资产" in detail
    assert "近 3 年派息率" in detail
    _assert_no_v22_bank_numbers(detail)


def test_bank_ranking_card_lists_report_facts_only(card):
    """银行池排行不再排行：只列 11 家报表事实，不出现 v2.2 数字。"""
    text = card("银行池里谁离买点最近").markdown
    assert f"**结论：{BANK_PENDING_CONCLUSION}**" in text
    fact_lines = [line for line in text.splitlines() if "市净率" in line and "不良率" in line]
    assert len(fact_lines) == 11
    _assert_no_v22_bank_numbers(text)


def test_bank_without_valuation_inputs_gets_one_sentence(service):
    from engine.app import stock_cards

    card = stock_cards.stock_card(
        service, service.target_index.match("招商银行"), bank_without_inputs=True
    )
    assert "市场在赌什么：暂无银行估值输入，不给价值数字。" in card["markdown"]


def test_market_bet_does_not_touch_conclusion_or_ledger_record(service):
    """反推只读：正式结论、三档价值与要写账本的记录都不变。"""
    from engine.app import stock_cards

    result = stock_cards.evaluate_stock(service, "600519", write_ledger=False)
    record_before = json.dumps(result["record"], sort_keys=True, default=str)
    block_before = json.dumps(result["block"], sort_keys=True, default=str)
    stock_cards.market_bet(service, result)
    assert json.dumps(result["record"], sort_keys=True, default=str) == record_before
    assert json.dumps(result["block"], sort_keys=True, default=str) == block_before
    assert result["block"]["conclusion"] == "wait"


def test_bank_pool_cards_match_policy_and_first_ledger_batch(card):
    ledger = [json.loads(line) for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(ledger) >= 110
    bank_codes = {"002839", "002966", "600036", "601009", "601166", "601288", "601328", "601398", "601658", "601939", "601998"}
    assert all(str(row["code"]).zfill(6) not in bank_codes for row in ledger[:99])
    bank_rows = ledger[99:110]
    assert len(bank_rows) == 11
    # v2.1 历史记录保留、不改写；新政策只影响新写入的记录。
    assert all(row.get("record_type", "formal") == "formal" and row.get("policy_version") == "bank-valuation-v2.1" for row in bank_rows)

    payload = json.loads((ROOT / "data" / "bank-pool" / "report.json").read_text(encoding="utf-8"))
    for item in payload["in_pool"]:
        code, name = str(item["code"]).zfill(6), item["name"]
        text = card(f"{name}怎么样").markdown
        conclusion = card(f"{name}怎么样").data.get("conclusion")
        # 政策未批准（草案）：池内 11 家一律不给价值与结论，只展示报表事实。
        assert conclusion == "undetermined", (code, conclusion)
        assert f"**结论：{BANK_PENDING_CONCLUSION}**" in text, (code, text[:80])
        assert "报表事实" in text and "市净率" in text
        _assert_no_v22_bank_numbers(text)
        for word in ("已批准", "起用"):
            assert word not in text, (code, word)


def test_index_and_etf_questions_get_one_scope_sentence(card):
    for question, name in (
        ("沪深300 现在什么位置", "沪深300"),
        ("中证500 贵不贵", "中证500"),
        ("中证1000 什么位置", "中证1000"),
        ("恒生科技", "恒生科技指数"),
        ("510300 能买吗", "沪深300ETF华泰柏瑞"),
    ):
        result = card(question)
        assert result.intent.name == "out_of_scope", question
        assert result.markdown.splitlines()[0].startswith("**结论：无法判断**"), question
        assert f"标的：{name}（" in result.markdown, question
        assert f"原因：{INDEX_ETF_REMOVED}" in result.markdown, question
        assert "本版覆盖：境内 A 股个股（池内与池外）；不做指数与 ETF。" in result.markdown
        for term in ("估值位置", "百分位", "估值序列", "跟踪的指数"):
            assert term not in result.markdown, (question, term)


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



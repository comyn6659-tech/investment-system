"""问答卡片测试：意图分派、类型标注、排行分组、个股/银行/范围外卡片、
账本写入与自动更新、候选/回避临时提示。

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
from engine.app.formatting import AVOID_NOT_SELL_NOTE, CANDIDATE_REVIEW_NOTE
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
FORMAL_LABEL = "待审查结论（政策 equity-policy-v2.0，待独立审查）"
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
    limit = 45 if intent == "ranking" else 25
    if len(lines) > limit:
        problems.append(f"{name} 超过 {limit} 行")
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


def _section_lines(markdown: str, prefix: str) -> list[str]:
    """取以 prefix 开头的段落下连续的「- 」条目行。"""
    lines = markdown.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(prefix)), None)
    if start is None:
        return []
    items: list[str] = []
    for line in lines[start + 1:]:
        if not line.startswith("- "):
            break
        items.append(line)
    return items


def _distance_of(line: str) -> float:
    match = DISTANCE_RE.search(line)
    return float(match.group(1)) if match else 0.0


@pytest.mark.parametrize("question", [
    "现在有哪些候选买点", "好公司里谁离买点最近", "收息池里谁离买点最近",
])
def test_ranking_closest_block_is_grouped_and_sorted(card, pool_sets, question):
    """「距买点线最近」一段仍按类型分组、组内按距买点线升序。"""
    text = card(question).markdown
    assert not _card_contract("ranking", question, text), _card_contract("ranking", question, text)
    marker = "距买点线最近（尚未到买点）："
    assert marker in text, question
    blocks = _ranking_blocks(text[text.index(marker):])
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


def test_ranking_candidate_order_discount_mark_and_counts(card):
    """候选买点：非临界在前（深折扣标口径排其后），临界另列最后；标题写实际家数。"""
    text = card("现在有哪些候选买点").markdown
    title = text.splitlines()[0]
    match = re.search(r"共 (\d+) 家，列 (\d+) 家", title)
    assert match, title
    non_critical = _section_lines(text, "候选买点（非临界")
    critical = _section_lines(text, "候选买点（临界")
    assert len(non_critical) + len(critical) == int(match.group(2))
    assert int(match.group(1)) >= int(match.group(2))
    assert all("｜临界：" not in line for line in non_critical)
    assert all("｜临界：" in line for line in critical)
    deep_started = False
    for line in non_critical:
        deep = "折扣异常深，先查数据口径" in line
        if deep:
            assert _distance_of(line) <= -30.0, line
            deep_started = True
        else:
            assert not deep_started, f"深折扣应排在非临界之后：{line}"
            assert _distance_of(line) > -30.0, line
    # 临界里的结论变化原因按敏感度或距离书写。
    for line in critical:
        reason = line.split("｜临界：", 1)[1]
        assert "资金成本" in reason or "竞争优势期" in reason or "距买点线" in reason or "距乐观价值" in reason
    assert "银行部分（银行专用估值）" in text
    assert re.search(
        r"来源与日期：财务：\d{4} 年报(＋\d{4} 三季报)?（东方财富）｜"
        r"行情 腾讯财经 \d{4}-\d{2}-\d{2}；政策 ", text), "总览底部与个股卡片同一写法"
    assert "东方财富批量快照" not in text
    assert "入池不等于买入" in text
    assert text.splitlines()[1] == CANDIDATE_REVIEW_NOTE


def test_ranking_bank_card_sections_and_note(card):
    """银行排行：标题家数写实；候选分段与个股同一套规则；临时提示在第一行下面。"""
    text = card("银行池里谁离买点最近").markdown
    lines = text.splitlines()
    assert lines[1] == CANDIDATE_REVIEW_NOTE
    assert "银行池" in lines[0]
    non_critical = _section_lines(text, "候选买点（非临界")
    critical = _section_lines(text, "候选买点（临界")
    if non_critical or critical:
        match = re.search(r"共 (\d+) 家，列 (\d+) 家", lines[0])
        assert match and len(non_critical) + len(critical) == int(match.group(2))
        for line in non_critical + critical:
            assert "现价" in line and "买点线" in line and "距买点线" in line
    else:
        assert "当前没有候选买点" in lines[0]
    for word in ("银行估值重做中", "报表事实"):
        assert word not in text, word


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
    """正式结论的个股卡片：两层价值、买点线说明与两组敏感度都要在同一张卡上。"""
    default = card("杰克科技怎么样")
    lines = default.markdown.splitlines()
    assert lines[0].startswith("类型：好公司型")
    assert lines[1].startswith("提示：系统不判断护城河")
    assert "**结论：回避**" in default.markdown
    assert FORMAL_LABEL in default.markdown
    assert AVOID_NOT_SELL_NOTE in default.markdown
    for prefix in ("现价 ", "两层价值（元/股）：", "买点线 ", "为什么：", "它是什么：", "局限：",
                   "来源与日期："):
        assert any(line.startswith(prefix) for line in lines), prefix
    assert re.search(
        r"来源与日期：财务：\d{4} 年报(＋\d{4} 三季报)?（东方财富）｜"
        r"行情 腾讯财经 \d{4}-\d{2}-\d{2}；政策 ", default.markdown), "财务与行情各写各的日期"
    assert "财务截至" not in default.markdown
    assert any("盈利能力价值" in line and "增长价值" in line and "合理价（基准）" in line
               and "乐观" in line for line in lines)
    assert any("＝盈利能力价值 ＋ 一半增长价值" in line for line in lines)
    assert sum("敏感度（合理价）" in line for line in lines) == 2
    assert any("资金成本" in line and "pp" in line for line in lines)
    assert any("竞争优势期" in line and "年" in line for line in lines)
    assert lines[-1] == "不构成投资建议。"
    detail = card("杰克科技怎么样", detail=True).markdown
    assert len(detail.splitlines()) > len(lines) and "【详情】" in detail
    assert "两层价值用到的数" in detail and "正常经营利润" in detail
    assert detail.rstrip().endswith("不构成投资建议。")
    minority_detail = card("华特达因怎么样", detail=True).markdown
    assert "合并股权价值（基准档）" in minority_detail
    assert "归母净利润 ÷ 净利润 ＝ 52.0%" in minority_detail
    assert "账面少数股东权益 14.90 亿元 只作参考" in minority_detail


def test_undetermined_stock_card_explains_why_and_hides_numbers(card):
    text = card("上峰材料怎么样").markdown
    assert "**结论：无法判断**" in text
    assert "强周期行业（水泥），系统不对周期股定价" in text
    assert "这条路线资料不齐" not in text
    assert "两层价值：无（本次不给研究数字）" in text
    assert "增长价值" not in text


def test_bank_card_metrics_and_outside_pool_wording(card):
    text = card("招商银行怎么样").markdown
    for label in ("市净率", "股息率", "净资产收益率", "不良率", "拨备覆盖率", "核心一级",
                  "三档价值", "买点线", "正常化", "敏感度"):
        assert label in text, label
    assert "**结论：" in text and "银行专用估值政策 v2.3" in text
    assert "市场在赌什么" in text and "只做对照，不参与结论" in text
    assert "三档价值（包括买点线＝悲观价值）都直接受资金成本 k 影响" in text
    assert "银行估值复核中" not in text
    # 银行卡片按 T11f 会写「正常化/悲观 ROE」，ROE 这一项对银行行是允许的。
    for term in (set(BANNED_TERMS) | set(INTERNAL_TERMS)) - {"ROE"}:
        assert term not in text, term

    for question, ownership in (("平安银行怎么样", "民企"), ("宁波银行怎么样", "地方国企")):
        outside = card(question).markdown
        assert "未通过入池筛选，数字不构成买点" in outside, question
        assert "是否在银行池：否" in outside, question
        for label in ("不良率", "拨备覆盖率", "核心一级", "所有制", "三档价值", "悲观价值"):
            assert label in outside, (question, label)
        # 池外银行只写「悲观价值」，不出现买点线。
        assert "买点线" not in outside and "距买点线" not in outside, question
        outside_detail = card(question, detail=True).markdown
        assert "买点线" not in outside_detail and "距买点线" not in outside_detail, question
        assert ownership in outside and "池外" in outside, question
        # 池外不给正式结论，也不写「候选买点」标签。
        assert "**结论：无法判断**" in outside, question
        _assert_outside_bank_no_conclusion(outside, question)


def _assert_outside_bank_no_conclusion(text: str, question: str) -> None:
    for label in ("**结论：候选买点**", "**结论：等待**", "**结论：回避**", "候选买点（现价不高于买点线"):
        assert label not in text, (question, label)


# --- 反向估值「市场在赌什么」（只展示，不改结论） ---------------------------
def _reverse_record(**overrides) -> dict:
    """合成一条正式个股记录：NOPAT 100、股本 10、无现金无负债，EPV＝100/股。"""
    record = {
        "price": 100.0,
        "base_year": 2025,
        "two_layer": {
            "wacc": 0.10, "terminal_growth": 0.02, "normalized_nopat": 100.0,
            "roic_start": 0.20, "growth_start": 0.03, "competitive_years": 10,
            "bridge": {
                "shares": 10.0, "available_cash": 0.0, "debt": 0.0,
                "parent_profit_share": 1.0, "minority_equity": 0.0,
            },
        },
    }
    record.update(overrides)
    return record


def test_reverse_uses_formal_model_and_hand_checked_boundaries():
    """v1.3：用正式模型反解 N；边界为「没为增长付钱」「增长不创造价值」「60 年也解释不了」「缺数」。"""
    from engine.valuation.reverse import MAX_YEARS, equity_reverse, qualified_years
    from engine.valuation.two_layer import value_chain

    # EPV＝100 元/股；现价不高于它 → 市场没有为增长付钱。
    below = equity_reverse(_reverse_record(price=100.0), None, in_pool=False, roe_threshold=None)
    assert below.status == "below_zero_growth" and below.value_zero == pytest.approx(100.0)

    # 正常反解：得到的 N 满足「N 年时值≈现价、N−1 年时值<现价」，与正式模型同一条公式。
    normal = equity_reverse(_reverse_record(price=110.0), None, in_pool=False, roe_threshold=None)
    assert normal.status == "computed" and normal.years is not None
    assert 1 <= normal.years <= MAX_YEARS

    def per_share(years: int) -> float:
        chain = value_chain(
            100.0, wacc=0.10, roic0=0.20, growth0=0.03, years=years, terminal_growth=0.02,
        )
        return chain.enterprise_value / 10.0

    assert per_share(normal.years) >= 110.0 - 1e-9
    assert per_share(normal.years - 1) < 110.0

    weak = equity_reverse(
        _reverse_record(price=500.0, two_layer={
            **_reverse_record()["two_layer"], "roic_start": 0.08,
        }),
        None, in_pool=False, roe_threshold=None,
    )
    assert weak.status == "roe_not_above_cost"

    far = equity_reverse(_reverse_record(price=130.0), None, in_pool=False, roe_threshold=None)
    assert far.status == "over_model" and far.value_at_max is not None

    missing = _reverse_record()
    del missing["two_layer"]["wacc"]
    assert equity_reverse(missing, None, in_pool=False, roe_threshold=None).status == "not_computed"

    rows = ((2023, 0.10), (2024, 0.20), (2025, 0.25))
    assert qualified_years(rows, 0.15) == 2


def test_stock_card_market_bet_line_and_pool_streak(card):
    inside = card("美亚光电怎么样").markdown
    assert "市场在赌什么：按现价，相当于假设公司还能保持约 " in inside
    assert "（当前按 10 年算；近 10 年平均 ROE " in inside and "，股权成本 " in inside
    assert "它已连续 10 年 ROE ≥ 15%" in inside  # 好公司池：池子已有的连续达标年数
    detail = card("美亚光电怎么样", detail=True).markdown
    for label in ("反解竞争优势期", "不含增长的盈利能力价值", "连续 ROE ≥ 15% 的年数：10 年"):
        assert label in detail, label


def test_market_bet_line_variants_use_plain_wording():
    """① 到不了现价换新话术；③ 收息池不写「已连续 N 年 ROE ≥ 15%」。"""
    from engine.app.stock_cards import _market_bet_line
    from engine.valuation.reverse import ImpliedCap

    computed = ImpliedCap(status="computed", years=8, current_years=10, average_roe=0.18,
                          wacc=0.079, qualified_years=10)
    assert "它已连续 10 年 ROE ≥ 15%" in _market_bet_line(computed)
    income = ImpliedCap(status="computed", years=8, current_years=5, average_roe=0.10,
                        wacc=0.079, qualified_years=None)
    income_line = _market_bet_line(income, income_pool=True)
    assert "已连续" not in income_line and "池外" not in income_line
    outside = ImpliedCap(status="computed", years=8, current_years=0, average_roe=None,
                         wacc=0.079, qualified_years=None)
    assert "（池外公司，没有连续达标记录）" in _market_bet_line(outside)
    over = ImpliedCap(status="over_model", value_at_max=50.0)
    over_line = _market_bet_line(over)
    assert "即使竞争优势期拉到 60 年也到不了现价" in over_line
    assert "现价高于模型能解释的范围" not in over_line
    assert "模型假设利润停在现在的水平" in over_line


def test_market_bet_line_sits_right_below_conclusion_note(card):
    """结论行下面是临时提示（回避/候选），再下面是「市场在赌什么」。"""
    lines = card("华特达因怎么样").markdown.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("**结论："))
    assert lines[index + 1] == AVOID_NOT_SELL_NOTE
    assert lines[index + 2].startswith("临界：")
    assert lines[index + 3].startswith("市场在赌什么：")
    assert "结论" not in lines[index + 3].replace("市场在赌什么", "")


def test_candidate_cards_carry_review_note(card):
    """1.01 修补期间：候选卡片的结论行下面一行是临时提示。"""
    lines = card("国药股份怎么样").markdown.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("**结论：候选买点**"))
    assert lines[index + 1] == CANDIDATE_REVIEW_NOTE
    for question in ("招商银行怎么样", "贵州茅台怎么样"):
        assert CANDIDATE_REVIEW_NOTE not in card(question).markdown, question


def test_conclusion_note_covers_candidate_and_avoid_only():
    """临时提示只给候选与回避两种结论；等待、无法判断不加。"""
    from engine.app.formatting import conclusion_note

    assert conclusion_note("candidate_buy_point") == CANDIDATE_REVIEW_NOTE
    assert conclusion_note("avoid") == AVOID_NOT_SELL_NOTE
    assert conclusion_note("wait") is None and conclusion_note("undetermined") is None


def test_bank_card_shows_v22_numbers_and_market_bet(card):
    """v2.2 生效：银行卡片与 --detail 都给三档价值、悲观价值、敏感度与「市场在赌什么」。"""
    for question in ("招商银行怎么样", "平安银行怎么样"):
        text = card(question).markdown
        assert "市场在赌什么" in text and "三档价值" in text, question
        assert "悲观价值" in text and "敏感度（基准价值）" in text, question
    # 池内写买点线；池外只写悲观价值。
    assert "买点线" in card("招商银行怎么样").markdown
    assert "买点线" not in card("平安银行怎么样").markdown
    detail = card("招商银行怎么样", detail=True).markdown
    assert "【详情】" in detail and "总股本" in detail and "归母净资产" in detail
    assert "普通股每股净资产 B" in detail and "市场隐含资金成本" in detail
    assert "近 3 年派息率" in detail


def test_bank_ranking_card_ranks_formal_conclusions(card):
    """银行池排行按现价距买点线排序，只列有正式结论的银行。"""
    text = card("银行池里谁离买点最近").markdown
    assert "**结论：银行池" in text
    assert "候选买点" in text or "没有候选买点" in text
    assert "距买点线" in text
    assert "银行估值重做中" not in text and "报表事实" not in text


def test_bank_without_valuation_inputs_gets_one_sentence(service):
    from engine.app import stock_cards

    card = stock_cards.stock_card(
        service, service.target_index.match("招商银行"), bank_without_inputs=True
    )
    assert "市场在赌什么：暂无银行估值输入，不给价值数字。" in card["markdown"]


def test_market_bet_does_not_touch_conclusion_or_ledger_record(service):
    """反推只读：正式结论、三档价值与要写账本的记录都不变。"""
    from engine.app import stock_cards

    result = stock_cards.evaluate_stock(service, "600519")
    record_before = json.dumps(result["record"], sort_keys=True, default=str)
    block_before = json.dumps(result["block"], sort_keys=True, default=str)
    stock_cards.market_bet(service, result)
    assert json.dumps(result["record"], sort_keys=True, default=str) == record_before
    assert json.dumps(result["block"], sort_keys=True, default=str) == block_before


def test_bank_pool_cards_match_policy_and_first_ledger_batch(card):
    ledger = [json.loads(line) for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(ledger) >= 110
    bank_codes = {"002839", "002966", "600036", "601009", "601166", "601288", "601328", "601398", "601658", "601939", "601998"}
    assert all(str(row["code"]).zfill(6) not in bank_codes for row in ledger[:99])
    bank_rows = ledger[99:110]
    assert len(bank_rows) == 11
    # v2.1/v2.2 历史记录保留、不改写；新政策（待审查）不写账本。
    assert all(row.get("record_type", "formal") == "formal" for row in bank_rows)

    payload = json.loads((ROOT / "data" / "bank-pool" / "report.json").read_text(encoding="utf-8"))
    for item in payload["in_pool"]:
        code, name = str(item["code"]).zfill(6), item["name"]
        text = card(f"{name}怎么样").markdown
        conclusion = card(f"{name}怎么样").data.get("conclusion")
        # v2.3 待审查：池内银行照常算结论（候选买点/等待/回避），附三档价值，卡片标待审查。
        assert conclusion in ("candidate_buy_point", "wait", "avoid"), (code, conclusion)
        assert "**结论：" in text and "三档价值" in text, (code, text[:80])
        assert "银行专用估值政策 v2.3" in text and "待审查" in text, code
        assert "银行估值重做中" not in text, code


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


def test_undetermined_reason_text_is_explained_once(service, card):
    text = card("长江电力怎么样").markdown
    assert text.count("**结论：无法判断**") == 1
    assert text.count("两层价值：无") == 1
    assert "有息负债相对经营利润偏高" in text
    assert "这家公司不是按通用方法选中的" not in text
    for term in ("FCFF", "主模型", "机制默认", "终值连续性护栏", "NOPAT", "ROIC", "EPV"):
        assert term not in text
    for question in ("为什么比亚迪不是好公司", "比亚迪算不算好公司", "比亚迪是好公司吗"):
        result = card(question)
        assert result.intent.name == "membership", question
        assert result.target.code == "002594"
        assert "不在好公司池" in result.markdown and "成绩单" in result.markdown
        assert "未通过" in result.markdown and "两层价值" not in result.markdown
    # 不适用当前模型的行业要写清原因，不用内部术语
    insurance = card("中国平安").markdown
    assert "保险公司需要专门的估值方法" in insurance and "保险" in insurance
    assert "cyclical" not in insurance
    bridge = card("格力电器现在能买吗").markdown
    assert "**结论：候选买点**" in bridge and "partial" not in bridge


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
def test_ask_never_writes_ledger(tmp_path):
    """v1.3 §5：./ask 不再写正式账本，只有每日更新写；卡片数据里也没有账本写入结果。"""
    ledger = tmp_path / "equity.jsonl"
    service = AskService(allow_update=False, ledger_path=ledger,
                         use_live_quotes=False, analysis_date=date(2026, 11, 14))
    payload = service.ask("杰克科技怎么样").data
    assert "ledger" not in payload
    assert not ledger.exists()
    service.ask("京东方A怎么样")
    assert not ledger.exists()


def test_update_budget_and_trading_calendar():
    assert AskService(allow_update=True).update_timeout == 10.0
    assert [is_trading_day(datetime(2026, month, day).date()) for month, day in ((11, 14), (10, 1), (11, 13))] == [False, False, True]


def test_non_trading_day_and_completed_day_skip_network(monkeypatch, tmp_path):
    def unexpected(**kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("不应调用 update")

    monkeypatch.setattr(update, "run", unexpected)
    weekend = AskService(allow_update=True, use_live_quotes=False,
                         now=datetime(2026, 11, 14, 10, 0, tzinfo=TZ))
    started = time.monotonic()
    result = weekend.ask("茅台怎么样")
    assert time.monotonic() - started < 15
    assert "非交易日" in result.markdown and "数据截至" in result.markdown

    log = tmp_path / "update-log.jsonl"
    log.write_text(json.dumps({"run_at": "2026-11-13T18:30:00+08:00", "status": "ok", "steps": []}) + "\n",
                   encoding="utf-8")
    monkeypatch.setattr(update, "LOG", log)
    ready = AskService(allow_update=True, use_live_quotes=False,
                       now=datetime(2026, 11, 13, 16, 0, tzinfo=TZ))
    started = time.monotonic()
    text = ready.ask("茅台怎么样").markdown
    assert time.monotonic() - started < 15
    assert "自动更新失败" not in text
    assert re.search(r"20\d\d-\d\d-\d\d", text)


def test_update_timeout_returns_existing_data(monkeypatch):
    monkeypatch.setattr(update, "should_attempt", lambda now=None: True)
    monkeypatch.setattr(update, "run", lambda **kwargs: time.sleep(0.5) or {"status": "ok", "run_at": "2026-11-13T16:00:00+08:00", "steps": []})
    service = AskService(allow_update=True, use_live_quotes=False,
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




# --- 只读逐家报告 -----------------------------------------------------------
def test_equity_report_line_lists_two_layer_numbers_and_reason(service):
    from engine.app.update_reports import equity_report_line
    from engine.app import stock_cards

    formal = stock_cards.evaluate_stock(service, "603337")
    line = equity_report_line({"code": "603337", "name": formal["name"],
                               "pools": formal["pools"], "record": formal["record"]})
    for token in ("603337", "：现价 ", "｜评级 ", "｜状态 ", "｜盈利能力价值 ", "｜买点线 ",
                  "｜合理价 ", "｜乐观 ", "｜增长占买点线 ", "｜结论 回避"):
        assert token in line, (token, line)
    undetermined = stock_cards.evaluate_stock(service, "600900")
    tail = equity_report_line({"code": "600900", "name": undetermined["name"],
                               "pools": undetermined["pools"], "record": undetermined["record"]})
    assert "｜结论 无法判断（" in tail and "）" in tail
    assert "有息负债相对经营利润偏高" in tail


# --- `./update --check` 的政策文件自检 ---------------------------------------
def test_update_check_covers_policy_files_and_pending_review():
    """--check 覆盖当前政策文件：个股 v2.0、银行 v2.3（待审查）、三池与监测政策（已批准）。"""
    from engine.app.update_cli import policy_problems

    facts, problems = policy_problems()
    assert problems == []
    assert facts["equity-policy-v2.0.json"]["policy_id"] == "equity-policy-v2.0"
    assert facts["bank-valuation-v2.3.json"]["policy_id"] == "bank-valuation-v2.3"
    assert {item["policy_id"] for item in facts.values()} == {
        "equity-policy-v2.0", "bank-valuation-v2.3", "quality-pool-v1.2",
        "income-pool-v1", "bank-pool-v1", "pool-monitoring-v1",
    }
    pending = ("equity-policy-v2.0", "bank-valuation-v2.3")
    for item in facts.values():
        if item["policy_id"] in pending:
            assert item["status"] == "pending_review" and item["approved"] is False
        else:
            assert item["status"] == "approved" and item["approved"] is True

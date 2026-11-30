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
    assert "银行部分（市净率历史分位）" in text
    assert re.search(
        r"来源与日期：财务：\d{4} 年报(＋\d{4} 三季报)?（东方财富）｜"
        r"行情 腾讯财经 \d{4}-\d{2}-\d{2}；政策 ", text), "总览底部与个股卡片同一写法"
    assert "东方财富批量快照" not in text
    assert "入池不等于买入" in text
    assert text.splitlines()[1] == CANDIDATE_REVIEW_NOTE


def test_ranking_bank_card_sections_and_note(card):
    """银行排行：标题家数写实；候选全部列出，按市净率分位，不出现理论价。"""
    text = card("银行池里谁离买点最近").markdown
    lines = text.splitlines()
    assert lines[1] == CANDIDATE_REVIEW_NOTE
    assert "银行池" in lines[0]
    non_critical = _section_lines(text, "候选买点（")
    assert "候选买点（1 家" in text
    for line in non_critical:
        assert "现价" in line and "市净率" in line and "分位" in line
    assert "PB-ROE 理论价" not in text and "现价/理论价" not in text
    for word in ("银行估值重做中", "报表事实", "买点线", "三档"):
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
    for token in ("603337", "：现价 ", "（2026-11-12）", "｜评级 ", "｜正常经营利润 ",
                  "｜可用现金 ", "｜起始回报 ", "｜增长起点 ", "｜盈利能力价值 ", "｜买点线 ",
                  "｜合理价 ", "｜乐观 ", "｜临界 ", "｜结论 回避"):
        assert token in line, (token, line)
    undetermined = stock_cards.evaluate_stock(service, "600900")
    tail = equity_report_line({"code": "600900", "name": undetermined["name"],
                               "pools": undetermined["pools"], "record": undetermined["record"]})
    assert "｜结论 无法判断（" in tail and "）" in tail
    assert "有息负债相对经营利润偏高" in tail


# --- `./update --check` 的政策文件自检 ---------------------------------------
def test_update_check_covers_policy_files_and_pending_review():
    """--check 覆盖当前政策文件：个股 v2.0、银行 v3.0（待审查）、三池与监测政策（已批准）。"""
    from engine.app.update_cli import policy_problems

    facts, problems = policy_problems()
    assert problems == []
    assert facts["equity-policy-v2.0.json"]["policy_id"] == "equity-policy-v2.0"
    assert facts["bank-valuation-v3.0.json"]["policy_id"] == "bank-valuation-v3.0"
    assert {item["policy_id"] for item in facts.values()} == {
        "equity-policy-v2.0", "bank-valuation-v3.0", "quality-pool-v1.2",
        "income-pool-v1", "bank-pool-v1", "pool-monitoring-v1",
    }
    pending = ("equity-policy-v2.0", "bank-valuation-v3.0")
    for item in facts.values():
        if item["policy_id"] in pending:
            assert item["status"] == "pending_review" and item["approved"] is False
        else:
            assert item["status"] == "approved" and item["approved"] is True

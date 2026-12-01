"""卡片文字测试：反向估值「市场在赌什么」、银行 PB-ROE 卡片、指数/ETF 与原因码扫读。

意图识别、类型先行、账本写入、只读报告与 `--check` 仍在 tests/test_app.py。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from engine.app.company_type import TYPE_MEANINGS, TYPE_ORDER
from engine.app.formatting import CANDIDATE_REVIEW_NOTE, AVOID_NOT_SELL_NOTE
from engine.app.intent import INDEX_ETF_REMOVED
from engine.app.plain import BANNED_TERMS, REASON_PLAIN
from engine.app.service import AskService

ROOT = Path(__file__).resolve().parent.parent
EQUITY_LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"
FORMAL_LABEL = "正式结论（政策 equity-policy-v2.0，已批准）"
INTERNAL_TERMS = ("bank-check", "draft", "bank-pool", "equity-policy", "ROE", "研究画像", "entry", "exit")


def test_bank_card_metrics_and_outside_pool_wording(card):
    text = card("招商银行怎么样").markdown
    for label in ("市净率", "股息率", "净资产收益率", "不良率", "拨备覆盖率", "核心一级",
                  "市净率 0.92 倍，处于 2018-01 以来（106 个月）20.8% 分位",
                  "候选＝市净率处在自己 2018 年以来的低位，不等于便宜"):
        assert label in text, label
    assert "**结论：" in text and "银行专用估值政策 v3.0" in text
    assert "PB-ROE 理论价" not in text and "现价/理论价" not in text
    assert "银行估值复核中" not in text
    for banned in ("买点线", "三档", "悲观", "基准价值", "乐观价值", "资金成本 k"):
        assert banned not in text, banned
    for term in (set(BANNED_TERMS) | set(INTERNAL_TERMS)) - {"ROE"}:
        assert term not in text, term

    for question, ownership in (("平安银行怎么样", "民企"), ("宁波银行怎么样", "地方国企")):
        outside = card(question).markdown
        assert "**结论：无法判断**" in outside, question
        assert "池外，不给正式结论" in outside, question
        assert "是否在银行池：否" in outside, question
        for label in ("不良率", "拨备覆盖率", "核心一级", "所有制"):
            assert label in outside, (question, label)
        assert "PB-ROE 理论价" not in outside, question
        assert "买点线" not in outside and "三档" not in outside, question
        outside_detail = card(question, detail=True).markdown
        assert "买点线" not in outside_detail and "三档" not in outside_detail, question
        assert ownership in outside and "池外" in outside, question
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
    from engine.app.market_bet import market_bet_line
    from engine.valuation.reverse import ImpliedCap

    computed = ImpliedCap(status="computed", years=8, current_years=10, average_roe=0.18,
                          wacc=0.079, qualified_years=10)
    assert "它已连续 10 年 ROE ≥ 15%" in market_bet_line(computed)
    income = ImpliedCap(status="computed", years=8, current_years=5, average_roe=0.10,
                        wacc=0.079, qualified_years=None)
    income_line = market_bet_line(income, income_pool=True)
    assert "已连续" not in income_line and "池外" not in income_line
    outside = ImpliedCap(status="computed", years=8, current_years=0, average_roe=None,
                         wacc=0.079, qualified_years=None)
    assert "（池外公司，没有连续达标记录）" in market_bet_line(outside)
    over = ImpliedCap(status="over_model", value_at_max=50.0)
    over_line = market_bet_line(over)
    assert "即使竞争优势期拉到 60 年也到不了现价" in over_line
    assert "现价高于模型能解释的范围" not in over_line
    assert "模型假设利润停在现在的水平" in over_line


def test_market_bet_line_sits_right_below_conclusion_lines(card):
    """结论行下面是今年累计（所有公司）与临界行，再下面是「市场在赌什么」；批准后不再有临时提示。"""
    lines = card("华特达因怎么样").markdown.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("**结论："))
    assert lines[index + 1].startswith("今年累计（截至 ")
    assert lines[index + 2].startswith("临界：")
    assert lines[index + 3].startswith("市场在赌什么：")
    assert "结论" not in lines[index + 3].replace("市场在赌什么", "")
    assert AVOID_NOT_SELL_NOTE not in card("华特达因怎么样").markdown


def test_candidate_cards_have_no_review_note_after_approval(card):
    """批准后：候选卡片不再有临时提示；结论、今年累计、利润降幅行之后是市场在赌什么。"""
    lines = card("国药股份怎么样").markdown.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("**结论：候选买点**"))
    assert lines[index + 1].startswith("今年累计（截至 ")
    assert lines[index + 2].startswith("从卡片所用的经营利润 ")
    assert lines[index + 2].endswith("再降 40% 就变成 等待")
    assert lines[index + 3].startswith("市场在赌什么：")
    for question in ("国药股份怎么样", "招商银行怎么样", "贵州茅台怎么样"):
        assert CANDIDATE_REVIEW_NOTE not in card(question).markdown, question


def test_conclusion_note_covers_candidate_and_avoid_only():
    """临时提示只给候选与回避两种结论；等待、无法判断不加。"""
    from engine.app.formatting import conclusion_note

    assert conclusion_note("candidate_buy_point") == CANDIDATE_REVIEW_NOTE
    assert conclusion_note("avoid") == AVOID_NOT_SELL_NOTE
    assert conclusion_note("wait") is None and conclusion_note("undetermined") is None
    # 规则已批准：两句临时提示都不出现（与 使用说明 §3.4 一致）。
    for conclusion in ("candidate_buy_point", "avoid", "wait", "undetermined"):
        assert conclusion_note(conclusion, approved=True) is None


def test_bank_card_shows_v30_numbers_and_decision_rule(card):
    """v3.0 修订 1：首屏只写分位；理论价只在详情里作「按 ROE 推的参考倍数」。"""
    for question in ("招商银行怎么样", "平安银行怎么样"):
        text = card(question).markdown
        assert "PB-ROE 理论价" not in text and "合理市净率" not in text, question
        assert "分位只说明" in text and "比自己过去便宜" in text, question
    assert "市净率 0.92 倍，处于 2018-01 以来（106 个月）20.8% 分位" in card("招商银行怎么样").markdown
    detail = card("招商银行怎么样", detail=True).markdown
    assert "【详情】" in detail and "股本" in detail
    assert "按 ROE 推的参考倍数 1.94 倍（参考价 90.83 元，市场长期不认，不参与结论）" in detail
    assert "结论规则：候选 = 市净率分位 < 20%；回避 = 分位 > 80%；其余等待" in detail
    assert "临界项：" in detail


def test_bank_ranking_card_ranks_formal_conclusions(card):
    """银行池排行按市净率分位从低到高，只列有正式结论的银行。"""
    text = card("银行池里谁离买点最近").markdown
    assert "**结论：银行池" in text
    assert "候选买点" in text or "没有候选买点" in text
    assert "按市净率分位" in text and "PB-ROE 理论价" not in text
    assert "现价/理论价" not in text
    assert "银行估值重做中" not in text and "报表事实" not in text
    for banned in ("买点线", "三档", "悲观价值"):
        assert banned not in text, banned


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
    # v2.1/v2.2 历史记录保留、不改写；v3.0 于 2026-12-01 批准后由今晚的每日更新写起点记录。
    assert all(row.get("record_type", "formal") == "formal" for row in bank_rows)

    payload = json.loads((ROOT / "data" / "bank-pool" / "report.json").read_text(encoding="utf-8"))
    for item in payload["in_pool"]:
        code, name = str(item["code"]).zfill(6), item["name"]
        text = card(f"{name}怎么样").markdown
        conclusion = card(f"{name}怎么样").data.get("conclusion")
        # v3.0 修订 1 已批准：池内银行照常算结论（候选买点/等待/回避），首屏只写分位，卡片标已批准。
        assert conclusion in ("candidate_buy_point", "wait", "avoid"), (code, conclusion)
        assert "**结论：" in text and "PB-ROE 理论价" not in text, (code, text[:80])
        assert re.search(r"市净率 [\d.]+ 倍，处于 20\d{2}-\d{2} 以来（\d+ 个月）", text), code
        assert "银行专用估值政策 v3.0" in text and "已批准" in text, code
        assert "待审查" not in text and "修补中" not in text, code
        assert "银行估值重做中" not in text, code
        for banned in ("买点线", "三档", "悲观价值"):
            assert banned not in text, (code, banned)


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




def test_market_bet_reports_rolling_12m_return_when_below_cost():
    """审查 2-2：起始回报不高于资金成本时，如实写最近 12 个月回报，不写「近 10 年」。"""
    from engine.app.market_bet import market_bet_line
    from engine.valuation.reverse import ImpliedCap

    weak = ImpliedCap(status="roe_not_above_cost", roic_start=0.06, roe_ttm=0.0689, wacc=0.079)
    line = market_bet_line(weak)
    assert "最近 12 个月回报 6.9% 低于资金成本 7.9%" in line
    assert "近 10 年回报不高于股权成本" not in line


def test_candidate_card_profit_drop_and_deep_discount_mark(card):
    """§4.2/§4.4：候选写从卡片经营利润再降多少会翻成等待/回避；深折扣都标。"""
    text = card("国药股份怎么样").markdown
    assert "从卡片所用的经营利润 " in text and "再降 40% 就变成 等待" in text
    assert "折扣异常深，先查数据口径" in text
    assert "折扣异常深，先查数据口径" in card("国药股份怎么样", detail=True).markdown
    assert "利润降到 0 时，买点线全部来自可用现金" in card("中钢国际怎么样").markdown
    avoid = card("贵州茅台怎么样").markdown
    assert "就变成" not in avoid and "利润降到 0 时" not in avoid


def test_cash_attribution_lines_on_candidate_cards(card):
    """§3：可用现金下写「现金按 0 时」；有经营占用时列出应付、合同负债与净占用。"""
    zhonggang = card("中钢国际怎么样").markdown
    assert "现金按 0 时，结论是 回避" in zhonggang
    assert "应付 " in zhonggang and "净经营占用 86.01 亿元" in zhonggang
    assert "临界：要偿还经营占用 86.01 亿元时 → 回避" in zhonggang
    perlia = card("珀莱雅怎么样").markdown
    assert "现金按 0 时，结论是 等待" in perlia
    assert "净经营占用" in perlia


def test_stock_card_bottom_dates_and_limitation(card):
    """§4.5/§4.7：底部利润、现金与负债、行情各写各的日期；局限加重前说明。"""
    text = card("贵州茅台怎么样").markdown
    assert "来源与日期：利润 2025 年报＋2026 三季报（东方财富）｜现金与负债 2025-12-31｜行情 腾讯财经 " in text
    assert "年报和最近 12 个月都包含去年第四季度，一次性收益两边都挡不住；" in text
    assert "最近 12 个月 ROE 用年末净资产，偏保守" in text


def test_review_note_disappears_when_equity_policy_is_approved(monkeypatch):
    """临时提示读规则状态：规则批准后卡片不再出现「估值规则修补中」。"""
    import engine.app.service as service_module
    from engine.valuation.policy import EquityPolicy

    payload = json.loads(
        (ROOT / "data/policies/equity-policy-v2.0.json").read_text(encoding="utf-8"))
    payload["status"] = "approved"
    payload["approved"] = True
    payload["approval"].update({
        "approved_by": "股东", "approved_at": "2026-12-01", "decision": "批准",
        "review_date": "2026-12-02", "basis": ["测试"],
    })
    approved = EquityPolicy(data=payload, path=str(
        ROOT / "data/policies/equity-policy-v2.0.json"))
    monkeypatch.setattr(service_module, "load_policy", lambda path: approved)
    from datetime import date

    service = AskService(allow_update=False, use_live_quotes=False,
                         analysis_date=date(2026, 11, 14))
    assert CANDIDATE_REVIEW_NOTE not in service.ask("国药股份怎么样").markdown
    assert AVOID_NOT_SELL_NOTE not in service.ask("贵州茅台怎么样").markdown
    assert "正式结论（政策 equity-policy-v2.0，已批准）" in service.ask("国药股份怎么样").markdown

"""银行专用估值 v2.3（待审查）测试：k 锚定、最差年下限、三档价值与卡片口径，全部用夹具手算核对。

周期表的 `weighted_roe`（ROEJQ）与 `eps_basic`（EPSJB）两列由验收方重跑 `./update --bank-cycle`
落到 data/；本文件的夹具按草案第一节与验收工具/银行v2.3-原型.py 造数，平安、交通两家按原型的
输入（B、现价、总股本取仓库真实输入；EPS、ROE、贷款等按原型打印值反推）核对三档价值。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.app.bank_data import bank_indicator, bank_inputs, bank_ownership
from engine.pools.tables import read_table
from engine.valuation.macro import load_macro_series, resolve_policy_series_file
from engine.valuation.policy import load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent
YEARS = tuple(range(2016, 2026))
# 基准夹具：前 9 年损失率 1/3，最新一年 1/11 → 平均 17/55；正常化税前利润 76。
BASE_LOSSES = (50.0,) * 9 + (10.0,)


def _cycle_rows(
    *, code="600036", losses=BASE_LOSSES, operate=100.0, gross=1000.0, provision=2.0,
    eps=0.9, roes=None,
):
    """10 个财年的周期夹具；roes 是 {年份: 加权 ROE 百分数}，缺省 2016–2024 为 11%、2025 为 9%。"""
    series = {year: 11.0 for year in YEARS} if roes is None else dict(roes)
    if roes is None:
        series[2025] = 9.0
    rows = []
    for year, loss in zip(YEARS, losses):
        rows.append({
            "code": code, "fiscal_year": str(year),
            "impairment_loss": str(loss), "operate_profit": str(operate),
            "gross_loans": str(gross), "loan_provision_ratio": str(provision),
            "eps_basic": str(eps),
            "weighted_roe": str(series.get(year, "")),
        })
    return rows


def _inputs_row(**overrides):
    row = {
        "code": "600036", "name": "夹具银行", "in_scope": "True", "parent_equity": "1000",
        "other_equity_tool": "100", "bvps": "9", "shares": "100", "price": "8",
        "price_date": "2026-11-14", "roe_2025": "0.09", "loss_years_7": "0",
        "data_complete": "True",
    }
    row.update(overrides)
    return row


def _fixture(monkeypatch, rows, *, row=None, in_pool=True):
    from engine.valuation import bank as bank_module

    monkeypatch.setattr(bank_module, "cycle_rows", lambda: {rows[0]["code"]: rows})
    policy = bank_module.load_policy()
    equity_policy = load_equity_policy(bank_module.EQUITY_POLICY)
    series = equity_policy.node("discount_rate.risk_free")["series_file"]
    macro = load_macro_series(resolve_policy_series_file(series, root=ROOT))
    inputs = bank_module.BankValuationInputs.from_row(row or _inputs_row(), in_bank_pool=in_pool)
    return bank_module, policy, equity_policy, macro, inputs


def _value(book, roe, k, g=0.02, years=10):
    """测试里独立写一遍第 4 节公式（ROE > k 线性回落；ROE ≤ k 用 B×ROE÷k；ROE ≤ 0 不给价）。"""
    if book is None or roe is None or book <= 0 or roe <= 0:
        return None
    if roe <= k:
        return book * roe / k
    total = 0.0
    current = book
    for step in range(1, years + 1):
        total += (roe - k) * (years - step) / (years - 1) * current / (1.0 + k) ** step
        current *= 1.0 + g
    return book + total


def _expected_tiers(out, stress, book=9.0):
    """三档期望值：悲观 ＝ 价值（B，悲观 ROE）− 冲击损失（全额扣），其余只按公式。"""
    k, g = out["cost_of_equity"], out["growth"]
    roes = out["roe"]
    return {
        "pessimistic": _value(book, roes["pessimistic"], k, g) - stress,
        "base": _value(book, roes["base"], k, g),
        "optimistic": _value(book, roes["optimistic"], k, g),
    }


def test_base_roe_floor_lifts_to_ten_year_worst_and_hand_calculation(monkeypatch):
    """基准 ROE ＝ min（报告，max（v2.2 正常化，过去 10 年最差年））：v2.2 正常化 6.84% 被抬到 9%。"""
    rows = _cycle_rows(roes={**{year: 11.0 for year in YEARS}, **{2016: 12.0, 2025: 9.0}})
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    # 损失率：50/150（9 年）与 10/110（2025）→ 平均 17/55；PPOP=110，营业利润=100。
    assert out["cycle"]["years"] == 10 and out["cycle"]["insufficient"] is False
    assert out["cycle"]["average_loss_ratio"] == pytest.approx(17 / 55)
    assert out["cycle"]["worst_loss_ratio"] == pytest.approx(1 / 3)
    assert out["cycle"]["ppop"] == pytest.approx(110.0)
    assert out["cycle"]["worst_reported_roe"] == pytest.approx(0.09)
    # 正常化税前利润 = min(110×(1−17/55), 100) = 76；v2.2 正常化 ROE = 9% × 76 ÷ 100 = 6.84%。
    assert out["normalized"]["pretax"] == pytest.approx(76.0)
    assert out["normalized"]["roe"] == pytest.approx(0.09 * 76.0 / 100.0)
    assert out["reported_roe"] == pytest.approx(0.09)
    # 最差年下限：max(6.84%, 9%) ＝ 9%，再不高于报告 ROE 9%。
    assert out["roe"]["base"] == pytest.approx(0.09)
    assert out["base_roe_floor"] == {
        "worst_reported": pytest.approx(0.09), "applied": True, "latest_is_worst": True,
    }
    # 悲观 ROE：最新 9% 低于 3 年前 11%，按比例 ×（9/11）。
    assert out["roe"]["pessimistic"] == pytest.approx(0.09 * 9.0 / 11.0)
    assert out["pessimistic_trend_applied"] is True
    # 压力损失 = max(0, 8.25%×1000×45% − 2%×1000) × 75% ÷ 100 = 0.1284375 元/股。
    assert out["stress_loss_per_share"] == pytest.approx(0.1284375)
    k = out["cost_of_equity"]
    assert k == pytest.approx(0.1537)
    expected = _expected_tiers(out, 0.1284375)
    for name in ("pessimistic", "base", "optimistic"):
        assert out["values"][name] == pytest.approx(expected[name], abs=1e-9), name
    assert out["threshold_price"] == out["values"]["pessimistic"]
    assert out["falloff_applicable"] is False  # 基准 ROE 低于 k，不假设回升
    assert out["conclusion"] == "avoid"  # 8 元高于乐观价值 ≈ 5.27 元


def test_roe_above_k_falls_back_to_cost_of_equity(monkeypatch):
    """三档 ROE 都高于 k：按超额回报线性回落算，价值高于 B，敏感度两组都不同。"""
    rows = _cycle_rows(losses=(0.0,) * 10, eps=1.2,
                       roes={year: 17.0 for year in YEARS})
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    k, g = out["cost_of_equity"], out["growth"]

    assert out["cycle"]["average_loss_ratio"] == pytest.approx(0.0)
    assert out["normalized"]["pretax"] == pytest.approx(100.0)
    assert out["roe"]["base"] == pytest.approx(0.17)
    assert out["base_roe_floor"]["latest_is_worst"] is True  # 每年都是 17%
    expected = _expected_tiers(out, 0.1284375)
    for name in ("pessimistic", "base", "optimistic"):
        assert out["roe"][name] == pytest.approx(0.17), name
        assert out["roe"][name] > k, name
        assert out["values"][name] == pytest.approx(expected[name], abs=1e-9), name
        assert out["values"][name] > 9.0, name
    assert out["values"]["base"] == pytest.approx(out["values"]["optimistic"])
    assert out["falloff_applicable"] is True
    assert out["sensitivities"]["falloff_short"] != out["sensitivities"]["falloff_long"]
    assert out["sensitivities"]["k_low"] != out["sensitivities"]["k_high"]


def test_floor_lifts_base_to_worst_without_marking_latest_worst(monkeypatch):
    """最差年来自早年：基准被抬到最差年，但最近一年不是最低。"""
    rows = _cycle_rows(roes={**{year: 11.0 for year in YEARS}, **{2016: 12.0, 2025: 13.0}})
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["reported_roe"] == pytest.approx(0.13)
    assert out["normalized"]["roe"] == pytest.approx(0.13 * 0.76)
    assert out["roe"]["base"] == pytest.approx(0.11)  # 被下限抬到最差年 11%
    assert out["base_roe_floor"]["applied"] is True
    assert out["base_roe_floor"]["latest_is_worst"] is False
    from engine.app import bank_cards

    assert "基准 ROE 抬到过去 10 年最差年 11.00%" in "\n".join(
        bank_cards._value_number_lines(out, in_pool=True)
    )


def test_pessimistic_roe_scales_proportionally(monkeypatch):
    """近 3 年加权 ROE 下滑：悲观 ROE ＝ 新基准 ×（最新 ÷ 3 年前），不是直接相减。"""
    rows = _cycle_rows(roes={**{year: 9.0 for year in YEARS}, **{2022: 12.0, 2025: 6.0}})
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["pessimistic_trend_applied"] is True
    assert out["pessimistic_trend_missing"] is False
    assert out["normalized"]["roe"] == pytest.approx(0.06 * 76.0 / 100.0)
    assert out["roe"]["base"] == pytest.approx(0.06)  # 被最差年下限抬到 2025 年的 6%
    assert out["roe"]["pessimistic"] == pytest.approx(0.03)
    assert out["values"]["pessimistic"] == pytest.approx(
        _expected_tiers(out, 0.1284375)["pessimistic"], abs=1e-9
    )


def test_roe_history_missing_skips_extrapolation_and_says_so(monkeypatch):
    """ROE 三年历史缺失：不外推（悲观＝基准），卡片与报告写明「ROE 历史缺，悲观未外推」。"""
    from engine.app import bank_cards
    from engine.app.update_cli import _bank_report_line

    rows = _cycle_rows(roes={2025: 9.0})
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["pessimistic_trend_applied"] is False
    assert out["pessimistic_trend_missing"] is True
    assert out["roe"]["pessimistic"] == pytest.approx(out["roe"]["base"])
    assert "ROE 历史缺，悲观未外推" in "\n".join(
        bank_cards._value_number_lines(out, in_pool=True)
    )
    assert "ROE 历史缺，悲观未外推" in _bank_report_line(out)
    assert out["conclusion"] in ("candidate_buy_point", "wait", "avoid")


def test_negative_reported_roe_gives_no_price_and_undetermined_conclusion(monkeypatch):
    """报告 ROE 为负（这里取 −2%），三档都不给价、买点线不存在、结论无法判断。"""
    rows = _cycle_rows(roes={**{year: 3.0 for year in YEARS}, **{2025: -2.0}})
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["reported_roe"] == pytest.approx(-0.02)
    assert out["roe"]["base"] < 0
    assert all(out["values"][name] is None for name in ("pessimistic", "base", "optimistic"))
    assert out["threshold_price"] is None
    assert out["conclusion"] == "undetermined" and out["tier_conclusion"] == "undetermined"
    assert any("不给价" in reason for reason in out["reasons"])
    assert any("买点线不存在" in reason for reason in out["reasons"])


def test_market_implied_metrics_are_inverse_of_value_formula(monkeypatch):
    """市场隐含 ROE 与隐含资金成本都解自估值公式：代回去必须等于现价（只做对照）。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, _cycle_rows())
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    book, price, k, g = 9.0, 8.0, out["cost_of_equity"], out["growth"]

    assert _value(book, out["implied_roe"], k, g) == pytest.approx(price, abs=1e-6)
    assert _value(book, out["roe"]["base"], out["implied_cost_of_equity"], g) == pytest.approx(
        price, abs=1e-6
    )
    assert out["implied_roe"] < k and out["implied_cost_of_equity"] < k


def test_pingan_three_tiers_match_reviewer_prototype(monkeypatch):
    """平安按 v2.3 原型（k＝15.37%）核对三档：9.01 / 14.62 / 14.62。"""
    case = {
        "code": "000001", "losses": (136884890842.58762,) * 9 + (78352835875.90324,),
        "operate": 1e11, "gross": 2734770759192.603, "eps": 2.07069639,
        "roes": {2022: 12.36, 2025: 9.15},
        "row": _inputs_row(code="000001", name="平安银行", bvps="24.564723",
                           shares="19405918198.0", price="12.23",
                           parent_equity="556701000000.0", other_equity_tool="80000000000.0"),
        "tiers": (9.01, 14.62, 14.62),
    }
    rows = _cycle_rows(**{key: value for key, value in case.items()
                          if key not in ("row", "tiers")})
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, rows, row=case["row"], in_pool=False
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    assert out["bvps"] == pytest.approx(24.564723)
    assert out["reported_roe"] == pytest.approx(0.0915)
    assert out["base_roe_floor"]["worst_reported"] == pytest.approx(0.0915)
    assert out["roe"]["base"] == pytest.approx(0.0915)
    assert out["roe"]["pessimistic"] == pytest.approx(0.0915 * 9.15 / 12.36)
    expected = _expected_tiers(out, out["stress_loss_per_share"], out["bvps"])
    for name, want in zip(("pessimistic", "base", "optimistic"), case["tiers"]):
        assert out["values"][name] == pytest.approx(expected[name], abs=1e-9), name
        assert out["values"][name] == pytest.approx(want, abs=0.02), name
    assert out["values"]["pessimistic"] <= out["values"]["base"] + 1e-9
    assert out["values"]["base"] <= out["values"]["optimistic"] + 1e-9
    assert out["tier_conclusion"] == "wait"
    assert out["implied_roe"] is not None and out["implied_cost_of_equity"] is not None
    # 池外只列数字、写未通过入池筛选，不给机械档位。
    assert out["conclusion"] == "undetermined"
    assert any("不在已批准银行池" in reason for reason in out["reasons"])
    from engine.app import bank_cards
    from engine.app.update_cli import _bank_report_conclusion, _bank_report_line

    assert "机械档位" not in _bank_report_line(out)
    assert "未通过入池筛选，数字不构成买点" in _bank_report_conclusion(out)
    market_bet = bank_cards._market_bet_line(out)
    assert "市场隐含的长期 ROE" in market_bet
    assert "隐含减值" not in market_bet


def test_all_tier_values_are_non_negative_and_ordered(monkeypatch):
    """无负价值：所有能给出价值的档位都 ≥ 0，且悲观 ≤ 基准 ≤ 乐观（带 1e-9 容差）。"""
    cases = (
        _cycle_rows(),
        _cycle_rows(losses=(0.0,) * 10, eps=1.2, roes={year: 13.0 for year in YEARS}),
        _cycle_rows(losses=(200.0,) * 10, eps=0.05, roes={year: 5.0 for year in YEARS}),
    )
    for rows in cases:
        bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
        out = bank_module.value_bank(inputs, policy, equity_policy, macro)
        tiers = [out["values"][name] for name in ("pessimistic", "base", "optimistic")]
        assert all(value is None or value >= 0 for value in tiers), tiers
        if all(value is not None for value in tiers):
            assert tiers[0] <= tiers[1] + 1e-9, tiers
            assert tiers[1] <= tiers[2] + 1e-9, tiers


def test_card_number_lines_render_v23_numbers(monkeypatch):
    """v2.3 卡片数字区：k 锚定值＋出处、最差年下限句、两组敏感度都要排出来。"""
    from engine.app import bank_cards
    from engine.app.update_cli import _bank_report_line

    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, _cycle_rows())
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    lines = bank_cards._value_number_lines(out, in_pool=True)
    assert lines[0] == "普通股每股净资产 9.00 元（＝（归母净资产 − 优先股 − 永续债）÷ 股本）"
    assert "基准净资产收益率（正常化）9.0%" in lines[1]
    assert "最近一年就是 10 年最低，基准不再往下调" in lines[1]
    assert "损失率最差一年 33.3%" in lines[1]
    assert "悲观 ROE 7.4%" in lines[2] and "压力损失 0.13 元/股，全额从悲观价值扣" in lines[2]
    assert lines[3].startswith("买点线")
    assert "资金成本 k：锚定 15.37%" in lines[4]
    assert "k-anchor.json" in lines[4] and "取数 2026-11-28" in lines[4]
    assert "k −1pp →" in lines[5] and "k +1pp →" in lines[5]
    detail = "\n".join(bank_cards._valuation_detail_lines(out, in_pool=True))
    for word in ("正常化税前利润 76.00 元", "基准 ROE 9.00%", "逐年损失率", "一次性压力损失",
                 "市场隐含 ROE", "市场隐含资金成本", "资金成本 k：锚定 15.37%",
                 "口径：", "行情新鲜度"):
        assert word in detail, word
    report = _bank_report_line(out)
    for word in ("（池内）", "现价 8.00 元", "B 9.00 元", "报告 ROE 9.0%",
                 "基准 ROE 9.0%", "悲观 ROE 7.4%", "压力损失 0.13 元/股",
                 "三档价值", "市场隐含 ROE", "市场隐含资金成本", "结论 回避"):
        assert word in report, word


def test_critical_marks_k_flip_and_near_optimistic(monkeypatch):
    """k ±1pp 让结论变档、现价离乐观价值不到 5% → 标「临界」；只标注、不改结论。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(), row=_inputs_row(price="5.5")
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    assert out["conclusion"] == "avoid"
    assert out["critical"]["is_critical"] is True
    assert "k −1pp → 等待" in out["critical"]["items"]
    assert any(item.startswith("距乐观价值 +") for item in out["critical"]["items"])
    assert out["critical"]["threshold"] == pytest.approx(0.05)
    outcomes = bank_module.sensitivity_outcomes(out, policy=policy)
    assert [(item["variable"], item["delta"]) for item in outcomes] == [
        ("bank_discount_rate", -0.01), ("bank_discount_rate", 0.01),
    ]
    assert {item["conclusion"] for item in outcomes} == {"wait", "avoid"}


def test_critical_is_empty_for_out_of_pool_and_undetermined(monkeypatch):
    """池外银行结论无法判断，不标临界。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(), in_pool=False
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    assert out["conclusion"] == "undetermined"
    assert out["critical"] == {
        "is_critical": False, "flips": [], "near": [], "items": [], "threshold": 0.05,
    }


def test_bank_cycle_insufficient_is_undetermined(monkeypatch):
    rows = _cycle_rows()[-6:]
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    assert out["cycle"]["insufficient"] is True
    assert any("周期数据不足" in reason for reason in out["reasons"])
    assert out["conclusion"] == "undetermined"


def test_bank_policy_v23_is_pending_review():
    policy = json.loads(
        (ROOT / "data/policies/bank-valuation-v2.3.json").read_text(encoding="utf-8")
    )
    assert policy["schema_version"] == "bank-valuation-policy/3"
    assert policy["status"] == "pending_review" and policy["approved"] is False
    assert policy["supersedes"] == ["bank-valuation-v2.2"]
    assert "待审查" in policy["label"]
    assert policy["approval"]["decision"] == "待独立审查（决策⑧）"
    assert "approved_by" not in policy["approval"]
    parameters = policy["parameters"]
    assert parameters["base_roe"]["rule"].startswith("基准 ROE ＝ min（报告 ROE，max（v2.2 正常化 ROE")
    assert parameters["cost_of_equity"]["anchor_file"] == "data/bank-pool/k-anchor.json"
    assert parameters["cost_of_equity"]["sensitivity"] == [-0.01, 0.01]
    assert parameters["cost_of_equity"]["implied_cost_search_range"] == [0.021, 1.0]
    assert parameters["pessimistic"]["stress_npl_ratio"] == 0.0825
    assert parameters["loss_ratio"]["window_years"] == 10
    freshness = policy["eligibility"]["price_freshness"]
    assert "runtime_parameters.freshness.price_max_trading_days" in freshness["rule"]
    assert "行情过期（日期）" in freshness["rule"]
    for name, node in parameters.items():
        assert "basis" in node or name == "market_implied_metrics", name
    assert not (ROOT / "data/policies/bank-valuation-v2.2.json").exists()


def test_bank_report_lists_all_banks_with_pingan_first(capsys):
    """`./update --bank-report`：42 家逐家一行，平安单列最上面；只读、不写账本。"""
    from engine.app import update_cli

    assert update_cli.main(["--bank-report"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    rows = [line for line in lines if line[:6].isdigit() and line[6] == " "]
    assert len(rows) == 42, len(rows)
    assert rows[0].startswith("000001 平安银行（池外）")
    assert any("只读，不写账本" in line for line in lines)
    assert any("银行池候选买点" in line for line in lines)
    assert any("市场隐含资金成本" in line for line in lines)
    for line in rows:
        assert "结论" in line
        assert "机械档位" not in line

    assert update_cli.main(["--bank-report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 42 and payload[0]["code"] == "000001"
    assert {"roe", "values", "threshold_price", "implied_roe",
            "implied_cost_of_equity", "reasons", "k_anchor", "base_roe_floor",
            "price_freshness"} <= set(payload[0])
    assert update_cli._bank_report_conclusion({"in_bank_pool": False}) == (
        "无法判断（池外，未通过入池筛选，数字不构成买点）"
    )


def test_bank_history_position_uses_same_source():
    manifest = json.loads(
        (ROOT / "data/bank-pool/valuation-v2/manifest.json").read_text(encoding="utf-8")
    )
    assert any("value_analysis" in source for source in manifest["sources"])
    assert any("dividend" in source for source in manifest["sources"])
    inputs = read_table(ROOT / "data/bank-pool/valuation-v2/inputs.csv.gz")
    ok = [row for row in inputs if row["history_status"] == "ok"]
    assert ok and all(int(float(row["history_months"])) >= 60 for row in ok)
    from engine.valuation import bank_history

    text = bank_history.one_line("600036")
    for word in ("市净率处于近 10 年", "股息率处于", "东方财富市场市净率", "未做换算"):
        assert word in text, word
    assert "不足 5 年" in bank_history.one_line("001227")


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


def test_bank_card_marks_v23_pending_review_and_keeps_review_note(card):
    """v2.3 待审查：招商卡给三档价值与「市场在赌什么」，标注待审查，T14 临时提示保留。"""
    text = card("招商银行怎么样").markdown
    assert "待审查结论（银行专用估值政策 v2.3，待独立审查）" in text
    assert "市场在赌什么" in text and "三档价值" in text and "买点线" in text
    assert "资金成本 k：锚定 15.37%" in text
    assert "银行估值重做中" not in text and "银行估值复核中" not in text
    assert "银行专用估值政策 v2.2" not in text

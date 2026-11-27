"""银行专用估值 v2.2（修订 3＋4）测试：正常化、悲观/乐观、三档价值与政策口径，全部用夹具手算核对。

周期表的 `weighted_roe`（ROEJQ）与 `eps_basic`（EPSJB）两列由验收方重跑 `./update --bank-cycle`
落到 data/；本文件的夹具按草案第 1–4 节与修订 4 造数，平安、交通两家按验收方原型的输入
（B、现价、总股本取仓库真实输入；EPS、ROE、贷款等按原型打印值反推）核对三档价值。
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
    *, code="600036", losses, operate=100.0, gross=1000.0, provision=2.0, eps=0.9,
    roe_2025=9.0, roe_2022=9.0,
):
    """10 个财年的周期夹具；加权 ROE 按接口口径存百分数（9.0 表示 9%），只有 2022、2025 两年有值。"""
    rows = []
    for year, loss in zip(YEARS, losses):
        rows.append({
            "code": code, "fiscal_year": str(year),
            "impairment_loss": str(loss), "operate_profit": str(operate),
            "gross_loans": str(gross), "loan_provision_ratio": str(provision),
            "eps_basic": str(eps),
            "weighted_roe": str({2022: roe_2022, 2025: roe_2025}.get(year, "")),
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

    monkeypatch.setattr(bank_module, "_cycle_rows", lambda: {rows[0]["code"]: rows})
    policy = bank_module.load_policy()
    equity_policy = load_equity_policy(ROOT / "data/policies/equity-policy-v1.1.json")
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


def test_normalized_roe_stress_and_book_value_hand_calculation(monkeypatch):
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES)
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    # 损失率：50/150（9 年）与 10/110（2025）→ 平均 17/55；PPOP=110，营业利润=100。
    assert out["cycle"]["years"] == 10 and out["cycle"]["insufficient"] is False
    assert out["cycle"]["average_loss_ratio"] == pytest.approx(17 / 55)
    assert out["cycle"]["worst_loss_ratio"] == pytest.approx(1 / 3)
    assert out["cycle"]["ppop"] == pytest.approx(110.0)
    # 正常化税前利润 = min(110×(1−17/55), 100) = min(76, 100) = 76（只往下调）。
    assert out["normalized"]["pretax"] == pytest.approx(76.0)
    # 报告 ROE 取周期表加权 ROE 9%；基准 ROE = 9% × 76 ÷ 100 = 6.84%（修订 4）。
    assert out["reported_roe"] == pytest.approx(0.09)
    assert out["roe"]["base"] == pytest.approx(0.09 * 76.0 / 100.0)
    assert out["roe"]["optimistic"] == pytest.approx(0.09)
    assert out["roe"]["pessimistic"] == pytest.approx(out["roe"]["base"])  # 2022=2025，未下滑
    # 压力损失 = max(0, 8.25%×1000×45% − 2%×1000) × 75% ÷ 100 = 0.1284375 元/股。
    assert out["stress_loss_per_share"] == pytest.approx(0.1284375)
    k, g = out["cost_of_equity"], out["growth"]
    expected = _expected_tiers(out, 0.1284375)
    for name in ("pessimistic", "base", "optimistic"):
        assert out["values"][name] == pytest.approx(expected[name], abs=1e-9), name
    # 冲击损失从价值全额扣，不是把 B 调低后再按公式算（修订 4 第 3 条）。
    assert out["values"]["pessimistic"] != pytest.approx(
        _value(9.0 - 0.1284375, out["roe"]["pessimistic"], k, g), abs=1e-6
    )
    assert out["threshold_price"] == out["values"]["pessimistic"]
    assert out["falloff_applicable"] is False  # 基准 ROE 低于 k，不假设回升
    # 敏感度：溢价组照算；回落期组对 ROE ≤ k 没有意义，与基准价值相同。
    assert out["sensitivities"]["falloff_short"] == pytest.approx(out["values"]["base"])
    assert out["sensitivities"]["falloff_long"] == pytest.approx(out["values"]["base"])
    assert out["conclusion"] == "wait"  # 8 元在 6.09 与 8.18 之间


def test_roe_above_k_falls_back_to_cost_of_equity(monkeypatch):
    """三档 ROE 都高于 k：按超额回报线性回落算，价值高于 B，敏感度三档不同。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=(0.0,) * 10, eps=1.2, roe_2022=13.0, roe_2025=13.0)
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    k, g = out["cost_of_equity"], out["growth"]

    assert out["cycle"]["average_loss_ratio"] == pytest.approx(0.0)
    assert out["normalized"]["pretax"] == pytest.approx(100.0)
    expected = _expected_tiers(out, 0.1284375)
    for name in ("pessimistic", "base", "optimistic"):
        assert out["roe"][name] == pytest.approx(0.13), name
        assert out["roe"][name] > k, name
        assert out["values"][name] == pytest.approx(expected[name], abs=1e-9), name
        assert out["values"][name] > 9.0, name
    assert out["values"]["base"] == pytest.approx(out["values"]["optimistic"])
    assert out["falloff_applicable"] is True
    assert out["sensitivities"]["falloff_short"] != out["sensitivities"]["falloff_long"]


def test_pessimistic_roe_scales_proportionally(monkeypatch):
    """近 3 年加权 ROE 下滑：悲观 ROE ＝ 基准 ROE ×（最新 ÷ 3 年前），不是直接相减。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES, roe_2022=12.0, roe_2025=6.0)
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["pessimistic_trend_applied"] is True
    assert out["pessimistic_trend_missing"] is False
    assert out["roe"]["base"] == pytest.approx(0.06 * 76.0 / 100.0)
    assert out["roe"]["pessimistic"] == pytest.approx(out["roe"]["base"] * 6.0 / 12.0)
    # 直接相减的老写法会得到 0.0456 − 0.06 < 0，这里必须仍为正且可算价值。
    assert out["roe"]["pessimistic"] > 0
    assert out["values"]["pessimistic"] == pytest.approx(
        _expected_tiers(out, 0.1284375)["pessimistic"], abs=1e-9
    )


def test_roe_history_missing_skips_extrapolation_and_says_so(monkeypatch):
    """ROE 三年历史缺失：不外推（悲观＝基准），卡片与报告写明「ROE 历史缺，悲观未外推」。"""
    from engine.app import bank_cards
    from engine.app.update_cli import _bank_report_line

    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES, roe_2022="")
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["pessimistic_trend_applied"] is False
    assert out["pessimistic_trend_missing"] is True
    assert out["roe"]["pessimistic"] == pytest.approx(out["roe"]["base"])
    assert "ROE 历史缺，悲观未外推" in "\n".join(bank_cards._v22_number_lines(out))
    assert "ROE 历史缺，悲观未外推" in _bank_report_line(out)
    assert out["conclusion"] in ("candidate_buy_point", "wait", "avoid")


def test_negative_reported_roe_gives_no_price_and_undetermined_conclusion(monkeypatch):
    """报告 ROE 为负（这里取 −2%），三档都不给价、买点线不存在、结论无法判断。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES, roe_2022=3.0, roe_2025=-2.0)
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["reported_roe"] == pytest.approx(-0.02)
    assert out["roe"]["base"] < 0
    assert all(out["values"][name] is None for name in ("pessimistic", "base", "optimistic"))
    assert out["threshold_price"] is None
    assert out["conclusion"] == "undetermined" and out["tier_conclusion"] == "undetermined"
    assert any("不给价" in reason for reason in out["reasons"])
    assert any("买点线不存在" in reason for reason in out["reasons"])


def test_market_implied_metrics_are_inverse_of_value_formula(monkeypatch):
    """市场隐含 ROE 与隐含资金成本都解自估值公式：代回去必须等于现价（修订 4 第 5 条）。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES)
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    book, price, k, g = 9.0, 8.0, out["cost_of_equity"], out["growth"]

    assert out["implied_roe"] == pytest.approx((price / book) * k)  # ROE ≤ k 时即 市净率 × k
    assert _value(book, out["implied_roe"], k, g) == pytest.approx(price, abs=1e-6)
    assert _value(book, out["roe"]["base"], out["implied_cost_of_equity"], g) == pytest.approx(
        price, abs=1e-6
    )
    assert out["implied_roe"] < k and out["implied_cost_of_equity"] < k


def test_pingan_and_jiaotong_three_tiers_match_reviewer_prototype(monkeypatch):
    """平安、交通按修订 4 原型的输入核对三档（B、现价、股本取真实值，数字与原型略有出入）。"""
    pingan = {
        "code": "000001", "losses": (136884890842.58762,) * 9 + (78352835875.90324,),
        "operate": 1e11, "gross": 2734770759192.603, "eps": 2.07069639,
        "roe_2025": 9.15, "roe_2022": 12.36,
        "row": _inputs_row(code="000001", name="平安银行", bvps="24.564723",
                           shares="19405918198.0", price="12.07",
                           parent_equity="556701000000.0", other_equity_tool="80000000000.0"),
        "tiers": (11.26, 17.66, 22.70),
    }
    jiaotong = {
        "code": "601328", "losses": (53988472212.339005,) * 9 + (52577028837.3405,),
        "operate": 1e11, "gross": 5572723326180.4375, "eps": 1.08040639,
        "roe_2025": 8.38, "roe_2022": 10.34,
        "row": _inputs_row(code="601328", name="交通银行", bvps="13.438515",
                           shares="88363784223.0", price="8.58",
                           parent_equity="1312430000000.0", other_equity_tool="124952000000.0"),
        "tiers": (8.34, 11.28, 11.38),
    }
    for case in (pingan, jiaotong):
        rows = _cycle_rows(**{key: value for key, value in case.items()
                              if key not in ("row", "tiers")})
        bank_module, policy, equity_policy, macro, inputs = _fixture(
            monkeypatch, rows, row=case["row"], in_pool=False
        )
        out = bank_module.value_bank(inputs, policy, equity_policy, macro)
        book = out["bvps"]
        assert book == pytest.approx(float(case["row"]["bvps"]), abs=0.5)
        expected = _expected_tiers(out, out["stress_loss_per_share"], book)
        for name, want in zip(("pessimistic", "base", "optimistic"), case["tiers"]):
            assert out["values"][name] == pytest.approx(expected[name], abs=1e-9), name
            assert out["values"][name] == pytest.approx(want, abs=0.02), (case["code"], name)
        assert out["values"]["pessimistic"] <= out["values"]["base"] + 1e-9
        assert out["values"]["base"] <= out["values"]["optimistic"] + 1e-9
        assert out["tier_conclusion"] == "wait"
        assert out["implied_roe"] is not None and out["implied_cost_of_equity"] is not None
        assert _value(book, out["implied_roe"], out["cost_of_equity"], out["growth"]) == pytest.approx(
            out["price"], abs=1e-6
        )
        # 池外只列数字、写未通过入池筛选，不给机械档位（修订 4 第 6 条）。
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
        _cycle_rows(losses=BASE_LOSSES),
        _cycle_rows(losses=(0.0,) * 10, eps=1.2, roe_2022=13.0, roe_2025=13.0),
        _cycle_rows(losses=(200.0,) * 10, eps=0.05, roe_2022=5.0, roe_2025=5.0),
    )
    for rows in cases:
        bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, rows)
        out = bank_module.value_bank(inputs, policy, equity_policy, macro)
        tiers = [out["values"][name] for name in ("pessimistic", "base", "optimistic")]
        assert all(value is None or value >= 0 for value in tiers), tiers
        if all(value is not None for value in tiers):
            assert tiers[0] <= tiers[1] + 1e-9, tiers
            assert tiers[1] <= tiers[2] + 1e-9, tiers


def test_dormant_v22_card_lines_render_revision_four_numbers(monkeypatch):
    """政策批准后才会显示的 v2.2 卡片行，按修订 3＋4 的字段排（当前只核函数不崩、数字对）。"""
    from engine.app import bank_cards

    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES)
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    lines = bank_cards._v22_number_lines(out)
    assert lines[0] == "普通股每股净资产 9.00 元（＝（归母净资产 − 优先股 − 永续债）÷ 股本）"
    assert "基准净资产收益率（正常化）6.8%（10 年平均损失率 30.9%；最差一年 33.3%）" in lines[1]
    assert "悲观 ROE 6.8%" in lines[2] and "压力损失 0.13 元/股，全额从悲观价值扣" in lines[2]
    assert lines[3].startswith("买点线 6.09")
    detail = "\n".join(bank_cards._valuation_detail_lines(out))
    for word in ("正常化税前利润 76.00 元", "基准 ROE 6.84%", "逐年损失率", "一次性压力损失",
                 "市场隐含 ROE", "市场隐含资金成本", "资金成本 k"):
        assert word in detail, word

    from engine.app.update_cli import _bank_report_line

    report = _bank_report_line(out)
    for word in ("（池内）", "现价 8.00 元", "B 9.00 元", "报告 ROE 9.0%",
                 "基准 ROE 6.8%", "悲观 ROE 6.8%", "压力损失 0.13 元/股",
                 "三档价值", "市场隐含 ROE", "市场隐含资金成本", "草案结论 等待"):
        assert word in report, word


def test_bank_cycle_insufficient_is_undetermined(monkeypatch):
    bank_module, policy, equity_policy, macro, inputs = _fixture(
        monkeypatch, _cycle_rows(losses=BASE_LOSSES)[-6:]
    )
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    assert out["cycle"]["insufficient"] is True
    assert any("周期数据不足" in reason for reason in out["reasons"])
    assert out["conclusion"] == "undetermined"


def test_bank_policy_v22_is_approved_revision_four():
    policy = json.loads(
        (ROOT / "data/policies/bank-valuation-v2.2.json").read_text(encoding="utf-8")
    )
    assert policy["status"] == "approved" and policy["approved"] is True
    assert policy["supersedes"] == ["bank-valuation-v2.1"]
    assert "修订 4" in policy["label"] and "修订 4" in policy["basis"]
    approval = policy["approval"]
    assert approval["approved_by"] == "股东" and approval["approved_at"] == "2026-11-27"
    assert approval["decision"] == "股东 11-27 批准：修订 4 验收通过即生效"
    assert "review_date" not in approval
    parameters = policy["parameters"]
    assert parameters["loss_ratio"]["window_years"] == 10
    assert parameters["loss_ratio"]["min_years"] == 7
    assert "2016–2019" in parameters["loss_ratio"]["basis"]
    assert "基准 ROE ＝ 报告 ROE × 正常化税前利润 ÷ 最新实际营业利润" in parameters["base_roe"]["rule"]
    assert "加权平均净资产收益率" in parameters["base_roe"]["reported_roe_definition"]
    assert parameters["pessimistic"]["stress_npl_ratio"] == 0.0825
    assert parameters["pessimistic"]["lgd"] == 0.45
    assert parameters["pessimistic"]["corporate_tax_rate"] == 0.25
    assert parameters["pessimistic"]["trend_years"] == 3
    assert "悲观 ROE ＝ 基准 ROE ×" in parameters["pessimistic"]["trend_rule"]
    assert "宏观情景" in parameters["pessimistic"]["stress_basis"]
    assert "参试 23 家" in parameters["pessimistic"]["stress_basis"]
    assert "2027 年末" in parameters["pessimistic"]["stress_basis"]
    assert "1.22%" in parameters["pessimistic"]["stress_basis"]
    assert "全额扣" in parameters["pessimistic"]["stress_rule"]
    assert parameters["cost_of_equity"]["bank_premium"] == 0.02
    assert parameters["cost_of_equity"]["premium_sensitivity"] == [0.01, 0.03]
    assert parameters["excess_return_falloff"]["years"] == 10
    assert parameters["excess_return_falloff"]["years_sensitivity"] == [5, 15]
    implied = parameters["market_implied_metrics"]
    assert "价值（B，ROE）＝ 现价" in implied["implied_roe_formula"]
    assert "基准 ROE" in implied["implied_cost_formula"]
    assert "provision_gap" not in parameters
    assert "调整后" not in json.dumps(parameters, ensure_ascii=False)
    for name, node in parameters.items():
        assert "basis" in node, name
    assert "不在人行参试的 23 家范围内" in json.dumps(policy["known_gaps"], ensure_ascii=False)
    assert not (ROOT / "data/policies/bank-valuation-v2.1.json").exists()


def test_bank_report_lists_all_banks_with_pingan_first(capsys):
    """`./update --bank-report`：42 家逐家一行，平安单列最上面；只读。"""
    from engine.app import update_cli

    assert update_cli.main(["--bank-report"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    rows = [line for line in lines if line[:6].isdigit() and line[6] == " "]
    assert len(rows) == 42, len(rows)
    assert rows[0].startswith("000001 平安银行（池外）")
    assert any("不给正式结论、不写账本" in line for line in lines)
    assert any("银行池候选买点" in line for line in lines)
    assert any("市场隐含资金成本" in line for line in lines)
    for line in rows:
        assert "草案结论" in line
        assert "机械档位" not in line

    assert update_cli.main(["--bank-report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 42 and payload[0]["code"] == "000001"
    assert {"roe", "values", "threshold_price", "implied_roe",
            "implied_cost_of_equity", "reasons"} <= set(payload[0])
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
    # 银行卡片已不展示历史位置（只留报表事实），直接核数据层的同一取数。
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


def test_bank_card_shows_v22_values_and_has_no_review_note(card):
    """v2.2 生效：招商卡给三档价值与「市场在赌什么」；旧临时提示已删。"""
    text = card("招商银行怎么样").markdown
    assert "银行专用估值政策 v2.2，已批准" in text
    assert "市场在赌什么" in text and "三档价值" in text and "买点线" in text
    assert "银行估值重做中" not in text and "银行估值复核中" not in text

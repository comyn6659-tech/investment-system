"""银行专用估值 v2.2 测试：正常化 ROE、拨备缺口、三档价值与政策口径，全部用夹具手算核对。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from engine.app.bank_data import bank_indicator, bank_inputs, bank_ownership
from engine.app.formatting import BANK_VALUATION_REVIEW_NOTE
from engine.pools.tables import read_table
from engine.valuation.macro import load_macro_series, resolve_policy_series_file
from engine.valuation.policy import load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent
YEARS = tuple(range(2015, 2026))
IMPAIRMENT = (10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 22.0, 24.0, 26.0, 28.0, 30.0)


def _cycle_rows(*, overdue: float = 30.0, impairment: tuple[float, ...] = IMPAIRMENT) -> dict[str, list[dict]]:
    """两家银行的周期夹具：贷款恒为 1000，减值按给定序列（单位为与贷款相同的亿元）。"""
    rows = []
    for year, loss in zip(YEARS, impairment):
        rows.append({
            "code": "600036", "fiscal_year": str(year), "impairment_loss": str(loss),
            "operate_profit": "100", "income_tax": "20", "parent_netprofit": "75",
            "loan_advance": "1000", "npl": "20", "overdue_loans": str(overdue),
            "loan_provision_ratio": "2.0",
        })
    second = [dict(row, code="601166", overdue_loans="100") for row in rows]
    return {"600036": rows, "601166": second}


def _fixture(monkeypatch, *, impairment: tuple[float, ...] = IMPAIRMENT):
    from engine.valuation import bank as bank_module

    monkeypatch.setattr(
        bank_module, "_cycle_rows", lambda: _cycle_rows(impairment=impairment)
    )
    policy = bank_module.load_policy()
    equity_policy = load_equity_policy(ROOT / "data/policies/equity-policy-v1.1.json")
    series = equity_policy.node("discount_rate.risk_free")["series_file"]
    macro = load_macro_series(resolve_policy_series_file(series, root=ROOT))
    row = {
        "code": "600036", "name": "夹具银行", "in_scope": "True", "parent_equity": "1000",
        "other_equity_tool": "100", "bvps": "9", "shares": "100", "price": "8",
        "price_date": "2026-11-14", "roe_2025": "0.09", "loss_years_7": "0",
        "data_complete": "True",
    }
    inputs = bank_module.BankValuationInputs.from_row(row, in_bank_pool=True)
    return bank_module, policy, equity_policy, macro, inputs


def _expected_value(adjusted_bvps, roe, k, g, years):
    """测试里独立写一遍公式：ROE > k 时线性回落；0 < ROE ≤ k 时 ROE ÷ k；ROE ≤ 0 不给价（修订 2）。"""
    if roe is None or roe <= 0:
        return None
    if roe <= k:
        return adjusted_bvps * roe / k
    total = 0.0
    book = adjusted_bvps
    for step in range(1, years + 1):
        weight = (years - step) / (years - 1)
        total += (roe - k) * weight * book / (1.0 + k) ** step
        book *= 1.0 + g
    return adjusted_bvps + total


def test_bank_hand_calculation_normalized_roe_gap_and_three_values(monkeypatch):
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    assert out["cycle"]["years"] == 10 and out["cycle"]["insufficient"] is False
    assert out["cycle"]["average_credit_cost"] == pytest.approx(0.021)
    assert out["cycle"]["worst_three_credit_cost"] == pytest.approx(0.028)
    assert out["cycle"]["best_three_credit_cost"] == pytest.approx(0.014)
    # PPOP=130，平均贷款=1000，税率=20%，归母比例=75/80。
    assert out["normalized_profit"]["base"] == pytest.approx(109 * 0.8 * 0.9375)
    assert out["normalized_profit"]["pessimistic"] == pytest.approx(102 * 0.8 * 0.9375)
    assert out["normalized_profit"]["optimistic"] == pytest.approx(116 * 0.8 * 0.9375)
    assert out["roe"]["base"] == pytest.approx(81.75 / 900)
    assert out["roe"]["pessimistic"] == pytest.approx(76.5 / 900)
    assert out["roe"]["optimistic"] == pytest.approx(87.0 / 900)
    # 问题贷款 max(20,30)=30，预期损失 13.5，贷款减值准备 20 → 缺口 0。
    assert out["provision_gap"] == pytest.approx(0.0)
    assert out["adjusted_bvps"] == pytest.approx(9.0)

    k, g = out["cost_of_equity"], out["growth"]
    # 三档正常化 ROE 都低于 k：不假设回升，价值＝调整后每股净资产×ROE÷k，增长不计价值（修订 2）。
    assert out["falloff_applicable"] is False
    for name in ("pessimistic", "base", "optimistic"):
        assert out["roe"][name] <= k, name
        expected = _expected_value(9.0, out["roe"][name], k, g, 10)
        assert out["values"][name] == pytest.approx(expected), name
    assert out["threshold_price"] == out["values"]["pessimistic"]
    assert out["risk_free"] + out["equity_risk_premium"] + 0.02 == pytest.approx(k)
    # 回落期敏感度对 ROE ≤ k 没有意义，两个档位与基准价值相同（卡片写「不适用」）。
    assert out["sensitivities"]["falloff_short"] == pytest.approx(out["values"]["base"])
    assert out["sensitivities"]["falloff_long"] == pytest.approx(out["values"]["base"])


def test_bank_positive_excess_return_still_falls_back(monkeypatch):
    """正常化 ROE > k 时仍按线性回落；同一家银行的悲观档（ROE < k）不回落。"""
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    # 普通股净资产 800（=900−100），三档 ROE 为 76.5/800、81.75/800、87/800。
    inputs = replace(inputs, parent_equity=900.0)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    k, g = out["cost_of_equity"], out["growth"]

    assert out["adjusted_bvps"] == pytest.approx(8.0)
    assert out["falloff_applicable"] is True
    assert out["roe"]["base"] > k and out["roe"]["optimistic"] > k
    assert out["roe"]["pessimistic"] < k
    for name in ("base", "optimistic"):
        assert out["values"][name] == pytest.approx(
            _expected_value(8.0, out["roe"][name], k, g, 10)
        )
        assert out["values"][name] > 8.0
    assert out["values"]["pessimistic"] == pytest.approx(
        8.0 * out["roe"]["pessimistic"] / k
    )
    assert out["values"]["pessimistic"] < 8.0
    assert out["sensitivities"]["falloff_short"] != out["sensitivities"]["falloff_long"]


def test_revision_two_hand_check_for_pingan_and_jiaotong():
    """平安、交通两家的三档价值按修订 2 手算：0 < ROE ≤ k 用 ROE ÷ k，ROE ≤ 0 不给价。"""
    from engine.valuation import bank as bank_module

    for code, name in (("000001", "平安银行"), ("601328", "交通银行")):
        out = bank_module.valuation_for(code)
        assert out["name"] == name
        assert out["falloff_applicable"] is False
        k = out["cost_of_equity"]
        for key in ("pessimistic", "base", "optimistic"):
            roe = out["roe"][key]
            expected = None if roe is None or roe <= 0 else out["adjusted_bvps"] * roe / k
            assert out["values"][key] == pytest.approx(expected), (name, key)
        assert out["values"]["base"] < out["adjusted_bvps"]
    # 平安银行悲观档正常化 ROE < 0：不给价，没有买点线；基准与乐观按 ROE ÷ k。
    pingan = bank_module.valuation_for("000001")
    assert pingan["roe"]["pessimistic"] < 0
    assert pingan["values"]["pessimistic"] is None and pingan["threshold_price"] is None
    assert pingan["values"]["base"] == pytest.approx(5.4, abs=0.05)
    assert pingan["values"]["optimistic"] == pytest.approx(18.2, abs=0.05)
    # 验收方原型：交通银行约 6.7 / 8.8 / 10.5。
    jiaotong = bank_module.valuation_for("601328")
    assert jiaotong["values"]["pessimistic"] == pytest.approx(6.7, abs=0.05)
    assert jiaotong["values"]["base"] == pytest.approx(8.8, abs=0.05)
    assert jiaotong["values"]["optimistic"] == pytest.approx(10.5, abs=0.05)


def test_bank_non_positive_roe_tiers_get_no_price_and_undetermined(monkeypatch):
    """正常化 ROE ≤ 0 的档位不给价、卡片写明原因；悲观档无价时买点线不存在、结论无法判断。"""
    from engine.app import bank_cards
    from engine.valuation.reverse import bank_reverse

    impairment = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 400.0, 400.0, 400.0, 0.0, 0.0)
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch, impairment=impairment)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)

    # 悲观档 ROE −25%、基准档 ROE −1.7%，都不给价；乐观档 ROE 8.3% 按 ROE ÷ k。
    assert out["roe"]["pessimistic"] < 0 and out["roe"]["base"] < 0
    assert out["values"]["pessimistic"] is None and out["values"]["base"] is None
    assert out["values"]["optimistic"] == pytest.approx(
        9.0 * out["roe"]["optimistic"] / out["cost_of_equity"]
    )
    assert out["threshold_price"] is None
    assert out["conclusion"] == "undetermined"
    assert any("悲观档正常化后不盈利" in reason for reason in out["reasons"])
    assert any("买点线不存在" in reason for reason in out["reasons"])

    lines = bank_cards._v22_number_lines(out)
    tiers = next(line for line in lines if line.startswith("三档价值"))
    assert tiers.count("正常化后不盈利，不给价") == 2
    buy_point = next(line for line in lines if line.startswith("买点线"))
    assert "买点线不存在" in buy_point
    assert bank_cards._buy_point_line(out) == "买点线不存在（悲观档正常化后不盈利，不给价）"
    premium, falloff = bank_cards._sensitivity_texts(out, out["sensitivities"])
    assert premium == "银行溢价 1pp / 3pp → 正常化后不盈利，不给价"
    assert "不适用（回报低于资金成本，不假设回升）" in falloff
    market_bet = bank_cards._market_bet_line(bank_reverse(out), out)
    assert "基准档正常化后不盈利，不给价，无法反推市场隐含减值" in market_bet
    detail = "\n".join(bank_cards._valuation_detail_lines(out))
    assert "正常化 ROE ≤ 0，不给价" in detail


def test_bank_provision_gap_reduces_adjusted_book_value(monkeypatch):
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    monkeypatch.setattr(bank_module, "_cycle_rows", lambda: _cycle_rows(overdue=100.0))
    inputs = replace(inputs, code="601166", data_complete=True)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    # 预期损失 100×45%=45，贷款减值准备 2%×1000=20 → 缺口 25；按 25% 税后扣 18.75。
    assert out["provision_gap"] == pytest.approx(25.0)
    assert out["adjusted_equity"] == pytest.approx(881.25)
    assert out["adjusted_bvps"] == pytest.approx(8.8125)
    assert out["provision_gap_per_share"] == pytest.approx(0.25)


def test_bank_sensitivities_and_conclusion_rules(monkeypatch):
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    k = out["cost_of_equity"]
    base_roe = out["roe"]["base"]
    assert out["sensitivities"]["premium_low"] == pytest.approx(
        _expected_value(9.0, base_roe, k - 0.01, out["growth"], 10)
    )
    assert out["sensitivities"]["premium_high"] == pytest.approx(
        _expected_value(9.0, base_roe, k + 0.01, out["growth"], 10)
    )
    assert out["sensitivities"]["falloff_short"] == pytest.approx(
        _expected_value(9.0, base_roe, k, out["growth"], 5)
    )
    assert out["sensitivities"]["falloff_long"] == pytest.approx(
        _expected_value(9.0, base_roe, k, out["growth"], 15)
    )
    below = bank_module.value_bank(replace(inputs, price=5.0), policy, equity_policy, macro)
    assert below["conclusion"] == "candidate_buy_point"
    above = bank_module.value_bank(
        replace(inputs, price=out["values"]["optimistic"] + 1.0), policy, equity_policy, macro
    )
    assert above["conclusion"] == "avoid"
    middle = bank_module.value_bank(
        replace(inputs, price=(out["values"]["pessimistic"] + out["values"]["optimistic"]) / 2),
        policy, equity_policy, macro,
    )
    assert middle["conclusion"] == "wait"


def test_bank_cycle_insufficient_is_undetermined(monkeypatch):
    bank_module, policy, equity_policy, macro, inputs = _fixture(monkeypatch)
    short = _cycle_rows()["600036"][-6:]
    monkeypatch.setattr(bank_module, "_cycle_rows", lambda: {"600036": short})
    out = bank_module.value_bank(inputs, policy, equity_policy, macro)
    assert out["cycle"]["insufficient"] is True
    assert any("周期数据不足" in reason for reason in out["reasons"])
    assert out["conclusion"] == "undetermined"


def test_bank_policy_v22_is_draft_after_review_rejection():
    policy = json.loads(
        (ROOT / "data/policies/bank-valuation-v2.2.json").read_text(encoding="utf-8")
    )
    assert policy["status"] == "draft_unapproved" and policy["approved"] is False
    assert policy["supersedes"] == ["bank-valuation-v2.1"]
    assert "approved_by" not in policy and "approval_date" not in policy
    approval = policy["approval"]
    assert "approved_by" not in approval and "approved_at" not in approval
    assert approval["review_status"] == "independent_review_rejected"
    assert "独立审查未通过" in approval["decision"]
    assert any("2026-11-25 独立审查未通过，按修订 3 重做" in note for note in policy["notes"])
    parameters = policy["parameters"]
    assert parameters["provision_gap"]["lgd"] == 0.45
    assert parameters["provision_gap"]["corporate_tax_rate"] == 0.25
    assert parameters["credit_cost"]["window_years"] == 10
    assert parameters["credit_cost"]["worst_years"] == 3
    assert parameters["credit_cost"]["best_years"] == 3
    assert parameters["excess_return_falloff"]["years"] == 10
    assert parameters["excess_return_falloff"]["years_sensitivity"] == [5, 15]
    rule = parameters["excess_return_falloff"]["rule"]
    assert "ROE ÷ k" in rule and "不给价" in rule
    assert "修订 2" in parameters["excess_return_falloff"]["rule_source"]
    assert "ROE ÷ k" in policy["method"]["note"]
    assert parameters["cost_of_equity"]["bank_premium"] == 0.02
    assert parameters["cost_of_equity"]["premium_sensitivity"] == [0.01, 0.03]
    for name, node in parameters.items():
        assert "basis" in node, name
    assert not (ROOT / "data/policies/bank-valuation-v2.1.json").exists()


def test_bank_history_position_uses_same_source(card):
    manifest = json.loads(
        (ROOT / "data/bank-pool/valuation-v2/manifest.json").read_text(encoding="utf-8")
    )
    assert any("value_analysis" in source for source in manifest["sources"])
    assert any("dividend" in source for source in manifest["sources"])
    inputs = read_table(ROOT / "data/bank-pool/valuation-v2/inputs.csv.gz")
    ok = [row for row in inputs if row["history_status"] == "ok"]
    assert ok and all(int(float(row["history_months"])) >= 60 for row in ok)
    # 银行卡片已不展示历史位置（只留报表事实），直接核数据层的同一取数。
    from engine.valuation import bank as bank_module

    text = bank_module.one_line("600036")
    for word in ("市净率处于近 10 年", "股息率处于", "东方财富市场市净率", "未做换算"):
        assert word in text, word
    assert "不足 5 年" in bank_module.one_line("001227")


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


def test_review_note_and_bank_policy_status(card, service):
    text = card("招商银行怎么样").markdown
    assert BANK_VALUATION_REVIEW_NOTE in text
    from engine.app import status_cards

    payload = status_cards.status_data(service)
    assert payload["bank_valuation"]["approved_at"] is None
    assert payload["bank_valuation"]["review_date"] is None

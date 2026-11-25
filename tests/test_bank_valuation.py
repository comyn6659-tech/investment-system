"""银行专用估值 v2.2 测试：正常化 ROE、拨备缺口、三档价值与政策口径，全部用夹具手算核对。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from engine.app.bank_cards import bank_indicator, bank_inputs, bank_ownership
from engine.app.formatting import BANK_VALUATION_REVIEW_NOTE
from engine.pools.tables import read_table
from engine.valuation.macro import load_macro_series, resolve_policy_series_file
from engine.valuation.policy import load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent
YEARS = tuple(range(2015, 2026))
IMPAIRMENT = (10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 22.0, 24.0, 26.0, 28.0, 30.0)


def _cycle_rows(*, overdue: float = 30.0) -> dict[str, list[dict]]:
    """两家银行的周期夹具：贷款恒为 1000，减值从 10 递增到 30（单位为与贷款相同的亿元）。"""
    rows = []
    for year, impairment in zip(YEARS, IMPAIRMENT):
        rows.append({
            "code": "600036", "fiscal_year": str(year), "impairment_loss": str(impairment),
            "operate_profit": "100", "income_tax": "20", "parent_netprofit": "75",
            "loan_advance": "1000", "npl": "20", "overdue_loans": str(overdue),
            "loan_provision_ratio": "2.0",
        })
    second = [dict(row, code="601166", overdue_loans="100") for row in rows]
    return {"600036": rows, "601166": second}


def _fixture(monkeypatch):
    from engine.valuation import bank as bank_module

    monkeypatch.setattr(bank_module, "_cycle_rows", lambda: _cycle_rows())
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
    """测试里独立写一遍公式：调整后每股净资产 + 线性回落的超额回报现值。"""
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
    for name in ("pessimistic", "base", "optimistic"):
        expected = _expected_value(9.0, out["roe"][name], k, g, 10)
        assert out["values"][name] == pytest.approx(expected), name
    assert out["threshold_price"] == out["values"]["pessimistic"]
    assert out["risk_free"] + out["equity_risk_premium"] + 0.02 == pytest.approx(k)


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


def test_bank_policy_v22_is_approved_and_replaces_v21():
    policy = json.loads(
        (ROOT / "data/policies/bank-valuation-v2.2.json").read_text(encoding="utf-8")
    )
    assert policy["status"] == "approved" and policy["approved"] is True
    assert policy["supersedes"] == ["bank-valuation-v2.1"]
    approval = policy["approval"]
    assert approval["approved_at"] == "2026-11-25" and approval["next_review"] == "2027-05-31"
    assert "11-25" in approval["decision"] and "其他 AI 审查" in approval["decision"]
    parameters = policy["parameters"]
    assert parameters["provision_gap"]["lgd"] == 0.45
    assert parameters["provision_gap"]["corporate_tax_rate"] == 0.25
    assert parameters["credit_cost"]["window_years"] == 10
    assert parameters["credit_cost"]["worst_years"] == 3
    assert parameters["credit_cost"]["best_years"] == 3
    assert parameters["excess_return_falloff"]["years"] == 10
    assert parameters["excess_return_falloff"]["years_sensitivity"] == [5, 15]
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


def test_review_note_and_bank_policy_status(card, service):
    text = card("招商银行怎么样").markdown
    assert BANK_VALUATION_REVIEW_NOTE in text
    from engine.app import status_cards

    payload = status_cards.status_data(service)
    assert payload["bank_valuation"]["approved_at"] == "2026-11-25"
    assert payload["bank_valuation"]["review_date"] == "2027-05-31"

"""估值内核、两层价值、个股政策、模型适用性、周期清单与固定池报告的测试。"""
from __future__ import annotations

import copy
import inspect
import json
from datetime import date
from types import SimpleNamespace

import pytest

from engine.app.service import AskService
from engine.data.financials_dividends import DividendRecord, build_dividend_book
from engine.data.financials_periods import parse_period
from engine.valuation import grading, guardrails, reason_codes as rc
from engine.valuation.approximations import approximations, deduct_from_values
from engine.valuation.batch import BatchStore, build_snapshot, load_evidence
from engine.valuation.company import CompanyInputs
from engine.valuation.discount import build_discount
from engine.valuation.errors import PolicyModelError, ValuationError
from engine.valuation.evidence import (
    SELECTION_POLICY, AnnualPoint, BusinessEvidence, SelectionMetrics, Segment,
    classify_family, decide, match_industry)
from engine.valuation.macro import load_macro_series, normalized_risk_free
from engine.valuation.model import EquityBridge, present_value
from engine.valuation.pipeline import evaluate_company
from engine.valuation.policy import EquityPolicy, PolicyError, load_policy
from engine.valuation.two_layer import (
    buy_line_value, competitive_years, normalized_nopat, sensitivities, two_layer_values,
    value_chain)

VALUES = {"pessimistic": 100.0, "base": 120.0, "optimistic": 150.0}
BUY_LINE = 110.0  # 盈利能力价值 ＋ 50% × 增长价值
RISK_FREE = 0.0276


def _inputs(**overrides) -> CompanyInputs:
    base = dict(
        instrument_id="EQUITY:TEST.SH", base_year=2025, shares=100.0, price=10.0, revenue=1000.0,
        ebit_margin=0.2, ebit_margin_years=("2025", "2024", "2023"), tax_rate=0.25,
        tax_rate_years=("2025", "2024", "2023"), payout=0.5, payout_years=(2025, 2024, 2023),
        roe_latest=0.15, roe_5y=0.18, revenue_cagr5=0.05,
        year1_growth=0.05, year1_basis="test", debt=100.0, average_debt=150.0, interest_expense=5.0,
        debt_components={"short_loan": 100.0}, missing_debt_components=(), monetary_funds=100.0,
        cash_equivalents_end=40.0, cash_equivalents_basis="END_CCE", non_cash_equivalents=60.0,
        operating_cash_need=20.0, available_cash=20.0, minority_equity=0.0, net_profit=100.0,
        net_profit_parent=100.0, minority_profit=0.0, loan_advance=None, accept_deposit_interbank=None,
        total_assets=2000.0, ocf_5y=600.0, profit_5y=500.0, loss_years=0, available_years=11,
        ebitda=300.0, notes=(), loss_missing_10=(), loss_missing_7=(), ocf_missing_years=(),
        dividend_missing_years=(), payout_missing_years=(),
    )
    return CompanyInputs(**{**base, **overrides})


def _record(kind, per_10, fiscal_label, ex_date, status="实施") -> DividendRecord:
    return DividendRecord(fact_id=f"div.{fiscal_label}.{kind}", fiscal_year=None,
                          fiscal_label=fiscal_label, kind=kind, per_10=per_10, ex_date=ex_date,
                          announce_date="2025-01-01", status=status)


def _grade(policy, *, unquantified=(), **overrides):
    return grading.evaluate_grade(
        policy, inputs=_inputs(**overrides), approximation_unquantified=unquantified)


def _conclude(policy, price, *, grade="A", status="complete", values=VALUES):
    return grading.conclude(policy, grade=grade, status=status, price=price, values=values)


def _evidence(industry, segments=(), annual=()):
    return BusinessEvidence(
        instrument_id="EQUITY:000000.SH", display_name="测试标的", as_of="2026-11-10",
        version="2026-11-10", prepared_at="2026-11-11T00:00:00+08:00", industry_clue=industry,
        segments=tuple(Segment(segment=name, revenue_share=share) for name, share in segments),
        regional_segments=(),
        annual=tuple(AnnualPoint(fiscal_year=y, revenue=r, net_profit_parent=p) for y, r, p in annual),
        sources=({"evidence_id": "ev-test", "kind": "vendor_api"},))


def _metrics(**overrides) -> SelectionMetrics:
    base = dict(capex_intensity=0.02, cash_conversion=0.9, payout_latest=0.5, payout_mean_3y=0.5,
                dividend_years_observed=3, dividend_stability_cv=0.05)
    return SelectionMetrics(**{**base, **overrides})


# --- 折现数学内核 -----------------------------------------------------------
def test_present_value_matches_hand_calculation():
    cases = (([100.0], 0.10, 100 / 1.1), ([100.0] * 3, 0.10, sum(100 / 1.1**t for t in range(1, 4))),
             ([-50.0, 100.0], 0.10, -50 / 1.1 + 100 / 1.1**2))
    for flows, rate, expected in cases:
        assert present_value(flows, rate) == pytest.approx(expected, rel=1e-12)


def test_equity_bridge_math_and_validation():
    bridge = EquityBridge(debt=300.0, cash=100.0, non_operating_assets=20.0,
                          minority_interest=50.0, shares=100.0)
    assert bridge.equity_value(1000.0) == pytest.approx(1000 - 300 + 100 + 20 - 50)
    assert bridge.value_per_share(1000.0) == pytest.approx(7.70)
    assert (EquityBridge(debt=400.0, cash=100.0, shares=100.0).equity_value(1000.0),
            EquityBridge(debt=300.0, cash=150.0, shares=100.0).equity_value(1000.0),
            EquityBridge(shares=200.0).value_per_share(1000.0)) == pytest.approx((700.0, 850.0, 5.0))
    with pytest.raises(TypeError):
        EquityBridge(net_debt=200.0, shares=100.0)  # type: ignore[call-arg]
    assert EquityBridge(debt=300.0, cash=100.0, shares=1.0).net_debt == pytest.approx(200.0)
    for bad, code in (({"debt": -1.0}, "BRIDGE_ITEM_INVALID"), ({"shares": 0.0}, "SHARE_COUNT_INVALID"),
                      ({"shares": -5.0}, "SHARE_COUNT_INVALID")):
        with pytest.raises(ValuationError) as excinfo:
            EquityBridge(**bad)
        assert excinfo.value.code == code


def test_kernel_rejects_non_finite_inputs():
    for flows, rate, code in (([float("nan")], 0.10, "CASH_FLOW_NOT_FINITE"),
                              ([float("inf")], 0.10, "CASH_FLOW_NOT_FINITE"),
                              ([float("-inf")], 0.10, "CASH_FLOW_NOT_FINITE"),
                              ([100.0], float("nan"), "RATE_NOT_FINITE")):
        with pytest.raises(ValuationError) as excinfo:
            present_value(flows, rate)
        assert excinfo.value.code == code


# --- 两层价值（条目二～四） --------------------------------------------------
def _discount(policy, inputs):
    return build_discount(policy, inputs, risk_free=RISK_FREE)


def test_profitability_value_is_nopat_over_wacc_plus_bridge(policy):
    inputs = _inputs()
    discount = _discount(policy, inputs)
    normalized = min(inputs.revenue, inputs.revenue * (1 + inputs.year1_growth))
    nopat0 = normalized * inputs.ebit_margin * (1 - inputs.tax_rate)
    expected = (nopat0 / discount.wacc + inputs.available_cash - inputs.debt
                - max(0.0, inputs.minority_equity)) / inputs.shares
    result = two_layer_values(policy, inputs, discount, ("quality",))
    assert result.values["pessimistic"] == pytest.approx(expected, rel=1e-12)
    assert result.normalized_nopat == pytest.approx(nopat0)
    assert result.buy_line == pytest.approx(buy_line_value(policy, result.values))


def test_normalized_revenue_only_revises_down_not_up():
    """一年下滑不再外推：只把当年下滑算进基期，不假设反弹、也不外推成 5 年。"""
    down = _inputs(year1_growth=-0.37, revenue=1000.0)
    nopat, source, note = normalized_nopat(_policy(), down)
    assert "min(" in source and note.startswith("正常化营收 = min")
    assert nopat == pytest.approx(1000.0 * 0.63 * 0.2 * 0.75)
    up = _inputs(year1_growth=0.30, revenue=1000.0)
    assert normalized_nopat(_policy(), up)[0] == pytest.approx(1000.0 * 0.2 * 0.75)


def _policy():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    return load_policy(root / "data/policies/equity-policy-v1.3.json")


def test_growth_chain_falls_back_and_terminal_growth_matches_hand_calculation():
    """第 t 年增速与新增回报线性回落；第 N 年后终值＝NOPAT_N × (1+2%) ÷ WACC。"""
    nopat0, wacc, roic0, g0, years, g_term = 100.0, 0.08, 0.18, 0.05, 3, 0.02
    total, beyond, _rows = 0.0, 0.0, []
    nopat, pv_sum = nopat0, 0.0
    for t in range(1, years + 1):
        growth = g0 + (g_term - g0) * (t - 1) / max(years - 1, 1)
        roic = roic0 + (wacc - roic0) * t / years
        nopat *= 1 + growth
        pv = nopat * (1 - growth / roic) / (1 + wacc) ** t
        pv_sum += pv
        if t <= 5:
            beyond += pv
    terminal_pv = nopat * (1 + g_term) / wacc / (1 + wacc) ** years
    expected = pv_sum + terminal_pv
    chain = value_chain(nopat0, wacc=wacc, roic0=roic0, growth0=g0, years=years,
                        terminal_growth=g_term)
    assert chain.enterprise_value == pytest.approx(expected, rel=1e-12)
    assert chain.beyond_five_years == pytest.approx(expected - beyond, rel=1e-12)


def test_roic_not_above_wacc_makes_growth_value_zero(policy):
    inputs = _inputs(roe_5y=0.05)
    discount = _discount(policy, inputs)
    result = two_layer_values(policy, inputs, discount, ("quality",))
    assert discount.wacc > inputs.roe_5y
    assert result.growth_value == pytest.approx(0.0)
    assert result.values["base"] == pytest.approx(result.values["pessimistic"])
    assert result.buy_line == pytest.approx(result.values["pessimistic"])


def test_outside_pool_has_no_growth_value_in_any_tier(policy):
    """审查 3-4：池外公司 N＝0，乐观档也不计增长（三档同值）。"""
    inputs = _inputs()
    discount = _discount(policy, inputs)
    years, _note = competitive_years(policy, ())
    assert years == 0
    result = two_layer_values(policy, inputs, discount, ())
    assert result.values["base"] == pytest.approx(result.values["pessimistic"])
    assert result.values["optimistic"] == pytest.approx(result.values["pessimistic"])
    assert result.buy_line == pytest.approx(result.values["pessimistic"])
    assert result.optimistic.years == 0
    assert result.growth_value == pytest.approx(0.0)


def test_pool_evidence_sets_competitive_years(policy):
    assert competitive_years(policy, ("quality",))[0] == 10
    assert competitive_years(policy, ("income",))[0] == 5
    assert competitive_years(policy, ("quality", "income"))[0] == 10
    assert competitive_years(policy, ("bank",))[0] == 0


def test_three_tiers_are_ordered_and_buy_line_sits_between(policy):
    inputs = _inputs()
    discount = _discount(policy, inputs)
    result = two_layer_values(policy, inputs, discount, ("quality",))
    values = result.values
    tolerance = 1e-9
    assert values["pessimistic"] - tolerance <= result.buy_line <= values["base"] + tolerance
    assert values["pessimistic"] - tolerance <= values["base"] <= values["optimistic"] + tolerance
    assert result.growth_value > 0
    assert 0.0 < result.growth_value_share < 1.0


def test_wacc_and_competitive_year_sensitivities(policy):
    inputs = _inputs()
    discount = _discount(policy, inputs)
    rows = sensitivities(policy, inputs, discount, ("quality",))
    values = {(row["variable"], round(row["delta"], 6)): row for row in rows}
    assert set(values) == {
        ("discount_rate", -0.01), ("discount_rate", 0.01),
        ("competitive_years", -5.0), ("competitive_years", 5.0)}
    assert values[("discount_rate", -0.01)]["value_per_share"] > values[("discount_rate", 0.01)]["value_per_share"]
    assert values[("competitive_years", -5.0)]["value_per_share"] < values[("competitive_years", 5.0)]["value_per_share"]
    outside = sensitivities(policy, inputs, discount, ())
    not_applicable = [row for row in outside if row["variable"] == "competitive_years" and row["delta"] < 0]
    assert not_applicable[0]["value_per_share"] is None and "不适用" in not_applicable[0]["note"]


def test_two_layer_rejects_non_positive_normalized_profit(policy):
    inputs = _inputs(ebit_margin=-0.1)
    assert normalized_nopat(policy, inputs)[0] < 0
    with pytest.raises(PolicyModelError):
        two_layer_values(policy, inputs, _discount(policy, inputs), ("quality",))


def test_guardrails_hit_on_non_positive_value_and_ytd_drop(policy):
    """v1.3：删远期占比护栏；基期异常新增「今年大幅下滑」一项（只看下滑）。"""
    assert guardrails.profitability_guardrail(0.0)[0]["code"] == rc.PESSIMISTIC_VALUE_NONPOSITIVE
    assert guardrails.profitability_guardrail(1.0) == []
    hit = guardrails.base_year_anomaly(
        policy, revenue_yoy=None, profit_yoy=None,
        ytd_revenue_yoy=-0.45, ytd_profit_yoy=None,
    )
    assert any("今年累计营业收入" in item for item in hit)
    assert guardrails.base_year_anomaly(
        policy, revenue_yoy=0.50, profit_yoy=0.0,
        ytd_revenue_yoy=-0.39, ytd_profit_yoy=0.70,
    ) == ["营业收入同比 50.0%"]


# --- 个股政策 ---------------------------------------------------------------
def test_policy_is_pending_review_and_single_source_of_truth(policy, project_root):
    assert policy.status == "pending_review" and policy.approved is False
    assert policy.policy_id == "equity-policy-v1.3"
    tampered = copy.deepcopy(policy.data)
    tampered.update(approved=True)
    assert any("approved" in problem
               for problem in EquityPolicy(data=tampered, path="mem").validate())

    def walk(node, path):
        if not isinstance(node, dict):
            return []
        if "basis" in node or "source" in node:
            return [] if node.get("basis") or node.get("source") else [path]
        return [hit for key, value in node.items() for hit in walk(value, f"{path}.{key}")]

    assert walk(policy.data["parameters"], "parameters") == []
    with pytest.raises(PolicyError):
        policy.value("discount_rate.not_a_parameter")
    for name in ("policy.py", "inputs.py", "grading.py", "pipeline.py"):
        source = (project_root / "engine" / "valuation" / name).read_text(encoding="utf-8")
        for literal in ("0.0514", "0.40", "0.25", "0.015", "0.025", "0.8", "0.6"):
            assert literal not in source, f"{name} 出现政策数字 {literal}"
    decisions = policy.data.get("designer_decisions_2026_11_27") or []
    assert len(decisions) == 4 and any("两层价值" in item["item"] for item in decisions)
    assert (policy.value("quality.leverage_guardrail"), policy.value("reporting.base_year_anomaly.revenue_yoy_abs"),
            policy.value("reporting.base_year_anomaly.profit_yoy_abs")) == pytest.approx((0.50, 0.40, 0.60))
    assert policy.node("quality.leverage_guardrail")["basis"]
    years = policy.node("competitive_advantage.years_by_pool")
    assert (years["quality"], years["income"], years["outside"]) == (10, 5, 0)
    assert policy.value("two_layer.buy_line_growth_weight") == pytest.approx(0.5)
    assert policy.value("critical.distance_threshold") == pytest.approx(0.05)
    assert policy.value("sensitivity.discount_rate_delta") == pytest.approx(0.01)
    assert int(policy.value("sensitivity.competitive_years_delta")) == 5
    assert policy.value("competitive_advantage.terminal_growth") == pytest.approx(0.02)
    assert policy.value("competitive_advantage.optimistic_growth_delta") == pytest.approx(0.02)
    assert int(policy.value("competitive_advantage.optimistic_years_add")) == 5


def test_discount_rate_and_risk_free_inputs_match_policy(policy):
    inputs = _inputs()
    discount = build_discount(policy, inputs, risk_free=RISK_FREE)
    ke = RISK_FREE + 0.0514
    market_cap, net_debt = inputs.price * inputs.shares, inputs.debt - inputs.available_cash
    equity_weight = market_cap / (market_cap + net_debt)
    expected_wacc = equity_weight * ke + (1 - equity_weight) * (5.0 / 150.0) * (1 - 0.25)
    assert (discount.cost_of_equity, discount.cost_of_debt, discount.company_premium) == pytest.approx(
        (ke, 5.0 / 150.0, 0.0))
    assert (discount.equity_weight, discount.wacc) == pytest.approx((equity_weight, expected_wacc))
    floored = build_discount(policy, _inputs(interest_expense=1.0, average_debt=1000.0),
                             risk_free=RISK_FREE)
    assert floored.cost_of_debt == pytest.approx(RISK_FREE) and any("下限" in n for n in floored.notes)
    net_cash = build_discount(policy, _inputs(debt=100.0, available_cash=100.0), risk_free=RISK_FREE)
    assert (net_cash.net_debt, net_cash.debt_weight) == pytest.approx((0.0, 0.0))
    assert net_cash.wacc == pytest.approx(net_cash.cost_of_equity)
    assert build_discount(policy, _inputs(debt=100.0, available_cash=150.0),
                          risk_free=RISK_FREE).net_debt == 0.0
    tiny = build_discount(policy, _inputs(debt=1.0, available_cash=0.0, price=100.0, shares=1000.0),
                          risk_free=RISK_FREE)
    assert tiny.debt_weight < 0.01 and tiny.cost_of_debt_display == "不适用（债务可忽略）"
    observations = [{"date": f"{2016 + i // 12}-{i % 12 + 1:02d}-28", "value_pct": 3.0}
                    for i in range(120)]
    result = normalized_risk_free(policy, {"series_id": "macro-test",
                                           "latest": {"date": "2026-11-11", "value_pct": 1.60},
                                           "month_end_observations": observations})
    assert result["month_end_mean"]["months"] == 120
    assert (result["normalized_pct"], result["normalized"]) == pytest.approx((3.0, 0.03))
    assert result["chosen_because"] == "month_end_mean"


# --- 等级与结论 -------------------------------------------------------------
@pytest.mark.parametrize(("overrides", "expected_grade"), [
    ({}, "A"),
    ({"ocf_5y": 300.0}, "B"),
    ({"ocf_5y": 250.0}, "C"),
    ({"ebitda": 40.0}, "B"),
    ({"loss_years": 2, "loss_years_7": 0}, "B"),
    ({"loss_years": 2, "loss_years_7": 2}, "C"),
])
def test_grade_boundaries_follow_policy_thresholds(policy, overrides, expected_grade):
    result = _grade(policy, **overrides)
    assert result.grade == expected_grade
    assert expected_grade != "A" or all(condition.passed for condition in result.conditions_a)
    assert "margin_of_safety" not in result.to_dict()


def test_grade_approx_condition_only_counts_unquantified_items(policy):
    """条目五第 2 条：可量化的近似项直接扣价值，只有无法量化的项目才判不通过。"""
    passed = _grade(policy)
    assert passed.grade == "A"
    assert "approximation_impact" not in passed.unmet
    failed = _grade(policy, unquantified=("restricted_cash",))
    assert failed.grade == "C" and "approximation_impact" in failed.unmet
    assert "分红" not in "".join(failed.unmet)


def test_grade_nearest_threshold_alert(policy):
    at_ten = _grade(policy, ocf_5y=330.0)
    assert at_ten.grade == "B" and at_ten.nearest["condition"] == "ocf_to_profit"
    assert at_ten.nearest["distance"] == pytest.approx(0.1) and at_ten.nearest["alert"] is False
    below_ten = _grade(policy, ocf_5y=320.0)
    assert below_ten.nearest["alert"] is True and below_ten.nearest["label"] == "临界"


@pytest.mark.parametrize(("price", "expected"), [
    (BUY_LINE - 0.01, "candidate_buy_point"),
    (BUY_LINE, "candidate_buy_point"),
    (BUY_LINE + 0.01, "wait"),
    (VALUES["optimistic"], "wait"),
    (VALUES["optimistic"] + 0.01, "avoid"),
])
def test_conclusion_boundaries_follow_buy_line_and_optimistic_value(policy, price, expected):
    assert _conclude(policy, price)["conclusion"] == expected
    for grade, status in (("C", "complete"), ("A", "partial"),
                          ("B", "insufficient_data"), ("A", "unsupported")):
        assert _conclude(policy, BUY_LINE - 1.0, grade=grade, status=status)["conclusion"] == "undetermined"


def test_conclusion_thresholds_expose_buy_line(policy):
    thresholds = _conclude(policy, 100.0)["thresholds"]
    assert thresholds["candidate_entry_price"] == pytest.approx(BUY_LINE)
    assert thresholds["binding_condition"] == "buy_line"
    assert "盈利能力价值" in thresholds["binding_condition_text"]
    assert (thresholds["profitability_value"], thresholds["base_value"],
            thresholds["optimistic_value"]) == pytest.approx((100.0, 120.0, 150.0))


def test_approximations_follow_disclosure_and_direction(policy):
    """少数股东不在这里：只披露非现金货币资金等口径差异，少数股东价值按利润占比分。"""
    result = approximations(policy, inputs=_inputs(), base_value=10.0, bridge=None)
    non_cash = next(item for item in result["items"] if item["name"] == "non_cash_equivalents")
    assert non_cash["direction"] == "disclose_only"
    assert (result["counted_total_per_share"], result["disclosed_total_per_share"]) == pytest.approx((0.0, 0.6))
    minority = _inputs(minority_equity=10.0, minority_profit=10.0,
                       net_profit=110.0, net_profit_parent=100.0)
    with_minority = approximations(policy, inputs=minority, base_value=10.0, bridge=None)
    assert not [item for item in with_minority["items"] if "minority" in item["name"]]
    assert with_minority["counted_total_per_share"] == pytest.approx(0.0)


def test_missing_operating_fields_count_in_grade_not_just_disclosed(policy):
    """缺经营性科目：现金未扣经营性占用，列为「计入等级、无法量化」的近似项。

    v1.3 条目五：只有无法量化的**计入项**才判不通过；把它写成只披露项会让缺数据的公司
    照样拿 A/B，和草案「按条目五降级」不符。这里锁 direction / quantified 与归属。
    """
    result = approximations(
        policy, inputs=_inputs(operating_fields_missing=True), base_value=10.0, bridge=None)
    item = next(item for item in result["items"] if item["name"] == "operating_liabilities")
    assert (item["direction"], item["quantified"]) == ("counted", False)
    assert "operating_liabilities" in result["unquantified"]
    assert "operating_liabilities" not in result["unquantified_disclosed"]
    assert result["counted_total_per_share"] == pytest.approx(0.0)


def test_quantified_approximations_are_deducted_from_all_three_tiers(policy):
    """条目五第 2 条：已量化、使价值变低的近似项直接从三档价值扣减（手算核对）。"""
    inputs = _inputs(non_cash_equivalents=0.0, loan_advance=1200.0,
                     accept_deposit_interbank=800.0, total_assets=2000.0)
    bridge = SimpleNamespace(reconciliation_gap=50.0, fcff=200.0)
    result = approximations(policy, inputs=inputs, base_value=10.0, bridge=bridge)
    # 金融子公司影响 = |勾稽差额 50| ÷ |FCFF 200| × 基准价值 10 = 2.5 元/股
    assert result["counted_total_per_share"] == pytest.approx(2.5)
    values = {"pessimistic": 8.0, "base": 10.0, "optimistic": 12.0}
    assert deduct_from_values(values, result) == pytest.approx(
        {"pessimistic": 5.5, "base": 7.5, "optimistic": 9.5})
    assert deduct_from_values(values, {"counted_total_per_share": 0.0}) == values
    # 无法量化的项目没有金额，不扣价值
    unquantified = {"counted_total_per_share": 0.0, "unquantified": ["financial_subsidiary"]}
    assert deduct_from_values(values, unquantified) == values


def test_minority_profit_share_keeps_all_three_tiers_positive(policy):
    """少数股东占比高时：合并股权价值按利润占比分给母公司，三档都为正且有序。"""
    inputs = _inputs(shares=100.0, debt=100.0, available_cash=20.0,
                     minority_equity=2000.0, net_profit=100.0, net_profit_parent=10.0,
                     minority_profit=90.0)
    discount = _discount(policy, inputs)
    result = two_layer_values(policy, inputs, discount, ("quality",))
    consolidated = (result.normalized_nopat / discount.wacc
                    + inputs.available_cash - inputs.debt) / inputs.shares
    assert result.parent.profit_share == pytest.approx(0.1)
    assert result.values["pessimistic"] == pytest.approx(consolidated * 0.1)
    # 旧口径按账面扣少数股东会变成负值：这正是本次改口径要避免的
    assert consolidated - inputs.minority_equity / inputs.shares < 0
    assert 0.0 < result.values["pessimistic"] <= result.values["base"] <= result.values["optimistic"]
    assert any("母公司按利润占比" in note for note in result.notes)


def test_minority_falls_back_to_book_when_profit_ratio_missing(policy):
    """净利润缺失或不为正时按账面扣少数股东，并在说明里写明；负值按 0。"""
    for overrides in (
        {"net_profit": None, "net_profit_parent": None, "minority_profit": None},
        {"net_profit": -5.0, "net_profit_parent": -4.0, "minority_profit": -1.0},
    ):
        inputs = _inputs(shares=100.0, debt=100.0, available_cash=20.0,
                         minority_equity=100.0, **overrides)
        discount = _discount(policy, inputs)
        result = two_layer_values(policy, inputs, discount, ("quality",))
        expected = (result.normalized_nopat / discount.wacc
                    + inputs.available_cash - inputs.debt - 100.0) / inputs.shares
        assert result.parent.profit_share is None
        assert result.values["pessimistic"] == pytest.approx(expected)
        assert any("按账面扣少数股东权益" in note for note in result.notes)
    negative = _inputs(shares=100.0, debt=100.0, available_cash=20.0, minority_equity=-50.0,
                       net_profit=-5.0, net_profit_parent=-4.0, minority_profit=-1.0)
    result = two_layer_values(policy, negative, _discount(policy, negative), ("quality",))
    expected = (result.normalized_nopat / _discount(policy, negative).wacc
                + negative.available_cash - negative.debt) / negative.shares
    assert result.values["pessimistic"] == pytest.approx(expected)
    assert any("负值按 0" in note for note in result.notes)


def test_dividend_warning_replaces_the_grading_condition():
    """条目五第 3 条：分红超过经营现金流减资本开支只做卡片警示，不再影响等级。"""
    from engine.app.stock_cards import dividend_warning_line

    record = {"dividend_warning": {"window_years": 3, "dividends": 12e8,
                                   "ocf_minus_capex": 5e8, "excess": 7e8}}
    line = dividend_warning_line(record)
    assert line and "近 3 年分红合计超过经营现金流减资本开支" in line
    assert "分红可能难以维持" in line and "亿元" in line
    assert dividend_warning_line({}) is None


def test_dividend_book_summing_special_ltm_and_ex_date_rules():
    book = build_dividend_book([_record("年度分红", 7.33, "2024年报", "2025-07-18"),
                                _record("季度分红", 2.10, "2024三季报", "2025-01-24")], as_of="2026-11-10")
    assert book.year(2024).ordinary_per_share == pytest.approx(0.943)
    assert book.year(2024).has_annual_final is True
    ltm = build_dividend_book([_record("年度分红", 7.0, "2023年报", "2024-07-19"),
                               _record("年度分红", 7.9, "2025年报", "2026-07-17")], as_of="2026-11-10")
    assert (ltm.ltm_paid_per_share, ltm.year(2023).ordinary_per_share) == pytest.approx((0.79, 0.70))
    special = build_dividend_book([_record("年度分红", 30.876, "2023年报", "2024-06-19"),
                                   _record("特别分红", 19.106, None, "2023-12-20")], as_of="2026-11-10")
    entry = special.year(2023)
    assert (entry.ordinary_per_share, entry.special_per_share) == pytest.approx((3.0876, 0.0))
    assert special.unlabeled_special[0].per_share == pytest.approx(1.9106)
    other = build_dividend_book([_record("股改分红", 5.91, "2006年报", "2006-05-22")], as_of="2026-11-10")
    assert other.years == () and len(other.excluded_other_kinds) == 1
    planned = build_dividend_book([_record("年度分红", 5.0, "2025年报", "2026-12-01", status="预案")], as_of="2026-11-10")
    assert planned.ltm_paid_per_share is None and len(planned.excluded_not_implemented) == 1
    passed = build_dividend_book([_record("年度分红", 5.0, "2025年报", "2026-07-01", status="未取得")], as_of="2026-11-10")
    assert passed.ltm_paid_per_share == pytest.approx(0.5)
    assert "ex_date_passed" in passed.year(2025).components[0]["status"]


# --- 模型适用性 -------------------------------------------------------------
@pytest.mark.parametrize(("evidence_kwargs", "family", "signal"), [
    ({"industry": "银行Ⅱ", "segments": (("公司金融业务", 0.48), ("个人金融业务", 0.37))}, "bank", "industry"),
    ({"industry": "保险Ⅱ", "segments": (("寿险及健康险", 0.47), ("财产保险", 0.31), ("银行", 0.12))},
     "insurance", None),
    ({"industry": "证券Ⅱ", "segments": (("证券投资业务", 0.4),)}, "broker", None),
    ({"industry": "综合"}, "holding", None),
    ({"industry": "煤炭开采", "segments": (("煤炭收入", 0.58),),
      "annual": [(2020, 2332.0, 391.0), (2021, 3356.0, 500.0),
                 (2022, 3445.0, 696.0), (2025, 2949.0, 528.0)]},
     "cyclical", "industry_plus_revenue_volatility"),
    ({"industry": "煤炭开采", "annual": [(2020, 1000.0, 100.0), (2021, 1010.0, 101.0),
                                        (2022, 1020.0, 102.0)]}, "non_financial", None),
    ({"industry": "白酒Ⅱ", "annual": [(2023, 100.0, -5.0), (2024, 90.0, -20.0),
                                      (2025, 80.0, -30.0)]}, "distressed", None),
])
def test_family_classification_combines_industry_with_evidence(evidence_kwargs, family, signal):
    classified, reasons = classify_family(_evidence(**evidence_kwargs))
    assert classified == family
    if signal:
        assert reasons[0]["signal"] == signal


def test_cyclical_classification_records_matched_list_entry():
    family, reasons = classify_family(_evidence("化学原料", annual=[
        (2020, 100.0, 10.0), (2021, 140.0, 14.0), (2022, 110.0, 11.0), (2025, 150.0, 15.0)]))
    assert family == "cyclical"
    assert reasons[0]["observed"]["cyclical_list"]["list_id"] == "cyclical-industries-v2"
    stable = _evidence("化学原料", annual=[(2020, 100.0, 10.0), (2021, 101.0, 10.0),
                                          (2022, 102.0, 10.0)])
    assert classify_family(stable)[0] == "non_financial"


@pytest.mark.parametrize(("evidence_kwargs", "family"), [
    ({"industry": "保险Ⅱ", "segments": (("寿险及健康险", 0.5),)}, "insurance"),
    ({"industry": "证券Ⅱ", "segments": (("经纪业务", 0.4),)}, "broker"),
    ({"industry": "综合", "segments": (("投资收益", 0.9),)}, "holding"),
    ({"industry": "白酒Ⅱ", "annual": [(2024, 100.0, -10.0), (2025, 90.0, -20.0)]}, "distressed"),
])
def test_families_without_an_implemented_model_are_not_sent_to_dcf(evidence_kwargs, family):
    decision = decide(_evidence(**evidence_kwargs), _metrics())
    assert decision.status == "family_not_implemented" and decision.family == family
    assert decision.primary_model is None
    assert decision.applicable_model_category and decision.required_evidence_to_implement
    assert all(item.reason_code == rc.MODEL_FAMILY_NOT_IMPLEMENTED for item in decision.rejected)
    assert decision.to_dict()["status"] == "family_not_implemented"


@pytest.mark.parametrize(("industry", "metrics", "primary", "cross_check", "bank"), [
    ("白酒Ⅱ", {"capex_intensity": 0.02, "cash_conversion": 0.9},
     "equity_dcf_fcff", "equity_dividend_discount", False),
    ("电力", {"capex_intensity": 0.21, "cash_conversion": 0.9, "payout_mean_3y": 0.71},
     "equity_dividend_discount", "equity_dcf_fcff", False),
    ("银行Ⅱ", {}, "bank_dividend_discount", None, True),
])
def test_model_selection_routes_families(industry, metrics, primary, cross_check, bank):
    decision = decide(_evidence(industry), _metrics(**metrics))
    assert decision.status == "selected" and decision.primary_model == primary
    if cross_check:
        assert decision.cross_check_model == cross_check
    else:
        reasons = {item.model_id: item.reason_code for item in decision.rejected}
        assert (reasons["equity_dcf_fcff"], reasons["equity_dividend_discount"]) == (
            rc.MODEL_NOT_APPLICABLE_TO_BANK, rc.MODEL_NOT_APPLICABLE_TO_BANK)
    payload = decision.to_dict()
    assert payload["policy"]["status"] == "research_candidate_pending_approval"
    assert payload["policy"]["policy_version"] == SELECTION_POLICY["policy_version"]


def test_selection_is_price_independent_and_stops_at_insufficient_evidence():
    assert list(inspect.signature(decide).parameters) == ["evidence", "metrics"]
    first = decide(_evidence("白酒Ⅱ"), _metrics()).to_dict()["primary_model"]
    assert first == decide(_evidence("白酒Ⅱ"), _metrics()).to_dict()["primary_model"]
    missing, partial = decide(None, None), decide(_evidence("白酒Ⅱ"), None)
    assert (missing.status, missing.primary_model, missing.reasons[0]["signal"]) == (
        "insufficient_evidence", None, "business_evidence_missing")
    assert (partial.status, partial.primary_model, partial.reasons[-1]["signal"]) == (
        "insufficient_evidence", None, "operating_metrics_missing")
    with pytest.raises(ValuationError):
        parse_period("2025-05-31")


# --- 周期行业清单 -----------------------------------------------------------
def test_cyclical_list_is_versioned_and_matching_is_exact(project_root):
    payload = json.loads(
        (project_root / "data/policies/cyclical-industries-v2.json").read_text(encoding="utf-8"))
    assert payload["schema_version"] == "cyclical-industry-list/2" and payload["version"]
    assert "申万" in payload["basis"]["classification"]
    assert payload["basis"]["source_url"].startswith("http")
    names = {name for group in payload["groups"] for name in group.get("listed_names") or []}
    required = ("煤炭开采", "油气开采Ⅱ", "普钢", "特钢Ⅱ", "工业金属", "小金属", "能源金属",
                "贵金属", "化学原料", "化学纤维", "农化制品", "塑料", "橡胶", "化学制品", "水泥",
                "玻璃玻纤", "航运港口", "养殖业", "生猪养殖", "肉鸡养殖")
    assert set(required) <= names
    exact = match_industry("化学原料")
    assert exact and exact["group"] == "基础化工" and exact["matched_by"] == "exact_name"
    assert match_industry("基础化工 / 化学原料") is not None
    assert match_industry("化学制药") is None and match_industry("白酒Ⅱ") is None
    assert match_industry("装修建材") is not None
    assert match_industry("煤炭 / 动力煤 / 煤炭开采") is not None


def test_cyclical_rerun_records_changes_without_ledger_writes(project_root):
    payload = json.loads(
        (project_root / "data/pool-valuation/cyclical-rerun.json").read_text(encoding="utf-8"))
    assert payload["meta"]["cyclical_list"]["list_id"] == "cyclical-industries-v1"
    pool = payload["pool"]
    assert pool["total"] == 221 and set(row["code"] for row in pool["changes"]) == {"601216", "600486"}
    junzheng = {row["code"]: row for row in pool["changes"]}["601216"]
    assert junzheng["before"]["conclusion"] == "candidate_buy_point"
    assert (junzheng["after"]["conclusion"], junzheng["after"]["family"],
            junzheng["after"]["cyclical_list"]["matched_name"]) == ("undetermined", "cyclical", "化学原料")
    assert junzheng["prior_values"]["base"] > 0 and junzheng["industry"] == "化学原料"
    assert {"000920", "002749"} <= {row["code"] for row in pool["affected_not_changed"]}
    assert pool["ledger"]["added"] == [] and pool["ledger"]["conflicts"] == []
    assert payload["test_set"]["total"] == 30 and payload["test_set"]["changed_count"] == 0


def test_ask_card_uses_chinese_condition_names():
    service = AskService(allow_update=False, use_live_quotes=False, analysis_date=date(2026, 11, 14))
    text = service.ask("五粮液怎么样").markdown
    assert "最近一年的营业收入或利润同比变化过大" in text and "BASE_YEAR_ANOMALY" not in text


# --- 固定池估值与账本 -------------------------------------------------------
def test_pool_snapshot_and_live_600519_evaluation(policy, project_root):
    batch = BatchStore()
    manifest = batch.manifest
    assert manifest["schema_version"].startswith("quality-pool-snapshot/") and len(manifest["tables"]) >= 40
    assert manifest["total_bytes"] <= 200 * 1024 * 1024
    assert {"price", "shares"} <= {entry["kind"] for entry in manifest["tables"]}
    again = BatchStore()
    assert again.manifest["snapshot_id"] == manifest["snapshot_id"]
    snapshot = build_snapshot(batch, "600519")
    assert build_snapshot(again, "600519").snapshot_id == snapshot.snapshot_id
    for fact_id in ("fin.2025-12-31.revenue", "fin.2025-12-31.cash_equivalents_end", "profile.total_shares"):
        assert snapshot.fact(fact_id) is not None
    assert snapshot.fact("price.close").is_usable_number
    evidence = load_evidence("600519", name=batch.name_for("600519"),
                             industry=batch.industry_for("600519"), snapshot=snapshot)
    record = evaluate_company(
        policy, snapshot=snapshot, evidence=evidence, code="600519",
        pools=("quality", "income"),
        macro=load_macro_series(project_root / "data/macro/cn-10y-yield.json"))
    assert record["status"] in ("complete", "partial", "insufficient_data", "unsupported")
    if record["status"] in ("complete", "partial"):
        assert record["values"]["base"] > 0
        assert record["inputs"]["cash_equivalents_end"] is not None
        assert record["two_layer"]["normalized_nopat"] > 0
    assert record["trial_conclusion"]["is_trial_only"] is True
    assert record["trial_conclusion"]["label"] == "待审查结论（政策 equity-policy-v1.3，待独立审查）"


def test_committed_reports_and_ledger_are_unchanged(project_root):
    data = json.loads((project_root / "data/pool-valuation/pool-member-valuation.json")
                      .read_text(encoding="utf-8"))
    assert data["counts"]["pool_members"] == 221 and len(data["results"]) == 221
    banks = {str(row["code"]).zfill(6) for row in json.loads(
        (project_root / "data/bank-pool/report.json").read_text(encoding="utf-8"))["in_pool"]}
    assert not banks & {row["code"] for row in data["results"]}
    assert sum(data["counts"]["conclusions"].values()) == 221 and data["ranking"] and data["undetermined"]
    for row in data["ranking"]:
        assert row["distance"] is not None and row["grade"] in ("A", "B") and row["pools"]
    assert (data["ledger"]["eligible"], data["ledger"]["baseline_before"],
            data["ledger"]["conflicts"]) == (88, 7, 0)
    assert data["ledger"]["existing_before"] >= 95
    regression = json.loads(
        (project_root / "data/pool-valuation/regression-30.json").read_text(encoding="utf-8"))
    assert (regression["summary"]["total"], regression["summary"]["passed"]) == (30, 30)
    assert regression["summary"]["base_diff_max"] <= 0.01
    for row in regression["rows"]:
        assert row["same_status"] and row["same_grade"] and row["same_conclusion"]
        assert row["base_old"] is None and row["base_new"] is None or row["base_rel_diff"] <= 0.01
    ledger = project_root / "data/ledger/equity-conclusions.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["record_id"] for row in rows[:7]] == [
        "concl-88c210a0d4d016ad", "concl-402f8110bf6c09c4", "concl-9957b79d595a05ee",
        "concl-ee16b991cc71c1d4", "concl-15b01838a5625ad4", "concl-338475441bcaa58b",
        "concl-74cec2debd853d5d",
    ]
    assert len(rows) >= 7


# --- v1.3 §1 手算夹具：滚动 12 个月利润率与经营性占用 -------------------------
def _fake_fact(value):
    from types import SimpleNamespace

    return SimpleNamespace(is_usable_number=True, value=value)


def _fake_history(values):
    from types import SimpleNamespace

    def year(fiscal_year):
        numbers = values.get(fiscal_year)
        if numbers is None:
            return None
        return SimpleNamespace(number=lambda name: numbers.get(name))

    return SimpleNamespace(year=year)


def test_rolling_12m_margin_takes_lower_of_3y_average_and_actual():
    """最近 12 个月 ＝ 最近年报 ＋ 今年前三季度 − 去年前三季度；取较低者。"""
    from engine.valuation.inputs import _rolling_12m_margin

    history = _fake_history({2025: {"revenue": 1000.0, "pretax_profit": 120.0, "finance_expense": 0.0}})
    facts = {
        "fin.2026-09-30.revenue": 300.0, "fin.2025-09-30.revenue": 400.0,
        "fin.2026-09-30.pretax_profit": 50.0, "fin.2026-09-30.finance_expense": 0.0,
        "fin.2025-09-30.pretax_profit": 90.0, "fin.2025-09-30.finance_expense": 0.0,
        "fin.2026-09-30.net_profit_parent": 40.0, "fin.2025-09-30.net_profit_parent": 80.0,
    }

    class FakeSnapshot:
        def fact(self, fact_id):
            value = facts.get(fact_id)
            return None if value is None else _fake_fact(value)

    margin, ttm, rev_yoy, profit_yoy, note = _rolling_12m_margin(
        history, FakeSnapshot(), 2025, 0.20,
    )
    assert ttm == pytest.approx((120.0 + 50.0 - 90.0) / (1000.0 + 300.0 - 400.0))
    assert margin == pytest.approx(ttm)  # 比 3 年平均 20% 低 → 取 12 个月
    assert rev_yoy == pytest.approx(300.0 / 400.0 - 1.0)
    assert profit_yoy == pytest.approx(40.0 / 80.0 - 1.0)
    assert note == ""
    # 缺今年三季报：只用 3 年平均并注明。
    class EmptySnapshot:
        def fact(self, fact_id):
            return None

    margin2, ttm2, _r, _p, note2 = _rolling_12m_margin(history, EmptySnapshot(), 2025, 0.20)
    assert ttm2 is None and margin2 == pytest.approx(0.20) and "只用近 3 年平均" in note2


def test_operating_occupation_deducts_only_unused_liabilities():
    """中钢国际类：经营性负债减经营性资产，抵不掉的才占现金。"""
    from types import SimpleNamespace

    from engine.valuation.inputs import _operating_occupation

    def annual(**overrides):
        values = {
            "contract_liability": 50.0, "advance_receipts": 10.0, "prepayment": 5.0,
            "contract_asset": 3.0, "finance_receivables": 2.0,
            "receivables_notes": 20.0, "receivables": 10.0, "inventory": 15.0,
            "notes_payable": 40.0, "accounts_payable": 30.0,
        }
        values.update(overrides)
        return SimpleNamespace(number=lambda name: values.get(name))

    occupation, missing = _operating_occupation(annual())
    # 负债 40 + 50 + 10 = 100；经营性资产 20 + 2 + 5 + 3 + 15 = 45 → 占用 55。
    assert (occupation, missing) == (pytest.approx(55.0), False)
    # 只有应收大于应付时占用为 0（国药股份类）。
    cash_rich = annual(notes_payable=0.0, accounts_payable=0.0,
                       contract_liability=0.0, advance_receipts=0.0)
    assert _operating_occupation(cash_rich) == (0.0, False)
    # 5 个经营性科目整列为空（旧快照）→ 无法量化、不扣。
    old = annual(contract_liability=None, advance_receipts=None, prepayment=None,
                 contract_asset=None, finance_receivables=None)
    assert _operating_occupation(old) == (None, True)

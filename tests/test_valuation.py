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
from engine.valuation.batch import BatchStore, build_snapshot, load_evidence
from engine.valuation.company import CompanyInputs
from engine.valuation.discount import build_discount
from engine.valuation.errors import PolicyModelError, ValuationError
from engine.valuation.evidence import decide, match_industry
from engine.valuation.macro import load_macro_series, normalized_risk_free
from engine.valuation.model import EquityBridge, present_value
from engine.valuation.pipeline import evaluate_company
from engine.valuation.policy import EquityPolicy, PolicyError, load_policy
from engine.valuation.two_layer import (
    buy_line_value, competitive_years, growth_inputs, normalized_nopat, sensitivities,
    two_layer_values, value_chain)

VALUES = {"pessimistic": 100.0, "base": 120.0, "optimistic": 150.0}
BUY_LINE = 110.0  # 盈利能力价值 ＋ 50% × 增长价值
RISK_FREE = 0.0276


def _inputs(**overrides) -> CompanyInputs:
    base = dict(
        instrument_id="EQUITY:TEST.SH", base_year=2025, shares=100.0, price=10.0,
        revenue_fy=1000.0, revenue_ttm=1000.0, ytd_revenue_yoy=0.05,
        ebit_fy=200.0, ebit_ttm=200.0, tax_rate=0.25,
        tax_rate_years=("2025", "2024", "2023"),
        roe_5y=0.18, roe_ttm=None, revenue_cagr5=0.05,
        debt=100.0, average_debt=150.0, interest_expense=5.0,
        debt_components={"short_loan": 100.0}, missing_debt_components=(),
        available_cash=20.0, cash_equivalents=120.0, cash_operating_share=0.02, minority_equity=0.0, net_profit=100.0,
        net_profit_parent=100.0, minority_profit=0.0,
        ocf_5y=600.0, profit_5y=500.0, loss_years=0, available_years=11,
        ebitda=300.0, notes=(), loss_missing_10=(), loss_missing_7=(), ocf_missing_years=(),
        dividend_missing_years=(),
    )
    return CompanyInputs(**{**base, **overrides})


def _record(kind, per_10, fiscal_label, ex_date, status="实施") -> DividendRecord:
    return DividendRecord(fact_id=f"div.{fiscal_label}.{kind}", fiscal_year=None,
                          fiscal_label=fiscal_label, kind=kind, per_10=per_10, ex_date=ex_date,
                          announce_date="2025-01-01", status=status)


def _grade(policy, **overrides):
    return grading.evaluate_grade(policy, inputs=_inputs(**overrides))


def _conclude(policy, price, *, grade="A", status="complete", values=VALUES):
    return grading.conclude(policy, grade=grade, status=status, price=price, values=values)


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
    nopat0 = min(inputs.ebit_fy, inputs.ebit_ttm) * (1 - inputs.tax_rate)
    expected = (nopat0 / discount.wacc + inputs.available_cash - inputs.debt
                - max(0.0, inputs.minority_equity)) / inputs.shares
    result = two_layer_values(policy, inputs, discount, ("quality",))
    assert result.values["pessimistic"] == pytest.approx(expected, rel=1e-12)
    assert result.normalized_nopat == pytest.approx(nopat0)
    assert result.buy_line == pytest.approx(buy_line_value(policy, result.values))


def test_nopat_takes_lower_of_fiscal_year_and_rolling_12m(policy):
    """NOPAT₀＝min（最近财年 EBIT，最近 12 个月 EBIT）×（1 − 近 3 年平均税率）。

    手算：夹具 EBIT 200、税率 25% → 取财年一例 200 ×（1 − 0.25）＝ 150；
    12 个月 120 → min(200,120) × 0.75 ＝ 90；财年 100、12 个月 150 → min ＝ 100 × 0.75 ＝ 75。
    """
    fy_only = _inputs(ebit_ttm=None)
    nopat, source = normalized_nopat(policy, fy_only)
    assert nopat == pytest.approx(200.0 * 0.75)
    assert "今年还没有定期报告" in source
    lower_ttm = _inputs(ebit_fy=200.0, ebit_ttm=120.0)      # 朗迪集团类：12 个月更高时用财年
    assert normalized_nopat(policy, lower_ttm)[0] == pytest.approx(120.0 * 0.75)
    lower_fy = _inputs(ebit_fy=100.0, ebit_ttm=150.0)
    assert normalized_nopat(policy, lower_fy)[0] == pytest.approx(100.0 * 0.75)


def test_growth_start_takes_lower_candidate_and_floors_at_zero(policy):
    """g₀＝min（5 年复合，今年累计营收同比），限在 0–10%；ROIC₀ 取两个 ROE 中较低者。

    手算：ROE 18% / 12 个月 12% → ROIC₀ ＝ min ＝ 12%；5 年复合 6%、今年 −8% →
    g₀ ＝ min(0.10, max(0, 0.06), max(0, −0.08)) ＝ 0（今年下滑就是 0）；复合 20%、今年 15% → 封顶 10%。
    """
    both = _inputs(roe_5y=0.18, roe_ttm=0.12, revenue_cagr5=0.06, ytd_revenue_yoy=-0.08)
    roic0, g0, _notes = growth_inputs(policy, both)
    assert roic0 == pytest.approx(0.12)
    assert g0 == pytest.approx(0.0)  # 今年下滑就是 0
    rising = _inputs(roe_5y=0.18, roe_ttm=None, revenue_cagr5=0.06, ytd_revenue_yoy=0.04)
    roic0, g0, notes = growth_inputs(policy, rising)
    assert (roic0, g0) == pytest.approx((0.18, 0.04))
    assert any("今年还没有定期报告" in note for note in notes)
    capped = _inputs(revenue_cagr5=0.20, ytd_revenue_yoy=0.15)
    assert growth_inputs(policy, capped)[1] == pytest.approx(0.10)
    missing = _inputs(roe_5y=None, roe_ttm=None, revenue_cagr5=None, ytd_revenue_yoy=None)
    roic0, g0, notes = growth_inputs(policy, missing)
    assert (roic0, g0) == pytest.approx((0.0, 0.0)) and len(notes) == 2


def _policy():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    return load_policy(root / "data/policies/equity-policy-v2.0.json")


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
    inputs = _inputs(roe_5y=0.05, roe_ttm=None)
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
    inputs = _inputs(ebit_fy=-100.0, ebit_ttm=-100.0)
    assert normalized_nopat(policy, inputs)[0] < 0
    with pytest.raises(PolicyModelError):
        two_layer_values(policy, inputs, _discount(policy, inputs), ("quality",))


def test_guardrails_hit_on_non_positive_value_and_leverage():
    """v2.0 只剩两道护栏：盈利能力价值非正、杠杆超限；基期异常已删。"""
    assert guardrails.profitability_guardrail(0.0)[0]["code"] == rc.PESSIMISTIC_VALUE_NONPOSITIVE
    assert guardrails.profitability_guardrail(1.0) == []
    assert not hasattr(guardrails, "base_year_anomaly")
    base_grade = grading.GradeResult(grade="A", conditions_a=(), conditions_b=(), unmet=())
    codes: list[str] = []
    grade, status, reason = guardrails.apply_guardrails(
        grade=base_grade, status="complete", status_reason="", reason_codes=codes,
        leverage={"ratio": 0.6, "limit": 0.5, "exceeded": True},
        values={"pessimistic": 10.0},
    )
    assert (grade.grade, status) == ("C", "partial")
    assert codes == [rc.LEVERAGE_GUARDRAIL_EXCEEDED] and "杠杆护栏" in reason
    still = guardrails.apply_guardrails(
        grade=base_grade, status="complete", status_reason="ok", reason_codes=[],
        leverage={"ratio": 0.1, "limit": 0.5, "exceeded": False},
        values={"pessimistic": 10.0},
    )
    assert still == (base_grade, "complete", "ok")


# --- 个股政策 ---------------------------------------------------------------
def test_policy_is_approved_and_single_source_of_truth(policy, project_root):
    assert policy.status == "approved" and policy.approved is True
    assert policy.approval_label == "已批准" and policy.approval_label != "待独立审查"
    assert policy.policy_id == "equity-policy-v2.0"
    tampered = copy.deepcopy(policy.data)
    tampered.update(approved=False)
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
    assert len(decisions) == 3 and any("两层价值" in item["item"] for item in decisions)
    assert policy.value("quality.leverage_guardrail") == pytest.approx(0.50)
    assert (policy.value("forecast.tax_window"), policy.value("forecast.growth_window")) == (3.0, 5.0)
    assert "reporting.base_year_anomaly" not in policy.data["parameters"]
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


# --- v2.0 §1 手算夹具：最近 12 个月口径、经营性占用与可用现金 -----------------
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


def _fact_snapshot(facts):
    from types import SimpleNamespace

    class FakeSnapshot:
        def fact(self, fact_id):
            value = facts.get(fact_id)
            return None if value is None else _fake_fact(value)

    return FakeSnapshot()


def test_rolling_12m_uses_latest_interim_of_any_period():
    """最近 12 个月 ＝ 最近年报 ＋ 今年最新一期累计 − 去年同期累计；一季报、半年报、三季报都适用。

    手算（三季报）：EBIT ＝ 120 ＋（90 ＋ 0）−（50 ＋ 0）＝ 160；
    营收 ＝ 1000 ＋ 300 − 200 ＝ 1100；归母净利润 ＝ 60 ＋ 40 − 30 ＝ 70；
    今年累计营收同比 ＝ 300 ÷ 200 − 1 ＝ 50%；经营利润同比 ＝ 90 ÷ 50 − 1 ＝ 80%。
    半年报：EBIT ＝ 120 ＋ 30 − 20 ＝ 130，营收 1000 ＋ 300 − 200 ＝ 1100。
    """
    from engine.valuation.inputs import _rolling_12m

    history = _fake_history({2025: {"revenue": 1000.0, "pretax_profit": 120.0,
                                    "finance_expense": 0.0, "net_profit_parent": 60.0}})
    facts = {
        "fin.2026-09-30.revenue": 300.0, "fin.2025-09-30.revenue": 200.0,
        "fin.2026-09-30.pretax_profit": 90.0, "fin.2026-09-30.finance_expense": 0.0,
        "fin.2025-09-30.pretax_profit": 50.0, "fin.2025-09-30.finance_expense": 0.0,
        "fin.2026-09-30.net_profit_parent": 40.0, "fin.2025-09-30.net_profit_parent": 30.0,
    }
    rolling = _rolling_12m(history, _fact_snapshot(facts), 2025)
    assert rolling.period == "2026-09-30"
    assert (rolling.ebit_fy, rolling.revenue_fy) == pytest.approx((120.0, 1000.0))
    assert rolling.ebit_ttm == pytest.approx(160.0)
    assert rolling.revenue_ttm == pytest.approx(1100.0)
    assert rolling.net_profit_ttm == pytest.approx(70.0)
    assert rolling.ytd_revenue_yoy == pytest.approx(0.5)
    assert rolling.ytd_ebit_yoy == pytest.approx(0.8)
    assert rolling.has_interim is True

    half = _rolling_12m(history, _fact_snapshot({
        "fin.2026-06-30.revenue": 300.0, "fin.2025-06-30.revenue": 200.0,
        "fin.2026-06-30.pretax_profit": 30.0, "fin.2025-06-30.pretax_profit": 20.0,
    }), 2025)
    assert half.period == "2026-06-30"
    assert (half.revenue_ttm, half.ebit_ttm) == pytest.approx((1100.0, 130.0))

    missing = _rolling_12m(history, _fact_snapshot({}), 2025)
    assert (missing.ebit_ttm, missing.revenue_ttm, missing.ytd_revenue_yoy) == (None, None, None)
    assert missing.period is None and missing.has_interim is False


def test_rolling_12m_half_year_revenue_halves():
    """审查 1-2 的夹具：半年营收腰斩、EBIT 从 12 降到 3 时，最近 12 个月必须跟着降。

    手算：营收 ＝ 1000 ＋ 300 − 600 ＝ 700；EBIT ＝ 120 ＋ 30 − 60 ＝ 90。
    """
    from engine.valuation.inputs import _rolling_12m

    history = _fake_history({2025: {"revenue": 1000.0, "pretax_profit": 120.0,
                                    "finance_expense": 0.0, "net_profit_parent": 60.0}})
    rolling = _rolling_12m(history, _fact_snapshot({
        "fin.2026-06-30.revenue": 300.0, "fin.2025-06-30.revenue": 600.0,
        "fin.2026-06-30.pretax_profit": 30.0, "fin.2025-06-30.pretax_profit": 60.0,
    }), 2025)
    assert (rolling.revenue_ttm, rolling.ebit_ttm) == pytest.approx((700.0, 90.0))


def test_available_cash_is_cash_equivalents_minus_two_percent_of_revenue():
    from engine.valuation.inputs import _available_cash

    # 手算：期末现金及现金等价物 1000 − 2% × 营收 10000（＝200）＝ 800；
    # 现金 100 − 200 → 负数按 0；缺期末现金及现金等价物按 0。
    assert _available_cash(1000.0, 10000.0, 0.02) == pytest.approx(800.0)
    assert _available_cash(100.0, 10000.0, 0.02) == pytest.approx(0.0)
    assert _available_cash(None, 10000.0, 0.02) == pytest.approx(0.0)


def test_two_stage_tax_adds_back_effective_rate_difference_for_first_five_years(policy):
    """两段税率：先按法定 25% 算整套价值，再加回前 5 年实际税率差额的现金流现值。

    手算（池外、N＝0、EBIT 200、实际税率 15%、法定 25%、WACC 由夹具折现率给出）：
    法定 NOPAT ＝ 200 × 0.75 ＝ 150；盈利能力价值 ＝ 150 ÷ WACC；
    每年差额 ＝ 150 ×（0.85 ÷ 0.75 − 1）＝ 20，按 5 年折现加回；
    每股价值 ＝（企业价值 ＋ 可用现金 20 − 有息负债 100）÷ 股本 100。
    """
    inputs = _inputs(tax_rate=0.15)
    discount = _discount(policy, inputs)
    result = two_layer_values(policy, inputs, discount, ())
    wacc = discount.wacc
    uplift = sum(150.0 * (0.85 / 0.75 - 1.0) / (1 + wacc) ** year for year in range(1, 6))
    expected = (150.0 / wacc + uplift + inputs.available_cash - inputs.debt) / inputs.shares
    assert result.values["pessimistic"] == pytest.approx(expected, rel=1e-12)
    assert result.tax is not None and result.tax.explicit_years == 5
    assert result.normalized_nopat == pytest.approx(200.0 * 0.85)


def test_two_stage_tax_is_noop_when_effective_rate_is_statutory(policy):
    """税率本来就是 25% 的公司三档不变：加回额为零。"""
    inputs = _inputs(tax_rate=0.25)
    result = two_layer_values(policy, inputs, _discount(policy, inputs), ("quality",))
    nopat0 = min(inputs.ebit_fy, inputs.ebit_ttm) * (1 - inputs.tax_rate)
    expected = (nopat0 / result.wacc + inputs.available_cash - inputs.debt) / inputs.shares
    assert result.values["pessimistic"] == pytest.approx(expected, rel=1e-12)


def test_cash_attribution_sensitivity_matches_review_four(fixed_quotes):
    """审查 1-4：要偿还净经营占用时，中钢国际→回避、山东出版→回避、长江传媒→等待、宁德时代→等待。

    正式结论不变；净经营占用按年报科目手算（中钢：应付 124.32 ＋ 合同负债 47.44 − 应收等 85.75
    ＝ 86.01 亿元）。非临界候选相应从 9 家剩 8 家。行情用固定夹具（2026-11-27），不随每日更新变化。
    """
    from pathlib import Path

    from engine.monitor.pools import effective_sets
    from engine.valuation.equity import evaluate_equity
    from engine.valuation.macro import resolve_policy_series_file
    from engine.valuation.market import MarketContext

    root = Path(__file__).resolve().parent.parent
    policy = load_policy(root / "data/policies/equity-policy-v2.0.json")
    macro = load_macro_series(resolve_policy_series_file(
        policy.node("discount_rate.risk_free")["series_file"], root=root))
    market = MarketContext(use_live_quotes=True)
    sets = effective_sets()

    def evaluate(code: str):
        quote = market.quote_for(code)
        pools = tuple(name for name in ("quality", "income")
                      if code in sets.get(name, set()))
        return evaluate_equity(
            code, batch=market.batch, policy=policy, macro=macro,
            analysis_date=date(2026, 11, 27), price=quote.get("price"),
            price_date=quote.get("price_date"), use_live_quotes=True, pools=pools,
        )

    expected = {
        "000928": ("avoid", 86.01), "601019": ("avoid", 6.82),
        "600757": ("wait", 2.62), "300750": ("wait", 826.67),
    }
    for code, (target, occupation_yi) in expected.items():
        result = evaluate(code)
        record = result["record"]
        cash = record["cash_sensitivity"]
        assert result["block"]["conclusion"] == "candidate_buy_point", code
        assert cash["occupation_conclusion"] == target, code
        assert cash["operating_occupation"] / 1e8 == pytest.approx(occupation_yi, abs=0.01)
        assert any("要偿还经营占用" in item for item in record["critical"]["items"]), code

    candidates = []
    for code in sorted(sets["quality"] | sets["income"]):
        result = evaluate(code)
        if result["block"]["conclusion"] == "candidate_buy_point":
            critical = bool((result["record"].get("critical") or {}).get("is_critical"))
            candidates.append((code, critical))
    assert len(candidates) == 17
    non_critical = [code for code, critical in candidates if not critical]
    assert len(non_critical) == 8
    assert "000928" not in non_critical

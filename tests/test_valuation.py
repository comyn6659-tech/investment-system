"""估值内核、个股政策、模型适用性、周期清单与固定池报告的测试。"""
from __future__ import annotations

import copy
import inspect
import json
from datetime import date
import pytest
from engine.app.service import AskService
from engine.data.financials_dividends import DividendRecord, build_dividend_book
from engine.data.financials_periods import parse_period
from engine.valuation import grading, reason_codes as rc
from engine.valuation.approximations import approximations
from engine.valuation.batch import BatchStore, build_snapshot, load_evidence
from engine.valuation.company import CompanyInputs
from engine.valuation.discount import build_discount
from engine.valuation.errors import ValuationError
from engine.valuation.evidence import (
    SELECTION_POLICY, AnnualPoint, BusinessEvidence, SelectionMetrics, Segment,
    classify_family, decide, match_industry)
from engine.valuation.forecast import growth_paths, terminal_spec
from engine.valuation.macro import load_macro_series, normalized_risk_free
from engine.valuation.model import (
    DividendDrivers, EquityBridge, FcffDrivers, annuity_present_value,
    growing_perpetuity_present_value, perpetuity_present_value, present_value,
    project_fcff, terminal_from_last_year, value_dividend, value_fcff)
from engine.valuation.pipeline import _cross_check, continuity_guardrail_reasons, evaluate_company
from engine.valuation.policy import EquityPolicy, PolicyError, load_policy
from engine.valuation.scenarios import value_scenario

VALUES = {"pessimistic": 100.0, "base": 120.0, "optimistic": 150.0}
RISK_FREE = 0.0276
def _inputs(**overrides) -> CompanyInputs:
    base = dict(
        instrument_id="EQUITY:TEST.SH", base_year=2025, shares=100.0, price=10.0, revenue=1000.0,
        ebit_margin=0.2, ebit_margin_years=("2025", "2024", "2023"), tax_rate=0.25, da_pct=0.05,
        tax_rate_years=("2025", "2024", "2023"), capex_pct=0.05, nwc_intensity=0.1, payout=0.5,
        payout_years=(2025, 2024, 2023), roe_latest=0.15, roe_5y=0.18, revenue_cagr5=0.05,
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
def _fcff_drivers(**overrides) -> FcffDrivers:
    base = dict(base_year=2025, base_revenue=1000.0, revenue_growth=(0.05,) * 5,
                ebit_margin=(0.2,) * 5, tax_rate=(0.25,) * 5, da_pct_revenue=(0.03,) * 5,
                capex_pct_revenue=(0.04,) * 5, nwc_pct_incremental_revenue=0.1)
    return FcffDrivers(**{**base, **overrides})
def _ddm(**overrides) -> DividendDrivers:
    base = dict(base_year=2025, base_eps=10.0, eps_growth=(0.0,) * 3, payout=(1.0,) * 3,
                cost_of_equity=0.10, terminal_growth=0.0, roe=None)
    return DividendDrivers(**{**base, **overrides})
def _record(kind, per_10, fiscal_label, ex_date, status="实施") -> DividendRecord:
    return DividendRecord(fact_id=f"div.{fiscal_label}.{kind}", fiscal_year=None,
                          fiscal_label=fiscal_label, kind=kind, per_10=per_10, ex_date=ex_date,
                          announce_date="2025-01-01", status=status)
def _grade(policy, *, divergence=0.10, approximation=1.0, unquantified=(),
           family="non_financial", bank_evidence_ok=False, **overrides):
    return grading.evaluate_grade(
        policy, inputs=_inputs(**overrides), base_value=100.0, divergence=divergence,
        approximation_total_per_share=approximation, approximation_unquantified=unquantified,
        family=family, bank_evidence_ok=bank_evidence_ok)
def _conclude(policy, price, *, grade="A", status="complete", values=VALUES):
    return grading.conclude(policy, grade=grade, status=status, price=price, values=values, margin=0.25)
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
def _scenario(policy, inputs, *, model_id="equity_dcf_fcff", scenario="base", growth=None,
              discount=None, risk_free=RISK_FREE, **kwargs):
    return value_scenario(policy, model_id=model_id, inputs=inputs, scenario=scenario,
                          discount=discount or build_discount(policy, inputs, risk_free=risk_free),
                          growth=growth or [0.05] * 5, risk_free=risk_free, **kwargs)
# --- 折现数学内核 -----------------------------------------------------------
def test_present_value_annuity_and_perpetuity_match_hand_calculation():
    cases = (([100.0], 0.10, 100 / 1.1), ([100.0] * 3, 0.10, sum(100 / 1.1**t for t in range(1, 4))),
             ([-50.0, 100.0], 0.10, -50 / 1.1 + 100 / 1.1**2))
    for flows, rate, expected in cases:
        assert present_value(flows, rate) == pytest.approx(expected, rel=1e-12)
    assert annuity_present_value(100.0, 0.07, 5) == pytest.approx(sum(100 / 1.07**t for t in range(1, 6)))
    assert perpetuity_present_value(100.0, 0.10) == pytest.approx(1000.0)
    assert growing_perpetuity_present_value(100.0, 0.10, 0.02) == pytest.approx(1250.0)
def test_fcff_hand_calculation_and_discount_monotonicity():
    years = project_fcff(_fcff_drivers())
    terminal = terminal_from_last_year(years, growth=0.02, basis="测试用终值")
    revenue, flows = 1000.0, []
    for _ in range(5):
        prior, revenue = revenue, revenue * 1.05
        nopat = revenue * 0.2 * 0.75
        flows.append(nopat + revenue * 0.03 - revenue * 0.04 - (revenue - prior) * 0.1)
    explicit = sum(cf / 1.08 ** (i + 1) for i, cf in enumerate(flows))
    expected = (explicit + flows[-1] * 1.02 / 0.06 / 1.08**5 - 100.0 + 40.0) / 100.0
    valuation = value_fcff(years, discount_rate=0.08, terminal=terminal,
                           bridge=EquityBridge(debt=100.0, cash=40.0, shares=100.0))
    assert valuation.value_per_share == pytest.approx(expected, rel=1e-9)
    rates = (0.05, 0.08, 0.10, 0.12)
    values = [value_fcff(years, discount_rate=rate, terminal=terminal,
                         bridge=EquityBridge(shares=100.0)).value_per_share for rate in rates]
    assert all(later < earlier for earlier, later in zip(values, values[1:]))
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
def test_kernel_rejects_invalid_terminal_and_non_finite_inputs():
    for rate in (0.02, 0.01):
        with pytest.raises(ValuationError) as excinfo:
            growing_perpetuity_present_value(100.0, rate, 0.02)
        assert excinfo.value.code == "RATE_NOT_GREATER_THAN_GROWTH"
    for flows, rate, code in (([float("nan")], 0.10, "CASH_FLOW_NOT_FINITE"),
                              ([float("inf")], 0.10, "CASH_FLOW_NOT_FINITE"),
                              ([float("-inf")], 0.10, "CASH_FLOW_NOT_FINITE"),
                              ([100.0], float("nan"), "RATE_NOT_FINITE")):
        with pytest.raises(ValuationError) as excinfo:
            present_value(flows, rate)
        assert excinfo.value.code == code
    years = project_fcff(_fcff_drivers(
        revenue_growth=(-0.2,) * 3, ebit_margin=(-0.05,) * 3, tax_rate=(0.25,) * 3,
        da_pct_revenue=(0.01,) * 3, capex_pct_revenue=(0.02,) * 3, nwc_pct_incremental_revenue=0.0))
    assert years[-1].fcff < 0
    with pytest.raises(ValuationError) as excinfo:
        terminal_from_last_year(years, growth=0.02, basis="测试用终值")
    assert excinfo.value.code == "TERMINAL_BASIS_MISSING"
def test_dividend_model_math_terms_structure_and_supported_excess():
    valuation = value_dividend(_ddm())
    explicit = 10 / 1.1 + 10 / 1.1**2 + 10 / 1.1**3
    assert (valuation.value_per_share, valuation.value_per_share) == pytest.approx(
        (explicit + (10 / 0.10) / 1.1**3, perpetuity_present_value(10.0, 0.10)))
    with pytest.raises(TypeError):
        DividendDrivers(base_year=2025, base_eps=10.0, eps_growth=(0.0,), payout=(1.0,),
                        cost_of_equity=0.10, terminal_growth=None, net_debt=500.0)  # type: ignore[call-arg]
    with pytest.raises(ValuationError) as excinfo:
        _ddm(base_eps=-1.0)
    assert excinfo.value.code == "MODEL_INPUT_MISSING"
    excess = 12 / 1.1 + 12 / 1.1**2 + 12 / 1.1**3
    split = value_dividend(_ddm(payout=(1.2,) * 3, terminal_growth=0.0), terminal_dps=10.0,
                           terminal_basis="超额部分仅由已知一次性现金支持，仅限预测期")
    assert split.value_per_share == pytest.approx(excess + (10 / 0.10) / 1.1**3)
    assert "EXCESS_DISTRIBUTION_TERMINAL_SPLIT" in {issue.code for issue in split.issues}
    limited = value_dividend(_ddm(payout=(1.2,) * 3, terminal_growth=None))
    assert limited.value_per_share == pytest.approx(excess)
    low_roe = value_dividend(_ddm(payout=(0.9,) * 3, terminal_growth=0.0, roe=0.03))
    assert low_roe.value_per_share > 0 and "DISTRIBUTION_NOT_COVERED_BY_EARNINGS" not in {issue.code for issue in low_roe.issues}
    assert low_roe.years[-1].retained_eps == pytest.approx(1.0)
@pytest.mark.parametrize(("overrides", "kwargs", "code", "message"), [
    ({"payout": (1.2,) * 3, "terminal_growth": 0.02}, {}, "GROWTH_NOT_FUNDED_BY_RETENTION", None),
    ({"payout": (1.2,) * 3, "terminal_growth": 0.0}, {}, "TERMINAL_DISTRIBUTION_UNFUNDED", None),
    ({"payout": (0.3,) * 3, "terminal_growth": 0.08, "roe": 0.10}, {}, "GROWTH_NOT_FUNDED_BY_RETENTION", None),
    ({"payout": (0.9,) * 3, "terminal_growth": 0.02, "roe": 0.03}, {}, "GROWTH_NOT_FUNDED_BY_RETENTION", "可持续增长"),
    ({"payout": (1.2,) * 3, "terminal_growth": 0.0}, {"terminal_dps": 11.0, "terminal_basis": "测试依据"}, "TERMINAL_DISTRIBUTION_UNFUNDED", None),
    ({"payout": (1.2,) * 3, "terminal_growth": 0.0}, {"terminal_dps": 10.0, "terminal_basis": "  "}, "TERMINAL_BASIS_MISSING", None),
])
def test_dividend_growth_and_distribution_constraints(overrides, kwargs, code, message):
    with pytest.raises(ValuationError) as excinfo:
        value_dividend(_ddm(**overrides), **kwargs)
    assert excinfo.value.code == code
    assert not message or message in excinfo.value.message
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
# --- 个股政策 ---------------------------------------------------------------
def test_policy_is_approved_and_single_source_of_truth(policy, project_root):
    assert policy.status == "approved" and policy.approved is True
    assert policy.policy_id == "equity-policy-v1.1" and policy.policy_digest == "pol-6d1a5387780fe6a2"
    tampered = copy.deepcopy(policy.data)
    tampered.update(approved=True, status="draft_unapproved")
    assert any("approved" in problem or "status" in problem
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
    decisions = policy.data.get("designer_decisions_2026_11_12") or []
    assert len(decisions) == 7 and any("杠杆" in item["item"] for item in decisions)
    assert (policy.value("quality.leverage_guardrail"), policy.value("reporting.base_year_anomaly.revenue_yoy_abs"),
            policy.value("reporting.base_year_anomaly.profit_yoy_abs")) == pytest.approx((0.50, 0.40, 0.60))
    assert policy.node("quality.leverage_guardrail")["basis"] and policy.node("grade.C")["margin_of_safety"] is None
    assert "强周期" in policy.node("grade.unsupported_families")["basis"]
def test_changing_policy_changes_behavior(policy):
    data = copy.deepcopy(policy.data)
    data["parameters"]["grade"]["A"]["margin_of_safety"] = 0.30
    changed = EquityPolicy(data=data, path="mem")
    kwargs = dict(inputs=_inputs(), base_value=100.0, divergence=0.10,
                  approximation_total_per_share=1.0)
    assert grading.evaluate_grade(changed, **kwargs).margin == pytest.approx(0.30)
    assert grading.evaluate_grade(policy, **kwargs).margin == pytest.approx(0.25)
@pytest.fixture(scope="session")
def draft_policy(project_root):
    """v1.2 草案（未批准、只做影子运行）；与 v1.1 的规则差别只有 grade.cross_check_basis。"""
    return load_policy(project_root / "data" / "policies" / "equity-policy-v1.2-draft.json")
def test_v1_2_draft_policy_loads_and_is_not_approved(draft_policy):
    assert draft_policy.policy_id == "equity-policy-v1.2-draft"
    assert draft_policy.status == "draft_unapproved" and draft_policy.approved is False
    assert draft_policy.data["supersedes"] == "equity-policy-v1.1"
    assert "条目一" in draft_policy.data["revision_note"]
    node = draft_policy.node("grade.cross_check_basis")
    assert draft_policy.raw("grade.cross_check_basis") == "ddm_plus_available_cash"
    assert node["basis"] and node["source"]
def _cross_check_pair(policy, *, model_id="equity_dcf_fcff"):
    """夹具公司：主路线与交叉路线的每股价值，以及 _cross_check 返回的分歧。"""
    inputs = _inputs()
    discount = build_discount(policy, inputs, risk_free=RISK_FREE)
    alt_model = "equity_dividend_discount" if model_id == "equity_dcf_fcff" else "equity_dcf_fcff"
    primary = _scenario(policy, inputs, model_id=model_id, discount=discount).value_per_share
    alt = _scenario(policy, inputs, model_id=alt_model, discount=discount).value_per_share
    record, divergence = _cross_check(
        policy, model_id=model_id, inputs=inputs, discount=discount,
        base_growth=[0.05] * 5, base_value=primary, risk_free=RISK_FREE)
    return inputs, primary, alt, record, divergence
def test_cross_check_keeps_v1_1_algorithm(policy):
    _, primary, alt, record, divergence = _cross_check_pair(policy)
    assert "cross_check_basis" not in policy.data["parameters"]["grade"]
    assert set(record) == {"model_id", "value_per_share", "divergence", "note"}
    assert divergence == pytest.approx(alt / primary - 1.0)
    assert record["divergence"] == pytest.approx(divergence)
    assert record["value_per_share"] == pytest.approx(alt)
@pytest.mark.parametrize("model_id", ["equity_dcf_fcff", "equity_dividend_discount"])
def test_v1_2_cross_check_adds_available_cash_to_dividend_route(draft_policy, model_id):
    inputs, primary, alt, record, divergence = _cross_check_pair(draft_policy, model_id=model_id)
    cash = inputs.available_cash / inputs.shares
    ddm = alt if model_id == "equity_dcf_fcff" else primary
    adjusted = ddm + cash
    expected = adjusted / primary - 1.0 if model_id == "equity_dcf_fcff" else alt / adjusted - 1.0
    assert record["comparison_basis"] == "ddm_plus_available_cash"
    assert record["ddm_value_per_share"] == pytest.approx(ddm)
    assert record["available_cash_per_share"] == pytest.approx(cash)
    assert record["ddm_with_cash_per_share"] == pytest.approx(adjusted)
    assert record["value_per_share"] == pytest.approx(alt)
    assert divergence == pytest.approx(expected) and record["divergence"] == pytest.approx(divergence)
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
@pytest.mark.parametrize(("overrides", "expected"), [
    ({"year1_growth": 0.05, "revenue_cagr5": 0.12},
     {"base": [0.05, 0.0625, 0.075, 0.0875, 0.10],
      "pessimistic": [0.03, 0.0425, 0.055, 0.0675, 0.08],
      "optimistic": [0.07, 0.0825, 0.095, 0.1075, 0.12]}),
    ({"year1_growth": 0.20, "revenue_cagr5": 0.12, "revenue_cagr3": 0.02},
     {"base": [0.10, 0.08, 0.06, 0.04, 0.02]}),
    ({"year1_growth": 0.10, "revenue_cagr5": 0.05, "revenue_cagr3": 0.09},
     {"base": [0.10, 0.0875, 0.075, 0.0625, 0.05]}),
])
def test_growth_paths_use_capped_year_one_and_steady_growth(policy, overrides, expected):
    paths = growth_paths(policy, _inputs(**overrides))
    for scenario, values in expected.items():
        assert paths[scenario] == pytest.approx(values)
def test_terminal_spec_and_scenario_values_use_policy_parameters(policy):
    inputs = _inputs()
    discount = build_discount(policy, inputs, risk_free=RISK_FREE)
    low_roe = terminal_spec(policy, _inputs(roe_latest=0.01, payout=0.5), scenario="base",
                            risk_free=RISK_FREE, cost_of_equity=0.079)
    assert "roe_retention" in low_roe.capped_by
    assert (low_roe.growth, low_roe.reinvestment_rate, low_roe.payout_rate) == pytest.approx(
        (0.005, 0.005 / 0.079, 1 - 0.005 / 0.079))
    low_rf = terminal_spec(policy, _inputs(), scenario="base", risk_free=0.01, cost_of_equity=0.0614)
    assert low_rf.growth == pytest.approx(0.01) and "growth_cap" in low_rf.capped_by
    optimistic = terminal_spec(policy, _inputs(roe_5y=0.20), scenario="optimistic",
                               risk_free=RISK_FREE, cost_of_equity=0.079)
    assert (optimistic.new_investment_return, optimistic.reinvestment_rate) == pytest.approx(
        (0.20, 0.025 / 0.20))
    paths = growth_paths(policy, inputs)
    outcome = _scenario(policy, inputs, discount=discount, growth=paths["base"])
    terminal = outcome.terminal
    assert (terminal.new_investment_return, outcome.discount_rate) == pytest.approx(
        (discount.wacc, discount.wacc))
    assert terminal.payout_rate == pytest.approx(1 - terminal.growth / terminal.new_investment_return)
    assert outcome.detail["drivers"]["revenue_growth"] == pytest.approx(paths["base"])
    nopat_last = outcome.detail["years"][-1]["nopat"]
    expected = (nopat_last * (1 + terminal.growth) * (1 - terminal.growth / discount.wacc)
                / (discount.wacc - terminal.growth))
    assert outcome.detail["discounting"]["terminal"]["terminal_value"] == pytest.approx(expected)
    plus = _scenario(policy, inputs, discount=discount, terminal_growth_override=0.025)
    assert abs(plus.value_per_share / outcome.value_per_share - 1) < 0.01
    dividend = _scenario(policy, inputs, model_id="equity_dividend_discount",
                         discount=discount, growth=paths["base"])
    assert dividend.discount_rate == pytest.approx(discount.cost_of_equity)
    assert (dividend.detail["drivers"]["payout"],
            dividend.detail["drivers"]["base_eps"]) == pytest.approx((0.5, 1.0))
    margins = _scenario(policy, _inputs(ebit_margin=0.20, ebit_margin_min_5y=0.10),
                        scenario="pessimistic")
    assert margins.detail["drivers"]["ebit_margin"] == pytest.approx(0.10)
    assert margins.detail["drivers"]["ebit_margin_basis"] == "min_last_5_fy"
    dividend_inputs = _inputs(net_margin_base=0.20, net_margin_min_5y=0.10, net_profit_parent=100.0)
    dividend_margins = _scenario(policy, dividend_inputs, model_id="equity_dividend_discount",
                                 scenario="pessimistic")
    assert dividend_margins.detail["drivers"]["eps_margin_ratio"] == pytest.approx(0.5)
@pytest.mark.parametrize(("overrides", "expected_grade", "expected_margin"), [
    ({}, "A", 0.25),
    ({"ocf_5y": 300.0}, "B", 0.40),
    ({"ocf_5y": 250.0}, "C", None),
    ({"ebitda": 40.0}, "B", 0.40),
    ({"loss_years": 2, "loss_years_7": 0}, "B", 0.40),
    ({"loss_years": 2, "loss_years_7": 2}, "C", None),
])
def test_grade_boundaries_follow_policy_thresholds(policy, overrides, expected_grade, expected_margin):
    result = _grade(policy, **overrides)
    assert result.grade == expected_grade
    assert result.margin == (pytest.approx(expected_margin) if expected_margin is not None else None)
    assert expected_grade != "A" or all(condition.passed for condition in result.conditions_a)
def test_grade_downgrades_to_c_and_nearest_threshold_alert(policy):
    for kwargs, unmet in (({"divergence": None}, "cross_check_divergence"),
                          ({"approximation": None, "unquantified": ("restricted_cash",)},
                           "approximation_impact"),
                          ({"family": "bank", "bank_evidence_ok": False}, "bank_risk_evidence")):
        result = _grade(policy, **kwargs)
        assert result.grade == "C" and result.margin is None and unmet in result.unmet
    at_ten = _grade(policy, divergence=0.36, approximation=0.0)
    assert at_ten.grade == "B" and at_ten.nearest["condition"] == "cross_check_divergence"
    assert at_ten.nearest["distance"] == pytest.approx(0.10) and at_ten.nearest["alert"] is False
    below_ten = _grade(policy, divergence=0.361, approximation=0.0)
    assert below_ten.nearest["alert"] is True and below_ten.nearest["label"] == "临界"
@pytest.mark.parametrize(("price", "values", "expected"), [
    (90.0, VALUES, "candidate_buy_point"),
    (90.01, VALUES, "wait"),
    (100.0, VALUES, "wait"),
    (150.0, VALUES, "wait"),
    (150.01, VALUES, "avoid"),
    (85.0, {"pessimistic": 80.0, "base": 120.0, "optimistic": 150.0}, "wait"),
])
def test_conclusion_boundaries_and_unverifiable_states(policy, price, values, expected):
    assert _conclude(policy, price, values=values)["conclusion"] == expected
    for grade, status in (("C", "complete"), ("A", "partial"),
                          ("B", "insufficient_data"), ("A", "unsupported")):
        assert _conclude(policy, 90.0, grade=grade, status=status)["conclusion"] == "undetermined"
    rows = grading.margin_sensitivity(policy, grade="A", status="complete", price=90.0, values=VALUES)
    assert [row["margin_of_safety"] for row in rows] == pytest.approx(
        [0.20, 0.25, 0.30, 0.35, 0.40, 0.45])
    conclusions = {row["margin_of_safety"]: row["conclusion"] for row in rows}
    assert (conclusions[0.20], conclusions[0.25], conclusions[0.30]) == (
        "candidate_buy_point", "candidate_buy_point", "wait")
def test_continuity_guardrail_boundaries(policy):
    base = dict(policy=policy, route_conclusions=["fcff_primary"], model_id="equity_dcf_fcff",
                explicit_cash_sum=1.0, terminal_share=0.8999)
    assert continuity_guardrail_reasons(**base) == []
    hits = continuity_guardrail_reasons(**{**base, "route_conclusions": ["fcff_primary_by_default"],
                                           "explicit_cash_sum": 0.0, "terminal_share": 0.9})
    assert {hit["code"] for hit in hits} == {"TERMINAL_GUARDRAIL_BY_DEFAULT",
                                             "TERMINAL_GUARDRAIL_EXPLICIT_CASH",
                                             "TERMINAL_GUARDRAIL_TERMINAL_SHARE"}
    hits = continuity_guardrail_reasons(**{**base, "model_id": "equity_dividend_discount",
                                           "explicit_cash_sum": -1.0, "terminal_share": 0.95})
    assert [hit["code"] for hit in hits] == ["TERMINAL_GUARDRAIL_TERMINAL_SHARE"]
def test_approximations_follow_disclosure_and_direction(policy):
    result = approximations(policy, inputs=_inputs(), base_value=10.0, bridge=None)
    non_cash = next(item for item in result["items"] if item["name"] == "non_cash_equivalents")
    assert non_cash["direction"] == "disclose_only"
    assert (result["counted_total_per_share"], result["disclosed_total_per_share"]) == pytest.approx((0.0, 0.6))
    counted = _inputs(non_cash_equivalents=0.0, minority_equity=10.0, minority_profit=10.0,
                      net_profit=110.0, net_profit_parent=100.0)
    up = approximations(policy, inputs=counted, base_value=10.0, bridge=None)
    minority = next(item for item in up["items"] if item["name"] == "minority_interest")
    assert minority["direction"] == "counted" and up["counted_total_per_share"] > 0
    assert minority["minority_profit_share"] == pytest.approx(10 / 110)
    equal = _inputs(non_cash_equivalents=0.0, minority_equity=10.0, minority_profit=0.990099,
                    net_profit=100.990099, net_profit_parent=100.0)
    flat = approximations(policy, inputs=equal, base_value=10.0, bridge=None)
    assert next(item for item in flat["items"] if item["name"] == "minority_interest")["direction"] == "disclose_only"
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
    assert reasons[0]["observed"]["cyclical_list"]["list_id"] == "cyclical-industries-v1"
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
        (project_root / "data/policies/cyclical-industries-v1.json").read_text(encoding="utf-8"))
    assert payload["schema_version"] == "cyclical-industry-list/1" and payload["version"]
    assert "申万" in payload["basis"]["classification"]
    assert payload["basis"]["source_url"].startswith("http")
    names = {name for group in payload["groups"] for name in group.get("listed_names") or []}
    required = ("煤炭开采", "油气开采Ⅱ", "普钢", "特钢Ⅱ", "工业金属", "小金属", "能源金属",
                "贵金属", "化学原料", "化学纤维", "农化制品", "塑料", "橡胶", "水泥",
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
    text = rc.describe(rc.INDEX_NOT_IN_FIRST_BATCH)
    assert all(word in text for word in ("首批", "恒生科技", "已接入指数"))
def test_ask_card_uses_chinese_condition_names():
    service = AskService(allow_update=False, write_ledger=False, use_live_quotes=False, analysis_date=date(2026, 11, 14))
    text = service.ask("茅台怎么样").markdown
    assert "少量近似处理" in text and "approximation_impact" not in text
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
    record = evaluate_company(policy, snapshot=snapshot, evidence=evidence, code="600519",
                              macro=load_macro_series(project_root / "data/macro/cn-10y-yield.json"))
    assert record["status"] in ("complete", "partial", "insufficient_data", "unsupported")
    if record["status"] in ("complete", "partial"):
        assert record["values"]["base"] > 0
        assert record["inputs"]["cash_equivalents_end"] is not None
    assert record["trial_conclusion"]["is_trial_only"] is False
    assert record["trial_conclusion"]["label"] == "正式结论（政策 equity-policy-v1.1，已批准）"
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

"""模型适用性与周期行业清单：路线判定、族分类与清单版本，全部用夹具，不联网。"""

from __future__ import annotations

import json
import inspect
from pathlib import Path

import pytest

from engine.app.service import AskService
from engine.data.financials_periods import parse_period
from engine.valuation import reason_codes as rc
from engine.valuation.errors import ValuationError
from engine.valuation.evidence import (
    SELECTION_POLICY, AnnualPoint, BusinessEvidence, SelectionMetrics, Segment,
    classify_family, decide, match_industry)
from datetime import date

ROOT = Path(__file__).resolve().parent.parent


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
    text = service.ask("长江电力怎么样").markdown
    assert "有息负债相对经营利润偏高" in text
    for internal in ("net_debt_to_ebitda", "LEVERAGE_GUARDRAIL_EXCEEDED", "approximation_impact"):
        assert internal not in text



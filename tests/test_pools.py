"""三池规则（好公司池 / 收息池 / 银行池）的阈值、治理、快照、账本与年度重建测试。"""

from __future__ import annotations

import json, re, subprocess, sys
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from engine.monitor.batch import BALANCE_COLUMNS, CASHFLOW_COLUMNS, INCOME_COLUMNS
from engine.monitor.models import GovernanceFacts, PenaltyEvent
from engine.pools import ledger as pool_ledger, rebuild
from engine.pools.build import aggregate_dividends, build_companies, is_st_name
from engine.pools.cycle import classify_cycle
from engine.pools.metrics import compute_metrics
from engine.pools.models import (
    CONDITION_FAIL, CONDITION_PASS, CONDITION_PENDING, CONDITION_UNTESTED,
    OUT_OF_SCOPE_FINANCIAL, OUT_OF_SCOPE_NON_BANK, OUT_OF_SCOPE_SHORT_HISTORY, OUT_OF_SCOPE_ST,
    STATUS_IN_POOL, STATUS_NOT_IN_POOL, STATUS_OUT_OF_SCOPE, STATUS_PENDING,
    Company, FinancialYear, GovernancePenalty, MetricValue,
)
from engine.pools.policy import load_policy
from engine.pools.runner import PoolSpec
from engine.pools.screener import evaluate_company, evaluate_pool
from engine.pools.snapshot import SnapshotError, build_snapshot_dir, load_snapshot_dir
from engine.pools.tables import write_table

GOVERNANCE_IDS = ("audit_opinion", "no_penalty", "pledge_ratio")
POLICY_FILES = {"quality": "quality-pool-v1.2", "income": "income-pool-v1", "bank": "bank-pool-v1"}
POOL_KINDS = ("quality", "income", "bank")
CLOCK = datetime(2026, 11, 23, 12, 0, tzinfo=ZoneInfo("Asia/Singapore"))
CODES = ("600000", "600001", "600002")
DIVIDEND_PERIODS = [f"{year}-{half}" for year in range(2021, 2027) for half in ("06-30", "12-31")]
_yearly = dict(
    parent_netprofit=15.0, revenue=100.0, parent_equity=100.0, operating_cashflow=15.0, capex=0.0,
    total_profit=15.0, interest_expense=0.0, depreciation=0.0, amortization=0.0,
    interest_debt=0.0, monetary_funds=10.0,
)
_opinions = {year: "标准无保留意见" for year in range(2021, 2026)}


@pytest.fixture(scope="module")
def policies(project_root):
    return {kind: load_policy(project_root / "data" / "policies" / f"{name}.json") for kind, name in POLICY_FILES.items()}

# --- 合成公司与政策读取 ------------------------------------------------------
def _year(year, **overrides):
    return FinancialYear(fiscal_year=year, **{**_yearly, **overrides})


def _years(**overrides):
    return {year: _year(year, **overrides) for year in range(2016, 2026)}


def _dividend_map(amount=3.2, *, start=2016):
    return {year: amount for year in range(start, 2026)}


def _company(**overrides):
    years = {year: _year(year) for year in range(2015, 2026)}
    years.update(overrides.pop("years_override", {}))
    for year in overrides.pop("remove_years", ()):
        years.pop(year, None)
    payload = dict(
        code="600000", name="测试公司", exchange="SH", board="主板", industry="白酒", listing_date="2010-01-01",
        is_st=False, financial_excluded=False, financial_exclusion_reason=None, expected_years=tuple(range(2016, 2026)),
        years=years, dividends=_dividend_map())
    payload.update(overrides)
    return Company(**payload)


def _governed_company(**overrides):
    defaults = dict(
        audit_opinions=dict(_opinions), audit_available=True, penalties=(), penalty_available=True,
        controlling_shareholder="测试控股股东", controlling_pledge_ratio=0.0, pledge_report_date="2026-09-30",
        pledge_available=True, governance_in_scope=True, dividend_available_years=tuple(range(2016, 2026)), ownership="民企")
    defaults.update(overrides)
    return _company(**defaults)


def _income_year(year, **overrides):
    return _year(year, **{**dict(parent_netprofit=8.0, operating_cashflow=3.2, total_profit=8.0), **overrides})


def _income_years(**overrides):
    return {year: _income_year(year, **overrides) for year in range(2016, 2026)}


def _income_company(**overrides):
    years = {year: _income_year(year) for year in range(2015, 2026)}
    years.update(overrides.pop("years_override", {}))
    return _governed_company(years_override=years, **overrides)


def _bank_row(date, *, report_type="年报", roe=10.0, profit=8.0, npl=1.0, provision=250.0, core=10.0, nim=2.0):
    return {"report_date": date, "report_type": report_type, "roe_weighted": roe, "parent_netprofit": profit,
            "npl_ratio": npl, "provision_coverage": provision, "core_tier1_ratio": core, "net_interest_margin": nim}


def _bank_reports(*, roe=10.0, recent_roe=None, loss_year=None, prior_npl=0.8, latest_npl=1.0, provision=250.0, core=10.0):
    rows = [_bank_row(f"{year}-12-31", roe=(recent_roe if recent_roe is not None and year >= 2023 else roe)) for year in range(2016, 2026)]
    if loss_year:
        rows[loss_year - 2016]["parent_netprofit"] = -1.0
    return rows + [
        _bank_row("2021-09-30", report_type="三季报", npl=prior_npl),
        _bank_row("2026-09-30", report_type="三季报", npl=latest_npl, provision=provision, core=core),
    ]


def _bank_company(**overrides):
    reports = overrides.pop("bank_reports", _bank_reports())
    defaults = dict(
        code="600036", name="测试银行", industry="银行Ⅱ", financial_excluded=True,
        financial_exclusion_reason="银行Ⅱ", bank_reports=tuple(reports))
    defaults.update(overrides)
    return _governed_company(**defaults)


def _penalty(**overrides):
    values = dict(date="2024-05-01", event_type="行政处罚", title="关于收到行政处罚决定书的公告",
                  reason="年度报告存在虚假记载", doc_no="〔2024〕12号", url="https://example.org/1",
                  info_disclosure=True, counted=True)
    values.update(overrides)
    return GovernancePenalty(**values)


DEFAULT_COMPANIES = {"quality": _company, "income": _income_company, "bank": _bank_company}
GOVERNED_COMPANIES = {"quality": _governed_company, "income": _income_company, "bank": _bank_company}


def _condition(result, condition_id):
    return next(item for item in result.conditions if item.condition_id == condition_id)


def _dividend_row(period, amount, *, progress="实施分配"):
    return {"SECUCODE": "600000.SH", "REPORT_DATE": period, "PRETAX_BONUS_RMB": amount, "TOTAL_SHARES": 100,
            "ASSIGN_PROGRESS": progress, "IMPL_PLAN_PROFILE": "中期" if period.endswith("06-30") else "年度", "NOTICE_DATE": "2026-04-01"}


def _raw_row():
    return {"SECUCODE": "600000.SH", "TOTAL_PARENT_EQUITY": 100.0, "PARENT_NETPROFIT": 15.0,
            "NETCASH_OPERATE": 15.0, "CONSTRUCT_LONG_ASSET": 0.0, "TOTAL_PROFIT": 15.0,
            "FE_INTEREST_EXPENSE": 0.0, "MONETARYFUNDS": 10.0, "SHORT_LOAN": 0.0}

# --- 年度重建夹具（离线合成表） ----------------------------------------------
def _row(code, year):
    profit = 5.0 if code == "600002" else 20.0
    return {"SECUCODE": f"{code}.SH", "SECURITY_CODE": code, "SECURITY_NAME_ABBR": f"测试{code[-1]}",
            "REPORT_DATE": f"{year}-12-31", "NOTICE_DATE": f"{year + 1}-04-01", "TOTAL_PARENT_EQUITY": 100.0,
            "PARENT_NETPROFIT": profit, "TOTAL_OPERATE_INCOME": 200.0, "TOTAL_PROFIT": profit, "FE_INTEREST_EXPENSE": 0.0,
            "NETCASH_OPERATE": profit, "CONSTRUCT_LONG_ASSET": 0.0, "MONETARYFUNDS": 50.0, "SHORT_LOAN": 0.0, "TOTAL_ASSETS": 200.0}


def _dividend_rows(period):
    year = int(period[:4])
    if year > 2025:
        return []
    return [{"SECUCODE": f"{code}.SH", "SECURITY_CODE": code, "SECURITY_NAME_ABBR": f"测试{code[-1]}",
             "REPORT_DATE": period, "PRETAX_BONUS_RMB": 1.0, "TOTAL_SHARES": 40.0, "ASSIGN_PROGRESS": "实施分配",
             "IMPL_PLAN_PROFILE": "中期" if period.endswith("06-30") else "年度", "NOTICE_DATE": f"{year + 1}-06-01"} for code in CODES]


def _write_tables(directory):
    directory.mkdir(parents=True, exist_ok=True)

    def put(name, rows, columns, kind, report_date=None):
        meta = {"kind": kind, "source_id": "fixture", "publisher": "夹具", "interface": name, "url": ""}
        if report_date:
            meta["report_date"] = report_date
        write_table(directory / f"{name}.csv.gz", rows, columns, metadata=meta)
        return directory / f"{name}.csv.gz"

    paths = [
        put("universe", [{"code": code, "name": f"测试{code[-1]}", "exchange": "SH", "board": "主板",
                          "listing_date": "2010-01-01", "industry_csrc": "C 制造业"} for code in CODES],
            ["code", "name", "exchange", "board", "listing_date", "industry_csrc"], "universe"),
        put("industry", [{"code": code, "industry": "白酒", "board_name": "白酒"} for code in CODES],
            ["code", "industry", "board_name"], "industry", "2025-12-31"),
    ]
    for statement, years, columns in (
        ("balance", range(2015, 2026), BALANCE_COLUMNS),
        ("income", range(2016, 2026), INCOME_COLUMNS),
        ("cashflow", range(2016, 2026), CASHFLOW_COLUMNS),
    ):
        paths += [put(f"{statement}-{year}", [_row(code, year) for code in CODES], columns, statement, f"{year}-12-31") for year in years]
    names = ["SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "REPORT_DATE", "PRETAX_BONUS_RMB", "TOTAL_SHARES", "ASSIGN_PROGRESS", "IMPL_PLAN_PROFILE", "NOTICE_DATE"]
    paths += [put(f"dividends-{period}", _dividend_rows(period), names, "dividends", period) for period in DIVIDEND_PERIODS]
    return paths


class _FakeSource:
    fetched_at = CLOCK.isoformat(timespec="seconds")

    def fetch_statement(self, statement, period):
        return [_row(code, int(period[:4])) for code in CODES]

    def fetch_dividends(self, period):
        return _dividend_rows(period)

    def fetch_industry(self, period):
        return [{"code": code, "industry": "白酒", "board_name": "白酒"} for code in CODES]

    def fetch_governance_many(self, codes, *, workers=4):
        penalty = PenaltyEvent(date="2026-10-01", event_type="行政处罚", title="测试处罚", subject="公司本身", role="company", counted=True, subject_unknown=False)
        return {code: GovernanceFacts(
            code=code, name=codes[code], penalties=(penalty,) if code == "600001" else (),
            audit_opinions=dict(_opinions), pledge_ratio=0.1, pledge_subject="测试控股",
            pledge_date="2025-12-31", pledge_source="fixture",
        ) for code in codes}


def _base_pool(tmp_path, project_root):
    policy_path = project_root / "data" / "policies" / "quality-pool-v1.2.json"
    pool_dir = tmp_path / "quality-pool"
    directory, _manifest = build_snapshot_dir(
        _write_tables(tmp_path / "tables"), parent=pool_dir, as_of="2026-11-12",
        window={"start_fy": 2016, "end_fy": 2025, "min_years": 7, "window_years": 10},
        scope=load_policy(policy_path).raw["scope"], sources=[], untested_conditions=[],
    )
    (pool_dir / "manifest.json").write_text(json.dumps({"current": directory.name}), encoding="utf-8")
    return pool_dir

# --- 规则文件与三池共用行为 --------------------------------------------------
@pytest.mark.parametrize("kind", POOL_KINDS)
def test_policy_is_approved_and_all_parameters_have_basis(kind, policies):
    policy = policies[kind]
    assert policy.policy_id == POLICY_FILES[kind] and policy.approved is True and policy.status == "approved"
    assert len(policy.conditions()) == (12 if kind == "bank" else 11) and policy.untested_conditions() == []
    for name, node in policy.raw["parameters"].items():
        assert node.get("basis") and node.get("source") and "value" in node, name
    if kind == "quality":
        assert "只计下列主体" in policy.raw["definitions"]["penalty"]["definition"]
        assert "第一大股东" in policy.raw["definitions"]["pledge_ratio"]["no_controller"]


@pytest.mark.parametrize("kind,untested", [("quality", 3), ("income", 0), ("bank", 0)])
def test_default_company_passes_each_pool(kind, untested, policies):
    result = evaluate_company(DEFAULT_COMPANIES[kind](), policies[kind])
    assert result.status == STATUS_IN_POOL and result.failing == [] and result.pending == [] and len(result.untested) == untested
    if untested:
        audit = _condition(result, "audit_opinion")
        assert audit.status == CONDITION_UNTESTED and audit.value is None and (audit.reason or "").strip()


@pytest.mark.parametrize("kind", POOL_KINDS)
def test_each_pool_wires_the_shared_governance_conditions(kind, policies):
    result = evaluate_company(GOVERNED_COMPANIES[kind](), policies[kind])
    for cid in GOVERNANCE_IDS:
        assert _condition(result, cid).status == CONDITION_PASS, cid
        for key in ("metric", "operator", "parameter", "unit", "distance"):
            assert policies[kind].condition(cid)[key] == policies["quality"].condition(cid)[key], (cid, key)
        param, quality_param = policies[kind].condition(cid)["parameter"], policies["quality"].condition(cid)["parameter"]
        assert policies[kind].parameter(param)["value"] == policies["quality"].parameter(quality_param)["value"]


@pytest.mark.parametrize("kind", POOL_KINDS)
def test_ownership_does_not_change_judgement(kind, policies):
    state = evaluate_company(GOVERNED_COMPANIES[kind](ownership="央企"), policies[kind])
    private = evaluate_company(GOVERNED_COMPANIES[kind](ownership="民企"), policies[kind])
    assert state.status == private.status
    assert [(item.condition_id, item.status) for item in state.conditions] == [(item.condition_id, item.status) for item in private.conditions]


@pytest.mark.parametrize("kind,overrides,reason", [
    ("quality", {"industry": "银行", "financial_excluded": True, "financial_exclusion_reason": "银行"}, OUT_OF_SCOPE_FINANCIAL),
    ("income", {"financial_excluded": True, "financial_exclusion_reason": "银行"}, OUT_OF_SCOPE_FINANCIAL),
    ("quality", {"is_st": True}, OUT_OF_SCOPE_ST),
    ("income", {"is_st": True}, OUT_OF_SCOPE_ST),
    ("bank", {"is_st": True}, OUT_OF_SCOPE_ST),
    ("quality", {"expected_years": tuple(range(2020, 2026))}, OUT_OF_SCOPE_SHORT_HISTORY),
    ("bank", {"expected_years": tuple(range(2021, 2026))}, OUT_OF_SCOPE_SHORT_HISTORY),
    ("bank", {"industry": "白酒", "financial_excluded": False, "financial_exclusion_reason": None}, OUT_OF_SCOPE_NON_BANK),
])
def test_out_of_scope_reasons(kind, overrides, reason, policies):
    result = evaluate_company(GOVERNED_COMPANIES[kind](**overrides), policies[kind])
    assert result.status == STATUS_OUT_OF_SCOPE and result.metrics.get("out_of_scope_reason") == reason

# --- 好公司池阈值 ------------------------------------------------------------
QUALITY_CASES = [
    ("roe_average", {}, CONDITION_PASS, 0.15, False),
    ("roe_average", {"years_override": _years(parent_netprofit=14.99)}, CONDITION_FAIL, None, True),
    ("roe_consistency", {"years_override": {**_years(), 2016: _year(2016, parent_netprofit=5.0), 2017: _year(2017, parent_netprofit=5.0)}}, CONDITION_PASS, 0.8, False),
    ("roe_consistency", {"years_override": {**_years(), 2016: _year(2016, parent_netprofit=5.0), 2017: _year(2017, parent_netprofit=5.0), 2018: _year(2018, parent_netprofit=5.0)}}, CONDITION_FAIL, None, False),
    ("roe_recent", {"years_override": {**_years(), 2023: _year(2023, parent_netprofit=12.0), 2024: _year(2024, parent_netprofit=12.0), 2025: _year(2025, parent_netprofit=12.0)}}, CONDITION_PASS, 0.12, False),
    ("roe_recent", {"years_override": {**_years(), 2023: _year(2023, parent_netprofit=12.0), 2024: _year(2024, parent_netprofit=12.0), 2025: _year(2025, parent_netprofit=11.99)}}, CONDITION_FAIL, None, False),
    ("cash_conversion", {"years_override": _years(parent_netprofit=20.0, operating_cashflow=16.0)}, CONDITION_PASS, 0.8, False),
    ("cash_conversion", {"years_override": {**_years(parent_netprofit=20.0, operating_cashflow=16.0), 2025: _year(2025, parent_netprofit=20.0, operating_cashflow=15.99)}}, CONDITION_FAIL, None, False),
    ("fcf_positive", {"years_override": _years(operating_cashflow=10.0, capex=10.0)}, CONDITION_FAIL, 0.0, False),
    ("loss_years", {"years_override": {**_years(), 2019: _year(2019, parent_netprofit=-1.0)}}, CONDITION_FAIL, 1, False),
    ("net_debt_ebitda", {"years_override": {**_years(), 2025: _year(2025, interest_debt=30.0, monetary_funds=10.0, total_profit=10.0)}}, CONDITION_FAIL, 2.0, False),
    ("net_debt_ebitda", {"years_override": {**_years(), 2025: _year(2025, interest_debt=29.99, monetary_funds=10.0, total_profit=10.0)}}, CONDITION_PASS, None, False),
    ("dividend_payout", {"dividends": _dividend_map(3.0, start=2021)}, CONDITION_PASS, 0.2, False),
    ("dividend_payout", {"dividends": _dividend_map(2.99, start=2021)}, CONDITION_FAIL, None, False),
]


@pytest.mark.parametrize("cid,overrides,expected,value,distance_negative", QUALITY_CASES)
def test_quality_threshold_boundaries(cid, overrides, expected, value, distance_negative, policies):
    condition = _condition(evaluate_company(_company(**overrides), policies["quality"]), cid)
    assert condition.status == expected
    if value is not None:
        assert condition.value == pytest.approx(value)
    if distance_negative:
        assert condition.distance_abs < 0


def test_quality_missing_data_and_failure_wording(policies):
    years = _years()
    result = evaluate_company(_company(years_override=years, remove_years=(2020,)), policies["quality"])
    assert result.status in (STATUS_PENDING, STATUS_NOT_IN_POOL) and result.status != STATUS_IN_POOL
    assert _condition(result, "roe_average").status in (CONDITION_FAIL, CONDITION_PENDING)
    years[2025] = replace(years[2025], operating_cashflow=None)
    result = evaluate_company(_company(years_override=years), policies["quality"])
    assert result.status != STATUS_IN_POOL and _condition(result, "cash_conversion").status == CONDITION_PENDING
    failed = evaluate_company(_company(years_override=_years(parent_netprofit=14.99)), policies["quality"])
    reason = _condition(failed, "roe_average").reason or ""
    assert reason.startswith("观测值 ") and "，要求 " in reason and not re.search(r"\d% ≥ [\d.]+%，未通过", reason)


def test_quality_near_miss_funnel_and_sensitivity(policies):
    good = _company()
    near = _company(code="600001", name="差一点", dividends=_dividend_map(1.0, start=2021))
    bad = _company(code="600002", name="差很多", years_override={2020: _year(2020, parent_netprofit=-1.0)})
    run = evaluate_pool([good, near, bad], policies["quality"], as_of="2026-11-12", snapshot_id="qps-test")
    assert run.counts[STATUS_IN_POOL] == 1 and run.counts[STATUS_NOT_IN_POOL] == 2
    assert len(run.near_misses) == 1 and run.near_misses[0]["code"] == "600001"
    assert [item["in_pool"] for item in run.sensitivity["roe_average_min"]["values"]] == [1, 1, 0]
    replay = evaluate_pool([good, near, bad], policies["quality"], as_of="2026-11-12", snapshot_id="qps-test")
    assert [item.to_dict() for item in run.results] == [item.to_dict() for item in replay.results]



# --- 共用治理条件（好公司池 v1.2） -------------------------------------------
GOVERNANCE_CASES = [
    ("audit_opinion", {}, CONDITION_PASS, None, None),
    ("audit_opinion", {"audit_opinions": {**_opinions, 2024: "保留意见"}}, CONDITION_FAIL, 1, None),
    ("audit_opinion", {"audit_opinions": {year: text for year, text in _opinions.items() if year != 2021}}, CONDITION_PENDING, None, None),
    ("no_penalty", {}, CONDITION_PASS, None, None),
    ("no_penalty", {"penalties": (_penalty(),)}, CONDITION_FAIL, 1, None),
    ("no_penalty", {"penalty_available": False}, CONDITION_PENDING, None, None),
    ("no_penalty", {"penalties": (_penalty(counted=False, subject_role="unknown"),), "penalty_subject_unknown": True}, CONDITION_PENDING, None, "主体身份不明"),
    ("no_penalty", {"penalties": (_penalty(date="2022-05-28", title="关于公司股东收到行政处罚决定书的公告", counted=False, subject="上海瀛翊投资中心（有限合伙）", subject_role="other_shareholder"),)}, CONDITION_PASS, 0, None),
    ("pledge_ratio", {"controlling_pledge_ratio": 0.5}, CONDITION_PASS, None, None),
    ("pledge_ratio", {"controlling_pledge_ratio": 0.5000001}, CONDITION_FAIL, None, None),
    ("pledge_ratio", {"pledge_available": False}, CONDITION_PENDING, None, None),
]


@pytest.mark.parametrize("cid,overrides,expected,value,reason_text", GOVERNANCE_CASES)
def test_governance_condition_states(cid, overrides, expected, value, reason_text, policies):
    result = evaluate_company(_governed_company(**overrides), policies["quality"])
    condition = _condition(result, cid)
    assert condition.status == expected
    if value is not None:
        assert condition.value == value
    if reason_text:
        assert reason_text in (condition.reason or "")
    if expected != CONDITION_PASS:
        assert result.status != STATUS_IN_POOL

# --- 稳定收息池阈值 ----------------------------------------------------------
INCOME_CASES = [
    ("roe_average", {}, CONDITION_PASS),
    ("roe_average", {"years_override": _income_years(parent_netprofit=7.99)}, CONDITION_FAIL),
    ("roe_min", {"years_override": {**_income_years(parent_netprofit=8.34), 2020: _income_year(2020, parent_netprofit=5.0)}}, CONDITION_PASS),
    ("roe_min", {"years_override": {**_income_years(parent_netprofit=8.34), 2020: _income_year(2020, parent_netprofit=4.99)}}, CONDITION_FAIL),
    ("loss_years", {"years_override": {**_income_years(), 2019: _income_year(2019, parent_netprofit=-1.0)}}, CONDITION_FAIL),
    ("profit_decline_years", {"years_override": {**_income_years(), 2017: _income_year(2017, parent_netprofit=5.0), 2018: _income_year(2018, parent_netprofit=8.0)}}, CONDITION_PASS),
    ("profit_decline_years", {"years_override": {**_income_years(), 2017: _income_year(2017, parent_netprofit=5.0), 2018: _income_year(2018, parent_netprofit=8.0), 2019: _income_year(2019, parent_netprofit=5.0), 2020: _income_year(2020, parent_netprofit=8.0)}}, CONDITION_FAIL),
    ("profit_decline_years", {"remove_years": (2017,)}, CONDITION_FAIL),
    ("profit_decline_years", {"years_override": {**_income_years(), 2017: _income_year(2017, parent_netprofit=None)}}, CONDITION_PENDING),
    ("dividend_every_year", {"dividends": {**_dividend_map(), 2018: 0.0}}, CONDITION_FAIL),
    ("dividend_payout", {}, CONDITION_PASS),
    ("dividend_payout", {"dividends": _dividend_map(3.19)}, CONDITION_FAIL),
    ("fcf_to_dividend", {}, CONDITION_PASS),
    ("fcf_to_dividend", {"years_override": _income_years(operating_cashflow=3.16)}, CONDITION_FAIL),
    ("fcf_to_dividend", {"dividends": _dividend_map(0.0)}, CONDITION_FAIL),
    ("net_debt_ebitda", {"years_override": {**_income_years(), 2025: _income_year(2025, total_profit=10.0, interest_debt=50.0, monetary_funds=10.0)}}, CONDITION_FAIL),
    ("net_debt_ebitda", {"years_override": {**_income_years(), 2025: _income_year(2025, total_profit=10.0, interest_debt=49.9, monetary_funds=10.0)}}, CONDITION_PASS),
    ("net_debt_ebitda", {"years_override": {**_income_years(), 2025: _income_year(2025, total_profit=None, interest_debt=50.0, monetary_funds=10.0)}}, CONDITION_PENDING),
    (("roe_average", "roe_min", "loss_years", "profit_decline_years"), {"remove_years": (2018,)}, CONDITION_FAIL),
    (("dividend_payout", "fcf_to_dividend"), {"remove_years": (2023,)}, CONDITION_FAIL),
    (("dividend_every_year", "dividend_payout", "fcf_to_dividend"), {"dividend_available_years": tuple(range(2016, 2025))}, CONDITION_PENDING),
]


@pytest.mark.parametrize("cids,overrides,expected", INCOME_CASES)
def test_income_threshold_boundaries(cids, overrides, expected, policies):
    for cid in (cids,) if isinstance(cids, str) else cids:
        assert _condition(evaluate_company(_income_company(**overrides), policies["income"]), cid).status == expected, cid

# --- 银行池阈值 --------------------------------------------------------------
BANK_CASES = [
    ("roe_average", {"bank_reports": _bank_reports()}, CONDITION_PASS),
    ("roe_average", {"bank_reports": _bank_reports(roe=9.99)}, CONDITION_FAIL),
    ("roe_recent", {"bank_reports": _bank_reports(recent_roe=9.0)}, CONDITION_PASS),
    ("roe_recent", {"bank_reports": _bank_reports(recent_roe=8.99)}, CONDITION_FAIL),
    ("loss_years", {"bank_reports": _bank_reports(loss_year=2019)}, CONDITION_FAIL),
    ("npl_ratio", {"bank_reports": _bank_reports(latest_npl=1.5)}, CONDITION_PASS),
    ("npl_ratio", {"bank_reports": _bank_reports(latest_npl=1.51)}, CONDITION_FAIL),
    ("npl_change", {"bank_reports": _bank_reports(prior_npl=0.9, latest_npl=1.2)}, CONDITION_PASS),
    ("npl_change", {"bank_reports": _bank_reports(prior_npl=0.9, latest_npl=1.21)}, CONDITION_FAIL),
    ("provision_coverage", {"bank_reports": _bank_reports(provision=200.0)}, CONDITION_PASS),
    ("provision_coverage", {"bank_reports": _bank_reports(provision=199.99)}, CONDITION_FAIL),
    ("core_tier1", {"bank_reports": _bank_reports(core=9.0)}, CONDITION_PASS),
    ("core_tier1", {"bank_reports": _bank_reports(core=8.99)}, CONDITION_FAIL),
    ("dividend_every_year", {"dividends": {**_dividend_map(), 2018: 0.0}}, CONDITION_FAIL),
    ("dividend_payout", {"dividends": _dividend_map(2.0)}, CONDITION_PASS),
    ("dividend_payout", {"dividends": _dividend_map(1.99)}, CONDITION_FAIL),
    (("dividend_every_year",), {"dividend_available_years": tuple(range(2016, 2025))}, CONDITION_PENDING),
]


@pytest.mark.parametrize("cids,overrides,expected", BANK_CASES)
def test_bank_threshold_boundaries(cids, overrides, expected, policies):
    result = evaluate_company(_bank_company(**overrides), policies["bank"])
    for cid in (cids,) if isinstance(cids, str) else cids:
        assert _condition(result, cid).status == expected, cid


def test_bank_missing_metric_and_annual_report(policies):
    pending = evaluate_company(_bank_company(bank_reports=[]), policies["bank"])
    assert pending.status == STATUS_PENDING and _condition(pending, "provision_coverage").status == CONDITION_PENDING
    assert _condition(evaluate_company(_bank_company(remove_years=(2020,)), policies["bank"]), "roe_average").status == CONDITION_FAIL


@pytest.mark.parametrize("kind", ["income", "bank"])
def test_pool_metrics_are_metric_values(kind, policies):
    keys = {
        "income": ("roe_average", "roe_min", "loss_years", "profit_decline_years", "dividend_missing_years", "dividend_payout", "fcf_to_dividend", "net_debt_to_ebitda", "audit_nonstandard_years", "penalty_count", "pledge_ratio"),
        "bank": ("roe_average", "roe_recent_average", "loss_years", "npl_ratio", "npl_change_5y", "provision_coverage", "core_tier1_ratio", "dividend_missing_years", "dividend_payout", "audit_nonstandard_years", "penalty_count", "pledge_ratio"),
    }[kind]
    assert all(isinstance(compute_metrics(GOVERNED_COMPANIES[kind](), policies[kind])[key], MetricValue) for key in keys)

# --- 快照、账本与构建工具 ----------------------------------------------------
def test_snapshot_round_trip_and_tamper_detection(tmp_path, policies):
    target, manifest = build_snapshot_dir(
        _write_tables(tmp_path / "tables"), parent=tmp_path / "snapshots", as_of="2026-11-12",
        window={"start_fy": 2016, "end_fy": 2025, "min_years": 7},
        scope={"exclude_financial_industries": ["银行"]}, sources=[{"id": "test"}], untested_conditions=[],
    )
    loaded, companies, _stats = load_snapshot_dir(target)
    assert loaded["snapshot_id"] == manifest["snapshot_id"] and len(companies) == 3
    assert evaluate_company(companies[0], policies["quality"]).status == STATUS_IN_POOL
    (target / "balance-2020.csv.gz").write_bytes((target / "balance-2020.csv.gz").read_bytes() + b"tamper")
    with pytest.raises(SnapshotError):
        load_snapshot_dir(target)


def test_pool_ledger_appends_skips_conflicts_and_detects_tamper(tmp_path, policies):
    path = tmp_path / "quality-pool.jsonl"
    good = evaluate_pool([_company()], policies["quality"], as_of="2026-11-12", snapshot_id="qps-test")
    bad = evaluate_pool([_company(years_override={2020: _year(2020, parent_netprofit=-1.0)})], policies["quality"], as_of="2026-11-12", snapshot_id="qps-test")
    assert pool_ledger.append(path, good, pool="quality", dry_run=False) == 0
    assert pool_ledger.append(path, good, pool="quality", dry_run=False) == 0
    assert pool_ledger.append(path, bad, pool="quality", dry_run=False) == 1
    assert pool_ledger.check(path, pool="quality") == 0
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[0]["pool_codes"] = []
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    assert pool_ledger.check(path, pool="quality") == 1


def test_build_companies_scope_and_coverage():
    names = {"600000": "正常公司", "600001": "*ST风险", "600002": "某银行", "600003": "新公司"}
    universe = [{"code": code, "name": name, "exchange": "SH", "board": "主板",
                 "listing_date": "2020-01-01" if code == "600003" else "2010-01-01"} for code, name in names.items()]
    row = _raw_row()
    statements = {
        "balance": {year: {code: row for code in CODES} for year in range(2015, 2026)},
        "income": {year: {code: row for code in CODES} for year in range(2016, 2026)},
        "cashflow": {year: {code: row for code in CODES} for year in range(2016, 2026)},
    }
    for year in range(2020, 2026):
        for statement in statements:
            statements[statement][year]["600003"] = row
    companies, stats = build_companies(
        universe, statements, [], {}, {"600002": "银行"},
        financial_industries={"银行", "保险", "证券", "多元金融"}, window_start=2016, window_end=2025, min_years=7,
    )
    assert stats["universe"] == 4 and stats["st"] == 1 and stats["financial"] == 1 and stats["short_history"] == 1
    assert stats["evaluated"] == stats["complete"] == 1 and stats["coverage"] == 1.0
    by_code = {company.code: company for company in companies}
    assert by_code["600001"].is_st is True and by_code["600002"].financial_excluded is True
    assert by_code["600003"].expected_years == tuple(range(2020, 2026))
    assert aggregate_dividends([_dividend_row("2025-06-30", 1.0), _dividend_row("2025-12-31", 2.0)])["600000"][2025] == pytest.approx(30.0)
    assert aggregate_dividends([_dividend_row("2025-12-31", 2.0, progress="取消分配")]) == {}
    assert is_st_name("*ST海航") and is_st_name("ST中珠") and not is_st_name("贵州茅台")


def test_cycle_marker_matches_valuation_classification():
    revenues = (100.0, 140.0, 90.0, 150.0, 80.0, 160.0, 100.0, 180.0, 110.0, 200.0)
    company = _company(industry="煤炭", years_override={year: _year(year, parent_netprofit=20.0, revenue=value) for year, value in zip(range(2016, 2026), revenues)})
    assert classify_cycle(company)["family"] == "cyclical" and classify_cycle(company)["is_cyclical"] is True

# --- 年度重建（离线） --------------------------------------------------------
def test_rebuild_then_screen_from_fixture(tmp_path, project_root):
    policy_path = project_root / "data" / "policies" / "quality-pool-v1.2.json"
    pool_dir = _base_pool(tmp_path, project_root)
    policy = load_policy(policy_path)
    spec = PoolSpec("quality", "好公司池", pool_dir, policy_path, tmp_path / "ledger.jsonl")
    result = rebuild.rebuild_pool(spec, _FakeSource(), clock=CLOCK, parent=tmp_path / "out")
    assert result.directory.exists() and result.candidates == 2
    snapshot, companies, _stats = load_snapshot_dir(result.directory)
    run = evaluate_pool(companies, policy, as_of=snapshot["as_of"], snapshot_id=snapshot["snapshot_id"])
    by_code = {item.code: item for item in run.results}
    assert by_code["600000"].status == STATUS_IN_POOL and by_code["600001"].status == STATUS_NOT_IN_POOL and "未通过" in (by_code["600001"].reason or "")
    assert by_code["600002"].status == STATUS_NOT_IN_POOL
    assert {"governance_audit", "governance_penalty", "governance_pledge", "governance_coverage"} <= {entry["kind"] for entry in snapshot["tables"]}


def test_annual_progress_lines_carry_time_and_total(capsys):
    from engine.pools import progress as pool_progress, runner

    assert runner.run_annual(dry_run=True) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert all(re.fullmatch(r"\[\d{2}:\d{2}:\d{2}\] .+", line) for line in lines) and "总用时" in lines[-1]
    assert [pool_progress.duration_text(seconds) for seconds in (7, 65, 3661)] == ["7 秒", "1 分 5 秒", "1 小时 1 分 1 秒"]

# --- 已提交三池数据：结构、只追加与账本哈希 ---------------------------------
COMMITTED_POOLS = [
    ("quality", "quality-pool", "quality-pool-v1.2", 138,
     ("quality-pool-v1-draft", "quality-pool-v1.1-draft", "quality-pool-v1.2-draft", "quality-pool-v1.2"),
     ("governance_audit", "governance_penalty", "governance_pledge", "governance_coverage")),
    ("income", "income-pool", "income-pool-v1", 142,
     ("income-pool-v1-draft", "income-pool-v1"), ("ownership", "governance_audit")),
    ("bank", "bank-pool", "bank-pool-v1", 11,
     ("bank-pool-v1-draft", "bank-pool-v1"), ("bank_indicators", "bank_profile", "ownership")),
]


@pytest.mark.parametrize("kind,dirname,policy_id,count,policy_ids,kinds", COMMITTED_POOLS)
def test_committed_pool_data_and_ledger_are_intact(kind, dirname, policy_id, count, policy_ids, kinds, project_root):
    directory = project_root / "data" / dirname
    ledger_path = project_root / "data" / "ledger" / f"{kind}-pool.jsonl"
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    snapshot, companies, _stats = load_snapshot_dir(directory / manifest["current"])
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    rows = pool_ledger.read(ledger_path)
    assert manifest["snapshot_id"] == snapshot["snapshot_id"] and companies
    assert report["meta"]["policy_id"] == policy_id and report["meta"]["snapshot_id"] == manifest["snapshot_id"]
    assert report["counts"]["in_pool"] == len(report["in_pool"]) == count
    assert set(kinds) <= {table["kind"] for table in snapshot["tables"]}
    assert [row["policy_id"] for row in rows] == list(policy_ids) and all(row["record_id"].startswith(pool_ledger.RECORD_PREFIX[kind]) for row in rows)
    assert pool_ledger.problems(ledger_path, pool=kind) == [] and rows[-1]["counts"]["in_pool"] == count
    assert set(rows[-1]["pool_codes"]) == {item["code"] for item in report["in_pool"]}


def test_ask_json_bank_card_has_formal_conclusion(project_root):
    result = subprocess.run(
        [sys.executable, "-m", "engine.app", "--no-update", "--json", "招商银行怎么样"],
        cwd=project_root, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-500:]
    payload = json.loads(result.stdout)
    assert payload["data"]["conclusion"] in ("candidate_buy_point", "wait", "avoid")
    assert payload["data"]["company_type"] == "银行池"
    assert "银行专用估值政策 v3.0" in payload["markdown"] and "已批准" in payload["markdown"]
    assert "市净率" in payload["markdown"] and "分位" in payload["markdown"]
    assert "PB-ROE 理论价" not in payload["markdown"]
    for term in ("三档价值", "买点线", "资金成本 k"):
        assert term not in payload["markdown"], term

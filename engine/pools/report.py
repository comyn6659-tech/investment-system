"""三池报告：把一次筛选结果整理成机器可读 JSON（名单、只差一条、漏斗、敏感性）。

报告结构与字段按池固定：好公司池与收息池带行业分布，银行池不带行业分布；
收息池另附治理/分红覆盖与两池交集，银行池另附银行数据覆盖。
报告只整理筛选结果，不重新判断、不改阈值。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from engine.pools.models import STATUS_IN_POOL, PoolRun
from engine.pools.policy import PoolPolicy
from engine.pools.tables import read_table

WARNING = "规则为未批准草案；入池只说明历史公开数据符合规则，不说明现在便宜，也不构成买入建议。"
OWNERSHIP_CATEGORIES = ("央企", "地方国企", "民企", "外资", "其他")

SCORECARD_FIELDS = {
    "quality": (
        ("roe_average", "metric"),
        ("roe_above_share", "metric"),
        ("roe_recent_average", "metric"),
        ("cash_conversion", "metric"),
        ("fcf_total", "metric"),
        ("loss_years", "metric"),
        ("net_debt_to_ebitda", "metric"),
        ("dividend_payout", "metric"),
        ("audit_nonstandard_years", "metric"),
        ("penalty_count", "metric"),
        ("pledge_ratio", "metric"),
        ("cycle_label", "cycle_label"),
        ("is_cyclical", "is_cyclical"),
    ),
    "income": (
        ("roe_average", "metric"),
        ("roe_min", "metric"),
        ("loss_years", "metric"),
        ("profit_decline_years", "metric"),
        ("dividend_missing_years", "metric"),
        ("dividend_payout", "metric"),
        ("fcf_to_dividend", "metric"),
        ("net_debt_to_ebitda", "metric"),
        ("audit_nonstandard_years", "metric"),
        ("penalty_count", "metric"),
        ("pledge_ratio", "metric"),
        ("ownership", "ownership"),
    ),
    "bank": (
        ("roe_average", "metric"),
        ("roe_recent_average", "metric"),
        ("loss_years", "metric"),
        ("npl_ratio", "metric"),
        ("npl_change_5y", "metric"),
        ("provision_coverage", "metric"),
        ("core_tier1_ratio", "metric"),
        ("net_interest_margin", "raw"),
        ("dividend_missing_years", "metric"),
        ("dividend_payout", "metric"),
        ("audit_nonstandard_years", "metric"),
        ("penalty_count", "metric"),
        ("pledge_ratio", "metric"),
        ("ownership", "ownership"),
    ),
}


def _metric(metrics: Mapping[str, Any], key: str) -> Any:
    node = metrics.get(key)
    if isinstance(node, Mapping):
        return node.get("value")
    return None


def _scorecard(pool: str, item: Any) -> dict[str, Any]:
    metrics = item.metrics or {}
    conditions = {cond.condition_id: cond for cond in item.conditions}
    row: dict[str, Any] = {
        "code": item.code,
        "name": item.name,
        "board": item.board,
        "industry": item.industry,
        "status": item.status,
        "reason": item.reason,
        "window_years": len(item.window_years),
        "available_years": len(item.available_years),
    }
    for key, kind in SCORECARD_FIELDS[pool]:
        if kind == "metric":
            row[key] = _metric(metrics, key)
        elif kind == "cycle_label":
            row[key] = (metrics.get("cycle") or {}).get("label")
        elif kind == "is_cyclical":
            row[key] = (metrics.get("cycle") or {}).get("is_cyclical")
        elif kind == "ownership":
            row[key] = (metrics or {}).get("ownership")
        else:
            row[key] = metrics.get(key)
    row["failing_conditions"] = [cond.condition_id for cond in item.failing]
    row["pending_conditions"] = [cond.condition_id for cond in item.pending]
    if pool != "bank":
        row["untested_count"] = len(item.untested)
    row["condition_status"] = {cid: cond.status for cid, cond in conditions.items()}
    return row


def build_report(run: PoolRun, policy: PoolPolicy, snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """按池结构生成报告主体；额外覆盖信息由调用方按池追加。"""
    pool = policy.pool
    in_pool = [_scorecard(pool, item) for item in run.results if item.status == STATUS_IN_POOL]
    if pool == "bank":
        in_pool.sort(key=lambda row: row["code"])
    else:
        in_pool.sort(key=lambda row: (row["industry"] or "", row["code"]))
    report: dict[str, Any] = {
        "meta": {
            "as_of": run.as_of,
            "policy_id": run.policy_id,
            "policy_digest": run.policy_digest,
            "policy_status": policy.status,
            "approved": policy.approved,
            "snapshot_id": run.snapshot_id,
            "generated_at": run.generated_at,
            "window": snapshot.get("window"),
            "warning": WARNING,
        },
        "counts": run.counts,
        "untested_conditions": run.untested_conditions,
        "in_pool": in_pool,
        "near_misses": run.near_misses,
        "funnel": run.funnel,
        "sensitivity": run.sensitivity,
        "test_set": run.test_set,
    }
    if pool != "bank":
        report["industry_distribution"] = run.industry_distribution
    report["sources"] = snapshot.get("sources") or []
    report["snapshot_untested_conditions"] = snapshot.get("untested_conditions") or []
    return report


def governance_coverage(companies_by_code: dict[str, Any], candidates: list[dict]) -> dict:
    total = len(candidates)

    def available(flag: str) -> int:
        return sum(
            1
            for item in candidates
            if getattr(companies_by_code.get(item["code"]), flag, False)
        )

    return {
        key: {
            "total": total,
            "available": available(flag),
            "ratio": available(flag) / total if total else 0.0,
            "note": note,
        }
        for key, flag, note in (
            ("audit", "audit_available", "东方财富 F10 OPINION_TYPE；同 v1.2"),
            ("penalty", "penalty_available", "公告检索 + 主体判定；同 v1.2"),
            ("pledge", "pledge_available", "定期报告股东表；无控股股东按第一大股东口径；同 v1.2"),
        )
    }


def dividend_coverage(snapshot: Mapping[str, Any], companies: list, dividend_dir: Path) -> dict:
    years = set(range(2016, 2021))
    entries = [
        entry
        for entry in snapshot.get("tables") or []
        if entry.get("kind") == "dividends"
        and str(entry.get("report_date") or "")[:4] in {str(year) for year in years}
    ]
    periods = {str(entry.get("report_date") or "") for entry in entries if entry.get("report_date")}
    rows = sum(int(entry.get("rows") or 0) for entry in entries)
    coverage_rows = []
    for year in years:
        evaluated = [
            company
            for company in companies
            if not company.is_st and not company.financial_excluded and year in company.expected_years
        ]
        with_dividend = sum(
            1 for company in evaluated if float(company.dividends.get(year) or 0.0) > 0
        )
        coverage_rows.append(
            {
                "year": year,
                "evaluated": len(evaluated),
                "with_dividend": with_dividend,
                "without_dividend": len(evaluated) - with_dividend,
            }
        )
    invalid_rows = 0
    for path in sorted(Path(dividend_dir).glob("dividends-*.csv.gz")):
        year = path.name.split("dividends-")[1][:4]
        if year not in {str(item) for item in years}:
            continue
        for row in read_table(path):
            try:
                float(row.get("PRETAX_BONUS_RMB"))
            except (TypeError, ValueError):
                invalid_rows += 1
    return {
        "periods_expected": 10,
        "periods_available": len(periods),
        "rows": rows,
        "invalid_pretax_rows": invalid_rows,
        "years": coverage_rows,
    }


def load_report(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def both_pools(income_codes: set[str], companies_by_code: dict[str, Any], quality_report: dict) -> list[dict]:
    quality_codes = {item["code"] for item in quality_report.get("in_pool") or []}
    rows = []
    for code in sorted(income_codes & quality_codes):
        company = companies_by_code.get(code)
        rows.append(
            {
                "code": code,
                "name": company.name if company else "",
                "industry": company.industry if company else None,
            }
        )
    return rows


def _ownership_counts(companies_by_code: dict[str, Any], codes: set[str]) -> dict[str, int]:
    result: dict[str, int] = {}
    for code in codes:
        company = companies_by_code.get(code)
        ownership = company.ownership if company else None
        if ownership in OWNERSHIP_CATEGORIES:
            result[ownership] = result.get(ownership, 0) + 1
        else:
            result["未标记"] = result.get("未标记", 0) + 1
    return result


def income_ownership_distribution(
    companies_by_code: dict[str, Any], quality_codes: set[str], income_codes: set[str]
) -> dict:
    quality_counts = _ownership_counts(companies_by_code, quality_codes)
    income_counts = _ownership_counts(companies_by_code, income_codes)
    return {
        "quality": quality_counts,
        "income": income_counts,
        "quality_total": len(quality_codes),
        "income_total": len(income_codes),
        "quality_marked": sum(quality_counts.get(item, 0) for item in OWNERSHIP_CATEGORIES),
        "income_marked": sum(income_counts.get(item, 0) for item in OWNERSHIP_CATEGORIES),
    }


def bank_ownership_distribution(companies_by_code: dict[str, Any], codes: set[str]) -> dict:
    counts = _ownership_counts(companies_by_code, codes)
    marked = sum(counts.get(item, 0) for item in OWNERSHIP_CATEGORIES)
    return {"total": len(codes), "marked": marked, **counts}


def _number(row: Mapping[str, Any] | None, key: str) -> float | None:
    if row is None:
        return None
    value = row.get(key)
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bank_row_checks(company: Any, key: str) -> bool:
    rows = [dict(item) for item in company.bank_reports]
    annual = {
        int(str(row.get("report_date") or "")[:4]): row
        for row in rows
        if str(row.get("report_type") or "") == "年报"
    }
    if key == "roe":
        return bool(company.window_years) and all(
            annual.get(year) is not None
            and _number(annual[year], "roe_weighted") is not None
            for year in company.window_years
        )
    if key in BANK_METRIC_COLUMNS:
        return any(_number(row, BANK_METRIC_COLUMNS[key]) is not None for row in rows)
    if key == "npl_change":
        npl_rows = [row for row in rows if _number(row, "npl_ratio") is not None]
        if not npl_rows:
            return False
        latest = max(npl_rows, key=lambda row: str(row.get("report_date") or ""))
        day = str(latest.get("report_date") or "")[:10]
        try:
            target = f"{int(day[:4]) - 5:04d}{day[4:]}"
        except ValueError:
            return False
        prior = next(
            (row for row in rows if str(row.get("report_date") or "")[:10] == target), None
        )
        return prior is not None and _number(prior, "npl_ratio") is not None
    if key == "dividend":
        return all(year in company.dividend_available_years for year in company.window_years)
    if key == "audit":
        return bool(company.audit_available)
    if key == "penalty":
        return bool(company.penalty_available)
    if key == "pledge":
        return bool(company.pledge_available)
    return False


BANK_METRIC_COLUMNS = {
    "npl": "npl_ratio",
    "provision": "provision_coverage",
    "core_tier1": "core_tier1_ratio",
    "nim": "net_interest_margin",
}
BANK_COVERAGE_NOTES = {
    "roe": "ROEJQ 加权 ROE，2016–2025 年报",
    "npl": "NONPERLOAN；最新报告期",
    "npl_change": "最新报告期 − 5 年前同一报告期",
    "provision": "BLDKBBL；最新报告期",
    "core_tier1": "HXYJBCZL；最新报告期",
    "nim": "NET_INTEREST_MARGIN；只展示",
    "dividend": "RPT_SHAREBONUS_DET 2016–2025",
    "audit": "OPINION_TYPE，companyType=3（银行报表）",
    "penalty": "公告检索 + 主体判定；同 v1.2",
    "pledge": "定期报告股东表；同 v1.2",
}
def bank_data_coverage(companies: list, policy: PoolPolicy) -> dict:
    banks = [
        company
        for company in companies
        if "银行" in f"{company.industry or ''} {company.financial_exclusion_reason or ''}"
        and not company.is_st
        and len(company.window_years) >= int(policy.value("min_fiscal_years"))
    ]
    total = len(banks)
    result = {}
    for key in BANK_COVERAGE_NOTES:
        available = sum(1 for company in banks if _bank_row_checks(company, key))
        result[key] = {
            "total": total,
            "available": available,
            "ratio": available / total if total else 0.0,
            "note": BANK_COVERAGE_NOTES[key],
        }
    return result

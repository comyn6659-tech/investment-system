"""银行池试运行报告：首页、名单、只差一条、漏斗、敏感性、两家测试银行、所有制与预演摘要。"""

from __future__ import annotations

from typing import Any, Mapping

from engine.quality.models import (
    CONDITION_FAIL,
    CONDITION_PASS,
    CONDITION_PENDING,
    CONDITION_UNTESTED,
    STATUS_IN_POOL,
    STATUS_NOT_IN_POOL,
    STATUS_OUT_OF_SCOPE,
    STATUS_PENDING,
    PoolRun,
)
from engine.quality.policy import QualityPolicy

STATUS_LABELS = {
    STATUS_IN_POOL: "入池",
    STATUS_NOT_IN_POOL: "未入池",
    STATUS_PENDING: "待定",
    STATUS_OUT_OF_SCOPE: "范围外",
}
CONDITION_LABELS = {
    CONDITION_PASS: "通过",
    CONDITION_FAIL: "不通过",
    CONDITION_PENDING: "待定",
    CONDITION_UNTESTED: "未检验",
}


def _fmt(value: Any, unit: str | None = None) -> str:
    if value is None:
        return "—"
    if unit == "ratio":
        return f"{float(value):.3%}"
    if unit == "percent":
        return f"{float(value):.2f}%"
    if unit == "pp":
        return f"{float(value):+.2f}pp"
    if unit == "currency":
        return f"{float(value):,.0f}"
    if unit == "multiple":
        return f"{float(value):.2f}"
    if unit == "years":
        return f"{float(value):.0f}"
    if unit == "count":
        return f"{int(value)}"
    return f"{float(value):.4f}"


def _metric(metrics: Mapping[str, Any], key: str) -> Any:
    node = metrics.get(key)
    if isinstance(node, Mapping):
        return node.get("value")
    return None


def _scorecard(item: Any) -> dict[str, Any]:
    metrics = item.metrics or {}
    conditions = {cond.condition_id: cond for cond in item.conditions}
    return {
        "code": item.code,
        "name": item.name,
        "board": item.board,
        "industry": item.industry,
        "status": item.status,
        "reason": item.reason,
        "window_years": len(item.window_years),
        "available_years": len(item.available_years),
        "roe_average": _metric(metrics, "roe_average"),
        "roe_recent_average": _metric(metrics, "roe_recent_average"),
        "loss_years": _metric(metrics, "loss_years"),
        "npl_ratio": _metric(metrics, "npl_ratio"),
        "npl_change_5y": _metric(metrics, "npl_change_5y"),
        "provision_coverage": _metric(metrics, "provision_coverage"),
        "core_tier1_ratio": _metric(metrics, "core_tier1_ratio"),
        "net_interest_margin": metrics.get("net_interest_margin"),
        "dividend_missing_years": _metric(metrics, "dividend_missing_years"),
        "dividend_payout": _metric(metrics, "dividend_payout"),
        "audit_nonstandard_years": _metric(metrics, "audit_nonstandard_years"),
        "penalty_count": _metric(metrics, "penalty_count"),
        "pledge_ratio": _metric(metrics, "pledge_ratio"),
        "ownership": (metrics or {}).get("ownership"),
        "failing_conditions": [cond.condition_id for cond in item.failing],
        "pending_conditions": [cond.condition_id for cond in item.pending],
        "condition_status": {cid: cond.status for cid, cond in conditions.items()},
    }


def build_report(run: PoolRun, policy: QualityPolicy, snapshot: Mapping[str, Any]) -> dict[str, Any]:
    in_pool = [_scorecard(item) for item in run.results if item.status == STATUS_IN_POOL]
    in_pool.sort(key=lambda row: row["code"])
    return {
        "meta": {
            "as_of": run.as_of,
            "policy_id": run.policy_id,
            "policy_digest": run.policy_digest,
            "policy_status": policy.status,
            "approved": policy.approved,
            "snapshot_id": run.snapshot_id,
            "generated_at": run.generated_at,
            "window": snapshot.get("window"),
            "warning": "规则为未批准草案；入池只说明历史公开数据符合规则，不说明现在便宜，也不构成买入建议。",
        },
        "counts": run.counts,
        "untested_conditions": run.untested_conditions,
        "in_pool": in_pool,
        "near_misses": run.near_misses,
        "funnel": run.funnel,
        "sensitivity": run.sensitivity,
        "test_set": run.test_set,
        "sources": snapshot.get("sources") or [],
        "snapshot_untested_conditions": snapshot.get("untested_conditions") or [],
    }





"""三池共用的固定快照：按“报告期 × 报表类型”保存的压缩表 + 表级清单。

快照 id 由表清单与元数据的内容哈希决定；读取时逐表校验，不一致即报错。
三池（好公司 / 收息 / 银行）都通过本模块读快照、通过本模块构建新快照。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from engine.pools.build import build_companies
from engine.pools.models import GovernancePenalty
from engine.pools.tables import TableError, read_table, verify_table

SNAPSHOT_SCHEMA_VERSION = "quality-pool-snapshot/2"
SNAPSHOT_ID_PREFIX = "qps-"


class SnapshotError(RuntimeError):
    """快照清单、表哈希或结构不合法。"""


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "y")


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def manifest_hash(manifest: Mapping[str, Any]) -> str:
    body = {key: value for key, value in manifest.items() if key not in ("snapshot_id", "content_hash")}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()



def build_snapshot_dir(
    table_paths: Iterable[Path],
    *,
    parent: Path,
    as_of: str,
    window: Mapping[str, Any],
    scope: Mapping[str, Any],
    sources: list[Mapping[str, Any]],
    untested_conditions: list[Mapping[str, Any]],
    build_stats: Mapping[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """复制压缩表到固定快照目录，写表级清单并返回 (目录, manifest)。"""
    entries = []
    for path in table_paths:
        path = Path(path)
        meta_path = path.with_name(path.name + ".meta.json")
        if not path.exists() or not meta_path.exists():
            raise SnapshotError(f"表或元数据缺失：{path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        verify_table(path, meta)
        entries.append(dict(meta, file=path.name))
    entries.sort(key=lambda item: item["file"])

    manifest: dict[str, Any] = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "as_of": as_of,
        "window": dict(window),
        "scope": dict(scope),
        "tables": entries,
        "sources": [dict(source) for source in sources],
        "untested_conditions": [dict(item) for item in untested_conditions],
        "total_bytes": sum(int(item.get("size_bytes") or 0) for item in entries),
        "build_stats": dict(build_stats or {}),
    }
    digest = manifest_hash(manifest)
    manifest["content_hash"] = digest
    manifest["snapshot_id"] = SNAPSHOT_ID_PREFIX + digest[:16]

    target = Path(parent) / f"snapshot-{manifest['snapshot_id']}"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for path in table_paths:
        shutil.copy2(path, target / Path(path).name)
        shutil.copy2(
            Path(path).with_name(Path(path).name + ".meta.json"),
            target / f"{Path(path).name}.meta.json",
        )
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return target, manifest


def _verify_manifest(manifest: Mapping[str, Any], directory: Path) -> None:
    if manifest.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise SnapshotError("快照 schema_version 不受支持")
    expected_hash = manifest_hash(manifest)
    if manifest.get("content_hash") != expected_hash:
        raise SnapshotError("快照 content_hash 与清单不一致")
    if manifest.get("snapshot_id") != SNAPSHOT_ID_PREFIX + expected_hash[:16]:
        raise SnapshotError("快照 snapshot_id 与清单哈希不一致")
    for entry in manifest.get("tables") or []:
        path = directory / str(entry.get("file"))
        verify_table(path, entry)


@dataclass
class _Tables:
    by_kind: dict[str, dict[int, dict[str, dict]]]
    dividends: list[dict]
    universe: list[dict]
    industry: dict[str, str]
    pledge: dict[str, float]
    dividend_periods: dict[int, set[str]]
    audit: dict[str, dict[int, str]]
    penalties: dict[str, list[dict]]
    pledge_governance: dict[str, dict]
    coverage: dict[str, dict]
    ownership: dict[str, dict]
    bank_reports: dict[str, list[dict]]


def _read_tables(directory: Path, manifest: Mapping[str, Any]) -> _Tables:
    tables = _Tables(
        by_kind={"balance": {}, "income": {}, "cashflow": {}},
        dividends=[],
        universe=[],
        industry={},
        pledge={},
        dividend_periods={},
        audit={},
        penalties={},
        pledge_governance={},
        coverage={},
        ownership={},
        bank_reports={},
    )
    for entry in manifest.get("tables") or []:
        rows = read_table(directory / str(entry["file"]))
        kind = entry.get("kind")
        if kind in tables.by_kind:
            year = int(str(entry.get("report_date"))[:4])
            tables.by_kind[kind][year] = {str(row["SECUCODE"])[:6]: row for row in rows}
        elif kind == "dividends":
            tables.dividends.extend(rows)
            period = str(entry.get("report_date") or "")
            if len(period) >= 10:
                year = int(period[:4])
                tables.dividend_periods.setdefault(year, set()).add(period[5:10])
        elif kind == "universe":
            tables.universe = rows
        elif kind == "industry":
            tables.industry = {
                str(row["code"]).zfill(6): row["industry"]
                for row in rows
                if row.get("industry")
            }
        elif kind == "pledge":
            tables.pledge = {
                str(row["code"]).zfill(6): float(row["pledge_ratio"])
                for row in rows
                if row.get("pledge_ratio")
            }
        elif kind == "governance_audit":
            for row in rows:
                tables.audit.setdefault(str(row["code"]).zfill(6), {})[
                    int(row["fiscal_year"])
                ] = row["opinion_type"]
        elif kind == "governance_penalty":
            for row in rows:
                tables.penalties.setdefault(str(row["code"]).zfill(6), []).append(row)
        elif kind == "governance_pledge":
            for row in rows:
                tables.pledge_governance[str(row["code"]).zfill(6)] = row
        elif kind == "governance_coverage":
            for row in rows:
                tables.coverage[str(row["code"]).zfill(6)] = row
        elif kind == "ownership":
            for row in rows:
                tables.ownership[str(row["code"]).zfill(6)] = row
        elif kind == "bank_indicators":
            for row in rows:
                tables.bank_reports.setdefault(str(row["code"]).zfill(6), []).append(row)
    return tables


def _enrich_companies(companies: list[Any], tables: _Tables) -> list[Any]:
    if not (
        tables.audit
        or tables.penalties
        or tables.pledge_governance
        or tables.coverage
        or tables.bank_reports
    ):
        return companies
    enriched = []
    for company in companies:
        cov = tables.coverage.get(company.code) or {}
        pledge_row = tables.pledge_governance.get(company.code) or {}
        company_penalties = tables.penalties.get(company.code, [])
        enriched.append(
            replace(
                company,
                audit_opinions=tables.audit.get(company.code, {}),
                audit_available=_truthy(cov.get("audit_available")),
                penalties=tuple(GovernancePenalty.from_dict(row) for row in company_penalties),
                penalty_available=_truthy(cov.get("penalty_available")),
                penalty_subject_unknown=any(
                    _truthy(row.get("subject_unknown")) for row in company_penalties
                ),
                controlling_shareholder=(
                    pledge_row.get("subject") or pledge_row.get("controller") or None
                ),
                controlling_pledge_ratio=(
                    float(pledge_row["pledge_ratio"])
                    if pledge_row.get("pledge_ratio") not in (None, "")
                    else None
                ),
                pledge_report_date=pledge_row.get("report_date") or None,
                pledge_available=_truthy(cov.get("pledge_available")),
                pledge_note=pledge_row.get("note") or None,
                pledge_subject_role=pledge_row.get("subject_role") or None,
                pledge_detail=pledge_row.get("detail") or None,
                pledge_source_url=pledge_row.get("source_url") or None,
                governance_in_scope=bool(cov),
                ownership=(tables.ownership.get(company.code) or {}).get("ownership"),
                ownership_holder=(tables.ownership.get(company.code) or {}).get("holder"),
                ownership_basis=(tables.ownership.get(company.code) or {}).get("basis"),
                ownership_source=(tables.ownership.get(company.code) or {}).get("source"),
                bank_reports=tuple(tables.bank_reports.get(company.code, ())),
            )
        )
    return enriched


def load_snapshot_dir(path: Path) -> tuple[dict[str, Any], list[Any], dict[str, Any]]:
    """校验清单与每张表，重建 Company 列表；返回 (manifest, companies, stats)。"""
    directory = Path(path)
    manifest_path = directory / "manifest.json"
    if not manifest_path.exists():
        raise SnapshotError(f"快照清单不存在：{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    try:
        _verify_manifest(manifest, directory)
    except TableError as exc:
        raise SnapshotError(str(exc)) from exc
    tables = _read_tables(directory, manifest)
    window = manifest.get("window") or {}
    scope = manifest.get("scope") or {}
    companies, stats = build_companies(
        tables.universe,
        tables.by_kind,
        tables.dividends,
        tables.pledge,
        tables.industry,
        financial_industries=set(scope.get("exclude_financial_industries") or []),
        window_start=int(window["start_fy"]),
        window_end=int(window["end_fy"]),
        min_years=int(window["min_years"]),
        dividend_years=tuple(
            sorted(
                year
                for year, halves in tables.dividend_periods.items()
                if {"06-30", "12-31"} <= halves
            )
        )
        or None,
    )
    return manifest, _enrich_companies(companies, tables), stats

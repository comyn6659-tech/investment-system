"""年度重建：抓最新数据生成新快照，再按已批准规则筛选三池。

流程：取财报/分红/行业/治理数据 → 生成新快照（旧快照保留）→ 预筛确定治理候选
→ 补治理表 → 生成最终快照 → 筛选。旧快照目录不覆盖，账本只追加。
`--rehearse` 只把新快照写到临时目录并打印名单差异，不切换指针、不写账本。
"""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from engine.pools.collect import (
    MarketSource,
    bank_indicator_table,
    dividend_table,
    governance_tables,
    industry_table,
    statement_table,
    universe_table,
)
from engine.pools.policy import PoolPolicy, load_policy
from engine.pools.models import STATUS_IN_POOL
from engine.pools.progress import progress
from engine.pools.screener import evaluate_pool
from engine.pools.snapshot import build_snapshot_dir, load_snapshot_dir
from engine.pools.tables import read_table

POOL_TITLES = {"quality": "好公司池", "income": "稳定收息池", "bank": "银行池"}
GOVERNANCE_PREFIX = "governance-"
REFRESH_STATEMENTS = ("balance", "income", "cashflow")


@dataclass
class RebuildResult:
    directory: Path
    manifest: dict[str, Any]
    candidates: int
    summary: dict[str, Any] = field(default_factory=dict)


def _window(policy: PoolPolicy) -> dict[str, Any]:
    scope = policy.raw.get("scope") or {}
    return {
        "start_fy": int(scope["window_start_fy"]),
        "end_fy": int(scope["window_end_fy"]),
        "min_years": int(policy.value("min_fiscal_years")),
        "window_years": int(policy.value("window_years")),
    }


def _untested(policy: PoolPolicy) -> list[dict[str, Any]]:
    return [
        {
            "condition_id": condition["id"],
            "group_id": group["id"],
            "label": condition["label"],
            "reason": condition.get("untested_reason"),
        }
        for group, condition in policy.iter_conditions()
        if condition.get("evaluation") == "untested"
    ]


def _copy_base_tables(
    base_dir: Path, manifest: Mapping[str, Any], workdir: Path, *, skip: set[str]
) -> list[Path]:
    paths: list[Path] = []
    for entry in manifest.get("tables") or []:
        name = str(entry["file"])
        if name.startswith(GOVERNANCE_PREFIX) or name in skip:
            continue
        source = base_dir / name
        if not source.exists():
            continue
        target = workdir / name
        shutil.copy2(source, target)
        meta = source.with_name(source.name + ".meta.json")
        if meta.exists():
            shutil.copy2(meta, target.with_name(target.name + ".meta.json"))
        paths.append(target)
    return paths


def _refresh_plan(policy: PoolPolicy, clock: datetime) -> tuple[str, list[str]]:
    window = _window(policy)
    annual_year = window["end_fy"]
    dividend_years = list(range(annual_year - 2, clock.year + 1))
    periods = [
        f"{year}-{half}"
        for year in dividend_years
        for half in ("06-30", "12-31")
    ]
    return f"{annual_year}-12-31", periods


def _refresh_financials(
    key: str,
    source: MarketSource,
    policy: PoolPolicy,
    workdir: Path,
    base_dir: Path,
    manifest: Mapping[str, Any],
    clock: datetime,
) -> tuple[list[Path], dict[str, Any]]:
    period, dividend_periods = _refresh_plan(policy, clock)
    year = period[:4]
    skip = {f"{statement}-{year}.csv.gz" for statement in REFRESH_STATEMENTS}
    skip |= {f"dividends-{item}.csv.gz" for item in dividend_periods}
    skip |= {"industry.csv.gz", "universe.csv.gz"}
    if key == "bank":
        skip.add("bank-indicators.csv.gz")
    paths = _copy_base_tables(base_dir, manifest, workdir, skip=skip)
    summary: dict[str, Any] = {"period": period, "dividends": dividend_periods}

    statement_rows: list[dict] = []
    for statement in REFRESH_STATEMENTS:
        progress(f"抓取 {statement} {period}")
        paths.append(statement_table(source, workdir, statement, period))
        rows = source.fetch_statement(statement, period)
        summary[statement] = len(rows)
        if statement == "income":
            statement_rows = rows
    for item in dividend_periods:
        paths.append(dividend_table(source, workdir, item))
    progress(f"抓取分红 {len(dividend_periods)} 个报告期完成")
    industry_period = f"{_window(policy)['end_fy']}-12-31"
    progress(f"抓取行业 {industry_period}")
    industry_rows = source.fetch_industry(industry_period)
    paths.append(industry_table(source, workdir, industry_period))
    industry_by_code = {
        str(row["code"]).zfill(6): str(row.get("industry") or "")
        for row in industry_rows
        if row.get("code")
    }
    summary["industry"] = len(industry_rows)
    paths.append(
        universe_table(source, base_dir, workdir, statement_rows, industry_by_code)
    )
    if key == "bank":
        base_banks: set[str] = set()
        base_bank_table = base_dir / "bank-indicators.csv.gz"
        if base_bank_table.exists():
            base_banks = {
                str(row.get("code") or "").zfill(6) for row in read_table(base_bank_table)
            }
        banks = sorted(
            {code for code, industry in industry_by_code.items() if "银行" in industry}
            | base_banks
        )
        progress(f"抓取银行专项指标 {len(banks)} 家")
        paths.append(bank_indicator_table(source, workdir, banks))
        summary["banks"] = len(banks)
    return paths, summary


def _build_snapshot(
    policy: PoolPolicy,
    table_paths: list[Path],
    parent: Path,
    clock: datetime,
    *,
    sources: list[Mapping[str, Any]],
    stage: str,
    candidates: int = 0,
) -> tuple[Path, dict[str, Any]]:
    directory, manifest = build_snapshot_dir(
        table_paths,
        parent=parent,
        as_of=clock.date().isoformat(),
        window=_window(policy),
        scope=policy.raw.get("scope") or {},
        sources=[dict(item) for item in sources],
        untested_conditions=_untested(policy),
        build_stats={"annual_rebuild_stage": stage, "candidates": candidates},
    )
    return directory, manifest


def _current_snapshot(spec: Any) -> tuple[Path, dict[str, Any]]:
    manifest = json.loads((spec.directory / "manifest.json").read_text(encoding="utf-8"))
    return spec.directory / manifest["current"], manifest


def _candidates(spec: Any, policy: PoolPolicy, pre_dir: Path) -> tuple[dict[str, str], int]:
    manifest, companies, _stats = load_snapshot_dir(pre_dir)
    by_code = {company.code: company for company in companies}
    run = evaluate_pool(
        companies, policy, as_of=manifest["as_of"], snapshot_id=manifest["snapshot_id"]
    )
    report_path = spec.directory / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    codes = {item.code for item in run.in_pool}
    codes |= {str(row["code"]).zfill(6) for row in report.get("in_pool") or []}
    names = {code: by_code[code].name for code in codes if code in by_code}
    return names, len(run.in_pool)


def _switch_pointer(
    spec: Any, directory: Path, manifest: Mapping[str, Any], clock: datetime, companies: int
) -> None:
    pointer = json.loads((spec.directory / "manifest.json").read_text(encoding="utf-8"))
    pointer.update(
        {
            "current": directory.name,
            "snapshot_id": manifest["snapshot_id"],
            "content_hash": manifest["content_hash"],
            "as_of": manifest["as_of"],
            "tables": len(manifest.get("tables") or []),
            "total_bytes": manifest.get("total_bytes"),
            "written_at": clock.isoformat(timespec="seconds"),
        }
    )
    if "companies" in pointer or spec.key == "quality":
        pointer["companies"] = companies
    (spec.directory / "manifest.json").write_text(
        json.dumps(pointer, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def rebuild_pool(
    spec: Any,
    source: MarketSource,
    *,
    clock: datetime,
    parent: Path | None = None,
    switch: bool = False,
) -> RebuildResult:
    """重建一个池的快照；parent 为最终快照父目录，switch=True 时切换 current。"""
    base_dir, _pointer = _current_snapshot(spec)
    snapshot_manifest = json.loads((base_dir / "manifest.json").read_text(encoding="utf-8"))
    policy = load_policy(spec.policy_path)
    sources = list(snapshot_manifest.get("sources") or [])
    with tempfile.TemporaryDirectory(prefix=f"pool-rebuild-{spec.key}-") as temporary:
        workdir = Path(temporary)
        table_paths, summary = _refresh_financials(
            spec.key, source, policy, workdir, base_dir, snapshot_manifest, clock
        )
        pre_dir, _pre_manifest = _build_snapshot(
            policy, table_paths, workdir / "pre", clock, sources=sources, stage="financial"
        )
        names, financial_passers = _candidates(spec, policy, pre_dir)
        governance_paths = governance_tables(source, workdir, names, as_of=clock)
        summary["financial_passers"] = financial_passers
        summary["governance_candidates"] = len(names)
        final_parent = Path(parent) if parent is not None else workdir / "final"
        final_dir, final_manifest = _build_snapshot(
            policy,
            table_paths + governance_paths,
            final_parent,
            clock,
            sources=sources,
            stage="final",
            candidates=len(names),
        )
        _manifest, companies, _stats = load_snapshot_dir(final_dir)
        if switch:
            _switch_pointer(spec, final_dir, final_manifest, clock, len(companies))
    return RebuildResult(
        directory=final_dir,
        manifest=final_manifest,
        candidates=len(names),
        summary=summary,
    )


def _result_map(spec: Any, policy: PoolPolicy, companies: list, snapshot: Mapping[str, Any]):
    run = evaluate_pool(
        companies,
        policy,
        as_of=snapshot["as_of"],
        snapshot_id=snapshot["snapshot_id"],
    )
    return {item.code: item for item in run.results}


def _print_difference(
    spec: Any, old_results: Mapping[str, Any], new_results: Mapping[str, Any], names: Mapping[str, str]
) -> dict[str, Any]:
    title = POOL_TITLES.get(spec.key, spec.key)
    before = {code for code, item in old_results.items() if item.status == STATUS_IN_POOL}
    after = {code for code, item in new_results.items() if item.status == STATUS_IN_POOL}
    entered = sorted(after - before)
    left = sorted(before - after)
    progress(f"{title}：当前 {len(before)} → 重建后 {len(after)}（新增 {len(entered)}，退出 {len(left)}）")
    for code in entered:
        old = old_results.get(code)
        progress(
            f"+ {code} {names.get(code) or ''}：新快照全部条件通过；"
            f"旧 {old.status if old else '无记录'}（{getattr(old, 'reason', None) or '—'}）"
        )
    for code in left:
        new = new_results.get(code)
        progress(
            f"- {code} {names.get(code) or ''}：新快照 "
            f"{new.status if new else '无记录'}（{getattr(new, 'reason', None) or '—'}）"
        )
    return {"before": len(before), "after": len(after), "entered": entered, "left": left}


def rehearse_all(specs: Mapping[str, Any], *, clock: datetime) -> dict[str, Any]:
    """真实抓数据、生成临时快照并筛选，打印三池名单差异；不写账本、不切换快照。"""
    source = MarketSource(now=clock)
    payload: dict[str, Any] = {}
    for key in ("quality", "income", "bank"):
        spec = specs[key]
        progress(f"—— 预演 {POOL_TITLES[key]} ——")
        policy = load_policy(spec.policy_path)
        old_dir, old_manifest = _current_snapshot(spec)
        old_snapshot, old_companies, _stats = load_snapshot_dir(old_dir)
        old_results = _result_map(spec, policy, old_companies, old_snapshot)
        with tempfile.TemporaryDirectory(prefix=f"pool-rehearse-{key}-") as temporary:
            result = rebuild_pool(spec, source, clock=clock, parent=Path(temporary))
            new_dir = result.directory
            new_snapshot, new_companies, _stats = load_snapshot_dir(new_dir)
            new_results = _result_map(spec, policy, new_companies, new_snapshot)
            names = {company.code: company.name for company in new_companies}
            diff = _print_difference(spec, old_results, new_results, names)
            payload[key] = diff
    return payload

"""批量财务快照：按报告期增量追加新财报，生成新快照并切换 `current` 指针。

旧快照目录保留（历史账本仍引用它们）；快照清单与表哈希由
`engine.pools.snapshot.build_snapshot_dir` 统一生成，口径与池快照相同。
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from engine.clock import now as clock_now
from engine.data.jsonio import write_json
from engine.pools.snapshot import build_snapshot_dir
from engine.pools.tables import read_table, write_table

ROOT = Path(__file__).resolve().parent.parent.parent
POOL_DIR = ROOT / "data" / "pool-valuation"

BALANCE_COLUMNS = [
    "SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "NOTICE_DATE", "REPORT_DATE",
    "TOTAL_PARENT_EQUITY", "TOTAL_EQUITY", "MONETARYFUNDS", "SHORT_LOAN",
    "NONCURRENT_LIAB_1YEAR", "LONG_LOAN", "BOND_PAYABLE", "LEASE_LIAB", "TOTAL_ASSETS",
    "TOTAL_LIABILITIES", "MINORITY_EQUITY", "INVENTORY", "NOTE_ACCOUNTS_RECE",
    "ACCOUNTS_RECE", "NOTE_ACCOUNTS_PAYABLE", "ACCOUNTS_PAYABLE", "SHARE_CAPITAL",
    "LOAN_ADVANCE", "ACCEPT_DEPOSIT_INTERBANK",
    "CONTRACT_LIAB", "ADVANCE_RECEIVABLES", "PREPAYMENT", "CONTRACT_ASSET", "FINANCE_RECE",
]
INCOME_COLUMNS = [
    "SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "NOTICE_DATE", "REPORT_DATE",
    "TOTAL_OPERATE_INCOME", "OPERATE_INCOME", "OPERATE_PROFIT", "TOTAL_PROFIT",
    "INCOME_TAX", "NETPROFIT", "PARENT_NETPROFIT", "FE_INTEREST_EXPENSE",
    "FINANCE_EXPENSE", "BASIC_EPS",
]
CASHFLOW_COLUMNS = [
    "SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "NOTICE_DATE", "REPORT_DATE",
    "NETCASH_OPERATE", "CONSTRUCT_LONG_ASSET", "FA_IR_DEPR", "OILGAS_BIOLOGY_DEPR",
    "IA_AMORTIZE", "LPE_AMORTIZE", "USERIGHT_ASSET_AMORTIZE", "END_CASH_EQUIVALENTS",
    "END_CCE", "INVENTORY_REDUCE", "OPERATE_RECE_REDUCE", "OPERATE_PAYABLE_ADD",
    "DEFER_TAX",
]

STATEMENT_KINDS = {
    "balance": ("balance_full", BALANCE_COLUMNS, "RPT_F10_FINANCE_GBALANCE"),
    "income": ("income_full", INCOME_COLUMNS, "RPT_F10_FINANCE_GINCOME"),
    "cashflow": ("cashflow_full", CASHFLOW_COLUMNS, "RPT_F10_FINANCE_GCASHFLOW"),
}
INTERIM_KIND = ("interim_income_full", INCOME_COLUMNS, "RPT_F10_FINANCE_GINCOME")
SHARES_COLUMNS = ["code", "name", "end_date", "total_shares"]


@dataclass(frozen=True)
class SnapshotBuild:
    snapshot_id: str
    directory: Path
    previous_snapshot_id: str
    period: str
    season: str
    kind: str
    rows: dict[str, int]
    missing_companies: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "directory": str(self.directory),
            "previous_snapshot_id": self.previous_snapshot_id,
            "period": self.period,
            "season": self.season,
            "kind": self.kind,
            "rows": dict(self.rows),
            "missing_companies": self.missing_companies,
        }


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_pointer(pool_dir: Path) -> dict[str, Any]:
    path = Path(pool_dir) / "manifest.json"
    if not path.exists():
        raise FileNotFoundError(f"批量快照清单不存在：{path}")
    return _read_json(path)


def current_snapshot_dir(pool_dir: Path) -> tuple[Path, dict[str, Any]]:
    pointer = load_pointer(pool_dir)
    current = str(pointer.get("current") or "")
    if not current:
        raise ValueError("批量快照清单缺 current")
    directory = Path(pool_dir) / current
    manifest = _read_json(directory / "manifest.json")
    return directory, manifest


def _table_entries(manifest: Mapping[str, Any], *, label: str = "批量快照清单") -> list[Any]:
    """取表清单；`manifest.json` 指针里的 `tables` 是数量，不是表清单，报错要写清字段。"""
    tables = manifest.get("tables")
    if isinstance(tables, list):
        return tables
    raise TypeError(
        f"{label}的 tables 字段应为表清单（list），实际为 {type(tables).__name__}"
        f"（{tables!r}）；顶层 manifest.json 的 tables 只是数量，"
        "请读取 current 快照目录下的 manifest.json"
    )


def report_periods(manifest: Mapping[str, Any]) -> list[str]:
    """清单里所有报告期（年度与季度），升序。"""
    periods = []
    for entry in _table_entries(manifest):
        kind = str(entry.get("kind") or "")
        period = str(entry.get("report_date") or "")
        if kind in ("balance_full", "income_full", "cashflow_full", "interim_income_full") and period:
            periods.append(period)
    return sorted(set(periods))


def annual_periods(manifest: Mapping[str, Any]) -> list[str]:
    return sorted(
        {
            str(entry.get("report_date"))
            for entry in _table_entries(manifest)
            if entry.get("kind") in ("balance_full", "income_full", "cashflow_full")
            and entry.get("report_date")
        }
    )


def interim_periods(manifest: Mapping[str, Any]) -> list[str]:
    return sorted(
        {
            str(entry.get("report_date"))
            for entry in _table_entries(manifest)
            if entry.get("kind") == "interim_income_full" and entry.get("report_date")
        }
    )


def _write_statement(
    rows: Iterable[Mapping[str, Any]],
    *,
    kind: str,
    period: str,
    columns: list[str],
    interface: str,
    cache_tables: Path,
    stamp: str,
) -> Path:
    data = []
    for row in rows:
        item = {column: row.get(column) for column in columns}
        code = str(item.get("SECURITY_CODE") or "").zfill(6)
        if not code:
            continue
        item["SECURITY_CODE"] = code
        data.append(item)
    data.sort(key=lambda item: item["SECURITY_CODE"])
    path = Path(cache_tables) / f"{kind.replace('_full', '')}-{period}.csv.gz"
    write_table(
        path,
        data,
        columns,
        metadata={
            "kind": kind,
            "report_date": period,
            "source_id": "eastmoney.f10.batch_financials",
            "publisher": "东方财富",
            "interface": interface,
            "url": "https://datacenter-web.eastmoney.com/api/data/v1/get",
            "retrieved_at": stamp,
            "definition_note": f"{period} 全市场沪深 A 股合并报表；财报季批量抓取。",
        },
    )
    return path


def _existing_periods(manifest: Mapping[str, Any], kind: str) -> set[str]:
    """快照里已有的某类报表报告期：已有的期间不重抓。"""
    return {
        str(entry.get("report_date"))
        for entry in _table_entries(manifest)
        if str(entry.get("kind")) == kind and entry.get("report_date")
    }


def _write_new_statements(
    *,
    kind: str,
    period: str,
    interim_periods: Iterable[str],
    source: Any,
    cache_tables: Path,
    stamp: str,
    existing_annual: set[str],
    existing_interim: set[str],
) -> tuple[list[Path], dict[str, int], list[Path]]:
    """抓本次财报季的报表并写成表文件；返回（新表路径, 各表行数, 本期主表路径）。

    年报季抓三张年报表；季报只抓利润表。`interim_periods` 里已有的期间不重抓，
    去年同期因此不会在每次运行时重复下载。
    """
    new_paths: list[Path] = []
    row_counts: dict[str, int] = {}
    primary_paths: list[Path] = []
    if kind == "annual" and period not in existing_annual:
        for statement in ("balance", "income", "cashflow"):
            table_kind, columns, interface = STATEMENT_KINDS[statement]
            rows = source.fetch_statement(statement, period)
            row_counts[table_kind] = len(rows)
            path = _write_statement(
                rows, kind=table_kind, period=period, columns=columns,
                interface=interface, cache_tables=cache_tables, stamp=stamp,
            )
            new_paths.append(path)
            primary_paths.append(path)
    targets = interim_periods if kind == "annual" else (period, *interim_periods)
    for target in dict.fromkeys(str(item) for item in targets):
        if target in existing_interim:
            continue
        rows = source.fetch_statement("income", target)
        table_kind, columns, interface = INTERIM_KIND
        path = _write_statement(
            rows, kind=table_kind, period=target, columns=columns,
            interface=interface, cache_tables=cache_tables, stamp=stamp,
        )
        row_counts[f"{table_kind}:{target}"] = len(rows)
        new_paths.append(path)
        if target == period:
            primary_paths.append(path)
    return new_paths, row_counts, primary_paths


def _write_shares(rows: Iterable[Mapping[str, Any]], *, cache_tables: Path, stamp: str) -> Path:
    """写最新股本表（文件名固定，生成新快照时替换旧股本表）。"""
    data = []
    for row in rows:
        code = str(row.get("code") or row.get("SECURITY_CODE") or "").zfill(6)
        if not code:
            continue
        data.append({
            "code": code,
            "name": row.get("name") or row.get("SECURITY_NAME_ABBR") or "",
            "end_date": str(row.get("end_date") or row.get("END_DATE") or "")[:10],
            "total_shares": row.get("total_shares") or row.get("TOTAL_SHARES"),
        })
    data.sort(key=lambda item: item["code"])
    path = Path(cache_tables) / "shares.csv.gz"
    write_table(
        path,
        data,
        SHARES_COLUMNS,
        metadata={
            "kind": "shares",
            "source_id": "eastmoney.f10.equity",
            "publisher": "东方财富",
            "interface": "RPT_F10_EH_EQUITY",
            "url": "https://datacenter-web.eastmoney.com/api/data/v1/get",
            "retrieved_at": stamp,
            "definition_note": "最近一期股本变动（END_DATE ≤ 分析日）的总股本；用于每股价值换算。",
        },
    )
    return path


def _switch_pointer(
    pool_dir: Path,
    *,
    directory: Path,
    manifest: Mapping[str, Any],
    season: str,
    period: str,
    kind: str,
    previous_id: str,
    stamp: str,
    as_of: str,
) -> str:
    """把顶层清单的 `current` 切到新快照并记下本次财报季；返回新快照 id。"""
    new_id = str(manifest["snapshot_id"])
    pointer = load_pointer(pool_dir)
    applied = [
        item for item in pointer.get("earnings_applied") or [] if str(item.get("season")) != season
    ]
    applied.append(
        {
            "season": season,
            "period": period,
            "kind": kind,
            "snapshot_id": new_id,
            "previous_snapshot_id": previous_id,
            "applied_at": stamp,
        }
    )
    pointer.update(
        {
            "current": directory.name,
            "snapshot_id": new_id,
            "content_hash": manifest.get("content_hash"),
            "as_of": as_of,
            "tables": len(manifest.get("tables") or []),
            "total_bytes": manifest.get("total_bytes"),
            "written_at": stamp,
            "report_periods": sorted(set(report_periods(manifest)) | {period}),
            "earnings_applied": applied,
            "earnings_latest_period": period,
        }
    )
    write_json(pool_dir / "manifest.json", pointer)
    return new_id


def _updated_build_stats(
    old_manifest: Mapping[str, Any], *, season: str, period: str, stamp: str
) -> dict[str, Any]:
    """在旧快照的建池统计上补记本次财报季。"""
    build_stats = dict(old_manifest.get("build_stats") or {})
    build_stats.update(
        {
            "earnings_season": season,
            "earnings_period": period,
            "earnings_applied_at": stamp,
        }
    )
    return build_stats


def _attach_shares(
    source: Any, *, cache_tables: Path, stamp: str,
    new_paths: list[Path], row_counts: dict[str, int],
) -> None:
    """有股本来源时抓一次最新股本表并替换快照里的旧股本表。"""
    if not hasattr(source, "fetch_shares"):
        return
    shares = source.fetch_shares()
    if not shares:
        return
    new_paths.append(_write_shares(shares, cache_tables=cache_tables, stamp=stamp))
    row_counts["shares"] = len(shares)


def _publish_earnings_snapshot(
    *, pool_dir: Path, old_dir: Path, old_manifest: Mapping[str, Any], old_id: str,
    new_paths: list[Path], primary_paths: list[Path], row_counts: dict[str, int],
    season: str, period: str, kind: str, stamp: str, clock: datetime,
) -> SnapshotBuild:
    """把新表与旧表合成新快照并切换指针；返回本次财报季的结果。"""
    new_names = {path.name for path in new_paths}
    old_paths = [
        old_dir / str(entry["file"])
        for entry in old_manifest.get("tables") or []
        if str(entry["file"]) not in new_names
    ]
    directory, manifest = build_snapshot_dir(
        old_paths + new_paths,
        parent=pool_dir,
        as_of=clock.date().isoformat(),
        window=old_manifest.get("window") or {},
        scope=old_manifest.get("scope") or {},
        sources=list(old_manifest.get("sources") or []),
        untested_conditions=list(old_manifest.get("untested_conditions") or []),
        build_stats=_updated_build_stats(
            old_manifest, season=season, period=period, stamp=stamp
        ),
    )
    new_id = _switch_pointer(
        pool_dir, directory=directory, manifest=manifest, season=season, kind=kind,
        period=period, previous_id=old_id, stamp=stamp, as_of=clock.date().isoformat(),
    )
    universe_codes = _universe_codes(old_dir / "universe.csv.gz")
    new_codes = _statement_codes(primary_paths)
    return SnapshotBuild(
        snapshot_id=new_id, directory=directory, previous_snapshot_id=old_id,
        period=period, season=season, kind=kind, rows=row_counts,
        missing_companies=len(universe_codes - new_codes) if universe_codes and primary_paths else 0,
    )


def build_earnings_snapshot(
    *,
    season: str,
    period: str,
    kind: str,
    source: Any,
    interim_periods: Iterable[str] = (),
    pool_dir: Path | None = None,
    cache_tables: Path | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> SnapshotBuild:
    """抓取一个财报季的报表（年报表＋本期与去年同期季报），生成新快照并切换 `current`。"""
    clock = clock_now(default=now)
    pool_dir = Path(pool_dir or POOL_DIR)
    temporary_cache = None
    if cache_tables is None:
        temporary_cache = tempfile.TemporaryDirectory(prefix="earnings-tables-")
        cache_tables = Path(temporary_cache.name)
    cache_tables = Path(cache_tables)
    old_dir, old_manifest = current_snapshot_dir(pool_dir)
    old_id = str(old_manifest.get("snapshot_id") or "")
    stamp = clock.isoformat(timespec="seconds")
    new_paths, row_counts, primary_paths = _write_new_statements(
        kind=kind, period=period, interim_periods=tuple(interim_periods),
        source=source, cache_tables=cache_tables, stamp=stamp,
        existing_annual=_existing_periods(old_manifest, "balance_full"),
        existing_interim=_existing_periods(old_manifest, "interim_income_full"),
    )
    _attach_shares(
        source, cache_tables=cache_tables, stamp=stamp,
        new_paths=new_paths, row_counts=row_counts,
    )
    if dry_run:
        return SnapshotBuild(
            snapshot_id="(dry-run)", directory=old_dir, previous_snapshot_id=old_id,
            period=period, season=season, kind=kind, rows=row_counts, missing_companies=0,
        )
    return _publish_earnings_snapshot(
        pool_dir=pool_dir, old_dir=old_dir, old_manifest=old_manifest, old_id=old_id,
        new_paths=new_paths, primary_paths=primary_paths, row_counts=row_counts,
        season=season, period=period, kind=kind, stamp=stamp, clock=clock,
    )


def build_balance_refresh(
    *,
    period: str,
    source: Any,
    pool_dir: Path | None = None,
    cache_tables: Path | None = None,
    now: datetime | None = None,
    note: Any = None,
    on_step: Callable[[int], None] | None = None,
) -> SnapshotBuild:
    """只重抓一个年报期的资产负债表，替换旧表并切换 `current` 指针；旧快照保留。

    `on_step` 在「开始联网抓取」前回调 2、在「开始生成新快照」前回调 3，
    让 CLI 能在每一步真正开始时打印 [n/3]（`note` 只带这一行的细节）。
    """
    if not re.fullmatch(r"\d{4}-12-31", str(period)):
        raise ValueError(f"只接受年报期 YYYY-12-31，收到 {period!r}")
    clock = clock_now(default=now)
    pool_dir = Path(pool_dir or POOL_DIR)
    temporary_cache = None
    if cache_tables is None:
        temporary_cache = tempfile.TemporaryDirectory(prefix="balance-refresh-")
        cache_tables = Path(temporary_cache.name)
    cache_tables = Path(cache_tables)
    old_dir, old_manifest = current_snapshot_dir(pool_dir)
    old_id = str(old_manifest.get("snapshot_id") or "")
    stamp = clock.isoformat(timespec="seconds")
    if on_step is not None:
        on_step(2)
    if note is not None:
        note(f"联网抓取 {period} 年报资产负债表")
    rows = source.fetch_statement("balance", period)
    new_path = _write_statement(
        rows, kind="balance_full", period=period, columns=BALANCE_COLUMNS,
        interface="RPT_F10_FINANCE_GBALANCE", cache_tables=cache_tables, stamp=stamp,
    )
    if note is not None:
        note(f"写资产负债表（{len(rows)} 行），保留其它 {len(old_manifest.get('tables') or []) - 1} 张表")
    old_paths = [
        old_dir / str(entry["file"])
        for entry in old_manifest.get("tables") or []
        if str(entry.get("file")) != new_path.name
    ]
    build_stats = dict(old_manifest.get("build_stats") or {})
    build_stats.update({"balance_refresh_period": period, "balance_refreshed_at": stamp})
    if on_step is not None:
        on_step(3)
    directory, manifest = build_snapshot_dir(
        old_paths + [new_path],
        parent=pool_dir,
        as_of=clock.date().isoformat(),
        window=old_manifest.get("window") or {},
        scope=old_manifest.get("scope") or {},
        sources=list(old_manifest.get("sources") or []),
        untested_conditions=list(old_manifest.get("untested_conditions") or []),
        build_stats=build_stats,
    )
    season = f"balance-refresh-{period}"
    if note is not None:
        note(f"生成新快照 {directory.name} 并切换 current 指针")
    new_id = _switch_pointer(
        pool_dir, directory=directory, manifest=manifest, season=season, period=period,
        kind="balance_refresh", previous_id=old_id, stamp=stamp,
        as_of=clock.date().isoformat(),
    )
    universe_codes = _universe_codes(old_dir / "universe.csv.gz")
    new_codes = _statement_codes([new_path])
    missing = len(universe_codes - new_codes) if universe_codes else 0
    return SnapshotBuild(
        snapshot_id=new_id, directory=directory, previous_snapshot_id=old_id,
        period=period, season=season, kind="balance_refresh",
        rows={"balance_full": len(rows)}, missing_companies=missing,
    )


def _universe_codes(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {str(row.get("code") or "").zfill(6) for row in read_table(path)}


def _statement_codes(paths: Iterable[Path]) -> set[str]:
    codes: set[str] = set()
    for path in paths:
        for row in read_table(path):
            codes.add(str(row.get("SECURITY_CODE") or "").zfill(6))
    return codes


__all__ = [
    "BALANCE_COLUMNS",
    "CASHFLOW_COLUMNS",
    "INCOME_COLUMNS",
    "POOL_DIR",
    "SnapshotBuild",
    "annual_periods",
    "build_balance_refresh",
    "build_earnings_snapshot",
    "current_snapshot_dir",
    "interim_periods",
    "load_pointer",
    "report_periods",
]

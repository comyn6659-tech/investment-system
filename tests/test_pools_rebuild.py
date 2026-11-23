"""年度重建夹具：重建快照 → 筛选的完整流程，不需要联网。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from engine.monitoring.batch import BALANCE_COLUMNS, CASHFLOW_COLUMNS, INCOME_COLUMNS
from engine.monitoring.models import GovernanceFacts, PenaltyEvent
from engine.pools import rebuild
from engine.pools.policy import load_policy
from engine.pools.snapshot import build_snapshot_dir, load_snapshot_dir
from engine.pools.tables import write_table

ROOT = Path(__file__).resolve().parent.parent
POLICY = ROOT / "data" / "policies" / "quality-pool-v1.2.json"
TZ = ZoneInfo("Asia/Singapore")
CLOCK = datetime(2026, 11, 23, 12, 0, tzinfo=TZ)
CODES = ("600000", "600001", "600002")
BALANCE_YEARS = range(2015, 2026)
FLOW_YEARS = range(2016, 2026)
DIVIDEND_PERIODS = [f"{year}-{half}" for year in range(2021, 2027) for half in ("06-30", "12-31")]


def _row(code: str, year: int) -> dict:
    profit = 5.0 if code == "600002" else 20.0
    return {
        "SECUCODE": f"{code}.SH",
        "SECURITY_CODE": code,
        "SECURITY_NAME_ABBR": f"测试{code[-1]}",
        "REPORT_DATE": f"{year}-12-31",
        "NOTICE_DATE": f"{year + 1}-04-01",
        "TOTAL_PARENT_EQUITY": 100.0,
        "PARENT_NETPROFIT": profit,
        "TOTAL_OPERATE_INCOME": 200.0,
        "TOTAL_PROFIT": profit,
        "FE_INTEREST_EXPENSE": 0.0,
        "NETCASH_OPERATE": profit,
        "CONSTRUCT_LONG_ASSET": 0.0,
        "MONETARYFUNDS": 50.0,
        "SHORT_LOAN": 0.0,
        "TOTAL_ASSETS": 200.0,
    }


def _dividend_rows(period: str) -> list[dict]:
    year = int(period[:4])
    if year > 2025:
        return []
    return [
        {
            "SECUCODE": f"{code}.SH",
            "SECURITY_CODE": code,
            "SECURITY_NAME_ABBR": f"测试{code[-1]}",
            "REPORT_DATE": period,
            "PRETAX_BONUS_RMB": 1.0,
            "TOTAL_SHARES": 40.0,
            "ASSIGN_PROGRESS": "实施分配",
            "IMPL_PLAN_PROFILE": "中期" if period.endswith("06-30") else "年度",
            "NOTICE_DATE": f"{year + 1}-06-01",
        }
        for code in CODES
    ]


def _write_tables(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    def put(name: str, rows: list[dict], columns: list[str], kind: str, report_date: str | None = None) -> None:
        meta = {"kind": kind, "source_id": "fixture", "publisher": "夹具", "interface": name, "url": ""}
        if report_date:
            meta["report_date"] = report_date
        write_table(directory / f"{name}.csv.gz", rows, columns, metadata=meta)
        paths.append(directory / f"{name}.csv.gz")

    put("universe", [
        {"code": code, "name": f"测试{code[-1]}", "exchange": "SH", "board": "主板", "listing_date": "2010-01-01", "industry_csrc": "C 制造业"}
        for code in CODES
    ], ["code", "name", "exchange", "board", "listing_date", "industry_csrc"], "universe")
    put("industry", [{"code": code, "industry": "白酒", "board_name": "白酒"} for code in CODES], ["code", "industry", "board_name"], "industry", "2025-12-31")
    for statement, years, columns in (
        ("balance", BALANCE_YEARS, BALANCE_COLUMNS),
        ("income", FLOW_YEARS, INCOME_COLUMNS),
        ("cashflow", FLOW_YEARS, CASHFLOW_COLUMNS),
    ):
        for year in years:
            put(f"{statement}-{year}", [_row(code, year) for code in CODES], columns, statement, f"{year}-12-31")
    for period in DIVIDEND_PERIODS:
        put(f"dividends-{period}", _dividend_rows(period), [
            "SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "REPORT_DATE",
            "PRETAX_BONUS_RMB", "TOTAL_SHARES", "ASSIGN_PROGRESS", "IMPL_PLAN_PROFILE", "NOTICE_DATE",
        ], "dividends", period)
    return paths


def _base_pool(tmp_path: Path) -> Path:
    policy = load_policy(POLICY)
    scope = policy.raw["scope"]
    pool_dir = tmp_path / "quality-pool"
    table_dir = tmp_path / "tables"
    paths = _write_tables(table_dir)
    directory, manifest = build_snapshot_dir(
        paths,
        parent=pool_dir,
        as_of="2026-11-12",
        window={"start_fy": 2016, "end_fy": 2025, "min_years": 7, "window_years": 10},
        scope=scope,
        sources=[],
        untested_conditions=[],
    )
    (pool_dir / "manifest.json").write_text(
        json.dumps(
            {
                "current": directory.name,
                "snapshot_id": manifest["snapshot_id"],
                "content_hash": manifest["content_hash"],
                "as_of": manifest["as_of"],
                "tables": len(manifest["tables"]),
                "total_bytes": manifest["total_bytes"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (pool_dir / "report.json").write_text(
        json.dumps({"in_pool": [{"code": "600000"}]}, ensure_ascii=False), encoding="utf-8"
    )
    return pool_dir


class _FakeSource:
    fetched_at = CLOCK.isoformat(timespec="seconds")

    def fetch_statement(self, statement: str, period: str) -> list[dict]:
        return [_row(code, int(period[:4])) for code in CODES]

    def fetch_dividends(self, period: str) -> list[dict]:
        return _dividend_rows(period)

    def fetch_industry(self, period: str) -> list[dict]:
        return [{"code": code, "industry": "白酒", "board_name": "白酒"} for code in CODES]

    def fetch_governance_many(self, codes: dict[str, str], *, workers: int = 4) -> dict:
        years = {2021: "标准无保留意见", 2022: "标准无保留意见", 2023: "标准无保留意见", 2024: "标准无保留意见", 2025: "标准无保留意见"}
        facts = {}
        for code in codes:
            penalties = ()
            if code == "600001":
                penalties = (
                    PenaltyEvent(
                        date="2026-10-01",
                        event_type="行政处罚",
                        title="测试处罚",
                        subject="公司本身",
                        role="company",
                        counted=True,
                        subject_unknown=False,
                    ),
                )
            facts[code] = GovernanceFacts(
                code=code,
                name=codes[code],
                penalties=penalties,
                audit_opinions=years,
                pledge_ratio=0.1,
                pledge_subject="测试控股",
                pledge_date="2025-12-31",
                pledge_source="fixture",
            )
        return facts


def test_rebuild_then_screen_from_fixture(tmp_path):
    pool_dir = _base_pool(tmp_path)
    from engine.pools.runner import PoolSpec

    pool = PoolSpec("quality", "好公司池", pool_dir, POLICY, tmp_path / "ledger.jsonl")
    result = rebuild.rebuild_pool(pool, _FakeSource(), clock=CLOCK, parent=tmp_path / "out")
    assert result.directory.exists()
    assert result.candidates == 2
    policy = load_policy(POLICY)
    snapshot, companies, _stats = load_snapshot_dir(result.directory)
    run = rebuild.evaluate_pool(
        companies, policy, as_of=snapshot["as_of"], snapshot_id=snapshot["snapshot_id"]
    )
    by_code = {item.code: item for item in run.results}
    assert by_code["600000"].status == "in_pool"
    assert by_code["600001"].status == "not_in_pool"
    assert "未通过" in (by_code["600001"].reason or "")
    assert by_code["600002"].status == "not_in_pool"
    tables = {entry["kind"] for entry in snapshot["tables"]}
    assert {"governance_audit", "governance_penalty", "governance_pledge", "governance_coverage"} <= tables


def test_annual_progress_lines_carry_time_and_total(capsys):
    from engine.pools import progress as pool_progress
    from engine.pools import runner

    assert runner.run_annual(dry_run=True) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert all(re.fullmatch(r"\[\d{2}:\d{2}:\d{2}\] .+", line) for line in lines)
    assert "总用时" in lines[-1]
    assert [
        pool_progress.duration_text(seconds) for seconds in (7, 65, 3661)
    ] == ["7 秒", "1 分 5 秒", "1 小时 1 分 1 秒"]

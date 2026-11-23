"""读已提交的建池快照：三池当前快照、治理表（质押/审计/处罚）、股本与取数日期。

只读、不联网。红线扫描用这些固定数据补齐联网取不到的旧区间，口径与建池时一致；
读不到的项不猜、不补，由调用方如实记「本周未完成」。
"""

from __future__ import annotations

import csv
import gzip
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
POOL_DIRS = {
    "quality": ROOT / "data" / "quality-pool",
    "income": ROOT / "data" / "income-pool",
    "bank": ROOT / "data" / "bank-pool",
}


def _read_gzip_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def current_snapshot(pool: str) -> Path | None:
    """某个池当前快照目录；没有清单或没写 `current` 时返回 None。"""
    directory = POOL_DIRS.get(pool)
    if directory is None:
        return None
    manifest_path = directory / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    current = str(manifest.get("current") or "")
    return directory / current if current else None


def committed_snapshot_dates() -> dict[str, str]:
    """每个已提交治理表所属池快照的取数日期（as_of）。"""
    output: dict[str, str] = {}
    for pool in POOL_DIRS:
        snapshot = current_snapshot(pool)
        if snapshot is None:
            continue
        manifest_path = snapshot / "manifest.json"
        as_of = ""
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                as_of = str(manifest.get("as_of") or "")
            except (OSError, json.JSONDecodeError):
                as_of = ""
        for row in _read_gzip_rows(snapshot / "governance-pledge.csv.gz"):
            code = str(row.get("code") or "").zfill(6)
            if code:
                output.setdefault(code, as_of)
    return output


def committed_governance() -> tuple[dict[str, dict], dict[str, dict[int, str]]]:
    """已提交快照里的控股股东质押与审计意见（按代码合并，取最新报告期）。"""
    pledge: dict[str, dict] = {}
    audit: dict[str, dict[int, str]] = {}
    for pool in POOL_DIRS:
        snapshot = current_snapshot(pool)
        if snapshot is None:
            continue
        for row in _read_gzip_rows(snapshot / "governance-pledge.csv.gz"):
            code = str(row.get("code") or "").zfill(6)
            if not code:
                continue
            current = pledge.get(code)
            if current is None or str(row.get("report_date") or "") > str(
                current.get("report_date") or ""
            ):
                pledge[code] = row
        for row in _read_gzip_rows(snapshot / "governance-audit.csv.gz"):
            code = str(row.get("code") or "").zfill(6)
            year = str(row.get("fiscal_year") or "")
            if code and year.isdigit():
                audit.setdefault(code, {})[int(year)] = str(row.get("opinion_type") or "")
    return pledge, audit


def committed_penalties_loader() -> dict[str, dict]:
    """已提交建池快照里的处罚判定，按公告 art_code 索引；同一公告以先读到的为准。"""
    output: dict[str, dict] = {}
    for pool in POOL_DIRS:
        snapshot = current_snapshot(pool)
        if snapshot is None:
            continue
        for row in _read_gzip_rows(snapshot / "governance-penalty.csv.gz"):
            url = str(row.get("url") or "")
            match = re.search(r"(AN\d+)\.html", url)
            keys = [match.group(1)] if match else []
            if row.get("doc_no"):
                keys.append(str(row["doc_no"]))
            keys.append(f"{row.get('code')}|{row.get('event_date')}|{row.get('title')}")
            for key in keys:
                if key:
                    output.setdefault(key, row)
    return output


def current_shares() -> dict[str, float]:
    """当前批量财务快照里的总股本（用于质押比例换算）。"""
    manifest_path = ROOT / "data" / "pool-valuation" / "manifest.json"
    if not manifest_path.exists():
        return {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    current = str(manifest.get("current") or "")
    path = ROOT / "data" / "pool-valuation" / current / "shares.csv.gz"
    output: dict[str, float] = {}
    for row in _read_gzip_rows(path):
        code = str(row.get("code") or "").zfill(6)
        try:
            output[code] = float(row.get("total_shares"))
        except (TypeError, ValueError):
            continue
    return output


__all__ = [
    "POOL_DIRS",
    "committed_governance",
    "committed_penalties_loader",
    "committed_snapshot_dates",
    "current_shares",
    "current_snapshot",
]

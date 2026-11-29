"""银行估值输入表与银行池名单：一处读表，估值与历史分位共用同一份输入。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from engine.pools.tables import read_table

ROOT = Path(__file__).resolve().parent.parent.parent
BANK_VALUATION_DIR = ROOT / "data" / "bank-pool" / "valuation-v2"
BANK_REPORT = ROOT / "data" / "bank-pool" / "report.json"
DEFAULT_INPUTS_FILE = "inputs.csv.gz"
DEFAULT_HISTORY_FILE = "history.csv.gz"


def directory(path: Path | None = None) -> Path:
    return Path(path) if path is not None else BANK_VALUATION_DIR


def _manifest(base: Path) -> dict[str, Any]:
    path = base / "manifest.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def current_inputs(base: Path | None = None) -> Path:
    base = directory(base)
    return base / str(_manifest(base).get("current_inputs") or DEFAULT_INPUTS_FILE)


def current_history(base: Path | None = None) -> Path:
    """与当前输入表配套的月末市净率、股息率序列（同一份 manifest 指针）。"""
    base = directory(base)
    return base / str(_manifest(base).get("current_history") or DEFAULT_HISTORY_FILE)


@lru_cache(maxsize=1)
def input_rows() -> dict[str, dict[str, Any]]:
    """全部银行输入行（42 家，含池外）；键是 6 位代码。"""
    return {str(row["code"]).zfill(6): row for row in read_table(current_inputs())}


@lru_cache(maxsize=1)
def bank_pool_codes() -> set[str]:
    """已批准银行池（11 家）的代码。"""
    report = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
    return {str(row["code"]).zfill(6) for row in report["in_pool"]}


__all__ = [
    "BANK_REPORT", "BANK_VALUATION_DIR", "DEFAULT_HISTORY_FILE", "DEFAULT_INPUTS_FILE",
    "bank_pool_codes", "current_history", "current_inputs", "directory", "input_rows",
]

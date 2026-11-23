"""问答用到的数据文件路径（政策、账本、三池报告与快照）；只读、不在本模块打开。"""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent.parent
POLICY = ROOT / "data" / "policies" / "equity-policy-v1.1.json"
MACRO = ROOT / "data" / "macro" / "cn-10y-yield.json"
LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"
QUALITY_REPORT = ROOT / "data" / "quality-pool" / "report.json"
INCOME_REPORT = ROOT / "data" / "income-pool" / "report.json"
BANK_REPORT = ROOT / "data" / "bank-pool" / "report.json"
QUALITY_POLICY = ROOT / "data" / "policies" / "quality-pool-v1.2.json"
INCOME_POLICY = ROOT / "data" / "policies" / "income-pool-v1.json"
BANK_POLICY = ROOT / "data" / "policies" / "bank-pool-v1.json"
BANK_VALUATION_POLICY = ROOT / "data" / "policies" / "bank-valuation-v2.1.json"
QUALITY_SNAPSHOT = ROOT / "data" / "quality-pool" / "snapshot-qps-3ebbd24be612bf7e"
INCOME_SNAPSHOT = ROOT / "data" / "income-pool" / "snapshot-qps-d8fb7e3718675b93"
BANK_SNAPSHOT = ROOT / "data" / "bank-pool" / "snapshot-qps-dc9c12160476db8b"
OWNERSHIP = INCOME_SNAPSHOT / "ownership.csv.gz"
BANK_INPUTS = ROOT / "data" / "bank-pool" / "valuation-inputs.csv.gz"
BANK_INDICATORS = BANK_SNAPSHOT / "bank-indicators.csv.gz"
BANK_OWNERSHIP = BANK_SNAPSHOT / "ownership.csv.gz"
HSTECH_LEDGER = ROOT / "data" / "ledger" / "hstech-monthly-valuation.jsonl"


__all__ = [
    "BANK_INDICATORS",
    "BANK_INPUTS",
    "BANK_OWNERSHIP",
    "BANK_POLICY",
    "BANK_REPORT",
    "BANK_SNAPSHOT",
    "BANK_VALUATION_POLICY",
    "HSTECH_LEDGER",
    "INCOME_POLICY",
    "INCOME_REPORT",
    "INCOME_SNAPSHOT",
    "LEDGER",
    "MACRO",
    "OWNERSHIP",
    "POLICY",
    "QUALITY_POLICY",
    "QUALITY_REPORT",
    "QUALITY_SNAPSHOT",
    "ROOT",
]

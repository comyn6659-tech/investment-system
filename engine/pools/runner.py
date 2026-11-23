"""三池运行入口：读清单与规则 → 读固定快照 → 筛选 → 写报告 → 追加账本。

同一套流程服务好公司池、稳定收息池与银行池；池别差异只在目录、规则文件、
账本前缀与报告附加信息上。年度重跑（`./update --annual`）依次跑完三池。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from engine.pools import ledger, report as pool_report
from engine.pools.policy import PoolPolicy, load_policy
from engine.pools.screener import evaluate_pool
from engine.pools.snapshot import load_snapshot_dir

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"


@dataclass(frozen=True)
class PoolSpec:
    key: str
    title: str
    directory: Path
    policy_path: Path
    ledger_path: Path


POOLS = {
    "quality": PoolSpec(
        "quality",
        "好公司池",
        DATA / "quality-pool",
        DATA / "policies" / "quality-pool-v1.2.json",
        DATA / "ledger" / "quality-pool.jsonl",
    ),
    "income": PoolSpec(
        "income",
        "稳定收息池",
        DATA / "income-pool",
        DATA / "policies" / "income-pool-v1.json",
        DATA / "ledger" / "income-pool.jsonl",
    ),
    "bank": PoolSpec(
        "bank",
        "银行池",
        DATA / "bank-pool",
        DATA / "policies" / "bank-pool-v1.json",
        DATA / "ledger" / "bank-pool.jsonl",
    ),
}
POOL_ORDER = ("quality", "income", "bank")


def load_pool(kind: str) -> tuple[dict, dict, list, PoolPolicy]:
    """返回 (manifest, snapshot, companies, policy)。"""
    spec = POOLS[kind]
    manifest = json.loads((spec.directory / "manifest.json").read_text(encoding="utf-8"))
    snapshot, companies, _stats = load_snapshot_dir(spec.directory / manifest["current"])
    policy = load_policy(spec.policy_path)
    return manifest, snapshot, companies, policy


def _report_with_extras(
    kind: str, run: PoolRun, policy: PoolPolicy, snapshot: dict, companies: list, manifest: dict
) -> dict:
    report = pool_report.build_report(run, policy, snapshot)
    by_code = {company.code: company for company in companies}
    if kind == "income":
        candidate_path = POOLS["income"].directory / "candidates.json"
        candidates = json.loads(candidate_path.read_text(encoding="utf-8"))["candidates"]
        report["governance_coverage"] = pool_report.governance_coverage(by_code, candidates)
        report["dividend_coverage"] = pool_report.dividend_coverage(
            snapshot, companies, POOLS["income"].directory / manifest["current"]
        )
        income_codes = {item.code for item in run.in_pool}
        quality_report = pool_report.load_report(DATA / "quality-pool" / "report.json")
        report["both_pools"] = pool_report.both_pools(
            income_codes, by_code, quality_report
        )
        quality_codes = {item["code"] for item in quality_report.get("in_pool") or []}
        report["ownership_distribution"] = pool_report.income_ownership_distribution(
            by_code, quality_codes, income_codes
        )
    elif kind == "bank":
        report["data_coverage"] = pool_report.bank_data_coverage(companies, policy)
        report["ownership_distribution"] = pool_report.bank_ownership_distribution(
            by_code, {item.code for item in run.in_pool}
        )
    return report


def run_pool(kind: str, *, dry_run: bool = False, no_ledger: bool = False) -> int:
    """跑一个池：写报告并追加账本；dry_run 只预览账本写入。"""
    spec = POOLS[kind]
    manifest, snapshot, companies, policy = load_pool(kind)
    run = evaluate_pool(
        companies, policy, as_of=snapshot["as_of"], snapshot_id=snapshot["snapshot_id"]
    )
    report = _report_with_extras(kind, run, policy, snapshot, companies, manifest)
    report_path = spec.directory / "report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    counts = run.counts
    print(
        f"as_of={run.as_of} 快照={run.snapshot_id}："
        f"入池 {counts['in_pool']}，未入池 {counts['not_in_pool']}，"
        f"待定 {counts['pending']}，范围外 {counts['out_of_scope']}",
        flush=True,
    )
    print(f"报告：{report_path}", flush=True)
    if no_ledger:
        return 0
    return ledger.append(spec.ledger_path, run, pool=kind, dry_run=dry_run)


def check_all() -> list[str]:
    """供 `./update --check` 汇总三池账本问题；正常状态返回空列表。"""
    problems: list[str] = []
    for kind in POOL_ORDER:
        spec = POOLS[kind]
        problems.extend(
            f"{spec.title}账本：{item}"
            for item in ledger.problems(spec.ledger_path, pool=kind)
        )
    return problems


def annual_steps() -> list[str]:
    """年度重跑步骤（dry-run 只打印，不读快照）。"""
    lines = []
    for index, kind in enumerate(POOL_ORDER, start=1):
        spec = POOLS[kind]
        manifest = json.loads((spec.directory / "manifest.json").read_text(encoding="utf-8"))
        policy = load_policy(spec.policy_path)
        lines.append(
            f"[{index}/{len(POOL_ORDER)}] {spec.title}：快照 {manifest['snapshot_id']}"
            f"（截止 {manifest['as_of']}）＋规则 {policy.policy_id}"
            f" → 筛选 → 写报告 → 追加账本"
        )
    return lines


def run_annual(*, dry_run: bool = False) -> int:
    """年度重跑三池：按已提交快照与已批准规则重跑，追加三本账本。"""
    for line in annual_steps():
        print(line, flush=True)
    if dry_run:
        print("dry-run：未执行。")
        return 0
    for kind in POOL_ORDER:
        print(f"—— {POOLS[kind].title} ——", flush=True)
        code = run_pool(kind)
        if code:
            return code
    print("年度重跑完成。")
    return 0

"""三池运行入口：读清单与规则 → 读固定快照 → 筛选 → 写报告 → 追加账本。

同一套流程服务好公司池、稳定收息池与银行池；池别差异只在目录、规则文件、
账本前缀与报告附加信息上。年度重跑（`./update --annual`）依次跑完三池。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable
from pathlib import Path
from zoneinfo import ZoneInfo

from engine.pools import ledger, report as pool_report
from engine.pools.policy import PoolPolicy, load_policy
from engine.pools.progress import duration_text, progress
from engine.pools.screener import evaluate_pool
from engine.pools.snapshot import load_snapshot_dir

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
TZ = ZoneInfo("Asia/Singapore")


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


def run_pool(
    kind: str,
    *,
    dry_run: bool = False,
    no_ledger: bool = False,
    begin_step: Callable[[int], None] | None = None,
) -> int:
    """跑一个池：筛选 → 写报告 → 追加账本；dry_run 只预览账本写入。

    `begin_step` 供年度重跑使用：筛选、报告、账本三处真正开始时各回调一次，
    由调用方打印 `[n/5]`。
    """
    begin = begin_step or (lambda index: None)
    spec = POOLS[kind]
    manifest, snapshot, companies, policy = load_pool(kind)
    begin(2)
    run = evaluate_pool(
        companies, policy, as_of=snapshot["as_of"], snapshot_id=snapshot["snapshot_id"]
    )
    begin(3)
    report = _report_with_extras(kind, run, policy, snapshot, companies, manifest)
    report_path = spec.directory / "report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    counts = run.counts
    progress(
        f"as_of={run.as_of} 快照={run.snapshot_id}："
        f"入池 {counts['in_pool']}，未入池 {counts['not_in_pool']}，"
        f"待定 {counts['pending']}，范围外 {counts['out_of_scope']}"
    )
    progress(f"报告：{report_path}")
    begin(4)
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
    """年度重跑的五个步骤，每步真正开始时才打印一行。"""
    return [
        "[1/5] 抓取最新数据：三大报表、分红、行业、治理三项、银行专项指标",
        "[2/5] 生成新快照目录（三池各一份，旧快照保留）",
        "[3/5] 按已批准规则筛选三池",
        "[4/5] 写三池报告",
        "[5/5] 追加三本账本",
    ]


def run_annual(*, dry_run: bool = False, rehearse: bool = False) -> int:
    """年度重跑三池：抓新数据 → 生成新快照 → 筛选 → 报告 → 追加账本。

    开头只打印一行计划；之后每一步真正开始时才打印 `[n/5]`，预演不追加账本
    （不打印第 5 步）。进度每行带 HH:MM:SS；结束时报告从本命令开始算起的总用时。
    """
    started = time.monotonic()
    steps = annual_steps()
    progress("计划：抓取数据 → 新快照 → 筛选 → 报告 → 追加账本（预演不追加）")
    if dry_run:
        for line in steps[:4]:
            progress(line)
        progress(f"dry-run：未执行；总用时 {duration_text(time.monotonic() - started)}。")
        return 0
    from engine.pools import rebuild

    clock = datetime.now(TZ)
    if rehearse:
        for line in steps[:3]:
            progress(line)
        rebuild.rehearse_all(POOLS, clock=clock)
        progress(
            "rehearse：未写账本、未切换快照；"
            f"总用时 {duration_text(time.monotonic() - started)}。"
        )
        return 0
    source = rebuild.MarketSource(now=clock)
    printed: set[int] = set()

    def begin(index: int) -> None:
        """第 index 步（0 起算）第一次真正开始时打印一行 `[n/5]`。"""
        if index not in printed:
            printed.add(index)
            progress(steps[index])

    for kind in POOL_ORDER:
        spec = POOLS[kind]
        progress(f"—— {spec.title} ——")
        begin(0)
        begin(1)
        result = rebuild.rebuild_pool(spec, source, clock=clock, switch=True)
        progress(f"新快照：{result.directory.name}；治理候选 {result.candidates} 家")
        code = run_pool(kind, begin_step=begin)
        if code:
            progress(f"年度重跑中止；总用时 {duration_text(time.monotonic() - started)}。")
            return code
    progress(f"年度重跑完成；总用时 {duration_text(time.monotonic() - started)}。")
    return 0

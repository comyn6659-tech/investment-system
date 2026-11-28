"""`update` 命令入口：日常前向更新、年度重跑三池、红线扫描与账本自检。

用法：
    ./update                             # 刷新前向记录（行情、监测）
    ./update --skip-network              # 只做本地可完成的部分
    ./update --dry-run                   # 不写账本与运行日志
    ./update --annual [--dry-run]        # 年度重跑三池；--dry-run 只列出步骤
    ./update --annual --rehearse         # 真实抓数并比较名单，不写账本
    ./update --scan [--dry-run]          # 立即做一次红线扫描；--dry-run 只列出步骤
    ./update --bank-cycle [--dry-run]    # 抓一次银行周期表（最近 11 个年报）
    ./update --refresh-balance YYYY-12-31  # 只重抓该年报资产负债表，生成新快照并切换指针
    ./update --bank-report               # 只读：银行 v2.2 逐家结果（平安单列最上面）
    ./update --equity-report             # 只读：个股 v1.2 逐家结果（221 家一行）
    ./update --review [--dry-run]        # A4 复盘：账本事件 + 三池对照组，写 data/reviews/
    ./update --check                     # 账本、行情、定时任务与监测记录自检
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from engine.data import launchd, quotes
from engine.data.daily_update import run, summary_text
from engine.ledger import paths as ledger_paths
from engine.monitor.ledger import MonitoringStore
from engine.pools import runner as pool_runner
from engine.app.update_reports import equity_report_command, review_command
from engine.pools.progress import duration_text, progress

ROOT = Path(__file__).resolve().parents[2]

SCAN_STEPS = [
    "[1/2] 读三池名单（好公司池 / 稳定收息池 / 银行池）",
    "[2/2] 逐家取治理数据判定红线，同时追加出池/扫描/变动记录并通知",
]
BANK_CYCLE_STEPS = [
    "[1/3] 读银行估值输入里的银行名单（含池外）",
    "[2/3] 逐家取最近 11 个年报：利润表、资产负债表、主要指标",
    "[3/3] 只追加表里还没有的年份，写 data/bank-pool/credit-cycle.csv.gz 与来源 meta",
]
REFRESH_BALANCE_STEPS = [
    "[1/3] 校验报告期与现有批量快照（只接受 YYYY-12-31）",
    "[2/3] 联网重抓该报告期的全市场资产负债表（含经营性科目）",
    "[3/3] 生成新快照：替换旧资产负债表、保留其它表、切换 current 指针（旧快照保留）",
]


def refresh_balance_command(period: str, *, dry_run: bool, as_json: bool) -> int:
    """只重抓一个年报期的资产负债表并切快照；阶段进度带时间，dry-run 不联网不写。"""
    started = time.monotonic()
    progress(f"计划：重抓 {period} 年报资产负债表 → 替换旧表 → 生成新快照并切换指针（dry-run 不写）")
    if dry_run:
        for line in REFRESH_BALANCE_STEPS:
            progress(line)
        progress(f"dry-run：未执行；总用时 {duration_text(time.monotonic() - started)}。")
        return 0
    from engine.monitor.batch import build_balance_refresh
    from engine.monitor.earnings_source import EastmoneyEarningsSource

    progress(REFRESH_BALANCE_STEPS[0])
    build = build_balance_refresh(
        period=period, source=EastmoneyEarningsSource(), now=None, note=progress,
    )
    progress(REFRESH_BALANCE_STEPS[2])
    progress(
        f"完成：快照 {build.snapshot_id}（旧 {build.previous_snapshot_id} 保留），"
        f"资产负债表 {build.rows.get('balance_full', 0)} 行；"
        f"总用时 {duration_text(time.monotonic() - started)}。"
    )
    if as_json:
        print(json.dumps(build.to_dict(), ensure_ascii=False, indent=2))
    return 0




def monitoring_problems(store: MonitoringStore) -> list[str]:
    """监测自检：扫描记录字段、出池记录是否在名单内、状态与红线是否齐全。"""
    problems: list[str] = []
    for row in store.scans():
        if not row.get("scan_date") or not row.get("counts"):
            problems.append(f"扫描记录缺字段：{row.get('record_id')}")
        if row.get("schema_version") == "monitoring-scan/2":
            for member in row.get("members") or []:
                evidence = member.get("evidence") or {}
                if not all(key in evidence for key in ("pledge", "audit", "penalty")):
                    problems.append(f"扫描记录缺证据：{member.get('code')}（{row.get('record_id')}）")
                    break
    for pool in ("quality", "income", "bank"):
        membership = store.membership(pool)
        if membership is None:
            problems.append(f"{pool}-pool.jsonl 没有名单记录")
            continue
        codes = {str(code).zfill(6) for code in membership.get("pool_codes") or []}
        for row in store.exclusion_records(pool):
            code = str(row.get("code") or "").zfill(6)
            if code not in codes:
                problems.append(f"{pool} 出池记录不在名单内：{code}")
            if not row.get("status") or not row.get("red_lines"):
                problems.append(f"{pool} 出池记录缺状态或红线：{code}")
    return problems


POLICY_FILES = (
    "quality-pool-v1.2.json", "income-pool-v1.json", "bank-pool-v1.json",
    "pool-monitoring-v1.json",
)


def _policy_facts(policy_id, status, approved) -> dict:
    return {"policy_id": policy_id, "status": status, "approved": bool(approved)}


def policy_problems() -> tuple[dict[str, dict], list[str]]:
    """自检已批准政策文件：能加载、状态为已批准（含个股 v1.2 与银行 v2.2）。"""
    from engine.valuation.bank import load_policy as load_bank_policy
    from engine.valuation.policy import load_policy as load_equity_policy

    facts: dict[str, dict] = {}
    problems: list[str] = []
    paths = ROOT / "data" / "policies"
    try:
        equity = load_equity_policy(paths / "equity-policy-v1.2.json")
        facts["equity-policy-v1.2.json"] = _policy_facts(
            equity.policy_id, equity.status, equity.approved,
        )
    except Exception as exc:  # noqa: BLE001 - 自检要把失败原因列出来
        problems.append(f"个股政策文件不可用：{exc}")
        equity = None
    try:
        bank = load_bank_policy(paths / "bank-valuation-v2.2.json")
        facts["bank-valuation-v2.2.json"] = _policy_facts(
            bank.get("policy_id"), bank.get("status"), bank.get("approved"),
        )
        if bank.get("status") != "approved" or not bank.get("approved"):
            problems.append("银行政策文件 bank-valuation-v2.2 不是已批准状态")
    except Exception as exc:  # noqa: BLE001 - 自检要把失败原因列出来
        problems.append(f"银行政策文件不可用：{exc}")
    if equity is not None and (equity.status != "approved" or not equity.approved):
        problems.append("个股政策文件 equity-policy-v1.2 不是已批准状态")
    for filename in POLICY_FILES:
        try:
            payload = json.loads((paths / filename).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 自检要把失败原因列出来
            problems.append(f"政策文件 {filename} 不可用：{exc}")
            continue
        facts[filename] = _policy_facts(
            payload.get("policy_id"), payload.get("status"), payload.get("approved"),
        )
        if payload.get("status") != "approved" or payload.get("approved") is not True:
            problems.append(f"政策文件 {filename} 不是已批准状态")
    return facts, problems


def check() -> int:
    problems: list[str] = []
    quote_manifest = quotes.load_manifest()
    monitoring = MonitoringStore(ledger_paths.ledger_dir())
    task = launchd.check_launchd(ROOT)
    policies, policy_failures = policy_problems()
    problems.extend(task["problems"])
    problems.extend(pool_runner.check_all())
    problems.extend(monitoring_problems(monitoring))
    problems.extend(policy_failures)
    print(
        json.dumps(
            {
                "quote_snapshots": len(quote_manifest.get("snapshots") or []),
                "monitoring": {
                    "scans": len(monitoring.scans()),
                    "exclusions": len(monitoring.all_exclusions()),
                    "changes": len(monitoring.changes()),
                },
                "launchd": task,
                "policies": policies,
                "problems": problems,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if problems else 0


def scan_summary_text(payload: dict) -> str:
    counts = payload.get("counts") or {}
    lines = [
        f"红线扫描：{payload.get('status')}（{payload.get('as_of')}，第 {payload.get('week')} 周）",
        f"- 覆盖 {counts.get('covered')}/{counts.get('members')}，"
        f"命中 {counts.get('hit')}，未完成 {counts.get('incomplete')}，"
        f"待定 {payload.get('pending', 0)}，质押明细已查 {payload.get('live_checked', 0)}，"
        f"通过 {counts.get('ok')}",
    ]
    for item in payload.get("hits") or []:
        lines.append(f"- 命中：{item['code']} {item['name']}：{item['status_text']}")
    for item in payload.get("incomplete") or []:
        lines.append(
            f"- 未完成：{item['code']} {item['name']}：{'；'.join(item.get('missing_notes') or [])}"
        )
    if payload.get("added_exclusions"):
        lines.append(f"- 新增出池：{len(payload['added_exclusions'])} 家")
    return "\n".join(lines)


def scan_command(*, dry_run: bool, as_json: bool) -> int:
    """红线扫描：开头一行计划，阶段真正开始时打印一行带时刻的进度。

    `--dry-run` 只列步骤、不联网、不写账本；正式扫描才取数并追加记录。
    """
    started = time.monotonic()
    progress("计划：读三池名单 → 逐家判定红线 → 追加记录与通知（dry-run 不执行）")
    if dry_run:
        for line in SCAN_STEPS:
            progress(line)
        progress(f"dry-run：未执行；总用时 {duration_text(time.monotonic() - started)}。")
        return 0
    from engine.monitor import scanner
    from engine.monitor.pools import default_store

    store = default_store()
    progress(SCAN_STEPS[0])
    members = scanner.pool_members()
    progress(f"名单：{len(members)} 家")
    progress(SCAN_STEPS[1])
    payload = scanner.run_scan(store=store, members=members)
    progress(f"红线扫描完成；总用时 {duration_text(time.monotonic() - started)}。")
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(scan_summary_text(payload))
    return 1 if payload.get("status") == "failed" else 0


def bank_cycle_text(result: dict) -> str:
    """周期表摘要：银行家数、年份窗口、新增行数、失败清单与表位置。"""
    years = result.get("years") or []
    lines = [
        f"银行周期数据：{result['banks']} 家，年份 {years[-1]}–{years[0]}（{len(years)} 个年报）",
        f"- 新增 {result['rows_added']} 行，表内 {result['rows_total']} 行"
        + ("" if result.get("written") else "（未写盘）"),
        f"- 表：{result['file']}",
    ]
    for code, reason in (result.get("failures") or {}).items():
        lines.append(f"- 取数失败：{code}：{reason}")
    return "\n".join(lines)


def bank_cycle_command(*, dry_run: bool, as_json: bool) -> int:
    """银行周期表：开头一行计划，取数时逐家打印带时刻的进度。

    `--dry-run` 只列步骤、不联网、不写表；正式运行只追加表里还没有的年份。
    """
    started = time.monotonic()
    progress("计划：读银行名单 → 取最近 11 个年报 → 只追加新年份 → 写周期表（dry-run 不写）")
    if dry_run:
        for line in BANK_CYCLE_STEPS:
            progress(line)
        progress(f"dry-run：未执行；总用时 {duration_text(time.monotonic() - started)}。")
        return 0
    from engine.data.bank_cycle import update_credit_cycle

    result = update_credit_cycle(note=progress)
    progress(f"银行周期数据完成；总用时 {duration_text(time.monotonic() - started)}。")
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(bank_cycle_text(result))
    return 1 if result["failures"] else 0


BANK_REPORT_TITLE = "银行估值 v2.2 逐家结果：只读，不写账本"
BANK_REPORT_COLUMNS = (
    "代码 名称（池内外）：现价｜普通股每股净资产 B｜报告 ROE（加权）｜基准 ROE｜悲观 ROE｜"
    "压力损失（元/股）｜三档价值（悲观/基准/乐观）｜市场隐含 ROE｜市场隐含资金成本｜结论"
)


def _bank_report_conclusion(valuation: dict) -> str:
    """结论：池内按规则；池外只列数字并写未通过入池筛选，不给机械档位。"""
    from engine.app.formatting import CONCLUSION_LABELS

    if not valuation.get("in_bank_pool"):
        return "无法判断（池外，未通过入池筛选，数字不构成买点）"
    if valuation.get("conclusion") != "undetermined":
        return CONCLUSION_LABELS.get(str(valuation.get("conclusion")), "无法判断")
    reasons = "；".join(valuation.get("reasons") or ["数据不足"])
    return f"无法判断（{reasons}）"


def _bank_report_line(valuation: dict) -> str:
    """一家银行一行：报告/基准/悲观 ROE、压力损失、三档价值、市场隐含指标与结论。"""
    from engine.app.formatting import money, pct

    roe = valuation.get("roe") or {}
    values = valuation.get("values") or {}
    pool = "池内" if valuation.get("in_bank_pool") else "池外"
    tiers = " / ".join(money(values.get(key)) for key in ("pessimistic", "base", "optimistic"))
    trend = "（ROE 历史缺，悲观未外推）" if valuation.get("pessimistic_trend_missing") else ""
    return (
        f"{valuation['code']} {valuation.get('name') or ''}（{pool}）："
        f"现价 {money(valuation.get('price'))} 元｜B {money(valuation.get('bvps'))} 元｜"
        f"报告 ROE {pct(valuation.get('reported_roe'))}｜基准 ROE {pct(roe.get('base'))}｜"
        f"悲观 ROE {pct(roe.get('pessimistic'))}{trend}｜"
        f"压力损失 {money(valuation.get('stress_loss_per_share'))} 元/股｜"
        f"三档价值 {tiers} 元｜市场隐含 ROE {pct(valuation.get('implied_roe'))}｜"
        f"市场隐含资金成本 {pct(valuation.get('implied_cost_of_equity'))}｜"
        f"结论 {_bank_report_conclusion(valuation)}"
    )


def bank_report_command(as_json: bool) -> int:
    """只读逐家结果：42 家各一行，平安银行单列在最上面；不联网、不写账本、不改结论。"""
    from engine.app.formatting import pct
    from engine.pools.tables import read_table
    from engine.valuation.bank import current_inputs, valuation_for

    rows = []
    for row in read_table(current_inputs()):
        valuation = valuation_for(str(row["code"]).zfill(6))
        if valuation is not None:
            rows.append(valuation)
    rows.sort(key=lambda item: (item["code"] != "000001", item["code"]))
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    candidates = [item for item in rows if item.get("in_bank_pool")
                  and item.get("conclusion") == "candidate_buy_point"]
    lines = [
        BANK_REPORT_TITLE,
        f"- 政策：{_bank_report_policy_text(rows)}",
        f"- 银行池候选买点：{len(candidates)} 家"
        + (f"（{'、'.join(item['name'] for item in candidates)}）" if candidates else ""),
        f"- 列义：{BANK_REPORT_COLUMNS}",
        "",
    ]
    lines += [_bank_report_line(item) for item in rows]
    print("\n".join(lines))
    return 0


def _bank_report_policy_text(rows: list[dict]) -> str:
    """报告顶部的一行政策口径：状态、k 与 g 的来源；缺数时如实写。"""
    from engine.app.formatting import pct
    from engine.valuation.bank import POLICY as BANK_POLICY
    from engine.valuation.bank import load_policy as load_bank_policy

    if not rows:
        return "没有银行估值输入"
    sample = rows[0]
    policy = load_bank_policy(BANK_POLICY)
    return (
        f"{policy.get('policy_id')}（{policy.get('status')}）｜"
        f"k ＝无风险 {pct(sample.get('risk_free'), 2)} ＋ 股权风险溢价 "
        f"{pct(sample.get('equity_risk_premium'), 2)} ＋ 银行溢价 "
        f"{pct(sample.get('bank_premium'), 2)} ＝ {pct(sample.get('cost_of_equity'), 2)}｜"
        f"g {pct(sample.get('growth'), 2)}｜回落期 {sample.get('falloff_years')} 年"
    )




def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-network", action="store_true", help="不联网，只做本地信号与账本校验")
    parser.add_argument("--dry-run", action="store_true", help="不写账本与日志；年度重跑与扫描只列步骤")
    parser.add_argument("--check", action="store_true", help="只校验账本与定时任务完整性")
    parser.add_argument("--annual", action="store_true", help="年度重跑三池并追加账本")
    parser.add_argument("--rehearse", action="store_true", help="年度重跑预演：抓数据、临时快照、比较名单，不写账本")
    parser.add_argument("--scan", action="store_true", help="立即做一次红线扫描")
    parser.add_argument("--bank-cycle", action="store_true", help="抓一次银行周期表（最近 11 个年报）")
    parser.add_argument("--refresh-balance", metavar="YYYY-12-31",
                        help="只重抓该年报期资产负债表并生成新快照")
    parser.add_argument("--bank-report", action="store_true", help="只读：银行 v2.2 逐家结果")
    parser.add_argument("--equity-report", action="store_true", help="只读：个股 v1.2 逐家结果（221 家）")
    parser.add_argument("--review", action="store_true", help="A4 复盘：账本事件 + 三池对照，写 data/reviews/")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.annual:
        return pool_runner.run_annual(dry_run=args.dry_run, rehearse=args.rehearse)
    if args.scan:
        return scan_command(dry_run=args.dry_run, as_json=args.json)
    if args.bank_cycle:
        return bank_cycle_command(dry_run=args.dry_run, as_json=args.json)
    if args.refresh_balance:
        return refresh_balance_command(
            args.refresh_balance, dry_run=args.dry_run, as_json=args.json,
        )
    if args.bank_report:
        return bank_report_command(args.json)
    if args.equity_report:
        return equity_report_command(args.json)
    if args.review:
        return review_command(dry_run=args.dry_run, as_json=args.json)
    payload = run(skip_network=args.skip_network, dry_run=args.dry_run)
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else summary_text(payload))
    return 1 if payload["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())

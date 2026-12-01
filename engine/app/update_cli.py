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
    ./update --bank-report               # 只读：银行 v3.0 逐家结果（平安单列最上面）
    ./update --equity-report             # 只读：个股 v2.0 逐家结果（221 家一行）
    ./update --review [--dry-run]        # A4 复盘：账本事件 + 三池对照组，写 data/reviews/
    ./update --check                     # 账本、行情、定时任务与监测记录自检
    ./update --rebuild-chain-anchor      # 校验通过后按当前结论账本重建链头锚点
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
        on_step=lambda index: progress(REFRESH_BALANCE_STEPS[index - 1]),
    )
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
    """自检政策文件：能加载、状态合法（个股 v2.0 / 银行 v3.0 待独立审查；三池规则须已批准）。"""
    from engine.valuation.bank import load_policy as load_bank_policy
    from engine.valuation.policy import load_policy as load_equity_policy

    facts: dict[str, dict] = {}
    problems: list[str] = []
    paths = ROOT / "data" / "policies"
    for kind, filename, loader in (
        ("个股", "equity-policy-v2.0.json", load_equity_policy),
        ("银行", "bank-valuation-v3.0.json", load_bank_policy),
    ):
        try:
            payload = loader(paths / filename)
        except Exception as exc:  # noqa: BLE001 - 自检要把失败原因列出来
            problems.append(f"{kind}政策文件不可用：{exc}")
            continue
        status = payload.status if kind == "个股" else payload.get("status")
        approved = payload.approved if kind == "个股" else payload.get("approved")
        policy_id = payload.policy_id if kind == "个股" else payload.get("policy_id")
        facts[filename] = _policy_facts(policy_id, status, approved)
        if status not in ("approved", "pending_review"):
            problems.append(f"{kind}政策文件 {filename} 状态非法：{status}")
        if status == "pending_review" and approved:
            problems.append(f"{kind}政策文件 {filename} 标待审查却 approved=true")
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


def rebuild_chain_anchor_command(*, as_json: bool) -> int:
    """校验账本内部链后按当前账本重写锚点；删行或改写时拒绝并列出问题。"""
    from engine.ledger.conclusions import ConclusionLedger, ConclusionLedgerError

    path = ledger_paths.write_path("equity-conclusions.jsonl")
    ledger = ConclusionLedger(path)
    try:
        payload = ledger.rebuild_anchor()
    except ConclusionLedgerError as exc:
        print(f"拒绝重建链头锚点：{exc}")
        return 1
    if payload is None:
        print("结论账本为空，没有可重建的链头锚点。")
        return 0
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        previous = payload.get("previous_lines")
        print(
            f"链头锚点已重建：账本 {payload['lines']} 行"
            + (f"（原锚点 {previous} 行）" if previous is not None else "")
            + f"；末行哈希 {str(payload['head_hash'])[:12]}…"
        )
    return 0


def check() -> int:
    from engine.ledger.conclusions import ConclusionLedger

    problems: list[str] = []
    quote_manifest = quotes.load_manifest()
    monitoring = MonitoringStore(ledger_paths.ledger_dir())
    task = launchd.check_launchd(ROOT)
    policies, policy_failures = policy_problems()
    ledger = ConclusionLedger(ledger_paths.read_path("equity-conclusions.jsonl"))
    ledger_records = ledger.load()
    chain = ledger.chain_report()
    ledger_chain = chain["problems"]
    problems.extend(task["problems"])
    problems.extend(pool_runner.check_all())
    problems.extend(monitoring_problems(monitoring))
    problems.extend(policy_failures)
    problems.extend(f"结论账本：{item}" for item in ledger_chain)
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
                "ledger": {
                    "records": len(ledger_records),
                    "chain": f"已链 {chain['chained']} 行 / 共 {chain['total']} 行",
                    "chain_ok": not ledger_chain,
                },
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


BANK_REPORT_TITLE = "银行估值 v3.0 逐家结果（修订 1：只看市净率分位）"
BANK_REPORT_COLUMNS = (
    "代码 名称（池内外）：现价（行情日）｜普通股每股净资产（报告期）｜今天市净率｜"
    "分位序列月数与截止月｜市净率分位｜股息率（分位，只展示）｜结论｜临界｜"
    "参考（按 ROE 推的参考倍数／参考价，不参与结论）"
)


def _bank_report_conclusion(valuation: dict) -> str:
    """结论：池内按规则；池外只列数字并写「池外，不给正式结论」。"""
    from engine.app.formatting import CONCLUSION_LABELS

    if not valuation.get("in_bank_pool"):
        return "无法判断（池外，不给正式结论）"
    if valuation.get("conclusion") in ("candidate_buy_point", "wait", "avoid"):
        return CONCLUSION_LABELS.get(str(valuation.get("conclusion")), "无法判断")
    reasons = "；".join(valuation.get("reasons") or ["数据不足"])
    return f"无法判断（{reasons}）"


def _point_text(value: Any) -> str:
    """分位与阈值是百分数（18.9 表示 18.9%），直接带 % 显示。"""
    return "—" if value is None else f"{float(value):.1f}%"


def _percentile_text(valuation: dict) -> str:
    """分位写法与卡片同一口径：起始年月与实际月数（如「2018-01 以来（106 个月）」）。"""
    from engine.valuation import bank_history

    percentile = valuation.get("pb_percentile")
    if percentile is None:
        return "分位 —"
    window = bank_history.window_text(valuation.get("history") or {})
    return f"{window}{float(percentile):.1f}% 分位"


def _reference_text(valuation: dict) -> str:
    from engine.app.formatting import money

    fair_pb = valuation.get("fair_pb")
    theory = valuation.get("theory_price")
    if fair_pb is None or theory is None:
        return "参考 —（按 ROE 推的倍数算不出，不参与结论）"
    return f"参考 {fair_pb:.2f} 倍／{money(theory)} 元（不参与结论）"


def _sequence_text(valuation: dict) -> str:
    history = valuation.get("history") or {}
    months = valuation.get("history_months") or 0
    end = valuation.get("history_end") or "—"
    start = history.get("start") or "—"
    return f"{start}–{end}，{months} 个月"


def _bank_report_line(valuation: dict) -> str:
    """一家银行一行：现价、每股净资产、今天市净率、序列、分位、股息率、结论、临界、参考。"""
    from engine.app.formatting import money, pct

    pool = "池内" if valuation.get("in_bank_pool") else "池外"
    critical = "；".join((valuation.get("critical") or {}).get("items") or []) or "—"
    report_date = (
        f"（{valuation.get('report_date')}）"
        if valuation.get("report_date") and valuation.get("bvps") is not None else ""
    )
    dy = valuation.get("dy")
    dy_month = (valuation.get("history") or {}).get("dy_month")
    dy_cutoff = f"，分红截至 {dy_month}" if dy_month else ""
    dy_text = (
        f"{pct(dy)}{dy_cutoff}（{_point_text(valuation.get('dy_percentile'))} 分位，只展示）"
        if dy is not None else "—（只展示）"
    )
    pb = valuation.get("pb")
    pb_text = f"{pb:.2f} 倍" if pb is not None else "—"
    return (
        f"{valuation['code']} {valuation.get('name') or ''}（{pool}）："
        f"现价 {money(valuation.get('price'))} 元（{valuation.get('price_date') or '—'}）｜"
        f"每股净资产 {money(valuation.get('bvps'))} 元{report_date}｜"
        f"今天市净率 {pb_text}｜序列 {_sequence_text(valuation)}｜"
        f"{_percentile_text(valuation)}｜股息率 {dy_text}｜"
        f"结论 {_bank_report_conclusion(valuation)}｜临界 {critical}｜"
        f"{_reference_text(valuation)}"
    )


def bank_report_command(as_json: bool) -> int:
    """只读逐家结果：42 家各一行，平安银行单列在最上面；用当天行情，不写账本。"""
    from engine.valuation.bank import valuation_rows
    from engine.valuation.market import MarketContext

    rows = valuation_rows(MarketContext().quote_for)
    rows.sort(key=lambda item: (item["code"] != "000001", item["code"]))
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    price_dates = sorted({str(item.get("price_date") or "") for item in rows if item.get("price_date")})
    price_date = price_dates[-1] if price_dates else "日期未知"
    candidates = [item for item in rows if item.get("in_bank_pool")
                  and item.get("conclusion") == "candidate_buy_point"]
    sample = rows[0] if rows else {}
    status_text = "已批准" if _bank_policy_approved() else "待独立审查"
    lines = [
        f"{BANK_REPORT_TITLE}（{status_text}）：只读，不写账本",
        f"- 行情：腾讯财经（{price_date}，与 ./ask 同一行情来源）",
        f"- 政策：{_bank_report_policy_text(sample)}",
        f"- 银行池候选买点：{len(candidates)} 家"
        + (f"（{'、'.join(item['name'] for item in candidates)}）" if candidates else ""),
        f"- 列义：{BANK_REPORT_COLUMNS}",
        "",
    ]
    lines += [_bank_report_line(item) for item in rows]
    print("\n".join(lines))
    return 0


def _bank_policy_approved() -> bool:
    """银行政策文件是否已批准（报告标题与口径行共用，只改 status 即生效）。"""
    from engine.valuation.bank import POLICY as BANK_POLICY
    from engine.valuation.bank import load_policy as load_bank_policy

    policy = load_bank_policy(BANK_POLICY)
    return policy.get("status") == "approved" and policy.get("approved") is True


def _bank_report_policy_text(sample: dict) -> str:
    """报告顶部的一行口径：状态、r、g 与行情日（不再写板块现价/理论价中位数）。"""
    from engine.app.formatting import pct
    from engine.valuation.bank import POLICY as BANK_POLICY
    from engine.valuation.bank import load_policy as load_bank_policy

    policy = load_bank_policy(BANK_POLICY)
    status = "已批准" if _bank_policy_approved() else "待独立审查"
    return (
        f"{policy.get('policy_id')}（{status}）｜r {pct(sample.get('cost_of_equity'), 2)}｜"
        f"g {pct(sample.get('growth'), 2)}（只用于 PB-ROE 参考价）"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-network", action="store_true", help="不联网，只做本地信号与账本校验")
    parser.add_argument("--dry-run", action="store_true", help="不写账本与日志；年度重跑与扫描只列步骤")
    parser.add_argument("--check", action="store_true", help="只校验账本与定时任务完整性")
    parser.add_argument("--rebuild-chain-anchor", action="store_true",
                        help="校验账本后按当前账本重建链头锚点")
    parser.add_argument("--annual", action="store_true", help="年度重跑三池并追加账本")
    parser.add_argument("--rehearse", action="store_true", help="年度重跑预演：抓数据、临时快照、比较名单，不写账本")
    parser.add_argument("--scan", action="store_true", help="立即做一次红线扫描")
    parser.add_argument("--bank-cycle", action="store_true", help="抓一次银行周期表（最近 11 个年报）")
    parser.add_argument("--refresh-balance", metavar="YYYY-12-31",
                        help="只重抓该年报期资产负债表并生成新快照")
    parser.add_argument("--bank-report", action="store_true", help="只读：银行 v3.0 逐家结果")
    parser.add_argument("--equity-report", action="store_true", help="只读：个股 v2.0 逐家结果（221 家）")
    parser.add_argument("--review", action="store_true", help="A4 复盘：账本事件 + 三池对照，写 data/reviews/")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.rebuild_chain_anchor:
        return rebuild_chain_anchor_command(as_json=args.json)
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

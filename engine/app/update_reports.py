"""`update` 的只读报告：个股逐家结果与 A4 复盘；不写账本，联网只发生在复盘取数。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from engine.pools.progress import duration_text, progress

ROOT = Path(__file__).resolve().parents[2]


REVIEW_STEPS = [
    "[1/6] 读个股与银行正式结论账本，取「进入候选买点 / 进入回避」事件",
    "[2/6] 读三池账本，取每次年度重跑后的三池去重名单（等权对照组）",
    "[3/6] 联网取东方财富后复权日 K（fqt=2），逐只失败记原因",
    "[4/6] 联网取中证官网 H00922（主基准）、H00300 全收益指数日线",
    "[5/6] 按 1/3/5 年算回报、超额、跑赢比例与最差 5 笔（不足 1 年报「至今」）",
    "[6/6] 写 Markdown 到 data/reviews/review-YYYY-MM-DD.md",
]


EQUITY_REPORT_TITLE = "个股估值 v2.0 逐家结果（待独立审查）：只读，不写账本、不改结论"
EQUITY_REPORT_COLUMNS = (
    "代码 名称（池）：现价（行情日）｜评级｜正常经营利润｜可用现金｜起始回报｜增长起点｜"
    "盈利能力价值｜买点线｜合理价｜乐观｜临界｜结论（无法判断的原因）"
)


def equity_report_line(item: dict[str, Any]) -> str:
    """一家公司一行：代码、名称、池、评级、现价与行情日、四个输入、三档、买点线与结论。"""
    from engine.app.formatting import CONCLUSION_LABELS, POOL_LABELS, money, pct, scale
    from engine.app.plain import undetermined_reason

    record = item["record"]
    inputs = record.get("inputs") or {}
    conclusion = (record.get("trial_conclusion") or {}).get("conclusion") or "undetermined"
    values = record.get("values") or {}
    two_layer = record.get("two_layer") or {}
    pools = "、".join(POOL_LABELS.get(name, name) for name in item.get("pools") or []) or "池外"
    tail = CONCLUSION_LABELS.get(conclusion, "无法判断")
    if conclusion == "undetermined":
        tail = f"{tail}（{undetermined_reason(record)}）"
    critical = "；".join((record.get("critical") or {}).get("items") or []) or "—"
    roe_candidates = [value for value in (inputs.get("roe_5y"), inputs.get("roe_ttm")) if value is not None]
    return (
        f"{record['code']} {record.get('name') or ''}（{pools}）："
        f"现价 {money(record.get('price'))} 元（{record.get('price_as_of') or '—'}）"
        f"｜评级 {(record.get('grade') or {}).get('grade') or '—'}"
        f"｜正常经营利润 {scale(two_layer.get('normalized_nopat'))}"
        f"｜可用现金 {scale(inputs.get('available_cash'))}"
        f"｜起始回报 {pct(min(roe_candidates)) if roe_candidates else '—'}"
        f"｜增长起点 {pct(two_layer.get('growth_start'))}"
        f"｜盈利能力价值 {money(values.get('pessimistic'))}"
        f"｜买点线 {money(two_layer.get('buy_line'))}｜合理价 {money(values.get('base'))}"
        f"｜乐观 {money(values.get('optimistic'))}"
        f"｜临界 {critical}｜结论 {tail}"
    )


def equity_report_command(as_json: bool) -> int:
    """只读逐家结果：221 家各一行；不联网、不写账本、不改结论。"""
    from engine import clock
    from engine.monitor.pools import effective_sets
    from engine.valuation.equity import evaluate_equity
    from engine.valuation.macro import load_macro_series
    from engine.valuation.market import MACRO_PATH, POLICY_PATH, MarketContext
    from engine.valuation.policy import load_policy

    sets = effective_sets()
    codes = sorted((sets["quality"] | sets["income"]) - sets["bank"])
    market = MarketContext(use_live_quotes=True)
    policy = load_policy(POLICY_PATH)
    macro = load_macro_series(MACRO_PATH)
    rows: list[dict[str, Any]] = []
    for code in codes:
        quote = market.quote_for(code)
        pools = tuple(
            name for name in ("quality", "income", "bank") if code in sets.get(name, set())
        )
        result = evaluate_equity(
            code, batch=market.batch, policy=policy, macro=macro,
            analysis_date=clock.today(), price=quote.get("price"),
            price_date=quote.get("price_date"), use_live_quotes=market.use_live_quotes,
            pools=pools,
        )
        rows.append({"code": code, "name": result["name"], "pools": pools,
                     "record": result["record"]})
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    lines = [
        EQUITY_REPORT_TITLE,
        f"- 政策：{policy.policy_id}（{policy.approval_label}）｜分析日 {clock.today().isoformat()}"
        f"｜覆盖 {len(rows)} 家（两个池去重、非银行）",
        f"- 列义：{EQUITY_REPORT_COLUMNS}",
        "",
    ]
    lines += [equity_report_line(item) for item in rows]
    lines += undetermined_summary_lines(rows)
    print("\n".join(lines))
    return 0


def undetermined_summary_lines(rows: list[dict[str, Any]]) -> list[str]:
    """报告末尾的「无法判断原因汇总」：按原因归并计数，供核对条目五的剩余原因。"""
    from engine.app.plain import undetermined_reason

    counts: dict[str, int] = {}
    for item in rows:
        record = item["record"]
        conclusion = (record.get("trial_conclusion") or {}).get("conclusion") or "undetermined"
        if conclusion != "undetermined":
            continue
        reason = undetermined_reason(record)
        counts[reason] = counts.get(reason, 0) + 1
    total = sum(counts.values())
    lines = ["", f"无法判断原因汇总（{total} 家）："]
    for reason, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
        lines.append(f"- {count} 家：{reason}")
    return lines


def _exclusion_map(store) -> dict[str, list[dict[str, str]]]:
    """出池记录按代码汇总：只用于复盘时「出池的单独标注」。"""
    output: dict[str, list[dict[str, str]]] = {}
    for pool in ("quality", "income", "bank"):
        for row in store.exclusion_records(pool):
            code = str(row.get("code") or "").zfill(6)
            output.setdefault(code, []).append({
                "date": str(row.get("as_of") or row.get("date") or ""),
                "status": str(row.get("status") or ""),
            })
    return output


def _review_sources():
    """读结论账本、三池名单与出池记录：复盘的全部本地输入。"""
    from engine.ledger import paths as ledger_paths
    from engine.ledger.conclusions import ConclusionLedger
    from engine.monitor.ledger import MonitoringStore
    from engine.valuation.review import (
        approved_pool_ids, ledger_events, pool_cohorts, registry_names,
    )

    store = MonitoringStore(ledger_paths.ledger_dir())
    rows = ConclusionLedger(ledger_paths.read_path("equity-conclusions.jsonl")).load()
    names = registry_names(ROOT / "data/registry/cn_a_equities.json")
    events = ledger_events(rows, names=names)
    cohorts = pool_cohorts(store, policy_ids=approved_pool_ids(ROOT / "data" / "policies"))
    return rows, names, events, cohorts, _exclusion_map(store)


def _review_benchmarks(start: str, today, failures: dict[str, str]) -> dict:
    """联网取两个全收益指数；单个失败写原因，主基准失败由调用方判失败。"""
    from engine.data.market_history import fetch_index_closes
    from engine.valuation.review import (
        PRIMARY_BENCHMARK, SECONDARY_BENCHMARK, PriceSeries,
    )

    series: dict = {}
    for code in (PRIMARY_BENCHMARK, SECONDARY_BENCHMARK):
        try:
            series[code] = PriceSeries(
                fetch_index_closes(code, start=start, end=today.isoformat())
            )
        except Exception as exc:  # noqa: BLE001 - 单个基准失败写原因，不静默跳过
            failures[code] = f"{type(exc).__name__}: {exc}"
    return series


def review_command(*, dry_run: bool, as_json: bool) -> int:
    """A4 复盘：读账本事件与三池对照组，联网取价后算回报，写 Markdown 报告。

    `--dry-run` 只列步骤、不联网、不写文件；正式运行只读账本，不写任何结论账本。
    """
    from datetime import date

    from engine import clock
    from engine.data.market_history import fetch_codes
    from engine.valuation.review import (
        PRIMARY_BENCHMARK, SECONDARY_BENCHMARK, PriceSeries, build_review, render_markdown,
    )

    started = time.monotonic()
    today = clock.today()
    target = ROOT / "data" / "reviews" / f"review-{today.isoformat()}.md"
    progress("计划：读账本 → 取名单 → 抓个股日 K → 抓两个全收益指数 → 算回报 → 写报告（dry-run 不联网）")
    if dry_run:
        for line in REVIEW_STEPS:
            progress(line)
        progress(f"dry-run：未执行；报告将写到 {target}；总用时 {duration_text(time.monotonic() - started)}。")
        return 0
    rows, names, events, cohorts, exclusions = _review_sources()
    progress(f"[1/6] 结论账本：{len(rows)} 条记录，事件 {len(events)} 笔")
    for kind, label in (("candidate", "候选"), ("avoid", "回避")):
        progress(f"  {label}：{sum(1 for item in events if item['kind'] == kind)} 笔")
    progress(
        f"[2/6] 三池账本：{len(cohorts)} 个重跑日，去重 "
        f"{sum(len(item['codes']) for item in cohorts)} 家次"
    )
    start = min([item["date"] for item in events] + [item["date"] for item in cohorts])
    codes = sorted({item["code"] for item in events}.union(
        *(set(item["codes"]) for item in cohorts)
    ))
    progress(f"[3/6] 联网取后复权日 K：{len(codes)} 只（{start}–{today.isoformat()}）")
    raw, failures = fetch_codes(
        codes, start=date.fromisoformat(start), end=today, note=progress,
    )
    progress(f"个股日 K：成功 {len(raw)}，失败 {len(failures)}")
    progress(f"[4/6] 联网取中证全收益指数 {PRIMARY_BENCHMARK} / {SECONDARY_BENCHMARK}")
    index_series = _review_benchmarks(start, today, failures)
    if PRIMARY_BENCHMARK not in index_series:
        progress(f"主基准 {PRIMARY_BENCHMARK} 取数失败：{failures[PRIMARY_BENCHMARK]}")
        return 1
    as_of = max(series.last_date for series in index_series.values())
    progress(f"指数日线：{len(index_series)} 个，数据截至 {as_of}")
    progress("[5/6] 按 1/3/5 年算回报、超额、跑赢比例与最差 5 笔")
    report = build_review(
        events=events, cohorts=cohorts,
        series={code: PriceSeries(values) for code, values in raw.items()},
        benchmarks=index_series, exclusions=exclusions,
        conclusion_rows=rows, as_of=as_of, names=names,
        generated_at=today.isoformat(),
    )
    progress("[6/6] 写 Markdown 报告")
    text = render_markdown(report)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str) if as_json else text)
    progress(f"报告已写入 {target}；总用时 {duration_text(time.monotonic() - started)}。")
    if failures:
        print(f"取数有 {len(failures)} 项失败，报告已在「取数问题」列出。")
        return 1
    return 0


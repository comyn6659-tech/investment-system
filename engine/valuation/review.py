"""A4 复盘（写死版 2026-11-24）：从结论账本取事件、三池取等权对照组，算回报与超额。

规则：`设计文件/决策记录/A4-复盘指标.md`。本模块只算数、排 Markdown，不联网；
联网取数在 `engine.data.market_history`，由 `./update --review` 串起来。
"""

from __future__ import annotations

import json
from bisect import bisect_right
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

HORIZONS = (1, 3, 5)
HORIZON_DAYS = {1: 365, 3: 1095, 5: 1825}
RULE_BASELINE = "2026-11-24"
PRIMARY_BENCHMARK = "H00922"
SECONDARY_BENCHMARK = "H00300"
PRIMARY_LABEL = f"{PRIMARY_BENCHMARK} 中证红利全收益（主基准）"
SECONDARY_LABEL = f"{SECONDARY_BENCHMARK} 沪深300全收益（参考）"
MIN_EVENTS = 20
POOL_POLICY_FILES = {
    "quality": "quality-pool-v1.2.json",
    "income": "income-pool-v1.json",
    "bank": "bank-pool-v1.json",
}
WATCHED_CONCLUSIONS = (("candidate_buy_point", "进入候选买点"), ("avoid", "进入回避"))


class ReviewError(RuntimeError):
    """复盘输入缺失或不合法。"""


class PriceSeries:
    """按日期升序的收盘价序列；取「某日及之前最近一个交易日」的收盘价。"""

    def __init__(self, rows: Iterable[tuple[str, float]]) -> None:
        self.rows = tuple(sorted((str(day), float(close)) for day, close in rows))
        self.dates = [day for day, _close in self.rows]

    def last_close(self, day: str) -> tuple[str, float] | None:
        index = bisect_right(self.dates, day) - 1
        return self.rows[index] if index >= 0 else None

    @property
    def last_date(self) -> str:
        return self.rows[-1][0] if self.rows else ""


def registry_names(path: str | Path) -> dict[str, str]:
    """注册表里的代码 → 名称（只用已提交数据，不联网）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    columns = list(payload.get("columns") or [])
    code_index = columns.index("code") if "code" in columns else 0
    name_index = columns.index("name") if "name" in columns else 1
    return {
        str(row[code_index]).zfill(6): str(row[name_index]).replace(" ", "")
        for row in payload.get("rows") or []
        if len(row) > max(code_index, name_index)
    }


def _kind_group(row: Mapping[str, Any]) -> str:
    """银行与非银行分开统计：按账本记录的 policy_version 前缀区分。"""
    return "bank" if str(row.get("policy_version") or "").startswith("bank-") else "equity"


def ledger_events(
    rows: Iterable[Mapping[str, Any]], *, names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """正式结论「进入候选买点 / 进入回避」的事件；每次进入算一笔。"""
    ordered = sorted(
        enumerate(rows),
        key=lambda item: (str(item[1].get("analysis_date") or ""), item[0]),
    )
    previous: dict[str, str] = {}
    events: list[dict[str, Any]] = []
    for _seq, row in ordered:
        instrument = str(row.get("instrument_id") or row.get("code") or "")
        conclusion = str(row.get("conclusion") or "")
        before = previous.get(instrument)
        for target, label in WATCHED_CONCLUSIONS:
            if conclusion != target or before == target:
                continue
            events.append({
                "code": str(row.get("code") or "").zfill(6),
                "instrument_id": instrument,
                "name": (names or {}).get(str(row.get("code") or "").zfill(6), ""),
                "date": str(row.get("analysis_date") or ""),
                "kind": "candidate" if target == "candidate_buy_point" else "avoid",
                "label": label,
                "group": _kind_group(row),
                "grade": str(row.get("grade") or ""),
                "price": row.get("price"),
                "record_id": str(row.get("record_id") or ""),
                "previous_conclusion": before or "",
                "pre_rule": str(row.get("analysis_date") or "") < RULE_BASELINE,
            })
        previous[instrument] = conclusion
    return events


def _conclusion_series(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[tuple[str, str]]]:
    """每只标的按日期排序的结论序列，用来写「期间结论又变了」。"""
    series: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        code = str(row.get("code") or "").zfill(6)
        series.setdefault(code, []).append(
            (str(row.get("analysis_date") or ""), str(row.get("conclusion") or ""))
        )
    for values in series.values():
        values.sort()
    return series


def approved_pool_ids(policy_dir: str | Path) -> dict[str, str]:
    """读已批准池政策文件里的 policy_id，用来只认正式名单记录。"""
    ids: dict[str, str] = {}
    for pool, filename in POOL_POLICY_FILES.items():
        payload = json.loads((Path(policy_dir) / filename).read_text(encoding="utf-8"))
        if payload.get("status") != "approved" or payload.get("approved") is not True:
            raise ReviewError(f"池政策不是已批准状态：{filename}")
        ids[pool] = str(payload["policy_id"])
    return ids


def pool_cohorts(
    store: Any, *, policy_ids: Mapping[str, str],
) -> list[dict[str, Any]]:
    """每次年度重跑（已批准名单记录）的三池去重名单，作为等权对照组。"""
    by_date: dict[str, dict[str, set[str]]] = {}
    for pool, policy_id in policy_ids.items():
        for row in store.pool_records(pool):
            if row.get("policy_id") != policy_id:
                continue
            codes = row.get("pool_codes")
            day = str(row.get("as_of") or "")
            if not isinstance(codes, list) or not day:
                continue
            by_date.setdefault(day, {})[pool] = {str(code).zfill(6) for code in codes}
    cohorts: list[dict[str, Any]] = []
    for day in sorted(by_date):
        members = set().union(*by_date[day].values())
        cohorts.append({
            "date": day, "codes": sorted(members),
            "pools": {pool: len(codes) for pool, codes in sorted(by_date[day].items())},
        })
    return cohorts


def _horizon(
    series: PriceSeries, start_day: str, days: int, as_of: str,
) -> dict[str, Any]:
    """一笔持有：起点取事件日及之前最近收盘，终点取目标日及之前最近收盘。"""
    start = series.last_close(start_day)
    if start is None:
        return {"ok": False, "reason": f"事件日 {start_day} 之前没有行情"}
    target = (date.fromisoformat(start_day) + timedelta(days=days)).isoformat()
    end = series.last_close(min(target, as_of))
    if end is None:
        return {"ok": False, "reason": f"持有期终点 {target} 之前没有行情"}
    complete = target <= as_of
    gap = ""
    if end[0] < target and complete:
        gap = f"行情在 {end[0]} 后中断（停牌或退市），按最后收盘价计"
    return {
        "ok": True, "complete": complete, "target": target,
        "start_date": start[0], "start": start[1], "end_date": end[0], "end": end[1],
        "return": end[1] / start[1] - 1.0 if start[1] else None,
        "gap": gap,
    }


def _returns(
    stock: PriceSeries, benchmarks: Mapping[str, PriceSeries],
    start_day: str, as_of: str,
) -> dict[int, dict[str, Any]]:
    """同一笔在 1/3/5 年上的回报与两个基准的超额。"""
    output: dict[int, dict[str, Any]] = {}
    for horizon, days in HORIZON_DAYS.items():
        outcome = _horizon(stock, start_day, days, as_of)
        if outcome.get("ok"):
            outcome["excess"] = {}
            for code, series in benchmarks.items():
                base = _horizon(series, start_day, days, as_of)
                if base.get("ok") and base["return"] is not None and outcome["return"] is not None:
                    outcome["excess"][code] = outcome["return"] - base["return"]
        output[horizon] = outcome
    return output


def build_rows(
    events: Iterable[Mapping[str, Any]], cohorts: Iterable[Mapping[str, Any]],
    *, series: Mapping[str, PriceSeries], benchmarks: Mapping[str, PriceSeries], as_of: str,
    names: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """事件与对照组逐笔算回报；缺行情的公司记入 failed，不静默丢掉。"""
    rows: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
    for event in events:
        stock = series.get(event["code"])
        if stock is None:
            failed[event["code"]] = "没有取到后复权日 K"
            continue
        rows.append({
            **dict(event), "basis": "event",
            "horizons": _returns(stock, benchmarks, event["date"], as_of),
        })
    for cohort in cohorts:
        for code in cohort["codes"]:
            stock = series.get(code)
            if stock is None:
                failed[code] = "没有取到后复权日 K"
                continue
            rows.append({
                "code": code, "name": (names or {}).get(code, ""), "date": cohort["date"],
                "kind": "pool",
                "label": "全池对照（年度名单等权）", "group": "equity",
                "basis": "pool", "grade": "", "price": None, "pre_rule": False,
                "horizons": _returns(stock, benchmarks, cohort["date"], as_of),
            })
    return rows, failed


GROUPS = (
    ("candidate_equity", "候选组（个股）", "candidate", "equity", "event"),
    ("candidate_bank", "候选组（银行）", "candidate", "bank", "event"),
    ("candidate_all", "候选组（合计）", "candidate", None, "event"),
    ("avoid_equity", "回避组（个股）", "avoid", "equity", "event"),
    ("avoid_bank", "回避组（银行）", "avoid", "bank", "event"),
    ("avoid_all", "回避组（合计）", "avoid", None, "event"),
    ("pool", "全池组（三池去重，等权对照）", "pool", None, "pool"),
)


def _select(rows: Iterable[Mapping[str, Any]], kind: str, group: str | None) -> list[dict[str, Any]]:
    return [
        dict(row) for row in rows
        if row["kind"] == kind and (group is None or row["group"] == group)
    ]


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    return (
        ordered[middle] if len(ordered) % 2
        else (ordered[middle - 1] + ordered[middle]) / 2.0
    )


def horizon_stats(
    rows: list[dict[str, Any]], horizon: int, benchmark: str,
) -> dict[str, Any] | None:
    """一组在某个持有期上的中位数、跑赢比例与笔数；完整期优先，否则报「至今」。"""
    complete = [row for row in rows if (row["horizons"].get(horizon) or {}).get("complete")]
    basis_rows = complete or [row for row in rows if (row["horizons"].get(horizon) or {}).get("ok")]
    if not basis_rows:
        return None
    returns, excesses = [], []
    for row in basis_rows:
        outcome = row["horizons"][horizon]
        if outcome.get("return") is None:
            continue
        returns.append(outcome["return"])
        if benchmark in (outcome.get("excess") or {}):
            excesses.append(outcome["excess"][benchmark])
    if not returns:
        return None
    return {
        "horizon": horizon,
        "basis": f"{horizon} 年" if complete else "至今",
        "complete": bool(complete),
        "excluded": len(rows) - len(basis_rows),
        "count": len(returns),
        "median_return": _median(returns),
        "median_excess": _median(excesses),
        "win_ratio": (sum(1 for value in excesses if value > 0) / len(excesses)) if excesses else None,
    }


def _primary_horizon(rows: list[dict[str, Any]]) -> int:
    """最差 5 笔用哪个持有期：3 年优先（A4 的判断基准），其次 1 年，再次 5 年。"""
    for horizon in (3, 1, 5):
        if any((row["horizons"].get(horizon) or {}).get("complete") for row in rows):
            return horizon
    return 1


def _reason(
    row: Mapping[str, Any], outcome: Mapping[str, Any],
    exclusions: Mapping[str, list[dict[str, Any]]],
    conclusions: Mapping[str, list[tuple[str, str]]],
) -> str:
    """一笔的一句话原因：事件类型、等级、期间出池/改判、行情中断或规则写死前。"""
    parts = [str(row.get("label") or "事件")]
    if row.get("basis") == "pool":
        parts = ["全池对照组（年度名单等权持有）"]
    elif row.get("grade"):
        parts = [f"{row['label']}时等级 {row['grade']}"]
    if row.get("pre_rule"):
        parts.append("规则写死前的记录")
    for item in exclusions.get(row["code"], []):
        if str(row.get("date")) < str(item.get("date") or "") <= str(outcome.get("end_date") or ""):
            detail = str(item.get("status") or item.get("reason") or "出池")
            parts.append(f"期间出池（{detail}）")
            break
    for day, conclusion in conclusions.get(row["code"], []):
        normalized = "candidate" if conclusion == "candidate_buy_point" else conclusion
        if str(row.get("date")) < day <= str(outcome.get("end_date") or "") \
                and normalized != row.get("kind"):
            parts.append(f"期间结论变为 {conclusion}（{day}）")
            break
    if outcome.get("gap"):
        parts.append(str(outcome["gap"]))
    return "；".join(parts)


def _worst(
    rows: list[dict[str, Any]], *, exclusions: Mapping[str, list[dict[str, Any]]],
    conclusions: Mapping[str, list[tuple[str, str]]],
) -> tuple[int, list[dict[str, Any]]]:
    horizon = _primary_horizon(rows)
    picked = []
    for row in rows:
        outcome = row["horizons"].get(horizon) or {}
        if outcome.get("ok") and outcome.get("return") is not None:
            picked.append({
                "code": row["code"], "name": row.get("name") or "",
                "date": row["date"], "return": outcome["return"],
                "excess": (outcome.get("excess") or {}).get(PRIMARY_BENCHMARK),
                "basis": f"{horizon} 年" if outcome.get("complete") else "至今",
                "reason": _reason(row, outcome, exclusions, conclusions),
            })
    picked.sort(key=lambda item: item["return"])
    return horizon, picked[:5]


def build_review(
    *, events: Iterable[Mapping[str, Any]], cohorts: Iterable[Mapping[str, Any]],
    series: Mapping[str, PriceSeries], benchmarks: Mapping[str, PriceSeries],
    exclusions: Mapping[str, list[dict[str, Any]]],
    conclusion_rows: Iterable[Mapping[str, Any]], as_of: str,
    names: Mapping[str, str] | None = None, generated_at: str = "",
) -> dict[str, Any]:
    """一整套复盘数据：分组、各持有期统计、最差 5 笔与数据问题。"""
    rows, failed = build_rows(
        events, cohorts, series=series, benchmarks=benchmarks, as_of=as_of, names=names,
    )
    conclusions = _conclusion_series(conclusion_rows)
    groups = []
    for key, label, kind, group, basis in GROUPS:
        selected = _select(rows, kind, group)
        horizon_rows = {
            horizon: horizon_stats(selected, horizon, PRIMARY_BENCHMARK) for horizon in HORIZONS
        }
        horizon_rows_secondary = {
            horizon: horizon_stats(selected, horizon, SECONDARY_BENCHMARK) for horizon in HORIZONS
        }
        worst_horizon, worst = _worst(selected, exclusions=exclusions, conclusions=conclusions)
        groups.append({
            "key": key, "label": label, "kind": kind, "basis": basis,
            "count": len(selected), "stats": horizon_rows,
            "stats_secondary": horizon_rows_secondary,
            "worst_horizon": worst_horizon, "worst": worst,
        })
    return {
        "as_of": as_of, "generated_at": generated_at, "groups": groups, "failed": failed,
        "annotations": _annotations(rows, exclusions),
    }


def _annotations(
    rows: Iterable[Mapping[str, Any]], exclusions: Mapping[str, list[dict[str, Any]]],
) -> list[str]:
    """单列标注：规则写死前的事件、期间出池、行情中断。"""
    notes: list[str] = []
    before_rule = [row for row in rows if row.get("pre_rule")]
    if before_rule:
        buckets: dict[str, int] = {}
        for row in before_rule:
            label = "候选" if row.get("kind") == "candidate" else "回避"
            group = "银行" if row.get("group") == "bank" else "个股"
            buckets[f"{label}组（{group}）"] = buckets.get(f"{label}组（{group}）", 0) + 1
        detail = "、".join(f"{name} {count} 笔" for name, count in sorted(buckets.items()))
        notes.append(
            f"规则写死前（2026-11-24 之前）的记录共 {len(before_rule)} 笔：{detail}；"
            "按同样规则补算，最差 5 笔里逐笔注明"
        )
    for row in rows:
        name = row.get("name") or ""
        if row.get("code") in exclusions:
            notes.append(f"{row['code']} {name}：账本有出池记录，照样持有到期")
        gaps = [str(outcome["gap"]) for outcome in row["horizons"].values() if outcome.get("gap")]
        if gaps:
            notes.append(f"{row['code']} {name}：{gaps[0]}")
    return notes


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def _table_rows(stats: Mapping[int, dict[str, Any] | None]) -> list[dict[str, Any]]:
    """持有期表行：都还没满 1 年时只写一行「至今」，不把同一组数字重复三遍。"""
    rows = [stats[horizon] for horizon in HORIZONS if stats.get(horizon)]
    if any(row["complete"] for row in rows):
        return rows
    return rows[:1]


def _stats_line(stats: Mapping[str, Any]) -> str:
    basis = str(stats["basis"])
    if not stats["complete"]:
        basis = f"至今（不足 {stats['horizon']} 年，不下结论）"
    tail = f"；另有 {stats['excluded']} 笔不足该持有期，未计入" if stats["excluded"] else ""
    return (
        f"| {basis} | {stats['count']} | {_pct(stats['median_return'])} | "
        f"{_pct(stats['median_excess'])} | {_pct(stats['win_ratio'])}{tail} |"
    )


def _secondary_line(stats: Mapping[str, Any]) -> str:
    return (
        f"| {stats['basis']} | {stats['count']} | {_pct(stats['median_return'])} | "
        f"{_pct(stats['median_excess'])} | {_pct(stats['win_ratio'])} |"
    )


def _group_section(group: Mapping[str, Any]) -> list[str]:
    """一个组的事件笔数、两个基准的持有期表与最差 5 笔。"""
    lines = [f"## {group['label']}：{group['count']} 笔", ""]
    if group["count"] == 0:
        return lines + ["没有事件。", ""]
    if group["count"] < MIN_EVENTS:
        lines += [f"本组 {group['count']} 笔不足 {MIN_EVENTS} 笔：只报数字，不下结论。", ""]
    for benchmark, label, stats in (
        (PRIMARY_BENCHMARK, PRIMARY_LABEL, group["stats"]),
        (SECONDARY_BENCHMARK, SECONDARY_LABEL, group["stats_secondary"]),
    ):
        lines += [
            f"| 持有期 | 笔数 | 回报中位数 | 超额中位数（{label}） | 跑赢基准比例 |",
            "|---|---|---|---|---|",
        ]
        for item in _table_rows(stats):
            lines.append(_stats_line(item) if benchmark == PRIMARY_BENCHMARK
                         else _secondary_line(item))
        lines.append("")
    if group["worst"]:
        label = "至今" if not (group["stats"].get(group["worst_horizon"]) or {}).get("complete") \
            else f"{group['worst_horizon']} 年"
        lines.append(f"最差 5 笔（按 {label} 回报）：")
        lines += [
            f"- {item['code']} {item['name']}：{item['date']} 起，回报 {_pct(item['return'])}，"
            f"超额（主基准）{_pct(item['excess'])}；{item['reason']}"
            for item in group["worst"]
        ]
        lines.append("")
    return lines


def _comparison_lines(report: Mapping[str, Any]) -> list[str]:
    """候选组与全池组的超额中位数对照；没有完整持有期就如实说没有数据。"""
    candidate = next(group for group in report["groups"] if group["key"] == "candidate_all")
    pool = next(group for group in report["groups"] if group["key"] == "pool")
    lines: list[str] = []
    for horizon in HORIZONS:
        left = candidate["stats"].get(horizon)
        right = pool["stats"].get(horizon)
        if not left or not right or not left["complete"] or not right["complete"]:
            continue
        verdict = (
            "候选组超额中位数高于全池组"
            if (left["median_excess"] or 0) > (right["median_excess"] or 0)
            else "候选组超额中位数不高于全池组"
        )
        lines.append(
            f"- {horizon} 年：候选组 {_pct(left['median_excess'])} vs 全池组 "
            f"{_pct(right['median_excess'])}（{verdict}）"
        )
    return lines or ["- 还没有满 1 年的完整持有期，暂无可比数据。"]


def render_markdown(report: Mapping[str, Any]) -> str:
    """按 A4 第 3 节排 Markdown：每组事件笔数、中位数、跑赢比例与最差 5 笔。"""
    lines = [
        f"# 复盘报告（数据截至 {report['as_of']}）",
        "",
        f"生成日期：{report.get('generated_at') or report['as_of']}。",
        "规则依据：`设计文件/决策记录/A4-复盘指标.md`（写死版 2026-11-24，含文末补充说明）。"
        "主基准为 H00922 中证红利全收益；H00300 沪深300全收益照算，作参考。",
        "",
        "口径：事件日收盘起 1/3/5 年（自然日 365/1095/1825 天，落在非交易日取之前最近一个交易日）；"
        "个股用东方财富后复权日 K（fqt=2，含分红再投资）；不足 1 年的报「至今」并标「不下结论」。"
        "银行与非银行分开统计后合计一次；事件不足 20 笔的组只报数字，不下结论。",
        "",
    ]
    if report.get("failed"):
        lines += ["## 取数问题", ""]
        lines += [f"- {code}：{reason}" for code, reason in sorted(report["failed"].items())]
        lines.append("")
    for group in report["groups"]:
        lines += _group_section(group)
    lines += ["## 候选组与全池组对照（判断「买点」本身有没有用）", ""]
    lines += _comparison_lines(report)
    lines.append("")
    if report.get("annotations"):
        lines += ["## 单列标注", ""]
        lines += [f"- {note}" for note in report["annotations"]]
        lines.append("")
    lines += [
        "## 怎么读",
        "",
        "- 事件不足 20 笔的组只报数字，不下结论；1 年只当参考，判断「买点有没有用」以 3 年为准。",
        "- 合格的样子：候选组 3 年超额中位数 > 0（对主基准）且高于全池组；回避组 3 年超额中位数低于全池组。",
        "- 复盘结果只用来发现问题、提出新草案，不直接调参数；任何改动仍走「草案 → 影子运行 → 股东批准」。",
        "- 本报告只读账本与已提交数据，不写任何结论账本，不改任何正式结论。",
        "",
    ]
    return "\n".join(lines)


__all__ = [
    "GROUPS", "HORIZONS", "HORIZON_DAYS", "MIN_EVENTS", "PRIMARY_BENCHMARK",
    "RULE_BASELINE", "SECONDARY_BENCHMARK", "PriceSeries", "ReviewError",
    "approved_pool_ids", "build_review", "horizon_stats", "ledger_events",
    "pool_cohorts", "registry_names", "render_markdown",
]

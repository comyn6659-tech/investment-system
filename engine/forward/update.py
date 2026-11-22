"""前向记录更新命令：行情快照、候选 A 周度信号、官方当日估值、恒生科技月度估值。

设计约束：
- 每一步都只追加、重复跳过；同一日期/周/月份内容不同时报冲突，不覆盖；
- 单步失败不阻断其他步骤，结果如实记录；网络失败不抛出到调用方（除非全部失败）；
- 每次运行写一条只追加的运行日志 `data/ledger/update-log.jsonl`；
- 不自动安装定时任务；安装脚本在 `scripts/`，需股东手动执行。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from engine.forward import hstech, official, quotes, series

TZ = ZoneInfo("Asia/Singapore")
ROOT = Path(__file__).resolve().parent.parent.parent
LOG = ROOT / "data" / "ledger" / "update-log.jsonl"
SCHEMA_VERSION = "forward-update/1"

GAP_KIND_BY_STEP = {
    "official_series": "official_series",
    "signal_ledger": "signal_weekly",
    "quotes": "quotes",
    "official_valuations": "official_valuation",
    "hstech_monthly": "hstech_monthly",
}


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(TZ)


def _step(name: str, func: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        result = func()
        result.setdefault("status", "ok")
        return {"step": name, **result}
    except Exception as exc:  # noqa: BLE001 - 单步失败不阻断，如实记录
        return {
            "step": name,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def last_run() -> dict[str, Any]:
    """最近一次 update 的运行记录（只读已提交的只追加日志）。"""
    if not LOG.exists():
        return {}
    lines = [line for line in LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return {}
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def should_attempt(now: datetime | None = None) -> bool:
    """当天已成功更新过就不再重复联网；失败或未更新过则尝试。"""
    clock = _now(now)
    last = last_run()
    return not (
        last.get("status") == "ok"
        and str(last.get("run_at") or "").startswith(clock.date().isoformat())
    )


def scan_gaps(now: datetime | None = None) -> list[dict[str, Any]]:
    """只读扫描各前向数据的缺口；单项失败不阻断其他项。"""
    clock = _now(now)
    output: list[dict[str, Any]] = []
    scanners = (
        ("official_series", series.gaps),
        ("signal_weekly", series.signal_gaps),
        ("quotes", quotes.gaps),
        ("official_valuation", official.gaps),
        ("hstech_monthly", hstech.gaps),
    )
    for _kind, func in scanners:
        try:
            output.extend(func(now=clock) or [])
        except Exception:  # noqa: BLE001 - 状态扫描失败不让整次更新失败
            continue
    return output


def _attach_gap_counts(
    steps: list[dict[str, Any]],
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    for item in steps:
        kind = GAP_KIND_BY_STEP.get(str(item.get("step")))
        if kind is None:
            item.setdefault("gaps_found", 0)
            item.setdefault("gaps_filled", 0)
            item.setdefault("gaps_unfilled", 0)
            item.setdefault("unfilled", [])
            item["gap_summary"] = "发现缺口 0 个、补上 0 个、无法补 0 个"
            continue
        found_items = [gap for gap in before if gap.get("kind") == kind]
        after_items = [gap for gap in after if gap.get("kind") == kind]
        found = int(item.get("gaps_found", len(found_items)))
        unfilled = item.get("unfilled")
        if not isinstance(unfilled, list):
            unfilled = [
                {
                    "key": gap.get("key"),
                    "reason": item.get("error") or item.get("reason") or "本次未补上",
                }
                for gap in after_items
            ]
        filled = item.get("gaps_filled")
        if filled is None:
            filled = max(0, found - len(unfilled))
        item["gaps_found"] = found
        item["gaps_filled"] = int(filled)
        item["gaps_unfilled"] = len(unfilled)
        item["unfilled"] = unfilled
        reasons = "；".join(
            f"{gap.get('key')} {gap.get('reason')}" for gap in unfilled[:4] if gap.get("reason")
        )
        if len(unfilled) > 4:
            reasons += f"；另 {len(unfilled) - 4} 项"
        item["gap_summary"] = (
            f"发现缺口 {found} 个、补上 {int(filled)} 个、无法补 {len(unfilled)} 个"
            + (f"（{reasons}）" if reasons else "")
        )
    return steps


def run_monitoring(clock: datetime, *, dry_run: bool = False) -> list[dict[str, Any]]:
    """监测步骤：财报季更新 → 周度红线扫描 → 结论变化。

    只由完整每日更新调用；`./ask` 的轻量更新与 `--skip-network` 不跑。
    """
    from engine.ask.service import AskService
    from engine.monitoring import conclusions, earnings, scanner
    from engine.monitoring.pools import default_store

    store = default_store()
    service = AskService(allow_update=False, analysis_date=clock.date(), now=clock)
    return [
        _step(
            "earnings_update",
            lambda: earnings.run_due_earnings(store=store, now=clock, dry_run=dry_run),
        ),
        _step(
            "monitoring_scan",
            lambda: scanner.run_due(store=store, now=clock, dry_run=dry_run),
        ),
        _step(
            "conclusion_changes",
            lambda: conclusions.refresh_conclusions(
                service=service, store=store, now=clock, dry_run=dry_run
            ),
        ),
    ]


def run(
    *,
    now: datetime | None = None,
    skip_network: bool = False,
    dry_run: bool = False,
    light: bool = False,
) -> dict[str, Any]:
    """执行一次前向更新。

    light=True 供「每次提问前」使用：跳过耗时的官方长序列刷新，只做本地周度信号
    追加、行情、官方当日估值与恒生科技月度估值；完整刷新由每日定时任务执行。
    """
    clock = _now(now)
    before_gaps = scan_gaps(clock)
    steps = []
    if not light:
        steps.append(
            _step(
                "official_series",
                lambda: series.refresh_official_series(now=clock, skip_network=skip_network),
            )
        )
    steps.extend(
        [
            _step(
                "signal_ledger",
                lambda: series.refresh_signal_ledger(now=clock, skip_network=skip_network),
            ),
            _step("quotes", lambda: quotes.refresh(now=clock, skip_network=skip_network)),
            _step(
                "official_valuations",
                lambda: official.run(now=clock, skip_network=skip_network, dry_run=dry_run),
            ),
            _step(
                "hstech_monthly",
                lambda: hstech.run(now=clock, skip_network=skip_network, dry_run=dry_run),
            ),
        ]
    )
    if not light and not skip_network:
        steps.extend(run_monitoring(clock, dry_run=dry_run))
    after_gaps = scan_gaps(clock)
    steps = _attach_gap_counts(steps, before_gaps, after_gaps)
    failed = [item for item in steps if item["status"] == "failed"]
    conflicts = [item for item in steps if item["status"] == "conflict"]
    status = "ok" if not failed and not conflicts else ("failed" if failed else "conflict")
    remaining: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in steps:
        kind = GAP_KIND_BY_STEP.get(str(item.get("step")), str(item.get("step")))
        for gap in item.get("unfilled") or []:
            key = (kind, str(gap.get("key")))
            if key in seen:
                continue
            seen.add(key)
            remaining.append(
                {
                    "kind": kind,
                    "key": gap.get("key"),
                    "reason": gap.get("reason"),
                }
            )
    # 轻量更新会跳过官方长序列；本次没跑的类别也要把仍未补的缺口列出来。
    for gap in after_gaps:
        key = (str(gap.get("kind")), str(gap.get("key")))
        if key in seen:
            continue
        seen.add(key)
        remaining.append(
            {
                "kind": gap.get("kind"),
                "key": gap.get("key"),
                "reason": "尚未补上（见下一轮更新）",
            }
        )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "run_at": clock.isoformat(timespec="seconds"),
        "status": status,
        "dry_run": dry_run,
        "skip_network": skip_network,
        "light": light,
        "steps": steps,
        "gap_counts": {
            "found": len(before_gaps),
            "remaining": len(after_gaps),
        },
        "remaining_gaps": remaining,
    }
    if not dry_run:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")
    return payload


def summary_text(payload: dict[str, Any]) -> str:
    labels = {
        "official_series": "官方日频序列",
        "signal_ledger": "候选 A 周度信号",
        "quotes": "全市场行情",
        "official_valuations": "官方当日估值",
        "hstech_monthly": "恒生科技月度估值",
        "earnings_update": "财报季批量快照",
        "monitoring_scan": "红线周度扫描",
        "conclusion_changes": "结论变化",
    }
    lines = [f"前向更新：{payload['status']}（{payload['run_at']}）"]
    for item in payload["steps"]:
        label = labels.get(item["step"], item["step"])
        detail = item.get("reason") or item.get("error") or ""
        if item["step"] == "quotes" and item.get("price_date"):
            detail = f"价格日期 {item['price_date']}，{item.get('rows')} 行"
        if item["step"] == "official_valuations":
            detail = f"新写 {len(item.get('added') or [])} 条，跳过 {len(item.get('skipped') or [])} 条"
        if item["step"] == "hstech_monthly":
            detail = f"{item.get('status')} {item.get('date') or ''}".strip()
        if item["step"] == "signal_ledger":
            detail = f"新写 {item.get('added')} 条，跳过 {item.get('skipped')} 条"
        if item.get("gap_summary"):
            detail = item["gap_summary"] + (f"；{detail}" if detail else "")
        if item["step"] == "earnings_update":
            snaps = item.get("snapshots") or []
            detail = (
                "；".join(f"{snap.get('season')} → {snap.get('snapshot_id')}" for snap in snaps)
                or item.get("reason")
                or ""
            )
        if item["step"] == "monitoring_scan":
            counts = item.get("counts") or {}
            if counts:
                detail = (
                    f"覆盖 {counts.get('covered')}/{counts.get('members')}，"
                    f"命中 {counts.get('hit')}，未完成 {counts.get('incomplete')}"
                )
            else:
                detail = item.get("reason") or ""
        if item["step"] == "conclusion_changes":
            if item.get("changed") is not None:
                detail = f"检查 {item.get('checked')} 家，变化 {item.get('changed')} 家"
            else:
                detail = item.get("reason") or ""
        lines.append(f"- {label}：{item['status']} {detail}".rstrip())
    return "\n".join(lines)


__all__ = [
    "GAP_KIND_BY_STEP",
    "LOG",
    "SCHEMA_VERSION",
    "last_run",
    "run",
    "scan_gaps",
    "should_attempt",
    "summary_text",
]

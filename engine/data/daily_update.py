"""前向记录更新命令：行情快照与监测。

设计约束：
- 每一步都只追加、重复跳过；同一日期/周内容不同时报冲突，不覆盖；
- 单步失败不阻断其他步骤，结果如实记录；网络失败不抛出到调用方（除非全部失败）；
- 每次运行写一条只追加的运行日志 `data/ledger/update-log.jsonl`；
- 不自动安装定时任务；安装脚本在 `scripts/`，需股东手动执行。
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from engine.clock import now as clock_now
from engine.data import quotes

ROOT = Path(__file__).resolve().parent.parent.parent
LOG = ROOT / "data" / "ledger" / "update-log.jsonl"
SCHEMA_VERSION = "forward-update/1"

GAP_KIND_BY_STEP = {"quotes": "quotes"}
BANK_CYCLE_STEP = "bank_cycle"
BANK_HISTORY_STEP = "bank_history"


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
    clock = clock_now(default=now)
    last = last_run()
    return not (
        last.get("status") == "ok"
        and str(last.get("run_at") or "").startswith(clock.date().isoformat())
    )


def scan_gaps(now: datetime | None = None) -> list[dict[str, Any]]:
    """只读扫描各前向数据的缺口；单项失败不阻断其他项。"""
    clock = clock_now(default=now)
    output: list[dict[str, Any]] = []
    scanners = (("quotes", quotes.gaps),)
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


def _bank_cycle_step(clock: datetime, *, dry_run: bool) -> dict[str, Any]:
    """财报季应用了新报告期后，顺带补齐银行周期表（只追加新年份）。

    失败只记原因、状态记为 error，不把整次更新判为失败（与影子运行同口径）。
    """
    if dry_run:
        return {"step": BANK_CYCLE_STEP, "status": "skipped", "reason": "dry-run 不写周期表"}
    try:
        from engine.data.bank_cycle import update_credit_cycle

        return {"step": BANK_CYCLE_STEP, "status": "ok", **update_credit_cycle(now=clock)}
    except Exception as exc:  # noqa: BLE001 - 周期表出错不影响正式更新，如实记录原因
        return {
            "step": BANK_CYCLE_STEP,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


def _bank_history_step(clock: datetime, *, dry_run: bool) -> dict[str, Any]:
    """每月第一次运行：给银行追加一个月末市净率行（v3.0 修订 1）。"""
    try:
        from engine.monitor.bank_inputs import append_month_history

        return {
            "step": BANK_HISTORY_STEP, "status": "ok",
            **append_month_history(now=clock, dry_run=dry_run).to_dict(),
        }
    except Exception as exc:  # noqa: BLE001 - 序列追加失败不影响其他监测步骤，如实记录
        return {
            "step": BANK_HISTORY_STEP, "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_monitoring(clock: datetime, *, dry_run: bool = False) -> list[dict[str, Any]]:
    """监测步骤：银行月末序列 → 财报季更新 → 周度红线扫描 → 结论变化。

    只由完整每日更新调用；`./ask` 的轻量更新与 `--skip-network` 不跑。
    估值输入直接取 `engine/valuation`（市场取数、政策、宏观序列），不经问答层。
    财报季真正应用了新报告期时，再顺带补齐银行周期表（只追加新年份）。
    """
    from engine.ledger import paths as ledger_paths
    from engine.monitor import conclusions, earnings, scanner
    from engine.monitor.pools import default_store
    from engine.valuation.market import MarketContext

    store = default_store()
    market = MarketContext(use_live_quotes=True)
    report_banks = {member.code for member in scanner.pool_members() if "bank" in member.pools}
    bank_codes = store.effective_sets({"bank": report_banks})["bank"]
    earnings_step = _step(
        "earnings_update",
        lambda: earnings.run_due_earnings(store=store, now=clock, dry_run=dry_run),
    )
    steps = [
        _bank_history_step(clock, dry_run=dry_run),
        earnings_step,
        _step(
            "monitoring_scan",
            lambda: scanner.run_due(store=store, now=clock, dry_run=dry_run),
        ),
        _step(
            "conclusion_changes",
            lambda: conclusions.refresh_conclusions(
                market=market,
                analysis_date=clock.date(),
                ledger_path=ledger_paths.write_path("equity-conclusions.jsonl"),
                bank_codes=bank_codes,
                store=store,
                now=clock,
                dry_run=dry_run,
            ),
        ),
    ]
    if earnings_step.get("status") == "applied":
        steps.insert(1, _bank_cycle_step(clock, dry_run=dry_run))
    return steps


def _shares_step(
    clock: datetime, quotes_step: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    """除权当天重抓股本；行情没刷新或识别失败时如实跳过，不重抓。"""
    records = quotes_step.get("ex_rights_records") or []
    if quotes_step.get("status") == "failed":
        return {"step": "ex_rights_shares", "status": "skipped", "reason": "行情刷新失败，未识别除权"}
    if quotes_step.get("ex_rights_error"):
        return {
            "step": "ex_rights_shares", "status": "skipped",
            "reason": f"除权识别失败：{quotes_step['ex_rights_error']}",
        }

    def run() -> dict[str, Any]:
        from engine.monitor.shares_refresh import refresh_ex_rights_shares

        return refresh_ex_rights_shares(records, now=clock, dry_run=dry_run)

    return _step("ex_rights_shares", run)


def _run_steps(
    clock: datetime, *, skip_network: bool, dry_run: bool, light: bool
) -> list[dict[str, Any]]:
    """本次要跑的步骤：完整刷新含除权重抓股本与监测，轻量只做行情。"""
    quotes_step = _step(
        "quotes", lambda: quotes.refresh(now=clock, skip_network=skip_network),
    )
    steps = [quotes_step]
    if not light and not skip_network:
        steps.append(_shares_step(clock, quotes_step, dry_run=dry_run))
        steps.extend(run_monitoring(clock, dry_run=dry_run))
    return steps


def _overall_status(steps: list[dict[str, Any]]) -> str:
    """整次更新的状态：任一步失败即 failed，否则任一步冲突即 conflict。"""
    failed = [item for item in steps if item["status"] == "failed"]
    conflicts = [item for item in steps if item["status"] == "conflict"]
    return "ok" if not failed and not conflicts else ("failed" if failed else "conflict")


def _remaining_gaps(
    steps: list[dict[str, Any]], after_gaps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """仍未补上的缺口：先收各步骤自报的，再补本次未跑类别的缺口。"""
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
    # 本次没跑的类别（例如轻量更新跳过监测）也要把仍未补的缺口列出来。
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
    return remaining


def run(
    *,
    now: datetime | None = None,
    skip_network: bool = False,
    dry_run: bool = False,
    light: bool = False,
    commit_data: bool = True,
) -> dict[str, Any]:
    """执行一次前向更新。

    light=True 供「每次提问前」使用：跳过耗时的监测，只做行情；
    完整刷新由每日定时任务执行，成功后把 data/ 的改动本地提交一次。
    """
    clock = clock_now(default=now)
    before_gaps = scan_gaps(clock)
    steps = _run_steps(clock, skip_network=skip_network, dry_run=dry_run, light=light)
    after_gaps = scan_gaps(clock)
    steps = _attach_gap_counts(steps, before_gaps, after_gaps)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "run_at": clock.isoformat(timespec="seconds"),
        "status": _overall_status(steps),
        "dry_run": dry_run,
        "skip_network": skip_network,
        "light": light,
        "steps": steps,
        "gap_counts": {
            "found": len(before_gaps),
            "remaining": len(after_gaps),
        },
        "remaining_gaps": _remaining_gaps(steps, after_gaps),
    }
    if not dry_run:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")
        if commit_data and not light and not skip_network and payload["status"] == "ok":
            payload["data_commit"] = commit_daily_data(clock)
    return payload


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=120)


def commit_daily_data(clock: datetime) -> dict[str, Any]:
    """每日更新成功后把 data/ 的改动做一次本地 git 提交。

    只 add/commit `data/`，不碰其他路径、不推送；git 出错只返回原因，不影响更新结果。
    """
    try:
        changed = _git("status", "--porcelain", "--", "data")
        if changed.returncode != 0:
            return {"status": "failed", "reason": changed.stderr.strip() or "git status 失败"}
        if not changed.stdout.strip():
            return {"status": "skipped", "reason": "data/ 没有改动"}
        staged = _git("add", "--", "data")
        if staged.returncode != 0:
            return {"status": "failed", "reason": staged.stderr.strip() or "git add 失败"}
        message = f"每日数据 {clock.date().isoformat()}"
        committed = _git("commit", "-m", message, "--", "data")
        if committed.returncode != 0:
            return {"status": "failed", "reason": committed.stderr.strip() or committed.stdout.strip()}
        return {"status": "committed", "message": message}
    except Exception as exc:  # noqa: BLE001 - 入账失败只记原因，不影响更新
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}


def _step_detail(item: dict[str, Any]) -> str:
    """单步摘要：每类步骤只写验收方要看的那几项（空值写原因）。"""
    detail = item.get("reason") or item.get("error") or ""
    if item["step"] == "quotes" and item.get("price_date"):
        detail = f"价格日期 {item['price_date']}，{item.get('rows')} 行"
        if item.get("ex_rights_error"):
            detail += f"；除权识别失败：{item['ex_rights_error']}"
        elif item.get("ex_rights_detected"):
            detail += f"；识别除权 {item['ex_rights_detected']} 笔"
    if item.get("gap_summary"):
        detail = item["gap_summary"] + (f"；{detail}" if detail else "")
    if item["step"] == "ex_rights_shares" and item["status"] != "skipped":
        if item["status"] == "failed":
            detail = item.get("error") or ""
        else:
            detail = f"重抓 {len(item.get('codes') or [])} 家：" + "、".join(item.get("codes") or [])
            if item.get("bank_codes"):
                detail += f"（银行输入表 {len(item['bank_codes'])} 家）"
            if item.get("failures"):
                detail += "；取不到：" + "；".join(
                    f"{entry.get('code') or '银行输入表'} {entry.get('reason')}"
                    for entry in item["failures"][:3]
                )
            if item.get("updated") == 0 and item.get("codes"):
                detail += "（重复识别，未再追加）"
    if item["step"] == "earnings_update":
        snaps = item.get("snapshots") or []
        detail = (
            "；".join(f"{snap.get('season')} → {snap.get('snapshot_id')}" for snap in snaps)
            or item.get("reason")
            or ""
        )
        if item["status"] == "failed":
            detail = "；".join(str(text) for text in item.get("errors") or []) or detail
    if item["step"] == "monitoring_scan":
        counts = item.get("counts") or {}
        detail = (
            f"覆盖 {counts.get('covered')}/{counts.get('members')}，"
            f"命中 {counts.get('hit')}，未完成 {counts.get('incomplete')}"
            if counts else item.get("reason") or ""
        )
    if item["step"] == "conclusion_changes":
        if item.get("status") == "failed":
            errors = item.get("errors") or []
            write_errors = [
                str(entry.get("error")) for entry in errors
                if "账本写入失败" in str(entry.get("error"))
            ]
            detail = (
                f"账本写入失败 {len(write_errors)} 家：" + "；".join(write_errors[:3])
                if write_errors else "；".join(str(entry.get("error")) for entry in errors[:3])
            )
        elif item.get("changed") is not None:
            detail = f"复核 {item.get('checked')} 家，变化 {item.get('changed')} 家"
            starting = item.get("starting") or {}
            written = sum(int((starting.get(kind) or {}).get("written") or 0)
                          for kind in ("equity", "bank"))
            if written:
                detail += f"，规则切换起点记录 {written} 条"
        else:
            detail = item.get("reason") or ""
    if item["step"] == BANK_HISTORY_STEP:
        detail = (
            f"{item.get('month')} 追加 {item.get('rows_written', 0)} 行，"
            f"缺收盘价 {item.get('rows_without_price', 0)} 行"
            if item["status"] == "ok" else item.get("error") or ""
        )
    if item["step"] == BANK_CYCLE_STEP:
        detail = (
            f"新增 {item.get('rows_added', 0)} 行，表内 {item.get('rows_total', 0)} 行"
            if item["status"] == "ok" else item.get("error") or item.get("reason") or ""
        )
        if item.get("failures"):
            detail += f"；{len(item['failures'])} 家取数失败"
    return detail


def summary_text(payload: dict[str, Any]) -> str:
    labels = {
        "quotes": "全市场行情",
        "ex_rights_shares": "除权重抓股本",
        "earnings_update": "财报季批量快照",
        "monitoring_scan": "红线周度扫描",
        "conclusion_changes": "结论变化",
        BANK_HISTORY_STEP: "银行月末序列",
        BANK_CYCLE_STEP: "银行周期数据",
    }
    lines = [f"前向更新：{payload['status']}（{payload['run_at']}）"]
    for item in payload["steps"]:
        label = labels.get(item["step"], item["step"])
        lines.append(f"- {label}：{item['status']} {_step_detail(item)}".rstrip())
    commit = payload.get("data_commit")
    if commit:
        detail = commit.get("message") or commit.get("reason") or ""
        lines.append(f"- 每日数据入账：{commit['status']} {detail}".rstrip())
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

"""规则切换与每日复核：起点记录、当前覆盖对象与结论变化。

- 规则切换：某类规则（个股 / 银行）的当前版本已批准、账本里还没有这个版本的任何记录时，
  给当天全部覆盖对象（个股：好公司池＋收息池里非银行的全部；银行：银行池全部）各写一条
  起点记录，无法判断的写 `record_type=start`。
- 之后每天复核当前全部覆盖对象（不是「账本里有过的」）：结论变了、或规则版本与该公司上一条
  记录不同就写；改判成无法判断的公司照样留在复核范围里，恢复后照写。
- 单家失败不阻断其他家；账本链校验由 `ConclusionLedger.append` 在写入前做。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Collection, Mapping

from engine.clock import now as clock_now
from engine.ledger import trace as policy_trace
from engine.ledger.conclusions import ConclusionLedger, FORMAL_CONCLUSIONS
from engine.ledger.records import (
    BANK_FORMAL_PAUSED_REASON, bank_formal_enabled, record_bank, record_equity, start_record,
)
from engine.monitor.ledger import MonitoringStore
from engine.monitor.notify import NotifyResult, notify
from engine.monitor.pools import effective_sets
from engine.valuation.bank import POLICY as BANK_VALUATION_POLICY
from engine.valuation.bank import load_policy as load_bank_policy
from engine.valuation.bank import valuation_for as bank_valuation_for
from engine.valuation.bank_ledger import ledger_record as bank_ledger_record
from engine.valuation.conclusion import build_formal_record, build_start_record
from engine.valuation.equity import evaluate_equity
from engine.valuation.macro import load_macro_series
from engine.valuation.market import MACRO_PATH, POLICY_PATH, MarketContext
from engine.valuation.policy import load_policy as load_equity_policy

LABELS = {
    "candidate_buy_point": "候选买点",
    "wait": "等待",
    "avoid": "回避",
    "undetermined": "无法判断",
}
EQUITY_SKIP_REASON = "个股规则待独立审查（v2.0）：不重跑、不写正式账本"


def _label(value: str | None) -> str:
    return LABELS.get(str(value or ""), str(value or "—"))


def latest_records(ledger_path: Path) -> dict[str, dict[str, Any]]:
    """每家标的的最新一条记录（任何类型），键是 6 位代码。"""
    latest: dict[str, dict[str, Any]] = {}
    for record in ConclusionLedger(ledger_path).load():
        code = str(record.get("code") or "").zfill(6)
        if code:
            latest[code] = record
    return latest


def covered_objects(
    store: MonitoringStore, bank_codes: Collection[str] = (),
) -> dict[str, set[str]]:
    """当前覆盖对象：个股（两个池去重、非银行）与银行池全部。"""
    pools = effective_sets(store=store)
    bank = set(bank_codes or pools.get("bank") or ())
    equity = ((pools.get("quality") or set()) | (pools.get("income") or set())) - bank
    return {"equity": equity, "bank": bank}


def _has_version(rows: list[dict[str, Any]], policy_version: str) -> bool:
    return any(str(row.get("policy_version")) == policy_version for row in rows)


def _evaluate_stock(
    code: str, *, market: MarketContext, policy: Any, macro: Mapping[str, Any],
    analysis_date: date, pool_sets: Mapping[str, set[str]],
) -> dict[str, Any]:
    quote = market.quote_for(code)
    return evaluate_equity(
        code,
        batch=market.batch,
        policy=policy,
        macro=macro,
        analysis_date=analysis_date,
        price=quote.get("price"),
        price_date=quote.get("price_date"),
        use_live_quotes=market.use_live_quotes,
        pools=tuple(
            name for name in ("quality", "income", "bank")
            if code in (pool_sets.get(name) or set())
        ),
    )


def _stock_conclusion(result: Mapping[str, Any]) -> str:
    return str((result.get("block") or {}).get("conclusion") or "undetermined")


def _write_stock(
    code: str, result: dict[str, Any], previous: dict[str, Any] | None, *,
    policy: Any, analysis_date: date, ledger_path: Path,
) -> dict[str, Any] | None:
    """写一条个股记录；返回写入结果，没写返回 None。"""
    new = _stock_conclusion(result)
    if new in FORMAL_CONCLUSIONS:
        outcome = record_equity(
            result["record"], ledger_path=ledger_path, policy=policy,
            analysis_date=analysis_date.isoformat(),
        )
        return outcome if outcome.get("status") in ("added", "reversal", "error", "conflict") else None
    if previous is None:
        record = build_start_record(
            result["record"], policy=policy, analysis_date=analysis_date.isoformat(),
        )
        ConclusionLedger(ledger_path).append([record])
        return {"type": "start", "status": "added", "record_id": record.record_id}
    if previous.get("conclusion") in FORMAL_CONCLUSIONS:
        outcome = record_equity(
            result["record"], ledger_path=ledger_path, policy=policy,
            analysis_date=analysis_date.isoformat(),
        )
        return outcome if outcome.get("status") in ("reversal", "error", "conflict") else None
    return None


def _write_bank(
    valuation: dict[str, Any], previous: dict[str, Any] | None, *, market: MarketContext,
    policy: dict[str, Any], policy_digest: str, analysis_date: date, ledger_path: Path,
) -> dict[str, Any] | None:
    """写一条银行记录；返回写入结果，没写返回 None。"""
    new = str(valuation.get("conclusion") or "undetermined")
    trace = policy_trace.bank_trace(
        policy_path=BANK_VALUATION_POLICY,
        price_date=str(valuation.get("price_date") or ""),
        use_live_quotes=market.use_live_quotes,
    )
    if new in FORMAL_CONCLUSIONS:
        outcome = record_bank(
            valuation, ledger_path=ledger_path, analysis_date=analysis_date.isoformat(),
            policy=policy, policy_digest=policy_digest, trace=trace,
        )
        return outcome if outcome.get("status") in ("added", "reversal", "error", "conflict") else None
    if previous is None:
        record = start_record(
            valuation, analysis_date=analysis_date.isoformat(),
            policy_version=str(policy["policy_id"]), policy_digest=policy_digest,
        )
        ConclusionLedger(ledger_path).append([record])
        return {"type": "start", "status": "added", "record_id": record.record_id}
    if previous.get("conclusion") in FORMAL_CONCLUSIONS:
        outcome = record_bank(
            valuation, ledger_path=ledger_path, analysis_date=analysis_date.isoformat(),
            policy=policy, policy_digest=policy_digest, trace=trace,
        )
        return outcome if outcome.get("status") in ("reversal", "error", "conflict") else None
    return None


def _bank_valuation(code: str, market: MarketContext, analysis_date: date) -> dict[str, Any] | None:
    quote = market.quote_for(code)
    return bank_valuation_for(
        code, price=quote.get("price"), price_date=quote.get("price_date"),
        analysis_date=analysis_date,
    )


def _start_batch(
    *, kind: str, codes: set[str], market: MarketContext, equity_policy: Any,
    bank_policy: dict[str, Any], bank_policy_digest: str, macro: Mapping[str, Any],
    analysis_date: date, pool_sets: Mapping[str, set[str]], previous: Mapping[str, dict[str, Any]],
    ledger_path: Path, dry_run: bool,
) -> tuple[list[dict[str, Any]], list[str], dict[str, int]]:
    """写一类规则的起点记录；返回（相对旧记录的结论变化、错误、计数）。"""
    records = []
    baseline_candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    for code in sorted(codes):
        try:
            if kind == "bank":
                valuation = _bank_valuation(code, market, analysis_date)
                if valuation is None:
                    errors.append(f"{code}: 没有银行估值输入")
                    continue
                new = str(valuation.get("conclusion") or "undetermined")
                if new in FORMAL_CONCLUSIONS:
                    trace = policy_trace.bank_trace(
                        policy_path=BANK_VALUATION_POLICY,
                        price_date=str(valuation.get("price_date") or ""),
                        use_live_quotes=market.use_live_quotes,
                    )
                    records.append(bank_ledger_record(
                        valuation, analysis_date=analysis_date.isoformat(),
                        policy_version=str(bank_policy["policy_id"]),
                        policy_digest=bank_policy_digest, trace=trace,
                    ))
                else:
                    records.append(start_record(
                        valuation, analysis_date=analysis_date.isoformat(),
                        policy_version=str(bank_policy["policy_id"]),
                        policy_digest=bank_policy_digest,
                    ))
                name = str(valuation.get("name") or "")
            else:
                result = _evaluate_stock(
                    code, market=market, policy=equity_policy, macro=macro,
                    analysis_date=analysis_date, pool_sets=pool_sets,
                )
                new = _stock_conclusion(result)
                formal = build_formal_record(
                    result["record"], policy=equity_policy,
                    analysis_date=analysis_date.isoformat(),
                )
                records.append(formal or build_start_record(
                    result["record"], policy=equity_policy,
                    analysis_date=analysis_date.isoformat(),
                ))
                name = str(result.get("name") or "")
        except Exception as exc:  # noqa: BLE001 - 单家失败不阻断起点批次
            errors.append(f"{code}: {type(exc).__name__}: {exc}")
            continue
        old = (previous.get(code) or {}).get("conclusion")
        if old and old != new:
            baseline_candidates.append({"code": code, "name": name, "old": str(old),
                                        "new": new, "baseline": True})
    counts = {"objects": len(codes), "written": 0, "undetermined": 0}
    counts["undetermined"] = sum(1 for record in records if record.conclusion == "undetermined")
    baseline: list[dict[str, Any]] = []
    if records:
        if dry_run:
            counts["written"] = len(records)
            baseline = baseline_candidates
        else:
            problem = _append_records(records, ledger_path)
            if problem:
                errors.append(f"账本写入失败（{kind} 起点记录）：{problem}")
            else:
                counts["written"] = len(records)
                baseline = baseline_candidates
    return baseline, errors, counts


def _append_records(records: list[Any], ledger_path: Path) -> str | None:
    """写一批记录；成功返回 None，失败返回原因（调用方写进结果）。"""
    try:
        ConclusionLedger(ledger_path).append(records)
    except Exception as exc:  # noqa: BLE001 - 失败原因要带回调用方，不静默跳过
        return f"{type(exc).__name__}: {exc}"
    return None


def _change_entry(item: dict[str, Any], *, today: str) -> dict[str, Any]:
    detail = f"{_label(item['old'])} → {_label(item['new'])}"
    outcome = item.get("outcome") or {}
    if outcome.get("status") == "reversal":
        detail = f"{_label(item['old'])} → 无法判断（改判）"
    return {
        "date": today,
        "type": "结论变化",
        "code": item["code"],
        "name": str(item.get("name") or ""),
        "detail": detail,
        "evidence": {
            "old": item["old"],
            "new": item["new"],
            "outcome": outcome,
            "baseline": bool(item.get("baseline")),
            "policy": "equity-policy-v2.0 / bank-valuation-v3.0",
        },
    }


def _entry_and_notifications(
    changes: list[dict[str, Any]], notifier: Callable[[str, str], Any] | None, clock: Any,
) -> tuple[list[dict[str, Any]], list[NotifyResult]]:
    """把结论变化折成变动记录；规则切换的起点变化只记账，不逐家发通知。"""
    entries: list[dict[str, Any]] = []
    notifications: list[NotifyResult] = []
    for item in changes:
        entries.append(_change_entry(item, today=clock.date().isoformat()))
        if item.get("baseline"):
            continue
        if "candidate_buy_point" in (item["old"], item["new"]) and item["old"] != item["new"]:
            call = notifier if notifier is not None else notify
            try:
                notifications.append(
                    call(
                        "结论变化",
                        f"{item['code']} {item.get('name') or ''}：{_label(item['old'])} → "
                        f"{_label(item['new'])}",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 通知失败如实记录
                notifications.append(
                    NotifyResult(status="failed", error=f"{type(exc).__name__}: {exc}")
                )
    return entries, notifications


def _run_start_batches(
    *, rows: list[dict[str, Any]], previous: dict[str, dict[str, Any]], coverage: dict[str, set[str]],
    market: MarketContext, equity_policy: Any, equity_formal: bool, bank_policy: dict[str, Any],
    bank_policy_digest: str, bank_formal: bool, macro: Mapping[str, Any], analysis_date: date,
    pool_sets: Mapping[str, set[str]], ledger_path: Path, dry_run: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]]]:
    """规则切换当天给两类规则各写一批起点记录；返回（变化、错误、计数）。"""
    baseline: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    starting: dict[str, dict[str, int]] = {
        "equity": {"objects": 0, "written": 0, "undetermined": 0},
        "bank": {"objects": 0, "written": 0, "undetermined": 0},
    }
    for kind, approved, version in (
        ("equity", equity_formal, equity_policy.policy_id if equity_formal else ""),
        ("bank", bank_formal, str(bank_policy.get("policy_id") or "") if bank_formal else ""),
    ):
        if not approved or _has_version(rows, version):
            continue
        changes, batch_errors, counts = _start_batch(
            kind=kind, codes=coverage[kind], market=market, equity_policy=equity_policy,
            bank_policy=bank_policy, bank_policy_digest=bank_policy_digest, macro=macro,
            analysis_date=analysis_date, pool_sets=pool_sets, previous=previous,
            ledger_path=ledger_path, dry_run=dry_run,
        )
        baseline += changes
        errors += [{"code": "", "error": item} for item in batch_errors]
        starting[kind] = counts
        if not dry_run and counts["written"]:
            previous = latest_records(ledger_path)
    return baseline, errors, starting


def _recheck_one(
    kind: str, code: str, old_record: dict[str, Any] | None, *, market: MarketContext,
    equity_policy: Any, bank_policy: dict[str, Any], bank_policy_digest: str,
    macro: Mapping[str, Any], analysis_date: date, pool_sets: Mapping[str, set[str]],
    ledger_path: Path, dry_run: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """重跑一家并写记录；返回（变化项或 None, 错误原因或 None）。"""
    if kind == "bank":
        valuation = _bank_valuation(code, market, analysis_date)
        if valuation is None:
            return None, "没有银行估值输入"
        new = str(valuation.get("conclusion") or "undetermined")
        name = str(valuation.get("name") or "")
        version = str(bank_policy["policy_id"])
        write = lambda: _write_bank(  # noqa: E731 - 两种规则共用下面的判断
            valuation, old_record, market=market, policy=bank_policy,
            policy_digest=bank_policy_digest, analysis_date=analysis_date,
            ledger_path=ledger_path,
        )
    else:
        result = _evaluate_stock(
            code, market=market, policy=equity_policy, macro=macro,
            analysis_date=analysis_date, pool_sets=pool_sets,
        )
        new = _stock_conclusion(result)
        name = str(result.get("name") or "")
        version = equity_policy.policy_id
        write = lambda: _write_stock(  # noqa: E731
            code, result, old_record, policy=equity_policy,
            analysis_date=analysis_date, ledger_path=ledger_path,
        )
    old = str(old_record.get("conclusion") or "") if old_record else None
    if old_record is not None and old == new \
            and str(old_record.get("policy_version")) == version:
        return None, None
    if dry_run:
        outcome: dict[str, Any] | None = {"type": "dry_run", "status": "dry_run"}
    else:
        try:
            outcome = write()
        except Exception as exc:  # noqa: BLE001 - 单家写账本失败不阻断其他家
            return None, f"账本写入失败：{type(exc).__name__}: {exc}"
    if outcome is not None and outcome.get("status") in ("error", "conflict"):
        return None, f"账本写入失败：{outcome.get('detail') or outcome}"
    if outcome is None or (old is not None and old == new):
        return None, None
    if old is None:
        return {"code": code, "name": name, "old": "", "new": new, "baseline": True}, None
    return {"code": code, "name": name, "old": old, "new": new, "outcome": outcome}, None


def _recheck_all(
    *, coverage: dict[str, set[str]], previous: dict[str, dict[str, Any]], market: MarketContext,
    equity_policy: Any, equity_formal: bool, bank_policy: dict[str, Any],
    bank_policy_digest: str, bank_formal: bool, macro: Mapping[str, Any], analysis_date: date,
    pool_sets: Mapping[str, set[str]], ledger_path: Path, dry_run: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int, list[str], list[str]]:
    """复核当前全部覆盖对象；返回（变化、起点变化、错误、复核家数、跳过的个股、跳过的银行）。"""
    changes: list[dict[str, Any]] = []
    baseline: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    checked = 0
    skipped_equity = sorted(coverage["equity"]) if not equity_formal else []
    skipped_banks = sorted(coverage["bank"]) if not bank_formal else []
    for kind, approved in (("equity", equity_formal), ("bank", bank_formal)):
        if not approved:
            continue
        for code in sorted(coverage[kind]):
            checked += 1
            item, error = _recheck_one(
                kind, code, previous.get(code), market=market, equity_policy=equity_policy,
                bank_policy=bank_policy, bank_policy_digest=bank_policy_digest, macro=macro,
                analysis_date=analysis_date, pool_sets=pool_sets, ledger_path=ledger_path,
                dry_run=dry_run,
            )
            if error:
                errors.append({"code": code, "error": error})
                continue
            if item is None:
                continue
            if item.get("baseline"):
                baseline.append(item)
            else:
                changes.append(item)
            if not dry_run:
                previous = latest_records(ledger_path)
    return changes, baseline, errors, checked, skipped_equity, skipped_banks


def refresh_conclusions(
    *,
    market: MarketContext,
    analysis_date: date,
    ledger_path: Path,
    bank_codes: Collection[str] = (),
    store: MonitoringStore | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    notifier: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """规则切换写起点记录；之后每天复核当前全部覆盖对象，结论变或规则版本变才写。

    规则文件未批准时对应标的跳过（不写正式账本）；政策与宏观序列固定读仓库文件。
    """
    clock = clock_now(default=now)
    ledger_path = Path(ledger_path)
    rows = ConclusionLedger(ledger_path).load()
    previous = latest_records(ledger_path)
    equity_policy = load_equity_policy(POLICY_PATH)
    equity_formal = equity_policy.status == "approved" and equity_policy.approved
    bank_policy = load_bank_policy(BANK_VALUATION_POLICY)
    bank_policy_digest = policy_trace.file_sha256(BANK_VALUATION_POLICY)
    bank_formal = bank_formal_enabled(bank_policy)
    pool_sets = effective_sets(store=store)
    coverage = covered_objects(store, bank_codes)
    macro = load_macro_series(MACRO_PATH)

    baseline, errors, starting = _run_start_batches(
        rows=rows, previous=previous, coverage=coverage, market=market,
        equity_policy=equity_policy, equity_formal=equity_formal, bank_policy=bank_policy,
        bank_policy_digest=bank_policy_digest, bank_formal=bank_formal, macro=macro,
        analysis_date=analysis_date, pool_sets=pool_sets, ledger_path=ledger_path,
        dry_run=dry_run,
    )
    if not dry_run and any(item["written"] for item in starting.values()):
        previous = latest_records(ledger_path)
    changes, recheck_baseline, recheck_errors, checked, skipped_equity, skipped_banks = _recheck_all(
        coverage=coverage, previous=previous, market=market, equity_policy=equity_policy,
        equity_formal=equity_formal, bank_policy=bank_policy,
        bank_policy_digest=bank_policy_digest, bank_formal=bank_formal, macro=macro,
        analysis_date=analysis_date, pool_sets=pool_sets, ledger_path=ledger_path,
        dry_run=dry_run,
    )
    baseline += recheck_baseline
    errors += recheck_errors
    entries, notifications = _entry_and_notifications([*baseline, *changes], notifier, clock)
    added_changes: list[str] = []
    if entries and not dry_run:
        if store is None:
            from engine.monitor.pools import default_store

            store = default_store()
        added_changes = store.append_changes(entries, now=clock)
    return _result_payload(
        errors=errors, changes=changes, baseline=baseline, dry_run=dry_run, checked=checked,
        starting=starting, coverage=coverage, skipped_banks=skipped_banks,
        skipped_equity=skipped_equity, bank_formal=bank_formal, equity_formal=equity_formal,
        added_changes=added_changes, notifications=notifications,
    )


def _result_payload(
    *, errors: list[dict[str, Any]], changes: list[dict[str, Any]],
    baseline: list[dict[str, Any]], dry_run: bool, checked: int,
    starting: dict[str, dict[str, int]], coverage: dict[str, set[str]],
    skipped_banks: list[str], skipped_equity: list[str], bank_formal: bool,
    equity_formal: bool, added_changes: list[str], notifications: list[Any],
) -> dict[str, Any]:
    """每日复核的返回结构：状态 failed 优先于 changed/unchanged（审查新 1-2）。"""
    status = "failed" if errors else ("changed" if changes or baseline else "unchanged")
    return {
        "status": status,
        "dry_run": dry_run,
        "checked": checked,
        "changed": len(changes),
        "baseline_changed": len(baseline),
        "starting": starting,
        "coverage": {kind: len(codes) for kind, codes in coverage.items()},
        "changes": [
            {"code": item["code"], "old": item["old"], "new": item["new"]}
            for item in changes
        ],
        "bank_skipped": {
            "count": len(skipped_banks),
            "codes": skipped_banks,
            "reason": "" if bank_formal else BANK_FORMAL_PAUSED_REASON,
        },
        "equity_skipped": {
            "count": len(skipped_equity),
            "codes": skipped_equity,
            "reason": "" if equity_formal else EQUITY_SKIP_REASON,
        },
        "errors": errors,
        "added_changes": added_changes,
        "notifications": [item.__dict__ for item in notifications],
    }


__all__ = ["covered_objects", "latest_records", "refresh_conclusions"]

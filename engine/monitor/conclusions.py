"""结论变化：财报或价格更新后，重跑已有正式结论的公司；只有结论改变才追加记录。

- 正式结论 → 另一个正式结论：按既有规则追加新记录（新的分析日/快照，不改旧记录）；
- 正式结论 → 无法判断：按既有改判规则追加 `record_type=reversal`；
- 结论不变：不写任何记录（避免每日重复追加）。

估值输入只来自 `engine/valuation`（市场取数、政策、宏观序列）；本模块不依赖问答层。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Collection, Mapping

from engine.clock import now as clock_now
from engine.ledger import trace as policy_trace
from engine.ledger.conclusions import ConclusionLedger
from engine.ledger.records import (
    BANK_FORMAL_PAUSED_REASON, bank_formal_enabled, record_bank, record_equity,
)
from engine.monitor.ledger import MonitoringStore
from engine.monitor.notify import NotifyResult, notify
from engine.monitor.pools import effective_sets
from engine.valuation.bank import POLICY as BANK_VALUATION_POLICY
from engine.valuation.bank import load_policy as load_bank_policy
from engine.valuation.bank import valuation_for as bank_valuation_for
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


def _label(value: str | None) -> str:
    return LABELS.get(str(value or ""), str(value or "—"))


def formal_latest(ledger_path: Path) -> dict[str, dict[str, Any]]:
    records = ConclusionLedger(ledger_path).load()
    latest: dict[str, dict[str, Any]] = {}
    for record in records:
        instrument = str(record.get("instrument_id") or "")
        if instrument:
            latest[instrument] = record
    return {
        instrument: record
        for instrument, record in latest.items()
        if record.get("record_type", "formal") == "formal"
        and record.get("conclusion") in ("candidate_buy_point", "wait", "avoid")
    }


def _stock_change(
    code: str,
    old: str,
    *,
    market: MarketContext,
    policy: Any,
    macro: Mapping[str, Any],
    analysis_date: date,
    ledger_path: Path,
    pool_sets: Mapping[str, set[str]],
) -> dict[str, Any]:
    quote = market.quote_for(code)
    result = evaluate_equity(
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
    new = str((result.get("block") or {}).get("conclusion") or "undetermined")
    if new == old:
        return {"code": code, "changed": False, "old": old, "new": new}
    outcome = record_equity(
        result["record"],
        ledger_path=ledger_path,
        policy=policy,
        analysis_date=analysis_date.isoformat(),
    )
    return {"code": code, "changed": True, "old": old, "new": new, "outcome": outcome}


def _bank_change(
    code: str,
    old: str,
    *,
    market: MarketContext,
    analysis_date: date,
    ledger_path: Path,
    policy: dict[str, Any],
    policy_digest: str,
) -> dict[str, Any]:
    """重跑一家银行的 v3.0 结论；只有结论改变才追加一条正式记录。"""
    quote = market.quote_for(code)
    valuation = bank_valuation_for(
        code, price=quote.get("price"), price_date=quote.get("price_date"),
        analysis_date=analysis_date,
    )
    if valuation is None:
        return {"code": code, "changed": False, "old": old, "new": old, "error": "没有银行估值输入"}
    new = str(valuation.get("conclusion") or "undetermined")
    if new == old:
        return {"code": code, "changed": False, "old": old, "new": new}
    trace = policy_trace.bank_trace(
        policy_path=BANK_VALUATION_POLICY,
        price_date=str(valuation.get("price_date") or ""),
        use_live_quotes=market.use_live_quotes,
    )
    outcome = record_bank(
        valuation,
        ledger_path=ledger_path,
        analysis_date=analysis_date.isoformat(),
        policy=policy,
        policy_digest=policy_digest,
        trace=trace,
    )
    return {"code": code, "changed": True, "old": old, "new": new, "outcome": outcome}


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
            "policy": "equity-policy-v2.0 / bank-valuation-v3.0",
        },
    }


def _recheck_latest(
    latest: dict[str, dict[str, Any]],
    *,
    market: MarketContext,
    policy: Any,
    macro: Mapping[str, Any],
    analysis_date: date,
    ledger_path: Path,
    bank_codes: Collection[str],
    bank_policy: dict[str, Any],
    bank_policy_digest: str,
    equity_formal: bool,
    pool_sets: Mapping[str, set[str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str]]:
    """逐家重跑正式结论；返回（结论变化的公司、出错的公司、跳过的银行、跳过的个股）。

    规则文件未批准时，对应正式结论不重跑、不写账本，只在结果里记原因。
    """
    banks = set(bank_codes)
    bank_formal = bank_formal_enabled(bank_policy)
    changes: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped_banks: list[str] = []
    skipped_equity: list[str] = []
    for _instrument, record in sorted(latest.items()):
        code = str(record.get("code") or "").zfill(6)
        old = str(record.get("conclusion") or "")
        if code in banks:
            if not bank_formal:
                skipped_banks.append(code)
                continue
        elif not equity_formal:
            skipped_equity.append(code)
            continue
        try:
            if code in banks:
                item = _bank_change(
                    code, old, market=market, analysis_date=analysis_date,
                    ledger_path=ledger_path, policy=bank_policy,
                    policy_digest=bank_policy_digest,
                )
            else:
                item = _stock_change(
                    code,
                    old,
                    market=market,
                    policy=policy,
                    macro=macro,
                    analysis_date=analysis_date,
                    ledger_path=ledger_path,
                    pool_sets=pool_sets,
                )
        except Exception as exc:  # noqa: BLE001 - 单家失败不阻断
            errors.append({"code": code, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if not item.get("changed"):
            continue
        item["name"] = market.batch.name_for(code)
        changes.append(item)
    return changes, errors, skipped_banks, skipped_equity


def _entry_and_notifications(
    changes: list[dict[str, Any]], notifier: Callable[[str, str], Any] | None, clock: Any,
) -> tuple[list[dict[str, Any]], list[NotifyResult]]:
    """把结论变化折成变动记录；候选买点出现/消失时发通知（失败如实记录）。"""
    entries: list[dict[str, Any]] = []
    notifications: list[NotifyResult] = []
    for item in changes:
        entry = _change_entry(item, today=clock.date().isoformat())
        entries.append(entry)
        if "candidate_buy_point" in (item["old"], item["new"]) and item["old"] != item["new"]:
            call = notifier if notifier is not None else notify
            try:
                notifications.append(
                    call(
                        "结论变化",
                        f"{item['code']} {item.get('name') or ''}：{entry['detail']}",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 通知失败如实记录
                notifications.append(
                    NotifyResult(status="failed", error=f"{type(exc).__name__}: {exc}")
                )
    return entries, notifications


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
    """重跑账本里每家公司的正式结论；结论变了才追加记录与变动。

    规则文件未批准时对应标的跳过（不写正式账本）；政策与宏观序列固定读仓库文件。
    """
    clock = clock_now(default=now)
    ledger_path = Path(ledger_path)
    if not ledger_path.exists():
        return {"status": "skipped", "reason": "结论账本不存在", "changed": 0}
    latest = formal_latest(ledger_path)
    if not latest:
        return {"status": "skipped", "reason": "没有正式结论", "changed": 0}
    equity_policy = load_equity_policy(POLICY_PATH)
    equity_formal = equity_policy.status == "approved" and equity_policy.approved
    bank_policy = load_bank_policy(BANK_VALUATION_POLICY)
    bank_policy_digest = policy_trace.file_sha256(BANK_VALUATION_POLICY)
    bank_formal = bank_formal_enabled(bank_policy)
    pool_sets = effective_sets(store=store)
    changes, errors, skipped_banks, skipped_equity = _recheck_latest(
        latest,
        market=market,
        policy=equity_policy,
        macro=load_macro_series(MACRO_PATH),
        analysis_date=analysis_date,
        ledger_path=ledger_path,
        bank_codes=bank_codes,
        bank_policy=bank_policy,
        bank_policy_digest=bank_policy_digest,
        equity_formal=equity_formal,
        pool_sets=pool_sets,
    )
    entries, notifications = _entry_and_notifications(changes, notifier, clock)
    added_changes: list[str] = []
    if entries and not dry_run:
        if store is None:
            from engine.monitor.pools import default_store

            store = default_store()
        added_changes = store.append_changes(entries, now=clock)
    return {
        "status": "changed" if changes else "unchanged",
        "dry_run": dry_run,
        "checked": len(latest),
        "changed": len(changes),
        "changes": [
            {"code": item["code"], "old": item["old"], "new": item["new"]} for item in changes
        ],
        "bank_skipped": {
            "count": len(skipped_banks),
            "codes": skipped_banks,
            "reason": "" if bank_formal else BANK_FORMAL_PAUSED_REASON,
        },
        "equity_skipped": {
            "count": len(skipped_equity),
            "codes": skipped_equity,
            "reason": "" if equity_formal else (
                "个股规则待独立审查（v2.0）：不重跑、不写正式账本"
            ),
        },
        "errors": errors,
        "added_changes": added_changes,
        "notifications": [item.__dict__ for item in notifications],
    }


__all__ = ["formal_latest", "refresh_conclusions"]

"""个股一次完整评估：批量快照 → 业务证据 → 引擎 → 政策结论，并记下所用输入的追溯块。

问答卡片与监测的「结论变化」共用这一份计算；本模块不排卡片文字，也不写账本。
"""

from __future__ import annotations

import copy
from datetime import date
from typing import Any, Iterable

from engine.ledger import trace as policy_trace
from engine.valuation.batch import build_snapshot, load_evidence
from engine.valuation.conclusion import build_policy_conclusion
from engine.valuation.freshness import check_freshness
from engine.valuation.pipeline import evaluate_company


def _apply_freshness(record: dict[str, Any], hits: list[Any]) -> dict[str, Any]:
    """数据不新鲜时降级为「部分结果」，不给正式结论（现有护栏，不改判定）。"""
    if not hits or not record.get("values"):
        return record
    record = copy.deepcopy(record)
    record["status"] = "partial"
    record["status_reason"] = "；".join(hit.detail for hit in hits)
    record["grade"] = {
        "grade": "C",
        "margin_of_safety": None,
        "unmet_conditions": [hit.code for hit in hits],
    }
    record["trial_conclusion"] = {"conclusion": "undetermined", "reason": "数据新鲜度护栏触发"}
    record["reason_codes"] = [hit.code for hit in hits]
    return record


def _quote_reference(
    batch: Any, *, use_live_quotes: bool, price_date: str | None
) -> dict[str, Any]:
    """行情来源：优先引用已提交的实时快照，找不到就用批量快照里的价格事实。"""
    reference = None
    if use_live_quotes and price_date:
        reference = policy_trace.live_quote_reference(str(price_date))
    if reference is None:
        reference = policy_trace.batch_price_reference(batch)
        reference["price_date"] = str(price_date or "")
    return reference


def evaluate_equity(
    code: str,
    *,
    batch: Any,
    policy: Any,
    macro: Any,
    analysis_date: date,
    price: float | None = None,
    price_date: str | None = None,
    use_live_quotes: bool = False,
    pools: Iterable[str],
) -> dict[str, Any]:
    """算一家公司的评估结果与政策结论；返回字典里的 record 可直接交给账本。

    `pools` 是该公司当前所在的池名（quality / income / bank）：竞争优势期按池取，
    池外为 0 年。由调用方给出，估值层不自己读名单。
    """
    code = str(code).zfill(6)
    snapshot = build_snapshot(
        batch,
        code,
        price_override=price,
        # 没有实时价格时价格与日期都回落到批量快照，不单独覆盖日期。
        price_date_override=price_date if price is not None else None,
    )
    evidence = load_evidence(
        code,
        name=batch.name_for(code),
        industry=batch.industry_for(code),
        snapshot=snapshot,
        as_of=batch.manifest["as_of"],
    )
    record = evaluate_company(
        policy, snapshot=snapshot, evidence=evidence, macro=macro, code=code, pools=pools,
        share_date=batch.share_date_for(code),
    )
    record = _apply_freshness(
        record, check_freshness(policy, snapshot, analysis_date=analysis_date)
    )
    record["trace"] = policy_trace.stock_trace(
        policy_path=policy.path,
        financial=policy_trace.batch_reference(batch),
        quote=_quote_reference(batch, use_live_quotes=use_live_quotes, price_date=price_date),
    )
    block = build_policy_conclusion(
        record, policy=policy, analysis_date=analysis_date.isoformat()
    )
    return {
        "record": record,
        "block": block,
        "snapshot": snapshot,
        "price": record.get("price"),
        "price_date": record.get("price_as_of"),
        "family": (record.get("route") or {}).get("family"),
        "industry": batch.industry_for(code) or (evidence.industry_clue or ""),
        "name": batch.name_for(code),
    }


__all__ = ["evaluate_equity"]

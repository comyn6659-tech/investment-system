"""银行 PB-ROE 理论价 ＋ 市净率历史分位（取可得月末序列；v3.0，待独立审查）。

理论价 ＝ 合理市净率 × 普通股每股净资产；合理市净率 ＝（ROE − g）÷（r − g）。
ROE 用最近年报加权 ROE 原值（来自银行周期表）；g 与个股同一个字段（终值增长 2%）；
r 与个股同一把尺子（规范化无风险利率 ＋ Damodaran 股权风险溢价，公司溢价 0）。
结论（只给银行池）：候选 ＝ 现价低于理论价 且 市净率分位低于 20%；回避 ＝ 现价高于
理论价 或 分位高于 80%；其余等待。池外银行照算数字，结论固定「池外，不给正式结论」。
分位读 engine/valuation/bank_history.py；账本记录见 engine/valuation/bank_ledger.py。
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

from engine.clock import today as clock_today
from engine.valuation import critical
from engine.valuation.bank_cycle_metrics import latest_reported_roe
from engine.valuation.bank_history import position
from engine.valuation.bank_table import (
    BANK_VALUATION_DIR, bank_pool_codes, current_inputs, input_rows,
)
from engine.valuation.freshness import trading_days_between
from engine.valuation.macro import load_macro_series, normalized_risk_free, resolve_policy_series_file
from engine.valuation.numbers import to_float
from engine.valuation.policy import EquityPolicy, load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY = ROOT / "data" / "policies" / "bank-valuation-v3.0.json"
POLICY_SCHEMA = "bank-valuation-policy/4"
POLICY_STATUSES = ("pending_review", "approved")
EQUITY_POLICY = ROOT / "data" / "policies" / "equity-policy-v2.0.json"
FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")
BINDING_TEXT = {"theory_price": "PB-ROE 理论价"}
OUTSIDE_POOL_REASON = "池外，不给正式结论"


class BankValuationError(RuntimeError):
    pass


def load_policy(path: Path | None = None) -> dict[str, Any]:
    node = Path(path or POLICY)
    payload = json.loads(node.read_text(encoding="utf-8"))
    if payload.get("schema_version") != POLICY_SCHEMA:
        raise BankValuationError(f"银行估值 v3.0 schema 非法：{payload.get('schema_version')!r}")
    if payload.get("status") not in POLICY_STATUSES:
        raise BankValuationError(f"银行估值 v3.0 状态非法：{payload.get('status')!r}")
    if payload.get("status") == "approved" and not payload.get("approved"):
        raise BankValuationError("银行估值 v3.0 标记 approved 但 approved 字段不为 true")
    return payload


@dataclass(frozen=True)
class BankValuationInputs:
    """一家银行的估值输入：普通股每股净资产、现价与是否在银行池。"""

    code: str
    name: str
    in_scope: bool
    bvps: float | None
    price: float | None
    price_date: str | None
    report_date: str | None
    in_bank_pool: bool

    @classmethod
    def from_row(cls, row: dict[str, Any], *, in_bank_pool: bool) -> "BankValuationInputs":
        return cls(
            code=str(row["code"]).zfill(6),
            name=str(row.get("name") or ""),
            in_scope=str(row.get("in_scope")) == "True",
            bvps=to_float(row.get("bvps")),
            price=to_float(row.get("price")),
            price_date=str(row.get("price_date") or "") or None,
            report_date=str(row.get("report_date") or "") or None,
            in_bank_pool=in_bank_pool,
        )


def _parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def price_freshness(
    equity_policy: EquityPolicy, *, price: float | None, price_date: str | None,
    analysis_date: date,
) -> dict[str, Any]:
    """价格新鲜度：套个股同一阈值，超期写「行情过期（日期）」。"""
    runtime = (equity_policy.data.get("runtime_parameters") or {}).get("freshness") or {}
    limit = runtime.get("price_max_trading_days")
    if limit is None:
        raise ValueError("个股政策缺少 runtime_parameters.freshness.price_max_trading_days")
    day = _parse_day(price_date)
    if price is None or price <= 0:
        return {"status": "missing", "detail": "缺现价", "elapsed": None, "limit": int(limit)}
    if day is None:
        return {"status": "missing", "detail": "缺行情日期", "elapsed": None, "limit": int(limit)}
    elapsed = trading_days_between(day, analysis_date)
    stale = elapsed > int(limit)
    return {
        "status": "stale" if stale else "ok",
        "detail": f"行情过期（{day.isoformat()}）" if stale else None,
        "elapsed": elapsed, "limit": int(limit),
    }


def cost_of_equity(equity_policy: EquityPolicy, macro: dict[str, Any]) -> float:
    """r：与个股同一个函数、同一日期、同一溢价（公司溢价 0）。"""
    risk_free = normalized_risk_free(equity_policy, macro)["normalized"]
    return (
        float(risk_free)
        + float(equity_policy.value("discount_rate.equity_risk_premium"))
        + float(equity_policy.value("discount_rate.company_specific_premium"))
    )


def _model_numbers(
    policy: dict[str, Any], equity_policy: EquityPolicy, macro: dict[str, Any],
) -> tuple[float, float]:
    """（r, g）：g 读个股终值增长，r 与个股同一把尺子。"""
    growth = float(equity_policy.value("competitive_advantage.terminal_growth"))
    return cost_of_equity(equity_policy, macro), growth


def fair_pb(roe: float | None, *, cost: float, growth: float) -> float | None:
    """合理市净率 ＝（ROE − g）÷（r − g）；ROE ≤ g 或 r ≤ g 时 PB-ROE 不适用。"""
    if roe is None or cost <= growth or roe <= growth:
        return None
    return (float(roe) - float(growth)) / (float(cost) - float(growth))


def _percentile_gap(value: float | None, policy: dict[str, Any]) -> list[str]:
    """分位离 20 / 80 不到临界点数时列出（只标注，不改结论）。"""
    if value is None:
        return []
    node = policy["parameters"]["percentile"]
    points = float(policy["parameters"]["critical"]["percentile_points"])
    items: list[str] = []
    for boundary, label in ((float(node["low"]), "低位线"), (float(node["high"]), "高位线")): 
        if abs(float(value) - boundary) < points:
            items.append(f"市净率分位 {value:.1f}% 距{label} {boundary:.0f}% 不到 {points:.0f} 个点")
    return items


def _critical(
    policy: dict[str, Any], valuation: dict[str, Any],
) -> dict[str, Any]:
    """临界：分位贴近 20 / 80，或现价离理论价不到 5%（复用 critical.py 的距离写法）。"""
    threshold = float(policy["parameters"]["critical"]["distance_threshold"])
    near = _percentile_gap(valuation.get("pb_percentile"), policy)
    distance_text = critical.near_line(
        valuation.get("price"), valuation.get("theory_price"), "理论价", threshold,
    )
    if distance_text:
        near.append(distance_text)
    return critical.Critical(near=tuple(near), threshold=threshold).to_dict()


def _conclusion(
    valuation: dict[str, Any], policy: dict[str, Any], reasons: list[str],
) -> str:
    """候选要求两个条件同时满足；池外固定不给正式结论。"""
    if not valuation["in_bank_pool"]:
        return "undetermined"
    if reasons:
        return "undetermined"
    node = policy["parameters"]["percentile"]
    low, high = float(node["low"]), float(node["high"])
    price, theory = valuation.get("price"), valuation.get("theory_price")
    percentile = valuation.get("pb_percentile")
    if price < theory and percentile < low:
        return "candidate_buy_point"
    if price > theory or percentile > high:
        return "avoid"
    return "wait"


def _conclusion_reason(valuation: dict[str, Any], policy: dict[str, Any], conclusion: str) -> str:
    """结论的一句话原因：写清是哪个条件是满足或没满足。"""
    node = policy["parameters"]["percentile"]
    low, high = float(node["low"]), float(node["high"])
    price, theory = valuation.get("price"), valuation.get("theory_price")
    percentile = valuation.get("pb_percentile")
    if conclusion == "candidate_buy_point":
        return (
            f"现价 {price:,.2f} 元低于 PB-ROE 理论价 {theory:,.2f} 元，"
            f"且市净率分位 {percentile:.1f}% 低于 {low:.0f}%"
        )
    if conclusion == "avoid":
        if price > theory:
            return f"现价 {price:,.2f} 元高于 PB-ROE 理论价 {theory:,.2f} 元"
        return f"市净率分位 {percentile:.1f}% 高于 {high:.0f}%"
    if price < theory:
        return (
            f"现价低于理论价，但市净率分位 {percentile:.1f}% 还没低于 {low:.0f}%"
            "（两个条件要同时满足）"
        )
    return (
        f"现价与理论价相当，市净率分位 {percentile:.1f}% 也不在低位"
        f"（候选要同时满足：现价低于理论价 且 分位低于 {low:.0f}%）"
    )


def _missing_reasons(
    valuation: dict[str, Any], policy: dict[str, Any], *, freshness: dict[str, Any],
    max_months: int,
) -> list[str]:
    """算不出结论的原因：缺数、PB-ROE 不适用、分位不足或行情过期，逐项写清。"""
    reasons: list[str] = []
    if valuation.get("bvps") is None:
        reasons.append("缺普通股每股净资产")
    if valuation.get("reported_roe") is None:
        reasons.append("缺最近年报 ROE")
    if valuation.get("reported_roe") is not None and valuation.get("fair_pb") is None:
        if valuation.get("cost_of_equity") <= valuation.get("growth"):
            reasons.append("PB-ROE 不适用（r ≤ g）")
        else:
            reasons.append(
                f"PB-ROE 不适用（ROE {valuation['reported_roe']:.2%} ≤ g {valuation['growth']:.2%}）"
            )
    if valuation.get("pb_percentile") is None:
        months = int(valuation.get("history_months") or 0)
        reasons.append(f"缺市净率分位（可用月末序列 {months} 个月，不足 {max_months} 个月）")
    if freshness.get("status") == "stale":
        reasons.append(str(freshness.get("detail")))
    if valuation.get("price") is None:
        reasons.append("缺现价")
    return reasons


def value_bank(
    inputs: BankValuationInputs,
    policy: dict[str, Any],
    equity_policy: EquityPolicy,
    macro: dict[str, Any],
    *,
    analysis_date: date | None = None,
) -> dict[str, Any]:
    """一家银行的理论价、分位与结论；缺数时留空并写清原因。"""
    seen_on = analysis_date or clock_today()
    cost, growth = _model_numbers(policy, equity_policy, macro)
    roe, roe_year = latest_reported_roe(inputs.code)
    history = position(inputs.code)
    percentile = history.get("pb_percentile") if history.get("status") == "ok" else None
    bvps = inputs.bvps
    pb = (inputs.price / bvps) if inputs.price is not None and bvps else None
    fair = fair_pb(roe, cost=cost, growth=growth)
    theory = fair * bvps if fair is not None and bvps is not None else None
    valuation = {
        "code": inputs.code, "name": inputs.name,
        "in_bank_pool": inputs.in_bank_pool, "in_scope": inputs.in_scope,
        "price": inputs.price, "price_date": inputs.price_date,
        "bvps": bvps, "pb": pb, "report_date": inputs.report_date,
        "reported_roe": roe, "roe_year": roe_year,
        "cost_of_equity": cost, "growth": growth,
        "fair_pb": fair, "theory_price": theory,
        "price_to_theory": (inputs.price / theory) if inputs.price is not None and theory else None,
        "pb_percentile": percentile, "dy_percentile": history.get("dy_percentile"),
        "history": history, "history_months": history.get("months") or 0,
    }
    freshness = price_freshness(
        equity_policy, price=inputs.price, price_date=inputs.price_date,
        analysis_date=seen_on,
    )
    valuation["price_freshness"] = freshness
    min_months = int(policy["parameters"]["percentile"]["min_months"])
    reasons = _missing_reasons(
        valuation, policy, freshness=freshness, max_months=min_months,
    )
    if not inputs.in_bank_pool:
        reasons.append(OUTSIDE_POOL_REASON)
    conclusion = _conclusion(valuation, policy, [
        reason for reason in reasons if reason != OUTSIDE_POOL_REASON
    ])
    valuation["reason"] = (
        _conclusion_reason(valuation, policy, conclusion)
        if conclusion in FORMAL_CONCLUSIONS else ""
    )
    valuation["reasons"] = reasons
    valuation["conclusion"] = conclusion
    valuation["status"] = "complete" if not reasons else "insufficient_data"
    valuation["critical"] = _critical(policy, valuation)
    return valuation


def _context() -> tuple[dict[str, Any], EquityPolicy, dict[str, Any]]:
    """估值上下文：银行政策、个股政策（r 与 g 的唯一来源）与规范化无风险利率序列。"""
    policy = load_policy(POLICY)
    equity_policy = load_equity_policy(EQUITY_POLICY)
    series = resolve_policy_series_file(
        equity_policy.node("discount_rate.risk_free")["series_file"], root=ROOT
    )
    return policy, equity_policy, load_macro_series(series)


def _with_quote(item: BankValuationInputs, quote: Mapping[str, Any] | None) -> BankValuationInputs:
    """把当天行情（price、price_date）盖到输入表口径上；没有行情就用输入表价格。"""
    if not quote or quote.get("price") is None:
        return item
    return replace(
        item,
        price=float(quote["price"]),
        price_date=str(quote.get("price_date") or item.price_date or ""),
    )


def valuation_for(code: str, *, price: float | None = None, price_date: str | None = None,
                  analysis_date: date | None = None) -> dict[str, Any] | None:
    """按仓库里的银行输入算一家银行；查不到这家银行返回 None。"""
    policy, equity_policy, macro = _context()
    row = input_rows().get(str(code).zfill(6))
    if row is None:
        return None
    item = BankValuationInputs.from_row(row, in_bank_pool=str(code).zfill(6) in bank_pool_codes())
    if price is not None:
        item = replace(item, price=float(price), price_date=str(price_date or item.price_date or ""))
    return value_bank(item, policy, equity_policy, macro, analysis_date=analysis_date)


def _sector_median(rows: list[dict[str, Any]]) -> tuple[int, float | None]:
    """板块中位数：当天全部能算出理论价的银行的「现价 ÷ 理论价」。"""
    ratios = [row["price_to_theory"] for row in rows if row.get("price_to_theory") is not None]
    return len(ratios), (statistics.median(ratios) if ratios else None)


def sector_median(
    quotes_provider: Callable[[str], Mapping[str, Any]] | None = None,
) -> tuple[int, float | None]:
    """板块中位数：当天全部能算出理论价的银行（原型口径 36 家）。"""
    return _sector_median(valuation_rows(quotes_provider))


def valuation_rows(
    quotes_provider: Callable[[str], Mapping[str, Any]] | None = None,
    *,
    analysis_date: date | None = None,
) -> list[dict[str, Any]]:
    """逐家算全部银行（含池外）；quotes_provider(code) 返回当天行情，缺省用输入表价格。"""
    policy, equity_policy, macro = _context()
    pool = bank_pool_codes()
    rows: list[dict[str, Any]] = []
    for code, row in sorted(input_rows().items()):
        item = BankValuationInputs.from_row(row, in_bank_pool=code in pool)
        if quotes_provider is not None:
            item = _with_quote(item, quotes_provider(code))
        rows.append(value_bank(item, policy, equity_policy, macro, analysis_date=analysis_date))
    count, median = _sector_median(rows)
    for row in rows:
        row["sector_count"], row["sector_median"] = count, median
    return rows


__all__ = [
    "BANK_VALUATION_DIR", "BINDING_TEXT", "BankValuationError", "BankValuationInputs",
    "EQUITY_POLICY", "FORMAL_CONCLUSIONS", "OUTSIDE_POOL_REASON", "POLICY", "POLICY_SCHEMA",
    "bank_pool_codes", "cost_of_equity", "current_inputs", "fair_pb", "load_policy",
    "price_freshness", "sector_median", "valuation_for", "valuation_rows", "value_bank",
]

"""银行 v3.0 修订 1：结论只看市净率历史分位（PB-ROE 理论价退出结论，只作详情参考）。

分位用「今天的市净率」（当天股价 ÷ 普通股每股净资产）在已完成月份的月末序列里重算：
分位 ＝ 严格低于今天市净率的月数 ÷ 月数。序列取最近 120 个月、至少 60 个月；每月由
每日更新追加（`engine/monitor/bank_inputs.py`）。银行池：分位 < 20% 候选、> 80% 回避、
其余等待；离 20 / 80 不到 5 个点为临界。阈值只从银行规则文件读。
PB-ROE 合理市净率仍算，但只用于 `--detail` 的参考倍数与 `--bank-report` 最后一列「参考」。
池外银行照算分位，结论固定「池外，不给正式结论」。
"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

from engine.clock import today as clock_today
from engine.data import ex_rights
from engine.valuation import bank_history, critical
from engine.valuation.bank_cycle_metrics import latest_reported_roe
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
BINDING_TEXT = {"percentile": "市净率历史分位"}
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
    shares_date: str | None = None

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
            shares_date=str(row.get("shares_date") or "") or None,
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


def _add_months(day: date, months: int) -> date:
    """日历月加法：月末按目标月最后一天截断（用于净资产过期判断）。"""
    total = day.year * 12 + (day.month - 1) + int(months)
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def book_value_freshness(
    policy: dict[str, Any], *, report_date: str | None, analysis_date: date,
) -> dict[str, Any]:
    """每股净资产报告期新鲜度：超过规则月数就写「每股净资产过期（报告期 X）」。"""
    node = policy["parameters"]["book_value"]
    limit = int(node["max_age_months"])
    try:
        day = date.fromisoformat(str(report_date or "")[:10])
    except ValueError:
        return {"status": "missing", "detail": "缺每股净资产报告期", "limit": limit}
    stale = analysis_date > _add_months(day, limit)
    return {
        "status": "stale" if stale else "ok",
        "detail": f"每股净资产过期（报告期 {day.isoformat()}）" if stale else None,
        "limit": limit,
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
    """（r, g）：g 读个股终值增长，r 与个股同一把尺子；只用于 PB-ROE 参考价。"""
    growth = float(equity_policy.value("competitive_advantage.terminal_growth"))
    return cost_of_equity(equity_policy, macro), growth


def fair_pb(roe: float | None, *, cost: float, growth: float) -> float | None:
    """合理市净率 ＝（ROE − g）÷（r − g）；ROE ≤ g 或 r ≤ g 时 PB-ROE 不适用。"""
    if roe is None or cost <= growth or roe <= growth:
        return None
    return (float(roe) - float(growth)) / (float(cost) - float(growth))


def _percentile_node(policy: dict[str, Any]) -> dict[str, Any]:
    return policy["parameters"]["percentile"]


def _thresholds(policy: dict[str, Any]) -> tuple[float, float, int, int, int]:
    """（低位线, 高位线, 最少月数, 最多月数, 过期月数）只从规则文件读。"""
    node = _percentile_node(policy)
    return (
        float(node["low"]), float(node["high"]), int(node["min_months"]),
        int(node["window_months"]), int(node["stale_months"]),
    )


def _percentile_gap(value: float | None, policy: dict[str, Any]) -> list[str]:
    """分位离 20 / 80 不到临界点数时列出（只标注，不改结论）。"""
    if value is None:
        return []
    node = _percentile_node(policy)
    points = float(policy["parameters"]["critical"]["percentile_points"])
    items: list[str] = []
    for boundary, label in ((float(node["low"]), "低位线"), (float(node["high"]), "高位线")):
        if abs(float(value) - boundary) < points:
            items.append(f"市净率分位 {value:.1f}% 距{label} {boundary:.0f}% 不到 {points:.0f} 个点")
    return items


def _conclusion(
    valuation: dict[str, Any], policy: dict[str, Any], reasons: list[str],
) -> str:
    """结论只看分位：低于低位线候选、高于高位线回避、其余等待；池外固定不给正式结论。"""
    if not valuation["in_bank_pool"]:
        return "undetermined"
    if reasons:
        return "undetermined"
    low, high, *_rest = _thresholds(policy)
    percentile = valuation.get("pb_percentile")
    if percentile < low:
        return "candidate_buy_point"
    if percentile > high:
        return "avoid"
    return "wait"


def _conclusion_reason(valuation: dict[str, Any], policy: dict[str, Any], conclusion: str) -> str:
    """结论的一句话原因：写清市净率与分位、阈值。"""
    low, high, *_rest = _thresholds(policy)
    percentile = valuation.get("pb_percentile")
    pb = valuation.get("pb")
    window = bank_history.window_text(valuation.get("history") or {})
    pb_text = f"市净率 {pb:.2f} 倍，" if pb is not None else ""
    if conclusion == "candidate_buy_point":
        return f"{pb_text}处于 {window}{percentile:.1f}% 分位，低于 {low:.0f}%"
    if conclusion == "avoid":
        return f"{pb_text}处于 {window}{percentile:.1f}% 分位，高于 {high:.0f}%"
    return (
        f"{pb_text}处于 {window}{percentile:.1f}% 分位，"
        f"在 {low:.0f}%–{high:.0f}% 之间，不低也不高"
    )


def _missing_reasons(
    valuation: dict[str, Any], policy: dict[str, Any], *, freshness: dict[str, Any],
    book_value: dict[str, Any], min_months: int, stale_months: int,
) -> list[str]:
    """算不出结论的原因：缺数、净资产或行情过期、分位不足或过期，逐项写清。"""
    reasons: list[str] = []
    history = valuation.get("history") or {}
    if valuation.get("bvps") is None:
        reasons.append("缺普通股每股净资产")
    if book_value.get("status") in ("stale", "missing"):
        reasons.append(str(book_value.get("detail")))
    if valuation.get("shares_stale"):
        reasons.append(f"{valuation['shares_stale']} 除权，股本未更新")
    if valuation.get("price") is None:
        reasons.append("缺现价")
    if valuation.get("pb_percentile") is None and reasons == []:
        if history.get("status") == "insufficient":
            reasons.append(
                f"缺市净率分位（可用月末序列 {history.get('months') or 0} 个月，"
                f"不足 {min_months} 个月）"
            )
        elif history.get("status") == "stale":
            reasons.append(
                f"序列过期，无法判断（{history.get('detail') or f'超过 {stale_months} 个月'}）"
            )
        else:
            reasons.append(f"缺市净率分位（{history.get('detail') or '没有可用月末序列'}）")
    if freshness.get("status") == "stale":
        reasons.append(str(freshness.get("detail")))
    return reasons


def value_bank(
    inputs: BankValuationInputs,
    policy: dict[str, Any],
    equity_policy: EquityPolicy,
    macro: dict[str, Any],
    *,
    analysis_date: date | None = None,
) -> dict[str, Any]:
    """一家银行的分位、PB-ROE 参考价与结论；缺数时留空并写清原因。"""
    seen_on = analysis_date or clock_today()
    cost, growth = _model_numbers(policy, equity_policy, macro)
    roe, roe_year = latest_reported_roe(inputs.code)
    low, high, min_months, max_months, stale_months = _thresholds(policy)
    history = bank_history.position(
        inputs.code, price=inputs.price, bvps=inputs.bvps, price_date=inputs.price_date,
        today_month=seen_on.strftime("%Y-%m"), min_months=min_months,
        max_months=max_months, stale_months=stale_months,
    )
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
        "pb_percentile": history.get("pb_percentile"),
        "dy": history.get("dy"), "dy_percentile": history.get("dy_percentile"),
        "history": history, "history_months": history.get("months") or 0,
        "history_end": history.get("end"),
        "percentile_low": low, "percentile_high": high,
    }
    freshness = price_freshness(
        equity_policy, price=inputs.price, price_date=inputs.price_date,
        analysis_date=seen_on,
    )
    valuation["price_freshness"] = freshness
    book_value = book_value_freshness(
        policy, report_date=inputs.report_date, analysis_date=seen_on,
    )
    valuation["book_value_freshness"] = book_value
    stale_shares = ex_rights.share_stale(inputs.code, inputs.shares_date)
    valuation["shares_date"] = inputs.shares_date
    valuation["shares_stale"] = stale_shares
    reasons = _missing_reasons(
        valuation, policy, freshness=freshness, book_value=book_value,
        min_months=min_months, stale_months=stale_months,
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
    valuation["critical"] = critical.Critical(
        near=tuple(_percentile_gap(valuation.get("pb_percentile"), policy)),
        threshold=float(policy["parameters"]["critical"]["percentile_points"]),
    ).to_dict()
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
    return rows


__all__ = [
    "BANK_VALUATION_DIR", "BINDING_TEXT", "BankValuationError", "BankValuationInputs",
    "EQUITY_POLICY", "FORMAL_CONCLUSIONS", "OUTSIDE_POOL_REASON", "POLICY", "POLICY_SCHEMA",
    "bank_pool_codes", "cost_of_equity", "current_inputs", "fair_pb", "load_policy",
    "price_freshness", "valuation_for", "valuation_rows", "value_bank",
]

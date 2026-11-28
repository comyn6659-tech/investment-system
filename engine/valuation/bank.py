"""银行专用估值 v2.3（待审查）：k 锚定市场隐含资金成本，正常化 ROE 不低于过去 10 年最差一年。

本模块只算数：基准/悲观/乐观三档 ROE、三档价值、买点线、敏感度、市场隐含指标与结论。
k 读 data/bank-pool/k-anchor.json（锚定计算见 engine/valuation/bank_anchor.py）；缺锚定文件时
全部银行无法判断，不回退旧 k。价格新鲜度套个股同一规则。ROE 用年报加权平均净资产收益率，
悲观按比例外推，压力损失从悲观价值全额扣。
账本记录见 engine/valuation/bank_ledger.py，历史分位见 engine/valuation/bank_history.py；
卡片文字与记账分别由 engine/app 与 engine/ledger 负责。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

from engine.clock import today as clock_today
from engine.pools.tables import read_table
from engine.valuation import critical
from engine.valuation.bank_anchor import load_anchor
from engine.valuation.bank_cycle_metrics import (
    CreditCycle,
    cycle_metrics,
    cycle_output,
    cycle_rows,
)
from engine.valuation.bank_value import (
    base_roe_with_floor,
    market_implied_cost,
    market_implied_roe,
    normalize_pretax,
    normalized_roe,
    value_at,
)
from engine.valuation.freshness import trading_days_between
from engine.valuation.macro import load_macro_series, normalized_risk_free, resolve_policy_series_file
from engine.valuation.numbers import to_float
from engine.valuation.policy import EquityPolicy, load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY = ROOT / "data" / "policies" / "bank-valuation-v2.3.json"
POLICY_SCHEMA = "bank-valuation-policy/3"
POLICY_STATUSES = ("pending_review", "approved")
BANK_VALUATION_DIR = ROOT / "data" / "bank-pool" / "valuation-v2"
DEFAULT_INPUTS_FILE = "inputs.csv.gz"
DEFAULT_HISTORY_FILE = "history.csv.gz"
BANK_REPORT = ROOT / "data" / "bank-pool" / "report.json"
EQUITY_POLICY = ROOT / "data" / "policies" / "equity-policy-v1.3.json"
BINDING_TEXT = {"pessimistic_value": "买点线（悲观价值）"}
TIER_LABELS = (("pessimistic", "悲观档"), ("base", "基准档"), ("optimistic", "乐观档"))
MISSING_ANCHOR_REASON = "缺资金成本锚定，先跑 ./update --bank-k-anchor"


class BankValuationError(RuntimeError):
    pass


def load_policy(path: Path | None = None) -> dict[str, Any]:
    node = Path(path or POLICY)
    payload = json.loads(node.read_text(encoding="utf-8"))
    if payload.get("schema_version") != POLICY_SCHEMA:
        raise BankValuationError(f"银行估值 v2.3 schema 非法：{payload.get('schema_version')!r}")
    if payload.get("status") not in POLICY_STATUSES:
        raise BankValuationError(f"银行估值 v2.3 状态非法：{payload.get('status')!r}")
    if payload.get("status") == "approved" and not payload.get("approved"):
        raise BankValuationError("银行估值 v2.3 标记 approved 但 approved 字段不为 true")
    return payload


@dataclass(frozen=True)
class BankValuationInputs:
    code: str
    name: str
    in_scope: bool
    bvps: float | None
    shares: float | None
    parent_equity: float | None
    other_equity_tool: float | None
    price: float | None
    price_date: str | None
    roe_latest: float | None
    loss_years_7: int | None
    data_complete: bool
    in_bank_pool: bool

    @classmethod
    def from_row(cls, row: dict[str, Any], *, in_bank_pool: bool) -> "BankValuationInputs":
        return cls(
            code=str(row["code"]).zfill(6),
            name=str(row.get("name") or ""),
            in_scope=str(row.get("in_scope")) == "True",
            bvps=to_float(row.get("bvps")),
            shares=to_float(row.get("shares")),
            parent_equity=to_float(row.get("parent_equity")),
            other_equity_tool=to_float(row.get("other_equity_tool")),
            price=to_float(row.get("price")),
            price_date=str(row.get("price_date") or "") or None,
            roe_latest=to_float(
                row.get("roe_latest")
                if row.get("roe_latest") not in (None, "")
                else row.get("roe_2025")
            ),
            loss_years_7=(
                int(float(row["loss_years_7"]))
                if row.get("loss_years_7") not in (None, "")
                else None
            ),
            data_complete=str(row.get("data_complete")) == "True",
            in_bank_pool=in_bank_pool,
        )


def _common_equity(inputs: BankValuationInputs) -> float | None:
    if inputs.parent_equity is not None:
        return inputs.parent_equity - (inputs.other_equity_tool or 0.0)
    if inputs.bvps is not None and inputs.shares is not None:
        return inputs.bvps * inputs.shares
    return None


def _book_value(inputs: BankValuationInputs) -> float | None:
    """普通股每股净资产 B：优先用输入表（归母净资产 − 优先股 − 永续债）÷ 股本。"""
    if inputs.bvps is not None:
        return inputs.bvps
    equity = _common_equity(inputs)
    if equity is None or inputs.shares in (None, 0):
        return None
    return equity / inputs.shares


def _normalized_roe(cycle: CreditCycle, reported_roe: float | None) -> dict[str, float | None]:
    """v2.2 正常化 ROE 与正常化税前利润：损失率正常化只往下调（草案修订 4 第 1 条）。"""
    return {
        "pretax": normalize_pretax(cycle.ppop, cycle.operate_profit, cycle.average_ratio),
        "roe": normalized_roe(reported_roe, cycle.ppop, cycle.operate_profit,
                              cycle.average_ratio),
    }


def _base_roe(cycle: CreditCycle, reported_roe: float | None,
              normalized: float | None) -> tuple[float | None, dict[str, Any]]:
    """v2.3 基准 ROE 与最差年下限标记（草案第一节第 2 条）。"""
    worst = cycle.worst_reported_roe
    base = base_roe_with_floor(reported_roe, normalized, worst)
    floor = {
        "worst_reported": worst,
        "applied": (
            normalized is not None and base is not None and base > normalized + 1e-15
        ),
        "latest_is_worst": (
            reported_roe is not None and worst is not None
            and reported_roe <= worst + 1e-12
        ),
    }
    return base, floor


def _reported_roe(cycle: CreditCycle) -> float | None:
    """最新财年报告 ROE ＝ 周期表里的加权平均净资产收益率（ROEJQ，修订 4 第 1 条）。"""
    return cycle.weighted_roe


def _pessimistic_roe(cycle: CreditCycle, base_roe: float | None) -> tuple[float | None, bool, bool]:
    """悲观 ROE（草案修订 4 第 2 条）：最新报告 ROE 低于 3 年前时按同一比例缩放，否则＝基准 ROE。

    返回（悲观 ROE，是否按比例外推，ROE 历史是否缺失）；历史缺失或 3 年前不为正时不外推。
    """
    if base_roe is None:
        return None, False, False
    latest, prior = cycle.weighted_roe, cycle.prior_weighted_roe
    if latest is None or prior is None or prior <= 0:
        return base_roe, False, True
    if latest >= prior or latest <= 0:
        return base_roe, False, False
    return base_roe * (latest / prior), True, False


def _pessimistic_value(book: float | None, pessimistic_roe: float | None, stress: float | None,
                       k: float, g: float, years: int) -> float | None:
    """悲观价值（修订 4 第 3 条）：价值（B，悲观 ROE）− 冲击损失，损失全额扣、不平移 B。"""
    value = value_at(book, pessimistic_roe, k, g, years)
    if value is None or stress is None:
        return None
    return value - stress



def _stress_loss(cycle: CreditCycle, policy: dict[str, Any],
                 shares: float | None) -> float | None:
    """人行重度情景的一次性信用冲击（每股）：不良率 8.25%、LGD 45%，税后计入损失。"""
    node = policy["parameters"]["pessimistic"]
    if cycle.gross_loans is None or cycle.provision_ratio is None or shares in (None, 0):
        return None
    if cycle.gross_loans <= 0:
        return None
    loans = cycle.gross_loans
    expected = float(node["stress_npl_ratio"]) * loans * float(node["lgd"])
    provision = cycle.provision_ratio * loans
    return max(0.0, expected - provision) * (1.0 - float(node["corporate_tax_rate"])) / shares


def _growth_rate(policy: dict[str, Any], equity_policy: EquityPolicy,
                 macro: dict[str, Any]) -> float:
    """g ＝ min（政策长期增长，规范化无风险利率）（沿用 v2.2 第 4 节）。"""
    base = float(policy["parameters"]["growth"]["base"])
    return min(base, normalized_risk_free(equity_policy, macro)["normalized"])


def _three_values(book: float | None, roes: dict[str, float | None],
                  stress: float | None, k: float, g: float,
                  years: int) -> dict[str, float | None]:
    return {
        "pessimistic": _pessimistic_value(book, roes.get("pessimistic"), stress, k, g, years),
        "base": value_at(book, roes.get("base"), k, g, years),
        "optimistic": value_at(book, roes.get("optimistic"), k, g, years),
    }


def _sensitivities(policy: dict[str, Any], book: float | None, base_roe: float | None,
                   k: float, g: float) -> dict[str, float | None]:
    """敏感度（基准价值）：k ±1pp 与回落期 5/15 年；阈值与幅度全部来自规则文件。"""
    node = policy["parameters"]
    years = int(node["excess_return_falloff"]["years"])
    deltas = sorted(float(item) for item in node["cost_of_equity"]["sensitivity"])
    short, long = [int(item) for item in node["excess_return_falloff"]["years_sensitivity"]]
    return {
        "k_low": value_at(book, base_roe, k + deltas[0], g, years),
        "k_high": value_at(book, base_roe, k + deltas[-1], g, years),
        "falloff_short": value_at(book, base_roe, k, g, short),
        "falloff_long": value_at(book, base_roe, k, g, long),
    }


def _parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _price_freshness(equity_policy: EquityPolicy, *, price: float | None,
                     price_date: str | None, analysis_date: date) -> dict[str, Any]:
    """价格新鲜度（草案第一节第 5 条）：套个股同一阈值，超期写「行情过期（日期）」。"""
    runtime = (equity_policy.data.get("runtime_parameters") or {}).get("freshness") or {}
    limit = runtime.get("price_max_trading_days")
    if limit is None:
        raise ValueError("已批准个股政策缺少 runtime_parameters.freshness.price_max_trading_days")
    day = _parse_day(price_date)
    if price is None or price <= 0:
        return {"status": "missing", "detail": None, "elapsed": None, "limit": int(limit)}
    if day is None:
        return {"status": "missing", "detail": "缺行情日期", "elapsed": None,
                "limit": int(limit)}
    elapsed = trading_days_between(day, analysis_date)
    stale = elapsed > int(limit)
    return {
        "status": "stale" if stale else "ok",
        "detail": f"行情过期（{day.isoformat()}）" if stale else None,
        "elapsed": elapsed,
        "limit": int(limit),
    }


def _value_missing_reasons(roes: dict[str, float | None],
                           values: dict[str, float | None]) -> list[str]:
    """价值缺失的原因：ROE ≤ 0 的档位不给价，其余写算不出；悲观档缺失就没有买点线。"""
    reasons = [
        f"{label}正常化后不盈利，不给价"
        if roes.get(name) is not None and roes[name] <= 0 else f"{label}价值算不出"
        for name, label in TIER_LABELS
        if values.get(name) is None
    ]
    if values.get("pessimistic") is None:
        reasons.append("买点线不存在")
    return reasons


def _eligibility(inputs: BankValuationInputs, cycle: CreditCycle, values: dict[str, float | None],
                 roes: dict[str, float | None], book: float | None,
                 policy: dict[str, Any], *, stale_detail: str | None) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not inputs.in_bank_pool:
        reasons.append("不在已批准银行池（银行池 11 家）")
    if not inputs.data_complete:
        reasons.append("银行证据不齐全")
    if cycle.insufficient:
        reasons.append(
            f"周期数据不足（可算 {len(cycle.loss_ratios)} 年，"
            f"至少 {policy['parameters']['loss_ratio']['min_years']} 年）"
        )
    if inputs.loss_years_7 is None or inputs.loss_years_7 > int(policy["eligibility"]["max_loss_years_7"]):
        reasons.append("最近 7 年有亏损")
    if book is None:
        reasons.append("缺普通股每股净资产")
    if stale_detail:
        reasons.append(stale_detail)
    if roes.get("base") is None:
        reasons.extend(cycle.missing)
    reasons.extend(_value_missing_reasons(roes, values))
    if inputs.price is None:
        reasons.append("缺现价")
    return not reasons, list(dict.fromkeys(reasons))


def _tier_conclusion(price: float | None, pessimistic: float | None,
                     optimistic: float | None) -> str:
    """机械档位：现价 ≤ 悲观价值 → 候选；现价 > 乐观价值 → 回避；其余等待。"""
    if price is None or pessimistic is None:
        return "undetermined"
    if price <= pessimistic:
        return "candidate_buy_point"
    if optimistic is not None and price > optimistic:
        return "avoid"
    return "wait"


def _status(eligible: bool, cycle: CreditCycle, book: float | None,
            price: float | None) -> str:
    if eligible:
        return "complete"
    if cycle.insufficient or book is None or price is None:
        return "insufficient_data"
    return "undetermined"


def sensitivity_outcomes(valuation: dict[str, Any], *,
                         policy: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """银行 k ±1pp 的整套三档与结论：与正式估值同一条公式重算，供临界判断使用。"""
    policy = policy if policy is not None else load_policy()
    k = valuation.get("cost_of_equity")
    book = valuation.get("bvps")
    roes = valuation.get("roe") or {}
    stress = valuation.get("stress_loss_per_share")
    price = valuation.get("price")
    g, years = valuation.get("growth"), valuation.get("falloff_years")
    if k is None or book is None or g is None or years is None:
        return []
    eligible = valuation.get("conclusion") in ("candidate_buy_point", "wait", "avoid")
    outcomes: list[dict[str, Any]] = []
    for delta in sorted(float(item) for item in policy["parameters"]["cost_of_equity"]["sensitivity"]):
        values = _three_values(book, roes, stress, k + delta, g, years)
        conclusion = (
            _tier_conclusion(price, values["pessimistic"], values["optimistic"])
            if eligible else "undetermined"
        )
        outcomes.append({"variable": "bank_discount_rate", "delta": delta,
                         "conclusion": conclusion})
    return outcomes


def _priced_values(policy: dict[str, Any], inputs: BankValuationInputs, book: float | None,
                   roes: dict[str, float | None], stress: float | None, k: float | None,
                   g: float, years: int) -> dict[str, Any]:
    """三档价值、买点线、敏感度与市场隐含指标；k 缺失时全部留空，不用旧 k 兜底。"""
    pb_current = (inputs.price / book
                  if inputs.price is not None and book not in (None, 0) else None)
    if k is None:
        return {
            "values": {name: None for name in ("pessimistic", "base", "optimistic")},
            "threshold_price": None,
            "binding_condition": None,
            "margin_of_safety": None,
            "sensitivities": {},
            "pb_current": pb_current,
            "implied_roe": None,
            "implied_cost_of_equity": None,
        }
    values = _three_values(book, roes, stress, k, g, years)
    threshold = values["pessimistic"]
    return {
        "values": values,
        "threshold_price": threshold,
        "binding_condition": "pessimistic_value" if threshold is not None else None,
        "margin_of_safety": None,
        "sensitivities": _sensitivities(policy, book, roes["base"], k, g),
        "pb_current": pb_current,
        "implied_roe": market_implied_roe(book, inputs.price, k, g, years),
        "implied_cost_of_equity": market_implied_cost(book, inputs.price, roes["base"], g, years),
    }


def _judge(inputs: BankValuationInputs, cycle: CreditCycle, book: float | None,
           policy: dict[str, Any], priced: dict[str, Any], stress: float | None,
           freshness: dict[str, Any], k: float | None,
           roes: dict[str, float | None]) -> tuple[bool, list[str], str]:
    """结论与原因：缺锚定先判无法判断，其余走资格条件与机械档位。"""
    if k is None:
        return False, [MISSING_ANCHOR_REASON], "undetermined"
    eligible, reasons = _eligibility(
        inputs, cycle, priced["values"], roes, book, policy, stale_detail=freshness["detail"],
    )
    if stress is None:
        reasons.append("压力情景数据缺失（贷款总额或拨贷比），悲观档算不出")
    conclusion = (
        _tier_conclusion(inputs.price, priced["threshold_price"], priced["values"]["optimistic"])
        if eligible else "undetermined"
    )
    return eligible, list(dict.fromkeys(reasons)), conclusion


def value_bank(
    inputs: BankValuationInputs,
    policy: dict[str, Any],
    equity_policy: EquityPolicy,
    macro: dict[str, Any],
    *,
    analysis_date: date | None = None,
) -> dict[str, Any]:
    """一家银行的三档价值、买点线、敏感度与结论；缺数时留空并写清原因。"""
    node = policy["parameters"]
    g = _growth_rate(policy, equity_policy, macro)
    years = int(node["excess_return_falloff"]["years"])
    seen_on = analysis_date or clock_today()
    cycle = cycle_metrics(cycle_rows().get(inputs.code, []), policy)
    book = _book_value(inputs)
    reported = _reported_roe(cycle)
    normalized = _normalized_roe(cycle, reported)
    base, floor = _base_roe(cycle, reported, normalized["roe"])
    pessimistic, trend_applied, trend_missing = _pessimistic_roe(cycle, base)
    stress = _stress_loss(cycle, policy, inputs.shares)
    roes = {"pessimistic": pessimistic, "base": base, "optimistic": reported}
    freshness = _price_freshness(equity_policy, price=inputs.price,
                                 price_date=inputs.price_date, analysis_date=seen_on)
    anchor = load_anchor()
    k = float(anchor["anchor"]) if anchor is not None else None
    priced = _priced_values(policy, inputs, book, roes, stress, k, g, years)
    eligible, reasons, conclusion = _judge(
        inputs, cycle, book, policy, priced, stress, freshness, k, roes,
    )
    record = {
        "code": inputs.code,
        "name": inputs.name,
        "in_scope": inputs.in_scope,
        "in_bank_pool": inputs.in_bank_pool,
        "data_complete": inputs.data_complete,
        "price": inputs.price,
        "price_date": inputs.price_date,
        "bvps": book,
        "shares": inputs.shares,
        "common_equity": _common_equity(inputs),
        "cycle": cycle_output(cycle),
        "normalized": normalized,
        "base_roe_floor": floor,
        "reported_roe": reported,
        "roe": roes,
        "pessimistic_trend_applied": trend_applied,
        "pessimistic_trend_missing": trend_missing,
        "stress_loss_per_share": stress,
        **priced,
        "cost_of_equity": k,
        "k_anchor": anchor,
        "growth": g,
        "falloff_years": years,
        "falloff_applicable": k is not None and base is not None and base > k,
        "price_freshness": freshness,
        "tier_conclusion": _tier_conclusion(
            inputs.price, priced["threshold_price"], priced["values"]["optimistic"]
        ),
        "conclusion": conclusion,
        "reasons": reasons,
        "status": _status(eligible, cycle, book, inputs.price),
    }
    threshold = float(policy["parameters"]["critical"]["distance_threshold"])
    record["critical"] = critical.evaluate(
        base_conclusion=conclusion, price=inputs.price,
        buy_line=priced["threshold_price"], optimistic_value=priced["values"]["optimistic"],
        outcomes=sensitivity_outcomes(record, policy=policy), threshold=threshold,
    ).to_dict()
    return record


def directory(path: Path | None = None) -> Path:
    return Path(path) if path is not None else BANK_VALUATION_DIR


def _manifest(base: Path) -> dict:
    path = base / "manifest.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def current_inputs(base: Path | None = None) -> Path:
    base = directory(base)
    return base / str(_manifest(base).get("current_inputs") or DEFAULT_INPUTS_FILE)


def current_history(base: Path | None = None) -> Path:
    base = directory(base)
    return base / str(_manifest(base).get("current_history") or DEFAULT_HISTORY_FILE)


def _input_rows() -> dict[str, dict[str, Any]]:
    return {str(row["code"]).zfill(6): row for row in read_table(current_inputs())}


def bank_pool_codes() -> set[str]:
    report = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
    return {str(row["code"]).zfill(6) for row in report["in_pool"]}


def _context() -> tuple[dict[str, Any], EquityPolicy, dict[str, Any]]:
    """估值上下文：银行政策、个股政策（g 上限与新鲜度阈值）与规范化无风险利率序列。"""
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
    row = _input_rows().get(str(code).zfill(6))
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
    """逐家算全部银行（含池外）；quotes_provider(code) 返回当天行情 {price, price_date}，缺省用输入表价格。"""
    policy, equity_policy, macro = _context()
    pool = bank_pool_codes()
    rows: list[dict[str, Any]] = []
    for code, row in sorted(_input_rows().items()):
        item = BankValuationInputs.from_row(row, in_bank_pool=code in pool)
        if quotes_provider is not None:
            item = _with_quote(item, quotes_provider(code))
        rows.append(value_bank(item, policy, equity_policy, macro, analysis_date=analysis_date))
    return rows


__all__ = [
    "BANK_VALUATION_DIR", "BINDING_TEXT", "BankValuationError", "BankValuationInputs",
    "CreditCycle", "DEFAULT_HISTORY_FILE", "DEFAULT_INPUTS_FILE",
    "MISSING_ANCHOR_REASON", "POLICY", "POLICY_SCHEMA", "bank_pool_codes", "current_history",
    "current_inputs", "directory", "load_policy", "sensitivity_outcomes", "valuation_for",
    "valuation_rows", "value_bank",
]

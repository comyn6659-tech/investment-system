"""银行专用估值 v2.2：按周期平均信用成本把盈利调实、按披露数据扣拨备缺口，再算三档价值与买点线。

本模块只算数（正常化 ROE、调整后净资产、三档价值、买点线、敏感度、历史位置与正式结论）；
卡片文字与记账分别由 engine/app 与 engine/ledger 负责。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from engine.ledger.conclusions import ConclusionLedger
from engine.pools.tables import read_table
from engine.valuation.conclusion import append_evaluation
from engine.valuation.macro import load_macro_series, normalized_risk_free, resolve_policy_series_file
from engine.valuation.numbers import to_float
from engine.valuation.policy import EquityPolicy, load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY = ROOT / "data" / "policies" / "bank-valuation-v2.2.json"
POLICY_SCHEMA = "bank-valuation-policy/2"
BANK_VALUATION_DIR = ROOT / "data" / "bank-pool" / "valuation-v2"
CYCLE_TABLE = ROOT / "data" / "bank-pool" / "credit-cycle.csv.gz"
DEFAULT_INPUTS_FILE = "inputs.csv.gz"
DEFAULT_HISTORY_FILE = "history.csv.gz"
BANK_REPORT = ROOT / "data" / "bank-pool" / "report.json"
EQUITY_POLICY = ROOT / "data" / "policies" / "equity-policy-v1.1.json"
BINDING_TEXT = {"pessimistic_value": "买点线（悲观价值）"}


class BankValuationError(RuntimeError):
    pass


def load_policy(path: Path | None = None) -> dict[str, Any]:
    node = Path(path or POLICY)
    payload = json.loads(node.read_text(encoding="utf-8"))
    if payload.get("schema_version") != POLICY_SCHEMA:
        raise BankValuationError(f"银行估值 v2.2 schema 非法：{payload.get('schema_version')!r}")
    if payload.get("status") not in ("draft_unapproved", "approved"):
        raise BankValuationError(f"银行估值 v2.2 状态非法：{payload.get('status')!r}")
    if payload.get("status") == "approved" and not payload.get("approved"):
        raise BankValuationError("银行估值 v2.2 标记 approved 但 approved 字段不为 true")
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


@dataclass(frozen=True)
class CreditCycle:
    """一家银行的周期窗口与最新财年关键数；missing 非空时对应计算留空并写原因。"""

    costs: tuple[tuple[int, float], ...]
    average_cost: float | None
    worst_three_cost: float | None
    best_three_cost: float | None
    latest: dict[str, Any] | None
    average_loans: float | None
    ppop: float | None
    tax_rate: float | None
    parent_ratio: float | None
    missing: tuple[str, ...]
    insufficient: bool


def _number(row: dict[str, Any], key: str) -> float | None:
    return to_float(row.get(key))


def _lazy_cycle_rows() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in read_table(CYCLE_TABLE):
        grouped.setdefault(str(row["code"]).zfill(6), []).append(row)
    return {code: sorted(rows, key=lambda item: int(item["fiscal_year"])) for code, rows in grouped.items()}


@lru_cache(maxsize=1)
def _cycle_rows() -> dict[str, list[dict[str, Any]]]:
    return _lazy_cycle_rows()


def _credit_cost(rows: list[dict[str, Any]], index: int) -> float | None:
    """当年信用成本 ＝ 减值损失 ÷ 年初年末平均贷款总额；任一项缺失返回 None。"""
    current = rows[index]
    previous = rows[index - 1] if index > 0 else None
    loss = _number(current, "impairment_loss")
    loans = _number(current, "loan_advance")
    prior = _number(previous, "loan_advance") if previous is not None else None
    if loss is None or loans is None or prior is None or loans + prior <= 0:
        return None
    return loss / ((loans + prior) / 2.0)


def _consecutive_average(values: list[float], years: int, *, pick: str) -> float | None:
    if len(values) < years:
        return None
    windows = [sum(values[start:start + years]) / years for start in range(len(values) - years + 1)]
    return max(windows) if pick == "worst" else min(windows)


def _cycle_metrics(rows: list[dict[str, Any]], policy: dict[str, Any]) -> CreditCycle:
    node = policy["parameters"]["credit_cost"]
    window = int(node["window_years"])
    window_rows = rows[-window:]
    costs_full = [(_credit_cost(rows, index), int(rows[index]["fiscal_year"]))
                  for index in range(max(1, len(rows) - len(window_rows)), len(rows))]
    costs = tuple((year, cost) for cost, year in costs_full if cost is not None)
    values = [cost for cost, _year in costs_full if cost is not None]
    missing: list[str] = []
    if len(costs) < len(window_rows):
        missing.append(f"信用成本可算 {len(costs)} 年（窗口 {len(window_rows)} 年）")
    latest = rows[-1] if rows else None
    average_loans = None
    if latest is not None and len(rows) >= 2:
        current = _number(latest, "loan_advance")
        prior = _number(rows[-2], "loan_advance")
        if current is not None and prior is not None:
            average_loans = (current + prior) / 2.0
    if latest is None:
        missing.append("周期表没有这家银行")
    else:
        for key, label in (("operate_profit", "营业利润"), ("impairment_loss", "减值损失"),
                           ("income_tax", "所得税"), ("parent_netprofit", "归母净利润")):
            if _number(latest, key) is None:
                missing.append(f"最新财年{label}")
    ppop = None
    if latest is not None:
        operate = _number(latest, "operate_profit")
        impairment = _number(latest, "impairment_loss")
        ppop = operate + impairment if operate is not None and impairment is not None else None
    tax_rate = None
    parent_ratio = None
    if latest is not None:
        tax = _number(latest, "income_tax")
        operate = _number(latest, "operate_profit")
        profit = _number(latest, "parent_netprofit")
        if tax is not None and operate not in (None, 0):
            tax_rate = tax / operate
        after_tax = operate - tax if operate is not None and tax is not None else None
        if profit is not None and after_tax not in (None, 0) and after_tax > 0:
            parent_ratio = profit / after_tax
    return CreditCycle(
        costs=costs,
        average_cost=sum(values) / len(values) if values else None,
        worst_three_cost=_consecutive_average(values, int(node["worst_years"]), pick="worst"),
        best_three_cost=_consecutive_average(values, int(node["best_years"]), pick="best"),
        latest=latest, average_loans=average_loans, ppop=ppop,
        tax_rate=tax_rate, parent_ratio=parent_ratio,
        missing=tuple(missing), insufficient=len(values) < int(node["min_years"]),
    )


def _common_equity(inputs: BankValuationInputs) -> float | None:
    if inputs.parent_equity is not None:
        return inputs.parent_equity - (inputs.other_equity_tool or 0.0)
    if inputs.bvps is not None and inputs.shares is not None:
        return inputs.bvps * inputs.shares
    return None


def _normalized_profit(cycle: CreditCycle, credit_cost: float | None) -> float | None:
    if any(value is None for value in (credit_cost, cycle.average_loans, cycle.ppop, cycle.tax_rate, cycle.parent_ratio)):
        return None
    pretax = cycle.ppop - credit_cost * cycle.average_loans
    return pretax * (1.0 - cycle.tax_rate) * cycle.parent_ratio


def _provision_gap(cycle: CreditCycle, policy: dict[str, Any]) -> tuple[float | None, tuple[str, ...]]:
    node = policy["parameters"]["provision_gap"]
    latest = cycle.latest
    if latest is None:
        return None, ("周期表没有这家银行",)
    missing = [
        label for key, label in (("npl", "不良贷款"), ("overdue_loans", "逾期贷款"),
                                 ("loan_provision_ratio", "拨贷比"), ("loan_advance", "贷款总额"))
        if _number(latest, key) is None
    ]
    if missing:
        return None, tuple(f"缺{label}" for label in missing)
    problem = max(_number(latest, "npl") or 0.0, _number(latest, "overdue_loans") or 0.0)
    expected_loss = problem * float(node["lgd"])
    provision = float(_number(latest, "loan_provision_ratio") or 0.0) / 100.0 * float(
        _number(latest, "loan_advance") or 0.0
    )
    return max(0.0, expected_loss - provision), ()


def _rates(policy: dict[str, Any], equity_policy: EquityPolicy, macro: dict[str, Any],
           premium: float | None) -> tuple[float, float, float, float]:
    rf = normalized_risk_free(equity_policy, macro)["normalized"]
    erp = equity_policy.value("discount_rate.equity_risk_premium")
    premium_value = float(policy["parameters"]["cost_of_equity"]["bank_premium"]
                          if premium is None else premium)
    return rf, erp, premium_value, rf + erp + premium_value


def _value_at(adjusted_bvps: float | None, roe: float | None, k: float, g: float,
              years: int) -> float | None:
    """剩余收益模型（草案修订 2）：只有正的超额回报按回落期逐年回落；
    0 < ROE ≤ k 时价值 ＝ 调整后每股净资产 × ROE ÷ k（增长不计价值）；ROE ≤ 0 不给价。"""
    if adjusted_bvps is None or roe is None:
        return None
    if roe <= 0:
        return None
    if roe <= k:
        return adjusted_bvps * roe / k
    if years <= 0:
        return None
    excess = roe - k
    total = 0.0
    book = adjusted_bvps
    for step in range(1, years + 1):
        weight = (years - step) / (years - 1) if years > 1 else 0.0
        total += excess * weight * book / (1.0 + k) ** step
        book *= 1.0 + g
    return adjusted_bvps + total


def _three_values(adjusted_bvps: float | None, roes: dict[str, float | None], k: float,
                  g: float, years: int) -> dict[str, float | None]:
    return {
        name: _value_at(adjusted_bvps, roes.get(name), k, g, years)
        for name in ("pessimistic", "base", "optimistic")
    }


def _sensitivities(policy: dict[str, Any], equity_policy: EquityPolicy, macro: dict[str, Any],
                   adjusted_bvps: float | None, normalized_roe: float | None, g: float) -> dict[str, Any]:
    node = policy["parameters"]
    premium = float(node["cost_of_equity"]["bank_premium"])
    years = int(node["excess_return_falloff"]["years"])
    low, high = [float(item) for item in node["cost_of_equity"]["premium_sensitivity"]]
    short, long = [int(item) for item in node["excess_return_falloff"]["years_sensitivity"]]
    values = {}
    for label, premium_value in (("premium_low", low), ("premium_high", high)):
        k = _rates(policy, equity_policy, macro, premium_value)[3]
        values[label] = _value_at(adjusted_bvps, normalized_roe, k, g, years)
    for label, falloff in (("falloff_short", short), ("falloff_long", long)):
        k = _rates(policy, equity_policy, macro, premium)[3]
        values[label] = _value_at(adjusted_bvps, normalized_roe, k, g, falloff)
    return values


def _value_missing_reasons(
    roes: dict[str, float | None], values: dict[str, float | None]
) -> list[str]:
    """价值缺失的原因：正常化 ROE ≤ 0 的档位不给价，其余写价值算不出；悲观档缺失就没有买点线。"""
    reasons = [
        f"{label}正常化后不盈利，不给价"
        if roes.get(name) is not None and roes[name] <= 0 else f"{label}价值算不出"
        for name, label in (("pessimistic", "悲观档"), ("base", "基准档"), ("optimistic", "乐观档"))
        if values.get(name) is None
    ]
    if values.get("pessimistic") is None:
        reasons.append("买点线不存在")
    return reasons


def _eligibility(inputs: BankValuationInputs, cycle: CreditCycle, values: dict[str, float | None],
                 roes: dict[str, float | None], price: float | None,
                 policy: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not inputs.in_bank_pool:
        reasons.append("不在已批准银行池（银行池 11 家）")
    if not inputs.data_complete:
        reasons.append("银行证据不齐全")
    if cycle.insufficient:
        reasons.append(f"周期数据不足（可用 {len(cycle.costs)} 年，至少 {policy['parameters']['credit_cost']['min_years']} 年）")
    if inputs.loss_years_7 is None or inputs.loss_years_7 > int(policy["eligibility"]["max_loss_years_7"]):
        reasons.append("最近 7 年有亏损")
    reasons.extend(_value_missing_reasons(roes, values))
    if price is None:
        reasons.append("缺现价")
    return not reasons, reasons


def _conclusion(eligible: bool, price: float | None, pessimistic: float | None,
                optimistic: float | None) -> str:
    if not eligible:
        return "undetermined"
    current = float(price)
    if current <= float(pessimistic):
        return "candidate_buy_point"
    if current > float(optimistic):
        return "avoid"
    return "wait"


def _cycle_output(cycle: CreditCycle) -> dict[str, Any]:
    latest = cycle.latest or {}
    return {
        "years": len(cycle.costs),
        "start": int(cycle.costs[0][0]) if cycle.costs else None,
        "end": int(cycle.costs[-1][0]) if cycle.costs else None,
        "insufficient": cycle.insufficient,
        "credit_costs": [[int(year), float(cost)] for year, cost in cycle.costs],
        "average_credit_cost": cycle.average_cost,
        "worst_three_credit_cost": cycle.worst_three_cost,
        "best_three_credit_cost": cycle.best_three_cost,
        "latest_year": int(latest["fiscal_year"]) if latest else None,
        "ppop": cycle.ppop,
        "tax_rate": cycle.tax_rate, "parent_ratio": cycle.parent_ratio,
        "average_loans": cycle.average_loans,
        "latest_npl": _number(latest, "npl"),
        "latest_overdue": _number(latest, "overdue_loans"),
        "latest_provision_ratio": _number(latest, "loan_provision_ratio"),
        "missing": list(cycle.missing),
    }


def _bank_derived(inputs: BankValuationInputs, policy: dict[str, Any],
                  cycle: CreditCycle) -> dict[str, Any]:
    """调整后净资产、正常化利润与三档正常化 ROE；缺数时对应值留空。"""
    node = policy["parameters"]
    common_equity = _common_equity(inputs)
    gap, gap_missing = _provision_gap(cycle, policy)
    corporate_tax = float(node["provision_gap"]["corporate_tax_rate"])
    adjusted_equity = (common_equity - gap * (1.0 - corporate_tax)
                       if common_equity is not None and gap is not None else None)
    adjusted_bvps = (adjusted_equity / inputs.shares
                     if adjusted_equity is not None and inputs.shares not in (None, 0) else None)
    normalized_profit = {
        name: _normalized_profit(cycle, cost)
        for name, cost in (("base", cycle.average_cost),
                           ("pessimistic", cycle.worst_three_cost),
                           ("optimistic", cycle.best_three_cost))
    }
    roes = {
        name: (profit / common_equity
               if profit is not None and common_equity not in (None, 0) else None)
        for name, profit in normalized_profit.items()
    }
    return {
        "common_equity": common_equity, "provision_gap": gap,
        "provision_gap_missing": gap_missing, "adjusted_equity": adjusted_equity,
        "adjusted_bvps": adjusted_bvps, "normalized_profit": normalized_profit, "roes": roes,
    }


def value_bank(
    inputs: BankValuationInputs,
    policy: dict[str, Any],
    equity_policy: EquityPolicy,
    macro: dict[str, Any],
    *,
    premium: float | None = None,
    falloff_years: int | None = None,
) -> dict[str, Any]:
    rf, erp, premium_value, k = _rates(policy, equity_policy, macro, premium)
    node = policy["parameters"]
    g = min(float(node["growth"]["base"]), rf)
    years = int(node["excess_return_falloff"]["years"] if falloff_years is None else falloff_years)
    cycle = _cycle_metrics(_cycle_rows().get(inputs.code, []), policy)
    derived = _bank_derived(inputs, policy, cycle)
    adjusted_bvps = derived["adjusted_bvps"]
    roes = derived["roes"]
    gap = derived["provision_gap"]
    values = _three_values(adjusted_bvps, roes, k, g, years)
    pessimistic = values["pessimistic"]
    optimistic = values["optimistic"]
    falloff_applicable = roes["base"] is not None and roes["base"] > k
    eligible, reasons = _eligibility(inputs, cycle, values, roes, inputs.price, policy)
    if adjusted_bvps is None:
        reasons.extend(derived["provision_gap_missing"]
                       or ("普通股净资产缺失，算不出调整后净资产",))
        eligible = False
    pb_current = (inputs.price / inputs.bvps
                  if inputs.price is not None and inputs.bvps not in (None, 0) else None)
    implicit_g = float(node["implicit_return"]["growth"])
    implicit = (implicit_g + (roes["base"] - implicit_g) / pb_current
                if roes["base"] is not None and pb_current not in (None, 0) and pb_current > 0 else None)
    return {
        "code": inputs.code,
        "name": inputs.name,
        "in_scope": inputs.in_scope,
        "in_bank_pool": inputs.in_bank_pool,
        "data_complete": inputs.data_complete,
        "price": inputs.price,
        "price_date": inputs.price_date,
        "bvps": inputs.bvps,
        "shares": inputs.shares,
        "common_equity": derived["common_equity"],
        "cycle": _cycle_output(cycle),
        "normalized_profit": derived["normalized_profit"],
        "roe": roes,
        "provision_gap": gap,
        "provision_gap_per_share": (gap / inputs.shares
                                    if gap is not None and inputs.shares not in (None, 0) else None),
        "adjusted_equity": derived["adjusted_equity"],
        "adjusted_bvps": adjusted_bvps,
        "values": values,
        "threshold_price": pessimistic,
        "binding_condition": "pessimistic_value" if pessimistic is not None else None,
        "margin_of_safety": None,
        "sensitivities": _sensitivities(policy, equity_policy, macro, adjusted_bvps, roes["base"], g),
        "growth": g,
        "falloff_years": years,
        "falloff_applicable": falloff_applicable,
        "risk_free": rf,
        "equity_risk_premium": erp,
        "bank_premium": premium_value,
        "cost_of_equity": k,
        "pb_current": pb_current,
        "implicit_return": implicit,
        "implicit_return_vs_k": implicit - k if implicit is not None else None,
        "conclusion": _conclusion(eligible, inputs.price, pessimistic, optimistic),
        "reasons": reasons,
        "status": "complete" if eligible else ("insufficient_data" if not inputs.data_complete
                                               else "undetermined"),
    }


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


@lru_cache(maxsize=1)
def _rows() -> dict[str, dict[str, Any]]:
    return {str(row["code"]).zfill(6): row for row in read_table(current_inputs())}


def _rows_fresh() -> dict[str, dict[str, Any]]:
    return {str(row["code"]).zfill(6): row for row in read_table(current_inputs())}


def position(code: str) -> dict[str, Any]:
    row = _rows().get(str(code).zfill(6)) or {}
    if not row:
        return {"status": "missing", "months": 0, "pb_percentile": None, "dy_percentile": None}
    months = int(float(row["history_months"])) if row.get("history_months") not in (None, "") else 0
    return {
        "status": row.get("history_status") or "missing",
        "months": months,
        "start": row.get("history_start"),
        "end": row.get("history_end"),
        "pb_current": to_float(row.get("pb_current")),
        "pb_percentile": to_float(row.get("pb_percentile")),
        "dy_current": to_float(row.get("dy_current")),
        "dy_percentile": to_float(row.get("dy_percentile")),
    }


def one_line(code: str) -> str:
    item = position(code)
    if item["status"] == "ok" and item["pb_percentile"] is not None and item["dy_percentile"] is not None:
        return (
            f"历史位置：市净率处于近 10 年 {item['pb_percentile']:.0f}% 分位，"
            f"股息率处于 {item['dy_percentile']:.0f}% 分位"
            f"（历史分位用东方财富市场市净率与分红数据，可用 {item['months']} 个月月末序列；"
            "市场市净率与卡片普通股口径可能略有差异，未做换算，只作描述，不给买点）。"
        )
    if item["status"] == "insufficient":
        return f"历史位置：可用月末序列 {item['months']} 个月，不足 5 年，未计算分位。"
    return "历史位置：暂无可用历史估值序列。"


class BankPolicyRef:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        self.policy_id = self.data["policy_id"]
        self.policy_digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.status = self.data["status"]


def bank_pool_codes() -> set[str]:
    report = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
    return {str(row["code"]).zfill(6) for row in report["in_pool"]}


def valuation_for(code: str, *, price: float | None = None, price_date: str | None = None):
    policy = load_policy(POLICY)
    equity_policy = load_equity_policy(EQUITY_POLICY)
    series = resolve_policy_series_file(
        equity_policy.node("discount_rate.risk_free")["series_file"], root=ROOT
    )
    macro = load_macro_series(series)
    row = _rows_fresh().get(str(code).zfill(6))
    if row is None:
        return None
    item = BankValuationInputs.from_row(row, in_bank_pool=str(code).zfill(6) in bank_pool_codes())
    if price is not None:
        item = replace(item, price=float(price), price_date=str(price_date or item.price_date or ""))
    return value_bank(item, policy, equity_policy, macro)


def ledger_record(
    valuation: dict[str, Any], *, analysis_date: str, trace: dict[str, Any] | None = None
) -> dict[str, Any]:
    code = str(valuation["code"]).zfill(6)
    return {
        "instrument_id": f"EQUITY:{code}.{'SH' if code.startswith('6') else 'SZ'}",
        "code": code,
        "analysis_date": analysis_date,
        "price": valuation["price"],
        "price_as_of": valuation["price_date"],
        "values": valuation["values"],
        "grade": {"grade": "B", "margin_of_safety": None},
        "status": "complete",
        "snapshot_id": f"bank-valuation-v2.2:{hashlib.sha256(POLICY.read_bytes()).hexdigest()[:12]}",
        "trial_conclusion": {
            "conclusion": valuation["conclusion"],
            "thresholds": {
                "binding_condition_text": BINDING_TEXT.get(valuation.get("binding_condition"), ""),
                "binding_price": valuation.get("threshold_price"),
            },
        },
        "reason_codes": [],
        "trace": trace or None,
    }


def append_bank_formal(
    valuation: dict[str, Any],
    *,
    ledger_path: Path,
    analysis_date: str,
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record = ledger_record(valuation, analysis_date=analysis_date, trace=trace)
    return append_evaluation(
        ConclusionLedger(ledger_path),
        record,
        policy=BankPolicyRef(POLICY),
        analysis_date=analysis_date,
    )


__all__ = [
    "BANK_VALUATION_DIR", "BINDING_TEXT", "BankPolicyRef", "BankValuationError",
    "BankValuationInputs", "CYCLE_TABLE", "CreditCycle", "DEFAULT_HISTORY_FILE",
    "DEFAULT_INPUTS_FILE", "POLICY", "POLICY_SCHEMA", "append_bank_formal",
    "bank_pool_codes", "current_history", "current_inputs", "directory",
    "ledger_record", "load_policy", "one_line", "position", "valuation_for", "value_bank",
]

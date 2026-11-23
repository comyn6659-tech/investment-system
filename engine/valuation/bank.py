"""银行专用估值 v2.1：把银行报表输入算成三档价值与候选买点，并给历史位置与正式结论。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from engine.ledger.conclusions import ConclusionLedger
from engine.quality.tables import read_table
from engine.valuation.conclusion import append_evaluation
from engine.valuation.macro import load_macro_series, normalized_risk_free, resolve_policy_series_file
from engine.valuation.numbers import to_float
from engine.valuation.policy import EquityPolicy, load_policy as load_equity_policy

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY = ROOT / "data" / "policies" / "bank-valuation-v2.1.json"
POLICY_SCHEMA = "bank-valuation-policy/1"
BANK_VALUATION_DIR = ROOT / "data" / "bank-pool" / "valuation-v2"
DEFAULT_INPUTS_FILE = "inputs.csv.gz"
DEFAULT_HISTORY_FILE = "history.csv.gz"
BANK_REPORT = ROOT / "data" / "bank-pool" / "report.json"
EQUITY_POLICY = ROOT / "data" / "policies" / "equity-policy-v1.1.json"
BINDING_TEXT = {
    "margin_of_safety": "安全边际（基准价值 × (1 − M)）",
    "pessimistic_value": "悲观价值",
}


class BankValuationError(RuntimeError):
    pass


def load_policy(path: Path | None = None) -> dict[str, Any]:
    node = Path(path or POLICY)
    payload = json.loads(node.read_text(encoding="utf-8"))
    if payload.get("schema_version") != POLICY_SCHEMA:
        raise BankValuationError(f"银行估值 v2.1 schema 非法：{payload.get('schema_version')!r}")
    if payload.get("status") not in ("draft_unapproved", "approved"):
        raise BankValuationError(f"银行估值 v2.1 状态非法：{payload.get('status')!r}")
    if payload.get("status") == "approved" and not payload.get("approved"):
        raise BankValuationError("银行估值 v2.1 标记 approved 但 approved 字段不为 true")
    return payload


@dataclass(frozen=True)
class BankValuationInputs:
    code: str
    name: str
    in_scope: bool
    bvps: float | None
    shares: float | None
    price: float | None
    price_date: str | None
    roe_latest: float | None
    roe_2022: float | None
    roe_3y_avg: float | None
    roe_5y_avg: float | None
    roe_5y_min: float | None
    npl_latest: float | None
    npl_change_5y: float | None
    provision_coverage: float | None
    loss_years_7: int | None
    data_complete: bool
    in_bank_pool: bool

    @classmethod
    def from_row(cls, row: dict[str, Any], *, in_bank_pool: bool) -> "BankValuationInputs":
        return cls(
            code=str(row["code"]).zfill(6),
            name=str(row.get("name") or ""),
            in_scope=str(row.get("in_scope")) == "True",
            bvps=to_float(row.get("bvps")), shares=to_float(row.get("shares")), price=to_float(row.get("price")),
            price_date=str(row.get("price_date") or "") or None,
            roe_latest=to_float(
                row.get("roe_latest")
                if row.get("roe_latest") not in (None, "")
                else row.get("roe_2025")
            ),
            roe_2022=to_float(row.get("roe_2022")), roe_3y_avg=to_float(row.get("roe_3y_avg")),
            roe_5y_avg=to_float(row.get("roe_5y_avg")), roe_5y_min=to_float(row.get("roe_5y_min")),
            npl_latest=to_float(row.get("npl_latest")), npl_change_5y=to_float(row.get("npl_change_5y")),
            provision_coverage=to_float(row.get("provision_coverage")),
            loss_years_7=(
                int(float(row["loss_years_7"]))
                if row.get("loss_years_7") not in (None, "")
                else None
            ),
            data_complete=str(row.get("data_complete")) == "True",
            in_bank_pool=in_bank_pool,
        )


def _cap_growth(growth: float, risk_free: float) -> float:
    return min(float(growth), float(risk_free))


def _asset_quality_deduction(inputs: BankValuationInputs, policy: dict[str, Any]) -> bool:
    node = policy["parameters"]["asset_quality_deduction"]
    provision = inputs.provision_coverage
    change = inputs.npl_change_5y
    if provision is None or change is None:
        return False
    return (
        provision < float(node["trigger_provision_coverage_pct"])
        or change > float(node["trigger_npl_change_pp"])
    )


def _rates(
    policy: dict[str, Any], equity_policy: EquityPolicy, macro: dict[str, Any],
    premium: float | None, margin: float | None,
) -> tuple[float, float, float, float, float]:
    rf = normalized_risk_free(equity_policy, macro)["normalized"]
    erp = equity_policy.value("discount_rate.equity_risk_premium")
    premium_value = float(policy["parameters"]["cost_of_equity"]["bank_premium"] if premium is None else premium)
    margin_value = float(policy["parameters"]["margin_of_safety"]["value"] if margin is None else margin)
    return rf, erp, premium_value, margin_value, rf + erp + premium_value


def _base_roe(inputs: BankValuationInputs, policy: dict[str, Any]) -> float | None:
    mode = policy["parameters"]["roe_base"].get("mode", "min_3y_5y")
    if mode == "min_latest_3y_5y":
        return (
            min(inputs.roe_latest, inputs.roe_3y_avg, inputs.roe_5y_avg)
            if inputs.roe_latest is not None and inputs.roe_3y_avg is not None and inputs.roe_5y_avg is not None
            else None
        )
    return (
        min(inputs.roe_3y_avg, inputs.roe_5y_avg)
        if inputs.roe_3y_avg is not None and inputs.roe_5y_avg is not None
        else None
    )


def _pessimistic_roe(
    inputs: BankValuationInputs, policy: dict[str, Any],
) -> tuple[float | None, float | None, float | None]:
    node = policy["parameters"]["roe_pessimistic"]
    pessimistic = (
        inputs.roe_5y_min - float(node["deduction"])
        if inputs.roe_5y_min is not None
        else None
    )
    decline_annual = None
    decline_extrapolated = None
    decline_years = int(node.get("decline_years", 0))
    if (
        node.get("mode") == "min5y_deduction_or_decline_extrapolation"
        and decline_years > 0
        and inputs.roe_latest is not None and inputs.roe_2022 is not None
        and inputs.roe_latest < inputs.roe_2022
    ):
        decline_annual = (inputs.roe_2022 - inputs.roe_latest) / decline_years
        decline_extrapolated = inputs.roe_latest - decline_years * decline_annual
        pessimistic = min(pessimistic, decline_extrapolated)
    return pessimistic, decline_annual, decline_extrapolated


def _values_and_multiples(
    inputs: BankValuationInputs, roe: dict[str, float | None], g: dict[str, float], k: float,
) -> tuple[dict[str, float | None], dict[str, float | None]]:
    """三档 PB = (ROE − g) / (k − g)；折现率不高于增长时该档留空。"""
    values: dict[str, float | None] = {}
    multiples: dict[str, float | None] = {}
    for name in ("pessimistic", "base", "optimistic"):
        roe_value = roe[name]
        if inputs.bvps is None or roe_value is None or k <= g[name]:
            values[name] = None
            multiples[name] = None
            continue
        multiples[name] = (roe_value - g[name]) / (k - g[name])
        values[name] = inputs.bvps * multiples[name]
    return values, multiples


def _implicit_values(
    inputs: BankValuationInputs, policy: dict[str, Any],
) -> tuple[float | None, float | None]:
    pb_current = (
        inputs.price / inputs.bvps
        if inputs.price is not None and inputs.bvps not in (None, 0)
        else None
    )
    implicit_return = None
    implicit_node = policy["parameters"].get("implicit_return") or {}
    if implicit_node and inputs.roe_latest is not None and pb_current is not None and pb_current > 0:
        implicit_g = float(implicit_node["growth"])
        implicit_return = implicit_g + (inputs.roe_latest - implicit_g) / pb_current
    return pb_current, implicit_return


def _binding(
    base_value: float | None, pessimistic: float | None, margin_value: float,
) -> tuple[float | None, str | None, float | None]:
    """候选买点取「安全边际价」与「悲观价值」中更严的一条。"""
    candidate_entry = base_value * (1.0 - margin_value) if base_value is not None else None
    binding = None
    threshold = None
    if candidate_entry is not None and pessimistic is not None:
        if candidate_entry <= pessimistic:
            binding = "margin_of_safety"
            threshold = candidate_entry
        else:
            binding = "pessimistic_value"
            threshold = pessimistic
    return candidate_entry, binding, threshold


def _eligibility(
    inputs: BankValuationInputs, policy: dict[str, Any], values: dict[str, float | None],
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    eligible = True
    if not inputs.in_bank_pool:
        eligible = False
        reasons.append("不在已批准银行池（银行池 11 家）")
    if not inputs.data_complete:
        eligible = False
        reasons.append("银行证据不齐全")
    max_loss = int(policy["eligibility"]["max_loss_years_7"])
    if inputs.loss_years_7 is None or inputs.loss_years_7 > max_loss:
        eligible = False
        reasons.append("最近 7 年有亏损")
    if any(values.get(name) is None or values[name] <= 0 for name in ("pessimistic", "base", "optimistic")):
        eligible = False
        reasons.append("三档价值存在非正值，无法解释")
    if inputs.price is None:
        eligible = False
        reasons.append("缺现价")
    return eligible, reasons


def _conclusion(
    eligible: bool, price: float | None, candidate_entry: float | None,
    pessimistic: float | None, optimistic: float | None,
) -> str:
    if not eligible:
        return "undetermined"
    current = float(price)
    if current <= candidate_entry and current <= pessimistic:
        return "candidate_buy_point"
    if current > optimistic:
        return "avoid"
    return "wait"


def value_bank(
    inputs: BankValuationInputs,
    policy: dict[str, Any],
    equity_policy: EquityPolicy,
    macro: dict[str, Any],
    *,
    premium: float | None = None,
    margin: float | None = None,
) -> dict[str, Any]:
    rf, erp, premium_value, margin_value, k = _rates(policy, equity_policy, macro, premium, margin)
    growth = policy["parameters"]["growth"]
    deduction = 1.0 if _asset_quality_deduction(inputs, policy) else 0.0
    deduct = float(policy["parameters"]["asset_quality_deduction"]["deduction"]) * deduction

    base_raw = _base_roe(inputs, policy)
    pessimistic_raw, decline_annual, decline_extrapolated = _pessimistic_roe(inputs, policy)
    optimistic_mode = policy["parameters"]["roe_optimistic"].get("mode", "5y_avg")
    optimistic_source = inputs.roe_3y_avg if optimistic_mode == "3y_avg" else inputs.roe_5y_avg
    roe = {
        "base": (base_raw - deduct) if base_raw is not None else None,
        "pessimistic": (pessimistic_raw - deduct) if pessimistic_raw is not None else None,
        "optimistic": (optimistic_source - deduct) if optimistic_source is not None else None,
    }
    g = {
        "base": _cap_growth(growth["base"], rf),
        "pessimistic": _cap_growth(growth["pessimistic"], rf),
        "optimistic": _cap_growth(growth["optimistic"], rf),
    }
    values, multiples = _values_and_multiples(inputs, roe, g, k)
    pb_current, implicit_return = _implicit_values(inputs, policy)
    base_value = values.get("base")
    pessimistic = values.get("pessimistic")
    optimistic = values.get("optimistic")
    candidate_entry, binding, threshold = _binding(base_value, pessimistic, margin_value)
    eligible, reasons = _eligibility(inputs, policy, values)
    conclusion = _conclusion(eligible, inputs.price, candidate_entry, pessimistic, optimistic)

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
        "roe": roe,
        "roe_latest": inputs.roe_latest,
        "decline_annual": decline_annual,
        "decline_extrapolated": decline_extrapolated,
        "pb_current": pb_current,
        "implicit_return": implicit_return,
        "implicit_return_vs_k": (
            implicit_return - k if implicit_return is not None else None
        ),
        "asset_quality_deduction": bool(deduction),
        "deduction": deduct,
        "growth": g,
        "risk_free": rf,
        "equity_risk_premium": erp,
        "bank_premium": premium_value,
        "cost_of_equity": k,
        "values": values,
        "multiples": multiples,
        "candidate_entry_price": candidate_entry,
        "binding_condition": binding,
        "threshold_price": threshold,
        "margin_of_safety": margin_value,
        "conclusion": conclusion,
        "reasons": reasons,
        "status": "complete" if eligible else ("insufficient_data" if not inputs.data_complete else "undetermined"),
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
    manifest = _manifest(base)
    name = str(manifest.get("current_inputs") or DEFAULT_INPUTS_FILE)
    return base / name


def current_history(base: Path | None = None) -> Path:
    base = directory(base)
    manifest = _manifest(base)
    name = str(manifest.get("current_history") or DEFAULT_HISTORY_FILE)
    return base / name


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


def implicit_return(code: str, price: float | None) -> float | None:
    row = _rows().get(str(code).zfill(6)) or {}
    latest_field = row.get("roe_latest") if row.get("roe_latest") not in (None, "") else row.get("roe_2025")
    if price is None or row.get("bvps") in (None, "") or latest_field in (None, ""):
        return None
    try:
        bvps = float(row["bvps"])
        latest_roe = float(latest_field)
        if bvps <= 0 or price <= 0:
            return None
        pb = price / bvps
        growth = float(load_policy()["parameters"]["implicit_return"]["growth"])
        return growth + (latest_roe - growth) / pb
    except (TypeError, ValueError, KeyError, ZeroDivisionError):
        return None


def implicit_return_line(code: str, price: float | None) -> str | None:
    value = implicit_return(code, price)
    if value is None:
        return None
    return (
        f"隐含长期回报率：约 {value:.1%}（假设净资产收益率保持最新水平、按现价买入；"
        "描述性，不参与结论）。"
    )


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
        return (
            f"历史位置：可用月末序列 {item['months']} 个月，不足 5 年，未计算分位。"
        )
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


def valuation_for(
    code: str,
    *,
    price: float | None = None,
    price_date: str | None = None,
):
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
        "grade": {"grade": "B", "margin_of_safety": valuation["margin_of_safety"]},
        "status": "complete",
        "snapshot_id": f"bank-valuation-v2.1:{hashlib.sha256(POLICY.read_bytes()).hexdigest()[:12]}",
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
    "BankValuationInputs", "DEFAULT_HISTORY_FILE", "DEFAULT_INPUTS_FILE", "POLICY",
    "POLICY_SCHEMA", "append_bank_formal", "bank_pool_codes", "current_history",
    "current_inputs", "directory", "implicit_return", "implicit_return_line",
    "ledger_record", "load_policy", "one_line", "position", "valuation_for", "value_bank",
]

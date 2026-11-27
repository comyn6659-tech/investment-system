"""银行专用估值 v2.2（修订 3）：按损失占拨备前利润的比例正常化，再算三档价值与买点线。

本模块只算数：正常化 ROE、悲观/乐观两档、三档价值、买点线、敏感度、市场隐含 ROE 与结论。
账本记录见 engine/valuation/bank_ledger.py，历史分位见 engine/valuation/bank_history.py；
卡片文字与记账分别由 engine/app 与 engine/ledger 负责。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from statistics import fmean
from typing import Any

from engine.pools.tables import read_table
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
TIER_LABELS = (("pessimistic", "悲观档"), ("base", "基准档"), ("optimistic", "乐观档"))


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
    """一家银行的损失率窗口与最新财年关键数；missing 非空时对应计算留空并写原因。"""

    loss_ratios: tuple[tuple[int, float], ...]
    average_ratio: float | None
    worst_ratio: float | None
    latest: dict[str, Any] | None
    latest_year: int | None
    ppop: float | None
    operate_profit: float | None
    eps_basic: float | None
    weighted_roe: float | None
    prior_weighted_roe: float | None
    prior_year: int | None
    gross_loans: float | None
    provision_ratio: float | None
    missing: tuple[str, ...]
    insufficient: bool


def _number(row: dict[str, Any] | None, key: str) -> float | None:
    return to_float(row.get(key)) if row is not None else None


def _percent(row: dict[str, Any] | None, key: str) -> float | None:
    """周期表里以百分数存的比率（拨贷比、加权 ROE，如 9.2 表示 9.2%）换成小数。"""
    value = _number(row, key)
    return value / 100.0 if value is not None else None


def _lazy_cycle_rows() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in read_table(CYCLE_TABLE):
        grouped.setdefault(str(row["code"]).zfill(6), []).append(row)
    return {code: sorted(rows, key=lambda item: int(item["fiscal_year"])) for code, rows in grouped.items()}


@lru_cache(maxsize=1)
def _cycle_rows() -> dict[str, list[dict[str, Any]]]:
    return _lazy_cycle_rows()


def _loss_ratio(row: dict[str, Any]) -> float | None:
    """当年损失率 ＝ 信用减值损失 ÷ 拨备前利润（PPOP ＝ 营业利润 ＋ 信用减值损失）。

    损失率分子分母同口径：收入与损失同比例，比“损失 ÷ 平均贷款”更能避开息差变化；
    PPOP 不为正时损失率没有意义，返回 None（该年不进入平均）。
    """
    loss = _number(row, "impairment_loss")
    operate = _number(row, "operate_profit")
    if loss is None or operate is None:
        return None
    ppop = operate + loss
    return loss / ppop if ppop > 0 else None


def _latest_year_fields(latest: dict[str, Any] | None, prior: dict[str, Any] | None,
                        missing: list[str]) -> dict[str, Any]:
    """最新财年与 3 年前那一年的关键字段；缺的写清缺哪项（不填补）。"""
    fields: dict[str, Any] = {
        "ppop": None, "operate_profit": None, "eps_basic": None, "gross_loans": None,
        "provision_ratio": None, "weighted_roe": None, "prior_weighted_roe": None,
    }
    if latest is None:
        missing.append("周期表没有这家银行")
        return fields
    year = int(latest["fiscal_year"])
    operate = _number(latest, "operate_profit")
    loss = _number(latest, "impairment_loss")
    if operate is None or loss is None:
        missing.append("最新财年营业利润或信用减值损失")
    else:
        fields["operate_profit"] = operate
        fields["ppop"] = operate + loss
    for key, label, column, reader in (
        ("eps_basic", "基本每股收益", "eps_basic", _number),
        ("gross_loans", "贷款总额", "gross_loans", _number),
        ("provision_ratio", "拨贷比", "loan_provision_ratio", _percent),
        ("weighted_roe", "加权 ROE", "weighted_roe", _percent),
    ):
        fields[key] = reader(latest, column)
        if fields[key] is None:
            missing.append(f"{year} 年{label}（{column}）")
    if prior is None:
        missing.append(f"{year - 3} 年加权 ROE（趋势外推用）")
    else:
        fields["prior_weighted_roe"] = _percent(prior, "weighted_roe")
        if fields["prior_weighted_roe"] is None:
            missing.append(f"{year - 3} 年加权 ROE（趋势外推用）")
    return fields


def _cycle_metrics(rows: list[dict[str, Any]], policy: dict[str, Any]) -> CreditCycle:
    node = policy["parameters"]["loss_ratio"]
    window = int(node["window_years"])
    min_years = int(node["min_years"])
    window_rows = rows[-window:]
    ratios = tuple(
        (int(row["fiscal_year"]), ratio)
        for row in window_rows
        if (ratio := _loss_ratio(row)) is not None
    )
    values = [ratio for _year, ratio in ratios]
    missing: list[str] = []
    latest = rows[-1] if rows else None
    latest_year = int(latest["fiscal_year"]) if latest else None
    prior = next(
        (row for row in rows if latest_year is not None and int(row["fiscal_year"]) == latest_year - 3),
        None,
    )
    fields = _latest_year_fields(latest, prior, missing)
    if len(ratios) < min_years:
        missing.append(f"可算损失率 {len(ratios)} 年（至少 {min_years} 年，窗口 {window} 年）")
    return CreditCycle(
        loss_ratios=ratios,
        average_ratio=fmean(values) if values else None,
        worst_ratio=max(values) if values else None,
        latest=latest,
        latest_year=latest_year,
        ppop=fields["ppop"],
        operate_profit=fields["operate_profit"],
        eps_basic=fields["eps_basic"],
        weighted_roe=fields["weighted_roe"],
        prior_weighted_roe=fields["prior_weighted_roe"],
        prior_year=latest_year - 3 if latest_year is not None else None,
        gross_loans=fields["gross_loans"],
        provision_ratio=fields["provision_ratio"],
        missing=tuple(dict.fromkeys(missing)),
        insufficient=len(ratios) < min_years,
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


def _normalized_profit(cycle: CreditCycle, book: float | None,
                       shares: float | None) -> dict[str, float | None]:
    """基准档的正常化利润与正常化 ROE（草案第 1 节）。

    正常化税前利润 ＝ min（最新 PPOP ×（1 − 平均损失率），最新实际营业利润）——只往下调；
    普通股正常化利润 ＝ 正常化税前利润 ×（基本每股收益 × 总股本 ÷ 最新实际营业利润）。
    """
    empty = {"pretax": None, "conversion": None, "profit": None, "normalized_roe": None}
    if any(value is None for value in (cycle.ppop, cycle.average_ratio, cycle.operate_profit,
                                       cycle.eps_basic, book, shares)):
        return empty
    if cycle.operate_profit <= 0 or book <= 0 or shares <= 0:
        return empty
    pretax = min(cycle.ppop * (1.0 - cycle.average_ratio), cycle.operate_profit)
    conversion = cycle.eps_basic * shares / cycle.operate_profit
    profit = pretax * conversion
    return {
        "pretax": pretax,
        "conversion": conversion,
        "profit": profit,
        "normalized_roe": profit / (book * shares) if book * shares > 0 else None,
    }


def _reported_roe(cycle: CreditCycle, book: float | None) -> float | None:
    """最新财年报告 ROE ＝ 基本每股收益 ÷ 普通股每股净资产（乐观档，草案第 3 节）。"""
    if cycle.eps_basic is None or book in (None, 0) or book < 0:
        return None
    return cycle.eps_basic / book


def _pessimistic_roe(cycle: CreditCycle, normalized_roe: float | None) -> tuple[float | None, bool]:
    """悲观 ROE：报告 ROE 近 3 年下滑时按同样幅度再外推一轮，否则＝正常化 ROE。

    返回（悲观 ROE，是否做了下滑外推）；3 年前或最新加权 ROE 缺失时不外推，由 missing 写明。
    """
    if normalized_roe is None:
        return None, False
    latest, prior = cycle.weighted_roe, cycle.prior_weighted_roe
    if latest is None or prior is None or latest >= prior:
        return normalized_roe, False
    return normalized_roe - (prior - latest), True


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


def _rates(policy: dict[str, Any], equity_policy: EquityPolicy, macro: dict[str, Any],
           premium: float | None) -> tuple[float, float, float, float]:
    rf = normalized_risk_free(equity_policy, macro)["normalized"]
    erp = equity_policy.value("discount_rate.equity_risk_premium")
    premium_value = float(policy["parameters"]["cost_of_equity"]["bank_premium"]
                          if premium is None else premium)
    return rf, erp, premium_value, rf + erp + premium_value


def _value_at(book: float | None, roe: float | None, k: float, g: float,
              years: int) -> float | None:
    """第 4 节的价值公式：ROE > k 时超额回报线性回落；0 < ROE ≤ k 时 B × ROE ÷ k；ROE ≤ 0 不给价。"""
    if book is None or roe is None or book <= 0:
        return None
    if roe <= 0:
        return None
    if roe <= k:
        return book * roe / k
    if years <= 0:
        return None
    excess = roe - k
    total = 0.0
    current = book
    for step in range(1, years + 1):
        weight = (years - step) / (years - 1) if years > 1 else 0.0
        total += excess * weight * current / (1.0 + k) ** step
        current *= 1.0 + g
    return book + total


def _three_values(book: float | None, stressed_book: float | None,
                  roes: dict[str, float | None], k: float, g: float,
                  years: int) -> dict[str, float | None]:
    return {
        "pessimistic": _value_at(stressed_book, roes.get("pessimistic"), k, g, years),
        "base": _value_at(book, roes.get("base"), k, g, years),
        "optimistic": _value_at(book, roes.get("optimistic"), k, g, years),
    }


def _sensitivities(policy: dict[str, Any], equity_policy: EquityPolicy, macro: dict[str, Any],
                   book: float | None, normalized_roe: float | None, g: float) -> dict[str, Any]:
    node = policy["parameters"]
    premium = float(node["cost_of_equity"]["bank_premium"])
    years = int(node["excess_return_falloff"]["years"])
    low, high = [float(item) for item in node["cost_of_equity"]["premium_sensitivity"]]
    short, long = [int(item) for item in node["excess_return_falloff"]["years_sensitivity"]]
    values: dict[str, float | None] = {}
    for label, premium_value in (("premium_low", low), ("premium_high", high)):
        k = _rates(policy, equity_policy, macro, premium_value)[3]
        values[label] = _value_at(book, normalized_roe, k, g, years)
    for label, falloff in (("falloff_short", short), ("falloff_long", long)):
        k = _rates(policy, equity_policy, macro, premium)[3]
        values[label] = _value_at(book, normalized_roe, k, g, falloff)
    return values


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
                 policy: dict[str, Any]) -> tuple[bool, list[str]]:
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


def _cycle_output(cycle: CreditCycle) -> dict[str, Any]:
    return {
        "years": len(cycle.loss_ratios),
        "start": cycle.loss_ratios[0][0] if cycle.loss_ratios else None,
        "end": cycle.loss_ratios[-1][0] if cycle.loss_ratios else None,
        "insufficient": cycle.insufficient,
        "loss_ratios": [[int(year), float(value)] for year, value in cycle.loss_ratios],
        "average_loss_ratio": cycle.average_ratio,
        "worst_loss_ratio": cycle.worst_ratio,
        "latest_year": cycle.latest_year,
        "ppop": cycle.ppop,
        "operate_profit": cycle.operate_profit,
        "eps_basic": cycle.eps_basic,
        "weighted_roe": cycle.weighted_roe,
        "prior_weighted_roe": cycle.prior_weighted_roe,
        "prior_year": cycle.prior_year,
        "gross_loans": cycle.gross_loans,
        "provision_ratio": cycle.provision_ratio,
        "missing": list(cycle.missing),
    }


def _implied_roe(book: float | None, price: float | None, k: float, g: float) -> float | None:
    """市场隐含长期 ROE ＝ g ＋ 市净率 ×（k − g）（草案第 7 节）。"""
    if book in (None, 0) or price is None or book <= 0:
        return None
    pb = price / book
    return g + pb * (k - g)


def value_bank(
    inputs: BankValuationInputs,
    policy: dict[str, Any],
    equity_policy: EquityPolicy,
    macro: dict[str, Any],
    *,
    premium: float | None = None,
    falloff_years: int | None = None,
) -> dict[str, Any]:
    """一家银行的三档价值、买点线、敏感度与结论；缺数时留空并写清原因。"""
    rf, erp, premium_value, k = _rates(policy, equity_policy, macro, premium)
    node = policy["parameters"]
    g = min(float(node["growth"]["base"]), rf)
    years = int(node["excess_return_falloff"]["years"] if falloff_years is None else falloff_years)
    cycle = _cycle_metrics(_cycle_rows().get(inputs.code, []), policy)
    book = _book_value(inputs)
    normalized = _normalized_profit(cycle, book, inputs.shares)
    reported = _reported_roe(cycle, book)
    pessimistic, trend_applied = _pessimistic_roe(cycle, normalized["normalized_roe"])
    stress = _stress_loss(cycle, policy, inputs.shares)
    stressed_book = book - stress if book is not None and stress is not None else None
    roes = {"pessimistic": pessimistic, "base": normalized["normalized_roe"], "optimistic": reported}
    values = _three_values(book, stressed_book, roes, k, g, years)
    threshold = values["pessimistic"]
    eligible, reasons = _eligibility(inputs, cycle, values, roes, book, policy)
    if stress is None:
        reasons.append("压力情景数据缺失（贷款总额或拨贷比），悲观档算不出")
    pb_current = (inputs.price / book
                  if inputs.price is not None and book not in (None, 0) else None)
    implied = _implied_roe(book, inputs.price, k, g)
    return {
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
        "cycle": _cycle_output(cycle),
        "normalized": normalized,
        "normalized_profit": normalized["profit"],
        "reported_roe": reported,
        "roe": roes,
        "pessimistic_trend_applied": trend_applied,
        "stress_loss_per_share": stress,
        "stressed_bvps": stressed_book,
        "values": values,
        "threshold_price": threshold,
        "binding_condition": "pessimistic_value" if threshold is not None else None,
        "margin_of_safety": None,
        "sensitivities": _sensitivities(policy, equity_policy, macro, book,
                                        normalized["normalized_roe"], g),
        "growth": g,
        "falloff_years": years,
        "falloff_applicable": normalized["normalized_roe"] is not None
        and normalized["normalized_roe"] > k,
        "risk_free": rf,
        "equity_risk_premium": erp,
        "bank_premium": premium_value,
        "cost_of_equity": k,
        "pb_current": pb_current,
        "implied_roe": implied,
        "tier_conclusion": _tier_conclusion(inputs.price, threshold, values["optimistic"]),
        "conclusion": _tier_conclusion(inputs.price, threshold, values["optimistic"])
        if eligible else "undetermined",
        "reasons": reasons,
        "status": _status(eligible, cycle, book, inputs.price),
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


def _input_rows() -> dict[str, dict[str, Any]]:
    return {str(row["code"]).zfill(6): row for row in read_table(current_inputs())}


def bank_pool_codes() -> set[str]:
    report = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
    return {str(row["code"]).zfill(6) for row in report["in_pool"]}


def valuation_for(code: str, *, price: float | None = None, price_date: str | None = None):
    """按仓库里的银行输入算一家银行；查不到这家银行返回 None。"""
    policy = load_policy(POLICY)
    equity_policy = load_equity_policy(EQUITY_POLICY)
    series = resolve_policy_series_file(
        equity_policy.node("discount_rate.risk_free")["series_file"], root=ROOT
    )
    macro = load_macro_series(series)
    row = _input_rows().get(str(code).zfill(6))
    if row is None:
        return None
    item = BankValuationInputs.from_row(row, in_bank_pool=str(code).zfill(6) in bank_pool_codes())
    if price is not None:
        item = replace(item, price=float(price), price_date=str(price_date or item.price_date or ""))
    return value_bank(item, policy, equity_policy, macro)


__all__ = [
    "BANK_VALUATION_DIR", "BINDING_TEXT", "BankValuationError", "BankValuationInputs",
    "CYCLE_TABLE", "CreditCycle", "DEFAULT_HISTORY_FILE", "DEFAULT_INPUTS_FILE", "POLICY",
    "POLICY_SCHEMA", "bank_pool_codes", "current_history", "current_inputs", "directory",
    "load_policy", "valuation_for", "value_bank",
]

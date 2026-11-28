"""银行周期表的读取与指标：损失率窗口、最差一年 ROE、最新财年关键数；只算数、不排字。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from statistics import fmean
from typing import Any

from engine.pools.tables import read_table
from engine.valuation.numbers import to_float

ROOT = Path(__file__).resolve().parent.parent.parent
CYCLE_TABLE = ROOT / "data" / "bank-pool" / "credit-cycle.csv.gz"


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
    worst_reported_roe: float | None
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
def cycle_rows() -> dict[str, list[dict[str, Any]]]:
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
    fields["eps_basic"] = _number(latest, "eps_basic")
    for key, label, column, reader in (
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


def cycle_metrics(rows: list[dict[str, Any]], policy: dict[str, Any]) -> CreditCycle:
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
    reported_roes = [
        roe for row in window_rows if (roe := _percent(row, "weighted_roe")) is not None
    ]
    if not reported_roes:
        missing.append(f"过去 {window} 年加权 ROE（最差年下限用）")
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
        worst_reported_roe=min(reported_roes) if reported_roes else None,
        gross_loans=fields["gross_loans"],
        provision_ratio=fields["provision_ratio"],
        missing=tuple(dict.fromkeys(missing)),
        insufficient=len(ratios) < min_years,
    )


def cycle_output(cycle: CreditCycle) -> dict[str, Any]:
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
        "worst_reported_roe": cycle.worst_reported_roe,
        "gross_loans": cycle.gross_loans,
        "provision_ratio": cycle.provision_ratio,
        "missing": list(cycle.missing),
    }



__all__ = ["CYCLE_TABLE", "CreditCycle", "cycle_metrics", "cycle_output", "cycle_rows"]

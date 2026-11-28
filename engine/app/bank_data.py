"""银行数据读取：输入表、归母净资产、关键指标、所有制与卡片要用的全部银行数字。

估值由 engine/valuation/bank.py 算，本模块只把固定表读出来，不排卡片文字、不写账本。
"""

from __future__ import annotations

import csv
import gzip
from typing import Any

from engine.app.paths import BANK_INDICATORS, BANK_INPUTS, BANK_OWNERSHIP, BANK_SNAPSHOT
from engine.pools import read_table
from engine.valuation.bank import valuation_for as bank_valuation_for
from engine.valuation.numbers import to_float


def bank_equity(service, code: str) -> float | None:
    if not hasattr(service, "_bank_balance"):
        service._bank_balance = {
            str(row["SECURITY_CODE"]).zfill(6): row
            for row in read_table(BANK_SNAPSHOT / "balance-2025.csv.gz")
        }
    row = service._bank_balance.get(code) or {}
    value = row.get("TOTAL_PARENT_EQUITY")
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def bank_indicator(service, code: str) -> dict[str, Any]:
    """最新一期银行指标；当期缺的字段用最近一期有值的补，并记下补的日期。"""
    if not hasattr(service, "_bank_indicator_rows"):
        grouped: dict[str, list[dict]] = {}
        for row in read_table(BANK_INDICATORS):
            grouped.setdefault(str(row.get("code")).zfill(6), []).append(row)
        latest: dict[str, dict] = {}
        fill_fields = ("npl_ratio", "provision_coverage", "core_tier1_ratio")
        for key, items in grouped.items():
            items.sort(key=lambda row: str(row.get("report_date") or ""))
            current = dict(items[-1])
            for field in fill_fields:
                if current.get(field) not in (None, ""):
                    continue
                for previous in reversed(items[:-1]):
                    if previous.get(field) not in (None, ""):
                        current[field] = previous[field]
                        current[f"{field}_fallback_date"] = previous.get("report_date")
                        break
            latest[key] = current
        service._bank_indicator_rows = latest
    return service._bank_indicator_rows.get(code) or {}


def bank_ownership(service, code: str) -> str | None:
    if not hasattr(service, "_bank_ownership_map"):
        service._bank_ownership_map = {
            str(row["code"]).zfill(6): str(row.get("ownership") or "")
            for row in read_table(BANK_OWNERSHIP)
        }
    return service._bank_ownership_map.get(code)


def bank_inputs(service) -> dict[str, dict]:
    if not hasattr(service, "_bank_rows"):
        with gzip.open(BANK_INPUTS, "rt", encoding="utf-8") as handle:
            service._bank_rows = {str(row["code"]).zfill(6): row for row in csv.DictReader(handle)}
    return service._bank_rows


def _bank_equity_basis(service, code: str, inputs: dict | None) -> tuple[float | None, str]:
    """归属母公司净资产；缺年报数时按「净利润 ÷ 加权 ROE」推算并注明口径。"""
    equity = bank_equity(service, code)
    if equity is not None or not inputs:
        return equity, "2025 年报归母净资产"
    net_profit = to_float(inputs.get("base_net_profit"))
    roe = to_float(inputs.get("roe_latest"))
    if net_profit is None or roe is None or roe <= 0:
        return None, "2025 年报归母净资产"
    return net_profit / roe, "2025 归母净利润 ÷ 加权净资产收益率推算"


def _bank_return_metrics(
    inputs: dict | None, *, price: float | None, shares: float | None
) -> tuple[float | None, float | None]:
    """股息率与最新 ROE：输入不全就留空，不做近似，也不吞掉说不清的错误。"""
    dividend_yield = None
    roe = None
    if not inputs:
        return dividend_yield, roe
    net_profit = to_float(inputs.get("base_net_profit"))
    payout = to_float(inputs.get("payout_3y"))
    if net_profit is None or payout is None:
        return dividend_yield, roe
    roe = to_float(inputs.get("roe_latest"))
    if price and shares:
        dividend_yield = (net_profit / shares) * payout / price
    return dividend_yield, roe


def bank_basics(service, code: str, inputs: dict | None, in_pool: bool) -> dict[str, Any]:
    """一张卡片要用的全部银行数字：价格、股本、净资产、估值、市净率、股息率与关键指标。"""
    quote = service.market.quote_for(code)
    price = quote.get("price") or (float(inputs["price"]) if inputs and inputs.get("price") else None)
    price_date = quote.get("price_date") or (inputs.get("price_date") if inputs else None)
    shares = (
        float(inputs["shares"])
        if inputs and inputs.get("shares")
        else service.market.batch.shares_for(code)
    )
    equity, equity_basis = _bank_equity_basis(service, code, inputs)
    dividend_yield, roe = _bank_return_metrics(inputs, price=price, shares=shares)
    valuation = bank_valuation_for(
        code, price=price, price_date=price_date, analysis_date=service.analysis_date,
    )
    bank_row = service.pool_rows["bank"].get(code) or {}
    indicator = bank_indicator(service, code)
    ownership = (
        bank_ownership(service, code)
        or bank_row.get("ownership")
        or service.ownership.get(code)
        or "未标记"
    )
    return {
        "inputs": inputs,
        "in_pool": in_pool,
        "price": price,
        "price_date": price_date,
        "shares": shares,
        "equity": equity,
        "equity_basis": equity_basis,
        "valuation": valuation,
        "bvps": (valuation or {}).get("bvps") or to_float((inputs or {}).get("bvps")),
        "pb": (
            price / float((valuation or {}).get("bvps"))
            if price is not None and (valuation or {}).get("bvps") else None
        ),
        "dividend_yield": dividend_yield,
        "roe": roe,
        "indicator": indicator,
        "npl": indicator.get("npl_ratio") or bank_row.get("npl_ratio"),
        "provision": indicator.get("provision_coverage") or bank_row.get("provision_coverage"),
        "cet1": indicator.get("core_tier1_ratio") or bank_row.get("core_tier1_ratio"),
        "ownership": ownership,
    }


__all__ = [
    "bank_basics",
    "bank_equity",
    "bank_indicator",
    "bank_inputs",
    "bank_ownership",
]

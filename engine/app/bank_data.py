"""银行数据读取：输入表、关键指标、所有制与卡片要用的全部银行数字。

估值由 engine/valuation/bank.py 算，本模块只把固定表读出来，不排卡片文字、不写账本。
"""

from __future__ import annotations

from typing import Any

from engine.app.paths import BANK_INDICATORS, BANK_OWNERSHIP
from engine.pools import read_table
from engine.valuation.bank import valuation_for as bank_valuation_for
from engine.valuation.bank_table import input_rows
from engine.valuation.numbers import to_float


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
    """银行估值输入：与估值、报告同一份当前输入表（价格口径不分叉）。"""
    if not hasattr(service, "_bank_rows"):
        service._bank_rows = input_rows()
    return service._bank_rows


def bank_basics(service, code: str, inputs: dict | None, in_pool: bool) -> dict[str, Any]:
    """一张卡片要用的全部银行数字：价格、股本、估值、市净率、股息率与关键指标。"""
    quote = service.market.quote_for(code)
    price = quote.get("price") or (float(inputs["price"]) if inputs and inputs.get("price") else None)
    price_date = quote.get("price_date") or (inputs.get("price_date") if inputs else None)
    shares = (
        float(inputs["shares"])
        if inputs and inputs.get("shares")
        else service.market.batch.shares_for(code)
    )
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
        "valuation": valuation,
        "bvps": (valuation or {}).get("bvps") or to_float((inputs or {}).get("bvps")),
        "pb": (valuation or {}).get("pb"),
        "dividend_yield": (valuation or {}).get("dy"),
        "dividend_as_of": ((valuation or {}).get("history") or {}).get("dy_month"),
        "indicator": indicator,
        "npl": indicator.get("npl_ratio") or bank_row.get("npl_ratio"),
        "provision": indicator.get("provision_coverage") or bank_row.get("provision_coverage"),
        "cet1": indicator.get("core_tier1_ratio") or bank_row.get("core_tier1_ratio"),
        "ownership": ownership,
    }


__all__ = [
    "bank_basics",
    "bank_indicator",
    "bank_inputs",
    "bank_ownership",
]

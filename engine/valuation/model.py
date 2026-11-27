"""估值内核的纯数学实现：折现现值与「企业价值 → 普通股价值」的桥接校验。

两层价值的现金流由 `engine.valuation.two_layer` 生成，这里只提供可复用的折现与桥接基元。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from engine.valuation import errors as e
from engine.valuation.errors import ValuationError


def _require_finite(value: float, *, code: str, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValuationError(code, f"{field} 必须是数值，实际 {value!r}")
    out = float(value)
    if out != out or out in (float("inf"), float("-inf")):
        raise ValuationError(code, f"{field} 必须有限，实际 {value!r}")
    return out


def check_rate(rate: float, *, field: str = "rate") -> float:
    """校验折现率：有限且大于 -100%。"""
    value = _require_finite(rate, code=e.RATE_NOT_FINITE, field=field)
    if value <= -1.0:
        raise ValuationError(e.RATE_OUT_OF_RANGE, f"{field} 必须大于 -100%，实际 {value!r}")
    return value


def check_series(cash_flows: Sequence[float], *, field: str = "cash_flow") -> list[float]:
    """校验现金流序列非空且元素有限。"""
    if not cash_flows:
        raise ValuationError(e.EMPTY_CASH_FLOW_SERIES, f"{field} 序列为空")
    return [
        _require_finite(cf, code=e.CASH_FLOW_NOT_FINITE, field=f"{field}[{i}]")
        for i, cf in enumerate(cash_flows)
    ]


def present_value(cash_flows: Sequence[float], rate: float) -> float:
    """有限期现金流现值，首期 t=1。"""
    rate = check_rate(rate)
    flows = check_series(cash_flows)
    total = 0.0
    for index, flow in enumerate(flows, start=1):
        total += flow / (1.0 + rate) ** index
    return total


@dataclass(frozen=True)
class EquityBridge:
    """企业价值 → 归属普通股东价值的桥接项。"""

    debt: float = 0.0
    cash: float = 0.0
    non_operating_assets: float = 0.0
    minority_interest: float = 0.0
    preferred_equity: float = 0.0
    shares: float = 0.0

    def __post_init__(self) -> None:
        for name in ("debt", "cash", "non_operating_assets", "minority_interest", "preferred_equity"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValuationError(e.BRIDGE_ITEM_INVALID, f"{name} 必须是数值，实际 {value!r}")
            if value != value or value in (float("inf"), float("-inf")):
                raise ValuationError(e.BRIDGE_ITEM_INVALID, f"{name} 必须有限，实际 {value!r}")
            if value < 0:
                raise ValuationError(
                    e.BRIDGE_ITEM_INVALID,
                    f"{name} 不能为负（{value!r}）：符号由桥接公式固定，负值请检查口径",
                )
        if self.shares is None or self.shares != self.shares:
            raise ValuationError(e.SHARE_COUNT_INVALID, "股数缺失")
        if not isinstance(self.shares, (int, float)) or self.shares <= 0:
            raise ValuationError(e.SHARE_COUNT_INVALID, f"股数必须为正，实际 {self.shares!r}")

    @property
    def net_debt(self) -> float:
        return self.debt - self.cash

    def equity_value(self, enterprise_value: float) -> float:
        return (
            enterprise_value - self.debt + self.cash + self.non_operating_assets
            - self.minority_interest - self.preferred_equity
        )

    def value_per_share(self, enterprise_value: float) -> float:
        return self.equity_value(enterprise_value) / self.shares


__all__ = ["EquityBridge", "check_rate", "check_series", "present_value"]

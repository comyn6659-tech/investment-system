"""银行价值的每股价值公式与市场隐含指标：只算数，不读数据、不排文字。

第 4 节公式（三档共用）与草案修订 4 第 5 条的两个隐含指标都在这里；
银行三档价值的组装见 engine/valuation/bank.py。
"""

from __future__ import annotations


def value_at(book: float | None, roe: float | None, k: float, g: float,
             years: int) -> float | None:
    """第 4 节的价值公式：ROE > k 时超额回报线性回落；0 < ROE ≤ k 时 B × ROE ÷ k；ROE ≤ 0 不给价。"""
    if book is None or roe is None or book <= 0 or roe <= 0:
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


def _bisect(function, low: float, high: float, target: float, *, increasing: bool) -> float | None:
    """二分求 function(x) ＝ target；function 在区间上单调（increasing 指明方向）。"""
    for _ in range(100):
        middle = (low + high) / 2.0
        value = function(middle)
        if value is None:
            return None
        below = value < target if increasing else value > target
        if below:
            low = middle
        else:
            high = middle
    return (low + high) / 2.0


def market_implied_roe(book: float | None, price: float | None, k: float, g: float,
                       years: int) -> float | None:
    """市场隐含 ROE：解「价值（B，ROE）＝ 现价」；ROE ≤ k 时即 市净率 × k（修订 4 第 5 条）。"""
    if book in (None, 0) or price is None or book <= 0 or price <= 0:
        return None
    target = price / book

    def value(roe: float) -> float | None:
        return value_at(1.0, roe, k, g, years)

    high = 1.0
    while value(high) is not None and value(high) < target and high < 8.0:
        high *= 2.0
    if value(high) is None or value(high) < target:
        return None
    return _bisect(value, 0.0, high, target, increasing=True)


def market_implied_cost(book: float | None, price: float | None, base_roe: float | None,
                        g: float, years: int) -> float | None:
    """市场隐含资金成本：解「价值（B，基准 ROE，k）＝ 现价」得到的 k（修订 4 第 5 条）。"""
    if (book in (None, 0) or price is None or book <= 0 or price <= 0
            or base_roe is None or base_roe <= 0):
        return None
    target = price / book

    def value(k: float) -> float | None:
        return value_at(1.0, base_roe, k, g, years)

    low = 1e-9
    if value(low) is None or value(low) < target:
        return None
    high = 1.0
    while value(high) is not None and value(high) > target and high < 8.0:
        high *= 2.0
    if value(high) is None or value(high) > target:
        return None
    return _bisect(value, low, high, target, increasing=False)


__all__ = ["market_implied_cost", "market_implied_roe", "value_at"]

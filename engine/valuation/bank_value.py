"""银行价值的每股价值公式、ROE 正常化与市场隐含指标：只算数，不读数据、不排文字。

第 4 节公式（三档共用）、v2.2 的损失率正常化、v2.3 的最差年下限与两个隐含指标都在这里；
银行三档价值的组装见 engine/valuation/bank.py，k 锚定的反解见 engine/valuation/bank_anchor.py。
"""

from __future__ import annotations


def normalized_roe(reported_roe: float | None, ppop: float | None,
                   operate_profit: float | None,
                   average_loss_ratio: float | None) -> float | None:
    """v2.2 正常化 ROE（草案修订 4 第 1 条）：报告 ROE × 正常化税前利润 ÷ 最新营业利润。"""
    pretax = normalize_pretax(ppop, operate_profit, average_loss_ratio)
    if pretax is None or reported_roe is None:
        return None
    return reported_roe * pretax / operate_profit


def normalize_pretax(ppop: float | None, operate_profit: float | None,
                     average_loss_ratio: float | None) -> float | None:
    """正常化税前利润（＝ min（PPOP ×（1 − 平均损失率），最新营业利润））；缺一项就算不出。"""
    if any(value is None for value in (ppop, operate_profit, average_loss_ratio)):
        return None
    if operate_profit <= 0:
        return None
    return min(ppop * (1.0 - average_loss_ratio), operate_profit)


def base_roe_with_floor(reported_roe: float | None, normalized: float | None,
                        worst_reported_roe: float | None) -> float | None:
    """v2.3 基准 ROE（草案第一节第 2 条）：min（报告 ROE，max（正常化 ROE，过去 10 年最差一年））。"""
    if reported_roe is None or normalized is None:
        return None
    floor = normalized if worst_reported_roe is None else max(normalized, worst_reported_roe)
    return min(reported_roe, floor)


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


def implied_cost(pb: float | None, roe: float | None, g: float, years: int,
                 *, low: float, high: float) -> float | None:
    """按正式估值公式反解隐含 k：value（1，ROE，k）＝ 市净率。

    二分区间由调用方从规则文件给出；模型价值上限仍低于股价（解在区间下限以下）时取
    下限、高于股价（解在区间上限以上）时取上限，表示隐含 k 落在可解区间之外。
    """
    if pb is None or roe is None or pb <= 0 or roe <= 0:
        return None
    floor_value = value_at(1.0, roe, low, g, years)
    ceiling_value = value_at(1.0, roe, high, g, years)
    if floor_value is None or ceiling_value is None:
        return None
    if floor_value < pb:
        return low
    if ceiling_value > pb:
        return high

    def price_at(k: float) -> float | None:
        return value_at(1.0, roe, k, g, years)

    return _bisect(price_at, low, high, pb, increasing=False)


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


__all__ = [
    "base_roe_with_floor",
    "implied_cost",
    "market_implied_cost",
    "market_implied_roe",
    "normalize_pretax",
    "normalized_roe",
    "value_at",
]

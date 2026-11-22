"""财务报告期的口径处理。

原始报表是**年初至报告期末的累计数**。这里只做三件事：

1. 识别报告期类型（一季 / 半年 / 三季 / 年报）；
2. 在口径可比的前提下推导 TTM：`最新累计 + 上年年报 − 上年同期累计`；
3. 明确拒绝「把季报乘系数当年报」这类强行年化。

缺少必要比较期时，一律返回失败并说明缺哪一期，不猜、不插值、不年化。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from engine.valuation import errors as e
from engine.valuation.errors import ValuationError


Q1 = "q1"
H1 = "h1"
Q3 = "q3"
ANNUAL = "annual"

_QUARTER_BY_MONTH_DAY = {
    (3, 31): Q1,
    (6, 30): H1,
    (9, 30): Q3,
    (12, 31): ANNUAL,
}


@dataclass(frozen=True, order=True)
class FiscalPeriod:
    period_end: str  # YYYY-MM-DD
    fiscal_year: int
    kind: str

    @property
    def month_day(self) -> tuple[int, int]:
        day = date.fromisoformat(self.period_end)
        return (day.month, day.day)

    def to_dict(self) -> dict[str, object]:
        return {
            "period_end": self.period_end,
            "fiscal_year": self.fiscal_year,
            "kind": self.kind,
        }


def parse_period(period_end: str) -> FiscalPeriod:
    """把 YYYY-MM-DD 解析为报告期；不认识的月末日期直接拒绝。"""
    try:
        day = date.fromisoformat(str(period_end)[:10])
    except ValueError as exc:
        raise ValuationError(e.MODEL_INPUT_MISSING, f"无法解析报告期 {period_end!r}") from exc
    kind = _QUARTER_BY_MONTH_DAY.get((day.month, day.day))
    if kind is None:
        raise ValuationError(
            e.MODEL_INPUT_MISSING,
            f"报告期 {period_end!r} 不是标准的季末/半年末/年末日期，口径无法确认",
        )
    return FiscalPeriod(period_end=day.isoformat(), fiscal_year=day.year, kind=kind)


def annual_periods(period_ends: list[str]) -> list[FiscalPeriod]:
    out = [parse_period(p) for p in period_ends]
    return sorted([p for p in out if p.kind == ANNUAL], reverse=True)

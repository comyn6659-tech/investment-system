"""估值输入的市场部分：财报批量快照、当日行情、是否用实时价；问答与监测共用这一份取数。

三个命令都不各自读行情：`AskService` 与监测的结论复核都从这里拿同一个 `MarketContext`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.data import quotes
from engine.valuation.batch import BatchStore

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY_PATH = ROOT / "data" / "policies" / "equity-policy-v1.3.json"
MACRO_PATH = ROOT / "data" / "macro" / "cn-10y-yield.json"


class MarketContext:
    """估值批次、当日行情、是否用实时价：问答卡片与监测复核共用同一份取数口径。"""

    def __init__(self, *, use_live_quotes: bool = True, batch: BatchStore | None = None):
        self.use_live_quotes = use_live_quotes
        self._batch = batch
        self._quote_rows: dict[str, dict] | None = None

    @property
    def batch(self) -> BatchStore:
        if self._batch is None:
            self._batch = BatchStore()
        return self._batch

    @property
    def quote_rows(self) -> dict[str, dict]:
        """当天行情快照；快照损坏时按批量快照里的价格估值（与卡片口径一致）。"""
        if self._quote_rows is None:
            try:
                self._quote_rows = quotes.latest_quotes()
            except Exception:  # noqa: BLE001 - 行情快照损坏时回退到批量快照价格
                self._quote_rows = {}
        return self._quote_rows

    def quote_for(self, code: str) -> dict[str, Any]:
        """该公司本次估值用的行情；不用实时行情时为空。"""
        return (self.quote_rows.get(code) or {}) if self.use_live_quotes else {}

    def reset(self) -> None:
        """丢弃批次与行情缓存：页面检测到新快照时调用。"""
        self._batch = None
        self._quote_rows = None


__all__ = ["MACRO_PATH", "POLICY_PATH", "MarketContext"]

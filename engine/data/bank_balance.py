"""银行资产负债表取数：东方财富 F10 银行模板（companyType=3）的归母净资产、其他权益工具与股本。

批量财务快照的通用资产负债表里没有银行，所以银行每股净资产要单独取。这里只取
`TOTAL_PARENT_EQUITY`、`OTHER_EQUITY_TOOL`、`SHARE_CAPITAL` 与 `REPORT_DATE`；
取不到的字段留空，由调用方决定是否算失败，不在取数层填补或估算。
"""

from __future__ import annotations

from typing import Any, Callable

from engine.data.http import get_json

F10_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew"
COMPANY_TYPE_BANK = "3"
FIELDS = ("TOTAL_PARENT_EQUITY", "OTHER_EQUITY_TOOL", "SHARE_CAPITAL")
COLUMNS = ["code", "report_date", "parent_equity", "other_equity_tool", "share_capital"]
SOURCE_ID = "eastmoney.f10.balance"


class BankBalanceError(RuntimeError):
    """银行资产负债表取数失败：消息里带代码与报告期。"""


def _symbol(code: str) -> str:
    code = str(code).zfill(6)
    return ("SH" if code.startswith("6") else "SZ") + code


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _day(value: Any) -> str:
    return str(value or "")[:10]


def fetch_balance(
    code: str, period: str, *, get: Callable[..., Any] | None = None, timeout: int = 60,
) -> dict[str, Any] | None:
    """一家银行一个报告期的资产负债表字段；接口没有该期数据时返回 None。"""
    fetch = get or get_json
    try:
        payload = fetch(
            F10_URL,
            {
                "companyType": COMPANY_TYPE_BANK,
                "reportDateType": "0",
                "reportType": "1",
                "dates": str(period),
                "code": _symbol(code),
            },
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 带上代码与报告期，便于定位
        raise BankBalanceError(
            f"{str(code).zfill(6)} {period} 银行资产负债表取数失败：{type(exc).__name__}: {exc}"
        ) from exc
    rows = [row for row in payload.get("data") or [] if _day(row.get("REPORT_DATE")) == str(period)]
    if not rows:
        return None
    row = rows[0]
    return {
        "code": str(code).zfill(6),
        "report_date": _day(row.get("REPORT_DATE")),
        "parent_equity": _number(row.get("TOTAL_PARENT_EQUITY")),
        "other_equity_tool": _number(row.get("OTHER_EQUITY_TOOL")),
        "share_capital": _number(row.get("SHARE_CAPITAL")),
    }


class EastmoneyBankBalanceSource:
    """联网版银行资产负债表取数；测试用同名的假 source 替换。"""

    def __init__(self, *, timeout: int = 60):
        self.timeout = int(timeout)

    def fetch_balance(self, code: str, period: str) -> dict[str, Any] | None:
        return fetch_balance(code, period, timeout=self.timeout)


__all__ = [
    "COLUMNS",
    "COMPANY_TYPE_BANK",
    "EastmoneyBankBalanceSource",
    "F10_URL",
    "FIELDS",
    "SOURCE_ID",
    "BankBalanceError",
    "fetch_balance",
]

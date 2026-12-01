"""财报季批量取数：东方财富按报告期的三张合并报表与分红方案（分页）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from engine.clock import now as clock_now
from engine.data.http import get_json
from engine.monitor.batch import STATEMENT_KINDS

DATA_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
CODE_RANGES = (
    ("SZ", '(SECURITY_CODE<"400000")'),
    ("SH", '(SECURITY_CODE>="600000")(SECURITY_CODE<"700000")'),
)
DIVIDEND_COLUMNS = [
    "SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "REPORT_DATE",
    "PRETAX_BONUS_RMB", "TOTAL_SHARES", "ASSIGN_PROGRESS", "IMPL_PLAN_PROFILE",
    "NOTICE_DATE", "PLAN_NOTICE_DATE",
]
SHARE_COLUMNS = ["SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "END_DATE", "TOTAL_SHARES"]


class EastmoneyEarningsSource:
    def __init__(self, *, now: datetime | None = None, timeout: int = 60):
        self.clock = clock_now(default=now)
        self.timeout = int(timeout)

    def fetch_statement(self, statement: str, period: str) -> list[dict[str, Any]]:
        if statement not in STATEMENT_KINDS:
            raise ValueError(f"未知报表：{statement}")
        _kind, columns, report_name = STATEMENT_KINDS[statement]
        rows: list[dict[str, Any]] = []
        for _venue, code_filter in CODE_RANGES:
            page = 1
            while page <= 30:
                payload = get_json(
                    DATA_URL,
                    {
                        "reportName": report_name,
                        "columns": ",".join(columns),
                        "pageSize": "500",
                        "pageNumber": str(page),
                        "source": "WEB",
                        "client": "WEB",
                        "filter": f"(REPORT_DATE='{period}'){code_filter}",
                        "sortColumns": "SECURITY_CODE",
                        "sortTypes": "1",
                    },
                    timeout=self.timeout,
                )
                data = (payload.get("result") or {}).get("data") or []
                if not data:
                    break
                rows.extend(data)
                if len(data) < 500:
                    break
                page += 1
        by_code: dict[str, dict[str, Any]] = {}
        for row in rows:
            secucode = str(row.get("SECUCODE") or "")
            if not (secucode.endswith(".SH") or secucode.endswith(".SZ")):
                continue
            code = str(row.get("SECURITY_CODE") or "").zfill(6)
            item = {column: row.get(column) for column in columns}
            item["SECURITY_CODE"] = code
            by_code[code] = item
        return [by_code[code] for code in sorted(by_code)]

    def fetch_shares(self) -> list[dict[str, Any]]:
        """最近一期股本变动（END_DATE ≤ 今天）：code、name、end_date、total_shares。

        股本不随行情更新，财报季刷新快照时一起重抓，除权后估值才不会用旧股本。
        """
        cutoff = f"{self.clock.year - 1}-01-01"
        latest: dict[str, dict[str, Any]] = {}
        for _venue, code_filter in CODE_RANGES:
            page = 1
            while page <= 30:
                payload = get_json(
                    DATA_URL,
                    {
                        "reportName": "RPT_F10_EH_EQUITY",
                        "columns": ",".join(SHARE_COLUMNS),
                        "pageSize": "500",
                        "pageNumber": str(page),
                        "source": "WEB",
                        "client": "WEB",
                        "filter": f"(END_DATE>='{cutoff}'){code_filter}",
                        "sortColumns": "SECURITY_CODE,END_DATE",
                        "sortTypes": "1,-1",
                    },
                    timeout=self.timeout,
                )
                result = payload.get("result") or {}
                data = result.get("data") or []
                if not data:
                    break
                for row in data:
                    secucode = str(row.get("SECUCODE") or "")
                    if not (secucode.endswith(".SH") or secucode.endswith(".SZ")):
                        continue
                    day = str(row.get("END_DATE") or "")[:10]
                    if not day or day > self.clock.date().isoformat():
                        continue
                    code = str(row.get("SECURITY_CODE") or "").zfill(6)
                    previous = latest.get(code)
                    if previous is None or day > str(previous.get("end_date") or ""):
                        latest[code] = {
                            "code": code,
                            "name": row.get("SECURITY_NAME_ABBR") or "",
                            "end_date": day,
                            "total_shares": row.get("TOTAL_SHARES"),
                        }
                pages = int(result.get("pages") or 1)
                if page >= pages or len(data) < 500:
                    break
                page += 1
        return [latest[code] for code in sorted(latest)]

    def fetch_dividends(self, period: str) -> list[dict[str, Any]]:
        """按报告期取全市场分红方案；同一公司同一报告期保留最新公告。"""
        rows: list[dict[str, Any]] = []
        page = 1
        while page <= 30:
            payload = get_json(
                DATA_URL,
                {
                    "reportName": "RPT_SHAREBONUS_DET",
                    "columns": ",".join(DIVIDEND_COLUMNS),
                    "pageSize": "500",
                    "pageNumber": str(page),
                    "source": "WEB",
                    "client": "WEB",
                    "filter": f"(REPORT_DATE='{period}')",
                    "sortColumns": "SECURITY_CODE",
                    "sortTypes": "1",
                },
                timeout=self.timeout,
            )
            data = (payload.get("result") or {}).get("data") or []
            if not data:
                break
            for row in data:
                secucode = str(row.get("SECUCODE") or "")
                if not (secucode.endswith(".SH") or secucode.endswith(".SZ")):
                    continue
                item = {column: row.get(column) for column in DIVIDEND_COLUMNS}
                item["SECURITY_CODE"] = str(row.get("SECURITY_CODE") or "").zfill(6)
                rows.append(item)
            if len(data) < 500:
                break
            page += 1
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (str(row.get("SECURITY_CODE")), str(row.get("IMPL_PLAN_PROFILE") or row.get("PRETAX_BONUS_RMB")))
            previous = by_key.get(key)
            if previous is None or str(row.get("NOTICE_DATE") or "") >= str(previous.get("NOTICE_DATE") or ""):
                by_key[key] = row
        return sorted(by_key.values(), key=lambda item: (str(item.get("SECURITY_CODE")), str(item.get("IMPL_PLAN_PROFILE") or "")))


__all__ = ["EastmoneyEarningsSource"]

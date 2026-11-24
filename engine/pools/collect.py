"""年度建池取数：复用财报季与红线周扫已有的全市场接口，产出快照表。

- 三大报表与分红：`EastmoneyEarningsSource`（财报季刷新同一实现，按报告期分页）；
- 行业：东方财富业绩报表 `RPT_LICO_FN_CPD`；
- 银行专项指标：东方财富 F10 `RPT_F10_FINANCE_MAINFINADATA`；同一批年报顺带补齐
  `data/bank-pool/credit-cycle.csv.gz`（银行周期表，只追加新年份）；
- 治理三项：`EastmoneySource`（红线周扫同一取数与判定实现）。
本模块只取数与落表，不做入池判断。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from engine.monitor.batch import BALANCE_COLUMNS, CASHFLOW_COLUMNS, INCOME_COLUMNS
from engine.monitor.earnings_source import EastmoneyEarningsSource
from engine.monitor.models import GovernanceFacts
from engine.monitor.redline import audit_years
from engine.data.http import get_json
from engine.monitor.sources import EastmoneySource
from engine.pools.progress import progress
from engine.pools.tables import read_table, write_table

DATA_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
AUDIT_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew"
BANK_COLUMNS = [
    "code", "report_date", "report_type", "roe_weighted", "parent_netprofit",
    "npl_ratio", "provision_coverage", "core_tier1_ratio", "tier1_ratio",
    "capital_adequacy_ratio", "net_interest_margin", "source_id", "source_url", "fetched_at",
]
AUDIT_COLUMNS = ["code", "fiscal_year", "opinion_type", "source_id", "source_url", "fetched_at"]
PENALTY_COLUMNS = [
    "code", "event_date", "event_type", "title", "subject", "subject_role",
    "subject_basis", "reason", "doc_no", "url", "info_disclosure", "regulator",
    "counted", "subject_unknown", "source_id", "fetched_at",
]
PLEDGE_COLUMNS = [
    "code", "subject", "subject_role", "holdings", "pledged_shares", "pledge_ratio",
    "concert_parties", "detail", "report_date", "source_id", "source_url", "note", "fetched_at",
]
COVERAGE_COLUMNS = [
    "code", "audit_available", "penalty_available", "pledge_available",
    "penalty_subject_unknown", "audit_years", "notes",
]
UNIVERSE_COLUMNS = ["code", "name", "exchange", "board", "listing_date", "industry_csrc"]
INDUSTRY_COLUMNS = ["code", "industry", "board_name"]


def _board_for(code: str) -> str:
    if code.startswith(("688", "689")):
        return "科创板"
    if code.startswith(("300", "301")):
        return "创业板"
    return "主板"


def _exchange_for(code: str) -> str:
    return "SH" if code.startswith("6") else "SZ"


def _write(path: Path, rows: Iterable[Mapping[str, Any]], columns: list[str], metadata: dict[str, Any]) -> Path:
    write_table(path, rows, columns, metadata=metadata)
    return path


class MarketSource:
    """真实取数源；同一次年度重建里按报告期/代码缓存，避免三池重复抓取。"""

    def __init__(self, *, now: datetime):
        self.clock = now
        self.fetched_at = now.isoformat(timespec="seconds")
        self._earnings = EastmoneyEarningsSource(now=now)
        self._cache: dict[tuple[str, str], list[dict]] = {}
        self._governance_cache: dict[str, GovernanceFacts] = {}
        self._local = threading.local()

    # --- 财报与分红（财报季刷新同一实现） ---------------------------------
    def fetch_statement(self, statement: str, period: str) -> list[dict]:
        key = ("statement", f"{statement}:{period}")
        if key not in self._cache:
            self._cache[key] = self._earnings.fetch_statement(statement, period)
        return self._cache[key]

    def fetch_dividends(self, period: str) -> list[dict]:
        key = ("dividends", period)
        if key not in self._cache:
            self._cache[key] = self._earnings.fetch_dividends(period)
        return self._cache[key]

    # --- 行业 ---------------------------------------------------------------
    def fetch_industry(self, period: str) -> list[dict]:
        key = ("industry", period)
        if key in self._cache:
            return self._cache[key]
        rows: list[dict] = []
        for _venue, code_filter in (
            ("SZ", '(SECURITY_CODE<"400000")'),
            ("SH", '(SECURITY_CODE>="600000")(SECURITY_CODE<"700000")'),
        ):
            page = 1
            while page <= 30:
                payload = get_json(
                    DATA_URL,
                    {
                        "reportName": "RPT_LICO_FN_CPD",
                        "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,PUBLISHNAME,BOARD_NAME,REPORTDATE",
                        "pageSize": "500",
                        "pageNumber": str(page),
                        "filter": f"(REPORTDATE='{period}'){code_filter}",
                        "sortColumns": "SECURITY_CODE",
                        "sortTypes": "1",
                    },
                    timeout=60,
                )
                data = (payload.get("result") or {}).get("data") or []
                if not data:
                    break
                for row in data:
                    code = str(row.get("SECUCODE") or "")[:6]
                    if code:
                        rows.append(
                            {
                                "code": code.zfill(6),
                                "industry": row.get("PUBLISHNAME"),
                                "board_name": row.get("BOARD_NAME"),
                            }
                        )
                if len(data) < 500:
                    break
                page += 1
        self._cache[key] = rows
        return rows

    # --- 银行专项指标 -------------------------------------------------------
    def fetch_bank_indicators(self, code: str) -> list[dict]:
        key = ("bank", code)
        if key in self._cache:
            return self._cache[key]
        payload = get_json(
            DATA_URL,
            {
                "reportName": "RPT_F10_FINANCE_MAINFINADATA",
                "columns": "ALL",
                "pageSize": "100",
                "pageNumber": "1",
                "source": "WEB",
                "client": "WEB",
                "filter": f'(SECURITY_CODE="{code}")(REPORT_DATE>=\'2016-01-01\')',
                "sortColumns": "REPORT_DATE",
                "sortTypes": "-1",
            },
            timeout=60,
        )
        raw = (payload.get("result") or {}).get("data") or []
        rows = [
            {
                "code": code,
                "report_date": str(row.get("REPORT_DATE") or "")[:10],
                "report_type": row.get("REPORT_TYPE"),
                "roe_weighted": row.get("ROEJQ"),
                "parent_netprofit": row.get("PARENTNETPROFIT"),
                "npl_ratio": row.get("NONPERLOAN"),
                "provision_coverage": row.get("BLDKBBL"),
                "core_tier1_ratio": row.get("HXYJBCZL"),
                "tier1_ratio": row.get("FIRST_ADEQUACY_RATIO"),
                "capital_adequacy_ratio": row.get("NEWCAPITALADER"),
                "net_interest_margin": row.get("NET_INTEREST_MARGIN"),
                "source_id": "eastmoney.f10.bank_indicators",
                "source_url": DATA_URL,
                "fetched_at": self.fetched_at,
            }
            for row in raw
        ]
        self._cache[key] = rows
        return rows

    # --- 治理三项（红线周扫同一实现） -------------------------------------
    def _governance_source(self) -> EastmoneySource:
        source = getattr(self._local, "source", None)
        if source is None:
            source = EastmoneySource(now=self.clock)
            self._local.source = source
        return source

    def fetch_governance(self, code: str, name: str) -> GovernanceFacts:
        if code not in self._governance_cache:
            self._governance_cache[code] = self._governance_source().fetch(code, name)
        return self._governance_cache[code]

    def _fetch_governance_batch(
        self, codes: Mapping[str, str], *, workers: int
    ) -> None:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = {
                executor.submit(self.fetch_governance, code, name): code
                for code, name in codes.items()
            }
            for done, future in enumerate(as_completed(futures), start=1):
                code = futures[future]
                try:
                    self._governance_cache[code] = future.result()
                except Exception as exc:  # noqa: BLE001 - 单家失败记成缺数据，继续其余
                    self._governance_cache[code] = GovernanceFacts(
                        code=code,
                        name=codes[code],
                        failures={
                            "penalty": f"取数失败：{exc}",
                            "audit": "取数失败",
                            "pledge": "取数失败",
                        },
                    )
                if done % 25 == 0:
                    progress(f"治理数据 {done}/{len(codes)}")

    def fetch_governance_many(
        self, codes: Mapping[str, str], *, workers: int = 4
    ) -> dict[str, GovernanceFacts]:
        """取候选公司治理数据；整家失败的公司再重试一次，仍失败才记缺数据。"""
        missing = {code: codes[code] for code in codes if code not in self._governance_cache}
        if missing:
            self._fetch_governance_batch(missing, workers=workers)
        failed = {
            code: codes[code]
            for code in codes
            if self._governance_cache[code].failures
        }
        if failed:
            progress(f"治理数据重试 {len(failed)} 家")
            for code in failed:
                self._governance_cache.pop(code, None)
            self._fetch_governance_batch(failed, workers=workers)
        return {code: self._governance_cache[code] for code in codes}


# --- 落表 -------------------------------------------------------------------
def statement_table(source: MarketSource, workdir: Path, statement: str, period: str) -> Path:
    rows = source.fetch_statement(statement, period)
    columns = {"balance": BALANCE_COLUMNS, "income": INCOME_COLUMNS, "cashflow": CASHFLOW_COLUMNS}[statement]
    return _write(
        workdir / f"{statement}-{period[:4]}.csv.gz",
        rows,
        columns,
        {
            "kind": statement,
            "report_date": period,
            "source_id": f"eastmoney.f10.batch_financials.{statement}",
            "publisher": "东方财富",
            "interface": {
                "balance": "RPT_F10_FINANCE_GBALANCE",
                "income": "RPT_F10_FINANCE_GINCOME",
                "cashflow": "RPT_F10_FINANCE_GCASHFLOW",
            }[statement],
            "url": DATA_URL,
            "fetched_at": source.fetched_at,
            "definition_note": f"{period} 全市场沪深 A 股合并报表；年度重建抓取。",
        },
    )


def dividend_table(source: MarketSource, workdir: Path, period: str) -> Path:
    return _write(
        workdir / f"dividends-{period}.csv.gz",
        source.fetch_dividends(period),
        [
            "SECUCODE", "SECURITY_CODE", "SECURITY_NAME_ABBR", "REPORT_DATE",
            "PRETAX_BONUS_RMB", "TOTAL_SHARES", "ASSIGN_PROGRESS", "IMPL_PLAN_PROFILE",
            "NOTICE_DATE", "PLAN_NOTICE_DATE",
        ],
        {
            "kind": "dividends",
            "report_date": period,
            "source_id": "eastmoney.dividend",
            "publisher": "东方财富",
            "interface": "RPT_SHAREBONUS_DET",
            "url": DATA_URL,
            "fetched_at": source.fetched_at,
            "definition_note": "每 10 股派现（含税）与总股本；按报告期取方案。",
        },
    )


def industry_table(source: MarketSource, workdir: Path, period: str) -> Path:
    return _write(
        workdir / "industry.csv.gz",
        source.fetch_industry(period),
        INDUSTRY_COLUMNS,
        {
            "kind": "industry",
            "report_date": period,
            "source_id": "eastmoney.industry",
            "publisher": "东方财富",
            "interface": "RPT_LICO_FN_CPD 最新年报行业",
            "url": DATA_URL,
            "fetched_at": source.fetched_at,
        },
    )


def universe_table(
    source: MarketSource,
    base_dir: Path,
    workdir: Path,
    statement_rows: Iterable[Mapping[str, Any]],
    industry_by_code: Mapping[str, str],
) -> Path:
    """以已提交股票列表为底，补最新简称与新上市代码；上市年份缺失时由报表年份推断。"""
    names = {
        str(row.get("SECURITY_CODE") or "").zfill(6): str(row.get("SECURITY_NAME_ABBR") or "")
        for row in statement_rows
        if row.get("SECURITY_CODE")
    }
    base_path = base_dir / "universe.csv.gz"
    base_rows = read_table(base_path) if base_path.exists() else []
    rows: list[dict] = []
    seen: set[str] = set()
    for row in base_rows:
        code = str(row.get("code") or "").zfill(6)
        if not code:
            continue
        seen.add(code)
        rows.append(
            {
                "code": code,
                "name": names.get(code) or row.get("name") or "",
                "exchange": row.get("exchange") or _exchange_for(code),
                "board": row.get("board") or _board_for(code),
                "listing_date": row.get("listing_date") or "",
                "industry_csrc": row.get("industry_csrc") or industry_by_code.get(code) or "",
            }
        )
    for code, name in sorted(names.items()):
        if code in seen:
            continue
        rows.append(
            {
                "code": code,
                "name": name,
                "exchange": _exchange_for(code),
                "board": _board_for(code),
                "listing_date": "",
                "industry_csrc": industry_by_code.get(code) or "",
            }
        )
    rows.sort(key=lambda item: item["code"])
    return _write(
        workdir / "universe.csv.gz",
        rows,
        UNIVERSE_COLUMNS,
        {
            "kind": "universe",
            "source_id": "sse.szse.listing",
            "publisher": "上海证券交易所 / 深圳证券交易所",
            "interface": "已提交股票列表 + 最新年报简称",
            "url": "",
            "fetched_at": source.fetched_at,
            "definition_note": "新上市代码由最新财报补入；上市日期缺失时按报表年份推断评价窗口。",
        },
    )


def _append_credit_cycle() -> None:
    """年度重跑银行池时顺带把银行周期表补到最新年份；失败只记一行，不影响快照。"""
    from engine.data.bank_cycle import update_credit_cycle

    try:
        result = update_credit_cycle(note=progress)
    except Exception as exc:  # noqa: BLE001 - 周期表失败不阻断年度重建，如实记一行
        progress(f"银行周期表未更新：{type(exc).__name__}: {exc}")
        return
    progress(f"银行周期表：新增 {result['rows_added']} 行，共 {result['rows_total']} 行")


def bank_indicator_table(source: MarketSource, workdir: Path, codes: Iterable[str]) -> Path:
    rows: list[dict] = []
    for code in codes:
        rows.extend(source.fetch_bank_indicators(code))
    rows.sort(key=lambda item: (item["code"], item["report_date"]))
    path = _write(
        workdir / "bank-indicators.csv.gz",
        rows,
        BANK_COLUMNS,
        {
            "kind": "bank_indicators",
            "source_id": "eastmoney.f10.bank_indicators",
            "publisher": "东方财富",
            "interface": "RPT_F10_FINANCE_MAINFINADATA 银行主要指标",
            "url": DATA_URL,
            "fetched_at": source.fetched_at,
            "definition_note": "2016 年起季度与年报：ROEJQ 加权 ROE、NONPERLOAN 不良率、BLDKBBL 拨备覆盖率、HXYJBCZL 核心一级资本充足率、NET_INTEREST_MARGIN 净息差（只展示）。",
        },
    )
    _append_credit_cycle()
    return path


def _audit_rows(code: str, facts: GovernanceFacts, years: list[int], stamp: str) -> list[dict]:
    rows = []
    for year in years:
        opinion = facts.audit_opinions.get(year)
        if opinion:
            rows.append(
                {
                    "code": code,
                    "fiscal_year": year,
                    "opinion_type": opinion,
                    "source_id": "eastmoney.f10.audit_opinion",
                    "source_url": AUDIT_URL,
                    "fetched_at": stamp,
                }
            )
    return rows


def _penalty_rows(code: str, facts: GovernanceFacts, stamp: str) -> list[dict]:
    rows = []
    for event in facts.penalties:
        rows.append(
            {
                "code": code,
                "event_date": event.date,
                "event_type": event.event_type,
                "title": event.title,
                "subject": event.subject,
                "subject_role": event.role,
                "subject_basis": event.basis,
                "reason": event.matter or event.evidence,
                "doc_no": event.doc_no,
                "url": event.url,
                "info_disclosure": event.info_disclosure,
                "regulator": event.regulator,
                "counted": event.counted,
                "subject_unknown": event.subject_unknown,
                "source_id": "eastmoney.announcement",
                "fetched_at": stamp,
            }
        )
    return rows


def _pledge_row(code: str, facts: GovernanceFacts, stamp: str) -> dict:
    return {
        "code": code,
        "subject": facts.pledge_subject,
        "subject_role": "控股股东",
        "holdings": "",
        "pledged_shares": "",
        "pledge_ratio": facts.pledge_ratio,
        "concert_parties": "",
        "detail": facts.pledge_detail,
        "report_date": facts.pledge_date,
        "source_id": "eastmoney.governance",
        "source_url": facts.pledge_source,
        "note": facts.failure("pledge") or "控股股东质押股数 ÷ 其持股数",
        "fetched_at": stamp,
    }


def _coverage_row(code: str, facts: GovernanceFacts, years: list[int]) -> dict:
    audit_ok = not facts.failure("audit") and all(facts.audit_opinions.get(year) for year in years)
    return {
        "code": code,
        "audit_available": audit_ok,
        "penalty_available": not facts.failure("penalty"),
        "pledge_available": not facts.failure("pledge") and facts.pledge_ratio is not None,
        "penalty_subject_unknown": any(event.subject_unknown for event in facts.penalties),
        "audit_years": len(facts.audit_opinions),
        "notes": "；".join(f"{key}:{value}" for key, value in facts.failures.items()),
    }


def governance_tables(
    source: MarketSource,
    workdir: Path,
    codes: Mapping[str, str],
    *,
    as_of: datetime,
    workers: int = 4,
) -> list[Path]:
    """按候选公司取治理三项并落四张表；取不到的记可用性为 false，不填补。"""
    facts_by_code = source.fetch_governance_many(codes, workers=workers)
    years = audit_years(as_of.date())
    audit: list[dict] = []
    penalties: list[dict] = []
    pledges: list[dict] = []
    coverage: list[dict] = []
    for code, facts in sorted(facts_by_code.items()):
        audit.extend(_audit_rows(code, facts, years, source.fetched_at))
        penalties.extend(_penalty_rows(code, facts, source.fetched_at))
        pledges.append(_pledge_row(code, facts, source.fetched_at))
        coverage.append(_coverage_row(code, facts, years))
    base = {
        "publisher": "东方财富（监测同一取数）",
        "url": DATA_URL,
        "fetched_at": source.fetched_at,
    }
    return [
        _write(workdir / "governance-audit.csv.gz", audit, AUDIT_COLUMNS, {"kind": "governance_audit", "source_id": "eastmoney.f10.audit_opinion", **base}),
        _write(workdir / "governance-penalty.csv.gz", penalties, PENALTY_COLUMNS, {"kind": "governance_penalty", "source_id": "eastmoney.announcement", **base}),
        _write(workdir / "governance-pledge.csv.gz", pledges, PLEDGE_COLUMNS, {"kind": "governance_pledge", "source_id": "eastmoney.governance", **base}),
        _write(workdir / "governance-coverage.csv.gz", coverage, COVERAGE_COLUMNS, {"kind": "governance_coverage", "source_id": "mixed", **base}),
    ]

"""红线监测的真实取数源（东方财富公开接口），每次直接取数，不读也不写缓存。

联网请求与重试统一走 `engine.data.http`；接口失败不抛到全表：对应项记入
`GovernanceFacts.failures`，由扫描记「本周未完成」。公告判定与建池共用
`engine.monitor.classify`；已提交建池快照的读取在 `engine.monitor.snapshots`。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from engine.clock import now as clock_now
from engine.data.http import get_json, get_text as _get_text, retry_call
from engine.monitor.classify import classify_event, load_review, strip_tags
from engine.monitor.models import GovernanceFacts, PenaltyEvent
from engine.monitor.pledge import (
    NewPledge,
    PledgeBaseline,
    new_rows_after,
    normalize_holder_name,
    pledge_baseline,
)
from engine.monitor.redline import audit_years
from engine.monitor.snapshots import (
    committed_governance,
    committed_penalties_loader,
    committed_snapshot_dates,
    current_shares,
)


class SourceIncomplete(RuntimeError):
    """备用源没有覆盖完整区间：记未完成，不能当成「没有事件」。"""


ANNOUNCE_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
CONTENT_URL = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
AUDIT_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/zcfzbAjaxNew"
SINA_MAX_PAGES = 6
SINA_LIST = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletin.php"
DATA_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
TOTAL_SHARES_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/CapitalStockStructure/PageAjax"

SINA_KEYWORDS = ("立案", "行政处罚", "公开谴责", "纪律处分")


def _symbol(code: str) -> str:
    return ("SH" if code.startswith("6") else "SZ") + code


def _truth(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes", "是")


def _sina_event_type(title: str) -> str:
    """新浪公告按标题定事件类型（与四类关键词的判定顺序一致）。"""
    if "纪律处分" in title:
        return "纪律处分"
    if "公开谴责" in title:
        return "公开谴责"
    if "行政处罚" in title:
        return "行政处罚"
    return "立案"


class EastmoneySource:
    """按公司取三项监测事实；每次直接取公开接口，不读也不写任何缓存。"""

    def __init__(
        self,
        *,
        now: datetime | None = None,
        review: dict[str, Any] | None = None,
        committed: tuple[dict[str, dict], dict[str, dict[int, str]]] | None = None,
        committed_penalty_rows: dict[str, dict] | None = None,
        committed_dates: dict[str, str] | None = None,
        shares: dict[str, float] | None = None,
    ):
        self.clock = clock_now(default=now)
        self.as_of = self.clock.date()
        self.review = load_review() if review is None else review
        self.committed_pledge, self.committed_audit = committed or committed_governance()
        self.committed_penalty_rows = (
            committed_penalties_loader() if committed_penalty_rows is None else committed_penalty_rows
        )
        self.committed_dates = committed_snapshot_dates() if committed_dates is None else committed_dates
        self.shares = current_shares() if shares is None else shares
        self._total_shares_cache: dict[str, float | None] = {}

    # --- 三项取数 -------------------------------------------------------
    def fetch(self, code: str, name: str = "") -> GovernanceFacts:
        code = str(code).zfill(6)
        failures: dict[str, str] = {}
        penalties, penalty_source = self._penalties(code, name, failures)
        opinions, audit_sources = self._audit(code, failures)
        (
            pledge_ratio,
            subject,
            pledge_date,
            source,
            detail,
            pledge_live_checked,
            pledge_base_date,
            pledge_new_announcements,
        ) = self._pledge(code, name, failures)
        cutoff = self.as_of.replace(year=self.as_of.year - 5)
        facts = GovernanceFacts(
            code=code,
            name=name,
            penalties=tuple(penalties),
            audit_opinions=opinions,
            pledge_ratio=pledge_ratio,
            pledge_subject=subject,
            pledge_date=pledge_date,
            pledge_source=source,
            pledge_detail=detail,
            pledge_live_checked=pledge_live_checked,
            pledge_base_date=pledge_base_date,
            pledge_new_announcements=pledge_new_announcements,
            failures=failures,
            penalty_source=penalty_source,
            penalty_window=f"{cutoff.isoformat()} 至 {self.as_of.isoformat()}",
            audit_sources=audit_sources,
        )
        return facts

    def _classified(self, code: str, name: str, event: dict, content: str) -> PenaltyEvent:
        """一条公告按「人工核对 > 已提交建池 > 正文规则」判成监测事件。"""
        classified = classify_event(
            code=code,
            company_name=name,
            event_type=event["event_type"],
            title=event["title"],
            date=event["date"],
            url=event["url"],
            content=content,
            art_code=event["art_code"],
            review=self.review,
            committed=self.committed_penalty_rows.get(event["art_code"]),
        )
        return PenaltyEvent.from_dict(classified)

    def _announcements(self, code: str, keyword: str) -> list[dict]:
        payload = get_json(
            ANNOUNCE_URL,
            {
                "sr": "-1",
                "page_size": "50",
                "page_index": "1",
                "ann_type": "A",
                "client_source": "web",
                "stock_list": code,
                "title": keyword,
            },
        )
        return ((payload.get("data") or {}).get("list")) or []

    def _sina_list_rows(self, code: str, *, since: str) -> list[tuple[str, str, str]]:
        """翻页取新浪公告列表，直到覆盖 since；覆盖不到就报未完成。"""
        rows: list[tuple[str, str, str]] = []
        covered = False
        for page in range(1, SINA_MAX_PAGES + 1):
            text = _get_text(f"{SINA_LIST}?stockid={code}&Page={page}", encoding="gbk")
            page_rows = re.findall(
                r"(\d{4}-\d{2}-\d{2})&nbsp;<a[^>]+href='([^']+)'>([^<]+)</a>", text
            )
            if not page_rows:
                if page == 1:
                    raise SourceIncomplete("新浪公告列表首页解析不到任何行")
                raise SourceIncomplete(f"新浪公告列表第 {page} 页为空，未覆盖到 {since}")
            if min(day for day, _href, _title in page_rows) < since:
                covered = True
            rows.extend(page_rows)
            if covered:
                break
        if not covered:
            raise SourceIncomplete(
                f"新浪公告列表翻页上限 {SINA_MAX_PAGES} 页仍未覆盖起始日 {since}"
            )
        return rows

    def _sina_events(self, code: str, name: str, *, since: str) -> list[PenaltyEvent]:
        """东方财富公告接口被限流时的备用源：新浪公告列表（必须覆盖 since 之后）。"""
        events: dict[str, dict] = {}
        for day, href, title in self._sina_list_rows(code, since=since):
            if day < since:
                continue
            clean = strip_tags(title)
            if not any(keyword in clean for keyword in SINA_KEYWORDS):
                continue
            match = re.search(r"id=(\d+)", href)
            art_code = f"sina-{match.group(1)}" if match else href
            events[art_code] = {
                "date": day,
                "event_type": _sina_event_type(clean),
                "title": clean,
                "art_code": art_code,
                "url": href
                if href.startswith("http")
                else "https://vip.stock.finance.sina.com.cn" + href,
            }
        output: list[PenaltyEvent] = []
        for event in sorted(events.values(), key=lambda item: item["date"], reverse=True):
            content = ""
            try:
                content = strip_tags(_get_text(event["url"], encoding="gbk", timeout=30))
            except Exception:  # noqa: BLE001 - 正文取不到时记待定
                content = ""
            output.append(self._classified(code, name, event, content))
        return output

    def _committed_events(self, code: str, cutoff: date) -> list[PenaltyEvent]:
        """已提交建池快照里的同公司事件；备用源只覆盖 120 天时用来补齐旧区间。"""
        output: list[PenaltyEvent] = []
        seen: set[str] = set()
        for row in self.committed_penalty_rows.values():
            if str(row.get("code") or "").zfill(6) != code:
                continue
            event_day = str(row.get("event_date") or "")[:10]
            if not event_day or event_day < cutoff.isoformat():
                continue
            key = str(row.get("url") or "") or f"{event_day}|{row.get('title')}"
            if key in seen:
                continue
            seen.add(key)
            output.append(
                PenaltyEvent(
                    date=event_day,
                    event_type=str(row.get("event_type") or ""),
                    title=str(row.get("title") or ""),
                    subject=str(row.get("subject") or ""),
                    role=str(row.get("subject_role") or ""),
                    counted=_truth(row.get("counted")),
                    subject_unknown=_truth(row.get("subject_unknown")),
                    info_disclosure=_truth(row.get("info_disclosure")),
                    regulator=_truth(row.get("regulator")),
                    doc_no=str(row.get("doc_no") or ""),
                    url=str(row.get("url") or ""),
                    evidence=str(row.get("reason") or row.get("title") or ""),
                    basis=str(row.get("subject_basis") or "沿用建池快照判定"),
                    decision_source="snapshot",
                )
            )
        return sorted(output, key=lambda item: item.date, reverse=True)

    def _penalties(
        self, code: str, name: str, failures: dict[str, str]
    ) -> tuple[list[PenaltyEvent], str]:
        cutoff = self.as_of.replace(year=self.as_of.year - 5)
        events: dict[str, dict] = {}
        priority = {"立案": 3, "行政处罚": 2, "公开谴责": 1, "纪律处分": 0}
        failures_count = 0
        for keyword in SINA_KEYWORDS:
            try:
                rows = self._announcements(code, keyword)
            except Exception as exc:  # noqa: BLE001
                failures["penalty"] = f"{keyword}: {type(exc).__name__}"
                failures_count += 1
                continue
            for row in rows:
                notice = str(row.get("notice_date") or "")[:10]
                if not notice or notice < cutoff.isoformat():
                    continue
                title = strip_tags(row.get("title"))
                if keyword == "公开谴责" and "公开谴责" not in title:
                    continue
                if keyword == "纪律处分" and "纪律处分" not in title and "公开谴责" not in title:
                    continue
                if keyword == "立案" and "立案" not in title:
                    continue
                if keyword == "行政处罚" and "行政处罚" not in title:
                    continue
                art_code = str(row.get("art_code") or "")
                current = events.get(art_code or title)
                if current is None or priority.get(keyword, 0) > priority.get(current["event_type"], 0):
                    events[art_code or title] = {
                        "date": notice,
                        "event_type": keyword,
                        "title": title,
                        "art_code": art_code,
                        "url": f"https://data.eastmoney.com/notices/detail/{code}/{art_code}.html",
                    }
        if failures_count == 4 and not events:
            # 四个关键词都被限流：改用新浪公告列表（只取最近一段，旧公告由已提交治理表覆盖）
            try:
                fallback = self._sina_events(
                    code, name, since=(self.as_of - timedelta(days=120)).isoformat()
                )
            except Exception as exc:  # noqa: BLE001
                failures["penalty"] = f"东方财富/新浪均失败：{exc}"
                return [], "sina"
            failures.pop("penalty", None)
            merged = {event.url or event.title: event for event in fallback}
            for event in self._committed_events(code, cutoff):
                merged.setdefault(event.url or event.title, event)
            return sorted(merged.values(), key=lambda item: item.date, reverse=True), "sina+snapshot"
        output: list[PenaltyEvent] = []
        for event in sorted(events.values(), key=lambda item: item["date"], reverse=True):
            content = ""
            if event["art_code"]:
                try:
                    content = strip_tags(
                        (get_json(CONTENT_URL, {"art_code": event["art_code"], "client_source": "web", "page_index": "1"}).get("data") or {}).get("notice_content")
                    )
                except Exception:  # noqa: BLE001 - 正文取不到时记待定
                    content = ""
            output.append(self._classified(code, name, event, content))
        return output, "eastmoney"

    def _audit(
        self, code: str, failures: dict[str, str]
    ) -> tuple[dict[int, str], dict[int, str]]:
        years = audit_years(self.as_of)
        committed = self.committed_audit.get(code) or {}
        if all(committed.get(year) for year in years):
            return (
                {year: str(committed[year]) for year in years},
                {year: "governance.snapshot" for year in years},
            )
        dates = ",".join(f"{year}-12-31" for year in years)
        rows: list[dict] = []
        error = ""
        for company_type in ("4", "3"):
            try:
                payload = get_json(
                    AUDIT_URL,
                    {
                        "companyType": company_type,
                        "reportDateType": "0",
                        "reportType": "1",
                        "dates": dates,
                        "code": _symbol(code),
                    },
                )
                rows = payload.get("data") or []
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                rows = []
            if rows:
                break
        opinions: dict[int, str] = {}
        sources: dict[int, str] = {}
        for row in rows:
            year = str(row.get("REPORT_DATE") or "")[:4]
            if year.isdigit() and row.get("OPINION_TYPE"):
                opinions[int(year)] = str(row["OPINION_TYPE"])
                sources[int(year)] = "eastmoney.f10.audit_opinion"
        # 已提交快照是同一来源的固定数据：网络缺某年时用它补齐，并逐年纪录来源。
        for year, value in committed.items():
            if year not in opinions:
                opinions[year] = value
                sources[year] = "governance.snapshot"
        if not rows and not opinions:
            failures["audit"] = error or "F10 审计意见为空"
        return opinions, sources

    def _pledge(
        self, code: str, name: str, failures: dict[str, str]
    ) -> tuple[float | None, str, str, str, str, bool, str, int]:
        """每周都查明细；基准日后无新公告才沿用已提交比例。

        返回：(比例, 主体, 日期, 来源, 说明, live_checked, 基准日, 基准日后新公告条数)
        """
        base = pledge_baseline(
            self.committed_pledge.get(code) or {},
            snapshot_date=self.committed_dates.get(code, ""),
            as_of=self.as_of,
        )
        if base.ratio is not None and not 0 <= base.ratio <= 1:
            failures["pledge"] = f"已提交质押比例 {base.ratio:.2%} 超过 0–100%，不采用"
            return (
                None,
                base.subject,
                base.report_date,
                base.source_id,
                "",
                False,
                base.base_text,
                0,
            )

        rows, live_checked = self._pledge_rows_checked(code, failures)
        if not live_checked:
            return (
                None,
                base.subject,
                base.report_date,
                "eastmoney.pledge.detail",
                "",
                False,
                base.base_text,
                0,
            )

        new_rows = new_rows_after(rows, base_day=base.base_day, as_of=self.as_of)
        if not new_rows:
            return self._pledge_from_committed(base, rows, failures)
        return self._pledge_from_announcements(code, base, new_rows, failures)

    def _pledge_from_committed(
        self, base: PledgeBaseline, rows: list[dict], failures: dict[str, str]
    ) -> tuple[float | None, str, str, str, str, bool, str, int]:
        """基准日后没有新公告：有已提交比例就沿用，否则记未完成。"""
        if base.ratio is not None:
            return (
                base.ratio,
                base.subject,
                base.report_date,
                base.source_id,
                f"明细已查，基准日后无新公告（基准日 {base.base_text}；明细 {len(rows)} 条）",
                True,
                base.base_text,
                0,
            )
        if rows:
            failures["pledge"] = (
                f"质押明细均早于最新定期报告（基准日 {base.base_text}），且无已提交数据"
            )
        else:
            failures["pledge"] = "质押明细为空且无已提交数据"
        return (
            None,
            base.subject,
            base.report_date,
            "eastmoney.pledge.detail",
            "",
            True,
            base.base_text,
            0,
        )

    def _pledge_from_announcements(
        self,
        code: str,
        base: PledgeBaseline,
        new_rows: list[tuple[date, dict]],
        failures: dict[str, str],
    ) -> tuple[float | None, str, str, str, str, bool, str, int]:
        """基准日后有新公告：只认控股股东，按累计质押 ÷ 持股算比例。"""
        source_id = "eastmoney.pledge.detail"
        new_count = len(new_rows)
        subject_key = normalize_holder_name(base.subject)
        holder_new = [
            (day, row)
            for day, row in new_rows
            if base.subject and normalize_holder_name(row.get("HOLDER_NAME")) == subject_key
        ]
        if not holder_new:
            if base.ratio is None:
                failures["pledge"] = "基准日后无控股股东公告且无已提交数据"
                return (
                    None,
                    base.subject,
                    base.report_date,
                    source_id,
                    "",
                    True,
                    base.base_text,
                    new_count,
                )
            return (
                base.ratio,
                base.subject,
                base.report_date,
                base.source_id,
                f"明细已查，基准日后无控股股东新公告（基准日 {base.base_text}；新公告 {new_count} 条，均非控股股东）",
                True,
                base.base_text,
                new_count,
            )

        latest_day, latest = max(holder_new, key=lambda item: item[0])
        computed = self._latest_pledge(code, latest, base.committed, failures)
        if computed is None:
            return (
                None,
                base.subject,
                base.report_date,
                source_id,
                "",
                True,
                base.base_text,
                new_count,
            )
        return (
            computed.ratio,
            base.subject,
            latest_day.isoformat(),
            source_id,
            f"基准日后新公告 {new_count} 条；最新累计质押 {computed.accum}% 总股本，"
            f"持股 {computed.holdings:,.0f} 股",
            True,
            base.base_text,
            new_count,
        )

    def _latest_pledge(
        self,
        code: str,
        latest: dict,
        committed: dict,
        failures: dict[str, str],
    ) -> NewPledge | None:
        """按最新公告的累计质押比例与持股数算质押率；缺字段时记原因并返回 None。"""
        accum = latest.get("ACCUM_PLEDGE_TSR")
        holdings = None
        try:
            holdings = float(latest.get("HOLD_NUM")) * 10000.0
        except (TypeError, ValueError):
            holdings = None
        if holdings is None and committed.get("holdings") not in (None, ""):
            try:
                holdings = float(committed["holdings"])
            except (TypeError, ValueError):
                holdings = None
        if holdings is None or holdings <= 0:
            failures["pledge"] = "基准日后新公告的持股数缺失"
            return None
        if accum in (None, ""):
            if str(latest.get("UNFREEZE_STATE") or "") == "未解押":
                failures["pledge"] = "基准日后新公告缺累计质押比例"
                return None
            accum = 0.0
        total_shares = self.shares.get(code)
        if total_shares is None:
            total_shares = self._total_shares(code)
        if not total_shares:
            failures["pledge"] = "总股本缺失"
            return None
        pledged = float(accum) / 100.0 * float(total_shares)
        ratio = pledged / holdings
        if not 0 <= ratio <= 1:
            failures["pledge"] = f"质押明细计算比例 {ratio:.2%} 超过 0–100%，不采用"
            return None
        return NewPledge(ratio=ratio, accum=accum, holdings=holdings)

    def _pledge_rows_checked(self, code: str, failures: dict[str, str]) -> tuple[list[dict], bool]:
        """本次扫描内重试 3 次；仍失败记未完成，不用旧数据补成通过。"""
        try:
            # 单只股票的一次请求，失败会记入 failures；与建池前一致，任何异常都重试 3 次。
            return retry_call(
                lambda: self._pledge_rows(code),
                attempts=3,
                delays=(0.2, 0.4),
                retry_when=lambda exc: True,
            ), True
        except Exception as exc:  # noqa: BLE001 - 仍失败只记未完成，不中断全表
            failures["pledge"] = f"质押明细请求连续失败（重试 3 次）：{type(exc).__name__}: {exc}"
            return [], False

    def _pledge_rows(self, code: str) -> list[dict]:
        payload = get_json(
            DATA_URL,
            {
                "sortColumns": "NOTICE_DATE",
                "sortTypes": "-1",
                "pageSize": "100",
                "pageNumber": "1",
                "reportName": "RPTA_APP_ACCUMDETAILS",
                "columns": "ALL",
                "quoteColumns": "",
                "source": "WEB",
                "client": "WEB",
                "filter": f'(SECURITY_CODE="{code}")',
            },
            timeout=20,
            tries=1,
        )
        return ((payload.get("result") or {}).get("data")) or []

    def _total_shares(self, code: str) -> float | None:
        if code in self._total_shares_cache:
            return self._total_shares_cache[code]
        value: float | None = None
        try:
            payload = get_json(TOTAL_SHARES_URL, {"code": _symbol(code)})
            rows = payload.get("gbjg") or []
            if rows and rows[0].get("TOTAL_SHARES"):
                value = float(rows[0]["TOTAL_SHARES"])
        except Exception:  # noqa: BLE001
            value = None
        self._total_shares_cache[code] = value
        return value


__all__ = ["EastmoneySource", "SourceIncomplete"]

"""监测层测试：红线周扫（政策口径、五种情形、证据、通知）、质押与公告取数口径、
最近变动与通知。

全部写入临时账本/临时目录；真实 `data/ledger` 与 `data/policies` 由 conftest 守护。
财报季刷新见 test_earnings.py。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine.app.service import AskService
from engine.app.web import WebApp
from engine.monitor import scanner, sources
from engine.monitor.classify import classify_event, info_disclosure
from engine.monitor.ledger import MonitoringStore
from engine.monitor.models import GovernanceFacts, Member, PenaltyEvent
from engine.monitor.policy import load_policy
from engine.monitor.redline import audit_years, evaluate_member
from engine.monitor.sources import EastmoneySource, SourceIncomplete

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Singapore")
TODAY = datetime(2026, 11, 17, 18, 30, tzinfo=TZ)
STANDARD = {2021: "标准无保留意见", 2022: "标准无保留意见", 2023: "标准无保留意见", 2024: "标准无保留意见", 2025: "标准无保留意见"}
GUOYAO_TITLE = "国药股份:国药股份关于公司高管收到立案调查告知书的公告"
GUOYAO_URL = "https://data.eastmoney.com/notices/detail/600511/AN202401091616875360.html"
AUDIT_SOURCES = {year: "eastmoney.f10.audit_opinion" for year in STANDARD}


# --- 公共小工具 -------------------------------------------------------------
class FakeSource:
    """固定治理数据源：按代码返回预先准备的事实。"""

    def __init__(self, facts: dict[str, GovernanceFacts]):
        self.facts = facts

    def fetch(self, code: str, name: str = "") -> GovernanceFacts:
        return self.facts[code]


def _run_scan(store, facts, *, members=None, now=TODAY, notifier=None):
    return scanner.run_scan(
        store=store,
        source=FakeSource(facts),
        policy=load_policy(),
        now=now,
        members=members or [Member("600001", "测试公司", ("quality",))],
        notifier=notifier,
    )


def _pool_ledger(directory: Path, codes: list[str], *, income_codes: list[str] | None = None) -> Path:
    """三本池账本各写一条旧记录，模拟上一次年度重跑的名单。"""
    directory.mkdir(exist_ok=True)
    for pool in ("quality", "income", "bank"):
        pool_codes = [] if pool == "bank" else (income_codes if pool == "income" and income_codes is not None else codes)
        record = {
            "as_of": "2026-11-12",
            "policy_id": f"{pool}-pool-v1",
            "policy_digest": "digest",
            "snapshot_id": "qps-test",
            "counts": {"in_pool": len(pool_codes)},
            "pool_codes": pool_codes,
            "pool_hash": "test",
            "record_id": f"qpr-{pool}",
            "recorded_at": "2026-11-13T00:00:00+08:00",
        }
        (directory / f"{pool}-pool.jsonl").write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return directory


def _pledge_source(*, ratio: str = "0", report_date: str = "2026-09-30", shares: int = 1_000_000_000,
                   events: list[dict] | None = None) -> EastmoneySource:
    """控股股东甲、持股已知的质押来源；events 为公告明细行。"""
    source = EastmoneySource(
        now=TODAY,
        committed=(
            {"600001": {"subject": "控股股东甲", "pledge_ratio": ratio, "report_date": report_date,
                        "source_id": "eastmoney.announcement.pdf"}},
            {},
        ),
        committed_penalty_rows={},
        committed_dates={"600001": "2026-11-12"},
        shares={"600001": shares},
        review={},
    )
    source._pledge_rows = lambda code: events if events is not None else []  # type: ignore[assignment]
    return source


def _pledge_row(hold: str, ratio: str, notice: str) -> dict:
    return {"HOLDER_NAME": "控股股东甲", "HOLD_NUM": hold, "ACCUM_PLEDGE_TSR": ratio, "UNFREEZE_STATE": "未解押",
            "NOTICE_DATE": notice}


# --- 政策口径 ---------------------------------------------------------------
def test_policy_is_approved_and_red_lines_match_quality_pool():
    policy = load_policy()
    qp = json.loads((ROOT / "data" / "policies" / "quality-pool-v1.2.json").read_text(encoding="utf-8"))
    assert policy.status == "approved" and policy.approved is True
    assert policy.data["approval"]["approved_at"] == "2026-11-17"
    assert policy.data["next_review_date"] == "2027-11-13"
    assert "⑤" in policy.data["approval"]["decision"]
    penalty, pledge, audit = policy.red_line("penalty"), policy.red_line("pledge_ratio"), policy.red_line("audit_opinion")
    definitions, parameters = qp["definitions"], qp["parameters"]
    assert penalty["subject_scope"] == definitions["penalty"]["subject_scope"]
    assert penalty["matter_scope"] == definitions["penalty"]["matter_scope"]
    assert penalty["other_subjects"] == definitions["penalty"]["other_subjects"]
    assert penalty["unknown_subject"] == definitions["penalty"]["unknown_subject"]
    assert pledge["max"] == parameters["pledge_ratio_max"]["value"] == 0.5
    assert pledge["no_controller"] == definitions["pledge_ratio"]["no_controller"]
    assert pledge["nominee_exclusion"] == definitions["pledge_ratio"]["nominee_exclusion"]
    assert audit["window_years"] == parameters["audit_lookback_years"]["value"] == 5
    assert audit["nonstandard_max"] == parameters["audit_nonstandard_years_max"]["value"] == 0
    assert penalty["window_years"] == parameters["governance_lookback_years"]["value"] == 5
    assert penalty["count_max"] == parameters["penalty_count_max"]["value"] == 0
    assert audit_years(TODAY.date()) == [2021, 2022, 2023, 2024, 2025]
    # 政策本身版本化在 data/policies，approval 记录与重进规则可查
    payload = json.loads((ROOT / "data" / "policies" / "pool-monitoring-v1.json").read_text(encoding="utf-8"))
    assert payload["schema_version"] == "pool-monitoring-policy/1.0"
    assert payload["policy_id"] == "pool-monitoring-v1" and payload["approved"] is True
    assert payload["actions"]["no_midyear_reentry"] is True
    assert "年度重跑" in payload["actions"]["reentry_rule"]


# --- 红线五种情形、证据与通知 ----------------------------------------------
def _members() -> list[Member]:
    return [
        Member("600001", "立案公司", ("quality",)),
        Member("600002", "非标公司", ("quality",)),
        Member("600003", "质押51", ("quality", "income")),
        Member("600004", "质押50", ("quality",)),
        Member("600005", "失败公司", ("income",)),
    ]


def _facts() -> dict[str, GovernanceFacts]:
    penalty = PenaltyEvent(
        date="2026-03-01", event_type="立案", title="关于收到中国证监会立案告知书的公告",
        subject="立案公司", role="company", counted=True, info_disclosure=True, regulator=True,
        doc_no="证监立案字〔2026〕1 号", url="https://data.eastmoney.com/notices/detail/600001/A1.html",
    )
    return {
        "600001": GovernanceFacts("600001", "立案公司", penalties=(penalty,), audit_opinions=STANDARD,
                                  pledge_ratio=0.1, pledge_date="2026-09-30"),
        "600002": GovernanceFacts("600002", "非标公司", audit_opinions={**STANDARD, 2024: "保留意见"}, pledge_ratio=0.1),
        "600003": GovernanceFacts("600003", "质押51", audit_opinions=STANDARD, pledge_ratio=0.51,
                                  pledge_date="2026-09-30", pledge_subject="控股股东甲",
                                  pledge_source="https://example.com/pledge/600003"),
        "600004": GovernanceFacts("600004", "质押50", audit_opinions=STANDARD, pledge_ratio=0.50, pledge_date="2026-09-30"),
        "600005": GovernanceFacts("600005", "失败公司", audit_opinions=STANDARD, failures={"pledge": "接口超时"}),
    }


def test_scan_five_cases_appends_exclusions_and_keeps_old_records(tmp_path):
    directory = _pool_ledger(tmp_path / "ledger", ["600001", "600002", "600003", "600004"], income_codes=["600003", "600005"])
    before = (directory / "quality-pool.jsonl").read_bytes()
    store = MonitoringStore(directory)
    notifications: list[tuple[str, str]] = []

    def notifier(title: str, message: str) -> dict:
        notifications.append((title, message))
        return {"status": "sent"}

    payload = _run_scan(store, _facts(), members=_members(), notifier=notifier)
    assert payload["counts"] == {"members": 5, "covered": 4, "hit": 3, "incomplete": 1, "ok": 1}
    assert payload["coverage"] == pytest.approx(0.8)
    status = {item["code"]: item["status"] for item in payload["hits"] + payload["incomplete"]}
    assert status["600001"] == status["600002"] == status["600003"] == "hit"
    assert status["600005"] == "incomplete"
    assert payload["incomplete"][0]["missing"] == ["pledge"]
    assert "本周未完成" in payload["incomplete"][0]["status_text"]
    assert len(notifications) == 3

    # 旧名单记录逐字节不变；只在其后追加剔除记录
    rows = [json.loads(line) for line in (directory / "quality-pool.jsonl").read_text(encoding="utf-8").splitlines()]
    assert (directory / "quality-pool.jsonl").read_bytes().startswith(before)
    assert len(rows) == 4
    assert [row.get("record_type") for row in rows[1:]] == ["exclusion"] * 3
    assert {row["code"] for row in rows[1:]} == {"600001", "600002", "600003"}
    assert all("出池（红线：" in row["status"] for row in rows[1:])
    # 600003 同时属于两个池：两个池账本都追加
    income_rows = [json.loads(line) for line in (directory / "income-pool.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["code"] for row in income_rows[1:]] == ["600003"]

    # 有效名单：3 家出池；质押恰好 50% 的一家仍在
    effective = store.effective_sets({"quality": {"600001", "600002", "600003", "600004", "600005"},
                                      "income": {"600005", "600003"}, "bank": set()})
    assert effective["quality"] == {"600004"}
    assert effective["income"] == {"600005"}

    scan = store.last_scan()
    assert scan["counts"]["hit"] == 3 and scan["coverage"] == 0.8
    changes = store.changes()
    assert any(item["type"] == "出池" for item in changes)
    assert any(item["type"] == "扫描失败" for item in changes)
    # 已剔除的公司再次扫描：不重复追加
    again = _run_scan(store, _facts(), members=_members(), now=datetime(2026, 11, 18, 18, 30, tzinfo=TZ))
    assert again["added_exclusions"] == []
    assert len((directory / "quality-pool.jsonl").read_text(encoding="utf-8").splitlines()) == 4


def test_pledge_threshold_is_inclusive_50_percent():
    policy = load_policy()
    member = Member("600004", "质押50", ("quality",))
    enough = GovernanceFacts("600004", "质押50", audit_opinions=STANDARD, pledge_ratio=0.5)
    over = GovernanceFacts("600004", "质押50", audit_opinions=STANDARD, pledge_ratio=0.5001)
    assert evaluate_member(member, enough, policy, as_of=TODAY.date()).status == "ok"
    assert evaluate_member(member, over, policy, as_of=TODAY.date()).status == "hit"


def test_failed_or_uncertain_fetch_is_incomplete_not_pass():
    policy = load_policy()
    failed = GovernanceFacts("600005", "失败公司", failures={"penalty": "接口超时", "audit": "接口超时"})
    scan = evaluate_member(Member("600005", "失败公司", ("income",)), failed, policy, as_of=TODAY.date())
    assert (scan.status, scan.hits) == ("incomplete", ())
    assert set(scan.missing) == {"penalty", "audit", "pledge"}

    # 正文未取得 → 待定，同样不算通过
    pending = PenaltyEvent.from_dict(classify_event(
        code="600001", company_name="测试公司", event_type="立案",
        title="关于收到中国证监会立案告知书的公告", date="2026-03-01",
        url="https://example.com/a", content="",
    ))
    uncertain = GovernanceFacts("600001", "测试公司", penalties=(pending,), audit_opinions=STANDARD, pledge_ratio=0.1)
    scan = evaluate_member(Member("600001", "测试公司", ("quality",)), uncertain, policy, as_of=TODAY.date())
    assert (scan.status, scan.hits) == ("incomplete", ())
    assert "待定" in "；".join(scan.missing_notes())


def test_notification_failure_does_not_break_scan(tmp_path):
    store = MonitoringStore(_pool_ledger(tmp_path / "ledger", ["600001"]))

    def broken(title: str, message: str) -> None:
        raise RuntimeError("osascript 不可用")

    payload = _run_scan(store, _facts(), members=[Member("600001", "立案公司", ("quality",))], notifier=broken)
    assert payload["status"] == "hit"
    assert payload["added_exclusions"] == ["600001"]


def test_scan_record_carries_evidence_for_pledge_audit_and_penalty(tmp_path):
    facts = GovernanceFacts(
        "600001", "测试公司",
        penalties=(PenaltyEvent(
            date="2026-03-01", event_type="立案", title="关于收到中国证监会立案告知书的公告",
            subject="测试公司", role="company", counted=True, info_disclosure=True, regulator=True,
            basis="正文关键词：信息披露类",
        ),),
        audit_opinions=STANDARD, audit_sources=AUDIT_SOURCES,
        pledge_ratio=0.2, pledge_subject="控股股东甲", pledge_date="2026-09-30",
        pledge_source="eastmoney.announcement.pdf", penalty_source="eastmoney",
        penalty_window="2021-11-17 至 2026-11-17",
    )
    evidence = evaluate_member(Member("600001", "测试公司", ("quality",)), facts, load_policy(),
                               as_of=TODAY.date()).to_dict()["evidence"]
    assert evidence["pledge"]["ratio"] == 0.2
    assert evidence["pledge"]["subject"] == "控股股东甲"
    assert evidence["pledge"]["as_of"] == "2026-09-30"
    assert evidence["pledge"]["source"] == "eastmoney.announcement.pdf"
    assert evidence["pledge"]["live_checked"] is False
    assert evidence["pledge"]["base_date"] == ""
    assert evidence["pledge"]["new_announcements"] == 0
    assert evidence["audit"]["2025"]["opinion"] == "标准无保留意见"
    assert evidence["audit"]["2025"]["source"] == "eastmoney.f10.audit_opinion"
    assert evidence["penalty"]["source"] == "eastmoney"
    assert evidence["penalty"]["window"] == "2021-11-17 至 2026-11-17"
    assert evidence["penalty"]["events"][0]["counted"] is True
    assert evidence["penalty"]["events"][0]["basis"] == "正文关键词：信息披露类"

    # 扫描记录写证据，旧记录逐字节保留
    directory = _pool_ledger(tmp_path / "ledger", ["600001"])
    scans = directory / "monitoring-scans.jsonl"
    scans.write_text(json.dumps({"schema_version": "monitoring-scan/1", "scan_date": "2026-11-10", "counts": {}, "members": []},
                                ensure_ascii=False) + "\n", encoding="utf-8")
    before = scans.read_bytes()
    store = MonitoringStore(directory)
    scan_facts = GovernanceFacts(
        "600001", "测试公司", audit_opinions=STANDARD, audit_sources=AUDIT_SOURCES,
        pledge_ratio=0.1, pledge_subject="控股股东甲", pledge_date="2026-09-30",
        pledge_source="eastmoney.pledge.detail", penalty_source="eastmoney",
        penalty_window="2021-11-17 至 2026-11-17",
    )
    payload = _run_scan(store, {"600001": scan_facts})
    assert payload["status"] == "ok"
    assert scans.read_bytes().startswith(before)
    record = store.last_scan() or {}
    assert record["schema_version"] == "monitoring-scan/2"
    member = record["members"][0]
    assert member["evidence"]["pledge"]["ratio"] == 0.1
    assert member["evidence"]["audit"]["2024"]["opinion"] == "标准无保留意见"
    assert member["evidence"]["penalty"]["source"] == "eastmoney"


# --- 公告分类：内幕交易、禁用套话、排除事项、已建池判定 --------------------
def _guoyao_text() -> str:
    return (ROOT / "tests" / "fixtures" / "600511-2024-01-10.txt").read_text(encoding="utf-8")


def test_insider_trading_notice_is_not_info_disclosure():
    result = classify_event(
        code="600511", company_name="国药股份", event_type="立案", title=GUOYAO_TITLE,
        date="2024-01-10", url=GUOYAO_URL, content=_guoyao_text(),
        art_code="AN202401091616875360",
    )
    assert info_disclosure(_guoyao_text()) is False
    assert (result["counted"], result["pending"]) == (False, False)
    assert result["matter"] == "内幕交易"
    assert result["basis"] == "内幕交易（他公司股票），非信息披露类"


@pytest.mark.parametrize("text", [
    "本公司董事会保证本公告内容不存在任何虚假记载、误导性陈述或者重大遗漏。",
    "本公司保证公告内容不存在任何虚假记载、误导性陈述或重大遗漏。",
    "本公司保证信息披露的内容真实、准确、完整，没有虚假记载、误导性陈述或重大遗漏。",
])
def test_boilerplate_disclaimers_are_removed(text):
    assert info_disclosure(text) is False


@pytest.mark.parametrize(("text", "matter"), [
    ("公司高管因涉嫌内幕交易被证监会立案。", "内幕交易"),
    ("控股股东因短线交易被交易所处罚。", "短线交易"),
    ("子公司因环保处罚被生态环境部门罚款。", "环保"),
    ("子公司发生安全生产事故被处罚。", "安全生产"),
    ("公司被国家金融监督管理总局处罚。", "金融监管"),
])
def test_excluded_matters_are_not_counted(text, matter):
    result = classify_event(code="600001", company_name="测试公司", event_type="行政处罚",
                            title="关于收到处罚决定书的公告", date="2026-01-01",
                            url="https://example.com/a", content=text)
    assert result["matter"] == matter
    assert (result["info_disclosure"], result["counted"]) == (False, False)
    assert "非信息披露类" in result["basis"]


def test_committed_snapshot_decision_is_reused():
    committed = {
        "subject": "时任高管（公告所述）", "subject_role": "director_officer",
        "info_disclosure": "False", "regulator": "False", "counted": "False",
        "subject_unknown": "False", "subject_basis": "建池时按正文判为非信息披露类",
        "doc_no": "", "url": GUOYAO_URL,
    }
    result = classify_event(code="600511", company_name="国药股份", event_type="立案",
                            title=GUOYAO_TITLE, date="2024-01-10", url=GUOYAO_URL,
                            content=_guoyao_text(), art_code="AN202401091616875360", committed=committed)
    assert result["decision_source"] == "snapshot"
    assert (result["counted"], result["role"]) == (False, "director_officer")


@pytest.mark.parametrize(("content", "basis"), [
    ("", "正文未取得"),
    ("公司于近日收到中国证监会立案告知书。", None),
])
def test_event_without_usable_content_is_pending(content, basis):
    result = classify_event(code="600001", company_name="测试公司", event_type="立案",
                            title="关于收到立案告知书的公告", date="2026-03-01",
                            url="https://example.com/a", content=content)
    assert (result["pending"], result["counted"]) == (True, False)
    if basis:
        assert basis in result["basis"]


# --- 备用源与质押取数：失败要写明原因，不静默通过 --------------------------
def test_sina_homepage_without_rows_is_incomplete(monkeypatch):
    source = EastmoneySource(now=TODAY, committed=({}, {}), review={})
    monkeypatch.setattr(sources, "_get_text", lambda *args, **kwargs: "<html>没有公告行</html>")
    with pytest.raises(SourceIncomplete, match="首页解析不到任何行"):
        source._sina_events("600511", "国药股份", since="2026-07-20")


def test_sina_pagination_must_cover_start_date(monkeypatch):
    source = EastmoneySource(now=TODAY, committed=({}, {}), review={})
    row = "2026-11-17&nbsp;<a href='/corp/view/vCB_AllBulletinDetail.php?id=1'>立案公告</a>"
    monkeypatch.setattr(sources, "SINA_MAX_PAGES", 2)
    monkeypatch.setattr(sources, "_get_text", lambda *args, **kwargs: row)
    with pytest.raises(SourceIncomplete, match="仍未覆盖起始日"):
        source._sina_events("600511", "国药股份", since="2026-07-20")


def test_fallback_source_failure_is_recorded_not_silently_passed(monkeypatch):
    source = EastmoneySource(now=TODAY, committed=({}, {}), committed_penalty_rows={}, review={})

    def broken(code: str, keyword: str) -> list[dict]:
        raise RuntimeError("限流")

    source._announcements = broken  # type: ignore[assignment]
    monkeypatch.setattr(source, "_sina_events",
                        lambda *args, **kwargs: (_ for _ in ()).throw(SourceIncomplete("首页解析不到任何行")))
    failures: dict[str, str] = {}
    events, origin = source._penalties("600511", "国药股份", failures)
    assert (events, origin) == ([], "sina")
    assert "首页解析不到任何行" in failures["penalty"]


def test_pledge_detail_failure_retries_and_is_incomplete():
    source = _pledge_source()
    calls = {"count": 0}

    def broken(code: str) -> list[dict]:
        calls["count"] += 1
        raise RuntimeError("接口超时")

    source._pledge_rows = broken  # type: ignore[assignment]
    failures: dict[str, str] = {}
    ratio, _subject, _date, _origin, _detail, live, _base, _new_count = source._pledge("600001", "测试公司", failures)
    assert calls["count"] == 3
    assert (ratio, live) == (None, False)
    assert "重试 3 次" in failures["pledge"]
    scan = evaluate_member(Member("600001", "测试公司", ("quality",)),
                           GovernanceFacts("600001", "测试公司", audit_opinions=STANDARD, failures=failures),
                           load_policy(), as_of=TODAY.date())
    assert (scan.status, scan.hits) == ("incomplete", ())


def test_pledge_detail_older_than_committed_report_is_not_used():
    source = _pledge_source(ratio="0.4367")
    source._pledge_rows = lambda code: [_pledge_row("13324.538", "10.11", "2020-09-05 00:00:00")]  # type: ignore[assignment]
    failures: dict[str, str] = {}
    ratio, *_ = source._pledge("600001", "测试公司", failures)
    assert ratio == pytest.approx(0.4367)
    assert failures == {}

    # 明细比定期报告更新时才采用明细
    source._pledge_rows = lambda code: [_pledge_row("10000", "6", "2026-11-10 00:00:00")]  # type: ignore[assignment]
    ratio, *_ = source._pledge("600001", "测试公司", failures)
    assert ratio == pytest.approx(0.6)


def test_committed_zero_pledge_still_checks_and_finds_new_announcement():
    source = _pledge_source()
    source._pledge_rows = lambda code: [_pledge_row("10000", "6", "2026-11-10 00:00:00")]  # type: ignore[assignment]
    failures: dict[str, str] = {}
    ratio, subject, day, origin, detail, live, base, new_count = source._pledge("600001", "测试公司", failures)
    assert failures == {}
    assert (live, base, new_count) == (True, "2026-09-30", 1)
    assert (ratio, day, origin) == (pytest.approx(0.6), "2026-11-10", "eastmoney.pledge.detail")
    assert "新公告 1 条" in detail

    facts = GovernanceFacts("600001", "测试公司", audit_opinions=STANDARD, pledge_ratio=ratio,
                            pledge_subject=subject, pledge_date=day, pledge_source=origin,
                            pledge_live_checked=live, pledge_base_date=base, pledge_new_announcements=new_count)
    assert evaluate_member(Member("600001", "测试公司", ("quality",)), facts,
                           load_policy(), as_of=TODAY.date()).status == "hit"


def test_stale_pledge_detail_keeps_committed_zero():
    source = _pledge_source()  # 已提交比例 0：基准日后没有新公告，仍是 0
    source._pledge_rows = lambda code: [_pledge_row("10000", "153", "2015-09-30 00:00:00")]  # type: ignore[assignment]
    failures: dict[str, str] = {}
    ratio, subject, day, origin, detail, live, base, new_count = source._pledge("600001", "测试公司", failures)
    assert (ratio, failures) == (0.0, {})
    assert live is True
    assert "基准日后无新公告" in detail


@pytest.mark.parametrize(("setup", "message"), [
    ({"ratio": "1.53", "events": [_pledge_row("10000", "0", "2026-11-10 00:00:00")]}, "超过 0–100%"),
    ({"ratio": "0", "shares": 100_000_000, "events": [_pledge_row("100", "153", "2026-11-10 00:00:00")]}, "计算比例"),
])
def test_invalid_pledge_ratio_is_rejected(setup, message):
    source = _pledge_source(**setup)
    failures: dict[str, str] = {}
    ratio, *_ = source._pledge("600001", "测试公司", failures)
    assert ratio is None
    assert message in failures["pledge"]


@pytest.mark.parametrize(("ratio", "report_date", "events", "message"), [
    (None, "2026-09-30", [_pledge_row("10000", "10", "2015-09-30 00:00:00")], "早于最新定期报告"),
    (None, "2026-09-30", [], None),
])
def test_unusable_pledge_data_is_incomplete(ratio, report_date, events, message):
    committed = {"subject": "控股股东甲", "report_date": report_date}
    source = EastmoneySource(now=TODAY, committed=({"600001": committed}, {}), committed_penalty_rows={},
                             shares={"600001": 1_000_000_000}, review={})
    source._pledge_rows = lambda code: events  # type: ignore[assignment]
    failures: dict[str, str] = {}
    value, *_ = source._pledge("600001", "测试公司", failures)
    assert value is None
    assert failures["pledge"]
    if message:
        assert message in failures["pledge"]


def test_pledge_evidence_carries_live_checked_base_and_new_count():
    source = _pledge_source()
    source._pledge_rows = lambda code: [  # type: ignore[assignment]
        _pledge_row("10000", "6", "2026-11-10 00:00:00"),
        {"HOLDER_NAME": "其他股东", "HOLD_NUM": "1000", "ACCUM_PLEDGE_TSR": "0",
         "UNFREEZE_STATE": "未解押", "NOTICE_DATE": "2026-11-11 00:00:00"},
    ]
    failures: dict[str, str] = {}
    ratio, subject, day, origin, _detail, live, base, new_count = source._pledge("600001", "测试公司", failures)
    facts = GovernanceFacts("600001", "测试公司", audit_opinions=STANDARD, pledge_ratio=ratio,
                            pledge_subject=subject, pledge_date=day, pledge_source=origin,
                            pledge_live_checked=live, pledge_base_date=base, pledge_new_announcements=new_count)
    evidence = facts.pledge_evidence()
    assert evidence["live_checked"] is True
    assert evidence["base_date"] == "2026-09-30"
    assert evidence["new_announcements"] == 2


def test_scan_reports_live_checked_count(tmp_path):
    directory = _pool_ledger(tmp_path / "ledger", ["600001"])
    facts = GovernanceFacts("600001", "测试公司", audit_opinions=STANDARD, audit_sources=AUDIT_SOURCES,
                            pledge_ratio=0.1, pledge_subject="控股股东甲", pledge_date="2026-09-30",
                            pledge_source="eastmoney.pledge.detail", pledge_live_checked=True,
                            pledge_base_date="2026-09-30", pledge_new_announcements=2,
                            penalty_source="eastmoney", penalty_window="2021-11-17 至 2026-11-17")
    store = MonitoringStore(directory)
    payload = _run_scan(store, {"600001": facts})
    assert payload["live_checked"] == 1
    assert (store.last_scan() or {})["live_checked"] == 1


# --- 最近变动与通知 ---------------------------------------------------------
def test_changes_page_and_ask_use_the_same_list(tmp_path):
    store = MonitoringStore(tmp_path)
    store.append_changes([
        {"date": "2026-11-17", "type": "出池", "code": "600001", "name": "立案公司", "detail": "出池（红线：立案，2026-11-15，文号）"},
        {"date": "2026-11-16", "type": "财报更新", "detail": "2026 年报批量快照 qps-test"},
        {"date": "2026-11-15", "type": "扫描失败", "detail": "1 家本周未完成"},
    ], now=TODAY)
    service = AskService(allow_update=False, use_live_quotes=False, monitoring=store)
    card = service.ask("最近有什么变动").markdown
    for word in ("出池", "财报更新", "扫描失败"):
        assert word in card
    items = WebApp(service=service, allow_update=False).status()["status"]["monitoring"]["changes"]["items"]
    assert [item["detail"] for item in items] == [
        "出池（红线：立案，2026-11-15，文号）",
        "2026 年报批量快照 qps-test",
        "1 家本周未完成",
    ]
    for item in items:
        assert item["detail"] in card


def test_notifier_sends_exclusion_and_tolerates_failures():
    from engine.monitor.notify import build_command, notify

    captured = []

    def runner(command, **kwargs):
        captured.append(command)

    result = notify("池成员出池", '600001 立案公司：出池（红线："立案"，2026-11-15）', runner=runner, platform="darwin")
    assert result.status == "sent"
    assert captured and captured[0][0] == "osascript"
    assert "立案" in captured[0][2]

    def broken(command, **kwargs):
        raise RuntimeError("no osascript")

    assert notify("池成员出池", "x", runner=broken, platform="darwin").status == "failed"
    assert notify("x", "y", runner=runner, platform="linux").status == "skipped"
    assert build_command("t", 'a"b')[2].count('\\"') == 1



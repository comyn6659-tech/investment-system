"""数据层测试：数据事实、行情快照与日更补缺、恒生科技月度估值、定时任务、指数序列口径与只读快照。"""

from __future__ import annotations

import http.client
import json
import plistlib
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
import engine.app.web as web_app
from engine.app import index_line, pool_cards
from engine.app.index_bands import band_for
from engine.app.service import AskService
from engine.app.status_cards import status_card, status_data
from engine.app.web import WebApp
from engine.data import daily_update as update, hstech, index_series as series, launchd, quotes
from engine.data import http as net
from engine.data.facts import DataStatus, Fact, FactError
from engine.data.numeric import NumericError, require_finite, sanitize_for_json
from engine.data.series_store import FREQ_DAILY, METRIC_OFFICIAL_PE_ROLLING, SeriesStore
from engine.data.snapshot import Snapshot, stable_digest

TZ = ZoneInfo("Asia/Singapore")
HSTECH = "INDEX:HSTECH.HKEX"
CACHE_MARKERS = ("data/cache", 'data" / "cache', '"cache" /', "CACHE_DIR", "CACHE =")
IGNORED_STATE_MARKERS = ("update-state.json", ".last_series_attempt.json")
RUNTIME_GLOBS = ("engine/**/*.py", "tests/*.py")
CODES = ("600519", "000001", "601398")
PRICES = {"600519": 10.0, "000001": 20.0, "601398": 30.0}
SATURDAY = datetime(2026, 11, 21, 10, 0, tzinfo=TZ)

def _service(analysis_date: date = date(2026, 11, 22), *, now: datetime | None = None) -> AskService:
    return AskService(allow_update=False, write_ledger=False, analysis_date=analysis_date, now=now)

def _quote_rows(price: float = 10.0) -> list[dict]:
    return [
        {"code": "600519", "name": "贵州茅台", "price": price, "price_date": "2026-11-13", "previous_close": 9.5},
        {"code": "000001", "name": "平安银行", "price": 11.0, "price_date": "2026-11-13", "previous_close": 10.9},
    ]

def _tencent_line(timestamp: str, *, current: float = 100.0, previous: float = 99.0, code: str = "600519") -> str:
    fields = ["1", "测试公司", code, str(current), str(previous)] + ["0"] * 25 + [timestamp]
    fields += [""] * max(0, 50 - len(fields))
    return f'v_{"sh" if code.startswith("6") else "sz"}{code}="{"~".join(fields)}"'

def _snapshot(day: str, prices: dict[str, float]) -> dict:
    rows = [{"code": c, "name": c, "price": p, "price_date": day, "previous_close": p} for c, p in prices.items()]
    body = {"schema_version": "live-quotes/1", "price_date": day, "mixed_price_dates": False, "all_price_dates": [day],
            "fetched_at": "2026-11-20T18:00:00+08:00", "source": {"source_id": "tencent.quote_snapshot"}, "rows": rows}
    body["content_hash"] = stable_digest({key: body[key] for key in ("schema_version", "price_date", "rows")})
    return body

def _install_quotes(tmp_path: Path, dates: list[str], monkeypatch) -> None:
    entries = []
    for day in dates:
        body = _snapshot(day, PRICES)
        (tmp_path / f"quotes-{day}.json").write_text(json.dumps(body), encoding="utf-8")
        entries.append({"file": f"quotes-{day}.json", "price_date": day, "rows": len(body["rows"]),
                        "content_hash": body["content_hash"], "fetched_at": body["fetched_at"]})
    (tmp_path / "manifest.json").write_text(json.dumps({"schema_version": "live-quotes-manifest/1", "snapshots": entries}), encoding="utf-8")
    monkeypatch.setattr(quotes, "LIVE_DIR", tmp_path)
    monkeypatch.setattr(quotes, "_codes", lambda: list(CODES))
    monkeypatch.setattr(quotes, "_names", lambda: {code: code for code in CODES})

def _history_rows(code: str, dates: list[str]) -> list[dict]:
    closes = {"2026-11-13", "2026-11-18", "2026-11-19"}
    return [{"date": day, "close": PRICES[code] if day in closes else PRICES[code] + 1, "previous_close": PRICES[code]}
            for day in dates]

def _fake_quote_payload(price_date: str = "2026-11-16") -> dict:
    row = {"code": "600519", "name": "贵州茅台", "price": 1700.0, "price_date": price_date, "previous_close": 1690.0}
    return {"price_date": price_date, "rows": [row]}

def _write_plist(path: Path, project: Path, *, entry: str | None = None, working: str | None = None) -> None:
    payload = {"Label": launchd.LABEL, "ProgramArguments": [entry or str(project / "update")],
               "WorkingDirectory": working if working is not None else str(project),
               "StartCalendarInterval": {"Hour": 18, "Minute": 30}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(payload))

def _is_month_end(day: str) -> bool:
    return (date.fromisoformat(day) + timedelta(days=2)).month != date.fromisoformat(day).month

def _runtime_files(root: Path):
    for pattern in RUNTIME_GLOBS:
        for path in root.glob(pattern):
            if path.name.startswith("__") or path.name == "test_data.py":
                continue
            yield path

class _FakeService:
    def __init__(self, ledger: Path):
        self.ledger_path, self.calls, self.resets = ledger, 0, 0
    def ranking(self, intent, *, detail=False):
        self.calls += 1
        return {"markdown": "", "data": {"ranking": [], "bank_ranking": [], "data_date": "2026-11-17", "count": 0}}
    def reset_market_caches(self):
        self.resets += 1

# --- 数据事实：零 / 缺失 / 不适用 / 过期 / 冲突必须分开 ---
def test_zero_missing_and_not_applicable_are_distinct():
    zero = Fact.known_zero(fact_id="fin.ocf", metric="operating_cash_flow", unit="CNY", currency="CNY")
    missing = Fact.missing(fact_id="fin.capex", metric="capex")
    not_applicable = Fact.not_applicable(fact_id="fin.net_debt", metric="net_debt")
    assert (zero.status, zero.value, zero.is_usable_number) == (DataStatus.KNOWN_ZERO, 0, True)
    assert (missing.status, missing.value, missing.is_usable_number) == (DataStatus.MISSING, None, False)
    assert (not_applicable.status, not_applicable.value) == (DataStatus.NOT_APPLICABLE, None)
    assert zero.status != missing.status != not_applicable.status

@pytest.mark.parametrize(
    "build",
    [lambda: Fact(fact_id="x", metric="x", status=DataStatus.MISSING, value=0),
     lambda: Fact.known(fact_id="x", metric="x", value=None),
     lambda: Fact(fact_id="x", metric="x", status=DataStatus.KNOWN_ZERO, value=5)],
    ids=["missing-with-value", "known-without-value", "known-zero-nonzero"],
)
def test_invalid_fact_state_is_rejected(build):
    with pytest.raises(FactError):
        build()

def test_non_finite_numbers_and_conflicts_are_rejected():
    with pytest.raises((FactError, NumericError)):
        Fact.known(fact_id="x", metric="x", value=float("nan"))
    with pytest.raises(NumericError):
        require_finite(float("inf"), field="x")
    with pytest.raises(NumericError):
        sanitize_for_json({"a": float("nan")})
    with pytest.raises(FactError):
        Fact.conflict(fact_id="x", metric="x", values=[1])
    fact = Fact.conflict(fact_id="x", metric="x", values=[1, 2])
    assert (fact.status, fact.value, fact.is_usable_number) == (DataStatus.CONFLICT, None, False)

def test_stale_and_index_point_follow_special_rules():
    stale = Fact.stale(fact_id="p", metric="price", value=1.0, unit="CNY_per_share", currency="CNY", period="2020-01-01")
    assert stale.status == DataStatus.STALE
    with pytest.raises(FactError):
        Fact.known(fact_id="index.level", metric="level", value=4000.0, unit="index_point", currency="CNY")

def test_snapshot_rejects_duplicate_fact_ids():
    snap = Snapshot(
        instrument_id="INDEX:000300.SH", asset_class="index", as_of="2026-11-10",
        available_at="2026-11-10T15:00:00+08:00", fetched_at="2026-11-11T02:00:00+08:00",
        facts=[Fact.known(fact_id="a", metric="a", value=1), Fact.known(fact_id="a", metric="a", value=2)],
    )
    assert any("重复" in problem for problem in snap.validate())

# --- 行情快照、补缺与日更编排 ---
@pytest.mark.parametrize(
    "now,timestamp,expected_price,expected_date",
    [(datetime(2026, 11, 17, 0, 12, tzinfo=TZ), "20261116150000", 100.0, "2026-11-16"),
     (datetime(2026, 11, 17, 13, 6, tzinfo=TZ), "20261117130000", 99.0, "2026-11-16"),
     (datetime(2026, 11, 17, 18, 30, tzinfo=TZ), "20261117150000", 100.0, "2026-11-17"),
     (datetime(2026, 11, 21, 10, 0, tzinfo=TZ), "20261120150000", 100.0, "2026-11-20"),
     (datetime(2026, 10, 8, 9, 0, tzinfo=TZ), "20260930150000", 100.0, "2026-09-30")],
    ids=["after-midnight", "intraday", "after-close", "weekend", "holiday-morning"],
)
def test_quote_price_date_follows_timestamp(now, timestamp, expected_price, expected_date):
    rows = quotes.parse_quotes(_tencent_line(timestamp), now=now)
    assert len(rows) == 1
    assert (rows[0]["price"], rows[0]["price_date"]) == (expected_price, expected_date)
    assert quotes.expected_price_date(now) == expected_date

def test_quote_snapshot_is_append_only_deduped_and_readable(tmp_path, monkeypatch):
    monkeypatch.setattr(quotes, "LIVE_DIR", tmp_path)
    monkeypatch.setattr(quotes, "fetch_quotes", lambda codes, now=None: _quote_rows())
    monkeypatch.setattr(quotes, "_codes", lambda: ["600519", "000001"])
    now = datetime(2026, 11, 13, 16, 30, tzinfo=TZ)
    assert quotes.refresh(now=now)["status"] == "appended"
    files = sorted(tmp_path.glob("quotes-*.json"))
    assert [path.name for path in files] == ["quotes-2026-11-13.json"]
    assert quotes.refresh(now=now)["status"] == "skipped"
    assert len(sorted(tmp_path.glob("quotes-*.json"))) == 1
    assert quotes.latest_quotes()["600519"]["price"] == 10.0
    assert quotes.is_fresh(now=datetime(2026, 11, 13, 17, 0, tzinfo=TZ))
    # 次日抓到的仍是 11-13 的不同内容 → 冲突，不覆盖
    monkeypatch.setattr(quotes, "fetch_quotes", lambda codes, now=None: _quote_rows(price=11.11))
    assert quotes.refresh(now=datetime(2026, 11, 16, 16, 30, tzinfo=TZ))["status"] == "conflict"
    assert json.loads(files[0].read_text(encoding="utf-8"))["rows"][0]["price"] == 10.0

def test_weekend_gap_lookback_and_friday_backfill(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-19"], monkeypatch)
    assert [day.isoformat() for day in quotes.gap_dates(now=SATURDAY)] == ["2026-11-20"]
    assert [item["key"] for item in quotes.gaps(now=SATURDAY)] == ["2026-11-20"]
    old = (tmp_path / "quotes-2026-11-19.json").read_bytes()
    monkeypatch.setattr(quotes, "fetch_quotes",
                        lambda codes, now=None: [{"code": c, "name": c, "price": PRICES[c], "price_date": "2026-11-20",
                                                  "previous_close": PRICES[c]} for c in CODES])
    monkeypatch.setattr(quotes, "fetch_history", lambda code, start, end, timeout=20: [
        {"date": "2026-11-19", "close": PRICES[code]}, {"date": "2026-11-20", "close": PRICES[code]}])
    result = quotes.refresh(now=SATURDAY)
    assert (result["status"], result["gaps_found"], result["gaps_filled"], result["price_date"]) == (
        "appended", 1, 1, "2026-11-20")
    body = json.loads((tmp_path / "quotes-2026-11-20.json").read_text(encoding="utf-8"))
    assert (body["price_date"], body["source"]) == ("2026-11-20", "backfill")
    assert body["source_url"].startswith("https://web.ifzq.gtimg.cn")
    assert {row["code"]: row["price"] for row in body["rows"]} == PRICES
    entry = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["snapshots"][-1]
    assert entry["source"] == "backfill" and entry["source_url"]
    assert (tmp_path / "quotes-2026-11-19.json").read_bytes() == old

def test_middle_gaps_are_filled_and_existing_file_is_not_rewritten(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-13", "2026-11-18"], monkeypatch)
    old = (tmp_path / "quotes-2026-11-18.json").read_bytes()
    monkeypatch.setattr(quotes, "fetch_quotes", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no live")))
    monkeypatch.setattr(quotes, "fetch_history", lambda code, start, end, timeout=20: _history_rows(
        code, ["2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]))
    result = quotes.refresh(now=datetime(2026, 11, 18, 18, 0, tzinfo=TZ))
    assert (result["status"], result["gaps_filled"]) == ("appended", 2)
    assert sorted(path.name for path in tmp_path.glob("quotes-2026-11-1[67].json")) == [
        "quotes-2026-11-16.json", "quotes-2026-11-17.json"]
    assert (tmp_path / "quotes-2026-11-18.json").read_bytes() == old

def test_backfill_mismatch_aborts_without_writing(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-19"], monkeypatch)
    monkeypatch.setattr(quotes, "fetch_quotes",
                        lambda codes, now=None: [{"code": c, "name": c, "price": PRICES[c], "price_date": "2026-11-20",
                                                  "previous_close": PRICES[c]} for c in CODES])
    monkeypatch.setattr(quotes, "fetch_history", lambda code, start, end, timeout=20: [
        {"date": "2026-11-19", "close": PRICES[code]}, {"date": "2026-11-20", "close": PRICES[code] + 0.02}])
    result = quotes.refresh(now=SATURDAY)
    assert (result["status"], result["gaps_filled"]) == ("failed", 0)
    assert "误差" in result["error"]
    assert not (tmp_path / "quotes-2026-11-20.json").exists()

def test_official_series_gaps_count_three_indices():
    class Store:
        def find(self, instrument_id, metric, *, frequency):
            assert frequency == FREQ_DAILY
            return SimpleNamespace(observations=tuple(
                (day.isoformat(), 1.0) for day in (date(2026, 11, 16), date(2026, 11, 19), date(2026, 11, 20))))

    gaps = series.gaps(now=SATURDAY, store=Store())
    assert len(gaps) == 6
    assert {item["key"].split("/")[-1] for item in gaps} == {"2026-11-17", "2026-11-18"}

def test_retry_three_attempts_then_success_and_four_failures():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise http.client.IncompleteRead(b"x", 1)
        return "ok"

    assert net.retry_call(flaky, sleep=lambda _seconds: None) == "ok"
    assert len(calls) == 3
    calls.clear()

    def broken():
        calls.append(1)
        raise ConnectionResetError("reset")

    with pytest.raises(ConnectionResetError):
        net.retry_call(broken, sleep=lambda _seconds: None)
    assert len(calls) == 4

def test_update_light_skips_heavy_series_and_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    monkeypatch.setattr(update.index_series, "refresh_official_series", lambda **kwargs: {"status": "ok", "indices": []})
    monkeypatch.setattr(update.quotes, "refresh",
                        lambda **kwargs: {"status": "appended", "price_date": "2026-11-13", "rows": 10})
    monkeypatch.setattr(update.hstech, "run", lambda **kwargs: {"status": "skipped"})
    payload = update.run(now=datetime(2026, 11, 13, 18, 30, tzinfo=TZ), light=True)
    assert "official_series" not in [item["step"] for item in payload["steps"]]
    assert payload["status"] == "ok"
    assert (tmp_path / "update-log.jsonl").exists()
    last = update.last_run()
    assert last["status"] == "ok" and last["run_at"].startswith("2026-11-13")

def test_update_failure_does_not_block_other_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    monkeypatch.setattr(update, "run_monitoring", lambda clock, dry_run=False: [])
    monkeypatch.setattr(update.index_series, "refresh_official_series",
                        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("network down")))
    monkeypatch.setattr(update.quotes, "refresh", lambda **kwargs: {"status": "skipped", "reason": "today"})
    monkeypatch.setattr(update.hstech, "run", lambda **kwargs: {"status": "skipped"})
    payload = update.run(now=datetime(2026, 11, 13, 18, 30, tzinfo=TZ))
    assert payload["status"] == "failed"
    assert any(item["status"] == "failed" for item in payload["steps"])
    assert any(item["step"] == "quotes" for item in payload["steps"])

def test_update_log_tracks_gaps_and_daily_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    gap = {"kind": "quotes", "key": "2026-11-20", "label": "全市场行情", "detail": "缺"}
    monkeypatch.setattr(update, "scan_gaps", lambda now=None: [gap])
    monkeypatch.setattr(update, "run_monitoring", lambda clock, dry_run=False: [])
    monkeypatch.setattr(update.index_series, "refresh_official_series", lambda **kwargs: {"status": "ok"})
    monkeypatch.setattr(update.quotes, "refresh", lambda **kwargs: {"status": "ok"})
    monkeypatch.setattr(update.hstech, "run", lambda **kwargs: {"status": "skipped"})
    payload = update.run(now=SATURDAY)
    quote_step = next(item for item in payload["steps"] if item["step"] == "quotes")
    assert (quote_step["gaps_found"], quote_step["gaps_filled"], quote_step["gaps_unfilled"]) == (1, 0, 1)
    assert "发现缺口 1 个、补上 0 个、无法补 1 个" in quote_step["gap_summary"]
    assert payload["remaining_gaps"]
    assert update.last_run()["remaining_gaps"] == payload["remaining_gaps"]
    attempt_log = tmp_path / "attempt-log.jsonl"
    monkeypatch.setattr(update, "LOG", attempt_log)
    attempt_log.write_text(json.dumps({"run_at": "2026-11-13T18:30:00+08:00", "status": "ok", "steps": []},
                                      ensure_ascii=False) + "\n", encoding="utf-8")
    assert update.should_attempt(datetime(2026, 11, 13, 19, 0, tzinfo=TZ)) is False
    assert update.should_attempt(datetime(2026, 11, 14, 9, 0, tzinfo=TZ)) is True

# --- 恒生科技官方月度估值 ---
def test_hstech_parse_and_append(tmp_path):
    parsed = hstech.parse_factsheet_text("恒生科技指数 1.23 25.43\nAll data as at 30 Oct 2026\n")
    assert {key: parsed[key] for key in ("as_of", "pe_ratio", "dividend_yield_pct")} == {
        "as_of": "2026-10-30", "pe_ratio": 25.43, "dividend_yield_pct": 1.23}
    record = {"schema_version": "hstech-monthly-valuation/1", "date": "2026-10-30", "frequency": "monthly",
              "index_code": "HSTECH", "index_name": "恒生科技指数", "pe": 25.43, "dividend_yield_pct": 1.23,
              "pb": None, "recorded_at": "2026-11-13T18:00:00+08:00"}
    record["record_id"] = hstech.record_id(record)
    path = tmp_path / "hstech.jsonl"
    assert hstech.append_record(record, path=path)["status"] == "appended"
    assert hstech.append_record(record, path=path)["status"] == "skipped"
    changed = dict(record, pe=99.0)
    changed["record_id"] = hstech.record_id(changed)
    assert hstech.append_record(changed, path=path)["status"] == "conflict"

def test_hstech_monthly_valuation_is_official_and_insufficient(project_root):
    ledger = project_root / "data" / "ledger" / "hstech-monthly-valuation.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    count, problems = hstech.check(ledger)
    assert count >= 1 and problems == [] and rows and all(row["frequency"] == "monthly" for row in rows)
    assert all(row["index_code"] == "HSTECH" and row["source_id"] == "hsi.factsheet" for row in rows)
    assert all(row["pb"] is None and row["pe"] > 0 and _is_month_end(row["date"]) for row in rows)
    result = index_line.position(HSTECH, as_of=date(2026, 11, 22))
    assert (result["status"], result["percentile"]) == ("insufficient", None)
    assert result["pe"] > 0 and _is_month_end(result["pe_date"])

# --- 定时任务与手动脚本 ---
@pytest.mark.skipif(sys.platform != "darwin", reason="定时任务只支持 macOS（launchd）")
def test_launchd_scripts_are_manual_and_write_current_entry(project_root, tmp_path):
    install = project_root / "scripts" / "install-daily-update.sh"
    uninstall = project_root / "scripts" / "uninstall-daily-update.sh"
    assert install.exists() and uninstall.exists()
    assert install.stat().st_mode & 0o111 and uninstall.stat().st_mode & 0o111
    for script in (install, uninstall):
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    script_text = install.read_text(encoding="utf-8")
    for marker in ('echo "plist：$PLIST"', 'echo "程序：$PYTHON"', 'echo "入口：$PROJECT/update"',
                   'echo "工作目录：$PROJECT"'):
        assert marker in script_text
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    dry = subprocess.run(["bash", str(install), "--dry-run"], capture_output=True, text=True, env=env)
    assert dry.returncode == 0 and "launchctl load -w" in dry.stdout
    assert "<key>StartCalendarInterval</key>" in dry.stdout
    assert not (tmp_path / "Library" / "LaunchAgents").exists()
    plist_text = dry.stdout.split("----- plist 内容 -----", 1)[1].split("----------------------", 1)[0].strip()
    parsed = plistlib.loads(plist_text.encode("utf-8"))
    assert parsed["Label"] == "com.investment-system.forward-update"
    assert parsed["RunAtLoad"] is False
    assert parsed["StartCalendarInterval"] == {"Hour": 18, "Minute": 30}
    assert parsed["ProgramArguments"] == [str(project_root / "update")]
    assert parsed["WorkingDirectory"] == str(project_root)
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert Path(parsed[key]).is_relative_to(project_root)
    dry_uninstall = subprocess.run(["bash", str(uninstall), "--dry-run"], capture_output=True, text=True, env=env)
    assert dry_uninstall.returncode == 0 and "launchctl unload" in dry_uninstall.stdout
    assert "将删除" in dry_uninstall.stdout
    live_uninstall = subprocess.run(["bash", str(uninstall)], capture_output=True, text=True, env=env)
    assert live_uninstall.returncode == 0, live_uninstall.stderr
    assert "已卸载定时任务" in live_uninstall.stdout and "unbound variable" not in live_uninstall.stderr

@pytest.mark.parametrize("case", ["ok", "missing", "old-entry", "old-working"])
def test_launchd_check_reports_problems_and_fix(tmp_path, case):
    project = tmp_path / "project"
    old = tmp_path / "old-project"
    plist = tmp_path / "LaunchAgents" / f"{launchd.LABEL}.plist"
    if case == "missing":
        result = launchd.check_launchd(project, plist=plist)
        assert result["status"] == "missing"
        assert any("不存在" in item for item in result["problems"])
        assert any("install-daily-update.sh" in item for item in result["problems"])
        return
    _write_plist(plist, project, entry=str(old / ".venv" / "bin" / "python") if case == "old-entry" else None,
                 working=str(old) if case == "old-working" else None)
    result = launchd.check_launchd(project, plist=plist)
    if case == "ok":
        assert (result["status"], result["problems"]) == ("ok", [])
        return
    assert result["status"] == "mismatch" and any(str(old) in item for item in result["problems"])
    assert any("install-daily-update.sh" in item for item in result["problems"])
    assert str(project) in result["fix"]

def test_no_shell_variable_glued_to_chinese(project_root):
    paths = list((project_root / "scripts").glob("*.sh")) + [project_root / "ask", project_root / "update",
                                                             project_root / "web"]
    problems = []
    for path in paths:
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in re.finditer(r"\$[A-Za-z_][A-Za-z0-9_]*", line):
                following = line[match.end():match.end() + 1]
                if following and ord(following) > 127:
                    problems.append(f"{path.relative_to(project_root)}:{number}: {line.strip()}")
    assert not problems, "\n".join(problems)

def test_no_automatic_install_in_runtime(project_root):
    for path in (project_root / "engine").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "install-daily-update.sh" in text:
            assert "subprocess" not in text and "os.system" not in text, path
    assert "install-daily-update.sh" in (project_root / "CLAUDE.md").read_text(encoding="utf-8")

# --- 页面过期提示、缺口可见性与缓存失效 ---
def test_stale_price_is_first_line_of_ask(monkeypatch):
    monkeypatch.setenv("INVESTMENT_SYSTEM_TODAY", "2026-11-18")
    monkeypatch.setattr(quotes, "latest_snapshot", lambda: _fake_quote_payload())
    service = _service(analysis_date=date(2026, 11, 18), now=datetime(2026, 11, 18, 12, 0, tzinfo=TZ))
    result = service.ask("贵州茅台怎么样")
    assert result.markdown.splitlines()[0] == "价格停在 2026-11-16，已落后 1 个交易日，请运行 ./update 或检查定时任务。"
    assert result.markdown.splitlines()[1] == ""
    status = status_data(service)
    assert status["quote_date"] == "2026-11-16"
    assert (status["stale"]["price_date"], status["stale"]["trading_days"]) == ("2026-11-16", 1)
    assert "价格停在 2026-11-16" in status["stale"]["message"]
    assert not service.ask("最近有什么变动").markdown.startswith("价格停在")

def test_page_shows_stale_banner_and_remaining_gaps(monkeypatch, project_root):
    html = (project_root / "engine" / "app" / "static" / "index.html").read_text(encoding="utf-8")
    script = (project_root / "engine" / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="alert-bar"' in html
    assert "stale.message" in script and "数据已更新" in script
    assert "remaining_gaps" in script and "仍未补上的缺口" in script
    gap = {"kind": "quotes", "key": "2026-11-20", "reason": "历史接口没有返回该交易日收盘价"}
    monkeypatch.setattr(update, "last_run",
                        lambda: {"run_at": "2026-11-22T18:40:00+08:00", "status": "ok", "remaining_gaps": [gap]})
    service = _service(analysis_date=date(2026, 11, 22), now=datetime(2026, 11, 22, 19, 0, tzinfo=TZ))
    card = status_card(service)
    assert "未补数据缺口：1 个" in card
    assert "全市场行情 2026-11-20：历史接口没有返回该交易日收盘价" in card
    result = service.ask("数据状态")
    assert result.intent.name == "status" and "未补数据缺口" in result.markdown

def test_web_cache_invalidates_on_quote_and_ledger_change(tmp_path, monkeypatch):
    ledger = tmp_path / "equity-conclusions.jsonl"
    ledger.write_text("", encoding="utf-8")
    pool = tmp_path / "pool-valuation"
    pool.mkdir()
    (pool / "manifest.json").write_text('{"current": "snapshot-test"}\n', encoding="utf-8")
    state = {"snapshots": [{"price_date": "2026-11-16", "content_hash": "a"}]}
    monkeypatch.setattr(web_app.quotes, "load_manifest", lambda: state)
    monkeypatch.setattr(web_app, "POOL_VALUATION_DIR", pool)
    service = _FakeService(ledger)
    monkeypatch.setattr(pool_cards, "ranking", lambda svc, intent, *, detail=False: svc.ranking(intent, detail=detail))
    app = WebApp(service=service)
    app.overview()
    app.overview()
    assert service.calls == 1
    state["snapshots"].append({"price_date": "2026-11-17", "content_hash": "b"})
    app.overview()
    assert (service.calls, service.resets) == (2, 1)
    ledger.write_text('{"record_id": "concl-x"}\n', encoding="utf-8")
    app.overview()
    assert (service.calls, service.resets) == (3, 2)

# --- 指数序列口径 ---
def test_three_csi_indices_have_official_pe_series(project_root):
    store = SeriesStore(project_root / "data" / "series")
    for meta in index_line.INDEXES[:3]:
        found = store.find(meta["instrument_id"], METRIC_OFFICIAL_PE_ROLLING, frequency=FREQ_DAILY)
        assert found is not None
        assert found.source.source_id == "csindex.indicators"
        days = [day for day, _ in found.observations]
        assert days and days == sorted(days)
        assert all(len(day) == 10 and day[4] == "-" and day[7] == "-" for day in days)
        assert all(value > 0 for _, value in found.observations)
        assert (found.start_date, found.end_date) == (days[0], days[-1])

def test_position_uses_five_year_daily_window_and_band():
    result = index_line.position("INDEX:000300.SH", as_of=date(2026, 11, 22))
    assert result["status"] == "ok" and result["pe"] > 0
    pe_day = date.fromisoformat(result["pe_date"])
    assert result["pe_date"] == pe_day.isoformat()
    assert result["window_years"] == index_line.WINDOW_YEARS == 5
    assert result["window_start"] == pe_day.replace(year=pe_day.year - index_line.WINDOW_YEARS).isoformat()
    assert result["covered_from"] <= result["window_start"] and result["window_count"] > 1000
    assert 0 <= result["percentile"] <= 100
    band = band_for(result["percentile"])
    assert result["band"]["label"] == band["label"]
    assert result["band"]["band_id"] == "index-position-bands-v1"

def test_percentile_formula_counts_less_and_half_equal():
    # 100 ×（小于 + 0.5 × 等于）/ 观测数：10 比 20 小，两个 20 相等
    assert index_line._percentile([10.0, 20.0, 20.0], 20.0) == pytest.approx(100 * 2 / 3)

def test_short_series_is_insufficient_and_unknown_index_reported():
    observations = [("2022-01-03", 10.0), ("2023-01-03", 20.0), ("2024-01-03", 20.0)]
    result = index_line._series_result(index_line.INDEXES[0], observations, source="test")
    # 5 年窗口要求序列覆盖到 2019 年以前；这里从 2022 才开始，判历史不足
    assert (result["status"], result["percentile"]) == ("insufficient", None)
    assert result["pe"] == pytest.approx(20.0)
    assert index_line.position("INDEX:399006.SZ")["status"] == "unknown_index"

# --- 已批准规则与名称识别 ---
def test_annual_rerun_steps_cover_fetch_snapshot_screen_report_ledger():
    from engine.pools import runner

    steps = runner.annual_steps()
    assert len(steps) == 5
    for line, keyword in zip(steps, ("抓取最新数据", "生成新快照目录", "筛选三池", "写三池报告", "追加三本账本")):
        assert keyword in line

def test_bank_valuation_v21_enabled(project_root):
    approved = json.loads((project_root / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    assert approved["status"] == "approved" and approved["approved"] is True
    run = subprocess.run([sys.executable, "-m", "engine.app", "--no-update", "--json", "招商银行怎么样"],
                         cwd=project_root, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["data"]["company_type"] == "银行池" and payload["data"]["in_bank_pool"] is True

def test_hstech_name_resolution():
    service = _service()
    for text in ("恒生科技", "恒生科技指数", "HSTECH"):
        target = service.target_index.match(text)
        assert target is not None and not target.ambiguous
        assert target.instrument_id == HSTECH
    other = service.target_index.match("恒生指数")
    assert other is not None and (other.scope or {}).get("status") == "out_of_scope"
    assert service.ask("恒生指数 现在什么位置").intent.name == "out_of_scope"

# --- 只读已提交快照 ---
@pytest.mark.parametrize("markers", [CACHE_MARKERS, IGNORED_STATE_MARKERS], ids=["cache", "ignored-state"])
def test_runtime_code_has_no_ignored_reference(project_root, markers):
    problems = []
    for path in _runtime_files(project_root):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in markers:
            if marker in text:
                problems.append(f"{path.relative_to(project_root)} 引用了 {marker!r}")
    assert not problems, "\n".join(problems)

def test_committed_paths_exist_and_are_not_git_ignored(project_root):
    from engine.app.paths import OWNERSHIP as ASK_OWNERSHIP

    assert "data/income-pool/snapshot-" in ASK_OWNERSHIP.as_posix()
    assert CACHE_MARKERS[0] not in ASK_OWNERSHIP.as_posix()
    required = [ASK_OWNERSHIP] + [project_root / relative for relative in (
        "data/policies/equity-policy-v1.1.json", "data/policies/cyclical-industries-v1.json",
        "data/income-pool/snapshot-qps-d8fb7e3718675b93/ownership.csv.gz", "data/ledger/equity-conclusions.jsonl",
        "data/ledger/hstech-monthly-valuation.jsonl", "data/ledger/update-log.jsonl",
        "data/pool-valuation/live/manifest.json", "data/ask/questions.json", "data/ask/acceptance.json")]
    for path in required:
        assert path.exists(), path
        if (project_root / ".git").exists():
            ignored = subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=project_root)
            assert ignored.returncode == 1, f"{path} 被 git 忽略"

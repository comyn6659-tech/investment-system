"""数据层测试：数据事实、行情快照与日更补缺、定时任务与只读快照。"""

from __future__ import annotations

import http.client
import json
import plistlib
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import pytest
import engine.app.web as web_app
from engine.app import pool_cards
from engine.app.service import AskService
from engine.app.status_cards import status_card, status_data
from engine.app.web import WebApp
from engine.data import daily_update as update, launchd, quotes
from engine.data import http as net
from engine.data.facts import DataStatus, Fact, FactError
from engine.data.numeric import NumericError, require_finite, sanitize_for_json
from engine.data.snapshot import Snapshot, stable_digest

TZ = ZoneInfo("Asia/Singapore")
CACHE_MARKERS = ("data/cache", 'data" / "cache', '"cache" /', "CACHE_DIR", "CACHE =")
IGNORED_STATE_MARKERS = ("update-state.json", ".last_series_attempt.json")
RUNTIME_GLOBS = ("engine/**/*.py", "tests/*.py")
CODES = ("600519", "000001", "601398")
PRICES = {"600519": 10.0, "000001": 20.0, "601398": 30.0}
SATURDAY = datetime(2026, 11, 21, 10, 0, tzinfo=TZ)

def _service(analysis_date: date = date(2026, 11, 22), *, now: datetime | None = None) -> AskService:
    return AskService(allow_update=False, analysis_date=analysis_date, now=now)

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

def _python_arguments(project: Path) -> list[str]:
    return [str(project / ".venv" / "bin" / "python"), *launchd.MODULE_ARGUMENTS]

def _write_plist(path: Path, project: Path, *, arguments: list[str] | None = None,
                 working: str | None = None) -> None:
    payload = {"Label": launchd.LABEL,
               "ProgramArguments": arguments if arguments is not None else _python_arguments(project),
               "WorkingDirectory": working if working is not None else str(project),
               "StartCalendarInterval": {"Hour": 18, "Minute": 30}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(payload))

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

def test_update_light_skips_monitoring_and_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    monkeypatch.setattr(update.quotes, "refresh",
                        lambda **kwargs: {"status": "appended", "price_date": "2026-11-13", "rows": 10})
    payload = update.run(now=datetime(2026, 11, 13, 18, 30, tzinfo=TZ), light=True)
    assert [item["step"] for item in payload["steps"]] == ["quotes"]
    assert payload["status"] == "ok"
    assert (tmp_path / "update-log.jsonl").exists()
    last = update.last_run()
    assert last["status"] == "ok" and last["run_at"].startswith("2026-11-13")

def test_update_records_failed_step_and_still_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    monkeypatch.setattr(update, "run_monitoring", lambda clock, dry_run=False: [])
    monkeypatch.setattr(update.quotes, "refresh",
                        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("network down")))
    payload = update.run(now=datetime(2026, 11, 13, 18, 30, tzinfo=TZ))
    assert payload["status"] == "failed"
    failed = [item for item in payload["steps"] if item["status"] == "failed"]
    assert failed and "network down" in failed[0]["error"]
    assert (tmp_path / "update-log.jsonl").exists()

def test_update_log_tracks_gaps_and_daily_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    gap = {"kind": "quotes", "key": "2026-11-20", "label": "全市场行情", "detail": "缺"}
    monkeypatch.setattr(update, "scan_gaps", lambda now=None: [gap])
    monkeypatch.setattr(update, "run_monitoring", lambda clock, dry_run=False: [])
    monkeypatch.setattr(update.quotes, "refresh", lambda **kwargs: {"status": "ok"})
    payload = update.run(now=SATURDAY, commit_data=False)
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

# --- 定时任务与手动脚本 ---
@pytest.mark.skipif(sys.platform != "darwin", reason="定时任务只支持 macOS（launchd）")
def test_launchd_scripts_are_manual_and_call_python_directly(project_root, tmp_path):
    install = project_root / "scripts" / "install-daily-update.sh"
    uninstall = project_root / "scripts" / "uninstall-daily-update.sh"
    assert install.exists() and uninstall.exists()
    assert install.stat().st_mode & 0o111 and uninstall.stat().st_mode & 0o111
    for script in (install, uninstall):
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    script_text = install.read_text(encoding="utf-8")
    for marker in ('echo "plist：$PLIST"', 'echo "程序：$PYTHON"',
                   'echo "入口：-m engine.app.update_cli"', 'echo "工作目录：$PROJECT"'):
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
    # 后台直接调解释器，不经 ./update 或 /bin/sh（macOS 会拦）、不用文件路径
    assert parsed["ProgramArguments"] == [
        str(project_root / ".venv" / "bin" / "python"), "-m", "engine.app.update_cli"]
    assert parsed["WorkingDirectory"] == str(project_root)
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert Path(parsed[key]).is_relative_to(project_root)
    dry_uninstall = subprocess.run(["bash", str(uninstall), "--dry-run"], capture_output=True, text=True, env=env)
    assert dry_uninstall.returncode == 0 and "launchctl unload" in dry_uninstall.stdout
    assert "将删除" in dry_uninstall.stdout
    live_uninstall = subprocess.run(["bash", str(uninstall)], capture_output=True, text=True, env=env)
    assert live_uninstall.returncode == 0, live_uninstall.stderr
    assert "已卸载定时任务" in live_uninstall.stdout and "unbound variable" not in live_uninstall.stderr

@pytest.mark.parametrize("case", ["ok", "missing", "no-program", "old-python", "old-module", "old-shell", "old-working"])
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
    if case == "no-program":
        arguments = []
    elif case == "old-python":
        arguments = [str(old / ".venv" / "bin" / "python"), "-m", "engine.app.update_cli"]
    elif case == "old-shell":  # T5a 旧写法：经 ./update（/bin/sh）启动，macOS 后台会拦
        arguments = [str(project / "update")]
    elif case == "old-module":  # 解释器对、但参数还是文件路径
        arguments = [str(project / ".venv" / "bin" / "python"), str(project / "update")]
    else:
        arguments = _python_arguments(project)
    _write_plist(plist, project, arguments=arguments,
                 working=str(old) if case == "old-working" else None)
    result = launchd.check_launchd(project, plist=plist)
    if case == "ok":
        assert (result["status"], result["problems"]) == ("ok", [])
        return
    assert result["status"] == "mismatch" and result["problems"]
    assert any("install-daily-update.sh" in item for item in result["problems"])
    assert str(project) in result["fix"]
    if case == "no-program":
        assert any("缺少更新程序" in item for item in result["problems"])
    if case in ("old-python", "old-working"):
        assert any(str(old) in item for item in result["problems"])
    if case == "old-shell":
        assert any("Operation not permitted" in item for item in result["problems"])
    if case == "old-module":
        assert any("engine.app.update_cli" in item for item in result["problems"])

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

# --- 已批准规则与名称识别 ---
def test_annual_rerun_steps_cover_fetch_snapshot_screen_report_ledger():
    from engine.pools import runner

    steps = runner.annual_steps()
    assert len(steps) == 5
    for line, keyword in zip(steps, ("抓取最新数据", "生成新快照目录", "筛选三池", "写三池报告", "追加三本账本")):
        assert keyword in line

def test_bank_valuation_v30_approved_still_shows_numbers(project_root):
    """v3.0 修订 1 已批准（2026-12-01）：问答照常算并展示分位，卡片标已批准、不写正式账本。"""
    policy = json.loads((project_root / "data" / "policies" / "bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    assert policy["status"] == "approved" and policy["approved"] is True
    run = subprocess.run([sys.executable, "-m", "engine.app", "--no-update", "--json", "招商银行怎么样"],
                         cwd=project_root, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["data"]["company_type"] == "银行池" and payload["data"]["in_bank_pool"] is True
    assert payload["data"]["conclusion"] in ("candidate_buy_point", "wait", "avoid")
    assert "ledger" not in payload["data"]
    assert "银行专用估值政策 v3.0" in payload["markdown"] and "已批准" in payload["markdown"]
    assert "待审查" not in payload["markdown"]
    # 分位数字随每天行情变化，只钉写法与窗口，不钉某天的股价。
    assert re.search(
        r"市净率 \d+\.\d+ 倍，处于 2018-01 以来（\d+ 个月）\d+\.\d% 分位",
        payload["markdown"])
    assert "分位只说明比自己过去便宜" in payload["markdown"]
    for term in ("PB-ROE 理论价", "现价/理论价", "市场普遍只给理论价的一半左右"):
        assert term not in payload["markdown"], term
    for term in ("三档价值", "买点线", "悲观价值", "资金成本 k"):
        assert term not in payload["markdown"], term

def test_index_and_etf_names_resolve_to_out_of_scope():
    service = _service()
    for text in ("沪深300", "中证500", "恒生科技", "HSTECH", "510300"):
        target = service.target_index.match(text)
        assert target is not None and not target.ambiguous, text
        assert target.kind in ("index", "etf"), text
        assert service.ask(f"{text} 现在什么位置").intent.name == "out_of_scope", text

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
        "data/policies/equity-policy-v2.0.json", "data/policies/bank-valuation-v3.0.json",
        "data/policies/cyclical-industries-v2.json",
        "data/income-pool/snapshot-qps-d8fb7e3718675b93/ownership.csv.gz", "data/ledger/equity-conclusions.jsonl",
        "data/ledger/update-log.jsonl",
        "data/pool-valuation/live/manifest.json", "data/ask/aliases.json")]
    for path in required:
        assert path.exists(), path
        if (project_root / ".git").exists():
            ignored = subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=project_root)
            assert ignored.returncode == 1, f"{path} 被 git 忽略"

# --- §1 除权只认交易所名称标记（T19-补） --------------------------------------
def _write_live_snapshot(live: Path, price_date: str, rows: list[dict]) -> None:
    from engine.data.quote_payload import live_payload

    live.mkdir(parents=True, exist_ok=True)
    payload = live_payload(rows, now=datetime(2026, 11, 17, 16, 30, tzinfo=TZ))
    (live / f"quotes-{price_date}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    manifest_path = live / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {
        "schema_version": "live-quotes-manifest/1", "snapshots": []}
    manifest["snapshots"].append({"file": f"quotes-{price_date}.json", "price_date": price_date})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_ex_rights_detection_uses_name_mark_and_appends(tmp_path):
    """名称 XR / DR 开头才记除权；XD 只分红不记，按价差猜也会误记（T19-补 第 1 条）。"""
    from engine.data import ex_rights

    path = tmp_path / "ex-rights.jsonl"
    rows = [
        {"code": "600519", "name": "XR贵州茅台", "price": 10.0,
         "price_date": "2026-11-17", "previous_close": 12.0},
        {"code": "000001", "name": "DR平安银行", "price": 10.0,
         "price_date": "2026-11-17", "previous_close": 10.0},
        {"code": "601398", "name": "XD工商银行", "price": 9.0,
         "price_date": "2026-11-17", "previous_close": 9.5},
        {"code": "600036", "name": "招商银行", "price": 10.0,
         "price_date": "2026-11-17", "previous_close": 10.0},
    ]
    count = ex_rights.detect_and_append(
        rows, price_date="2026-11-17", path=path,
        now=datetime(2026, 11, 17, 18, 30, tzinfo=TZ),
    )
    assert count == 2
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert {(row["code"], row["date"]) for row in records} == {
        ("600519", "2026-11-17"), ("000001", "2026-11-17")}
    assert records[0]["name"] == "XR贵州茅台"
    assert "tolerance" not in records[0] and "difference" not in records[0]
    # 同一股票同一日期重复识别不重复记；XD 不记。
    assert ex_rights.detect_and_append(rows, price_date="2026-11-17", path=path) == 0
    assert ex_rights.latest_date("601398", path=path) is None
    assert ex_rights.share_stale("600519", "2026-06-30", path=path) == "2026-11-17"
    assert ex_rights.share_stale("600519", "2026-12-31", path=path) is None


def test_quotes_refresh_returns_ex_rights_records_for_shares_step(tmp_path, monkeypatch):
    """行情刷新把识别到的除权记录带在结果里，供每日更新重抓股本（T19-补 第 2 条）。"""
    from engine.data import ex_rights

    live = tmp_path / "live"
    _write_live_snapshot(live, "2026-11-17", [
        {"code": "600519", "name": "XR贵州茅台", "price": 10.0,
         "price_date": "2026-11-17", "previous_close": 10.0},
    ])
    path = tmp_path / "ex-rights.jsonl"
    monkeypatch.setattr(quotes, "LIVE_DIR", live)
    monkeypatch.setattr(ex_rights, "EX_RIGHTS_PATH", path)
    result = ex_rights.annotate_result(
        {"status": "appended"}, now=datetime(2026, 11, 17, 18, 30, tzinfo=TZ),
        latest=quotes.latest_snapshot,
    )
    assert result["ex_rights_detected"] == 1
    assert result["ex_rights_records"][0]["code"] == "600519"
    assert ex_rights.latest_date("600519", path=path) == "2026-11-17"


def test_update_full_refetches_shares_for_new_ex_rights(tmp_path, monkeypatch):
    """完整更新在行情之后跑「除权重抓股本」一步，轻量更新不跑（T19-补 第 2 条）。"""
    from engine.monitor import shares_refresh

    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    monkeypatch.setattr(update, "run_monitoring", lambda clock, dry_run=False: [])
    seen: dict = {}

    def fake_refresh(records, **kwargs):
        seen["records"] = list(records)
        return {"status": "ok", "codes": ["600519"], "updated": 1, "bank_codes": []}

    monkeypatch.setattr(shares_refresh, "refresh_ex_rights_shares", fake_refresh)
    monkeypatch.setattr(update.quotes, "refresh", lambda **kwargs: {
        "status": "appended", "price_date": "2026-11-17", "rows": 10,
        "ex_rights_records": [{"code": "600519", "date": "2026-11-17", "name": "XR贵州茅台"}],
    })
    payload = update.run(now=datetime(2026, 11, 17, 18, 30, tzinfo=TZ), commit_data=False)
    steps = {item["step"]: item for item in payload["steps"]}
    assert steps["ex_rights_shares"]["status"] == "ok"
    assert seen["records"][0]["code"] == "600519"

    seen.clear()
    light = update.run(
        now=datetime(2026, 11, 17, 19, 0, tzinfo=TZ), light=True, commit_data=False,
    )
    assert [item["step"] for item in light["steps"]] == ["quotes"] and seen == {}

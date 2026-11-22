"""batch8 hotfix B1–B6：缺口回看、补缺、重试与可见性。"""

from __future__ import annotations

import http.client
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from engine.ask.service import AskService
from engine.data.snapshot import stable_digest
from engine.forward import official, quotes, retry, series, update
from engine.series.models import (
    FREQ_DAILY,
    METRIC_OFFICIAL_CLOSE,
    METRIC_OFFICIAL_PE_ROLLING,
    METRIC_TOTAL_RETURN_CLOSE,
)

TZ = ZoneInfo("Asia/Singapore")
SATURDAY = datetime(2026, 11, 21, 10, 0, tzinfo=TZ)
CODES = ("600519", "000001", "601398")
PRICES = {"600519": 10.0, "000001": 20.0, "601398": 30.0}


def _snapshot(date_text: str, prices: dict[str, float]) -> dict:
    rows = [
        {
            "code": code,
            "name": code,
            "price": price,
            "price_date": date_text,
            "previous_close": price,
        }
        for code, price in prices.items()
    ]
    body = {
        "schema_version": "live-quotes/1",
        "price_date": date_text,
        "mixed_price_dates": False,
        "all_price_dates": [date_text],
        "fetched_at": "2026-11-20T18:00:00+08:00",
        "source": {"source_id": "tencent.quote_snapshot"},
        "rows": rows,
    }
    body["content_hash"] = stable_digest(
        {key: body[key] for key in ("schema_version", "price_date", "rows")}
    )
    return body


def _install_quotes(tmp_path: Path, dates: list[str], monkeypatch) -> dict:
    entries = []
    for date_text in dates:
        body = _snapshot(date_text, PRICES)
        (tmp_path / f"quotes-{date_text}.json").write_text(json.dumps(body), encoding="utf-8")
        entries.append(
            {
                "file": f"quotes-{date_text}.json",
                "price_date": date_text,
                "rows": len(body["rows"]),
                "content_hash": body["content_hash"],
                "fetched_at": body["fetched_at"],
            }
        )
    manifest = {"schema_version": "live-quotes-manifest/1", "snapshots": entries}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(quotes, "LIVE_DIR", tmp_path)
    monkeypatch.setattr(quotes, "_codes", lambda: list(CODES))
    monkeypatch.setattr(quotes, "_names", lambda: {code: code for code in CODES})
    return manifest


def _history_rows(code: str, dates: list[str]) -> list[dict]:
    return [
        {
            "date": date_text,
            "close": PRICES[code] if date_text in ("2026-11-13", "2026-11-18", "2026-11-19") else PRICES[code] + 1,
            "previous_close": PRICES[code],
        }
        for date_text in dates
    ]


def test_b1_quote_gaps_look_back_to_first_record_on_weekend(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-19"], monkeypatch)
    assert [day.isoformat() for day in quotes.gap_dates(now=SATURDAY)] == ["2026-11-20"]
    assert [item["key"] for item in quotes.gaps(now=SATURDAY)] == ["2026-11-20"]


def test_b2_saturday_backfills_friday_and_marks_manifest(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-19"], monkeypatch)
    old = (tmp_path / "quotes-2026-11-19.json").read_bytes()

    monkeypatch.setattr(
        quotes,
        "fetch_quotes",
        lambda codes, now=None: [
            {"code": code, "name": code, "price": PRICES[code], "price_date": "2026-11-20", "previous_close": PRICES[code]}
            for code in CODES
        ],
    )
    monkeypatch.setattr(
        quotes,
        "fetch_history",
        lambda code, start, end, timeout=20: [
            {"date": "2026-11-19", "close": PRICES[code]},
            {"date": "2026-11-20", "close": PRICES[code]},
        ],
    )

    result = quotes.refresh(now=SATURDAY)
    assert result["status"] == "appended"
    assert result["gaps_found"] == 1 and result["gaps_filled"] == 1
    assert result["price_date"] == "2026-11-20"

    body = json.loads((tmp_path / "quotes-2026-11-20.json").read_text(encoding="utf-8"))
    assert body["price_date"] == "2026-11-20"
    assert body["source"] == "backfill"
    assert body["source_url"].startswith("https://web.ifzq.gtimg.cn")
    assert {row["code"]: row["price"] for row in body["rows"]} == PRICES
    entry = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["snapshots"][-1]
    assert entry["source"] == "backfill" and entry["source_url"]
    assert (tmp_path / "quotes-2026-11-19.json").read_bytes() == old


def test_b2_middle_gaps_are_filled_and_existing_file_is_not_rewritten(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-13", "2026-11-18"], monkeypatch)
    old = (tmp_path / "quotes-2026-11-18.json").read_bytes()
    monkeypatch.setattr(quotes, "fetch_quotes", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no live")))
    monkeypatch.setattr(
        quotes,
        "fetch_history",
        lambda code, start, end, timeout=20: _history_rows(
            code, ["2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]
        ),
    )
    result = quotes.refresh(now=datetime(2026, 11, 18, 18, 0, tzinfo=TZ))
    assert result["status"] == "appended"
    assert result["gaps_filled"] == 2
    assert sorted(path.name for path in tmp_path.glob("quotes-2026-11-1[67].json")) == [
        "quotes-2026-11-16.json",
        "quotes-2026-11-17.json",
    ]
    assert (tmp_path / "quotes-2026-11-18.json").read_bytes() == old


def test_b2_mismatch_aborts_without_writing(tmp_path, monkeypatch):
    _install_quotes(tmp_path, ["2026-11-19"], monkeypatch)
    monkeypatch.setattr(
        quotes,
        "fetch_quotes",
        lambda codes, now=None: [
            {"code": code, "name": code, "price": PRICES[code], "price_date": "2026-11-20", "previous_close": PRICES[code]}
            for code in CODES
        ],
    )
    monkeypatch.setattr(
        quotes,
        "fetch_history",
        lambda code, start, end, timeout=20: [
            {"date": "2026-11-19", "close": PRICES[code]},
            {"date": "2026-11-20", "close": PRICES[code] + 0.02},
        ],
    )
    result = quotes.refresh(now=SATURDAY)
    assert result["status"] == "failed"
    assert result["gaps_filled"] == 0
    assert "误差" in result["error"]
    assert not (tmp_path / "quotes-2026-11-20.json").exists()


def _official_record(date_text: str, code: str, name: str, pe: float = 13.0) -> dict:
    record = {
        "date": date_text,
        "pe": pe,
        "pe_field": "peg",
        "pe_definition": "test",
        "pb": None,
        "pb_note": "test",
        "source_id": "csindex.indexCsiDsPe",
        "source_url": "https://www.csindex.com.cn/",
        "index_code": code,
        "index_name": name,
        "recorded_at": "2026-11-20T18:00:00+08:00",
    }
    record["record_id"] = official.record_id(record)
    return record


def test_b2_official_valuation_only_current_day_is_reported_not_substituted(tmp_path, monkeypatch):
    path = tmp_path / "official.jsonl"
    monkeypatch.setattr(official, "LEDGER", path)
    existing = []
    for code, name in official.INDICES:
        existing.append(_official_record("2026-11-16", code, name))
        existing.append(_official_record("2026-11-20", code, name))
    official.append_records(existing, path=path)
    latest = [_official_record("2026-11-20", code, name) for code, name in official.INDICES]
    monkeypatch.setattr(official, "build_records", lambda now=None: latest)

    result = official.run(now=datetime(2026, 11, 22, 19, 0, tzinfo=TZ))
    assert result["gaps_found"] == 9
    assert result["gaps_filled"] == 0
    assert len(result["unfilled"]) == 9
    assert all("来源只提供当日" in item["reason"] for item in result["unfilled"])
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert {row["date"] for row in rows} == {"2026-11-16", "2026-11-20"}


def test_b1_official_series_gaps_count_three_indices():
    class Store:
        def find(self, instrument_id, metric, *, frequency):
            assert frequency == FREQ_DAILY
            return SimpleNamespace(
                observations=tuple(
                    (day.isoformat(), 1.0)
                    for day in (date(2026, 11, 16), date(2026, 11, 19), date(2026, 11, 20))
                )
            )

    gaps = series.gaps(now=SATURDAY, store=Store())
    # 窗口内 11-17、11-18 缺；每天三个指数。
    assert len(gaps) == 6
    assert {item["key"].split("/")[-1] for item in gaps} == {"2026-11-17", "2026-11-18"}


def test_b4_retry_three_attempts_then_success_and_four_failures():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise http.client.IncompleteRead(b"x", 1)
        return "ok"

    assert retry.retry_call(flaky, sleep=lambda _seconds: None) == "ok"
    assert len(calls) == 3

    calls.clear()

    def broken():
        calls.append(1)
        raise ConnectionResetError("reset")

    with pytest.raises(ConnectionResetError):
        retry.retry_call(broken, sleep=lambda _seconds: None)
    assert len(calls) == 4


def test_b6_update_log_has_gap_counts_and_remaining_list(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "LOG", tmp_path / "update-log.jsonl")
    gap = {"kind": "quotes", "key": "2026-11-20", "label": "全市场行情", "detail": "缺"}
    monkeypatch.setattr(update, "scan_gaps", lambda now=None: [gap])
    monkeypatch.setattr(update, "run_monitoring", lambda clock, dry_run=False: [])
    monkeypatch.setattr(update.series, "refresh_official_series", lambda **kwargs: {"status": "ok"})
    monkeypatch.setattr(update.series, "refresh_signal_ledger", lambda **kwargs: {"status": "ok"})
    monkeypatch.setattr(update.quotes, "refresh", lambda **kwargs: {"status": "ok"})
    monkeypatch.setattr(update.official, "run", lambda **kwargs: {"status": "ok", "added": [], "skipped": []})
    monkeypatch.setattr(update.hstech, "run", lambda **kwargs: {"status": "skipped"})

    payload = update.run(now=SATURDAY)
    quote_step = next(item for item in payload["steps"] if item["step"] == "quotes")
    assert quote_step["gaps_found"] == 1
    assert quote_step["gaps_filled"] == 0
    assert quote_step["gaps_unfilled"] == 1
    assert "发现缺口 1 个、补上 0 个、无法补 1 个" in quote_step["gap_summary"]
    assert payload["remaining_gaps"]
    assert update.last_run()["remaining_gaps"] == payload["remaining_gaps"]


def test_b6_ask_status_lists_remaining_gaps(monkeypatch):
    monkeypatch.setattr(
        update,
        "last_run",
        lambda: {
            "run_at": "2026-11-22T18:40:00+08:00",
            "status": "ok",
            "remaining_gaps": [
                {"kind": "quotes", "key": "2026-11-20", "reason": "历史接口没有返回该交易日收盘价"}
            ],
        },
    )
    service = AskService(
        allow_update=False,
        write_ledger=False,
        analysis_date=date(2026, 11, 22),
        now=datetime(2026, 11, 22, 19, 0, tzinfo=TZ),
    )
    card = service._status_card()
    assert "未补数据缺口：1 个" in card
    assert "全市场行情 2026-11-20：历史接口没有返回该交易日收盘价" in card


def test_b6_page_status_has_gap_list_and_ask_recognizes_status():
    script = (Path(__file__).resolve().parent.parent / "engine" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    assert "remaining_gaps" in script
    assert "仍未补上的缺口" in script
    service = AskService(
        allow_update=False,
        write_ledger=False,
        analysis_date=date(2026, 11, 22),
        now=datetime(2026, 11, 22, 19, 0, tzinfo=TZ),
    )
    result = service.ask("数据状态")
    assert result.intent.name == "status"
    assert "未补数据缺口" in result.markdown

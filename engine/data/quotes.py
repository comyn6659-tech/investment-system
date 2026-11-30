"""全市场行情快照的前向刷新（只追加、重复跳过）。

行情来自腾讯财经 `qt.gtimg.cn`，与第十批批量输入同源同解析口径：
- 逐行按行情时间戳判断：行情日早于今天 → 当前价即该日收盘价；
  行情日等于今天且未到 15:00 → 取昨收；15:00 后 → 取当前价（当日收盘）；
- 价格日期逐行记录，不用系统时间硬套行情日期；
- 每个交易日一个不可变文件 `data/pool-valuation/live/quotes-YYYY-MM-DD.json`；
- 同一价格日期再次运行：内容一致跳过，内容不同报冲突，不覆盖。

batch8 补丁起，每次刷新先回看最近 30 个交易日：缺的交易日用腾讯历史日线
（不复权）补齐（补缺实现在 `engine.data.quote_backfill`）；补齐前用 2–3 只股票与
实时/已存档收盘价核对，误差 ≥ 0.01 元就整批不写并报错。补出的快照在清单里
标 `source: backfill`。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from engine.clock import now as clock_now
from engine.data import ex_rights, quote_backfill
from engine.data.http import retry_call
from engine.data.quote_common import HISTORY_URL, QUOTE_URL, QuoteBackfillError, QuoteError
from engine.data.quote_payload import live_payload
from engine.data.snapshot import stable_digest
from engine.data.trading_calendar import is_trading_day, previous_trading_day
from engine.data.trading_days import trading_day_window

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
EQUITY_LIST = ROOT / "data" / "registry" / "cn_a_equities.json"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
CHUNK = 200


def _registry_rows() -> list[dict[str, Any]]:
    payload = json.loads(EQUITY_LIST.read_text(encoding="utf-8"))
    rows = payload["rows"]
    columns = list(payload.get("columns") or [])
    code_index = columns.index("code") if "code" in columns else 0
    name_index = columns.index("name") if "name" in columns else None
    venue_index = columns.index("venue") if "venue" in columns else None
    output = []
    for row in rows:
        if venue_index is not None and str(row[venue_index]) not in ("SSE", "SZSE"):
            continue  # 北交所不在好公司池/个股政策范围，也不在批量估值表中
        output.append(
            {
                "code": str(row[code_index]).zfill(6),
                "name": str(row[name_index]) if name_index is not None else "",
            }
        )
    return output


def _codes() -> list[str]:
    return sorted({row["code"] for row in _registry_rows()})


def _names() -> dict[str, str]:
    return {row["code"]: row["name"] for row in _registry_rows()}


def _prev_trading_day(day: date) -> date:
    return previous_trading_day(day)


def _quote_price(
    *, current: float, previous: float | None, quote_day: date, clock: datetime
) -> tuple[float, date]:
    """按行情时间戳与当前时间决定价格与价格日期（H1 日期修正）。

    - 行情日早于今天：腾讯的「当前价」就是该行情日收盘价 → 当前价，日期行情日；
    - 行情日等于今天且未到 15:00：盘中/开盘前 → 昨收，日期为今天之前的上一个交易日；
    - 行情日等于今天且 15:00 后：收盘价 → 当前价，日期今天。
    """
    today = clock.date()
    if quote_day < today:
        return current, quote_day
    if quote_day == today and clock.hour < 15 and is_trading_day(today):
        if previous is not None and previous > 0:
            return previous, _prev_trading_day(today - timedelta(days=1))
        # 没有昨收时只能退回当前价；不把盘中价标成今天收盘。
        return current, quote_day
    return current, quote_day


def parse_quotes(text: str, *, now: datetime | None = None) -> list[dict]:
    """解析腾讯行情文本；逐行按行情时间戳决定 price / price_date。"""
    clock = clock_now(default=now)
    rows: list[dict] = []
    for line in text.splitlines():
        match = re.match(r'v_(?:sh|sz)(\d{6})="(.+)"', line.strip())
        if not match:
            continue
        code, payload = match.groups()
        fields = payload.split("~")
        if len(fields) < 40:
            continue
        try:
            current = float(fields[3])
            previous = float(fields[4]) if fields[4] else None
        except (TypeError, ValueError):
            continue
        if current <= 0:
            continue
        timestamp = next((item for item in fields if re.fullmatch(r"\d{14}", item)), None)
        quote_day = (
            date(int(timestamp[:4]), int(timestamp[4:6]), int(timestamp[6:8]))
            if timestamp
            else clock.date()
        )
        price, price_day = _quote_price(
            current=current, previous=previous, quote_day=quote_day, clock=clock
        )
        rows.append(
            {
                "code": code,
                "name": fields[1],
                "price": price,
                "price_date": price_day.isoformat(),
                "previous_close": previous,
            }
        )
    return rows


def _fetch_quotes_once(
    symbols: str, *, clock: datetime, timeout: int = 30
) -> list[dict]:
    request = urllib.request.Request(
        f"{QUOTE_URL}q={symbols}", headers={"User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("gbk", errors="ignore")
    return parse_quotes(text, now=clock)


def fetch_quotes(codes: list[str], *, now: datetime | None = None, timeout: int = 30) -> list[dict]:
    """抓取全市场行情；返回逐行字典（code/name/price/price_date/previous_close）。

    每个分批请求独立重试：超时、IncompleteRead、RemoteDisconnected、连接重置
    都按 2s/5s/10s 再试，最多 4 次。
    """
    clock = clock_now(default=now)
    rows: list[dict] = []
    for start in range(0, len(codes), CHUNK):
        chunk = codes[start : start + CHUNK]
        symbols = ",".join(("sh" if code.startswith("6") else "sz") + code for code in chunk)
        chunk_rows = retry_call(lambda: _fetch_quotes_once(symbols, clock=clock, timeout=timeout))
        rows.extend(chunk_rows)
        time.sleep(0.05)
    if not rows:
        raise QuoteError("腾讯行情没有返回任何可用行")
    return rows


def _history_symbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def _history_url(code: str, start: date, end: date) -> str:
    param = f"{_history_symbol(code)},day,{start.isoformat()},{end.isoformat()},640,"
    return f"{HISTORY_URL}?{urllib.parse.urlencode({'param': param})}"


def fetch_history(
    code: str, start: date, end: date, *, timeout: int = 20
) -> list[dict[str, Any]]:
    """腾讯历史日线（不复权）。返回 date/close/previous_close，按日期升序。"""
    url = _history_url(code, start, end)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    def load() -> dict[str, Any]:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    payload = retry_call(load)
    block = (payload.get("data") or {}).get(_history_symbol(code)) or {}
    raw_rows = block.get("day") or block.get("qfqday") or []
    rows: list[dict[str, Any]] = []
    for raw in raw_rows:
        if not raw or len(raw) < 3:
            continue
        try:
            close = float(raw[2])
        except (TypeError, ValueError):
            continue
        rows.append({"date": str(raw[0])[:10], "close": close})
    rows.sort(key=lambda row: row["date"])
    for index, row in enumerate(rows):
        row["previous_close"] = rows[index - 1]["close"] if index > 0 else None
    return [row for row in rows if start.isoformat() <= row["date"] <= end.isoformat()]


def _load_manifest() -> dict[str, Any]:
    path = LIVE_DIR / "manifest.json"
    if not path.exists():
        return {"schema_version": "live-quotes-manifest/1", "snapshots": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_manifest(manifest: dict[str, Any]) -> None:
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    (LIVE_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_manifest() -> dict[str, Any]:
    return _load_manifest()


def latest_snapshot() -> dict[str, Any] | None:
    """最新一个行情快照（按价格日期）。"""
    manifest = _load_manifest()
    entries = sorted(manifest.get("snapshots") or [], key=lambda item: item["price_date"])
    if not entries:
        return None
    entry = entries[-1]
    path = LIVE_DIR / entry["file"]
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("content_hash") != stable_digest(
        {
            "schema_version": payload["schema_version"],
            "price_date": payload["price_date"],
            "rows": payload["rows"],
        }
    ):
        raise QuoteError(f"行情快照内容哈希不一致：{path.name}")
    return payload


def latest_quotes() -> dict[str, dict]:
    """code → 行情行；没有快照时返回空字典。"""
    payload = latest_snapshot()
    if payload is None:
        return {}
    return {row["code"]: row for row in payload["rows"]}


def expected_price_date(now: datetime | None = None) -> str:
    """当前时点应取到的最新收盘价日期。

    - 交易日 15:00 后：今天；
    - 交易日 15:00 前（含凌晨、开盘前）：今天之前的上一个交易日；
    - 非交易日：最近一个交易日。
    """
    clock = clock_now(default=now)
    day = clock.date()
    if is_trading_day(day) and clock.hour >= 15:
        return day.isoformat()
    return _prev_trading_day(day - timedelta(days=1)).isoformat()


def gap_dates(*, now: datetime | None = None, manifest: dict[str, Any] | None = None) -> list[date]:
    """回看窗口内缺少行情快照的交易日。

    首次运行（还没有任何快照）不回溯 30 天；有快照后，从最早快照起算。
    交易日 15:00 后的“今天”留给实时抓取，不用历史日线补。
    """
    clock = clock_now(default=now)
    manifest = manifest if manifest is not None else _load_manifest()
    entries = sorted(manifest.get("snapshots") or [], key=lambda item: item["price_date"])
    expected = date.fromisoformat(expected_price_date(clock))
    if not entries:
        return []
    first = str(entries[0]["price_date"])
    present = {str(entry["price_date"]) for entry in entries}
    missing = [
        day
        for day in trading_day_window(expected, first=first)
        if day.isoformat() not in present
    ]
    today_live = is_trading_day(clock.date()) and clock.hour >= 15
    if today_live:
        missing = [day for day in missing if day < expected]
    return missing


def gaps(*, now: datetime | None = None, manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """行情缺口清单（供 update 与数据状态共用）。"""
    output = []
    for day in gap_dates(now=now, manifest=manifest):
        output.append(
            {
                "kind": "quotes",
                "key": day.isoformat(),
                "label": "全市场行情",
                "detail": f"缺少 quotes-{day.isoformat()}.json",
            }
        )
    return output


def price_lag(now: datetime | None = None) -> dict[str, Any] | None:
    """最新行情落后于应取日期时返回滞后信息；不落后返回 None。"""
    clock = clock_now(default=now)
    payload = latest_snapshot()
    if payload is None:
        return None
    latest = date.fromisoformat(str(payload["price_date"]))
    expected = date.fromisoformat(expected_price_date(clock))
    if latest >= expected:
        return None
    cursor = latest
    trading_days = 0
    while cursor < expected:
        cursor += timedelta(days=1)
        if is_trading_day(cursor):
            trading_days += 1
    message = (
        f"价格停在 {latest.isoformat()}，已落后 {trading_days} 个交易日，"
        "请运行 ./update 或检查定时任务。"
    )
    return {
        "price_date": latest.isoformat(),
        "expected_price_date": expected.isoformat(),
        "trading_days": trading_days,
        "message": message,
    }


def stale_price_message(now: datetime | None = None) -> str | None:
    data = price_lag(now)
    return str(data["message"]) if data else None


def is_fresh(now: datetime | None = None) -> bool:
    payload = latest_snapshot()
    if payload is None:
        return False
    return payload["price_date"] >= expected_price_date(now)


def _backfill_env() -> quote_backfill.BackfillEnv:
    """补缺要用的当前实现：调用时现取，测试替换本模块同名对象即可生效。"""
    return quote_backfill.BackfillEnv(
        live_dir=LIVE_DIR,
        codes=_codes,
        names=_names,
        fetch_quotes=fetch_quotes,
        fetch_history=fetch_history,
        latest_snapshot=latest_snapshot,
        write_manifest=_write_manifest,
    )


def _refresh_base(missing: list[date], latest: dict[str, Any] | None) -> dict[str, Any]:
    """刷新结果的基础字段（补缺前后共用）。"""
    latest_date = latest["price_date"] if latest else None
    return {
        "gaps_found": len(missing),
        "gaps_filled": 0,
        "unfilled": [],
        "price_date": latest_date,
        "rows": len(latest["rows"]) if latest else 0,
        "file": f"quotes-{latest_date}.json" if latest_date else None,
    }


def _skipped_result(base: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    """不联网时的结果：缺口逐条标 skip-network。"""
    return {
        **base,
        "status": "skipped",
        "reason": "skip-network",
        "unfilled": [{"key": key, "reason": "skip-network"} for key in keys],
    }


def _backfill_failed(base: dict[str, Any], missing: list[date], exc: Exception) -> dict[str, Any]:
    """补缺整体失败：每个缺口都记同一条原因，不写任何文件。"""
    message = f"{type(exc).__name__}: {exc}"
    return {
        **base,
        "status": "failed",
        "reason": "补缺失败",
        "error": message,
        "unfilled": [{"key": day.isoformat(), "reason": message} for day in missing],
    }


def _backfill_base(
    base: dict[str, Any], *, filled: list[str], unfilled: list[dict[str, str]]
) -> dict[str, Any]:
    """补缺成功后的基础字段：以最新快照为准更新。"""
    latest = latest_snapshot()
    latest_date = latest["price_date"] if latest else None
    base.update(
        {
            "gaps_filled": len(filled),
            "unfilled": unfilled,
            "backfilled": filled,
            "price_date": latest_date,
            "rows": len(latest["rows"]) if latest else 0,
            "file": f"quotes-{latest_date}.json" if latest_date else None,
        }
    )
    return base


def _unfilled_result(base: dict[str, Any], unfilled: list[dict[str, str]]) -> dict[str, Any]:
    """有缺口没补上：判失败并汇总原因。"""
    reasons = "；".join(f"{item['key']} {item['reason']}" for item in unfilled)
    return {**base, "status": "failed", "reason": "有缺口未补上", "error": reasons}


def _covered_result(
    base: dict[str, Any],
    latest: dict[str, Any],
    *,
    filled: list[str],
    unfilled: list[dict[str, str]],
) -> dict[str, Any]:
    """补缺后最新快照已覆盖预期日期：不再抓实时行情。"""
    latest_date = latest["price_date"]
    return {
        **base,
        "status": "appended" if filled else "skipped",
        "reason": "补缺后已覆盖预期价格日期" if filled else "已有不早于预期价格日期的快照",
        "price_date": latest_date,
        "rows": len(latest["rows"]),
        "file": f"quotes-{latest_date}.json",
        "gaps_found": base["gaps_found"],
        "gaps_filled": len(filled),
        "unfilled": unfilled,
    }


def _existing_entry(manifest: dict[str, Any], price_date: str) -> dict[str, Any] | None:
    """清单里同一价格日期的记录。"""
    return next(
        (
            item
            for item in manifest.get("snapshots") or []
            if item["price_date"] == price_date
        ),
        None,
    )


def _snapshot_result(
    base: dict[str, Any], body: dict[str, Any], *, status: str, reason: str
) -> dict[str, Any]:
    """实时快照的冲突/跳过结果（不含补缺统计）。"""
    return {
        **base,
        "status": status,
        "reason": reason,
        "price_date": body["price_date"],
        "rows": len(body["rows"]),
        "file": f"quotes-{body['price_date']}.json",
    }


def _write_live_snapshot(manifest: dict[str, Any], body: dict[str, Any], file_name: str) -> None:
    """写一个实时行情快照并登记到清单。"""
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    path = LIVE_DIR / file_name
    path.write_text(
        json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    manifest.setdefault("snapshots", []).append(
        {
            "file": file_name,
            "price_date": body["price_date"],
            "rows": len(body["rows"]),
            "content_hash": body["content_hash"],
            "fetched_at": body["fetched_at"],
            "source": "live",
            "source_url": QUOTE_URL,
        }
    )
    manifest["snapshots"].sort(key=lambda item: item["price_date"])
    _write_manifest(manifest)


def _live_snapshot_result(
    clock: datetime,
    manifest: dict[str, Any],
    base: dict[str, Any],
    *,
    filled: list[str],
    unfilled: list[dict[str, str]],
) -> dict[str, Any]:
    """抓实时行情写新快照；同一天内容一致跳过、内容不同报冲突。"""
    rows = fetch_quotes(_codes(), now=clock)
    body = live_payload(rows, now=clock)
    file_name = f"quotes-{body['price_date']}.json"
    existing = _existing_entry(manifest, body["price_date"])
    if existing is not None:
        if existing.get("content_hash") != body["content_hash"]:
            return _snapshot_result(
                base,
                body,
                status="conflict",
                reason=f"{body['price_date']} 已有不同内容的行情快照，拒绝覆盖",
            )
        return _snapshot_result(base, body, status="skipped", reason="同一价格日期内容一致")
    if (LIVE_DIR / file_name).exists():
        return _snapshot_result(
            base,
            body,
            status="conflict",
            reason=f"{file_name} 已存在但不在清单中，拒绝覆盖",
        )
    _write_live_snapshot(manifest, body, file_name)
    return {
        **_snapshot_result(base, body, status="appended", reason="新行情快照"),
        "gaps_found": base["gaps_found"],
        "gaps_filled": len(filled),
        "unfilled": unfilled,
    }


def refresh(
    *, now: datetime | None = None, skip_network: bool = False,
    ex_rights_tolerance: float | None = None,
) -> dict[str, Any]:
    """刷新全市场行情：先补最近 30 个交易日的缺口，再取最新。

    `ex_rights_tolerance` 由调用方从规则文件读入；为空时不做除权识别（测试与只读调用）。
    """
    clock = clock_now(default=now)
    manifest = _load_manifest()
    missing = gap_dates(now=clock, manifest=manifest)
    base = _refresh_base(missing, latest_snapshot())
    if skip_network:
        return ex_rights.annotate_result(
            _skipped_result(base, [day.isoformat() for day in missing]),
            tolerance=ex_rights_tolerance, now=clock,
            latest=latest_snapshot, live_dir=LIVE_DIR,
        )

    filled: list[str] = []
    unfilled: list[dict[str, str]] = []
    if missing:
        try:
            filled, unfilled = quote_backfill.fill_missing(
                _backfill_env(), clock, missing, manifest
            )
        except Exception as exc:  # noqa: BLE001 - 核对失败等要如实记，不写任何文件
            return ex_rights.annotate_result(
                _backfill_failed(base, missing, exc), tolerance=ex_rights_tolerance,
                now=clock, latest=latest_snapshot, live_dir=LIVE_DIR,
            )
        base = _backfill_base(base, filled=filled, unfilled=unfilled)
        if unfilled:
            return ex_rights.annotate_result(
                _unfilled_result(base, unfilled), tolerance=ex_rights_tolerance,
                now=clock, latest=latest_snapshot, live_dir=LIVE_DIR,
            )

    latest = latest_snapshot()
    if latest is not None and latest["price_date"] >= expected_price_date(clock):
        return ex_rights.annotate_result(
            _covered_result(base, latest, filled=filled, unfilled=unfilled),
            tolerance=ex_rights_tolerance, now=clock,
            latest=latest_snapshot, live_dir=LIVE_DIR,
        )
    return ex_rights.annotate_result(
        _live_snapshot_result(clock, manifest, base, filled=filled, unfilled=unfilled),
        tolerance=ex_rights_tolerance, now=clock,
        latest=latest_snapshot, live_dir=LIVE_DIR,
    )


__all__ = [
    "LIVE_DIR",
    "QuoteBackfillError",
    "QuoteError",
    "expected_price_date",
    "fetch_history",
    "fetch_quotes",
    "gap_dates",
    "gaps",
    "is_fresh",
    "latest_quotes",
    "latest_snapshot",
    "load_manifest",
    "parse_quotes",
    "price_lag",
    "refresh",
    "stale_price_message",
]

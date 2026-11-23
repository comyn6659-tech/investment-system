"""全市场行情快照的前向刷新（只追加、重复跳过）。

行情来自腾讯财经 `qt.gtimg.cn`，与第十批批量输入同源同解析口径：
- 逐行按行情时间戳判断：行情日早于今天 → 当前价即该日收盘价；
  行情日等于今天且未到 15:00 → 取昨收；15:00 后 → 取当前价（当日收盘）；
- 价格日期逐行记录，不用系统时间硬套行情日期；
- 每个交易日一个不可变文件 `data/pool-valuation/live/quotes-YYYY-MM-DD.json`；
- 同一价格日期再次运行：内容一致跳过，内容不同报冲突，不覆盖。

batch8 补丁起，每次刷新先回看最近 30 个交易日：缺的交易日用腾讯历史日线
（不复权）补齐；补齐前用 2–3 只股票与实时/已存档收盘价核对，误差 ≥ 0.01 元
就整批不写并报错。补出的快照在清单里标 `source: backfill`。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from engine.data.snapshot import stable_digest
from engine.data.trading_calendar import is_trading_day, previous_trading_day
from engine.data.trading_days import trading_day_window
from engine.data.http import retry_call

TZ = ZoneInfo("Asia/Singapore")
ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
EQUITY_LIST = ROOT / "data" / "registry" / "cn_a_equities.json"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
QUOTE_URL = "https://qt.gtimg.cn/"
HISTORY_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
CHUNK = 200
SCHEMA_VERSION = "live-quotes/1"
VALIDATION_CODES = ("600519", "000001", "601398")
VALIDATION_TOLERANCE = 0.01


class QuoteError(RuntimeError):
    pass


class QuoteBackfillError(QuoteError):
    pass


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(TZ)


def _stamp(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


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
    clock = _now(now)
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
    clock = _now(now)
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


def _payload(rows: list[dict], *, now: datetime) -> dict[str, Any]:
    dates = sorted({row["price_date"] for row in rows})
    if not dates:
        raise QuoteError("行情快照没有价格日期")
    price_date = dates[-1]
    body = {
        "schema_version": SCHEMA_VERSION,
        "price_date": price_date,
        "mixed_price_dates": len(dates) > 1,
        "all_price_dates": dates,
        "fetched_at": _stamp(now),
        "source": {
            "source_id": "tencent.quote_snapshot",
            "publisher": "腾讯财经",
            "interface": "qt.gtimg.cn 全市场行情快照（分批）",
            "url": QUOTE_URL,
            "definition_note": (
                "全市场一次性行情快照；按行情时间戳逐行判断：行情日早于今天取该日收盘，"
                "当天 15:00 前取昨收、15:00 后取当日收盘；价格日期逐行记录。"
            ),
        },
        "rows": rows,
    }
    body["content_hash"] = stable_digest(
        {key: body[key] for key in ("schema_version", "price_date", "rows")}
    )
    return body


def _backfill_payload(
    rows: list[dict], *, price_date: str, now: datetime, validation: dict[str, Any]
) -> dict[str, Any]:
    body = {
        "schema_version": SCHEMA_VERSION,
        "price_date": price_date,
        "mixed_price_dates": False,
        "all_price_dates": [price_date],
        "fetched_at": _stamp(now),
        "source": "backfill",
        "source_url": HISTORY_URL,
        "source_detail": {
            "publisher": "腾讯财经",
            "interface": "web.ifzq.gtimg.cn 历史日线（不复权收盘）",
            "url": HISTORY_URL,
            "definition_note": (
                "补缺快照：按日期取腾讯历史日线的不复权收盘价，与实时行情同一价格口径；"
                "补写前用样本股票与当日实时/已存档收盘价核对（误差 < 0.01 元）。"
            ),
        },
        "validation": validation,
        "rows": rows,
    }
    body["content_hash"] = stable_digest(
        {key: body[key] for key in ("schema_version", "price_date", "rows")}
    )
    return body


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
    clock = _now(now)
    day = clock.date()
    if is_trading_day(day) and clock.hour >= 15:
        return day.isoformat()
    return _prev_trading_day(day - timedelta(days=1)).isoformat()


def gap_dates(*, now: datetime | None = None, manifest: dict[str, Any] | None = None) -> list[date]:
    """回看窗口内缺少行情快照的交易日。

    首次运行（还没有任何快照）不回溯 30 天；有快照后，从最早快照起算。
    交易日 15:00 后的“今天”留给实时抓取，不用历史日线补。
    """
    clock = _now(now)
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
    clock = _now(now)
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


def _sample_codes(codes: list[str]) -> list[str]:
    selected = [code for code in VALIDATION_CODES if code in set(codes)]
    if len(selected) >= 2:
        return selected[:3]
    return codes[:3]


def _snapshot_rows_by_date(
    manifest: dict[str, Any], dates: set[str]
) -> dict[str, dict[str, float]]:
    output: dict[str, dict[str, float]] = {}
    for entry in manifest.get("snapshots") or []:
        price_date = str(entry.get("price_date"))
        if price_date not in dates:
            continue
        path = LIVE_DIR / str(entry.get("file"))
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        output[price_date] = {
            str(row["code"]): float(row["price"]) for row in payload.get("rows") or []
        }
    return output


def _fetch_history_many(
    codes: list[str], start: date, end: date, *, workers: int = 8
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    output: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(fetch_history, code, start, end): code for code in codes}
        for future in as_completed(futures):
            code = futures[future]
            try:
                output[code] = future.result()
            except Exception as exc:  # noqa: BLE001 - 单只失败不阻断其余
                errors[code] = f"{type(exc).__name__}: {exc}"
    return output, errors


def _compare_samples(
    *,
    actual: dict[str, float],
    reference: dict[str, float],
    codes: list[str],
    price_date: str,
) -> None:
    checked = 0
    for code in codes:
        if code not in actual or code not in reference:
            continue
        checked += 1
        if abs(float(actual[code]) - float(reference[code])) >= VALIDATION_TOLERANCE:
            raise QuoteBackfillError(
                f"{price_date} 补价核对失败：{code} 补来 {actual[code]:.2f}，"
                f"实时/存档 {reference[code]:.2f}，误差 ≥ 0.01 元；整批不写入"
            )
    if checked < 2:
        raise QuoteBackfillError(
            f"{price_date} 补价核对样本不足（{checked} 只），不写入；"
            "至少需要 2 只股票与实时/已存档收盘价一致"
        )


def _live_rows_for_dates(
    clock: datetime, codes: list[str], dates: set[str]
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
    """抓一次实时批量行情，按价格日期分组；失败时返回空（改走历史接口）。"""
    try:
        rows = fetch_quotes(codes, now=clock)
    except Exception:  # noqa: BLE001 - 实时只用于最新日加速和核对，失败可走历史
        return {}, {}
    grouped: dict[str, dict[str, float]] = {}
    by_code: dict[str, dict[str, Any]] = {}
    for row in rows:
        price_date = str(row.get("price_date"))
        if price_date in dates:
            grouped.setdefault(price_date, {})[str(row["code"])] = float(row["price"])
            by_code.setdefault(str(row["code"]), row)
    return grouped, by_code


def _write_backfill(
    *,
    day: date,
    rows_by_code: dict[str, dict[str, Any]],
    names: dict[str, str],
    manifest: dict[str, Any],
    now: datetime,
    validation: dict[str, Any],
) -> dict[str, Any]:
    price_date = day.isoformat()
    rows = []
    for code in sorted(rows_by_code):
        item = rows_by_code[code]
        rows.append(
            {
                "code": code,
                "name": names.get(code) or item.get("name") or code,
                "price": float(item["price"]),
                "price_date": price_date,
                "previous_close": item.get("previous_close"),
            }
        )
    if not rows:
        raise QuoteBackfillError(f"{price_date} 没有取得任何收盘价，不写入空快照")
    body = _backfill_payload(rows, price_date=price_date, now=now, validation=validation)
    file_name = f"quotes-{price_date}.json"
    path = LIVE_DIR / file_name
    if any(str(entry["price_date"]) == price_date for entry in manifest.get("snapshots") or []):
        raise QuoteBackfillError(f"{price_date} 已有清单记录，拒绝覆盖")
    if path.exists():
        raise QuoteBackfillError(f"{file_name} 已存在但不在清单中，拒绝覆盖")
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    manifest.setdefault("snapshots", []).append(
        {
            "file": file_name,
            "price_date": price_date,
            "rows": len(rows),
            "content_hash": body["content_hash"],
            "fetched_at": body["fetched_at"],
            "source": "backfill",
            "source_url": HISTORY_URL,
            "validation": validation,
        }
    )
    manifest["snapshots"].sort(key=lambda item: item["price_date"])
    _write_manifest(manifest)
    return {"price_date": price_date, "file": file_name, "rows": len(rows)}


def _backfill(clock: datetime, missing: list[date], manifest: dict[str, Any]) -> tuple[list[str], list[dict[str, str]]]:
    """补齐缺失交易日；返回（补上的日期, 无法补的清单）。"""
    codes = _codes()
    missing_text = {day.isoformat() for day in missing}
    names = _names()
    latest = latest_snapshot()
    if latest:
        names.update({str(row["code"]): str(row.get("name") or "") for row in latest["rows"]})

    live_by_date, live_by_code = _live_rows_for_dates(clock, codes, missing_text)
    archive_dates = set(missing_text)
    if latest_date := (latest or {}).get("price_date"):
        archive_dates.add(str(latest_date))
    archived = _snapshot_rows_by_date(manifest, archive_dates)
    sample = _sample_codes(codes)
    # 实时行情只能覆盖“最近一个交易日”；历史接口负责其余日期和核对样本。
    history_start = min(missing) - timedelta(days=10)
    history_end = max(missing)
    history, history_errors = _fetch_history_many(sample, history_start, history_end)
    validation_by_date: dict[str, dict[str, Any]] = {}

    # 先核对：实时补来的日期与历史样本核对；历史补来的日期与实时/存档核对。
    for day in missing:
        price_date = day.isoformat()
        actual: dict[str, float] = {}
        reference: dict[str, float] = {}
        reference_date = price_date
        source = "history"
        bars_by_code = {
            code: {row["date"]: row["close"] for row in history.get(code, [])}
            for code in sample
        }
        if price_date in live_by_date:
            actual = live_by_date[price_date]
            source = "live"
            for code in sample:
                if code in actual and price_date in bars_by_code.get(code, {}):
                    reference[code] = bars_by_code[code][price_date]
        else:
            for code in sample:
                value = bars_by_code.get(code, {}).get(price_date)
                if value is not None:
                    actual[code] = value
            if price_date in archived:
                reference = archived[price_date]
            elif archived:
                # 当天没有实时/存档时，用最近一个有存档的日期核对“历史源本身”。
                reference_date = sorted(archived)[-1]
                nearest = archived[reference_date]
                for code in sample:
                    value = bars_by_code.get(code, {}).get(reference_date)
                    if value is not None and code in nearest:
                        actual[code] = value
                        reference[code] = nearest[code]
        if source == "live" and not reference:
            raise QuoteBackfillError(f"{price_date} 无法用历史样本核对实时补价，整批不写入")
        if source == "history" and not reference:
            raise QuoteBackfillError(
                f"{day.isoformat()} 无法用实时或已存档收盘价核对，整批不写入"
            )
        _compare_samples(
            actual=actual,
            reference=reference,
            codes=sample,
            price_date=reference_date,
        )
        validation_by_date[day.isoformat()] = {
            "sample_codes": sample,
            "source": source,
            "reference_date": reference_date,
            "tolerance": VALIDATION_TOLERANCE,
        }

    # 全部日期核对通过后才开始写文件。
    filled: list[str] = []
    unfilled: list[dict[str, str]] = []
    history_for_all: dict[str, list[dict[str, Any]]] | None = None
    history_errors: dict[str, str] = {}
    for day in missing:
        price_date = day.isoformat()
        rows_by_code: dict[str, dict[str, Any]] = {}
        if price_date in live_by_date:
            for code, price in live_by_date[price_date].items():
                rows_by_code[code] = {
                    "price": price,
                    "previous_close": (live_by_code.get(code) or {}).get("previous_close"),
                }
        else:
            if history_for_all is None:
                history_for_all, history_errors = _fetch_history_many(
                    codes, min(missing) - timedelta(days=10), max(missing)
                )
            for code in codes:
                bars = {row["date"]: row for row in history_for_all.get(code, [])}
                bar = bars.get(price_date)
                if bar is None:
                    continue
                rows_by_code[code] = {
                    "price": bar["close"],
                    "previous_close": bar.get("previous_close"),
                }
        if not rows_by_code:
            unfilled.append(
                {
                    "key": price_date,
                    "reason": "历史接口没有返回该交易日收盘价",
                }
            )
            continue
        try:
            _write_backfill(
                day=day,
                rows_by_code=rows_by_code,
                names=names,
                manifest=manifest,
                now=clock,
                validation=validation_by_date.get(price_date, {}),
            )
        except Exception as exc:  # noqa: BLE001 - 单日失败不阻断其余日期
            unfilled.append({"key": price_date, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        filled.append(price_date)
    return filled, unfilled


def refresh(*, now: datetime | None = None, skip_network: bool = False) -> dict[str, Any]:
    """刷新全市场行情：先补最近 30 个交易日的缺口，再取最新。"""
    clock = _now(now)
    manifest = _load_manifest()
    missing = gap_dates(now=clock, manifest=manifest)
    latest = latest_snapshot()
    latest_date = latest["price_date"] if latest else None
    expected = expected_price_date(clock)
    base = {
        "gaps_found": len(missing),
        "gaps_filled": 0,
        "unfilled": [],
        "price_date": latest_date,
        "rows": len(latest["rows"]) if latest else 0,
        "file": f"quotes-{latest_date}.json" if latest_date else None,
    }
    if skip_network:
        return {
            **base,
            "status": "skipped",
            "reason": "skip-network",
            "unfilled": [
                {"key": day.isoformat(), "reason": "skip-network"} for day in missing
            ],
        }

    filled: list[str] = []
    unfilled: list[dict[str, str]] = []
    if missing:
        try:
            filled, unfilled = _backfill(clock, missing, manifest)
        except Exception as exc:  # noqa: BLE001 - 核对失败等要如实记，不写任何文件
            return {
                **base,
                "status": "failed",
                "reason": "补缺失败",
                "error": f"{type(exc).__name__}: {exc}",
                "unfilled": [
                    {"key": day.isoformat(), "reason": f"{type(exc).__name__}: {exc}"}
                    for day in missing
                ],
            }
        latest = latest_snapshot()
        latest_date = latest["price_date"] if latest else None
        expected = expected_price_date(clock)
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
        if unfilled:
            reasons = "；".join(f"{item['key']} {item['reason']}" for item in unfilled)
            return {
                **base,
                "status": "failed",
                "reason": "有缺口未补上",
                "error": reasons,
            }

    # 补完缺口后再取最新；非交易日不再提前返回，只看最新日期是否落后。
    latest = latest_snapshot()
    latest_date = latest["price_date"] if latest else None
    expected = expected_price_date(clock)
    if latest_date is not None and latest_date >= expected:
        return {
            **base,
            "status": "appended" if filled else "skipped",
            "reason": "补缺后已覆盖预期价格日期" if filled else "已有不早于预期价格日期的快照",
            "price_date": latest_date,
            "rows": len(latest["rows"]),
            "file": f"quotes-{latest_date}.json",
            "gaps_found": len(missing),
            "gaps_filled": len(filled),
            "unfilled": unfilled,
        }
    if skip_network:
        return {
            **base,
            "status": "skipped",
            "reason": "skip-network",
            "unfilled": [
                {"key": expected, "reason": "skip-network"}
            ],
        }

    rows = fetch_quotes(_codes(), now=clock)
    body = _payload(rows, now=clock)
    file_name = f"quotes-{body['price_date']}.json"
    path = LIVE_DIR / file_name
    existing = next(
        (
            item
            for item in manifest.get("snapshots") or []
            if item["price_date"] == body["price_date"]
        ),
        None,
    )
    if existing is not None:
        if existing.get("content_hash") != body["content_hash"]:
            return {
                **base,
                "status": "conflict",
                "reason": f"{body['price_date']} 已有不同内容的行情快照，拒绝覆盖",
                "price_date": body["price_date"],
                "rows": len(body["rows"]),
                "file": file_name,
            }
        return {
            **base,
            "status": "skipped",
            "reason": "同一价格日期内容一致",
            "price_date": body["price_date"],
            "rows": len(body["rows"]),
            "file": file_name,
        }
    if path.exists():
        return {
            **base,
            "status": "conflict",
            "reason": f"{file_name} 已存在但不在清单中，拒绝覆盖",
            "price_date": body["price_date"],
            "rows": len(body["rows"]),
            "file": file_name,
        }
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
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
    return {
        **base,
        "status": "appended",
        "reason": "新行情快照",
        "price_date": body["price_date"],
        "rows": len(body["rows"]),
        "file": file_name,
        "gaps_found": len(missing),
        "gaps_filled": len(filled),
        "unfilled": unfilled,
    }


__all__ = [
    "HISTORY_URL",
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

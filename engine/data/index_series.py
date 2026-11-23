"""中证官方滚动市盈率日序列的前向刷新（指数线只留估值位置）。

- 官方序列：中证指数官网历史行情接口（`index-perf`，与既有序列同源同列的 `peg` 列），
  直接带超时抓取，不依赖 AKShare 的默认重试；只有出现新交易日时才保存新序列，
  内容未变则跳过；
- 缺口：最近 30 个交易日里官方市盈率序列缺哪一天就报哪一天，能补则补。
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from engine.data.trading_days import latest_completed_trading_day, trading_day_window
from engine.data.http import retry_call
from engine.data.series_store import (
    FREQ_DAILY,
    METRIC_OFFICIAL_PE_ROLLING,
    IndexSeries,
    SeriesSource,
    SeriesStore,
)

TZ = ZoneInfo("Asia/Singapore")
ROOT = Path(__file__).resolve().parent.parent.parent
SERIES_DIR = ROOT / "data" / "series"
PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
INDICES = {
    "000300": {"name": "沪深300", "launch": "2005-04-08", "start": "20040101"},
    "000905": {"name": "中证500", "launch": "2007-01-15", "start": "20040101"},
    "000852": {"name": "中证1000", "launch": "2014-10-17", "start": "20100101"},
}
CODE_ORDER = ("000300", "000905", "000852")


class SeriesRefreshError(RuntimeError):
    pass


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(TZ)


def _source(code: str, stamp: str) -> SeriesSource:
    return SeriesSource(
        source_id="csindex.indicators",
        publisher="中证指数有限公司",
        interface="中证指数官网历史行情接口 index-perf（与 AKShare stock_zh_index_hist_csindex 同源）",
        url=PERF_URL,
        retrieved_at=stamp,
        definition_note=(
            "官方历史行情文件。文件不带公布时刻，也不提供修订版本；"
            "滚动市盈率的加权方式与亏损样本处理未在文件内说明。"
        ),
    )


def _get_rows(code: str, start: str, end: str, *, timeout: int = 40) -> list[dict[str, Any]]:
    params = {"indexCode": code, "startDate": start, "endDate": end}
    request = urllib.request.Request(
        f"{PERF_URL}?{urllib.parse.urlencode(params)}", headers={"User-Agent": USER_AGENT}
    )

    def load() -> dict[str, Any]:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    payload = retry_call(load)
    rows = payload.get("data") or []
    if not rows:
        raise SeriesRefreshError(f"中证指数官网没有返回 {code} 的历史行情")
    return rows


def _observations(rows: list[dict[str, Any]], value_key: str, launch: str) -> tuple[tuple[str, float], ...]:
    output: dict[str, float] = {}
    for row in rows:
        raw_date = str(row.get("tradeDate") or "")
        if len(raw_date) != 8:
            continue
        day = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
        if day < launch:
            continue
        raw = row.get(value_key)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value != value:  # NaN
            continue
        output[day] = value
    return tuple(sorted(output.items()))


def build_frame(code: str, *, now: datetime | None = None) -> IndexSeries:
    """抓取并组装一个指数的官方滚动市盈率日序列。"""
    clock = _now(now)
    stamp = clock.isoformat(timespec="seconds")
    meta = INDICES[code]
    launch = meta["launch"]
    rows = _get_rows(code, meta["start"], "20261231")
    pe_obs = _observations(rows, "peg", launch)
    if not pe_obs:
        raise SeriesRefreshError(f"{code} 的官方滚动市盈率序列为空")
    return IndexSeries(
        instrument_id=f"INDEX:{code}.SH",
        metric=METRIC_OFFICIAL_PE_ROLLING,
        field="滚动市盈率",
        frequency=FREQ_DAILY,
        source=_source(code, stamp),
        observations=pe_obs,
        unit="ratio",
        transform="官方历史行情接口『peg』原列（与既有序列的滚动市盈率同源同列），未做换算",
        aggregation_method="unknown",
        denominator_basis="unknown",
        loss_sample_handling="unknown",
        revision_availability="unknown",
        notes=(
            f"只保留发布日 {launch} 及之后的记录。"
            "非正值不参与分位；文件不带公布时刻。"
        ),
    )


def _latest_series(store: SeriesStore, code: str) -> IndexSeries | None:
    return store.find(f"INDEX:{code}.SH", METRIC_OFFICIAL_PE_ROLLING, frequency=FREQ_DAILY)


def expected_series_date(now: datetime | None = None) -> str:
    """官方日频序列应覆盖的最近已收盘交易日。"""
    return latest_completed_trading_day(_now(now), cutoff_hour=17).isoformat()


def _series_gaps_for(
    store: SeriesStore, code: str, expected: date, *, first: str | None = None
) -> list[str]:
    series = _latest_series(store, code)
    if series is None:
        return []
    observations = series.observations
    if first is None:
        first = observations[0][0]
    covered = {day for day, _value in observations}
    return [
        day.isoformat()
        for day in trading_day_window(expected, first=first)
        if day.isoformat() not in covered
    ]


def gaps(*, now: datetime | None = None, store: SeriesStore | None = None) -> list[dict[str, Any]]:
    """官方市盈率日序列缺口（每个指数每个交易日一条）。"""
    clock = _now(now)
    store = store or SeriesStore(SERIES_DIR)
    expected = date.fromisoformat(expected_series_date(clock))
    output = []
    for code in CODE_ORDER:
        for day in _series_gaps_for(store, code, expected):
            output.append(
                {
                    "kind": "official_series",
                    "key": f"{code}/{day}",
                    "label": f"官方市盈率序列 {code}",
                    "detail": f"{day} 的官方滚动市盈率序列缺失",
                }
            )
    return output


def refresh_official_series(
    *,
    now: datetime | None = None,
    skip_network: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    clock = _now(now)
    store = SeriesStore(SERIES_DIR)
    expected = date.fromisoformat(expected_series_date(clock))
    latest_dates = {}
    before = gaps(now=clock, store=store)
    for code in CODE_ORDER:
        series = _latest_series(store, code)
        latest_dates[code] = series.end_date if series is not None else None
    if skip_network:
        return {
            "status": "skipped",
            "reason": "skip-network",
            "expected_date": expected.isoformat(),
            "latest_dates": latest_dates,
            "gaps_found": len(before),
            "gaps_filled": 0,
            "unfilled": [{"key": item["key"], "reason": "skip-network"} for item in before],
        }
    if not force and not before:
        return {
            "status": "skipped",
            "reason": f"官方序列已覆盖最近已收盘交易日（{expected.isoformat()}）",
            "expected_date": expected.isoformat(),
            "latest_dates": latest_dates,
            "gaps_found": 0,
            "gaps_filled": 0,
            "unfilled": [],
        }
    summary = []
    changed = []
    for code in CODE_ORDER:
        frame = build_frame(code, now=clock)
        existing = _latest_series(store, code)
        unchanged = existing is not None and existing.observations == frame.observations
        summary.append(
            {
                "index_code": code,
                "status": "skipped" if unchanged else "updated",
                "latest_date": frame.end_date,
                "observations": len(frame.observations),
            }
        )
        if not unchanged:
            changed.append(frame)
    if changed:
        for item in changed:
            store.save(item)
        store.rebuild_manifest()
    after = gaps(now=clock, store=store)
    before_keys = {item["key"] for item in before}
    after_keys = {item["key"] for item in after}
    filled = len(before_keys - after_keys)
    unfilled = [
        {
            "key": item["key"],
            "reason": f"官方历史接口未返回 {item['key'].split('/')[-1]} 的完整数据",
        }
        for item in after
    ]
    return {
        "status": "ok" if not unfilled else "failed",
        "expected_date": expected.isoformat(),
        "indices": summary,
        "series_saved": len(changed),
        "series_dir": str(SERIES_DIR.relative_to(ROOT)),
        "gaps_found": len(before),
        "gaps_filled": filled,
        "unfilled": unfilled,
    }


__all__ = [
    "CODE_ORDER",
    "INDICES",
    "SERIES_DIR",
    "SeriesRefreshError",
    "build_frame",
    "expected_series_date",
    "gaps",
    "refresh_official_series",
]

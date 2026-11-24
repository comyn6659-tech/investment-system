"""指数线：只做一件事——估值处在近 5 年什么位置。

大修第二批（batch10a）股东决定：指数线只保留「估值位置」，不给买点、不给目标点位、
不给仓位建议。数据只用已提交的官方序列，不拼第三方数据：

- 沪深300 / 中证500 / 中证1000：中证指数有限公司官方历史行情里的滚动市盈率日序列
  （`data/series`，来源 `csindex.indicators`）；
- 恒生科技：恒生指数有限公司官方指数单张的月度市盈率（`data/ledger/hstech-monthly-valuation.jsonl`），
  官方月度历史不足 5 年，如实写「历史不足，暂不给位置」。

分位口径：以最新一个不晚于分析日的观测为「当前」，取此前 5 个自然年内的同一序列观测，
分位 = 100 ×（小于 + 0.5 × 等于）/ 有效观测数；序列没有覆盖满 5 年时不给位置。
分档沿用已批准规则 `index-position-bands-v1` 的阈值（规则文件本身不改）。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from engine.app.index_bands import band_for
from engine.data.series_store import FREQ_DAILY, METRIC_OFFICIAL_PE_ROLLING, SeriesStore

ROOT = Path(__file__).resolve().parent.parent.parent
SERIES_DIR = ROOT / "data" / "series"
HSTECH_LEDGER = ROOT / "data" / "ledger" / "hstech-monthly-valuation.jsonl"

WINDOW_YEARS = 5
# 5 个自然年约 1,215 个交易日；少于 200 个有效观测说明序列本身不完整，不给分位。
MIN_OBSERVATIONS = 200
# 官方月度序列 5 年应有 60 个月；少于 48 个说明历史不足。
MIN_MONTHLY_OBSERVATIONS = 48

INDEXES: tuple[dict[str, Any], ...] = (
    {
        "instrument_id": "INDEX:000300.SH",
        "code": "000300",
        "name": "沪深300",
        "frequency": FREQ_DAILY,
        "metric": METRIC_OFFICIAL_PE_ROLLING,
        "pe_label": "滚动市盈率",
        "pe_scope": "滚动",
        "note": "中证指数有限公司官方历史行情（滚动市盈率日序列）",
    },
    {
        "instrument_id": "INDEX:000905.SH",
        "code": "000905",
        "name": "中证500",
        "frequency": FREQ_DAILY,
        "metric": METRIC_OFFICIAL_PE_ROLLING,
        "pe_label": "滚动市盈率",
        "pe_scope": "滚动",
        "note": "中证指数有限公司官方历史行情（滚动市盈率日序列）",
    },
    {
        "instrument_id": "INDEX:000852.SH",
        "code": "000852",
        "name": "中证1000",
        "frequency": FREQ_DAILY,
        "metric": METRIC_OFFICIAL_PE_ROLLING,
        "pe_label": "滚动市盈率",
        "pe_scope": "滚动",
        "note": "中证指数有限公司官方历史行情（滚动市盈率日序列）",
    },
    {
        "instrument_id": "INDEX:HSTECH.HKEX",
        "code": "HSTECH",
        "name": "恒生科技",
        "frequency": None,
        "metric": None,
        "pe_label": "市盈率",
        "pe_scope": None,
        "note": "恒生指数有限公司官方指数单张（月度市盈率）",
    },
)

_BY_ID = {item["instrument_id"]: item for item in INDEXES}


def meta_for(instrument_id: str | None) -> dict[str, Any] | None:
    return _BY_ID.get(str(instrument_id or ""))


def in_scope(instrument_id: str | None) -> bool:
    return meta_for(instrument_id) is not None


def _cutoff(day: str) -> str:
    """同一天往前推 5 个自然年（2 月 29 日退到 2 月 28 日）。"""
    current = date.fromisoformat(day)
    try:
        earlier = current.replace(year=current.year - WINDOW_YEARS)
    except ValueError:
        earlier = current.replace(year=current.year - WINDOW_YEARS, day=28)
    return earlier.isoformat()


def _percentile(window: list[float], current: float) -> float:
    less = sum(1 for value in window if value < current)
    equal = sum(1 for value in window if value == current)
    return 100.0 * (less + 0.5 * equal) / len(window)


def _series_result(meta: dict[str, Any], observations: list[tuple[str, float]], *, source: str) -> dict[str, Any]:
    """按最新观测与 5 年窗口算位置；覆盖不足时如实说「历史不足」。"""
    if not observations:
        return {
            "status": "missing",
            "instrument_id": meta["instrument_id"],
            "name": meta["name"],
            "code": meta["code"],
            "pe_label": meta["pe_label"],
            "pe_scope": meta["pe_scope"],
            "note": meta["note"],
        }
    pe_date, pe = observations[-1]
    cutoff = _cutoff(pe_date)
    window = [value for day, value in observations if cutoff < day <= pe_date and value > 0]
    covered_from = observations[0][0]
    enough_history = covered_from <= cutoff and len(window) >= (
        MIN_OBSERVATIONS if meta["frequency"] == FREQ_DAILY else MIN_MONTHLY_OBSERVATIONS
    )
    percentile = round(_percentile(window, pe), 1) if enough_history and pe > 0 else None
    band = band_for(percentile) if percentile is not None else None
    return {
        "status": "ok" if band else "insufficient",
        "instrument_id": meta["instrument_id"],
        "name": meta["name"],
        "code": meta["code"],
        "pe_label": meta["pe_label"],
        "pe_scope": meta["pe_scope"],
        "pe": pe,
        "pe_date": pe_date,
        "percentile": percentile,
        "band": band,
        "window_years": WINDOW_YEARS,
        "window_start": cutoff,
        "window_count": len(window),
        "covered_from": covered_from,
        "covered_to": observations[-1][0],
        "source": source,
    }


def _series_source(publisher: str, start: str, count: int) -> str:
    return f"{publisher}官方历史行情（滚动市盈率日序列；{start} 起共 {count} 个观测）"



def _load_hstech(ledger: Path) -> list[tuple[str, float]]:
    if not ledger.exists():
        return []
    points: list[tuple[str, float]] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        day = str(row.get("date") or "")[:10]
        value = row.get("pe")
        if day and value is not None:
            points.append((day, float(value)))
    return sorted(points)


def position(
    instrument_id: str | None,
    *,
    as_of: date | None = None,
    store: SeriesStore | None = None,
    ledger: Path | None = None,
) -> dict[str, Any]:
    """返回一只指数的位置数据（不渲染卡片，不写账本，不联网）。"""
    meta = meta_for(instrument_id)
    if meta is None:
        return {"status": "unknown_index", "instrument_id": instrument_id}
    limit = (as_of or date.today()).isoformat()
    if meta["metric"] is None:
        points = [(day, value) for day, value in _load_hstech(ledger or HSTECH_LEDGER) if day <= limit]
        publisher = "恒生指数有限公司"
        source = f"{publisher}官方指数单张（月度市盈率；{len(points)} 条记录）"
        return _series_result(meta, points, source=source)
    store = store or SeriesStore(SERIES_DIR)
    series = store.find(meta["instrument_id"], meta["metric"], frequency=meta["frequency"])
    if series is None:
        return {
            "status": "missing",
            "instrument_id": meta["instrument_id"],
            "name": meta["name"],
            "code": meta["code"],
            "pe_label": meta["pe_label"],
            "pe_scope": meta["pe_scope"],
            "note": meta["note"],
        }
    observations = [(day, value) for day, value in series.observations if day <= limit]
    source = _series_source(series.source.publisher, series.start_date, len(series.observations))
    return _series_result(meta, observations, source=source)


def describe(result: dict[str, Any]) -> str:
    """一句话：当前市盈率（日期）、近 5 年百分位、位置。"""
    if result.get("status") == "missing":
        return f"{result.get('name') or '该指数'}没有可用的官方估值序列，不能给位置。"
    if result.get("status") == "unknown_index":
        return "该指数不在本版指数范围（只做沪深300、中证500、中证1000、恒生科技）。"
    pe = f"{float(result['pe']):,.2f}"
    label = result.get("pe_label") or "市盈率"
    if result.get("status") == "insufficient":
        return (
            f"{result['name']} 当前{label} {pe}（{result['pe_date']}），"
            "官方历史不足 5 年，暂不给位置。"
        )
    band = result["band"]
    return (
        f"{result['name']} 当前{label} {pe}（{result['pe_date']}），"
        f"近 5 年百分位 {result['percentile']:.0f}%，位置：{band['label']}。"
    )


__all__ = [
    "HSTECH_LEDGER",
    "INDEXES",
    "MIN_MONTHLY_OBSERVATIONS",
    "MIN_OBSERVATIONS",
    "SERIES_DIR",
    "WINDOW_YEARS",
    "describe",
    "in_scope",
    "meta_for",
    "position",
]

"""行情快照载荷：实时快照与补缺快照各一份，字段与内容哈希口径一致。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from engine.data.quote_common import (
    HISTORY_URL,
    QUOTE_URL,
    SCHEMA_VERSION,
    QuoteError,
    stamp,
)
from engine.data.snapshot import stable_digest


def live_payload(rows: list[dict], *, now: datetime) -> dict[str, Any]:
    """实时行情快照的完整载荷（含来源说明与内容哈希）。"""
    dates = sorted({row["price_date"] for row in rows})
    if not dates:
        raise QuoteError("行情快照没有价格日期")
    price_date = dates[-1]
    body = {
        "schema_version": SCHEMA_VERSION,
        "price_date": price_date,
        "mixed_price_dates": len(dates) > 1,
        "all_price_dates": dates,
        "fetched_at": stamp(now),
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


def backfill_payload(
    rows: list[dict], *, price_date: str, now: datetime, validation: dict[str, Any]
) -> dict[str, Any]:
    """补缺快照的完整载荷（含核对记录与内容哈希）。"""
    body = {
        "schema_version": SCHEMA_VERSION,
        "price_date": price_date,
        "mixed_price_dates": False,
        "all_price_dates": [price_date],
        "fetched_at": stamp(now),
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

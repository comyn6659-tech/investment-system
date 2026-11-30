"""除权当天重抓的总股本（只追加）：`data/pool-valuation/live/shares-updates.jsonl`。

送转除权后批量快照里的股本要等下个财报季才更新，这期间估值不能拿旧股本算每股价值。
每日更新识别到 XR / DR 时当天重抓一次总股本写在这里，估值按最近一条的股本与股本日期
算；取不到的股票不写，估值层照旧「无法判断（[日期] 除权，股本未更新）」。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE_DIR = ROOT / "data" / "pool-valuation" / "live"
SHARES_UPDATES_PATH = LIVE_DIR / "shares-updates.jsonl"


class LiveSharesError(RuntimeError):
    """总股本更新记录读写失败：消息里带文件与原因。"""


def _path(base: Path | None, path: Path | None) -> Path:
    if path is not None:
        return Path(path)
    if base is not None:
        return Path(base) / SHARES_UPDATES_PATH.name
    return SHARES_UPDATES_PATH


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    output = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LiveSharesError(f"{path} 第 {number} 行不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise LiveSharesError(f"{path} 第 {number} 行不是对象：{payload!r}")
        output.append(payload)
    return output


def latest(*, base: Path | None = None, path: Path | None = None) -> dict[str, dict[str, Any]]:
    """每只股票最近一条股本更新（按股本日期，再按写入顺序）；键是 6 位代码。"""
    target = _path(base, path)
    output: dict[str, dict[str, Any]] = {}
    for payload in _rows(target):
        code = str(payload.get("code") or "").zfill(6)
        shares = _positive(payload.get("total_shares"))
        day = str(payload.get("shares_date") or "")[:10]
        if not code or shares is None or not day:
            continue
        previous = output.get(code)
        if previous is None or day >= str(previous["shares_date"]):
            output[code] = {
                "code": code,
                "total_shares": shares,
                "shares_date": day,
                "source": str(payload.get("source") or ""),
            }
    return output


def append(
    records: Iterable[Mapping[str, Any]], *, base: Path | None = None, path: Path | None = None,
) -> int:
    """只追加股本更新；同一股票同一股本日期只记一条。返回新增条数。"""
    target = _path(base, path)
    keys = {
        (str(row.get("code") or "").zfill(6), str(row.get("shares_date") or "")[:10])
        for row in _rows(target)
    }
    fresh: list[dict[str, Any]] = []
    for record in records:
        code = str(record.get("code") or "").zfill(6)
        shares = _positive(record.get("total_shares"))
        day = str(record.get("shares_date") or "")[:10]
        if not code or shares is None or not day or (code, day) in keys:
            continue
        keys.add((code, day))
        fresh.append({
            "code": code,
            "total_shares": shares,
            "shares_date": day,
            "source": str(record.get("source") or ""),
            "fetched_at": str(record.get("fetched_at") or ""),
        })
    if not fresh:
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        for row in fresh:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(fresh)


__all__ = [
    "LIVE_DIR",
    "SHARES_UPDATES_PATH",
    "LiveSharesError",
    "append",
    "latest",
]

"""宏观序列：解析政策记录的序列文件、读取无风险利率并做近 N 个月规范化。"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from engine.valuation.errors import PolicyModelError
from engine.valuation.policy import EquityPolicy

ROOT = Path(__file__).resolve().parent.parent.parent
# 已批准政策文件逐字节冻结，其中记录的仍是迁移前的历史路径；数据文件本体已迁到 data/macro。
_LEGACY_SERIES_PREFIX = "data/policy-trial/macro/"
_SERIES_DIR = "data/macro"


def resolve_policy_series_file(value: str | Path, *, root: Path | None = None) -> Path:
    """把政策里记录的历史序列路径解析成现行数据路径（旧路径不存在时改指 data/macro）。"""
    raw = Path(value)
    base = Path(root) if root is not None else ROOT
    path = raw if raw.is_absolute() else base / raw
    if path.exists():
        return path
    normalized = str(value).replace("\\", "/")
    if normalized.startswith(_LEGACY_SERIES_PREFIX):
        migrated = base / _SERIES_DIR / Path(normalized).name
        if migrated.exists():
            return migrated
    return path


def load_macro_series(path: str | Path) -> dict[str, Any]:
    path = resolve_policy_series_file(path)
    if not path.exists():
        raise PolicyModelError(f"找不到无风险利率序列: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != "macro-series/1":
        raise PolicyModelError(f"未知的宏观序列 schema: {data.get('schema_version')!r}")
    return data


def normalized_risk_free(policy: EquityPolicy, macro: dict[str, Any]) -> dict[str, Any]:
    """max(最新值, 近 N 个月月末均值)，返回小数形式的年化收益率。"""
    months = int(policy.node("discount_rate.risk_free")["lookback_months"])
    observations = list(macro.get("month_end_observations") or [])
    if len(observations) < months:
        raise PolicyModelError(f"月末观测 {len(observations)} 个，少于政策要求的 {months} 个")
    window = observations[-months:]
    mean_pct = statistics.fmean(float(o["value_pct"]) for o in window)
    latest_pct = float(macro["latest"]["value_pct"])
    chosen_pct = max(latest_pct, mean_pct)
    return {
        "rule": policy.node("discount_rate.risk_free")["rule"],
        "series_id": macro.get("series_id"),
        "series_file": policy.node("discount_rate.risk_free")["series_file"],
        "latest": {"date": macro["latest"]["date"], "pct": latest_pct},
        "month_end_mean": {"start": window[0]["date"], "end": window[-1]["date"], "months": len(window), "pct": mean_pct},
        "normalized_pct": chosen_pct,
        "normalized": chosen_pct / 100.0,
        "chosen_because": "latest" if latest_pct >= mean_pct else "month_end_mean",
    }


__all__ = ["load_macro_series", "normalized_risk_free", "resolve_policy_series_file"]

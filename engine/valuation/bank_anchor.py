"""银行资金成本 k 的锚定：按草案口径从年末股价与年报反解隐含 k，并读写 data/bank-pool/k-anchor.json。

k 锚定＝42 家银行 2016–2025 每个年末、按基准 ROE 口径反解出的隐含 k 的「家·年」中位数；
规则文件只引用锚定值，不在代码里另写一份。反解用的就是正式估值同一条公式。
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime
from pathlib import Path
from statistics import fmean
from typing import Any, Callable, Mapping

from engine.clock import now as clock_now
from engine.data.bank_month_prices import fetch_year_end_closes
from engine.data.jsonio import write_json
from engine.pools.tables import read_table
from engine.valuation.bank_cycle_metrics import CYCLE_TABLE
from engine.valuation.bank_value import (
    base_roe_with_floor,
    implied_cost,
    normalized_roe,
)
from engine.valuation.numbers import to_float

ROOT = Path(__file__).resolve().parent.parent.parent
K_ANCHOR_PATH = ROOT / "data" / "bank-pool" / "k-anchor.json"
ANCHOR_SCHEMA = "bank-k-anchor/1"
PRICE_SOURCE = "东方财富月 K（klt=103，fqt=0，不复权）每年 12 月最后一个交易日收盘价"
FINANCIAL_SOURCE = (
    "data/bank-pool/credit-cycle.csv.gz（EPSJB 基本每股收益、ROEJQ 加权 ROE、"
    "拨备前利润＝营业利润＋信用减值损失）"
)
CALIBER_NOTE = (
    "草案第一节先列的「报告 ROE 口径」结果（中位数 16.02%、四分位 12.3%–18.9%、"
    "逐年中位数 12.1%/10.9%/14–16%/18.6%/20.2%/16.2–16.3%）只作对照；"
    "本文件记录草案采用的「基准 ROE 口径」（正常化＋最差年下限），与正式估值套用的 ROE 同口径。"
)
REQUIRED_FIELDS = (
    "anchor", "sample_count", "quartiles", "yearly_medians", "fetched_at",
    "price_source", "method",
)


class KAnchorError(RuntimeError):
    """k 锚定文件缺失、结构非法或取数失败。"""


def load_anchor(path: Path | None = None) -> dict[str, Any] | None:
    """读 k 锚定文件；文件不存在返回 None（调用方据此把全部银行判无法判断），结构非法直接报错。"""
    node = Path(path) if path is not None else K_ANCHOR_PATH
    if not node.exists():
        return None
    try:
        payload = json.loads(node.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise KAnchorError(f"k 锚定文件不是合法 JSON：{node}") from exc
    anchor = payload.get("anchor")
    if isinstance(anchor, bool) or not isinstance(anchor, (int, float)) or not 0 < anchor < 1:
        raise KAnchorError(f"k 锚定文件 anchor 非法：{anchor!r}")
    missing = [name for name in REQUIRED_FIELDS if name not in payload]
    if missing:
        raise KAnchorError(f"k 锚定文件缺字段：{'、'.join(missing)}")
    return payload


def _window_metrics(
    rows: list[dict[str, Any]], window_years: int, min_years: int
) -> dict[str, Any] | None:
    """一家银行最近 window_years 个财年的平均损失率与最差一年 ROE；可算年份不足就退出锚定。"""
    window = rows[-window_years:]
    ratios: list[float] = []
    roes: list[float] = []
    for row in window:
        loss = to_float(row.get("impairment_loss"))
        operate = to_float(row.get("operate_profit"))
        if loss is not None and operate is not None and operate + loss > 0:
            ratios.append(loss / (operate + loss))
        roe = to_float(row.get("weighted_roe"))
        if roe is not None:
            roes.append(roe / 100.0)
    if len(ratios) < min_years or not roes:
        return None
    return {"rows": window, "average_loss": fmean(ratios), "worst_roe": min(roes)}


def _implied_costs(
    metrics: Mapping[str, Any], closes: Mapping[int, float], *, g: float, years: int,
    k_range: tuple[float, float],
) -> list[tuple[int, float]]:
    """一家银行各财年的隐含 k：B＝基本每股收益÷加权 ROE，解「价值（B，基准 ROE）＝年末收盘价」。"""
    samples: list[tuple[int, float]] = []
    for row in metrics["rows"]:
        year = int(row["fiscal_year"])
        price = closes.get(year)
        eps = to_float(row.get("eps_basic"))
        roe_pct = to_float(row.get("weighted_roe"))
        operate = to_float(row.get("operate_profit"))
        loss = to_float(row.get("impairment_loss"))
        if price is None or price <= 0 or eps is None or eps <= 0 or not roe_pct or roe_pct <= 0:
            continue
        ppop = operate + loss if operate is not None and loss is not None else None
        roe = roe_pct / 100.0
        normalized = normalized_roe(roe, ppop, operate, metrics["average_loss"])
        base = base_roe_with_floor(roe, normalized, metrics["worst_roe"])
        if base is None or base <= 0:
            continue
        k = implied_cost(price / (eps / roe), base, g, years,
                         low=k_range[0], high=k_range[1])
        if k is not None:
            samples.append((year, k))
    return samples


def anchor_payload(
    cycle_rows: list[dict[str, Any]],
    closes_by_code: Mapping[str, Mapping[int, float]],
    *,
    g: float,
    years: int,
    window_years: int,
    min_years: int,
    k_range: tuple[float, float],
    fetched_at: str,
) -> dict[str, Any]:
    """算 k 锚定文件的内容：全部「家·年」隐含 k 的中位数、四分位与逐年中位数。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in cycle_rows:
        code = str(row.get("code") or "").zfill(6)
        grouped.setdefault(code, []).append(row)
    samples: list[tuple[int, float]] = []
    for code, rows in sorted(grouped.items()):
        ordered = sorted(rows, key=lambda item: int(item["fiscal_year"]))
        closes = closes_by_code.get(code)
        if not closes:
            raise KAnchorError(f"{code} 没有年末收盘价，无法反解 k")
        metrics = _window_metrics(ordered, window_years, min_years)
        if metrics is None:
            continue
        samples.extend(_implied_costs(metrics, closes, g=g, years=years, k_range=k_range))
    if not samples:
        raise KAnchorError("没有可反解的「家·年」样本，未写 k 锚定文件")
    pooled = [k for _year, k in samples]
    yearly: dict[int, list[float]] = {}
    for year, k in samples:
        yearly.setdefault(year, []).append(k)
    all_years = sorted({int(row["fiscal_year"]) for row in cycle_rows})[-window_years:]
    quartiles = statistics.quantiles(pooled, n=4)[::2]
    return {
        "schema_version": ANCHOR_SCHEMA,
        "anchor": round(statistics.median(pooled), 4),
        "sample_count": len(pooled),
        "quartiles": [round(value, 6) for value in quartiles],
        "yearly_medians": {
            str(year): round(statistics.median(values), 6) for year, values in sorted(yearly.items())
        },
        "sample_years": [all_years[0], all_years[-1]],
        "fetched_at": fetched_at,
        "price_source": PRICE_SOURCE,
        "financial_source": FINANCIAL_SOURCE,
        "caliber_note": CALIBER_NOTE,
        "method": (
            f"对 {len(grouped)} 家银行、{all_years[0]}–{all_years[-1]} 每个年末："
            "B＝当年基本每股收益 ÷ 当年加权 ROE；ROE 取基准 ROE 口径（v2.2 正常化后不低于"
            "过去 10 年最差一年、且不高于报告 ROE）；用正式估值同一条公式"
            f"（ROE 高于 k 时 {years} 年线性回落、g＝{g:.0%}；不高于 k 时 B×ROE÷k）"
            f"在 k∈[{k_range[0]:.1%}, {k_range[1]:.0%}] 反解让价值等于当时股价的 k；"
            "解在区间下限以下的年份按下限计入；取全部「家·年」中位数，保留 4 位小数。"
        ),
    }


def refresh_k_anchor(
    *,
    now: datetime | None = None,
    get: Callable[..., Any] | None = None,
    note: Callable[[str], None] | None = None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """联网取 42 家月 K、反解并写 k-anchor.json；每个阶段调 note 打一行进度，失败不写文件。"""
    from engine.valuation.bank import load_policy  # 延迟导入，避免与 bank.py 循环

    clock = clock_now(default=now)
    say = note or (lambda message: None)
    rules = policy if policy is not None else load_policy()
    params = rules["parameters"]
    cost_node = params["cost_of_equity"]
    window_years = int(cost_node["window_years"])
    k_range = tuple(float(item) for item in cost_node["implied_cost_search_range"])
    min_years = int(params["loss_ratio"]["min_years"])
    g = float(params["growth"]["base"])
    years = int(params["excess_return_falloff"]["years"])
    rows = read_table(CYCLE_TABLE)
    banks = sorted({str(row["code"]).zfill(6) for row in rows})
    years_window = sorted({int(row["fiscal_year"]) for row in rows})[-window_years:]
    say(f"银行名单：{len(banks)} 家（含池外）；样本年份 {years_window[0]}–{years_window[-1]}")
    closes: dict[str, dict[int, float]] = {}
    failures: dict[str, str] = {}
    for index, code in enumerate(banks, start=1):
        try:
            closes[code] = fetch_year_end_closes(code, years_window, get=get)
        except Exception as exc:  # noqa: BLE001 - 单家失败记原因，最后统一报错不写文件
            failures[code] = f"{type(exc).__name__}: {exc}"
            say(f"月 K {index}/{len(banks)}：{code} 失败：{failures[code]}")
            continue
        say(f"月 K {index}/{len(banks)}：{code}（失败 {len(failures)}）")
    if failures:
        detail = "；".join(f"{code} {reason}" for code, reason in failures.items())
        raise KAnchorError(f"月 K 取数失败 {len(failures)} 家，未写 k 锚定文件：{detail}")
    payload = anchor_payload(
        rows, closes, g=g, years=years, window_years=window_years,
        min_years=min_years, k_range=k_range, fetched_at=clock.date().isoformat(),
    )
    write_json(K_ANCHOR_PATH, payload)
    low, high = payload["quartiles"]
    say(
        f"反解隐含 k：{payload['sample_count']} 个「家·年」；"
        f"anchor {payload['anchor']:.2%}（四分位 {low:.2%}–{high:.2%}）"
    )
    say(f"写锚定文件：{K_ANCHOR_PATH}")
    return {**payload, "file": str(K_ANCHOR_PATH), "failures": failures}


__all__ = [
    "ANCHOR_SCHEMA",
    "CALIBER_NOTE",
    "FINANCIAL_SOURCE",
    "K_ANCHOR_PATH",
    "KAnchorError",
    "PRICE_SOURCE",
    "anchor_payload",
    "load_anchor",
    "refresh_k_anchor",
]

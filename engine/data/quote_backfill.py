"""行情补缺：用腾讯历史日线补齐缺失交易日，补写前用样本股票核对价格口径。

补缺不猜价格：核对样本不足或误差 ≥ 0.01 元时整批不写入，把原因写进返回值。
依赖（实时/历史取数、清单读写、快照目录）由 `quotes` 在调用时注入，所以同一个
补缺实现既能被 `./update` 使用，也能被测试用替换后的取数函数驱动。
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from engine.data.quote_common import (
    HISTORY_URL,
    VALIDATION_CODES,
    VALIDATION_TOLERANCE,
    QuoteBackfillError,
)
from engine.data.quote_payload import backfill_payload


@dataclass(frozen=True)
class BackfillEnv:
    """补缺需要的当前实现；`quotes` 在调用时注入，测试替换 `quotes` 上的同名对象即可生效。"""

    live_dir: Path
    codes: Callable[[], list[str]]
    names: Callable[[], dict[str, str]]
    fetch_quotes: Callable[..., list[dict]]
    fetch_history: Callable[..., list[dict]]
    latest_snapshot: Callable[[], dict[str, Any] | None]
    write_manifest: Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class BackfillContext:
    """一次补缺的公共输入：样本、历史日线、实时行与已存档行。"""

    env: BackfillEnv
    clock: datetime
    codes: list[str]
    names: dict[str, str]
    sample: list[str]
    live_by_date: dict[str, dict[str, float]]
    live_by_code: dict[str, dict[str, Any]]
    archived: dict[str, dict[str, float]]
    history: dict[str, list[dict[str, Any]]]
    history_errors: dict[str, str]


def _sample_codes(codes: list[str]) -> list[str]:
    """核对样本：优先固定三只大盘股，不足两只时退回代码表前几只。"""
    selected = [code for code in VALIDATION_CODES if code in set(codes)]
    if len(selected) >= 2:
        return selected[:3]
    return codes[:3]


def _snapshot_rows_by_date(
    manifest: dict[str, Any], dates: set[str], *, live_dir: Path
) -> dict[str, dict[str, float]]:
    """已存档快照里指定日期的 code → 收盘价。"""
    output: dict[str, dict[str, float]] = {}
    for entry in manifest.get("snapshots") or []:
        price_date = str(entry.get("price_date"))
        if price_date not in dates:
            continue
        path = live_dir / str(entry.get("file"))
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        output[price_date] = {
            str(row["code"]): float(row["price"]) for row in payload.get("rows") or []
        }
    return output


def _fetch_history_many(
    fetch: Callable[..., list[dict[str, Any]]],
    codes: list[str],
    start: date,
    end: date,
    *,
    workers: int = 8,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """并发取多只历史日线；单只失败记原因，不阻断其余。"""
    output: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(fetch, code, start, end): code for code in codes}
        for future in as_completed(futures):
            code = futures[future]
            try:
                output[code] = future.result()
            except Exception as exc:  # noqa: BLE001 - 单只失败不阻断其余，原因随结果返回
                errors[code] = f"{type(exc).__name__}: {exc}"
    return output, errors


def _compare_samples(
    *,
    actual: dict[str, float],
    reference: dict[str, float],
    codes: list[str],
    price_date: str,
) -> None:
    """用样本股票核对补来价与实时/存档价；误差或样本不足都整批拒绝。"""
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
    fetch: Callable[..., list[dict]],
    clock: datetime,
    codes: list[str],
    dates: set[str],
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
    """抓一次实时批量行情，按价格日期分组；失败时返回空（改走历史接口）。"""
    try:
        rows = fetch(codes, now=clock)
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


def _names_for(env: BackfillEnv, latest: dict[str, Any] | None) -> dict[str, str]:
    """代码 → 名称：注册表优先，缺的用最新快照补。"""
    names = dict(env.names())
    if latest:
        names.update({str(row["code"]): str(row.get("name") or "") for row in latest["rows"]})
    return names


def _context(
    env: BackfillEnv, clock: datetime, missing: list[date], manifest: dict[str, Any]
) -> BackfillContext:
    """收集补缺公共输入：代码、样本、实时行、已存档行与样本历史日线。"""
    codes = env.codes()
    missing_text = {day.isoformat() for day in missing}
    latest = env.latest_snapshot()
    names = _names_for(env, latest)
    live_by_date, live_by_code = _live_rows_for_dates(env.fetch_quotes, clock, codes, missing_text)
    archive_dates = set(missing_text)
    if latest_date := (latest or {}).get("price_date"):
        archive_dates.add(str(latest_date))
    archived = _snapshot_rows_by_date(manifest, archive_dates, live_dir=env.live_dir)
    sample = _sample_codes(codes)
    # 实时行情只能覆盖“最近一个交易日”；历史接口负责其余日期和核对样本。
    history, history_errors = _fetch_history_many(
        env.fetch_history, sample, min(missing) - timedelta(days=10), max(missing)
    )
    return BackfillContext(
        env=env,
        clock=clock,
        codes=codes,
        names=names,
        sample=sample,
        live_by_date=live_by_date,
        live_by_code=live_by_code,
        archived=archived,
        history=history,
        history_errors=history_errors,
    )


def _archived_reference(
    context: BackfillContext, bars_by_code: dict[str, dict[str, float]]
) -> tuple[dict[str, float], dict[str, float], str]:
    """当天没有实时/存档时，用最近一个有存档的日期核对“历史源本身”。"""
    reference_date = sorted(context.archived)[-1]
    nearest = context.archived[reference_date]
    actual: dict[str, float] = {}
    reference: dict[str, float] = {}
    for code in context.sample:
        value = bars_by_code.get(code, {}).get(reference_date)
        if value is not None and code in nearest:
            actual[code] = value
            reference[code] = nearest[code]
    return actual, reference, reference_date


def _validate_day(context: BackfillContext, day: date) -> dict[str, Any]:
    """核对一个缺失交易日，返回该日的核对记录；不通过就抛错（整批不写入）。"""
    price_date = day.isoformat()
    live = context.live_by_date.get(price_date)
    bars_by_code = {
        code: {row["date"]: row["close"] for row in context.history.get(code, [])}
        for code in context.sample
    }
    actual: dict[str, float] = {}
    reference: dict[str, float] = {}
    reference_date = price_date
    source = "live" if live is not None else "history"
    if live is not None:
        actual = dict(live)
        for code in context.sample:
            if code in actual and price_date in bars_by_code.get(code, {}):
                reference[code] = bars_by_code[code][price_date]
        if not reference:
            raise QuoteBackfillError(f"{price_date} 无法用历史样本核对实时补价，整批不写入")
    else:
        for code in context.sample:
            value = bars_by_code.get(code, {}).get(price_date)
            if value is not None:
                actual[code] = value
        if price_date in context.archived:
            reference = dict(context.archived[price_date])
        elif context.archived:
            actual, reference, reference_date = _archived_reference(
                context, bars_by_code
            )
        if not reference:
            raise QuoteBackfillError(f"{day.isoformat()} 无法用实时或已存档收盘价核对，整批不写入")
    _compare_samples(
        actual=actual,
        reference=reference,
        codes=context.sample,
        price_date=reference_date,
    )
    return {
        "sample_codes": context.sample,
        "source": source,
        "reference_date": reference_date,
        "tolerance": VALIDATION_TOLERANCE,
    }


def _rows_from_live(context: BackfillContext, price_date: str) -> dict[str, dict[str, Any]]:
    """实时行情里的某一天：code → 价格与昨收。"""
    rows: dict[str, dict[str, Any]] = {}
    for code, price in context.live_by_date[price_date].items():
        rows[code] = {
            "price": price,
            "previous_close": (context.live_by_code.get(code) or {}).get("previous_close"),
        }
    return rows


def _rows_from_history(
    context: BackfillContext, price_date: str, history: dict[str, list[dict[str, Any]]]
) -> dict[str, dict[str, Any]]:
    """历史日线里的某一天：全市场 code → 收盘价与昨收。"""
    rows: dict[str, dict[str, Any]] = {}
    for code in context.codes:
        bar = {row["date"]: row for row in history.get(code, [])}.get(price_date)
        if bar is None:
            continue
        rows[code] = {"price": bar["close"], "previous_close": bar.get("previous_close")}
    return rows


def _write_backfill(
    env: BackfillEnv,
    *,
    day: date,
    rows_by_code: dict[str, dict[str, Any]],
    names: dict[str, str],
    manifest: dict[str, Any],
    now: datetime,
    validation: dict[str, Any],
) -> dict[str, Any]:
    """写一个补缺快照并登记到清单；已存在即拒绝覆盖。"""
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
    body = backfill_payload(rows, price_date=price_date, now=now, validation=validation)
    file_name = f"quotes-{price_date}.json"
    path = env.live_dir / file_name
    if any(str(entry["price_date"]) == price_date for entry in manifest.get("snapshots") or []):
        raise QuoteBackfillError(f"{price_date} 已有清单记录，拒绝覆盖")
    if path.exists():
        raise QuoteBackfillError(f"{file_name} 已存在但不在清单中，拒绝覆盖")
    env.live_dir.mkdir(parents=True, exist_ok=True)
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
    env.write_manifest(manifest)
    return {"price_date": price_date, "file": file_name, "rows": len(rows)}


def _no_rows_reason(history_errors: dict[str, str]) -> str:
    """取不到任何收盘价的原因；历史接口的失败明细一并写清，便于定位。"""
    reason = "历史接口没有返回该交易日收盘价"
    if history_errors:
        details = "、".join(f"{code} {error}" for code, error in sorted(history_errors.items()))
        reason = f"{reason}（历史接口失败：{details}）"
    return reason


def _write_days(
    context: BackfillContext,
    missing: list[date],
    manifest: dict[str, Any],
    validation_by_date: dict[str, dict[str, Any]],
) -> tuple[list[str], list[dict[str, str]]]:
    """全部日期核对通过后逐日写文件；单日失败不阻断其余日期。"""
    filled: list[str] = []
    unfilled: list[dict[str, str]] = []
    history_for_all: dict[str, list[dict[str, Any]]] | None = None
    history_errors = dict(context.history_errors)
    for day in missing:
        price_date = day.isoformat()
        if price_date in context.live_by_date:
            rows_by_code = _rows_from_live(context, price_date)
        else:
            if history_for_all is None:
                history_for_all, full_errors = _fetch_history_many(
                    context.env.fetch_history,
                    context.codes,
                    min(missing) - timedelta(days=10),
                    max(missing),
                )
                history_errors.update(full_errors)
            rows_by_code = _rows_from_history(context, price_date, history_for_all)
        if not rows_by_code:
            unfilled.append({"key": price_date, "reason": _no_rows_reason(history_errors)})
            continue
        try:
            _write_backfill(
                context.env,
                day=day,
                rows_by_code=rows_by_code,
                names=context.names,
                manifest=manifest,
                now=context.clock,
                validation=validation_by_date.get(price_date, {}),
            )
        except Exception as exc:  # noqa: BLE001 - 单日失败不阻断其余日期
            unfilled.append({"key": price_date, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        filled.append(price_date)
    return filled, unfilled


def fill_missing(
    env: BackfillEnv, clock: datetime, missing: list[date], manifest: dict[str, Any]
) -> tuple[list[str], list[dict[str, str]]]:
    """补齐缺失交易日；返回（补上的日期, 无法补的清单）。"""
    context = _context(env, clock, missing, manifest)
    validation_by_date = {day.isoformat(): _validate_day(context, day) for day in missing}
    return _write_days(context, missing, manifest, validation_by_date)

"""影子运行：用未批准的个股政策草案重算池内非银行公司，只追加影子账本。

- 输入与正式运行完全相同：同一批量财务快照、同一行情快照、同一分析日；
- 只按 `data/policies/` 里 `status=draft_unapproved` 的个股政策重算；
- 结论或等级与该公司上一条影子记录不同才追加，旧记录不改；
- 影子账本 `data/ledger/shadow-equity-conclusions.jsonl` 与正式结论账本分开，
  页面与 `./ask` 都不读它，草案结果不进入正式结论；
- 对照报告不读正式账本：同一批输入下用已批准 v1.1 现算一遍，与草案结果逐家比较。
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Sequence

from engine import clock
from engine.data.snapshot import stable_digest
from engine.ledger import paths as ledger_paths
from engine.valuation import reason_codes as rc
from engine.valuation.equity import evaluate_equity
from engine.valuation.macro import load_macro_series
from engine.valuation.market import MACRO_PATH, POLICY_PATH, MarketContext
from engine.valuation.policy import (
    DRAFT_POLICY_IDS, POLICY_STATUS_DRAFT, EquityPolicy, load_policy,
)

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY_DIR = ROOT / "data" / "policies"
SHADOW_SCHEMA_VERSION = "shadow-equity-conclusions/1"
SHADOW_LEDGER_NAME = "shadow-equity-conclusions.jsonl"
CONCLUSION_LABELS = {
    "candidate_buy_point": "候选买点", "wait": "等待", "avoid": "回避", "undetermined": "无法判断",
}
CONCLUSION_ORDER = ("candidate_buy_point", "wait", "avoid", "undetermined")
GRADE_ORDER = ("A", "B", "C")
GRADE_MISSING = "—"


class ShadowError(RuntimeError):
    """影子运行的输入或账本不可用。"""


def draft_policy_paths(directory: str | Path | None = None) -> list[Path]:
    """目录里状态为未批准草案的个股政策文件（按文件名排序）。"""
    base = Path(directory) if directory is not None else POLICY_DIR
    paths: list[Path] = []
    for path in sorted(base.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ShadowError(f"政策文件不可读：{path}：{exc}") from exc
        if not isinstance(data, dict):
            continue
        if data.get("status") == POLICY_STATUS_DRAFT and data.get("policy_id") in DRAFT_POLICY_IDS:
            paths.append(path)
    return paths


def load_draft_policy(directory: str | Path | None = None) -> EquityPolicy:
    """取最后一份未批准草案（文件名最大；当前只有 equity-policy-v1.2-draft）。"""
    paths = draft_policy_paths(directory)
    if not paths:
        raise ShadowError(
            f"没有 status=draft_unapproved 的个股政策草案：{Path(directory) if directory else POLICY_DIR}"
        )
    policy = load_policy(paths[-1])
    if policy.approved or policy.status != POLICY_STATUS_DRAFT:
        raise ShadowError(f"草案 {policy.policy_id} 不是未批准状态，拒绝用于影子运行")
    return policy


def _check_draft(policy: EquityPolicy) -> EquityPolicy:
    if policy.approved or policy.status != POLICY_STATUS_DRAFT:
        raise ShadowError(f"影子政策 {policy.policy_id} 不是未批准草案")
    return policy


def _number(value: Any) -> float | None:
    return None if value is None else float(value)


def _reason_codes(record: dict[str, Any]) -> list[str]:
    """主要原因码：记录自带的码；无法判断但没给码时按状态或企业族补一个可核对的口径。"""
    codes = [str(code) for code in (record.get("reason_codes") or []) if code]
    route = record.get("route") or {}
    if route.get("status") == "family_not_implemented":
        codes.append(rc.MODEL_FAMILY_NOT_IMPLEMENTED)
    if route.get("family") == "cyclical":
        codes.append(rc.CYCLICAL_INDUSTRY_LIST_MATCH)
    trial = record.get("trial_conclusion") or {}
    if not codes and trial.get("conclusion") == "undetermined":
        status = str(record.get("status") or "")
        if status == "partial":
            codes.append(rc.POLICY_STATUS_PARTIAL)
        elif status == "complete" and (record.get("grade") or {}).get("grade") == "C":
            codes.append(rc.POLICY_GRADE_C)
    return list(dict.fromkeys(codes))


def _outcome(evaluation: dict[str, Any]) -> dict[str, Any]:
    """一家公司一条政策口径的结论、等级与主要原因码。"""
    record = evaluation["record"]
    return {
        "name": str(evaluation.get("name") or record["code"]),
        "conclusion": str((record.get("trial_conclusion") or {}).get("conclusion") or "undetermined"),
        "grade": str((record.get("grade") or {}).get("grade") or GRADE_MISSING),
        "reason_codes": _reason_codes(record),
    }


def _shadow_core(
    evaluation: dict[str, Any], *,
    policy: EquityPolicy, analysis_date: date, policy_file_sha256: str,
) -> dict[str, Any]:
    """影子记录的核心字段（不含 recorded_at；文件名、哈希与日期都要能核对）。"""
    record = evaluation["record"]
    trial = record.get("trial_conclusion") or {}
    thresholds = trial.get("thresholds") or {}
    values = record.get("values") or {}
    outcome = _outcome(evaluation)
    return {
        "instrument_id": str(record["instrument_id"]),
        "code": str(record["code"]),
        "name": outcome["name"],
        "analysis_date": analysis_date.isoformat(),
        "policy_id": policy.policy_id,
        "policy_file": policy.path,
        "policy_file_sha256": policy_file_sha256,
        "policy_digest": policy.policy_digest,
        "conclusion": outcome["conclusion"],
        "grade": str((record.get("grade") or {}).get("grade") or ""),
        "candidate_entry_price": _number(thresholds.get("candidate_entry_price")),
        "base_value": _number(values.get("base")),
        "price": _number(record.get("price")),
        "price_date": record.get("price_as_of"),
        "reason_codes": outcome["reason_codes"],
    }


def _row(core: dict[str, Any], *, recorded_at: str) -> dict[str, Any]:
    return {
        "schema_version": SHADOW_SCHEMA_VERSION,
        "record_id": "shdw-" + stable_digest(core),
        **core,
        "recorded_at": recorded_at,
    }


def _parse_row(text: str, *, path: Path, number: int) -> dict[str, Any]:
    try:
        row = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ShadowError(f"影子账本 {path} 第 {number} 行不是合法 JSON：{exc}") from exc
    if not isinstance(row, dict) or row.get("schema_version") != SHADOW_SCHEMA_VERSION:
        raise ShadowError(f"影子账本 {path} 第 {number} 行 schema 非法")
    return row


def _load_rows(path: Path) -> list[dict[str, Any]]:
    """读影子账本；只认本模块的 schema，历史行只追加、不改。"""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if text:
            rows.append(_parse_row(text, path=path, number=number))
    return rows


def latest_records(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """按账本顺序取每个标的最新一条（最后追加的）。"""
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        instrument = str(row.get("instrument_id") or "")
        if instrument:
            latest[instrument] = row
    return latest


def shadow_path() -> Path:
    """影子账本的写入位置（测试可通过 INVESTMENT_SYSTEM_LEDGER_DIR 重定向）。"""
    return ledger_paths.write_path(SHADOW_LEDGER_NAME)


def load_shadow_rows(path: str | Path | None = None) -> list[dict[str, Any]]:
    return _load_rows(Path(path) if path is not None else shadow_path())


def _append(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _changed(previous: dict[str, Any] | None, core: dict[str, Any]) -> bool:
    if previous is None:
        return True
    return (previous.get("conclusion"), previous.get("grade")) != (
        core["conclusion"], core["grade"]
    )


def _evaluate(
    market: MarketContext, policy: EquityPolicy, macro: Any,
    code: str, analysis_date: date,
) -> dict[str, Any]:
    quote = market.quote_for(code)
    return evaluate_equity(
        code, batch=market.batch, policy=policy, macro=macro, analysis_date=analysis_date,
        price=quote.get("price"), price_date=quote.get("price_date"),
        use_live_quotes=market.use_live_quotes,
    )


def run_shadow(
    *,
    market: MarketContext,
    analysis_date: date,
    codes: Iterable[str],
    policy: EquityPolicy | None = None,
    macro: Any = None,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """用草案政策重算给定代码（池内非银行公司），只把变化追加进影子账本。

    单家失败只记入 `errors`，不影响其他公司；账本或政策不可用才抛 `ShadowError`。
    """
    policy = _check_draft(policy if policy is not None else load_draft_policy())
    macro = macro if macro is not None else load_macro_series(MACRO_PATH)
    path = Path(ledger_path) if ledger_path is not None else shadow_path()
    policy_file_sha256 = ledger_paths.file_sha256(Path(policy.path))
    previous = latest_records(_load_rows(path))
    recorded_at = clock.now().isoformat(timespec="seconds")
    rows: list[dict[str, Any]] = []
    added: list[str] = []
    skipped: list[str] = []
    errors: list[dict[str, str]] = []
    evaluated = 0
    for code in sorted({str(item).zfill(6) for item in codes}):
        try:
            evaluation = _evaluate(market, policy, macro, code, analysis_date)
            core = _shadow_core(
                evaluation, policy=policy, analysis_date=analysis_date,
                policy_file_sha256=policy_file_sha256,
            )
        except Exception as exc:  # noqa: BLE001 - 单家失败只记日志，不阻断其他公司
            errors.append({"code": code, "error": f"{type(exc).__name__}: {exc}"})
            continue
        evaluated += 1
        if not _changed(previous.get(core["instrument_id"]), core):
            skipped.append(core["instrument_id"])
            continue
        row = _row(core, recorded_at=recorded_at)
        rows.append(row)
        added.append(row["record_id"])
        previous[core["instrument_id"]] = row
    if rows:
        _append(path, rows)
    return {
        "policy_id": policy.policy_id,
        "policy_file": policy.path,
        "policy_file_sha256": policy_file_sha256,
        "ledger_path": str(path),
        "evaluated": evaluated,
        "added": added,
        "skipped": skipped,
        "errors": errors,
    }


def _ordered(counter: Counter, order: Sequence[str]) -> dict[str, int]:
    output = {key: int(counter.get(key, 0)) for key in order}
    for key, count in sorted(counter.items()):
        if key not in output:
            output[key] = int(count)
    return output


def _compare_one(
    code: str, *,
    market: MarketContext, formal_policy: EquityPolicy, draft_policy: EquityPolicy,
    macro: Any, analysis_date: date,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """同一批输入下算 v1.1 与草案两条结果（只算，不写账本）。"""
    formal = _outcome(_evaluate(market, formal_policy, macro, code, analysis_date))
    draft = _outcome(_evaluate(market, draft_policy, macro, code, analysis_date))
    return formal, draft


def compare_equity_policies(
    *,
    market: MarketContext,
    analysis_date: date,
    codes: Iterable[str],
    formal_policy: EquityPolicy | None = None,
    draft_policy: EquityPolicy | None = None,
    macro: Any = None,
) -> dict[str, Any]:
    """同一批输入下用已批准 v1.1 与草案各算一遍，逐家比较；不写任何账本。

    单家失败只记入 `errors`，不影响其他公司；对照基准或草案不可用时抛 `ShadowError`。
    """
    formal_policy = formal_policy if formal_policy is not None else load_policy(POLICY_PATH)
    if not formal_policy.approved:
        raise ShadowError(f"对照基准必须是已批准政策：{formal_policy.policy_id}")
    draft_policy = _check_draft(draft_policy if draft_policy is not None else load_draft_policy())
    macro = macro if macro is not None else load_macro_series(MACRO_PATH)
    formal_conclusions: Counter = Counter()
    formal_grades: Counter = Counter()
    draft_conclusions: Counter = Counter()
    draft_grades: Counter = Counter()
    differences: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    conclusion_changed = 0
    grade_changed = 0
    covered = 0
    for code in sorted({str(item).zfill(6) for item in codes}):
        try:
            formal, draft = _compare_one(
                code, market=market, formal_policy=formal_policy, draft_policy=draft_policy,
                macro=macro, analysis_date=analysis_date,
            )
        except Exception as exc:  # noqa: BLE001 - 单家失败只记原因，不阻断其他公司
            errors.append({"code": code, "error": f"{type(exc).__name__}: {exc}"})
            continue
        covered += 1
        formal_conclusions[formal["conclusion"]] += 1
        formal_grades[formal["grade"]] += 1
        draft_conclusions[draft["conclusion"]] += 1
        draft_grades[draft["grade"]] += 1
        changed = formal["conclusion"] != draft["conclusion"]
        conclusion_changed += int(changed)
        grade_changed += int(formal["grade"] != draft["grade"])
        if changed or formal["grade"] != draft["grade"]:
            differences.append({"code": code, "formal": formal, "draft": draft})
    return {
        "status": "ok" if covered else "empty",
        "analysis_date": analysis_date.isoformat(),
        "formal_policy": {"policy_id": formal_policy.policy_id, "path": formal_policy.path},
        "draft_policy": {"policy_id": draft_policy.policy_id, "path": draft_policy.path},
        "covered": covered,
        "conclusion_changed": conclusion_changed,
        "grade_changed": grade_changed,
        "formal_conclusions": _ordered(formal_conclusions, CONCLUSION_ORDER),
        "draft_conclusions": _ordered(draft_conclusions, CONCLUSION_ORDER),
        "formal_grades": _ordered(formal_grades, GRADE_ORDER),
        "draft_grades": _ordered(draft_grades, GRADE_ORDER),
        "differences": differences,
        "errors": errors,
    }


def _conclusion_text(value: str) -> str:
    return CONCLUSION_LABELS.get(value, value)


def _dist_text(counts: dict[str, int], *, labels: bool = False) -> str:
    parts = [
        f"{(CONCLUSION_LABELS.get(key, key) if labels else key)} {count}"
        for key, count in counts.items()
    ]
    return " / ".join(parts)


def _codes_text(codes: Sequence[str]) -> str:
    return "、".join(codes) if codes else "—"


def _difference_text(item: dict[str, Any]) -> str:
    formal = item["formal"]
    draft = item["draft"]
    return (
        f"  - {item['code']} {formal['name']}："
        f"{_conclusion_text(formal['conclusion'])}/{formal['grade']} → "
        f"{_conclusion_text(draft['conclusion'])}/{draft['grade']}"
        f"（原因码 v1.1：{_codes_text(formal['reason_codes'])}；"
        f"草案：{_codes_text(draft['reason_codes'])}）"
    )


def report_text(payload: dict[str, Any]) -> str:
    """把对照报告排成终端文字；没有可比较的公司时只说明空状态。"""
    if payload.get("status") != "ok":
        return f"影子对照：没有可比较的公司（分析日 {payload.get('analysis_date')}）。"
    formal_policy = payload["formal_policy"]["policy_id"]
    draft_policy = payload["draft_policy"]["policy_id"]
    lines = [
        "影子对照（同一批输入现算；草案未批准，只用于观察，不进入正式结论）",
        f"- 分析日：{payload['analysis_date']}；覆盖 {payload['covered']} 家池内非银行公司",
        f"- 政策：{formal_policy}（正式口径）→ {draft_policy}（未批准草案）",
        "- 结论分布：v1.1 "
        + _dist_text(payload["formal_conclusions"], labels=True)
        + "；草案 "
        + _dist_text(payload["draft_conclusions"], labels=True),
        "- 等级分布：v1.1 "
        + _dist_text(payload["formal_grades"])
        + "；草案 "
        + _dist_text(payload["draft_grades"]),
        f"- 结论不同 {payload['conclusion_changed']} 家、等级不同 {payload['grade_changed']} 家，"
        f"合计列出 {len(payload['differences'])} 家（v1.1 结论/等级 → 草案结论/等级）",
    ]
    differences = payload.get("differences") or []
    lines.extend(_difference_text(item) for item in differences)
    if not differences:
        lines.append("  （没有结论或等级不同的公司）")
    errors = payload.get("errors") or []
    if errors:
        details = "；".join(f"{item['code']} {item['error']}" for item in errors[:5])
        lines.append(f"- 评估出错 {len(errors)} 家：{details}")
    return "\n".join(lines)


__all__ = [
    "CONCLUSION_LABELS", "SHADOW_LEDGER_NAME", "SHADOW_SCHEMA_VERSION", "ShadowError",
    "compare_equity_policies", "draft_policy_paths", "latest_records", "load_draft_policy",
    "load_shadow_rows", "report_text", "run_shadow", "shadow_path",
]

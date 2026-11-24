"""影子运行：用未批准的个股政策草案重算池内非银行公司，只追加影子账本。

- 输入与正式运行完全相同：同一批量财务快照、同一行情快照、同一分析日；
- 只按 `data/policies/` 里 `status=draft_unapproved` 的个股政策重算；
- 结论或等级与该公司上一条影子记录不同才追加，旧记录不改；
- 影子账本 `data/ledger/shadow-equity-conclusions.jsonl` 与正式结论账本分开，
  页面与 `./ask` 都不读它，草案结果不进入正式结论。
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
from engine.ledger.conclusions import ConclusionLedger
from engine.valuation import reason_codes as rc
from engine.valuation.equity import evaluate_equity
from engine.valuation.macro import load_macro_series
from engine.valuation.market import MACRO_PATH, MarketContext
from engine.valuation.policy import (
    DRAFT_POLICY_IDS, POLICY_STATUS_DRAFT, EquityPolicy, load_policy,
)

ROOT = Path(__file__).resolve().parent.parent.parent
POLICY_DIR = ROOT / "data" / "policies"
SHADOW_SCHEMA_VERSION = "shadow-equity-conclusions/1"
SHADOW_LEDGER_NAME = "shadow-equity-conclusions.jsonl"
FORMAL_LEDGER_NAME = "equity-conclusions.jsonl"
CONCLUSION_LABELS = {
    "candidate_buy_point": "候选买点", "wait": "等待", "avoid": "回避", "undetermined": "无法判断",
}
CONCLUSION_ORDER = ("candidate_buy_point", "wait", "avoid", "undetermined")
GRADE_ORDER = ("A", "B", "C")
FORMAL_MISSING = "无正式结论"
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


def _number(value: Any) -> float | None:
    return None if value is None else float(value)


def _reason_codes(record: dict[str, Any]) -> list[str]:
    """记录原因码；完整评估但等级 C、或 partial 时补一个可核对的原因码。"""
    codes = [str(code) for code in (record.get("reason_codes") or []) if code]
    trial = record.get("trial_conclusion") or {}
    if not codes and trial.get("conclusion") == "undetermined":
        if record.get("status") == "partial":
            codes.append(rc.POLICY_STATUS_PARTIAL)
        elif record.get("status") == "complete":
            codes.append(rc.POLICY_GRADE_C)
    return list(dict.fromkeys(codes))


def _shadow_core(
    evaluation: dict[str, Any], *,
    policy: EquityPolicy, analysis_date: date, policy_file_sha256: str,
) -> dict[str, Any]:
    """影子记录的核心字段（不含 recorded_at；文件名、哈希与日期都要能核对）。"""
    record = evaluation["record"]
    trial = record.get("trial_conclusion") or {}
    thresholds = trial.get("thresholds") or {}
    values = record.get("values") or {}
    return {
        "instrument_id": str(record["instrument_id"]),
        "code": str(record["code"]),
        "name": str(evaluation.get("name") or record["code"]),
        "analysis_date": analysis_date.isoformat(),
        "policy_id": policy.policy_id,
        "policy_file": policy.path,
        "policy_file_sha256": policy_file_sha256,
        "policy_digest": policy.policy_digest,
        "conclusion": str(trial.get("conclusion") or "undetermined"),
        "grade": str((record.get("grade") or {}).get("grade") or ""),
        "candidate_entry_price": _number(thresholds.get("candidate_entry_price")),
        "base_value": _number(values.get("base")),
        "price": _number(record.get("price")),
        "price_date": record.get("price_as_of"),
        "reason_codes": _reason_codes(record),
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
    policy = policy if policy is not None else load_draft_policy()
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


def _latest_formal(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    return latest_records(ConclusionLedger(path).load())


def _ordered(counter: Counter, order: Sequence[str]) -> dict[str, int]:
    output = {key: int(counter.get(key, 0)) for key in order}
    for key, count in sorted(counter.items()):
        if key not in output:
            output[key] = int(count)
    return output


def shadow_report(
    *,
    formal_path: str | Path | None = None,
    shadow_ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """正式结论与影子运行的最新结果对照（只读，不写任何文件）。"""
    formal_file = (
        Path(formal_path) if formal_path is not None
        else ledger_paths.read_path(FORMAL_LEDGER_NAME)
    )
    shadow_file = (
        Path(shadow_ledger_path) if shadow_ledger_path is not None else shadow_path()
    )
    latest_shadow = latest_records(_load_rows(shadow_file))
    latest_formal = _latest_formal(formal_file)
    formal_conclusions: Counter = Counter()
    formal_grades: Counter = Counter()
    shadow_conclusions: Counter = Counter()
    shadow_grades: Counter = Counter()
    differences: list[dict[str, Any]] = []
    missing_formal = 0
    for instrument, shadow_row in sorted(latest_shadow.items()):
        code = str(shadow_row.get("code") or "")
        shadow_conclusion = str(shadow_row.get("conclusion") or "undetermined")
        shadow_grade = str(shadow_row.get("grade") or GRADE_MISSING)
        shadow_conclusions[shadow_conclusion] += 1
        shadow_grades[shadow_grade] += 1
        formal = latest_formal.get(instrument)
        if formal is None:
            missing_formal += 1
            formal_conclusions[FORMAL_MISSING] += 1
            continue
        formal_conclusion = str(formal.get("conclusion") or "undetermined")
        formal_conclusions[formal_conclusion] += 1
        formal_grades[str(formal.get("grade") or GRADE_MISSING)] += 1
        if formal_conclusion == shadow_conclusion:
            continue
        differences.append({
            "code": code,
            "name": str(shadow_row.get("name") or code),
            "formal": formal_conclusion,
            "shadow": shadow_conclusion,
            "reason_codes": [str(item) for item in (shadow_row.get("reason_codes") or [])],
        })
    policies = sorted({
        (str(row.get("policy_id") or ""), str(row.get("policy_file_sha256") or ""))
        for row in latest_shadow.values()
    })
    return {
        "status": "ok" if latest_shadow else "empty",
        "formal_path": str(formal_file),
        "shadow_path": str(shadow_file),
        "covered": len(latest_shadow),
        "missing_formal": missing_formal,
        "policies": [
            {"policy_id": policy_id, "file_sha256": file_sha256}
            for policy_id, file_sha256 in policies
        ],
        "formal_conclusions": _ordered(formal_conclusions, CONCLUSION_ORDER + (FORMAL_MISSING,)),
        "shadow_conclusions": _ordered(shadow_conclusions, CONCLUSION_ORDER),
        "formal_grades": _ordered(formal_grades, GRADE_ORDER + (GRADE_MISSING,)),
        "shadow_grades": _ordered(shadow_grades, GRADE_ORDER),
        "differences": differences,
    }


def _conclusion_text(value: str) -> str:
    return CONCLUSION_LABELS.get(value, value)


def _dist_text(counts: dict[str, int], *, labels: bool = False) -> str:
    parts = [
        f"{(CONCLUSION_LABELS.get(key, key) if labels else key)} {count}"
        for key, count in counts.items()
    ]
    return " / ".join(parts)


def report_text(payload: dict[str, Any]) -> str:
    """把对照报告排成终端文字；影子没跑过时只说明空状态。"""
    if payload.get("status") != "ok":
        return (
            "影子运行对照：影子账本还没有记录"
            f"（{payload.get('shadow_path')}）。先跑一次完整每日更新生成影子结果。"
        )
    policies = "、".join(item["policy_id"] for item in payload.get("policies") or []) or "—"
    lines = [
        "影子运行对照（只读；草案政策未批准，只用于观察，不进入正式结论）",
        f"- 覆盖：{payload['covered']} 家（池内非银行）；草案政策 {policies}",
        "- 结论分布：正式 "
        + _dist_text(payload["formal_conclusions"], labels=True)
        + "；影子 "
        + _dist_text(payload["shadow_conclusions"], labels=True),
        "- 等级分布：正式 "
        + _dist_text(payload["formal_grades"])
        + "；影子 "
        + _dist_text(payload["shadow_grades"]),
    ]
    differences = payload.get("differences") or []
    if differences:
        lines.append(f"- 结论不同：{len(differences)} 家（正式 → 影子）")
        for item in differences:
            codes = "、".join(item["reason_codes"]) or "—"
            lines.append(
                f"  - {item['code']} {item['name']}："
                f"{_conclusion_text(item['formal'])} → {_conclusion_text(item['shadow'])}"
                f"（原因码：{codes}）"
            )
    else:
        lines.append("- 结论不同：0 家（有正式结论的公司与影子一致）")
    if payload.get("missing_formal"):
        lines.append(f"- 另有 {payload['missing_formal']} 家没有正式结论，不参与结论对比")
    return "\n".join(lines)


__all__ = [
    "CONCLUSION_LABELS", "FORMAL_LEDGER_NAME", "SHADOW_LEDGER_NAME", "SHADOW_SCHEMA_VERSION",
    "ShadowError", "draft_policy_paths", "latest_records", "load_draft_policy",
    "load_shadow_rows", "report_text", "run_shadow", "shadow_path", "shadow_report",
]

"""结论账本的链式校验与链头锚点重建：旧段总哈希、新段 prev_hash、锚点行数与末行哈希。"""

from __future__ import annotations

import json
from typing import Any, Iterable

from engine.ledger.conclusions import (
    LEGACY_HASH_FIELD,
    LEGACY_LINES_FIELD,
    PREV_HASH_FIELD,
    ConclusionLedgerError,
    line_hash,
    lines_digest,
)


def _check_seal(
    ledger: Any, parsed: list[tuple[int, str, dict[str, Any] | None]],
    chained_start: int | None, sealed_count: int, problems: list[str], *,
    check_anchor: bool,
) -> None:
    """旧段：总哈希与行数写在第一条上链记录里；没有上链记录时与链头锚点比。"""
    sealed_texts = [line for _number, line, _data in parsed[:sealed_count]]
    digest = lines_digest(sealed_texts)
    if chained_start is None:
        if check_anchor:
            _check_anchor_seal(ledger, sealed_texts, problems)
        return
    head = parsed[chained_start - 1][2] or {}
    declared_hash = head.get(LEGACY_HASH_FIELD)
    declared_count = head.get(LEGACY_LINES_FIELD)
    if declared_hash is None or declared_count is None:
        if sealed_count:
            problems.append(
                f"第 {chained_start} 行是第一条上链记录，但缺 legacy_hash / legacy_lines："
                "旧段无法校验"
            )
        return
    if int(declared_count) != sealed_count:
        problems.append(
            f"旧段行数不一致：记录声明 {declared_count} 行，实际 {sealed_count} 行（删行或改行）"
        )
    if declared_hash != digest:
        problems.append("旧段总哈希与记录声明不一致（删行或改行）")


def _check_prev_hash(
    parsed: list[tuple[int, str, dict[str, Any] | None]],
    chained_start: int | None, problems: list[str],
) -> None:
    """新段：每条带 prev_hash 的行必须等于上一行原文的哈希，且上链后每行都要有。"""
    if chained_start is None:
        return
    previous = parsed[chained_start - 2][1] if chained_start >= 2 else ""
    for number, line, data in parsed[chained_start - 1:]:
        if data is not None:
            declared = data.get(PREV_HASH_FIELD)
            if declared is None:
                problems.append(f"第 {number} 行缺 prev_hash：上链后不允许插入无链行")
            elif declared != line_hash(previous):
                problems.append(
                    f"第 {number} 行 prev_hash 与上一行内容哈希不一致："
                    f"声明 {str(declared)[:12]}…，实际 {line_hash(previous)[:12]}…（删行或改行）"
                )
        previous = line


def _check_anchor_seal(ledger: Any, sealed_texts: list[str], problems: list[str]) -> None:
    """还没有上链记录时，旧段总哈希与行数只能与链头锚点比。"""
    try:
        anchor = ledger.read_anchor()
    except ConclusionLedgerError:
        return  # 锚点格式问题已由 chain_report 报出
    if anchor is None or "legacy_hash" not in anchor:
        return
    if int(anchor["legacy_lines"]) != len(sealed_texts):
        problems.append(
            f"旧段行数不一致：链头锚点记录 {anchor['legacy_lines']} 行，"
            f"实际 {len(sealed_texts)} 行（删行或改行）"
        )
    if str(anchor["legacy_hash"]) != lines_digest(sealed_texts):
        problems.append("旧段总哈希与链头锚点不一致（删行或改行）")


def _check_anchor(
    ledger: Any, anchor: dict[str, Any] | None, lines: list[str], problems: list[str],
) -> None:
    """链头锚点：总行数与最后一行哈希；对不上即最后一行被删或被改写。"""
    if anchor is None:
        problems.append(
            f"缺链头锚点 {ledger.anchor_path.name}：无法证明最后一行没被删除"
        )
        return
    if int(anchor["lines"]) != len(lines):
        problems.append(
            f"链头锚点记录 {anchor['lines']} 行，实际 {len(lines)} 行（最后一行被删或追加未记账）"
        )
    if str(anchor["head_hash"]) != line_hash(lines[-1]):
        problems.append("链头锚点的最后一行哈希与实际不一致（最后一行被改写成删行后重写）")


def chain_report(ledger: Any, *, include_anchor: bool = True) -> dict[str, Any]:
    """校验旧段总哈希、新段链与链头锚点；返回统计与问题清单（供 --check 输出）。"""
    lines = ledger._line_texts()
    report: dict[str, Any] = {"chained": 0, "total": len(lines), "legacy_lines": 0, "problems": []}
    problems: list[str] = report["problems"]
    anchor: dict[str, Any] | None = None
    try:
        anchor = ledger.read_anchor()
    except ConclusionLedgerError as exc:
        problems.append(str(exc))
    if not lines:
        if anchor is not None:
            problems.append(
                f"账本已空，但链头锚点记录 {anchor.get('lines')} 行：账本被整份删除"
            )
        return report
    parsed: list[tuple[int, str, dict[str, Any] | None]] = []
    for number, line in enumerate(lines, start=1):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            data = None  # load() 已报格式错误
        parsed.append((number, line, data if isinstance(data, dict) else None))
    chained_start = next(
        (number for number, _line, data in parsed
         if data is not None and PREV_HASH_FIELD in data),
        None,
    )
    sealed_count = len(lines) if chained_start is None else chained_start - 1
    report["legacy_lines"] = sealed_count
    report["chained"] = len(lines) - sealed_count
    _check_seal(
        ledger, parsed, chained_start, sealed_count, problems,
        check_anchor=include_anchor,
    )
    _check_prev_hash(parsed, chained_start, problems)
    if include_anchor:
        _check_anchor(ledger, anchor, lines, problems)
    return report


def _check_anchor_prefix(anchor: dict[str, Any], lines: list[str]) -> None:
    """锚点记的前 N 行必须与账本前 N 行一致；多出来的未上链旧行算正常增长。"""
    sealed_lines = int(anchor.get("legacy_lines") or 0)
    sealed_hash = str(anchor.get("legacy_hash") or "")
    if not sealed_hash:
        return
    if len(lines) < sealed_lines:
        raise ConclusionLedgerError(
            f"账本 {len(lines)} 行少于锚点记录的旧段 {sealed_lines} 行：删行，拒绝重建"
        )
    if lines_digest(lines[:sealed_lines]) != sealed_hash:
        raise ConclusionLedgerError(
            f"旧段前 {sealed_lines} 行总哈希与链头锚点不一致：删行或改行，拒绝重建"
        )


def rebuild_anchor(ledger: Any) -> dict[str, Any] | None:
    """先按现有规则校验账本（旧段逐行、新段链），通过后按当前账本重写锚点。

    账本比锚点少（删行）、锚点所记前 N 行对不上（删行或改行）时拒绝重建；
    锚点记的前 N 行一致、后面多出的未上链旧行算正常增长（合并时 179 行账本配
    178 行锚点），重建成功。空账本已有锚点时也拒绝（整份删除）。
    """
    lines = ledger._line_texts()
    anchor = ledger.read_anchor()
    if not lines:
        if anchor is not None:
            raise ConclusionLedgerError(
                f"账本已空，但链头锚点记录 {anchor.get('lines')} 行：拒绝重建"
            )
        return None
    report = chain_report(ledger, include_anchor=False)
    if report["problems"]:
        raise ConclusionLedgerError("账本校验失败，拒绝重建：" + "；".join(report["problems"]))
    previous = None
    if anchor is not None:
        previous = int(anchor["lines"])
        if len(lines) < previous:
            raise ConclusionLedgerError(
                f"账本 {len(lines)} 行少于锚点记录的 {previous} 行：删行，拒绝重建"
            )
        if len(lines) == previous and str(anchor["head_hash"]) != line_hash(lines[-1]):
            raise ConclusionLedgerError("账本行数与锚点相同但最后一行哈希不同：改写，拒绝重建")
        _check_anchor_prefix(anchor, lines)
    payload = ledger.write_anchor()
    return {
        "status": "rebuilt", "lines": len(lines), "previous_lines": previous,
        "head_hash": line_hash(lines[-1]), **(payload or {}),
    }


__all__: Iterable[str] = ["chain_report", "rebuild_anchor"]

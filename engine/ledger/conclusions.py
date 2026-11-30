"""个股正式结论的只追加账本：同键同内容跳过，同键不同内容冲突。

链式哈希把账本封起来：第一条带 prev_hash 的新记录同时写旧段总哈希与旧行数，链头锚点
文件记总行数与最后一行哈希；删掉旧段、新段或最后一行都能查出来。写入前先校验整条链，
链坏了拒绝写入。锚点只覆盖结论账本，变动/扫描/池账本不在链内。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from engine.data.snapshot import stable_digest

LEDGER_SCHEMA_VERSION = "equity-conclusion-ledger/1"
PREV_HASH_FIELD = "prev_hash"
LEGACY_HASH_FIELD = "legacy_hash"
LEGACY_LINES_FIELD = "legacy_lines"
CHAIN_SCHEMA_VERSION = "equity-conclusion-chain/1"
CHAIN_ANCHOR_SUFFIX = ".chain.json"
FORMAL_CONCLUSIONS = ("candidate_buy_point", "wait", "avoid")
REVERSAL_TYPE = "reversal"
FORMAL_TYPE = "formal"
START_TYPE = "start"
_REQUIRED_COMMON = (
    "instrument_id", "code", "analysis_date", "policy_version", "policy_digest",
    "snapshot_id", "conclusion",
)
_FORMAL_FIELDS = (
    "price", "price_date", "values", "grade", "margin_of_safety", "binding_condition",
)
# 银行 v3.0 修订 1 正式记录在 `bank` 字段里存分位、市净率与结论；个股记录没有这个字段。
_BANK_FIELDS = (
    "bvps", "report_date", "pb", "pb_percentile", "history_months", "history_end", "critical",
)


def line_hash(line: str) -> str:
    """一行账本原文的 SHA256（空行/空账本返回全零，作为链的起点）。"""
    if not line:
        return "0" * 64
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def lines_digest(lines: Iterable[str]) -> str:
    """旧段总哈希：若干行原文按原顺序用换行连接后取 SHA256。"""
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


class ConclusionLedgerError(RuntimeError):
    pass


class ConclusionConflict(ConclusionLedgerError):
    pass


def _common_fields(data: dict[str, Any], record_type: str) -> dict[str, Any]:
    """记录共有的字段：个股与银行记录都从这里取，避免两份构造代码。"""
    return {
        "instrument_id": str(data["instrument_id"]),
        "code": str(data["code"]),
        "analysis_date": str(data["analysis_date"]),
        "policy_version": str(data["policy_version"]),
        "policy_digest": str(data["policy_digest"]),
        "snapshot_id": str(data["snapshot_id"]),
        "conclusion": str(data["conclusion"]),
        "recorded_at": str(data.get("recorded_at", "")),
        "record_type": record_type,
        "reason_codes": tuple(str(item) for item in (data.get("reason_codes") or ())),
        "reason": str(data.get("reason") or ""),
        "reversal_of": str(data.get("reversal_of") or ""),
        "trace": data.get("trace") if isinstance(data.get("trace"), dict) else None,
    }


@dataclass(frozen=True)
class ConclusionRecord:
    instrument_id: str
    code: str
    analysis_date: str
    policy_version: str
    policy_digest: str
    snapshot_id: str
    price: float | None
    price_date: str
    values: dict[str, float]
    grade: str
    margin_of_safety: float | None
    conclusion: str
    binding_condition: str
    recorded_at: str = ""
    record_type: str = FORMAL_TYPE
    reason_codes: tuple[str, ...] = ()
    reason: str = ""
    reversal_of: str = ""
    trace: dict[str, Any] | None = None
    bank: dict[str, Any] | None = None

    def core(self) -> dict[str, Any]:
        payload = {
            "instrument_id": self.instrument_id,
            "code": self.code,
            "analysis_date": self.analysis_date,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "snapshot_id": self.snapshot_id,
            "price": self.price,
            "price_date": self.price_date,
            "values": dict(self.values),
            "grade": self.grade,
            "margin_of_safety": self.margin_of_safety,
            "conclusion": self.conclusion,
            "binding_condition": self.binding_condition,
        }
        # 旧记录不带这些字段；只有改判/起点记录才写入，保证既有 record_id 不变。
        if self.record_type != FORMAL_TYPE or self.reason_codes or self.reason or self.reversal_of:
            payload.update(
                {
                    "record_type": self.record_type,
                    "reason_codes": list(self.reason_codes),
                    "reason": self.reason,
                    "reversal_of": self.reversal_of,
                }
            )
        if self.trace:
            payload["trace"] = dict(self.trace)
        if self.bank:
            payload["bank"] = dict(self.bank)
        return payload

    @property
    def record_id(self) -> str:
        return "concl-" + stable_digest(self.core())

    def key(self) -> tuple[str, str, str, str, str]:
        return (
            self.instrument_id, self.analysis_date, self.snapshot_id, self.record_type,
            self.reversal_of,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = dict(self.core())
        payload["record_id"] = self.record_id
        payload["schema_version"] = LEDGER_SCHEMA_VERSION
        payload["recorded_at"] = self.recorded_at
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConclusionRecord":
        missing = [key for key in _REQUIRED_COMMON if key not in data]
        if missing:
            raise ConclusionLedgerError(f"账本记录缺少字段 {missing}")
        record_type = str(data.get("record_type") or FORMAL_TYPE)
        if record_type not in (FORMAL_TYPE, REVERSAL_TYPE, START_TYPE):
            raise ConclusionLedgerError(f"账本 record_type 非法：{record_type!r}")
        conclusion = str(data["conclusion"])
        values = data.get("values") or {}
        if record_type in (REVERSAL_TYPE, START_TYPE):
            if conclusion != "undetermined":
                raise ConclusionLedgerError("改判/起点记录结论必须为 undetermined")
            if record_type == START_TYPE and not (data.get("reason_codes") and data.get("reason")):
                raise ConclusionLedgerError("起点记录必须带原因码与中文原因")
            if not isinstance(values, dict):
                raise ConclusionLedgerError("改判/起点记录 values 必须是对象")
            return cls(
                **_common_fields(data, record_type),
                price=None if record_type == START_TYPE or data.get("price") is None
                else float(data["price"]),
                price_date=str(data.get("price_date") or ""),
                values={key: float(value) for key, value in values.items()},
                grade=str(data.get("grade") or ""),
                margin_of_safety=(
                    None if data.get("margin_of_safety") is None else float(data["margin_of_safety"])
                ),
                binding_condition=str(data.get("binding_condition") or ""),
            )

        bank = data.get("bank")
        if bank is not None:
            if record_type != FORMAL_TYPE:
                raise ConclusionLedgerError("银行记录只能是正式结论记录")
            if not isinstance(bank, dict):
                raise ConclusionLedgerError("账本 bank 字段必须是对象")
            missing_bank = [key for key in _BANK_FIELDS if key not in bank]
            if missing_bank:
                raise ConclusionLedgerError(f"银行账本记录缺少字段 {missing_bank}")
            if data.get("price") is None:
                raise ConclusionLedgerError("银行正式结论记录 price 不能为空")
            return cls(
                **_common_fields(data, record_type),
                price=float(data["price"]),
                price_date=str(data.get("price_date") or ""),
                values={},
                grade="",
                margin_of_safety=None,
                binding_condition=str(data.get("binding_condition") or ""),
                bank=dict(bank),
            )

        missing_formal = [key for key in _FORMAL_FIELDS if key not in data]
        if missing_formal:
            raise ConclusionLedgerError(f"账本记录缺少字段 {missing_formal}")
        if not isinstance(values, dict) or not {"pessimistic", "base", "optimistic"} <= set(values):
            raise ConclusionLedgerError("账本 values 必须含 pessimistic/base/optimistic")
        if data.get("price") is None:
            raise ConclusionLedgerError("正式结论记录 price 不能为空")
        return cls(
            **_common_fields(data, record_type),
            price=float(data["price"]),
            price_date=str(data["price_date"]),
            values={key: float(value) for key, value in values.items()},
            grade=str(data["grade"]),
            margin_of_safety=(
                None if data.get("margin_of_safety") is None else float(data["margin_of_safety"])
            ),
            binding_condition=str(data["binding_condition"]),
        )


def latest_for_instrument(records: list[dict[str, Any]], instrument_id: str) -> dict[str, Any] | None:
    """按账本行顺序返回该标的最新一条记录（最后追加的）。"""
    for row in reversed(records):
        if str(row.get("instrument_id")) == instrument_id:
            return row
    return None


class ConclusionLedger:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        for number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            text = line.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ConclusionLedgerError(f"账本第 {number} 行不是合法 JSON：{exc}") from exc
            if not isinstance(data, dict):
                raise ConclusionLedgerError(f"账本第 {number} 行不是对象")
            if data.get("schema_version") != LEDGER_SCHEMA_VERSION:
                raise ConclusionLedgerError(
                    f"账本第 {number} 行 schema 非法：{data.get('schema_version')!r}"
                )
            record = ConclusionRecord.from_dict(data)
            declared = data.get("record_id")
            if declared is not None and declared != record.record_id:
                raise ConclusionLedgerError(
                    f"账本第 {number} 行声明 {declared}，内容哈希为 {record.record_id}：历史被改写"
                )
            records.append(data)
        return records

    def _write_problems(self) -> list[str]:
        """写入前校验整条链；旧段还没上链且没有锚点时只可能是第一次上链。"""
        if not self._line_texts():
            return []
        report = self.chain_report()
        if report["chained"] == 0 and self.read_anchor() is None:
            return [item for item in report["problems"] if "缺链头锚点" not in item]
        return report["problems"]

    def append(self, records: Iterable[ConclusionRecord]) -> dict[str, list[str]]:
        existing = self.load()
        problems = self._write_problems()
        if problems:
            raise ConclusionLedgerError(
                "账本链校验失败，拒绝写入：" + "；".join(problems)
            )
        index = {
            (
                r["instrument_id"],
                r["analysis_date"],
                r["snapshot_id"],
                r.get("record_type", FORMAL_TYPE),
                r.get("reversal_of", ""),
            ): r
            for r in existing
        }
        added: list[str] = []
        skipped: list[str] = []
        rows: list[dict[str, Any]] = []
        reversed_targets = {
            str(r.get("reversal_of")) for r in existing if r.get("record_type") == REVERSAL_TYPE
        }
        for record in records:
            if record.record_type == REVERSAL_TYPE:
                if not record.reason_codes or not record.reason or not record.reversal_of:
                    raise ConclusionLedgerError("改判记录必须带原因码、中文原因与 reversal_of")
                target = next(
                    (r for r in existing if str(r.get("record_id")) == record.reversal_of), None
                )
                if target is None:
                    raise ConclusionLedgerError(f"找不到被改判记录：{record.reversal_of}")
                if str(target.get("instrument_id")) != record.instrument_id:
                    raise ConclusionLedgerError("改判记录的标的与被改判记录不一致")
                if target.get("conclusion") not in FORMAL_CONCLUSIONS:
                    raise ConclusionLedgerError("只能改判正式结论（候选买点/等待/回避）")
                if record.reversal_of in reversed_targets:
                    raise ConclusionConflict(f"记录 {record.reversal_of} 已有改判记录")
            elif record.conclusion == "undetermined" and record.record_type not in (
                REVERSAL_TYPE, START_TYPE,
            ):
                raise ConclusionLedgerError("undetermined 不得写入结论账本（除非是改判或起点记录）")
            current = index.get(record.key())
            if current is not None:
                if current["record_id"] == record.record_id:
                    skipped.append(record.record_id)
                    continue
                raise ConclusionConflict(
                    f"{record.instrument_id} 在 {record.analysis_date} / {record.snapshot_id} "
                    f"已有记录 {current['record_id']}，与本次 {record.record_id} 不一致："
                    "账本只追加，不允许改写历史"
                )
            rows.append(record.to_dict())
            added.append(record.record_id)
            if record.record_type == REVERSAL_TYPE:
                reversed_targets.add(record.reversal_of)
        if rows:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            previous_line = self._last_line_text()
            seal = self._seal_fields()
            with self.path.open("a", encoding="utf-8") as handle:
                for index, row in enumerate(rows):
                    payload = dict(row)
                    payload[PREV_HASH_FIELD] = line_hash(previous_line)
                    if index == 0 and seal:
                        payload.update(seal)
                    line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                    handle.write(line + "\n")
                    previous_line = line
            self.write_anchor()
        return {"added": added, "skipped": skipped}

    @property
    def anchor_path(self) -> Path:
        """链头锚点：与账本同目录的 `<账本名>.chain.json`。"""
        return self.path.with_name(self.path.stem + CHAIN_ANCHOR_SUFFIX)

    def _line_texts(self) -> list[str]:
        if not self.path.exists():
            return []
        return [line for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _sealed_lines(self) -> list[str]:
        """老段（还没有 prev_hash 的行）：链是空的时就是全部行。"""
        lines = self._line_texts()
        for index, line in enumerate(lines):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and PREV_HASH_FIELD in data:
                return lines[:index]
        return lines

    def _seal_fields(self) -> dict[str, Any]:
        """第一条上链记录要带的旧段信息；已经上过链就不再写。"""
        lines = self._line_texts()
        if not lines:
            return {}
        for line in lines:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and PREV_HASH_FIELD in data:
                return {}
        return {LEGACY_HASH_FIELD: lines_digest(lines), LEGACY_LINES_FIELD: len(lines)}

    def write_anchor(self) -> dict[str, Any] | None:
        """把账本当前行数、最后一行哈希与旧段总哈希写进链头锚点；空账本不写。"""
        lines = self._line_texts()
        if not lines:
            return None
        sealed = self._sealed_lines()
        payload = {
            "schema_version": CHAIN_SCHEMA_VERSION,
            "lines": len(lines),
            "head_hash": line_hash(lines[-1]),
            "legacy_lines": len(sealed),
            "legacy_hash": lines_digest(sealed),
        }
        self.anchor_path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )
        return payload

    def read_anchor(self) -> dict[str, Any] | None:
        """读链头锚点；不存在返回 None，格式非法抛错。"""
        if not self.anchor_path.exists():
            return None
        try:
            payload = json.loads(self.anchor_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConclusionLedgerError(f"链头锚点不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict) or "lines" not in payload or "head_hash" not in payload:
            raise ConclusionLedgerError("链头锚点缺 lines / head_hash")
        return payload

    def _last_line_text(self) -> str:
        """账本最后一个非空行原文；空账本返回空串（链的起点）。"""
        if not self.path.exists():
            return ""
        for line in reversed(self.path.read_text(encoding="utf-8").splitlines()):
            if line.strip():
                return line
        return ""

    def check(self) -> list[str]:
        problems: list[str] = []
        try:
            records = self.load()
        except ConclusionLedgerError as exc:
            return [str(exc)]
        seen: dict[tuple[str, str, str, str, str], str] = {}
        by_id = {str(record["record_id"]): record for record in records}
        reversed_targets: dict[str, str] = {}
        for number, record in enumerate(records, start=1):
            key = (
                str(record["instrument_id"]),
                str(record["analysis_date"]),
                str(record["snapshot_id"]),
                str(record.get("record_type", FORMAL_TYPE)),
                str(record.get("reversal_of", "")),
            )
            if key in seen:
                problems.append(f"第 {number} 行与已有记录重复：{key}")
            seen[key] = str(record["record_id"])
            conclusion = record.get("conclusion")
            record_type = record.get("record_type", FORMAL_TYPE)
            if conclusion == "undetermined":
                if record_type not in (REVERSAL_TYPE, START_TYPE):
                    problems.append(f"第 {number} 行是 undetermined，但不是改判或起点记录")
                    continue
                if record_type == START_TYPE:
                    if not record.get("reason_codes") or not record.get("reason"):
                        problems.append(f"第 {number} 行起点记录缺原因码或中文原因")
                    if record.get("reversal_of"):
                        problems.append(f"第 {number} 行起点记录不应带 reversal_of")
                    continue
                if not record.get("reason_codes"):
                    problems.append(f"第 {number} 行改判记录缺原因码")
                if not record.get("reason"):
                    problems.append(f"第 {number} 行改判记录缺中文原因")
                target_id = str(record.get("reversal_of") or "")
                target = by_id.get(target_id)
                if target is None:
                    problems.append(f"第 {number} 行改判记录找不到被改判记录 {target_id}")
                    continue
                if str(target.get("instrument_id")) != str(record.get("instrument_id")):
                    problems.append(f"第 {number} 行改判记录与被改判记录标的不一致")
                if target.get("conclusion") not in FORMAL_CONCLUSIONS:
                    problems.append(f"第 {number} 行只能改判正式结论")
                if target_id in reversed_targets:
                    problems.append(
                        f"第 {number} 行重复改判 {target_id}（首次在第 {reversed_targets[target_id]} 行）"
                    )
                reversed_targets[target_id] = str(number)
            elif record_type == REVERSAL_TYPE:
                problems.append(f"第 {number} 行标记为改判但结论不是 undetermined")
            elif conclusion not in FORMAL_CONCLUSIONS:
                problems.append(f"第 {number} 行结论非法：{conclusion!r}")
        problems.extend(self.check_chain())
        return problems

    def chain_report(self) -> dict[str, Any]:
        """校验旧段总哈希、新段链与链头锚点；返回统计与问题清单（供 --check 输出）。"""
        lines = self._line_texts()
        report: dict[str, Any] = {"chained": 0, "total": len(lines), "legacy_lines": 0, "problems": []}
        problems: list[str] = report["problems"]
        anchor: dict[str, Any] | None = None
        try:
            anchor = self.read_anchor()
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
        self._check_seal(parsed, chained_start, sealed_count, problems)
        self._check_prev_hash(parsed, chained_start, problems)
        self._check_anchor(anchor, lines, problems)
        return report

    def _check_seal(
        self, parsed: list[tuple[int, str, dict[str, Any] | None]],
        chained_start: int | None, sealed_count: int, problems: list[str],
    ) -> None:
        """旧段：总哈希与行数写在第一条上链记录里；没有上链记录时与链头锚点比。"""
        sealed_texts = [line for _number, line, _data in parsed[:sealed_count]]
        digest = lines_digest(sealed_texts)
        if chained_start is None:
            self._check_anchor_seal(sealed_texts, problems)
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
        self, parsed: list[tuple[int, str, dict[str, Any] | None]],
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

    def _check_anchor_seal(self, sealed_texts: list[str], problems: list[str]) -> None:
        """还没有上链记录时，旧段总哈希与行数只能与链头锚点比。"""
        try:
            anchor = self.read_anchor()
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
        self, anchor: dict[str, Any] | None, lines: list[str], problems: list[str],
    ) -> None:
        """链头锚点：总行数与最后一行哈希；对不上即最后一行被删或被改写。"""
        if anchor is None:
            problems.append(
                f"缺链头锚点 {self.anchor_path.name}：无法证明最后一行没被删除"
            )
            return
        if int(anchor["lines"]) != len(lines):
            problems.append(
                f"链头锚点记录 {anchor['lines']} 行，实际 {len(lines)} 行（最后一行被删或追加未记账）"
            )
        if str(anchor["head_hash"]) != line_hash(lines[-1]):
            problems.append("链头锚点的最后一行哈希与实际不一致（最后一行被改写成删行后重写）")

    def check_chain(self) -> list[str]:
        """兼容旧调用的链校验：返回同一份问题清单。"""
        return self.chain_report()["problems"]


__all__ = [
    "CHAIN_ANCHOR_SUFFIX", "CHAIN_SCHEMA_VERSION", "ConclusionConflict", "ConclusionLedger",
    "ConclusionLedgerError", "ConclusionRecord", "FORMAL_CONCLUSIONS", "FORMAL_TYPE",
    "LEDGER_SCHEMA_VERSION", "LEGACY_HASH_FIELD", "LEGACY_LINES_FIELD", "PREV_HASH_FIELD",
    "REVERSAL_TYPE", "START_TYPE", "latest_for_instrument", "line_hash", "lines_digest",
]

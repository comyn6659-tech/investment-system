"""三池账本：只追加，名单哈希与记录哈希都可被复查检出。

每条记录包含当日入池名单、名单哈希（pool_hash）与记录内容哈希（record_id）；
同一 as_of + 规则 + 快照只允许一条，内容一致跳过、不同则报冲突并拒绝覆盖。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from engine.pools.models import PoolRun
from engine.pools.progress import progress

TZ = ZoneInfo("Asia/Singapore")
HASH_PREFIX = {"quality": "qph", "income": "iph", "bank": "bph"}
RECORD_PREFIX = {"quality": "qpr", "income": "ipr", "bank": "bpr"}
LEDGER_LABEL = {"quality": "好公司池账本", "income": "稳定收息型账本", "bank": "银行账本"}


def pool_hash(codes: list[str], prefix: str) -> str:
    digest = hashlib.sha256(",".join(sorted(codes)).encode("utf-8")).hexdigest()
    return prefix + "-" + digest[:16]


def record_id(record: dict, prefix: str) -> str:
    body = {key: value for key, value in record.items() if key not in ("record_id", "recorded_at")}
    digest = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return prefix + "-" + digest[:16]


def read(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    return [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def append(path: Path, run: PoolRun, *, pool: str, dry_run: bool) -> int:
    """追加本次名单；同日同规则同快照已存在时只允许内容一致。"""
    codes = sorted(item.code for item in run.in_pool)
    record = {
        "as_of": run.as_of,
        "policy_id": run.policy_id,
        "policy_digest": run.policy_digest,
        "snapshot_id": run.snapshot_id,
        "counts": run.counts,
        "pool_codes": codes,
        "pool_hash": pool_hash(codes, HASH_PREFIX[pool]),
    }
    record["record_id"] = record_id(record, RECORD_PREFIX[pool])
    record["recorded_at"] = datetime.now(TZ).isoformat(timespec="seconds")
    for row in read(path):
        if (
            row.get("as_of") == record["as_of"]
            and row.get("policy_id") == record["policy_id"]
            and row.get("snapshot_id") == record["snapshot_id"]
        ):
            if row.get("record_id") != record["record_id"]:
                progress("冲突：同日同规则同快照已有不同名单，拒绝覆盖")
                return 1
            progress(f"跳过（已存在）：{record['as_of']} / {record['policy_id']}")
            return 0
    if dry_run:
        progress(f"dry-run：将追加 {len(codes)} 只入池记录，pool_hash={record['pool_hash']}")
        return 0
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        handle.write("\n")
    progress(f"账本追加 1 条，pool_hash={record['pool_hash']}")
    return 0


def problems(path: Path, *, pool: str) -> list[str]:
    """逐行复查记录哈希、同日同规则同快照唯一性与名单哈希，返回问题清单。"""
    rows = read(path)
    found: list[str] = []
    seen = set()
    for index, row in enumerate(rows, start=1):
        if row.get("record_type") == "exclusion":
            continue  # 红线出池记录由监测账本校验，不参与名单池哈希
        if row.get("record_id") != record_id(row, RECORD_PREFIX[pool]):
            found.append(f"第 {index} 行 record_id 被改写")
        key = (row.get("as_of"), row.get("policy_id"), row.get("snapshot_id"))
        if key in seen:
            found.append(f"第 {index} 行重复：{key}")
        seen.add(key)
        if row.get("pool_hash") != pool_hash(row.get("pool_codes") or [], HASH_PREFIX[pool]):
            found.append(f"第 {index} 行 pool_hash 与名单不一致")
    return found


def check(path: Path, *, pool: str) -> int:
    """打印账本复查结果；有问题时返回 1。"""
    found = problems(path, pool=pool)
    if found:
        print("\n".join(found))
        return 1
    print(f"{LEDGER_LABEL[pool]} {len(read(path))} 条，0 问题")
    return 0

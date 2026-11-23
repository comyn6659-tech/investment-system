#!/usr/bin/env python
"""`update` 命令入口：日常更新、年度重跑三池、账本自检。

用法：
    .venv/bin/python tools/update.py                 # 刷新前向记录
    .venv/bin/python tools/update.py --annual        # 年度重跑三池并追加账本
    .venv/bin/python tools/update.py --annual --dry-run  # 只列出年度重跑步骤
    .venv/bin/python tools/update.py --annual --rehearse # 真实抓数并比较名单，不写账本
    .venv/bin/python tools/update.py --skip-network  # 只做本地可完成的部分
    .venv/bin/python tools/update.py --check         # 校验各账本完整性
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.forward import hstech, launchd, quotes  # noqa: E402
from engine.pools import runner as pool_runner  # noqa: E402
from engine.forward.update import run, summary_text  # noqa: E402
from engine.monitoring.ledger import MonitoringStore  # noqa: E402
from engine.ledger import paths as ledger_paths  # noqa: E402


def check() -> int:
    problems: list[str] = []
    hstech_count, hstech_problems = hstech.check()
    problems.extend(hstech_problems)
    quote_manifest = quotes.load_manifest()
    monitoring = MonitoringStore(ledger_paths.ledger_dir())
    task = launchd.check_launchd(ROOT)
    problems.extend(task["problems"])
    problems.extend(pool_runner.check_all())
    print(
        json.dumps(
            {
                "hstech_monthly_valuation": hstech_count,
                "quote_snapshots": len(quote_manifest.get("snapshots") or []),
                "monitoring": {
                    "scans": len(monitoring.scans()),
                    "exclusions": len(monitoring.all_exclusions()),
                    "changes": len(monitoring.changes()),
                },
                "launchd": task,
                "problems": problems,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-network", action="store_true", help="不联网，只做本地信号与账本校验")
    parser.add_argument("--dry-run", action="store_true", help="不写账本与日志")
    parser.add_argument("--check", action="store_true", help="只校验账本完整性")
    parser.add_argument("--annual", action="store_true", help="年度重跑三池并追加账本")
    parser.add_argument("--rehearse", action="store_true", help="年度重跑预演：抓数据、临时快照、比较名单，不写账本")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.annual:
        return pool_runner.run_annual(dry_run=args.dry_run, rehearse=args.rehearse)
    payload = run(skip_network=args.skip_network, dry_run=args.dry_run)
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else summary_text(payload))
    return 1 if payload["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())

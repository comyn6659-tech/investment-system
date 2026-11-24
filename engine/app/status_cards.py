"""数据状态与变动：数据日期、来源、最近变动与历史结论。"""

from __future__ import annotations

import json
from typing import Any

from engine.app.cards import help_card
from engine.app.formatting import conclusion_label, money
from engine.app.intent import Intent
from engine.app.paths import (
    BANK_VALUATION_POLICY,
    HSTECH_LEDGER,
    LEDGER,
    QUALITY_POLICY,
    ROOT,
)
from engine.app.resolve import Target
from engine.clock import now as clock_now
from engine.data import daily_update, launchd, quotes
from engine.monitor.changes import changes_data
from engine.valuation.market import POLICY_PATH


def _quote_state() -> dict[str, Any]:
    """行情快照与落后天数；清单异常时留空继续，不让数据状态整页失败。"""
    payload = None
    try:
        payload = quotes.latest_snapshot()
    except Exception:  # noqa: BLE001
        payload = None
    try:
        stale = quotes.price_lag(now=clock_now())
    except Exception:  # noqa: BLE001 - 数据状态不因行情清单异常而失败
        stale = None
    return {
        "quote_date": payload["price_date"] if payload else None,
        "quote_rows": len(payload["rows"]) if payload else 0,
        "stale": stale,
    }


def _hstech_state() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    if HSTECH_LEDGER.exists():
        rows = [
            json.loads(line)
            for line in HSTECH_LEDGER.read_text(encoding="utf-8").splitlines()
            if line
        ]
    latest = rows[-1] if rows else None
    return {
        "date": (latest or {}).get("date"),
        "pe": (latest or {}).get("pe"),
        "dividend_yield_pct": (latest or {}).get("dividend_yield_pct"),
        "records": len(rows),
    }


def _policy_state(service) -> dict[str, Any]:
    """三份政策的批准与复核日期（个股、池规则、银行估值）。"""
    policy = service.policy
    approval = policy.data.get("approval") or {}
    q_policy = json.loads(QUALITY_POLICY.read_text(encoding="utf-8")).get("approval") or {}
    bank_policy = json.loads(BANK_VALUATION_POLICY.read_text(encoding="utf-8")).get("approval") or {}
    return {
        "equity_policy": {
            "policy_id": policy.policy_id,
            "status": policy.status,
            "approved_at": approval.get("approved_at"),
            "review_date": approval.get("review_date"),
        },
        "pool_rules": {
            "approved_at": q_policy.get("approved_at"),
            "next_review_date": q_policy.get("next_review_date"),
        },
        "bank_valuation": {
            "approved_at": bank_policy.get("approved_at"),
            "review_date": bank_policy.get("review_date")
            or bank_policy.get("next_review"),
        },
    }


def _monitoring_state(service) -> dict[str, Any]:
    """红线监测政策、最近一次扫描、出池家数与最近变动。"""
    changes = changes_data(service.monitoring, now=service.clock)
    try:
        from engine.monitor.policy import load_policy as load_monitoring_policy

        monitoring_policy = load_monitoring_policy()
        monitoring_id = monitoring_policy.policy_id
        monitoring_review = monitoring_policy.data.get("next_review_date")
    except Exception:  # noqa: BLE001 - 页面/卡片不因监测政策文件异常而失败
        monitoring_id = "pool-monitoring-v1"
        monitoring_review = None
    last_scan = service.monitoring.last_scan()
    return {
        "policy_id": monitoring_id,
        "review_date": monitoring_review,
        "last_scan": {
            "scan_date": (last_scan or {}).get("scan_date"),
            "coverage": (last_scan or {}).get("coverage"),
            "counts": (last_scan or {}).get("counts"),
        },
        "exclusions": len(service.exclusions),
        "changes": changes,
    }


def _launchd_state() -> dict[str, Any]:
    """每日定时任务的实际状态：已安装且路径正确／未安装／路径不对。"""
    check = launchd.check_launchd(ROOT)
    status = str(check.get("status") or "")
    if status == "ok":
        text = "已安装且路径正确"
    elif status == "missing":
        text = "未安装（scripts/install-daily-update.sh）"
    else:
        text = "路径不对（重新运行 scripts/install-daily-update.sh）"
    return {
        "status": status,
        "text": text,
        "plist": check.get("plist"),
        "problems": list(check.get("problems") or []),
    }


def _remaining_gaps(state: dict[str, Any]) -> list[dict[str, Any]]:
    """只保留仍在前向更新里的缺口类别；已退役的类别（候选 A 信号、官方当日估值）
    不再进入状态卡片，旧更新日志本身不改。"""
    kind_labels = {
        "quotes": "全市场行情",
        "official_series": "官方市盈率序列",
        "hstech_monthly": "恒生科技官方月度估值",
    }
    gaps = []
    for item in state.get("remaining_gaps") or []:
        if not isinstance(item, dict) or str(item.get("kind")) not in kind_labels:
            continue
        gaps.append(
            {
                **item,
                "label": kind_labels[str(item.get("kind"))],
            }
        )
    return gaps


def status_data(service) -> dict[str, Any]:
    """数据与规则状态：卡片与本地页面共用同一份取数，不各自解析。"""
    quote = _quote_state()
    state = daily_update.last_run()
    return {
        **quote,
        "financial": "2025 年报 + 2026 三季报（东方财富合并报表，批量快照 2026-11-12）",
        "index_pe_series_date": latest_text_series(service, "INDEX:000300.SH", "official_pe_rolling")[0],
        "hstech": _hstech_state(),
        **_policy_state(service),
        "update": {
            "run_at": state.get("run_at"),
            "status": state.get("status"),
            "light": state.get("light"),
            "gap_counts": state.get("gap_counts") or {},
        },
        "remaining_gaps": _remaining_gaps(state),
        "launchd": _launchd_state(),
        "monitoring": _monitoring_state(service),
    }


def status_card(service, *, detail: bool = False) -> str:
    data = status_data(service)
    quote_date = data["quote_date"] or "未取得"
    hstech = data["hstech"]
    policy = data["equity_policy"]
    pool_rules = data["pool_rules"]
    state = data["update"]
    lines = [
        "**结论：数据状态如下** — 回答里每个数字都带日期，正式结论按最新可用数据重算。",
        "",
        f"- 行情：{quote_date}（腾讯财经全市场快照；收盘前取上一交易日收盘）",
        f"- 财务：{data['financial']}",
        f"- 指数官方估值序列：{data['index_pe_series_date'] or '—'}（中证指数官网滚动市盈率）",
    ]
    if hstech["date"]:
        lines.append(
            f"- 恒生科技官方月度估值：{hstech['date']} "
            f"（PE {hstech['pe']}，股息率 {hstech['dividend_yield_pct']}%）"
        )
    lines += [
        f"- 个股政策：{policy['policy_id']}（{policy['status']}；批准 {policy['approved_at']}；"
        f"复核 {policy['review_date']}）",
        f"- 池规则：好公司池 quality-pool-v1.2 / 收息池 income-pool-v1 / 银行池 bank-pool-v1"
        f"（批准 {pool_rules['approved_at']}；下次复核 {pool_rules['next_review_date']}）",
        f"- 前向更新：{state['run_at'] or '尚未运行'}（{state['status'] or '—'}）；"
        f"每日定时任务：{data['launchd']['text']}",
    ]
    monitoring = data.get("monitoring") or {}
    scan = monitoring.get("last_scan") or {}
    if scan.get("scan_date"):
        counts = scan.get("counts") or {}
        lines.append(
            f"- 红线监测：最近扫描 {scan['scan_date']}（覆盖 {counts.get('covered')}/"
            f"{counts.get('members')}，命中 {counts.get('hit')}，未完成 {counts.get('incomplete')}）；"
            f"已出池 {monitoring.get('exclusions', 0)} 家"
        )
    else:
        lines.append("- 红线监测：尚未运行（下次每日更新自动扫描）")
    lines.append(
        f"- 最近变动：{monitoring.get('changes', {}).get('count', 0)} 条（最近 365 天；"
        "问「最近有什么变动」查看）"
    )
    gaps = data.get("remaining_gaps") or []
    if gaps:
        lines.append(f"- 未补数据缺口：{len(gaps)} 个（最近一次更新仍未补上）")
        for gap in gaps[:8]:
            lines.append(
                f"  - {gap.get('label')} {gap.get('key')}：{gap.get('reason') or '原因未记录'}"
            )
        if len(gaps) > 8:
            lines.append(f"  - 另 {len(gaps) - 8} 个，见页面「数据状态」")
    else:
        lines.append("- 未补数据缺口：无")
    if detail:
        lines += [
            "",
            "【详情】",
            f"- 恒生科技月度记录：{hstech['records']} 条",
            f"- 行情快照行数：{data['quote_rows']}",
            f"- 政策文件：{POLICY_PATH.relative_to(ROOT)}",
            f"- 更新日志：data/ledger/update-log.jsonl",
        ]
    lines += ["", "不构成投资建议。"]
    return "\n".join(lines)


def changes_card(service, *, detail: bool = False) -> str:
    data = changes_data(service.monitoring, now=service.clock)
    items = data["items"]
    if not items:
        lines = [
            f"**结论：最近 {data['window_days']} 天（截至 {service.analysis_date.isoformat()}）"
            "没有变动** — 出池、结论变化、财报更新、扫描失败均无新增记录。",
            "",
            "监测规则：pool-monitoring-v1（决策⑤，2026-11-17 批准）；"
            "红线周度扫描、财报季更新均只追加记录。",
            "不构成投资建议。",
        ]
        return "\n".join(lines)
    lines = [
        f"**结论：最近 {data['window_days']} 天（截至 {service.analysis_date.isoformat()}）"
        f"有 {len(items)} 条变动** — 出池、结论变化、财报更新、扫描失败按日期倒序。",
        "",
    ]
    for item in items:
        head = f"- {item['date']} {item['type']}："
        who = f"{item['code']} {item['name']}" if item["code"] else ""
        lines.append(f"{head}{who + ' — ' if who else ''}{item['detail']}")
    if detail:
        lines += ["", "【详情】"]
        for item in items:
            lines.append(
                f"- {item['date']} {item['type']}｜记录 {item['record_id']}｜"
                f"证据 {str(item['evidence'])[:180]}"
            )
    lines += [
        "",
        "说明：只列最近 365 天；完整记录见 data/ledger/changes.jsonl（只追加，至少保留 1 年）。",
        "监测规则：pool-monitoring-v1（决策⑤，2026-11-17 批准）；变动记录只追加。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def history_card(service, target: Target | None, *, detail: bool = False) -> str:
    if target is None:
        return help_card(service, Intent("unrecognized", reason="历史结论需要标的"))
    records = []
    if LEDGER.exists():
        for line in LEDGER.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if str(row.get("code")).zfill(6) == target.code or row.get("instrument_id") == target.instrument_id:
                records.append(row)
    records.sort(key=lambda row: (str(row.get("analysis_date")), str(row.get("recorded_at"))))
    lines = [
        f"**结论：{target.name}的历史结论** — 账本记录共 {len(records)} 条"
        "（正式结论只记录候选买点/等待/回避；无法判断仅在改判时追加）。",
        "",
    ]
    if not records:
        lines += [
            "账本里没有该标的的正式结论记录。",
            "可能原因：从未给出正式结论（例如无法判断或资料不足），或标的不在已估值范围内。",
        ]
    else:
        for row in records[-5:]:
            values = row.get("values") or {}
            label = conclusion_label(row.get("conclusion"))
            extra = ""
            if row.get("record_type") == "reversal":
                label = "无法判断（改判）"
                extra = f"｜改判原因：{row.get('reason') or '—'}"
            lines.append(
                f"- {row.get('analysis_date')}：{label}"
                f"｜现价 {money(row.get('price'))}（{row.get('price_date') or '—'}）"
                f"｜合理价（基准） {money(values.get('base'))}"
                f"｜等级 {row.get('grade') or '—'}"
                f"｜政策 {row.get('policy_version')}"
                f"{extra}"
            )
        if detail:
            lines += ["", "【详情】"]
            for row in records:
                values = row.get("values") or {}
                label = conclusion_label(row.get("conclusion"))
                if row.get("record_type") == "reversal":
                    label = "无法判断（改判）"
                lines.append(
                    f"- {row.get('analysis_date')}｜{row.get('instrument_id')}｜"
                    f"快照 {row.get('snapshot_id')}｜{label}｜"
                    f"悲观/合理价（基准）/乐观 {money(values.get('pessimistic'))} / "
                    f"{money(values.get('base'))} / {money(values.get('optimistic'))}"
                    + (
                        f"｜原因码 {'、'.join(row.get('reason_codes') or [])}"
                        f"｜{row.get('reason')}"
                        if row.get("record_type") == "reversal"
                        else ""
                    )
                )
    policies = sorted({str(row.get("policy_version")) for row in records if row.get("policy_version")})
    lines += [
        "",
        f"数据与来源：账本 data/ledger/equity-conclusions.jsonl（只追加）；分析日 {service.analysis_date.isoformat()}；"
        f"政策 {'、'.join(policies) if policies else '—'}。",
        "账本只追加、不改旧记录；同一标的同分析日同快照内容不同会报冲突，不覆盖。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def latest_text_series(service, instrument_id: str, metric: str) -> tuple[str | None, str | None]:
    from engine.data.series_store import FREQ_DAILY, SeriesStore

    store = SeriesStore(ROOT / "data" / "series")
    item = store.find(instrument_id, metric, frequency=FREQ_DAILY)
    if item is None:
        return None, None
    return item.end_date, item.source.publisher


__all__ = [
    "changes_card",
    "history_card",
    "latest_text_series",
    "status_card",
    "status_data",
]

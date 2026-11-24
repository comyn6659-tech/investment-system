"""其余卡片：帮助、找不到、歧义、范围外、指数与 ETF 引导。"""

from __future__ import annotations

from typing import Any

from engine.app import index_line
from engine.app.formatting import ETF_REPLY
from engine.app.intent import Intent, SUPPORTED_QUESTIONS
from engine.app.resolve import Target
from engine.valuation import reason_codes as rc


def help_card(service, intent: Intent) -> str:
    lines = [
        "**结论：无法判断** — 没有识别出问题里的标的或问法。",
        "",
        "支持的问法（示例）：",
    ]
    lines.extend(f"- {item}" for item in SUPPORTED_QUESTIONS)
    lines += [
        "",
        "把问题换成上面的说法再试一次，例如「茅台怎么样」「好公司池有哪些」。",
        "数据与来源：本地固定快照、政策文件与标的精简查找表（核实 2026-11-11）；"
        "个股政策 equity-policy-v1.1（已批准 2026-11-12）。",
    ]
    return "\n".join(lines)


def not_found_card(service, name: str) -> str:
    lines = [
        f"**结论：无法判断** — 没找到叫『{name}』的上市公司，请用证券简称或 6 位代码。",
        "",
        "可能原因：这不是沪深 A 股的证券简称，或名称写法与登记简称不同。",
        "支持的问法（示例）：",
    ]
    lines.extend(f"- {item}" for item in SUPPORTED_QUESTIONS)
    lines += [
        "",
        "把问题换成上面的说法再试一次，例如「茅台怎么样」「600519 贵不贵」。",
        "数据与来源：全市场 A 股名单与标的精简查找表（核实 2026-11-11）；"
        "个股政策 equity-policy-v1.1（已批准 2026-11-12）。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def ambiguous_card(service, question: str, intent: Intent, target: Target | None) -> str:
    candidates = list(target.candidates) if target is not None else []
    lines = [
        "**结论：无法判断** — 问题有歧义，需要先确认标的或范围。",
        "",
        f"原因：{intent.reason or '同一名称或代码对应多个候选'}",
    ]
    if candidates:
        lines.append("候选：")
        for item in candidates[:6]:
            lines.append(f"- {item.get('name')}（{item.get('kind')}，{item.get('code')}）")
        lines.append("请补充 6 位代码或完整名称，例如「000001 平安银行」或「上证指数」。")
    else:
        lines.append("请给出 6 位代码或完整名称。")
    lines += [
        "",
        "数据与来源：标的来自 data/registry/instruments.json 精简查找表（核实 2026-11-11）；"
        "个股政策 equity-policy-v1.1（已批准 2026-11-12）。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def out_of_scope_card(service, question: str, intent: Intent) -> str:
    target = intent.target
    scope = getattr(target, "scope", None) if target is not None else None
    reason = intent.reason or (
        rc.describe(scope.get("reason_code"))
        if isinstance(scope, dict) and scope.get("reason_code")
        else None
    )
    if target is not None:
        payload = getattr(target, "instrument_id", None)
        name = target.name
        code = target.code
    else:
        payload = None
        name = "范围外标的"
        code = "—"
    lines = [
        "**结论：无法判断** — 该标的不在本版已接入的研究范围内。",
        "",
        f"标的：{name}（{code}）",
    ]
    if reason:
        lines.append(f"原因：{reason}")
    if question.strip() in ("创业板", "创业板板块"):
        lines.append("说明：创业板指（399006）已于 2026-11-13 移出（官方历史估值不可得）。")
    lines += [
        "",
        "本版覆盖：境内 A 股个股、沪深300/中证500/中证1000/恒生科技指数；ETF 不在分析范围。",
        "范围外不代表对该公司或产品的投资价值判断。",
    ]
    if intent.name == "out_of_scope" and "境外" in (reason or ""):
        lines.append("境外市场个股/基金需要另一套数据与规则，本版不接入。")
    lines += [
        "",
        "数据与来源：标的范围来自 data/registry/instruments.json（核实 2026-11-11）；"
        "指数线范围见 docs/规则说明.md。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def _missing_index_card(target: Target, line: dict[str, Any]) -> dict[str, Any]:
    """指数没有可用官方估值序列：明说不能给位置，不拿第三方数据补。"""
    name = line["name"]
    return {
        "markdown": "\n".join(
            [
                f"**结论：无法判断** — {name}没有可用的官方估值序列，不能给位置。",
                "说明：指数只做估值位置说明，不给买点或仓位建议。",
                f"来源与日期：{line.get('note') or '官方估值序列缺失'}。",
                "不构成投资建议。",
            ]
        ),
        "data": {
            "instrument_id": target.instrument_id,
            "conclusion": "undetermined",
            "pe": None,
            "percentile": None,
            "position": None,
        },
    }


def _position_index_card(
    target: Target, line: dict[str, Any], *, detail: bool
) -> dict[str, Any]:
    """有官方序列的指数：当前市盈率、近 5 年百分位与位置分档。"""
    band = line.get("band")
    pe = f"{float(line['pe']):,.2f}"
    lines = [
        f"**结论：无法判断** — {index_line.describe(line)}",
        "说明：指数只做估值位置说明，不给买点或仓位建议。",
        f"- 当前市盈率{('（' + str(line['pe_scope']) + '）') if line.get('pe_scope') else ''}：{pe}（{line['pe_date']}）",
    ]
    if band:
        lines += [
            f"- 近 5 年百分位：{line['percentile']:.0f}%"
            f"（{line['window_years']} 年窗口内 {line['window_count']} 个有效观测）",
            f"- 位置：{band['label']}（分位 {band['lower']:g}–{band['upper']:g}；{band['summary']}）",
        ]
    else:
        lines += [
            f"- 近 5 年百分位：—（官方历史不足 {line['window_years']} 年）",
            "- 位置：—（历史不足，暂不给位置）",
        ]
    lines.append(f"来源与日期：{line['source']}")
    lines.append("不构成投资建议。")
    if detail:
        lines = lines[:-1]
        lines += [
            "",
            "【详情】",
            f"- 序列覆盖：{line.get('covered_from') or '—'} 至 {line.get('covered_to') or '—'}",
            f"- 分位口径：{line['window_years']} 年窗口内同一官方序列的有效观测（PE 为正）；"
            "分位 = 100 ×（小于 + 0.5 × 等于）/ 有效观测数",
            f"- 分档规则：index-position-bands-v1（阈值未改）"
            + (f"；本次落在 {band['lower']:g} ≤ 分位 < {band['upper']:g}" if band else "；历史不足不给档"),
            "不构成投资建议。",
        ]
    return {
        "markdown": "\n".join(lines),
        "data": {
            "instrument_id": target.instrument_id,
            "conclusion": "undetermined",
            "pe": line.get("pe"),
            "pe_date": line.get("pe_date"),
            "percentile": line.get("percentile"),
            "position": band["label"] if band else None,
        },
    }


def index_card(service, target: Target | None, *, detail: bool = False) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    try:
        line = index_line.position(target.instrument_id, as_of=service.analysis_date)
    except Exception as exc:  # noqa: BLE001
        return {
            "markdown": f"**结论：无法判断** — 指数数据读取失败：{type(exc).__name__}: {exc}",
            "data": {},
        }
    if line.get("status") == "unknown_index":
        return {
            "markdown": out_of_scope_card(
                service,
                "",
                Intent(
                    "out_of_scope",
                    target=target,
                    reason="本版指数线只做沪深300、中证500、中证1000、恒生科技的估值位置",
                ),
            ),
            "data": {},
        }
    if line.get("status") == "missing":
        return _missing_index_card(target, line)
    return _position_index_card(target, line, detail=detail)


def etf_card(service, target: Target | None, *, detail: bool = False) -> dict[str, Any]:
    if target is None:
        return {"markdown": help_card(service, Intent("unrecognized")), "data": {}}
    return {
        "markdown": ETF_REPLY,
        "data": {
            "instrument_id": target.instrument_id,
            "conclusion": "undetermined",
        },
    }


__all__ = [
    "ambiguous_card",
    "etf_card",
    "help_card",
    "index_card",
    "not_found_card",
    "out_of_scope_card",
]

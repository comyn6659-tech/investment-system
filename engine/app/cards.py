"""其余卡片：帮助、找不到、歧义与范围外。"""

from __future__ import annotations

from engine.app.intent import Intent, SUPPORTED_QUESTIONS
from engine.app.resolve import Target
from engine.valuation import reason_codes as rc


def _policy_text(service) -> str:
    """卡片来源行用的政策标识与批准日期：只读政策文件，不另写一份。"""
    policy = service.policy
    approval = policy.data.get("approval") or {}
    return f"{policy.policy_id}（已批准 {approval.get('approved_at')}）"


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
        f"个股政策 {_policy_text(service)}。",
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
        f"个股政策 {_policy_text(service)}。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def ambiguous_card(service, intent: Intent, target: Target | None) -> str:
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
        lines.append("请补充 6 位代码或完整名称，例如「000001 平安银行」或「600519 贵州茅台」。")
    else:
        lines.append("请给出 6 位代码或完整名称。")
    lines += [
        "",
        "数据与来源：标的来自 data/registry/instruments.json 精简查找表（核实 2026-11-11）；"
        f"个股政策 {_policy_text(service)}。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


def out_of_scope_card(service, intent: Intent) -> str:
    target = intent.target
    scope = getattr(target, "scope", None) if target is not None else None
    reason = intent.reason or (
        rc.describe(scope.get("reason_code"))
        if isinstance(scope, dict) and scope.get("reason_code")
        else None
    )
    if target is not None:
        name = target.name
        code = target.code
    else:
        name = "范围外标的"
        code = "—"
    lines = [
        "**结论：无法判断** — 该标的不在本版已接入的研究范围内。",
        "",
        f"标的：{name}（{code}）",
    ]
    if reason:
        lines.append(f"原因：{reason}")
    lines += [
        "",
        "本版覆盖：境内 A 股个股（池内与池外）；不做指数与 ETF。",
        "范围外不代表对该公司或产品的投资价值判断。",
    ]
    if intent.name == "out_of_scope" and "境外" in (reason or ""):
        lines.append("境外市场个股/基金需要另一套数据与规则，本版不接入。")
    lines += [
        "",
        "数据与来源：标的范围来自 data/registry/instruments.json（核实 2026-11-11）。",
        "不构成投资建议。",
    ]
    return "\n".join(lines)


__all__ = [
    "ambiguous_card",
    "help_card",
    "not_found_card",
    "out_of_scope_card",
]

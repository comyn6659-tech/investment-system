"""个股政策（v1 / v1.1 / v1.2 草案）的加载、校验与参数访问。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from engine.data.snapshot import stable_digest

POLICY_SCHEMA_VERSION = "equity-policy/1.1"
SUPPORTED_SCHEMA_VERSIONS = ("equity-policy/1", "equity-policy/1.1")
POLICY_ID = "equity-policy-v1.1"
DRAFT_POLICY_IDS = ("equity-policy-v1-draft", "equity-policy-v1.1-draft", "equity-policy-v1.2-draft")
SUPPORTED_POLICY_IDS = DRAFT_POLICY_IDS + (POLICY_ID,)
# 从 v1.1 起沿用 R1–R14 规则：v1.1 及其后续草案都要求这些参数
V1_1_RULE_POLICY_IDS = ("equity-policy-v1.1-draft", "equity-policy-v1.2-draft", POLICY_ID)
POLICY_STATUS_DRAFT = "draft_unapproved"
POLICY_STATUS_APPROVED = "approved"
POLICY_STATUSES = (POLICY_STATUS_DRAFT, POLICY_STATUS_APPROVED)
# 交叉检查比较口径的允许值（v1.1 没有该参数；v1.2 草案起可指定）
CROSS_CHECK_BASES = ("ddm_plus_available_cash",)

_VALUE_KEYS = (
    "value", "rule", "values", "grid", "families", "required_evidence", "interest_bearing_debt",
    "rule", "growth_adjustment", "equity", "capex_intensity_max", "min_available_fiscal_years",
    "ocf_to_profit_min", "lookback_fiscal_years", "terminal_growth", "rating",
)
_BASIS_KEYS = ("basis", "source")
_META_KEYS = frozenset({"basis", "source", "note", "notes", "kind", "implementation_note", "usage", "display"})


def _has_payload(node: dict[str, Any]) -> bool:
    return any(key not in _META_KEYS for key in node)


class PolicyError(RuntimeError):
    """政策文件不可用（缺失、结构非法、参数无依据）。"""


@dataclass(frozen=True)
class EquityPolicy:
    data: dict[str, Any]
    path: str

    @property
    def policy_id(self) -> str:
        return str(self.data["policy_id"])
    @property
    def policy_digest(self) -> str:
        return "pol-" + stable_digest(self.data)
    @property
    def status(self) -> str:
        return str(self.data["status"])
    @property
    def approved(self) -> bool:
        return bool(self.data.get("approved", False))

    def node(self, dotted: str) -> dict[str, Any]:
        """按点分路径取参数节点（路径相对 `parameters`，只能是对象节点）。"""
        current: Any = self.data.get("parameters") or {}
        for part in dotted.split("."):
            if not isinstance(current, Mapping) or part not in current:
                raise PolicyError(f"政策 {self.policy_id} 缺少参数 {dotted!r}（断在 {part!r}）")
            current = current[part]
        if not isinstance(current, dict):
            raise PolicyError(f"政策参数 {dotted!r} 不是对象节点")
        return current

    def value(self, dotted: str) -> float:
        """取标量参数值；节点必须是 {"value": number, ...}。"""
        node = self.node(dotted)
        if "value" not in node:
            raise PolicyError(f"政策参数 {dotted!r} 没有 value")
        raw = node["value"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise PolicyError(f"政策参数 {dotted!r} 的 value 不是数值：{raw!r}")
        return float(raw)

    def _number(self, dotted: str) -> float:
        """读取标量参数：叶子可以是 {"value": number}，也可以是裸数字（A/B 级安全边际）。"""
        node: Any = self.data.get("parameters") or {}
        for part in dotted.split("."):
            if not isinstance(node, Mapping) or part not in node:
                raise PolicyError(f"政策 {self.policy_id} 缺少参数 {dotted!r}（断在 {part!r}）")
            node = node[part]
        if isinstance(node, dict):
            if "value" not in node:
                raise PolicyError(f"政策参数 {dotted!r} 没有 value")
            node = node["value"]
        if isinstance(node, bool) or not isinstance(node, (int, float)):
            raise PolicyError(f"政策参数 {dotted!r} 的 value 不是数值：{node!r}")
        return float(node)

    def raw(self, dotted: str) -> Any:
        node = self.node(dotted)
        for key in _VALUE_KEYS:
            if key in node:
                return node[key]
        raise PolicyError(f"政策参数 {dotted!r} 没有可用的取值字段（{_VALUE_KEYS}）")

    def cross_check_basis(self) -> str | None:
        """交叉检查的比较口径；v1.1 没有这个参数（按原算法），返回 None。"""
        try:
            return str(self.raw("grade.cross_check_basis"))
        except PolicyError:
            return None

    def basis(self, dotted: str) -> str:
        node = self.node(dotted)
        parts = [str(node[key]) for key in _BASIS_KEYS if node.get(key)]
        return "；".join(parts)

    def validate(self) -> list[str]:
        problems: list[str] = []
        if self.data.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
            problems.append(
                f"schema_version={self.data.get('schema_version')!r}，"
                f"期望 {SUPPORTED_SCHEMA_VERSIONS!r}"
            )
        if self.data.get("policy_id") not in SUPPORTED_POLICY_IDS:
            problems.append(f"policy_id={self.data.get('policy_id')!r}，期望 {SUPPORTED_POLICY_IDS!r}")
        status = self.data.get("status")
        policy_id = self.data.get("policy_id")
        if status not in POLICY_STATUSES:
            problems.append(f"status={status!r}：只允许 {POLICY_STATUSES!r}")
        if status == POLICY_STATUS_DRAFT:
            if self.data.get("approved") is not False:
                problems.append("approved 必须为 false：草案不得自我批准")
            if policy_id not in DRAFT_POLICY_IDS:
                problems.append(f"草案 policy_id 必须是 {DRAFT_POLICY_IDS} 之一")
        elif status == POLICY_STATUS_APPROVED:
            if self.data.get("approved") is not True:
                problems.append("status=approved 时 approved 必须为 true")
            if policy_id != POLICY_ID:
                problems.append(f"已批准政策 policy_id 必须是 {POLICY_ID!r}")
            approval = self.data.get("approval") or {}
            for key in ("approved_by", "approved_at", "decision", "review_date", "basis"):
                if not approval.get(key):
                    problems.append(f"已批准政策缺少批准记录 approval.{key}")
            if approval.get("review_date") and str(approval["review_date"]) <= str(
                approval.get("approved_at", "")
            ):
                problems.append("approval.review_date 必须晚于 approved_at")

        required = (
            "discount_rate.risk_free", "discount_rate.equity_risk_premium",
            "discount_rate.company_specific_premium", "discount_rate.cost_of_equity",
            "discount_rate.cost_of_debt", "forecast.horizon_years", "forecast.payout_path",
            "terminal.growth_base", "terminal.growth_cap", "terminal.consistency",
            "terminal.reinvestment", "scenarios.base", "scenarios.pessimistic",
            "scenarios.optimistic", "quality.selection_thresholds", "quality.cash",
            "quality.minority_interest", "quality.financial_subsidiary", "grade.A", "grade.B",
            "grade.C", "conclusion.candidate_buy_point", "conclusion.avoid", "conclusion.wait",
            "conclusion.undetermined", "sensitivity.discount_rate_delta", "sensitivity.terminal_growth_delta",
        )
        if self.data.get("policy_id") in V1_1_RULE_POLICY_IDS:
            required = required + (
                "forecast.growth_cap", "forecast.steady_growth", "forecast.interpolation",
                "terminal.continuity_guardrail", "grade.dividend_coverage", "grade.missing_data",
            )
        for path in required:
            try:
                self.node(path)
            except PolicyError as exc:
                problems.append(str(exc))
        for path, node in _walk_parameters(self.data.get("parameters") or {}, "parameters"):
            if not any(node.get(key) for key in _BASIS_KEYS):
                problems.append(f"参数 {path} 缺少 basis/source：每个参数都要写来源或理由")
            if not _has_payload(node):
                problems.append(f"参数 {path} 只有依据说明、没有任何可执行取值")
        try:
            for grade in ("A", "B"):
                margin = self._number(f"grade.{grade}.margin_of_safety")
                if not 0.0 < margin < 1.0:
                    problems.append(f"grade.{grade}.margin_of_safety={margin} 不在 (0,1) 内")
            if self.value("forecast.horizon_years") != int(self.value("forecast.horizon_years")):
                problems.append("forecast.horizon_years 必须是整数")
            if self.data.get("policy_id") in V1_1_RULE_POLICY_IDS and not 0.0 < self.value("forecast.growth_cap") < 1.0:
                problems.append("forecast.growth_cap 不在 (0,1) 内")
            if not 0.0 <= self.value("terminal.growth_base") < 1.0:
                problems.append("terminal.growth_base 不在 [0,1) 内")
            if self.value("terminal.growth_cap") < self.value("terminal.growth_base"):
                problems.append("terminal.growth_cap 小于 growth_base：上限设置不成立")
            basis = self.cross_check_basis()
            if "cross_check_basis" in self.node("grade") and basis not in CROSS_CHECK_BASES:
                problems.append(f"grade.cross_check_basis={basis!r}，只允许 {CROSS_CHECK_BASES!r}")
        except PolicyError as exc:
            problems.append(str(exc))
        return problems


def _walk_parameters(node: Any, path: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """遍历参数树：含 basis/source 的叶子节点视为参数。"""
    if isinstance(node, dict):
        if any(key in node for key in _BASIS_KEYS):
            yield path, node
            return
        for key, child in node.items():
            if isinstance(child, dict):
                yield from _walk_parameters(child, f"{path}.{key}")
    elif isinstance(node, list):
        for index, child in enumerate(node):
            yield from _walk_parameters(child, f"{path}[{index}]")


def load_policy(path: str | Path) -> EquityPolicy:
    path = Path(path)
    if not path.exists():
        raise PolicyError(f"政策文件不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PolicyError(f"政策文件不是合法 JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyError(f"政策文件必须是 JSON 对象: {path}")
    policy = EquityPolicy(data=data, path=str(path))
    problems = policy.validate()
    if problems:
        raise PolicyError("政策文件校验失败：" + "；".join(problems))
    return policy


__all__ = [
    "EquityPolicy", "DRAFT_POLICY_IDS", "POLICY_ID", "POLICY_SCHEMA_VERSION", "POLICY_STATUSES",
    "POLICY_STATUS_APPROVED", "POLICY_STATUS_DRAFT", "SUPPORTED_POLICY_IDS", "SUPPORTED_SCHEMA_VERSIONS",
    "PolicyError", "load_policy"]

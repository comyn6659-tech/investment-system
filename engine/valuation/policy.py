"""个股政策（v2.0）的加载、校验与参数访问。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from engine.data.snapshot import stable_digest

POLICY_SCHEMA_VERSION = "equity-policy/2.0"
SUPPORTED_SCHEMA_VERSIONS = ("equity-policy/2.0",)
POLICY_ID = "equity-policy-v2.0"
SUPPORTED_POLICY_IDS = (POLICY_ID,)
POLICY_STATUS_APPROVED = "approved"
POLICY_STATUS_PENDING_REVIEW = "pending_review"
POLICY_STATUSES = (POLICY_STATUS_APPROVED, POLICY_STATUS_PENDING_REVIEW)
_POOL_KEYS = ("quality", "income", "outside")

_VALUE_KEYS = (
    "value", "rule", "values", "grid", "families", "required_evidence", "interest_bearing_debt",
    "rule", "growth_adjustment", "equity", "capex_intensity_max", "min_available_fiscal_years",
    "ocf_to_profit_min", "lookback_fiscal_years", "terminal_growth", "rating",
)
_BASIS_KEYS = ("basis", "source")
_META_KEYS = frozenset({"basis", "source", "note", "notes", "kind", "implementation_note", "usage", "display"})
_REQUIRED_PARAMETERS = (
    "discount_rate.risk_free", "discount_rate.equity_risk_premium",
    "discount_rate.company_specific_premium", "discount_rate.cost_of_equity",
    "discount_rate.cost_of_debt", "forecast.growth_cap", "forecast.growth_window",
    "forecast.tax_window", "forecast.tax_rate", "forecast.statutory_tax_rate",
    "forecast.tax_explicit_years", "forecast.rolling_12_months",
    "forecast.growth_start", "normalized.nopat",
    "competitive_advantage.years_by_pool", "competitive_advantage.roic_start_window",
    "competitive_advantage.growth_floor", "competitive_advantage.terminal_growth",
    "two_layer.profitability_value", "two_layer.growth_value",
    "two_layer.buy_line_growth_weight", "two_layer.growth_value_share",
    "two_layer.outside_optimistic", "critical",
    "competitive_advantage.roic_start",
    "quality.cash", "quality.leverage_guardrail",
    "grade.A", "grade.B", "grade.C", "grade.threshold_distance",
    "conclusion.candidate_buy_point", "conclusion.avoid", "conclusion.wait",
    "conclusion.undetermined", "sensitivity.discount_rate_delta",
    "sensitivity.competitive_years_delta", "reporting.dividend_warning",
)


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

    @property
    def approval_label(self) -> str:
        """卡片/报告上的批准状态：已批准或待独立审查（v2.0 待审查期间）。"""
        return "已批准" if self.status == POLICY_STATUS_APPROVED and self.approved else "待独立审查"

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
        """读取标量参数：叶子可以是 {"value": number}，也可以是裸数字。"""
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

    def basis(self, dotted: str) -> str:
        node = self.node(dotted)
        parts = [str(node[key]) for key in _BASIS_KEYS if node.get(key)]
        return "；".join(parts)

    def _approval_problems(self) -> list[str]:
        problems: list[str] = []
        if self.data.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
            problems.append(
                f"schema_version={self.data.get('schema_version')!r}，"
                f"期望 {SUPPORTED_SCHEMA_VERSIONS!r}"
            )
        if self.data.get("policy_id") not in SUPPORTED_POLICY_IDS:
            problems.append(f"policy_id={self.data.get('policy_id')!r}，期望 {SUPPORTED_POLICY_IDS!r}")
        if self.data.get("status") not in POLICY_STATUSES:
            problems.append(f"status={self.data.get('status')!r}：只允许 {POLICY_STATUSES!r}")
        approval = self.data.get("approval") or {}
        if self.data.get("status") == POLICY_STATUS_APPROVED:
            if self.data.get("approved") is not True:
                problems.append("status=approved 时 approved 必须为 true")
            for key in ("approved_by", "approved_at", "decision", "review_date", "basis"):
                if not approval.get(key):
                    problems.append(f"已批准政策缺少批准记录 approval.{key}")
            if approval.get("review_date") and str(approval["review_date"]) <= str(
                approval.get("approved_at", "")
            ):
                problems.append("approval.review_date 必须晚于 approved_at")
        elif self.data.get("status") == POLICY_STATUS_PENDING_REVIEW:
            if self.data.get("approved") is not False:
                problems.append("status=pending_review 时 approved 必须为 false")
            if not approval.get("status"):
                problems.append("待审查政策缺少 approval.status 说明")
        return problems

    def _parameter_problems(self) -> list[str]:
        problems: list[str] = []
        for path in _REQUIRED_PARAMETERS:
            try:
                self.node(path)
            except PolicyError as exc:
                problems.append(str(exc))
        for path, node in _walk_parameters(self.data.get("parameters") or {}, "parameters"):
            if not any(node.get(key) for key in _BASIS_KEYS):
                problems.append(f"参数 {path} 缺少 basis/source：每个参数都要写来源或理由")
            if not _has_payload(node):
                problems.append(f"参数 {path} 只有依据说明、没有任何可执行取值")
        return problems

    def _range_problems(self) -> list[str]:
        problems: list[str] = []
        try:
            if not 0.0 < self.value("two_layer.buy_line_growth_weight") < 1.0:
                problems.append("two_layer.buy_line_growth_weight 不在 (0,1) 内")
            if not 0.0 < self.value("critical.distance_threshold") < 0.5:
                problems.append("critical.distance_threshold 不在 (0,0.5) 内")
            if not 0.0 <= self.value("competitive_advantage.terminal_growth") < 1.0:
                problems.append("competitive_advantage.terminal_growth 不在 [0,1) 内")
            statutory = self.value("forecast.statutory_tax_rate")
            if not 0.0 < statutory < 1.0:
                problems.append("forecast.statutory_tax_rate 不在 (0,1) 内")
            explicit = self.value("forecast.tax_explicit_years")
            if explicit < 1 or explicit != int(explicit):
                problems.append("forecast.tax_explicit_years 必须是正整数")
            cash_share = self.value("quality.cash")
            if not 0.0 <= cash_share < 1.0:
                problems.append("quality.cash 不在 [0,1) 内")
            floor = self.value("competitive_advantage.growth_floor")
            cap = self.value("forecast.growth_cap")
            if not 0.0 <= floor < cap < 1.0:
                problems.append("增长上限与下限不成立：要求 0 ≤ growth_floor < growth_cap < 1")
            window = self.value("competitive_advantage.roic_start_window")
            if window < 1 or window != int(window):
                problems.append("competitive_advantage.roic_start_window 必须是正整数")
            for delta in ("sensitivity.discount_rate_delta", "sensitivity.competitive_years_delta"):
                if self.value(delta) <= 0:
                    problems.append(f"{delta} 必须为正")
            years = self.node("competitive_advantage.years_by_pool")
            for key in _POOL_KEYS:
                if int(years[key]) < 0 or float(years[key]) != int(years[key]):
                    problems.append(f"competitive_advantage.years_by_pool.{key} 必须是非负整数")
        except PolicyError as exc:
            problems.append(str(exc))
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"参数读取失败：{type(exc).__name__}: {exc}")
        return problems

    def validate(self) -> list[str]:
        problems = self._approval_problems()
        problems.extend(self._parameter_problems())
        problems.extend(self._range_problems())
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
    "EquityPolicy", "POLICY_ID", "POLICY_SCHEMA_VERSION", "POLICY_STATUSES",
    "POLICY_STATUS_APPROVED", "SUPPORTED_POLICY_IDS", "SUPPORTED_SCHEMA_VERSIONS",
    "PolicyError", "load_policy",
]

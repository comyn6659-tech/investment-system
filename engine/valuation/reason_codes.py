"""机器可检查的原因码；blocks_candidate=True 的原因码出现时不得输出正式候选。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReasonCode:
    code: str
    category: str
    description: str
    blocks_candidate: bool


_REGISTRY: dict[str, ReasonCode] = {}


def _register(code: str, category: str, description: str, blocks_candidate: bool = True) -> str:
    if code in _REGISTRY:  # pragma: no cover - 开发期保护
        raise RuntimeError(f"原因码重复注册: {code}")
    _REGISTRY[code] = ReasonCode(code, category, description, blocks_candidate)
    return code


STALE_PRICE = _register(
    "STALE_PRICE", "data",
    "价格日期距分析日超过政策允许的交易日数，不得用旧价格给正式结论")
STALE_FINANCIALS = _register(
    "STALE_FINANCIALS", "data",
    "已有更新的年报但快照未包含，不得用旧财务数据给正式结论")
MISSING_POLICY_FIELD = _register(
    "MISSING_POLICY_FIELD", "data",
    "快照缺少政策计算所需字段，不得给正式结论")
MISSING_BUSINESS_EVIDENCE = _register(
    "MISSING_BUSINESS_EVIDENCE", "data",
    "缺少结构化业务证据，无法判断模型适用性")
NORMALIZED_PROFIT_NONPOSITIVE = _register(
    "NORMALIZED_PROFIT_NONPOSITIVE", "model",
    "正常化经营利润不为正，两层价值不成立：本次不给三档价值与结论")
CYCLICAL_INDUSTRY_LIST_MATCH = _register(
    "CYCLICAL_INDUSTRY_LIST_MATCH", "model",
    "行业线索命中版本化周期行业清单（cyclical-industries-v1），按强周期企业处理")
MODEL_FAMILY_NOT_IMPLEMENTED = _register(
    "MODEL_FAMILY_NOT_IMPLEMENTED", "model",
    "该企业族首版未实现估值路线，已给出适用模型类别与本版不能处理的原因")
MODEL_NOT_APPLICABLE_TO_BANK = _register(
    "MODEL_NOT_APPLICABLE_TO_BANK", "model",
    "普通企业两层价值不适用于银行，银行走银行专用估值")
MODEL_CROSS_CHECK_ONLY = _register(
    "MODEL_CROSS_CHECK_ONLY", "model",
    "该模型在本标的上只作历史口径，不作主模型")
LEVERAGE_GUARDRAIL_EXCEEDED = _register(
    "LEVERAGE_GUARDRAIL_EXCEEDED", "model",
    "账面有息负债占比超过政策护栏，研究价值仅供参考，不给正式结论")
ROUTE_DEFAULTED_GENERIC = _register(
    "ROUTE_DEFAULTED_GENERIC", "model",
    "适用性规则没有选中、按机制默认路线试算：研究价值不用于结论")
FAR_VALUE_SHARE_GUARDRAIL = _register(
    "FAR_VALUE_SHARE_GUARDRAIL", "model",
    "五年以后的价值占企业价值达到政策上限：远期假设主导，研究价值不用于结论")
PESSIMISTIC_VALUE_NONPOSITIVE = _register(
    "PESSIMISTIC_VALUE_NONPOSITIVE", "model",
    "盈利能力价值（悲观档）非正，负价值不可解释：状态 partial、无法判断")
BASE_YEAR_ANOMALY = _register(
    "BASE_YEAR_ANOMALY", "data",
    "基期营业收入或归母净利润同比超过政策阈值，口径可能断裂：状态 partial、无法判断")
POLICY_GRADE_C = _register(
    "POLICY_GRADE_C", "model",
    "确定性等级 C：不满足正式结论条件，只展示研究价值")
POLICY_STATUS_PARTIAL = _register(
    "POLICY_STATUS_PARTIAL", "data",
    "政策结果部分完成（护栏或数据缺口），不形成正式结论")


def get(code: str) -> ReasonCode:
    try:
        return _REGISTRY[code]
    except KeyError as exc:  # pragma: no cover - 调用方不应传入未知码
        raise KeyError(f"未登记的原因码: {code}") from exc


def describe(code: str) -> str:
    item = _REGISTRY.get(code)
    return item.description if item else f"未登记的说明码: {code}"


__all__ = [
    "BASE_YEAR_ANOMALY", "CYCLICAL_INDUSTRY_LIST_MATCH", "FAR_VALUE_SHARE_GUARDRAIL",
    "LEVERAGE_GUARDRAIL_EXCEEDED", "MISSING_BUSINESS_EVIDENCE", "MISSING_POLICY_FIELD",
    "MODEL_CROSS_CHECK_ONLY", "MODEL_FAMILY_NOT_IMPLEMENTED", "MODEL_NOT_APPLICABLE_TO_BANK",
    "NORMALIZED_PROFIT_NONPOSITIVE", "PESSIMISTIC_VALUE_NONPOSITIVE", "POLICY_GRADE_C",
    "POLICY_STATUS_PARTIAL", "ROUTE_DEFAULTED_GENERIC", "ReasonCode", "STALE_FINANCIALS",
    "STALE_PRICE", "describe", "get",
]

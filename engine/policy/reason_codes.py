"""机器可检查的原因码。

每个原因码都要能被程序判断，不允许只存在于文案里；`blocks_candidate=True` 表示
只要该原因码出现，就不得输出正式 candidate。

大修第二批（batch10a）后只保留个股结论仍在用的原因码；指数画像、ETF 产品检查、
身份解析等旧流程已经删除，对应代码一并移除。未登记的代码在 `describe()` 里显式
说明「未登记」，不静默编造。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReasonCode:
    code: str
    category: str  # scope / model / data
    description: str
    blocks_candidate: bool


_REGISTRY: dict[str, ReasonCode] = {}


def _register(code: str, category: str, description: str, blocks_candidate: bool = True) -> str:
    if code in _REGISTRY:  # pragma: no cover - 开发期保护
        raise RuntimeError(f"原因码重复注册: {code}")
    _REGISTRY[code] = ReasonCode(code, category, description, blocks_candidate)
    return code


# --- 范围 -------------------------------------------------------------------
INDEX_NOT_IN_FIRST_BATCH = _register(
    "INDEX_NOT_IN_FIRST_BATCH",
    "scope",
    "宽基指数已识别，但不在首批三只样本内；恒生科技等已接入指数按各自数据能力单独处理",
)

# --- 数据新鲜度与缺失 -------------------------------------------------------
STALE_PRICE = _register(
    "STALE_PRICE",
    "data",
    "价格日期距分析日超过政策允许的交易日数，不得用旧价格给正式结论",
)
STALE_FINANCIALS = _register(
    "STALE_FINANCIALS",
    "data",
    "已有更新的年报但快照未包含，不得用旧财务数据给正式结论",
)
MISSING_POLICY_FIELD = _register(
    "MISSING_POLICY_FIELD",
    "data",
    "快照缺少政策计算所需字段，不得给正式结论",
)
MISSING_BUSINESS_EVIDENCE = _register(
    "MISSING_BUSINESS_EVIDENCE", "data", "缺少结构化业务证据，无法判断模型适用性"
)
BRIDGE_RECONCILIATION_GAP = _register(
    "BRIDGE_RECONCILIATION_GAP", "data", "FCFF 与经营现金流勾稽差额超出容差，存在未解释项"
)

# --- 适用性与模型 -----------------------------------------------------------
CYCLICAL_INDUSTRY_LIST_MATCH = _register(
    "CYCLICAL_INDUSTRY_LIST_MATCH",
    "model",
    "行业线索命中版本化周期行业清单（cyclical-industries-v1），按强周期企业处理",
)
MODEL_FAMILY_NOT_IMPLEMENTED = _register(
    "MODEL_FAMILY_NOT_IMPLEMENTED",
    "model",
    "该企业族首版未实现估值路线，已给出适用模型类别与本版不能处理的原因",
)
MODEL_NOT_APPLICABLE_TO_BANK = _register(
    "MODEL_NOT_APPLICABLE_TO_BANK", "model", "普通企业现金流/股息口径不适用于银行"
)
MODEL_CROSS_CHECK_ONLY = _register(
    "MODEL_CROSS_CHECK_ONLY", "model", "该模型在本标的上只作交叉检查，不作主模型"
)

# --- 估值护栏 ---------------------------------------------------------------
LEVERAGE_GUARDRAIL_EXCEEDED = _register(
    "LEVERAGE_GUARDRAIL_EXCEEDED",
    "model",
    "账面有息负债占比超过政策护栏，研究价值仅供参考，不给正式结论",
)
TERMINAL_GUARDRAIL_BY_DEFAULT = _register(
    "TERMINAL_GUARDRAIL_BY_DEFAULT",
    "model",
    "主模型按机制默认落入（*_by_default），不是适用性规则选中：研究价值不用于结论",
)
TERMINAL_GUARDRAIL_EXPLICIT_CASH = _register(
    "TERMINAL_GUARDRAIL_EXPLICIT_CASH",
    "model",
    "基准情景显式期 FCFF 合计非正，终值与显式期脱节：研究价值不用于结论",
)
TERMINAL_GUARDRAIL_TERMINAL_SHARE = _register(
    "TERMINAL_GUARDRAIL_TERMINAL_SHARE",
    "model",
    "基准情景终值占比达到政策上限：研究价值不用于结论",
)
PESSIMISTIC_VALUE_NONPOSITIVE = _register(
    "PESSIMISTIC_VALUE_NONPOSITIVE",
    "model",
    "悲观情景每股价值非正，负价值不可解释：状态 partial、无法判断",
)
BASE_YEAR_ANOMALY = _register(
    "BASE_YEAR_ANOMALY",
    "data",
    "基期营业收入或归母净利润同比超过政策阈值，口径可能断裂：状态 partial、无法判断",
)

# --- 结论 -------------------------------------------------------------------
POLICY_GRADE_C = _register(
    "POLICY_GRADE_C",
    "model",
    "确定性等级 C：不满足正式结论条件，只展示研究价值",
)
POLICY_STATUS_PARTIAL = _register(
    "POLICY_STATUS_PARTIAL",
    "data",
    "政策结果部分完成（勾稽、护栏或数据缺口），不形成正式结论",
)


def get(code: str) -> ReasonCode:
    try:
        return _REGISTRY[code]
    except KeyError as exc:  # pragma: no cover - 调用方不应传入未知码
        raise KeyError(f"未登记的原因码: {code}") from exc


def describe(code: str) -> str:
    item = _REGISTRY.get(code)
    return item.description if item else f"未登记的说明码: {code}"


__all__ = [
    "BASE_YEAR_ANOMALY",
    "BRIDGE_RECONCILIATION_GAP",
    "CYCLICAL_INDUSTRY_LIST_MATCH",
    "INDEX_NOT_IN_FIRST_BATCH",
    "LEVERAGE_GUARDRAIL_EXCEEDED",
    "MISSING_BUSINESS_EVIDENCE",
    "MISSING_POLICY_FIELD",
    "MODEL_CROSS_CHECK_ONLY",
    "MODEL_FAMILY_NOT_IMPLEMENTED",
    "MODEL_NOT_APPLICABLE_TO_BANK",
    "PESSIMISTIC_VALUE_NONPOSITIVE",
    "POLICY_GRADE_C",
    "POLICY_STATUS_PARTIAL",
    "ReasonCode",
    "STALE_FINANCIALS",
    "STALE_PRICE",
    "TERMINAL_GUARDRAIL_BY_DEFAULT",
    "TERMINAL_GUARDRAIL_EXPLICIT_CASH",
    "TERMINAL_GUARDRAIL_TERMINAL_SHARE",
    "describe",
    "get",
]

"""估值计算内核的错误类型。

内核只做数学，不读快照、不选模型、不渲染文本。任何不合法输入都在这里
以明确的错误码拒绝，绝不返回 NaN 或悄悄截断。
"""

from __future__ import annotations


class ValuationError(RuntimeError):
    """估值内核拒绝计算。`code` 用于把失败原因写进结果。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class PolicyModelError(RuntimeError):
    """政策模型拒绝计算：必须说明缺什么，不给数字。"""


# --- 数学边界 ---------------------------------------------------------------
RATE_NOT_FINITE = "RATE_NOT_FINITE"
CASH_FLOW_NOT_FINITE = "CASH_FLOW_NOT_FINITE"
RATE_OUT_OF_RANGE = "RATE_OUT_OF_RANGE"
EMPTY_CASH_FLOW_SERIES = "EMPTY_CASH_FLOW_SERIES"

# --- 桥接 -------------------------------------------------------------------
SHARE_COUNT_INVALID = "SHARE_COUNT_INVALID"
BRIDGE_ITEM_INVALID = "BRIDGE_ITEM_INVALID"

# --- 模型证据 ---------------------------------------------------------------
MODEL_INPUT_MISSING = "MODEL_INPUT_MISSING"

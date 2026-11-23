"""数值卫生：NaN / Infinity 不得进入正常计算与输出。

设计书 §5.2 明确要求。这里提供单点工具，所有数值字段都必须经过它。
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any


class NumericError(ValueError):
    """数值违反了契约（NaN / Infinity / 类型不符）。"""



def require_finite(value: Any, *, field: str) -> float:
    """校验并返回有限浮点数；否则抛出 NumericError。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise NumericError(f"{field} 必须是数值，收到 {type(value).__name__}: {value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise NumericError(f"{field} 不能是 NaN/Infinity: {value!r}")
    return float(value)



def optional_float(value: Any) -> float | None:
    """宽松取值：缺失、空串、`nan` 文本或非数值返回 None，其余返回 float。

    与 `require_finite` 不同，这里不做有限性校验：输入多是表格里的原始文本，
    只回答「能不能当数字用」，取值失败由调用方按缺失处理。
    """
    if value in (None, "", "nan"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def sanitize_for_json(value: Any) -> Any:
    """把结构里的 NaN/Inf 显式抛出，而不是让 json.dumps 写成 NaN 字面量。"""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise NumericError(f"输出中出现非有限数值: {value!r}")
        return value
    if isinstance(value, dict):
        return {k: sanitize_for_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_for_json(v) for v in value]
    return value

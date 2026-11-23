"""数值解析：把表格里的空值与字符串统一成 float，解析不了就返回 None。"""

from __future__ import annotations

from typing import Any


def to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = ["to_float"]

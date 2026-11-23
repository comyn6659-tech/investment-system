"""行情取数共用口径：来源地址、快照版本、校验样本与错误类型。"""

from __future__ import annotations

from datetime import datetime

SCHEMA_VERSION = "live-quotes/1"
QUOTE_URL = "https://qt.gtimg.cn/"
HISTORY_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
VALIDATION_CODES = ("600519", "000001", "601398")
VALIDATION_TOLERANCE = 0.01


class QuoteError(RuntimeError):
    """行情快照不可用（没有可用行、内容哈希不符、冲突）。"""


class QuoteBackfillError(QuoteError):
    """补缺快照不可用（核对失败、样本不足、拒绝覆盖）。"""


def stamp(now: datetime) -> str:
    """快照取数时间（秒级 ISO）。"""
    return now.isoformat(timespec="seconds")

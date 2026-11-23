"""年度重跑三池的进度输出：每行带 HH:MM:SS，结束时报告总用时。"""

from __future__ import annotations

from datetime import datetime


def progress(message: str) -> None:
    """打印一行带时刻的进度；年度重建的每个阶段都走这里。"""
    print(f"[{datetime.now():%H:%M:%S}] {message.lstrip()}", flush=True)


def duration_text(seconds: float) -> str:
    """把秒数写成「X 小时 Y 分 Z 秒」，供结束行报告总用时。"""
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分 {secs} 秒"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"

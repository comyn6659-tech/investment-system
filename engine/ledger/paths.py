"""账本路径：默认读仓库内账本，写可被测试环境变量重定向到临时目录。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_LEDGER_DIR = ROOT / "data" / "ledger"
LEDGER_DIR_ENV = "INVESTMENT_SYSTEM_LEDGER_DIR"


def ledger_dir() -> Path:
    raw = os.environ.get(LEDGER_DIR_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_LEDGER_DIR


def read_path(name: str, *, explicit: Path | None = None) -> Path:
    """显式路径优先，其次仓库内默认位置（不受测试环境变量影响）。"""
    return Path(explicit) if explicit is not None else DEFAULT_LEDGER_DIR / name


def write_path(name: str, *, explicit: Path | None = None) -> Path:
    """显式路径优先，其次测试环境变量目录，最后仓库默认位置。"""
    if explicit is not None:
        return Path(explicit)
    return ledger_dir() / name


def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def ledger_hashes(directory: Path | None = None) -> dict[str, str]:
    """目录下所有文件的 sha256；用于测试前后比对真实账本未被写入。"""
    base = Path(directory) if directory is not None else DEFAULT_LEDGER_DIR
    if not base.exists():
        return {}
    return {
        path.name: file_sha256(path)
        for path in sorted(base.iterdir())
        if path.is_file()
    }


__all__ = [
    "DEFAULT_LEDGER_DIR",
    "LEDGER_DIR_ENV",
    "ROOT",
    "file_sha256",
    "ledger_dir",
    "ledger_hashes",
    "read_path",
    "write_path",
]

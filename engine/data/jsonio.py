"""清单 JSON 的写入：先落同目录临时文件再替换，中途失败不会留下半个文件。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Mapping


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """原子写入 JSON：自动建目录，写完替换目标文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, prefix=path.name + "."
    ) as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        temporary = Path(handle.name)
    temporary.replace(path)


__all__ = ["write_json"]

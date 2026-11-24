"""每日更新定时任务（macOS launchd）的自检。

只读 `~/Library/LaunchAgents/<label>.plist`，核对其中的项目路径、解释器与模块入口是否仍是
当前项目：后台必须直接调 `.venv/bin/python -m engine.app.update_cli`，不能经 `./update`
或 `/bin/sh` 脚本（macOS 隐私保护会拦后台进程读「文稿」文件夹）。
不安装、不卸载、不改 plist。安装/卸载仍由 `scripts/` 下脚本人工执行。
"""

from __future__ import annotations

import os
import plistlib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
LABEL = "com.investment-system.forward-update"
MODULE_ARGUMENTS = ("-m", "engine.app.update_cli")
FIX_COMMAND = 'cd "{project}" && scripts/install-daily-update.sh'


def _absolute(path: str | Path) -> Path:
    """只做路径规范化，不跟随符号链接（.venv/bin/python 本身是符号链接）。"""
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def plist_path(home: Path | None = None) -> Path:
    return Path(home or Path.home()) / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def check_launchd(
    project: Path | None = None,
    *,
    plist: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """核对 plist 是否存在、其中路径是否指向当前项目。

    返回 `status`（ok/missing/invalid/mismatch）、`problems`（逐条中文说明）与 `fix`（修复命令）。
    """
    project = Path(project or ROOT).resolve()
    path = Path(plist) if plist is not None else plist_path(home)
    fix = FIX_COMMAND.format(project=project)
    result: dict[str, Any] = {
        "status": "ok",
        "plist": str(path),
        "project": str(project),
        "fix": fix,
        "problems": [],
    }
    if not path.exists():
        result["status"] = "missing"
        result["problems"].append(f"定时任务 plist 不存在：{path}")
        result["problems"].append(f"修复：{fix}")
        return result
    try:
        payload = plistlib.loads(path.read_bytes())
    except Exception as exc:  # noqa: BLE001 - 损坏的 plist 如实报错
        result["status"] = "invalid"
        result["problems"].append(f"定时任务 plist 无法解析：{path}（{type(exc).__name__}: {exc}）")
        result["problems"].append(f"修复：{fix}")
        return result

    problems: list[str] = []
    if str(payload.get("Label") or "") != LABEL:
        problems.append(f"plist Label 不是 {LABEL}：{payload.get('Label')!r}")

    arguments = [str(item) for item in payload.get("ProgramArguments") or []]
    expected_python = project / ".venv" / "bin" / "python"
    module_text = " ".join(MODULE_ARGUMENTS)
    program = arguments[0] if arguments else ""
    if not program:
        problems.append(f"plist 的 ProgramArguments 缺少更新程序：应为 {expected_python} {module_text}")
    else:
        if _absolute(program) != _absolute(expected_python):
            problems.append(
                f"plist 的更新程序不是本项目的 .venv/bin/python：{program}；"
                f"当前项目应为 {expected_python}（不能经 ./update 或 /bin/sh，"
                "macOS 后台会报 Operation not permitted）"
            )
        if tuple(arguments[1:]) != MODULE_ARGUMENTS:
            problems.append(
                f"plist 的更新程序参数应为 {module_text}：{' '.join(arguments[1:]) or '（空）'}"
            )

    working = str(payload.get("WorkingDirectory") or "")
    if not working:
        problems.append("plist 缺少 WorkingDirectory")
    elif _absolute(working) != _absolute(project):
        problems.append(f"plist 的 WorkingDirectory 指向旧路径：{working}；当前项目应为 {project}")

    for key in ("StandardOutPath", "StandardErrorPath"):
        value = str(payload.get(key) or "")
        if value and not Path(value).resolve().is_relative_to(project):
            problems.append(f"plist 的 {key} 不在当前项目内：{value}")

    if problems:
        result["status"] = "mismatch"
        result["problems"] = problems + [f"修复：{fix}"]
    return result


__all__ = ["FIX_COMMAND", "LABEL", "MODULE_ARGUMENTS", "check_launchd", "plist_path"]

"""安装向导：检测脚本沙箱所需解释器（Python / Node）。仅告警，不阻断安装。"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

INTERPRETER_NAMES = ("python", "node")


def resolve_interpreter(name: str) -> str | None:
    """返回可执行路径；python 用当前 Agent 进程解释器，node 查 PATH。"""
    key = (name or "").strip().lower()
    if key == "python":
        exe = sys.executable
        return exe if exe else None
    if key == "node":
        return shutil.which("node")
    return None


def _run_version(exe: str, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("解释器版本探测失败 %s: %s", exe, exc)
        return None
    text = (completed.stdout or completed.stderr or "").strip()
    return text.splitlines()[0].strip() if text else None


def probe_interpreter(name: str) -> dict:
    """探测单个解释器：{ok, name, path, version, error?}。"""
    key = (name or "").strip().lower()
    path = resolve_interpreter(key)
    if not path:
        return {
            "ok": False,
            "name": key,
            "path": None,
            "version": None,
            "error": f"未找到 {key} 可执行文件",
        }
    if key == "python":
        version = _run_version(path, "--version") or f"Python {sys.version.split()[0]}"
    else:
        version = _run_version(path, "--version")
    if not version:
        return {
            "ok": False,
            "name": key,
            "path": path,
            "version": None,
            "error": f"无法读取 {key} 版本（路径：{path}）",
        }
    return {"ok": True, "name": key, "path": str(Path(path)), "version": version}


def check_interpreters() -> dict:
    """安装向导用：始终 ok=True（不阻断）；ready 表示 python+node 齐全。"""
    python = probe_interpreter("python")
    node = probe_interpreter("node")
    warnings: list[str] = []
    if not python["ok"]:
        warnings.append(
            "未检测到可用的 Python：内置工具 builtin.script / builtin.skill_exec 的 .py 脚本将无法执行。"
            "请安装 Python 3 并确保服务以该解释器启动。"
        )
    if not node["ok"]:
        warnings.append(
            "未检测到 Node.js：内置工具 builtin.script / builtin.skill_exec 的 .js 脚本将无法执行。"
            "请安装 Node.js 并加入 PATH 后重启服务。"
        )
    return {
        "ok": True,
        "ready": bool(python["ok"] and node["ok"]),
        "python": python,
        "node": node,
        "warnings": warnings,
        "hint": (
            "脚本沙箱依赖本机 Python 与 Node.js；缺失时仍可完成安装，"
            "对应语言的脚本工具调用会失败，安装解释器并重启服务后即可使用。"
        ),
    }

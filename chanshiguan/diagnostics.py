"""环境自检与"单进程约束"静态检查。"""

from __future__ import annotations

import ast
import os
import sys
from typing import Any

from .config import Config
from .winutil import is_admin, windows_dir

# 任何一处命中都视为违反"铲屎官不派生任何子进程"的硬约束
FORBIDDEN_MODULES = {"subprocess", "multiprocessing", "pty"}

FORBIDDEN_CALLS = {
    "os.system",
    "os.popen",
    "subprocess.Popen",
    "subprocess.run",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
    "psutil.Popen",
}

FORBIDDEN_PREFIXES = ("os.spawn", "os.exec", "os.posix_spawn", "os.fork")


def package_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return ".".join(reversed(parts))


def _scan_file(path: str) -> list[str]:
    findings: list[str] = []
    with open(path, "r", encoding="utf-8") as fp:
        source = fp.read()
    tree = ast.parse(source, filename=path)
    label = os.path.basename(path)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in FORBIDDEN_MODULES:
                    findings.append(f"{label}:{node.lineno} import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module in FORBIDDEN_MODULES:
                findings.append(f"{label}:{node.lineno} from {node.module} import ...")
        elif isinstance(node, ast.Call):
            name = _dotted_name(node.func)
            if name in FORBIDDEN_CALLS or name.startswith(FORBIDDEN_PREFIXES):
                findings.append(f"{label}:{node.lineno} 调用 {name}()")
    return findings


def check_single_process_constraint() -> tuple[bool, list[str]]:
    """用 AST 扫描包内源码，确认没有创建子进程的调用。"""
    findings: list[str] = []
    root = package_dir()
    for name in sorted(os.listdir(root)):
        if not name.endswith(".py"):
            continue
        findings.extend(_scan_file(os.path.join(root, name)))
    return (not findings, findings)


def check_writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_probe")
        with open(probe, "w", encoding="utf-8") as fp:
            fp.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def collect(cfg: Config, config_path: str, data_dir: str) -> dict[str, Any]:
    single_ok, findings = check_single_process_constraint()
    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "admin": is_admin(),
        "psutil": _psutil_version(),
        "data_dir": data_dir,
        "data_writable": check_writable(data_dir),
        "config_path": config_path,
        "config_exists": os.path.exists(config_path),
        "scope": list(cfg.scope_paths),
        "require_admin": cfg.require_admin,
        "single_process_ok": single_ok,
        "single_process_findings": findings,
        "windows_dir": windows_dir(),
        "app_children": len(cfg.app_children),
        "manual_rules": len(cfg.manual_rules),
        "global_exclusions": len(cfg.global_exclusions),
        "idle_trim_seconds": cfg.idle_trim_seconds,
        "memory_autotrim_minutes": getattr(cfg, "memory_autotrim_minutes", 0),
    }


def _psutil_version() -> str:
    try:
        import psutil

        return psutil.__version__
    except Exception:  # pragma: no cover
        return "缺失"


def format_report(info: dict[str, Any]) -> str:
    lines = [
        "铲屎官 环境自检",
        "=" * 46,
        f"Python 解释器   : {info['python']}",
        f"解释器路径      : {info['executable']}",
        f"psutil          : {info['psutil']}",
        f"管理员权限      : {'是' if info['admin'] else '否'}",
        f"强制管理员      : {'开启' if info['require_admin'] else '关闭'}",
        f"数据目录        : {info['data_dir']}（可写：{'是' if info['data_writable'] else '否'}）",
        f"配置文件        : {info['config_path']}（存在：{'是' if info['config_exists'] else '否'}）",
        f"监护范围        : {'全系统' if not info['scope'] else '；'.join(info['scope'])}",
        f"手动关联规则    : {info['manual_rules']} 条",
        f"应用子进程规则  : {info['app_children']} 条",
        f"全局排除        : {info['global_exclusions']} 项",
        f"空闲内存回收    : "
        + (f"每 {info['idle_trim_seconds']} 秒（托盘静默时）" if info["idle_trim_seconds"] else "关闭"),
        f"自动腾内存      : "
        + (
            f"每 {info['memory_autotrim_minutes']} 分钟"
            if info.get("memory_autotrim_minutes")
            else "关闭（资源页手动点「腾内存」）"
        ),
        f"单进程约束      : {'通过' if info['single_process_ok'] else '不通过'}",
    ]
    if info["single_process_findings"]:
        lines.append("  违规位置：")
        lines.extend(f"    - {item}" for item in info["single_process_findings"])
    lines.append("=" * 46)
    if info["require_admin"] and not info["admin"]:
        lines.append(
            "提示：当前不是管理员权限。默认策略下监护会被拒绝启动，"
            "可使用 --allow-non-admin 显式降级（日志记录为 degraded）。"
        )
    return "\n".join(lines)
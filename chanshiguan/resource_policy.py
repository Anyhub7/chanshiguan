"""资源管控规则的纯函数层：匹配、换算、阈值判断。

不调用任何系统 API，方便单元测试与界面复用（界面预览"这条规则会限成什么样"）。
"""

from __future__ import annotations

import os

from .config import ResourceRule
from .winutil import glob_match

# Job Object 的 CPU 速率单位是万分之一（100% -> 10000）
CPU_RATE_FULL = 10000
MIN_CPU_PERCENT = 1.0
MAX_CPU_PERCENT = 100.0

DUTY_LABELS = {"off": "不冻结", "gpu": "GPU 超限时冻结", "net": "连接超限时冻结"}


def clamp_cpu(value: float) -> float:
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return 0.0
    if percent <= 0:
        return 0.0
    return max(MIN_CPU_PERCENT, min(MAX_CPU_PERCENT, round(percent, 1)))


def clamp_mem_mb(value: int) -> int:
    try:
        mb = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(1_048_576, mb))  # 1 TB 天花板，防手滑写成天文数字


def cpu_rate(percent: float) -> int:
    """整机百分比 -> Job Object 的 CpuRate（万分之一）。"""
    percent = clamp_cpu(percent)
    if percent <= 0:
        return 0
    return int(round(percent * CPU_RATE_FULL / 100.0))


def mem_bytes(mb: int) -> int:
    return clamp_mem_mb(mb) * 1024 * 1024


def limits(rule: ResourceRule | None) -> tuple[int, int]:
    """返回 (cpu_rate, mem_bytes)，0 表示该项不限。"""
    if rule is None or not rule.enabled:
        return (0, 0)
    return (cpu_rate(rule.cpu_percent), mem_bytes(rule.mem_mb))


def _path_anchored(rule_path: str, exe: str) -> bool:
    """进程是否落在规则定锚的路径下（文件全路径或目录均可）。"""
    anchor = os.path.normcase(rule_path.strip().rstrip("\\/"))
    target = os.path.normcase(exe.strip())
    if not anchor or not target:
        return False
    if target == anchor:
        return True
    return target.startswith(anchor + os.sep)


def match_rule(
    rules: list[ResourceRule], name: str, exe: str = ""
) -> ResourceRule | None:
    """按顺序首条命中：进程名、入口文件名、入口全路径任一命中即可。

    解释型程序的进程名是 python.exe，但入口是脚本文件，所以入口文件名也要比，
    否则用户按脚本名写的规则永远命中不了。

    规则带 ``path`` 定锚时，还要求进程确实落在那条路径/目录下：同名不同源的
    进程（各家都叫 updater.exe）不会互相串，重启后也不会"限制跑到别的进程"。
    """
    name = (name or "").strip().lower()
    exe = (exe or "").strip().lower()
    base = os.path.basename(exe) if exe else ""
    best: ResourceRule | None = None
    best_len = -1
    for rule in rules:
        if not rule.enabled or not rule.app:
            continue
        pattern = rule.app.strip().lower()
        hit = False
        for candidate in (name, base, exe):
            if candidate and glob_match(candidate, pattern):
                hit = True
                break
        if not hit:
            continue
        if rule.path:
            if not _path_anchored(rule.path, exe):
                continue
            anchor_len = len(rule.path.strip())
        else:
            anchor_len = 0
        # 同名多条规则时，钉了路径且更具体的那条优先；泛规则只在没有定锚命中时兜底。
        # 否则后保存的"只限这个目录、不允许放开"会被老的无路径规则一直压着，看起来没生效。
        if anchor_len > best_len:
            best = rule
            best_len = anchor_len
    return best


def describe(rule: ResourceRule | None) -> str:
    """一行说明这条规则到底做了什么。"""
    if rule is None or not rule.enabled:
        return "仅监测"
    parts: list[str] = []
    cpu = clamp_cpu(rule.cpu_percent)
    if cpu:
        parts.append(f"CPU≤{cpu:g}%")
    if rule.mem_mb:
        parts.append(f"整组内存≤{clamp_mem_mb(rule.mem_mb)}MB")
        if not getattr(rule, "relax_ok", True):
            parts.append("始终压住")
    if rule.background:
        parts.append("后台优先")
    if rule.gpu_warn_percent:
        parts.append(f"GPU>{rule.gpu_warn_percent:g}%告警")
    if rule.net_warn_conns:
        parts.append(f"连接>{rule.net_warn_conns}告警")
    if rule.duty_when != "off":
        parts.append(f"{DUTY_LABELS.get(rule.duty_when, rule.duty_when)}(实验)")
    if getattr(rule, "block_run", False):
        parts.append("禁止运行")
    return " · ".join(parts) if parts else "仅监测"


def describe_compact(rule: ResourceRule | None) -> str:
    """列表单元格用的短说明：只保留主限制，完整规则仍在编辑器里。

    与 ``describe`` 分开是为了避免"已放开全部限制；紧张时恢复：…"这类长前缀
    被列宽裁剪后只剩后半句，造成同一行显示与实际规则不一致。
    """
    if rule is None or not rule.enabled:
        return "仅监测"
    parts: list[str] = []
    cpu = clamp_cpu(rule.cpu_percent)
    if cpu:
        parts.append(f"CPU≤{cpu:g}%")
    if rule.mem_mb:
        parts.append(f"内存≤{clamp_mem_mb(rule.mem_mb)}M")
    if rule.background:
        parts.append("后台")
    if rule.gpu_warn_percent:
        parts.append(f"GPU>{rule.gpu_warn_percent:g}%")
    if rule.net_warn_conns:
        parts.append(f"连接>{rule.net_warn_conns}")
    if rule.duty_when != "off":
        parts.append(DUTY_LABELS.get(rule.duty_when, rule.duty_when))
    if getattr(rule, "block_run", False):
        parts.append("禁止运行")
    return "·".join(parts) if parts else "仅监测"


def needs_gpu(rule: ResourceRule | None) -> bool:
    if rule is None or not rule.enabled:
        return False
    return bool(rule.gpu_warn_percent) or rule.duty_when == "gpu"


def needs_net(rule: ResourceRule | None) -> bool:
    if rule is None or not rule.enabled:
        return False
    return bool(rule.net_warn_conns) or rule.duty_when == "net"


def over_threshold(value: float, threshold: float) -> bool:
    return threshold > 0 and value > threshold


def duty_timing(rule: ResourceRule | None) -> tuple[int, int]:
    """返回 (run_ms, period_ms)，已做过安全收敛。"""
    if rule is None:
        return (0, 0)
    period = max(100, min(5000, int(rule.duty_period_ms or 400)))
    run = max(60, min(period - 20, int(rule.duty_run_ms or 120)))
    return (run, period)

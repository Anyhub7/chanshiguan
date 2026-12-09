"""内存回收：工作集瘦身 + 待机列表清空。

两个动作都在"借物理内存给用户手动跑的程序"这个目标下才有意义：

* ``EmptyWorkingSet``：把进程里"物理页框"退回系统，虚拟内存与数据都不动，
  之后访问按需软缺页回来（微秒级）。用来收拾后台常驻、长期不用的程序。
* ``NtSetSystemInformation(MemoryPurgeStandbyList)``：把 Standby 缓存转成可用
  内存。Windows 内存吃紧时自己也会回收，但主动清一次能立刻多出几百 MB。

刻意不碰：系统进程、Windows 目录、有可见窗口（用户正在用）、以及调用方传入
的豁免名单。宁可少回收，也不让前台程序卡一下。
"""

from __future__ import annotations

import os
import time
from fnmatch import fnmatch
from typing import Callable, Iterable

import psutil

from .resources import PROTECTED_NAMES
from .winutil import (
    basic_processes,
    flush_modified_list,
    is_in_windows_dir,
    process_working_set,
    purge_standby_list,
    read_process,
    trim_working_set,
    visible_window_pids,
)

#: 工作集低于这个量级的进程，回收收益小于一次扫描的开销，直接跳过
MIN_TRIM_MB = 24


def available_mb() -> float:
    try:
        return psutil.virtual_memory().available / 1048576.0
    except Exception:  # pragma: no cover
        return 0.0


def _scan(
    skip_pids: Iterable[int] = (),
    include_windowed: bool = False,
    min_mb: int = MIN_TRIM_MB,
    exclude_names: Iterable[str] = (),
) -> list[tuple[int, int, str]]:
    """单次快照挑人：返回 [(工作集字节, pid, 名字)]，按工作集从大到小。

    走 Win32 批量接口而不是 psutil.process_iter，整机 300 个进程约 0.3 秒；
    只对通过初筛的进程才去读映像路径，省掉大部分句柄操作。
    """
    skip = {int(p) for p in skip_pids}
    self_pid = os.getpid()
    patterns = [str(p).strip().lower() for p in exclude_names if str(p).strip()]
    try:
        windowed = set() if include_windowed else visible_window_pids()
    except Exception:  # pragma: no cover
        windowed = set()
    result: list[tuple[int, int, str]] = []
    for pid, (ppid, name) in basic_processes().items():
        if pid <= 4 or pid == self_pid or pid in skip or pid in windowed:
            continue
        low = name.lower()
        if low in PROTECTED_NAMES or any(fnmatch(low, pat) for pat in patterns):
            continue
        info = read_process(pid, ppid, name)
        if info.exe and is_in_windows_dir(info.exe):
            continue
        rss = process_working_set(pid)
        if rss // 1048576 < min_mb:
            continue
        result.append((rss, pid, name))
    result.sort(reverse=True)
    return result


def candidates(
    skip_pids: Iterable[int] = (),
    include_windowed: bool = False,
    min_mb: int = MIN_TRIM_MB,
    exclude_names: Iterable[str] = (),
) -> list[tuple[int, str, int]]:
    """挑出"可以安全回收工作集"的进程：返回 (pid, 名字, 工作集MB)。"""
    return [
        (pid, name, rss // 1048576)
        for rss, pid, name in _scan(skip_pids, include_windowed, min_mb, exclude_names)
    ]


def reclaim(
    skip_pids: Iterable[int] = (),
    purge: bool = True,
    include_windowed: bool = False,
    min_mb: int = MIN_TRIM_MB,
    limit: int = 80,
    exclude_names: Iterable[str] = (),
    on_step: Callable[[str], None] | None = None,
) -> dict:
    """执行一次内存回收，返回可读的统计。

    单趟遍历：枚举、判定、回收在同一次 process_iter 里完成，不再二次查询，
    整机 200+ 进程大约 1~2 秒；``limit`` 只压工作集最大的前若干个，避免为了
    几 MB 反复折腾所有进程。

    ``purge`` 需要管理员权限；失败时不影响工作集回收的结果，只是少拿一块。
    """
    started = time.time()
    before = available_mb()
    picked = _scan(skip_pids, include_windowed, min_mb, exclude_names)[:limit]

    trimmed = 0
    failed = 0
    for _rss_before, pid, name in picked:
        if not trim_working_set(pid):
            failed += 1
            continue
        trimmed += 1
        if on_step is not None:
            on_step(name)
    trimmed_mb = 0  # 收益由"可用内存增量"统一体现，避免逐进程二次查询拖慢整趟

    if purge:
        flush_modified_list()
        standby_ok, standby_msg = purge_standby_list()
    else:
        standby_ok, standby_msg = False, "未执行"

    after = available_mb()
    return {
        "before_mb": round(before),
        "after_mb": round(after),
        "gain_mb": round(max(0.0, after - before)),
        "trimmed": trimmed,
        "trimmed_mb": trimmed_mb,
        "failed": failed,
        "standby_ok": standby_ok,
        "standby_msg": standby_msg,
        "elapsed_ms": int((time.time() - started) * 1000),
    }


def describe(stats: dict) -> str:
    parts = [
        f"腾出 {stats['gain_mb']}MB（可用 {stats['before_mb']}→{stats['after_mb']}MB）",
        f"收回 {stats['trimmed']} 个进程的工作集",
    ]
    if stats["standby_ok"]:
        parts.append("待机缓存已清空")
    elif stats["standby_msg"] != "未执行":
        parts.append(f"待机缓存未清：{stats['standby_msg']}")
    return " · ".join(parts)

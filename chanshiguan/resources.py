"""资源管控内核：Job Object 硬限、EcoQoS 软降、指标采样、占空比冻结。

三条硬约束（与项目底座一致）：
1. 只在线程里干活，绝不为管控派生任何子进程；
2. 只消费调用方给的进程组，不参与归属判定，也不触发终止；
3. 所有约束都可撤销：组关闭或模块停用时把改过的东西恢复原样。

能力边界（本机实测，详见 docs/资源管控方案.md）：
- CPU / 内存：Job Object 硬限，对已在运行的进程也生效；
- 磁盘 / GPU / 网络：Windows 用户态没有按进程配额，只能降调度权重并监测；
- ``PROCESS_MODE_BACKGROUND_BEGIN`` 在 Win11 上返回 ERROR_INVALID_PARAMETER，
  因此后台降级走 EcoQoS + BELOW_NORMAL，不用它。
"""

from __future__ import annotations

import ctypes
import os
import re
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field

import psutil

from . import resource_policy as policy
from .config import Config, ResourceRule
from .winutil import is_admin, is_in_windows_dir

# ---------------------------------------------------------------- Win32 常量

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_SET_INFORMATION = 0x0200
PROCESS_SUSPEND_RESUME = 0x0800

JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200

JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4

JobObjectExtendedLimitInformation = 9
JobObjectCpuRateControlInformation = 15

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020

ProcessPowerThrottling = 4
POWER_THROTTLING_EXECUTION_SPEED = 0x1

PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2
GPU_COUNTER = r"\GPU Engine(*)\Utilization Percentage"


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ctypes.Structure):
    """8 字节：DWORD ControlFlags + union{DWORD CpuRate}。

    写成 5 个 DWORD（20 字节）会让 SetInformationJobObject 返回
    ERROR_BAD_LENGTH(24)——这是本项目踩过的坑，别再改回去。
    """

    _fields_ = [
        ("ControlFlags", wintypes.DWORD),
        ("CpuRate", wintypes.DWORD),
    ]


class _POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.DWORD),
        ("ControlMask", wintypes.DWORD),
        ("StateMask", wintypes.DWORD),
    ]


class _PDH_COUNTER_VALUE(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class _PDH_COUNTER_VALUE_ITEM(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _PDH_COUNTER_VALUE)]


try:  # pragma: no cover - 非 Windows 环境下整块降级
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _pdh = ctypes.WinDLL("pdh")
except (AttributeError, OSError):  # pragma: no cover
    _kernel32 = _ntdll = _pdh = None

if _kernel32 is not None:  # pragma: no cover - 原型声明，避免 HANDLE 被截断成 32 位
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.SetPriorityClass.restype = wintypes.BOOL
    _kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL
    _kernel32.SetProcessWorkingSetSize.argtypes = [
        wintypes.HANDLE,
        ctypes.c_size_t,
        ctypes.c_size_t,
    ]
    _kernel32.SetProcessWorkingSetSizeEx.restype = wintypes.BOOL
    _kernel32.SetProcessWorkingSetSizeEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_size_t,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    _kernel32.GetProcessWorkingSetSizeEx.restype = wintypes.BOOL
    _kernel32.GetProcessWorkingSetSizeEx.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.SetProcessInformation.restype = wintypes.BOOL
    _kernel32.SetProcessInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.GetProcessInformation.restype = wintypes.BOOL
    _kernel32.GetProcessInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    # PDH 返回 PDH_STATUS(按无符号处理)，用 c_long 会被当成负数，导致
    # "缓冲区不足"的 0x800007D2 判不出来。
    _pdh.PdhOpenQueryW.restype = ctypes.c_uint32
    _pdh.PdhAddEnglishCounterW.restype = ctypes.c_uint32
    _pdh.PdhCollectQueryData.restype = ctypes.c_uint32
    _pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_uint32

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED = 0x1000
#: 进程级工作集配额：超过上限由系统强制换出（SetProcessWorkingSetSizeEx 的 flags）
#: 进程级工作集配额。注意这两个值很容易记反：ENABLE=0x4，DISABLE=0x8。
#: 之前写成 MAX_ENABLE=0x8，实际是"允许超过上限"，配额从未真正生效。
QUOTA_LIMITS_HARDWS_MAX_ENABLE = 0x00000004
QUOTA_LIMITS_HARDWS_MAX_DISABLE = 0x00000008
QUOTA_LIMITS_HARDWS_MIN_DISABLE = 0x00000002

_PID_RE = re.compile(r"pid_(\d+)_")


def _last_error() -> int:
    try:
        return ctypes.get_last_error()
    except Exception:  # pragma: no cover
        return 0


# ---------------------------------------------------------------- Job Object


class JobControl:
    """一个进程组对应的 Job 对象：CPU 硬限 + 整组内存上限。"""

    def __init__(self) -> None:
        if _kernel32 is None:
            raise OSError("Job Object 不可用")
        self.handle = _kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(f"CreateJobObject 失败：{_last_error()}")

    def apply(self, cpu_rate_value: int, mem_total_bytes: int) -> tuple[bool, str]:
        """设置限制。只写非零项——撤销靠关闭 Job 句柄完成。

        传 0 给 SetInformationJobObject 的 CPU 速率控制会返回
        ERROR_INVALID_PARAMETER(87)，所以这里不做"写零撤销"。
        """
        problems: list[str] = []
        if cpu_rate_value > 0 and not self.set_cpu(cpu_rate_value):
            problems.append(f"cpu:{_last_error()}")
        if mem_total_bytes > 0 and not self.set_memory(mem_total_bytes):
            problems.append(f"mem:{_last_error()}")
        return (not problems, ",".join(problems))

    def set_cpu(self, rate: int) -> bool:
        flags = 0
        if rate > 0:
            flags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
        info = _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ControlFlags=flags, CpuRate=max(0, rate))
        return bool(
            _kernel32.SetInformationJobObject(
                self.handle,
                JobObjectCpuRateControlInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        )

    def set_memory(self, total_bytes: int) -> bool:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        if total_bytes > 0:
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = total_bytes
        return bool(
            _kernel32.SetInformationJobObject(
                self.handle,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        )

    def assign(self, pid: int) -> tuple[bool, int]:
        """把进程放进 Job。返回 (是否成功, 错误码)。"""
        handle = _kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not handle:
            return (False, _last_error())
        try:
            ok = bool(_kernel32.AssignProcessToJobObject(self.handle, handle))
            return (ok, 0 if ok else _last_error())
        finally:
            _kernel32.CloseHandle(handle)

    def close(self) -> None:
        if self.handle:
            try:
                _kernel32.CloseHandle(self.handle)
            except Exception:  # pragma: no cover
                pass
            self.handle = None


def set_working_set_hard_max(pid: int, mb: int) -> tuple[bool, int]:
    """给单个进程设"工作集硬上限"：物理内存超过这个数，系统就强制换出。

    Job 的内存上限管的是**提交内存**（commit），任务管理器那列"内存"是**专用工作
    集**（RSS）。两者不是一个口径，所以只设 Job 时，RSS 仍可能短时冲破上限。
    把任务管理器看到的那一列也钉死，用户才不会觉得"限制了还在涨"。

    这是进程级配额（QUOTA_LIMITS_HARDWS_MAX_ENABLE），对同用户的进程不需要提权；
    代价是超限后频繁软缺页，对长期闲置的小程序容器可忽略，对正在前台干重活的
    进程会明显变慢——因此只在用户确实设了内存上限时使用。
    """
    if _kernel32 is None:
        return (False, 87)
    handle = _kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED, False, int(pid))
    if not handle:
        return (False, _last_error())
    try:
        cap = max(1, int(mb)) * 1024 * 1024
        # 最小值必须严格小于最大值，否则内核直接返回 INVALID_PARAMETER。
        # 原来的 8MB 下限在 1MB 上限时是 8MB > 1MB，等于白设。
        floor = max(64 * 1024, cap // 4)
        if floor >= cap:
            floor = max(64 * 1024, cap // 2)
        ok = bool(_kernel32.SetProcessWorkingSetSizeEx(handle, floor, cap, QUOTA_LIMITS_HARDWS_MAX_ENABLE))
        return (ok, 0 if ok else _last_error())
    except Exception:  # pragma: no cover
        return (False, 87)
    finally:
        _kernel32.CloseHandle(handle)


def clear_working_set_limit(pid: int) -> bool:
    """解除工作集上限（进程退出前/撤限时用），返回是否确认撤掉。

    注意：不能传 (0, 0, 0)。工作集尺寸必须是有效值，传 0 会被内核以
    ERROR_INVALID_PARAMETER 拒掉，配额其实还钉着——表现就是"内存宽裕了
    但仍被压着，只能重启进程才好"。正确做法是把 MAX 配额显式 DISABLE。
    """
    if _kernel32 is None:
        return False
    # GetProcessWorkingSetSizeEx 要求 QUERY_INFORMATION；只给 LIMITED 时部分
    # 进程会读取失败，旧代码随即静默返回，配额就永远撤不掉。
    handle = _kernel32.OpenProcess(
        PROCESS_SET_QUOTA | PROCESS_QUERY_INFORMATION, False, int(pid)
    )
    if not handle:
        # 部分受保护/低权限进程只给 LIMITED；GET 可能失败，但兜底的 SET 仍能撤 MAX。
        handle = _kernel32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED, False, int(pid)
        )
    if not handle:
        return False
    try:
        # 尺寸参数不能是 0（内核会拒），先取当前值，再把 MAX 配额显式关掉。
        # 只改 flags 不动尺寸，min/max 保持合法，配额才会真正撤下来。
        minimum = ctypes.c_size_t()
        maximum = ctypes.c_size_t()
        flags = wintypes.DWORD()
        if _kernel32.GetProcessWorkingSetSizeEx(
            handle, ctypes.byref(minimum), ctypes.byref(maximum), ctypes.byref(flags)
        ):
            ok = bool(
                _kernel32.SetProcessWorkingSetSizeEx(
                    handle,
                    minimum.value,
                    maximum.value,
                    QUOTA_LIMITS_HARDWS_MIN_DISABLE
                    | QUOTA_LIMITS_HARDWS_MAX_DISABLE,
                )
            )
            if ok:
                return True
        # 兜底：即使旧尺寸读不到，也用合法的最小/最大边界显式关闭 MIN/MAX 配额。
        low = max(64 * 1024, minimum.value or 0)
        high = max(low * 4, maximum.value or 0, 256 * 1024 * 1024)
        return bool(
            _kernel32.SetProcessWorkingSetSizeEx(
                handle,
                low,
                high,
                QUOTA_LIMITS_HARDWS_MIN_DISABLE | QUOTA_LIMITS_HARDWS_MAX_DISABLE,
            )
        )
    except Exception:  # pragma: no cover
        return False
    finally:
        _kernel32.CloseHandle(handle)


def set_background(pid: int) -> bool:
    """EcoQoS + BELOW_NORMAL：降 CPU/磁盘/GPU 调度权重，不冻结、不卡界面。"""
    if _kernel32 is None:
        return False
    handle = _kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        _kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        state = _POWER_THROTTLING_STATE(
            Version=1,
            ControlMask=POWER_THROTTLING_EXECUTION_SPEED,
            StateMask=POWER_THROTTLING_EXECUTION_SPEED,
        )
        ok = _kernel32.SetProcessInformation(
            handle, ProcessPowerThrottling, ctypes.byref(state), ctypes.sizeof(state)
        )
        return bool(ok)
    except Exception:  # pragma: no cover
        return False
    finally:
        _kernel32.CloseHandle(handle)


def clear_background(pid: int) -> None:
    """恢复普通优先级——只对我们改过的组调用。"""
    if _kernel32 is None:
        return
    handle = _kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, int(pid))
    if not handle:
        return
    try:
        _kernel32.SetPriorityClass(handle, NORMAL_PRIORITY_CLASS)
        state = _POWER_THROTTLING_STATE(
            Version=1,
            ControlMask=POWER_THROTTLING_EXECUTION_SPEED,
            StateMask=0,
        )
        _kernel32.SetProcessInformation(
            handle, ProcessPowerThrottling, ctypes.byref(state), ctypes.sizeof(state)
        )
    except Exception:  # pragma: no cover
        pass
    finally:
        _kernel32.CloseHandle(handle)


def trim_working_set(pid: int) -> bool:
    """回收工作集：把闲置页换出到页文件，任务管理器里的"内存"会立刻下降。

    Job 的内存硬限只能挡住"继续增长"，没法让已经占上去的内存自己变小；
    真正让读数掉下来的是这一步。频繁调用会引发缺页重读，所以由调用方限频。
    """
    if _kernel32 is None:
        return False
    handle = _kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED | PROCESS_SET_QUOTA, False, int(pid)
    )
    if not handle:
        return False
    try:
        return bool(
            _kernel32.SetProcessWorkingSetSize(
                handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1)
            )
        )
    finally:
        _kernel32.CloseHandle(handle)


def read_power_throttling(pid: int) -> int:
    """读回 EcoQoS 状态（验收用）：0 关、1 开、-1 读不到。"""
    if _kernel32 is None:
        return -1
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED | PROCESS_SET_INFORMATION, False, int(pid))
    if not handle:
        return -1
    try:
        state = _POWER_THROTTLING_STATE()
        state.Version = 1  # 不写版本号 GetProcessInformation 会返回 ERROR_INVALID_PARAMETER(87)
        size = ctypes.sizeof(state)
        ok = _kernel32.GetProcessInformation(
            handle, ProcessPowerThrottling, ctypes.byref(state), size
        )
        if not ok:
            return -1
        return 1 if state.StateMask & POWER_THROTTLING_EXECUTION_SPEED else 0
    finally:
        _kernel32.CloseHandle(handle)


def _open_suspend(pid: int):
    if _kernel32 is None:
        return None
    return _kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid)) or None


def _suspend(handle) -> None:
    if handle and _ntdll is not None:
        _ntdll.NtSuspendProcess(handle)


def _resume(handle) -> None:
    if handle and _ntdll is not None:
        _ntdll.NtResumeProcess(handle)


# ---------------------------------------------------------------- 指标采样


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    """PROCESS_MEMORY_COUNTERS_EX2：多带一个专用工作集字段，与任务管理器口径一致。"""

    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
        ("PrivateWorkingSetSize", ctypes.c_size_t),
        ("SharedCommitUsage", ctypes.c_size_t),
    ]


try:  # pragma: no cover - 非 Windows 环境下走 psutil 兜底
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
except (AttributeError, OSError):  # pragma: no cover
    _psapi = None

if _psapi is not None:  # pragma: no cover
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]

if _kernel32 is not None:  # pragma: no cover
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessIoCounters.restype = wintypes.BOOL
    _kernel32.GetProcessIoCounters.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_IO_COUNTERS),
    ]


def _filetime_100ns(value: "wintypes.FILETIME") -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _native_proc_stats(pid: int) -> tuple[float, float, int, int] | None:
    """一次 OpenProcess 读 CPU/内存/磁盘三项，约 0.01ms；失败返回 None。"""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED, False, int(pid))
    if not handle:
        return None
    try:
        creation, exit_, kernel, user = (
            wintypes.FILETIME(),
            wintypes.FILETIME(),
            wintypes.FILETIME(),
            wintypes.FILETIME(),
        )
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        cpu = (_filetime_100ns(kernel) + _filetime_100ns(user)) / 1e7
        memory = _PROCESS_MEMORY_COUNTERS()
        memory.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.cb):
            return None
        io = _IO_COUNTERS()
        if not _kernel32.GetProcessIoCounters(handle, ctypes.byref(io)):
            io.ReadTransferCount = io.WriteTransferCount = 0
        # 用专用工作集（PrivateWorkingSetSize），任务管理器「内存」列就是这个口径；
        # 工作集含共享内存会明显偏大（如 Telegram 771MB vs 646MB），看起来像读数不一致。
        mem = float(memory.PrivateWorkingSetSize or memory.WorkingSetSize)
        return cpu, mem, int(io.ReadTransferCount), int(io.WriteTransferCount)
    finally:
        _kernel32.CloseHandle(handle)


class Metrics:
    """逐进程 CPU/内存/磁盘采样，按 pid 保存上一次读数算增量。

    用 Win32 一次 OpenProcess 读三项：200 多个进程一轮约 5ms；
    走 psutil 逐个查同一批要 1000ms，差距两个数量级，不能用。
    """

    def __init__(self) -> None:
        self._prev: dict[int, tuple[float, float, float, float]] = {}
        self._native = _kernel32 is not None and _psapi is not None

    def sample(self, pids: list[int], now: float) -> dict[int, dict[str, float]]:
        cores = psutil.cpu_count(logical=True) or 1
        result: dict[int, dict[str, float]] = {}
        seen: set[int] = set()
        for pid in pids:
            raw = _native_proc_stats(pid) if self._native else self._psutil_stats(pid)
            if raw is None:
                continue
            cpu, rss, read_bytes, write_bytes = raw
            seen.add(pid)
            prev = self._prev.get(pid)
            self._prev[pid] = (now, cpu, read_bytes, write_bytes)
            cpu_pct = 0.0
            read_bps = 0.0
            write_bps = 0.0
            if prev is not None:
                span = now - prev[0]
                if span > 0.05:
                    cpu_pct = max(0.0, (cpu - prev[1]) / span / cores * 100.0)
                    read_bps = max(0.0, (read_bytes - prev[2]) / span)
                    write_bps = max(0.0, (write_bytes - prev[3]) / span)
            result[pid] = {
                "cpu": min(100.0, cpu_pct),
                "rss_mb": rss / 1024 / 1024,
                "read_bps": read_bps,
                "write_bps": write_bps,
            }
        for pid in [p for p in self._prev if p not in seen]:
            self._prev.pop(pid, None)
        return result

    @staticmethod
    def _psutil_stats(pid: int) -> tuple[float, float, int, int] | None:
        try:
            proc = psutil.Process(pid)
            cpu = sum(proc.cpu_times()[:2])
            mem = proc.memory_info()
            io = proc.io_counters()
        except (psutil.Error, OSError):
            return None
        return cpu, float(mem.rss), int(io.read_bytes), int(io.write_bytes)

    def forget(self, pids: list[int]) -> None:
        for pid in pids:
            self._prev.pop(pid, None)


def count_connections(pid: int) -> int:
    """连接数（inet）。单次约 6ms，只在配置了 net 规则且到期时才调用。"""
    try:
        return len(psutil.Process(pid).net_connections(kind="inet"))
    except (psutil.Error, OSError):
        return 0


# ---------------------------------------------------------------- GPU 采样


class GpuSampler:
    """PDH 读 GPU 占用。首次加载约 2.3 秒，因此必须独立线程 + 懒加载。"""

    def __init__(self, interval: float = 10.0) -> None:
        self.interval = max(2.0, float(interval))
        self.values: dict[int, float] = {}
        self.available: bool | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def ensure_started(self) -> None:
        if self._thread is not None or self.available is False:
            return
        self._thread = threading.Thread(target=self._run, name="gpu", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict[int, float]:
        with self._lock:
            return dict(self.values)

    # -- 内部 --
    def _run(self) -> None:  # pragma: no cover - 需要真实 GPU
        query = ctypes.c_void_p()
        counter = ctypes.c_void_p()
        try:
            if _pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                self.available = False
                return
            if (
                _pdh.PdhAddEnglishCounterW(
                    query, GPU_COUNTER, 0, ctypes.byref(counter)
                )
                != 0
            ):
                self.available = False
                _pdh.PdhCloseQuery(query)
                return
            _pdh.PdhCollectQueryData(query)  # 首帧：约 2 秒
            self._stop.wait(1.0)
            attempts = 0
            while not self._stop.is_set():
                if _pdh.PdhCollectQueryData(query) == 0:
                    values = self._read(counter)
                    with self._lock:
                        self.values = values
                    if values:
                        self.available = True
                    else:
                        attempts += 1
                        if attempts >= 3:
                            # 这台机器没有可读的 GPU 引擎实例：标记不可用，不再空转
                            self.available = False
                            return
                self._stop.wait(self.interval)
        except Exception:
            self.available = False
        finally:
            if query:
                try:
                    _pdh.PdhCloseQuery(query)
                except Exception:
                    pass

    @staticmethod
    def _read(counter) -> dict[int, float]:
        size = wintypes.DWORD(0)
        count = wintypes.DWORD(0)
        code = _pdh.PdhGetFormattedCounterArrayW(
            counter, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None
        )
        if code not in (0, PDH_MORE_DATA) or not size.value:
            return {}
        buffer = ctypes.create_string_buffer(size.value)
        items = ctypes.cast(buffer, ctypes.POINTER(_PDH_COUNTER_VALUE_ITEM))
        code = _pdh.PdhGetFormattedCounterArrayW(
            counter, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), items
        )
        if code != 0:
            return {}
        totals: dict[int, float] = {}
        for index in range(count.value):
            item = items[index]
            match = _PID_RE.search(item.szName or "")
            if not match:
                continue
            pid = int(match.group(1))
            value = item.FmtValue.doubleValue
            # 同一进程可能同时占多个引擎（3D/拷贝/编解码），求和后按 100 封顶
            if value > 0:
                totals[pid] = min(100.0, totals.get(pid, 0.0) + value)
        return totals


# ---------------------------------------------------------------- 占空比冻结


class Throttler(threading.Thread):
    """周期性挂起/恢复受控进程。

    只有存在处于冻结态的组时才真正循环；空闲时 0.5 秒等一次事件，几乎没有开销。
    一个线程管所有组，不为任何一个组派生进程。
    """

    TICK = 0.03

    def __init__(self) -> None:
        super().__init__(name="throttle", daemon=True)
        self._lock = threading.Lock()
        self._jobs: dict[int, dict] = {}
        self._stop = threading.Event()

    def set_job(self, gid: int, pids: list[int], run_ms: int, period_ms: int) -> None:
        with self._lock:
            job = self._jobs.get(gid)
            if job is None:
                job = {
                    "handles": {},
                    "pids": [],
                    "run": max(0.06, run_ms / 1000.0),
                    "period": max(0.1, period_ms / 1000.0),
                    "phase": "run",
                    "until": time.perf_counter() + period_ms / 1000.0,
                    "throttled": 0.0,
                    "since": 0.0,
                }
                self._jobs[gid] = job
            job["run"] = max(0.06, run_ms / 1000.0)
            job["period"] = max(0.1, period_ms / 1000.0)
            self._sync_pids(job, pids)

    def clear_job(self, gid: int) -> float:
        with self._lock:
            job = self._jobs.pop(gid, None)
        if job is None:
            return 0.0
        self._release(job)
        return float(job.get("throttled", 0.0))

    def throttled_seconds(self, gid: int) -> float:
        with self._lock:
            job = self._jobs.get(gid)
            return float(job.get("throttled", 0.0)) if job else 0.0

    def clear_all(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
        for job in jobs:
            self._release(job)
        self._stop.set()

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._jobs)

    def _sync_pids(self, job: dict, pids: list[int]) -> None:
        wanted = set(pids)
        for pid in list(job["handles"]):
            if pid not in wanted:
                handle = job["handles"].pop(pid)
                _resume(handle)
                _kernel32.CloseHandle(handle)
        for pid in wanted:
            if pid in job["handles"]:
                continue
            handle = _open_suspend(pid)
            if handle:
                job["handles"][pid] = handle
                if job["phase"] == "pause":
                    _suspend(handle)
        job["pids"] = sorted(wanted)

    @staticmethod
    def _release(job: dict) -> None:
        for pid, handle in list(job["handles"].items()):
            _resume(handle)
            if _kernel32 is not None:
                _kernel32.CloseHandle(handle)
        job["handles"].clear()
        job["pids"] = []

    def run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                if not self._jobs:
                    self._stop.wait(0.5)
                    continue
                now = time.perf_counter()
                for job in self._jobs.values():
                    if now < job["until"]:
                        continue
                    if job["phase"] == "run":
                        for handle in job["handles"].values():
                            _suspend(handle)
                        job["phase"] = "pause"
                        job["since"] = now
                        job["until"] = now + max(0.0, job["period"] - job["run"])
                    else:
                        for handle in job["handles"].values():
                            _resume(handle)
                        job["throttled"] += max(0.0, now - job["since"])
                        job["phase"] = "run"
                        job["until"] = now + job["run"]
            self._stop.wait(self.TICK)


# ---------------------------------------------------------------- 管控状态

# 这些进程动一下就可能让整机不稳定，不纳入"逐进程管控"清单
SYSTEM_NAMES = frozenset(
    {
        "system",
        "system idle process",
        "registry",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "svchost.exe",
        "fontdrvhost.exe",
        "dwm.exe",
        "memory compression",
        "secure system",
        "msmpeng.exe",
        "nissrv.exe",
        "wininit.exe",
        "audiodg.exe",
        "wudfhost.exe",
        "searchindexer.exe",
        "sihost.exe",
        "taskhostw.exe",
        "ctfmon.exe",
    }
)


def _under_windows(path: str) -> bool:
    try:
        return is_in_windows_dir(path)
    except Exception:  # pragma: no cover - 路径异常时按可管控处理
        return False


# 真正不能碰的：动一下就可能整机蓝屏或登录失效。其余系统进程照常列出（任务管理器也列）
PROTECTED_NAMES = frozenset(
    {
        "system",
        "system idle process",
        "registry",
        "memory compression",
        "secure system",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "winlogon.exe",
        "fontdrvhost.exe",
        "dwm.exe",
        "audiodg.exe",
        "wudfhost.exe",
    }
)


@dataclass
class _State:
    gid: int
    name: str
    root_pid: int
    kind: str = "group"  # group＝应用组；proc＝未归组的单个进程；cluster＝组内同名子簇
    exe: str = ""
    group_name: str = ""
    system: bool = False
    protected: bool = False
    targets: list[int] = field(default_factory=list)
    trim_at: float = 0.0
    trim_gap: float = 0.0
    trimmed: int = 0
    rule: ResourceRule | None = None
    job: JobControl | None = None
    cpu_rate: int = 0
    mem_bytes: int = 0
    background: bool = False
    background_pids: set[int] = field(default_factory=set)
    assigned: set[int] = field(default_factory=set)
    # 已设了"工作集硬上限"的进程（Job 只管提交内存，这一列才是任务管理器看到的）
    ws_limited: set[int] = field(default_factory=set)
    # 当前按整组预算分给每个成员的工作集配额（MB）；0 表示未设上限
    ws_quota_mb: int = 0
    # 上次重设配额的时间：唤醒、进程重组后配额可能被系统丢掉，需要周期性重钉
    quota_at: float = 0.0
    # True＝内存充裕，已主动放开该组的内存上限（CPU 上限仍在）
    relaxed: bool = False
    cpu: float = 0.0
    mem_mb: float = 0.0
    disk_bps: float = 0.0
    gpu: float = 0.0
    conns: int = 0
    members: int = 0
    warn: set[str] = field(default_factory=set)
    throttling: bool = False
    throttled: float = 0.0
    # 上次"禁止运行"执行时间：避免每秒重复结束、日志刷屏
    block_at: float = 0.0


class ResourceManager:
    """把策略落到进程组上：建组即施限、关组即释放、按周期采样。"""

    WARN_COOLDOWN = 60.0
    MAX_MEMBERS = 600
    MIN_WS_QUOTA_MB = 16
    TRIM_MIN_GAP = 4.0
    TRIM_MAX_GAP = 60.0
    MAX_CLUSTERS = 200

    def __init__(self, cfg: Config, log) -> None:
        self.cfg = cfg
        self._log = log
        self.enabled = bool(cfg.resource_control_enabled)
        self.admin = is_admin()
        self.rules = list(cfg.resource_rules)
        self.metrics = Metrics()
        self.gpu = GpuSampler(cfg.resource_gpu_sample_seconds)
        self.throttler = Throttler()
        self.throttler.start()
        self._states: dict[int, _State] = {}
        self._next_sample = 0.0
        self._next_net = 0.0
        self._next_gpu = 0.0
        self._warn_at: dict[tuple[int, str], float] = {}
        self._denied: set[tuple[int, str]] = set()
        self._gpu_wanted = False
        self._cluster_gids: dict[tuple[int, str], int] = {}
        self._cluster_seq = -1000
        # 内存自适应：充裕时放开上限，紧张时收紧
        self.adaptive = bool(getattr(cfg, "memory_adaptive", True))
        self._pressure = False
        self._pressure_at = 0.0
        self._next_auto_free = 0.0

    # ---------- 生命周期 ----------

    def on_group(self, group) -> None:
        if not self.enabled or group.gid in self._states:
            return
        # 建组时可能已经把成员一起带过来了（应用重启后重新认领的场景），
        # 只登记 root 会让这些“老成员”永远拿不到限，直到它们再新建一个进程。
        members = {group.root_pid}
        try:
            members.update(int(pid) for pid in group.members)
        except Exception:  # pragma: no cover - 成员结构异常不影响建组
            pass
        state = _State(
            gid=group.gid,
            name=group.root_name,
            root_pid=group.root_pid,
            kind="group",
            exe=getattr(group, "root_exe", "") or "",
            targets=sorted(members),
        )
        self._states[group.gid] = state
        rule = policy.match_rule(self.rules, group.root_name, group.root_exe)
        state.rule = rule
        if rule is None:
            # 没有规则也必须做一次“消毒”：上一版/上次运行可能留下 BELOW_NORMAL
            # 或工作集硬配额，删规则、重启程序后只按 rule 判断就会把这层残留
            # 永久留在进程上。这里只对当前组的成员执行，代价是建组时一次内核调用。
            self._restore_unmanaged(state)
            return
        if policy.needs_gpu(rule):
            self._gpu_wanted = True
            self.gpu.ensure_started()
        if self.adaptive and not self._pressure and rule.mem_mb and getattr(rule, "relax_ok", True):
            # 建组时整机就宽松：直接从"已放开"起步，不用先压一下再撤
            self._apply_limits(state)
            self._log(
                "resource_relax",
                gid=state.gid,
                name=state.name,
                result="relaxed",
                detail=f"建组时内存充裕，暂不设 {int(rule.mem_mb)}MB 上限，CPU/后台限制也一并放开",
            )
        else:
            self._apply_limits(state)
        if rule.background and not state.relaxed:
            for pid in state.targets:
                self._soft(state, pid)

    def on_member(self, group, pid: int) -> None:
        state = self._states.get(group.gid)
        if state is None:
            return
        if pid not in state.targets:
            state.targets.append(pid)
        if state.rule is None:
            # 新成员同样可能继承上一轮的降权/工作集配额，无规则时立即恢复
            clear_background(pid)
            clear_working_set_limit(pid)
            return
        if len(state.assigned) < self.MAX_MEMBERS:
            self._assign(state, pid)
        if state.rule.background and not state.relaxed:
            self._soft(state, pid)
        if state.mem_bytes and not state.relaxed:
            # 成员变了，整组预算要在所有成员之间重新分配
            self._rebalance_ws(state)

    def on_member_left(self, gid: int, pid: int) -> None:
        """成员被拆到别的组：旧 Job 里还含它，必须重建成只剩当前成员。

        否则同一个进程会被旧组的上限继续夹着，等于两套规则互相打架。
        """
        state = self._states.get(gid)
        if state is None:
            return
        state.assigned.discard(pid)
        if pid in state.background_pids:
            # 进程换组时先立即恢复优先级；只从集合里删掉而不撤销，会把
            # BELOW_NORMAL/EcoQoS 永久留在进程上，后面新组即使不启用后台优先
            # 也还是慢。新组若仍需后台优先，on_member 会重新施加。
            clear_background(pid)
            state.background_pids.discard(pid)
        if pid in state.ws_limited:
            # 进程换了组：不主动撤，旧的硬配额会一直跟着它，新组再设也覆盖不掉
            clear_working_set_limit(pid)
            state.ws_limited.discard(pid)
        if pid in state.targets:
            state.targets.remove(pid)
        self.metrics.forget([pid])
        if state.job is None or state.rule is None:
            return
        self._reset_state(state)
        self._apply_limits(state)

    def on_group_closed(self, gid: int) -> None:
        state = self._states.pop(gid, None)
        if state is None:
            return
        self._release_state(state)

    def _release_state(self, state: _State) -> None:
        if state.throttling:
            state.throttled += self.throttler.clear_job(state.gid)
            state.throttling = False
        if state.job is not None:
            state.job.close()
            state.job = None
        self._restore_background(state)
        for pid in list(state.ws_limited):
            if not clear_working_set_limit(pid) and psutil.pid_exists(pid):
                self._deny(state, f"ws-release:{pid}", "工作集上限取消失败（权限不足或进程已退出）")
        state.ws_limited.clear()
        self.metrics.forget(list(state.assigned))
        if state.rule is not None and (state.cpu_rate or state.mem_bytes or state.background):
            self._log(
                "resource_released",
                gid=state.gid,
                name=state.name,
                result="released",
                detail=policy.describe(state.rule),
            )

    def shutdown(self) -> None:
        for gid in list(self._states):
            self.on_group_closed(gid)
        self.throttler.clear_all()
        self.gpu.stop()

    def reassert(self, groups) -> int:
        """休眠/休眠唤醒后把配额重新钉一遍。

        睡眠期间进程可能被重建（应用自己重启子进程），也可能换了 PID；
        只靠后续 on_member 补，会漏掉已经在组里的老成员。
        """
        live = {g.gid: g for g in groups}
        touched = 0
        for gid, state in list(self._states.items()):
            group = live.get(gid)
            if group is not None and state.kind == "group":
                try:
                    members = {int(pid) for pid in group.members}
                except Exception:  # pragma: no cover
                    members = set()
                members.add(group.root_pid)
                if members != set(state.targets):
                    state.targets = sorted(members)
            if state.rule is None or not state.mem_bytes or state.relaxed:
                continue
            self._rebalance_ws(state, force=True)
            state.trim_at = 0.0
            self._enforce_memory(state, state.rule, force=True)
            touched += 1
        if touched:
            self._log(
                "resource_reassert",
                result="ok",
                detail=f"唤醒后重设 {touched} 个组的整组配额",
            )
        return touched

    def refresh_rules(self, cfg: Config) -> None:
        """规则改动后原地换一套规则，不重启引擎、不丢已建的组。

        先撤掉旧的硬限/后台降级，再按新规则重新匹配并施加，1 个扫描周期内生效。
        """
        self.cfg = cfg
        old_adaptive = self.adaptive
        self.enabled = bool(cfg.resource_control_enabled)
        self.adaptive = bool(getattr(cfg, "memory_adaptive", True))
        adaptive_changed = self.adaptive != old_adaptive
        self.rules = list(cfg.resource_rules)
        self._denied.clear()
        self._warn_at.clear()
        for state in list(self._states.values()):
            if state.protected or state.system:
                # 系统目录里的进程只列不管：一条通配规则误命中 svchost/lsass 就可能让系统起不来。
                # 但如果之前因为路径判断变化曾被施过限，换/删规则时必须把残留撤掉。
                if state.rule is None:
                    continue
                self._reset_state(state)
                state.rule = None
                continue
            if not self.enabled:
                self._reset_state(state)
                state.rule = None
                continue
            rule = policy.match_rule(self.rules, state.name, state.exe)
            if not adaptive_changed and (
                rule is state.rule
                or (
                    rule is not None
                    and state.rule is not None
                    and policy.describe(rule) == policy.describe(state.rule)
                )
            ):
                state.rule = rule
                continue
            self._reset_state(state)
            state.rule = rule
            if rule is None:
                continue
            if policy.needs_gpu(rule):
                self._gpu_wanted = True
                self.gpu.ensure_started()
            self._apply_limits(state)
        if self._gpu_wanted:
            self.gpu.ensure_started()

    def _restore_background(self, state: _State) -> None:
        """恢复本组所有成员的普通优先级。

        不能只撤销 ``background_pids``：这个集合只记录“本次运行内降过权”的 PID，
        重启后为空。上一版留下的 BELOW_NORMAL/EcoQoS 会跟着进程一直跑到退出，
        用户看到的就是“规则删了/放行了，程序还是卡”。
        """
        pids = set(state.targets) | set(state.background_pids) | {state.root_pid}
        for pid in pids:
            if pid > 4:
                clear_background(pid)
        state.background_pids.clear()

    def _restore_unmanaged(self, state: _State) -> None:
        """无规则组的消毒：把不属于我们的优先级/工作集配额恢复默认。

        规则删除、软件重启后，``background_pids`` 一定是空的，单靠它判断会漏掉
        上一版遗留；因此这里对当前组的所有成员做一次显式恢复，宁可多一次系统调用，
        也不让“已删除规则、进程仍被压着”的假象继续存在。
        """
        self._restore_background(state)
        self._release_ws(state, include_targets=True)

    def _reset_state(self, state: _State) -> None:
        """撤销对一个状态施加过的限制（不注销状态本身），用于换规则时重来。"""
        if state.throttling:
            state.throttled += self.throttler.clear_job(state.gid)
            state.throttling = False
        if state.job is not None:
            state.job.close()
            state.job = None
        self._restore_background(state)
        # 进程级工作集上限不是 Job，关 Job 不会撤；换规则/解除时必须自己放开
        for pid in list(state.ws_limited):
            if not clear_working_set_limit(pid) and psutil.pid_exists(pid):
                self._deny(state, f"ws-release:{pid}", "工作集上限取消失败（权限不足或进程已退出）")
        state.ws_limited.clear()
        state.assigned.clear()
        state.cpu_rate = state.mem_bytes = 0
        state.ws_quota_mb = 0
        state.relaxed = False
        self.metrics.forget([state.root_pid])

    def release_all(self) -> int:
        """一键解除所有已施加的限制：撤 Job、还优先级、清告警位（规则本身保留）。

        "某个程序被限制得打不开了"时的应急出口——先放开本机，再慢慢查出是哪条规则的事。
        """
        count = 0
        for state in list(self._states.values()):
            if state.job is not None or state.assigned or state.background_pids or state.throttling:
                count += 1
            self._reset_state(state)
            state.rule = None
            state.warn.clear()
        self._denied.clear()
        self._warn_at.clear()
        try:
            self.gpu.stop()
        except Exception:
            pass
        self._gpu_wanted = False
        return count

    # ---------- 未归组的独立进程 ----------

    def _sync_processes(self, active: list, procs: dict) -> None:
        """把没有进入任何应用组的普通进程也纳入可管控范围（界面可逐个设限）。

        组内进程归组管，不重复设限；系统进程、铲屎官自身、已在作业里的进程一律跳过。
        """
        if procs is None:
            return
        in_group: set[int] = set()
        for group in active:
            in_group.update(group.members)
        alive: set[int] = set()
        for pid, info in procs.items():
            if pid in in_group:
                continue
            name = str(getattr(info, "name", "") or "")
            system = _under_windows(str(getattr(info, "exe", "") or ""))
            protected = name.lower() in PROTECTED_NAMES or system
            if not protected and not self._controllable(info):
                continue
            alive.add(pid)
            key = -pid
            if key in self._states:
                continue
            state = _State(
                gid=key,
                name=name or str(pid),
                root_pid=pid,
                kind="proc",
                exe=getattr(info, "exe", "") or "",
                system=_under_windows(str(getattr(info, "exe", "") or "")),
                protected=protected,
                targets=[pid],
            )
            self._states[key] = state
            if protected:
                # 列出来是为了"看得见"，但绝不给它们设上限：动一下可能整机蓝屏或掉登录
                continue
            rule = policy.match_rule(self.rules, state.name, state.exe)
            state.rule = rule
            if rule is None:
                continue
            if policy.needs_gpu(rule):
                self._gpu_wanted = True
                self.gpu.ensure_started()
            self._apply_limits(state)
        for key, state in list(self._states.items()):
            if state.kind == "proc" and state.root_pid not in alive:
                self._states.pop(key, None)
                self._release_state(state)

    def _sync_clusters(self, active: list, procs: dict) -> None:
        """应用组内部再按进程名分簇：微信的 WeChatAppEx、Electron 的多个 renderer 都能单列。

        任务管理器就是按这种"应用内子进程组"的粒度列的。按整组成立规则粒度太粗，
        用户想单独给 WeChatAppEx 设上限时无从下手，所以补这一层。
        只有组内同名进程≥2 时才单列，单进程就近算在主进程那行，避免列表膨胀。
        """
        if procs is None:
            return
        live: set[int] = set()
        for group in active:
            root = str(getattr(group, "root_name", "") or "").lower()
            if not root:
                continue
            buckets: dict[str, list[int]] = {}
            for pid in group.members:
                info = procs.get(pid)
                if info is None or not self._controllable(info):
                    continue
                name = str(getattr(info, "name", "") or "").lower()
                if not name or name == root:
                    continue
                buckets.setdefault(name, []).append(pid)
            for name, pids in buckets.items():
                if len(live) >= self.MAX_CLUSTERS:
                    continue
                if len(pids) < 2:
                    # 单个成员默认并到主进程行；但如果它已经被规则点名，就必须单列，
                    # 否则"设了上限却搜不到这个进程、也没法再改"。
                    info = procs.get(pids[0])
                    exe = str(getattr(info, "exe", "") or "") if info else ""
                    if policy.match_rule(self.rules, name, exe) is None:
                        continue
                key = (group.gid, name)
                gid = self._cluster_gids.get(key)
                if gid is None:
                    self._cluster_seq -= 1
                    gid = self._cluster_seq
                    self._cluster_gids[key] = gid
                live.add(gid)
                state = self._states.get(gid)
                if state is None:
                    info = procs.get(pids[0])
                    state = _State(
                        gid=gid,
                        name=str(getattr(info, "name", pids[0])),
                        root_pid=min(pids),
                        kind="cluster",
                        exe=str(getattr(info, "exe", "") or ""),
                        group_name=str(getattr(group, "root_name", "") or ""),
                        targets=sorted(pids),
                        system=_under_windows(str(getattr(info, "exe", "") or "")),
                    )
                    self._states[gid] = state
                    rule = policy.match_rule(self.rules, state.name, state.exe)
                    state.rule = rule
                    if rule is not None:
                        if policy.needs_gpu(rule):
                            self._gpu_wanted = True
                            self.gpu.ensure_started()
                        self._apply_limits(state)
                state.targets = sorted(pids)
                state.group_name = str(getattr(group, "root_name", "") or "")
                if state.rule is not None:
                    for pid in state.targets:
                        if len(state.assigned) < self.MAX_MEMBERS:
                            self._assign(state, pid)
                    if state.rule.background and not state.relaxed:
                        for pid in state.targets:
                            self._soft(state, pid)
        for gid, state in list(self._states.items()):
            if state.kind != "cluster" or gid in live:
                continue
            self._states.pop(gid, None)
            self._release_state(state)
            for key, value in list(self._cluster_gids.items()):
                if value == gid:
                    self._cluster_gids.pop(key, None)

    def _controllable(self, info) -> bool:
        pid = getattr(info, "pid", 0)
        if pid <= 4:
            return False
        name = str(getattr(info, "name", "") or "").lower()
        if name in PROTECTED_NAMES:
            return False
        return True

    # ---------- 施限 ----------

    def _block(self, state: _State) -> None:
        """规则要求"禁止运行"：结束命中进程（优雅优先，失败再强杀）。

        很多更新器退出后会被主程序重新拉起，所以这里不承诺"永久阻断"，
        只保证它活不过一个采样周期；每次执行间隔 60 秒，日志不刷屏。
        """
        now = time.time()
        if now - state.block_at < 60.0:
            return
        state.block_at = now
        killed = 0
        for pid in list(state.targets):
            try:
                proc = psutil.Process(pid)
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except psutil.TimeoutExpired:
                    proc.kill()
                killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
        if killed:
            self._log(
                "resource_blocked",
                gid=state.gid,
                name=state.name,
                result="blocked",
                detail=f"按规则结束 {killed} 个进程",
            )

    def _apply_limits(self, state: _State, with_memory: bool = True) -> None:
        rule = state.rule
        if rule is None:
            return
        cpu_rate, mem_full = policy.limits(rule)
        state.cpu_rate, state.mem_bytes = cpu_rate, mem_full
        # 先清掉上一次的"已放开"状态：如果规则改成了禁止放开/取消内存上限，
        # 旧标记会让 _evaluate 误以为配额已经撤掉，从而再也不施加内存限制。
        was_relaxed = state.relaxed
        state.relaxed = False
        if mem_full and self.adaptive and getattr(rule, "relax_ok", True):
            # 内存充裕时整条规则先放行；紧张时再把 CPU/内存/后台一起收紧。
            with_memory = self._pressure
            state.relaxed = not with_memory
        mem_bytes = mem_full if with_memory and not state.relaxed else 0
        job_cpu = 0 if state.relaxed else cpu_rate
        if state.relaxed:
            self._release_ws(state, include_targets=not was_relaxed)
            if not was_relaxed:
                self._restore_background(state)
        elif not getattr(rule, "background", False) and not was_relaxed:
            # 规则不要求后台优先：顺手清掉上一版遗留的降权，避免“规则改了却还慢”。
            self._restore_background(state)
        # 放开状态没有可用约束时直接撤掉 Job，避免留下任何 CPU/内存硬限
        if not (job_cpu or mem_bytes):
            if state.job is not None:
                state.job.close()
                state.job = None
                state.assigned.clear()
            return
        if state.job is not None:
            state.job.close()
            state.job = None
            state.assigned.clear()
        # 不做"非管理员直接放弃"：把同一个用户自己的进程放进 Job 不需要提权，
        # 真正缺权限时 AssignProcessToJobObject 会返回 5，按结果如实记录即可。
        try:
            job = JobControl()
        except OSError as exc:
            self._deny(state, "job_create", f"创建 Job 失败：{exc}")
            return
        ok, err = job.apply(job_cpu, mem_bytes)
        if not ok:
            job.close()
            self._deny(state, "apply", f"设置上限失败（{err}）")
            return
        state.job = job
        for pid in (state.targets or [state.root_pid]):
            self._assign(state, pid)
        if mem_bytes:
            self._rebalance_ws(state)
        if rule.background and not state.relaxed:
            for pid in (state.targets or [state.root_pid]):
                self._soft(state, pid)
        self._log(
            "resource_applied",
            gid=state.gid,
            name=state.name,
            result="applied",
            detail=(
                policy.describe(rule)
                if not state.relaxed
                else f"{policy.describe(rule)}（内存充裕，全部资源上限已放开）"
            ),
        )

    def _release_ws(self, state: _State, include_targets: bool = False) -> None:
        # 启动/规则切换时也要扫一遍当前全部成员：``ws_limited`` 只记录本进程
        # 生命周期内钉过配额的 PID，重启后为空；上一版留下的硬配额不会自己消失。
        tracked = set(state.ws_limited)
        pids = tracked | (set(state.targets) | {state.root_pid} if include_targets else set())
        for pid in pids:
            if pid <= 4:
                continue
            if not clear_working_set_limit(pid) and pid in tracked and psutil.pid_exists(pid):
                self._deny(state, f"ws-release:{pid}", "工作集上限取消失败（权限不足或进程已退出）")
        state.ws_limited.clear()
        state.ws_quota_mb = 0
        state.quota_at = 0.0

    def _relax(self, state: _State) -> None:
        """内存充裕：撤掉 CPU/内存/后台全部限制，紧张时再恢复。"""
        self._apply_limits(state, with_memory=False)

    def _tighten(self, state: _State) -> None:
        """内存紧张：恢复整组内存上限。"""
        state.relaxed = False
        self._apply_limits(state, with_memory=True)

    def _assign(self, state: _State, pid: int) -> None:
        if state.job is None or pid in state.assigned:
            return
        ok, err = state.job.assign(pid)
        if ok:
            state.assigned.add(pid)
            return
        # 87 = ERROR_INVALID_PARAMETER：最常见的是 OpenProcess 时进程已经退出
        # （PID 失效），并不是"作业冲突"。别把它报成吓人的"加入作业失败"。
        try:
            alive = psutil.pid_exists(pid)
        except Exception:
            alive = True
        if not alive:
            self._deny(state, "gone", "进程已退出，跳过施限")
            return
        if err == 5:
            self._deny(state, "job_conflict", "进程已在别的作业里，改用后台降级 + 工作集上限")
        else:
            self._deny(state, f"assign:{err}", f"加入作业失败（错误码 {err}），改用工作集上限")
            # 再试一次：刚启动的 Chromium 子进程偶尔会瞬态失败
            ok2, err2 = state.job.assign(pid)
            if ok2:
                state.assigned.add(pid)
                return
        # 进不了 Job 的进程，至少把"任务管理器里的内存"钉住 + 降权
        self._soft(state, pid)

    def _budget_key(self, state: _State):
        """同一条规则管到的所有进程共享一份预算。

        微信退出后 AppEx 会变成 11 个没有父进程的独立进程，界面上是一行
        "WeChatAppEx.exe (11)"；如果每个进程各给 200MB，整组能涨到 2GB。
        预算必须按规则去重统计，而不是按"状态"统计。
        """
        rule = state.rule
        if rule is None:
            return None
        return (
            rule.app.strip().lower(),
            (rule.path or "").strip().lower(),
            int(rule.mem_mb or 0),
            float(rule.cpu_percent or 0),
            bool(rule.background),
        )

    def _budget_pids(self, state: _State) -> set[int]:
        key = self._budget_key(state)
        pids: set[int] = set()
        if key is None:
            return set(state.targets or [state.root_pid])
        pids.update(state.targets or [state.root_pid])
        for other in self._states.values():
            if other.rule is None or self._budget_key(other) != key:
                continue
            pids.update(other.targets or [other.root_pid])
        return pids

    def _quota_mb(self, state: _State) -> int:
        """把整组内存上限摊到每个成员头上的工作集硬配额。

        任务管理器那列"内存"加起来才是用户看到的整组占用，所以上限必须按组算；
        单个进程的 Job 提交上限管不到"11 个进程各占 100MB"这种情况。
        """
        cap_mb = int(state.mem_bytes // 1048576)
        if cap_mb <= 0:
            return 0
        count = max(1, len(self._budget_pids(state)))
        share = cap_mb // count
        # 摊到每个进程后至少要能跑起来，否则一个 8MB 的壳也会被压到卡死
        return max(self.MIN_WS_QUOTA_MB, share)

    def _rebalance_ws(self, state: _State, force: bool = False) -> None:
        if not state.mem_bytes:
            if state.ws_limited:
                for pid in list(state.ws_limited):
                    clear_working_set_limit(pid)
                state.ws_limited.clear()
            state.ws_quota_mb = 0
            return
        quota = self._quota_mb(state)
        if not force and quota == state.ws_quota_mb and len(state.ws_limited) >= len(state.targets):
            return
        for pid in list(state.ws_limited):
            if pid not in state.targets:
                clear_working_set_limit(pid)
                state.ws_limited.discard(pid)
        applied = 0
        for pid in state.targets:
            ok, err = set_working_set_hard_max(pid, quota)
            if ok:
                state.ws_limited.add(pid)
                applied += 1
            elif psutil.pid_exists(pid):
                self._deny(state, f"ws:{err}", f"工作集上限设置失败（错误码 {err}）")
        changed = quota != state.ws_quota_mb
        state.ws_quota_mb = quota
        state.quota_at = time.time()
        if not changed:
            return
        self._log(
            "resource_quota",
            gid=state.gid,
            name=state.name,
            result="quota",
            detail=(
                f"整组上限 {int(state.mem_bytes // 1048576)}MB，同名进程 "
                f"{len(self._budget_pids(state))} 个，每个工作集≤{quota}MB，本状态已设 {applied} 个"
            ),
        )

    def _soft(self, state: _State, pid: int) -> None:
        if pid in state.background_pids:
            return
        if set_background(pid):
            state.background_pids.add(pid)
            if state.rule is not None and not (state.cpu_rate or state.mem_bytes):
                self._log(
                    "resource_applied",
                    gid=state.gid,
                    name=state.name,
                    result="background",
                    detail="已在后台降级运行（EcoQoS + 低优先级）",
                )

    def _deny(self, state: _State, key: str, detail: str) -> None:
        token = (state.gid, key)
        if token in self._denied:
            return
        self._denied.add(token)
        self._log(
            "resource_denied",
            gid=state.gid,
            name=state.name,
            result=key,
            detail=detail,
        )

    # ---------- 周期任务 ----------

    def tick(self, groups: dict, procs: dict | None = None, now: float | None = None) -> None:
        if not self.enabled:
            return
        now = time.time() if now is None else now
        active = [g for g in groups.values() if getattr(g, "status", "") != "closed"]
        for group in active:
            if group.gid not in self._states:
                self.on_group(group)
        self._sync_processes(active, procs or {})
        self._sync_clusters(active, procs or {})
        states = [self._states[g.gid] for g in active if g.gid in self._states]
        states += [s for s in self._states.values() if s.kind in ("proc", "cluster")]

        if now >= self._next_sample:
            self._next_sample = now + self.cfg.resource_sample_seconds
            self._sample(active, now)
        if self._gpu_wanted and now >= self._next_gpu:
            self._next_gpu = now + self.cfg.resource_gpu_sample_seconds
            self._sample_gpu(states)
        if now >= self._next_net:
            self._next_net = now + self.cfg.resource_net_sample_seconds
            self._sample_net(states)
        self._update_pressure(now)
        for state in states:
            self._evaluate(state)

    def _update_pressure(self, now: float) -> None:
        """整机内存紧张/宽松判定（带回差，避免临界点反复收放）。"""
        if not self.adaptive:
            return
        try:
            vm = psutil.virtual_memory()
            percent = float(vm.percent)
            available_mb = float(vm.available) / 1048576.0
            total_mb = float(vm.total) / 1048576.0
        except Exception:  # pragma: no cover - 读数失败时维持现状
            return
        enter = float(getattr(self.cfg, "memory_pressure_enter_percent", 85.0))
        leave = float(getattr(self.cfg, "memory_pressure_exit_percent", 75.0))
        # 只看百分比会卡死在"85% 进、75% 才出"的回差里：32G 机器停在 80%
        # 明明还剩 6G，却一直算紧张，进程上限永远不放。补一条绝对可用量出口。
        exit_available = max(
            float(getattr(self.cfg, "memory_pressure_exit_available_mb", 2048) or 2048),
            total_mb * 0.15,
        )
        before = self._pressure
        if percent >= enter:
            self._pressure = True
        elif percent <= leave or available_mb >= exit_available:
            self._pressure = False
        if self._pressure != before:
            self._pressure_at = now
            self._log(
                "memory_state",
                result="tight" if self._pressure else "relaxed",
                detail=(
                    f"整机内存占用 {percent:.0f}%，可用 {available_mb / 1024:.1f}GB，"
                    + ("进入紧张，恢复内存上限" if self._pressure else "回到宽松，放开内存上限")
                ),
            )
        if self._pressure and bool(getattr(self.cfg, "memory_auto_free", True)):
            self._auto_free(now)

    def _auto_free(self, now: float) -> None:
        interval = int(getattr(self.cfg, "memory_auto_free_interval_seconds", 300) or 300)
        if now < self._next_auto_free:
            return
        self._next_auto_free = now + interval
        try:
            from . import memory  # 延迟导入：memory 反向依赖 resources，避免循环

            stats = memory.reclaim(skip_pids=[os.getpid()], purge=True)
            self._log("memory_autofree", result="ok", detail=memory.describe(stats))
        except Exception as exc:  # pragma: no cover - 自动腾内存失败不影响限制
            self._log("memory_autofree", result="error", detail=str(exc)[:200])

    def _sample(self, active: list, now: float) -> None:
        mapping: list[tuple[int, int]] = []
        for group in active:
            for pid in group.members:
                if len(mapping) >= self.MAX_MEMBERS:
                    break
                mapping.append((group.gid, pid))
        for state in self._states.values():
            if state.kind != "proc":
                continue
            if len(mapping) >= self.MAX_MEMBERS:
                break
            mapping.append((state.gid, state.root_pid))
        for state in self._states.values():
            if state.kind != "cluster":
                continue
            for pid in state.targets:
                if len(mapping) >= self.MAX_MEMBERS * 2:
                    break
                mapping.append((state.gid, pid))
        data = self.metrics.sample([pid for _gid, pid in mapping], now)
        totals: dict[int, dict[str, float]] = {}
        for gid, pid in mapping:
            item = data.get(pid)
            if item is None:
                continue
            bucket = totals.setdefault(gid, {"cpu": 0.0, "mem": 0.0, "disk": 0.0, "n": 0})
            bucket["cpu"] += item["cpu"]
            bucket["mem"] += item["rss_mb"]
            bucket["disk"] += item["read_bps"] + item["write_bps"]
            bucket["n"] += 1
        for gid, state in self._states.items():
            bucket = totals.get(gid)
            if bucket is None:
                state.cpu = state.mem_mb = state.disk_bps = 0.0
                state.members = 0
                continue
            state.cpu = min(100.0, bucket["cpu"])
            state.mem_mb = bucket["mem"]
            state.disk_bps = bucket["disk"]
            state.members = int(bucket["n"])

    def _sample_gpu(self, states: list[_State]) -> None:
        values = self.gpu.snapshot()
        for state in states:
            state.gpu = values.get(state.root_pid, 0.0)

    def _sample_net(self, states: list[_State]) -> None:
        for state in states:
            rule = state.rule
            if not policy.needs_net(rule):
                continue
            total = count_connections(state.root_pid)
            for pid in list(state.assigned)[:20]:
                if pid != state.root_pid:
                    total += count_connections(pid)
            state.conns = total

    def _evaluate(self, state: _State) -> None:
        rule = state.rule
        if rule is None:
            return
        if getattr(rule, "block_run", False) and not state.protected:
            self._block(state)
            return
        if rule.mem_mb and self.adaptive and getattr(rule, "relax_ok", True):
            should_relax = not self._pressure
            if should_relax:
                if not state.relaxed:
                    self._relax(state)
                    if state.gid > 0:
                        # 同名实例（负 gid 的 cluster/proc）逐个放开，只记一条主线日志
                        self._log(
                            "resource_relax",
                            gid=state.gid,
                            name=state.name,
                            result="relaxed",
                            detail=f"内存充裕，放开 {int(rule.mem_mb)}MB 内存上限，CPU/后台限制一并放开",
                        )
                elif state.ws_limited:
                    # 自愈：标记已放开但还有进程钉着工作集上限（撤限曾失败/进程换过身份）
                    self._release_ws(state)
            elif state.relaxed:
                self._tighten(state)
                self._log(
                    "resource_tighten",
                    gid=state.gid,
                    name=state.name,
                    result="tight",
                    detail=f"内存紧张，恢复 {int(rule.mem_mb)}MB 上限",
                )
        self._check(state, "cpu", state.cpu, rule.cpu_percent,
                    f"CPU 用到 {state.cpu:.1f}%，超过 {rule.cpu_percent:g}% 上限")
        if not state.relaxed:
            self._enforce_memory(state, rule)
        self._check(state, "gpu", state.gpu, rule.gpu_warn_percent,
                    f"显卡占用 {state.gpu:.0f}%，超过 {rule.gpu_warn_percent:g}% 告警线")
        self._check(state, "net", state.conns, rule.net_warn_conns,
                    f"连接数 {state.conns}，超过 {rule.net_warn_conns} 告警线")
        self._update_duty(state)

    def _enforce_memory(self, state: _State, rule, force: bool = False) -> None:
        """内存超上限就回收工作集，让"内存"列真正掉下来。

        Job 的硬限只能挡住继续增长，而且 Chromium 一类自带作业的进程根本加不进
        我们的 Job（会返回 5）；所以超限后统一走"回收闲置页"，这一步对任何进程都有效。
        回收会让被换出的页在下次访问时重新读盘，因此按 4→8→…→60 秒退避，不每秒折腾。
        """
        if not rule.mem_mb:
            return
        now = time.time()
        cap_mb = int(rule.mem_mb)
        if state.mem_bytes:
            quota = self._quota_mb(state)
            # 成员变了、配额旧了、或者休眠唤醒后进程换了对象，都要重设一遍。
            # 15 秒一次兜底：Windows 在内存压力/唤醒后可能把硬配额抹掉，不重钉就会"自己失效"。
            stale = (now - state.quota_at) > 15.0 if state.quota_at else True
            if force or stale or quota != state.ws_quota_mb or len(state.ws_limited) < len(state.targets):
                self._rebalance_ws(state, force=True)
        if state.mem_mb <= cap_mb:
            state.trim_gap = 0.0
            state.warn.discard("mem")
            return
        state.warn.add("mem")
        now = time.time()
        if not force and now < state.trim_at:
            return
        trimmed = 0
        for pid in (state.targets or [state.root_pid])[: self.MAX_MEMBERS]:
            if trim_working_set(pid):
                trimmed += 1
        gap = state.trim_gap or self.TRIM_MIN_GAP
        state.trim_gap = min(self.TRIM_MAX_GAP, gap * 2)
        state.trim_at = now + gap
        state.trimmed += 1
        token = (state.gid, "mem")
        if now - self._warn_at.get(token, 0.0) < self.WARN_COOLDOWN:
            return
        self._warn_at[token] = now
        quota = state.ws_quota_mb
        self._log(
            "resource_trim",
            gid=state.gid,
            name=state.name,
            result="trim",
            detail=(
                f"整组 {state.mem_mb:.0f}MB 超过 {cap_mb}MB 上限，"
                f"每个工作集≤{quota}MB，已回收 {trimmed}/{len(state.targets)} 个进程"
                f"（{gap:g} 秒后再看是否需要再回收）"
            ),
        )

    def _check(self, state: _State, key: str, value: float, threshold: float, text: str) -> None:
        if threshold <= 0:
            return
        if value > threshold:
            if key in state.warn:
                return
            token = (state.gid, key)
            now = time.time()
            if now - self._warn_at.get(token, 0.0) < self.WARN_COOLDOWN:
                return
            self._warn_at[token] = now
            state.warn.add(key)
            self._log(
                "resource_warn",
                gid=state.gid,
                name=state.name,
                result=key,
                detail=text,
            )
        elif key in state.warn and value <= threshold * 0.9:
            state.warn.discard(key)

    def _update_duty(self, state: _State) -> None:
        rule = state.rule
        if rule is None or rule.duty_when == "off":
            if state.throttling:
                state.throttled += self.throttler.clear_job(state.gid)
                state.throttling = False
            return
        trigger = False
        if rule.duty_when == "gpu":
            trigger = policy.over_threshold(state.gpu, rule.gpu_warn_percent)
        elif rule.duty_when == "net":
            trigger = policy.over_threshold(state.conns, rule.net_warn_conns)
        if trigger:
            run, period = policy.duty_timing(rule)
            self.throttler.set_job(state.gid, list(state.assigned), run, period)
            if not state.throttling:
                state.throttling = True
                self._log(
                    "resource_throttle",
                    gid=state.gid,
                    name=state.name,
                    result="start",
                    detail=f"超阈值，按 {run}/{period}ms 冻结（实验性）",
                )
        elif state.throttling:
            state.throttled += self.throttler.clear_job(state.gid)
            state.throttling = False
            self._log(
                "resource_throttle",
                gid=state.gid,
                name=state.name,
                result="stop",
                detail=f"已回到阈值内，解除冻结（累计 {state.throttled:.1f} 秒）",
            )

    # ---------- 对外状态 ----------

    def snapshot(self) -> dict:
        rows = []
        warnings = 0
        controlled = 0
        throttled = 0.0
        for state in sorted(self._states.values(), key=lambda s: s.gid, reverse=True):
            rule = state.rule
            if rule is not None:
                controlled += 1
            if state.warn:
                warnings += 1
            total_throttled = state.throttled + (
                self.throttler.throttled_seconds(state.gid) if state.throttling else 0.0
            )
            throttled += total_throttled
            rows.append(
                {
                    "gid": state.gid,
                    "kind": state.kind,
                    "pid": state.root_pid,
                    "app": state.name,
                    "exe": state.exe,
                    "group_name": state.group_name,
                    "system": state.system,
                    "protected": state.protected,
                    "targets": len(state.targets),
                    "trimmed": state.trimmed,
                    "rule_app": rule.app if rule else "",
                    "rule_path": rule.path if rule else "",
                    "cpu": state.cpu,
                    "mem_mb": state.mem_mb,
                    "disk_bps": state.disk_bps,
                    "gpu": state.gpu,
                    "conns": state.conns,
                    "members": state.members,
                    "constraint": (
                        f"放行中·{policy.describe_compact(rule)}"
                        if state.relaxed
                        else policy.describe_compact(rule)
                    ),
                    "relaxed": state.relaxed,
                    "warn": sorted(state.warn),
                    "throttling": state.throttling,
                    "throttled": total_throttled,
                    "hard": bool(state.job is not None),
                }
            )
        return {
            "enabled": self.enabled,
            "admin": self.admin,
            "gpu_available": self.gpu.available,
            "gpu_wanted": self._gpu_wanted,
            "rules": len(self.rules),
            "rules_enabled": sum(1 for r in self.rules if r.enabled),
            "controlled": controlled,
            "warnings": warnings,
            "throttled": throttled,
            "rows": rows,
        }

    def rule_of(self, gid: int) -> ResourceRule | None:
        state = self._states.get(gid)
        return state.rule if state else None

    def measure(self, gid: int) -> dict:
        """单个组的实时读数（界面用）。"""
        state = self._states.get(gid)
        if state is None:
            return {}
        return {
            "cpu": state.cpu,
            "mem_mb": state.mem_mb,
            "disk_bps": state.disk_bps,
            "gpu": state.gpu,
            "conns": state.conns,
            "members": state.members,
        }

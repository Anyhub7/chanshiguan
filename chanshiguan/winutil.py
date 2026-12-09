"""Windows 平台能力封装：权限、进程枚举、路径判定、关闭与终止。"""

from __future__ import annotations

import ctypes
import fnmatch
import os
import time
from ctypes import wintypes
from typing import Iterable

import psutil

from .models import ProcessInfo

_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED = 0x1000

# ---------------------------------------------------------------- 权限


def is_admin() -> bool:
    """当前进程是否拥有管理员权限。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # pragma: no cover - 非 Windows 或 API 不可用
        return False


def current_user() -> str:
    try:
        return os.environ.get("USERNAME", "")
    except Exception:  # pragma: no cover
        return ""


def _quote(arg: str) -> str:
    return f'"{arg}"' if (" " in arg or "\t" in arg) else arg


def relaunch_as_admin(extra_args: list[str] | None = None) -> bool:
    """用 UAC 重新以管理员身份拉起自身，成功返回 True。

    这是用户双击 exe 时唯一的提权入口：拉起新实例后本进程立即退出，
    因此运行期始终只有一个铲屎官实例在监护。
    """
    import sys

    exe = sys.executable
    params = list(sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv)
    if extra_args:
        params = list(extra_args)
    cmdline = " ".join(_quote(str(p)) for p in params)
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, cmdline, None, 1)
    except Exception:  # pragma: no cover - 非 Windows
        return False
    # 返回值 > 32 表示成功；用户点了“否”会得到 5（ERROR_ACCESS_DENIED）
    return int(ret) > 32


# ---------------------------------------------------------------- 单实例

SINGLETON_MUTEX_NAME = "Local\\ChanshiGuan.Singleton"
# 验收/联调时可用环境变量挂一个隔离标签，避免与用户正在运行的正式实例抢互斥量。
# 正式使用时不设该变量，全局仍只有一个实例。
_INSTANCE_TAG = os.environ.get("CHANSHIGUAN_INSTANCE_TAG", "").strip()
if _INSTANCE_TAG:
    SINGLETON_MUTEX_NAME = f"{SINGLETON_MUTEX_NAME}.{_INSTANCE_TAG}"
WINDOW_TITLE = "铲屎官 · 进程监护"

_singleton_handle: int | None = None
_ERROR_ALREADY_EXISTS = 183


def acquire_single_instance(name: str = SINGLETON_MUTEX_NAME) -> bool:
    """抢占单实例互斥量。已在运行时返回 False（并且不持有句柄）。

    句柄故意保存在模块级，进程存活期间一直持有；进程退出时由系统释放。
    """
    global _singleton_handle
    if _singleton_handle:
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:  # pragma: no cover - 极端情况下退回允许多开
            return True
        if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        _singleton_handle = handle
        return True
    except Exception:  # pragma: no cover - 非 Windows
        return True


def release_single_instance() -> None:
    """释放互斥量。仅在"本进程即将交给提权后的新实例"时调用。"""
    global _singleton_handle
    if not _singleton_handle:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(_singleton_handle)
    except Exception:  # pragma: no cover
        pass
    _singleton_handle = None


def focus_existing_window(title: str = WINDOW_TITLE) -> bool:
    """把已在运行的实例窗口唤到前台（可能正缩在托盘）。"""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # pragma: no cover
        return False


# ---------------------------------------------------------------- 进程枚举


# 只有这些宿主才会用脚本文件代表应用入口，其余进程不必读取命令行。
# 读取命令行是进程枚举里最贵的一步，按宿主过滤能显著降低常态开销。
SCRIPT_HOSTS = (
    "python",
    "pythonw",
    "node",
    "nodejs",
    "java",
    "javaw",
    "wscript",
    "cscript",
    "powershell",
    "pwsh",
    "cmd",
    "mshta",
    "ruby",
    "perl",
    "dotnet",
    "electron",
)


def _maybe_script_host(name: str) -> bool:
    low = (name or "").lower()
    stem = low[:-4] if low.endswith(".exe") else low
    return any(stem.startswith(host) for host in SCRIPT_HOSTS)


def _safe_cmdline(proc: psutil.Process) -> tuple[str, ...]:
    try:
        return tuple(proc.cmdline())
    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
        return ()


# ------------------------------------------------ 原生枚举原语（ctypes）
#
# psutil.process_iter 会为每个进程构造 Process 对象并逐项查询，实测单轮
# 10~14ms；这里改用 Win32 批量接口，把"拿 PID 列表"压到 0.03ms，只在出现
# 新进程时才读该进程的属性。

_QUERY_LIMITED = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_MAX_PATH_LONG = 32767
_EPOCH_1601_TO_1970 = 11644473600.0


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


try:  # pragma: no cover - 仅 Windows 可用
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.K32EnumProcesses.argtypes = [
        ctypes.POINTER(wintypes.DWORD),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _k32.K32EnumProcesses.restype = wintypes.BOOL
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    _k32.Process32FirstW.restype = wintypes.BOOL
    _k32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    _k32.Process32NextW.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _k32.GetProcessTimes.restype = wintypes.BOOL
    _k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
except Exception:  # pragma: no cover - 非 Windows
    _k32 = None


def _filetime_to_unix(ft: _FILETIME) -> float:
    ticks = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    if not ticks:
        return 0.0
    return ticks / 10_000_000.0 - _EPOCH_1601_TO_1970


def enum_pids() -> set[int]:
    """一次批调用拿到当前全部 PID（实测约 0.03ms）。"""
    if _k32 is None:  # pragma: no cover - 非 Windows
        return set()
    buf = (wintypes.DWORD * 8192)()
    needed = wintypes.DWORD()
    if not _k32.K32EnumProcesses(buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return set()
    count = needed.value // ctypes.sizeof(wintypes.DWORD)
    return {int(buf[i]) for i in range(count)}


def basic_processes() -> dict[int, tuple[int, str]]:
    """公开的一次快照：pid -> (父 pid, 进程名)。整机耗时约 1ms。"""
    return _toolhelp_basic()


class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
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
    ]


def process_working_set(pid: int) -> int:
    """读单个进程的物理工作集（字节），失败返回 0。"""
    if _k32 is None:  # pragma: no cover - 非 Windows
        return 0
    handle = None
    try:
        handle = _k32.OpenProcess(_QUERY_LIMITED, False, int(pid))
        if not handle:
            return 0
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        counters = _PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(
            handle,
            ctypes.byref(counters),
            ctypes.sizeof(counters),
        ):
            return 0
        return int(counters.WorkingSetSize)
    except Exception:  # pragma: no cover
        return 0
    finally:
        if handle:
            try:
                _k32.CloseHandle(handle)
            except Exception:
                pass


def _toolhelp_basic() -> dict[int, tuple[int, str]]:
    """一次 Toolhelp 快照拿到 pid -> (父 pid, 进程名)。"""
    if _k32 is None:  # pragma: no cover - 非 Windows
        return {}
    handle = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not handle or handle == _INVALID_HANDLE:
        return {}
    result: dict[int, tuple[int, str]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _k32.Process32FirstW(handle, ctypes.byref(entry))
        while ok:
            result[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID),
                entry.szExeFile,
            )
            ok = _k32.Process32NextW(handle, ctypes.byref(entry))
    except Exception:  # pragma: no cover - 快照中途失效
        return result
    finally:
        _k32.CloseHandle(handle)
    return result


def read_process(pid: int, ppid: int, name: str) -> ProcessInfo:
    """读取单个进程的完整属性。只对新出现的进程调用，因此允许稍贵。"""
    exe = ""
    create_time = 0.0
    handle = None
    if _k32 is not None:  # pragma: no cover - 非 Windows
        try:
            handle = _k32.OpenProcess(_QUERY_LIMITED, False, pid)
        except Exception:
            handle = None
    if handle:
        try:
            create_time = _read_create_time(handle)
            exe = _read_image_path(handle)
        finally:
            _k32.CloseHandle(handle)
        if exe and not create_time:
            # 句柄能打开、路径也拿到了，却没读到创建时间：退回 psutil 兜底。
            # 创建时间是 PID 复用判定的唯一依据，不能为 0。
            # 注意只在句柄可用时才兜底——对打不开的系统进程再走一遍 psutil
            # 既慢（实测单进程可达 5ms）又必然失败。
            try:
                create_time = psutil.Process(pid).create_time()
            except Exception:
                create_time = 0.0

    cmdline: tuple[str, ...] = ()
    if _maybe_script_host(name):
        try:
            proc = psutil.Process(pid)
            cmdline = _safe_cmdline(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
            cmdline = ()
        except Exception:  # pragma: no cover - 兜底
            cmdline = ()

    return ProcessInfo(
        pid=pid,
        ppid=ppid,
        name=name,
        exe=exe,
        create_time=create_time,
        cmdline=cmdline,
    )


def _read_create_time(handle) -> float:
    try:
        created = _FILETIME()
        exited = _FILETIME()
        kernel = _FILETIME()
        user = _FILETIME()
        if not _k32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return 0.0
        return _filetime_to_unix(created)
    except Exception:  # pragma: no cover
        return 0.0


def _read_image_path(handle) -> str:
    try:
        size = wintypes.DWORD(_MAX_PATH_LONG)
        buf = ctypes.create_unicode_buffer(size.value)
        if not _k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value
    except Exception:  # pragma: no cover
        return ""


def _refresh_create_time(info: ProcessInfo) -> ProcessInfo | None:
    """只重读创建时间，用于校验缓存中的 pid 是否被复用。

    返回 None 表示创建时间没变（缓存仍然有效），否则返回新的快照。
    """
    if _k32 is None:  # pragma: no cover - 非 Windows
        return None
    handle = None
    try:
        handle = _k32.OpenProcess(_QUERY_LIMITED, False, info.pid)
    except Exception:
        handle = None
    if not handle:
        return None
    try:
        fresh = _read_create_time(handle)
    finally:
        _k32.CloseHandle(handle)
    if not fresh or abs(fresh - info.create_time) <= 1.0:
        return None
    return read_process(info.pid, info.ppid, info.name)


def iter_processes(
    cache: dict[int, ProcessInfo] | None = None,
    verify: Iterable[int] = (),
    force_full: bool = False,
) -> list[ProcessInfo]:
    """枚举当前全部进程。

    - 不传 cache：一次性全量枚举（诊断、基准、一次性场景）。
    - 传 cache：增量枚举。进程属性在生命周期内不变，因此只为"新出现的
      PID"读取属性；`verify` 中的 PID 每轮重读创建时间以识别 PID 复用；
      `force_full` 强制重建整张表，用于定期自愈。
    """
    if cache is None or force_full:
        basic = _toolhelp_basic()
        rows = [
            read_process(pid, ppid, name)
            for pid, (ppid, name) in basic.items()
            if pid > 4  # 0=System Idle、4=System，均无用户态句柄
        ]
        if cache is not None:
            cache.clear()
            cache.update({row.pid: row for row in rows})
        return rows

    pids = enum_pids()
    if not pids:
        # 枚举暂时失败：保留上一轮结果，避免把整张表当"全部退出"处理
        return list(cache.values())

    for pid in [p for p in cache if p not in pids]:
        cache.pop(pid, None)

    missing = [p for p in pids if p not in cache and p > 4]
    if missing:
        basic = _toolhelp_basic()
        for pid in missing:
            entry = basic.get(pid)
            if entry is None:
                continue
            cache[pid] = read_process(pid, entry[0], entry[1])

    for pid in verify:
        info = cache.get(pid)
        if info is None:
            continue
        updated = _refresh_create_time(info)
        if updated is not None:
            cache[pid] = updated

    return list(cache.values())


def pid_alive(pid: int, expected_create_time: float | None = None) -> bool:
    """进程是否仍然存活；给定创建时间时同时校验 pid 未被复用。"""
    try:
        proc = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
        return False
    if expected_create_time:
        try:
            if abs(proc.create_time() - expected_create_time) > 1.0:
                return False
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


# ---------------------------------------------------------------- 路径判定


def norm_path(path: str) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(path)))
    except OSError:  # pragma: no cover
        return os.path.normcase(path)


def is_within(path: str, root: str) -> bool:
    """path 是否等于 root 或位于 root 之下。"""
    p = norm_path(path)
    r = norm_path(root)
    if not p or not r:
        return False
    if p == r:
        return True
    if not r.endswith(os.sep):
        r += os.sep
    return p.startswith(r)


def relative_depth(path: str, root: str) -> int:
    """path 相对 root 的层级深度，root 自身为 0。"""
    try:
        rel = os.path.relpath(norm_path(path), norm_path(root))
    except ValueError:  # pragma: no cover - 跨盘符
        return 999
    if rel == ".":
        return 0
    if rel.startswith(".."):
        return 999
    return len(rel.split(os.sep))


def is_drive_root(path: str) -> bool:
    """是否为盘符根（如 D:\\），用于避免同源判定把整个盘纳入。"""
    p = os.path.abspath(path)
    return os.path.splitdrive(p)[1] in ("\\", "/", "")


def windows_dir() -> str:
    return norm_path(os.environ.get("SystemRoot", r"C:\Windows"))


def is_in_windows_dir(path: str) -> bool:
    return is_within(path, windows_dir())


def glob_match(text: str, pattern: str) -> bool:
    """大小写不敏感的通配匹配；pattern 为空视为不限制（返回 False 由调用方处理）。"""
    if not pattern:
        return False
    return fnmatch.fnmatch(os.path.normcase(text or ""), os.path.normcase(pattern))


_LITERAL_FLAGS: dict[str, bool] = {}


def _is_literal(pattern: str) -> bool:
    """模式是否不含通配符。纯字面量可以走字符串比较，不必进正则。"""
    flag = _LITERAL_FLAGS.get(pattern)
    if flag is None:
        flag = not any(ch in pattern for ch in "*?[")
        if len(_LITERAL_FLAGS) < 4096:
            _LITERAL_FLAGS[pattern] = flag
    return flag


def matches_any_name(name: str, patterns: Iterable[str]) -> bool:
    """进程名是否命中任一模式（大小写不敏感）。

    保护名单里有大量纯字面量（svchost.exe 之类），直接比较比 fnmatch 快一个
    数量级；只有真正带通配符的模式才落到 fnmatch。
    """
    low = (name or "").lower()
    if not low:
        return False
    for pattern in patterns:
        if not pattern:
            continue
        probe = pattern.lower()
        if _is_literal(probe):
            if probe == low:
                return True
            continue
        if fnmatch.fnmatchcase(low, probe):
            return True
    return False


# ---------------------------------------------------------------- 关闭与终止

WM_CLOSE = 0x0010

try:  # pragma: no cover - 仅 Windows 可用
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
except Exception:  # pragma: no cover
    _user32 = None

_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _visible_windows_of(pid: int) -> list[int]:
    if _user32 is None:  # pragma: no cover
        return []
    handles: list[int] = []

    def _callback(hwnd, _lparam):
        window_pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if window_pid.value == pid and _user32.IsWindowVisible(hwnd):
            handles.append(int(hwnd))
        return True

    _user32.EnumWindows(_ENUM_PROC(_callback), 0)
    return handles


def visible_window_pids() -> set[int]:
    """枚举拥有可见顶层窗口的进程 pid。

    只监护"有界面"的应用，避免把后台服务、更新程序当成用户启动的软件。
    窗口重新出现时下一轮会再次判定，因此启动即隐藏到托盘的进程不会永久漏管。
    """
    if _user32 is None:  # pragma: no cover
        return set()
    result: set[int] = set()

    def _callback(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        if _user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        window_pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if window_pid.value:
            result.add(int(window_pid.value))
        return True

    _user32.EnumWindows(_ENUM_PROC(_callback), 0)
    return result


def trim_working_set(pid: int = 0) -> bool:
    """把工作集交还系统：pid=0 表示本进程，其它值回收该进程。

    EmptyWorkingSet 只把"物理页框"退回可用/待机列表，进程的虚拟内存与数据
    一个不丢，之后再次访问按需从页面文件/待机列表软缺页回来（微秒级）。
    只影响指定进程，不创建进程。
    """
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
        psapi.EmptyWorkingSet.restype = wintypes.BOOL
        if not pid:
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            return bool(psapi.EmptyWorkingSet(kernel32.GetCurrentProcess()))
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        handle = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_QUERY_LIMITED, False, int(pid))
        if not handle:
            return False
        try:
            return bool(psapi.EmptyWorkingSet(handle))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # pragma: no cover - 非 Windows 或 API 不可用
        return False


# --- 待机列表（Standby Cache）清空 -------------------------------------------------
#
# Windows 会把暂时不用的干净页面留在 Standby 列表里当缓存；内存吃紧时它本来
# 也会自己回收，但在"我要马上腾出物理内存给手动软件"的场景里，主动清一次
# 能立刻拿回几百 MB。走的是 NtSetSystemInformation(SystemMemoryListInformation)，
# 需要管理员 + SeProfileSingleProcessPrivilege。

_SYSTEM_MEMORY_LIST_INFORMATION = 80
_MEMORY_EMPTY_LIST = 2  # 工作集
_MEMORY_FLUSH_MODIFIED_LIST = 3
_MEMORY_PURGE_STANDBY_LIST = 4
_MEMORY_PURGE_LOW_PRIORITY_STANDBY_LIST = 5


def _enable_privilege(name: str) -> bool:
    try:
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class _LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]

        class _TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [
                ("PrivilegeCount", wintypes.DWORD),
                ("Privileges", _LUID_AND_ATTRIBUTES * 1),
            ]

        token = wintypes.HANDLE()
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        advapi.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi.OpenProcessToken.restype = wintypes.BOOL
        advapi.LookupPrivilegeValueW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.POINTER(_LUID),
        ]
        advapi.LookupPrivilegeValueW.restype = wintypes.BOOL
        advapi.AdjustTokenPrivileges.argtypes = [
            wintypes.HANDLE,
            wintypes.BOOL,
            ctypes.POINTER(_TOKEN_PRIVILEGES),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        advapi.AdjustTokenPrivileges.restype = wintypes.BOOL
        if not advapi.OpenProcessToken(
            kernel32.GetCurrentProcess(),
            0x0020 | 0x0008,  # TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY
            ctypes.byref(token),
        ):
            return False
        try:
            luid = _LUID()
            if not advapi.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                return False
            privileges = _TOKEN_PRIVILEGES()
            privileges.PrivilegeCount = 1
            privileges.Privileges[0].Luid = luid
            privileges.Privileges[0].Attributes = 0x0002  # SE_PRIVILEGE_ENABLED
            if not advapi.AdjustTokenPrivileges(
                token, False, ctypes.byref(privileges), 0, None, None
            ):
                return False
            # 调整成功但特权"不在令牌里"时 Windows 仍返回 TRUE，
            # 必须用 GetLastError 区分 ERROR_NOT_ALL_ASSIGNED(1300)。
            return ctypes.get_last_error() != 1300
        finally:
            kernel32.CloseHandle(token)
    except Exception:  # pragma: no cover
        return False


def purge_standby_list(low_priority_only: bool = False) -> tuple[bool, str]:
    """清空待机列表，把缓存页转成可用内存。返回 (是否成功, 说明)。"""
    _enable_privilege("SeProfileSingleProcessPrivilege")
    try:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        command = ctypes.c_int(
            _MEMORY_PURGE_LOW_PRIORITY_STANDBY_LIST if low_priority_only
            else _MEMORY_PURGE_STANDBY_LIST
        )
        status = ntdll.NtSetSystemInformation(
            _SYSTEM_MEMORY_LIST_INFORMATION,
            ctypes.byref(command),
            ctypes.sizeof(command),
        )
        if status == 0:
            return True, "standby_purged"
        if status == 0xC0000061:  # STATUS_PRIVILEGE_NOT_HELD
            return False, "需要管理员权限"
        return False, f"NTSTATUS 0x{status & 0xFFFFFFFF:08X}"
    except Exception as exc:  # pragma: no cover
        return False, f"{type(exc).__name__}: {exc}"


def flush_modified_list() -> bool:
    """把"已修改未写回"的页先刷到磁盘，便于随后并入待机/可用。"""
    try:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        command = ctypes.c_int(_MEMORY_FLUSH_MODIFIED_LIST)
        status = ntdll.NtSetSystemInformation(
            _SYSTEM_MEMORY_LIST_INFORMATION,
            ctypes.byref(command),
            ctypes.sizeof(command),
        )
        return status == 0
    except Exception:  # pragma: no cover
        return False


def graceful_close(pid: int, timeout_ms: int) -> bool:
    """向进程的顶层窗口发送 WM_CLOSE，等待其自行退出。

    返回 True 表示进程在超时前已退出。没有可见窗口的进程直接返回 False，
    交由后续 terminate 处理。
    """
    try:
        handles = _visible_windows_of(pid)
    except Exception:  # pragma: no cover - 个别环境无窗口站
        return False
    if not handles:
        return False
    for hwnd in handles:
        try:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        except Exception:  # pragma: no cover
            continue
    deadline = time.time() + max(timeout_ms, 0) / 1000.0
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def terminate_process(
    pid: int,
    expected_create_time: float | None = None,
    graceful_timeout_ms: int = 600,
) -> str:
    """终止单个进程。

    返回结果码：graceful / terminated / killed / gone / access_denied /
    pid_reused / failed。
    """
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return "gone"
    except psutil.AccessDenied:
        return "access_denied"

    if expected_create_time:
        try:
            if abs(proc.create_time() - expected_create_time) > 1.0:
                return "pid_reused"
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return "gone"

    if graceful_close(pid, graceful_timeout_ms):
        return "graceful"

    try:
        proc.terminate()
        proc.wait(timeout=max(graceful_timeout_ms, 100) / 1000.0)
        return "terminated"
    except psutil.NoSuchProcess:
        return "gone"
    except psutil.AccessDenied:
        return "access_denied"
    except psutil.TimeoutExpired:
        pass
    except Exception:  # pragma: no cover - 兜底
        pass

    try:
        proc.kill()
        proc.wait(timeout=1.5)
        return "killed"
    except psutil.NoSuchProcess:
        return "gone"
    except psutil.AccessDenied:
        return "access_denied"
    except Exception:  # pragma: no cover - 兜底
        return "failed"
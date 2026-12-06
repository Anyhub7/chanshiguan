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


def iter_processes() -> list[ProcessInfo]:
    """枚举当前全部进程，单次调用只做一轮快照，失败项直接跳过。"""
    result: list[ProcessInfo] = []
    for proc in psutil.process_iter(
        ["pid", "ppid", "name", "exe", "create_time"], ad_value=None
    ):
        info = proc.info
        pid = info.get("pid")
        if pid is None or pid <= 4:
            # 0=System Idle、4=System，均无用户态句柄
            continue
        try:
            create_time = float(info.get("create_time") or 0.0)
        except (TypeError, ValueError):
            create_time = 0.0
        name = str(info.get("name") or "")
        cmdline = _safe_cmdline(proc) if _maybe_script_host(name) else ()
        result.append(
            ProcessInfo(
                pid=int(pid),
                ppid=int(info.get("ppid") or 0),
                name=name,
                exe=str(info.get("exe") or ""),
                create_time=create_time,
                cmdline=cmdline,
            )
        )
    return result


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


def matches_any_name(name: str, patterns: Iterable[str]) -> bool:
    low = (name or "").lower()
    for pattern in patterns:
        if not pattern:
            continue
        if fnmatch.fnmatchcase(low, pattern.lower()):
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
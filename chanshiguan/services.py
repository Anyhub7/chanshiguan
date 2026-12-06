"""Windows 服务枚举与正规停止。

用于「伴生服务捕获」：有些应用会按需拉起自己的 Windows 服务，父进程是
services.exe，父子关系丢失、也没有可见窗口，常规归属判定抓不到。

两条关键成本结论（本机实测，302 个服务、121 个运行中）：

* ``psutil.win_service_iter()`` 逐条枚举一次约 241 ms，放进 1.5 秒的扫描周期
  就是 16% 占空比，不可接受；
* ``EnumServicesStatusExW`` 一次批量枚举全部服务只要 0.7 ms，而且只在
  "services.exe 出现新子进程"时才调用，平时零开销。

所以这里用批量接口拿 pid -> 服务名，再用 psutil 查单条详情（binpath /
启动类型），单条查询 0.01 ms，只在候选服务上做。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from dataclasses import dataclass

import psutil

# --- Win32 常量 ---
SC_MANAGER_CONNECT = 0x0001
SC_MANAGER_ENUMERATE_SERVICE = 0x0004
SERVICE_QUERY_STATUS = 0x0004
SERVICE_STOP = 0x0020
SERVICE_CONTROL_STOP = 0x00000001
SERVICE_RUNNING = 0x00000004
SERVICE_STOPPED = 0x00000001
SERVICE_WIN32 = 0x00000030
SERVICE_STATE_ALL = 0x00000003
SC_ENUM_PROCESS_INFO = 0
SC_STATUS_PROCESS_INFO = 0
ERROR_MORE_DATA = 234
ERROR_SERVICE_NOT_ACTIVE = 1062
ERROR_SERVICE_DOES_NOT_EXIST = 1060

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)


class SERVICE_STATUS_PROCESS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", wintypes.DWORD),
        ("dwCurrentState", wintypes.DWORD),
        ("dwControlsAccepted", wintypes.DWORD),
        ("dwWin32ExitCode", wintypes.DWORD),
        ("dwServiceSpecificExitCode", wintypes.DWORD),
        ("dwCheckPoint", wintypes.DWORD),
        ("dwWaitHint", wintypes.DWORD),
        ("dwProcessId", wintypes.DWORD),
        ("dwServiceFlags", wintypes.DWORD),
    ]


class ENUM_SERVICE_STATUS_PROCESSW(ctypes.Structure):
    _fields_ = [
        ("lpServiceName", wintypes.LPWSTR),
        ("lpDisplayName", wintypes.LPWSTR),
        ("ServiceStatusProcess", SERVICE_STATUS_PROCESS),
    ]


advapi32.OpenSCManagerW.restype = wintypes.HANDLE
advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
advapi32.OpenServiceW.restype = wintypes.HANDLE
advapi32.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
advapi32.ControlService.restype = wintypes.BOOL
advapi32.ControlService.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(SERVICE_STATUS_PROCESS),
]
advapi32.QueryServiceStatusEx.restype = wintypes.BOOL
advapi32.QueryServiceStatusEx.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.POINTER(SERVICE_STATUS_PROCESS),
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.EnumServicesStatusExW.restype = wintypes.BOOL
advapi32.EnumServicesStatusExW.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
    wintypes.LPCWSTR,
]
advapi32.CloseServiceHandle.restype = wintypes.BOOL
advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]


@dataclass(frozen=True)
class ServiceInfo:
    """一条服务的只读快照。"""

    name: str
    display_name: str = ""
    binpath: str = ""
    start_type: str = ""  # automatic / manual / disabled
    status: str = ""  # running / stopped / ...
    pid: int = 0


def running_service_pids() -> dict[int, str]:
    """运行中的服务：``pid -> 服务名``。一次调用约 0.7 ms。"""
    scm = advapi32.OpenSCManagerW(None, None, SC_MANAGER_ENUMERATE_SERVICE)
    if not scm:
        return {}
    result: dict[int, str] = {}
    try:
        resume = wintypes.DWORD(0)
        while True:
            needed = wintypes.DWORD(0)
            returned = wintypes.DWORD(0)
            buffer = ctypes.create_string_buffer(96 * 1024)
            ok = advapi32.EnumServicesStatusExW(
                scm,
                SC_ENUM_PROCESS_INFO,
                SERVICE_WIN32,
                SERVICE_STATE_ALL,
                ctypes.cast(buffer, ctypes.c_void_p),
                ctypes.sizeof(buffer),
                ctypes.byref(needed),
                ctypes.byref(returned),
                ctypes.byref(resume),
                None,
            )
            if not ok and ctypes.get_last_error() != ERROR_MORE_DATA:
                break
            array = ctypes.cast(
                buffer, ctypes.POINTER(ENUM_SERVICE_STATUS_PROCESSW)
            )
            for index in range(returned.value):
                item = array[index]
                pid = int(item.ServiceStatusProcess.dwProcessId)
                if pid <= 0:
                    continue
                if item.ServiceStatusProcess.dwCurrentState != SERVICE_RUNNING:
                    continue
                result.setdefault(pid, str(item.lpServiceName or ""))
            if ok:
                break
    except OSError:
        pass
    finally:
        advapi32.CloseServiceHandle(scm)
    return result


def service_detail(name: str) -> ServiceInfo | None:
    """查单条服务的启动类型与可执行文件路径（约 0.01 ms）。

    逐项读取而不是 `as_dict()`：psutil 的 `as_dict()` 会顺带查描述，
    个别服务在缺权限或描述缺失时会抛异常，把整条详情一起废掉。
    """
    if not name:
        return None
    try:
        svc = psutil.win_service_get(name)
    except (psutil.Error, OSError, ValueError, AttributeError):
        return None

    def safe(attr: str, default):
        try:
            value = getattr(svc, attr)
            if callable(value):
                value = value()
            return default if value is None else value
        except (psutil.Error, OSError, ValueError, AttributeError):
            return default

    binpath = safe("binpath", "")
    start_type = safe("start_type", "")
    if not binpath or not start_type:
        return None
    try:
        pid = int(safe("pid", 0) or 0)
    except (TypeError, ValueError):
        pid = 0
    return ServiceInfo(
        name=str(safe("name", name) or name),
        display_name=str(safe("display_name", "") or ""),
        binpath=str(binpath),
        start_type=str(start_type),
        status=str(safe("status", "") or ""),
        pid=pid,
    )


def stop_service(name: str, grace_seconds: float = 2.0) -> str:
    """发送正规停止指令并等待，返回结果码。

    ``service_stopped``      已停止（含本来就未运行）
    ``service_stop_timeout`` 超时仍未停止
    ``service_gone``         服务不存在
    ``service_denied``       权限不足或调用失败
    """
    if not name:
        return "service_gone"
    handle_scm = advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not handle_scm:
        return "service_denied"
    handle_svc = None
    try:
        handle_svc = advapi32.OpenServiceW(
            handle_scm, name, SERVICE_STOP | SERVICE_QUERY_STATUS
        )
        if not handle_svc:
            if ctypes.get_last_error() == ERROR_SERVICE_DOES_NOT_EXIST:
                return "service_gone"
            return "service_denied"

        status = SERVICE_STATUS_PROCESS()
        if not advapi32.ControlService(
            handle_svc, SERVICE_CONTROL_STOP, ctypes.byref(status)
        ):
            if ctypes.get_last_error() == ERROR_SERVICE_NOT_ACTIVE:
                return "service_stopped"
            return "service_denied"

        deadline = time.time() + max(0.0, grace_seconds)
        needed = wintypes.DWORD()
        while True:
            if not advapi32.QueryServiceStatusEx(
                handle_svc,
                SC_STATUS_PROCESS_INFO,
                ctypes.byref(status),
                ctypes.sizeof(status),
                ctypes.byref(needed),
            ):
                return "service_denied"
            if status.dwCurrentState == SERVICE_STOPPED:
                return "service_stopped"
            if time.time() >= deadline:
                return "service_stop_timeout"
            time.sleep(0.1)
    except OSError:
        return "service_denied"
    finally:
        if handle_svc:
            advapi32.CloseServiceHandle(handle_svc)
        advapi32.CloseServiceHandle(handle_scm)


def exe_from_binpath(binpath: str) -> str:
    """从服务命令行里取出可执行文件路径。

    ``"C:\\Program Files\\X\\a.exe" -svc --x`` -> ``C:\\Program Files\\X\\a.exe``
    """
    text = (binpath or "").strip()
    if not text:
        return ""
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 1 else text.strip('"')
    lowered = text.lower()
    for suffix in (".exe", ".com"):
        index = lowered.find(suffix)
        if index != -1:
            return text[: index + len(suffix)].strip()
    return text.split(" ")[0]

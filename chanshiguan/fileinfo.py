"""可执行文件的产品身份：读 Windows 版本资源里的 ProductName / CompanyName。

归属判定只靠"目录 + 进程名 + 父子链"会不断遇到特例：更新器装在另一个
目录、插件宿主改用另一个进程名、辅助模块在产品目录外。产品身份是比路径
更稳定的信号——同一套软件的不同组件通常保留同一个 ProductName 或同一家
具体厂商名。这里用 ctypes 直接读版本资源，不依赖 pywin32，也不启动子进程。

结果按 (路径, 修改时间, 大小) 缓存：同一 exe 只读一次，更新后自动失效。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from dataclasses import dataclass
from functools import lru_cache

_IS_WINDOWS = os.name == "nt"

if _IS_WINDOWS:
    _version = ctypes.WinDLL("version", use_last_error=True)
    _version.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
    _version.GetFileVersionInfoSizeW.restype = wt.DWORD
    _version.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID]
    _version.GetFileVersionInfoW.restype = wt.BOOL
    _version.VerQueryValueW.argtypes = [
        wt.LPVOID,
        wt.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wt.UINT),
    ]
    _version.VerQueryValueW.restype = wt.BOOL


@dataclass(frozen=True)
class FileIdentity:
    company: str = ""
    product: str = ""


EMPTY = FileIdentity()


def _query(path: str, key: str) -> str:
    if not _IS_WINDOWS:
        return ""
    try:
        size = _version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not _version.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        length = wt.UINT()
        if not _version.VerQueryValueW(
            buf,
            "\\VarFileInfo\\Translation",
            ctypes.byref(ptr),
            ctypes.byref(length),
        ):
            return ""
        trans = ctypes.cast(ptr, ctypes.POINTER(wt.WORD * 2)).contents
        sub = "\\StringFileInfo\\%04x%04x\\%s" % (trans[0], trans[1], key)
        if not _version.VerQueryValueW(
            buf, sub, ctypes.byref(ptr), ctypes.byref(length)
        ):
            return ""
        if not ptr.value:
            return ""
        return ctypes.wstring_at(ptr.value, length.value).rstrip("\x00")
    except (OSError, ValueError):
        return ""


def _stamp(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
    except OSError:
        return (0, 0)
    return (int(st.st_mtime_ns), int(st.st_size))


@lru_cache(maxsize=4096)
def _read(path: str, _mtime_ns: int, _size: int) -> FileIdentity:
    return FileIdentity(
        company=_query(path, "CompanyName").strip(),
        product=_query(path, "ProductName").strip(),
    )


def identity(path: str) -> FileIdentity:
    """读取一个 exe 的产品身份；路径为空/非 PE/无权限时返回空身份。"""
    if not path:
        return EMPTY
    mtime_ns, size = _stamp(path)
    if not mtime_ns:
        return EMPTY
    try:
        return _read(path, mtime_ns, size)
    except TypeError:  # pragma: no cover - 极老 Python 的 lru_cache 兼容
        return _read.__wrapped__(path, mtime_ns, size)

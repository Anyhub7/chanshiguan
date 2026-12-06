"""数据目录解析。

源码运行与打包运行都保持同一个直觉：程序旁边的 ``data`` 目录。
打包（PyInstaller onedir）时 ``__file__`` 会落在 ``_internal`` 里，
所以必须用 ``sys.executable`` 定位 exe 同级目录，否则日志和数据库
会跑到 ``_internal\\data``，用户根本找不到。
"""

from __future__ import annotations

import os
import sys


def default_data_dir() -> str:
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        target = os.path.join(exe_dir, "data")
        legacy = os.path.join(exe_dir, "_internal", "data")
        # 兼容 1.4.0 及更早版本遗留的数据目录，一次性搬到 exe 同级。
        if not os.path.isdir(target) and os.path.isdir(legacy):
            try:
                os.replace(legacy, target)
            except OSError:
                return legacy
        return target
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
    )


DEFAULT_DATA_DIR = default_data_dir()

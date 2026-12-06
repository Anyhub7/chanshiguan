"""验收样本：一个带真实可见窗口的父应用，它拉起同样带窗口的附属进程。

用于验证"父子依据的附属进程即使自己有窗口，也要随主进程一起清理"，
对应真实案例：同花顺的 hexinhelper.exe。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tkinter as tk


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", required=True)
    args = parser.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    child = subprocess.Popen([sys.executable, os.path.join(here, "fake_window_child.py")])

    root = tk.Tk()
    root.title("铲屎官验收-主窗口")
    root.geometry("360x160")
    root.update()  # 先把窗口真正创建出来，再写记录

    with open(args.record, "w", encoding="utf-8") as fp:
        json.dump({"main": os.getpid(), "child": child.pid}, fp)

    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

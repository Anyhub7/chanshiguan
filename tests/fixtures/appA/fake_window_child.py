"""验收样本：带真实可见窗口的附属子进程。

它有自己的窗口，但归属依据是父子进程（tree），因此应在主进程退出后
被铲屎官清理，而不是因为有窗口就被当成用户独立打开的应用放走。
"""

from __future__ import annotations

import tkinter as tk


def main() -> int:
    root = tk.Tk()
    root.title("铲屎官验收-附属窗口")
    root.geometry("260x120")
    root.update()
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

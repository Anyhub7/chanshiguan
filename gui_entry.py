"""打包入口：PyInstaller 从这里启动桌面界面。"""

from __future__ import annotations

from chanshiguan.gui import main

if __name__ == "__main__":
    raise SystemExit(main())
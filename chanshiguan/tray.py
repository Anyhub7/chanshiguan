"""系统托盘封装。

pystray 在独立线程里跑自己的消息循环，与 tkinter 主线程通过回调通信；
托盘线程内不做任何界面操作，统一转交主线程执行。
"""

from __future__ import annotations

import threading
from typing import Callable

from .branding import make_image


class TrayIcon:
    def __init__(
        self,
        on_show: Callable[[], None],
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
        is_paused: Callable[[], bool],
    ) -> None:
        import pystray

        self._pystray = pystray
        self._on_show = on_show
        self._on_toggle = on_toggle
        self._on_quit = on_quit
        self._is_paused = is_paused
        menu = pystray.Menu(
            pystray.MenuItem("打开铲屎官", self._show, default=True),
            pystray.MenuItem(
                lambda item: "继续监护" if self._is_paused() else "暂停监护",
                self._toggle,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._quit),
        )
        self._icon = pystray.Icon(
            "chanshiguan", make_image(64), "铲屎官 · 进程监护中", menu
        )
        self._thread: threading.Thread | None = None

    # pystray 回调运行在托盘线程，只做转发
    def _show(self, icon=None, item=None) -> None:
        self._on_show()

    def _toggle(self, icon=None, item=None) -> None:
        self._on_toggle()

    def _quit(self, icon=None, item=None) -> None:
        self._on_quit()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._icon.run, daemon=True, name="tray")
        self._thread.start()

    def refresh(self) -> None:
        try:
            self._icon.update_menu()
        except Exception:
            pass

    def set_title(self, text: str) -> None:
        try:
            self._icon.title = text
        except Exception:
            pass

    def stop(self) -> None:
        try:
            self._icon.stop()
        except Exception:
            pass
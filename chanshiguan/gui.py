"""桌面界面：仪表盘、通俗工作日志、进程组、配置与系统托盘。

界面线程只做渲染；监护引擎在自己的后台线程里跑，通过队列把事件交回界面。
关闭窗口不会退出程序，而是收进托盘继续静默监护。
"""

from __future__ import annotations

import argparse
import io
import os
import queue
import shutil
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any

from PIL import Image, ImageTk

from . import __version__
from .branding import png_bytes
from .config import AppChildren, Config, ResourceRule
from .engine import Engine
from .humanize import LEVELS, LogTranslator
from .paths import DEFAULT_DATA_DIR
from .resource_policy import describe as describe_rule
from .store import EventStore
from .winutil import (
    acquire_single_instance,
    current_user,
    focus_existing_window,
    is_admin,
    relaunch_as_admin,
    release_single_instance,
    trim_working_set,
)

BG = "#0f1115"
CARD = "#171a21"
CARD2 = "#1d2129"
BORDER = "#262b36"
TEXT = "#e6e9ef"
MUTED = "#8b95a7"
ACCENT = "#4ade80"
ACCENT_DIM = "#132a1c"
WARN = "#fbbf24"
ERROR = "#f87171"
BLUE = "#60a5fa"
PURPLE = "#a78bfa"

FAMILY = "Microsoft YaHei UI"

STATUS_TEXT = {"active": "监护中", "pending_cleanup": "待清理", "closed": "已归档"}

LOG_LIMIT = 1200


def font(size: int = 10, weight: str = "normal") -> tuple:
    return (FAMILY, size, weight)


def fmt_cpu(value: Any) -> str:
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return "—"


def fmt_mem(mb: Any) -> str:
    try:
        value = float(mb)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "0M"
    if value >= 1024:
        return f"{value / 1024:.1f}G"
    return f"{value:.0f}M"


def fmt_disk(bps: Any) -> str:
    try:
        value = float(bps)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "0"
    if value >= 1024 * 1024:
        return f"{value / 1024 / 1024:.1f}M/s"
    if value >= 1024:
        return f"{value / 1024:.0f}K/s"
    return f"{value:.0f}B/s"


def fmt_duration(seconds: Any) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "0 分 0 秒"
    return f"{total // 60} 分 {total % 60} 秒"


def _enable_dpi_awareness() -> None:
    """让 Tk 使用物理像素，避免高分屏下窗口超出屏幕。"""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class Dashboard:
    def __init__(
        self,
        cfg: Config,
        config_path: str,
        data_dir: str,
        degraded: bool = False,
        start_hidden: bool = True,
    ) -> None:
        self.cfg = cfg
        self.config_path = config_path
        self.data_dir = data_dir
        self.degraded = degraded

        self.store = EventStore(
            os.path.join(data_dir, "chanshiguan.db"),
            cfg.log_retention_days,
            cfg.max_log_mb * 1024 * 1024,
        )
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.translator = LogTranslator()
        self._rule_fingerprint = ""
        self.records: list[tuple[str, str, str, str]] = []
        self.filter = "important"
        self._has_placeholder = False
        self._render_dirty = False

        self.engine: Engine | None = None
        self.engine_thread: threading.Thread | None = None
        self.paused = False
        self._quitting = False
        self._cleaned = 0
        self._reclaimed_mb = 0.0
        self._recent_actions: list[tuple[float, str, str]] = []
        self._groups_state: list[dict[str, Any]] = []
        self._res_rows: list[dict[str, Any]] = []
        self._res_state: dict[str, Any] = {}
        self._groups_seen = 0
        self._last_trim = time.time()
        self._last_reclaim = time.time()
        self._reclaiming = False
        # 后台线程只往队列里放结果，由 _tick 在主线程取出处理：
        # Tkinter 不允许跨线程调用控件，queue 是唯一安全的交接方式。
        self._reclaim_queue: queue.Queue = queue.Queue()
        self.tray = None

        self.root = tk.Tk()
        # 先透明建窗：等所有页面、配色、布局都算完再显形。否则首次唤出会先
        # 露出一帧"白底空壳"，看起来像界面没画出来。
        try:
            self.root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        self.root.title("铲屎官 · 进程监护")
        self.root.configure(bg=BG)
        self._start_geometry = self._center(1040, 700)
        self.root.geometry(self._start_geometry)
        self.root.minsize(680, 430)
        self._apply_icon()
        self._apply_ttk_style()

        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self._start_engine()
        self._start_tray()
        self._rule_fingerprint = self._log_rules_snapshot()

        if start_hidden and self.tray is not None:
            self.root.withdraw()
        else:
            # 首屏：布局计算完成后再显形，避免构建过程被用户看见
            self.root.after_idle(self._reveal_window)

        self._after_ids: dict[str, str] = {}
        self._after_ids["drain"] = self.root.after(120, self._drain_events)
        self._after_ids["tick"] = self.root.after(1000, self._tick)
        self._after_ids["titlebar"] = self.root.after(80, self._darken_titlebar)

    # ---------------------------------------------------------------- 外观

    def _center(self, width: int, height: int) -> str:
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        # 高分屏/小屏上别把窗口开到屏幕外，也别小于可用布局的下限
        width = max(680, min(width, screen_w - 80))
        height = max(430, min(height, screen_h - 120))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        return f"{width}x{height}+{x}+{y}"

    def _apply_icon(self) -> None:
        try:
            big = Image.open(io.BytesIO(png_bytes(128)))
            self._icon_photo = ImageTk.PhotoImage(big)
            self.root.iconphoto(True, self._icon_photo)
            small = Image.open(io.BytesIO(png_bytes(48))).resize((44, 44))
            self._header_photo = ImageTk.PhotoImage(small)
        except Exception:
            self._icon_photo = None
            self._header_photo = None

    def _darken_titlebar(self) -> None:
        """把系统标题栏切成深色，和界面融为一体。"""
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            enabled = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 20, ctypes.byref(enabled), ctypes.sizeof(enabled)
            )
        except Exception:
            pass

    def _apply_ttk_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Groups.Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=30,
            borderwidth=0,
            font=font(10),
        )
        style.configure(
            "Groups.Treeview.Heading",
            background=CARD2,
            foreground=MUTED,
            borderwidth=0,
            relief="flat",
            font=font(9),
        )
        style.map(
            "Groups.Treeview",
            background=[("selected", "#243026")],
            foreground=[("selected", TEXT)],
        )
        style.map("Groups.Treeview.Heading", background=[("active", CARD2)])
        style.configure(
            "Res.Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=26,
            borderwidth=0,
            font=font(9),
        )
        style.configure(
            "Res.Treeview.Heading",
            background=CARD2,
            foreground=MUTED,
            borderwidth=0,
            relief="flat",
            font=font(8),
        )
        style.map(
            "Res.Treeview",
            background=[("selected", "#243026")],
            foreground=[("selected", TEXT)],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=CARD2,
            troughcolor=BG,
            borderwidth=0,
            arrowcolor=MUTED,
        )
        # 细身滚动条：去掉上下箭头、深色槽与滑块，跟卡片融为一体；按需出现，不常驻
        style.layout(
            "Slim.Vertical.TScrollbar",
            [
                (
                    "Vertical.Scrollbar.trough",
                    {
                        "sticky": "ns",
                        "children": [
                            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})
                        ],
                    },
                )
            ],
        )
        style.configure(
            "Slim.Vertical.TScrollbar",
            troughcolor=CARD,
            background="#454f5e",
            bordercolor=BG,
            lightcolor="#3b434f",
            darkcolor="#3b434f",
            borderwidth=0,
            relief="flat",
            gripcount=0,
        )
        style.map(
            "Slim.Vertical.TScrollbar",
            background=[("active", "#5b6473"), ("pressed", "#6c7889")],
        )

    def _card(self, parent: tk.Widget, **kwargs: Any) -> tk.Frame:
        frame = tk.Frame(
            parent,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
            **kwargs,
        )
        return frame

    # ---------------------------------------------------------------- 布局

    def _build(self) -> None:
        self._build_header()

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 16))

        self._build_sidebar(body)

        self.content = tk.Frame(body, bg=BG)
        self.content.pack(side="left", fill="both", expand=True, padx=(16, 0))

        self.pages: dict[str, tk.Frame] = {}
        # 进程视图已并入资源管控：一张表同时看读数、归属和上限，少一个页面少一次刷新
        for key in ("dash", "log", "resource", "config", "about"):
            frame = tk.Frame(self.content, bg=BG)
            frame.place(relx=0, rely=0, relwidth=1, relheight=1)
            self.pages[key] = frame

        self._build_dashboard_page(self.pages["dash"])
        self._build_log_page(self.pages["log"])
        self._build_resource_page(self.pages["resource"])
        self._build_config_page(self.pages["config"])
        self._build_about_page(self.pages["about"])
        self._nav("dash")

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=18, pady=(16, 12))

        left = tk.Frame(header, bg=BG)
        left.pack(side="left")

        if self._header_photo is not None:
            tk.Label(left, image=self._header_photo, bg=BG).pack(side="left", padx=(0, 12))

        titles = tk.Frame(left, bg=BG)
        titles.pack(side="left")
        tk.Label(titles, text="铲屎官", bg=BG, fg=TEXT, font=font(15, "bold")).pack(
            anchor="w"
        )
        tk.Label(
            titles,
            text="应用关掉之后，把它留下的进程收拾干净",
            bg=BG,
            fg=MUTED,
            font=font(9),
        ).pack(anchor="w")

        right = tk.Frame(header, bg=BG)
        right.pack(side="right")

        self.status_pill = tk.Label(
            right,
            text="● 监护中",
            bg=ACCENT_DIM,
            fg=ACCENT,
            font=font(9),
            padx=12,
            pady=5,
        )
        self.status_pill.pack(side="left", padx=(0, 10))

        self.header_reclaim_btn = self._button(right, "腾内存", self._reclaim_memory, accent=True)
        self.header_reclaim_btn.pack(side="left", padx=(0, 8))

        self.pause_btn = self._button(right, "暂停", self.toggle_pause)
        self.pause_btn.pack(side="left", padx=(0, 8))
        self._button(right, "收进托盘", self.hide_to_tray).pack(side="left")

    def _button(
        self,
        parent: tk.Widget,
        text: str,
        command: Any,
        accent: bool = False,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=ACCENT if accent else CARD2,
            fg="#0b1a10" if accent else TEXT,
            activebackground="#22c55e" if accent else BORDER,
            activeforeground="#0b1a10" if accent else TEXT,
            relief="flat",
            bd=0,
            padx=14,
            pady=6,
            cursor="hand2",
            font=font(9, "bold" if accent else "normal"),
        )

    def _build_sidebar(self, parent: tk.Widget) -> None:
        side = tk.Frame(parent, bg=BG, width=220)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)

        stats = self._card(side)
        stats.pack(fill="x", pady=(0, 14))
        tk.Label(stats, text="实时概览", bg=CARD, fg=MUTED, font=font(9)).pack(
            anchor="w", padx=16, pady=(14, 6)
        )
        self.stat_apps = self._stat_row(stats, "正在监护", "0 个应用")
        self.stat_members = self._stat_row(stats, "关联进程", "0 个")
        self.stat_cleaned = self._stat_row(stats, "已清理", "0 个")

        nav = tk.Frame(side, bg=BG)
        nav.pack(fill="x")
        self.nav_buttons: dict[str, tk.Button] = {}
        for key, label in (
            ("dash", "今日看盘"),
            ("log", "工作日志"),
            ("resource", "进程与资源"),
            ("config", "功能配置"),
            ("about", "关于"),
        ):
            btn = tk.Button(
                nav,
                text=f"  {label}",
                anchor="w",
                command=lambda k=key: self._nav(k),
                bg=BG,
                fg=MUTED,
                activebackground=CARD,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                highlightthickness=0,
                takefocus=0,
                padx=12,
                pady=9,
                cursor="hand2",
                font=font(10),
            )
            btn.pack(fill="x", pady=2)
            self.nav_buttons[key] = btn

        foot = tk.Frame(side, bg=BG)
        foot.pack(side="bottom", fill="x", pady=(12, 0))
        tk.Label(
            foot,
            text=f"v{__version__} · {'管理员' if not self.degraded else '普通权限'}",
            bg=BG,
            fg=MUTED,
            font=font(8),
        ).pack(anchor="w")

    def _stat_row(self, parent: tk.Widget, label: str, value: str) -> tk.Label:
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", padx=16, pady=3)
        tk.Label(row, text=label, bg=CARD, fg=MUTED, font=font(9)).pack(side="left")
        value_label = tk.Label(row, text=value, bg=CARD, fg=TEXT, font=font(11, "bold"))
        value_label.pack(side="right")
        return value_label

    def _nav(self, key: str) -> None:
        self.current_page = key
        for name, btn in self.nav_buttons.items():
            btn.configure(
                bg=CARD if name == key else BG,
                fg=TEXT if name == key else MUTED,
            )
        self.pages[key].tkraise()
        if key == "resource":
            self._layout_resource_body()

    # ---------------------------------------------------------------- 日志页

    # ---------------------------------------------------------------- 今日看盘

    def _ui_set(self, widget: Any, **options: Any) -> bool:
        """只在值真的变化时 configure，避免每秒把所有控件重画一遍。"""
        changed = False
        for key, value in options.items():
            try:
                if str(widget.cget(key)) == str(value):
                    continue
                widget.configure(**{key: value})
                changed = True
            except Exception:
                continue
        return changed

    def _note_ui_error(self, where: str, exc: Exception) -> None:
        """刷新异常写进 ui_errors.log，同一位置 60 秒只记一次，别把日志刷爆。"""
        now = time.time()
        if now - getattr(self, "_ui_error_at", 0.0) < 60.0:
            return
        self._ui_error_at = now
        try:
            import traceback

            path = os.path.join(self.data_dir, "ui_errors.log")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')} {where}: {exc}\n"
                    + traceback.format_exc()
                    + "\n"
                )
        except Exception:
            pass

    def _build_dashboard_page(self, page: tk.Frame) -> None:
        """启动默认页：先回答"它在替我做啥"，再让用户决定要不要管更多。

        整页放进竖向滚动容器：窗口压到 760×520 也能一路滚到底，
        宽度不够时 KPI 自动从 4 列降到 2 列/1 列，字号与说明同步收小。
        """
        canvas = tk.Canvas(page, bg=BG, highlightthickness=0, bd=0)
        vbar = self._thin_vbar(page, canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(fill="both", expand=True)
        self.dash_canvas = canvas
        self.dash_vbar = vbar

        body = tk.Frame(canvas, bg=BG)
        self.dash_body = body
        self.dash_window = canvas.create_window((0, 0), window=body, anchor="nw")

        def _sync_region(_event: Any = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            self._toggle_dash_vbar()

        body.bind("<Configure>", _sync_region)
        canvas.bind("<Configure>", self._on_dash_resize)
        canvas.bind_all("<MouseWheel>", self._dash_on_wheel, add="+")
        self._bind_dash_wheel(canvas)

        head = tk.Frame(body, bg=BG)
        head.pack(fill="x", pady=(0, 10))
        title_box = tk.Frame(head, bg=BG)
        title_box.pack(side="left")
        tk.Label(title_box, text="今日看盘", bg=BG, fg=TEXT, font=font(12, "bold")).pack(
            anchor="w"
        )
        self.dash_sub = tk.Label(
            title_box, text="", bg=BG, fg=MUTED, font=font(9)
        )
        self.dash_sub.pack(anchor="w", pady=(3, 0))
        self.dash_refresh_label = tk.Label(
            head, text="每秒自动刷新", bg=CARD2, fg=MUTED, font=font(8), padx=10, pady=4
        )
        self.dash_refresh_label.pack(side="right")

        # ---- 四个结论型数字
        kpi_frame = tk.Frame(body, bg=BG)
        self.dash_kpi_frame = kpi_frame
        kpi_frame.pack(fill="x")
        self.dash_kpi: list[dict[str, Any]] = []
        specs = (
            ("正在监护", "0", "个应用 · 0 个进程", "", ACCENT),
            ("本次运行清掉残留", "0", "个进程", "", BLUE),
            ("本次运行腾出内存", "0", "MB", "", WARN),
            ("受控规则", "0", "条", "", PURPLE),
        )
        for label, num, unit, note, color in specs:
            card = self._card(kpi_frame)
            accent_bar = tk.Frame(card, bg=color, width=3, bd=0)
            accent_bar.place(x=0, y=0, relheight=1.0)
            inner = tk.Frame(card, bg=CARD)
            inner.pack(fill="both", expand=True, padx=13, pady=10)
            tk.Label(inner, text=label, bg=CARD, fg=MUTED, font=font(9)).pack(anchor="w")
            num_row = tk.Frame(inner, bg=CARD)
            num_row.pack(anchor="w", pady=(4, 0))
            num_label = tk.Label(num_row, text=num, bg=CARD, fg=TEXT, font=font(22, "bold"))
            num_label.pack(side="left")
            unit_label = tk.Label(num_row, text=unit, bg=CARD, fg=MUTED, font=font(9))
            unit_label.pack(side="left", padx=(5, 0))
            note_label = tk.Label(inner, text=note, bg=CARD, fg="#6f7a8c", font=font(8))
            note_label.pack(anchor="w", pady=(4, 0))
            self.dash_kpi.append(
                {
                    "card": card,
                    "num": num_label,
                    "unit": unit_label,
                    "note": note_label,
                    "color": color,
                }
            )

        # ---- 内存水位 + 最近动作
        mid = tk.Frame(body, bg=BG)
        self.dash_mid = mid
        mid.pack(fill="x", pady=(10, 10))

        mem_card = self._card(mid)
        self.dash_mem_card = mem_card
        tk.Label(mem_card, text="系统内存水位", bg=CARD, fg=TEXT, font=font(10, "bold")).pack(
            anchor="w", padx=14, pady=(12, 0)
        )
        self.dash_mem_total = tk.Label(mem_card, text="", bg=CARD, fg=MUTED, font=font(8))
        self.dash_mem_total.place(relx=1.0, x=-14, y=14, anchor="ne")
        big_row = tk.Frame(mem_card, bg=CARD)
        big_row.pack(fill="x", padx=14, pady=(6, 0))
        self.dash_mem_big = tk.Label(
            big_row, text="0.0", bg=CARD, fg=ACCENT, font=font(20, "bold")
        )
        self.dash_mem_big.pack(side="left")
        self.dash_mem_big_unit = tk.Label(big_row, text="GB 可用", bg=CARD, fg=MUTED, font=font(9))
        self.dash_mem_big_unit.pack(side="left", padx=(5, 0))
        self.dash_mem_detail = tk.Label(big_row, text="", bg=CARD, fg=MUTED, font=font(8), justify="right")
        self.dash_mem_detail.pack(side="right")

        self.dash_mem_bar = tk.Canvas(
            mem_card, bg=CARD, height=14, highlightthickness=0, bd=0
        )
        self.dash_mem_bar.pack(fill="x", padx=14, pady=(10, 0))
        self.dash_mem_bar.bind("<Configure>", lambda _e: self._draw_dash_mem_bar())
        self.dash_mem_legend = tk.Frame(mem_card, bg=CARD)
        self.dash_mem_legend.pack(fill="x", padx=14, pady=(8, 0))
        legend_items = (("已用", "#4a5568"), ("可用", "#2f3a48"))
        self.dash_legend_labels: list[tk.Label] = []
        for text, color in legend_items:
            item = tk.Frame(self.dash_mem_legend, bg=CARD)
            item.pack(side="left", padx=(0, 14))
            tk.Frame(item, bg=color, width=8, height=8).pack(side="left", pady=2)
            lab = tk.Label(item, text=text, bg=CARD, fg=MUTED, font=font(8))
            lab.pack(side="left", padx=(4, 0))
            self.dash_legend_labels.append(lab)
        self.dash_mem_hint = tk.Label(
            mem_card,
            text="待机缓存可用「腾内存」转为可用；前台窗口的进程不会被回收",
            bg=CARD,
            fg="#6f7a8c",
            font=font(8),
            justify="left",
        )
        self.dash_mem_hint.pack(anchor="w", padx=14, pady=(8, 0))
        self.dash_mem_extra = tk.Label(
            mem_card, text="", bg=CARD, fg="#6f7a8c", font=font(8), justify="left"
        )
        self.dash_mem_extra.pack(anchor="w", padx=14, pady=(4, 12))

        tl_card = self._card(mid)
        self.dash_tl_card = tl_card
        tk.Label(tl_card, text="最近动作", bg=CARD, fg=TEXT, font=font(10, "bold")).pack(
            anchor="w", padx=14, pady=(12, 4)
        )
        self.dash_tl_rows: list[dict[str, Any]] = []
        for _ in range(5):
            row = tk.Frame(tl_card, bg=CARD)
            time_label = tk.Label(row, text="", bg=CARD, fg="#5f6a7c", font=font(8), width=6, anchor="w")
            time_label.pack(side="left")
            dot = tk.Label(row, text="●", bg=CARD, fg=MUTED, font=font(8))
            dot.pack(side="left", padx=(0, 6))
            text_label = tk.Label(row, text="", bg=CARD, fg="#c9d0dc", font=font(8), anchor="w", justify="left")
            text_label.pack(side="left", fill="x", expand=True)
            self.dash_tl_rows.append({"frame": row, "time": time_label, "dot": dot, "text": text_label})
        self.dash_tl_hint = tk.Label(
            tl_card, text="点条目可到工作日志看详情", bg=CARD, fg="#6f7a8c", font=font(8)
        )
        self.dash_tl_hint.pack(anchor="w", padx=14, pady=(6, 12))

        # ---- 受控清单
        ctrl_card = self._card(body)
        ctrl_card.pack(fill="x", pady=(10, 0))
        self.dash_ctrl_card = ctrl_card
        ctrl_head = tk.Frame(ctrl_card, bg=CARD)
        ctrl_head.pack(fill="x", padx=14, pady=(12, 0))
        tk.Label(ctrl_head, text="受控清单", bg=CARD, fg=TEXT, font=font(10, "bold")).pack(side="left")
        self.dash_ctrl_hint = tk.Label(
            ctrl_head, text="实测 vs 上限", bg=CARD, fg=MUTED, font=font(8)
        )
        self.dash_ctrl_hint.pack(side="right")

        header = tk.Frame(ctrl_card, bg=CARD)
        self.dash_ctrl_header = header
        header.pack(fill="x", padx=14, pady=(8, 0))
        self.dash_ctrl_head_name = tk.Label(
            header, text="程序", bg=CARD, fg="#6f7a8c", font=font(8), anchor="w", width=24
        )
        self.dash_ctrl_head_name.pack(side="left")
        self.dash_ctrl_head_count = tk.Label(
            header, text="实例", bg=CARD, fg="#6f7a8c", font=font(8), anchor="w", width=4
        )
        self.dash_ctrl_head_count.pack(side="left", padx=(0, 8))
        self.dash_ctrl_head_value = tk.Label(
            header, text="实测 / 上限", bg=CARD, fg="#6f7a8c", font=font(8), anchor="w", width=14
        )
        self.dash_ctrl_head_value.pack(side="left")
        self.dash_ctrl_bar_head = tk.Label(
            header, text="占用", bg=CARD, fg="#6f7a8c", font=font(8), anchor="w"
        )
        self.dash_ctrl_bar_head.pack(side="left", fill="x", expand=True, padx=(10, 10))
        self.dash_ctrl_head_state = tk.Label(
            header, text="状态", bg=CARD, fg="#6f7a8c", font=font(8), anchor="w", width=7
        )
        self.dash_ctrl_head_state.pack(side="right")

        self.dash_ctrl_rows: list[dict[str, Any]] = []
        for _ in range(4):
            row = tk.Frame(ctrl_card, bg=CARD)
            state = tk.Label(row, text="", bg=CARD, fg=MUTED, font=font(8), padx=7, pady=2)
            state.pack(side="right")
            name = tk.Label(row, text="", bg=CARD, fg=TEXT, font=font(9), anchor="w", width=24)
            name.pack(side="left")
            count = tk.Label(row, text="", bg=CARD, fg=MUTED, font=font(8), anchor="w", width=4)
            count.pack(side="left", padx=(0, 8))
            value = tk.Label(row, text="", bg=CARD, fg="#aab4c6", font=font(8), anchor="w", width=14)
            value.pack(side="left")
            bar = tk.Canvas(row, bg=CARD, height=8, highlightthickness=0, bd=0)
            bar.pack(side="left", fill="x", expand=True, padx=(10, 10))
            self.dash_ctrl_rows.append(
                {"frame": row, "name": name, "count": count, "value": value, "bar": bar, "state": state}
            )
        self.dash_ctrl_more = tk.Label(
            ctrl_card, text="", bg=CARD, fg="#6f7a8c", font=font(8), anchor="w"
        )
        self.dash_ctrl_more.pack(fill="x", padx=14, pady=(8, 12))

        # ---- 底部动作
        actions = tk.Frame(
            body, bg=CARD, highlightbackground=BORDER, highlightthickness=1, bd=0
        )
        self.dash_actions = actions
        actions.pack(fill="x", pady=(10, 4))
        self.dash_reclaim_btn = self._button(actions, "腾内存", self._reclaim_memory, accent=True)
        self.dash_reclaim_btn.pack(side="left", padx=10, pady=9)
        self.dash_release_btn = self._button(actions, "一键解除全部限制", self._release_all_limits)
        self.dash_release_btn.pack(side="left", pady=9)
        self.dash_switch_label = tk.Label(
            actions, text="资源管控 ● 已开启", bg=CARD, fg=MUTED, font=font(8), cursor="hand2"
        )
        self.dash_switch_label.pack(side="right", padx=12)
        self.dash_switch_label.bind("<Button-1>", lambda _e: self._toggle_resource_control())

        self._bind_dash_wheel(body)
        self._dash_cols = 0
        self._dash_compact = None
        self._dash_visible_rows = 0
        self._drain_dash_queue = None

    # ---------------------------------------------------------------- 今日看盘：自适应

    def _toggle_dash_vbar(self) -> None:
        canvas = getattr(self, "dash_canvas", None)
        bar = getattr(self, "dash_vbar", None)
        if canvas is None or bar is None or not canvas.winfo_exists():
            return
        try:
            need = self.dash_body.winfo_height() > canvas.winfo_height() + 2
        except Exception:
            return
        if need and not bar.winfo_ismapped():
            height = max(24, canvas.winfo_height() - 4)
            bar.place(in_=canvas, relx=1.0, rely=0, x=-1, y=2, width=7, height=height, anchor="ne")
        elif not need and bar.winfo_ismapped():
            bar.place_forget()
            canvas.yview_moveto(0.0)

    def _bind_dash_wheel(self, widget: Any) -> None:
        """Tk 的 bind_all 在部分 Windows 主题下收不到子控件上的滚轮，
        这里给看盘页每个子控件直接绑一份，保证鼠标停在卡片/文字上也能滚。"""
        try:
            widget.bind("<MouseWheel>", self._dash_on_wheel, add="+")
        except Exception:
            pass
        for child in widget.winfo_children():
            self._bind_dash_wheel(child)

    def _dash_on_wheel(self, event: Any) -> None:
        canvas = getattr(self, "dash_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        if getattr(self, "current_page", "") != "dash":
            return
        try:
            if not canvas.winfo_viewable():
                return
        except Exception:
            return
        if self.dash_body.winfo_height() <= canvas.winfo_height():
            return
        canvas.yview_scroll(-1 * int(event.delta / 120), "units")

    def _on_dash_resize(self, event: Any) -> None:
        canvas = self.dash_canvas
        canvas.itemconfigure(self.dash_window, width=max(1, event.width - 10))
        # 拖动窗口时 Configure 是逐像素来的：先只更新宽度，布局合并到 50ms 后做一次，
        # 避免每像素都重排 KPI/卡片，拖起来一顿一顿。
        self._dash_resize_pending = (event.width, event.height)
        job = getattr(self, "_dash_resize_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass
        self._dash_resize_job = self.root.after(50, self._apply_dash_resize)

    def _apply_dash_resize(self) -> None:
        self._dash_resize_job = None
        width, height = getattr(self, "_dash_resize_pending", (0, 0))
        if width <= 1:
            return
        self._layout_dashboard(width, height)
        self.dash_body.update_idletasks()
        self.dash_canvas.configure(scrollregion=self.dash_canvas.bbox("all"))
        self._toggle_dash_vbar()

    def _layout_dashboard(self, width: int, height: int) -> None:
        """按宽度/高度重排：列数、字号、可见行数一起收，绝不让文字互相压住。"""
        if width <= 1:
            return
        cols = 4 if width >= 880 else (2 if width >= 468 else 1)
        compact = cols < 4
        tiny = cols == 1
        for idx in range(4):
            self.dash_kpi_frame.grid_columnconfigure(idx, weight=1 if idx < cols else 0)
        for idx, item in enumerate(self.dash_kpi):
            item["card"].grid(
                row=idx // cols, column=idx % cols, sticky="nsew", padx=3, pady=3
            )
            item["num"].configure(font=font(18 if compact else 22, "bold"))
            if tiny:
                item["note"].configure(wraplength=max(120, width - 40))
            else:
                item["note"].configure(wraplength=max(120, width // cols - 60))

        # 中间两栏：宽度够就并排，不够就上下摞
        side_by_side = width >= 820
        if side_by_side:
            self.dash_mem_card.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
            self.dash_tl_card.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
            self.dash_mid.grid_columnconfigure(0, weight=4)
            self.dash_mid.grid_columnconfigure(1, weight=3)
            self.dash_mid.grid_rowconfigure(0, weight=1)
        else:
            self.dash_mem_card.grid(row=0, column=0, sticky="nsew")
            self.dash_tl_card.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
            self.dash_mid.grid_columnconfigure(0, weight=1)
            self.dash_mid.grid_columnconfigure(1, weight=0)

        # 可见行数跟着高度走：矮窗口少显示几行，其余靠滚动补齐
        tl_rows = 5 if height >= 700 else (4 if height >= 600 else 3)
        for idx, row in enumerate(self.dash_tl_rows):
            if idx < tl_rows:
                row["frame"].pack(fill="x", padx=14, pady=3)
            else:
                row["frame"].pack_forget()
        # 名字列跟着窗口收，窄窗口别让名字把数值挤出去
        name_width = 24 if width >= 880 else (20 if width >= 620 else 17)
        self.dash_ctrl_head_name.configure(width=name_width)
        for row in self.dash_ctrl_rows:
            row["name"].configure(width=name_width)

        ctrl_rows = 4 if height >= 660 else 3
        for idx, row in enumerate(self.dash_ctrl_rows):
            if idx < ctrl_rows:
                row["frame"].pack(fill="x", padx=14, pady=5)
            else:
                row["frame"].pack_forget()
        self.dash_ctrl_visible_rows = ctrl_rows

        # 窄窗口先收起进度条与"实例"列，保住名字和上限这两条关键信息
        show_bar = width >= 700
        for row in self.dash_ctrl_rows:
            if show_bar:
                row["count"].pack(side="left", padx=(0, 8))
                row["bar"].pack(side="left", fill="x", expand=True, padx=(10, 10))
            else:
                row["count"].pack_forget()
                row["bar"].pack_forget()
        if show_bar:
            self.dash_ctrl_head_count.pack(side="left", padx=(0, 8))
            self.dash_ctrl_head_value.pack(side="left")
            self.dash_ctrl_bar_head.pack(side="left", fill="x", expand=True, padx=(10, 10))
            self.dash_ctrl_bar_head.configure(text="占用")
        else:
            self.dash_ctrl_head_count.pack_forget()
            self.dash_ctrl_head_value.pack_forget()
            self.dash_ctrl_bar_head.configure(text="实测 / 上限")

        if width < 620:
            self.dash_reclaim_btn.pack_forget()
            self.dash_release_btn.pack_forget()
            self.dash_switch_label.pack_forget()
            self.dash_reclaim_btn.pack(side="top", anchor="w", padx=10, pady=(9, 4))
            self.dash_release_btn.pack(side="top", anchor="w", padx=10, pady=(0, 9))
            self.dash_switch_label.pack(side="top", anchor="w", padx=10, pady=(0, 9))
        else:
            self.dash_reclaim_btn.pack_forget()
            self.dash_release_btn.pack_forget()
            self.dash_switch_label.pack_forget()
            self.dash_reclaim_btn.pack(side="left", padx=10, pady=9)
            self.dash_release_btn.pack(side="left", pady=9)
            self.dash_switch_label.pack(side="right", padx=12)

        self.dash_ctrl_hint.configure(text="实测 vs 上限 · 点行看进程页" if width >= 700 else "实测 / 上限")
        self._dash_cols = cols
        self._dash_compact = compact
        self._dash_visible_rows = tl_rows
        self._draw_dash_mem_bar()
        # 只重排布局，不在这里重算业务数据：拖动窗口每一像素都触发 Configure，
        # 以前每次 resize 都跑一遍 _refresh_dashboard，越拖越卡，数据还会闪。
        # 数据由 _tick 每秒统一刷新。

    def _draw_dash_mem_bar(self) -> None:
        bar = getattr(self, "dash_mem_bar", None)
        if bar is None:
            return
        width = bar.winfo_width()
        height = bar.winfo_height()
        if width <= 4:
            return
        total = max(1.0, float(getattr(self, "_mem_total_mb", 1024.0)))
        used = float(getattr(self, "_mem_used_mb", 0.0))
        standby = float(getattr(self, "_mem_standby_mb", 0.0))
        used_ratio = min(1.0, max(0.0, used / total))
        standby_ratio = min(1.0 - used_ratio, max(0.0, standby / total))
        signature = (width, height, round(used_ratio, 4), round(standby_ratio, 4))
        if getattr(bar, "_last_signature", None) == signature:
            return
        bar._last_signature = signature
        bar.delete("all")
        bar.create_rectangle(0, 0, width, height, fill="#2f3a48", outline="")
        x_used = int(width * used_ratio)
        if x_used > 0:
            bar.create_rectangle(0, 0, x_used, height, fill="#4a5568", outline="")
        if standby_ratio > 0:
            x_st = min(width, x_used + int(width * standby_ratio))
            bar.create_rectangle(x_used, 0, x_st, height, fill=WARN, outline="")

    def _refresh_dashboard_resource_data(self) -> None:
        """看盘页只取资源快照，不渲染整张表。

        以前看盘页复用「进程与资源」页的 _res_rows，但那份数据只有切到资源页
        才会更新；停在看盘页时受控清单/告警一直是上次的快照，和任务管理器对不上。
        """
        manager = getattr(self.engine, "resources", None) if self.engine else None
        state: dict[str, Any] = {}
        if manager is not None:
            try:
                state = manager.snapshot()
            except Exception:
                state = {}
        self._res_state = state
        self._dash_res_rows = list(state.get("rows") or [])

    def _refresh_dashboard(self) -> None:
        if not hasattr(self, "dash_kpi"):
            return
        apps = 0
        members = 0
        try:
            if self.engine is not None:
                apps = int(self.engine.active_group_count())
                members = sum(len(g.get("members") or []) for g in self._groups_state)
        except Exception:
            apps = members = 0
        self._ui_set(self.dash_kpi[0]["num"], text=str(apps))
        self._ui_set(self.dash_kpi[0]["unit"], text=f"个应用 · {members} 个进程")
        self._ui_set(
            self.dash_kpi[0]["note"],
            text=(
                "、".join(
                    (g.get("root_name") or "").rsplit(".exe", 1)[0]
                    for g in self._groups_state[:2]
                    if g.get("root_name")
                )

            ) or "还没有应用进入监护",
        )
        self._ui_set(self.dash_kpi[1]["num"], text=str(self._cleaned))
        self._ui_set(self.dash_kpi[1]["unit"], text="个进程")
        self._ui_set(self.dash_kpi[1]["note"], text="关掉主程序后顺手收走的辅助进程")

        reclaimed = float(getattr(self, "_reclaimed_mb", 0.0))
        if reclaimed >= 1024:
            self._ui_set(self.dash_kpi[2]["num"], text=f"{reclaimed / 1024:.1f}")
            self._ui_set(self.dash_kpi[2]["unit"], text="GB")
        else:
            self._ui_set(self.dash_kpi[2]["num"], text=f"{reclaimed:.0f}")
            self._ui_set(self.dash_kpi[2]["unit"], text="MB")
        self._ui_set(
            self.dash_kpi[2]["note"],
            text="工作集回收 + 待机缓存" if reclaimed else "点「腾内存」试一下",
        )

        rules_on = sum(1 for r in self.cfg.resource_rules if r.enabled)
        warnings = int(self._res_state.get("warnings") or 0)
        self._ui_set(self.dash_kpi[3]["num"], text=str(rules_on))
        if rules_on == 0:
            self._ui_set(self.dash_kpi[3]["unit"], text="条")
        elif warnings:
            self._ui_set(self.dash_kpi[3]["unit"], text=f"条 · {warnings} 条超阈值")
        else:
            self._ui_set(self.dash_kpi[3]["unit"], text="条 · 全部生效")
        self._ui_set(
            self.dash_kpi[3]["note"],
            text=(
                f"{self.cfg.resource_rules[0].app}"
                + (f" 等 {rules_on} 条" if rules_on > 1 else "")
            ) if rules_on else "还没建规则",
        )

        # 内存水位
        try:
            import psutil

            mem = psutil.virtual_memory()
            total_mb = mem.total / 1048576.0
            avail_mb = mem.available / 1048576.0
            used_mb = max(0.0, total_mb - avail_mb)
        except Exception:
            total_mb, avail_mb, used_mb = 0.0, 0.0, 0.0
        standby_mb = float(getattr(self, "_mem_standby_mb", 0.0))
        self._mem_total_mb, self._mem_used_mb, self._mem_avail_mb = total_mb, used_mb, avail_mb
        self._ui_set(self.dash_mem_big, text=f"{avail_mb / 1024:.1f}")
        self._ui_set(self.dash_mem_total, text=f"{total_mb / 1024:.1f} GB 总量")
        pct = int(avail_mb / total_mb * 100) if total_mb else 0
        self._ui_set(
            self.dash_mem_detail,
            text=f"已用 {used_mb / 1024:.1f} GB（{100 - pct}%）" + (f"\n待机缓存 {standby_mb:.0f} MB 可腾" if standby_mb else ""),
        )
        if len(self.dash_legend_labels) >= 2:
            self._ui_set(self.dash_legend_labels[0], text=f"已用 {used_mb / 1024:.1f}GB")
            self._ui_set(self.dash_legend_labels[1], text=f"可用 {avail_mb / 1024:.1f}GB")
        reclaim = float(getattr(self, "_reclaimed_mb", 0.0))
        head_line = (
            f"本次运行已腾出 {reclaim:.0f} MB" if reclaim
            else "本次运行还没腾过；内存紧张时点下面「腾内存」"
        )
        self._ui_set(
            self.dash_mem_extra,
            text=head_line + "\n点「进程与资源」按占用排序，把大内存户逐个限住",
        )
        self._draw_dash_mem_bar()

        # 最近动作：只留"值得看"的，成员进出的碎碎念归到工作日志
        skip_words = ("新增关联进程", "已自行退出", "已归档", "已收进托盘")
        interesting = [
            a for a in self._recent_actions
            if a[2] != "muted" and not any(w in a[1] for w in skip_words)
        ]
        # 换行宽度按卡片真实宽度算（窗口刚变过时宽度才 1，下一轮刷新自动补上）
        try:
            tl_wrap = max(120, self.dash_tl_card.winfo_width() - 92)
            mem_wrap = max(150, self.dash_mem_card.winfo_width() - 40)
            if tl_wrap != getattr(self, "_dash_tl_wrap", 0):
                self._dash_tl_wrap = tl_wrap
                for item in self.dash_tl_rows:
                    item["text"].configure(wraplength=tl_wrap)
            if mem_wrap != getattr(self, "_dash_mem_wrap", 0):
                self._dash_mem_wrap = mem_wrap
                for widget in ("dash_mem_hint", "dash_mem_extra", "dash_mem_detail"):
                    target = getattr(self, widget, None)
                    if target is not None:
                        target.configure(wraplength=mem_wrap)
        except Exception:
            pass

        recent = list(reversed(interesting[-4:]))
        for idx, row in enumerate(self.dash_tl_rows):
            if idx < len(recent):
                ts, text, level = recent[idx]
                if not row["frame"].winfo_manager():
                    row["frame"].pack(fill="x", padx=14, pady=3)
                self._ui_set(row["time"], text=time.strftime("%H:%M", time.localtime(ts)))
                self._ui_set(row["dot"], fg=LEVELS.get(level, MUTED))
                shown_text = text.replace("施加资源限制：", "限 ").replace(" · 后台优先", "")
                shown_text = shown_text if len(shown_text) <= 30 else shown_text[:29] + "…"
                self._ui_set(row["text"], text=shown_text)
            elif row["frame"].winfo_manager():
                row["frame"].pack_forget()
        self._ui_set(
            self.dash_tl_hint,
            text="点条目可到工作日志看详情" if recent else "今天还没需要我出手，一切正常",
        )

        # 受控清单
        self._refresh_dash_controls()

        enabled = bool(self.cfg.resource_control_enabled)
        self._ui_set(
            self.dash_switch_label,
            text=f"资源管控 ● {'已开启' if enabled else '已关闭'}",
            fg=ACCENT if enabled else WARN,
        )
        paused = getattr(self, "paused", False)
        now = time.localtime()
        self._ui_set(
            self.dash_sub,
            text=f"{now.tm_mon}月{now.tm_mday}日 周{'一二三四五六日'[now.tm_wday]} · "
            + ("已暂停监护" if paused else "监护中 · 每秒自动刷新"),
        )

    def _merge_controlled_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """把同一规则的组/子簇/单进程合并成一条看盘清单。

        快照同时包含 group、cluster、proc 三种行。直接逐行渲染会把同一规则下的
        msedgewebview2 拆成 3 条，记忆里看起来像“重复”；组行已经覆盖整组时，
        再把它组内的同名子簇加一遍还会重复计内存。这里以规则 key 归并，并跳过
        已被组行覆盖的子簇。
        """
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        others: list[dict[str, Any]] = []
        for row in rows:
            if not row.get("rule_app") or row.get("idle"):
                continue
            key = (str(row.get("rule_app") or "").lower(), self._path_key(row.get("rule_path")))
            if row.get("kind") == "group":
                groups.setdefault(key, []).append(row)
            else:
                others.append(row)
        covered: set[str] = set()
        for bucket in groups.values():
            for row in bucket:
                for name in (row.get("app"), row.get("group_name")):
                    if name:
                        covered.add(str(name).lower())
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for row in [r for bucket in groups.values() for r in bucket] + others:
            key = (str(row.get("rule_app") or "").lower(), self._path_key(row.get("rule_path")))
            if row.get("kind") != "group":
                owner = str(row.get("group_name") or "").lower()
                if owner and owner in covered:
                    continue
            bucket = merged.get(key)
            if bucket is None:
                bucket = dict(row)
                bucket["count"] = int(row.get("count") or row.get("targets") or row.get("members") or 1)
                bucket["mem_mb"] = float(row.get("mem_mb") or 0.0)
                bucket["warn"] = list(row.get("warn") or [])
                bucket["relaxed"] = bool(row.get("relaxed"))
                merged[key] = bucket
                continue
            bucket["count"] = int(bucket.get("count") or 1) + int(
                row.get("count") or row.get("targets") or row.get("members") or 1
            )
            bucket["mem_mb"] = float(bucket.get("mem_mb") or 0.0) + float(row.get("mem_mb") or 0.0)
            bucket["relaxed"] = bool(bucket.get("relaxed")) and bool(row.get("relaxed"))
            for item in row.get("warn") or []:
                if item not in bucket["warn"]:
                    bucket["warn"].append(item)
        return list(merged.values())

    def _refresh_dash_controls(self) -> None:
        """受控清单：按规则归并，只列真正设了上限的目标，按“离上限多近”排序。"""
        rows = self._merge_controlled_rows(
            list(getattr(self, "_dash_res_rows", None) or getattr(self, "_res_rows", []))
        )
        rules: dict[tuple[str, str], Any] = {}
        fallback: dict[str, Any] = {}
        for rule in self.cfg.resource_rules:
            key = (rule.app.lower(), self._path_key(rule.path))
            rules[key] = rule
            fallback.setdefault(rule.app.lower(), rule)
        ranked: list[tuple[float, dict[str, Any], Any]] = []
        for row in rows:
            key = (str(row.get("rule_app") or "").lower(), self._path_key(row.get("rule_path")))
            rule = rules.get(key) or fallback.get(str(row.get("rule_app") or "").lower())
            cap = float(getattr(rule, "mem_mb", 0) or 0)
            mem = float(row.get("mem_mb") or 0)
            ratio = (mem / cap) if cap else 0.0
            ranked.append((ratio, row, rule))
        ranked.sort(key=lambda item: item[0], reverse=True)
        visible = min(len(self.dash_ctrl_rows), getattr(self, "dash_ctrl_visible_rows", 4))
        for idx, slot in enumerate(self.dash_ctrl_rows[:visible]):
            if idx < len(ranked):
                ratio, row, rule = ranked[idx]
                cap = float(getattr(rule, "mem_mb", 0) or 0)
                mem = float(row.get("mem_mb") or 0)
                if not slot["frame"].winfo_manager():
                    slot["frame"].pack(fill="x", padx=14, pady=5)
                self._ui_set(slot["name"], text=str(row.get("app") or ""))
                self._ui_set(slot["count"], text=f"×{int(row.get('count') or 1)}")
                self._ui_set(
                    slot["value"],
                    text=f"{mem:.0f} / {cap:.0f} MB" if cap else describe_rule(rule),
                )
                color = ERROR if ratio >= 0.95 else (WARN if ratio >= 0.8 else ACCENT)
                self._draw_ratio_bar(slot["bar"], ratio, color)
                warn = bool(row.get("warn"))
                relaxed = bool(row.get("relaxed"))
                self._ui_set(
                    slot["state"],
                    text="已放开" if relaxed else ("逼近上限" if ratio >= 0.9 else ("有告警" if warn else "已限住")),
                    bg=ACCENT_DIM if relaxed or ratio < 0.9 else "#2b1a1a",
                    fg=ACCENT if relaxed or ratio < 0.9 else ERROR,
                )
            else:
                if slot["frame"].winfo_manager():
                    slot["frame"].pack_forget()
        extra = len(ranked) - visible
        self._ui_set(
            self.dash_ctrl_more,
            text=(f"其余 {extra} 项受控目标在「进程与资源」里查看" if extra > 0 else
                  ("全部受控目标都在这里" if ranked else "还没有受控进程：到「进程与资源」给程序设个上限")
                 ),
        )

    @staticmethod
    def _draw_ratio_bar(canvas: tk.Canvas, ratio: float, color: str) -> None:
        width = canvas.winfo_width()
        if width <= 4:
            canvas.update_idletasks()
            width = canvas.winfo_width()
        if width <= 4:
            return
        height = max(6, canvas.winfo_height())
        signature = (width, height, round(min(1.0, max(0.0, ratio)), 4), color)
        if getattr(canvas, "_last_ratio_signature", None) == signature:
            return
        canvas._last_ratio_signature = signature
        canvas.delete("all")
        canvas.create_rectangle(0, 0, width, height, fill="#232a35", outline="")
        filled = int(width * min(1.0, max(0.0, ratio)))
        if filled > 0:
            canvas.create_rectangle(0, 0, filled, height, fill=color, outline="")

    def _build_log_page(self, page: tk.Frame) -> None:
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(0, 10))

        tk.Label(bar, text="工作日志", bg=BG, fg=TEXT, font=font(12, "bold")).pack(
            side="left"
        )
        tk.Label(
            bar, text="用大白话记录每一次监护和清理", bg=BG, fg=MUTED, font=font(9)
        ).pack(side="left", padx=(10, 0))

        self._button(bar, "导出", self.export_log).pack(side="right")
        self._button(bar, "清空", self.clear_log).pack(side="right", padx=(0, 8))

        filters = tk.Frame(bar, bg=BG)
        filters.pack(side="right", padx=(0, 14))
        self.filter_buttons: dict[str, tk.Button] = {}
        for key, label in (
            ("important", "重要"),
            ("all", "全部"),
            ("cleanup", "清理"),
            ("error", "异常"),
        ):
            btn = tk.Button(
                filters,
                text=label,
                command=lambda k=key: self._set_filter(k),
                bg=CARD if key == "important" else BG,
                fg=TEXT if key == "important" else MUTED,
                activebackground=CARD,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                padx=10,
                pady=4,
                cursor="hand2",
                font=font(9),
            )
            btn.pack(side="left", padx=2)
            self.filter_buttons[key] = btn

        card = self._card(page)
        card.pack(fill="both", expand=True)

        self.log_text = tk.Text(
            card,
            bg=CARD,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            wrap="word",
            padx=16,
            pady=12,
            font=font(10),
            spacing1=2,
            spacing3=6,
            state="disabled",
        )
        scroll = ttk.Scrollbar(
            card, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar"
        )
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", pady=8)
        self.log_text.pack(side="left", fill="both", expand=True)

        for level, color in LEVELS.items():
            self.log_text.tag_configure(level, foreground=color)
        self.log_text.tag_configure("time", foreground="#565e6d")
        self.log_text.tag_configure("app", foreground="#93c5fd")
        self._render_logs()

    def _set_filter(self, key: str) -> None:
        self.filter = key
        for name, btn in self.filter_buttons.items():
            btn.configure(
                bg=CARD if name == key else BG,
                fg=TEXT if name == key else MUTED,
            )
        self._render_logs()

    def _match_filter(self, level: str, category: str) -> bool:
        if self.filter == "all":
            return True
        if self.filter == "error":
            return level == "error"
        if self.filter == "cleanup":
            return category == "cleanup"
        return level != "muted"

    def _render_logs(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.tag_configure("hint", foreground="#5b6472", spacing1=12)
        shown = 0
        # 最新的显示在最上方
        for clock, text, level, category in reversed(self.records):
            if not self._match_filter(level, category):
                continue
            self.log_text.insert("end", f"{clock}  ", "time")
            self.log_text.insert("end", f"{text}\n", level)
            shown += 1
        self._has_placeholder = False
        if shown == 0 and not self.records:
            self.log_text.insert(
                "end",
                "还没有记录。\n打开任意一个带界面的程序，这里会实时显示它的监护与清理过程。",
                "hint",
            )
            self._has_placeholder = True
        self.log_text.configure(state="disabled")
        self.log_text.see("1.0")

    def _log_rules_snapshot(self) -> str:
        """每次启动把"规则集合指纹 + 清单"记进库，并与上一次启动比对。

        规则若在两次运行之间被动过（外部改写、从备份恢复、升级脚本失误），
        这里会留下一条 `rules_changed`，明确写出"旧指纹/新指纹/规则清单"，
        不再出现"重启后规则莫名其妙换了目标"却查无实据的情况。
        """
        from .audit import fingerprint, summary

        rules = list(getattr(self.cfg, "resource_rules", []) or [])
        current = fingerprint(rules)
        text = summary(rules)
        previous = None
        try:
            rows = self.store.by_event("rules_snapshot", 1)
            previous = rows[0] if rows else None
        except Exception:
            previous = None
        try:
            self.store.log(
                "rules_snapshot",
                result=current,
                basis="startup",
                detail=f"{len(rules)} 条：{text}",
            )
            if previous and previous.get("result") and previous["result"] != current:
                self.store.log(
                    "rules_changed",
                    result=current,
                    basis="startup",
                    detail=(
                        f"规则集合在两次运行之间发生变化：旧 {previous['result']}（{previous.get('detail') or ''}）"
                        f" → 新 {current}（{len(rules)} 条：{text}）"
                    ),
                )
        except Exception:
            pass
        if previous and previous.get("result") and previous["result"] != current:
            self._append_log(
                f"规则集合已变化：旧 {previous['result']} → 新 {current}"
                f"（当前 {len(rules)} 条：{text}）",
                "warn",
            )
        return current

    def _append_log(self, text: str, level: str, category: str = "general") -> None:
        clock = time.strftime("%H:%M:%S")
        self.records.append((clock, text, level, category))
        # 首页时间线：任何一条日志都进最近动作，最多留 20 条
        try:
            now = time.time()
            if any(a[1] == text and now - a[0] < 90 for a in self._recent_actions[-4:]):
                pass  # 同一句话短时间重复（多个实例同时施限）只在时间线上留一条
            else:
                self._recent_actions.append((now, text, level))
                if len(self._recent_actions) > 20:
                    del self._recent_actions[:-20]
        except AttributeError:
            pass
        if len(self.records) > LOG_LIMIT:
            self.records = self.records[-LOG_LIMIT:]
            # 环形缓冲满了以后不再逐条全量重绘，交给调用方合并成一次。
            self._render_dirty = True
            return
        if not self._match_filter(level, category):
            return
        self.log_text.configure(state="normal")
        if self._has_placeholder:
            self.log_text.delete("1.0", "end")
            self._has_placeholder = False
        at_top = self.log_text.yview()[0] <= 0.02
        # 新记录插到最上方：先留换行，再插正文，最后插时间，保证标签各自生效
        self.log_text.insert("1.0", "\n")
        self.log_text.insert("1.0", text, level)
        self.log_text.insert("1.0", f"{clock}  ", "time")
        self.log_text.configure(state="disabled")
        if at_top:
            self.log_text.see("1.0")

    def clear_log(self) -> None:
        self.records.clear()
        self._render_logs()

    def export_log(self) -> None:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(self.data_dir, "exports", f"工作日志_{stamp}.csv")
        try:
            saved = self.store.export_csv(path)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc), parent=self.root)
            return
        messagebox.showinfo("导出完成", f"已导出到：\n{saved}", parent=self.root)

    # ---------------------------------------------------------------- 进程页

    def _build_groups_page(self, page: tk.Frame) -> None:
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(0, 10))
        tk.Label(bar, text="进程视图", bg=BG, fg=TEXT, font=font(12, "bold")).pack(
            side="left"
        )
        tk.Label(
            bar,
            text="每个应用一组，退出后自动清理组内残留",
            bg=BG,
            fg=MUTED,
            font=font(9),
        ).pack(side="left", padx=(10, 0))

        card = self._card(page)
        card.pack(fill="both", expand=True)

        columns = ("app", "pid", "members", "status", "started")
        self.tree = ttk.Treeview(
            card,
            columns=columns,
            show="headings",
            style="Groups.Treeview",
            selectmode="browse",
        )
        headings = {
            "app": "应用",
            "pid": "主进程 PID",
            "members": "关联进程",
            "status": "状态",
            "started": "开始监护",
        }
        widths = {"app": 260, "pid": 120, "members": 100, "status": 120, "started": 120}
        for key in columns:
            self.tree.heading(key, text=headings[key], anchor="w")
            self.tree.column(key, width=widths[key], anchor="w", stretch=key == "app")

        scroll = ttk.Scrollbar(
            card, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar"
        )
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", pady=8)
        self.tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)

        self.empty_hint = tk.Label(
            card,
            text="还没有监护记录。打开任意一个带界面的程序试试。",
            bg=CARD,
            fg=MUTED,
            font=font(9),
        )

    def _refresh_groups(self) -> None:
        if self.engine is None:
            return
        state = self.engine.snapshot_state()
        self._groups_state = state
        # 进程视图已并入资源管控页：没有旧列表时只更新左侧统计，不再维护多余的表格
        if hasattr(self, "tree"):
            self.tree.delete(*self.tree.get_children())
            for group in state:
                self.tree.insert(
                    "",
                    "end",
                    values=(
                        group["root_name"],
                        group["root_pid"],
                        len(group["members"]),
                        STATUS_TEXT.get(group["status"], group["status"]),
                        group["created"],
                    ),
                )
            if state:
                self.empty_hint.place_forget()
            else:
                self.empty_hint.place(relx=0.5, rely=0.45, anchor="center")

        members = sum(len(g["members"]) for g in state)
        self._ui_set(self.stat_apps, text=f"{self.engine.active_group_count()} 个应用")
        self._ui_set(self.stat_members, text=f"{members} 个")

    # ---------------------------------------------------------------- 资源页

    def _build_resource_page(self, page: tk.Frame) -> None:
        # 整页放进竖向滚动容器：窗口再矮也能滚到编辑器，且绝不出现横向滚动条
        canvas = tk.Canvas(page, bg=BG, highlightthickness=0, bd=0)
        vbar = self._thin_vbar(page, canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        # 画布始终占满整页宽度，滚动条浮在右边缘：显隐不改变内容宽度，
        # 否则"显示→内容变窄→重新排版→又不需要→隐藏"会来回抖成死循环
        canvas.pack(fill="both", expand=True)
        self.res_page_vbar = vbar
        body = tk.Frame(canvas, bg=BG)
        window = canvas.create_window((0, 0), window=body, anchor="nw")
        self.res_canvas = canvas
        self.res_body = body

        def _sync_region(_event: Any = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            self._toggle_res_page_vbar()

        def _sync_width(event: Any) -> None:
            canvas.itemconfigure(window, width=event.width)
            self._layout_resource_body()
            self._toggle_res_page_vbar()

        body.bind("<Configure>", _sync_region)
        canvas.bind("<Configure>", _sync_width)
        canvas.bind_all("<MouseWheel>", self._res_on_wheel, add="+")

        bar = tk.Frame(body, bg=BG)
        bar.pack(fill="x", pady=(0, 8))
        self.res_bar = bar

        tk.Label(bar, text="资源管控", bg=BG, fg=TEXT, font=font(12, "bold")).pack(side="left")
        self.res_subtitle = tk.Label(
            bar,
            text="CPU/内存＝硬限 · 磁盘/GPU/网络＝降权监测",
            bg=BG,
            fg=MUTED,
            font=font(9),
        )
        self.res_subtitle.pack(side="left", padx=(10, 0))

        self.res_sample_pill = tk.Label(
            bar,
            text=f"采样 {self.cfg.resource_sample_seconds:g}s",
            bg=CARD2,
            fg=MUTED,
            font=font(8),
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.res_sample_pill.pack(side="right", padx=(8, 0))
        self.res_sample_pill.bind("<Button-1>", lambda _e: self._nav("config"))

        self.res_pill = tk.Label(
            bar,
            text="● 已开启",
            bg=ACCENT_DIM,
            fg=ACCENT,
            font=font(9),
            padx=12,
            pady=4,
            cursor="hand2",
        )
        self.res_pill.pack(side="right")
        self.res_pill.bind("<Button-1>", lambda _e: self._toggle_resource_control())

        kpi = tk.Frame(body, bg=BG)
        self.res_kpi_frame = kpi
        kpi.pack(fill="x", pady=(0, 8))
        self.res_kpi: dict[str, tuple[tk.Label, tk.Label]] = {}
        for index, (key, title, sub) in enumerate(
            (
                ("controlled", "受控应用", "暂无应用受控"),
                ("rules", "启用规则", "点右侧新建"),
                ("warnings", "当前告警", "均在阈值内"),
                ("throttled", "累计冻结", "未开启冻结"),
            )
        ):
            card = self._card(kpi)
            card.grid(row=0, column=index, sticky="nsew", padx=(0, 8) if index < 3 else 0)
            kpi.columnconfigure(index, weight=1, uniform="kpi")
            line = tk.Frame(card, bg=CARD)
            line.pack(fill="x", padx=10, pady=6)
            tk.Label(line, text=title, bg=CARD, fg=MUTED, font=font(8)).pack(side="left")
            value = tk.Label(line, text="0", bg=CARD, fg=TEXT, font=font(12, "bold"))
            value.pack(side="left", padx=(6, 6))
            note = tk.Label(line, text=sub, bg=CARD, fg=MUTED, font=font(8))
            note.pack(side="left")
            self.res_kpi[key] = (value, note)

        # 底部编辑区先占位，保证窗口缩小或未最大化时也始终可见（表格让出高度）
        tail = tk.Frame(body, bg=BG)
        tail.pack(side="bottom", fill="x")

        toolbar = tk.Frame(body, bg=BG)
        self.res_toolbar = toolbar
        toolbar.pack(fill="x", pady=(0, 6))
        tk.Label(toolbar, text="搜索", bg=BG, fg=MUTED, font=font(9)).pack(side="left")
        self.res_filter_var = tk.StringVar()
        search = tk.Entry(
            toolbar,
            textvariable=self.res_filter_var,
            bg=CARD,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            width=18,
            font=font(9),
        )
        search.pack(side="left", ipady=4, padx=(6, 10))
        self.res_filter_var.trace_add("write", lambda *_a: self._schedule_res_refresh())
        self.res_only_controlled = tk.BooleanVar(value=False)
        tk.Checkbutton(
            toolbar,
            text="只看受控",
            variable=self.res_only_controlled,
            command=self._refresh_resource_page,
            bg=BG,
            fg=TEXT,
            selectcolor=BG,
            activebackground=BG,
            activeforeground=TEXT,
            font=font(9),
            bd=0,
            highlightthickness=0,
        ).pack(side="left")
        self.res_count_label = tk.Label(toolbar, text="", bg=BG, fg=MUTED, font=font(8))
        self.res_count_label.pack(side="right")
        self.res_release_btn = self._button(
            toolbar, "解除全部限制", self._release_all_limits, accent=False
        )
        self.res_release_btn.pack(side="right", padx=(0, 10))
        self.res_memory_btn = self._button(
            toolbar, "腾内存", self._reclaim_memory, accent=True
        )
        self.res_memory_btn.pack(side="right", padx=(0, 6))

        table_card = self._card(body)
        table_card.pack(fill="both", expand=True)

        columns = ("target", "pid", "cpu", "mem", "disk", "gpu", "constraint")
        self.res_tree = ttk.Treeview(
            table_card,
            columns=columns,
            show="headings",
            style="Res.Treeview",
            selectmode="browse",
        )
        headings = {
            "target": "进程 / 应用组",
            "pid": "PID",
            "cpu": "CPU",
            "mem": "内存",
            "disk": "磁盘",
            "gpu": "GPU",
            "constraint": "约束",
        }
        widths = {"target": 176, "pid": 58, "cpu": 56, "mem": 74, "disk": 74, "gpu": 48, "constraint": 200}
        anchors = {"target": "w", "pid": "e", "cpu": "e", "mem": "e", "disk": "e", "gpu": "e", "constraint": "w"}
        sortable = {"target", "pid", "cpu", "mem", "disk", "gpu"}
        self._res_sort: tuple[str, bool] = ("name", False)
        self._res_headings = headings
        for key in columns:
            self.res_tree.heading(
                key,
                text=headings[key],
                anchor=anchors[key],
                command=(lambda k=key: self._sort_resource(k)) if key in sortable else "",
            )
            self.res_tree.column(
                key, width=widths[key], anchor=anchors[key], stretch=key == "constraint"
            )
        self.res_tree.tag_configure("warn", foreground=WARN)
        self.res_tree.tag_configure("throttle", foreground="#60a5fa")
        self.res_tree.tag_configure("idle", foreground=MUTED)
        self.res_tree.tag_configure("plain", foreground="#c9d1d9")
        self.res_tree.tag_configure("cluster", foreground="#9aa5b1")
        self.res_tree.tag_configure("system", foreground="#7d858f")
        self.res_tree.bind("<<TreeviewSelect>>", self._on_res_select)
        self.res_tree.bind("<Configure>", self._fit_res_columns)
        self.res_tree.bind("<Configure>", lambda _e: self._toggle_res_tree_vbar(), add="+")

        scroll = self._thin_vbar(table_card, self.res_tree.yview)
        self.res_tree_vbar = scroll
        self.res_tree.configure(yscrollcommand=scroll.set)
        self._res_table_card = table_card
        # 表格铺满整张卡片，滚动条浮在右边缘（place），显隐不再改变表格宽度
        table_card.rowconfigure(0, weight=1)
        table_card.columnconfigure(0, weight=1)
        self.res_tree.grid(row=0, column=0, sticky="nsew", padx=(8, 9), pady=(7, 7))
        scroll.place_forget()

        editor = self._card(tail)
        editor.pack(fill="x", pady=(8, 0))
        self.res_editor_card = editor

        self.res_app_var = tk.StringVar()
        self.res_cpu_var = tk.StringVar(value="0")
        self.res_mem_var = tk.StringVar(value="0")
        self.res_gpu_var = tk.StringVar(value="0")
        self.res_net_var = tk.StringVar(value="0")
        self.res_duty_var = tk.StringVar(value="不冻结")
        self.res_bg_var = tk.BooleanVar(value=True)
        self.res_relax_var = tk.BooleanVar(value=True)
        self.res_block_var = tk.BooleanVar(value=False)
        self.res_enabled_var = tk.BooleanVar(value=True)

        head = tk.Frame(editor, bg=CARD)
        head.pack(fill="x", padx=14, pady=(8, 4))
        self.res_editor_title = tk.Label(
            head, text="规则：点上方任一行", bg=CARD, fg=TEXT, font=font(10, "bold")
        )
        self.res_editor_title.pack(side="left")
        tk.Label(head, text="目标", bg=CARD, fg=MUTED, font=font(9)).pack(
            side="left", padx=(14, 6)
        )
        self.res_app_entry = tk.Entry(
            head,
            textvariable=self.res_app_var,
            bg=BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            width=20,
            font=font(9),
            # readonly/disabled 状态在 Windows 默认主题下会用系统白底，
            # 而我们文字是浅色 → 白底白字看不见。这里显式把两种状态也染成深色。
            readonlybackground=BG,
            disabledbackground=BG,
            disabledforeground=TEXT,
            selectbackground=BORDER,
            selectforeground=TEXT,
        )
        self.res_app_entry.pack(side="left", ipady=4)
        # 目标只读：永远等于当前选中行。手打名字曾被刷新时序盖掉、把限制写到
        # 另一个同名/上一行的进程上（"我明明限的 WeChatAppEx，怎么限了别人"）。
        self.res_app_entry.configure(state="readonly")
        self.res_state_label = tk.Label(
            head, text="未选择", bg=CARD, fg=MUTED, font=font(8)
        )
        self.res_state_label.pack(side="left", padx=(8, 0))
        # 归属/路径在这个位置补上：进程视图并进来之后，选中一行就能看到它属于谁、装在哪
        self.res_detail = tk.Label(head, text="", bg=CARD, fg=MUTED, font=font(8), anchor="w")
        self.res_detail.pack(side="left", padx=(10, 0))

        # 表单：两行两列，标签与输入框同排，提示只留一行短句，保证最小窗口也不撑高
        form = tk.Frame(editor, bg=CARD)
        form.pack(fill="x", padx=14, pady=(2, 0))
        for col in (0, 1, 2, 3):
            form.columnconfigure(col, weight=1 if col in (1, 3) else 0)
        self._res_field(form, 0, 0, "CPU 上限 %", self.res_cpu_var, 8)
        self._res_field(form, 0, 2, "内存上限 MB", self.res_mem_var, 8)
        self._res_field(form, 1, 0, "GPU 告警 %", self.res_gpu_var, 8)
        self._res_field(form, 1, 2, "连接告警", self.res_net_var, 8)

        # 定锚路径：留空就是"同名进程全受限"，填上就只限这条路径/目录下的，
        # 避免各家都叫 updater.exe 的进程互相串（重启后限制跑到别的进程）。
        self.res_path_var = tk.StringVar()
        path_row = tk.Frame(editor, bg=CARD)
        path_row.pack(fill="x", padx=14, pady=(4, 0))
        tk.Label(
            path_row, text="限定路径", bg=CARD, fg=MUTED, font=font(9)
        ).pack(side="left")
        tk.Entry(
            path_row,
            textvariable=self.res_path_var,
            bg=BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            font=font(8),
        ).pack(side="left", fill="x", expand=True, padx=(6, 8), ipady=3)
        self.res_path_hint = tk.Label(
            path_row, text="留空＝同名进程全受限", bg=CARD, fg=MUTED, font=font(8)
        )
        self.res_path_hint.pack(side="left")
        # 老规则：点一下就把选中行的目录钉上去，免得被人同名进程串走
        self._button(path_row, "钉住", self._pin_res_path, accent=False).pack(
            side="left", padx=(8, 0)
        )

        foot = tk.Frame(editor, bg=CARD)
        foot.pack(fill="x", padx=14, pady=(4, 8))
        # 按钮先 pack（占位优先），窗口再窄也只会挤左边的说明，不会把按钮挤出可视区
        for text, command, accent, pad in (
            ("↓", lambda: self._move_resource_rule(1), False, (0, 4)),
            ("↑", lambda: self._move_resource_rule(-1), False, (0, 4)),
            ("删除", self._delete_resource_rule, False, (0, 6)),
            ("保存", self._save_resource_rule, True, (0, 0)),
        ):
            btn = self._button(foot, text, command, accent=accent)
            btn.pack(side="right", padx=pad)
            if text == "保存":
                self.res_save_btn = btn
        duty_wrap = tk.Frame(foot, bg=CARD)
        duty_wrap.pack(side="left")
        self.res_duty_wrap = duty_wrap
        tk.Label(duty_wrap, text="超限动作", bg=CARD, fg=MUTED, font=font(9)).pack(side="left")
        # 用 tk.OptionMenu 而不是 ttk.Combobox：ttk 在 Windows 原生主题下不接受
        # 自定义底色，readonly 会回到系统白底，跟浅色文字叠在一起等同隐形。
        duty = tk.OptionMenu(
            duty_wrap,
            self.res_duty_var,
            "不冻结",
            "GPU 超限时冻结",
            "连接超限时冻结",
        )
        duty.configure(
            bg=CARD2,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=font(9),
            width=14,
            anchor="w",
        )
        menu = duty["menu"]
        menu.configure(
            bg=CARD,
            fg=TEXT,
            activebackground=ACCENT_DIM,
            activeforeground=TEXT,
            font=font(9),
            bd=0,
        )
        duty.pack(side="left", padx=(6, 12))
        for var, label in (
            (self.res_relax_var, "允许放开"),
            (self.res_block_var, "禁止运行"),
            (self.res_bg_var, "降权"),
            (self.res_enabled_var, "启用"),
        ):
            tk.Checkbutton(
                foot,
                text=label,
                variable=var,
                bg=CARD,
                fg=TEXT,
                selectcolor=BG,
                activebackground=CARD,
                activeforeground=TEXT,
                font=font(9),
                bd=0,
                highlightthickness=0,
            ).pack(side="left", padx=(0, 12))
        self.res_hint = tk.Label(
            editor,
            text="0＝不限；允许放开＝宽裕时解限；禁止运行＝出现即结束",
            bg=CARD,
            fg=MUTED,
            font=font(8),
            anchor="w",
        )
        self.res_hint.pack(fill="x", padx=14, pady=(0, 6))

        self.res_error = tk.Label(editor, text="", bg=CARD, fg=ERROR, font=font(8), anchor="w")

        legend = tk.Frame(tail, bg=BG)
        self.res_legend = legend
        legend.pack(fill="x", pady=(6, 0))
        for color, text in (
            (ACCENT, "CPU/内存＝硬限"),
            (WARN, "磁盘/GPU/网络＝软降+监测"),
            ("#60a5fa", "冻结＝实验性，默认关"),
        ):
            tk.Label(legend, text="●", bg=BG, fg=color, font=font(8)).pack(side="left")
            tk.Label(legend, text=text, bg=BG, fg=MUTED, font=font(8)).pack(
                side="left", padx=(2, 14)
            )

        self._res_rows: list[dict[str, Any]] = []
        self._res_row_by_iid: dict[str, dict[str, Any]] = {}
        self._res_selected_row: dict[str, Any] = {}
        self._res_edit_index: int = -1
        self._res_selected_app: str = ""
        self._refresh_resource_page()
        self.root.after_idle(self._layout_resource_body)

    def _thin_vbar(self, parent: tk.Widget, command: Any) -> ttk.Scrollbar:
        """细身滚动条：无箭头、深色槽，出现在右侧不抢眼。"""
        return ttk.Scrollbar(
            parent, orient="vertical", command=command, style="Slim.Vertical.TScrollbar"
        )

    def _toggle_res_page_vbar(self) -> None:
        """整页滚动条按需显隐：浮在画布右边缘，显隐不改内容宽度（否则会抖成死循环）。"""
        canvas = getattr(self, "res_canvas", None)
        bar = getattr(self, "res_page_vbar", None)
        if canvas is None or bar is None or not canvas.winfo_exists():
            return
        try:
            need = self.res_body.winfo_height() > canvas.winfo_height() + 2
        except Exception:
            return
        if need and not bar.winfo_ismapped():
            height = max(24, canvas.winfo_height() - 4)
            bar.place(in_=canvas, relx=1.0, rely=0, x=-1, y=2, width=7, height=height, anchor="ne")
        elif not need and bar.winfo_ismapped():
            bar.place_forget()
            canvas.yview_moveto(0.0)

    def _toggle_res_tree_vbar(self) -> None:
        """表格滚动条按需显隐：浮在表格右边缘，显隐不改表格宽度。"""
        tree = getattr(self, "res_tree", None)
        bar = getattr(self, "res_tree_vbar", None)
        if tree is None or bar is None or not tree.winfo_exists():
            return
        try:
            first, last = tree.yview()
        except Exception:
            return
        need = (last - first) < 0.999
        card = getattr(self, "_res_table_card", None) or tree.master
        if need and not bar.winfo_ismapped():
            height = max(24, card.winfo_height() - 14)
            bar.place(in_=card, relx=1.0, rely=0, x=-4, y=7, width=9, height=height, anchor="ne")
        elif not need and bar.winfo_ismapped():
            bar.place_forget()

    def _res_on_wheel(self, event: Any) -> None:
        """只在资源页可见且内容超出可视区时才接管滚轮，避免影响其它页。"""
        canvas = getattr(self, "res_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        if getattr(self, "current_page", "") != "resource":
            return
        try:
            visible = canvas.winfo_viewable()
        except Exception:
            visible = False
        if not visible:
            return
        height = self.res_body.winfo_height()
        if height <= canvas.winfo_height():
            return
        canvas.yview_scroll(-1 * int(event.delta / 120), "units")

    def _layout_resource_body(self) -> None:
        """按窗口高度分配表格行数：先决定哪些块显示，再把剩下的高度全给表格。

        不再用"估算 chrome"的写法——每块的实际高度直接从控件读，窗口放大缩小时
        表格能吃满剩余空间，不会出现底部一大片空黑。
        """
        canvas = getattr(self, "res_canvas", None)
        tree = getattr(self, "res_tree", None)
        if canvas is None or tree is None:
            return
        height = canvas.winfo_height()
        width = canvas.winfo_width()
        if height <= 1:
            return
        # 布局只跟窗口尺寸有关；每秒数据刷新不重复算 reqheight/重排，
        # 否则表格和整页会被反复测量、挤压，界面看着就“卡”。
        signature = (height, width)
        if (
            getattr(self, "_res_layout_signature", None) == signature
            and getattr(self, "_res_rows_shown", 0)
        ):
            return
        self._res_layout_signature = signature

        kpi_frame = getattr(self, "res_kpi_frame", None)
        want_kpi = height >= 620
        if kpi_frame is not None and want_kpi != getattr(self, "_res_kpi_visible", None):
            self._res_kpi_visible = want_kpi
            if want_kpi:
                if hasattr(self, "res_toolbar"):
                    kpi_frame.pack(fill="x", pady=(0, 8), before=self.res_toolbar)
            else:
                kpi_frame.pack_forget()

        # 很矮的窗口先收图例、再收提示行，把高度让给表格和编辑器
        legend = getattr(self, "res_legend", None)
        want_legend = height >= 640
        if legend is not None and want_legend != getattr(self, "_res_legend_visible", None):
            self._res_legend_visible = want_legend
            if want_legend:
                legend.pack(fill="x", pady=(6, 0))
            else:
                legend.pack_forget()

        hint = getattr(self, "res_hint", None)
        want_hint = height >= 640
        if hint is not None and want_hint != getattr(self, "_res_hint_visible", None):
            self._res_hint_visible = want_hint
            if want_hint:
                hint.pack(fill="x", padx=14, pady=(0, 6))
            else:
                hint.pack_forget()

        fixed = 12
        for widget, visible in (
            (getattr(self, "res_bar", None), True),
            (kpi_frame, want_kpi),
            (getattr(self, "res_toolbar", None), True),
            (getattr(self, "res_editor_card", None), True),
            (legend, bool(want_legend)),
            (hint, bool(want_hint)),
        ):
            if widget is None or not visible:
                continue
            fixed += int(widget.winfo_reqheight()) + 8
        table_px = max(160, height - fixed)
        rows = max(5, int((table_px - 34) / 26))
        if rows != getattr(self, "_res_rows_shown", 0):
            self._res_rows_shown = rows
            tree.configure(height=rows)
        self.root.after_idle(self._toggle_res_tree_vbar)
        self.root.after_idle(self._toggle_res_page_vbar)
        # 窄窗口下 KPI 卡片与统计文字都收紧：只留数字/行数
        compact = width < 940
        if compact != getattr(self, "_res_kpi_compact", None):
            self._res_kpi_compact = compact
            for _value, note in getattr(self, "res_kpi", {}).values():
                if compact:
                    note.pack_forget()
                else:
                    note.pack(side="left")
        self._res_compact_width = compact

    def _reclaim_memory(self) -> None:
        """一键腾内存：回收后台进程工作集 + 清空待机缓存。

        两个动作都只是"把物理页框还给系统"，进程数据一个不丢，之后访问按需
        软缺页回来；前台有可见窗口的程序不在回收范围内，避免用户正在用的
        东西卡一下。整趟约 1~2 秒，放后台线程跑，界面不卡。
        """
        if getattr(self, "_reclaiming", False):
            return
        self._reclaiming = True
        for btn in (self.res_memory_btn, getattr(self, "dash_reclaim_btn", None),
                    getattr(self, "header_reclaim_btn", None)):
            if btn is not None:
                try:
                    btn.configure(text="腾内存中…", state="disabled")
                except Exception:
                    pass
        self._res_error("")

        def work() -> None:
            stats: dict = {}
            error = ""
            try:
                from . import memory as memory_tools

                excluded = list(getattr(self.cfg, "global_exclusions", []) or []) + list(
                    getattr(self.cfg, "protected_processes", []) or []
                )
                stats = memory_tools.reclaim(min_mb=24, exclude_names=excluded)
            except Exception as exc:  # pragma: no cover - 兜底
                error = f"{type(exc).__name__}: {exc}"
            self._reclaim_queue.put((dict(stats), error))

        threading.Thread(target=work, daemon=True).start()

    def _reclaim_done(self, stats: dict, error: str) -> None:
        self._reclaiming = False
        for btn in (self.res_memory_btn, getattr(self, "dash_reclaim_btn", None),
                    getattr(self, "header_reclaim_btn", None)):
            if btn is not None:
                try:
                    btn.configure(text="腾内存", state="normal")
                except Exception:
                    pass
        if error or not stats:
            self._res_error(f"腾内存失败：{error or '没有返回结果'}")
            self._hint(f"腾内存失败：{error or '没有返回结果'}")
            return
        from . import memory as memory_tools

        message = memory_tools.describe(stats)
        self._reclaimed_mb = float(getattr(self, "_reclaimed_mb", 0.0)) + float(stats.get("gain_mb") or 0.0)
        self._append_log(message, "good" if stats.get("gain_mb") else "muted")
        self._res_error("")
        # 顶部按钮在任何页都能点，结果必须给一个全页可见的回执（状态栏），
        # 不能只写资源页里的标签，否则在别的页点完像没反应。
        self._hint(message)
        try:
            self.res_state_label.configure(
                text=message, fg=ACCENT if stats.get("gain_mb") else MUTED
            )
        except Exception:
            pass

    def _res_error(self, text: str) -> None:
        """错误提示平时不占位置，只有出错时才出现，免得挤掉表格高度。"""
        self.res_error.configure(text=text)
        if text:
            if not self.res_error.winfo_ismapped():
                self.res_error.pack(fill="x", padx=14, pady=(4, 8))
        else:
            self.res_error.pack_forget()

    def _constraint_cell(self, text: str) -> str:
        """约束列按当前列宽裁剪：先按「·」合并同侧条件，超宽才省略，绝不出横向滚动条。

        完整规则在选中该行时由编辑器与详情行给出，列表里只求一眼看懂主限制。
        """
        text = str(text or "仅监测")
        # 兼容旧快照/旧配置里遗留的长前缀：先归一成短句，避免排序时被当成
        # 未知条件丢到最后，最后只剩“后台 …”。
        text = text.replace("已放开全部限制；紧张时恢复：", "放行中·")
        text = text.replace("后台优先", "后台").replace("MB", "M")
        try:
            width = int(self.res_tree.column("constraint", "width")) - 12
        except Exception:
            return text
        if width <= 40:
            return text
        if self._text_px(text, 9) <= width:
            return text
        parts = [p.strip() for p in text.replace("MB", "M").split(" · ") if p.strip()]
        parts = [{"后台优先": "后台"}.get(p, p) for p in parts]
        # 先优先保留硬限（CPU/内存），再补后台与告警
        order = {"放行": 0, "CPU": 1, "内存": 2, "后台": 3, "GPU": 4, "连接": 5, "禁止": 6}
        parts.sort(key=lambda p: next((v for k, v in order.items() if p.startswith(k)), 9))
        kept: list[str] = []
        for part in parts:
            trial = "·".join([*kept, part])
            if self._text_px(trial, 9) <= width:
                kept.append(part)
            elif not kept:
                continue
            else:
                break
        if not kept:
            return self._ellipsize(parts[0], width)
        joined = "·".join(kept)
        if len(kept) < len(parts):
            joined += " …"
        return joined

    def _text_px(self, text: str, size: int) -> int:
        """真实字体测量（缓存一个 Font 对象），保证裁剪边界与渲染一致。"""
        try:
            from tkinter import font as tkfont
            key = ("cell", size)
            cache = getattr(self, "_font_cache", None)
            if cache is None:
                cache = self._font_cache = {}
            probe = cache.get(key)
            if probe is None:
                probe = tkfont.Font(family=FAMILY, size=size)
                cache[key] = probe
            measure_cache = getattr(self, "_px_cache", None)
            if measure_cache is None:
                measure_cache = self._px_cache = {}
            mkey = (size, text)
            hit = measure_cache.get(mkey)
            if hit is None:
                hit = probe.measure(text)
                if len(measure_cache) > 4000:
                    measure_cache.clear()
                measure_cache[mkey] = hit
            return hit
        except Exception:
            return sum(int(size * (1.28 if ord(ch) > 0x2E80 else 0.64)) for ch in text)

    def _ellipsize(self, text: str, width: int) -> str:
        out = ""
        for ch in text:
            if self._text_px(out + ch + "…", 9) > width:
                break
            out += ch
        return (out + "…") if out else text[:1]

    def _fit_res_columns(self, _event: Any = None) -> None:
        """列宽按可视宽度自适应，永远不出现横向滚动条：窄窗口先缩数值列，再隐藏 GPU 列。"""
        if not hasattr(self, "res_tree"):
            return
        width = self.res_tree.winfo_width()
        if width <= 80 or abs(width - getattr(self, "_res_last_width", 0)) < 6:
            return
        self._res_last_width = width
        show_gpu = width >= 700
        columns = ("target", "pid", "cpu", "mem", "disk", "gpu", "constraint")
        self.res_tree.configure(
            displaycolumns=[c for c in columns if c != "gpu" or show_gpu]
        )
        avail = width - 8
        if show_gpu:
            fixed = {"pid": 66, "cpu": 52, "mem": 66, "disk": 66, "gpu": 56}
        else:
            fixed = {"pid": 66, "cpu": 52, "mem": 66, "disk": 66}
        constraint = min(220, max(150, int(avail * (0.26 if show_gpu else 0.30))))
        target = max(120, avail - sum(fixed.values()) - constraint)
        for key, value in (*fixed.items(), ("constraint", constraint), ("target", target)):
            self.res_tree.column(key, width=value, stretch=key in ("target", "constraint"))
        self._fit_res_secondary(width)
        # 列宽变了，约束列的裁剪长度也得跟着重算，否则窄窗口会白省略半个词
        if abs(constraint - getattr(self, "_res_last_constraint", 0)) >= 6:
            self._res_last_constraint = constraint
            self.root.after_idle(self._refresh_resource_page)

    def _fit_res_secondary(self, width: int) -> None:
        """窄窗口轮流收起次要控件，保证主信息（列表 + 输入 + 保存）永远完整。

        顺序：先收副标题（<900），再收「超限动作」下拉（<760）。这样 880×600 下
        底部按钮和两个勾选框都不会被挤成半个字。
        """
        subtitle = getattr(self, "res_subtitle", None)
        duty = getattr(self, "res_duty_wrap", None)
        if subtitle is not None:
            want = width >= 900
            if want != getattr(self, "_res_subtitle_visible", None):
                self._res_subtitle_visible = want
                if want:
                    subtitle.pack(side="left", padx=(10, 0))
                else:
                    subtitle.pack_forget()
        if duty is not None:
            want = width >= 760
            if want != getattr(self, "_res_duty_visible", None):
                self._res_duty_visible = want
                if want:
                    duty.pack(side="left")
                else:
                    duty.pack_forget()

    def _res_field(
        self, parent: tk.Widget, row: int, col: int, label: str, var: tk.StringVar, width: int
    ) -> None:
        """一行一个字段：标签在左、输入框紧跟，紧贴网格，不额外占行高。"""
        tk.Label(parent, text=label, bg=CARD, fg=MUTED, font=font(9), anchor="w").grid(
            row=row, column=col, sticky="w", padx=(0, 6), pady=3
        )
        entry = tk.Entry(
            parent,
            textvariable=var,
            bg=BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            width=width,
            font=font(9),
        )
        entry.grid(row=row, column=col + 1, sticky="w", ipady=4, padx=(0, 20), pady=3)
        entry.bind("<KeyRelease>", lambda _e: self._res_recheck_error())

    @staticmethod
    def _path_key(path: Any) -> str:
        text = str(path or "").strip()
        return os.path.normcase(os.path.normpath(text)).lower() if text else ""

    def _res_recheck_error(self) -> None:
        """改数字后立刻重新判一遍，条件满足了就把旧提示撤掉（不给用户看僵尸报错）。"""
        label = getattr(self, "res_error", None)
        if label is None or not str(label.cget("text") or "").strip():
            return
        try:
            mem_raw = float(self.res_mem_var.get().strip() or "0")
            values = [
                float(self.res_cpu_var.get().strip() or "0"),
                float(self.res_gpu_var.get().strip() or "0"),
                float(self.res_net_var.get().strip() or "0"),
            ]
        except ValueError:
            return
        if 0 < mem_raw < 1:
            return
        if all(0 <= v <= 100 for v in (values[0], values[1])) and values[2] >= 0 and mem_raw >= 0:
            self._res_error("")

    def _schedule_res_refresh(self, delay: int = 250) -> None:
        """输入搜索词时延后合并刷新：每敲一个字就全量扫进程会让输入框发飘。"""
        job = self._after_ids.pop("res_filter", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._after_ids["res_filter"] = self.root.after(delay, self._refresh_resource_page)

    def _filter_resource_rows(
        self, rows: list[dict[str, Any]], keyword: str, only_controlled: bool
    ) -> list[dict[str, Any]]:
        """“只看受控”和搜索框的统一筛选口径。

        受控行由 ``rule_app`` 判定，包括未在运行的规则行；未纳管的系统进程
        即使名字命中规则也不应混进来。抽成纯函数便于回归筛选逻辑。
        """
        keyword = str(keyword or "").strip().lower()
        shown: list[dict[str, Any]] = []
        for row in rows:
            text = f"{row.get('app') or ''} {row.get('pid') or ''}".lower()
            if keyword and keyword not in text:
                continue
            if only_controlled and not (row.get("rule_app") or row.get("idle")):
                continue
            shown.append(row)
        return shown

    def _refresh_resource_page(self) -> None:
        if not hasattr(self, "res_tree"):
            return
        enabled = bool(self.cfg.resource_control_enabled)
        self._ui_set(
            self.res_pill,
            text="● 已开启" if enabled else "● 已关闭",
            bg=ACCENT_DIM if enabled else "#2b2213",
            fg=ACCENT if enabled else WARN,
        )
        self._ui_set(
            self.res_sample_pill, text=f"采样 {self.cfg.resource_sample_seconds:g}s"
        )

        state: dict[str, Any] = {}
        manager = getattr(self.engine, "resources", None) if self.engine else None
        if manager is not None:
            try:
                state = manager.snapshot()
            except Exception:
                state = {}

        rows: list[dict[str, Any]] = list(state.get("rows") or [])
        seen_rules = {
            (str(row.get("rule_app") or "").lower(), self._path_key(row.get("rule_path")))
            for row in rows
            if row.get("rule_app")
        }
        for index, rule in enumerate(self.cfg.resource_rules):
            # 同名不同路径的两条规则要各自成行，不能只认名字
            if (rule.app.lower(), self._path_key(rule.path)) in seen_rules:
                continue
            rows.append(
                {
                    "gid": None,
                    "kind": "rule",
                    "app": rule.app,
                    "rule_app": rule.app,
                    "rule_path": rule.path,
                    "constraint": describe_rule(rule),
                    "warn": [],
                    "throttling": False,
                    "idle": True,
                    "rule_index": index,
                }
            )

        # 搜索时始终补一层"系统里真实在跑、但表里没有"的进程：
        # 同名不同路径的更新器、组内单个子进程都可能不单列，不补就永远设不了上限。
        search_now = self.res_filter_var.get().strip().lower() if hasattr(self, "res_filter_var") else ""
        if search_now:
            listed_pids = {int(r.get("pid") or 0) for r in rows if r.get("pid")}
            try:
                import psutil

                added = 0
                for proc in psutil.process_iter(["pid", "name", "exe"]):
                    info = proc.info
                    name = str(info.get("name") or "")
                    pid = info.get("pid")
                    if not name or search_now not in name.lower() or pid in listed_pids:
                        continue
                    try:
                        mem_mb = proc.memory_info().rss / 1048576
                    except Exception:
                        mem_mb = 0.0
                    rows.append(
                        {
                            "gid": None,
                            "kind": "proc",
                            "pid": info.get("pid"),
                            "app": name,
                            "exe": str(info.get("exe") or ""),
                            "mem_mb": mem_mb,
                            "constraint": "未纳管",
                            "rule_app": "",
                            "warn": [],
                            "throttling": False,
                            "idle": False,
                            "unmanaged": True,
                        }
                    )
                    added += 1
                    if added >= 30:
                        break
            except Exception:
                pass

        # 同名独立进程合并成一行：同一个软件被拆成好几条会跟任务管理器对不上
        merged: dict[str, dict[str, Any]] = {}
        combined: list[dict[str, Any]] = []
        for row in rows:
            if row.get("kind") != "proc":
                combined.append(row)
                continue
            key = (str(row.get("app") or "").lower(), self._path_key(row.get("exe")))
            bucket = merged.get(key)
            if bucket is None:
                bucket = dict(row)
                bucket["count"] = 1
                bucket["pids"] = [row.get("pid")]
                bucket["warn"] = list(row.get("warn") or [])
                merged[key] = bucket
                combined.append(bucket)
                continue
            bucket["count"] = int(bucket.get("count") or 1) + 1
            bucket["pids"].append(row.get("pid"))
            for field in ("cpu", "mem_mb", "disk_bps"):
                bucket[field] = (bucket.get(field) or 0.0) + (row.get(field) or 0.0)
            bucket["cpu"] = min(100.0, bucket["cpu"])
            for item in row.get("warn") or []:
                if item not in bucket["warn"]:
                    bucket["warn"].append(item)
            bucket["throttling"] = bool(bucket.get("throttling")) or bool(row.get("throttling"))
        rows = combined

        # 排序：默认按名称升序（顺序稳定，不会每秒乱跳）；点列头可按 PID/CPU/内存/磁盘/GPU 排序
        field, reverse = getattr(self, "_res_sort", ("name", False))

        def sort_key(row: dict[str, Any]) -> tuple:
            idle = bool(row.get("idle"))
            kind_rank = 0 if row.get("kind") in ("group", "cluster") else 1
            if field == "name":
                value: Any = str(row.get("app") or "").lower()
                return (idle, kind_rank, value)
            elif field == "pid":
                value = row.get("pid") or 0
            elif field == "gpu":
                value = row.get("gpu") or 0.0
            elif field == "disk":
                value = row.get("disk_bps") or 0.0
            elif field == "mem":
                value = row.get("mem_mb") or 0.0
            else:
                value = row.get("cpu") or 0.0
            return (idle, value)

        rows.sort(key=sort_key, reverse=reverse)
        # 未在运行的规则始终垫底，不参与用户排序的视觉干扰
        rows.sort(key=lambda r: bool(r.get("idle")))
        # 今日看盘复用这一份快照：避免每秒再采一遍样
        self._res_rows = rows
        self._dash_res_rows = rows
        self._res_state = state
        self._update_res_headings()

        keyword = self.res_filter_var.get().strip().lower() if hasattr(self, "res_filter_var") else ""
        only_controlled = bool(getattr(self, "res_only_controlled", None) and self.res_only_controlled.get())
        shown = self._filter_resource_rows(rows, keyword, only_controlled)

        selected = getattr(self, "_res_selected_app", "")
        # CPU/磁盘按指数平滑显示，避免每秒上下抖动看不清真实趋势（内存不做平滑，要绝对值）
        smooth = getattr(self, "_res_smooth", None)
        if smooth is None:
            smooth = self._res_smooth = {}
        for row in shown:
            tag = f"{row.get('kind')}:{row.get('app')}"
            prev = smooth.get(tag)
            cur_cpu = float(row.get("cpu") or 0.0)
            cur_disk = float(row.get("disk_bps") or 0.0)
            if prev is None or row.get("idle"):
                smooth[tag] = (cur_cpu, cur_disk)
                continue
            row["cpu"] = prev[0] * 0.5 + cur_cpu * 0.5
            row["disk_bps"] = prev[1] * 0.5 + cur_disk * 0.5
            smooth[tag] = (row["cpu"], row["disk_bps"])
        keys = [f"{row.get('kind')}:{row.get('gid')}:{row.get('app')}" for row in shown]
        old_keys = getattr(self, "_res_keys", None)
        rebuild = old_keys != keys
        if rebuild:
            self.res_tree.delete(*self.res_tree.get_children())
            self._res_row_by_iid = {}
            rendered: dict[str, tuple[tuple, tuple]] = {}
        else:
            self._res_row_by_iid = getattr(self, "_res_row_by_iid", {})
            rendered = getattr(self, "_res_rendered", {})
        for position, row in enumerate(shown):
            kind = row.get("kind")
            warn = bool(row.get("warn")) and not row.get("idle")
            if row.get("throttling"):
                tags: tuple = ("throttle",)
            elif warn:
                tags = ("warn",)
            elif row.get("idle"):
                tags = ("idle",)
            elif row.get("system"):
                tags = ("system",)
            elif not row.get("rule_app") and kind == "cluster":
                tags = ("cluster",)
            elif not row.get("rule_app"):
                tags = ("plain",)
            else:
                tags = ()
            count = int(row.get("count") or row.get("members") or 1)
            if kind == "group":
                label = f"▣ {row.get('app') or ''}  ({row.get('members') or 0})"
            elif kind == "cluster":
                # 组内同名子簇：按任务管理器的样子平铺成一行，后缀标明它属于哪个应用
                owner = row.get("group_name") or ""
                label = f"{row.get('app') or ''} ×{count}"
                if owner:
                    label += f"  · 属 {owner}"
            elif kind == "rule":
                label = f"· {row.get('app') or ''}（未在运行）"
            else:
                label = f"{row.get('app') or ''}" + (f"  ×{count}" if count > 1 else "")
            if row.get("system") and not row.get("idle"):
                label += "  · 系统"
            if row.get("protected"):
                label += "（只读）"
            # 名称列放不下时先砍"属 X"后缀，保住进程名本体（完整归属在下方详情行）
            try:
                room = int(self.res_tree.column("target", "width")) - 14
            except Exception:
                room = 0
            if room > 60 and self._text_px(label, 9) > room:
                base = label.split("  · 属 ")[0]
                label = base if self._text_px(base, 9) <= room else base
            if kind in ("proc", "cluster") and count > 1:
                pid_text = f"{count} 个"
            else:
                pid_text = str(row.get("pid") or "")
            values = (
                label,
                pid_text,
                fmt_cpu(row.get("cpu")) if not row.get("idle") else "—",
                fmt_mem(row.get("mem_mb")) if not row.get("idle") else "—",
                fmt_disk(row.get("disk_bps")) if not row.get("idle") else "—",
                fmt_cpu(row.get("gpu")) if not row.get("idle") and state.get("gpu_wanted") else "—",
                self._constraint_cell(row.get("constraint") or "仅监测"),
            )
            if rebuild:
                iid = self.res_tree.insert("", "end", tags=tags, values=values)
                self._res_row_by_iid[iid] = row
                rendered[iid] = (values, tags)
            else:
                iid = self.res_tree.get_children()[position]
                # 值没变就不调用 item()，避免每秒把整张表重画一遍
                if rendered.get(iid) != (values, tags):
                    self.res_tree.item(iid, values=values, tags=tags)
                    rendered[iid] = (values, tags)
                self._res_row_by_iid[iid] = row
        self._res_rendered = rendered
        self._res_keys = keys
        self._res_rows = shown
        if rebuild:
            self.root.after_idle(self._toggle_res_tree_vbar)
        proc_total = sum(int(r.get("count") or 1) for r in rows if r.get("kind") == "proc")
        proc_rows = sum(1 for r in rows if r.get("kind") == "proc")
        groups_n = sum(1 for r in rows if r.get("kind") == "group" and not r.get("idle"))
        clusters_n = sum(1 for r in rows if r.get("kind") == "cluster")
        if getattr(self, "_res_compact_width", False):
            self._ui_set(self.res_count_label, text=f"{len(shown)}/{len(rows)} 行")
        else:
            self._ui_set(
                self.res_count_label,
                text=f"{len(shown)}/{len(rows)} 行 · 进程 {proc_total} 个（{proc_rows} 行）"
                f" · 组 {groups_n} · 子簇 {clusters_n} · 点列头排序",
            )
        if selected:
            self._res_syncing = True
            try:
                for iid in self.res_tree.get_children():
                    row = self._res_row_by_iid.get(iid) or {}
                    if str(row.get("app") or "") == selected:
                        self.res_tree.selection_set(iid)
                        self.res_tree.see(iid)
                        break
            finally:
                self._res_syncing = False

        # KPI
        controlled = int(state.get("controlled") or 0)
        rules_total = len(self.cfg.resource_rules)
        rules_on = sum(1 for r in self.cfg.resource_rules if r.enabled)
        warnings = int(state.get("warnings") or 0)
        throttled = float(state.get("throttled") or 0.0)
        self._ui_set(
            self.res_kpi["controlled"][0],
            text=str(controlled), fg=TEXT if controlled else MUTED,
        )
        self._ui_set(
            self.res_kpi["controlled"][1],
            text="正在按规则约束" if controlled else "暂无应用受控",
        )
        self._ui_set(self.res_kpi["rules"][0], text=f"{rules_on} / {rules_total}")
        if rules_total:
            names = "、".join(r.app for r in self.cfg.resource_rules[:2])
            extra = f" 等 {rules_total} 条" if rules_total > 2 else ""
            self._ui_set(self.res_kpi["rules"][1], text=f"{names}{extra}")
        else:
            self._ui_set(self.res_kpi["rules"][1], text="点下方新建规则")
        self._ui_set(
            self.res_kpi["warnings"][0],
            text=str(warnings), fg=WARN if warnings else TEXT,
        )
        self._ui_set(
            self.res_kpi["warnings"][1],
            text="有应用超过阈值" if warnings else "均在阈值内",
        )
        self._ui_set(
            self.res_kpi["throttled"][0],
            text=fmt_duration(throttled), fg="#60a5fa" if throttled else TEXT,
        )
        self._ui_set(
            self.res_kpi["throttled"][1],
            text="冻结累计时长" if throttled else "未开启冻结",
        )

    def _sort_resource(self, key: str) -> None:
        """点列头排序：同一列再点一次反序；默认按名称升序，顺序稳定不跳。"""
        current_key, reverse = self._res_sort
        field = {"target": "name", "pid": "pid", "cpu": "cpu", "mem": "mem", "disk": "disk", "gpu": "gpu"}.get(key, key)
        if current_key == field:
            reverse = not reverse
        else:
            reverse = field not in ("name",)
        self._res_sort = (field, reverse)
        self._update_res_headings()
        self._refresh_resource_page()

    def _update_res_headings(self) -> None:
        if not hasattr(self, "res_tree") or not hasattr(self, "_res_headings"):
            return
        field = self._res_sort[0] if self._res_sort else "name"
        arrow = {"name": "target", "pid": "pid", "cpu": "cpu", "mem": "mem", "disk": "disk", "gpu": "gpu"}
        active = arrow.get(field, "")
        reverse = self._res_sort[1] if self._res_sort else False
        signature = (active, reverse)
        if getattr(self, "_res_heading_signature", None) == signature:
            return
        self._res_heading_signature = signature
        for key, text in self._res_headings.items():
            mark = ""
            if key == active:
                mark = " ▼" if reverse else " ▲"
            self.res_tree.heading(key, text=text + mark)

    def _rule_index_for_row(self, row: dict[str, Any]) -> int:
        """按规则本身归属回填，而不是拿进程 exe 目录硬套规则路径。

        进程组/同名子簇行可能由“无路径通用规则”管理，行上的 ``exe`` 是组根或
        某个成员的目录；用 exe 目录去匹配空路径规则永远为空，界面就会显示
        “尚无规则”。行里自带 ``rule_app``/``rule_path``，优先用它们。
        """
        rule_app = str(row.get("rule_app") or "")
        rule_path = str(row.get("rule_path") or "")
        if not rule_app:
            return -1
        key = (rule_app.lower(), self._path_key(rule_path))
        for index, rule in enumerate(self.cfg.resource_rules):
            if (rule.app.lower(), self._path_key(rule.path)) == key:
                return index
        # 老快照可能没带 rule_path：再按“应用名 + 无路径通用规则”兜底
        for index, rule in enumerate(self.cfg.resource_rules):
            if rule.app.lower() == rule_app.lower() and not self._path_key(rule.path):
                return index
        return -1

    def _on_res_select(self, _event: Any = None) -> None:
        if getattr(self, "_res_syncing", False):
            return
        selection = self.res_tree.selection()
        if not selection:
            return
        row = (getattr(self, "_res_row_by_iid", {}) or {}).get(selection[0]) or {}
        app = str(row.get("app") or "")
        if not app:
            values = self.res_tree.item(selection[0], "values")
            app = str(values[0]).lstrip("· ▣").strip() if values else ""
        if not app:
            return
        rule_index = self._rule_index_for_row(row)
        if rule_index >= 0:
            rule = self.cfg.resource_rules[rule_index]
            rule_app = rule.app
            key = (rule_app, self._path_key(rule.path))
        else:
            rule_app = app
            exe = str(row.get("exe") or "")
            key = (app, self._path_key(os.path.dirname(exe) if exe else ""))
        if key == getattr(self, "_res_selected_key", None) and self.res_app_var.get().strip() == rule_app:
            return  # 刷新导致的重选，不覆盖正在编辑的输入
        self._res_selected_key = key
        self._res_selected_app = rule_app
        self._res_selected_row = row
        self._fill_res_editor(rule_index, rule_app, str(row.get("exe") or ""))

    def _fill_res_editor(self, index: int, app: str, exe_path: str = "") -> None:
        self._res_edit_index = index
        self._res_error("")
        self.res_editor_title.configure(text=f"{app or '点上方任一行'}")
        self.res_app_var.set(app)
        self._update_res_detail(app)
        if 0 <= index < len(self.cfg.resource_rules):
            rule = self.cfg.resource_rules[index]
            self.res_path_var.set(rule.path)
            self.res_cpu_var.set(f"{rule.cpu_percent:g}")
            self.res_mem_var.set(str(rule.mem_mb))
            self.res_gpu_var.set(f"{rule.gpu_warn_percent:g}")
            self.res_net_var.set(str(rule.net_warn_conns))
            self.res_bg_var.set(rule.background)
            self.res_relax_var.set(getattr(rule, "relax_ok", True))
            self.res_block_var.set(getattr(rule, "block_run", False))
            self.res_enabled_var.set(rule.enabled)
            self.res_duty_var.set(
                {"gpu": "GPU 超限时冻结", "net": "连接超限时冻结"}.get(rule.duty_when, "不冻结")
            )
            if hasattr(self, "res_state_label"):
                self.res_state_label.configure(text="已保存，可改完直接保存", fg=ACCENT)
        else:
            # 新规则默认把当前选中进程所在的目录钉住：同名不同源的同名进程不再互串
            self.res_path_var.set(os.path.dirname(exe_path) if exe_path else "")
            self.res_cpu_var.set("0")
            self.res_mem_var.set("0")
            self.res_gpu_var.set("0")
            self.res_net_var.set("0")
            self.res_bg_var.set(True)
            self.res_relax_var.set(True)
            self.res_block_var.set(False)
            self.res_enabled_var.set(True)
            self.res_duty_var.set("不冻结")
            if hasattr(self, "res_state_label"):
                self.res_state_label.configure(text="尚无规则，填好数值点保存即可", fg=MUTED)

    def _update_res_detail(self, app: str) -> None:
        """选中行显示归属与路径：组＝整棵进程树，子簇＝属于哪个应用，单进程＝所在目录。"""
        label = getattr(self, "res_detail", None)
        if label is None:
            return
        row = getattr(self, "_res_selected_row", {}) or {}
        if not app or str(row.get("app") or "") != app:
            label.configure(text="")
            return
        kind = row.get("kind")
        exe = str(row.get("exe") or "")
        folder = os.path.dirname(exe) if exe else ""
        if kind == "group":
            text = f"整组 {int(row.get('members') or 0)} 个进程"
        elif kind == "cluster":
            text = f"属 {row.get('group_name') or '?'} · {int(row.get('members') or 0)} 个进程"
        else:
            text = ""
        if folder:
            text = f"{text} · {folder}" if text else folder
        label.configure(text=text)

    def _clear_res_editor(self) -> None:
        self._res_selected_app = ""
        self.res_tree.selection_remove(*self.res_tree.selection())
        self._fill_res_editor(-1, "")

    def _pin_res_path(self) -> None:
        """把选中进程所在的目录钉进"限定路径"，不让同名异源进程串走规则。"""
        row = getattr(self, "_res_selected_row", {}) or {}
        exe = str(row.get("exe") or "")
        if not exe:
            self._res_error("先点一行，钉住的是那一行的程序目录")
            return
        self.res_path_var.set(os.path.dirname(exe))
        self._res_error("")

    def _save_resource_rule(self) -> None:
        row = getattr(self, "_res_selected_row", {}) or {}
        app = str(row.get("app") or "").strip()
        # 选区必须还在表里：进程退出后行会消失，此时不能用残留的"上一行"写规则
        selection = self.res_tree.selection()
        live = (self._res_row_by_iid.get(selection[0]) or {}) if selection else {}
        if app and str(live.get("app") or "") != app:
            self._res_error("选中的那一行已经刷新掉了（进程可能已退出），请重新点一行再保存")
            return
        if not app:
            self._res_error("先点上面一行，再填数值保存——目标只认选中的那一行")
            return
        if self.res_app_var.get().strip() != app:
            # 选区与目标框不同步时以选区为准，防止把限制写到别的进程上
            self.res_app_var.set(app)
        if row.get("protected"):
            self._res_error("系统关键进程（lsass、winlogon、dwm 等）只读，不能设上限")
            return
        try:
            cpu = float(self.res_cpu_var.get().strip() or "0")
            mem_raw = float(self.res_mem_var.get().strip() or "0")
            mem = int(mem_raw)
            gpu = float(self.res_gpu_var.get().strip() or "0")
            net = int(float(self.res_net_var.get().strip() or "0"))
        except ValueError:
            self._res_error("CPU/GPU 填数字（百分比），内存/连接数填整数")
            return
        if mem_raw > 0 and mem_raw < 1:
            # 0.1MB 被 int() 截成 0 后规则等于没设，必须当场拦住
            self._res_error("内存上限最小 1MB，小于 1 会被当成不限")
            return
        if cpu < 0 or cpu > 100 or gpu < 0 or gpu > 100 or mem < 0 or net < 0:
            self._res_error("上限要落在合理范围：CPU/GPU 0–100，内存与连接数不小于 0")
            return
        duty = {"GPU 超限时冻结": "gpu", "连接超限时冻结": "net"}.get(self.res_duty_var.get(), "off")
        # 路径定锚默认自动完成：点了哪一行，规则就锁到那一行程序所在的目录。
        # 同名异源（各家 updater.exe）从此不会互串，也不需要用户记得点「钉住」。
        path = self.res_path_var.get().strip()
        if not path and str(row.get("kind") or "") != "group":
            # 只有"单个进程/同名子簇"才自动钉目录；应用组按整棵树限，
            # 锚到主程序目录反而会把组里跨目录的子进程漏掉。
            exe = str(row.get("exe") or "")
            if exe:
                path = os.path.dirname(exe)
                self.res_path_var.set(path)
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            self._res_error(f"配置读取失败：{exc}")
            return
        rule = ResourceRule(
            app=app,
            path=path,
            cpu_percent=cpu,
            mem_mb=mem,
            relax_ok=bool(self.res_relax_var.get()),
            block_run=bool(self.res_block_var.get()),
            background=bool(self.res_bg_var.get()),
            gpu_warn_percent=gpu,
            net_warn_conns=net,
            duty_when=duty,
            enabled=bool(self.res_enabled_var.get()),
        )
        index = self._res_edit_index
        def _same_app_path(item: ResourceRule) -> bool:
            return item.app == app and self._path_key(item.path) == self._path_key(path)

        if not (0 <= index < len(fresh.resource_rules)) or not _same_app_path(
            fresh.resource_rules[index]
        ):
            # 同名不同路径是两条独立规则（两个不同目录的 updater.exe），不能互相覆盖
            index = next((i for i, r in enumerate(fresh.resource_rules) if _same_app_path(r)), -1)
            if index < 0 and path:
                # 老的"同名不限路径"规则直接升级成钉住这个目录，不另外堆一条重复规则
                index = next(
                    (
                        i
                        for i, r in enumerate(fresh.resource_rules)
                        if r.app == app and not str(r.path or "").strip()
                    ),
                    -1,
                )
        if 0 <= index < len(fresh.resource_rules):
            old = fresh.resource_rules[index]
            rule.rule_id = old.rule_id or self._new_rule_id()
            fresh.resource_rules[index] = rule
            verb = "已更新"
        else:
            rule.rule_id = self._new_rule_id()
            fresh.resource_rules.append(rule)
            index = len(fresh.resource_rules) - 1
            verb = "已保存"
        if not self._commit_config(
            fresh, f"资源规则{verb}：{app} → {describe_rule(rule)}", soft=True
        ):
            return
        # 写盘后立刻回读核对：目标、路径、上限必须与刚才保存的一模一样。
        # 不一致说明有别的写者插了一脚（或写盘失败），直接回滚到保存前，宁可没生效也不写错人。
        if not self._verify_rule_on_disk(rule):
            self._restore_config_after_bad_save()
            self._res_error(
                f"写盘结果与所选目标不一致（应为 {app} @{path or '不限路径'}），已回滚；请重试一次"
            )
            self._append_log(f"规则写入校验失败，已回滚：{app}", "error")
            return
        self._audit_rule(f"资源规则{verb}", rule)
        # 保存后不覆盖用户输入，只把状态行改成"已生效"，1 个扫描周期内会补施加
        self._res_edit_index = index
        self._res_selected_app = app
        self._res_selected_key = (app, self._path_key(path))
        self.res_app_var.set(app)
        if hasattr(self, "res_state_label"):
            self.res_state_label.configure(
                text=f"已保存：{app} @{path or '不限路径'} · 1~2 秒内生效", fg=ACCENT
            )
        self._refresh_resource_page()

    @staticmethod
    def _new_rule_id() -> str:
        import uuid

        return uuid.uuid4().hex[:8]

    def _verify_rule_on_disk(self, expected: ResourceRule) -> bool:
        """回读配置，确认刚落盘的那条规则就是我们要写的那条。"""
        try:
            disk = Config.load(self.config_path)
        except Exception:
            return False
        for rule in disk.resource_rules:
            if rule.app != expected.app:
                continue
            if self._path_key(rule.path) != self._path_key(expected.path):
                continue
            if rule.rule_id and expected.rule_id and rule.rule_id != expected.rule_id:
                continue
            return (
                str(rule.path or "") == str(expected.path or "")
                and int(rule.mem_mb or 0) == int(expected.mem_mb or 0)
                and abs(float(rule.cpu_percent or 0) - float(expected.cpu_percent or 0)) < 0.05
                and bool(rule.enabled) == bool(expected.enabled)
                and bool(getattr(rule, "relax_ok", True)) == bool(getattr(expected, "relax_ok", True))
                and bool(getattr(rule, "block_run", False)) == bool(getattr(expected, "block_run", False))
            )
        return False

    def _restore_config_after_bad_save(self) -> None:
        """把配置退回保存前的样子（Config.save 覆盖前必留 .bak）。"""
        bak = self.config_path + ".bak"
        try:
            if os.path.exists(bak):
                shutil.copy2(bak, self.config_path)
                self.cfg = Config.load(self.config_path)
        except Exception:
            pass

    def _audit_rule(self, action: str, rule: ResourceRule) -> None:
        """把"谁被写成什么"落一条事件，事后可倒查（含规则 id 与路径锚点）。"""
        detail = (
            f"目标={rule.app} · 路径={rule.path or '不限'} · {describe_rule(rule)}"
            f" · id={rule.rule_id or '-'}"
        )
        try:
            if self.store is not None:
                self.store.log("rule_saved", name=rule.app, path=rule.path, basis=action, detail=detail)
        except Exception:
            pass
        self._append_log(f"{action}：{detail}", "good")

    def _delete_resource_rule(self) -> None:
        index = self._res_edit_index
        app = self.res_app_var.get().strip()
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            self._res_error(f"配置读取失败：{exc}")
            return
        # 先按选中时的 (应用名, 路径) 精确删除。索引会因刷新/排序变化，
        # 同名不同路径（各家 updater）时只按索引或只按 app 会删错另一条规则。
        selected_key = getattr(self, "_res_selected_key", None)
        match_index = -1
        if selected_key and selected_key[0]:
            app_key, path_key = selected_key
            for i, rule in enumerate(fresh.resource_rules):
                if rule.app.lower() == str(app_key).lower() and self._path_key(rule.path) == path_key:
                    match_index = i
                    break
        if match_index < 0 and 0 <= index < len(fresh.resource_rules) and fresh.resource_rules[index].app == app:
            match_index = index
        if match_index < 0:
            self._res_error("这条规则还没保存，无需删除" if index < 0 else "选中的规则已被刷新，请重新选择后再删除")
            return
        removed = fresh.resource_rules.pop(match_index)
        if not self._commit_config(fresh, f"资源规则已删除：{removed.app}", soft=True):
            return
        self._clear_res_editor()
        self._refresh_resource_page()

    def _move_resource_rule(self, delta: int) -> None:
        index = self._res_edit_index
        if not (0 <= index < len(self.cfg.resource_rules)):
            self._res_error("先选中一条已保存的规则再调整顺序")
            return
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            self._res_error(f"配置读取失败：{exc}")
            return
        target = index + delta
        if not (0 <= target < len(fresh.resource_rules)):
            return
        rules = fresh.resource_rules
        rules[index], rules[target] = rules[target], rules[index]
        app = rules[target].app
        if not self._commit_config(fresh, f"资源规则顺序已调整：{app} 移到第 {target + 1} 条", soft=True):
            return
        self._res_edit_index = target
        self._res_selected_app = app
        self._refresh_resource_page()

    def _release_all_limits(self) -> None:
        """应急出口：撤掉此刻所有已施加的限制（Job/降权/告警），并暂停管控。

        规则本身保留——下次点「● 已开启」重新打开管控时按原规则继续。
        """
        manager = getattr(self.engine, "resources", None) if self.engine else None
        released = 0
        if manager is not None:
            try:
                released = manager.release_all()
            except Exception as exc:
                self._res_error(f"解除限制失败：{exc}")
                return
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            self._res_error(f"配置读取失败：{exc}")
            return
        fresh.resource_control_enabled = False
        if not self._commit_config(
            fresh, f"已解除全部限制（{released} 个目标），资源管控暂停；规则仍保留", soft=True
        ):
            return
        self._refresh_resource_page()

    def _toggle_resource_control(self) -> None:
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            self._res_error(f"配置读取失败：{exc}")
            return
        fresh.resource_control_enabled = not fresh.resource_control_enabled
        state = "开启" if fresh.resource_control_enabled else "关闭"
        detail = (
            "关闭后不采样、不限制，铲屎官回到零额外开销"
            if not fresh.resource_control_enabled
            else "已恢复采样与限制"
        )
        if not self._commit_config(fresh, f"资源管控已{state}：{detail}", soft=True):
            return
        self._refresh_resource_page()

    def _commit_config(self, fresh: Config, message: str, soft: bool = False) -> bool:
        try:
            fresh.normalize()
            fresh.save(self.config_path)
        except Exception as exc:
            self._res_error(f"配置保存失败：{exc}")
            return False
        self.cfg = fresh
        applied = False
        if soft and self.engine is not None and not getattr(self, "paused", False):
            try:  # 资源规则：原地换规则，1.5 秒内生效，不打断已有进程组
                self.engine.refresh_rules(fresh)
                applied = True
            except Exception:
                applied = False
        if not applied:
            self._stop_engine()
            self._start_engine()
        self._render_config()
        self._append_log(message, "info")
        return True

    # ---------------------------------------------------------------- 配置页

    def _build_config_page(self, page: tk.Frame) -> None:
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(0, 10))
        tk.Label(bar, text="功能配置", bg=BG, fg=TEXT, font=font(12, "bold")).pack(
            side="left"
        )
        self._button(bar, "打开配置文件", self.open_config).pack(side="right")
        self._button(bar, "重新加载", self.reload_config).pack(side="right", padx=(0, 8))

        card = self._card(page)
        card.pack(fill="both", expand=True)

        canvas = tk.Canvas(card, bg=CARD, highlightthickness=0, bd=0)
        scroll = ttk.Scrollbar(
            card, orient="vertical", command=canvas.yview, style="Vertical.TScrollbar"
        )
        self.config_inner = tk.Frame(canvas, bg=CARD)
        self.config_inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        window = canvas.create_window((0, 0), window=self.config_inner, anchor="nw")
        canvas.bind(
            "<Configure>", lambda e: canvas.itemconfigure(window, width=e.width)
        )
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", pady=8)
        canvas.pack(side="left", fill="both", expand=True, padx=(16, 0), pady=12)
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))

        self._render_config()

    def _render_config(self) -> None:
        for child in self.config_inner.winfo_children():
            child.destroy()

        rows = [
            ("监护范围", "全系统" if not self.cfg.scope_paths else "；".join(self.cfg.scope_paths)),
            ("监护对象", "仅带界面窗口的应用" if self.cfg.only_interactive_apps else "启动后的全部新进程"),
            ("启动时接管已有进程", "是" if self.cfg.adopt_existing_on_start else "否"),
            ("目录同源判定", f"开启，最多 {self.cfg.directory_origin_max_depth} 层子目录" if self.cfg.enable_directory_same_origin else "关闭"),
            ("启动家族归集", ("开启" if getattr(self.cfg, "family_auto_bind", True) else "关闭")
             + "（按产品身份、安装根和启动链自动认领辅助模块）"),
            ("清理延迟", f"{self.cfg.cleanup_delay_seconds:.1f} 秒"),
            ("优雅关闭等待", f"{self.cfg.graceful_timeout_ms} 毫秒"),
            ("扫描间隔", f"{self.cfg.scan_interval_ms} 毫秒"),
            ("要求管理员权限", "是" if self.cfg.require_admin else "否"),
            ("资源管控", ("开启" if self.cfg.resource_control_enabled else "关闭")
             + f"，采样 {self.cfg.resource_sample_seconds:g} 秒，规则 {len(self.cfg.resource_rules)} 条"),
            ("内存自适应", ("开" if getattr(self.cfg, "memory_adaptive", True) else "关")
             + f"（≥{self.cfg.memory_pressure_enter_percent:g}% 收紧，"
             f"≤{self.cfg.memory_pressure_exit_percent:g}% 放开）"),
            ("日志保留", f"{self.cfg.log_retention_days} 天"),
            ("全局排除", "、".join(self.cfg.global_exclusions) or "无"),
        ]
        for label, value in rows:
            row = tk.Frame(self.config_inner, bg=CARD)
            row.pack(fill="x", pady=7)
            tk.Label(row, text=label, bg=CARD, fg=MUTED, font=font(9), width=18, anchor="w").pack(side="left")
            tk.Label(row, text=value, bg=CARD, fg=TEXT, font=font(10), anchor="w").pack(side="left")

        self._section("应用子进程")
        self._hint(
            "某个软件退出时，把它的辅助进程一起清掉。只填应用名和子进程名即可，"
            "程序会自动按「同一安装目录」判断归属；装了两份（如 C 盘远航版、D 盘同花顺）"
            "时再各填一个主目录做区分。"
        )
        if not self.cfg.app_children:
            self._hint("暂无规则，可在下方添加")
        for index, spec in enumerate(self.cfg.app_children):
            self._children_row(index, spec)

        editor = tk.Frame(self.config_inner, bg=CARD2)
        editor.pack(fill="x", pady=(10, 4), ipady=8)
        self.child_app_var = tk.StringVar()
        self.child_names_var = tk.StringVar()
        self.child_dir_var = tk.StringVar()
        self.child_target_dir_var = tk.StringVar()
        self._field(editor, "应用名", self.child_app_var, "例如 hexin.exe（支持 * 通配）")
        self._field(
            editor, "子进程", self.child_names_var, "多个用逗号分隔，例如 hexinhelper.exe, updater.exe"
        )
        self._field(
            editor,
            "主目录",
            self.child_dir_var,
            "可选，填程序主目录或 exe 路径，其下各级子目录都算；留空自动按同一安装目录判断",
        )
        self._field(
            editor,
            "子进程目录",
            self.child_target_dir_var,
            "可选，子进程装在别的目录时填（如夸克更新器在 AppData\\...Updater）",
        )
        row = tk.Frame(editor, bg=CARD2)
        row.pack(fill="x", padx=14, pady=(8, 2))
        self._button(row, "添加规则", self._add_app_children, accent=True).pack(side="left")

        self._section("高级关联规则")
        if not self.cfg.manual_rules:
            self._hint("暂无")
        for rule in self.cfg.manual_rules:
            target = rule.target_path or rule.target_name or "（未指定）"
            state = "启用" if rule.enabled else "停用"
            self._rule_row(rule.id, f"{state} · {target}")
        self._hint("需要精确到路径或多条件时，直接编辑 config.json 的 manual_rules；"
                   "上面的应用子进程会自动合并生效。")

        self._section("组内排除")
        if not self.cfg.app_exclusions:
            self._hint("暂无")
        for exclusion in self.cfg.app_exclusions:
            self._hint(f"{exclusion.app or '*'} → {exclusion.process or '*'}")

        self._section("资源与日志")
        self._hint(
            "空闲回收：界面收进托盘后，每隔设定的秒数把工作集交还系统一次，"
            "任务管理器里的内存会从四十几 MB 降到个位数；再打开界面只是按需换页，"
            "感觉不到。填 0 表示不回收，始终保持热态。"
        )
        self.trim_var = tk.StringVar(value=str(self.cfg.idle_trim_seconds))
        self.autotrim_var = tk.StringVar(
            value=str(getattr(self.cfg, "memory_autotrim_minutes", 0) or 0)
        )
        self.maxlog_var = tk.StringVar(value=str(self.cfg.max_log_mb))
        self.adaptive_var = tk.BooleanVar(
            value=bool(getattr(self.cfg, "memory_adaptive", True))
        )
        settings = tk.Frame(self.config_inner, bg=CARD2)
        settings.pack(fill="x", pady=(8, 4), ipady=8)
        self._field(
            settings,
            "空闲回收",
            self.trim_var,
            "秒；默认 600，0 表示关闭（关闭后内存常驻约 46 MB）",
        )
        self._field(
            settings,
            "自动腾内存",
            self.autotrim_var,
            "分钟；0 表示关闭，建议关闭——手动点资源页「腾内存」更可控",
        )
        self._field(
            settings,
            "日志上限",
            self.maxlog_var,
            "MB；超出后按最旧优先清理并压缩，0 表示不限制",
        )
        row = tk.Frame(settings, bg=CARD2)
        row.pack(fill="x", padx=14, pady=(8, 2))
        tk.Checkbutton(
            row,
            text="内存充裕时自动放开该进程的全部资源上限（紧张时再收紧）",
            variable=self.adaptive_var,
            bg=CARD2,
            fg=TEXT,
            selectcolor=CARD,
            activebackground=CARD2,
            activeforeground=TEXT,
            font=font(9),
            bd=0,
            highlightthickness=0,
            anchor="w",
        ).pack(fill="x", pady=(0, 6))
        tk.Label(
            row,
            text=f"判定线：整机占用 ≥{self.cfg.memory_pressure_enter_percent:g}% 收紧，"
                 f"≤{self.cfg.memory_pressure_exit_percent:g}% 放开；进入紧张时自动腾一次内存",
            bg=CARD2,
            fg=MUTED,
            font=font(9),
            anchor="w",
        ).pack(fill="x")
        self._button(row, "保存设置", self._apply_settings, accent=True).pack(side="left", pady=(8, 0))
        self._hint(
            f"当前日志库 {self._log_size_text()}，保留 {self.cfg.log_retention_days} 天；"
            "清理与压缩在启动时及每满 200 条写入后自动执行。"
        )

        self._section("伴生服务")
        self._hint(
            "有些应用会通过 Windows 服务（父进程 services.exe）拉起自己的后台进程。"
            "手动启动的服务不会自己起来，一定是某个应用拉起来的；这些服务没有窗口、也不在应用目录里，"
            "常规判定抓不到。开启后铲屎官把它们归入拉起它的应用，应用退出时用正规停止指令关闭。"
        )
        self._hint(
            "能不能纳管：只接收“手动启动”的服务，系统目录、安全组件与用户排除名单一律跳过。"
            "归给谁：服务程序与应用在同一安装根最可信，其次同一厂商目录，最后才看启动时间窗口；"
            "同时符合多个应用就放弃绑定，宁可不清理也不误绑。"
        )
        self.service_mode_var = tk.StringVar(value=self.cfg.service_companion_mode)
        self.window_var = tk.StringVar(value=str(int(self.cfg.service_bind_window_seconds)))
        svc_box = tk.Frame(self.config_inner, bg=CARD2)
        svc_box.pack(fill="x", pady=(8, 4), ipady=8)
        mode_row = tk.Frame(svc_box, bg=CARD2)
        mode_row.pack(fill="x", padx=14, pady=3)
        tk.Label(
            mode_row, text="模式", bg=CARD2, fg=MUTED, font=font(9), width=7, anchor="w"
        ).pack(side="left")
        for value, label in (("off", "关闭"), ("suggest", "仅提示"), ("auto", "自动纳管")):
            tk.Radiobutton(
                mode_row,
                text=label,
                variable=self.service_mode_var,
                value=value,
                bg=CARD2,
                fg=TEXT,
                selectcolor=CARD,
                activebackground=CARD2,
                activeforeground=TEXT,
                font=font(9),
                bd=0,
                highlightthickness=0,
            ).pack(side="left", padx=(0, 12))
        self._field(
            svc_box,
            "时间窗口",
            self.window_var,
            "秒；服务与该应用启动相差多少秒内视为伴生，默认 10",
        )
        btn_row = tk.Frame(svc_box, bg=CARD2)
        btn_row.pack(fill="x", padx=14, pady=(8, 2))
        self._button(btn_row, "保存设置", self._apply_settings, accent=True).pack(side="left")
        self._hint(
            "共用名单在 config.json 的 service_exclusions 里，填服务名或路径，支持通配符；"
            "被多个程序共用的服务建议排除。"
        )

        self._hint("修改配置文件后点「重新加载」生效；监护中的组会用新配置重新扫描。")

        self._section("资源管控")
        self._hint(
            "给应用组设 CPU/内存上限、降低后台优先级、监测磁盘/GPU/连接数，都在「资源管控」页；"
            f"当前采样周期 {self.cfg.resource_sample_seconds:g} 秒、规则 {len(self.cfg.resource_rules)} 条。"
        )
        self._hint(
            "CPU 与内存是内核硬限（Job Object），对已在运行的程序也生效；"
            "磁盘/GPU/网络在用户态没有按进程配额，只能降调度权重并监测。"
        )
        row = tk.Frame(self.config_inner, bg=CARD)
        row.pack(fill="x", pady=(6, 2))
        self._button(row, "打开资源管控", lambda: self._nav("resource"), accent=True).pack(side="left")

    def _section(self, title: str) -> None:
        tk.Label(
            self.config_inner,
            text=title,
            bg=CARD,
            fg=TEXT,
            font=font(10, "bold"),
        ).pack(anchor="w", pady=(18, 6))

    def _hint(self, text: str) -> None:
        tk.Label(
            self.config_inner, text=text, bg=CARD, fg=MUTED, font=font(9), anchor="w", justify="left"
        ).pack(anchor="w", pady=2)

    def _rule_row(self, rule_id: str, detail: str) -> None:
        row = tk.Frame(self.config_inner, bg=CARD)
        row.pack(fill="x", pady=3)
        tk.Label(row, text=rule_id, bg=CARD, fg="#93c5fd", font=font(9), width=24, anchor="w").pack(side="left")
        tk.Label(row, text=detail, bg=CARD, fg=MUTED, font=font(9), anchor="w").pack(side="left")

    # ---------------------------------------------------------- 应用子进程编辑

    def _children_row(self, index: int, spec: Any) -> None:
        row = tk.Frame(self.config_inner, bg=CARD)
        row.pack(fill="x", pady=3)
        self._button(
            row,
            "启用" if spec.enabled else "停用",
            lambda i=index: self._toggle_app_children(i),
        ).pack(side="left")
        text = f"{spec.app or '（未填应用）'}  →  {'、'.join(spec.children) or '（未填子进程）'}"
        tk.Label(row, text=text, bg=CARD, fg=TEXT, font=font(9), anchor="w").pack(
            side="left", padx=10
        )
        if spec.dir:
            tk.Label(
                row, text=f"主目录 {spec.dir}", bg=CARD, fg=MUTED, font=font(8), anchor="w"
            ).pack(side="left")
        else:
            tk.Label(
                row, text="自动按安装目录", bg=CARD, fg=MUTED, font=font(8), anchor="w"
            ).pack(side="left")
        if getattr(spec, "child_dir", ""):
            tk.Label(
                row, text=f"子进程目录 {spec.child_dir}", bg=CARD, fg=MUTED, font=font(8), anchor="w"
            ).pack(side="left", padx=(8, 0))
        self._button(row, "删除", lambda i=index: self._delete_app_children(i)).pack(
            side="right"
        )

    def _field(
        self,
        parent: tk.Widget,
        label: str,
        var: tk.StringVar,
        hint: str,
    ) -> None:
        row = tk.Frame(parent, bg=CARD2)
        row.pack(fill="x", padx=14, pady=3)
        tk.Label(row, text=label, bg=CARD2, fg=MUTED, font=font(9), width=7, anchor="w").pack(
            side="left"
        )
        entry = tk.Entry(
            row,
            textvariable=var,
            bg=BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            width=34,
            font=font(9),
        )
        entry.pack(side="left", ipady=4, padx=(0, 10))
        tk.Label(row, text=hint, bg=CARD2, fg=MUTED, font=font(8), anchor="w").pack(
            side="left"
        )

    def _apply_app_children(self, mutate: Any) -> None:
        """读取磁盘上的最新配置、改 app_children、写回并重启监护。"""
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            messagebox.showerror("配置读取失败", str(exc), parent=self.root)
            return
        mutate(fresh.app_children)
        try:
            fresh.save(self.config_path)
        except Exception as exc:
            messagebox.showerror("配置保存失败", str(exc), parent=self.root)
            return
        self.cfg = fresh
        self._stop_engine()
        self._start_engine()
        self._render_config()
        self._append_log("配置已保存，监护已按新配置重启", "info")

    def _add_app_children(self) -> None:
        app = self.child_app_var.get().strip()
        raw = self.child_names_var.get().strip()
        directory = self.child_dir_var.get().strip()
        target_dir = self.child_target_dir_var.get().strip()
        children = [item.strip() for item in raw.replace("，", ",").split(",") if item.strip()]
        if not app or not children:
            messagebox.showwarning(
                "还差一点", "应用名和子进程都要填，子进程多个用逗号分隔。", parent=self.root
            )
            return
        self._apply_app_children(
            lambda specs: specs.append(
                AppChildren(
                    app=app,
                    children=children,
                    dir=directory,
                    child_dir=target_dir,
                    enabled=True,
                )
            )
        )

    def _toggle_app_children(self, index: int) -> None:
        def mutate(specs: list) -> None:
            if 0 <= index < len(specs):
                specs[index].enabled = not specs[index].enabled

        self._apply_app_children(mutate)

    def _delete_app_children(self, index: int) -> None:
        def mutate(specs: list) -> None:
            if 0 <= index < len(specs):
                specs.pop(index)

        self._apply_app_children(mutate)

    def open_config(self) -> None:
        try:
            os.startfile(self.config_path)
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc), parent=self.root)

    def _log_size_text(self) -> str:
        path = os.path.join(self.data_dir, "chanshiguan.db")
        try:
            size = os.path.getsize(path) / 1024 / 1024
        except OSError:
            size = 0.0
        limit = self.cfg.max_log_mb
        return f"{size:.1f} MB" + (f" / {limit} MB" if limit else "（不限制）")

    def _apply_settings(self) -> None:
        """把「资源与日志」里的两个数值写回配置并重启监护。"""
        try:
            trim = int(self.trim_var.get().strip() or "0")
            autotrim = int(self.autotrim_var.get().strip() or "0")
            maxlog = int(self.maxlog_var.get().strip() or "0")
            window = int(self.window_var.get().strip() or "10")
        except ValueError:
            messagebox.showwarning(
                "数值不正确",
                "空闲回收填整数秒，日志上限填整数 MB，时间窗口填整数秒。",
                parent=self.root,
            )
            return
        if trim < 0 or maxlog < 0 or window < 1 or autotrim < 0:
            messagebox.showwarning(
                "数值不正确",
                "空闲回收、自动腾内存与日志上限不能是负数，时间窗口至少 1 秒。",
                parent=self.root,
            )
            return
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            messagebox.showerror("配置读取失败", str(exc), parent=self.root)
            return
        fresh.idle_trim_seconds = trim
        fresh.memory_autotrim_minutes = autotrim
        fresh.max_log_mb = maxlog
        fresh.memory_adaptive = bool(self.adaptive_var.get())
        fresh.service_companion_mode = self.service_mode_var.get() or "off"
        fresh.service_bind_window_seconds = float(window)
        try:
            fresh.save(self.config_path)
        except Exception as exc:
            messagebox.showerror("配置保存失败", str(exc), parent=self.root)
            return
        self.cfg = fresh
        # 日志上限立即生效：重建存储连接会按新上限整理一次
        self._stop_engine()
        try:
            self.store.close()
            self.store = EventStore(
                os.path.join(self.data_dir, "chanshiguan.db"),
                fresh.log_retention_days,
                fresh.max_log_mb * 1024 * 1024,
            )
        except Exception as exc:
            self._append_log(f"日志库重开失败：{exc}", "error")
        self._start_engine()
        self._render_config()
        self._append_log(
            f"设置已保存：空闲回收 {trim or '关闭'}，日志上限 {maxlog or '不限'} MB，"
            f"伴生服务 {self.service_mode_var.get()}（窗口 {window}s）",
            "info",
        )

    def reload_config(self) -> None:
        try:
            self.cfg = Config.load(self.config_path)
        except Exception as exc:
            messagebox.showerror("配置读取失败", str(exc), parent=self.root)
            return
        self._stop_engine()
        self._start_engine()
        self._render_config()
        self._append_log("配置已重新加载，监护已按新配置重启", "info")

    # ---------------------------------------------------------------- 关于页

    def _build_about_page(self, page: tk.Frame) -> None:
        card = self._card(page)
        card.pack(fill="both", expand=True)

        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="both", expand=True, padx=24, pady=24)

        tk.Label(inner, text="铲屎官", bg=CARD, fg=TEXT, font=font(18, "bold")).pack(anchor="w")
        tk.Label(
            inner,
            text=f"版本 {__version__} · 一个进程，管住所有应用的尾巴",
            bg=CARD,
            fg=MUTED,
            font=font(10),
        ).pack(anchor="w", pady=(4, 18))

        facts = [
            ("运行身份", f"{current_user()}（{'管理员' if not self.degraded else '普通权限，降级运行'}）"),
            ("数据目录", self.data_dir),
            ("配置文件", self.config_path),
            ("日志库", os.path.join(self.data_dir, "chanshiguan.db")),
            ("本体形态", "单进程，不派生任何子进程"),
        ]
        for label, value in facts:
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", pady=6)
            tk.Label(row, text=label, bg=CARD, fg=MUTED, font=font(9), width=10, anchor="w").pack(side="left")
            tk.Label(row, text=value, bg=CARD, fg=TEXT, font=font(9), anchor="w", wraplength=620, justify="left").pack(side="left")

        tk.Label(
            inner,
            text="关闭窗口不会退出，程序会收进系统托盘继续静默监护；\n"
                 "要彻底退出，请在托盘菜单里选择「退出」，或在「关于」里点下面的按钮。",
            bg=CARD,
            fg=MUTED,
            font=font(9),
            justify="left",
        ).pack(anchor="w", pady=(18, 10))
        self._button(inner, "退出铲屎官", self.quit, accent=True).pack(anchor="w")

    # ---------------------------------------------------------------- 托盘

    def _start_tray(self) -> None:
        try:
            from .tray import TrayIcon

            self.tray = TrayIcon(
                on_show=lambda: self.root.after(0, self.show_window),
                on_toggle=lambda: self.root.after(0, self.toggle_pause),
                on_quit=lambda: self.root.after(0, self.quit),
                is_paused=lambda: self.paused,
            )
            self.tray.start()
        except Exception as exc:  # 托盘不可用时退化为普通窗口
            self.tray = None
            self.root.deiconify()
            self._append_log(f"系统托盘不可用（{exc}），窗口关闭即退出", "warn")

    def hide_to_tray(self) -> None:
        if self.tray is None:
            self.quit()
            return
        self.root.withdraw()
        self._append_log("已收进系统托盘，继续在后台监护", "info")

    def _reveal_window(self) -> None:
        """把第一帧画完整再显示：先算布局、再显形、最后恢复不透明。"""
        try:
            # 透明建窗期间有的窗口管理器会把窗口压回 minsize，显形前再钉一次尺寸
            self.root.geometry(self._start_geometry)
            self.root.update_idletasks()
            self.root.deiconify()
            self._darken_titlebar()
            self.root.update_idletasks()
        except tk.TclError:
            pass
        try:
            self.root.attributes("-alpha", 1.0)
        except tk.TclError:
            pass

    def show_window(self) -> None:
        # 先把数据刷完再显示，别让"deiconify"之后的同步刷新卡住第一帧
        try:
            self._refresh_groups()
            self._refresh_resource_page()
            self._layout_resource_body()
            self._refresh_dashboard()
        except Exception:
            pass
        self._reveal_window()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- 引擎

    def _start_engine(self) -> None:
        self.engine = Engine(
            self.cfg,
            self.store,
            on_event=self.events.put,
            degraded=self.degraded,
        )
        self.engine_thread = threading.Thread(
            target=self.engine.run, daemon=True, name="engine"
        )
        self.engine_thread.start()
        self.paused = False
        self._sync_pause_ui()

    def _stop_engine(self) -> bool:
        """停止引擎线程；返回线程是否已确实退出。"""
        if self.engine is not None:
            self.engine.request_stop()
        if self.engine_thread is not None:
            self.engine_thread.join(timeout=6.0)
            alive = self.engine_thread.is_alive()
            self.engine_thread = None
            return not alive
        return True

    def toggle_pause(self) -> None:
        if self.paused:
            self._start_engine()
            self._append_log("已恢复监护，之后新打开的应用会被记录", "good")
        else:
            self._stop_engine()
            self.paused = True
            self._sync_pause_ui()
            self._append_log("已暂停监护，正在运行的应用不再被跟踪", "warn")
        if self.tray is not None:
            self.tray.refresh()

    def _sync_pause_ui(self) -> None:
        if self.paused:
            self.status_pill.configure(text="● 已暂停", bg="#2b2213", fg=WARN)
            self.pause_btn.configure(text="继续")
        else:
            self.status_pill.configure(text="● 监护中", bg=ACCENT_DIM, fg=ACCENT)
            self.pause_btn.configure(text="暂停")
        if self.tray is not None:
            self.tray.set_title("铲屎官 · 已暂停" if self.paused else "铲屎官 · 进程监护中")

    def _drain_events(self) -> None:
        if self._quitting:
            return
        for _ in range(200):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            text, level = self.translator.translate(event)
            kind = str(event.get("event") or "")
            category = "cleanup" if kind.startswith("cleanup") or kind == "group_closed" else "general"
            self._append_log(text, level, category)
            if event.get("event") == "cleanup_result":
                if str(event.get("result")) in ("graceful", "terminated", "killed"):
                    self._cleaned += 1
                    self.stat_cleaned.configure(text=f"{self._cleaned} 个")
        if self._render_dirty:
            self._render_dirty = False
            self._render_logs()
        if not self._quitting:
            self._after_ids["drain"] = self.root.after(120, self._drain_events)

    def _tick(self) -> None:
        if self._quitting:
            return
        # 收在托盘/最小化时窗口不可见，界面刷新没有意义，跳过以免白耗 CPU。
        # 用 state() 而不是 winfo_viewable()：后者在个别主题/自定义标题栏下
        # 会误报 0，导致每秒刷新整条链路停摆，只有拖窗口触发 Configure 才恢复。
        visible = False
        try:
            # Windows 下最大化时 state() 是 "zoomed"，不能只认 "normal"。
            visible = self.root.state() in ("normal", "zoomed") and bool(
                self.root.winfo_ismapped()
            )
        except Exception:
            visible = False
        interval = 1000
        if visible:
            started = time.perf_counter()
            page = getattr(self, "current_page", "")
            # 每一步单独兜底：某一页的渲染异常不能把下一拍的定时器一起带走。
            try:
                self._refresh_groups()
            except Exception as exc:
                self._note_ui_error("refresh_groups", exc)
            if page == "resource":
                try:
                    self._refresh_resource_page()
                    self._layout_resource_body()
                except Exception as exc:
                    self._note_ui_error("refresh_resource", exc)
            elif page == "dash":
                try:
                    self._refresh_dashboard_resource_data()
                    self._refresh_dashboard()
                except Exception as exc:
                    self._note_ui_error("refresh_dashboard", exc)
            cost = time.perf_counter() - started
            # 本轮超过 150ms：下一拍放慢，别让刷新排队把界面压死
            if cost > 0.30:
                interval = 3000
            elif cost > 0.15:
                interval = 2000
        try:
            self._maybe_trim()
            self._maybe_reclaim()
            self._drain_reclaim()
        except Exception as exc:
            self._note_ui_error("tick_housekeeping", exc)
        # finally 语义：无论本轮刷新是否异常，都必须安排下一拍，
        # 否则一次异常就会让整个「每秒刷新」永久停住。
        if not self._quitting:
            self._after_ids["tick"] = self.root.after(interval, self._tick)

    def _drain_reclaim(self) -> None:
        """在主线程收取后台腾内存结果（工作线程不碰任何 Tk 控件）。"""
        while True:
            try:
                stats, error = self._reclaim_queue.get_nowait()
            except queue.Empty:
                return
            self._reclaim_done(stats, error)

    def _maybe_reclaim(self) -> None:
        """按配置的间隔自动腾内存；默认 0 = 关闭，只在手动点按钮时执行。"""
        minutes = int(getattr(self.cfg, "memory_autotrim_minutes", 0) or 0)
        if minutes <= 0:
            self._last_reclaim = time.time()
            return
        if self._reclaiming or not self.root.winfo_viewable():
            return
        if time.time() - self._last_reclaim < minutes * 60:
            return
        self._last_reclaim = time.time()
        self._reclaim_memory()

    def _maybe_trim(self) -> None:
        """收在托盘且长时间无操作时，把工作集交还系统，压低驻留内存。"""
        seconds = int(self.cfg.idle_trim_seconds or 0)
        if seconds <= 0:
            return
        if self.root.winfo_viewable():
            self._last_trim = time.time()
            return
        if time.time() - self._last_trim < seconds:
            return
        self._last_trim = time.time()
        if trim_working_set():
            self._append_log("空闲中，已把工作集交还系统", "muted")

    # ---------------------------------------------------------------- 生命周期

    def run(self) -> None:
        # 界面进程抬到"高于正常"：整机内存吃紧时，避免重绘被大量回收线程/磁盘
        # 换页拖到几秒才响应（只升一档，不抢前台应用）。
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00008000)
        except Exception:
            pass
        self.root.mainloop()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        for job in list(getattr(self, "_after_ids", {}).values()):
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        stopped = self._stop_engine()
        if self.tray is not None:
            self.tray.stop()
        if stopped:
            try:
                self.store.close()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chanshiguan-gui", description="铲屎官 · 桌面界面")
    parser.add_argument("--config", default="", help="配置文件路径")
    parser.add_argument("--data-dir", default="", help="数据目录")
    parser.add_argument("--allow-non-admin", action="store_true", help="非管理员时降级运行")
    parser.add_argument("--no-elevate", action="store_true", help="缺少管理员权限时不自动提权，仅提示")
    parser.add_argument("--show", action="store_true", help="启动时直接显示窗口")
    parser.add_argument(
        "--gui-self-test", action="store_true", help="只构建界面并自检，随后退出"
    )
    return parser


def _error_box(title: str, message: str) -> None:
    root = tk.Tk()
    root.withdraw()
    messagebox.showerror(title, message)
    root.destroy()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _enable_dpi_awareness()
    data_dir = os.path.abspath(args.data_dir or DEFAULT_DATA_DIR)
    config_path = (
        os.path.abspath(args.config) if args.config else os.path.join(data_dir, "config.json")
    )
    os.makedirs(data_dir, exist_ok=True)

    # 单实例闸门：多开的第二个实例在这里就被挡住，不会建组、不会清理。
    if not args.gui_self_test and not acquire_single_instance():
        focus_existing_window()
        return 0

    try:
        cfg = Config.load(config_path)
    except Exception as exc:
        _error_box("配置读取失败", str(exc))
        return 3

    admin = is_admin()
    if cfg.require_admin and not admin and not args.allow_non_admin:
        # 双击 exe 的主路径：直接弹 UAC 自提权；被拒绝时才给出说明。
        release_single_instance()
        if not args.no_elevate and relaunch_as_admin():
            return 0
        acquire_single_instance()
        _error_box(
            "需要管理员权限",
            "铲屎官要清理残留进程，必须用管理员身份运行。\n\n"
            "请右键程序选择「以管理员身份运行」，或使用桌面上的「铲屎官」快捷方式。",
        )
        return 2

    # 常驻实例只允许一个：闸门已在启动最前面拦下重复实例。

    app = Dashboard(
        cfg,
        config_path,
        data_dir,
        degraded=not admin,
        start_hidden=not args.show,
    )

    if args.gui_self_test:
        app._append_log("界面自检：组件构建完成", "info")
        app.root.after(600, app.quit)
        app.run()
        return 0

    app.run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())













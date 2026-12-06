"""桌面界面：仪表盘、通俗工作日志、进程组、配置与系统托盘。

界面线程只做渲染；监护引擎在自己的后台线程里跑，通过队列把事件交回界面。
关闭窗口不会退出程序，而是收进托盘继续静默监护。
"""

from __future__ import annotations

import argparse
import io
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any

from PIL import Image, ImageTk

from . import __version__
from .branding import png_bytes
from .config import AppChildren, Config
from .engine import Engine
from .humanize import LEVELS, LogTranslator
from .paths import DEFAULT_DATA_DIR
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

FAMILY = "Microsoft YaHei UI"

STATUS_TEXT = {"active": "监护中", "pending_cleanup": "待清理", "closed": "已归档"}

LOG_LIMIT = 1200


def font(size: int = 10, weight: str = "normal") -> tuple:
    return (FAMILY, size, weight)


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
        self.records: list[tuple[str, str, str, str]] = []
        self.filter = "important"
        self._has_placeholder = False
        self._render_dirty = False

        self.engine: Engine | None = None
        self.engine_thread: threading.Thread | None = None
        self.paused = False
        self._quitting = False
        self._cleaned = 0
        self._groups_seen = 0
        self._last_trim = time.time()
        self.tray = None

        self.root = tk.Tk()
        self.root.title("铲屎官 · 进程监护")
        self.root.configure(bg=BG)
        self.root.geometry(self._center(1000, 660))
        self.root.minsize(880, 560)
        self._apply_icon()
        self._apply_ttk_style()

        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self._start_engine()
        self._start_tray()

        if start_hidden and self.tray is not None:
            self.root.withdraw()

        self.root.after(120, self._drain_events)
        self.root.after(1000, self._tick)
        self.root.after(80, self._darken_titlebar)

    # ---------------------------------------------------------------- 外观

    def _center(self, width: int, height: int) -> str:
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 3)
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
            "Vertical.TScrollbar",
            background=CARD2,
            troughcolor=BG,
            borderwidth=0,
            arrowcolor=MUTED,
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
        for key in ("log", "groups", "config", "about"):
            frame = tk.Frame(self.content, bg=BG)
            frame.place(relx=0, rely=0, relwidth=1, relheight=1)
            self.pages[key] = frame

        self._build_log_page(self.pages["log"])
        self._build_groups_page(self.pages["groups"])
        self._build_config_page(self.pages["config"])
        self._build_about_page(self.pages["about"])
        self._nav("log")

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
            ("log", "工作日志"),
            ("groups", "进程视图"),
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
        for name, btn in self.nav_buttons.items():
            btn.configure(
                bg=CARD if name == key else BG,
                fg=TEXT if name == key else MUTED,
            )
        self.pages[key].tkraise()

    # ---------------------------------------------------------------- 日志页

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

    def _append_log(self, text: str, level: str, category: str = "general") -> None:
        clock = time.strftime("%H:%M:%S")
        self.records.append((clock, text, level, category))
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
        self.stat_apps.configure(text=f"{self.engine.active_group_count()} 个应用")
        self.stat_members.configure(text=f"{members} 个")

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
            ("清理延迟", f"{self.cfg.cleanup_delay_seconds:.1f} 秒"),
            ("优雅关闭等待", f"{self.cfg.graceful_timeout_ms} 毫秒"),
            ("扫描间隔", f"{self.cfg.scan_interval_ms} 毫秒"),
            ("要求管理员权限", "是" if self.cfg.require_admin else "否"),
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
        self.maxlog_var = tk.StringVar(value=str(self.cfg.max_log_mb))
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
            "日志上限",
            self.maxlog_var,
            "MB；超出后按最旧优先清理并压缩，0 表示不限制",
        )
        row = tk.Frame(settings, bg=CARD2)
        row.pack(fill="x", padx=14, pady=(8, 2))
        self._button(row, "保存设置", self._apply_settings, accent=True).pack(side="left")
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
        children = [item.strip() for item in raw.replace("，", ",").split(",") if item.strip()]
        if not app or not children:
            messagebox.showwarning(
                "还差一点", "应用名和子进程都要填，子进程多个用逗号分隔。", parent=self.root
            )
            return
        self._apply_app_children(
            lambda specs: specs.append(
                AppChildren(app=app, children=children, dir=directory, enabled=True)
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
            maxlog = int(self.maxlog_var.get().strip() or "0")
            window = int(self.window_var.get().strip() or "10")
        except ValueError:
            messagebox.showwarning(
                "数值不正确",
                "空闲回收填整数秒，日志上限填整数 MB，时间窗口填整数秒。",
                parent=self.root,
            )
            return
        if trim < 0 or maxlog < 0 or window < 1:
            messagebox.showwarning(
                "数值不正确",
                "空闲回收与日志上限不能是负数，时间窗口至少 1 秒。",
                parent=self.root,
            )
            return
        try:
            fresh = Config.load(self.config_path)
        except Exception as exc:
            messagebox.showerror("配置读取失败", str(exc), parent=self.root)
            return
        fresh.idle_trim_seconds = trim
        fresh.max_log_mb = maxlog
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

    def show_window(self) -> None:
        self.root.deiconify()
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

    def _stop_engine(self) -> None:
        if self.engine is not None:
            self.engine.request_stop()
        if self.engine_thread is not None:
            self.engine_thread.join(timeout=3.0)
        self.engine_thread = None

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
        self.root.after(120, self._drain_events)

    def _tick(self) -> None:
        if self._quitting:
            return
        self._refresh_groups()
        self._maybe_trim()
        self.root.after(1000, self._tick)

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
        self.root.mainloop()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._stop_engine()
        if self.tray is not None:
            self.tray.stop()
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
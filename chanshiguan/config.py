"""配置加载、保存与默认值。"""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from typing import Any

# 启动器 / 外壳进程：不作为进程组根，其子进程被视为独立应用。
# 没有这一层，Windows 上所有从桌面、资源管理器启动的程序都会被绑定到 explorer.exe。
DEFAULT_LAUNCHERS: list[str] = [
    "explorer.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "wt.exe",
    "conhost.exe",
    "userinit.exe",
    "services.exe",
    "svchost.exe",
    "wininit.exe",
    "dllhost.exe",
    "rundll32.exe",
    "wscript.exe",
    "cscript.exe",
    "mshta.exe",
    "startmenuexperiencehost.exe",
    "searchexperiencehost.exe",
    "shellexperiencehost.exe",
    "applicationframehost.exe",
    "steam.exe",
    "steamwebhelper.exe",
    "epicgameslauncher.exe",
    "battle.net.exe",
    # 同花顺系启动器：自己先探活/更新再拉起主体程序，拉起后即退出。
    # 若把它建为组根，它一退出就会把刚启动的主体程序当残留清理掉。
    "hexinlauncher.exe",
]

# Windows 自身进程：不建组、不清理。
DEFAULT_PROTECTED: list[str] = [
    "system",
    "system idle process",
    "registry",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "fontdrvhost.exe",
    "dwm.exe",
    "sihost.exe",
    "ctfmon.exe",
    "taskhostw.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "runtimebroker.exe",
    "applicationframehost.exe",
    "msmpeng.exe",
    "nissrv.exe",
    "securityhealthservice.exe",
    "audiodg.exe",
    "spoolsv.exe",
    "wudfhost.exe",
    "conhost.exe",
    "taskmgr.exe",
    "memory compression",
]

# 注意：不要在这里排除 python.exe 之类的解释器，否则由脚本启动的应用
# 会整体失去监护能力。铲屎官对自身的排除依靠 pid + 创建时间，不靠进程名。
DEFAULT_GLOBAL_EXCLUSIONS: list[str] = [
    "explorer.exe",
    "dwm.exe",
]

DEFAULT_SCOPE_NOTE = "scope_paths 为空表示监护全系统；填写目录后只监护入口位于这些目录下的进程"


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def _directory_pattern(directory: str) -> str:
    """把目录转成 glob：``D:\\App`` → ``D:\\App\\*``；已含通配符则原样保留。"""
    directory = directory.strip().rstrip("\\/")
    if not directory:
        return ""
    if "*" in directory or "?" in directory:
        return directory
    return directory + "\\*"


@dataclass
class AppChildren:
    """一句话子进程规则：某个应用启动后，这些进程也归它管。

    这是给日常维护准备的最简写法，只关心三件事：
    - ``app``：主程序名（支持通配符）
    - ``children``：属于它的子进程名列表（支持通配符）
    - ``dir``：可选，只在"两份同款软件装在不同目录"时才需要填

    内部会被展开成若干条 :class:`ManualRule`，判定与清理逻辑完全复用。
    """

    app: str = ""
    children: list[str] = field(default_factory=list)
    dir: str = ""
    enabled: bool = True
    note: str = ""

    @staticmethod
    def from_dict(data: dict) -> "AppChildren":
        raw_children = data.get("children") or []
        if isinstance(raw_children, str):
            raw_children = [raw_children]
        return AppChildren(
            app=str(data.get("app") or ""),
            children=[
                str(x).strip() for x in raw_children if str(x).strip()
            ],
            dir=str(data.get("dir") or ""),
            enabled=bool(data.get("enabled", True)),
            note=str(data.get("note") or ""),
        )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass
class ManualRule:
    """手动关联规则：把无法自动判定归属的残留进程绑定到某个应用。"""

    id: str
    main_name: str = ""
    main_path: str = ""
    target_name: str = ""
    target_path: str = ""
    enabled: bool = True
    note: str = ""

    @staticmethod
    def from_dict(data: dict) -> "ManualRule":
        return ManualRule(
            id=str(data.get("id") or ""),
            main_name=str(data.get("main_name") or ""),
            main_path=str(data.get("main_path") or ""),
            target_name=str(data.get("target_name") or ""),
            target_path=str(data.get("target_path") or ""),
            enabled=bool(data.get("enabled", True)),
            note=str(data.get("note") or ""),
        )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass
class AppExclusion:
    """组内独立排除：匹配的成员留在组内，但不参与清理。"""

    app: str = ""
    process: str = ""
    note: str = ""

    @staticmethod
    def from_dict(data: dict) -> "AppExclusion":
        return AppExclusion(
            app=str(data.get("app") or ""),
            process=str(data.get("process") or ""),
            note=str(data.get("note") or ""),
        )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass
class Config:
    # --- 安全与权限 ---
    require_admin: bool = True
    # --- 监护范围 ---
    # True：启动时把已在运行的进程一并纳入判定，随后每轮扫描持续梳理全部进程。
    # 这样"开机先启动铲屎官，再随手打开各种软件"与"先开软件后开铲屎官"两种顺序行为一致。
    adopt_existing_on_start: bool = True
    # True：只有拥有可见窗口的进程才能作为进程组根（即"用户手动打开的应用"）。
    only_interactive_apps: bool = True
    scope_paths: list[str] = field(default_factory=list)
    ignore_windows_dir: bool = True
    # --- 归属判定 ---
    enable_directory_same_origin: bool = True
    directory_origin_max_depth: int = 3
    launcher_whitelist: list[str] = field(default_factory=lambda: list(DEFAULT_LAUNCHERS))
    # 日常维护用这个：{"app": "hexin.exe", "children": ["hexinhelper.exe"]}
    app_children: list[AppChildren] = field(default_factory=list)
    # 高级写法：需要精确到路径/多条件时使用；与 app_children 合并生效
    manual_rules: list[ManualRule] = field(default_factory=list)
    bind_rules_after_main_exit: bool = True
    # --- 清理行为 ---
    cleanup_delay_seconds: float = 2.0
    graceful_timeout_ms: int = 600
    scan_interval_ms: int = 1500
    # --- 排除与保护 ---
    protected_processes: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED))
    global_exclusions: list[str] = field(default_factory=lambda: list(DEFAULT_GLOBAL_EXCLUSIONS))
    app_exclusions: list[AppExclusion] = field(default_factory=list)
    # --- 日志 ---
    log_retention_days: int = 30
    keep_closed_groups: int = 50
    # --- 展示 ---
    show_console_log: bool = True

    # ---------- 序列化 ----------

    @staticmethod
    def from_dict(data: dict) -> "Config":
        cfg = Config()
        for item in dataclasses.fields(Config):
            if item.name not in data:
                continue
            raw = data[item.name]
            current = getattr(cfg, item.name)
            if item.name == "manual_rules":
                cfg.manual_rules = [
                    ManualRule.from_dict(r) for r in raw if isinstance(r, dict)
                ]
            elif item.name == "app_children":
                cfg.app_children = [
                    AppChildren.from_dict(r) for r in raw if isinstance(r, dict)
                ]
            elif item.name == "app_exclusions":
                cfg.app_exclusions = [
                    AppExclusion.from_dict(r) for r in raw if isinstance(r, dict)
                ]
            elif isinstance(current, bool):
                setattr(cfg, item.name, _as_bool(raw, current))
            elif isinstance(current, int):
                try:
                    setattr(cfg, item.name, int(raw))
                except (TypeError, ValueError):
                    pass
            elif isinstance(current, float):
                try:
                    setattr(cfg, item.name, float(raw))
                except (TypeError, ValueError):
                    pass
            elif isinstance(current, list):
                if isinstance(raw, list):
                    setattr(cfg, item.name, [str(x) for x in raw])
            elif isinstance(current, str):
                setattr(cfg, item.name, str(raw))
        return cfg

    def to_dict(self) -> dict:
        data = dataclasses.asdict(self)
        data["app_children"] = [r.to_dict() for r in self.app_children]
        data["manual_rules"] = [r.to_dict() for r in self.manual_rules]
        data["app_exclusions"] = [r.to_dict() for r in self.app_exclusions]
        return data

    # ---------- 规则合并 ----------

    def effective_rules(self) -> list[ManualRule]:
        """把 app_children 展开成 ManualRule，与 manual_rules 合并。"""
        rules = list(self.manual_rules)
        for index, spec in enumerate(self.app_children, start=1):
            if not spec.enabled or not spec.app or not spec.children:
                continue
            main_path = _directory_pattern(spec.dir)
            for child in spec.children:
                rules.append(
                    ManualRule(
                        id=f"children-{index}-{child}",
                        main_name=spec.app,
                        main_path=main_path,
                        target_name=child,
                        target_path=main_path,
                        enabled=True,
                        note=spec.note or f"{spec.app} 的子进程",
                    )
                )
        return rules

    # ---------- 读写 ----------

    @classmethod
    def load(cls, path: str) -> "Config":
        if not os.path.exists(path):
            cfg = cls.default()
            cfg.save(path)
            return cfg
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if not isinstance(data, dict):
            raise ValueError(f"配置文件格式错误，期望 JSON 对象：{path}")
        return cls.from_dict(data)

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(self.to_dict(), fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @classmethod
    def default(cls) -> "Config":
        cfg = cls()
        # 最简写法示范：主程序退出时，这些辅助进程一起走。
        # 带 dir 是为了和另一份同款软件区分；只有一份时 dir 可以留空。
        cfg.app_children = [
            AppChildren(
                app="hexin.exe",
                children=["hexinhelper.exe"],
                dir=r"D:\Program Files\同花顺软件\同花顺\同花顺",
                enabled=True,
                note="同花顺（D 盘）辅助进程，跟随主程序退出",
            )
        ]
        # 两台同花顺各自带一个同名守护进程，靠目录区分，不能只按进程名匹配，
        # 否则 C 盘远航版退出时会把 D 盘同花顺的守护进程一起杀掉。
        cfg.manual_rules = [
            ManualRule(
                id="ths-yuanhang-hxdaemon",
                main_name="",
                main_path=r"C:\同花顺远航版\bin\*",
                target_name="hxdaemonprocess.exe",
                target_path=r"C:\同花顺远航版\bin\hxdaemonprocess\*",
                enabled=True,
                note="同花顺远航版（C 盘）守护进程，仅匹配 C 盘目录",
            ),
            ManualRule(
                id="ths-hexin-hxdaemon",
                main_name="",
                main_path=r"D:\Program Files\同花顺软件\*",
                target_name="hxdaemonprocess.exe",
                target_path=r"D:\Program Files\同花顺软件\同花顺\同花顺\hxdaemonprocess\*",
                enabled=True,
                note="同花顺（D 盘）守护进程，仅匹配 D 盘目录",
            ),
        ]
        return cfg
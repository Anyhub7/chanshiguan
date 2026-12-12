"""配置加载、保存与默认值。"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import time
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


def _clamp_float(value: Any, low: float, high: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _normalize_resource_rule(rule: "ResourceRule") -> None:
    """规则口径收敛：CPU 百分比、内存 MB、冻结模式与时长。"""
    try:
        cpu = float(rule.cpu_percent)
    except (TypeError, ValueError):
        cpu = 0.0
    rule.cpu_percent = 0.0 if cpu <= 0 else max(1.0, min(100.0, round(cpu, 1)))
    try:
        rule.mem_mb = max(0, int(rule.mem_mb))
    except (TypeError, ValueError):
        rule.mem_mb = 0
    try:
        rule.gpu_warn_percent = max(0.0, min(100.0, float(rule.gpu_warn_percent)))
    except (TypeError, ValueError):
        rule.gpu_warn_percent = 0.0
    try:
        rule.net_warn_conns = max(0, int(rule.net_warn_conns))
    except (TypeError, ValueError):
        rule.net_warn_conns = 0
    mode = (rule.duty_when or "off").strip().lower()
    rule.duty_when = mode if mode in ("off", "gpu", "net") else "off"
    try:
        period = int(rule.duty_period_ms)
    except (TypeError, ValueError):
        period = 400
    period = max(100, min(5000, period))
    rule.duty_period_ms = period
    try:
        run = int(rule.duty_run_ms)
    except (TypeError, ValueError):
        run = 120
    rule.duty_run_ms = max(60, min(period - 20, run))


def _directory_pattern(directory: str) -> str:
    """把"程序主目录"转成匹配模式，覆盖其下所有子目录。

    - ``D:\\Apps\\同花顺``   -> ``D:\\Apps\\同花顺\\*``（含 1~N 级子目录）
    - ``D:\\Apps\\同花顺\\hexin.exe`` -> 先取所在目录再同上
    - 已含通配符 -> 原样保留
    """
    directory = directory.strip().strip('"')
    if not directory:
        return ""
    if "*" in directory or "?" in directory:
        return directory
    if directory.lower().endswith((".exe", ".com", ".bat", ".cmd")):
        directory = os.path.dirname(directory)
    directory = directory.rstrip("\\/")
    if not directory:
        return ""
    return directory + "\\*"


@dataclass
class AppChildren:
    """一句话子进程规则：某个应用启动后，这些进程也归它管。

    这是给日常维护准备的最简写法，只关心三件事：
    - ``app``：主程序名（支持通配符）
    - ``children``：属于它的子进程名列表（支持通配符）
    - ``dir``：可选。填"程序主目录"即可（也可直接填主程序 exe 路径），
      其下所有层级的子目录都算；留空时按"与主程序同一安装根"自动判定

    内部会被展开成若干条 :class:`ManualRule`，判定与清理逻辑完全复用。
    """

    app: str = ""
    children: list[str] = field(default_factory=list)
    dir: str = ""
    #: 子进程所在目录。像夸克这类更新器装在 AppData\...Updater 下，
    #: 与主程序不在同一个安装根，必须单独指定，否则会被"同根"判定挡掉。
    child_dir: str = ""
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
            child_dir=str(data.get("child_dir") or ""),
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
class ResourceRule:
    """资源管控规则：给某个应用组设 CPU/内存上限，或只做监测。

    能硬限的只有 CPU 与内存（Job Object）；磁盘/GPU/网络在 Windows 用户态
    没有按进程配额，只能降调度权重并监测，超阈值时的"冻结"是实验性手段。
    """

    app: str = ""
    # 定锚路径：可执行文件全路径或其所在目录。留空＝只按名字匹配（同名进程全部受限），
    # 填了就额外要求"进程落在该路径/目录下"，避免不同厂商的同名进程互相串。
    path: str = ""
    # 整机百分比上限（与任务管理器同口径），0 表示不限
    cpu_percent: float = 0.0
    # 整组提交内存上限（MB），0 表示不限
    mem_mb: int = 0
    # 内存充裕时是否允许放开这条内存上限（紧张时自动恢复）。False＝始终压住
    relax_ok: bool = True
    # 禁止运行：命中即结束进程（适用无法关闭自动更新的更新器）
    block_run: bool = False
    # EcoQoS + BELOW_NORMAL：降低 CPU/磁盘/GPU 调度权重，不冻结、不卡界面
    background: bool = True
    gpu_warn_percent: float = 0.0
    net_warn_conns: int = 0
    # off / gpu / net：超阈值时按占空比冻结（实验性，默认关）
    duty_when: str = "off"
    duty_run_ms: int = 120
    duty_period_ms: int = 400
    enabled: bool = True
    note: str = ""
    # 规则身份：保存时生成，改名/改路径也保持不变。用于审计"这条规则到底是谁、
    # 哪一刻被改成什么"，避免只看 app 名时把两条规则混为一谈。
    rule_id: str = ""

    @staticmethod
    def from_dict(data: dict) -> "ResourceRule":
        def _num(key: str, cast: Any, default: Any) -> Any:
            try:
                return cast(data.get(key, default))
            except (TypeError, ValueError):
                return default

        return ResourceRule(
            app=str(data.get("app") or ""),
            path=str(data.get("path") or ""),
            cpu_percent=_num("cpu_percent", float, 0.0),
            mem_mb=_num("mem_mb", int, 0),
            relax_ok=bool(data.get("relax_ok", True)),
            block_run=bool(data.get("block_run", False)),
            background=bool(data.get("background", True)),
            gpu_warn_percent=_num("gpu_warn_percent", float, 0.0),
            net_warn_conns=_num("net_warn_conns", int, 0),
            duty_when=str(data.get("duty_when") or "off"),
            duty_run_ms=_num("duty_run_ms", int, 120),
            duty_period_ms=_num("duty_period_ms", int, 400),
            enabled=bool(data.get("enabled", True)),
            note=str(data.get("note") or ""),
            rule_id=str(data.get("rule_id") or ""),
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
    # 启动家族自动归集：靠 ProductName/CompanyName、安装根、启动谱系和命名令牌
    # 自动识别辅助模块、更新器、插件宿主，不再为每个软件补一条规则。
    family_auto_bind: bool = True
    # 没有父链可依时，只在这个时间窗内接受家族归并（防止把很久以前启动的
    # 同产品独立实例重新绑到当前应用上）。
    family_bind_window_seconds: float = 120.0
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
    # 数据库体积上限（MB），超出后按最旧优先删除并回收磁盘；0 表示不限制。
    max_log_mb: int = 50
    keep_closed_groups: int = 50
    # --- 资源占用 ---
    # 界面收在托盘期间，每隔这么多秒把工作集交还系统一次；0 表示不回收。
    idle_trim_seconds: int = 600
    # 自动腾内存：每隔这么多分钟回收一次后台进程工作集并清空待机缓存；
    # 0 表示关闭（推荐关闭，手动在资源页点「腾内存」，避免无谓的反复软缺页）。
    memory_autotrim_minutes: int = 0
    # --- 伴生服务 ---
    # 某些应用会通过 services.exe 按需拉起自己的 Windows 服务，父子关系丢失，
    # 既没有可见窗口，也不在主目录下，按常规归属判定抓不到。
    # off     ：不处理
    # suggest ：只在日志里提示"某服务随某应用启动"，不纳管、不停止
    # auto    ：自动纳入该应用的组，应用退出时用 ControlService 正规停止（默认）
    service_companion_mode: str = "auto"
    # 服务进程启动时刻与组根启动时刻相差多少秒以内才算"随它启动"
    service_bind_window_seconds: float = 10.0
    # 服务正规停止超时后，是否降级为强制结束（默认否，避免触发服务恢复策略）
    service_force_stop: bool = False
    # 发送 SERVICE_CONTROL_STOP 后等待服务真正停下的秒数
    service_stop_grace_seconds: float = 2.0
    # 服务排除名单：服务名或可执行文件路径，支持通配符。
    # 命中的服务无论模式如何都不会被纳管（例如被多个程序共用的服务）。
    service_exclusions: list[str] = field(default_factory=list)
    # --- 资源管控 ---
    # 总开关。关闭后既不采样也不施限，铲屎官回到零额外开销。
    resource_control_enabled: bool = True
    # 指标采样周期（秒）：CPU/内存/磁盘
    resource_sample_seconds: float = 3.0
    # GPU 采样周期（秒）：PDH 首次加载约 2.3 秒，必须独立低频，不能进主循环
    resource_gpu_sample_seconds: float = 10.0
    # 连接数采样周期（秒）：每进程一次约 6 毫秒，只在配有 net 规则时才跑
    resource_net_sample_seconds: float = 30.0
    # 内存自适应：整机内存充裕时自动放开内存上限，紧张时再收紧（CPU 上限不受影响）
    memory_adaptive: bool = True
    # 紧张/宽松判定线（整机已用百分比）；进入紧张按 enter，回到 exit 以下才放开
    memory_pressure_enter_percent: float = 85.0
    memory_pressure_exit_percent: float = 75.0
    # 进入紧张时自动腾一次内存（回收后台工作集 + 清待机缓存）
    memory_auto_free: bool = True
    memory_auto_free_interval_seconds: int = 300
    resource_rules: list[ResourceRule] = field(default_factory=list)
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
            elif item.name == "resource_rules":
                cfg.resource_rules = [
                    ResourceRule.from_dict(r) for r in raw if isinstance(r, dict)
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
        data["resource_rules"] = [r.to_dict() for r in self.resource_rules]
        return data

    def normalize(self) -> "Config":
        """把枚举型字段收敛到合法取值，避免配置里写错字导致整块功能静默失效。"""
        mode = (self.service_companion_mode or "auto").strip().lower()
        self.service_companion_mode = mode if mode in ("off", "suggest", "auto") else "auto"
        if self.service_bind_window_seconds < 1.0:
            self.service_bind_window_seconds = 1.0
        if self.service_stop_grace_seconds < 0.0:
            self.service_stop_grace_seconds = 0.0
        # 资源管控：把采样周期与规则收敛到可用范围，写错字不静默失效
        self.resource_sample_seconds = _clamp_float(self.resource_sample_seconds, 0.5, 60.0, 3.0)
        self.resource_gpu_sample_seconds = _clamp_float(
            self.resource_gpu_sample_seconds, 2.0, 300.0, 10.0
        )
        self.resource_net_sample_seconds = _clamp_float(
            self.resource_net_sample_seconds, 5.0, 600.0, 30.0
        )
        self.memory_pressure_enter_percent = _clamp_float(
            self.memory_pressure_enter_percent, 1.0, 100.0, 85.0
        )
        self.memory_pressure_exit_percent = _clamp_float(
            self.memory_pressure_exit_percent, 1.0, 100.0, 75.0
        )
        # 回差至少留 3 个百分点，否则在临界点会来回抖，上限一分钟收放好几次
        if self.memory_pressure_exit_percent > self.memory_pressure_enter_percent - 3.0:
            self.memory_pressure_exit_percent = max(
                1.0, self.memory_pressure_enter_percent - 3.0
            )
        self.memory_auto_free_interval_seconds = int(
            max(60, min(3600, int(self.memory_auto_free_interval_seconds or 300)))
        )
        for rule in self.resource_rules:
            _normalize_resource_rule(rule)
        return self

    # ---------- 规则合并 ----------

    def effective_rules(self) -> list[ManualRule]:
        """把 app_children 展开成 ManualRule，与 manual_rules 合并。"""
        rules = list(self.manual_rules)
        for index, spec in enumerate(self.app_children, start=1):
            if not spec.enabled or not spec.app or not spec.children:
                continue
            main_path = _directory_pattern(spec.dir)
            child_path = _directory_pattern(spec.child_dir) or main_path
            for child in spec.children:
                rules.append(
                    ManualRule(
                        id=f"children-{index}-{child}",
                        main_name=spec.app,
                        main_path=main_path,
                        target_name=child,
                        target_path=child_path,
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
        return cls.from_dict(data).normalize()

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # 覆盖前留一份上一版：配置写坏或升级出错时还能捞回来（.bak 只保留最近一次）
        try:
            if os.path.exists(path):
                shutil.copy2(path, path + ".bak")
        except OSError:
            pass
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(self.to_dict(), fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @classmethod
    def rescue_resource_rules(cls, path: str) -> list["ResourceRule"]:
        """从备份里恢复资源规则（仅在当前配置里的规则为空时调用）。"""
        raw = recover_rules_from_backup(path)
        rules = [ResourceRule.from_dict(r) for r in raw if isinstance(r, dict)]
        for rule in rules:
            _normalize_resource_rule(rule)
        return [r for r in rules if r.app]

    @classmethod
    def default(cls) -> "Config":
        cfg = cls()
        # 最简写法示范：主程序退出时，这些辅助进程一起走。
        # 两台同款软件装在不同盘时，各写一条并填"程序主目录"即可区分；
        # 只装一份时 dir 可以留空（留空按"与主程序同一安装根"自动判定）。
        cfg.app_children = [
            AppChildren(
                app="happ.exe",
                children=["hxdaemonprocess.exe"],
                dir=r"C:\同花顺远航版",
                enabled=True,
                note="同花顺远航版（C 盘）守护进程，跟随主程序退出",
            ),
            AppChildren(
                app="hexin.exe",
                children=["hexinhelper.exe", "hxdaemonprocess.exe"],
                dir=r"D:\Program Files\同花顺软件",
                enabled=True,
                note="同花顺（D 盘）辅助进程，跟随主程序退出",
            ),
        ]
        return cfg.normalize()


def upgrade_config_file(path: str) -> tuple[bool, list[str]]:
    """就地升级配置文件：保留用户已有值，只补齐新增字段，保留未知键。

    升级安装时调用。规则是"缺什么补什么"，绝不覆盖用户改过的值：
    - 文件不存在：写入默认配置；
    - 文件损坏：先备份为 ``*.broken-<时间戳>``，再重建默认配置；
    - 已有字段：原样保留（包括列表类规则，不会被默认示范规则替换）；
    - 新增字段：按当前版本默认值补上；
    - 未知字段：保留，避免用户手写的扩展键被丢掉。

    返回 ``(是否写入, 新增字段名列表)``。
    """
    template = Config.default().to_dict()
    existing: dict[str, Any] = {}
    rewritten_from_scratch = not os.path.exists(path)

    if not rewritten_from_scratch:
        try:
            with open(path, "r", encoding="utf-8") as fp:
                loaded = json.load(fp)
            if isinstance(loaded, dict):
                existing = loaded
            else:
                raise ValueError("配置根节点不是对象")
        except (OSError, ValueError, json.JSONDecodeError):
            backup = f"{path}.broken-{int(time.time())}"
            try:
                shutil.copy2(path, backup)
            except OSError:
                pass
            existing = {}
            rewritten_from_scratch = True

    added = [key for key in template if key not in existing]
    merged: dict[str, Any] = dict(existing)
    for key, value in template.items():
        merged.setdefault(key, value)

    if not added and not rewritten_from_scratch and merged == existing:
        return (False, [])

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # 升级前留底，任何一次改写都能回溯到"升级前那一刻"
    try:
        shutil.copy2(path, f"{path}.pre-{int(time.time())}")
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(merged, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return (True, added)


def recover_rules_from_backup(path: str) -> list[dict]:
    """用户规则被清空/丢失时，从 ``config.json.bak`` 或 ``*.pre-*`` 里捞回最近的一份。

    只捞 ``resource_rules`` 这一个列表，其余配置保持现状——恢复规则比恢复整份配置安全。
    """
    folder = os.path.dirname(os.path.abspath(path))
    candidates = []
    bak = path + ".bak"
    if os.path.exists(bak):
        candidates.append(bak)
    try:
        for name in os.listdir(folder):
            if name.startswith(os.path.basename(path) + ".pre-"):
                candidates.append(os.path.join(folder, name))
    except OSError:
        pass
    candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    for candidate in candidates:
        try:
            with open(candidate, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        rules = data.get("resource_rules") if isinstance(data, dict) else None
        if isinstance(rules, list) and rules:
            return rules
    return []


def _main(argv: list[str]) -> int:
    """命令行入口：``python -m chanshiguan.config --upgrade <config.json>``。"""
    if len(argv) >= 3 and argv[1] == "--upgrade":
        changed, added = upgrade_config_file(argv[2])
        if changed:
            print(f"配置已升级：{argv[2]}")
            if added:
                print("新增字段：" + "、".join(added))
        else:
            print(f"配置无需改动：{argv[2]}")
        return 0
    print("用法：python -m chanshiguan.config --upgrade <config.json>")
    return 2


if __name__ == "__main__":  # pragma: no cover
    import sys

    raise SystemExit(_main(sys.argv))
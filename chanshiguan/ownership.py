"""归属判定规则：纯函数，便于单元测试。

判定优先级（从高到低）：
1. 全局排除 / 系统保护 / 铲屎官自身  -> 不监护、不清理
2. 父子进程树                        -> 归入父进程所在组
3. 目录同源                          -> 归入根目录匹配的组
4. 手动关联规则                      -> 归入主进程匹配的组
5. 都不命中                          -> 作为新根建组，或标记归属未知
"""

from __future__ import annotations

import os

from .config import AppExclusion, Config, ManualRule
from .models import ProcessInfo
from .winutil import (
    glob_match,
    is_drive_root,
    is_in_windows_dir,
    is_within,
    matches_any_name,
    norm_path,
    relative_depth,
)

# 同源判定护栏：根目录处于这些位置时禁用，避免把整盘 / 整个用户目录纳入
MIN_ROOT_DEPTH = 2


def _entry_matches(name: str, path: str, pattern_name: str, pattern_path: str) -> bool:
    """名称维度同时接受进程名与入口文件名（脚本类进程的进程名是解释器）。"""
    if not pattern_name and not pattern_path:
        return False
    if pattern_name:
        entry_name = path.replace("/", "\\").rsplit("\\", 1)[-1]
        if not (
            glob_match(name, pattern_name)
            or (entry_name and glob_match(entry_name, pattern_name))
        ):
            return False
    if pattern_path and not glob_match(path, pattern_path):
        return False
    return True


def rule_matches_main(rule: ManualRule, root_name: str, root_path: str) -> bool:
    """主程序匹配：名称既可以是进程名，也可以是入口文件名（脚本类适用）。"""
    return _entry_matches(
        root_name, root_path, rule.main_name, rule.main_path
    )


#: 这些目录是"容器"而不是产品安装根，向上合并会波及整个盘，必须停住。
_CONTAINER_DIRS = {
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "local",
    "locallow",
    "roaming",
    "users",
    "windows",
    "windowsapps",
    "desktop",
    "documents",
    "downloads",
}


def install_root(path: str) -> str:
    """从入口路径推导安装根目录，用于"同一套软件"的粗判定。

    规则：先看入口所在目录的上一层；如果上一层是容器目录（Program Files、
    AppData、用户目录、盘根等），说明入口本身就装在容器下，则退回入口所在
    目录。这样 ``...\\同花顺远航版\\bin\\hexin.exe`` 得到 ``...\\同花顺远航版``。

    若连入口所在目录都是容器（例如 exe 直接放在 ``Program Files`` 下），
    说明无法判定安装根，返回空串，调用方退化为"只按名称匹配"。
    """
    if not path:
        return ""
    normalized = norm_path(path)
    if "\\" not in normalized:
        return ""
    directory = normalized.rsplit("\\", 1)[0]
    if "\\" not in directory:
        return ""
    parent = directory.rsplit("\\", 1)[0]

    def _usable(candidate: str) -> str:
        leaf = candidate.rsplit("\\", 1)[-1].strip().lower()
        if leaf in _CONTAINER_DIRS or is_drive_root(candidate):
            return ""
        depth = len([p for p in candidate.split("\\") if p])
        if depth < MIN_ROOT_DEPTH:
            return ""
        return candidate

    if not parent or is_drive_root(parent):
        return _usable(directory)
    leaf = parent.rsplit("\\", 1)[-1].strip().lower()
    if leaf in _CONTAINER_DIRS:
        return _usable(directory)
    root = _usable(parent)
    return root or _usable(directory)


def same_install_root(target_path: str, root_path: str) -> bool:
    """目标进程是否与主程序落在同一个安装根下。"""
    root = install_root(root_path)
    if not root:
        return True
    return is_within(target_path, root)


def group_root_is_target(
    rule: ManualRule,
    root_name: str,
    root_path: str,
    main_path: str = "",
) -> bool:
    """某个组的根进程是否就是这条规则要管的那个子进程。

    用于"辅助进程比主程序先起、已经自成一组"的场景：主程序不能再被同目录
    规则并进这一组，而应由它建组、再把辅助进程并回来。
    """
    if not _entry_matches(root_name, root_path, rule.target_name, rule.target_path):
        return False
    if rule.target_path or not main_path:
        return True
    return same_install_root(root_path, main_path)


def rule_matches_target(
    rule: ManualRule,
    info: ProcessInfo,
    root_path: str = "",
) -> bool:
    """规则是否命中该进程。

    ``rule.target_path`` 为空（即用户只写了子进程名、没写目录）时，退化为
    "名称命中 + 与主程序同一安装根"，这样两套装在不同盘的同名软件不会互绑。
    主程序路径未知时不做同根限制。
    """
    if not _entry_matches(
        info.name,
        info.effective_path or info.exe,
        rule.target_name,
        rule.target_path,
    ):
        return False
    if rule.target_path or not root_path:
        return True
    return same_install_root(info.effective_path or info.exe, root_path)


def is_self(info: ProcessInfo, self_pid: int, self_create_time: float) -> bool:
    if info.pid != self_pid:
        return False
    # pid 相同但创建时间差异明显时，说明 pid 被复用，不属于自身
    return abs(info.create_time - self_create_time) < 1.0


def matches_process(info: ProcessInfo, patterns: list[str]) -> bool:
    """进程名或真实入口路径命中任一模式即算命中。"""
    if matches_any_name(info.name, patterns):
        return True
    entry = info.effective_path or info.exe
    return matches_any_name(entry, patterns)


def is_excluded(
    info: ProcessInfo,
    cfg: Config,
    self_pid: int,
    self_create_time: float,
) -> tuple[bool, str]:
    """返回 (是否排除, 原因)。"""
    if is_self(info, self_pid, self_create_time):
        return True, "self"
    if matches_process(info, cfg.protected_processes):
        return True, "protected"
    if matches_process(info, cfg.global_exclusions):
        return True, "global_exclusion"
    return False, ""


def is_launcher(info: ProcessInfo, cfg: Config) -> bool:
    return matches_any_name(info.name, cfg.launcher_whitelist)


def in_scope(info: ProcessInfo, cfg: Config) -> bool:
    """scope_paths 为空表示全系统；非空时只监护入口位于这些目录下的进程。"""
    if not cfg.scope_paths:
        return True
    target = info.effective_path or info.exe
    if not target:
        return False
    return any(is_within(target, root) for root in cfg.scope_paths)


def should_be_root(
    info: ProcessInfo,
    cfg: Config,
    self_pid: int,
    self_create_time: float,
) -> tuple[bool, str]:
    """是否可以把该进程作为进程组根。"""
    excluded, reason = is_excluded(info, cfg, self_pid, self_create_time)
    if excluded:
        return False, reason
    if is_launcher(info, cfg):
        return False, "launcher"
    path = info.effective_path or info.exe
    if not path:
        return False, "no_path"
    if cfg.ignore_windows_dir and is_in_windows_dir(path):
        return False, "windows_dir"
    if not in_scope(info, cfg):
        return False, "out_of_scope"
    return True, ""


def root_dir_usable(root_dir: str) -> tuple[bool, str]:
    """同源判定的根目录是否可用。"""
    if not root_dir:
        return False, "empty_root"
    if is_drive_root(root_dir):
        return False, "drive_root"
    depth = len([p for p in norm_path(root_dir).split("\\") if p])
    if depth < MIN_ROOT_DEPTH:
        return False, "too_shallow"
    return True, ""


def dir_origin_match(
    info: ProcessInfo,
    root_dir: str,
    max_depth: int,
    root_path: str = "",
    root_cmdline: tuple[str, ...] = (),
) -> tuple[bool, int]:
    """候选进程是否与根目录同源，返回 (是否命中, 相对层级)。

    ``root_path`` 与 ``root_cmdline`` 都给出时，**入口与命令行完全相同**的
    进程会被排除：那说明它是同一个程序的另一个独立实例（用户又开了一个
    窗口/又启动了一个常驻小工具），不属于上一个实例启动的附属进程，绝不
    能当作它的残留清理。不同入口（例如同一解释器跑的另一个脚本）不受影响。
    """
    usable, _ = root_dir_usable(root_dir)
    if not usable:
        return False, 999
    if root_path and root_cmdline:
        entry = info.effective_path or info.exe
        if (
            entry.lower() == root_path.lower()
            and tuple(info.cmdline) == tuple(root_cmdline)
        ):
            return False, 999
    app_dir = info.app_dir
    if not app_dir:
        return False, 999
    if not is_within(app_dir, root_dir):
        return False, 999
    depth = relative_depth(app_dir, root_dir)
    if depth > max_depth:
        return False, 999
    return True, depth


def app_exclusion_match(exclusion: AppExclusion, root_name: str, root_path: str, info: ProcessInfo) -> bool:
    """组内独立排除：app 匹配组根，process 匹配成员。空字段不限制。"""
    if exclusion.app:
        if not (glob_match(root_name, exclusion.app) or glob_match(root_path, exclusion.app)):
            return False
    if exclusion.process:
        target = info.effective_path or info.exe
        if not (glob_match(info.name, exclusion.process) or glob_match(target, exclusion.process)):
            return False
    return True


# ---------------------------------------------------------------- 伴生服务判定

# 硬保护名单：安全的底线。这些服务即使被某个应用按需拉起，也不停止——
# 它们分别属于系统安全组件、系统搜索/索引、以及被多款软件共用的授权服务。
SERVICE_PROTECTED_KEYWORDS: tuple[str, ...] = (
    "defender",
    "windefend",
    "sense",
    "securityhealth",
    "wscsvc",
    "mpssvc",
    "bits",
    "wsearch",
    "wmpnetwk",
    "flexnet",
    "clicktorun",
)

# 这些目录下的服务一律不碰：系统目录与安全组件目录。
_SERVICE_EXCLUDE_DIR_PARTS: tuple[str, ...] = (
    "\\windows\\",
    "\\program files\\windows defender",
    "\\programdata\\microsoft\\windows defender",
)

# 用作"厂商同名"比对的弱词：目录名里出现这些词不能证明是同一家的东西。
_GENERIC_DIR_TOKENS: frozenset[str] = frozenset(
    {
        "program files",
        "program files (x86)",
        "programdata",
        "appdata",
        "local",
        "locallow",
        "roaming",
        "bin",
        "bin64",
        "x64",
        "x86",
        "service",
        "services",
        "common files",
        "common",
        "update",
        "updater",
        "launcher",
        "plugins",
        "plugin",
        "tools",
        "lib",
        "lib64",
        "dist",
        "windows",
        "microsoft",
    }
)


def _dir_tokens(path: str) -> list[str]:
    """把路径拆成小写"厂商名"候选：从末级往前取两段，去掉泛用词。"""
    text = (path or "").replace("/", "\\").strip("\\")
    if not text:
        return []
    parts = [p for p in text.split("\\") if p]
    tokens: list[str] = []
    for part in reversed(parts[-3:]):
        lowered = part.strip().lower()
        if not lowered or lowered in _GENERIC_DIR_TOKENS:
            continue
        tokens.append(lowered)
    return tokens


def service_guard(
    service_name: str,
    service_binpath: str,
    start_type: str,
    exclusions: list[str] | None = None,
) -> tuple[bool, str]:
    """第一道闸：这个服务"能不能"被纳管。

    顺序：启动类型 -> 路径 -> 硬保护关键词 -> 用户排除名单。
    与"它属于哪个应用"无关，纯粹是安全护栏。
    """
    if (start_type or "").lower() != "manual":
        return False, "not_manual"

    from .services import exe_from_binpath

    exe_path = exe_from_binpath(service_binpath)
    if not exe_path:
        return False, "no_path"

    lowered_path = exe_path.lower().replace("/", "\\")
    for part in _SERVICE_EXCLUDE_DIR_PARTS:
        if part in lowered_path:
            return False, "system_dir"

    haystack = f"{(service_name or '').lower()}\n{lowered_path}"
    for keyword in SERVICE_PROTECTED_KEYWORDS:
        if keyword in haystack:
            return False, f"protected:{keyword}"

    for pattern in exclusions or ():
        if not pattern:
            continue
        if glob_match(service_name, pattern) or glob_match(exe_path, pattern):
            return False, "user_excluded"

    return True, "ok"


def service_bind_tier(
    service_exe: str,
    service_name: str,
    group_root_exe: str,
    group_root_dir: str,
    service_first_seen: float,
    group_create_time: float,
    window_seconds: float,
) -> str:
    r"""第二道闸：这个服务"该归给哪个应用"，返回归属依据。

    按可信度从高到低：

    ``same_root``   服务程序与主程序在同一安装根下。最强信号，不受时间窗口
                    限制——同一目录里装的东西，按需服务基本就是它自己的。
    ``same_vendor`` 服务程序所在目录的厂商词与主程序目录的厂商词一致
                    （如 ``C:\ProgramData\Nutstore`` 对
                    ``C:\Program Files\Nutstore``）。次强，同样不看时间。
    ``window``      服务首次出现时刻与主程序启动时刻相差在窗口内。最弱，
                    只用于前两者都不成立时。

    都不成立返回空串（不绑定）。
    """
    from .services import exe_from_binpath

    service_path = exe_from_binpath(service_exe)
    if service_path and group_root_exe:
        if same_install_root(service_path, group_root_exe):
            return "same_root"

        service_dirs = _dir_tokens(os.path.dirname(service_path))
        root_dirs = _dir_tokens(
            group_root_dir or os.path.dirname(group_root_exe)
        )
        if service_dirs and root_dirs and service_dirs[0] == root_dirs[0]:
            return "same_vendor"

    if abs(service_first_seen - group_create_time) <= window_seconds:
        return "window"

    return ""

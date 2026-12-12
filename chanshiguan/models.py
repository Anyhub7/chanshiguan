"""数据模型：进程快照、进程组成员、进程组。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

# 归属判定依据
BASIS_ROOT = "root"  # 组根（主进程自身）
BASIS_TREE = "tree"  # 父子进程树
BASIS_DIR = "dir"  # 可执行文件目录同源
BASIS_RULE = "rule"  # 手动关联规则
BASIS_FAMILY = "family"  # 产品身份/启动谱系推导出的同家族

# 进程组状态
GROUP_ACTIVE = "active"
GROUP_PENDING = "pending_cleanup"
GROUP_CLOSED = "closed"

# 解释型程序：真正代表"应用入口"的是脚本参数，而不是解释器 exe
SCRIPT_SUFFIXES = (
    ".py",
    ".pyw",
    ".bat",
    ".cmd",
    ".vbs",
    ".ps1",
    ".js",
    ".mjs",
    ".jar",
)


@dataclass(frozen=True)
class ProcessInfo:
    """某一时刻的单进程快照。"""

    pid: int
    ppid: int
    name: str
    exe: str
    create_time: float
    cmdline: tuple[str, ...] = ()

    @property
    def effective_path(self) -> str:
        """应用真实入口路径。

        对 python.exe / node.exe / cmd.exe 这类解释器，exe 路径并不能代表
        应用所在位置，此时取命令行里第一个存在的脚本文件作为入口。
        """
        if self.cmdline:
            candidates: list[str] = []
            for arg in reversed(self.cmdline[1:]):
                if arg.lower().endswith(SCRIPT_SUFFIXES) and os.path.isabs(arg):
                    candidates.append(arg)
            for arg in candidates:
                try:
                    if os.path.exists(arg):
                        return arg
                except OSError:  # pragma: no cover - 极少数失效路径
                    continue
            if candidates:
                return candidates[0]
        return self.exe

    @property
    def app_dir(self) -> str:
        """应用入口所在目录，用于目录同源判定。"""
        path = self.effective_path or self.exe
        if not path:
            return ""
        try:
            return os.path.dirname(os.path.abspath(path))
        except OSError:  # pragma: no cover
            return ""

    @property
    def identity(self) -> tuple[int, float]:
        """pid + 创建时间，用于识别 pid 复用。"""
        return (self.pid, self.create_time)


@dataclass
class Member:
    """进程组成员。"""

    pid: int
    name: str
    exe: str
    create_time: float
    basis: str
    joined_at: float
    last_seen: float
    rule_id: str = ""
    cmdline: tuple[str, ...] = ()
    # 伴生服务成员：Windows 服务名，清理时用于 ControlService 正规停止
    service_name: str = ""


@dataclass
class Group:
    """一个应用对应的进程组。"""

    gid: int
    root_pid: int
    root_name: str
    root_exe: str
    root_dir: str
    create_time: float
    status: str = GROUP_ACTIVE
    members: dict[int, Member] = field(default_factory=dict)
    main_exited_at: float | None = None
    cleanup_deadline: float | None = None
    # 目录同源判定是否对本组生效。解释器安装目录这类"一个目录下装着无数
    # 互不相关程序"的根目录会被关闭，避免误把别的程序当成残留。
    dir_origin_enabled: bool = True
    dir_origin_note: str = ""
    root_cmdline: tuple[str, ...] = ()

    @property
    def root_present(self) -> bool:
        return self.status == GROUP_ACTIVE

    def alive_members(self) -> list[Member]:
        return [m for m in self.members.values() if m.pid != self.root_pid]
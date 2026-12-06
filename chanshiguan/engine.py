"""监护引擎：扫描、归属归集、主进程退出检测、残留清理。

全部逻辑运行在本进程的单个后台线程里，不创建任何子进程。
"""

from __future__ import annotations

import os
import threading
import time
import traceback
from collections import defaultdict
from collections.abc import Callable
from typing import Any

import psutil

from . import ownership
from .config import Config
from .models import (
    BASIS_ROOT,
    GROUP_ACTIVE,
    GROUP_CLOSED,
    GROUP_PENDING,
    Group,
    Member,
    ProcessInfo,
)
from .store import EventStore
from .winutil import (
    SCRIPT_HOSTS,
    iter_processes,
    terminate_process,
    visible_window_pids,
)

EventCallback = Callable[[dict[str, Any]], None]

# 每隔多少轮做一次全量重建。增量枚举依赖"进程属性在生命周期内不变"，
# 定期重建用于兜住 PID 复用等极端情况，代价被摊薄到几十轮里。
FULL_REFRESH_ROUNDS = 40

# 这些跳过原因只记录一次，避免日志被系统进程刷屏
LOGGED_SKIP_REASONS = {
    "self",
    "global_exclusion",
    "launcher",
    "interpreter_launcher",
    "out_of_scope",
    "no_path",
    "no_window",
    "has_window",
}


class Engine:
    def __init__(
        self,
        cfg: Config,
        store: EventStore,
        on_event: EventCallback | None = None,
        degraded: bool = False,
        window_provider: Callable[[], set[int] | None] | None = None,
    ) -> None:
        self.cfg = cfg
        # app_children 与 manual_rules 合并后的规则表；配置重载时重建引擎生效
        self._rules = cfg.effective_rules()
        self.store = store
        self.on_event = on_event
        self.degraded = degraded
        # 返回 None 表示"无法判定窗口，不做过滤"（单元测试与无窗口站环境）
        self._window_provider = window_provider or visible_window_pids

        self.groups: dict[int, Group] = {}
        self.pid_index: dict[int, int] = {}
        self.known: dict[int, float] = {}
        self._proc_cache: dict[int, ProcessInfo] = {}
        self._rounds_since_full = 0
        # 判定结果缓存：进程属性在其生命周期内不变，配置也只在重启引擎时
        # 才会变化，因此这些结论可以按 pid + 创建时间安全复用。
        self._group_epoch = 0
        self._evaluated: dict[int, tuple[float, int]] = {}
        self._exclusion: dict[int, tuple[float, bool, str]] = {}
        self._root_verdict: dict[int, tuple[float, bool, str]] = {}
        self._skip_logged: set[tuple[int, float, str]] = set()
        self._launcher_pids: set[int] = set()
        self._adopted = False
        self._next_gid = 1
        self._lock = threading.RLock()
        self._stop = threading.Event()

        self.self_pid = os.getpid()
        self_proc = psutil.Process(self.self_pid)
        self.self_create_time = self_proc.create_time()
        self.self_name = self_proc.name()
        try:
            self.self_cmdline = tuple(self_proc.cmdline())
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            self.self_cmdline = ()

    # ---------------------------------------------------------------- 生命周期

    def request_stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def run(self, duration: float | None = None) -> None:
        start = time.time()
        self.log(
            "agent_start",
            result="degraded" if self.degraded else "",
            detail=f"pid={self.self_pid}",
        )
        try:
            while not self._stop.is_set():
                began = time.perf_counter()
                try:
                    self.scan_once()
                except Exception:  # 单轮异常不允许打断整体监护
                    self.log(
                        "internal_error",
                        result="error",
                        detail=traceback.format_exc(limit=3),
                    )
                if duration is not None and time.time() - start >= duration:
                    break
                spent = time.perf_counter() - began
                wait = max(0.05, self.cfg.scan_interval_ms / 1000.0 - spent)
                self._stop.wait(wait)
        finally:
            with self._lock:
                active = [g for g in self.groups.values() if g.status != GROUP_CLOSED]
            self.log(
                "agent_stop",
                detail=f"剩余活跃进程组 {len(active)} 个（退出时不清理，交由下次启动接管）",
            )

    # ---------------------------------------------------------------- 单轮扫描

    def scan_once(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        snapshot = self._take_snapshot()
        visible = self._detect_visible_pids()
        with self._lock:
            self._adopt_existing(snapshot)
            self._launcher_pids = self._detect_launchers(snapshot)
            self._reconcile_identity(snapshot, now)
            self._handover_launcher_groups(snapshot, now)
            self._advance_liveness(snapshot, now)
            self._collect_members(snapshot, now, visible)
            self._run_due_cleanup(snapshot, now, visible)
            self._prune_closed()
            self._prune_stale(snapshot)

    def _take_snapshot(self) -> dict[int, ProcessInfo]:
        """取本轮进程快照。

        只把"正在被监护的进程"交给枚举器逐轮校验创建时间——它们是唯一
        可能被终止的对象，PID 复用必须在这里被识别；其余进程靠缓存复用，
        等它退出后从 PID 列表消失时自然淘汰。
        """
        self._rounds_since_full += 1
        force_full = self._rounds_since_full >= FULL_REFRESH_ROUNDS
        if force_full:
            self._rounds_since_full = 0
        raw = iter_processes(
            self._proc_cache,
            verify=self._watched_pids(),
            force_full=force_full,
        )
        if isinstance(raw, dict):
            return raw
        return {p.pid: p for p in raw}

    def _watched_pids(self) -> set[int]:
        pids = set(self.pid_index)
        for group in self.groups.values():
            if group.status != GROUP_CLOSED:
                pids.add(group.root_pid)
        return pids

    def _detect_visible_pids(self) -> set[int] | None:
        """当前拥有可见窗口的进程集合；None 表示本次不过滤。"""
        if not self.cfg.only_interactive_apps:
            return None
        try:
            pids = self._window_provider()
        except Exception:  # pragma: no cover - 窗口站异常时不过滤，宁可不漏管
            return None
        if pids is None:
            return None
        return set(pids)

    def _adopt_existing(self, snapshot: dict[int, ProcessInfo]) -> None:
        """首轮扫描：按配置决定是否接管铲屎官启动前就已存在的进程。"""
        if self._adopted:
            return
        self._adopted = True
        if self.cfg.adopt_existing_on_start:
            return
        for info in snapshot.values():
            if info.create_time < self.self_create_time:
                self.known.setdefault(info.pid, info.create_time)

    # ---------------------------------------------------------------- 启动器识别

    def _detect_launchers(self, snapshot: dict[int, ProcessInfo]) -> set[int]:
        """识别"解释器启动器"：父进程与子进程同名且命令行完全一致。

        Windows 上 venv 的 python.exe、部分程序的 shim 会先创建一个同名子进程
        再把工作交给它，父进程随即退出。若不识别，父进程退出会被误判为主进程
        结束，进而把真正的应用进程当残留清理掉。
        """
        children: dict[int, list[ProcessInfo]] = defaultdict(list)
        for info in snapshot.values():
            children[info.ppid].append(info)

        launchers: set[int] = set()
        for info in snapshot.values():
            for child in children.get(info.pid, ()):
                if child.create_time < info.create_time - 1.0:
                    continue
                if child.name.lower() != info.name.lower():
                    continue
                if not info.cmdline or tuple(child.cmdline) != tuple(info.cmdline):
                    continue
                launchers.add(info.pid)
                break
        return launchers

    def _handover_launcher_groups(
        self,
        snapshot: dict[int, ProcessInfo],
        now: float,
    ) -> None:
        """已将启动器建为组根时，把组根移交给真正的子进程。"""
        for group in list(self.groups.values()):
            if group.status != GROUP_ACTIVE or group.root_pid not in self._launcher_pids:
                continue
            launcher = snapshot.get(group.root_pid)
            if launcher is None:
                continue
            successor = None
            for info in snapshot.values():
                if info.ppid != launcher.pid:
                    continue
                if info.name.lower() != launcher.name.lower():
                    continue
                if not launcher.cmdline or tuple(info.cmdline) != tuple(launcher.cmdline):
                    continue
                successor = info
                break
            if successor is None:
                continue

            old_pid = group.root_pid
            group.members.pop(old_pid, None)
            self.pid_index.pop(old_pid, None)

            group.root_pid = successor.pid
            group.root_name = successor.name
            group.root_exe = successor.effective_path or successor.exe
            group.root_dir = successor.app_dir
            group.create_time = successor.create_time
            group.members[successor.pid] = Member(
                pid=successor.pid,
                name=successor.name,
                exe=successor.exe,
                create_time=successor.create_time,
                basis=BASIS_ROOT,
                joined_at=now,
                last_seen=now,
            )
            self.pid_index[successor.pid] = group.gid
            self.known[successor.pid] = successor.create_time
            self._bump_epoch()
            self.log(
                "group_handover",
                gid=group.gid,
                pid=successor.pid,
                name=successor.name,
                path=successor.effective_path or successor.exe,
                result="handover",
                detail=f"启动器 {old_pid} -> 实际进程 {successor.pid}",
            )

    # ---------------------------------------------------------------- 身份与存活

    def _is_self_instance(self, info: ProcessInfo) -> bool:
        """铲屎官自身的任何进程实例（含解释器启动器）。"""
        if info.pid == self.self_pid and abs(info.create_time - self.self_create_time) < 1.0:
            return True
        if not self.self_cmdline or not info.cmdline:
            return False
        if info.name.lower() != self.self_name.lower():
            return False
        return tuple(info.cmdline) == self.self_cmdline

    def _reconcile_identity(self, snapshot: dict[int, ProcessInfo], now: float) -> None:
        for pid, gid in list(self.pid_index.items()):
            group = self.groups.get(gid)
            if group is None:
                self.pid_index.pop(pid, None)
                continue
            member = group.members.get(pid)
            info = snapshot.get(pid)
            if info is None:
                if member is not None:
                    group.members.pop(pid, None)
                    self.log(
                        "member_exited",
                        gid=gid,
                        pid=pid,
                        name=member.name,
                        path=member.exe,
                        basis=member.basis,
                        result="exited",
                    )
                self.pid_index.pop(pid, None)
                continue
            if member is not None and abs(member.create_time - info.create_time) > 1.0:
                group.members.pop(pid, None)
                self.pid_index.pop(pid, None)
                self.log(
                    "member_exited",
                    gid=gid,
                    pid=pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result="pid_reused",
                )

    def _advance_liveness(self, snapshot: dict[int, ProcessInfo], now: float) -> None:
        for group in self.groups.values():
            if group.status != GROUP_ACTIVE:
                continue
            root = snapshot.get(group.root_pid)
            alive = root is not None and abs(root.create_time - group.create_time) <= 1.0
            if alive:
                continue
            group.status = GROUP_PENDING
            group.main_exited_at = now
            group.cleanup_deadline = now + max(0.0, self.cfg.cleanup_delay_seconds)
            self.log(
                "main_exited",
                gid=group.gid,
                pid=group.root_pid,
                name=group.root_name,
                path=group.root_exe,
                result="pending_cleanup",
                detail=f"延迟 {self.cfg.cleanup_delay_seconds:.1f}s 后清理残留",
            )

    # ---------------------------------------------------------------- 归属归集

    def _collect_members(
        self,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
    ) -> None:
        ordered = sorted(snapshot.values(), key=lambda p: (p.create_time, p.pid))
        for info in ordered:
            gid = self.pid_index.get(info.pid)
            if gid is not None:
                group = self.groups.get(gid)
                member = group.members.get(info.pid) if group else None
                if member is not None and abs(member.create_time - info.create_time) <= 1.0:
                    member.last_seen = now
                    continue
                if group is not None and group.status != GROUP_CLOSED:
                    self.pid_index.pop(info.pid, None)

            if self._is_self_instance(info):
                self._note_skip(info, "self")
                continue

            excluded, reason = self._excluded(info)
            if excluded:
                self._note_skip(info, reason)
                continue

            if self._binding_settled(info):
                # 自上次组结构变化以来源属判定已失败过一次，本轮不必重试。
                # 组一旦新增或关闭会推进 epoch，届时全体重算。
                pass
            else:
                if self._try_join_by_tree(info, snapshot, now):
                    continue
                if self._try_join_by_dir(info, now):
                    continue
                if self._try_join_by_rule(info, now):
                    continue
                self._evaluated[info.pid] = (info.create_time, self._group_epoch)

            if self._known_before(info):
                continue

            if info.pid in self._launcher_pids:
                self._note_skip(info, "interpreter_launcher")
                self.known[info.pid] = info.create_time
                continue

            allowed, reason = self._root_allowed(info)
            if not allowed:
                self._note_skip(info, reason)
                self.known[info.pid] = info.create_time
                continue
            if visible is not None and info.pid not in visible:
                # 无可见窗口：属于后台进程，不算"用户手动打开的应用"。
                # 不写入 known，窗口出现后的下一轮仍会建组。
                self._note_skip(info, "no_window")
                continue
            self._create_group(info, now)

    # ------------------------------------------------------- 判定结果缓存

    def _excluded(self, info: ProcessInfo) -> tuple[bool, str]:
        stamp = self._exclusion.get(info.pid)
        if stamp is not None and abs(stamp[0] - info.create_time) <= 1.0:
            return stamp[1], stamp[2]
        excluded, reason = ownership.is_excluded(
            info, self.cfg, self.self_pid, self.self_create_time
        )
        self._exclusion[info.pid] = (info.create_time, excluded, reason)
        return excluded, reason

    def _binding_settled(self, info: ProcessInfo) -> bool:
        stamp = self._evaluated.get(info.pid)
        if stamp is None:
            return False
        return (
            abs(stamp[0] - info.create_time) <= 1.0
            and stamp[1] == self._group_epoch
        )

    def _root_allowed(self, info: ProcessInfo) -> tuple[bool, str]:
        stamp = self._root_verdict.get(info.pid)
        if stamp is not None and abs(stamp[0] - info.create_time) <= 1.0:
            return stamp[1], stamp[2]
        allowed, reason = ownership.should_be_root(
            info, self.cfg, self.self_pid, self.self_create_time
        )
        self._root_verdict[info.pid] = (info.create_time, allowed, reason)
        return allowed, reason

    def _bump_epoch(self) -> None:
        """组结构变化：所有"判定失败"的结论作废，下一轮重新尝试归属。"""
        self._group_epoch += 1

    def _try_join_by_tree(
        self,
        info: ProcessInfo,
        snapshot: dict[int, ProcessInfo],
        now: float,
    ) -> bool:
        parent = snapshot.get(info.ppid)
        if parent is None or parent.pid in (0, 4):
            return False
        if parent.create_time > info.create_time + 1.0:
            return False
        parent_gid = self.pid_index.get(parent.pid)
        if parent_gid is None:
            return False
        group = self.groups.get(parent_gid)
        if group is None or group.status == GROUP_CLOSED:
            return False
        self._join(group, info, "tree", now)
        return True

    def _try_join_by_dir(self, info: ProcessInfo, now: float) -> bool:
        if not self.cfg.enable_directory_same_origin:
            return False
        best: tuple[tuple[int, float, int], int] | None = None
        for group in self.groups.values():
            if group.status == GROUP_CLOSED:
                continue
            if not group.dir_origin_enabled:
                continue
            if group.root_pid == info.pid:
                continue
            matched, depth = ownership.dir_origin_match(
                info,
                group.root_dir,
                self.cfg.directory_origin_max_depth,
                group.root_exe,
                group.root_cmdline,
            )
            if not matched:
                continue
            key = (depth, -group.create_time, group.gid)
            if best is None or key < best[0]:
                best = (key, group.gid)
        if best is None:
            return False
        group = self.groups.get(best[1])
        if group is None:
            return False
        self._join(group, info, "dir", now)
        return True

    def _try_join_by_rule(self, info: ProcessInfo, now: float) -> bool:
        for group in self.groups.values():
            if group.status == GROUP_CLOSED:
                continue
            if group.status == GROUP_PENDING:
                if not self.cfg.bind_rules_after_main_exit:
                    continue
                if group.cleanup_deadline is not None and now > group.cleanup_deadline:
                    continue
            if group.root_pid == info.pid:
                continue
            for rule in self._rules:
                if not rule.enabled:
                    continue
                if not ownership.rule_matches_main(rule, group.root_name, group.root_exe):
                    continue
                if not ownership.rule_matches_target(rule, info, group.root_exe):
                    continue
                self._join(group, info, "rule", now, rule_id=rule.id)
                return True
        return False

    def _known_before(self, info: ProcessInfo) -> bool:
        previous = self.known.get(info.pid)
        if previous is None:
            return False
        return abs(previous - info.create_time) <= 1.0

    def _join(
        self,
        group: Group,
        info: ProcessInfo,
        basis: str,
        now: float,
        rule_id: str = "",
    ) -> None:
        group.members[info.pid] = Member(
            pid=info.pid,
            name=info.name,
            exe=info.exe,
            create_time=info.create_time,
            basis=basis,
            joined_at=now,
            last_seen=now,
            rule_id=rule_id,
            cmdline=info.cmdline,
        )
        self.pid_index[info.pid] = group.gid
        self.known[info.pid] = info.create_time
        detail = f"rule={rule_id}" if rule_id else ""
        self.log(
            "member_joined",
            gid=group.gid,
            pid=info.pid,
            name=info.name,
            path=info.exe,
            basis=basis,
            result="joined",
            detail=detail,
        )

    def _create_group(self, info: ProcessInfo, now: float) -> None:
        gid = self._next_gid
        self._next_gid += 1
        group = Group(
            gid=gid,
            root_pid=info.pid,
            root_name=info.name,
            root_exe=info.effective_path or info.exe,
            root_dir=info.app_dir,
            create_time=info.create_time,
            root_cmdline=info.cmdline,
        )
        group.members[info.pid] = Member(
            pid=info.pid,
            name=info.name,
            exe=info.exe,
            create_time=info.create_time,
            basis=BASIS_ROOT,
            joined_at=now,
            last_seen=now,
            cmdline=info.cmdline,
        )
        self.groups[gid] = group
        self.pid_index[info.pid] = gid
        self.known[info.pid] = info.create_time
        self._bump_epoch()
        self.log(
            "group_created",
            gid=gid,
            pid=info.pid,
            name=info.name,
            path=info.effective_path or info.exe,
            basis="root",
            result="active",
            detail=f"root_dir={group.root_dir}",
        )
        usable, why = ownership.root_dir_usable(group.root_dir)
        if not usable:
            group.dir_origin_enabled = False
            group.dir_origin_note = why
            self.log(
                "note",
                gid=gid,
                pid=info.pid,
                name=info.name,
                basis="dir",
                result="disabled",
                detail=f"同源判定对本组不生效：{why}",
            )
        elif self._is_bare_interpreter(info):
            # 形如 `python -m xxx` / `python -c "..."`：拿不到脚本路径时，
            # 入口目录就是解释器安装目录（如 D:\Program Files\Python），
            # 这个目录下的一切同名/异名程序都互不相关，必须禁用同源判定，
            # 否则会把系统里其他 Python 程序当成残留一并清理。
            group.dir_origin_enabled = False
            group.dir_origin_note = "interpreter_root"
            self.log(
                "note",
                gid=gid,
                pid=info.pid,
                name=info.name,
                basis="dir",
                result="disabled",
                detail="同源判定对本组不生效：入口是解释器安装目录（未能确定脚本路径）",
            )

    @staticmethod
    def _is_bare_interpreter(info: ProcessInfo) -> bool:
        """入口仍是解释器本体，说明没能定位到真正的脚本文件。"""
        if (info.effective_path or info.exe) != info.exe:
            return False
        low = (info.name or "").lower()
        stem = low[:-4] if low.endswith(".exe") else low
        return any(stem.startswith(host) for host in SCRIPT_HOSTS)

    def _note_skip(self, info: ProcessInfo, reason: str) -> None:
        if reason not in LOGGED_SKIP_REASONS:
            return
        key = (info.pid, round(info.create_time, 2), reason)
        if key in self._skip_logged:
            return
        self._skip_logged.add(key)
        self.log(
            "process_skipped",
            pid=info.pid,
            name=info.name,
            path=info.exe,
            result=reason,
        )

    def _forget(self, pid: int) -> None:
        """把被豁免清理的进程放回"未判定"状态，下一轮重新评估归属。"""
        self.known.pop(pid, None)
        self._evaluated.pop(pid, None)
        self.pid_index.pop(pid, None)

    # ---------------------------------------------------------------- 清理

    def _run_due_cleanup(
        self,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
    ) -> None:
        for group in list(self.groups.values()):
            if group.status != GROUP_PENDING:
                continue
            if group.cleanup_deadline is not None and now < group.cleanup_deadline:
                continue
            self._cleanup_group(group, snapshot, now, visible)

    def _cleanup_group(
        self,
        group: Group,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
    ) -> None:
        self.log(
            "cleanup_start",
            gid=group.gid,
            pid=group.root_pid,
            name=group.root_name,
            path=group.root_exe,
            result="start",
            detail=f"待核查成员 {len(group.members)} 个",
        )

        # 直接复用本轮快照，不再二次全量枚举（少一次整表扫描）
        self._final_collect(group, snapshot, now, visible)

        ordered = sorted(
            group.members.values(), key=lambda m: m.create_time, reverse=True
        )
        for member in ordered:
            if member.pid == group.root_pid:
                continue
            info = snapshot.get(member.pid)
            if info is None or abs(info.create_time - member.create_time) > 1.0:
                self.log(
                    "cleanup_skip",
                    gid=group.gid,
                    pid=member.pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result="already_gone",
                )
                continue
            if (
                member.exe.lower() == group.root_exe.lower()
                and member.cmdline
                and tuple(member.cmdline) == tuple(group.root_cmdline)
            ):
                # 入口与命令行都完全相同：这是同一个程序的另一个独立实例
                self.log(
                    "cleanup_skip",
                    gid=group.gid,
                    pid=member.pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result="same_name_instance",
                )
                self._forget(member.pid)
                continue
            if (
                member.basis == "dir"
                and visible is not None
                and member.pid in visible
            ):
                # 仅对"目录同源"成员做窗口保护：同目录可能混着别的程序，
                # 有窗口就说明用户可能正开着它。
                # 父子进程（tree）与手动规则（rule）是本应用的明确附属，
                # 即使它有自己的窗口（如同花顺的 hexinhelper.exe）也应随主进程清理。
                self.log(
                    "cleanup_skip",
                    gid=group.gid,
                    pid=member.pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result="has_window",
                )
                self._forget(member.pid)
                continue
            if self._is_self_instance(info):
                self.log(
                    "cleanup_skip",
                    gid=group.gid,
                    pid=member.pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result="self_protected",
                )
                continue

            excluded, reason = ownership.is_excluded(
                info, self.cfg, self.self_pid, self.self_create_time
            )
            if excluded:
                self.log(
                    "cleanup_skip",
                    gid=group.gid,
                    pid=member.pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result=f"protected:{reason}",
                )
                continue

            for exclusion in self.cfg.app_exclusions:
                if ownership.app_exclusion_match(
                    exclusion, group.root_name, group.root_exe, info
                ):
                    self.log(
                        "cleanup_skip",
                        gid=group.gid,
                        pid=member.pid,
                        name=member.name,
                        path=member.exe,
                        basis=member.basis,
                        result="app_excluded",
                        detail=exclusion.note,
                    )
                    break
            else:
                outcome = terminate_process(
                    member.pid,
                    member.create_time,
                    self.cfg.graceful_timeout_ms,
                )
                self.log(
                    "cleanup_result",
                    gid=group.gid,
                    pid=member.pid,
                    name=member.name,
                    path=member.exe,
                    basis=member.basis,
                    result=outcome,
                )

        with self._lock:
            group.status = GROUP_CLOSED
            for pid in list(group.members):
                self.pid_index.pop(pid, None)
        self._bump_epoch()
        self.log(
            "group_closed",
            gid=group.gid,
            pid=group.root_pid,
            name=group.root_name,
            path=group.root_exe,
            result="closed",
        )

    def _final_collect(
        self,
        group: Group,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
    ) -> None:
        """主进程已退出后，把窗口期内新出现的归属进程并入本组。

        这里只收拢"确实属于本应用"的进程：同名进程一律跳过（那是同类应用的
        另一个实例，多半是用户在主进程退出后又开了一个新窗口），有可见窗口的
        进程也跳过（用户正开着它）。
        """
        for info in snapshot.values():
            if info.pid in self.pid_index or info.pid == self.self_pid:
                continue
            if self._is_self_instance(info) or info.pid in self._launcher_pids:
                continue
            if not ownership.in_scope(info, self.cfg):
                continue

            parent = snapshot.get(info.ppid)
            if (
                parent is not None
                and parent.create_time <= info.create_time + 1.0
                and parent.pid in group.members
            ):
                self._join(group, info, "tree", now)
                continue

            if self.cfg.enable_directory_same_origin and group.dir_origin_enabled:
                matched, _depth = ownership.dir_origin_match(
                    info,
                    group.root_dir,
                    self.cfg.directory_origin_max_depth,
                    group.root_exe,
                    group.root_cmdline,
                )
                if matched:
                    if visible is not None and info.pid in visible:
                        self._note_skip(info, "has_window")
                        continue
                    self._join(group, info, "dir", now)
                    continue

            if group.status == GROUP_PENDING and not self.cfg.bind_rules_after_main_exit:
                continue
            for rule in self._rules:
                if not rule.enabled:
                    continue
                if not ownership.rule_matches_main(rule, group.root_name, group.root_exe):
                    continue
                if not ownership.rule_matches_target(rule, info, group.root_exe):
                    continue
                self._join(group, info, "rule", now, rule_id=rule.id)
                break

    def _prune_stale(self, snapshot: dict[int, ProcessInfo]) -> None:
        """回收已退出进程留下的索引，避免长跑时字典无界增长。"""
        alive = snapshot.keys()
        for pid in [p for p in self.known if p not in alive]:
            self.known.pop(pid, None)
        for table in (self._evaluated, self._exclusion, self._root_verdict):
            if len(table) > len(alive) * 2 + 32:
                for pid in [p for p in table if p not in alive]:
                    table.pop(pid, None)
        if self._skip_logged:
            self._skip_logged = {k for k in self._skip_logged if k[0] in alive}

    def _prune_closed(self) -> None:
        closed = [g for g in self.groups.values() if g.status == GROUP_CLOSED]
        limit = max(0, self.cfg.keep_closed_groups)
        if len(closed) <= limit:
            return
        closed.sort(key=lambda g: g.gid)
        for group in closed[: len(closed) - limit]:
            self.groups.pop(group.gid, None)

    # ---------------------------------------------------------------- 对外状态

    def snapshot_state(self) -> list[dict[str, Any]]:
        with self._lock:
            result = []
            for group in sorted(self.groups.values(), key=lambda g: g.gid, reverse=True):
                result.append(
                    {
                        "gid": group.gid,
                        "status": group.status,
                        "root_pid": group.root_pid,
                        "root_name": group.root_name,
                        "root_exe": group.root_exe,
                        "root_dir": group.root_dir,
                        "dir_origin_enabled": group.dir_origin_enabled,
                        "dir_origin_note": group.dir_origin_note,
                        "created": time.strftime(
                            "%H:%M:%S", time.localtime(group.create_time)
                        ),
                        "members": [
                            {
                                "pid": m.pid,
                                "name": m.name,
                                "basis": m.basis,
                                "rule_id": m.rule_id,
                                "is_root": m.pid == group.root_pid,
                            }
                            for m in sorted(group.members.values(), key=lambda m: m.pid)
                        ],
                        "cleanup_deadline": group.cleanup_deadline,
                    }
                )
            return result

    def active_group_count(self) -> int:
        with self._lock:
            return sum(1 for g in self.groups.values() if g.status != GROUP_CLOSED)

    # ---------------------------------------------------------------- 日志

    def log(self, event: str, **kwargs: Any) -> None:
        self.store.log(event, **kwargs)
        if self.on_event is not None:
            try:
                self.on_event({"event": event, **kwargs})
            except Exception:  # pragma: no cover - 回调异常不影响监护
                pass
"""监护引擎：扫描、归属归集、主进程退出检测、残留清理。

全部逻辑运行在本进程的单个后台线程里，不创建任何子进程。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import traceback
from collections import defaultdict
from collections.abc import Callable
from typing import Any

import psutil

from . import family, ownership, services
from .config import Config
from .models import (
    BASIS_FAMILY,
    BASIS_ROOT,
    GROUP_ACTIVE,
    GROUP_CLOSED,
    GROUP_PENDING,
    Group,
    Member,
    ProcessInfo,
)
from .resources import ResourceManager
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
        # 伴生服务：services.exe 的子进程集合；首轮只登记基线，不绑定
        self._service_child_pids: set[int] = set()
        self._service_seen_pids: set[int] = set()
        self._service_baseline_done = False
        # 已出现但还没认领归属的服务进程：pid -> 首次看到的时间
        self._pending_services: dict[int, float] = {}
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

        # 资源管控：关掉总开关就完全不构造，回到零额外开销
        self.resources: ResourceManager | None = (
            ResourceManager(cfg, self.log) if cfg.resource_control_enabled else None
        )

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
            last_wall = time.time()
            while not self._stop.is_set():
                began = time.perf_counter()
                try:
                    self.scan_once()
                    # 睡眠/休眠时主循环被冻结，唤醒后墙上时钟会跳一大截。
                    # 这一段空档正好是"限制看起来失效"的窗口，起来后立刻重钉一遍。
                    gap = time.time() - last_wall
                    if gap > 15.0 and self.resources is not None:
                        with self._lock:
                            live = list(self.groups.values())
                        self.resources.reassert(live)
                    last_wall = time.time()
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
            if self.resources is not None:
                try:
                    self.resources.shutdown()
                except Exception:  # pragma: no cover - 退出清理不影响日志
                    pass
            self.log(
                "agent_stop",
                detail=f"剩余活跃进程组 {len(active)} 个（退出时不清理，交由下次启动接管）",
            )

    def refresh_rules(self, cfg: Config) -> None:
        """界面改了配置后原地生效：不重启引擎，已建的组与日志都不中断。"""
        with self._lock:
            self.cfg = cfg
            self._rules = cfg.effective_rules()
            self._evaluated.clear()
            self._exclusion.clear()
            if self.resources is not None:
                self.resources.refresh_rules(cfg)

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
            # 服务宿主进程（services.exe 的直接子进程）不参与常规归属判定，
            # 只由伴生服务那一套（含护栏与分级绑定）决定要不要纳管。
            self._service_child_pids = self._service_child_pids_of(snapshot)
            self._collect_members(snapshot, now, visible)
            self._absorb_rule_roots(snapshot, now)
            self._absorb_family_roots(snapshot, now, visible)
            self._capture_companion_services(snapshot, now, self._service_child_pids)
            self._run_due_cleanup(snapshot, now, visible)
            if self.resources is not None:
                # 采样与阈值判定统一走节流周期，绝不进 1.5s 主循环的热路径
                self.resources.tick(self.groups, snapshot, now)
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
                    if self._should_promote(info, group, snapshot, visible):
                        self._promote_subapp(info, group, snapshot, now)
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

            if info.pid in self._service_child_pids:
                # 服务宿主：交给伴生服务判定（护栏 + 分级绑定），不走父子/同目录
                self._note_skip(info, "service_host")
                continue

            if self._binding_settled(info):
                # 自上次组结构变化以来源属判定已失败过一次，本轮不必重试。
                # 组一旦新增或关闭会推进 epoch，届时全体重算。
                pass
            else:
                if self._try_join_by_tree(info, snapshot, now, visible):
                    continue
                if self._try_join_by_rule(info, now):
                    continue
                if self._try_join_by_family(info, snapshot, now, visible):
                    continue
                if self._try_join_by_dir(info, now):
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

    # ------------------------------------------------------- 规则认领的独立组回收

    def _absorb_rule_roots(
        self,
        snapshot: dict[int, ProcessInfo],
        now: float,
    ) -> None:
        """把"先起来、后来才被规则认领"的独立组并回主程序组。

        同一种漏杀的另一个入口：辅助进程比主程序先启动（同花顺 launcher 链），
        它先自成一组；主程序随后启动，规则明明写着"跟着主程序退出"，但已有的
        组不会重新归属，主程序退出后这个组就留了下来。这里按规则方向单向归并：
        只有当本组 root 命中某条启用规则的 target、且那条规则的主程序另有活组
        时才合并，绝不反向吞并主程序组。
        """
        if not self._rules:
            return
        active = [g for g in self.groups.values() if g.status == GROUP_ACTIVE]
        if len(active) < 2:
            return
        for group in list(active):
            if group.status != GROUP_ACTIVE:
                continue
            info = snapshot.get(group.root_pid)
            if info is None or abs(info.create_time - group.create_time) > 1.0:
                continue
            for rule in self._rules:
                if not rule.enabled:
                    continue
                if not ownership.rule_matches_target(rule, info, group.root_exe):
                    continue
                parent = None
                for other in active:
                    if other.gid == group.gid or other.status != GROUP_ACTIVE:
                        continue
                    if not ownership.rule_matches_main(
                        rule, other.root_name, other.root_exe
                    ):
                        continue
                    if ownership.rule_matches_target(rule, info, other.root_exe):
                        parent = other
                        break
                if parent is None:
                    continue
                self._merge_group_into(group, parent, rule.id, now)
                break

    def _merge_group_into(
        self,
        group: Group,
        parent: Group,
        rule_id: str,
        now: float,
        basis: str = "rule",
        evidence: str = "",
    ) -> None:
        moved = 0
        for member in list(group.members.values()):
            if member.pid == parent.root_pid:
                continue
            if group.root_pid == member.pid:
                member.basis = basis
                member.rule_id = rule_id
            elif member.basis != "service":
                member.basis = basis
                member.rule_id = rule_id if basis == "rule" else ""
            parent.members[member.pid] = member
            self.pid_index[member.pid] = parent.gid
            if self.resources is not None:
                self.resources.on_member_left(group.gid, member.pid)
                self.resources.on_member(parent, member.pid)
            moved += 1
        if self.resources is not None:
            self.resources.on_group_closed(group.gid)
        group.status = GROUP_CLOSED
        self._bump_epoch()
        self.log(
            "group_absorbed",
            gid=parent.gid,
            pid=group.root_pid,
            name=group.root_name,
            path=group.root_exe,
            basis=basis,
            result="absorbed",
            detail=(
                f"由 gid={group.gid} 并回主程序组，带入 {moved} 个进程"
                + (f"，rule={rule_id}" if rule_id else "")
                + (f"，依据 {evidence}" if evidence else "")
            ),
        )

    def _absorb_family_roots(
        self,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
    ) -> None:
        """把"辅助模块先启动、先自成组"的旧组合并回后启动的主程序组。

        与规则版互补：规则版按用户名单合并；这里按产品家族证据合并，但只对
        明显属于辅助模块的旧根生效（无窗口 / 名字带 helper/updater 等 / 有规则）。
        两个都带窗口的同产品独立应用（如 Word 和 Excel）绝不互相吞并。
        """
        if not self.cfg.family_auto_bind:
            return
        active = [g for g in self.groups.values() if g.status == GROUP_ACTIVE]
        if len(active) < 2:
            return
        for group in list(active):
            if group.status != GROUP_ACTIVE:
                continue
            helper_info = snapshot.get(group.root_pid)
            if helper_info is None or abs(helper_info.create_time - group.create_time) > 1.0:
                continue
            if not family.absorbable_helper(group, snapshot, visible):
                continue
            candidate: tuple[float, Group, family.FamilyMatch] | None = None
            ties = 0
            for other in active:
                if other.gid == group.gid or other.status != GROUP_ACTIVE:
                    continue
                if other.create_time <= group.create_time:
                    continue
                if family.same_instance(helper_info, other):
                    continue
                if family.looks_like_helper(other.root_name):
                    continue
                same_root = ownership.same_install_root(
                    helper_info.effective_path or helper_info.exe, other.root_exe
                )
                match = family.match(
                    helper_info,
                    other,
                    snapshot,
                    ancestor=False,
                    same_root=same_root,
                )
                if not match.strong or not match.identity_strong:
                    continue
                if candidate is None or other.create_time < candidate[0]:
                    candidate = (other.create_time, other, match)
                    ties = 1
                elif abs(other.create_time - candidate[0]) <= 1.0:
                    ties += 1
            if candidate is None or ties > 1:
                continue
            _key, parent, match = candidate
            self.log(
                "family_absorbed",
                gid=parent.gid,
                pid=group.root_pid,
                name=group.root_name,
                path=group.root_exe,
                basis="family",
                result="absorbed",
                detail=f"辅助模块先成组，按 {match.evidence} 并回 {parent.root_name}",
            )
            self._merge_group_into(
                group, parent, "", now, basis=BASIS_FAMILY, evidence=match.evidence
            )
            break


    def _should_promote(
        self,
        info: ProcessInfo,
        group: Group,
        snapshot: dict[int, ProcessInfo],
        visible: set[int] | None,
    ) -> bool:
        """判断一个已在组里的进程要不要"升"成独立应用组。

        任务管理器把微信的小程序宿主 WeChatAppEx(12) 和主程序 Weixin(5) 列成两个
        应用，而 Chrome 的渲染进程（映像同名 chrome.exe 且无自己的顶层窗口）仍算在
        Chrome 里。所以判据是两条同时成立：①自己拥有可见顶层窗口；②映像名与父进程不同。
        """
        if visible is None or info.pid not in visible:
            return False
        if group is None or group.status == GROUP_CLOSED or group.root_pid == info.pid:
            return False
        # 显式规则优先：用户在「应用子进程」里写明了"hexin.exe → hexinhelper.exe，
        # 跟着主程序一起退出"，这条意图比"它有自己窗口"这种启发式更强，
        # 命中的进程一律留在主程序组里，不升组（否则主程序退出时它就被漏掉了）。
        if self._claimed_as_child(info, group):
            return False
        if self.cfg.family_auto_bind:
            same_root = ownership.same_install_root(
                info.effective_path or info.exe, group.root_exe
            )
            if family.looks_like_helper(info.name) and family.match(
                info,
                group,
                snapshot,
                ancestor=True,
                same_root=same_root,
            ).strong:
                # 同一产品家族的插件宿主/辅助窗口（如微信小程序宿主、夸克桌面
                # 小组件）仍留在主程序组里：主程序退出时才能一起收走。
                # Word/Excel 这类独立主程序即使同目录、同产品，也照常升组。
                return False
        parent = snapshot.get(info.ppid)
        if parent is None:
            return False
        return str(info.name).lower() != str(parent.name).lower()

    def _claimed_as_child(self, info: ProcessInfo, group: Group) -> bool:
        """该进程是否被某条启用的「应用子进程 / 手动关联」规则认领到这个组。"""
        return bool(self._claiming_rule_id(info, group))

    def _claiming_rule_id(self, info: ProcessInfo, group: Group) -> str:
        """返回认领该进程的规则 id（没有则空串）。"""
        for rule in self._rules:
            if not rule.enabled:
                continue
            if not ownership.rule_matches_main(rule, group.root_name, group.root_exe):
                continue
            if ownership.rule_matches_target(rule, info, group.root_exe):
                return rule.id
        return ""

    def _promote_subapp(
        self,
        info: ProcessInfo,
        old_group: Group,
        snapshot: dict[int, ProcessInfo],
        now: float,
    ) -> None:
        old_gid = old_group.gid
        old_group.members.pop(info.pid, None)
        self.pid_index.pop(info.pid, None)
        if self.resources is not None:
            self.resources.on_member_left(old_gid, info.pid)
        self._create_group(info, now)
        new_gid = self.pid_index.get(info.pid)
        new_group = self.groups.get(new_gid) if new_gid is not None else None
        if new_group is None:
            return
        # 它的子孙本来就属于这个子应用，一并迁过去，别让父子被拆在两个组里
        moved = 0
        for other in list(old_group.members.values()):
            ancestor = other.pid
            for _hop in range(64):
                parent = snapshot.get(ancestor)
                if parent is None:
                    break
                ancestor = parent.ppid
                if ancestor == info.pid:
                    old_group.members.pop(other.pid, None)
                    self.pid_index[other.pid] = new_gid
                    other.basis = "subapp"
                    new_group.members[other.pid] = other
                    if self.resources is not None:
                        self.resources.on_member_left(old_gid, other.pid)
                        self.resources.on_member(new_group, other.pid)
                    moved += 1
                    break
        self.log(
            "group_subapp",
            gid=new_gid,
            pid=info.pid,
            name=info.name,
            path=info.effective_path or info.exe,
            basis="subapp",
            result="promoted",
            detail=f"从 gid={old_gid} 独立成组，带过去 {moved} 个进程",
        )
        self._bump_epoch()

    def _try_join_by_tree(
        self,
        info: ProcessInfo,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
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
        # 带窗口的异名子进程可能在父进程里"另开了一个独立应用"（文件管理器
        # 启动迅雷、终端启动浏览器）。先看是否属于同一强家族，否则划清边界。
        if self.cfg.family_auto_bind:
            claimed = self._claimed_as_child(info, group)
            root_path = group.root_exe
            same_root = ownership.same_install_root(
                info.effective_path or info.exe, root_path
            )
            match = family.match(
                info,
                group,
                snapshot,
                ancestor=True,
                same_root=same_root,
            )
            if family.tree_boundary(
                info,
                group,
                snapshot,
                visible,
                claimed_by_rule=claimed,
                family_match=match,
            ):
                if family.is_shell_host(info) or family.has_shell_ancestor(
                    snapshot, info.ppid, group.root_pid
                ):
                    detail = (
                        f"父进程属于 {group.root_name}，但它是终端/脚本宿主"
                        "或由终端启动，按独立任务处理"
                    )
                else:
                    detail = (
                        f"父进程属于 {group.root_name}，但它有自己的窗口且不属于"
                        f"同一产品家族（{match.evidence}），按独立应用处理"
                    )
                self.log(
                    "family_boundary",
                    pid=info.pid,
                    name=info.name,
                    path=info.effective_path or info.exe,
                    basis="tree",
                    result="independent",
                    detail=detail,
                )
                return False
        self._join(group, info, "tree", now)
        return True

    def _rule_main_owns_root(self, info: ProcessInfo, group: Group) -> bool:
        """info 是某条规则的主程序，而 group 的根正是它的子进程。"""
        path = info.effective_path or info.exe
        for rule in self._rules:
            if not rule.enabled:
                continue
            if not ownership.rule_matches_main(rule, info.name, path):
                continue
            if ownership.group_root_is_target(
                rule, group.root_name, group.root_exe, path
            ):
                return True
        return False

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
            if self._rule_main_owns_root(info, group):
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

    def _try_join_by_family(
        self,
        info: ProcessInfo,
        snapshot: dict[int, ProcessInfo],
        now: float,
        visible: set[int] | None = None,
    ) -> bool:
        """父链断了以后，靠产品身份/安装根把后台辅助进程认回主程序。

        只接管"没有自己窗口"的后台进程：更新器、守护模块、插件后台。带窗口
        的异名进程一律按独立应用处理，避免把用户另开的一个程序算成残留。
        """
        if not self.cfg.family_auto_bind:
            return False
        if visible is not None and info.pid in visible:
            return False
        best: tuple[float, Group, family.FamilyMatch] | None = None
        ties = 0
        for group in self.groups.values():
            if group.status == GROUP_CLOSED or group.root_pid == info.pid:
                continue
            if group.status == GROUP_PENDING and not self.cfg.bind_rules_after_main_exit:
                continue
            if family.same_instance(info, group):
                continue
            if abs(info.create_time - group.create_time) > max(
                1.0, float(self.cfg.family_bind_window_seconds)
            ):
                continue
            same_root = ownership.same_install_root(
                info.effective_path or info.exe, group.root_exe
            )
            match = family.match(
                info,
                group,
                snapshot,
                ancestor=False,
                same_root=same_root,
            )
            if not match.strong or not match.identity_strong:
                continue
            key = group.create_time
            if best is None or key > best[0]:
                best = (key, group, match)
                ties = 1
            elif abs(key - best[0]) <= 1.0:
                ties += 1
        if best is None:
            return False
        if ties > 1:
            self.log(
                "family_ambiguous",
                pid=info.pid,
                name=info.name,
                path=info.effective_path or info.exe,
                basis="family",
                result="ambiguous",
                detail="同时符合多个应用家族，放弃自动归并",
            )
            return False
        _key, group, match = best
        self.log(
            "family_joined",
            gid=group.gid,
            pid=info.pid,
            name=info.name,
            path=info.effective_path or info.exe,
            basis="family",
            result="joined",
            detail=f"依据 {match.evidence}",
        )
        self._join(group, info, BASIS_FAMILY, now)
        return True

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
        service_name: str = "",
    ) -> None:
        if not rule_id and basis in ("tree", "dir"):
            # 已被用户规则认领的进程记下 rule_id：清理时不再用"有窗口"当成
            # 用户正开着它的证据（同花顺 hexinhelper.exe 就带自己的窗口）。
            rule_id = self._claiming_rule_id(info, group)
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
            service_name=service_name,
        )
        self.pid_index[info.pid] = group.gid
        self.known[info.pid] = info.create_time
        detail = f"rule={rule_id}" if rule_id else ""
        if service_name:
            detail = f"服务 {service_name}"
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
        if self.resources is not None:
            self.resources.on_member(group, info.pid)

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

        if self.resources is not None:
            self.resources.on_group(group)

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

    # ---------------------------------------------------------------- 伴生服务

    def _service_child_pids_of(self, snapshot: dict[int, ProcessInfo]) -> set[int]:
        """services.exe 的直接子进程 PID 集合（服务进程都在这里）。"""
        svc_pid = 0
        for info in snapshot.values():
            if info.name.lower() == "services.exe" and info.pid not in (0, 4):
                svc_pid = info.pid
                break
        if not svc_pid:
            return set()
        return {info.pid for info in snapshot.values() if info.ppid == svc_pid}

    def _capture_companion_services(
        self,
        snapshot: dict[int, ProcessInfo],
        now: float,
        current: set[int] | None = None,
    ) -> None:
        """把"随应用一起被拉起的手动服务"归入该应用的组。

        服务由 services.exe 跨进程拉起，父子关系丢失、没有可见窗口，常规
        判定抓不到；手动启动的服务又不会自己起来，一定有应用在拉它。所以
        这里用两道闸：

        1. ``ownership.service_guard``：能不能纳管（启动类型/路径/保护名单）；
        2. ``ownership.service_bind_tier``：该归给谁（同一安装根 > 同一厂商
           目录 > 启动时间窗口）。

        成本控制：只有 services.exe 出现新的子进程时才枚举服务表（0.7 ms），
        平时这一段完全是空的。候选只在首次出现时查一次详情（0.01 ms/条），
        结果缓存在 ``_pending_services`` 里，直到绑定或超窗。
        """
        mode = (self.cfg.service_companion_mode or "auto").strip().lower()
        if current is None:
            current = self._service_child_pids_of(snapshot)
        new_pids = current - self._service_seen_pids
        self._service_seen_pids = current

        if not self._service_baseline_done:
            # 首轮只登记基线：此刻已经在跑的服务不是"随某个应用刚启动"的。
            self._service_baseline_done = True
            return
        if mode == "off":
            self._pending_services.clear()
            return

        window = max(1.0, float(self.cfg.service_bind_window_seconds))
        expire_after = window * 3

        # 1. 新出现的服务进程进入待定队列（记首次看到的时间）
        for pid in new_pids:
            if pid not in self._pending_services:
                self._pending_services[pid] = now

        # 2. 清掉已经失效的：进程没了、或等太久仍无人认领
        for pid in list(self._pending_services):
            first_seen = self._pending_services[pid]
            if pid not in snapshot or pid in self.pid_index:
                self._pending_services.pop(pid, None)
            elif now - first_seen > expire_after:
                info = snapshot.get(pid)
                self._pending_services.pop(pid, None)
                if info is not None:
                    self.log(
                        "service_unbound",
                        pid=pid,
                        name=info.name,
                        path=info.exe,
                        basis="service",
                        result="no_owner",
                        detail=f"{expire_after:.0f}s 内没有应用认领，未纳入任何组",
                    )

        if not self._pending_services:
            return

        # 3. 一次性拿 pid -> 服务名，只对候选查详情
        running = services.running_service_pids()
        active_groups = [
            g for g in self.groups.values() if g.status == GROUP_ACTIVE
        ]

        for pid in list(self._pending_services):
            info = snapshot.get(pid)
            if info is None:
                self._pending_services.pop(pid, None)
                continue
            service_name = running.get(pid, "")
            if not service_name:
                continue  # 不是"运行中的服务"（比如普通子进程），下一轮再说

            detail = services.service_detail(service_name)
            if detail is None:
                # 无权限或服务已消失：不作为候选，留痕便于排查
                self._pending_services.pop(pid, None)
                self.log(
                    "service_skip",
                    pid=pid,
                    name=info.name,
                    path=info.exe,
                    basis="service",
                    result="no_detail",
                    detail=f"服务 {service_name} 详情不可读（多半是缺少管理员权限）",
                )
                continue

            ok, reason = ownership.service_guard(
                detail.name,
                detail.binpath,
                detail.start_type,
                self.cfg.service_exclusions,
            )
            if not ok:
                self._pending_services.pop(pid, None)
                self.log(
                    "service_skip",
                    pid=pid,
                    name=info.name,
                    path=info.exe,
                    basis="service",
                    result=reason,
                    detail=f"服务 {detail.name} 不纳管",
                )
                continue

            # 按可信度给每个活跃组打 tier，取最高一档；同档多个组视为歧义
            first_seen = self._pending_services[pid]
            scored: list[tuple[int, int, object]] = []
            for group in active_groups:
                tier = ownership.service_bind_tier(
                    detail.binpath,
                    detail.name,
                    group.root_exe,
                    group.root_dir,
                    first_seen,
                    group.create_time,
                    window,
                )
                if not tier:
                    continue
                rank = {"same_root": 3, "same_vendor": 2, "window": 1}[tier]
                scored.append((rank, group.gid, (tier, group)))

            if not scored:
                continue  # 还没有可信归属，留在队列里等下一轮（窗口会兜住）

            best_rank = max(item[0] for item in scored)
            best = [item for item in scored if item[0] == best_rank]
            if len(best) > 1:
                # 同一可信度命中多个组：宁可不绑，也不能错绑
                self._pending_services.pop(pid, None)
                self.log(
                    "service_skip",
                    pid=pid,
                    name=info.name,
                    path=info.exe,
                    basis="service",
                    result="ambiguous",
                    detail=f"服务 {detail.name} 同时符合 {len(best)} 个应用组，放弃绑定",
                )
                continue

            tier, group = best[0][2]
            self._pending_services.pop(pid, None)

            if mode == "suggest":
                self.log(
                    "service_candidate",
                    gid=group.gid,
                    pid=pid,
                    name=info.name,
                    path=info.exe,
                    basis="service",
                    result="suggest",
                    detail=(
                        f"服务 {detail.name} 随「{group.root_name}」启动"
                        f"（依据 {tier}），模式为仅提示，未纳管"
                    ),
                )
                continue

            self._join(
                group,
                info,
                "service",
                now,
                service_name=detail.name,
            )
            self.log(
                "service_captured",
                gid=group.gid,
                pid=pid,
                name=info.name,
                path=info.exe,
                basis="service",
                result=tier,
                detail=f"服务 {detail.name} 已随「{group.root_name}」纳管（依据 {tier}）",
            )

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
        # 清理时按需查一次"pid -> 运行中服务名"，用于把服务交给正规停止接口
        membership_services: dict[int, str] | None = None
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
                and not member.rule_id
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
                # 只要这个 PID 此刻是"运行中的服务"，就走正规停止指令：
                # 直接 TerminateProcess 会被服务的故障恢复策略判成崩溃并自动
                # 重启，反而清不干净。按 pid 现场判断还能兜住"服务是被目录
                # 同源规则收进组"的情况（此时 basis 不是 service）。
                if membership_services is None:
                    membership_services = services.running_service_pids()
                service_name = membership_services.get(member.pid, "")
                if not service_name and member.basis == "service":
                    service_name = member.service_name
                if service_name:
                    outcome = services.stop_service(
                        service_name,
                        float(self.cfg.service_stop_grace_seconds),
                    )
                    if outcome == "service_stop_timeout" and self.cfg.service_force_stop:
                        fallback = terminate_process(
                            member.pid,
                            member.create_time,
                            self.cfg.graceful_timeout_ms,
                        )
                        if fallback in ("terminated", "killed", "gone"):
                            outcome = "service_forced"
                    self.log(
                        "cleanup_result",
                        gid=group.gid,
                        pid=member.pid,
                        name=member.name,
                        path=member.exe,
                        basis=member.basis,
                        result=outcome,
                        detail=f"服务 {service_name}",
                    )
                    continue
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
        if self.resources is not None:
            self.resources.on_group_closed(group.gid)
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
            if info.pid in self._service_child_pids:
                # 服务宿主交给伴生服务判定，这里不按父子/同目录收拢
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
                    rule_id = self._claiming_rule_id(info, group)
                    if rule_id:
                        # 规则已明确认领：即便它开着窗口，也是本应用的附属
                        self._join(group, info, "rule", now, rule_id=rule_id)
                        continue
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
                                "service_name": m.service_name,
                                "is_root": m.pid == group.root_pid,
                            }
                            for m in sorted(group.members.values(), key=lambda m: m.pid)
                        ],
                        "cleanup_deadline": group.cleanup_deadline,
                        "resource": (
                            self.resources.measure(group.gid)
                            if self.resources is not None
                            else {}
                        ),
                    }
                )
            return result

    def active_group_count(self) -> int:
        with self._lock:
            return sum(1 for g in self.groups.values() if g.status != GROUP_CLOSED)

    # ---------------------------------------------------------------- 日志

    def log(self, event: str, **kwargs: Any) -> None:
        try:
            self.store.log(event, **kwargs)
        except sqlite3.Error:
            # 退出时主线程可能已关闭日志库：停止过程中的最后一条日志丢弃即可
            return
        if self.on_event is not None:
            try:
                self.on_event({"event": event, **kwargs})
            except Exception:  # pragma: no cover - 回调异常不影响监护
                pass
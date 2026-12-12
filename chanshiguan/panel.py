"""控制台交互面板：与监护引擎同进程，仅用线程，不创建子进程。"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

from .config import Config
from .engine import Engine
from .store import EventStore

HELP_TEXT = """可用命令：
  list / ls        查看当前正在监护的进程组
  log [n]          查看最近 n 条事件（默认 20 条）
  rules            查看手动关联规则与排除列表
  export [路径]    导出全部事件为 CSV
  status           查看运行概况
  help             显示本帮助
  quit / exit      退出铲屎官（退出时不清理任何进程）
"""

EVENT_LABELS = {
    "agent_start": "启动监护",
    "agent_stop": "停止监护",
    "group_created": "新建进程组",
    "group_handover": "移交组根",
    "member_joined": "进程入组",
    "member_exited": "进程退出",
    "main_exited": "主进程退出",
    "cleanup_start": "开始清理",
    "cleanup_skip": "跳过清理",
    "cleanup_result": "清理结果",
    "group_closed": "归档进程组",
    "process_skipped": "不监护",
    "note": "提示",
    "internal_error": "内部异常",
}

BASIS_LABELS = {
    "root": "组根",
    "tree": "进程树",
    "dir": "目录同源",
    "rule": "手动规则",
    "family": "启动家族",
}


def _fmt_basis(basis: str) -> str:
    return BASIS_LABELS.get(basis, basis or "-")


class Panel(threading.Thread):
    """读 stdin 的命令线程，daemon=True，随主进程退出。"""

    def __init__(self, engine: Engine, store: EventStore, cfg: Config, data_dir: str) -> None:
        super().__init__(name="chanshiguan-panel", daemon=True)
        self.engine = engine
        self.store = store
        self.cfg = cfg
        self.data_dir = data_dir
        self._print_lock = threading.Lock()

    # ---------------------------------------------------------------- 线程主体

    def run(self) -> None:
        self.say(HELP_TEXT)
        while not self.engine.stopped:
            try:
                line = sys.stdin.readline()
            except (KeyboardInterrupt, OSError):  # pragma: no cover
                self.engine.request_stop()
                break
            if not line:
                # 输入被重定向或已关闭，面板自动退出，监护继续
                return
            command = line.strip()
            if not command:
                continue
            if not self.dispatch(command):
                break

    # ---------------------------------------------------------------- 命令分发

    def dispatch(self, command: str) -> bool:
        parts = command.split()
        head = parts[0].lower()
        args = parts[1:]
        if head in ("quit", "exit", "q"):
            self.engine.request_stop()
            return False
        if head in ("help", "?", "h"):
            self.say(HELP_TEXT)
        elif head in ("list", "ls", "l"):
            self.cmd_list()
        elif head == "log":
            limit = 20
            if args:
                try:
                    limit = max(1, min(500, int(args[0])))
                except ValueError:
                    self.say("条数需要是整数")
                    return True
            self.cmd_log(limit)
        elif head in ("rules", "rule"):
            self.cmd_rules()
        elif head == "export":
            self.cmd_export(args[0] if args else "")
        elif head == "status":
            self.cmd_status()
        else:
            self.say(f"未知命令：{head}，输入 help 查看可用命令")
        return True

    # ---------------------------------------------------------------- 输出命令

    def cmd_list(self) -> None:
        groups = self.engine.snapshot_state()
        if not groups:
            self.say("当前没有任何进程组。")
            return
        lines = [f"当前进程组（共 {len(groups)} 个，按 gid 倒序）"]
        for group in groups:
            lines.append("")
            lines.append(
                f"[{group['gid']}] {group['root_name']} (pid {group['root_pid']})"
                f"  状态={group['status']}  启动于 {group['created']}"
            )
            lines.append(f"     入口：{group['root_exe']}")
            lines.append(f"     根目录：{group['root_dir'] or '-'}")
            for member in group["members"]:
                flag = "根" if member["is_root"] else "从"
                rule = f" [{member['rule_id']}]" if member["rule_id"] else ""
                lines.append(
                    f"     - {flag} {member['name']} (pid {member['pid']})"
                    f" 归属={_fmt_basis(member['basis'])}{rule}"
                )
        self.say("\n".join(lines))

    def cmd_log(self, limit: int) -> None:
        rows = self.store.recent(limit)
        if not rows:
            self.say("暂无事件记录。")
            return
        lines = [f"最近 {len(rows)} 条事件（新 -> 旧）"]
        for row in rows:
            label = EVENT_LABELS.get(row["event"], row["event"])
            detail = f"  {row['detail']}" if row.get("detail") else ""
            lines.append(
                f"{row['time_text']}  {label:<10} "
                f"gid={row.get('gid') or '-'} pid={row.get('pid') or '-'} "
                f"{row.get('process_name') or '-'} "
                f"依据={_fmt_basis(row.get('basis', ''))} "
                f"结果={row.get('result') or '-'}{detail}"
            )
        self.say("\n".join(lines))

    def cmd_rules(self) -> None:
        lines = ["应用子进程（主程序退出时一起清理）："]
        if not self.cfg.app_children:
            lines.append("  （空）")
        for spec in self.cfg.app_children:
            state = "启用" if spec.enabled else "禁用"
            where = f" 目录={spec.dir}" if spec.dir else ""
            lines.append(
                f"  - [{state}] {spec.app or '*'} -> "
                f"{'、'.join(spec.children) or '*'}{where}  {spec.note}"
            )
        lines.append("")
        lines.append("高级关联规则：")
        if not self.cfg.manual_rules:
            lines.append("  （空）")
        for rule in self.cfg.manual_rules:
            state = "启用" if rule.enabled else "禁用"
            lines.append(
                f"  - [{rule.id}] {state}  主进程={rule.main_name or rule.main_path or '*'}"
                f" -> 关联={rule.target_name or rule.target_path or '*'}"
                f"  {rule.note}"
            )
        lines.append("")
        lines.append("全局排除：")
        lines.append("  " + ("、".join(self.cfg.global_exclusions) or "（空）"))
        lines.append("")
        lines.append("组内独立排除：")
        if not self.cfg.app_exclusions:
            lines.append("  （空）")
        for item in self.cfg.app_exclusions:
            lines.append(
                f"  - 应用={item.app or '*'} 进程={item.process or '*'}  {item.note}"
            )
        lines.append("")
        lines.append(
            f"目录同源判定：{'开启' if self.cfg.enable_directory_same_origin else '关闭'}"
            f"（最大深度 {self.cfg.directory_origin_max_depth} 层）"
        )
        lines.append(f"清理延迟：{self.cfg.cleanup_delay_seconds:.1f}s")
        self.say("\n".join(lines))

    def cmd_export(self, target: str) -> None:
        if not target:
            name = time.strftime("events_%Y%m%d_%H%M%S.csv")
            target = os.path.join(self.data_dir, "exports", name)
        try:
            path = self.store.export_csv(target)
        except OSError as exc:
            self.say(f"导出失败：{exc}")
            return
        self.say(f"已导出：{path}")

    def cmd_status(self) -> None:
        groups = self.engine.snapshot_state()
        active = [g for g in groups if g["status"] != "closed"]
        pending = [g for g in groups if g["status"] == "pending_cleanup"]
        members = sum(len(g["members"]) for g in active)
        self.say(
            "\n".join(
                [
                    f"监护中进程组：{len(active)} 个（待清理 {len(pending)} 个）",
                    f"在册进程：{members} 个",
                    f"事件总数：{self.store.count()} 条",
                    f"扫描间隔：{self.cfg.scan_interval_ms} ms",
                    f"数据目录：{self.data_dir}",
                ]
            )
        )

    # ---------------------------------------------------------------- 工具

    def say(self, text: str) -> None:
        with self._print_lock:
            try:
                print(text, flush=True)
            except Exception:  # pragma: no cover
                pass


def make_event_printer():
    """生成事件回调：把关键事件实时打印到控制台。"""

    def _print(event: dict[str, Any]) -> None:
        label = EVENT_LABELS.get(event["event"], event["event"])
        if label in ("不监护", "进程入组", "进程退出"):
            return
        name = event.get("name") or "-"
        gid = event.get("gid")
        detail = event.get("detail") or ""
        result = event.get("result") or ""
        stamp = time.strftime("%H:%M:%S")
        line = f"{stamp}  [{label}] gid={gid or '-'} {name} {result} {detail}".rstrip()
        try:
            print(line, flush=True)
        except Exception:  # pragma: no cover
            pass

    return _print
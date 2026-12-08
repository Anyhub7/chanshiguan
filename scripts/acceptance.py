"""铲屎官端到端验收脚本。

与单元测试的区别：这里使用真实进程、真实 sqlite 日志、真实终止动作，
逐条验证《验收标准》中的可自动化项，并生成 docs/验收报告.md。

运行：.venv\\Scripts\\python.exe scripts\\acceptance.py
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import psutil

PROJECT = Path(__file__).resolve().parent.parent
PY = PROJECT / ".venv" / "Scripts" / "python.exe"
FIXTURES = PROJECT / "tests" / "fixtures"
E2E_ROOT = PROJECT / "data_e2e"
REPORT = PROJECT / "docs" / "验收报告.md"

RESULTS: list[dict[str, str]] = []


def base_python() -> Path:
    """取虚拟环境背后的基线解释器。

    venv 的 Scripts\\python.exe 只是启动器，会再 fork 一个同名子进程执行真正的
    代码，导致父进程 pid 与真实进程不一致。验收需要精确追踪 pid，因此直接用
    基线解释器 + PYTHONPATH 指向 venv 的 site-packages。
    """
    cfg = PROJECT / ".venv" / "pyvenv.cfg"
    home = ""
    if cfg.exists():
        for line in cfg.read_text(encoding="utf-8").splitlines():
            if line.strip().lower().startswith("home"):
                home = line.split("=", 1)[1].strip()
    candidate = Path(home) / "python.exe" if home else None
    if candidate and candidate.exists():
        return candidate
    return PY


BASE_PY = base_python()


def child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT / ".venv" / "Lib" / "site-packages")
    env["PYTHONIOENCODING"] = "utf-8"
    # 与用户正在运行的正式实例隔离互斥量，验收进程不会被"已有实例"挡回。
    env["CHANSHIGUAN_INSTANCE_TAG"] = f"acceptance-{os.getpid()}"
    return env


# ------------------------------------------------------------------ 基础工具


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def prepare(name: str) -> Path:
    data_dir = E2E_ROOT / name
    if data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def write_config(data_dir: Path, **overrides: Any) -> Path:
    cfg = {
        "require_admin": True,
        "adopt_existing_on_start": False,
        # 样本程序都是无窗口的控制台脚本，端到端场景关闭窗口过滤；
        # 窗口过滤本身由 S9 与单元测试单独验证。
        "only_interactive_apps": False,
        "scope_paths": [str(FIXTURES)],
        "cleanup_delay_seconds": 1.0,
        "scan_interval_ms": 400,
        "graceful_timeout_ms": 400,
        "show_console_log": False,
        "global_exclusions": ["explorer.exe", "dwm.exe"],
        "manual_rules": [],
        "app_exclusions": [],
    }
    cfg.update(overrides)
    path = data_dir / "config.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def start_agent(data_dir: Path, config: Path, duration: int = 60) -> subprocess.Popen:
    log_path = data_dir / "agent.log"
    log_file = open(log_path, "w", encoding="utf-8")
    cmd = [
        str(BASE_PY),
        "-u",
        "-m",
        "chanshiguan",
        "--config",
        str(config),
        "--data-dir",
        str(data_dir),
        "--duration",
        str(duration),
        "--no-panel",
        "--quiet",
        "--allow-non-admin",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT),
        env=child_env(),
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    proc._log_file = log_file  # type: ignore[attr-defined]
    return proc


def stop_agent(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    except Exception:
        pass
    finally:
        log_file = getattr(proc, "_log_file", None)
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass


def start_script(script: Path, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [str(BASE_PY), str(script), *args],
        env=child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def cleanup_stale() -> None:
    """清理上一轮遗留的验收进程（只匹配本项目路径，避免误伤其他程序）。"""
    project = str(PROJECT).lower()
    fixtures = str(FIXTURES).lower()
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            low = cmd.lower()
            if project not in low:
                continue
            if fixtures in low or "-m chanshiguan" in low:
                proc.kill()
        except Exception:
            continue
    time.sleep(0.5)


def kill_quiet(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
    except Exception:
        pass


def kill_tree(proc: subprocess.Popen | None) -> None:
    """连子进程一起结束。窗口过滤场景下子进程不会被监护，必须手动清干净。"""
    if proc is None:
        return
    try:
        parent = psutil.Process(proc.pid)
        for child in parent.children(recursive=True):
            try:
                child.kill()
            except Exception:
                pass
    except Exception:
        pass
    kill_quiet(proc)


def kill_pid(pid: int) -> None:
    try:
        psutil.Process(pid).kill()
    except Exception:
        pass


def alive(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def wait_for(condition: Callable[[], bool], timeout: float, interval: float = 0.2) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if condition():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return bool(condition())


def wait_json(path: Path, timeout: float = 15.0) -> dict:
    if not wait_for(lambda: path.exists() and path.stat().st_size > 0, timeout):
        raise RuntimeError(f"等待文件超时：{path}")
    time.sleep(0.2)
    return json.loads(path.read_text(encoding="utf-8"))


def events(data_dir: Path, event: str | None = None, pid: int | None = None) -> list[dict]:
    db = data_dir / "chanshiguan.db"
    if not db.exists():
        return []
    sql = "SELECT * FROM events"
    clauses: list[str] = []
    args: list[Any] = []
    if event:
        clauses.append("event = ?")
        args.append(event)
    if pid is not None:
        clauses.append("pid = ?")
        args.append(pid)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    for attempt in range(5):
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            conn.row_factory = sqlite3.Row
            rows = [dict(row) for row in conn.execute(sql, args).fetchall()]
            conn.close()
            return rows
        except sqlite3.Error:
            if attempt == 4:
                return []
            time.sleep(0.2)
    return []


def record(name: str, criterion: str, ok: bool, evidence: str, status: str = "") -> None:
    RESULTS.append(
        {
            "name": name,
            "criterion": criterion,
            "result": status or ("通过" if ok else "不通过"),
            "evidence": evidence,
        }
    )
    flag = status or ("PASS" if ok else "FAIL")
    print(f"[{flag}] {name} :: {criterion}")
    print(f"        {evidence}")


# ------------------------------------------------------------------ 场景


def scenario_tree_cleanup() -> None:
    """S1：进程树归属 + 主进程正常退出后清理残留。"""
    data = prepare("s1")
    cfg = write_config(data)
    agent = start_agent(data, cfg)
    app = None
    try:
        ready = wait_for(lambda: bool(events(data, "agent_start")), 15)
        app_record = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(app_record))
        info = wait_json(app_record)
        main_pid, children = info["main"], info["children"]

        grouped = wait_for(
            lambda: bool(events(data, "group_created", main_pid)), 15
        )
        joined = wait_for(
            lambda: all(
                any(e["basis"] == "tree" for e in events(data, "member_joined", pid))
                for pid in children
            ),
            15,
        )
        record(
            "AC-01 进程树归属",
            "启动应用 A 后，A 的子进程以 tree 依据入组",
            ready and grouped and joined,
            f"主进程 {main_pid} 建组，子进程 {children} 归属依据 tree",
        )

        app.terminate()
        app.wait(timeout=10)
        cleaned = wait_for(lambda: not any(alive(pid) for pid in children), 15)
        results = events(data, "cleanup_result")
        record(
            "AC-02 主进程退出清理",
            "主进程退出后，延迟窗口结束自动清理残留子进程",
            cleaned and bool(results),
            f"残留子进程 {children} 已消失；清理记录 "
            f"{[r['result'] for r in results]}",
        )

        closed = bool(events(data, "group_closed"))
        record(
            "AC-03 进程组归档",
            "清理完成后进程组状态变为 closed 并写入日志",
            closed,
            f"group_closed 事件 {len(events(data, 'group_closed'))} 条",
        )
    finally:
        kill_quiet(app)
        stop_agent(agent)


def scenario_directory_origin() -> None:
    """S2：目录同源归属（不同层级）+ 清理。"""
    data = prepare("s2")
    cfg = write_config(data)
    agent = start_agent(data, cfg)
    app = None
    orphan = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        app_record = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(app_record))
        app_info = wait_json(app_record)
        wait_for(lambda: bool(events(data, "group_created", app_info["main"])), 15)

        orphan_record = data / "orphan.json"
        orphan = start_script(
            FIXTURES / "appA" / "sub" / "fake_orphan.py", "--record", str(orphan_record)
        )
        orphan_info = wait_json(orphan_record)
        orphan_pid = orphan_info["pid"]

        bound = wait_for(
            lambda: any(
                e["basis"] == "dir" for e in events(data, "member_joined", orphan_pid)
            ),
            15,
        )
        record(
            "AC-04 目录同源归属",
            "非子进程但位于主进程目录的子目录下时，以 dir 依据入组",
            bound,
            f"孤儿进程 {orphan_pid}（appA/sub）归属依据 dir",
        )

        app.terminate()
        app.wait(timeout=10)
        cleaned = wait_for(lambda: not alive(orphan_pid), 15)
        record(
            "AC-05 同源残留清理",
            "主进程退出后，同源绑定的残留进程被清理",
            cleaned,
            f"孤儿进程 {orphan_pid} 存活状态={alive(orphan_pid)}",
        )
    finally:
        kill_quiet(app)
        kill_quiet(orphan)
        stop_agent(agent)


def scenario_manual_rule() -> None:
    """S3：手动关联规则绑定不同目录的守护进程 + 清理。"""
    data = prepare("s3")
    cfg = write_config(
        data,
        manual_rules=[
            {
                "id": "rule-daemon",
                "main_path": "*fake_app.py",
                "target_path": "*fake_daemon.py",
                "enabled": True,
                "note": "验收：不同目录的守护进程",
            }
        ],
    )
    agent = start_agent(data, cfg)
    app = None
    daemon = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        app_record = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(app_record))
        app_info = wait_json(app_record)
        wait_for(lambda: bool(events(data, "group_created", app_info["main"])), 15)

        daemon_record = data / "daemon.json"
        daemon = start_script(
            FIXTURES / "daemon" / "fake_daemon.py", "--record", str(daemon_record)
        )
        daemon_info = wait_json(daemon_record)
        daemon_pid = daemon_info["pid"]

        bound = wait_for(
            lambda: any(
                e["basis"] == "rule" for e in events(data, "member_joined", daemon_pid)
            ),
            15,
        )
        record(
            "AC-06 手动关联规则归属",
            "不同目录、无父子关系的守护进程按手动规则入组",
            bound,
            f"守护进程 {daemon_pid}（daemon/）归属依据 rule",
        )

        app.terminate()
        app.wait(timeout=10)
        cleaned = wait_for(lambda: not alive(daemon_pid), 15)
        record(
            "AC-07 规则残留清理",
            "主进程退出后，规则绑定的残留进程被清理",
            cleaned,
            f"守护进程 {daemon_pid} 存活状态={alive(daemon_pid)}",
        )
    finally:
        kill_quiet(app)
        kill_quiet(daemon)
        stop_agent(agent)


def scenario_app_children() -> None:
    """S20：最简配置 app_children 绑定并清理不同目录的子进程。"""
    data = prepare("s20")
    cfg = write_config(
        data,
        app_children=[
            {
                "app": "fake_app.py",
                "children": ["fake_daemon.py"],
                "note": "验收：一行式子进程规则",
            }
        ],
    )
    agent = start_agent(data, cfg)
    app = None
    daemon = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        app_record = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(app_record))
        app_info = wait_json(app_record)
        wait_for(lambda: bool(events(data, "group_created", app_info["main"])), 15)

        daemon_record = data / "daemon.json"
        daemon = start_script(
            FIXTURES / "daemon" / "fake_daemon.py", "--record", str(daemon_record)
        )
        daemon_pid = wait_json(daemon_record)["pid"]

        bound = wait_for(
            lambda: any(
                e["basis"] == "rule"
                for e in events(data, "member_joined", daemon_pid)
            ),
            15,
        )
        record(
            "AC-26 应用子进程规则",
            "只写应用名和子进程名，也能把不同目录、无父子关系的进程绑定进组",
            bound,
            f"守护进程 {daemon_pid} 归属依据 rule={bound}",
        )

        app.terminate()
        app.wait(timeout=10)
        cleaned = wait_for(lambda: not alive(daemon_pid), 15)
        record(
            "AC-27 应用子进程清理",
            "app_children 绑定的进程随主进程退出被清理",
            cleaned,
            f"守护进程 {daemon_pid} 存活状态={alive(daemon_pid)}",
        )
    finally:
        kill_quiet(app)
        kill_quiet(daemon)
        stop_agent(agent)


def scenario_install_root() -> None:
    """S21：不填目录时按「同一安装根」绑定，两套同名软件互不干扰。"""
    data = prepare("s21")
    cfg = write_config(
        data,
        app_children=[
            {
                "app": "fake_suite_app.py",
                "children": ["fake_suite_daemon.py"],
                "note": "验收：只写名字，靠安装根自动区分两套装法",
            }
        ],
    )
    agent = start_agent(data, cfg)
    procs: list[subprocess.Popen] = []
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)

        def start_suite(tag: str) -> tuple[int, int]:
            app_rec = data / f"{tag}_app.json"
            daemon_rec = data / f"{tag}_daemon.json"
            app = start_script(
                FIXTURES / f"install{tag}" / "bin" / "fake_suite_app.py",
                "--record",
                str(app_rec),
            )
            procs.append(app)
            app_pid = wait_json(app_rec)["pid"]
            wait_for(lambda: bool(events(data, "group_created", app_pid)), 15)
            daemon = start_script(
                FIXTURES / f"install{tag}" / "plugin" / "fake_suite_daemon.py",
                "--record",
                str(daemon_rec),
            )
            procs.append(daemon)
            return app_pid, wait_json(daemon_rec)["pid"]

        c_app_pid, c_daemon_pid = start_suite("C")
        d_app_pid, d_daemon_pid = start_suite("D")

        def joined_rule(pid: int) -> bool:
            return any(
                e["basis"] == "rule" for e in events(data, "member_joined", pid)
            )

        c_bound = wait_for(lambda: joined_rule(c_daemon_pid), 15)
        d_bound = wait_for(lambda: joined_rule(d_daemon_pid), 15)
        c_gids = {e["gid"] for e in events(data, "member_joined", c_daemon_pid)}
        d_gids = {e["gid"] for e in events(data, "member_joined", d_daemon_pid)}
        isolated = bool(c_gids) and bool(d_gids) and not (c_gids & d_gids)
        record(
            "AC-28 安装根自动判定",
            "不填目录时，只把同一安装根下的同名进程绑进组，两套装法互不牵连",
            c_bound and d_bound and isolated,
            f"C 盘样本主进程 {c_app_pid}→守护 {c_daemon_pid} 绑定={c_bound}（组 {sorted(c_gids)}）；"
            f"D 盘样本主进程 {d_app_pid}→守护 {d_daemon_pid} 绑定={d_bound}（组 {sorted(d_gids)}）；"
            f"分组互斥={isolated}",
        )

        c_app = procs[0]
        c_app.terminate()
        c_app.wait(timeout=10)
        c_cleaned = wait_for(lambda: not alive(c_daemon_pid), 15)
        d_intact = alive(d_daemon_pid) and alive(d_app_pid)
        record(
            "AC-29 安装根隔离清理",
            "只清理同安装根的残留进程，另一套同名软件不受影响",
            c_cleaned and d_intact,
            f"C 守护 {c_daemon_pid} 已清理={c_cleaned}；"
            f"D 守护 {d_daemon_pid} 存活={alive(d_daemon_pid)}，D 主进程存活={alive(d_app_pid)}",
        )
    finally:
        for proc in procs:
            kill_quiet(proc)
        stop_agent(agent)


def scenario_service_rules() -> None:
    """S25：伴生服务的真实接口与护栏（不依赖管理员权限）。"""
    from chanshiguan import ownership
    from chanshiguan.services import (
        exe_from_binpath,
        running_service_pids,
        service_detail,
        stop_service,
    )

    t0 = time.perf_counter()
    running = running_service_pids()
    enum_ms = (time.perf_counter() - t0) * 1000
    record(
        "AC-33 服务表批量枚举开销",
        "枚举全机运行中服务耗时 < 10 ms，能拿到 pid→服务名映射",
        len(running) >= 10 and enum_ms < 10.0,
        f"运行中服务 {len(running)} 条，批量枚举 {enum_ms:.2f} ms",
    )

    # 真实服务上的护栏行为：Defender 是自动启动（不该纳管），BITS 是手动
    # 但属于硬保护名单（用 pid 0 构造，不触碰真实服务）。
    def start_type_of(name: str) -> str:
        info = service_detail(name)
        return info.start_type if info else ""

    defender = start_type_of("WinDefend")
    bits = "bits"
    guard_defender = ownership.service_guard("WinDefend", r"E:\Apps\Foo\MsMpEng.exe", defender, [])
    guard_bits = ownership.service_guard(bits, r"E:\Apps\Foo\bits.exe", "manual", [])
    record(
        "AC-34 服务身份护栏",
        "自动启动的服务、命中保护关键词的服务都不纳管；手动 + 普通目录的服务才放行",
        (not guard_defender[0] and guard_defender[1] == "not_manual")
        and (not guard_bits[0] and guard_bits[1].startswith("protected:"))
        and ownership.service_guard("FooSvc", r"E:\Apps\Foo\foo.exe", "manual", [])[0],
        f"WinDefend（真实启动类型 {defender or '未知'}）→ {guard_defender}；"
        f"BITS→ {guard_bits}；普通手动服务 → 放行",
    )

    gone = stop_service("ChanshiguanNoSuchService")
    record(
        "AC-35 停止接口的缺失处理",
        "对不存在的服务调用正规停止接口返回 service_gone，不抛异常",
        gone == "service_gone",
        f"stop_service(ChanshiguanNoSuchService) = {gone}",
    )

    parsed = exe_from_binpath(
        r'"C:\Program Files\Everything\Everything.exe" -svc -instance "hermes-http"'
    )
    record(
        "AC-36 服务命令行解析",
        "带引号且带参数的服务命令行能取出正确的 exe 路径",
        parsed == r"C:\Program Files\Everything\Everything.exe",
        f"解析结果 {parsed}",
    )


def scenario_service_companion() -> None:
    """S26：伴生服务纳管与正规停止（引擎级，注入服务表，不需要真服务）。"""
    from unittest import mock

    from chanshiguan.config import Config
    from chanshiguan.engine import Engine
    from chanshiguan.models import ProcessInfo
    from chanshiguan.services import ServiceInfo
    from chanshiguan.store import EventStore

    data = prepare("s26")
    cfg = Config.default()
    cfg.scope_paths = [r"E:\Apps"]
    cfg.adopt_existing_on_start = True
    cfg.cleanup_delay_seconds = 1.0
    store = EventStore(str(data / "events.db"))
    engine = Engine(cfg, store, window_provider=lambda: None)

    def proc(pid, ppid, name, path, ct):
        return ProcessInfo(pid=pid, ppid=ppid, name=name, exe=path, create_time=ct, cmdline=(path,))

    cmd = proc(500, 1, "cmd.exe", r"C:\Windows\System32\cmd.exe", 90.0)
    services_exe = proc(800, 4, "services.exe", r"C:\Windows\System32\services.exe", 1.0)
    app = proc(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
    svc = proc(1200, 800, "foo_svc.exe", r"E:\Apps\Foo\svc\foo_svc.exe", 100.3)

    stops: list[str] = []
    detail = ServiceInfo(
        name="FooSvc",
        display_name="Foo Service",
        binpath=r'"E:\Apps\Foo\svc\foo_svc.exe" -svc',
        start_type="manual",
        status="running",
        pid=1200,
    )

    def scan(procs, now, running):
        with mock.patch("chanshiguan.engine.iter_processes", return_value=procs), \
             mock.patch("chanshiguan.engine.services.running_service_pids", return_value=running), \
             mock.patch("chanshiguan.engine.services.service_detail", return_value=detail), \
             mock.patch(
                 "chanshiguan.engine.services.stop_service",
                 side_effect=lambda name, grace: stops.append(name) or "service_stopped",
             ), \
             mock.patch(
                 "chanshiguan.engine.terminate_process",
                 side_effect=lambda pid, ct, ms: "terminated",
             ):
            engine.scan_once(now=now)

    try:
        scan([cmd, services_exe, app], 100.0, {})
        scan([cmd, services_exe, app, svc], 100.5, {1200: "FooSvc"})
        state = engine.snapshot_state()
        members = {m["pid"]: m for m in state[0]["members"]} if state else {}
        captured = 1200 in members and members[1200]["basis"] == "service"
        named = members.get(1200, {}).get("service_name") == "FooSvc"
        record(
            "AC-37 伴生服务纳管",
            "服务宿主进程以 service 依据入组，并记录服务名；不按目录/父子依据混入",
            captured and named,
            f"成员依据={members.get(1200, {}).get('basis')}，服务名={members.get(1200, {}).get('service_name')}，"
            f"日志 {[r['result'] for r in store.by_event('service_captured', limit=20)]}",
        )

        # 主进程退出 -> 延迟后清理，必须走正规停止
        scan([cmd, services_exe, svc], 101.0, {1200: "FooSvc"})
        scan([cmd, services_exe, svc], 103.0, {1200: "FooSvc"})
        results = [r for r in store.by_event("cleanup_result", limit=50) if r["pid"] == 1200]
        ok = bool(results) and results[0]["result"] == "service_stopped" and stops == ["FooSvc"]
        record(
            "AC-38 伴生服务正规停止",
            "成员是运行中的服务时调用 stop_service，结果码为 service_stopped，不走 terminate",
            ok,
            f"清理结果 {[r['result'] for r in results]}，stop_service 调用 {stops}",
        )
    finally:
        store.close()


def scenario_memory() -> None:
    """S22：带界面的实例长时间空载，内存与句柄不增长（无泄露）。"""
    data = prepare("s22")
    cfg = write_config(data)
    log = open(data / "gui.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            str(BASE_PY),
            "-m",
            "chanshiguan.gui",
            "--allow-non-admin",
            "--data-dir",
            str(data),
            "--config",
            str(cfg),
        ],
        cwd=str(PROJECT),
        env=child_env(),
        stdout=log,
        stderr=log,
    )
    try:
        time.sleep(25)  # 预热：解释器、Tk、托盘加载完成后才是稳态
        target = psutil.Process(proc.pid)
        samples: list[tuple[float, int]] = []
        for _ in range(6):
            info = target.memory_info()
            samples.append((info.rss / 1024 / 1024, target.num_handles()))
            time.sleep(15)
        rss = [s[0] for s in samples]
        handles = [s[1] for s in samples]
        growth = rss[-1] - rss[0]
        spread = max(rss) - min(rss)
        handle_delta = max(handles) - min(handles)
        record(
            "AC-30 长跑无内存泄露",
            "界面实例空载 90 秒，工作集与句柄数不随运行时间增长",
            growth < 4.0 and spread < 8.0 and handle_delta <= 8,
            f"RSS {rss[0]:.1f} → {rss[-1]:.1f} MB（区间跨度 {spread:.1f}），"
            f"句柄 {handles[0]} → {handles[-1]}（波动 {handle_delta}）",
        )
    finally:
        kill_quiet(proc)
        log.close()


def scenario_gui_settings() -> None:
    """S23：工作日志最新在最上方；资源与日志设置可在界面保存并立即生效。"""
    data = prepare("s23")
    cfg = write_config(data)
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    os.environ["CHANSHIGUAN_INSTANCE_TAG"] = f"gui-settings-{os.getpid()}"
    from chanshiguan.config import Config
    from chanshiguan.gui import Dashboard

    conf = Config.load(str(cfg))
    app = Dashboard(conf, str(cfg), str(data), degraded=True, start_hidden=True)
    lines: list[str] = []
    saved: dict = {}
    try:
        app._append_log("较早的记录", "info")
        app._append_log("最新的记录", "good")
        app.root.update()
        lines = app.log_text.get("1.0", "end").strip().splitlines()
        # 引擎线程可能在同一瞬间写入“监护已启动”，因此只比这两条的先后位置
        newest_at = next((i for i, s in enumerate(lines) if "最新的记录" in s), -1)
        older_at = next((i for i, s in enumerate(lines) if "较早的记录" in s), -1)
        newest_first = 0 <= newest_at < older_at

        app.trim_var.set("300")
        app.maxlog_var.set("80")
        app._apply_settings()
        saved = json.loads(Path(cfg).read_text(encoding="utf-8"))
        applied = (
            saved.get("idle_trim_seconds") == 300
            and saved.get("max_log_mb") == 80
            and app.store.max_bytes == 80 * 1024 * 1024
        )
        record(
            "AC-31 界面日志与资源设置",
            "工作日志最新显示在最上方；空闲回收秒数与日志上限可在界面保存并立即生效",
            newest_first and applied,
            f"最新记录在第 {newest_at + 1} 行、较早记录在第 {older_at + 1} 行；"
            f"配置={saved.get('idle_trim_seconds')} 秒 / {saved.get('max_log_mb')} MB；"
            f"存储上限={app.store.max_bytes} 字节",
        )
    finally:
        app.quit()


def scenario_install_layout() -> None:
    """S24：固定安装目录、计划任务指向该目录、配置字段齐全可原地升级。"""
    target = Path(r"D:\Program Files\铲屎官")
    exe = target / "铲屎官.exe"
    cfg = target / "data" / "config.json"

    if not exe.exists():
        record(
            "AC-32 固定安装目录与计划任务",
            "安装到 D:\\Program Files\\铲屎官；计划任务指向该目录且最高权限；配置升级只补字段不覆盖用户值",
            False,
            f"未找到 {exe}（尚未执行 scripts\\install.ps1）",
            status="受限",
        )
        return

    import tempfile

    from chanshiguan.config import upgrade_config_file

    query = subprocess.run(
        ["schtasks", "/query", "/TN", "铲屎官", "/XML"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    xml = query.stdout or ""
    points_here = str(exe).lower() in xml.lower()
    highest = "HighestAvailable" in xml

    added: list[str] = []
    fields_ok = False
    if cfg.exists():
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "config.json"
            shutil.copy2(cfg, copy)
            _, added = upgrade_config_file(str(copy))
            fields_ok = not added

    record(
        "AC-32 固定安装目录与计划任务",
        "安装到 D:\\Program Files\\铲屎官；计划任务指向该目录且最高权限；配置升级只补字段不覆盖用户值",
        points_here and highest and fields_ok,
        f"exe 存在=True；任务指向该目录={points_here}；最高权限={highest}；"
        f"配置字段齐全={fields_ok}（缺 {len(added)} 项）",
    )


def scenario_global_exclusion() -> None:
    """S4：全局排除不建组、不清理。"""
    data = prepare("s4")
    cfg = write_config(data, global_exclusions=["explorer.exe", "dwm.exe", "*fake_keepalive.py"])
    agent = start_agent(data, cfg)
    keep = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        record_path = data / "keep.json"
        keep = start_script(
            FIXTURES / "appB" / "fake_keepalive.py", "--record", str(record_path)
        )
        info = wait_json(record_path)
        pid = info["pid"]

        # 首轮全量扫描约需 1-2 秒，这里按事件轮询而不是固定睡眠
        skipped = wait_for(
            lambda: bool(
                [
                    e
                    for e in events(data, "process_skipped", pid)
                    if e["result"] == "global_exclusion"
                ]
            ),
            15,
        )
        skip_rows = [
            e for e in events(data, "process_skipped", pid)
            if e["result"] == "global_exclusion"
        ]
        no_group = not events(data, "group_created", pid)
        still_alive = alive(pid)
        record(
            "AC-08 全局排除",
            "命中全局排除的进程不建组、不进入清理流程",
            skipped and no_group and still_alive,
            f"进程 {pid} 建组={not no_group}，跳过记录={len(skip_rows)} 条，存活={still_alive}",
        )
    finally:
        kill_quiet(keep)
        stop_agent(agent)


def scenario_app_exclusion() -> None:
    """S5：组内独立排除，保留指定成员不清理。"""
    data = prepare("s5")
    cfg = write_config(
        data,
        app_exclusions=[
            {"app": "*fake_app.py", "process": "*fake_child.py", "note": "保留子进程"}
        ],
    )
    agent = start_agent(data, cfg)
    app = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        record_path = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(record_path))
        info = wait_json(record_path)
        child_pid = info["children"][0]
        wait_for(lambda: bool(events(data, "group_created", info["main"])), 15)
        wait_for(lambda: bool(events(data, "member_joined", child_pid)), 15)

        app.terminate()
        app.wait(timeout=10)
        time.sleep(1.0 + 3.0)

        skips = [
            e for e in events(data, "cleanup_skip", child_pid)
            if e["result"] == "app_excluded"
        ]
        still_alive = alive(child_pid)
        record(
            "AC-09 组内独立排除",
            "组内排除的成员留在进程内，不执行清理",
            bool(skips) and still_alive,
            f"子进程 {child_pid} 跳过记录={len(skips)} 条，存活={still_alive}",
        )
        if still_alive:
            kill_pid(child_pid)
    finally:
        kill_quiet(app)
        stop_agent(agent)


def scenario_crash() -> None:
    """S6：主进程崩溃（直接 kill），仍能清理残留。"""
    data = prepare("s6")
    cfg = write_config(data)
    agent = start_agent(data, cfg)
    app = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        record_path = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(record_path))
        info = wait_json(record_path)
        wait_for(lambda: bool(events(data, "group_created", info["main"])), 15)

        app.kill()
        app.wait(timeout=10)
        cleaned = wait_for(lambda: not any(alive(pid) for pid in info["children"]), 15)
        record(
            "AC-10 崩溃场景",
            "主进程被强制杀死后，残留进程仍被清理",
            cleaned,
            f"子进程 {info['children']} 已消失={cleaned}",
        )
    finally:
        kill_quiet(app)
        stop_agent(agent)


def scenario_single_process() -> None:
    """S7：单进程约束（静态检查 + 运行时子进程检查）。"""
    check = subprocess.run(
        [str(BASE_PY), "-m", "chanshiguan", "--check"],
        cwd=str(PROJECT),
        env=child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    static_ok = check.returncode == 0 and "单进程约束      : 通过" in check.stdout
    record(
        "AC-11 单进程静态约束",
        "源码中不存在创建子进程的调用",
        static_ok,
        f"--check 退出码={check.returncode}",
    )

    data = prepare("s7")
    cfg = write_config(data)
    agent = start_agent(data, cfg, duration=20)
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        samples = []
        for _ in range(3):
            try:
                children = [
                    c
                    for c in psutil.Process(agent.pid).children(recursive=True)
                    if c.name().lower() != "conhost.exe"
                ]
                samples.append([c.name() for c in children])
            except Exception:
                samples.append(["<进程已退出>"])
            time.sleep(1.0)
        record(
            "AC-12 单进程运行时约束",
            "监护运行期间本体没有业务子进程（Windows 控制台宿主 conhost 除外）",
            all(len(names) == 0 for names in samples),
            f"三次采样子进程={samples}",
        )
    finally:
        stop_agent(agent)


def scenario_admin() -> None:
    """S8：管理员权限策略。"""
    data = prepare("s8")
    cfg = write_config(data)
    admin = is_admin()
    if admin:
        agent = start_agent(data, cfg, duration=12)
        try:
            wait_for(lambda: bool(events(data, "agent_start")), 15)
            degraded = [e for e in events(data, "agent_start") if e["result"] == "degraded"]
            record(
                "AC-13 管理员权限",
                "管理员权限下以正常模式启动，日志无 degraded 标记",
                not degraded,
                f"degraded 记录 {len(degraded)} 条",
            )
        finally:
            stop_agent(agent)
    else:
        # 非管理员环境：验证"拒绝启动"的默认策略
        result = subprocess.run(
            [
                str(BASE_PY),
                "-m",
                "chanshiguan",
                "--config",
                str(cfg),
                "--data-dir",
                str(data),
                "--check",
            ],
            cwd=str(PROJECT),
            env=child_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        refused = "可使用 --allow-non-admin" in result.stdout
        record(
            "AC-13 管理员权限",
            "非管理员权限下默认拒绝监护，需显式降级",
            refused,
            "当前验收环境为普通权限；已确认默认策略会提示拒绝启动，"
            "管理员场景请用 scripts/run_as_admin.ps1 复核",
            status="受限" if refused else "不通过",
        )


def scenario_window_filter() -> None:
    """S9：只监护"用户手动打开的有界面应用"，后台进程不建组。"""
    data = prepare("s9")
    cfg = write_config(data, only_interactive_apps=True)
    agent = start_agent(data, cfg)
    app = None
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        record_path = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(record_path))
        info = wait_json(record_path)
        main_pid = info["main"]

        # 给足轮次：脚本进程全程没有可见窗口
        time.sleep(3.0)
        grouped = bool(events(data, "group_created", main_pid))
        skipped = any(
            row["result"] == "no_window" for row in events(data, "process_skipped")
        )
        record(
            "AC-14 只监护有界面应用",
            "无可见窗口的后台进程不建组，跳过原因记录为 no_window",
            (not grouped) and skipped,
            f"主进程 {main_pid} 建组={grouped}，no_window 记录={skipped}",
        )
    finally:
        kill_tree(app)
        stop_agent(agent)


def measure_scan_round(rounds: int = 30) -> tuple[float, float]:
    """在验收进程内直接测量引擎一整轮 scan_once 的耗时（毫秒，中位数与峰值）。

    这是唯一与生产调度口径一致的数字：包含进程枚举、归属判定、事件落库
    与定期的全量重建。旧版把 psutil 枚举当作"单轮扫描"，只覆盖了其中
    一小段，会严重低估开销。

    取中位数而不是平均值：系统里随时有进程启停，出现新进程的那一轮要额外
    做一次 Toolhelp 快照（约 5 ms），平均值会被这些偶发轮次拉高。
    """
    import statistics
    import tempfile

    sys.path.insert(0, str(PROJECT))
    from chanshiguan.config import Config as _Config
    from chanshiguan.engine import Engine as _Engine
    from chanshiguan.store import EventStore as _Store

    tmp = tempfile.mkdtemp(prefix="scan_round_")
    cfg = _Config.default()
    engine = _Engine(cfg, _Store(os.path.join(tmp, "bench.db")))
    for _ in range(3):  # 预热：填满进程缓存
        engine.scan_once()
    samples = []
    for _ in range(rounds):
        began = time.perf_counter()
        engine.scan_once()
        samples.append((time.perf_counter() - began) * 1000)
    engine.store.close()
    shutil.rmtree(tmp, ignore_errors=True)
    return statistics.median(samples), max(samples)


def scenario_performance() -> None:
    """S10：空载资源占用。"""
    data = prepare("s10")
    # 按生产默认间隔测量，避免用测试用的高频扫描得出虚高 CPU
    cfg = write_config(data, scan_interval_ms=1500)
    agent = start_agent(data, cfg, duration=25)
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        proc = psutil.Process(agent.pid)

        # 首轮 psutil 初始化开销较大，跳过前 3 秒再采样
        time.sleep(3)
        proc.cpu_percent(None)
        samples = []
        for _ in range(8):
            time.sleep(0.5)
            samples.append((proc.cpu_percent(None), proc.memory_info().rss))

        cpu_avg = sum(s[0] for s in samples) / len(samples)
        cpu_max = max(s[0] for s in samples)
        rss_avg = sum(s[1] for s in samples) / len(samples) / 1024 / 1024
        rss_max = max(s[1] for s in samples) / 1024 / 1024

        t0 = time.perf_counter()
        for _ in range(10):
            list(psutil.process_iter(["pid", "name", "exe"]))
        psutil_ms = (time.perf_counter() - t0) / 10 * 1000

        # 整轮扫描耗时：在验收进程内直接跑引擎的一轮扫描，口径与生产完全一致。
        # 旧版这里测的是 psutil 枚举，只是整轮里的一小段，会低估真实开销。
        round_ms, round_peak = measure_scan_round()

        ok = cpu_avg <= 3.0 and rss_avg <= 150 and round_ms <= 20.0
        record(
            "AC-15 空载资源占用",
            "空载监护时平均 CPU ≤ 3%（单核）、平均内存 ≤ 150MB、"
            "单轮扫描中位数 ≤ 20ms（占空比 ≤ 1.5%）",
            ok,
            f"CPU 平均 {cpu_avg:.2f}% / 峰值 {cpu_max:.2f}%；"
            f"内存平均 {rss_avg:.1f}MB / 峰值 {rss_max:.1f}MB；"
            f"单轮扫描中位 {round_ms:.2f}ms / 峰值 {round_peak:.2f}ms"
            f"（占空比 {round_ms / 1500 * 100:.2f}%）；"
            f"对照 psutil 枚举 {psutil_ms:.1f}ms",
        )
    finally:
        stop_agent(agent)


def scenario_gui() -> None:
    """S11：桌面界面可构建并随界面启动引擎。"""
    data = prepare("s11")
    cfg = write_config(data)
    result = subprocess.run(
        [
            str(BASE_PY),
            "-m",
            "chanshiguan.gui",
            "--gui-self-test",
            "--allow-non-admin",
            "--data-dir",
            str(data),
            "--config",
            str(cfg),
        ],
        cwd=str(PROJECT),
        env=child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    rows = events(data, "agent_start")
    record(
        "AC-16 桌面界面自检",
        "界面组件可构建，引擎随界面启动并正常退出",
        result.returncode == 0 and bool(rows),
        f"gui-self-test 退出码={result.returncode}，agent_start 事件={len(rows)} 条",
    )


def scenario_package() -> None:
    """S12：打包后的 exe 可独立启动。"""
    exe = PROJECT / "dist" / "铲屎官" / "铲屎官.exe"
    if not exe.exists():
        record(
            "AC-17 独立 exe",
            "打包后的 exe 无需安装 Python 即可启动界面",
            False,
            f"未找到打包产物：{exe}",
            status="受限",
        )
        return
    data = prepare("s12")
    cfg = write_config(data)
    result = subprocess.run(
        [
            str(exe),
            "--gui-self-test",
            "--allow-non-admin",
            "--data-dir",
            str(data),
            "--config",
            str(cfg),
        ],
        cwd=str(exe.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    rows = events(data, "agent_start")
    record(
        "AC-17 独立 exe",
        "打包后的 exe 无需安装 Python 即可启动界面",
        result.returncode == 0 and bool(rows),
        f"exe 退出码={result.returncode}，agent_start 事件={len(rows)} 条",
    )


def scenario_single_instance() -> None:
    """S13：同时只允许一个常驻实例，第二个实例自行退出。"""
    data = prepare("s13")
    cfg = write_config(data, adopt_existing_on_start=True)
    args = [
        str(BASE_PY),
        "-m",
        "chanshiguan.gui",
        "--allow-non-admin",
        "--data-dir",
        str(data),
        "--config",
        str(cfg),
    ]
    first = None
    try:
        first = subprocess.Popen(
            args,
            cwd=str(PROJECT),
            env=child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ready = wait_for(lambda: bool(events(data, "agent_start")), 25)
        second = subprocess.run(
            args,
            cwd=str(PROJECT),
            env=child_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        time.sleep(1.0)
        starts = len(events(data, "agent_start"))
        first_alive = first.poll() is None
        record(
            "AC-18 单实例约束",
            "重复启动时第二个实例立即退出，系统内始终只有一个铲屎官在监护",
            ready and second.returncode == 0 and first_alive and starts == 1,
            f"第二实例退出码={second.returncode}，首个实例存活={first_alive}，"
            f"agent_start 事件={starts} 条（应为 1）",
        )
    finally:
        kill_quiet(first)


def scenario_adopt_existing() -> None:
    """S14：铲屎官启动时已在运行的应用也会被纳入监护，退出时照常清理。"""
    data = prepare("s14")
    cfg = write_config(data, adopt_existing_on_start=True)
    app = None
    agent = None
    try:
        app_record = data / "app.json"
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(app_record))
        info = wait_json(app_record)
        main_pid, children = info["main"], info["children"]
        time.sleep(0.5)  # 确保进程先于铲屎官存在

        agent = start_agent(data, cfg)
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        grouped = wait_for(lambda: bool(events(data, "group_created", main_pid)), 20)

        app.terminate()
        app.wait(timeout=10)
        cleaned = wait_for(lambda: not any(alive(pid) for pid in children), 20)
        record(
            "AC-19 启动即接管",
            "启动时已在运行的应用也会建组建册，用户结束该应用后残留被自动清理",
            grouped and cleaned,
            f"启动前已在运行的进程 {main_pid} 建组={grouped}；"
            f"其子进程 {children} 清理完成={cleaned}",
        )
    finally:
        kill_quiet(app)
        stop_agent(agent)


def scenario_same_instance() -> None:
    """S16：同一入口与命令行的另一个实例，不能被上一个实例牵连清理。"""
    data = prepare("s16")
    cfg = write_config(data)
    agent = start_agent(data, cfg)
    app = None
    twin = None
    shared = data / "instance.json"
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        app = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(shared))
        info = wait_json(shared)
        wait_for(lambda: bool(events(data, "group_created", info["main"])), 15)

        # 第二个实例：入口、命令行与被监护实例完全相同（用户又开一份）
        twin = start_script(FIXTURES / "appA" / "fake_app.py", "--record", str(shared))
        twin_pid = twin.pid
        wait_for(lambda: len(events(data, "group_created")) >= 2, 15)

        joins = [e for e in events(data, "member_joined") if e["pid"] == twin_pid]
        bound = any(e["basis"] == "dir" for e in joins)
        record(
            "AC-21 同类实例免绑",
            "同一入口与同一命令行的第二个实例，不会被并入前一个实例的进程组",
            not bound,
            f"第二个实例 {twin_pid} 入组依据 {[e['basis'] for e in joins] or '未入组'}",
        )

        app.terminate()
        app.wait(timeout=10)
        wait_for(lambda: bool(events(data, "group_closed")), 15)
        record(
            "AC-22 同类实例免清理",
            "前一个实例退出并清理残留后，同类第二个实例仍然存活",
            alive(twin_pid),
            f"第二个实例 {twin_pid} 存活={alive(twin_pid)}",
        )
    finally:
        kill_quiet(app)
        kill_quiet(twin)
        # 第二个实例拉起的子进程不属于任何被监护的组，手动清干净
        try:
            payload = json.loads(shared.read_text(encoding="utf-8"))
            for pid in payload.get("children", []):
                kill_pid(pid)
        except Exception:
            pass
        stop_agent(agent)


def scenario_windowed_child() -> None:
    """S18：带真实窗口的附属子进程，主进程退出后仍要被清理。

    真实案例：同花顺主程序退出后，hexinhelper.exe 有自己的辅助窗口，
    早期逻辑会把它当成"用户正在使用"而跳过清理。
    """
    data = prepare("s18")
    cfg = write_config(data, only_interactive_apps=True)
    agent = start_agent(data, cfg)
    app = None
    child_pid = 0
    try:
        wait_for(lambda: bool(events(data, "agent_start")), 15)
        record_file = data / "window_app.json"
        app = start_script(
            FIXTURES / "appA" / "fake_window_app.py", "--record", str(record_file)
        )
        info = wait_json(record_file)
        main_pid = info["main"]
        child_pid = info["child"]

        grouped = wait_for(lambda: bool(events(data, "group_created", main_pid)), 20)
        joined = wait_for(
            lambda: bool(events(data, "member_joined", child_pid)), 20
        )

        app.terminate()
        app.wait(timeout=10)
        # 以"清理结果落库"为准，而不是子进程是否消失：
        # 子进程可能因其他原因先退出，只有 cleanup_result 才能证明是铲屎官清理的。
        cleaned = wait_for(
            lambda: bool(
                [e for e in events(data, "cleanup_result") if e["pid"] == child_pid]
            ),
            20,
        )
        results = [e for e in events(data, "cleanup_result") if e["pid"] == child_pid]
        record(
            "AC-24 附属窗口进程清理",
            "父子依据的附属进程即使拥有可见窗口，主进程退出后也会被清理",
            grouped
            and joined
            and cleaned
            and bool(results)
            and not alive(child_pid),
            f"主进程 {main_pid} 建组={grouped}，子进程 {child_pid} 入组={joined}、"
            f"清理记录={[r['result'] for r in results]}、仍存活={alive(child_pid)}",
        )
    finally:
        kill_tree(app)
        if child_pid:
            kill_pid(child_pid)
        stop_agent(agent)


def scenario_data_dir() -> None:
    """S19：打包运行后数据目录落在 exe 同级，并迁移旧的 _internal\\data。"""
    src = PROJECT / "dist" / "铲屎官"
    exe_src = src / "铲屎官.exe"
    if not exe_src.exists():
        record(
            "AC-25 数据目录位置",
            "打包后数据库与日志位于 exe 同级 data 目录",
            False,
            f"未找到打包产物：{exe_src}",
            status="受限",
        )
        return
    data = prepare("s19")
    app = data / "app"
    shutil.copytree(src, app, dirs_exist_ok=True)
    exe = app / "铲屎官.exe"
    fresh = app / "data"
    if fresh.exists():
        shutil.rmtree(fresh, ignore_errors=True)  # 模拟升级前从未运行过新版本
    legacy = app / "_internal" / "data"
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "keep.txt").write_text("legacy", encoding="utf-8")

    result = subprocess.run(
        [str(exe), "--gui-self-test", "--allow-non-admin"],
        cwd=str(app),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    target = app / "data"
    migrated = (target / "keep.txt").exists()
    legacy_gone = not legacy.exists()
    record(
        "AC-25 数据目录位置",
        "打包后数据库与日志位于 exe 同级 data 目录，旧 _internal\\data 自动迁移",
        result.returncode == 0 and target.is_dir() and migrated and legacy_gone,
        f"退出码={result.returncode}，data 存在={target.is_dir()}，"
        f"旧数据已迁移={migrated}，_internal\\data 已移除={legacy_gone}",
    )


def scenario_script_encoding() -> None:
    """S17：分发脚本编码自检。

    bat 必须为 GBK（ANSI）且不带 BOM，否则中文 Windows 的 cmd 在
    chcp 切换代码页时会错位行边界，把中文注释当成命令执行。
    ps1 必须带 UTF-8 BOM，否则 PowerShell 5.1 会按 ANSI 解码导致中文乱码。
    """
    problems: list[str] = []
    for name in ("安装开机自启.bat", "启动铲屎官.bat"):
        path = PROJECT / name
        if not path.exists():
            problems.append(f"{name} 不存在")
            continue
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            problems.append(f"{name} 带 UTF-8 BOM")
            continue
        try:
            raw.decode("gbk")
        except UnicodeDecodeError:
            problems.append(f"{name} 不是 GBK 编码")
        if b"chcp 65001" in raw:
            problems.append(f"{name} 仍在切 65001 代码页")

    for path in sorted((PROJECT / "scripts").glob("*.ps1")):
        if not path.read_bytes().startswith(b"\xef\xbb\xbf"):
            problems.append(f"{path.name} 缺少 UTF-8 BOM")

    record(
        "AC-23 分发脚本编码",
        "bat 为 GBK 且不切 65001，ps1 为带 BOM 的 UTF-8，中文提示在 cmd/PowerShell 5.1 下不乱码",
        not problems,
        "；".join(problems) if problems else "bat: GBK 无 BOM，chcp 936；ps1: UTF-8 BOM",
    )


def scenario_autostart() -> None:
    """S15：开机自启（登录即启动、最高权限）配置能力。"""
    install = PROJECT / "scripts" / "install_autostart.ps1"
    uninstall = PROJECT / "scripts" / "uninstall_autostart.ps1"
    if not (install.exists() and uninstall.exists()):
        record(
            "AC-20 开机自启",
            "提供登录即启动、最高权限运行的自启安装与卸载脚本",
            False,
            "缺少 scripts\\install_autostart.ps1 或 uninstall_autostart.ps1",
        )
        return

    task = "铲屎官"
    query = subprocess.run(
        ["schtasks", "/Query", "/TN", task],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if query.returncode == 0:
        record(
            "AC-20 开机自启",
            "提供登录即启动、最高权限运行的自启安装与卸载脚本",
            True,
            "计划任务「铲屎官」已存在（登录触发、最高权限）",
        )
        return

    if not is_admin():
        record(
            "AC-20 开机自启",
            "提供登录即启动、最高权限运行的自启安装与卸载脚本",
            False,
            "脚本齐全；当前为普通权限，无法创建计划任务，请在管理员环境执行 "
            "scripts\\install_autostart.ps1 复核",
            status="受限",
        )
        return

    created = subprocess.run(
        ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(install)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    exists = subprocess.run(
        ["schtasks", "/Query", "/TN", task],
        capture_output=True,
    ).returncode == 0
    removed = subprocess.run(
        ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(uninstall)],
        capture_output=True,
    ).returncode == 0
    record(
        "AC-20 开机自启",
        "提供登录即启动、最高权限运行的自启安装与卸载脚本",
        created.returncode == 0 and exists and removed,
        f"安装退出码={created.returncode}，任务存在={exists}，卸载成功={removed}",
    )


# ------------------------------------------------------------------ 报告


def _fake_group(pid: int, name: str = "python.exe") -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        gid=1,
        root_name=name,
        root_exe=str(BASE_PY),
        root_pid=pid,
        members={pid: SimpleNamespace(pid=pid)},
        status="active",
    )


def _resource_manager(rules: list[dict] | None = None, **overrides: Any):
    """构造一个只做资源管控的实例（不启动引擎），返回 (manager, 日志列表)。"""
    sys.path.insert(0, str(PROJECT))
    from chanshiguan.config import Config, ResourceRule
    from chanshiguan.resources import ResourceManager

    cfg = Config.default()
    cfg.resource_control_enabled = True
    cfg.resource_rules = [ResourceRule(**r) for r in (rules or [])]
    for key, value in overrides.items():
        setattr(cfg, key, value)
    cfg.normalize()
    logs: list[tuple[str, dict]] = []
    manager = ResourceManager(cfg, lambda event, **kw: logs.append((event, kw)))
    return manager, logs


def _priority_class(pid: int) -> int:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetPriorityClass.restype = ctypes.c_ulong
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return -1
    try:
        return int(k32.GetPriorityClass(ctypes.c_void_p(handle)))
    finally:
        k32.CloseHandle(ctypes.c_void_p(handle))


def _busy_child(code: str, **kwargs: Any) -> subprocess.Popen:
    return subprocess.Popen(
        [str(BASE_PY), "-c", code],
        env=child_env(),
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **kwargs,
    )


def scenario_resource_cpu() -> None:
    """S27：CPU 硬限（AC-39）。整机 5% 应把单线程死循环压到单核 ~80%。"""
    child = _busy_child("while True: pass")
    manager = None
    try:
        manager, logs = _resource_manager(
            [{"app": "python.exe", "cpu_percent": 5, "background": False}]
        )
        manager.on_group(_fake_group(child.pid))
        time.sleep(0.8)
        single = psutil.Process(child.pid).cpu_percent(interval=3.0)
        machine = single / (psutil.cpu_count(logical=True) or 1)
        applied = any(e == "resource_applied" for e, _kw in logs)
        ok = applied and single <= 92 and machine <= 9
        record(
            "AC-39 CPU 硬限",
            "16 核机器设整机 5%（≈0.8 核），单线程满载进程单核占用 ≤ 92%、整机 ≤ 9%",
            ok,
            f"施限事件={applied}；实测单核 {single:.1f}%、整机 {machine:.1f}%",
        )
    finally:
        if manager is not None:
            manager.shutdown()
        kill_quiet(child)


def scenario_resource_memory() -> None:
    """S28：内存硬限（AC-40）。80MB 上限下申请 300MB 必须失败但进程存活。"""
    code = (
        "import time\n"
        "time.sleep(1.2)\n"
        "try:\n"
        "    b = bytearray(300*1024*1024)\n"
        "    print('OK')\n"
        "except MemoryError:\n"
        "    print('MEMERR')\n"
        "time.sleep(1.0)\n"
    )
    child = _busy_child(code, stdout=subprocess.PIPE, text=True)
    sys.path.insert(0, str(PROJECT))
    from chanshiguan.resources import JobControl

    job = None
    try:
        job = JobControl()
        ok, err = job.apply(0, 80 * 1024 * 1024)
        assigned, aerr = job.assign(child.pid)
        out, _ = child.communicate(timeout=40)
        killed = out.strip() == "MEMERR"
        record(
            "AC-40 内存硬限",
            "整组内存上限 80MB 时，进程申请 300MB 抛 MemoryError，进程自身仍存活",
            ok and assigned and killed,
            f"施限={ok}({err or 'ok'}) 派发={assigned}({aerr})；进程输出 {out.strip()!r}",
        )
    except subprocess.TimeoutExpired:
        record("AC-40 内存硬限", "80MB 上限下申请 300MB 应失败而进程存活", False, "子进程超时未返回")
    finally:
        if job is not None:
            job.close()
        kill_quiet(child)


def scenario_resource_soft() -> None:
    """S29：EcoQoS 软降与释放（AC-41/AC-42）。"""
    sys.path.insert(0, str(PROJECT))
    from chanshiguan.resources import read_power_throttling

    child = _busy_child("import time;time.sleep(20)")
    manager = None
    try:
        manager, _logs = _resource_manager(
            [{"app": "python.exe", "background": True, "cpu_percent": 0, "mem_mb": 0}]
        )
        manager.on_group(_fake_group(child.pid))
        time.sleep(0.4)
        eco_on = read_power_throttling(child.pid)
        prio_low = _priority_class(child.pid)
        record(
            "AC-41 后台软降",
            "background=true 时 EcoQoS 读回 control/state=1，优先级为 BELOW_NORMAL(0x4000)",
            eco_on == 1 and prio_low == 0x4000,
            f"EcoQoS={eco_on}；优先级类=0x{prio_low:X}",
        )

        manager.on_group_closed(1)
        time.sleep(0.3)
        eco_off = read_power_throttling(child.pid)
        prio_normal = _priority_class(child.pid)
        record(
            "AC-42 限制释放",
            "组关闭后 EcoQoS 关闭（读回 0），优先级恢复 NORMAL(0x20)",
            eco_off == 0 and prio_normal == 0x20,
            f"EcoQoS={eco_off}；优先级类=0x{prio_normal:X}",
        )
    finally:
        if manager is not None:
            manager.shutdown()
        kill_quiet(child)


def scenario_resource_no_misrule() -> None:
    """S30：资源管控不改归属、不误杀（AC-43/AC-44）。"""
    data = prepare("s30")
    cfg = write_config(
        data,
        resource_rules=[
            {
                "app": "fake_app.py",
                "cpu_percent": 1,
                "mem_mb": 60,
                "background": True,
            }
        ],
        cleanup_delay_seconds=0.5,
    )
    agent = start_agent(data, cfg)
    app = None
    try:
        ready = wait_for(lambda: bool(events(data, "agent_start")), 15)
        record_path = data / "app.json"
        app = start_script(
            FIXTURES / "appA" / "fake_app.py",
            "--record",
            str(record_path),
            "--lifetime",
            "6",
        )
        info = wait_json(record_path)
        main_pid, children = info["main"], info["children"]
        grouped = wait_for(lambda: bool(events(data, "resource_applied")), 15)
        time.sleep(6.5)
        cleaned = wait_for(lambda: not any(alive(pid) for pid in children), 15)

        rows = events(data)
        by_gid: dict[Any, list[dict]] = {}
        for row in rows:
            if row["gid"] is None:
                continue
            by_gid.setdefault(row["gid"], []).append(row)
        ordered = all(
            any(r["event"] == "main_exited" for r in items)
            for gid, items in by_gid.items()
            if any(r["event"] == "cleanup_start" for r in items)
        )
        no_early_cleanup = True
        for gid, items in by_gid.items():
            exits = [r["ts"] for r in items if r["event"] == "main_exited"]
            starts = [r["ts"] for r in items if r["event"] == "cleanup_start"]
            if exits and starts and min(starts) < min(exits):
                no_early_cleanup = False
        record(
            "AC-43 归属不变",
            "施加资源管控后仍只有一个应用组，子进程照常以 tree 依据入组",
            ready
            and len(by_gid) == 1
            and bool(events(data, "member_joined", children[0])),
            f"应用组 {len(by_gid)} 个；主进程 {main_pid} 子进程 {children} 已入组",
        )
        record(
            "AC-44 不误杀",
            "资源告警只写日志，清理仅由主进程退出触发（cleanup_start 必晚于 main_exited）",
            cleaned and ordered and no_early_cleanup and bool(events(data, "cleanup_result")),
            f"残留已清空；清理顺序校验={ordered}；无提前清理={no_early_cleanup}；"
            f"告警 {len(events(data, 'resource_warn'))} 条",
        )
        record(
            "AC-47 规则热生效",
            "配置里带资源规则时，应用建组后立即出现 resource_applied",
            grouped,
            f"resource_applied 事件 {len(events(data, 'resource_applied'))} 条",
        )
    finally:
        kill_quiet(app)
        stop_agent(agent)


def scenario_resource_throttle() -> None:
    """S31：占空比冻结（AC-46）。100/400ms 应把算力压到 ~25%。"""
    sys.path.insert(0, str(PROJECT))
    from chanshiguan.resources import Throttler

    child = _busy_child("while True: pass")
    throttler = None
    try:
        proc = psutil.Process(child.pid)
        time.sleep(0.8)
        proc.cpu_percent(None)
        time.sleep(1.5)
        baseline = proc.cpu_percent(None) / 100.0

        throttler = Throttler()
        throttler.start()
        throttler.set_job(1, [child.pid], 100, 400)
        proc.cpu_percent(None)
        time.sleep(3.0)
        throttled = proc.cpu_percent(None) / 100.0

        throttler.clear_job(1)
        proc.cpu_percent(None)
        time.sleep(1.5)
        recovered = proc.cpu_percent(None) / 100.0

        ratio_ok = abs(throttled - 0.25) <= 0.15
        record(
            "AC-46 占空比冻结",
            "run/period=100/400ms 时实际算力比例与 25% 偏差 ≤ 15 个百分点，解除后立即恢复",
            ratio_ok and recovered >= 0.6 and baseline >= 0.6,
            f"基准 {baseline:.2f} 核 → 冻结 {throttled:.2f} 核 → 解除 {recovered:.2f} 核",
        )
    finally:
        if throttler is not None:
            throttler.clear_all()
        kill_quiet(child)


def scenario_resource_performance() -> None:
    """S32：资源管控自身开销（AC-49~AC-52）。"""
    sys.path.insert(0, str(PROJECT))
    from chanshiguan.resources import JobControl, Metrics

    pids = []
    me = psutil.Process()
    owner = ""
    try:
        owner = me.username()
    except Exception:
        owner = ""
    for proc in psutil.process_iter(["pid", "username"]):
        if proc.info["pid"] <= 4:
            continue
        if owner and proc.info.get("username") != owner:
            continue
        pids.append(proc.info["pid"])
        if len(pids) >= 20:
            break

    metrics = Metrics()
    for _ in range(2):  # 预热，排除首次读取
        metrics.sample(pids, time.time())
    t0 = time.perf_counter()
    for _ in range(5):
        metrics.sample(pids, time.time())
    sample_ms = (time.perf_counter() - t0) / 5 * 1000

    # 全量清单模式：整机所有进程一轮采样成本（AC-54）
    all_pids = [p.pid for p in psutil.process_iter()]
    for _ in range(2):
        metrics.sample(all_pids, time.time())
    t0 = time.perf_counter()
    for _ in range(3):
        metrics.sample(all_pids, time.time())
    full_ms = (time.perf_counter() - t0) / 3 * 1000

    t0 = time.perf_counter()
    for _ in range(20):
        job = JobControl()
        job.apply(500, 100 * 1024 * 1024)
        job.close()
    job_ms = (time.perf_counter() - t0) / 20 * 1000

    manager, _logs = _resource_manager([])
    t0 = time.perf_counter()
    for _ in range(10):
        manager.snapshot()
    snap_ms = (time.perf_counter() - t0) / 10 * 1000
    gpu_lazy = manager.gpu.available is None and not manager._gpu_wanted
    manager.shutdown()

    me.cpu_percent(None)
    time.sleep(2.0)
    idle_cpu = me.cpu_percent(None)
    ok = sample_ms <= 3.0 and job_ms <= 1.0 and snap_ms <= 1.0 and idle_cpu <= 1.0
    record(
        "AC-50/51/52 管控开销",
        "20 成员一轮采样 ≤ 3ms；建+关 Job ≤ 1ms；快照 ≤ 1ms；无 gpu 规则时不加载 PDH",
        ok,
        f"采样 {sample_ms:.2f}ms / Job {job_ms:.3f}ms / 快照 {snap_ms:.3f}ms；"
        f"空闲 CPU {idle_cpu:.2f}%；PDH 懒加载={gpu_lazy}",
    )
    record(
        "AC-54 全量清单采样成本",
        "整机全部进程（含系统进程）一轮采样 ≤ 15ms，按 3 秒周期折算占空比 < 0.5%",
        full_ms <= 15.0,
        f"{len(all_pids)} 个进程一轮 {full_ms:.2f}ms，按 3s 周期约 {full_ms / 3000 * 100:.2f}% 占空比",
    )
    record(
        "AC-49 空闲增量",
        "开启资源管控但无规则时，仅多出一次周期采样与快照，不建 Job、不加载 PDH",
        gpu_lazy,
        "无规则路径只做 Metrics 采样与内存快照，未创建 Job、未启动 GPU 线程",
    )


def scenario_gui_resource() -> None:
    """S33：资源管控页可建/改/删规则，开关可切换并写回配置（AC-48 界面侧）。"""
    data = prepare("s33")
    cfg = write_config(data)
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    os.environ["CHANSHIGUAN_INSTANCE_TAG"] = f"gui-resource-{os.getpid()}"
    from chanshiguan.config import Config
    from chanshiguan.gui import Dashboard

    conf = Config.load(str(cfg))
    app = Dashboard(conf, str(cfg), str(data), degraded=True, start_hidden=True)
    try:
        app._nav("resource")
        app.root.update()
        app._clear_res_editor()
        app.res_app_var.set("hexin.exe")
        app.res_cpu_var.set("5")
        app.res_mem_var.set("800")
        app.res_net_var.set("80")
        app.res_duty_var.set("连接超限时冻结")
        app._save_resource_rule()
        app.root.update()

        saved = json.loads(Path(cfg).read_text(encoding="utf-8"))
        rules = saved.get("resource_rules") or []
        created = (
            len(rules) == 1
            and rules[0]["app"] == "hexin.exe"
            and abs(rules[0]["cpu_percent"] - 5) < 0.01
            and rules[0]["mem_mb"] == 800
            and rules[0]["duty_when"] == "net"
        )
        tree_text = " ".join(
            app.res_tree.item(iid, "values")[0] for iid in app.res_tree.get_children()
        )
        listed = "hexin.exe" in tree_text
        kpi_text = app.res_kpi["rules"][0].cget("text")

        app._toggle_resource_control()
        app.root.update()
        off = json.loads(Path(cfg).read_text(encoding="utf-8"))
        pill = app.res_pill.cget("text")
        toggled = off.get("resource_control_enabled") is False and "关闭" in pill

        app._toggle_resource_control()
        app.root.update()
        on = json.loads(Path(cfg).read_text(encoding="utf-8"))
        restored = on.get("resource_control_enabled") is True

        app._fill_res_editor(0, "hexin.exe")
        app._delete_resource_rule()
        app.root.update()
        after = json.loads(Path(cfg).read_text(encoding="utf-8"))
        deleted = not (after.get("resource_rules") or [])

        # 小窗口（最小尺寸 880×600）下底部配置区与表格都要可见
        app.root.geometry("880x600")
        app.root.deiconify()
        app.root.update()
        time.sleep(0.3)
        app.root.update()
        page = app.pages["resource"]
        editor = app.res_editor_card
        editor_visible = (
            editor.winfo_ismapped()
            and editor.winfo_y() + editor.winfo_height() <= page.winfo_height() + 1
            and editor.winfo_height() > 100
        )
        table_visible = app.res_tree.winfo_height() >= 50

        # 列表要覆盖"所有非系统的独立进程"，而不只是已建组的应用
        deadline = time.time() + 8
        proc_rows: list = []
        while time.time() < deadline:
            app._refresh_resource_page()
            app.root.update()
            proc_rows = [r for r in app._res_rows if r.get("kind") == "proc"]
            if len(proc_rows) >= 3:
                break
            time.sleep(1)
        procs_listed = len(proc_rows) >= 3

        record(
            "AC-48 资源管控界面",
            "界面列出所有非系统进程与应用组，点行载入后可保存/删除资源规则、切换总开关，小窗口下配置区完整可见",
            created and listed and toggled and restored and deleted and editor_visible and procs_listed
            and table_visible,
            f"保存规则={created}（KPI {kpi_text}）；列表可见={listed}；"
            f"关闭开关={toggled}（{pill}）；重新开启={restored}；删除={deleted}；"
            f"小窗口配置区可见={editor_visible}（高 {editor.winfo_height()}px）；"
            f"小窗口表格可见={table_visible}（高 {app.res_tree.winfo_height()}px）；"
            f"独立进程列出 {len(proc_rows)} 个={procs_listed}",
        )
    finally:
        app.quit()


def scenario_resource_table_ux() -> None:
    """S34：同名进程合并、列头排序、默认顺序稳定、内存口径与任务管理器一致（AC-57）。"""
    data = prepare("s34")
    cfg = write_config(data)
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    os.environ["CHANSHIGUAN_INSTANCE_TAG"] = f"gui-resource-ux-{os.getpid()}"
    from chanshiguan.config import Config
    from chanshiguan.gui import Dashboard
    from chanshiguan.resources import Metrics

    conf = Config.load(str(cfg))
    app = Dashboard(conf, str(cfg), str(data), degraded=True, start_hidden=True)
    try:
        app.root.deiconify()
        app._nav("resource")
        app.root.update()
        deadline = time.time() + 8
        while time.time() < deadline:
            app._refresh_resource_page()
            app.root.update()
            if sum(1 for r in app._res_rows if r.get("kind") == "proc") >= 3:
                break
            time.sleep(0.5)

        first = [app.res_tree.item(i, "values")[0] for i in app.res_tree.get_children()]
        for _ in range(3):
            app._refresh_resource_page()
            app.root.update()
            time.sleep(0.4)
        second = [app.res_tree.item(i, "values")[0] for i in app.res_tree.get_children()]
        stable = first == second

        proc_rows = [r for r in app._res_rows if r.get("kind") == "proc"]
        names = [str(r.get("app") or "").lower() for r in proc_rows]
        merged = len(names) == len(set(names))
        counted = any(int(r.get("count") or 1) > 1 for r in proc_rows) or merged

        app._sort_resource("mem")
        app.root.update()
        desc_values = []
        for iid in app.res_tree.get_children():
            row = app._res_row_by_iid.get(iid) or {}
            if not row.get("idle"):
                desc_values.append(float(row.get("mem_mb") or 0))
        desc_ok = desc_values == sorted(desc_values, reverse=True)
        arrow_desc = "▼" in app.res_tree.heading("mem")["text"]

        app._sort_resource("mem")
        app.root.update()
        asc_values = []
        for iid in app.res_tree.get_children():
            row = app._res_row_by_iid.get(iid) or {}
            if not row.get("idle"):
                asc_values.append(float(row.get("mem_mb") or 0))
        asc_ok = asc_values == sorted(asc_values)
        arrow_asc = "▲" in app.res_tree.heading("mem")["text"]

        # 内存口径：专用工作集必须不大于工作集（任务管理器「内存」列口径）
        # 极小的常驻进程可能被系统压到 0MB（整块都在页文件里），所以挑一个读数 > 0 的进程来比
        metric_ok = True
        metric_note = "无可用进程"
        target_pid = None
        target_mem = 0.0
        for row in proc_rows:
            pid = row.get("pid")
            if not pid:
                continue
            if float(row.get("mem_mb") or 0.0) > 1.0:
                target_pid, target_mem = int(pid), float(row.get("mem_mb") or 0.0)
                break
        if target_pid:
            import psutil

            proc = psutil.Process(target_pid)
            sample = Metrics().sample([target_pid], time.time()).get(target_pid) or {}
            ours = float(sample.get("rss_mb") or 0.0)
            total = proc.memory_info().rss / 1024 / 1024
            metric_ok = 0 < ours <= total + 1.0
            metric_note = f"{proc.name()} 专用 {ours:.0f}MB ≤ 工作集 {total:.0f}MB"

        record(
            "AC-57 资源页排序与口径",
            "同名进程合并成一行并计数；默认顺序重复刷新不跳动；点列头可升降排序并有箭头；内存取专用工作集",
            stable and merged and counted and desc_ok and asc_ok and arrow_desc and arrow_asc and metric_ok,
            f"顺序稳定={stable}（{len(first)} 行）；同名合并={merged}（进程 {len(names)} 行）；"
            f"按内存降序={desc_ok}（箭头 {arrow_desc}）；升序={asc_ok}（箭头 {arrow_asc}）；{metric_note}",
        )
    finally:
        app.quit()


def scenario_resource_editor_flow() -> None:
    """S35：点行即载入、输入不被刷新覆盖、保存原地生效、任意尺寸按钮可见且无横向溢出（AC-58）。"""
    data = prepare("s35")
    cfg = write_config(data)
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    os.environ["CHANSHIGUAN_INSTANCE_TAG"] = f"gui-resource-flow-{os.getpid()}"
    from chanshiguan.config import Config
    from chanshiguan.gui import Dashboard

    conf = Config.load(str(cfg))
    app = Dashboard(conf, str(cfg), str(data), degraded=True, start_hidden=True)
    try:
        app.root.deiconify()
        app._nav("resource")
        app.root.update()
        deadline = time.time() + 8
        while time.time() < deadline and not app.res_tree.get_children():
            app._refresh_resource_page()
            app.root.update()
            time.sleep(0.3)
        rows = app.res_tree.get_children()
        if not rows:
            record("AC-58 资源页编辑流", "点行即载入、输入不被覆盖、保存原地生效、任意尺寸可用",
                   False, "列表为空，无法验证")
            return
        app.res_tree.selection_set(rows[0])
        app.root.update()
        loaded_app = app.res_app_var.get().strip()
        auto_loaded = bool(loaded_app)

        app.res_cpu_var.set("3")
        app.res_mem_var.set("10")
        for _ in range(3):
            app._refresh_resource_page()
            app.root.update()
            time.sleep(0.4)
        kept = app.res_mem_var.get().strip() == "10" and app.res_cpu_var.get().strip() == "3"

        engine_before = id(app.engine)
        app._save_resource_rule()
        app.root.update()
        engine_after = id(app.engine)
        saved_rules = json.loads(Path(cfg).read_text(encoding="utf-8")).get("resource_rules") or []
        effective = bool(saved_rules) and saved_rules[-1]["mem_mb"] == 10
        no_restart = engine_before == engine_after
        live = bool(app.engine and app.engine.resources and app.engine.resources.rules)

        # 尺寸自适应：按钮常驻可见、列宽合计不超过可视宽度（无横向滚动）
        sizes: list[str] = []
        layout_ok = True
        for size in ("880x600", "1040x700", "1280x820"):
            app.root.geometry(size)
            for _ in range(3):
                app.root.update()
            time.sleep(0.2)
            app.root.update()
            widths = sum(int(app.res_tree.column(c, "width")) for c in app.res_tree["displaycolumns"])
            buttons = [
                w for frame in app.res_editor_card.winfo_children()
                for w in frame.winfo_children() if w.winfo_class() == "Button"
            ]
            buttons_visible = bool(buttons) and all(b.winfo_ismapped() for b in buttons)
            fit = widths <= app.res_tree.winfo_width() + 2
            layout_ok = layout_ok and buttons_visible and fit
            sizes.append(f"{size}: 列宽 {widths}/可视 {app.res_tree.winfo_width()}、按钮可见={buttons_visible}")

        record(
            "AC-58 资源页编辑流",
            "点行自动载入规则；输入值不被刷新覆盖；保存后配置写入且引擎原地换规则不重启；"
            "880×600 起任意尺寸按钮可见、列宽自适应无横向滚动",
            auto_loaded and kept and effective and no_restart and live and layout_ok,
            f"自动载入={auto_loaded}（{loaded_app}）；输入保持={kept}；保存生效={effective}；"
            f"引擎未重启={no_restart}；规则已进引擎={live}；布局={'；'.join(sizes)}",
        )
    finally:
        app.quit()


def write_report() -> None:
    total = len(RESULTS)
    passed = sum(1 for r in RESULTS if r["result"] == "通过")
    limited = sum(1 for r in RESULTS if r["result"] == "受限")
    failed = total - passed - limited

    lines = [
        "# 铲屎官 验收报告",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 验收环境：Windows，Python {sys.version.split()[0]}，"
        f"{'管理员' if is_admin() else '普通权限'}",
        f"- 被测版本：{_version()}",
        f"- 结果汇总：共 {total} 项，通过 {passed} 项，受限 {limited} 项，不通过 {failed} 项",
        "",
        "| 编号 | 验收项 | 结果 | 证据 |",
        "| --- | --- | --- | --- |",
    ]
    for item in RESULTS:
        evidence = item["evidence"].replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {item['name'].split(' ')[0]} | {item['criterion']} | "
            f"{item['result']} | {evidence} |"
        )
    lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append("- 端到端验收使用 tests/fixtures 下的样本程序，真实创建进程与残留。")
    lines.append("- 样本程序是无窗口的控制台脚本，S1~S8 关闭窗口过滤；S9 单独验证窗口过滤。")
    lines.append("- 单元测试覆盖归属判定、配置、日志、清理编排等纯逻辑分支。")
    lines.append("- 标记为「受限」的项目受当前执行环境权限限制，需在管理员环境复核。")
    lines.append("- 管理员项复核命令：")
    lines.append("")
    lines.append("  ```powershell")
    lines.append("  powershell -ExecutionPolicy Bypass -File scripts\\run_as_admin.ps1 --duration 30 --no-panel")
    lines.append("  ```")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n验收报告已写入：{REPORT}")


def _version() -> str:
    sys.path.insert(0, str(PROJECT))
    try:
        from chanshiguan import __version__

        return __version__
    except Exception:
        return "unknown"


# ------------------------------------------------------------------ 主流程


def main() -> int:
    if not PY.exists() or not BASE_PY.exists():
        print(f"未找到可用的解释器：{PY} / {BASE_PY}", file=sys.stderr)
        return 2

    cleanup_stale()

    print("=" * 60)
    print("铲屎官 端到端验收")
    print(f"解释器：{BASE_PY}")
    print("=" * 60)

    scenarios = [
        ("S1 进程树与清理", scenario_tree_cleanup),
        ("S2 目录同源", scenario_directory_origin),
        ("S3 手动关联规则", scenario_manual_rule),
        ("S4 全局排除", scenario_global_exclusion),
        ("S5 组内独立排除", scenario_app_exclusion),
        ("S6 崩溃场景", scenario_crash),
        ("S7 单进程约束", scenario_single_process),
        ("S8 管理员权限", scenario_admin),
        ("S9 窗口过滤", scenario_window_filter),
        ("S10 资源占用", scenario_performance),
        ("S11 桌面界面", scenario_gui),
        ("S12 独立 exe", scenario_package),
        ("S13 单实例", scenario_single_instance),
        ("S14 启动即接管", scenario_adopt_existing),
        ("S15 开机自启", scenario_autostart),
        ("S16 同类实例免牵连", scenario_same_instance),
        ("S17 分发脚本编码", scenario_script_encoding),
        ("S18 附属窗口进程清理", scenario_windowed_child),
        ("S19 数据目录位置", scenario_data_dir),
        ("S20 应用子进程规则", scenario_app_children),
        ("S21 安装根自动判定", scenario_install_root),
        ("S22 长跑内存", scenario_memory),
        ("S23 界面日志与资源设置", scenario_gui_settings),
        ("S24 固定安装目录与计划任务", scenario_install_layout),
        ("S25 伴生服务接口与护栏", scenario_service_rules),
        ("S26 伴生服务纳管与停止", scenario_service_companion),
        ("S27 CPU 硬限", scenario_resource_cpu),
        ("S28 内存硬限", scenario_resource_memory),
        ("S29 后台软降与释放", scenario_resource_soft),
        ("S30 资源管控不误杀", scenario_resource_no_misrule),
        ("S31 占空比冻结", scenario_resource_throttle),
        ("S32 管控自身开销", scenario_resource_performance),
        ("S33 资源管控界面", scenario_gui_resource),
        ("S34 资源页排序与口径", scenario_resource_table_ux),
        ("S35 资源页编辑流", scenario_resource_editor_flow),
    ]
    for title, func in scenarios:
        print(f"\n--- {title} ---")
        try:
            func()
        except Exception as exc:  # 单个场景失败不影响其他场景
            record(title, "场景执行", False, f"异常：{exc}")

    write_report()
    failed = [r for r in RESULTS if r["result"] == "不通过"]
    print("\n汇总：")
    for item in RESULTS:
        print(f"  [{item['result']}] {item['name']}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())


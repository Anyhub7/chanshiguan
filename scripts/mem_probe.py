"""长跑内存探针：启动带界面的铲屎官，分空载 / 负载两段采样资源占用。

用法：``.venv\\Scripts\\python.exe scripts\\mem_probe.py --minutes 10``

输出：每 15 秒一行 CSV（rss_mb、vms_mb、handles、threads、事件行数、组数），
结束时打印首尾对比与线性拟合斜率，用来判断是"有平台期"还是"无界增长"。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import psutil

PROJECT = Path(__file__).resolve().parent.parent
BASE_PY = Path(r"D:\Program Files\Python\python.exe")
FIXTURES = PROJECT / "tests" / "fixtures"
DATA = PROJECT / "data_mem"


def write_config(data: Path, trim_seconds: int = 0) -> Path:
    cfg = {
        "require_admin": False,
        "adopt_existing_on_start": False,
        "only_interactive_apps": False,
        "scope_paths": [str(FIXTURES)],
        "cleanup_delay_seconds": 1.0,
        "scan_interval_ms": 400,
        "graceful_timeout_ms": 400,
        "show_console_log": False,
        "global_exclusions": [],
        "manual_rules": [],
        "app_children": [],
        "app_exclusions": [],
        "idle_trim_seconds": trim_seconds,
    }
    path = data / "config.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def counts(data: Path) -> tuple[int, int]:
    db = data / "chanshiguan.db"
    if not db.exists():
        return 0, 0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        total = conn.execute("select count(*) from events").fetchone()[0]
        closed = conn.execute(
            "select count(*) from events where event='group_closed'"
        ).fetchone()[0]
        conn.close()
        return int(total), int(closed)
    except Exception:
        return 0, 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=10.0)
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--load-after", type=float, default=6.0, help="第几分钟开始制造负载")
    parser.add_argument("--trim", type=int, default=0, help="空闲工作集回收间隔（秒），0 关闭")
    args = parser.parse_args()

    if DATA.exists():
        shutil.rmtree(DATA, ignore_errors=True)
    DATA.mkdir(parents=True)
    cfg = write_config(DATA, trim_seconds=args.trim)

    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT / ".venv" / "Lib" / "site-packages"),
        "CHANSHIGUAN_INSTANCE_TAG": "memprobe",
    }
    log = open(DATA / "gui.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            str(BASE_PY),
            "-m",
            "chanshiguan.gui",
            "--allow-non-admin",
            "--data-dir",
            str(DATA),
            "--config",
            str(cfg),
        ],
        cwd=str(PROJECT),
        env=env,
        stdout=log,
        stderr=log,
    )
    target = psutil.Process(proc.pid)
    rows: list[tuple[float, float, float, int, int, int, int]] = []
    started = time.time()
    next_load = started + args.load_after * 60
    spawn: subprocess.Popen | None = None
    next_spawn = 0.0
    print("minutes,rss_mb,vms_mb,handles,threads,events,groups")
    try:
        while time.time() - started < args.minutes * 60:
            if proc.poll() is not None:
                print("进程提前退出，见 data_mem/gui.log", file=sys.stderr)
                break
            now = time.time()
            elapsed = now - started
            # 负载段：每 20 秒拉起一个带子进程的应用，8 秒后结束，触发建组与清理
            if now >= next_load and now >= next_spawn:
                if spawn is not None and spawn.poll() is None:
                    spawn.terminate()
                rec = DATA / "app.json"
                spawn = subprocess.Popen(
                    [
                        str(BASE_PY),
                        str(FIXTURES / "appA" / "fake_app.py"),
                        "--record",
                        str(rec),
                        "--lifetime",
                        "30",
                    ],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                next_spawn = now + 20
            try:
                info = target.memory_info()
                rss = info.rss / 1024 / 1024
                vms = info.vms / 1024 / 1024
                handles = target.num_handles()
                threads = target.num_threads()
            except psutil.Error as exc:
                print(f"采样失败：{exc}", file=sys.stderr)
                break
            total, closed = counts(DATA)
            rows.append((elapsed, rss, vms, handles, threads, total, closed))
            print(
                f"{elapsed / 60:.1f},{rss:.1f},{vms:.1f},{handles},{threads},{total},{closed}",
                flush=True,
            )
            time.sleep(args.interval)
    finally:
        if spawn is not None and spawn.poll() is None:
            spawn.terminate()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()

    if rows:
        first, last = rows[0], rows[-1]
        print("\n摘要：")
        print(f"  起始 RSS {first[1]:.1f} MB → 结束 {last[1]:.1f} MB")
        print(f"  句柄 {first[3]} → {last[3]}，线程 {first[4]} → {last[4]}")
        print(f"  事件 {first[5]} → {last[5]}，已归档组 {first[6]} → {last[6]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

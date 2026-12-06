r"""扫描开销微基准：在进程内直接对比枚举方式，避免多进程测量带来的误差。

用法：
    .\.venv\Scripts\python.exe scripts\bench_scan.py
"""

from __future__ import annotations

import os
import statistics
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psutil  # noqa: E402

from chanshiguan import winutil  # noqa: E402
from chanshiguan.config import Config  # noqa: E402
from chanshiguan.engine import Engine  # noqa: E402
from chanshiguan.store import EventStore  # noqa: E402

ATTRS = ["pid", "ppid", "name", "exe", "create_time"]


def bench(fn, rounds: int = 20) -> tuple[float, float]:
    fn()
    samples = []
    for _ in range(rounds):
        began = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - began) * 1000)
    return statistics.median(samples), max(samples)


def main() -> int:
    print(f"进程总数：{len(winutil.enum_pids())}")

    shared: dict = {}
    rows = [
        ("EnumProcesses（仅 PID 列表）", lambda: winutil.enum_pids()),
        ("Toolhelp（pid+父pid+进程名）", lambda: winutil._toolhelp_basic()),
        ("psutil.process_iter（5 字段）", lambda: list(psutil.process_iter(ATTRS))),
        ("全量枚举 iter_processes()", lambda: winutil.iter_processes()),
        ("增量枚举（已缓存，稳态）", lambda: winutil.iter_processes(shared)),
        ("visible_window_pids", lambda: winutil.visible_window_pids()),
    ]

    data_dir = tempfile.mkdtemp(prefix="scan_")
    cfg = Config.default()
    engine = Engine(cfg, EventStore(os.path.join(data_dir, "bench.db")))
    for _ in range(3):
        engine.scan_once()

    header = f"{'测量项':<32}{'中位(ms)':>10}{'峰值(ms)':>10}"
    print()
    print(header)
    print("-" * len(header))
    for name, fn in rows:
        med, peak = bench(fn)
        print(f"{name:<32}{med:>10.2f}{peak:>10.2f}")

    med, peak = bench(lambda: engine.scan_once())
    print(f"{'engine.scan_once（整轮）':<32}{med:>10.2f}{peak:>10.2f}")

    interval = cfg.scan_interval_ms
    print()
    print(f"按 {interval} ms 间隔推算占空比：{med / interval * 100:.2f}%（单核算）")
    print("注：整轮包含归属判定、事件落库与定时全量重建，是真正计入 CPU 的口径。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

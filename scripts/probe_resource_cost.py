"""资源管控能力探针：复核《资源管控方案》里的实测结论。

只做测量，不改任何系统设置；可用于换机器后重新标定阈值。

运行：
    .venv\\Scripts\\python.exe scripts\\probe_resource_cost.py
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time

import psutil

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))

from chanshiguan import resource_policy as policy
from chanshiguan.resources import (
    GpuSampler,
    JobControl,
    Metrics,
    clear_background,
    read_power_throttling,
    set_background,
)


def section(title: str) -> None:
    print(f"\n== {title} ==")


def cpu_cap_demo() -> None:
    section("A. CPU 硬限（整机百分比）")
    cores = psutil.cpu_count(logical=True)
    print(f"逻辑核 {cores} 个")
    code = (
        "import time\n"
        "t0 = time.perf_counter(); c0 = time.process_time()\n"
        "while time.perf_counter() - t0 < 3: pass\n"
        "print(f'{(time.process_time()-c0)/(time.perf_counter()-t0)*100:.1f}')\n"
    )
    for percent in (None, 25, 5):
        child = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        job = None
        if percent is not None:
            job = JobControl()
            ok, err = job.apply(policy.cpu_rate(percent), 0)
            assigned, aerr = job.assign(child.pid)
            print(f"  设 {percent}%：施限={ok} {err} 派发={assigned} err={aerr}")
        out, _ = child.communicate(timeout=60)
        print(f"  单核占用 {out.strip()}%")
        if job is not None:
            job.close()


def memory_cap_demo() -> None:
    section("B. 内存硬限（整组提交）")
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time;time.sleep(1.0)\n"
            "try:\n b=bytearray(300*1024*1024); print('OK')\n"
            "except MemoryError:\n print('MEMERR')",
        ],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    job = JobControl()
    print("  施限 80MB：", job.apply(0, 80 * 1024 * 1024), "派发：", job.assign(child.pid))
    out, _ = child.communicate(timeout=60)
    print("  子进程输出：", out.strip())
    job.close()


def soft_demo() -> None:
    section("C. EcoQoS 软降（磁盘/GPU/CPU 调度权重）")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(3)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    print("  设置：", set_background(child.pid), "读回：", read_power_throttling(child.pid))
    clear_background(child.pid)
    print("  清除后读回：", read_power_throttling(child.pid))
    child.terminate()


def cost_demo() -> None:
    section("D. 采样与冻结成本")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(20)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    metrics = Metrics()
    metrics.sample([child.pid], time.time())
    t0 = time.perf_counter()
    for _ in range(20):
        metrics.sample([child.pid], time.time())
    print(f"  三项采样 {(time.perf_counter() - t0) / 20 * 1000:.3f} ms/进程")

    t0 = time.perf_counter()
    for _ in range(20):
        job = JobControl()
        job.apply(500, 100 * 1024 * 1024)
        job.close()
    print(f"  建 Job + 施限 + 关闭 {(time.perf_counter() - t0) / 20 * 1000:.3f} ms")

    t0 = time.perf_counter()
    for _ in range(20):
        psutil.Process(child.pid).net_connections(kind="inet")
    print(f"  连接枚举 {(time.perf_counter() - t0) / 20 * 1000:.3f} ms/进程（故低频）")

    ntdll = ctypes.WinDLL("ntdll")
    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x0800, False, child.pid)
    t0 = time.perf_counter()
    for _ in range(50):
        ntdll.NtSuspendProcess(ctypes.c_void_p(handle))
        ntdll.NtResumeProcess(ctypes.c_void_p(handle))
    print(f"  挂起+恢复 {(time.perf_counter() - t0) / 50 * 1000:.3f} ms/轮")
    k32.CloseHandle(ctypes.c_void_p(handle))
    child.terminate()


def gpu_demo() -> None:
    section("E. GPU 采样（PDH，懒加载）")
    sampler = GpuSampler(interval=3.0)
    t0 = time.perf_counter()
    sampler.ensure_started()
    while sampler.available is None and time.perf_counter() - t0 < 30:
        time.sleep(0.2)
    print(f"  首次结果 {time.perf_counter() - t0:.2f} 秒（一次性），可用={sampler.available}")
    values = sampler.snapshot()
    print(f"  实例数 {len(values)}，非零进程 {sum(1 for v in values.values() if v > 0)} 个")
    t0 = time.perf_counter()
    sampler.snapshot()
    print(f"  读取快照 {(time.perf_counter() - t0) * 1000:.3f} ms")
    sampler.stop()


def main() -> int:
    print("铲屎官 · 资源管控能力探针")
    cpu_cap_demo()
    memory_cap_demo()
    soft_demo()
    cost_demo()
    gpu_demo()
    print("\n结论：CPU/内存可硬限；磁盘/GPU/网络只能软降+监测；GPU 首帧约 2 秒，必须独立低频线程。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

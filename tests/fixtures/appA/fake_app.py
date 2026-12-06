"""测试样本 A：模拟一个会拉起子进程的桌面应用。

仅用于验收，属于"被监护对象"，允许使用 subprocess 创建子进程。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", required=True, help="写入 pid 信息的 json 路径")
    parser.add_argument("--children", type=int, default=1, help="拉起几个子进程")
    parser.add_argument("--lifetime", type=float, default=600.0)
    args = parser.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    child_script = os.path.join(here, "fake_child.py")

    children = []
    for index in range(args.children):
        children.append(
            subprocess.Popen([sys.executable, child_script, "--index", str(index)])
        )

    payload = {
        "main": os.getpid(),
        "main_exe": os.path.abspath(__file__),
        "children": [proc.pid for proc in children],
    }
    with open(args.record, "w", encoding="utf-8") as fp:
        json.dump(payload, fp)

    time.sleep(args.lifetime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
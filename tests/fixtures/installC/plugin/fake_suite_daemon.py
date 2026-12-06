"""测试样本：位于 <安装根>/plugin 下的守护进程（S21 用）。

与 :mod:`fake_suite_app` 同安装根但不同子目录，且没有父子关系，
只能靠"主程序 + 同一安装根"的规则绑定。
"""

from __future__ import annotations

import argparse
import json
import os
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", required=True, help="写入自身 pid 的 json 路径")
    parser.add_argument("--lifetime", type=float, default=600.0)
    args = parser.parse_args()

    with open(args.record, "w", encoding="utf-8") as fp:
        json.dump({"pid": os.getpid(), "exe": os.path.abspath(__file__)}, fp)
    time.sleep(args.lifetime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

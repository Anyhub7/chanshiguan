"""测试样本：应被全局排除、不建组也不清理的独立程序。"""

from __future__ import annotations

import argparse
import json
import os
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", default="", help="写入自身 pid 的 json 路径")
    parser.add_argument("--lifetime", type=float, default=600.0)
    args = parser.parse_args()
    if args.record:
        with open(args.record, "w", encoding="utf-8") as fp:
            json.dump({"pid": os.getpid(), "exe": os.path.abspath(__file__)}, fp)
    time.sleep(args.lifetime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
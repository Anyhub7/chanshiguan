"""测试样本：appA 的子进程。"""

from __future__ import annotations

import argparse
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", default="0")
    parser.add_argument("--lifetime", type=float, default=600.0)
    args = parser.parse_args()
    time.sleep(args.lifetime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
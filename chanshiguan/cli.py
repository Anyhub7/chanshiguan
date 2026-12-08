"""命令行入口。"""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .config import Config
from .diagnostics import collect, format_report
from .engine import Engine
from .panel import Panel, make_event_printer
from .paths import DEFAULT_DATA_DIR
from .store import EventStore
from .winutil import (
    acquire_single_instance,
    current_user,
    focus_existing_window,
    is_admin,
)

BANNER = """铲屎官 v{version}
运行身份   : {user}（{perm}）
数据目录   : {data_dir}
配置文件   : {config_path}
监护范围   : {scope}
监护对象   : {targets}
清理延迟   : {delay:.1f}s    扫描间隔：{interval}ms
本体不派生任何子进程；退出时不会清理仍在运行的程序。
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chanshiguan",
        description="铲屎官 —— 自动记录应用进程并清理退出后的残留。",
    )
    parser.add_argument("--config", default="", help="配置文件路径，默认 <数据目录>/config.json")
    parser.add_argument("--data-dir", default="", help=f"数据目录，默认 {DEFAULT_DATA_DIR}")
    parser.add_argument("--duration", type=float, default=0.0, help="运行指定秒数后自动退出（0 表示一直运行）")
    parser.add_argument(
        "--allow-non-admin",
        action="store_true",
        help="非管理员权限下显式降级运行（日志会标记 degraded）",
    )
    parser.add_argument("--no-panel", action="store_true", help="不启动交互面板")
    parser.add_argument("--quiet", action="store_true", help="不实时打印事件")
    parser.add_argument("--check", action="store_true", help="只做环境自检后退出")
    parser.add_argument("--version", action="version", version=f"铲屎官 {__version__}")
    return parser


def _resolve_paths(args: argparse.Namespace) -> tuple[str, str]:
    data_dir = os.path.abspath(args.data_dir or DEFAULT_DATA_DIR)
    config_path = os.path.abspath(args.config) if args.config else os.path.join(data_dir, "config.json")
    return data_dir, config_path


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--gui" in raw:
        from . import gui

        return gui.main([item for item in raw if item != "--gui"])

    args = build_parser().parse_args(argv)
    data_dir, config_path = _resolve_paths(args)

    try:
        cfg = Config.load(config_path)
        # 规则被清空（升级/写坏）时自动从 .bak / .pre-* 捞回最近一份，避免用户白设
        if not cfg.resource_rules:
            rescued = Config.rescue_resource_rules(config_path)
            if rescued:
                cfg.resource_rules = rescued
    except (OSError, ValueError) as exc:
        print(f"配置读取失败：{exc}", file=sys.stderr)
        return 3

    if args.check:
        report = collect(cfg, config_path, data_dir)
        print(format_report(report))
        return 0 if (report["data_writable"] and report["single_process_ok"]) else 1

    admin = is_admin()
    if cfg.require_admin and not admin and not args.allow_non_admin:
        print(
            "铲屎官需要管理员权限才能可靠地清理残留进程。\n"
            "请右键以管理员身份运行，或显式使用 --allow-non-admin 降级启动。",
            file=sys.stderr,
        )
        return 2

    # 与图形界面共用同一把锁：两种入口也不能同时出现两个监护者。
    if not acquire_single_instance():
        focus_existing_window()
        print("铲屎官已在运行，本次启动已退出。", file=sys.stderr)
        return 0

    store = EventStore(
        os.path.join(data_dir, "chanshiguan.db"),
        cfg.log_retention_days,
        cfg.max_log_mb * 1024 * 1024,
    )

    printer = None
    if not args.quiet and cfg.show_console_log:
        printer = make_event_printer()

    engine = Engine(cfg, store, on_event=printer, degraded=not admin)

    print(
        BANNER.format(
            version=__version__,
            user=current_user(),
            perm="管理员" if admin else "普通权限（降级）",
            data_dir=data_dir,
            config_path=config_path,
            scope="全系统" if not cfg.scope_paths else "；".join(cfg.scope_paths),
            targets="仅带界面窗口的应用" if cfg.only_interactive_apps else "启动后的全部新进程",
            delay=cfg.cleanup_delay_seconds,
            interval=cfg.scan_interval_ms,
        ),
        flush=True,
    )

    panel = None
    if not args.no_panel:
        print("输入 help 查看命令，quit 退出。", flush=True)
        panel = Panel(engine, store, cfg, data_dir)
        panel.start()

    exit_code = 0
    try:
        engine.run(duration=args.duration if args.duration > 0 else None)
    except KeyboardInterrupt:
        engine.request_stop()
    except Exception as exc:  # 兜底，保证资源释放
        print(f"运行期异常退出：{exc}", file=sys.stderr)
        exit_code = 4
    finally:
        engine.request_stop()
        store.close()

    print("铲屎官已退出。", flush=True)
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
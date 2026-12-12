"""引擎端到端逻辑单元测试（用假快照代替真实进程）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from chanshiguan.config import AppChildren, Config, ManualRule
from chanshiguan.engine import Engine
from chanshiguan.models import ProcessInfo
from chanshiguan.store import EventStore


def make(
    pid: int,
    ppid: int,
    name: str,
    path: str,
    create_time: float,
) -> ProcessInfo:
    return ProcessInfo(
        pid=pid,
        ppid=ppid,
        name=name,
        exe=path,
        create_time=create_time,
        cmdline=(path,),
    )


CMD = make(500, 1, "cmd.exe", r"C:\Windows\System32\cmd.exe", 90.0)


class EngineScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = EventStore(os.path.join(self.tmp.name, "events.db"))
        self.cfg = Config.default()
        self.cfg.cleanup_delay_seconds = 1.0
        self.cfg.scope_paths = [r"E:\Apps"]
        # 假快照的创建时间远早于当前真实时间，需关闭"只接管新进程"的过滤
        self.cfg.adopt_existing_on_start = True
        # 单元测试用假快照，没有真实窗口；传 None 表示不做窗口过滤
        self.engine = Engine(self.cfg, self.store, window_provider=lambda: None)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def scan(self, procs, now):
        with mock.patch("chanshiguan.engine.iter_processes", return_value=list(procs)):
            self.engine.scan_once(now=now)

    def rebuild(self) -> None:
        """改动 cfg 的规则后重建引擎，等同于界面上的「重新加载」。"""
        self.engine = Engine(self.cfg, self.store, window_provider=lambda: None)

    def events(self, name):
        return self.store.by_event(name, limit=200)

    # ------------------------------------------------------------ 场景 1

    def test_tree_grouping_and_cleanup(self):
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        child = make(1001, 1000, "fake_child.exe", r"E:\Apps\Foo\fake_child.exe", 100.5)

        self.scan([CMD, app, child], 100.0)

        self.assertEqual(self.engine.active_group_count(), 1)
        state = self.engine.snapshot_state()
        self.assertEqual(state[0]["root_pid"], 1000)
        self.assertEqual(len(state[0]["members"]), 2)
        self.assertEqual(len(self.events("group_created")), 1)
        joined = self.events("member_joined")
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0]["basis"], "tree")

        # 主进程消失 -> 进入待清理，按延迟窗口等待
        self.scan([CMD, child], 101.0)
        self.assertEqual(len(self.events("main_exited")), 1)
        self.assertEqual(self.engine.snapshot_state()[0]["status"], "pending_cleanup")

        # 延迟未到不清理
        with mock.patch("chanshiguan.engine.terminate_process") as term:
            self.scan([CMD, child], 101.5)
            term.assert_not_called()

        # 延迟到期 -> 清理残留
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            self.scan([CMD, child], 103.0)
        term.assert_called_once()
        self.assertEqual(term.call_args.args[0], 1001)

        results = self.events("cleanup_result")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["result"], "terminated")
        self.assertEqual(len(self.events("group_closed")), 1)
        self.assertEqual(self.engine.active_group_count(), 0)

    # ------------------------------------------------------------ 场景 2

    def test_directory_same_origin_binding(self):
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        orphan = make(
            1100, 9999, "fake_orphan.exe", r"E:\Apps\Foo\sub\fake_orphan.exe", 100.2
        )

        self.scan([CMD, app, orphan], 100.0)

        state = self.engine.snapshot_state()
        self.assertEqual(len(state), 1)
        members = {m["pid"]: m for m in state[0]["members"]}
        self.assertIn(1100, members)
        self.assertEqual(members[1100]["basis"], "dir")

    def test_directory_binding_can_be_disabled(self):
        self.cfg.enable_directory_same_origin = False
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        orphan = make(
            1100, 9999, "fake_orphan.exe", r"E:\Apps\Foo\sub\fake_orphan.exe", 100.2
        )

        self.scan([CMD, app, orphan], 100.0)

        state = self.engine.snapshot_state()
        # 关闭同源后，orphan 自己成为一个独立进程组，而不是 app 的成员
        self.assertEqual(len(state), 2)
        app_group = [g for g in state if g["root_pid"] == 1000][0]
        self.assertEqual(len(app_group["members"]), 1)

    # ------------------------------------------------------------ 场景 3

    def test_manual_rule_binding_and_cleanup(self):
        self.cfg.manual_rules = [
            ManualRule(
                id="r1",
                main_name="fake_app.exe",
                target_name="fake_daemon.exe",
                enabled=True,
            )
        ]
        self.rebuild()
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        daemon = make(
            1200, 8888, "fake_daemon.exe", r"E:\Apps\Other\fake_daemon.exe", 100.3
        )

        self.scan([CMD, app, daemon], 100.0)

        members = {
            m["pid"]: m for m in self.engine.snapshot_state()[0]["members"]
        }
        self.assertEqual(members[1200]["basis"], "rule")
        self.assertEqual(members[1200]["rule_id"], "r1")

        self.scan([CMD, daemon], 101.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            self.scan([CMD, daemon], 103.0)
        self.assertEqual(term.call_args.args[0], 1200)

    def test_rule_binds_process_appearing_after_main_exit(self):
        self.cfg.manual_rules = [
            ManualRule(id="r1", main_name="fake_app.exe", target_name="fake_daemon.exe")
        ]
        self.rebuild()
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        daemon = make(
            1200, 8888, "fake_daemon.exe", r"E:\Apps\Other\fake_daemon.exe", 101.2
        )

        self.scan([CMD, app], 100.0)
        self.scan([CMD], 101.0)  # 主进程退出，deadline=102
        self.scan([CMD, daemon], 101.5)  # 窗口期内出现，仍被绑定

        members = {
            m["pid"]: m for m in self.engine.snapshot_state()[0]["members"]
        }
        self.assertIn(1200, members)
        self.assertEqual(members[1200]["basis"], "rule")

        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            self.scan([CMD, daemon], 103.0)
        self.assertEqual(term.call_args.args[0], 1200)

    def test_app_children_rule_binds_and_cleans(self):
        """简写的 app_children 必须真的被引擎使用（而不只是写进配置）。"""
        self.cfg.app_children = [
            AppChildren(app="fake_app.exe", children=["fake_daemon.exe"])
        ]
        self.rebuild()
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        daemon = make(
            1200, 8888, "fake_daemon.exe", r"E:\Apps\Other\fake_daemon.exe", 100.3
        )

        self.scan([CMD, app, daemon], 100.0)
        members = {
            m["pid"]: m for m in self.engine.snapshot_state()[0]["members"]
        }
        self.assertEqual(members[1200]["basis"], "rule")

        self.scan([CMD, daemon], 101.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            self.scan([CMD, daemon], 103.0)
        self.assertEqual(term.call_args.args[0], 1200)

    # ------------------------------------------------------------ 场景 4

    def test_global_exclusion_never_grouped(self):
        self.cfg.global_exclusions = ["fake_keepalive.exe"]
        keep = make(
            1300, 500, "fake_keepalive.exe", r"E:\Apps\Bar\fake_keepalive.exe", 100.0
        )

        self.scan([CMD, keep], 100.0)

        self.assertEqual(self.engine.active_group_count(), 0)
        skipped = self.events("process_skipped")
        self.assertTrue(any(row["result"] == "global_exclusion" for row in skipped))

    def test_launcher_is_not_root(self):
        self.scan([CMD], 100.0)
        self.assertEqual(self.engine.active_group_count(), 0)
        self.assertTrue(
            any(row["result"] == "launcher" for row in self.events("process_skipped"))
        )

    # ------------------------------------------------------------ 场景 5

    def test_app_exclusion_skips_cleanup(self):
        from chanshiguan.config import AppExclusion

        self.cfg.app_exclusions = [AppExclusion(app="fake_app.exe", process="fake_child.exe")]
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        child = make(1001, 1000, "fake_child.exe", r"E:\Apps\Foo\fake_child.exe", 100.5)

        self.scan([CMD, app, child], 100.0)
        self.scan([CMD, child], 101.0)
        with mock.patch("chanshiguan.engine.terminate_process") as term:
            self.scan([CMD, child], 103.0)
        term.assert_not_called()
        skip = [row for row in self.events("cleanup_skip") if row["result"] == "app_excluded"]
        self.assertEqual(len(skip), 1)

    def test_pid_reuse_not_killed(self):
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        child = make(1001, 1000, "fake_child.exe", r"E:\Apps\Foo\fake_child.exe", 100.5)
        self.scan([CMD, app, child], 100.0)

        # 同一 pid 但创建时间不同，说明已被系统复用，不能当成原成员清理
        reused = make(1001, 1000, "other.exe", r"E:\Apps\Other\other.exe", 200.0)
        self.scan([CMD, reused], 101.0)
        with mock.patch("chanshiguan.engine.terminate_process") as term:
            self.scan([CMD, reused], 103.0)
        term.assert_not_called()

    def test_multiple_groups_are_independent(self):
        app1 = make(1000, 500, "a.exe", r"E:\Apps\A\a.exe", 100.0)
        app2 = make(2000, 500, "b.exe", r"E:\Apps\B\b.exe", 100.1)
        c1 = make(1001, 1000, "a_child.exe", r"E:\Apps\A\a_child.exe", 100.2)
        c2 = make(2001, 2000, "b_child.exe", r"E:\Apps\B\b_child.exe", 100.3)

        self.scan([CMD, app1, app2, c1, c2], 100.0)
        self.assertEqual(self.engine.active_group_count(), 2)

        self.scan([CMD, app2, c2], 101.0)  # 只有 a 的主进程退出
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            self.scan([CMD, app2, c1, c2], 103.0)
        killed = [call.args[0] for call in term.call_args_list]
        self.assertEqual(killed, [1001])
        self.assertEqual(self.engine.active_group_count(), 1)

    def test_crash_without_window_still_cleans(self):
        # 崩溃场景：主进程直接消失，没有正常退出流程
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        child = make(1001, 1000, "fake_child.exe", r"E:\Apps\Foo\fake_child.exe", 100.5)
        self.scan([CMD, app, child], 100.0)
        self.scan([CMD, child], 101.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="killed"
        ) as term:
            self.scan([CMD, child], 104.0)
        self.assertEqual(term.call_count, 1)

    def test_cleanup_failure_does_not_block_others(self):
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        c1 = make(1001, 1000, "c1.exe", r"E:\Apps\Foo\c1.exe", 100.5)
        c2 = make(1002, 1000, "c2.exe", r"E:\Apps\Foo\c2.exe", 100.6)
        self.scan([CMD, app, c1, c2], 100.0)
        self.scan([CMD, c1, c2], 101.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", side_effect=["access_denied", "killed"]
        ) as term:
            self.scan([CMD, c1, c2], 103.0)
        self.assertEqual(term.call_count, 2)
        results = sorted(row["result"] for row in self.events("cleanup_result"))
        self.assertEqual(results, ["access_denied", "killed"])


# ------------------------------------------------------------ 场景 6

    def test_process_without_window_is_not_grouped(self):
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)

        with mock.patch("chanshiguan.engine.iter_processes", return_value=[CMD, app]):
            engine.scan_once(now=100.0)

        self.assertEqual(engine.active_group_count(), 0)
        self.assertTrue(
            any(row["result"] == "no_window" for row in self.events("process_skipped"))
        )

    def test_group_created_when_window_appears_later(self):
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)

        with mock.patch("chanshiguan.engine.iter_processes", return_value=[CMD, app]):
            engine.scan_once(now=100.0)
        self.assertEqual(engine.active_group_count(), 0)

        visible.add(1000)  # 窗口渲染出来的下一轮
        with mock.patch("chanshiguan.engine.iter_processes", return_value=[CMD, app]):
            engine.scan_once(now=101.0)
        self.assertEqual(engine.active_group_count(), 1)
        self.assertEqual(engine.snapshot_state()[0]["root_pid"], 1000)

    def test_window_filter_can_be_disabled(self):
        self.cfg.only_interactive_apps = False
        engine = Engine(self.cfg, self.store, window_provider=lambda: set())
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)

        with mock.patch("chanshiguan.engine.iter_processes", return_value=[CMD, app]):
            engine.scan_once(now=100.0)

        self.assertEqual(engine.active_group_count(), 1)


    # ------------------------------------------------------------ 场景 7 防误杀

    def test_same_name_instance_never_bound_by_directory(self):
        """同目录同名的另一个实例，不能被当作本应用的残留。"""
        app = make(1000, 500, "browser.exe", r"E:\Apps\Foo\browser.exe", 100.0)
        sibling = make(1200, 9999, "browser.exe", r"E:\Apps\Foo\browser.exe", 100.2)

        self.scan([CMD, app, sibling], 100.0)

        state = self.engine.snapshot_state()
        app_group = [g for g in state if g["root_pid"] == 1000][0]
        self.assertEqual([m["pid"] for m in app_group["members"]], [1000])
        # 新实例自成一组，不受上一个实例牵制
        self.assertTrue(any(g["root_pid"] == 1200 for g in state))

    def test_same_name_with_different_command_line_is_still_cleaned(self):
        """同名但命令行不同（如浏览器渲染进程）仍是残留，必须清理。"""
        app = make(1000, 500, "chrome.exe", r"E:\Apps\Foo\chrome.exe", 100.0)
        child = ProcessInfo(
            pid=1001,
            ppid=1000,
            name="chrome.exe",
            exe=r"E:\Apps\Foo\chrome.exe",
            create_time=100.5,
            cmdline=(r"E:\Apps\Foo\chrome.exe", "--type=renderer"),
        )

        self.scan([CMD, app, child], 100.0)
        self.assertEqual(len(self.engine.snapshot_state()[0]["members"]), 2)

        self.scan([CMD, child], 101.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            self.scan([CMD, child], 103.0)

        term.assert_called_once()
        self.assertEqual(term.call_args.args[0], 1001)

    def test_directory_member_with_visible_window_is_not_cleaned(self):
        """同目录依据的成员若开着窗口（可能是别的程序），一律不清理。"""
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)
        orphan = make(
            1100, 9999, "fake_orphan.exe", r"E:\Apps\Foo\sub\fake_orphan.exe", 100.2
        )

        visible.add(1000)  # 主程序有窗口才建组
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, app, orphan]
        ):
            engine.scan_once(now=100.0)

        visible.add(1100)  # 同目录孤儿进程也有自己的窗口
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, orphan]
        ):
            engine.scan_once(now=101.0)
        with mock.patch("chanshiguan.engine.terminate_process") as term:
            with mock.patch(
                "chanshiguan.engine.iter_processes", return_value=[CMD, orphan]
            ):
                engine.scan_once(now=103.0)

        term.assert_not_called()
        skips = self.events("cleanup_skip")
        self.assertTrue(any(row["result"] == "has_window" for row in skips))

    def test_rule_claimed_child_with_window_is_not_promoted(self):
        """用户规则写明"子进程跟着主程序退出"时，绝不升成独立组。

        真实案例：同花顺配了 hexin.exe → hexinhelper.exe，但 hexinhelper 有自己的
        辅助窗口，旧的升组启发式把它提成独立应用组，主程序退出后就被漏掉了。
        """
        self.cfg.app_children = [
            AppChildren(app="hexin.exe", children=["hexinhelper.exe"])
        ]
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        app = make(1000, 500, "hexin.exe", r"E:\Apps\Foo\hexin.exe", 100.0)
        helper = make(
            1001, 1000, "hexinhelper.exe", r"E:\Apps\Foo\hexinhelper.exe", 100.5
        )

        visible.add(1000)
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, app, helper]
        ):
            engine.scan_once(now=100.0)

        visible.add(1001)  # 辅助进程自己有窗口：旧的启发式会在这里升组
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, app, helper]
        ):
            engine.scan_once(now=101.0)

        state = engine.snapshot_state()
        self.assertEqual([g["root_pid"] for g in state], [1000])
        member = {m["pid"]: m for m in state[0]["members"]}[1001]
        self.assertTrue(member["rule_id"])

        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
        ):
            engine.scan_once(now=102.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="graceful"
        ) as term:
            with mock.patch(
                "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
            ):
                engine.scan_once(now=104.0)
        self.assertEqual(term.call_args.args[0], 1001)

    def test_rule_claimed_root_is_absorbed_into_main_group(self):
        """辅助进程比主程序先起来、先自成一组时，规则仍要把它并回主程序组。

        真实案例：同花顺 launcher 链里 hexinhelper.exe 先启动，自己成了一组；
        主程序随后启动，主程序退出后这个组就留下来成了孤儿。
        """
        self.cfg.app_children = [
            AppChildren(app="hexin.exe", children=["hexinhelper.exe"])
        ]
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        helper = make(
            1001, 9999, "hexinhelper.exe", r"E:\Apps\Foo\hexinhelper.exe", 100.0
        )

        visible.add(1001)
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
        ):
            engine.scan_once(now=100.0)
        self.assertEqual([g["root_pid"] for g in engine.snapshot_state()], [1001])

        app = make(1000, 500, "hexin.exe", r"E:\Apps\Foo\hexin.exe", 100.5)
        visible.add(1000)
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, app, helper]
        ):
            engine.scan_once(now=101.0)

        state = [g for g in engine.snapshot_state() if g["status"] != "closed"]
        self.assertEqual([g["root_pid"] for g in state], [1000])
        member = {m["pid"]: m for m in state[0]["members"]}[1001]
        self.assertEqual(member["basis"], "rule")
        self.assertTrue(member["rule_id"])

        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
        ):
            engine.scan_once(now=102.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            with mock.patch(
                "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
            ):
                engine.scan_once(now=104.0)
        self.assertEqual(term.call_args.args[0], 1001)

    def test_quark_updater_started_first_is_absorbed_then_cleaned(self):
        """夸克更新器在 AppData、且常比主程序先启动：也要并回主程序组并在退出时收走。"""
        self.cfg.app_children = [
            AppChildren(
                app="quark_cloud_drive.exe",
                children=["updater.exe"],
                dir=r"D:\Program Files\QuarkCloudDrive",
                child_dir=r"E:\Users\Shark\AppData\Local\QuarkCloudDriveUpdater",
            )
        ]
        self.cfg.adopt_existing_on_start = True
        self.cfg.scope_paths = [r"D:\Program Files", r"E:\Users\Shark\AppData\Local"]
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        updater = make(
            2001,
            9999,
            "updater.exe",
            r"E:\Users\Shark\AppData\Local\QuarkCloudDriveUpdater\QuarkCloudDriveUpdater\1.0.0.11\updater.exe",
            100.0,
        )
        visible.add(2001)
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, updater]
        ):
            engine.scan_once(now=100.0)
        self.assertEqual([g["root_pid"] for g in engine.snapshot_state()], [2001])

        main = make(
            2000,
            500,
            "quark_cloud_drive.exe",
            r"D:\Program Files\QuarkCloudDrive\quark_cloud_drive.exe",
            100.5,
        )
        visible.add(2000)
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, main, updater]
        ):
            engine.scan_once(now=101.0)
        state = [g for g in engine.snapshot_state() if g["status"] != "closed"]
        self.assertEqual([g["root_pid"] for g in state], [2000])
        member = {m["pid"]: m for m in state[0]["members"]}[2001]
        self.assertEqual(member["basis"], "rule")
        self.assertTrue(member["rule_id"])

        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, updater]
        ):
            engine.scan_once(now=102.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="terminated"
        ) as term:
            with mock.patch(
                "chanshiguan.engine.iter_processes", return_value=[CMD, updater]
            ):
                engine.scan_once(now=104.0)
        self.assertEqual(term.call_args.args[0], 2001)

    def test_tonghuashun_helper_root_group_is_absorbed_and_all_cleaned(self):
        """hxgc.exe 自带窗口先成组时，也要被规则并回主程序并随退出全部收走。

        真实回归：同花顺退出后 hxgc/hxdaemon/hexinhelper/updater 留在后台。
        原因是 hxgc 没有规则认领，先自成一组，hexinhelper 又被升组，主程序退出
        时两个组都不归它管。
        """
        self.cfg.app_children = [
            AppChildren(
                app="hexin.exe",
                children=["hexinhelper.exe", "hxdaemonprocess.exe", "hxgc.exe", "updater.exe"],
                dir=r"D:\Program Files\同花顺软件",
            )
        ]
        self.cfg.adopt_existing_on_start = True
        self.cfg.scope_paths = [r"D:\Program Files"]
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        base = r"D:\Program Files\同花顺软件\同花顺\同花顺"
        hxgc = make(3001, 999, "hxgc.exe", base + r"\HXGC.EXE", 100.0)
        visible.add(3001)
        self.scan_snapshot(engine, [CMD, hxgc], 100.0)
        self.assertEqual([g["root_pid"] for g in engine.snapshot_state()], [3001])

        hexin = make(3000, 500, "hexin.exe", base + r"\hexin.exe", 100.5)
        helper = make(3002, 3000, "hexinhelper.exe", base + r"\hexinhelper.exe", 100.6)
        daemon = make(3003, 3001, "hxdaemonprocess.exe",
                      base + r"\hxdaemonprocess\hxdaemonprocess.exe", 100.7)
        updater = make(3004, 3001, "updater.exe",
                       base + r"\UpdateWorking\updater.exe", 100.8)
        visible.update({3000, 3002, 3003, 3004})
        self.scan_snapshot(engine, [CMD, hexin, hxgc, helper, daemon, updater], 101.0)

        state = [g for g in engine.snapshot_state() if g["status"] != "closed"]
        self.assertEqual([g["root_pid"] for g in state], [3000])
        members = {m["pid"]: m for m in state[0]["members"]}
        for pid in (3001, 3002, 3003, 3004):
            self.assertIn(members[pid]["basis"], ("rule", "tree"))

        self.scan_snapshot(engine, [CMD, hxgc, helper, daemon, updater], 102.0)
        with mock.patch("chanshiguan.engine.terminate_process", return_value="terminated") as term:
            self.scan_snapshot(engine, [CMD, hxgc, helper, daemon, updater], 104.0)
        killed = {call.args[0] for call in term.call_args_list}
        self.assertEqual(killed, {3001, 3002, 3003, 3004})

    def scan_snapshot(self, engine, procs, now):
        with mock.patch("chanshiguan.engine.iter_processes", return_value=list(procs)):
            engine.scan_once(now=now)

    def test_tree_member_with_visible_window_is_still_cleaned(self):
        """父子依据的成员是本应用的附属进程，带窗口也要随主进程清理。

        真实案例：同花顺的 hexinhelper.exe 有自己的辅助窗口，主程序退出后
        它必须被清理，不能因为"有窗口"被当成用户独立打开的程序放走。
        """
        visible: set[int] = set()
        engine = Engine(self.cfg, self.store, window_provider=lambda: visible)
        app = make(1000, 500, "hexin.exe", r"E:\Apps\Foo\hexin.exe", 100.0)
        helper = make(
            1001, 1000, "hexinhelper.exe", r"E:\Apps\Foo\hexinhelper.exe", 100.5
        )

        visible.add(1000)
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, app, helper]
        ):
            engine.scan_once(now=100.0)

        visible.add(1001)  # 辅助进程有自己的窗口
        with mock.patch(
            "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
        ):
            engine.scan_once(now=101.0)
        with mock.patch(
            "chanshiguan.engine.terminate_process", return_value="graceful"
        ) as term:
            with mock.patch(
                "chanshiguan.engine.iter_processes", return_value=[CMD, helper]
            ):
                engine.scan_once(now=103.0)

        term.assert_called_once()
        self.assertEqual(term.call_args.args[0], 1001)

    def test_bare_interpreter_root_disables_directory_origin(self):
        """`python -m xxx` 这类入口是解释器安装目录，不能按目录收拢。"""
        self.cfg.scope_paths = [r"D:\Program Files\Python"]
        interpreter = ProcessInfo(
            pid=1300,
            ppid=1,
            name="python.exe",
            exe=r"D:\Program Files\Python\python.exe",
            create_time=100.0,
            cmdline=(r"D:\Program Files\Python\python.exe", "-m", "http.server"),
        )
        unrelated = make(
            1301, 9999, "pip.exe", r"D:\Program Files\Python\Scripts\pip.exe", 100.2
        )

        self.scan([CMD, interpreter, unrelated], 100.0)

        state = self.engine.snapshot_state()
        group = [g for g in state if g["root_pid"] == 1300][0]
        self.assertFalse(group["dir_origin_enabled"])
        self.assertEqual([m["pid"] for m in group["members"]], [1300])
        notes = self.events("note")
        self.assertTrue(any(row["result"] == "disabled" for row in notes))


SERVICES_EXE = make(800, 4, "services.exe", r"C:\Windows\System32\services.exe", 1.0)


def svc(pid: int, name: str, path: str, create_time: float) -> ProcessInfo:
    """模拟被 services.exe 拉起的服务宿主进程：父进程是 services.exe 本身。"""
    return ProcessInfo(
        pid=pid,
        ppid=800,
        name=name,
        exe=path,
        create_time=create_time,
        cmdline=(path,),
    )


class CompanionServiceTest(unittest.TestCase):
    """S25：伴生服务自动捕获 + 正规停止。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = EventStore(os.path.join(self.tmp.name, "events.db"))
        self.cfg = Config.default()
        self.cfg.scope_paths = [r"E:\Apps"]
        self.cfg.adopt_existing_on_start = True
        self.cfg.cleanup_delay_seconds = 1.0
        self.engine = Engine(self.cfg, self.store, window_provider=lambda: None)
        self.app = make(1000, 500, "fake_app.exe", r"E:\Apps\Foo\fake_app.exe", 100.0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def scan(self, procs, now, running=None, detail=None, stop=None, term=None):
        """跑一轮扫描，同时决定"这台机器上有哪些服务"的假答案。"""
        patches = [
            mock.patch("chanshiguan.engine.iter_processes", return_value=list(procs)),
            mock.patch(
                "chanshiguan.engine.services.running_service_pids",
                return_value=dict(running or {}),
            ),
        ]
        if detail is not None:
            patches.append(
                mock.patch("chanshiguan.engine.services.service_detail", side_effect=detail)
            )
        if stop is not None:
            patches.append(
                mock.patch("chanshiguan.engine.services.stop_service", side_effect=stop)
            )
        if term is not None:
            patches.append(
                mock.patch("chanshiguan.engine.terminate_process", side_effect=term)
            )
        for p in patches:
            p.start()
        try:
            self.engine.scan_once(now=now)
        finally:
            for p in patches:
                p.stop()

    def detail(self, **kw):
        from chanshiguan.services import ServiceInfo

        base = dict(start_type="manual", status="running", pid=0)
        base.update(kw)
        return lambda name: ServiceInfo(name=name, **base)

    def members(self):
        state = self.engine.snapshot_state()
        return {m["pid"]: m for m in state[0]["members"]} if state else {}

    def test_same_root_service_is_captured_and_stopped(self):
        # 第 1 轮：只登记基线，此时没有服务进程
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\svc\foo_svc.exe", 100.3)
        detail = self.detail(binpath='"E:\\Apps\\Foo\\svc\\foo_svc.exe"')

        # 第 2 轮：服务被拉起 -> 自动入组
        self.scan(
            [CMD, SERVICES_EXE, self.app, service],
            100.5,
            running={1200: "FooSvc"},
            detail=detail,
        )
        members = self.members()
        self.assertIn(1200, members)
        self.assertEqual(members[1200]["basis"], "service")
        self.assertEqual(members[1200]["service_name"], "FooSvc")
        joined = [e for e in self.store.by_event("member_joined", limit=200) if e["pid"] == 1200]
        self.assertEqual(len(joined), 1)

        # 主进程退出 -> 延迟窗口后清理，走正规停止而不是结束进程
        stop = lambda name, grace: "service_stopped"
        term = lambda pid, ct, ms: "terminated"
        self.scan([CMD, SERVICES_EXE, service], 101.0, running={1200: "FooSvc"})
        self.scan(
            [CMD, SERVICES_EXE, service],
            103.0,
            running={1200: "FooSvc"},
            detail=detail,
            stop=stop,
            term=term,
        )
        results = [r for r in self.store.by_event("cleanup_result", limit=200) if r["pid"] == 1200]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["result"], "service_stopped")
        self.assertIn("FooSvc", results[0]["detail"])

    def test_stop_service_is_called_instead_of_terminate(self):
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\svc\foo_svc.exe", 100.3)
        detail = self.detail(binpath='"E:\\Apps\\Foo\\svc\\foo_svc.exe"')
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "FooSvc"}, detail=detail)

        calls = []

        def stop(name, grace):
            calls.append(name)
            return "service_stopped"

        def term(pid, ct, ms):
            raise AssertionError("服务成员不应被 terminate_process 结束")

        self.scan([CMD, SERVICES_EXE, service], 101.0, running={1200: "FooSvc"})
        self.scan(
            [CMD, SERVICES_EXE, service],
            103.0,
            running={1200: "FooSvc"},
            detail=detail,
            stop=stop,
            term=term,
        )
        self.assertEqual(calls, ["FooSvc"])

    def test_service_that_joined_by_dir_still_uses_stop_service(self):
        """兜底：万一个服务宿主没走 services.exe（脱离树形判定），而是被
        "目录同源"收进了组，清理时也必须按 PID 现状识别成服务并走停止接口。"""
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        stray = make(1210, 9999, "foo_svc.exe", r"E:\Apps\Foo\foo_svc.exe", 100.3)
        self.scan([CMD, SERVICES_EXE, self.app, stray], 100.5, running={1210: "FooSvc"})
        members = self.members()
        self.assertEqual(members[1210]["basis"], "dir")

        calls = []
        with mock.patch("chanshiguan.engine.iter_processes", return_value=[CMD, SERVICES_EXE, stray]), \
             mock.patch("chanshiguan.engine.services.running_service_pids", return_value={1210: "FooSvc"}), \
             mock.patch("chanshiguan.engine.services.stop_service", side_effect=lambda n, g: calls.append(n) or "service_stopped"), \
             mock.patch("chanshiguan.engine.terminate_process", side_effect=AssertionError("不应强杀服务")):
            self.engine.scan_once(now=101.0)
            self.engine.scan_once(now=103.0)
        self.assertEqual(calls, ["FooSvc"])

    def test_protected_service_is_skipped(self):
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "MsMpEng.exe", r"E:\Apps\Foo\msmpeng.exe", 100.3)
        detail = self.detail(binpath='"E:\\Apps\\Foo\\msmpeng.exe"')
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "WinDefend"}, detail=detail)
        self.assertNotIn(1200, self.members())
        skips = [r for r in self.store.by_event("service_skip", limit=200) if r["pid"] == 1200]
        self.assertTrue(skips)

    def test_auto_start_service_is_skipped(self):
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\foo_svc.exe", 100.3)
        detail = self.detail(start_type="auto", binpath='"E:\\Apps\\Foo\\foo_svc.exe"')
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "FooSvc"}, detail=detail)
        self.assertNotIn(1200, self.members())

    def test_system32_service_is_skipped(self):
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "dllhost.exe", r"C:\Windows\System32\dllhost.exe", 100.3)
        detail = self.detail(binpath=r"C:\Windows\System32\dllhost.exe")
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "SomeSvc"}, detail=detail)
        self.assertNotIn(1200, self.members())

    def test_user_exclusion_skips_service(self):
        self.cfg.service_exclusions = ["*FooSvc*"]
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\foo_svc.exe", 100.3)
        detail = self.detail(binpath='"E:\\Apps\\Foo\\foo_svc.exe"')
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "FooSvc"}, detail=detail)
        self.assertNotIn(1200, self.members())

    def test_suggest_mode_does_not_bind(self):
        self.cfg.service_companion_mode = "suggest"
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\foo_svc.exe", 100.3)
        detail = self.detail(binpath='"E:\\Apps\\Foo\\foo_svc.exe"')
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "FooSvc"}, detail=detail)
        self.assertNotIn(1200, self.members())
        self.assertTrue(self.store.by_event("service_candidate", limit=200))

    def test_off_mode_is_inert(self):
        self.cfg.service_companion_mode = "off"
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\foo_svc.exe", 100.3)
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "FooSvc"})
        self.assertNotIn(1200, self.members())

    def test_ambiguous_groups_do_not_bind(self):
        """同时有两个应用在跑，服务归属有歧义，宁可不绑也不误绑。"""
        other = make(1010, 500, "other.exe", r"E:\Apps\Bar\other.exe", 100.0)
        self.scan([CMD, SERVICES_EXE, self.app, other], 100.0, running={})
        service = svc(
            1200,
            "foo_svc.exe",
            r"E:\Other\foo_svc.exe",  # 与谁都不在同一个根，只能靠时间窗口
            100.3,
        )
        detail = self.detail(binpath='"E:\\Other\\foo_svc.exe"')
        self.scan(
            [CMD, SERVICES_EXE, self.app, other, service],
            100.5,
            running={1200: "FooSvc"},
            detail=detail,
        )
        self.assertNotIn(1200, self.members())
        skips = [r for r in self.store.by_event("service_skip", limit=200) if r["pid"] == 1200]
        self.assertTrue(any(r["result"] == "ambiguous" for r in skips))

    def test_window_tier_binds_unique_group(self):
        """只有一个应用在跑，且服务是它启动瞬间出现的 -> 按时间窗口绑定。"""
        self.scan([CMD, SERVICES_EXE, self.app], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Thirdparty\foo_svc.exe", 100.3)
        detail = self.detail(binpath='"E:\\Thirdparty\\foo_svc.exe"')
        self.scan([CMD, SERVICES_EXE, self.app, service], 100.5, running={1200: "FooSvc"}, detail=detail)
        members = self.members()
        self.assertIn(1200, members)
        self.assertEqual(members[1200]["basis"], "service")

    def test_service_started_before_group_is_still_adopted(self):
        """服务先起、应用后开：待定队列要能补绑。"""
        self.scan([CMD, SERVICES_EXE], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Apps\Foo\foo_svc.exe", 100.2)
        detail = self.detail(binpath='"E:\\Apps\\Foo\\foo_svc.exe"')
        self.scan([CMD, SERVICES_EXE, service], 100.4, running={1200: "FooSvc"}, detail=detail)
        self.assertNotIn(1200, self.members())  # 还没有组，先进待定队列

        self.scan([CMD, SERVICES_EXE, service, self.app], 100.6, running={1200: "FooSvc"}, detail=detail)
        self.assertIn(1200, self.members())

    def test_stale_pending_service_is_dropped(self):
        self.scan([CMD, SERVICES_EXE], 100.0, running={})
        service = svc(1200, "foo_svc.exe", r"E:\Else\foo_svc.exe", 100.2)
        detail = self.detail(binpath=r"E:\Else\foo_svc.exe")
        self.scan([CMD, SERVICES_EXE, service], 100.4, running={1200: "FooSvc"}, detail=detail)
        # 超过 window*3 仍无人认领 -> 丢弃并记 service_unbound
        self.scan([CMD, SERVICES_EXE, service], 140.0, running={1200: "FooSvc"}, detail=detail)
        self.assertNotIn(1200, self.members())
        self.assertTrue(self.store.by_event("service_unbound", limit=200))


if __name__ == "__main__":
    unittest.main()
"""启动家族的架构级回归：产品身份、启动外壳边界、辅助模块吸收。

这些用例模拟本机真实软件，但用假快照，不依赖真实进程/窗口：
- 360 文件浏览器启动迅雷：迅雷是独立应用，不是文件浏览器的残留；
- 微信主程序拉起小程序宿主：同厂商启动链，归入主程序组；
- 同产品但装在另一个目录的更新器：靠 ProductName 认回主程序；
- 辅助模块先启动、主程序后启动：辅助组并回主程序组；
- 同厂商的两个独立应用（Word/Excel）：绝不互相吞并。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from chanshiguan.config import Config
from chanshiguan.engine import Engine
from chanshiguan.fileinfo import FileIdentity
from chanshiguan.models import ProcessInfo
from chanshiguan.store import EventStore


def make(pid: int, ppid: int, name: str, path: str, create_time: float) -> ProcessInfo:
    return ProcessInfo(
        pid=pid,
        ppid=ppid,
        name=name,
        exe=path,
        create_time=create_time,
        cmdline=(path,),
    )


CMD = make(500, 1, "cmd.exe", r"C:\Windows\System32\cmd.exe", 90.0)
EXPLORER = make(600, 1, "explorer.exe", r"C:\Windows\explorer.exe", 90.0)


class FamilyArchitectureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = EventStore(os.path.join(self.tmp.name, "events.db"))
        self.cfg = Config.default()
        self.cfg.cleanup_delay_seconds = 1.0
        self.cfg.adopt_existing_on_start = True
        self.visible: set[int] = set()
        self.engine = Engine(
            self.cfg, self.store, window_provider=lambda: self.visible
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def scan(self, procs, now):
        with mock.patch("chanshiguan.engine.iter_processes", return_value=list(procs)):
            self.engine.scan_once(now=now)

    def identity(self, mapping):
        def lookup(path):
            return mapping.get(path, FileIdentity())

        return mock.patch("chanshiguan.family.fileinfo.identity", side_effect=lookup)

    def test_file_browser_child_with_window_is_independent(self):
        """文件管理器只是启动入口：它拉起的迅雷不能被算成它的残留。"""
        browser = make(
            1000,
            EXPLORER.pid,
            "360FileBrowser64.exe",
            r"D:\Program Files\360\360FileBrowser64.exe",
            100.0,
        )
        thunder = make(
            1001,
            browser.pid,
            "Thunder.exe",
            r"D:\Program Files\Thunder\Program\Thunder.exe",
            100.1,
        )
        self.visible = {browser.pid, thunder.pid}
        self.scan([EXPLORER, CMD, browser, thunder], 100.0)

        self.assertEqual(self.engine.active_group_count(), 2)
        self.assertTrue(any(row["result"] == "independent" for row in self.store.by_event("family_boundary")))

        # 文件浏览器退出，迅雷应继续活着，不能被清理
        self.scan([EXPLORER, CMD, thunder], 101.0)
        with mock.patch("chanshiguan.engine.terminate_process") as term:
            self.scan([EXPLORER, CMD, thunder], 103.0)
        term.assert_not_called()

    def test_plugin_host_with_own_window_stays_in_family(self):
        """微信小程序宿主和自己的窗口：同厂商启动链，留在主程序组里一起收走。"""
        weixin = make(
            2000,
            EXPLORER.pid,
            "Weixin.exe",
            r"D:\Program Files\Tencent\Weixin\Weixin.exe",
            100.0,
        )
        appex = make(
            2001,
            weixin.pid,
            "WeChatAppEx.exe",
            r"E:\Users\Shark\AppData\Roaming\Tencent\xwechat\xplugin\plugins\RadiumWMPF\WeChatAppEx.exe",
            100.2,
        )
        self.visible = {weixin.pid, appex.pid}
        mapping = {
            weixin.exe: FileIdentity("Tencent", "Weixin"),
            appex.exe: FileIdentity("Tencent LLC", "WeChatAppEx x64"),
        }
        with self.identity(mapping):
            self.scan([EXPLORER, CMD, weixin, appex], 100.0)
        state = [g for g in self.engine.snapshot_state() if g["status"] != "closed"]
        self.assertEqual([g["root_pid"] for g in state], [2000])
        members = {m["pid"]: m for m in state[0]["members"]}
        self.assertIn(2001, members)
        self.assertEqual(members[2001]["basis"], "tree")

        with self.identity(mapping):
            self.scan([EXPLORER, CMD, appex], 101.0)
            with mock.patch("chanshiguan.engine.terminate_process", return_value="terminated") as term:
                self.scan([EXPLORER, CMD, appex], 103.0)
        self.assertEqual(term.call_args.args[0], 2001)

    def test_updater_in_other_dir_is_bound_by_product_name(self):
        """更新器装在 AppData 另一目录、没有窗口：按 ProductName 认回主程序。"""
        main = make(
            3000,
            EXPLORER.pid,
            "quark_cloud_drive.exe",
            r"D:\Program Files\QuarkCloudDrive\quark_cloud_drive.exe",
            100.0,
        )
        updater = make(
            3001,
            9999,
            "updater.exe",
            r"E:\Users\Shark\AppData\Local\QuarkCloudDriveUpdater\QuarkCloudDriveUpdater\1.0.0.11\updater.exe",
            100.4,
        )
        self.visible = {main.pid}
        mapping = {
            main.exe: FileIdentity("Quark", "QuarkCloudDrive"),
            updater.exe: FileIdentity("Quark", "QuarkCloudDrive"),
        }
        with self.identity(mapping):
            self.scan([EXPLORER, CMD, main, updater], 100.0)
        state = [g for g in self.engine.snapshot_state() if g["status"] != "closed"]
        self.assertEqual([g["root_pid"] for g in state], [3000])
        members = {m["pid"]: m for m in state[0]["members"]}
        self.assertIn(3001, members)
        self.assertEqual(members[3001]["basis"], "family")

    def test_helper_group_is_absorbed_by_family_not_rule(self):
        """辅助模块先自成组、主程序后启动：没有手动规则也要并回主程序组。"""
        helper = make(
            4001,
            9999,
            "vendor_helper.exe",
            r"D:\Program Files\Vendor\Product\helper\vendor_helper.exe",
            100.0,
        )
        main = make(
            4000,
            EXPLORER.pid,
            "vendor.exe",
            r"D:\Program Files\Vendor\Product\vendor.exe",
            100.5,
        )
        self.visible = {helper.pid, main.pid}
        mapping = {
            helper.exe: FileIdentity("Vendor Labs", "Vendor Product"),
            main.exe: FileIdentity("Vendor Labs", "Vendor Product"),
        }
        with self.identity(mapping):
            self.scan([EXPLORER, CMD, helper], 100.0)
            self.scan([EXPLORER, CMD, helper, main], 101.0)
        state = [g for g in self.engine.snapshot_state() if g["status"] != "closed"]
        self.assertEqual([g["root_pid"] for g in state], [4000])
        members = {m["pid"]: m for m in state[0]["members"]}
        self.assertEqual(members[4001]["basis"], "family")

    def test_shell_host_child_never_counts_as_app_residue(self):
        """应用里起的终端/脚本任务是边界：无窗口的 python 也不能被应用组收走。"""
        doubao = make(
            6000,
            EXPLORER.pid,
            "Doubao.exe",
            r"C:\Program Files\Doubao\Doubao.exe",
            100.0,
        )
        pwsh = make(
            6001,
            doubao.pid,
            "pwsh.exe",
            r"C:\Program Files\PowerShell\7\pwsh.exe",
            100.1,
        )
        python = make(
            6002,
            pwsh.pid,
            "python.exe",
            r"E:\Codes\chanshiguan\.venv\Scripts\python.exe",
            100.2,
        )
        self.visible = {doubao.pid}
        self.scan([EXPLORER, CMD, doubao, pwsh, python], 100.0)
        state = [g for g in self.engine.snapshot_state() if g["status"] != "closed"]
        members = {m["pid"] for g in state for m in g["members"]}
        self.assertNotIn(6002, members)

    def test_two_visible_products_same_vendor_do_not_merge(self):
        """Word/Excel 都带窗口、同一厂商：同产品也不能互相吞并。"""
        word = make(
            5000,
            EXPLORER.pid,
            "WINWORD.EXE",
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            100.0,
        )
        excel = make(
            5001,
            EXPLORER.pid,
            "EXCEL.EXE",
            r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE",
            100.1,
        )
        self.visible = {word.pid, excel.pid}
        mapping = {
            word.exe: FileIdentity("Microsoft Corporation", "Microsoft Office"),
            excel.exe: FileIdentity("Microsoft Corporation", "Microsoft Office"),
        }
        with self.identity(mapping):
            self.scan([EXPLORER, CMD, word, excel], 100.0)
            # 目录同源先把 Excel 收进 Word 组，下一轮按"有自己的窗口 + 不是
            # 辅助模块"升成独立应用组。
            self.scan([EXPLORER, CMD, word, excel], 100.2)
        self.assertEqual(self.engine.active_group_count(), 2)

        with self.identity(mapping):
            self.scan([EXPLORER, CMD, excel], 101.0)
            with mock.patch("chanshiguan.engine.terminate_process") as term:
                self.scan([EXPLORER, CMD, excel], 103.0)
        term.assert_not_called()


if __name__ == "__main__":
    unittest.main()

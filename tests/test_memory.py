"""内存回收模块的边界测试：只挑安全的进程，收益口径可解释。"""

from __future__ import annotations

import unittest
from unittest import mock

from chanshiguan import memory


class _FakeInfo:
    def __init__(self, exe: str) -> None:
        self.exe = exe


class ReclaimSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.trimmed: list[int] = []
        self.purged: list[bool] = []

    def _patch(self, procs, working, exes=None, purge_ok=True):
        exes = exes or {}
        stack = [
            mock.patch.object(memory, "basic_processes", return_value=procs),
            mock.patch.object(memory, "visible_window_pids", return_value={200, 1900}),
            mock.patch.object(
                memory,
                "read_process",
                side_effect=lambda pid, ppid, name: _FakeInfo(exes.get(pid, "")),
            ),
            mock.patch.object(
                memory, "process_working_set", side_effect=lambda pid: working.get(pid, 0)
            ),
            mock.patch.object(
                memory, "trim_working_set", side_effect=lambda pid=0: self.trimmed.append(pid) or True
            ),
            mock.patch.object(memory, "flush_modified_list", return_value=True),
            mock.patch.object(
                memory,
                "purge_standby_list",
                side_effect=lambda low_priority_only=False: (
                    self.purged.append(low_priority_only) or (purge_ok, "ok" if purge_ok else "需要管理员权限")
                ),
            ),
            mock.patch.object(memory, "available_mb", side_effect=[1000, 1200]),
        ]
        for patch in stack:
            patch.start()
            self.addCleanup(patch.stop)

    def test_skips_windowed_protected_system_and_tiny(self) -> None:
        procs = {
            4: (0, "System"),
            100: (1, "explorer.exe"),
            200: (1, "chrome.exe"),
            300: (1, "svchost.exe"),
            400: (1, "C:\\Windows\\System32\\dwm.exe"),
            500: (1, "WeChat.exe"),
            600: (1, "tiny.exe"),
        }
        working = {100: 900, 200: 800, 300: 700, 400: 600, 500: 500, 600: 5}
        # 200 有可见窗口；100 explorer 在全局排除/保护名单；300 在 Windows 目录
        self._patch(
            procs,
            {k: v * 1048576 for k, v in working.items()},
            exes={300: "C:\\Windows\\System32\\svchost.exe", 400: "C:\\Windows\\System32\\dwm.exe"},
        )
        picked = memory._scan(
            skip_pids=[],
            include_windowed=False,
            min_mb=24,
            exclude_names=["explorer.exe"],
        )
        pids = [pid for _rss, pid, _name in picked]
        self.assertNotIn(100, pids)
        self.assertNotIn(200, pids)
        self.assertNotIn(300, pids)
        self.assertNotIn(400, pids)
        self.assertNotIn(600, pids)
        self.assertEqual(pids, [500])

    def test_self_pid_is_never_trimmed(self) -> None:
        procs = {9001: (1, "honest.exe")}
        working = {9001: 400 * 1048576}
        self._patch(procs, working)
        with mock.patch.object(memory.os, "getpid", return_value=9001):
            self.assertEqual(memory._scan(), [])

    def test_limit_keeps_biggest(self) -> None:
        procs = {pid: (1, f"p{pid}.exe") for pid in (11, 12, 13)}
        working = {11: 100, 12: 300, 13: 200}
        self._patch(procs, {k: v * 1048576 for k, v in working.items()})
        stats = memory.reclaim(limit=2, purge=True)
        self.assertEqual(self.trimmed, [12, 13])
        self.assertEqual(stats["trimmed"], 2)
        self.assertEqual(stats["gain_mb"], 200)

    def test_purge_failure_is_reported_not_fatal(self) -> None:
        procs = {11: (1, "p.exe")}
        self._patch(procs, {11: 100 * 1048576}, purge_ok=False)
        stats = memory.reclaim(purge=True)
        self.assertEqual(stats["trimmed"], 1)
        self.assertFalse(stats["standby_ok"])
        self.assertIn("管理员", stats["standby_msg"])
        self.assertIn("待机缓存未清", memory.describe(stats))

    def test_candidates_reports_mb(self) -> None:
        procs = {11: (1, "p.exe")}
        self._patch(procs, {11: 100 * 1048576})
        self.assertEqual(memory.candidates(), [(11, "p.exe", 100)])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

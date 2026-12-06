"""原生进程枚举与增量缓存的单元测试（真实系统调用，不做 mock）。"""

from __future__ import annotations

import os
import unittest

from chanshiguan import winutil
from chanshiguan.models import ProcessInfo


class NativeEnumerationTest(unittest.TestCase):
    def test_enum_pids_contains_self(self):
        pids = winutil.enum_pids()
        self.assertIn(os.getpid(), pids)
        self.assertGreater(len(pids), 5)

    def test_full_snapshot_describes_self(self):
        rows = {p.pid: p for p in winutil.iter_processes()}
        me = rows[os.getpid()]
        self.assertGreater(me.create_time, 0.0)
        self.assertTrue(me.exe)
        self.assertTrue(me.name.lower().startswith("python"))

    def test_incremental_matches_full_on_first_pass(self):
        cache: dict[int, ProcessInfo] = {}
        incremental = {p.pid for p in winutil.iter_processes(cache)}
        full = {p.pid for p in winutil.iter_processes()}
        # 两次调用之间可能有进程退出，只要求增量结果不凭空多出进程、且覆盖绝大部分
        self.assertTrue(incremental.issubset(full | {p.pid for p in cache.values()}))
        self.assertGreater(len(incremental & full) / max(len(full), 1), 0.9)

    def test_incremental_reuses_cache_without_rereading(self):
        cache: dict[int, ProcessInfo] = {}
        first = {p.pid: p for p in winutil.iter_processes(cache)}
        second = {p.pid: p for p in winutil.iter_processes(cache)}
        # 缓存的同一对象应被原样复用（说明没有整表重建）
        for pid in set(first) & set(second):
            self.assertIs(first[pid], second[pid])

    def test_incremental_drops_dead_pid(self):
        cache: dict[int, ProcessInfo] = {
            999_999: ProcessInfo(pid=999_999, ppid=0, name="ghost.exe", exe="", create_time=1.0)
        }
        rows = {p.pid for p in winutil.iter_processes(cache)}
        self.assertNotIn(999_999, rows)
        self.assertNotIn(999_999, cache)

    def test_verify_detects_pid_reuse(self):
        pid = os.getpid()
        cache: dict[int, ProcessInfo] = {
            pid: ProcessInfo(pid=pid, ppid=0, name="python.exe", exe="", create_time=1.0)
        }
        rows = {p.pid: p for p in winutil.iter_processes(cache, verify={pid})}
        # 缓存里的创建时间是伪造的，verify 必须把它纠正成真实值
        self.assertGreater(rows[pid].create_time, 1.0 + 1.0)

    def test_force_full_rebuilds_cache(self):
        cache: dict[int, ProcessInfo] = {}
        winutil.iter_processes(cache)
        cache[123_456] = ProcessInfo(pid=123_456, ppid=0, name="x.exe", exe="", create_time=1.0)
        winutil.iter_processes(cache, force_full=True)
        self.assertNotIn(123_456, cache)


class NameMatchTest(unittest.TestCase):
    def test_literal_name_matches_case_insensitively(self):
        self.assertTrue(winutil.matches_any_name("SVCHOST.EXE", ["svchost.exe"]))
        self.assertFalse(winutil.matches_any_name("svchostx.exe", ["svchost.exe"]))

    def test_wildcard_still_works(self):
        self.assertTrue(winutil.matches_any_name("hxdaemonprocess.exe", ["hx*"]))
        self.assertFalse(winutil.matches_any_name("happ.exe", ["hx*"]))

    def test_empty_patterns_never_match(self):
        self.assertFalse(winutil.matches_any_name("anything.exe", ["", None]))


if __name__ == "__main__":
    unittest.main()

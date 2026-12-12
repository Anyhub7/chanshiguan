"""配置矩阵验收：设定限制 / 允许放行 / 禁止运行 × 剩余内存 × 手动腾内存。

全部为纯逻辑测试：Job、工作集配额、进程结束都用假对象，不碰真实进程。
"""

from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from chanshiguan.config import AppChildren, Config, ResourceRule
from chanshiguan import ownership
from chanshiguan.resources import ResourceManager, _State


def rule(**kwargs) -> ResourceRule:
    base = dict(app="Demo.exe")
    base.update(kwargs)
    return ResourceRule(**base)


class FakeJob:
    instances: list["FakeJob"] = []

    def __init__(self) -> None:
        self.limits: tuple[int, int] = (0, 0)
        self.assigned: list[int] = []
        self.closed = False
        FakeJob.instances.append(self)

    def apply(self, cpu_rate: int, mem_total_bytes: int) -> tuple[bool, str]:
        self.limits = (cpu_rate, mem_total_bytes)
        return True, ""

    def assign(self, pid: int) -> tuple[bool, int]:
        self.assigned.append(pid)
        return True, 0

    def close(self) -> None:
        self.closed = True


class ConfigMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeJob.instances.clear()

    def _manager(self, rules: list[ResourceRule]):
        cfg = Config.default()
        cfg.resource_rules = rules
        cfg.normalize()
        logs: list[str] = []
        manager = ResourceManager(cfg, lambda event, **kw: logs.append(event))
        self.addCleanup(manager.shutdown)
        return manager, logs

    def _memory(self, percent: float, available_gb: float, total_gb: float = 32.0):
        return SimpleNamespace(
            percent=percent,
            total=int(total_gb * 1024 ** 3),
            available=int(available_gb * 1024 ** 3),
        )

    def _procs(self, pid: int = os.getpid()):
        return {
            pid: SimpleNamespace(
                pid=pid,
                name="Demo.exe",
                exe=r"E:\Demo\Demo.exe",
                ppid=1,
            )
        }

    def _tick(self, manager, vm, now=None):
        with mock.patch("chanshiguan.resources.psutil.virtual_memory", return_value=vm), \
             mock.patch("chanshiguan.resources.JobControl", FakeJob), \
             mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)) as cap, \
             mock.patch("chanshiguan.resources.clear_working_set_limit") as clear:
            manager.tick({}, self._procs(), now=now or time.time())
            return cap, clear

    # ---------------- 允许放行 = 动态管理 ----------------
    def test_relaxable_rule_is_open_under_roomy_memory(self) -> None:
        manager, logs = self._manager([rule(mem_mb=100, relax_ok=True)])
        cap, clear = self._tick(manager, self._memory(40, 18))
        state = manager._states[-os.getpid()]
        self.assertTrue(state.relaxed)
        self.assertIsNone(state.job)
        self.assertEqual(state.ws_quota_mb, 0)
        self.assertFalse(cap.called)

        # 进入紧张：同一状态恢复 100MB 上限
        cap, clear = self._tick(manager, self._memory(90, 1.0), now=time.time() + 1)
        self.assertFalse(state.relaxed)
        self.assertIsNotNone(state.job)
        self.assertEqual(state.job.limits[1], 100 * 1024 * 1024)
        self.assertEqual(state.ws_quota_mb, 100)

    def test_manual_reclaim_effect_relaxes_without_percent_drop(self) -> None:
        """手动腾内存后占用仍 80%，但可用回到 6GB：应自动放开。"""
        manager, logs = self._manager([rule(mem_mb=100, relax_ok=True)])
        self._tick(manager, self._memory(90, 1.0))
        state = manager._states[-os.getpid()]
        self.assertFalse(state.relaxed)
        self.assertIsNotNone(state.job)

        cap, clear = self._tick(manager, self._memory(80, 6.0), now=time.time() + 1)
        self.assertTrue(state.relaxed)
        self.assertIsNone(state.job)
        self.assertEqual(state.ws_quota_mb, 0)
        self.assertTrue(clear.called)

    def test_still_tight_keeps_limit_when_available_stays_low(self) -> None:
        manager, _ = self._manager([rule(mem_mb=100, relax_ok=True)])
        self._tick(manager, self._memory(90, 1.0))
        state = manager._states[-os.getpid()]
        self._tick(manager, self._memory(80, 1.0), now=time.time() + 1)
        self.assertFalse(state.relaxed)
        self.assertIsNotNone(state.job)
        self.assertEqual(state.job.limits[1], 100 * 1024 * 1024)

    def test_percent_drop_relaxes_even_with_low_available(self) -> None:
        """占用降到 74%：即使可用量读数偏低，也按比例口径放开。"""
        manager, _ = self._manager([rule(mem_mb=100, relax_ok=True)])
        self._tick(manager, self._memory(90, 1.0))
        state = manager._states[-os.getpid()]
        self._tick(manager, self._memory(74, 1.0), now=time.time() + 1)
        self.assertTrue(state.relaxed)
        self.assertIsNone(state.job)

    # ---------------- 不允许放行 = 始终压住 ----------------
    def test_non_relaxable_rule_stays_capped_even_when_roomy(self) -> None:
        manager, _ = self._manager([rule(mem_mb=100, relax_ok=False)])
        for vm in (self._memory(40, 18), self._memory(20, 26), self._memory(80, 6)):
            self._tick(manager, vm)
            state = manager._states[-os.getpid()]
            self.assertFalse(state.relaxed)
            self.assertIsNotNone(state.job)
            self.assertEqual(state.job.limits[1], 100 * 1024 * 1024)
            self.assertEqual(state.ws_quota_mb, 100)

    # ---------------- 禁止运行 ----------------
    def test_block_run_terminates_and_never_applies_limits(self) -> None:
        manager, logs = self._manager([rule(mem_mb=100, relax_ok=True, block_run=True)])
        state = _State(
            gid=1,
            name="Demo.exe",
            root_pid=os.getpid(),
            targets=[os.getpid()],
            rule=manager.rules[0],
        )

        proc = mock.MagicMock()
        proc.wait.return_value = 0
        with mock.patch("chanshiguan.resources.psutil.Process", return_value=proc), \
             mock.patch("chanshiguan.resources.JobControl", FakeJob) as job_cls:
            manager._evaluate(state)
        self.assertTrue(proc.terminate.called)
        self.assertIn("resource_blocked", logs)
        self.assertEqual(FakeJob.instances, [], "禁止运行的进程不应再建 Job 或限额")

    def test_block_run_has_cooldown(self) -> None:
        manager, logs = self._manager([rule(block_run=True)])
        state = _State(gid=1, name="Demo.exe", root_pid=os.getpid(),
                       targets=[os.getpid()], rule=manager.rules[0])
        proc = mock.MagicMock()
        with mock.patch("chanshiguan.resources.psutil.Process", return_value=proc):
            manager._evaluate(state)
            manager._evaluate(state)
        self.assertEqual(logs.count("resource_blocked"), 1)
        self.assertEqual(proc.terminate.call_count, 1)

    # ---------------- 组合：CPU + 内存 + 禁止 ----------------
    def test_block_wins_over_cpu_and_memory(self) -> None:
        manager, _ = self._manager(
            [rule(cpu_percent=5, mem_mb=64, relax_ok=False, block_run=True)]
        )
        state = _State(gid=1, name="Demo.exe", root_pid=os.getpid(),
                       targets=[os.getpid()], rule=manager.rules[0])
        proc = mock.MagicMock()
        with mock.patch("chanshiguan.resources.psutil.Process", return_value=proc), \
             mock.patch("chanshiguan.resources.JobControl", FakeJob) as job_cls:
            manager._evaluate(state)
        self.assertEqual(FakeJob.instances, [])
        self.assertIsNone(state.job)

    # ---------------- 1MB 边界 ----------------
    def test_one_mb_rule_uses_valid_working_set_range(self) -> None:
        """min 必须小于 max；1MB 上限不能再被 8MB 最小值顶成非法调用。"""
        from chanshiguan import resources

        pids = []
        with mock.patch("chanshiguan.resources._kernel32") as k32:
            k32.OpenProcess.return_value = 123
            k32.SetProcessWorkingSetSizeEx.return_value = 1
            ok, err = resources.set_working_set_hard_max(4321, 1)
            minimum, maximum = k32.SetProcessWorkingSetSizeEx.call_args.args[1:3]
        self.assertTrue(ok)
        self.assertGreater(minimum, 0)
        self.assertLess(minimum, maximum)
        self.assertEqual(maximum, 1024 * 1024)


    # ---------------- 关联退出：子进程在别的目录 ----------------
    def test_quark_updater_in_separate_directory_is_bound(self) -> None:
        """夸克更新器装在 AppData\\...Updater，不在主程序目录，仍要能被关联。"""
        cfg = Config.default()
        cfg.app_children = [
            AppChildren(
                app="quark_cloud_drive.exe",
                children=["updater.exe"],
                dir=r"D:\Program Files\QuarkCloudDrive",
                child_dir=r"E:\Users\Shark\AppData\Local\QuarkCloudDriveUpdater",
            )
        ]
        rules = cfg.effective_rules()
        self.assertEqual(len(rules), 1)
        rule_obj = rules[0]
        self.assertIn("QuarkCloudDriveUpdater", rule_obj.target_path)

        main = SimpleNamespace(
            name="quark_cloud_drive.exe",
            effective_path=r"D:\Program Files\QuarkCloudDrive\quark_cloud_drive.exe",
            exe=r"D:\Program Files\QuarkCloudDrive\quark_cloud_drive.exe",
        )
        self.assertTrue(
            ownership.rule_matches_main(rule_obj, main.name, main.effective_path)
        )

        updater = SimpleNamespace(
            name="updater.exe",
            effective_path=r"E:\Users\Shark\AppData\Local\QuarkCloudDriveUpdater\QuarkCloudDriveUpdater\1.0.0.11\updater.exe",
            exe=r"E:\Users\Shark\AppData\Local\QuarkCloudDriveUpdater\QuarkCloudDriveUpdater\1.0.0.11\updater.exe",
        )
        self.assertTrue(
            ownership.rule_matches_target(rule_obj, updater, main.effective_path)
        )

        other = SimpleNamespace(
            name="updater.exe",
            effective_path=r"D:\Program Files\QuarkCloudDrive\updater.exe",
            exe=r"D:\Program Files\QuarkCloudDrive\updater.exe",
        )
        self.assertFalse(ownership.rule_matches_target(rule_obj, other, main.effective_path))

    def test_child_dir_defaults_to_main_dir_when_absent(self) -> None:
        """旧配置不带 child_dir 时行为不变：目标路径仍锚在主目录。"""
        cfg = Config.default()
        cfg.app_children = [
            AppChildren(
                app="hexin.exe",
                children=["hexinhelper.exe"],
                dir=r"D:\Program Files\同花顺软件",
            )
        ]
        rule_obj = cfg.effective_rules()[0]
        self.assertEqual(
            rule_obj.target_path,
            r"D:\Program Files\同花顺软件\*",
        )


if __name__ == "__main__":
    unittest.main()

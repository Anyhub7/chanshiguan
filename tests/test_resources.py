"""资源管控的纯逻辑单测：规则匹配、单位换算、配置往返。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from chanshiguan import resource_policy as policy
from chanshiguan.config import Config, ResourceRule, upgrade_config_file


def rule(**kwargs) -> ResourceRule:
    base = dict(app="a.exe")
    base.update(kwargs)
    return ResourceRule(**base)


class RuleMatchTests(unittest.TestCase):
    def test_specific_path_rule_wins_over_loose_same_app(self) -> None:
        """同名两条规则时，钉了路径的那条优先——否则"不允许放开"的规则会被旧规则压住。"""
        loose = rule(app="OfficeClickToRun.exe", mem_mb=1, relax_ok=True)
        pinned = rule(app="OfficeClickToRun.exe", mem_mb=1, relax_ok=False,
                      path=r"C:\Program Files\Common Files\microsoft shared\ClickToRun")
        exe = r"C:\Program Files\Common Files\microsoft shared\ClickToRun\OfficeClickToRun.exe"
        self.assertIs(policy.match_rule([loose, pinned], "OfficeClickToRun.exe", exe), pinned)

    def test_loose_rule_still_matches_outside_path(self) -> None:
        loose = rule(app="updater.exe", mem_mb=1)
        pinned = rule(app="updater.exe", mem_mb=1, path=r"C:\A")
        self.assertIs(policy.match_rule([loose, pinned], "updater.exe", r"C:\B\updater.exe"), loose)

    def test_exact_name(self) -> None:
        rules = [rule(app="hexin.exe", cpu_percent=5)]
        self.assertIs(policy.match_rule(rules, "hexin.exe"), rules[0])

    def test_case_insensitive(self) -> None:
        rules = [rule(app="Hexin.EXE")]
        self.assertIsNotNone(policy.match_rule(rules, "hexin.exe"))

    def test_wildcard(self) -> None:
        rules = [rule(app="chrom*")]
        self.assertIsNotNone(policy.match_rule(rules, "chrome.exe"))
        self.assertIsNone(policy.match_rule(rules, "firefox.exe"))

    def test_first_hit_wins(self) -> None:
        first = rule(app="chrome.exe", cpu_percent=10)
        second = rule(app="chrom*", cpu_percent=50)
        self.assertIs(policy.match_rule([first, second], "chrome.exe"), first)
        self.assertIs(policy.match_rule([second, first], "chrome.exe"), second)

    def test_disabled_skipped(self) -> None:
        rules = [rule(app="a.exe", enabled=False), rule(app="a*", cpu_percent=3)]
        self.assertIs(policy.match_rule(rules, "a.exe"), rules[1])

    def test_empty_app_skipped(self) -> None:
        self.assertIsNone(policy.match_rule([rule(app="")], "a.exe"))

    def test_path_anchor_keeps_rule_on_same_program(self) -> None:
        """同名不同源的进程不能互相串（各家都叫 updater.exe）。"""
        anchored = rule(app="updater.exe", path=r"D:\Program Files\WeType", mem_mb=50)
        rules = [anchored]
        self.assertIs(
            policy.match_rule(rules, "updater.exe", r"D:\Program Files\WeType\updater.exe"),
            anchored,
        )
        self.assertIsNone(
            policy.match_rule(rules, "updater.exe", r"C:\Other\updater.exe")
        )
        self.assertIsNone(policy.match_rule(rules, "updater.exe"))

    def test_path_anchor_accepts_exe_path(self) -> None:
        anchored = rule(app="updater.exe", path=r"D:\Apps\Foo\updater.exe")
        self.assertIs(
            policy.match_rule([anchored], "updater.exe", r"d:\apps\foo\Updater.exe"),
            anchored,
        )
        self.assertIsNone(
            policy.match_rule([anchored], "updater.exe", r"D:\Apps\Foo2\updater.exe")
        )

    def test_path_anchor_skips_to_next_rule(self) -> None:
        wrong_site = rule(app="updater.exe", path=r"C:\Other", mem_mb=1)
        anywhere = rule(app="updater.exe", mem_mb=200)
        matched = policy.match_rule(
            [wrong_site, anywhere], "updater.exe", r"D:\Apps\Foo\updater.exe"
        )
        self.assertIs(matched, anywhere)


class UnitTests(unittest.TestCase):
    def test_cpu_clamp(self) -> None:
        self.assertEqual(policy.clamp_cpu(-5), 0.0)
        self.assertEqual(policy.clamp_cpu(0), 0.0)
        self.assertEqual(policy.clamp_cpu(200), 100.0)
        self.assertEqual(policy.clamp_cpu(5), 5.0)

    def test_cpu_rate(self) -> None:
        self.assertEqual(policy.cpu_rate(0), 0)
        self.assertEqual(policy.cpu_rate(5), 500)
        self.assertEqual(policy.cpu_rate(100), 10000)

    def test_mem_bytes(self) -> None:
        self.assertEqual(policy.mem_bytes(0), 0)
        self.assertEqual(policy.mem_bytes(80), 80 * 1024 * 1024)
        self.assertEqual(policy.mem_bytes(-1), 0)

    def test_limits_disabled(self) -> None:
        self.assertEqual(policy.limits(rule(cpu_percent=5, enabled=False)), (0, 0))
        self.assertEqual(policy.limits(None), (0, 0))

    def test_describe(self) -> None:
        self.assertEqual(policy.describe(None), "仅监测")
        text = policy.describe(rule(cpu_percent=5, mem_mb=800, background=True))
        self.assertIn("CPU≤5%", text)
        self.assertIn("整组内存≤800MB", text)
        self.assertIn("后台优先", text)

    def test_describe_compact_is_cell_sized(self) -> None:
        text = policy.describe_compact(rule(mem_mb=500, background=True))
        self.assertEqual(text, "内存≤500M·后台")
        self.assertNotIn("整组", text)
        self.assertNotIn("已放开全部限制", text)

    def test_duty_timing(self) -> None:
        run, period = policy.duty_timing(rule(duty_run_ms=120, duty_period_ms=400))
        self.assertEqual((run, period), (120, 400))
        run, period = policy.duty_timing(rule(duty_run_ms=9999, duty_period_ms=100))
        self.assertEqual(period, 100)
        self.assertLess(run, period)

    def test_needs_gpu_net(self) -> None:
        self.assertTrue(policy.needs_gpu(rule(gpu_warn_percent=10)))
        self.assertTrue(policy.needs_gpu(rule(duty_when="gpu", gpu_warn_percent=5)))
        self.assertFalse(policy.needs_gpu(rule()))
        self.assertTrue(policy.needs_net(rule(net_warn_conns=80)))
        self.assertFalse(policy.needs_net(rule(duty_when="gpu")))

    def test_over_threshold(self) -> None:
        self.assertFalse(policy.over_threshold(10, 0))
        self.assertFalse(policy.over_threshold(10, 10))
        self.assertTrue(policy.over_threshold(10.1, 10))


class ConfigTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            cfg = Config.default()
            cfg.resource_rules = [
                ResourceRule(app="hexin.exe", cpu_percent=5, mem_mb=800, duty_when="gpu")
            ]
            cfg.resource_sample_seconds = 2.5
            cfg.save(path)
            loaded = Config.load(path)
            self.assertEqual(len(loaded.resource_rules), 1)
            self.assertEqual(loaded.resource_rules[0].app, "hexin.exe")
            self.assertEqual(loaded.resource_rules[0].mem_mb, 800)
            self.assertEqual(loaded.resource_sample_seconds, 2.5)

    def test_normalize_rules(self) -> None:
        cfg = Config.default()
        cfg.resource_rules = [
            ResourceRule(app="a.exe", cpu_percent=500, mem_mb=-3, duty_when="???")
        ]
        cfg.resource_sample_seconds = 0
        cfg.normalize()
        self.assertEqual(cfg.resource_rules[0].cpu_percent, 100.0)
        self.assertEqual(cfg.resource_rules[0].mem_mb, 0)
        self.assertEqual(cfg.resource_rules[0].duty_when, "off")
        self.assertEqual(cfg.resource_sample_seconds, 0.5)

    def test_upgrade_adds_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fp:
                json.dump({"scan_interval_ms": 900, "resource_rules": [
                    {"app": "x.exe", "cpu_percent": 7}
                ]}, fp)
            changed, added = upgrade_config_file(path)
            self.assertTrue(changed)
            self.assertIn("resource_control_enabled", added)
            with open(path, encoding="utf-8") as fp:
                data = json.load(fp)
            self.assertEqual(data["scan_interval_ms"], 900)
            self.assertEqual(data["resource_rules"][0]["cpu_percent"], 7)

    def test_no_rule_means_monitor_only(self) -> None:
        cfg = Config.default()
        self.assertTrue(cfg.resource_control_enabled)
        self.assertEqual(policy.match_rule(cfg.resource_rules, "anything.exe"), None)
        self.assertEqual(policy.describe(None), "仅监测")


class ManagerTests(unittest.TestCase):
    """不碰真实进程，只验证告警去重与"无规则零动作"。"""

    def _manager(self, rules: list[ResourceRule]):
        from chanshiguan.resources import ResourceManager

        cfg = Config.default()
        cfg.resource_rules = rules
        cfg.normalize()
        logs: list[str] = []
        manager = ResourceManager(cfg, lambda event, **kw: logs.append(event))
        self.addCleanup(manager.shutdown)
        return manager, logs

    def test_warn_dedup_and_clear(self) -> None:
        from chanshiguan.resources import _State

        manager, logs = self._manager([rule(app="a.exe", cpu_percent=5)])
        state = _State(gid=1, name="a.exe", root_pid=1, rule=manager.rules[0])
        manager._check(state, "cpu", 9.0, 5.0, "超限")
        manager._check(state, "cpu", 9.5, 5.0, "超限")
        self.assertEqual(logs.count("resource_warn"), 1)
        manager._check(state, "cpu", 1.0, 5.0, "超限")
        self.assertNotIn("cpu", state.warn)

    def test_snapshot_relaxed_constraint_is_short_and_truthful(self) -> None:
        """放行态的快照不能再拿长前缀去喂 26px 表格列。"""
        from chanshiguan.resources import _State

        manager, _logs = self._manager(
            [rule(app="a.exe", mem_mb=500, background=True)]
        )
        state = _State(
            gid=1, name="a.exe", root_pid=99999, targets=[99999],
            rule=manager.rules[0], relaxed=True,
        )
        manager._states[1] = state
        row = manager.snapshot()["rows"][0]
        self.assertTrue(row["constraint"].startswith("放行中"), row["constraint"])
        self.assertIn("内存≤500M", row["constraint"])
        self.assertNotIn("已放开全部限制", row["constraint"])

    def test_unmanaged_group_restores_stale_limits(self) -> None:
        """无规则组也要撤掉上一版遗留的降权/工作集配额，否则删规则后进程仍发蔫。"""
        from types import SimpleNamespace
        from unittest import mock

        manager, logs = self._manager([])
        group = SimpleNamespace(
            gid=10,
            root_name="whatever.exe",
            root_exe="C:\\x\\whatever.exe",
            root_pid=4321,
            members={4321: SimpleNamespace(pid=4321)},
            status="active",
        )
        with mock.patch("chanshiguan.resources.clear_background") as clear_bg, \
             mock.patch("chanshiguan.resources.clear_working_set_limit", return_value=True) as clear_ws:
            manager.on_group(group)
        self.assertTrue(any(call.args[0] == 4321 for call in clear_bg.call_args_list))
        self.assertTrue(any(call.args[0] == 4321 for call in clear_ws.call_args_list))
        self.assertEqual(logs, [])

    def test_no_rule_zero_action(self) -> None:
        from types import SimpleNamespace

        manager, logs = self._manager([])
        group = SimpleNamespace(
            gid=9,
            root_name="whatever.exe",
            root_exe="C:\\x\\whatever.exe",
            root_pid=1234,
            members={1234: SimpleNamespace(pid=1234)},
            status="active",
        )
        manager.on_group(group)
        snapshot = manager.snapshot()
        self.assertEqual(logs, [])
        self.assertEqual(snapshot["controlled"], 0)
        self.assertIsNone(manager._states[9].job)

    def test_solo_process_matched_by_name(self) -> None:
        """未归组的独立进程按进程名命中规则，也要进管控清单。"""
        from types import SimpleNamespace
        from unittest import mock

        class _FakeJob:
            def __init__(self) -> None:
                self.assigned: list[int] = []
                self.closed = False

            def apply(self, cpu_rate: int, mem_total_bytes: int) -> tuple[bool, str]:
                return True, ""

            def assign(self, pid: int) -> tuple[bool, int]:
                self.assigned.append(pid)
                return True, 0

            def close(self) -> None:
                self.closed = True

        manager, logs = self._manager(
            [rule(app="SoloApp.exe", cpu_percent=5, background=False)]
        )
        own = os.getpid()
        procs = {
            own: SimpleNamespace(pid=own, name="SoloApp.exe", exe=r"E:\Some\SoloApp.exe", ppid=1),
            4: SimpleNamespace(pid=4, name="System", exe="", ppid=0),
        }
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob):
            manager.tick({}, procs, now=time.time())
        solo = manager._states.get(-own)
        self.assertIsNotNone(solo)
        self.assertEqual(solo.kind, "proc")
        self.assertIsNotNone(solo.rule)
        self.assertEqual(solo.assigned, {own})
        self.assertEqual(manager.snapshot()["controlled"], 1)
        self.assertIn("resource_applied", logs)
        # 系统关键进程照常列出（跟任务管理器对齐），但只读、不施加任何限制
        self.assertIn(-4, manager._states)
        self.assertTrue(manager._states[-4].protected)
        self.assertIsNone(manager._states[-4].rule)
        self.assertIsNone(manager._states[-4].job)

        # 进程退出后状态与限制一起释放
        manager.tick({}, {}, now=time.time() + 1)
        self.assertNotIn(-own, manager._states)

    def test_system_process_never_gets_rule(self) -> None:
        """系统目录里的进程即便名字撞上规则也绝不施限，只在小字标注只读。"""
        from types import SimpleNamespace

        manager, _ = self._manager([rule(app="svchost.exe", mem_mb=30)])
        procs = {
            -1: SimpleNamespace(pid=4, name="svchost.exe", exe=r"C:\Windows\System32\svchost.exe", ppid=0),
        }
        procs = {4: procs[-1]}
        manager.tick({}, procs, now=time.time())
        state = manager._states.get(-4)
        self.assertIsNotNone(state)
        self.assertTrue(state.system)
        self.assertTrue(state.protected)
        self.assertIsNone(state.rule)
        self.assertIsNone(state.job)

    def test_release_all_drops_limits_but_keeps_nothing_applied(self) -> None:
        """应急解除：已施加的限制全部撤掉，规则对象本层不再挂载。"""
        from types import SimpleNamespace
        from unittest import mock

        class _FakeJob:
            def __init__(self) -> None:
                self.assigned: list[int] = []
                self.closed = False

            def apply(self, cpu_rate: int, mem_total_bytes: int) -> tuple[bool, str]:
                return True, ""

            def assign(self, pid: int) -> tuple[bool, int]:
                self.assigned.append(pid)
                return True, 0

            def close(self) -> None:
                self.closed = True

        manager, _ = self._manager([rule(app="Heavy.exe", mem_mb=50)])
        manager.adaptive = False
        own = os.getpid()
        procs = {own: SimpleNamespace(pid=own, name="Heavy.exe", exe=r"E:\Heavy\Heavy.exe", ppid=1)}
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob):
            manager.tick({}, procs, now=time.time())
        state = manager._states[-own]
        self.assertIsNotNone(state.job)
        released = manager.release_all()
        self.assertEqual(released, 1)
        self.assertIsNone(state.job)
        self.assertIsNone(state.rule)
        self.assertEqual(state.assigned, set())
        self.assertEqual(manager.snapshot()["controlled"], 0)

    def test_memory_adaptive_relaxes_when_roomy_and_tightens_under_pressure(self) -> None:
        """内存充裕时放开内存上限（不留 Job 内存限），紧张时立刻恢复。"""
        from unittest import mock

        from chanshiguan.resources import _State

        class _FakeJob:
            def apply(self, cpu_rate: int, mem_total_bytes: int) -> tuple[bool, str]:
                return True, ""

            def assign(self, pid: int) -> tuple[bool, int]:
                return True, 0

            def close(self) -> None:
                pass

        manager, logs = self._manager([rule(app="a.exe", mem_mb=100)])
        self.assertTrue(manager.adaptive)
        pid = os.getpid()
        state = _State(gid=1, name="a.exe", root_pid=pid, targets=[pid],
                       rule=manager.rules[0], mem_bytes=100 * 1048576,
                       ws_limited={pid}, ws_quota_mb=100)
        manager._states[1] = state
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob), \
             mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)), \
             mock.patch("chanshiguan.resources.clear_working_set_limit") as clear:
            manager._pressure = False
            manager._evaluate(state)
            self.assertTrue(state.relaxed)
            self.assertIsNone(state.job)
            self.assertEqual(state.ws_quota_mb, 0)
            self.assertIn("resource_relax", logs)

            manager._pressure = True
            manager._evaluate(state)
            self.assertFalse(state.relaxed)
            self.assertIn(pid, state.ws_limited)
            self.assertIsNotNone(state.job)
            self.assertIn("resource_tighten", logs)
        self.assertTrue(clear.called)

    def test_rule_can_opt_out_of_relaxing(self):
        """规则关掉「可放开」后，内存充裕也保持压住。"""
        from unittest import mock
        from chanshiguan.resources import _State

        class _FakeJob:
            def __init__(self) -> None:
                self.closed = False
                self.limits = (0, 0)

            def apply(self, cpu_rate, mem_total_bytes):
                self.limits = (cpu_rate, mem_total_bytes)
                return True, ""

            def assign(self, pid):
                return True, 0

            def close(self):
                self.closed = True

        manager, logs = self._manager([rule(app="b.exe", mem_mb=100, relax_ok=False)])
        pid = os.getpid()
        state = _State(gid=1, name="b.exe", root_pid=pid, targets=[pid],
                       rule=manager.rules[0], mem_bytes=100 * 1048576)
        manager._states[1] = state
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob), \
             mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)), \
             mock.patch("chanshiguan.resources.clear_working_set_limit"):
            manager._pressure = False
            manager._evaluate(state)
            self.assertFalse(state.relaxed)
            self.assertGreater(state.ws_quota_mb, 0)
            self.assertIn(pid, state.ws_limited)
        self.assertNotIn("resource_relax", logs)

    def test_pressure_exits_when_absolute_memory_is_plentiful(self) -> None:
        """80% 占用但还剩 6GB：应判宽松，不能卡在 85→75 的回差里一直压着。"""
        from types import SimpleNamespace
        from unittest import mock

        manager, logs = self._manager([rule(app="a.exe", mem_mb=100)])
        manager.adaptive = True
        manager._pressure = True
        vm = SimpleNamespace(
            percent=80.0,
            total=32 * 1024 * 1024 * 1024,
            available=6 * 1024 * 1024 * 1024,
        )
        with mock.patch("chanshiguan.resources.psutil.virtual_memory", return_value=vm):
            manager._update_pressure(time.time())
        self.assertFalse(manager._pressure)
        self.assertIn("memory_state", logs)

        # 占用 88% 时仍应进紧张，哪怕可用量看着不少
        manager._pressure = False
        vm2 = SimpleNamespace(
            percent=88.0,
            total=32 * 1024 * 1024 * 1024,
            available=4 * 1024 * 1024 * 1024,
        )
        with mock.patch("chanshiguan.resources.psutil.virtual_memory", return_value=vm2):
            manager._update_pressure(time.time())
        self.assertTrue(manager._pressure)

    def test_working_set_flags_are_not_swapped(self) -> None:
        """ENABLE=0x4、DISABLE=0x8；写反了限额就从未生效。"""
        from chanshiguan import resources

        self.assertEqual(resources.QUOTA_LIMITS_HARDWS_MAX_ENABLE, 0x4)
        self.assertEqual(resources.QUOTA_LIMITS_HARDWS_MAX_DISABLE, 0x8)
        """改规则后原地重施：旧 Job 关闭、新上限生效、不重建进程组。"""
        from types import SimpleNamespace
        from unittest import mock

        class _FakeJob:
            instances: list["_FakeJob"] = []

            def __init__(self) -> None:
                self.assigned: list[int] = []
                self.closed = False
                self.limits: tuple[int, int] = (0, 0)
                _FakeJob.instances.append(self)

            def apply(self, cpu_rate: int, mem_total_bytes: int) -> tuple[bool, str]:
                self.limits = (cpu_rate, mem_total_bytes)
                return True, ""

            def assign(self, pid: int) -> tuple[bool, int]:
                self.assigned.append(pid)
                return True, 0

            def close(self) -> None:
                self.closed = True

        manager, _logs = self._manager([rule(app="Grp.exe", cpu_percent=5, background=False)])
        group = SimpleNamespace(
            gid=5,
            root_name="Grp.exe",
            root_exe=r"E:\G\Grp.exe",
            root_pid=4321,
            members={4321: SimpleNamespace(pid=4321)},
            status="active",
        )
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob):
            manager.on_group(group)
            first = manager._states[5].job
            self.assertIsNotNone(first)
            fresh = Config.default()
            fresh.memory_adaptive = False
            fresh.resource_rules = [rule(app="Grp.exe", cpu_percent=40, mem_mb=800, background=False)]
            fresh.normalize()
            manager.refresh_rules(fresh)
        state = manager._states[5]
        self.assertIsNotNone(state.job)
        self.assertIsNot(state.job, first)
        self.assertTrue(first.closed)
        self.assertEqual(state.cpu_rate, 4000)
        self.assertEqual(state.mem_bytes, 800 * 1024 * 1024)
        self.assertEqual(state.assigned, {4321})

    def test_refresh_rules_can_disable_control(self) -> None:
        """总开关关掉后，已有状态的上限要被撤销。"""
        from types import SimpleNamespace
        from unittest import mock

        class _FakeJob:
            def __init__(self) -> None:
                self.closed = False

            def apply(self, cpu_rate: int, mem_total_bytes: int) -> tuple[bool, str]:
                return True, ""

            def assign(self, pid: int) -> tuple[bool, int]:
                return True, 0

            def close(self) -> None:
                self.closed = True

        manager, _logs = self._manager([rule(app="Grp.exe", cpu_percent=5)])
        group = SimpleNamespace(
            gid=6,
            root_name="Grp.exe",
            root_exe=r"E:\G\Grp.exe",
            root_pid=5555,
            members={5555: SimpleNamespace(pid=5555)},
            status="active",
        )
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob):
            manager.on_group(group)
            job = manager._states[6].job
            fresh = Config.default()
            fresh.resource_control_enabled = False
            fresh.resource_rules = [rule(app="Grp.exe", cpu_percent=5)]
            fresh.normalize()
            manager.refresh_rules(fresh)
        self.assertTrue(job.closed)
        self.assertIsNone(manager._states[6].job)
        self.assertIsNone(manager._states[6].rule)

    def test_group_member_not_double_counted(self) -> None:
        """组内进程归组管，不会再单独建一条进程级管控。"""
        from types import SimpleNamespace

        manager, _logs = self._manager([rule(app="Grp.exe")])
        own = os.getpid()
        group = SimpleNamespace(
            gid=3,
            root_name="Grp.exe",
            root_exe=r"E:\G\Grp.exe",
            root_pid=own,
            members={own: SimpleNamespace(pid=own)},
            status="active",
        )
        procs = {own: SimpleNamespace(pid=own, name="Grp.exe", exe=r"E:\G\Grp.exe", ppid=1)}
        manager.tick({3: group}, procs, now=time.time())
        self.assertIn(3, manager._states)
        self.assertNotIn(-own, manager._states)


    def test_cluster_split_inside_group(self) -> None:
        """组内同名子进程要单独成簇，否则 WeChatAppEx 这种吃内存的子组无法单独设限。"""
        from types import SimpleNamespace

        manager, _logs = self._manager([])
        own = os.getpid()
        group = SimpleNamespace(
            gid=3,
            root_name="Weixin.exe",
            root_exe=r"D:\Weixin.exe",
            root_pid=own,
            members={own, 2001, 2002},
            status="active",
        )
        procs = {
            own: SimpleNamespace(pid=own, name="Weixin.exe", exe=r"D:\Weixin.exe", ppid=1),
            2001: SimpleNamespace(pid=2001, name="WeChatAppEx.exe", exe=r"E:\x\WeChatAppEx.exe", ppid=own),
            2002: SimpleNamespace(pid=2002, name="WeChatAppEx.exe", exe=r"E:\x\WeChatAppEx.exe", ppid=own),
        }
        manager.tick({3: group}, procs, now=time.time())
        clusters = [s for s in manager._states.values() if s.kind == "cluster"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0].name, "WeChatAppEx.exe")
        self.assertEqual(clusters[0].targets, [2001, 2002])
        kinds = {row["kind"] for row in manager.snapshot()["rows"]}
        self.assertIn("cluster", kinds)
        # 单个同名子进程不值得单列，避免列表膨胀
        procs.pop(2002)
        manager.tick({3: group}, procs, now=time.time())
        clusters = [s for s in manager._states.values() if s.kind == "cluster"]
        self.assertEqual(clusters, [])

    def test_single_child_with_rule_gets_its_own_row(self) -> None:
        """组内只有一个成员，但规则点名了它，必须单列——否则"搜不到、改不了"。"""
        from types import SimpleNamespace

        manager, _logs = self._manager([rule(app="wetype_update.exe")])
        own = os.getpid()
        group = SimpleNamespace(
            gid=4,
            root_name="Weixin.exe",
            root_exe=r"D:\Weixin.exe",
            root_pid=own,
            members={own, 2101},
            status="active",
        )
        procs = {
            own: SimpleNamespace(pid=own, name="Weixin.exe", exe=r"D:\Weixin.exe", ppid=1),
            2101: SimpleNamespace(pid=2101, name="wetype_update.exe",
                                  exe=r"D:\WeType\wetype_update.exe", ppid=own),
        }
        manager.tick({4: group}, procs, now=time.time())
        clusters = [s for s in manager._states.values() if s.kind == "cluster"]
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0].name, "wetype_update.exe")

    def test_memory_over_limit_trims_with_backoff(self) -> None:
        """内存超上限要真的回收工作集（这是唯一能让读数掉下来的手段），且退避不狂刷。"""
        from chanshiguan.resources import _State

        manager, logs = self._manager([rule(app="a.exe", mem_mb=10)])
        state = _State(gid=1, name="a.exe", root_pid=os.getpid(), targets=[os.getpid()])
        state.mem_mb = 200.0
        calls: list[int] = []
        with mock.patch("chanshiguan.resources.trim_working_set", lambda pid: calls.append(pid) or True):
            manager._enforce_memory(state, manager.rules[0])
            first_gap = state.trim_gap
            manager._enforce_memory(state, manager.rules[0])  # 冷却期内不应再回收
        self.assertEqual(len(calls), 1)
        self.assertIn("mem", state.warn)
        self.assertGreater(first_gap, 0)
        self.assertIn("resource_trim", logs)
        # 回到阈值内后清掉告警，退避归零
        state.mem_mb = 5.0
        manager._enforce_memory(state, manager.rules[0])
        self.assertNotIn("mem", state.warn)
        self.assertEqual(state.trim_gap, 0.0)

    def test_trim_working_set_works_on_self(self) -> None:
        if sys.platform != "win32":  # pragma: no cover - 仅 Windows 有该 API
            self.skipTest("仅 Windows")
        from chanshiguan.resources import trim_working_set

        self.assertTrue(trim_working_set(os.getpid()))

    def test_working_set_hard_max_applies_and_clears(self) -> None:
        """设了内存上限，任务管理器那一列（工作集）也得被钉住，撤限要还原。"""
        if sys.platform != "win32":  # pragma: no cover - 仅 Windows 有该 API
            self.skipTest("仅 Windows")
        import ctypes
        from ctypes import wintypes

        from chanshiguan.resources import (
            QUOTA_LIMITS_HARDWS_MAX_ENABLE,
            clear_working_set_limit,
            set_working_set_hard_max,
        )

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessWorkingSetSizeEx.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(wintypes.DWORD),
        ]

        def flags(pid: int) -> int:
            handle = kernel32.OpenProcess(0x0400 | 0x1000, False, pid)
            minimum = ctypes.c_size_t()
            maximum = ctypes.c_size_t()
            value = wintypes.DWORD()
            kernel32.GetProcessWorkingSetSizeEx(
                handle, ctypes.byref(minimum), ctypes.byref(maximum), ctypes.byref(value)
            )
            kernel32.CloseHandle(handle)
            return int(value.value)

        ok, err = set_working_set_hard_max(os.getpid(), 64)
        self.assertTrue(ok, err)
        self.assertEqual(flags(os.getpid()) & QUOTA_LIMITS_HARDWS_MAX_ENABLE, 0x4)
        self.assertTrue(clear_working_set_limit(os.getpid()))
        # 撤限后 MAX 配额必须是 DISABLE(0x8)，不能还挂着 ENABLE
        self.assertEqual(flags(os.getpid()) & 0x4, 0)
        self.assertEqual(flags(os.getpid()) & 0x8, 0x8)
        self.assertTrue(set_working_set_hard_max(999999, 64)[1] != 0)  # 不存在的 PID 必须失败

    def test_delete_rule_clears_ws_and_background(self) -> None:
        """删规则必须把工作集硬上限和后台降级一起撤销，不能只从界面消失。"""
        from types import SimpleNamespace
        from unittest import mock

        from chanshiguan.resources import _State

        manager, _logs = self._manager(
            [rule(app="Leak.exe", mem_mb=50, background=True)]
        )
        pid = 7777
        state = _State(
            gid=1, name="Leak.exe", root_pid=pid, targets=[pid],
            rule=manager.rules[0], ws_limited={pid}, background_pids={pid},
            ws_quota_mb=50,
        )
        manager._states[1] = state
        fresh = Config.default()
        fresh.resource_rules = []
        fresh.normalize()
        with mock.patch("chanshiguan.resources.clear_working_set_limit", return_value=True) as clear_ws, \
             mock.patch("chanshiguan.resources.clear_background") as clear_bg:
            manager.refresh_rules(fresh)
        self.assertIsNone(state.rule)
        self.assertEqual(state.ws_limited, set())
        self.assertEqual(state.background_pids, set())
        self.assertTrue(clear_ws.called)
        self.assertTrue(clear_bg.called)

    def test_relax_restores_stale_background_without_tracking(self) -> None:
        """重启后 background_pids 为空，也要把上一版遗留的降权恢复。

        否则规则明明允许放行，进程还是 BELOW_NORMAL，用户只能杀掉进程重开。
        """
        from unittest import mock

        from chanshiguan.resources import _State

        manager, _logs = self._manager(
            [rule(app="a.exe", mem_mb=100, background=True)]
        )
        pid = 9999
        state = _State(
            gid=1, name="a.exe", root_pid=pid, targets=[pid],
            rule=manager.rules[0], mem_bytes=100 * 1048576,
            relaxed=False, background_pids=set(),
        )
        manager._states[1] = state
        manager._pressure = False
        with mock.patch("chanshiguan.resources.clear_background") as clear_bg, \
             mock.patch("chanshiguan.resources.clear_working_set_limit", return_value=True) as clear_ws:
            manager._apply_limits(state)
        self.assertTrue(state.relaxed)
        self.assertTrue(any(call.args[0] == pid for call in clear_bg.call_args_list))
        self.assertTrue(any(call.args[0] == pid for call in clear_ws.call_args_list))

    def test_relax_self_heals_leaked_working_set_quota(self) -> None:
        """标记已放开但还有进程被工作集上限钉着时，下一轮必须自愈撤掉。"""
        from unittest import mock

        from chanshiguan.resources import _State

        manager, _logs = self._manager([rule(app="a.exe", mem_mb=100)])
        pid = os.getpid()
        state = _State(
            gid=1, name="a.exe", root_pid=pid, targets=[pid],
            rule=manager.rules[0], mem_bytes=100 * 1048576,
            relaxed=True, ws_limited={pid}, ws_quota_mb=100,
        )
        manager._states[1] = state
        manager._pressure = False
        with mock.patch("chanshiguan.resources.clear_working_set_limit", return_value=True) as clear:
            manager._evaluate(state)
        self.assertTrue(clear.called)
        self.assertEqual(state.ws_limited, set())

    def test_turning_off_relax_reapplies_memory_limit(self) -> None:
        """规则从允许放开改成始终压住，旧的 relaxed 标记不能把内存上限吞掉。"""
        from unittest import mock

        from chanshiguan.resources import _State

        class _FakeJob:
            def __init__(self):
                self.limits = (0, 0)

            def apply(self, cpu_rate, mem_total_bytes):
                self.limits = (cpu_rate, mem_total_bytes)
                return True, ""

            def assign(self, pid):
                return True, 0

            def close(self):
                pass

        manager, _logs = self._manager([rule(app="a.exe", mem_mb=100, relax_ok=False)])
        pid = os.getpid()
        state = _State(
            gid=1, name="a.exe", root_pid=pid, targets=[pid],
            rule=manager.rules[0], mem_bytes=100 * 1048576, relaxed=True,
        )
        manager._states[1] = state
        with mock.patch("chanshiguan.resources.JobControl", _FakeJob), \
             mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)):
            manager._apply_limits(state)
        self.assertFalse(state.relaxed)
        self.assertIsNotNone(state.job)
        self.assertGreater(state.job.limits[1], 0)

    def test_assign_error87_on_dead_pid_is_not_job_conflict(self) -> None:
        """PID 已失效时 OpenProcess 返回 87——不能报成"加入作业失败"，也不能设上限。"""
        from chanshiguan.resources import _State, JobControl

        class FakeJob(JobControl):
            def __init__(self) -> None:  # 不真的建 Job
                self.handle = None

            def assign(self, pid: int) -> tuple[bool, int]:
                return (False, 87)

        manager, logs = self._manager([rule(app="gone.exe", mem_mb=10)])
        state = _State(gid=9, name="gone.exe", root_pid=os.getpid(), mem_bytes=10 * 1048576)
        state.job = FakeJob()
        keys: list[str] = []
        real_deny = manager._deny

        def spy(state_, key, detail):
            keys.append(key)
            real_deny(state_, key, detail)

        manager._deny = spy  # type: ignore[assignment]
        with mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)):
            manager._assign(state, 999999)
        self.assertIn("gone", keys)
        self.assertFalse([k for k in keys if k.startswith("assign:")])
        self.assertFalse(state.assigned)
        self.assertFalse(state.ws_limited)

    def test_unassignable_process_falls_back_to_working_set_cap(self) -> None:
        """进不了 Job（比如已被父进程放进别的作业）时，必须退到工作集硬上限 + 降权。"""
        from chanshiguan.resources import _State

        manager, _ = self._manager([rule(app="busy.exe", mem_mb=10)])
        state = _State(
            gid=3, name="busy.exe", root_pid=os.getpid(),
            mem_bytes=10 * 1048576, targets=[os.getpid()],
        )
        state.assigned.add(os.getpid())  # 假装已在 Job，避免真的去 Assign
        with mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)) as ws:
            manager._assign(state, os.getpid())
            manager._rebalance_ws(state)
        ws.assert_called_once()
        self.assertIn(os.getpid(), state.ws_limited)

    def test_group_budget_is_split_across_members(self) -> None:
        """整组 200MB / 10 个进程，必须摊成每个 20MB，而不是每个都给 200MB。"""
        from chanshiguan.resources import _State

        manager, logs = self._manager([rule(app="a.exe", mem_mb=200)])
        pids = [1000 + i for i in range(10)]
        state = _State(gid=5, name="a.exe", root_pid=1000,
                       mem_bytes=200 * 1048576, targets=pids)
        with mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)) as ws:
            manager._rebalance_ws(state, force=True)
        self.assertEqual(state.ws_quota_mb, 20)
        self.assertEqual(ws.call_count, 10)
        self.assertEqual(len(state.ws_limited), 10)
        self.assertIn("resource_quota", logs)
        # 成员增加后预算要重算：200 / 11 -> 18
        state.targets.append(1010)
        with mock.patch("chanshiguan.resources.set_working_set_hard_max", return_value=(True, 0)):
            manager._rebalance_ws(state)
        self.assertEqual(state.ws_quota_mb, 18)

    def test_requota_from_old_group_is_cleared(self) -> None:
        """进程换组时必须先撤掉旧组的硬配额，否则两条规则打架。"""
        from chanshiguan.resources import _State

        manager, _ = self._manager([rule(app="a.exe", mem_mb=100)])
        pid = 1000
        state = _State(gid=6, name="a.exe", root_pid=pid,
                       mem_bytes=100 * 1048576, targets=[pid], ws_limited={pid})
        manager._states[6] = state
        with mock.patch("chanshiguan.resources.clear_working_set_limit") as clear:
            manager.on_member_left(6, pid)
        clear.assert_called_once_with(pid)
        self.assertNotIn(pid, state.ws_limited)


class MetricsTests(unittest.TestCase):
    """内存口径：必须取专用工作集，否则比任务管理器大出一截（看起来像读数错）。"""

    def test_sample_private_not_greater_than_working_set(self) -> None:
        if sys.platform != "win32":  # pragma: no cover - 仅 Windows 有该口径
            self.skipTest("仅 Windows")
        import time

        import psutil

        from chanshiguan.resources import Metrics

        pid = os.getpid()
        sample = Metrics().sample([pid], time.time()).get(pid)
        self.assertIsNotNone(sample)
        ours = float(sample["rss_mb"])
        total = psutil.Process(pid).memory_info().rss / 1024 / 1024
        self.assertGreater(ours, 0.0)
        self.assertLessEqual(ours, total + 1.0)


if __name__ == "__main__":
    unittest.main()

"""配置与日志存储单元测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from chanshiguan.config import AppChildren, AppExclusion, Config, ManualRule
from chanshiguan.models import ProcessInfo
from chanshiguan.store import EventStore


def _proc(path: str) -> ProcessInfo:
    return ProcessInfo(pid=1, ppid=0, name=path.rsplit("\\", 1)[-1], exe=path, create_time=0.0)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_file_created(self):
        cfg = Config.load(self.path)
        self.assertTrue(os.path.exists(self.path))
        self.assertTrue(cfg.require_admin)
        self.assertTrue(cfg.adopt_existing_on_start)  # 默认接管启动前已在运行的应用
        self.assertTrue(cfg.only_interactive_apps)
        self.assertEqual(len(cfg.app_children), 2)
        self.assertTrue(all(rule.enabled for rule in cfg.app_children))
        self.assertEqual(cfg.manual_rules, [])

    def test_default_rules_separate_two_installations(self):
        """两个同名守护进程必须按主目录区分，不能互相误杀。"""
        from chanshiguan import ownership

        rules = {rule.id: rule for rule in Config.default().effective_rules()}
        yuanhang = rules["children-1-hxdaemonprocess.exe"]
        hexin = rules["children-2-hxdaemonprocess.exe"]
        c_root = r"C:\同花顺远航版\bin\happ.exe"
        c_target = r"C:\同花顺远航版\bin\hxdaemonprocess\hxdaemonprocess.exe"
        d_root = r"D:\Program Files\同花顺软件\同花顺\同花顺\hexin.exe"
        d_target = r"D:\Program Files\同花顺软件\同花顺\同花顺\hxdaemonprocess\hxdaemonprocess.exe"

        self.assertTrue(ownership.rule_matches_main(yuanhang, "happ.exe", c_root))
        self.assertTrue(ownership.rule_matches_target(yuanhang, _proc(c_target)))
        self.assertFalse(ownership.rule_matches_main(yuanhang, "hexin.exe", d_root))
        self.assertFalse(ownership.rule_matches_target(yuanhang, _proc(d_target)))

        self.assertTrue(ownership.rule_matches_main(hexin, "hexin.exe", d_root))
        self.assertTrue(ownership.rule_matches_target(hexin, _proc(d_target)))
        self.assertFalse(ownership.rule_matches_main(hexin, "happ.exe", c_root))
        self.assertFalse(ownership.rule_matches_target(hexin, _proc(c_target)))

    def test_round_trip(self):
        cfg = Config()
        cfg.cleanup_delay_seconds = 3.5
        cfg.scan_interval_ms = 900
        cfg.scope_paths = [r"E:\Apps"]
        cfg.manual_rules = [
            ManualRule(
                id="r1",
                main_name="a.exe",
                target_name="b.exe",
                enabled=True,
                note="测试",
            )
        ]
        cfg.app_exclusions = [AppExclusion(app="a.exe", process="c.exe")]
        cfg.save(self.path)

        loaded = Config.load(self.path)
        self.assertAlmostEqual(loaded.cleanup_delay_seconds, 3.5)
        self.assertEqual(loaded.scan_interval_ms, 900)
        self.assertEqual(loaded.scope_paths, [r"E:\Apps"])
        self.assertEqual(loaded.manual_rules[0].target_name, "b.exe")
        self.assertEqual(loaded.app_exclusions[0].process, "c.exe")

    def test_unknown_and_bad_values_ignored(self):
        with open(self.path, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "unknown_key": 1,
                    "scan_interval_ms": "not-a-number",
                    "cleanup_delay_seconds": "2.5",
                    "require_admin": False,
                },
                fp,
            )
        cfg = Config.load(self.path)
        self.assertEqual(cfg.scan_interval_ms, Config.default().scan_interval_ms)
        self.assertAlmostEqual(cfg.cleanup_delay_seconds, 2.5)
        self.assertFalse(cfg.require_admin)

    def test_invalid_json_raises(self):
        with open(self.path, "w", encoding="utf-8") as fp:
            fp.write("{not json")
        with self.assertRaises(json.JSONDecodeError):
            Config.load(self.path)

    def test_app_children_round_trip(self):
        """最简写法：只写应用名和子进程名，能存能读。"""
        cfg = Config()
        cfg.app_children = [
            AppChildren(app="hexin.exe", children=["hexinhelper.exe", "updater.exe"])
        ]
        cfg.save(self.path)

        loaded = Config.load(self.path)
        self.assertEqual(loaded.app_children[0].app, "hexin.exe")
        self.assertEqual(loaded.app_children[0].children, ["hexinhelper.exe", "updater.exe"])
        self.assertEqual(loaded.app_children[0].dir, "")

    def test_app_children_expands_to_rules(self):
        """一条 app_children 展开成多条规则；填主目录即可覆盖其下所有层级。"""
        from chanshiguan import ownership

        cfg = Config()
        cfg.app_children = [
            AppChildren(
                app="hexin.exe",
                children=["hexinhelper.exe", "updater.exe"],
                dir=r"D:\Program Files\同花顺软件",
            )
        ]
        rules = {r.target_name: r for r in cfg.effective_rules()}
        self.assertEqual(set(rules), {"hexinhelper.exe", "updater.exe"})

        rule = rules["hexinhelper.exe"]
        self.assertEqual(rule.main_name, "hexin.exe")
        self.assertEqual(rule.main_path, r"D:\Program Files\同花顺软件\*")

        root = r"D:\Program Files\同花顺软件\同花顺\同花顺\hexin.exe"
        # 主目录下三四级子目录里的进程也算
        target = _proc(r"D:\Program Files\同花顺软件\同花顺\同花顺\bin\hexinhelper.exe")
        other = _proc(r"C:\同花顺远航版\bin\hexinhelper.exe")
        self.assertTrue(ownership.rule_matches_main(rule, "hexin.exe", root))
        self.assertTrue(ownership.rule_matches_target(rule, target))
        self.assertFalse(ownership.rule_matches_target(rule, other))

    def test_app_children_dir_accepts_exe_path(self):
        """dir 直接填主程序 exe 路径也能用，自动取所在目录。"""
        cfg = Config()
        cfg.app_children = [
            AppChildren(
                app="hexin.exe",
                children=["hexinhelper.exe"],
                dir=r"D:\Program Files\同花顺软件\同花顺\同花顺\hexin.exe",
            )
        ]
        rule = cfg.effective_rules()[0]
        self.assertEqual(
            rule.main_path, r"D:\Program Files\同花顺软件\同花顺\同花顺\*"
        )

    def test_app_children_without_dir_matches_by_name(self):
        from chanshiguan import ownership

        cfg = Config()
        cfg.app_children = [AppChildren(app="foo.exe", children=["bar.exe"])]
        rule = cfg.effective_rules()[0]
        self.assertEqual(rule.main_path, "")
        self.assertTrue(
            ownership.rule_matches_main(rule, "foo.exe", r"C:\Anywhere\foo.exe")
        )
        self.assertTrue(ownership.rule_matches_target(rule, _proc(r"D:\Else\bar.exe")))

    def test_app_children_without_dir_requires_same_install_root(self):
        """不填目录时，靠"与主程序同一安装根"区分两套同款软件。"""
        from chanshiguan import ownership

        cfg = Config()
        cfg.app_children = [AppChildren(app="hexin.exe", children=["hexinhelper.exe"])]
        rule = cfg.effective_rules()[0]

        c_root = r"C:\同花顺远航版\bin\hexin.exe"
        c_target = _proc(r"C:\同花顺远航版\bin\x\hexinhelper.exe")
        d_target = _proc(r"D:\Program Files\同花顺软件\同花顺\hexinhelper.exe")
        self.assertTrue(ownership.rule_matches_target(rule, c_target, c_root))
        self.assertFalse(ownership.rule_matches_target(rule, d_target, c_root))

        d_root = r"D:\Program Files\同花顺软件\同花顺\同花顺\hexin.exe"
        self.assertTrue(ownership.rule_matches_target(rule, d_target, d_root))
        self.assertFalse(ownership.rule_matches_target(rule, c_target, d_root))

    def test_install_root_refuses_container_dirs(self):
        """exe 直接躺在 Program Files 下时无法判定安装根，退回按名匹配。"""
        from chanshiguan import ownership

        self.assertEqual(ownership.install_root(r"C:\Program Files\hexin.exe"), "")
        self.assertEqual(
            ownership.install_root(r"C:\同花顺远航版\bin\hexin.exe"),
            r"c:\同花顺远航版",
        )
        self.assertEqual(
            ownership.install_root(
                r"D:\Program Files\同花顺软件\同花顺\同花顺\hexin.exe"
            ),
            r"d:\program files\同花顺软件\同花顺",
        )

    def test_disabled_or_empty_app_children_is_ignored(self):
        cfg = Config()
        cfg.app_children = [
            AppChildren(app="a.exe", children=["b.exe"], enabled=False),
            AppChildren(app="", children=["c.exe"]),
            AppChildren(app="d.exe", children=[]),
        ]
        self.assertEqual(cfg.effective_rules(), [])

    def test_upgrade_config_keeps_user_values(self):
        """升级只补新增字段：用户改过的值、列表规则、未知键都保留。"""
        from chanshiguan.config import upgrade_config_file

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            user = {
                "scan_interval_ms": 5000,
                "idle_trim_seconds": 30,
                "app_children": [],
                "my_custom_key": {"keep": True},
            }
            with open(path, "w", encoding="utf-8") as fp:
                json.dump(user, fp, ensure_ascii=False)

            changed, added = upgrade_config_file(path)
            self.assertTrue(changed)
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)

            self.assertEqual(data["scan_interval_ms"], 5000)
            self.assertEqual(data["idle_trim_seconds"], 30)
            self.assertEqual(data["app_children"], [])
            self.assertEqual(data["my_custom_key"], {"keep": True})
            self.assertIn("max_log_mb", data)
            self.assertIn("max_log_mb", added)

    def test_upgrade_config_is_quiet_when_up_to_date(self):
        """配置已是最新时不做无意义的重写。"""
        from chanshiguan.config import upgrade_config_file

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            Config.default().save(path)
            changed, added = upgrade_config_file(path)
            self.assertFalse(changed)
            self.assertEqual(added, [])

    def test_upgrade_config_backs_up_broken_file(self):
        """损坏的配置先备份再重建，用户至少还能手工找回。"""
        from chanshiguan.config import upgrade_config_file

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fp:
                fp.write("{ this is not json")

            changed, _ = upgrade_config_file(path)
            self.assertTrue(changed)
            broken = [n for n in os.listdir(tmp) if ".broken-" in n]
            self.assertEqual(len(broken), 1)
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            self.assertIn("require_admin", data)

    def test_save_keeps_previous_copy_and_rescue_rules(self):
        """保存时留 .bak；规则被清空后能从中恢复，且不碰其它配置项。"""
        from chanshiguan.config import Config, ResourceRule

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            cfg = Config.default()
            cfg.resource_rules = [
                ResourceRule(app="wechat.exe", mem_mb=100, background=True),
            ]
            cfg.save(path)
            # 第二次保存：旧文件（含规则）应留下 .bak
            cfg2 = Config.load(path)
            cfg2.resource_rules = []
            cfg2.save(path)

            rescued = Config.rescue_resource_rules(path)
            self.assertEqual([r.app for r in rescued], ["wechat.exe"])
            self.assertEqual(rescued[0].mem_mb, 100)
            self.assertTrue(rescued[0].background)

            # 现有配置里的其它值不受影响
            current = Config.load(path)
            self.assertEqual(current.resource_rules, [])
            self.assertEqual(current.scan_interval_ms, cfg.scan_interval_ms)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "events.db")
        self.store = EventStore(self.db, retention_days=30)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_log_and_query(self):
        self.store.log("group_created", gid=1, pid=100, name="a.exe", basis="root")
        self.store.log("cleanup_result", gid=1, pid=101, name="b.exe", result="terminated")
        rows = self.store.recent(10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["event"], "cleanup_result")
        self.assertIn("time_text", rows[0])
        self.assertEqual(self.store.count(), 2)

    def test_export_csv(self):
        self.store.log("agent_start", result="degraded")
        out = os.path.join(self.tmp.name, "out.csv")
        path = self.store.export_csv(out)
        self.assertTrue(os.path.exists(path))
        with open(path, "r", encoding="utf-8-sig") as fp:
            text = fp.read()
        self.assertIn("agent_start", text)
        self.assertIn("time_text", text.splitlines()[0])

    def test_purge_old(self):
        self.store.log("old_event")
        import time as _time

        with self.store._lock:  # noqa: SLF001 - 测试直接构造过期数据
            self.store._conn.execute("UPDATE events SET ts = ?", (_time.time() - 90 * 86400,))
            self.store._conn.commit()
        removed = self.store.purge_old()
        self.assertEqual(removed, 1)
        self.assertEqual(self.store.count(), 0)

    def test_maintain_shrinks_when_over_limit(self):
        """超过体积上限时按最旧优先删除并回收磁盘，最近的记录保留。"""
        store = EventStore(self.db, retention_days=30, max_bytes=64 * 1024)
        try:
            for index in range(600):
                store.log("scan_tick", detail=f"第 {index} 轮，占位内容" + "x" * 40)
            before_rows = store.count()
            before_bytes = store._db_bytes()  # noqa: SLF001 - 直接核对体积
            self.assertGreater(before_bytes, 64 * 1024)

            removed, vacuumed = store.maintain(force=True)
            self.assertGreater(removed, 0)
            self.assertTrue(vacuumed)
            self.assertLess(store.count(), before_rows)
            self.assertLess(store._db_bytes(), before_bytes)  # noqa: SLF001
            # 最新的记录必须还在
            newest = store.recent(limit=1)
            self.assertTrue(newest[0]["detail"].startswith("第 599"))
        finally:
            store.close()

    def test_maintain_is_throttled(self):
        """非强制模式下每小时最多整理一次。"""
        store = EventStore(self.db, retention_days=30, max_bytes=0)
        try:
            store.maintain(force=True)
            removed, vacuumed = store.maintain()
            self.assertEqual((removed, vacuumed), (0, False))
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
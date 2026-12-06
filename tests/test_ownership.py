"""归属判定规则单元测试。"""

from __future__ import annotations

import unittest

from chanshiguan import ownership
from chanshiguan.config import AppExclusion, Config, ManualRule
from chanshiguan.models import ProcessInfo


def make(
    pid: int,
    name: str,
    path: str,
    ppid: int = 1,
    create_time: float = 100.0,
    cmdline: tuple[str, ...] | None = None,
) -> ProcessInfo:
    return ProcessInfo(
        pid=pid,
        ppid=ppid,
        name=name,
        exe=path,
        create_time=create_time,
        cmdline=cmdline if cmdline is not None else (path,),
    )


class DirOriginTest(unittest.TestCase):
    def test_same_folder_matches(self):
        info = make(10, "child.exe", r"E:\Apps\Foo\child.exe")
        matched, depth = ownership.dir_origin_match(info, r"E:\Apps\Foo", 3)
        self.assertTrue(matched)
        self.assertEqual(depth, 0)

    def test_sub_folder_matches(self):
        info = make(10, "child.exe", r"E:\Apps\Foo\bin\x64\child.exe")
        matched, depth = ownership.dir_origin_match(info, r"E:\Apps\Foo", 3)
        self.assertTrue(matched)
        self.assertEqual(depth, 2)

    def test_too_deep_rejected(self):
        info = make(10, "child.exe", r"E:\Apps\Foo\a\b\c\d\child.exe")
        matched, _ = ownership.dir_origin_match(info, r"E:\Apps\Foo", 3)
        self.assertFalse(matched)

    def test_other_tree_rejected(self):
        info = make(10, "child.exe", r"E:\Other\Foo\child.exe")
        matched, _ = ownership.dir_origin_match(info, r"E:\Apps\Foo", 3)
        self.assertFalse(matched)

    def test_drive_root_rejected(self):
        usable, reason = ownership.root_dir_usable("E:\\")
        self.assertFalse(usable)
        self.assertEqual(reason, "drive_root")

    def test_prefix_sibling_not_confused(self):
        # E:\Apps\FooBar 不应被判定为 E:\Apps\Foo 的子目录
        info = make(10, "child.exe", r"E:\Apps\FooBar\child.exe")
        matched, _ = ownership.dir_origin_match(info, r"E:\Apps\Foo", 3)
        self.assertFalse(matched)

    def test_script_entry_used_instead_of_interpreter(self):
        info = make(
            10,
            "python.exe",
            r"D:\Python\python.exe",
            cmdline=(r"D:\Python\python.exe", r"E:\Apps\Foo\main.py"),
        )
        self.assertEqual(info.app_dir.lower(), r"e:\apps\foo")
        matched, depth = ownership.dir_origin_match(info, r"E:\Apps\Foo", 3)
        self.assertTrue(matched)
        self.assertEqual(depth, 0)


class ExclusionTest(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()

    def test_protected_process(self):
        info = make(10, "lsass.exe", r"C:\Windows\System32\lsass.exe")
        excluded, reason = ownership.is_excluded(info, self.cfg, 999, 1.0)
        self.assertTrue(excluded)
        self.assertEqual(reason, "protected")

    def test_global_exclusion_wildcard(self):
        self.cfg.global_exclusions = ["*steam*"]
        info = make(10, "steamwebhelper.exe", r"E:\Steam\steamwebhelper.exe")
        excluded, reason = ownership.is_excluded(info, self.cfg, 999, 1.0)
        self.assertTrue(excluded)
        self.assertEqual(reason, "global_exclusion")

    def test_self_excluded(self):
        info = make(1234, "python.exe", r"D:\Python\python.exe", create_time=50.0)
        excluded, reason = ownership.is_excluded(info, self.cfg, 1234, 50.0)
        self.assertTrue(excluded)
        self.assertEqual(reason, "self")

    def test_self_pid_reused_not_excluded(self):
        info = make(1234, "python.exe", r"D:\Python\python.exe", create_time=90.0)
        excluded, _ = ownership.is_excluded(info, self.cfg, 1234, 50.0)
        self.assertFalse(excluded)


class RootEligibilityTest(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.cfg.scope_paths = [r"E:\Apps"]

    def test_launcher_not_root(self):
        info = make(10, "cmd.exe", r"C:\Windows\System32\cmd.exe")
        ok, reason = ownership.should_be_root(info, self.cfg, 999, 1.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "launcher")

    def test_windows_dir_not_root(self):
        info = make(10, "notepad.exe", r"C:\Windows\System32\notepad.exe")
        ok, reason = ownership.should_be_root(info, self.cfg, 999, 1.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "windows_dir")

    def test_normal_app_is_root(self):
        info = make(10, "foo.exe", r"E:\Apps\Foo\foo.exe")
        ok, reason = ownership.should_be_root(info, self.cfg, 999, 1.0)
        self.assertTrue(ok, reason)

    def test_out_of_scope_not_root(self):
        info = make(10, "bar.exe", r"F:\Other\bar.exe")
        ok, reason = ownership.should_be_root(info, self.cfg, 999, 1.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "out_of_scope")


class RuleTest(unittest.TestCase):
    def test_target_name_match(self):
        rule = ManualRule(id="r1", target_name="hxdaemonprocess.exe")
        info = make(10, "hxdaemonprocess.exe", r"E:\THS\bin\hxdaemonprocess.exe")
        self.assertTrue(ownership.rule_matches_target(rule, info))

    def test_target_requires_all_filled_fields(self):
        rule = ManualRule(id="r1", target_name="hxdaemonprocess.exe", target_path=r"E:\Other\*")
        info = make(10, "hxdaemonprocess.exe", r"E:\THS\bin\hxdaemonprocess.exe")
        self.assertFalse(ownership.rule_matches_target(rule, info))

    def test_main_match_by_path(self):
        rule = ManualRule(id="r1", main_path=r"E:\THS\*\hxstock.exe")
        self.assertTrue(ownership.rule_matches_main(rule, "hxstock.exe", r"E:\THS\bin\hxstock.exe"))

    def test_empty_rule_never_matches(self):
        rule = ManualRule(id="r1")
        info = make(10, "foo.exe", r"E:\Apps\Foo\foo.exe")
        self.assertFalse(ownership.rule_matches_target(rule, info))
        self.assertFalse(ownership.rule_matches_main(rule, "foo.exe", r"E:\Apps\Foo\foo.exe"))


class AppExclusionTest(unittest.TestCase):
    def test_match_by_app_and_process(self):
        exclusion = AppExclusion(app="foo.exe", process="updater.exe")
        member = make(11, "updater.exe", r"E:\Apps\Foo\updater.exe")
        self.assertTrue(
            ownership.app_exclusion_match(exclusion, "foo.exe", r"E:\Apps\Foo\foo.exe", member)
        )

    def test_not_match_other_app(self):
        exclusion = AppExclusion(app="foo.exe", process="updater.exe")
        member = make(11, "updater.exe", r"E:\Apps\Bar\updater.exe")
        self.assertFalse(
            ownership.app_exclusion_match(exclusion, "bar.exe", r"E:\Apps\Bar\bar.exe", member)
        )


class CompanionServiceRulesTest(unittest.TestCase):
    """伴生服务两道闸的纯函数规则。"""

    # ---------------------------------------------------------- 闸 1：护栏

    def test_manual_service_in_app_dir_passes(self):
        ok, reason = ownership.service_guard(
            "FooSvc", r'"E:\Apps\Foo\svc\foo.exe" /run', "manual", []
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_auto_start_is_rejected(self):
        ok, reason = ownership.service_guard("FooSvc", r"E:\Apps\Foo\foo.exe", "auto", [])
        self.assertFalse(ok)
        self.assertEqual(reason, "not_manual")

    def test_unknown_start_type_is_rejected(self):
        ok, _ = ownership.service_guard("FooSvc", r"E:\Apps\Foo\foo.exe", "", [])
        self.assertFalse(ok)

    def test_system_dir_is_rejected(self):
        ok, reason = ownership.service_guard(
            "FooSvc", r"C:\Windows\System32\svchost.exe -k netsvcs", "manual", []
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "system_dir")

    def test_defender_dir_is_rejected(self):
        ok, reason = ownership.service_guard(
            "FooSvc",
            r"C:\ProgramData\Microsoft\Windows Defender\Platform\x\MsMpEng.exe",
            "manual",
            [],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "system_dir")

    def test_protected_keyword_is_case_insensitive(self):
        # 真实服务名是大小写混杂的 WinDefend，护栏必须能拦住
        ok, reason = ownership.service_guard(
            "WinDefend", r"E:\Apps\Foo\MsMpEng.exe", "manual", []
        )
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("protected:"))

    def test_user_exclusion_wins(self):
        ok, reason = ownership.service_guard(
            "FooSvc", r"E:\Apps\Foo\foo.exe", "manual", ["FooSvc"]
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "user_excluded")

    def test_user_exclusion_supports_glob(self):
        ok, _ = ownership.service_guard(
            "FooSvc2", r"E:\Apps\Foo\foo.exe", "manual", ["Foo*"]
        )
        self.assertFalse(ok)

    # ---------------------------------------------------------- 闸 2：分级

    def test_same_root_is_strongest(self):
        tier = ownership.service_bind_tier(
            r'"E:\Apps\Foo\svc\foo.exe"',
            "FooSvc",
            r"E:\Apps\Foo\fake_app.exe",
            r"E:\Apps\Foo",
            200.0,
            100.0,
            10.0,
        )
        self.assertEqual(tier, "same_root")

    def test_same_vendor_matches_across_roots(self):
        # 坚果云这类：服务在 ProgramData 下，主程序在 Program Files 下
        tier = ownership.service_bind_tier(
            r'"C:\ProgramData\Nutstore\bin\NutstoreSvc.exe"',
            "NutstoreService",
            r"C:\Program Files\Nutstore\Nutstore.exe",
            r"C:\Program Files\Nutstore",
            500.0,
            100.0,
            10.0,
        )
        self.assertEqual(tier, "same_vendor")

    def test_window_only_binds_within_window(self):
        args = (
            r'"E:\Thirdparty\foo.exe"',
            "FooSvc",
            r"E:\Apps\Foo\fake_app.exe",
            r"E:\Apps\Foo",
        )
        self.assertEqual(ownership.service_bind_tier(*args, 105.0, 100.0, 10.0), "window")
        self.assertEqual(ownership.service_bind_tier(*args, 130.0, 100.0, 10.0), "")

    def test_same_name_service_file_still_binds_by_root(self):
        tier = ownership.service_bind_tier(
            r'"E:\Apps\Everything\Everything.exe" -svc',
            "Everything",
            r"E:\Apps\Everything\Everything.exe",
            r"E:\Apps\Everything",
            500.0,
            100.0,
            10.0,
        )
        self.assertEqual(tier, "same_root")

    def test_unrelated_service_out_of_window_does_not_bind(self):
        tier = ownership.service_bind_tier(
            r'"E:\Other\foo.exe"',
            "FooSvc",
            r"E:\Apps\Foo\fake_app.exe",
            r"E:\Apps\Foo",
            500.0,
            100.0,
            10.0,
        )
        self.assertEqual(tier, "")


if __name__ == "__main__":
    unittest.main()
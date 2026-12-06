"""工作日志翻译（humanize）单元测试。"""

from __future__ import annotations

import unittest

from chanshiguan.humanize import LEVELS, LogTranslator


class LogTranslatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tr = LogTranslator()

    def test_group_created_then_member_uses_app_name(self):
        text, level = self.tr.translate(
            {"event": "group_created", "gid": 3, "pid": 100, "name": "demo.exe"}
        )
        self.assertIn("demo.exe", text)
        self.assertEqual(level, "good")

        text, _ = self.tr.translate(
            {"event": "member_joined", "gid": 3, "name": "helper.exe", "basis": "dir"}
        )
        self.assertIn("demo.exe", text)
        self.assertIn("helper.exe", text)
        self.assertIn("同目录", text)

    def test_cleanup_result_levels(self):
        cases = {
            "graceful": "good",
            "killed": "warn",
            "access_denied": "error",
            "pid_reused": "warn",
        }
        for result, level in cases.items():
            _, got = self.tr.translate(
                {"event": "cleanup_result", "name": "a.exe", "result": result}
            )
            self.assertEqual(got, level, result)

    def test_degraded_start_is_warning(self):
        text, level = self.tr.translate({"event": "agent_start", "result": "degraded"})
        self.assertEqual(level, "warn")
        self.assertIn("降级", text)

    def test_skip_reason_localized(self):
        text, level = self.tr.translate(
            {"event": "process_skipped", "name": "svchost.exe", "result": "no_window"}
        )
        self.assertEqual(level, "muted")
        self.assertIn("无可见窗口", text)

    def test_unknown_gid_does_not_raise(self):
        text, level = self.tr.translate({"event": "note", "gid": None, "detail": "hi"})
        self.assertIn("hi", text)
        self.assertEqual(level, "info")

    def test_every_level_has_color(self):
        for level in ("info", "good", "warn", "error", "muted"):
            self.assertIn(level, LEVELS)


if __name__ == "__main__":
    unittest.main()
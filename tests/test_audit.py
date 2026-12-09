"""规则审计：指纹稳定、变更可见、清单可读。"""

from __future__ import annotations

import unittest

from chanshiguan import __version__
from chanshiguan.audit import canonical, fingerprint, summary
from chanshiguan.config import ResourceRule


class RuleAuditTest(unittest.TestCase):
    def test_fingerprint_stable_and_order_free(self) -> None:
        a = ResourceRule(app="WeChatAppEx.exe", mem_mb=300, path=r"C:\x")
        b = ResourceRule(app="updater.exe", mem_mb=1)
        self.assertEqual(fingerprint([a, b]), fingerprint([b, a]))
        self.assertEqual(len(fingerprint([a])), 10)

    def test_fingerprint_changes_on_any_limit_change(self) -> None:
        base = ResourceRule(app="WeChatAppEx.exe", mem_mb=300)
        moved = ResourceRule(app="wetype_update.exe", mem_mb=1)
        tweaked = ResourceRule(app="WeChatAppEx.exe", mem_mb=301)
        self.assertNotEqual(fingerprint([base]), fingerprint([moved]))
        self.assertNotEqual(fingerprint([base]), fingerprint([tweaked]))

    def test_fingerprint_distinguishes_same_name_different_path(self) -> None:
        one = ResourceRule(app="updater.exe", mem_mb=50, path=r"C:\A")
        two = ResourceRule(app="updater.exe", mem_mb=50, path=r"D:\B")
        self.assertNotEqual(canonical(one), canonical(two))
        self.assertNotEqual(fingerprint([one]), fingerprint([two]))

    def test_summary_lists_target_path_and_id(self) -> None:
        rule = ResourceRule(app="WeChatAppEx.exe", mem_mb=300, path=r"C:\WeChat", rule_id="a1b2c3")
        text = summary([rule])
        self.assertIn("WeChatAppEx.exe", text)
        self.assertIn("≤300MB", text)
        self.assertIn(r"@C:\WeChat", text)
        self.assertIn("[a1b2c3]", text)

    def test_summary_truncates(self) -> None:
        rules = [ResourceRule(app=f"p{i}.exe", mem_mb=10) for i in range(9)]
        text = summary(rules, limit=6)
        self.assertIn("等 9 条", text)

    def test_version_is_bumped(self) -> None:
        self.assertGreaterEqual(tuple(int(x) for x in __version__.split(".")), (1, 9, 2))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

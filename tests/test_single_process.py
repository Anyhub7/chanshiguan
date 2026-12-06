"""单进程约束静态检查。"""

from __future__ import annotations

import unittest

from chanshiguan.diagnostics import check_single_process_constraint


class SingleProcessConstraintTest(unittest.TestCase):
    def test_package_never_spawns_child_process(self):
        ok, findings = check_single_process_constraint()
        self.assertTrue(ok, f"发现创建子进程的调用：{findings}")

    def test_no_multiprocessing_or_subprocess_imports(self):
        ok, findings = check_single_process_constraint()
        joined = " ".join(findings)
        self.assertNotIn("subprocess", joined)
        self.assertNotIn("multiprocessing", joined)


if __name__ == "__main__":
    unittest.main()
"""单实例互斥量的单元测试（真实创建命名互斥体）。"""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
import uuid

from chanshiguan.winutil import acquire_single_instance, focus_existing_window


class SingletonTest(unittest.TestCase):
    def test_same_process_acquire_is_idempotent(self):
        name = f"Local\\chanshiguan.test.{uuid.uuid4().hex}"
        self.assertTrue(acquire_single_instance(name))
        # 已持有句柄时再次调用不应误判为“已有实例”
        self.assertTrue(acquire_single_instance(name))

    def test_other_process_holding_mutex_is_detected(self):
        name = f"Local\\chanshiguan.test.{uuid.uuid4().hex}"
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import ctypes,time;"
                f"h=ctypes.windll.kernel32.CreateMutexW(None,False,r'{name}');"
                "print('ready',flush=True);time.sleep(6)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "ready")
            time.sleep(0.2)
            self.assertFalse(acquire_single_instance(name))
        finally:
            holder.kill()
            holder.wait(timeout=5)
            if holder.stdout:
                holder.stdout.close()

    def test_focus_unknown_window_returns_false(self):
        self.assertFalse(focus_existing_window("铲屎官-不存在的窗口标题"))


if __name__ == "__main__":
    unittest.main()
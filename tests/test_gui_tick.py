"""界面刷新链路的纯逻辑回归：一次异常不能停掉后续每秒刷新。"""
from __future__ import annotations

import unittest
from unittest import mock

from chanshiguan.gui import Dashboard


class TickSchedulingTests(unittest.TestCase):
    def _fake(self):
        fake = mock.Mock()
        fake._quitting = False
        fake.root.state.return_value = "normal"
        fake.root.winfo_ismapped.return_value = True
        fake.current_page = "dash"
        fake._refresh_groups.side_effect = RuntimeError("boom-groups")
        fake._refresh_dashboard.side_effect = RuntimeError("boom-dash")
        fake._maybe_trim.return_value = None
        fake._maybe_reclaim.return_value = None
        fake._drain_reclaim.return_value = None
        fake._after_ids = {}
        return fake

    def test_tick_reschedules_after_refresh_error(self) -> None:
        fake = self._fake()
        Dashboard._tick(fake)
        self.assertTrue(fake.root.after.called)
        args = fake.root.after.call_args.args
        self.assertEqual(args[0], 1000)
        self.assertTrue(callable(args[1]))

    def test_tick_skips_rendering_but_keeps_timer_when_minimized(self) -> None:
        fake = self._fake()
        fake.root.state.return_value = "iconic"
        Dashboard._tick(fake)
        self.assertFalse(fake._refresh_groups.called)
        self.assertTrue(fake.root.after.called)


if __name__ == "__main__":
    unittest.main()

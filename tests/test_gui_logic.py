"""界面功能逻辑回归：显示内容必须和真实规则/状态一致。

这里不启动真实 Tk 主循环，只构造最小控件替身来验证各页面的“取数→归并→回填”
链路。这样在无人值守的机器上也能跑，不会因为窗口不可见而漏掉逻辑缺陷。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from chanshiguan import gui
from chanshiguan.config import Config, ResourceRule


class _Var:
    def __init__(self, value: str = "") -> None:
        self.value = value

    def get(self) -> str:
        return self.value

    def set(self, value: str) -> None:
        self.value = value


class _ConstraintProbe:
    """只提供 _constraint_cell 需要的列宽与字体测量能力。"""

    def __init__(self, width: int = 220) -> None:
        self.res_tree = mock.Mock()
        self.res_tree.column.return_value = width
        self._text_px = lambda text, size: len(text) * 10
        self._ellipsize = lambda text, width: text

    def column_width(self, width: int) -> "_ConstraintProbe":
        self.res_tree.column.return_value = width
        return self


class ConstraintCellTests(unittest.TestCase):
    def test_relaxed_long_prefix_is_normalized_not_dropped(self) -> None:
        """放行态的长前缀不能排序到末尾，最后只剩“后台 …”。"""
        cell = gui.Dashboard._constraint_cell(
            _ConstraintProbe(220),
            "已放开全部限制；紧张时恢复：整组内存≤500MB · 后台优先",
        )
        self.assertTrue(cell.startswith("放行中"), cell)
        self.assertIn("内存", cell)
        self.assertNotEqual(cell.strip(), "后台 …")

    def test_hard_limit_before_background(self) -> None:
        cell = gui.Dashboard._constraint_cell(
            _ConstraintProbe(190), "整组内存≤500MB · 后台优先"
        )
        self.assertTrue(cell.startswith("整组内存"), cell)

    def test_background_is_shortened(self) -> None:
        self.assertEqual(
            gui.Dashboard._constraint_cell(_ConstraintProbe(220), "后台优先"), "后台"
        )


class RuleLookupTests(unittest.TestCase):
    def _dash(self, rules: list[ResourceRule]):
        dash = SimpleNamespace(
            cfg=SimpleNamespace(resource_rules=rules),
            _path_key=gui.Dashboard._path_key,
            res_tree=mock.Mock(),
            res_app_var=_Var(""),
            _res_selected_key=None,
            _res_selected_app="",
            _res_selected_row={},
            _res_syncing=False,
        )
        dash._fill_res_editor = mock.Mock()
        dash._rule_index_for_row = lambda row: gui.Dashboard._rule_index_for_row(dash, row)
        return dash

    def test_group_row_with_generic_rule_opens_its_rule(self) -> None:
        """组行由无路径通用规则管理时，点选不能显示“尚无规则”。"""
        rules = [ResourceRule(app="msedgewebview2.exe", mem_mb=100, background=True)]
        dash = self._dash(rules)
        row = {
            "kind": "group",
            "app": "msedgewebview2.exe",
            "exe": r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application\msedgewebview2.exe",
            "rule_app": "msedgewebview2.exe",
            "rule_path": "",
        }
        dash._res_row_by_iid = {"iid": row}
        dash.res_tree.selection.return_value = ("iid",)
        gui.Dashboard._on_res_select(dash)
        args, kwargs = dash._fill_res_editor.call_args
        self.assertEqual(args[0], 0)
        self.assertEqual(args[1], "msedgewebview2.exe")
        self.assertEqual(dash._res_selected_key, ("msedgewebview2.exe", ""))

    def test_same_app_two_paths_match_own_rule(self) -> None:
        rules = [
            ResourceRule(app="updater.exe", path=r"C:\A", mem_mb=10),
            ResourceRule(app="updater.exe", path=r"C:\B", mem_mb=20),
        ]
        dash = self._dash(rules)
        row = {
            "kind": "proc",
            "app": "updater.exe",
            "exe": r"C:\B\updater.exe",
            "rule_app": "updater.exe",
            "rule_path": r"C:\B",
        }
        dash._res_row_by_iid = {"iid": row}
        dash.res_tree.selection.return_value = ("iid",)
        gui.Dashboard._on_res_select(dash)
        args, _ = dash._fill_res_editor.call_args
        self.assertEqual(args[0], 1)

    def test_unmanaged_row_still_shows_new_rule_form(self) -> None:
        dash = self._dash([])
        row = {"kind": "proc", "app": "new.exe", "exe": r"C:\New\new.exe", "rule_app": ""}
        dash._res_row_by_iid = {"iid": row}
        dash.res_tree.selection.return_value = ("iid",)
        gui.Dashboard._on_res_select(dash)
        args, _ = dash._fill_res_editor.call_args
        self.assertEqual(args[0], -1)


class ResourceFilterTests(unittest.TestCase):
    def test_only_controlled_keeps_rule_group_and_idle_rule(self) -> None:
        rows = [
            {"app": "msedgewebview2.exe", "kind": "group", "rule_app": "msedgewebview2.exe"},
            {"app": "updater.exe", "kind": "rule", "rule_app": "updater.exe", "idle": True},
            {"app": "explorer.exe", "kind": "proc", "rule_app": ""},
        ]
        shown = gui.Dashboard._filter_resource_rows(
            SimpleNamespace(), rows, "", True
        )
        self.assertEqual([r["app"] for r in shown], ["msedgewebview2.exe", "updater.exe"])

    def test_keyword_matches_name_and_pid(self) -> None:
        rows = [
            {"app": "msedgewebview2.exe", "pid": 10},
            {"app": "updater.exe", "pid": 8368},
        ]
        self.assertEqual(
            [r["app"] for r in gui.Dashboard._filter_resource_rows(SimpleNamespace(), rows, "8368", False)],
            ["updater.exe"],
        )

    def test_memory_error_clears_when_value_becomes_valid(self) -> None:
        class _Label:
            def cget(self, key: str) -> str:
                return "内存上限最小 1MB，小于 1 会被当成不限"

        fake = SimpleNamespace(
            res_error=_Label(),
            res_mem_var=_Var("1"),
            res_cpu_var=_Var("0"),
            res_gpu_var=_Var("0"),
            res_net_var=_Var("0"),
            _res_error=mock.Mock(),
        )
        gui.Dashboard._res_recheck_error(fake)
        fake._res_error.assert_called_once_with("")

    def test_memory_error_stays_when_value_still_invalid(self) -> None:
        class _Label:
            def cget(self, key: str) -> str:
                return "内存上限最小 1MB"

        fake = SimpleNamespace(
            res_error=_Label(),
            res_mem_var=_Var("0.1"),
            res_cpu_var=_Var("0"),
            res_gpu_var=_Var("0"),
            res_net_var=_Var("0"),
            _res_error=mock.Mock(),
        )
        gui.Dashboard._res_recheck_error(fake)
        fake._res_error.assert_not_called()


class DeleteRuleTests(unittest.TestCase):
    def test_delete_uses_selected_path_not_stale_index(self) -> None:
        """索引指向 A，但用户实际选中 B 时，必须删 B、保留 A。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            cfg = Config.default()
            cfg.resource_rules = [
                ResourceRule(app="updater.exe", path=r"C:\A", mem_mb=10, rule_id="a"),
                ResourceRule(app="updater.exe", path=r"C:\B", mem_mb=20, rule_id="b"),
            ]
            cfg.normalize()
            cfg.save(path)
            captured: list[Config] = []
            fake = SimpleNamespace(
                config_path=path,
                _res_edit_index=0,
                res_app_var=_Var("updater.exe"),
                _res_selected_key=("updater.exe", gui.Dashboard._path_key(r"C:\B")),
                _res_error=mock.Mock(),
                _clear_res_editor=mock.Mock(),
                _refresh_resource_page=mock.Mock(),
                _path_key=gui.Dashboard._path_key,
            )

            def commit(fresh: Config, message: str, soft: bool = False) -> bool:
                captured.append(fresh)
                return True

            fake._commit_config = commit
            gui.Dashboard._delete_resource_rule(fake)
            self.assertTrue(captured)
            left = captured[0].resource_rules
            self.assertEqual([r.path for r in left], [r"C:\A"])
            self.assertEqual([r.rule_id for r in left], ["a"])


class DashboardMergeTests(unittest.TestCase):
    def _dash(self, rules: list[ResourceRule]):
        dash = SimpleNamespace(
            cfg=SimpleNamespace(resource_rules=rules),
            _path_key=gui.Dashboard._path_key,
            _ui_set=mock.Mock(),
            _draw_ratio_bar=mock.Mock(),
            dash_ctrl_visible_rows=4,
            dash_ctrl_more=mock.Mock(),
        )
        dash._merge_controlled_rows = lambda rows: gui.Dashboard._merge_controlled_rows(dash, rows)
        return dash

    def test_same_rule_clusters_merge_into_one_control_line(self) -> None:
        rows = [
            {"kind": "group", "app": "msedgewebview2.exe", "rule_app": "msedgewebview2.exe",
             "rule_path": "", "mem_mb": 41, "targets": 1, "relaxed": False},
            {"kind": "cluster", "app": "msedgewebview2.exe", "group_name": "WeChatAppEx",
             "rule_app": "msedgewebview2.exe", "rule_path": "", "mem_mb": 22,
             "count": 1, "relaxed": False},
            {"kind": "cluster", "app": "msedgewebview2.exe", "group_name": "Doubao",
             "rule_app": "msedgewebview2.exe", "rule_path": "", "mem_mb": 19,
             "count": 1, "relaxed": False},
        ]
        merged = gui.Dashboard._merge_controlled_rows(self._dash([]), rows)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["count"], 3)
        self.assertAlmostEqual(merged[0]["mem_mb"], 82.0)

    def test_cluster_covered_by_group_is_not_counted_twice(self) -> None:
        rows = [
            {"kind": "group", "app": "msedgewebview2.exe", "group_name": "",
             "rule_app": "msedgewebview2.exe", "rule_path": "", "mem_mb": 41,
             "targets": 2, "relaxed": False},
            {"kind": "cluster", "app": "msedgewebview2.exe", "group_name": "msedgewebview2.exe",
             "rule_app": "msedgewebview2.exe", "rule_path": "", "mem_mb": 19,
             "count": 1, "relaxed": False},
        ]
        merged = gui.Dashboard._merge_controlled_rows(self._dash([]), rows)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["count"], 2)
        self.assertAlmostEqual(merged[0]["mem_mb"], 41.0)

    def test_same_app_different_path_stays_as_two_controls(self) -> None:
        rows = [
            {"kind": "proc", "app": "updater.exe", "rule_app": "updater.exe",
             "rule_path": r"C:\A", "mem_mb": 10, "count": 1},
            {"kind": "proc", "app": "updater.exe", "rule_app": "updater.exe",
             "rule_path": r"C:\B", "mem_mb": 20, "count": 1},
        ]
        merged = gui.Dashboard._merge_controlled_rows(self._dash([]), rows)
        self.assertEqual(len(merged), 2)

    def test_dashboard_slot_uses_merged_count_and_relaxed_text(self) -> None:
        rule = ResourceRule(app="msedgewebview2.exe", mem_mb=100, relax_ok=True)
        dash = self._dash([rule])
        dash._dash_res_rows = [{
            "kind": "cluster", "app": "msedgewebview2.exe", "rule_app": "msedgewebview2.exe",
            "rule_path": "", "mem_mb": 82, "count": 3, "relaxed": True,
        }]
        slot = {key: mock.Mock() for key in ("frame", "name", "count", "value", "bar", "state")}
        slot["frame"].winfo_manager.return_value = "pack"
        dash.dash_ctrl_rows = [slot]
        gui.Dashboard._refresh_dash_controls(dash)
        texts = {call.args[0]: call.kwargs.get("text") for call in dash._ui_set.call_args_list}
        self.assertEqual(texts[slot["count"]], "×3")
        self.assertEqual(texts[slot["value"]], "82 / 100 MB")
        self.assertEqual(texts[slot["state"]], "已放开")


if __name__ == "__main__":
    unittest.main()

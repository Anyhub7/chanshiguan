"""把引擎事件翻译成人能读的中文工作日志。"""

from __future__ import annotations

from typing import Any

LEVELS = {
    "info": "#8b95a7",
    "good": "#4ade80",
    "warn": "#fbbf24",
    "error": "#f87171",
    "muted": "#565e6d",
}

CLEAN_RESULTS = {
    "graceful": ("已正常关闭", "good"),
    "terminated": ("已结束", "good"),
    "killed": ("已强制结束", "warn"),
    "gone": ("已自行退出", "info"),
    "access_denied": ("权限不足，未能结束", "error"),
    "pid_reused": ("PID 已被系统复用，跳过", "warn"),
    "failed": ("结束失败", "error"),
}

SKIP_REASONS = {
    "already_gone": "进程已不存在",
    "self_protected": "受保护进程",
    "app_excluded": "在组内排除名单中",
    "protected:protected": "系统保护进程",
    "protected:global_exclusion": "全局排除",
    "same_name_instance": "是同类程序的另一个实例，不当作残留",
    "has_window": "有可见窗口，你可能正在使用",
}

BASIS = {
    "root": "主进程",
    "tree": "父子进程",
    "dir": "同目录",
    "rule": "手动规则",
    "family": "启动家族",
}

SKIP_NOTES = {
    "self": "本体自身",
    "protected": "系统保护进程",
    "global_exclusion": "全局排除",
    "launcher": "启动器/外壳进程",
    "interpreter_launcher": "解释器启动器",
    "out_of_scope": "监护范围外",
    "no_path": "无法取得程序路径",
    "no_window": "无可见窗口的后台进程",
    "windows_dir": "系统目录内",
    "drive_root": "盘符根目录",
    "too_shallow": "目录层级过浅",
    "empty_root": "根目录为空",
    "has_window": "有可见窗口，你可能正在使用",
    "interpreter_root": "入口是解释器安装目录",
}


def _name(event: dict[str, Any]) -> str:
    return str(event.get("name") or "未知进程")


class LogTranslator:
    """维护组号到应用名的映射，让成员事件也能写出应用名。"""

    def __init__(self) -> None:
        self._groups: dict[int, str] = {}

    def app_name(self, gid: Any) -> str:
        try:
            return self._groups.get(int(gid), "")
        except (TypeError, ValueError):
            return ""

    def translate(self, event: dict[str, Any]) -> tuple[str, str]:
        """返回 (文案, 级别)。级别决定日志颜色。"""
        kind = str(event.get("event") or "")
        name = _name(event)
        gid = event.get("gid")
        app = self.app_name(gid)
        detail = str(event.get("detail") or "")
        result = str(event.get("result") or "")

        if kind == "agent_start":
            if result == "degraded":
                return "监护已启动（降级模式：当前没有管理员权限）", "warn"
            return "监护已启动，正在等待你打开应用", "good"

        if kind == "agent_stop":
            return "监护已停止", "info"

        if kind == "group_created":
            self._groups[int(gid)] = name if gid is not None else name
            return f"开始监护「{name}」 · PID {event.get('pid')}", "good"

        if kind == "group_handover":
            if gid is not None:
                self._groups[int(gid)] = name
            return f"「{name}」接管监护（启动器已完成拉起）", "info"

        if kind == "member_joined":
            basis = BASIS.get(str(event.get("basis") or ""), "关联进程")
            who = f"「{app}」" if app else "当前应用"
            return f"{who} 新增关联进程「{name}」 · {basis}", "info"

        if kind == "member_exited":
            who = f"「{app}」的" if app else ""
            return f"{who}「{name}」已自行退出", "muted"

        if kind == "main_exited":
            who = f"「{name}」" if name else "应用"
            return f"{who}主进程已退出，即将清理残留进程", "warn"

        if kind == "cleanup_start":
            who = f"「{app}」" if app else "应用"
            return f"开始清理{who}的残留进程", "info"

        if kind == "cleanup_skip":
            reason = SKIP_REASONS.get(result, result or "跳过")
            return f"跳过「{name}」 · {reason}", "muted"

        if kind == "cleanup_result":
            text, level = CLEAN_RESULTS.get(result, (result or "已处理", "info"))
            return f"清理「{name}」 · {text}", level

        if kind == "group_closed":
            who = f"「{app or name}」" if (app or name) else "应用"
            return f"{who}清理完成，进程组已归档", "good"

        if kind == "group_subapp":
            if gid is not None:
                self._groups[int(gid)] = name
            return f"「{name}」独立成组（它有自己的窗口）", "info"

        if kind == "family_boundary":
            return (
                f"「{name}」是父应用另开的独立程序，不按残留处理"
                + (f"（{detail}）" if detail else ""),
                "muted",
            )

        if kind == "family_joined":
            who = f"「{app}」" if app else "当前应用"
            return f"{who}按产品家族认领「{name}」" + (f" · {detail}" if detail else ""), "good"

        if kind == "family_absorbed":
            who = f"「{app}」" if app else "主程序"
            return f"「{name}」辅助组已并回{who}" + (f" · {detail}" if detail else ""), "info"

        if kind == "family_ambiguous":
            return f"「{name}」同时像多个应用的家族，先不自动归并", "warn"

        if kind == "process_skipped":
            reason = SKIP_NOTES.get(result, result or "不监护")
            return f"不监护「{name}」 · {reason}", "muted"

        if kind == "note":
            return f"提示：{detail}", "info"

        if kind == "resource_applied":
            return f"已对「{app or name}」施加资源限制：{detail or result}", "good"

        if kind == "resource_denied":
            return f"「{app or name}」限制未生效：{detail or result}", "warn"

        if kind == "resource_released":
            return f"「{app or name}」已结束，资源限制一并解除", "info"

        if kind == "resource_warn":
            return f"「{app or name}」{detail or '超过设定阈值'}", "warn"

        if kind == "resource_throttle":
            if result == "start":
                return f"「{app or name}」{detail or '开始冻结'}", "warn"
            return f"「{app or name}」{detail or '解除冻结'}", "info"

        if kind == "internal_error":
            first = detail.strip().splitlines()[-1] if detail.strip() else ""
            return f"内部异常：{first}", "error"

        return f"{kind or '事件'} {name}".strip(), "info"
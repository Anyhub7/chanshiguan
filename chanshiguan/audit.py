"""资源规则的指纹与审计文案。

规则文件只有一个 JSON，历史上又没有版本记录：一旦出现"我明明限的是 A，
重启后变成 B"，光看现场配置永远说不清是谁在什么时候改的。这里给出两件事：

* ``fingerprint``：把"规则集合"压成一个短哈希。每次启动、每次保存都记一条，
  前后对比就能立刻看出"配置在两次启动之间被动过"。
* ``summary``：一行可读的规则清单（目标 + 路径 + 上限 + 规则 id），写进日志
  与数据库，事后可以逐条对。
"""

from __future__ import annotations

import hashlib
from typing import Iterable

from .config import ResourceRule


def canonical(rule: ResourceRule) -> str:
    """规则的规范化文本：参与指纹的字段都按固定顺序、固定格式拼接。"""
    return "|".join(
        [
            str(rule.rule_id or "-"),
            str(rule.app or "").lower(),
            str(rule.path or "").lower().replace("/", "\\"),
            f"{float(rule.cpu_percent or 0):g}",
            str(int(rule.mem_mb or 0)),
            "1" if rule.background else "0",
            f"{float(rule.gpu_warn_percent or 0):g}",
            str(int(rule.net_warn_conns or 0)),
            str(rule.duty_when or "off"),
            "1" if rule.enabled else "0",
        ]
    )


def fingerprint(rules: Iterable[ResourceRule]) -> str:
    """规则集合的短指纹。

    用 blake2b（内置 ``_blake2``，约 100KB）而不是 sha1：sha1 走 OpenSSL，
    打包会顺带拖进 5MB 的 libcrypto/libssl——本地单机工具根本用不上 TLS。
    """
    text = "\n".join(sorted(canonical(rule) for rule in rules))
    return hashlib.blake2b(text.encode("utf-8"), digest_size=5).hexdigest()


def summary(rules: Iterable[ResourceRule], limit: int = 6) -> str:
    """一行规则清单：`目标 ≤NMB @目录 [id]`，超过 limit 条时以"等 N 条"收尾。"""
    items: list[str] = []
    for rule in rules:
        if not rule.app:
            continue
        parts = [rule.app]
        if rule.mem_mb:
            parts.append(f"≤{rule.mem_mb}MB")
        if rule.cpu_percent:
            parts.append(f"CPU≤{rule.cpu_percent:g}%")
        if rule.path:
            parts.append(f"@{rule.path}")
        if rule.rule_id:
            parts.append(f"[{rule.rule_id}]")
        items.append(" ".join(parts))
    total = len(items)
    if total > limit:
        items = items[:limit] + [f"等 {total} 条"]
    return "；".join(items) if items else "（无规则）"

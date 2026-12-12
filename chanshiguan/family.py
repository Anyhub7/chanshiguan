"""启动家族：从"产品身份 + 启动谱系 + 目录/命名令牌"判定进程是否同一套软件。

旧逻辑靠一条固定顺序的启发式链（父子 → 目录 → 手动规则），每遇到一个
新软件就补一条规则，越补越多。这里改成证据模型：先识别软件家族，再决定
这个进程是家族成员、家族子应用，还是独立应用。

三类证据：

1. **强证据**：同安装根、同映像名、同 ProductName、同具体厂商且路径/启动链
   有交集、显式规则。命中任一即可归入同一家族。
2. **弱证据**：共享厂商目录词、命名令牌、启动时间接近。只用于解释和日志
   建议，不单独触发清理。
3. **边界证据**：父进程是资源管理器/文件管理器/终端/脚本宿主，子进程又带
   自己的窗口且不属于同一强家族——它是用户新开的独立应用，不能当作父进程
   的残留。

这样"同目录/不同目录"只是证据之一，不再决定一切；新增软件靠产品身份和
启动谱系自然归类，不需要再为每个进程补一条规则。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

from . import fileinfo
from .models import Group, ProcessInfo

# 这些进程是"启动器/外壳/终端"：它们的子进程通常是用户新开的独立应用，
# 不是它们的附属模块。命中后，只有当子进程与父进程属于同一强家族时才归并。
# 文件管理器/资源管理器：它们只是"启动入口"，拉起的任何异产品进程都是
# 独立应用（哪怕启动时窗口被最小化/隐藏），绝不按父子当成残留。
FILE_MANAGER_HOSTS: frozenset[str] = frozenset(
    {
        "explorer.exe",
        "360filebrowser64.exe",
        "360filebrowser.exe",
        "totalcmd.exe",
        "totalcmd64.exe",
        "directoryopus.exe",
        "everything.exe",
        "listary.exe",
        "wox.exe",
        "powertoy.exe",
        "powertoys.exe",
    }
)

SHELL_HOSTS: frozenset[str] = frozenset(
    {
        *FILE_MANAGER_HOSTS,
        "360se.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "searchhost.exe",
        "applicationframehost.exe",
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "conhost.exe",
        "wscript.exe",
        "cscript.exe",
        "bash.exe",
        "sh.exe",
        "zsh.exe",
        "node.exe",
        "python.exe",
        "pythonw.exe",
    }
)

# 辅助模块的命名特征：带这些词的进程通常是主程序的附属，而不是独立应用。
HELPER_WORDS: frozenset[str] = frozenset(
    {
        "helper",
        "daemon",
        "service",
        "server",
        "updater",
        "update",
        "setup",
        "installer",
        "launcher",
        "plugin",
        "crashpad",
        "crash",
        "host",
        "agent",
        "renderer",
        "worker",
        "broker",
        "monitor",
        "watchdog",
        "tray",
        "appex",
        "widget",
        "share",
        "sync",
        "sdk",
        "engine",
        "core",
        "runtime",
        "boot",
    }
)

# 目录/产品名里不承载产品身份的通用词。
GENERIC_TOKENS: frozenset[str] = frozenset(
    {
        "program",
        "programs",
        "program files",
        "program files (x86)",
        "programdata",
        "appdata",
        "local",
        "locallow",
        "roaming",
        "users",
        "windows",
        "windowsapps",
        "common",
        "common files",
        "shared",
        "bin",
        "bin64",
        "x64",
        "x86",
        "x86_64",
        "amd64",
        "app",
        "apps",
        "application",
        "applications",
        "client",
        "desktop",
        "resources",
        "resource",
        "plugins",
        "plugin",
        "modules",
        "module",
        "framework",
        "runtime",
        "service",
        "services",
        "update",
        "updates",
        "updater",
        "setup",
        "installer",
        "install",
        "launcher",
        "tools",
        "tool",
        "lib",
        "libs",
        "lib64",
        "dist",
        "release",
        "current",
        "latest",
        "temp",
        "tmp",
        "data",
        "cache",
        "user data",
        "microsoft",
        "windows nt",
        "version",
        "v",
        "the",
        "and",
        "for",
        "with",
        "from",
        "x",
    }
)

# 通用厂商：只凭这些厂商名不能证明是同一套软件（同一厂商有很多产品）。
GENERIC_COMPANIES: frozenset[str] = frozenset(
    {
        "microsoft",
        "microsoft corporation",
        "tencent",
        "tencent llc",
        "google",
        "google llc",
        "apple",
        "apple inc",
        "intel",
        "intel corporation",
        "nvidia",
        "nvidia corporation",
        "adobe",
        "adobe inc",
        "oracle",
        "oracle corporation",
        "amazon",
        "amazon com",
        "baidu",
        "alibaba",
        "字节跳动",
        "北京字节跳动科技有限公司",
    }
)

_LEGAL_SUFFIX = re.compile(
    r"(有限公司|股份有限公司|有限责任公司|软件技术有限公司|网络技术有限公司|"
    r"科技有限公司|co\.,?\s*ltd\.?|ltd\.?|llc\.?|inc\.?|corp\.?|corporation|"
    r"company|limited|gmbh|s\.?a\.?|b\.?v\.?)",
    re.IGNORECASE,
)
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")

# 组件目录：同一产品内部的分层，不是产品根。遇到就继续向上找。
_COMPONENT_DIRS: frozenset[str] = frozenset(
    {
        "bin",
        "bin64",
        "x64",
        "x86",
        "amd64",
        "app",
        "application",
        "applications",
        "program",
        "programs",
        "resources",
        "resource",
        "plugins",
        "plugin",
        "modules",
        "module",
        "lib",
        "libs",
        "lib64",
        "dist",
        "root",
        "current",
        "latest",
        "update",
        "updates",
        "updater",
        "updateworking",
        "setup",
        "installer",
        "install",
        "data",
        "cache",
        "temp",
        "tmp",
        "extracted",
        "runtime",
    }
)

_CONTAINER_DIRS: frozenset[str] = frozenset(
    {
        "program files",
        "program files (x86)",
        "programdata",
        "appdata",
        "local",
        "locallow",
        "roaming",
        "users",
        "windows",
        "windowsapps",
        "common files",
        "common",
        "shared",
    }
)


def product_root(path: str) -> str:
    """从 exe 路径推导"产品根"，比 ownership.install_root 更细。

    只向上跨过组件目录（bin/app/版本号/UpdateWorking 等），遇到产品目录就停；
    这样 ``Tencent\\Weixin\\Weixin.exe`` 得到 ``Tencent\\Weixin``，而不是把
    整个 ``Tencent`` 目录当成一套软件，避免同厂商的不同产品互相串。
    """
    if not path:
        return ""
    normalized = path.replace("/", "\\").strip("\\")
    if "\\" not in normalized:
        return ""
    cur = normalized.rsplit("\\", 1)[0]
    for _ in range(6):
        if "\\" not in cur:
            return ""
        leaf = cur.rsplit("\\", 1)[-1].strip().lower()
        parent = cur.rsplit("\\", 1)[0]
        if leaf in _CONTAINER_DIRS:
            return ""
        if leaf in _COMPONENT_DIRS or _is_version_token(leaf):
            cur = parent
            continue
        return cur
    return ""



@dataclass(frozen=True)
class FamilyMatch:
    strong: bool
    evidence: str
    path_tokens: tuple[str, ...]
    name_tokens: tuple[str, ...]
    # 是否具备"产品身份"级证据（同产品/同具体厂商/同映像/启动链），
    # 而不只是同安装根。后台自动归并要求这一项，避免把同目录里另一个
    # 独立程序仅凭目录就认成残留。
    identity_strong: bool = False

    def __bool__(self) -> bool:
        return self.strong


def _split_words(text: str) -> list[str]:
    """拆 camelCase / 下划线 / 连字符，保留中文连续片段。"""
    text = _CAMEL.sub(r"\1 \2", text or "")
    parts: list[str] = []
    for chunk in re.split(r"[^0-9A-Za-z\u4e00-\u9fff]+", text):
        if not chunk:
            continue
        if re.search(r"[\u4e00-\u9fff]", chunk):
            parts.append(chunk.lower())
        else:
            parts.extend(p.lower() for p in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", chunk))
    return [p for p in parts if p]


def _norm_company(text: str) -> str:
    text = _LEGAL_SUFFIX.sub(" ", text or "")
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"\s*\([^)]*\)\s*$", " ", text)
    return " ".join(_split_words(text))


def _norm_product(text: str) -> str:
    return " ".join(_split_words(text))


def _is_version_token(token: str) -> bool:
    return bool(re.fullmatch(r"v?\d+[a-z0-9._-]*", token))


def _keep(token: str, *, name_mode: bool = False) -> bool:
    if not token or token in GENERIC_TOKENS or _is_version_token(token):
        return False
    if name_mode and token in HELPER_WORDS:
        return False
    if len(token) < 2:
        return False
    return True


def path_tokens(path: str) -> frozenset[str]:
    """路径里的产品/厂商令牌，版本目录、容器目录、通用词全部剔掉。"""
    if not path:
        return frozenset()
    cleaned = path.replace("/", "\\")
    tokens: set[str] = set()
    for seg in [p for p in cleaned.split("\\") if p]:
        if seg.endswith(":"):
            continue
        low = seg.lower()
        if low in GENERIC_TOKENS or _is_version_token(low):
            continue
        for token in _split_words(seg):
            if _keep(token):
                tokens.add(token)
        # 中文目录名整段保留（"同花顺软件"这类目录拆词后仍是整段）
        if re.search(r"[\u4e00-\u9fff]", seg) and _keep(low):
            tokens.add(low)
    return frozenset(tokens)


def name_tokens(name: str) -> frozenset[str]:
    stem = (name or "").lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    return frozenset(t for t in _split_words(stem) if _keep(t, name_mode=True))


def is_shell_host(info: ProcessInfo) -> bool:
    return (info.name or "").lower() in SHELL_HOSTS


def looks_like_helper(name: str) -> bool:
    return bool(name_tokens(name) & HELPER_WORDS) or any(
        word in (name or "").lower() for word in HELPER_WORDS
    )


def _common(left: frozenset[str], right: frozenset[str]) -> set[str]:
    """包含关系也算命中：中文产品名经常是"迅雷"/"迅雷下载引擎"这种前缀关系。"""
    common: set[str] = set()
    for a in left:
        for b in right:
            if a == b or (len(a) >= 2 and len(b) >= 2 and (a in b or b in a)):
                common.add(a if len(a) <= len(b) else b)
    return common


def _identity(info: ProcessInfo) -> fileinfo.FileIdentity:
    return fileinfo.identity(info.effective_path or info.exe)


def _company_specific(key: str) -> bool:
    return bool(key) and len(key) >= 4 and key not in GENERIC_COMPANIES


def match(
    candidate: ProcessInfo,
    group: Group,
    snapshot: dict[int, ProcessInfo],
    *,
    ancestor: bool,
    same_root: bool,
    root_identity: fileinfo.FileIdentity | None = None,
    candidate_identity: fileinfo.FileIdentity | None = None,
) -> FamilyMatch:
    """计算候选进程与一个已有进程组的家族关系。

    ``ancestor`` 表示候选的父/祖先链落在该组内，由调用方判定后传入；
    ``same_root`` 表示候选与组根在同一安装根。其余证据在这里算。
    """
    ci = candidate_identity or _identity(candidate)
    ri = root_identity or fileinfo.identity(group.root_exe)
    cpath = path_tokens(candidate.effective_path or candidate.exe)
    rpath = path_tokens(group.root_dir or group.root_exe)
    cname = name_tokens(candidate.name)
    rname = name_tokens(group.root_name)

    # 调用方给的是 ownership.install_root（较粗，可能把同厂商不同产品算成一根）；
    # 这里再用精确产品根复核一次，避免 Tencent 下所有软件互相吞并。
    croot_path = product_root(candidate.effective_path or candidate.exe)
    rroot_path = product_root(group.root_exe or group.root_dir)
    same_root = bool(croot_path and rroot_path and croot_path == rroot_path)

    evidence: list[str] = []
    strong = False
    identity_strong = False

    if same_root:
        strong = True
        evidence.append("同安装根")
    if (candidate.name or "").lower() == (group.root_name or "").lower():
        strong = True
        identity_strong = True
        evidence.append("同映像名")

    cproduct = _norm_product(ci.product)
    rproduct = _norm_product(ri.product)
    if cproduct and cproduct == rproduct and len(cproduct) >= 2:
        strong = True
        identity_strong = True
        evidence.append(f"同产品:{ci.product}")

    ccompany = _norm_company(ci.company)
    rcompany = _norm_company(ri.company)
    company_common = _common(frozenset(ccompany.split()), frozenset(rcompany.split()))
    product_common = _common(
        frozenset(cproduct.split()), frozenset(rproduct.split())
    )
    path_common = _common(cpath, rpath)
    name_common = _common(cname, rname)

    if (
        ccompany
        and ccompany == rcompany
        and _company_specific(ccompany)
        and (same_root or path_common or product_common)
    ):
        strong = True
        identity_strong = True
        evidence.append(f"同厂商:{ci.company}")
    if ancestor and (path_common or product_common):
        strong = True
        identity_strong = True
        evidence.append("启动链+同厂商目录")
    if ancestor and company_common and _company_specific(ccompany):
        strong = True
        identity_strong = True
        evidence.append("启动链+同具体厂商")

    if company_common and not evidence:
        evidence.append("同厂商词")
    if product_common and not evidence:
        evidence.append("同产品词")
    if path_common and not evidence:
        evidence.append("同目录词")
    if name_common and not evidence:
        evidence.append("同命名词")

    return FamilyMatch(
        strong,
        "、".join(evidence) or "无",
        tuple(sorted(cpath)),
        tuple(sorted(cname)),
        identity_strong,
    )


def has_shell_ancestor(
    snapshot: dict[int, ProcessInfo],
    parent_pid: int,
    stop_pid: int,
    max_hops: int = 800,
) -> bool:
    """父链上是否存在启动器/外壳/终端进程（不越过 stop_pid）。"""
    pid = parent_pid
    for _ in range(max_hops):
        if pid in (0, 4, stop_pid):
            return False
        info = snapshot.get(pid)
        if info is None:
            return False
        if is_shell_host(info):
            return True
        pid = info.ppid
    return False


def tree_boundary(
    candidate: ProcessInfo,
    group: Group,
    snapshot: dict[int, ProcessInfo],
    visible: set[int] | None,
    *,
    claimed_by_rule: bool,
    family_match: FamilyMatch | None = None,
) -> bool:
    """父子归并前的一道边界：带窗口的异名子进程，只有在同一强家族里才归并。"""
    if claimed_by_rule:
        return False
    root_info = _group_root(group, snapshot)
    if (root_info.name or "").lower() in FILE_MANAGER_HOSTS:
        # 文件管理器启动的应用一律独立，即使它启动时没有窗口/窗口在托盘。
        return not (family_match is not None and family_match.strong)
    # 终端/脚本宿主自己就是边界：应用里起的 pwsh/cmd/python/node 往往是
    # 用户或工具临时任务，不能算应用的一部分，否则退出时会误杀脚本。
    if is_shell_host(candidate):
        return True
    if has_shell_ancestor(snapshot, candidate.ppid, group.root_pid):
        return True
    if visible is None or candidate.pid not in visible:
        return False
    if (candidate.name or "").lower() == (group.root_name or "").lower():
        return False
    if family_match is not None and family_match.strong:
        return False
    # 父进程是终端/脚本宿主：带窗口的子进程是用户新开的独立应用。
    if is_shell_host(root_info) or has_shell_ancestor(
        snapshot, candidate.ppid, group.root_pid
    ):
        return True
    # 普通应用的异名子进程带自己的窗口：没有强家族证据时不并入，避免误杀
    # 用户从该应用里另外打开的独立程序。
    return True


def _group_root(group: Group, snapshot: dict[int, ProcessInfo]) -> ProcessInfo:
    root = snapshot.get(group.root_pid)
    if root is not None:
        return root
    # 根已退出时用一个占位对象保持接口简单；此时 candidate 通常也已退出。
    return ProcessInfo(
        pid=group.root_pid,
        ppid=0,
        name=group.root_name,
        exe=group.root_exe,
        create_time=group.create_time,
    )


def absorbable_helper(group: Group, snapshot: dict[int, ProcessInfo], visible: set[int] | None) -> bool:
    """一个已自成组的旧根，是否明显是"辅助模块"而不是独立应用。

    只有满足其一才允许自动并回后来的主程序组：没有可见窗口、名字带辅助词、
    或已有显式规则认领。独立应用（如 Office 的 Word/Excel 两个窗口）绝不
    因为同一安装根就互相吞并。
    """
    if visible is None or group.root_pid not in visible:
        return True
    if looks_like_helper(group.root_name):
        return True
    return False


def same_instance(candidate: ProcessInfo, group: Group) -> bool:
    """同一程序的另一个独立实例：入口与命令行都完全相同。"""
    entry = (candidate.effective_path or candidate.exe).lower()
    return bool(
        entry
        and entry == (group.root_exe or "").lower()
        and candidate.cmdline
        and tuple(candidate.cmdline) == tuple(group.root_cmdline)
    )

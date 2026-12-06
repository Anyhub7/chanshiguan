# 铲屎官（chanshiguan）

Windows 下的“应用进程管家”：常驻托盘、静默运行，自动记录每个应用启动后带出来的进程；应用主进程退出后，按配置的延迟把仍然存活的残留进程清理掉，把内存和 CPU 还给你。

痛点很具体：行情软件、IM、下载器、游戏启动器在关掉主窗口后，往往还有若干附属进程在跑（典型例子是同花顺的 `hxdaemonprocess.exe`，常常一挂一整天）。手动去任务管理器里找、逐个结束既麻烦又容易漏，本工具把这件事自动化。

- 平台：Windows 11（Windows 10 亦可）
- 运行时：Python 3.12（打包版无需安装 Python）
- 依赖：`psutil`、`pystray`、`Pillow`（打包后已内置）
- 交付形态：单进程桌面程序，关闭窗口即收进托盘，重复启动只会唤出已有窗口

## 一、它做什么

1. 应用启动后，自动把它带出来的进程归到一个“进程组”；
2. 主进程消失后，等一个可配置的延迟（默认 2 秒），把组内残留进程结束掉；
3. 全过程写入本地日志，界面里用中文白话实时展示，可查询、可导出。

## 二、快速开始

### 2.1 双击 exe（推荐）

1. 打开 `dist\铲屎官\铲屎官.exe`（整个 `铲屎官` 文件夹一起拷走即可，免安装）；
2. Windows 会弹一次 UAC，点“是”；
3. 窗口打开后即开始监护，右上角显示“监护中”；
4. 点关闭按钮 × 不会退出，而是收进系统托盘继续静默运行；
5. 托盘图标右键：打开面板 / 暂停监护 / 退出。

数据都放在 **exe 旁边的 `data` 目录**（`config.json`、`chanshiguan.db`、`exports`）。这个位置在 1.4.1 起固定为 exe 同级；如果你之前用旧版本，启动时会自动把旧的 `_internal\data` 整体迁移过来，历史日志不会丢。

想让开机就有（推荐，登录即启动、静默提权）：

```powershell
# 管理员 PowerShell 中执行一次
& .\scripts\install_autostart.ps1
# 取消：& .\scripts\uninstall_autostart.ps1
```

它会创建一个登录触发的计划任务「铲屎官」，运行级别为最高权限，登录后第一批启动，不弹 UAC。

### 2.2 从源码运行

```powershell
cd E:\Codes\chanshiguan

# 首次准备
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 以管理员身份启动界面
powershell -ExecutionPolicy Bypass -File scripts\run_as_admin.ps1
```

或者双击项目根目录的 `启动铲屎官.bat`。

### 2.3 重新打包 exe

```powershell
& .\scripts\build_exe.ps1
# 产物：dist\铲屎官\铲屎官.exe（单文件启动器 + _internal 依赖目录）
```

### 2.4 开机自启

双击仓库根目录的 `安装开机自启.bat`，UAC 弹窗确认后即可。它会注册一个「登录时」触发、以最高权限运行的计划任务，登录后不弹 UAC 直接进入托盘。

取消自启：`powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Remove`。

**脚本编码约定（改脚本前必读）**

| 文件类型 | 编码 | 原因 |
| --- | --- | --- |
| `*.bat` | GBK（ANSI）、无 BOM、`chcp 936` | 中文 Windows 的 cmd 用 GBK 解析。若存成 UTF-8 再 `chcp 65001`，代码页切换会让行边界错位，中文注释的后半截被当成命令执行，报“不是内部或外部命令” |
| `*.ps1` | UTF-8 **带 BOM** | PowerShell 5.1 只有见到 BOM 才按 UTF-8 解码；无 BOM 会按 ANSI 读，中文提示全部乱码 |

这条约定由验收项 AC-23 自动检查，编码被改坏时验收会直接失败。

### 2.5 命令行模式（调试用）

```powershell
.\.venv\Scripts\python.exe -m chanshiguan --check        # 环境自检
.\.venv\Scripts\python.exe -m chanshiguan --duration 60  # 跑 60 秒后退出
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--config PATH` | 指定配置文件，默认 `<数据目录>/config.json` |
| `--data-dir PATH` | 指定数据目录，默认程序目录下 `data/` |
| `--duration SEC` | 运行指定秒数后自动退出（自动化验收用） |
| `--allow-non-admin` | 非管理员下显式降级运行，日志标记 `degraded` |
| `--show` | 启动时直接显示窗口（默认也显示，便于首次使用） |
| `--gui-self-test` | 界面自检：构建组件、启动引擎、写入一条 `agent_start` 后退出 |
| `--no-panel` / `--quiet` | 控制台模式：不显示交互面板 / 不实时打印事件 |

## 三、界面

界面是一个深色仪表盘，左侧导航，右侧内容，全部为中文白话。

- **实时概览**：正在监护几个应用、共关联多少进程、今天清理了多少；
- **工作日志**：'开始监护「X」 · PID 1234'、'「X」主进程已退出，即将清理残留'、'清理「X」· 已正常关闭'，按 重要/全部/清理/异常 过滤，可导出 CSV、可清空视图；
- **进程视图**：当前在册的进程树（应用 → 成员进程 → PID → 归属依据）；
- **功能配置**：展示当前生效配置；**应用子进程**区块可直接添加、停用、删除规则（应用名 + 子进程名，可选目录），保存后立即生效；高级规则仍可“打开配置文件”编辑；
- **关于**：版本、单进程说明、“关闭窗口不退出”的提示。

关闭窗口 = 隐藏到托盘；真正退出请在托盘菜单选“退出”。

## 四、工作原理

### 4.1 归属判定（按优先级）

1. **排除/保护**：铲屎官自身、Windows 系统进程、全局排除列表 → 不建组、不清理。
2. **是否值得建组**：只监护“用户手动打开、有可见窗口”的应用（`only_interactive_apps`）；后台服务、更新程序、计划任务不会被建组。
3. **父子进程树**：父进程已在某个组里 → 子进程直接入组（依据 `tree`）。
4. **目录同源**：进程入口文件位于组根目录之下（含多层子目录）→ 入组（依据 `dir`）。
5. **手动关联规则**：进程名/路径命中某条规则，且规则的主进程正是该组根 → 入组（依据 `rule`）。
6. 以上都不命中 → 作为新应用的根建组；若不满足建根条件（系统目录、无窗口、监护范围外等），标记为不监护。

### 4.2 几个关键判定

- **只认“有界面”的应用**：每轮枚举可见顶层窗口，只有拥有窗口的进程才能当组根。这样启动后台服务、更新程序时不会凭空建组，退出时也就不会误清理。窗口晚出现的应用，下一轮会自动补建组。
- **应用入口取"真实入口"**：对 `python.exe`、`node.exe` 这类解释器，`exe` 路径不代表应用位置，因此会从命令行里取出脚本文件作为入口，再取所在目录。否则一切用解释器跑的程序都会被误判为同一目录。
- **解释器启动器**：Windows 上 venv 的 `python.exe` 会先起一个同名、同命令行的子进程再退出。若不识别，父进程退出会被当成“主进程结束”，把真正干活的进程当残留杀掉。因此父子同名且命令行完全一致时，父进程判定为启动器，不建组；若已建组则把组根移交给子进程。
- **启动器白名单**：`explorer.exe`、`cmd.exe`、`hexinlauncher.exe` 等不作为组根，其子进程视为独立应用。没有这一层，从桌面启动的所有程序都会被绑到 `explorer.exe` 名下。
- **同源护栏**：根目录不能是盘符根（如 `D:\`），层级过浅不生效；候选进程相对根目录的层级受 `directory_origin_max_depth` 限制（默认 3 层）。避免把整个盘或整个用户目录纳入。
- **同类实例护栏**：入口与命令行都和组根完全一样的进程，是同一程序的另一个独立实例（用户又开了一份浏览器/小工具），不算残留，既不并入组也不清理。名字相同但命令行不同（如浏览器渲染进程）仍按残留处理。
- **解释器根护栏**：`python -m xxx` 这类拿不到脚本路径的进程，入口目录是解释器安装目录，本组整体禁用目录同源，避免把 `D:\Program Files\Python` 下所有程序一网打尽。
- **可见窗口护栏**：清理前逐个检查，**仅对"同目录依据"的成员**生效——它此刻如果还有可见窗口，说明可能是用户单独开着的别的程序，跳过并记 `has_window`。**父子依据与手动规则依据的成员不受这条豁免**：它们是被监护应用自己的附属进程，哪怕带窗口（例如同花顺的 `hexinhelper.exe`）也要随主进程一起清理，否则会被当成"还没退"一直留在系统里。
- **PID 复用防护**：所有成员都记录 `pid + 创建时间`，创建时间对不上就视为新进程，绝不按旧身份结束。

### 4.3 单实例

用命名互斥量（`Local\ChanshiGuan.Singleton`）保证同一会话只有一个常驻实例。重复双击时，第二个进程只把已有窗口唤到前台，然后以退出码 0 结束，不会出现第二个引擎、也不会重复清理。

### 4.4 清理流程

主进程消失 → 组状态转为 `pending_cleanup` → 等待 `cleanup_delay_seconds` → 用当前这一轮的进程快照收拢窗口期内出现的归属进程（同类实例除外）→ 对每个成员：入口与命令行同组根相同则跳过；**同目录依据且此刻有可见窗口**才跳过；其余先尝试向可见窗口发 `WM_CLOSE` 优雅关闭，超时后 `terminate`，仍不退出则 `kill` → 写日志并归档组。被跳过的进程会回到未判定状态，下一轮重新评估归属。

### 4.5 单进程约束

铲屎官代码中不出现 `subprocess` / `multiprocessing` / `os.system` / `os.spawn*` 等任何创建子进程的调用，`--check` 会用 AST 扫描全部源码验证；验收里还有运行时检查：启动期间其子进程数量必须为 0。

### 4.6 增量扫描

进程的属性（路径、父进程、创建时间、进程名）在一个进程的整个生命周期内都不会变，所以没必要每 1.5 秒把所有进程重读一遍：

1. 每轮只调一次 `EnumProcesses` 拿 PID 列表，约 **0.03 ms**；
2. 只为"上一轮没见过的 PID"读属性（`Toolhelp` 拿父进程和进程名，`GetProcessTimes` 拿创建时间，`QueryFullProcessImageNameW` 拿完整路径）；
3. 正在被监护的 PID（组成员与组根）每轮额外重读一次创建时间，用来识别 PID 复用——24 个进程约 **0.1 ms**；
4. 每 40 轮做一次全量重建兜底自愈，代价被摊薄；
5. 排除判定与建根判定按 `pid + 创建时间` 缓存，只有组结构变化（建组/归档/组根移交）时才整体失效重算。

关键安全点：终止进程时 `terminate_process` 会**独立重读一次创建时间**再动手，因此即使缓存出现偏差，也不可能杀错进程。

## 五、配置

配置文件默认 `data/config.json`，首次运行自动生成。界面“功能配置”页提供“打开配置文件”；**修改后点“重新加载”或重启生效。**

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `require_admin` | `true` | 非管理员时是否拒绝启动监护 |
| `adopt_existing_on_start` | `true` | `true`：启动首轮就把已在运行的进程纳入判定，之后每轮持续梳理全系统；`false`：只监护启动后新出现的进程 |
| `only_interactive_apps` | `true` | 只把拥有可见窗口的进程作为组根（即“用户手动打开的应用”）；`false` 则所有新进程都建组 |
| `scope_paths` | `[]` | 监护范围；为空表示全系统，填写目录则只监护入口位于这些目录的程序 |
| `ignore_windows_dir` | `true` | 是否忽略 `C:\Windows` 下的进程 |
| `enable_directory_same_origin` | `true` | 是否启用目录同源判定 |
| `directory_origin_max_depth` | `3` | 同源判定允许的子目录层级 |
| `cleanup_delay_seconds` | `2.0` | 主进程退出后的清理延迟 |
| `graceful_timeout_ms` | `600` | 优雅关闭等待时间 |
| `scan_interval_ms` | `1500` | 扫描间隔（毫秒）。调小响应更快但更耗 CPU，调大更省电 |
| `bind_rules_after_main_exit` | `true` | 主进程退出后、清理前的窗口期内，是否继续用手动规则绑定新进程 |
| `launcher_whitelist` | 见文件 | 不作为组根的启动器/外壳进程 |
| `protected_processes` | 见文件 | 系统进程，永不建组、永不清理 |
| `global_exclusions` | `explorer.exe`、`dwm.exe` | 用户可编辑的全局排除，支持通配符 |
| `app_exclusions` | `[]` | 组内独立排除：`{app, process, note}`，命中的成员留在组内但不清理 |
| `app_children` | 1 条示例 | **日常维护用**：`{app, children, dir, enabled, note}`，只写应用名和子进程名即可 |
| `manual_rules` | 2 条启用规则 | **高级写法**：`{id, main_name, main_path, target_name, target_path, enabled, note}`，与 `app_children` 合并生效 |

### 应用子进程（推荐）

大多数情况只需要回答一个问题：**这个软件退出时，哪些进程也该跟着走？**

```json
"app_children": [
  {
    "app": "hexin.exe",
    "children": ["hexinhelper.exe", "updater.exe"]
  }
]
```

就这样，两个字段。含义：`hexin.exe` 启动后，`hexinhelper.exe` 和 `updater.exe` 都算它的成员；`hexin.exe` 退出时一起清理。

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `app` | 是 | 主程序名，支持 `*` 通配（`hexin*.exe`）。写进程名或入口文件名都行 |
| `children` | 是 | 子进程名列表，支持 `*` 通配 |
| `dir` | 否 | 只有同一款软件装了两份（如 C 盘远航版 + D 盘同花顺）才需要填；填了之后主程序和子进程都必须在该目录下 |
| `enabled` | 否 | 默认 `true` |
| `note` | 否 | 备注，只用于展示 |

**界面里也能改**：功能配置页 → 应用子进程 → 填应用名、子进程（逗号分隔）、目录（可空）→ 添加规则。每行可停用或删除，保存后立即生效，不用重启。配置文件仍然是唯一事实来源。

只有下面这些情况才需要 `dir`：

```json
"app_children": [
  { "app": "happ.exe", "children": ["hxdaemonprocess.exe"], "dir": "C:\\同花顺远航版\\bin" },
  { "app": "hexin.exe", "children": ["hxdaemonprocess.exe"], "dir": "D:\\Program Files\\同花顺软件\\同花顺\\同花顺" }
]
```

两份软件各带一个同名的 `hxdaemonprocess.exe`，不填目录就会互相误伤，填了就各自隔离。

### 高级关联规则
| `log_retention_days` | `30` | 日志保留天数 |
| `keep_closed_groups` | `50` | 内存中保留的已归档组数量 |

### 手动关联规则示例

不同目录、也不是子进程的守护进程，只能靠规则绑定。本机装了两份同花顺，各带一个同名的 `hxdaemonprocess.exe`，因此规则必须同时限定主程序目录和目标文件目录，否则会把另一份的守护进程一起杀掉：

```json
[
  {
    "id": "ths-yuanhang-hxdaemon",
    "main_path": "C:\\同花顺远航版\\bin\\*",
    "target_name": "hxdaemonprocess.exe",
    "target_path": "C:\\同花顺远航版\\bin\\hxdaemonprocess\\*",
    "enabled": true,
    "note": "同花顺远航版（C 盘）守护进程，仅匹配 C 盘目录"
  },
  {
    "id": "ths-hexin-hxdaemon",
    "main_path": "D:\\Program Files\\同花顺软件\\*",
    "target_name": "hxdaemonprocess.exe",
    "target_path": "D:\\Program Files\\同花顺软件\\同花顺\\同花顺\\hxdaemonprocess\\*",
    "enabled": true,
    "note": "同花顺（D 盘）守护进程，仅匹配 D 盘目录"
  }
]
```

规则字段规则：填写的字段都必须命中（AND），未填的字段不限制；名称与路径均支持 `*`、`?` 通配，大小写不敏感。只写 `target_name` 不写路径是典型的误伤写法——同名进程在不同安装目录下会被当成同一个。

`app_children` 会被自动展开成这类规则（`id` 形如 `children-1-hexinhelper.exe`），所以两者可以共存：日常用 `app_children`，需要精确控制路径或多条件时再写 `manual_rules`。

### 资源占用

默认扫描间隔 1.5 秒。实测空载（约 200 个进程在跑、界面开着、无应用启停）：

| 指标 | 实测 | 验收阈值 |
| --- | --- | --- |
| 单轮扫描（含枚举、判定、落库、定时重建） | 中位 0.6–1.4 ms，峰值 4.5 ms（有进程启停的轮次），占空比约 0.04–0.10% | ≤ 20 ms / 1.5% |
| CPU（按单核算，持续采样） | 平均 0.00–0.39%，峰值 3.10% | 平均 ≤ 3% |
| 内存（私有工作集） | 平均 25.4–26.1 MB | ≤ 150 MB |
| 子进程数 | 0 | 0 |

峰值出现在"系统里刚好有新进程启动"的轮次：那一轮要多做一次 `Toolhelp` 快照（约 4.6 ms）来取新进程的父 pid 与进程名。

进程枚举各档实测对比（同机、约 200 个进程）：

| 方式 | 耗时 |
| --- | --- |
| `EnumProcesses`（仅 PID 列表） | 0.03 ms |
| 增量枚举（已缓存，稳态） | 0.04 ms |
| `psutil.process_iter`（5 字段，旧实现的基础） | 10.8 ms |
| 全量原生枚举（每 40 轮一次） | 7.8 ms |

## 六、已知限制

1. **跨进程注入、独立全局服务**：进程既不是应用子进程，又不在应用目录下，也无规则绑定，则无法判定归属，不会自动清理（日志标记为不监护）。这是设计边界，用 `app_children` 补一条规则即可。
2. **受保护进程**：即使管理员权限，个别系统级进程也无法结束，日志记录 `access_denied`，不阻塞其他清理。
3. **计划任务/Windows 服务**：由服务控制管理器拉起的进程不受本工具托管。
4. **不处理窗口内提示**：向残留进程发 `WM_CLOSE` 时，如果它弹了“是否保存”对话框，会在超时后被强制结束。默认只在主进程已退出后清理残留，一般无窗口。
5. **多用户会话**：按当前会话可见的进程工作，不跨登录会话。
6. **只监护有窗口的应用**：启动后完全隐藏、始终没有可见窗口的程序不会被建组；托盘程序重新显示窗口时会补建组。
7. **主窗口属于子进程的框架**：部分 Chromium/Electron 应用主进程无窗口，组根会落在持有窗口的子进程上；同目录残留仍能清理，跨目录的守护进程用 `app_children` 一条规则就能绑定。

## 七、目录结构

```
chanshiguan/
├─ chanshiguan/            # 程序包
│  ├─ gui.py               # 桌面仪表盘（Tkinter）
│  ├─ tray.py              # 系统托盘（pystray）
│  ├─ branding.py          # 图标绘制（Pillow，内存生成）
│  ├─ humanize.py          # 事件 → 中文白话日志
│  ├─ cli.py               # 命令行入口
│  ├─ engine.py            # 监护引擎（扫描、归属、清理）
│  ├─ ownership.py         # 归属判定纯函数
│  ├─ models.py            # 数据模型
│  ├─ paths.py             # 数据目录解析（exe 同级 data，含旧目录迁移）
│  ├─ config.py            # 配置
│  ├─ store.py             # SQLite 事件日志
│  ├─ panel.py             # 控制台交互面板
│  ├─ winutil.py           # Windows 能力封装（原生进程枚举、单实例、终止）
│  └─ diagnostics.py       # 自检 + 单进程静态检查
├─ gui_entry.py            # PyInstaller 打包入口
├─ tests/                  # 单元测试 + 样本程序
├─ scripts/                # 运行、打包与验收脚本
├─ docs/                   # 需求规格、验收标准、验收报告
├─ assets/icon.ico         # 应用图标
├─ dist/铲屎官/            # 打包产物（免安装）
├─ data/                   # 运行时配置与日志（自动生成）
├─ .venv/                  # 虚拟环境
├─ 启动铲屎官.bat           # 双击启动（自动请求管理员权限）
├─ requirements.txt
└─ README.md
```

## 八、验收

```powershell
# 单元测试
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .

# 端到端验收（真实启动/关闭进程，自动生成 docs/验收报告.md）
.\.venv\Scripts\python.exe scripts\acceptance.py

# 一键执行以上两项
& .\scripts\acceptance.ps1
```

当前结果：单元测试 75 项全部通过；端到端 27 项中 26 项通过，1 项（管理员权限）因执行环境为普通权限标记为“受限”，可在管理员环境复核。详见 `docs/验收报告.md`。

## 九、许可

MIT License，见 `LICENSE`。
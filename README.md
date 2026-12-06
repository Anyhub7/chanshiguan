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

### 2.0 安装到固定目录（推荐）

程序固定装在 `D:\Program Files\铲屎官`，和代码仓库、`dist` 打包目录彻底分开，重新打包不会影响已安装的程序与数据。

```powershell
# 管理员 PowerShell，仓库根目录执行
& .\scripts\install.ps1              # 复制程序、升级配置、更新计划任务并启动
& .\scripts\install.ps1 -NoStart     # 只安装/升级，不启动
& .\scripts\install.ps1 -SkipTask    # 不动计划任务
```

升级规则（不会丢东西）：

| 对象 | 升级时怎么处理 |
| --- | --- |
| `铲屎官.exe`、`_internal\` | 直接覆盖为当前版本；覆盖前先结束正在运行的旧实例 |
| `data\config.json` | **不覆盖**。只补齐新版本新增的字段，你改过的值、自定义规则、手写扩展键原样保留；文件损坏时先备份成 `config.json.broken-<时间戳>` 再重建 |
| `data\chanshiguan.db` | 原样保留，历史日志不因升级丢失 |
| 计划任务「铲屎官」 | 重新注册并指向新安装目录，登录时以最高权限启动 |

`data` 目录永远不参与镜像同步；`build_exe.ps1` 打包前备份、打包后还原它，`install.ps1` 复制程序时也显式排除它。

### 2.1 双击 exe（便携运行）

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

如果已经用 `install.ps1` 安装到固定目录，计划任务会一并被重注册并指向 `D:\Program Files\铲屎官\铲屎官.exe`，不需要再单独执行这一步。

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
- **工作日志**：'开始监护「X」 · PID 1234'、'「X」主进程已退出，即将清理残留'、'清理「X」· 已正常关闭'，**最新的一条始终在最上方**，按 重要/全部/清理/异常 过滤，可导出 CSV、可清空视图；
- **进程视图**：当前在册的进程树（应用 → 成员进程 → PID → 归属依据）；
- **功能配置**：展示当前生效配置；**应用子进程**区块可直接添加、停用、删除规则（应用名 + 子进程名 + 可选主目录）；**资源与日志**区块可直接改「空闲回收秒数」和「日志上限」，点保存立即生效；高级规则仍可“打开配置文件”编辑；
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

### 4.7 伴生服务（1.7.0）

有些应用会把功能放进 Windows 服务里：启动时由 `services.exe` 拉起一个服务进程，退出时却忘了停掉，服务就一直留在系统里。这类进程有三个特点：父进程是 `services.exe`（父子关系早就丢了）、没有可见窗口（建不了组）、往往也不在主程序目录下（目录同源也抓不到）。

但手动（`manual`）启动的服务不会自己跑起来，一定是某个东西拉起了它。所以铲屎官对它们单独走一条判定链：

**闸 1 —— 能不能管**（`ownership.service_guard`）：启动类型必须是“手动”；程序不能落在 `C:\Windows`、Defender 目录；服务名或路径不能命中硬保护关键词（Defender、SecurityHealth、BITS、Windows Search、FlexNet、ClickToRun 等）；不能命中用户的 `service_exclusions`。`C:\Windows` 下的手动服务占绝大多数，这一条等于把系统自带服务整体排除在外。

**闸 2 —— 归给谁**（`ownership.service_bind_tier`），按可信度从高到低：

| 依据 | 条件 | 是否看时间 |
| --- | --- | --- |
| `same_root` | 服务程序与主程序在同一安装根（含多级子目录） | 不看 |
| `same_vendor` | 两边的“厂商目录词”一致（如 `C:\ProgramData\Nutstore` 对 `C:\Program Files\Nutstore`） | 不看 |
| `window` | 服务首次出现时刻与主程序启动时刻相差在 `service_bind_window_seconds` 内 | 看 |

取命中的最高一档；**同一档命中两个及以上应用组就放弃绑定**（记 `service_ambiguous`），宁可不清理也不误绑。

清理时不是 `terminate`，而是通过 `ControlService(SERVICE_CONTROL_STOP)` 发送正规停止指令并等待 `service_stop_grace_seconds`：直接强杀会被服务的“故障恢复”策略判成崩溃并自动重启，反而清不干净。只有开启 `service_force_stop` 才会在停止超时后降级强杀，默认关闭。

成本控制：服务宿主进程（`services.exe` 的直接子进程）在常规归属判定里被整体跳过；只有当陪伴进程里**出现了新的服务 PID**时才枚举一次服务表（`EnumServicesStatusExW`，实测 1.3 ms / 114 条），然后每条新候选查一次详情（约 1 ms）。没有新服务时这一段完全不执行；`psutil.win_service_iter()` 那种逐条枚举（241 ms）在运行期一次都不用。

## 五、配置

配置文件默认 `data/config.json`，首次运行自动生成。界面“功能配置”页提供“打开配置文件”；**修改后点“重新加载”或重启生效。** 升级打包（`scripts/build_exe.ps1`）会先把 `data` 备份再还原，配置与历史日志不会因为换版本丢失。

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
| `idle_trim_seconds` | `600` | 界面收进托盘后每隔多少秒回收工作集；`0` 关闭 |
| `bind_rules_after_main_exit` | `true` | 主进程退出后、清理前的窗口期内，是否继续用手动规则绑定新进程 |
| `launcher_whitelist` | 见文件 | 不作为组根的启动器/外壳进程 |
| `protected_processes` | 见文件 | 系统进程，永不建组、永不清理 |
| `global_exclusions` | `explorer.exe`、`dwm.exe` | 用户可编辑的全局排除，支持通配符 |
| `app_exclusions` | `[]` | 组内独立排除：`{app, process, note}`，命中的成员留在组内但不清理 |
| `app_children` | 2 条示例 | **日常维护用**：`{app, children, dir, enabled, note}`，通常只写应用名和子进程名 |
| `manual_rules` | 空 | **高级写法**：`{id, main_name, main_path, target_name, target_path, enabled, note}`，与 `app_children` 合并生效 |
| `service_companion_mode` | `auto` | 伴生服务：`off` 不处理 / `suggest` 只记日志 / `auto` 自动纳管并在应用退出时正规停止 |
| `service_bind_window_seconds` | `10.0` | 时间窗口档位：服务与该应用启动相差多少秒内视为伴生 |
| `service_stop_grace_seconds` | `2.0` | 发送停止指令后等待服务真正停下的秒数 |
| `service_force_stop` | `false` | 停止超时后是否降级强杀；默认否（强杀会触发服务自动重启） |
| `service_exclusions` | `[]` | 伴生服务排除名单，填服务名或路径，支持通配符；被多个程序共用的服务建议加进来 |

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

`dir` 留空时，铲屎官按「与主程序同一安装根」判断归属：子进程装在 `bin`、`plugin`、`升级` 等任意层级子目录里都能认出来，两套同名软件（C 盘远航版 + D 盘同花顺）也不会互相误绑。

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `app` | 是 | 主程序名，支持 `*` 通配（`hexin*.exe`）。写进程名或入口文件名都行 |
| `children` | 是 | 子进程名列表，支持 `*` 通配 |
| `dir` | 否 | **程序主目录**：填到安装根即可，其下各级子目录都算；也可直接填主程序 exe 路径，会自动取所在目录 |
| `enabled` | 否 | 默认 `true` |
| `note` | 否 | 备注，只用于展示 |

**界面里也能改**：功能配置页 → 应用子进程 → 填应用名、子进程（逗号分隔）、主目录（可空）→ 添加规则。每行可停用或删除，保存后立即生效，不用重启。配置文件仍然是唯一事实来源。

同一款软件装了两份时，各写一条、各填主目录：

```json
"app_children": [
  { "app": "happ.exe", "children": ["hxdaemonprocess.exe"], "dir": "C:\\同花顺远航版" },
  { "app": "hexin.exe", "children": ["hexinhelper.exe", "hxdaemonprocess.exe"], "dir": "D:\\Program Files\\同花顺软件" }
]
```

只填到「同花顺软件」这一级即可，不用管 `hexinhelper.exe` 实际藏在第几层子目录。

自动判定安装根的规则（`dir` 留空时生效）：

1. 取主程序所在目录的上一层作为安装根；
2. 若上一层是容器目录（`Program Files`、`Program Files (x86)`、`ProgramData`、`AppData`、`Users`、`Windows`、盘符根等），则退回主程序所在目录；
3. 若连主程序所在目录都是容器（exe 直接放在 `Program Files` 下），判定为「无法确定安装根」，退化为只按名称匹配。

### 高级关联规则
| `log_retention_days` | `30` | 日志保留天数 |
| `max_log_mb` | `50` | 日志库体积上限（MB），超出后按最旧优先清理并压缩；`0` 不限制 |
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
| 内存（带界面稳态工作集） | 46–49 MB | ≤ 150 MB |
| 内存（托盘静默、已回收工作集） | 6–9 MB | — |
| 子进程数 | 0 | 0 |

峰值出现在"系统里刚好有新进程启动"的轮次：那一轮要多做一次 `Toolhelp` 快照（约 4.6 ms）来取新进程的父 pid 与进程名。

**内存会不会一直涨？** 不会。带界面的实例连续运行 12 分钟（含 11 次应用启停、173 条事件），工作集 45.6 → 46.5 MB，句柄 273 → 275，线程 9–11；另有一台运行 1.77 小时的实例，3 分钟内工作集稳定在 62.8 MB、句柄 367 零变化。都属于"启动后爬到平台"，没有随时间的单调增长。

**还能更低**：界面收进托盘后，每 `idle_trim_seconds`（默认 600 秒）把工作集交还系统一次，实测静默时工作集可落到 6–9 MB；再次打开界面时按需换页，只有几十毫秒的差异。不需要这个行为就把 `idle_trim_seconds` 设为 `0`。两个数值都能在界面「功能配置 → 资源与日志」里直接改并保存。

### 日志会不会越写越大

不会，三层限制叠加：

1. **按天清理**：超过 `log_retention_days`（默认 30 天）的事件启动时删除；
2. **按体积封顶**：日志库超过 `max_log_mb`（默认 50 MB）时，按最旧优先删除到 60% 以内，然后 `VACUUM` 把磁盘空间真正还给系统（不是只删行、文件还占着）；
3. **界面另有一层**：工作日志视图是 1200 条的环形缓冲，满了自动丢最旧的，不会无限增长。

清理动作在启动时执行一次，之后每满 200 条写入或每小时最多再检查一次，避免整理本身影响监护。当前体积在「功能配置 → 资源与日志」里直接显示，例如 `1.2 MB / 50 MB`。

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
3. **伴生服务的边界**：只处理“手动启动 + 非系统目录 + 非保护名单”的服务，且必须能判定归属（同一安装根 / 同一厂商目录 / 启动时间窗口）。共用服务（如多个程序都依赖的驱动服务）建议加进 `service_exclusions`；同时符合两个应用的会主动放弃绑定（记 `service_ambiguous`）。非手动启动（自动/禁用）的服务一律不碰。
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
│  ├─ ownership.py         # 归属判定纯函数（含伴生服务两道闸）
│  ├─ services.py          # Windows 服务枚举/详情/正规停止（Win32）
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

# 长跑资源探针（默认 12 分钟，可加 --trim 600 观察空闲回收）
.\.venv\Scripts\python.exe scripts\mem_probe.py --minutes 12

# 一键执行以上两项
& .\scripts\acceptance.ps1
```

当前结果：单元测试 109 项全部通过；端到端 38 项中 36 项通过，1 项（AC-13 管理员权限）因执行环境为普通权限标记为“受限”，1 项（AC-32 固定安装目录与计划任务）**不通过**——本机安装目录仍是 1.6.2，尚未执行管理员覆盖安装，配置缺少新增的 5 个伴生服务字段；在管理员 PowerShell 执行 `scripts\install.ps1` 后即可复核通过。详见 `docs/验收报告.md`。

## 九、许可

MIT License，见 `LICENSE`。
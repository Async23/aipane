# aipane

[![CI](https://github.com/Async23/aipane/actions/workflows/ci.yml/badge.svg?style=flat-square)](https://github.com/Async23/aipane/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Async23/aipane?style=flat-square)](https://github.com/Async23/aipane/releases/latest)
[![Platform](https://img.shields.io/badge/macOS%20%7C%20zsh%20%2B%20tmux-Cross--OS%20Skills-334155?style=flat-square)](docs/ghostty-tmux-workstation.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

[English](README.md) · **简体中文** · [Agent Skills 目录](skills/README.md) · [Ghostty + tmux 工作台文档](docs/ghostty-tmux-workstation.md) · [会话恢复与发布机制](docs/recovery-runtime.md)

面向日常多 AI CLI 并行工作流的编排与治理套件：基于运行时证据的活动态判定、崩溃安全的原地会话恢复、零索引跨工具转录检索、孤儿 MCP/无头浏览器清理、可选的 **Ghostty + tmux 工作台**，以及可独立安装的中文 `aip-*` Agent Skills。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workstation-overview-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workstation-overview-light.svg" />
  <img alt="aipane Ghostty + tmux 多 Agent 工作台总览（合成演示数据）" src="docs/assets/workstation-overview-light.svg" width="100%" />
</picture>

## 交互演示

![aipane 工作流演示：多 Agent 窗格编排、pane 级子集广播、零索引跨工具检索、Cmd+Opt+P 会话拾取、ai-restart 崩溃安全恢复与进程清理预演（合成演示数据）](docs/assets/demo.gif)

## 快速上手（按需渐进接入）

按实际需求选用任意一层；除非你主动在个人配置里 `include` / `source`，否则不会改动现有的 `~/.tmux.conf` 或 Ghostty 配置：

### 1. 仅安装独立 Agent Skills（跨系统即装即用，无需 zsh / tmux）

将 16 个可独立安装的通用工作流技能（[aip-quiz](skills/aip-quiz/SKILL.md)、[aip-anchor](skills/aip-anchor/SKILL.md)、[aip-bye](skills/aip-bye/SKILL.md)、[xQc with QC](skills/aip-xqc-with-qc/SKILL.md)、`aip-cold-critique`、`aip-postmortem`、`aip-semantic-residue-review`、`aip-first-principles`、`aip-readme-governance` 等）直接装入 Claude Code、Codex、Cursor 或 Antigravity：

```bash
npx skills add Async23/aipane

# 或按需安装单个独立技能：
npx skills add Async23/aipane --skill aip-cold-critique
```

#### 多渠道联网搜索

运行 [`aip-web-search`](skills/aip-web-search/SKILL.md) 离线查看本机配置和已接入的操作。按渠道调用时只请求选中的一家，是否并行检索或换源由当前 Agent 决定。各家可能分别计费。

用 `aip-web-search deepseek search "RFC 9309" --count 3 --dry-run` 预览请求。去掉 `--dry-run` 后，`response` 保留脱敏后的上游数据，包括原顺序、重复链接和各个文本字段。

图中实线表示可选路径，金色虚线表示按需续期。图下方的 Kimi → DeepSeek 顺序仅适用于旧版自动读页。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="skills/aip-web-search/assets/architecture-dark.png">
  <img src="skills/aip-web-search/assets/architecture-light.png" alt="搜索技能指导当前 Agent 启动 aip-web-search。五家服务直连，Google 通过本机 Antigravity 搜索。" width="100%">
</picture>

[安装与示例](skills/aip-web-search/references/usage.md) · [接口和权限说明](skills/aip-web-search/references/architecture.md)

### 2. CLI 与 zsh 工具集（`ai`、`aipane-sessions`、`killmcp`、`killrod`）

克隆仓库并运行幂等安装脚本（可先加 `--dry-run` 预览将创建的软链与 `.zshrc` 变更）：

```bash
git clone https://github.com/Async23/aipane.git ~/.aipane
~/.aipane/install.sh --zshrc
source ~/.zshrc
```

装好后可立即体验跨 8 个编程 CLI 的零索引本地会话检索与进程清理预演：

```bash
aipane-sessions list --limit 10   # 列出本机近期 Claude/Codex/dsh/Grok/Pi/Kimi/Antigravity/MCode 会话
killmcp --dry-run                 # 预览过期或孤立的 MCP 辅助进程（不实际终止）
killrod --dry-run                 # 预览残留的 Rod 与 Playwright 无头浏览器进程
ai cxp --layout main-left         # 一键切分三窗格：Claude Code + Codex + Pi
ai -r x                           # 挑选并恢复 Codex 会话（8 个工具代号通用）
```

> [!TIP]
> 如果只想把独立命令行工具（`aipane-sessions`、`aipane-cleanup`、`aipane-doctor`）软链到 `~/.local/bin` 而不写入 `.zshrc`，直接执行 `~/.aipane/install.sh` 即可。后续更新运行 `git -C ~/.aipane pull --ff-only && ~/.aipane/install.sh`。

### 3. 可选：Ghostty + tmux 多 Agent 工作台

需要 `Cmd` 快捷键桥、pane 级子集广播、带实时活动脉冲的多行窗口标签栏，以及 `Cmd+Opt+P` 跨会话拾取弹窗时，按需引入两份公开配置片段即可，详见下方 [可选：Ghostty + tmux 工作台](#可选ghostty--tmux-工作台)。

## 架构与工程设计

`aipane` 把多 AI CLI 并行工作流按有状态系统工程来组织，而不是零散的 shell 别名集合：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
  <img alt="aipane 系统架构图：8 个 AI CLI、生命周期与运行时证据适配层、工作台编排、崩溃安全恢复、零索引会话检索与治理技能" src="docs/assets/architecture-light.svg" width="100%" />
</picture>

- **基于运行时证据的活动态判定（[`lib/agent_activity.py`](lib/agent_activity.py)、[`integrations/`](integrations/README.md)）**：面向 8 个异构 CLI 将 tmux 快速展示标记与权威运行态证据解耦，对外统一输出 `busy` / `idle` / `unknown`，仅在显式修复路径下物化新投影。
- **可验证的重启契约与原子发布回滚（[`lib/recovery_plan.py`](lib/recovery_plan.py)、[`docs/recovery-runtime.md`](docs/recovery-runtime.md)）**：将破坏性窗格重启封装为带 SHA-256 摘要与窗格守卫的 version 2 计划；执行器先原子落盘恢复意图再替换窗格，强制校验单写者会话唯一性，并配套只读运行副本的测试门禁与 `current` / `previous` 原子回滚（`bin/aipane-release`）。
- **零索引跨工具会话检索与独立 Skills（[`bin/aipane-sessions`](bin/aipane-sessions)、[`skills/`](skills/README.md)）**：不常驻索引进程即可统一查询 8 个编程 Agent 的本地会话历史，并附带 16 个可独立安装的通用工作流 Skill。
- **契约测试与隔离 tmux 实机验证（[`tests/`](tests/)）**：覆盖活动态契约、重启计划校验、重试与 pending 意图状态机、发布回滚与独立 tmux 服务实测的 Python / Shell / Node 自动化测试套件。

## 功能

| 命令 / 表面 | 说明 |
|---|---|
| `ai [--new\|-n] [--layout\|-l <layout>] <tools_string> [tool_args...]` | 直接启动一个 AI CLI，或在 tmux 窗格中编排多个 CLI |
| `ai [--new\|-n] [--layout\|-l <layout>] all [--days <N>] [--full] [--refresh] [--include-hidden]` | 基于本机近期历史的单屏多选启动器：快速勾选常用（或手动精确指定）Agent + 模型组合并切分 tmux 窗格启动 |
| `ai [--new\|-n] -r <tool> [session-id]` | 从列表挑选或直接传入会话 ID，恢复任一工具的会话 |
| `aipane-sessions <list\|find\|read\|yank\|open>` | 无后台索引查询、检索、导出、复制或在 Markdown 阅读器中打开 8 个 AI CLI 的本地会话 |
| `killmcp [options]` | 清理过期、已分离或孤立的 MCP 辅助进程 |
| `killrod [options]` | 强制清理匹配的 Rod/Leakless 浏览器进程和 Playwright `chrome-headless-shell` 进程 |
| 可选 Ghostty + tmux 工作台 | Cmd↔tmux 键位桥、pane 级广播、窗口标签多行、`Cmd+Opt+P` 会话拾取器（**不会**被 `init.zsh` 加载） |
| `skills/`（`aip-*`） | [21 个中文 Agent Skills](skills/README.md)，包括用于会话检索、CLI 升级、主题、技能同步与更新的 5 个工作台配套技能，以及 16 个独立工作流技能。 |

> [!WARNING]
> 默认配置下，部分 `ai` 启动器（`c`、`x`、`g`、`k`）会附加免确认参数（`--dangerously-skip-permissions`、`--yolo`、`--always-approve`、`--auto`），清理命令会终止匹配进程。若希望保留各工具默认的交互式权限确认，请在 `source ~/.aipane/init.zsh` 前粘贴下方 [可选配置](#可选配置) 中的安全模式覆盖项；不确定清理范围时先执行 `killmcp --dry-run` / `killrod --dry-run`。

## 依赖

- macOS 和 zsh（供 `init.zsh` 与工作台脚本使用；独立 `skills/` 不限操作系统）
- `~/.local/bin` 已加入 `PATH`（供 `./install.sh` 软链的 CLI 工具使用）
- tmux：供多工具 `ai` 调用，以及使用 `--new` 或 `--layout` 时使用（交互弹窗需安装 `fzf`）
- 按需安装你实际使用的 AI CLI：Claude Code（`claude`）、Codex（`codex`）、dsh-TUI（`dsh-tui`）、Grok（`grok`）、Pi（`pi`）、Kimi Code（`kimi`）、Antigravity CLI（`agy`）或 MiniMax Code（`mcode`）

`ai x` 这类单工具调用默认在当前 shell 中运行；未使用 `--new` 或 `--layout` 时不依赖 tmux。

## 可选配置

在 `~/.zshrc` 中、`source ~/.aipane/init.zsh` **之前**设置环境变量覆盖。

若希望**保留各 CLI 默认的交互式权限确认提示**（安全模式）：

```bash
export AIPANE_CLAUDE_LAUNCH_CMD="claude"
export AIPANE_CODEX_LAUNCH_CMD="codex -c check_for_update_on_startup=false"
export AIPANE_GROK_LAUNCH_CMD="grok"
export AIPANE_KIMI_LAUNCH_CMD="kimi"
```

内置默认值（可按工具单独覆盖）：

```bash
export AIPANE_CLAUDE_LAUNCH_CMD="claude --dangerously-skip-permissions"
export AIPANE_CODEX_LAUNCH_CMD="codex --yolo -c check_for_update_on_startup=false"
export AIPANE_DSH_LAUNCH_CMD="dsh-tui"
export AIPANE_GROK_LAUNCH_CMD="grok --always-approve"
export AIPANE_PI_LAUNCH_CMD="pi"
export AIPANE_KIMI_LAUNCH_CMD="kimi --auto"
export AIPANE_AGY_LAUNCH_CMD="agy"
export AIPANE_MCODE_LAUNCH_CMD="mcode"
```

加载这些覆盖值后，`ai --help` 会显示实际生效的启动命令。自定义 Codex 启动命令时建议保留 `-c check_for_update_on_startup=false`，原因见 [Codex 活动状态上报说明](docs/tmux-window-wrap.md#codex-launcher-and-activity)。可选的启动前模型菜单及安装方式见 [Claude Code 模型菜单](docs/claude-model-picker.md)、[Antigravity CLI](docs/antigravity-integration.md)、[Pi 模型与思考档位菜单](docs/pi-model-picker.md) 和 [MiniMax Code 模型菜单](docs/mcode-integration.md#pre-launch-model-picker)。

`aipane-models` 可以用同一份本机清单维护 Claude Code、Pi 和 MiniMax Code 的模型。运行 `aipane-models sync --dry-run` 可预览要更新的文件。[共享模型清单与 `ai all` 路线配置](docs/model-inventory.md) 还介绍了如何让 `ai all` 识别 MiniMax 自定义提供方、Codex profile 和 dsh-TUI 插件声明的模型。

MiniMax Code 交互模式不接受权限 CLI 参数，默认 `auto`；若希望与其他启动器保持免确认一致，可在 `~/.minimax/config.yaml` 设置 `permissionMode: bypassPermissions`（详见 [MiniMax Code 集成](docs/mcode-integration.md)）。

## `ai` 启动器

工具键及其默认命令：

| 键 | 工具 | 默认命令 |
|---|---|---|
| `c` | Claude Code | `claude --dangerously-skip-permissions` |
| `x` | Codex | `codex --yolo -c check_for_update_on_startup=false` |
| `d` | dsh-TUI | `dsh-tui` |
| `g` | Grok | `grok --always-approve` |
| `p` | Pi | `pi` |
| `k` | Kimi Code | `kimi --auto` |
| `a` | Antigravity CLI | `agy` |
| `m` | MiniMax Code | `mcode` |

示例：

```bash
ai x                                      # 在当前 shell 中运行单个工具
ai x resume <session-id>                  # 向单个工具透传参数
ai x -- --help                            # 把类似 ai 选项的参数传给工具
ai --new x resume <session-id>            # 在新的 tmux 窗口或会话中运行

ai -r x                                   # 挑选要恢复的 Codex 会话
ai -r x <session-id>                      # 直接恢复指定的 Codex 会话
ai -n -r x <session-id>                   # 在新的 tmux 窗口或会话中恢复

ai all                                    # 按近期历史快速勾选常用 Agent + 模型组合并一并启动
ai --new all                              # 在新的 tmux 窗口中打开选中的全部窗格
ai all --days 7                           # 按近 7 天会话历史排序（默认 30 天）
ai all --full                             # 直接打开全部精确目录视图

ai cxdg                                   # 每个字符对应一个窗格
ai cxp                                    # 交互选择三窗格布局
ai cxp --layout main-right                # 跳过三窗格布局选择
ai -l columns cxp
ai --new cxdg
ai cc                                     # 重复的键会启动重复的工具
```

`ai -r` 是全部八个工具统一的恢复参数，沿用 `ai` 的启动配置。
恢复会话时，把 `-r` 放在工具代号前。放在代号后时，`ai` 会把 `-r` 原样传给该工具。
不传 ID 时，dsh、Grok 和 Antigravity 列出当前目录的本地 CLI 会话，另外五家打开各自的原生会话列表
（`ai -r m` 调用 `mcode --session`）。想要更短的命令，可运行一次
`ln -s "$AIPANE_ROOT/bin/aipane-resume" ~/.local/bin/air`，之后用 `air x` 或 `air d <会话ID>`。

`ai -r a` 会标出已打开的 Antigravity 会话，能定位时一并显示 tmux 窗格坐标，并阻止重复启动。
[Antigravity 启动器](docs/antigravity-integration.md#manual-resume) 能匹配原配置时，会直接沿用原模型、推理强度和调用路线。

`ai all` 默认按近 30 天（`--days N` 可调，按文件 mtime 缓存于 `$AIPANE_STATE_DIR/all/usage-cache.json`）的本机真实会话历史，在**单屏**里列出最常用的 `(Agent, 路线, 模型)` 精确组合，并为近 `N` 天未使用的已安装 Agent 各附 1 条默认项。每行可直接启动：`Tab` 多选（空格用于搜索）、`Ctrl+G` 一键勾选/清空每家最常用 1 个、`Ctrl+T`（或 `--full`）切换全部精确目录并保留已勾选项与当前搜索词、`Ctrl+O` 手动输入未入目录的 `<工具键>[:路线] <模型ID>`、`Ctrl+R`（或 `--refresh`）刷新目录与历史、`Enter` 直接启动，`Esc` 依次清空搜索 → 返回常用视图 → 取消（`Ctrl+C` 直接取消）。推理档位沿用各 harness 自身默认配置（Antigravity 取家族记住或默认变体），不改写单工具菜单记忆；未传 `--layout` 且最终恰好 3 格时跳过排版弹窗、直接使用 `auto`。

可用布局：

- `auto`：按窗格宽高比自适应网格，并跳过三窗格提示
- `main-left`、`main-right`：仅适用于恰好三个窗格的非对称布局
- `columns`、`rows`：每个工具独占一列或一行
- `1,2`、`2,1` 等自定义列数量；各数字之和必须等于工具数量

只有工具串包含一个工具时才能透传参数。多工具调用带额外参数会被拒绝，避免把不兼容参数同时发给多个 CLI。

在 tmux 内，窗格布局会直接在当前窗格内原地切分，不影响同窗口的其他窗格；使用 `--new` 可改为新建窗口。在 tmux 外，窗格调用会创建临时会话并自动 attach。

## 可选：Ghostty + tmux 工作台

为多 AI CLI 窗格准备的终端壳层。**不会**被 `init.zsh` 加载。个人字体/主题/TPM 仍放本机；公共片段只做 **include/source**。

| 部分 | 作用 |
|---|---|
| Ghostty Cmd 桥 | `Cmd+S` prefix；单次 `Cmd+T/W/D/[]/…`；`Cmd+I` 中央弹窗重命名；`Cmd+Opt+P` 打开交互式会话与窗格拾取器；`Cmd+Opt+Y` 复制当前窗格 AI 会话引用（`<agent>:<id>`）；`Cmd+Opt+Shift+Y` 进入本窗原地多格会话复制选格；`Cmd+Opt+O` / `Cmd+Opt+Shift+O` / `Cmd+Opt+K` 在固定 Markdown 阅读槽打开最后一条回复 / 完整会话，或另存为独立钉住快照；`Cmd+Opt+W` 进入本窗原地多格关闭选格 |
| Shift+Enter | tmux 里给 Codex 等稳定换行（→ Ctrl+J） |
| tmux workstation | 数字连按跳窗、zoom 保持导航、pane 级子集广播与无弹窗数字直选、pane 顶栏、256 色表（`prefix P`）、vi 复制 |
| window-wrap | 状态栏窗口标签最多 3 行换行，带下标 Agent 计数与活动脉冲 |
| copy-mode `Y` | 可选长截图，依赖 [tmux-shot](https://github.com/Async23/tmux-shot) |

### 1. 软链 CLI 与工作台可执行文件

```bash
~/.aipane/install.sh
aipane-doctor
```

窗口重命名与会话拾取弹窗要求 `PATH` 中存在 `fzf`。

### 2. 引入公共配置片段

**Ghostty**（`~/.config/ghostty/config`）— 保留个人字体/主题后追加 include：

```ini
config-file = /Users/YOU/.aipane/conf/ghostty-tmux.conf
```

**tmux**（`~/.tmux.conf`）：

```tmux
source-file ~/.aipane/conf/tmux-workstation.conf
source-file ~/.aipane/conf/tmux-window-wrap.conf
```

若 Ghostty 已在运行，用 **Cmd+Shift+,**（`reload_config`）重载配置，并在 tmux 中执行 `tmux source-file ~/.tmux.conf`。

| 路径 | 作用 |
|---|---|
| `install.sh` | 幂等软链安装器（支持 `--dry-run`、`--zshrc`） |
| `conf/ghostty-tmux.conf` | Cmd 桥 + Shift+Enter |
| `conf/tmux-workstation.conf` | prefix、键位、广播、状态栏样式 |
| `conf/tmux-window-wrap.conf` | 窗口列表多行 |
| `bin/aipane-doctor` | 只读检查安装与 Agent Activity 布线 |
| `bin/tmux-rename-window-popup` | 中央弹窗、稳定目标的窗口重命名 UI |
| `bin/tmux-session-picker` | 交互式 AI 会话与窗格拾取器弹窗（`Cmd+Opt+P` / `prefix+Q`） |
| `bin/tmux-session-pick` | 同窗口无弹窗空间多格 AI 会话复制选格控制器（`Cmd+Opt+Shift+Y` / `prefix+Y`，`f` 切换青色 `agent:sid` / 品红纯 `sid`） |
| `bin/tmux-close-pick` | 同窗口无弹窗空间多格关闭选格控制器（`Cmd+Opt+W` / `prefix+X`，含 AI/未知/全窗两步确认） |
| `bin/tmux-close-window-popup` | 中央弹窗、稳定目标的窗口关闭确认 |
| `bin/tmux-colour-palette` | 终端索引色表（`0–255`，深浅主题实机截图见 [`docs/ghostty-tmux-workstation.md`](docs/ghostty-tmux-workstation.md)） |
| `bin/tmux-window-jump` | 同数字连按、精确 index 的窗口选择器 |
| `bin/tmux-layout-cycle` | 3 态布局循环与 4+ 窗格列优先网格切换器（`prefix Space`） |
| `bin/tmux-pane-sync` | pane 级 `synchronize-panes` 子集广播与无弹窗数字直选控制器 |
| `bin/tmux-status-autohide` | 全局持久化的状态栏开关与可选自动隐藏状态机（`@aipane-status-auto-hide`） |
| `bin/tmux-window-wrap` | 渲染 CLI |
| `bin/aipane-activity` | Agent Activity CLI |
| `bin/aipane-sessions` | 零索引跨 Agent 本地会话检索、导出与 Markdown 阅读 CLI（`list` / `find` / `read` / `yank` / `open`） |
| `skills/aip-sessions/SKILL.md` | 面向 Agent 的 `aip-sessions` Skill（封装 `aipane-sessions` CLI） |
| `bin/ai-restart` | 原地安全重启并续接可恢复的 AI pane |
| `bin/aipane-restore-executor` | 带验证、重试和持久 pending 意图的恢复执行器 |
| `lib/recovery_plan.py` | 带版本号与摘要保护的重启计划契约 |
| [`integrations/`](integrations/README.md) | Agent 生命周期集成 |
| [`docs/ghostty-tmux-workstation.md`](docs/ghostty-tmux-workstation.md) | 工作台安装、256 色表截图与配置所有权说明 |
| [`docs/cheatsheet.md`](docs/cheatsheet.md) | 完整键位与鼠标操作速查 |
| [`docs/tmux-window-wrap.md`](docs/tmux-window-wrap.md) | 换行与 Agent Activity 说明 |

## 重启 AI Pane 与生命周期集成

- **原地安全重启（`ai-restart`）**：完整预览、失败记录处理与只读运行副本发布回滚（`bin/aipane-release`）统一见 [`docs/recovery-runtime.md`](docs/recovery-runtime.md)。
- **macOS 完成通知**：各 Agent 专属通知 App、点击跳回目标 tmux 窗格与提示音覆盖入口记录在 [`docs/agent-notifications.md`](docs/agent-notifications.md)。
- **dsh-TUI、Antigravity、MiniMax Code 与 Pi 集成**：活动态上报、精确会话恢复、启动前模型菜单与通知配置分别见 [`docs/dsh-integration.md`](docs/dsh-integration.md)、[`docs/antigravity-integration.md`](docs/antigravity-integration.md)、[`docs/mcode-integration.md`](docs/mcode-integration.md) 与 [`docs/pi-model-picker.md`](docs/pi-model-picker.md)。

## 进程清理

包装命令与统一清理引擎的对应关系：

```text
killmcp → aipane-cleanup mcp --verbose --session-age 18000
killrod → aipane-cleanup rod --force --verbose
```

建议先执行 dry run：

```bash
killmcp --dry-run
killrod --dry-run
```

直接调用方式：

```bash
./bin/aipane-cleanup [all|rod|mcp] \
  [--all|--force] [--max-age SECONDS] [--orphan-age SECONDS] \
  [--session-age SECONDS] [--dry-run] [--verbose|-v] [--help|-h]
```

默认的 `all` 模式执行 Rod 和 MCP 清理。`--session-age` 用于清理旧 AI 会话树下的 MCP 辅助进程。
在 `rod` 模式中，`--force` 会忽略进程年龄，选中所有匹配的 Rod/Leakless Chromium 进程以及所有匹配的 `ms-playwright/.../chrome-headless-shell` 进程。

清理操作记录在 `~/logs/aipane-cleanup.log`。可通过以下环境变量覆盖时间阈值：

- `AIPANE_ROD_MAX_AGE`（默认 `300`）
- `AIPANE_MCP_MAX_AGE`（默认 `21600`）
- `AIPANE_MCP_ORPHAN_MAX_AGE`（默认 `900`）
- `AIPANE_MCP_SESSION_MAX_AGE`（未设置时禁用）
- `AIPANE_TMUX_BIN`（可选的 tmux 显式路径）

## Agent Skills

[技能目录](skills/README.md)列出 16 个独立工作流技能和 5 个工作台配套技能。`aip-skill-sync` 用于比较各 Agent 的技能列表并补齐缺失入口。配套安装 `aip-skill-update` 后，可按原来源核对版本并更新技能。

```bash
# 通过 skills CLI 安装全部技能
npx skills add Async23/aipane

# 或按需安装单个独立技能
npx skills add Async23/aipane --skill aip-cold-critique
```

完整技能目录、逐项运行依赖、手动复制/软链方式与测试命令见 [skills/README.md](skills/README.md)。

## 项目结构

```text
.
├── .github/workflows/       # GitHub Actions CI（macOS 全量套件 + Linux 跨平台核心校验）
├── install.sh               # 幂等 CLI 与工作台软链安装脚本
├── init.zsh                 # zsh 入口
├── aipane.zsh               # 兼容入口
├── lib/                     # Agent Activity、会话检索、通知策略与重启计划契约
├── cmd/                     # ai/pane 与 kill* 命令
├── bin/                     # aipane-*、ai-restart 与 tmux-* 可执行文件
├── conf/                    # 可选 Ghostty + tmux 配置片段（不会被 init.zsh 加载）
├── integrations/            # 8 个 AI CLI 的生命周期与通知 Adapter
├── skills/                  # aip-* Agent Skills（完整索引见 skills/README.md）
├── scripts/                 # 可复现的合成 SVG 与演示 GIF 生成脚本
├── docs/                    # 工作台指南、键位速查、会话恢复机制、视觉资源与架构记录
└── tests/                   # zsh、POSIX sh、Python 与 Node 契约及隔离 tmux 测试
```

## 验证

GitHub Actions CI（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）会在 macOS 上运行完整的 zsh、POSIX sh、Node 与 Python/隔离 tmux 套件，并在 Linux 上运行跨平台核心与 Agent Skills 校验。本地运行全量验证：

```bash
zsh -n init.zsh aipane.zsh cmd/*.zsh lib/*.zsh tests/*.zsh
sh -n install.sh bin/aipane-cleanup bin/aipane-claude-activity bin/rod-cleanup bin/tmux-colour-palette bin/tmux-rename-window-popup bin/tmux-window-jump tests/*.sh
python3 -m py_compile lib/*.py scripts/generate-media.py

zsh -fc '
  source ./init.zsh
  type ai killmcp killrod
  for retired in codexx geminii oc; do
    (( $+functions[$retired] || $+aliases[$retired] )) && exit 1
  done
  ai --help >/dev/null
'

./tests/init-reload.zsh
./tests/ai-p-launches-pi.zsh
./tests/ai-contracts.zsh
./tests/aipane-cleanup-modes.sh
./tests/aipane-cleanup-contracts.sh

for f in tests/*.mjs; do node --experimental-strip-types --test "$f"; done
# 技能管理测试需要 Python 3.11+ 和 PyYAML 6
python3 -m unittest discover -s tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-cold-critique/tests -p 'test_*.py'
```

## 许可证

[MIT](LICENSE)

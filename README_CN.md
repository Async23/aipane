# aipane

面向日常 AI CLI 工作流的 zsh 工具集与 Agent Skills 套件：通过 tmux 窗格编排多个 AI 工具、清理相关进程、可选的 **Ghostty + tmux 工作台**（Cmd 键位桥、广播输入、窗口标签多行换行），以及一套中文 `aipane-*` Agent Skills。

[English README](README.md) | [Agent Skills 目录](skills/README.md) | [会话恢复与发布机制](docs/recovery-runtime.md)

## 架构与工程设计

`aipane` 把多 AI CLI 并行工作流按有状态系统工程来组织，而不是零散的 shell 别名集合：

```text
  7 个 AI CLI（Claude Code / Codex / dsh-TUI / Grok / Pi / Kimi / Antigravity）
        │
        ▼
  生命周期与证据适配层（integrations/ + lib/agent_activity.py）
        │  将 tmux 快速展示投影与运行时证据安全判定（busy / idle / unknown）分离
        ▼
  编排、恢复与检索层
    ├── ai / tmux 工作台       ：多窗格编排、pane 级子集广播、空间多格会话拾取
    ├── ai-restart + 执行器    ：带版本号与摘要校验的重启契约、单写者冲突检查、
    │                            持久化 pending 意图账本、只读运行副本原子回滚
    ├── aipane-sessions        ：零索引跨 7 个工具的本地会话检索与导出
    └── aipane-cleanup         ：支持 --dry-run 与存活阈值控制的孤儿 MCP/浏览器清理
```

- **基于运行时证据的活动态判定（[`lib/agent_activity.py`](lib/agent_activity.py)、[`integrations/`](integrations/README.md)）**：面向 7 个异构 CLI 将 tmux 快速展示标记与权威运行态证据解耦，对外统一输出 `busy` / `idle` / `unknown`，仅在显式修复路径下物化新投影。
- **可验证的重启契约与原子发布回滚（[`lib/recovery_plan.py`](lib/recovery_plan.py)、[`docs/recovery-runtime.md`](docs/recovery-runtime.md)）**：将破坏性窗格重启封装为带 SHA-256 摘要与窗格守卫的 version 2 计划；执行器先原子落盘恢复意图再替换窗格，强制校验单写者会话唯一性，并配套只读运行副本的测试门禁与 `current` / `previous` 原子回滚（`bin/aipane-release`）。
- **零索引跨工具会话检索与独立 Skills（[`bin/aipane-sessions`](bin/aipane-sessions)、[`skills/`](skills/README.md)）**：不常驻索引进程即可统一查询 7 个编程 Agent 的本地会话历史，并附带 7 个可独立安装的通用工作流 Skill。
- **契约测试与隔离 tmux 实机验证（[`tests/`](tests/)）**：覆盖活动态契约、重启计划校验、重试与 pending 意图状态机、发布回滚与独立 tmux 服务实测的 Python / Shell / Node 自动化测试套件。

## 功能

| 命令 / 表面 | 说明 |
|---|---|
| `ai [--new\|-n] [--layout\|-l <layout>] <tools_string> [tool_args...]` | 直接启动一个 AI CLI，或在 tmux 窗格中编排多个 CLI |
| `killmcp [options]` | 清理过期、已分离或孤立的 MCP 辅助进程 |
| `killrod [options]` | 强制清理匹配的 Rod/Leakless 浏览器进程和 Playwright `chrome-headless-shell` 进程 |
| 可选 Ghostty + tmux 工作台 | Cmd↔tmux 键位桥、广播、窗口标签多行（**不会**被 `init.zsh` 加载） |
| `skills/`（`aipane-*`） | 8 个中文 Agent Skills：含 1 个工作台会话检索技能（`aipane-sessions`）与 7 个可独立复用的通用工作流技能（代码残留审计、零前情冷审、README 治理、公开长文改写、Obsidian CLI 等） |

> [!WARNING]
> 部分 `ai` 启动器（含 `ai c` 启动 Claude Code）会关闭对应工具的审批检查；清理命令会终止进程。请先确认命令定义，不确定时先用 `--dry-run` 检查清理范围。

## 安装

```bash
git clone https://github.com/Async23/aipane.git ~/.aipane
grep -qxF 'source ~/.aipane/init.zsh' ~/.zshrc 2>/dev/null ||
  printf '\nsource ~/.aipane/init.zsh\n' >> ~/.zshrc
source ~/.zshrc
```

更新已有安装：

```bash
git -C ~/.aipane pull --ff-only
```

## 依赖

- macOS 和 zsh
- Claude Code：供 `ai` 的 `c` 工具使用（不用 `c` 时可省略）
- tmux：供多工具 `ai` 调用，以及使用 `--new` 或 `--layout` 时使用
- 其他 `ai` 工具对应的可选 CLI：Codex、dsh-TUI（`dsh-tui`）、Grok、Pi（`pi`）、Kimi Code（`kimi`）或 Antigravity CLI（`agy`）

`ai x` 这类单工具调用默认在当前 shell 中运行；未使用 `--new` 或 `--layout` 时不依赖 tmux。

## 可选：Ghostty + tmux 工作台

为多 AI CLI 窗格准备的终端壳层。**不会**被 `init.zsh` 加载。个人字体/主题/TPM 仍放本机；公共片段只做 **include/source**。

| 部分 | 作用 |
|------|------|
| Ghostty Cmd 桥 | `Cmd+S` prefix；单次 `Cmd+T/W/D/[]/…`；`Cmd+I` 中央弹窗重命名；`Cmd+Opt+P` 打开交互式会话与窗格拾取器；`Cmd+Opt+Y` 复制当前窗格 AI 会话引用（`<agent>:<id>`）；`Cmd+Opt+Shift+Y` 进入本窗原地多格会话复制选格 |
| Shift+Enter | tmux 里给 Codex 等稳定换行（→ Ctrl+J） |
| tmux workstation | 数字连按跳窗、zoom 保持导航、pane 级子集广播与无弹窗数字直选、pane 顶栏、256 色表、vi 复制 |
| window-wrap | 状态栏窗口标签最多 3 行 |
| copy-mode `Y` | 可选长截图，依赖 [tmux-shot](https://github.com/Async23/tmux-shot) |

**深色主题**

![深色主题下的 tmux 终端 256 色表弹窗](docs/assets/tmux-colour-palette-dark.png)

**浅色主题**

![浅色主题下的 tmux 终端 256 色表弹窗](docs/assets/tmux-colour-palette-light.png)

```bash
AIPANE_ROOT="${AIPANE_ROOT:-$HOME/.aipane}"
mkdir -p ~/.local/bin
ln -sf "$AIPANE_ROOT/bin/aipane-doctor" ~/.local/bin/aipane-doctor
ln -sf "$AIPANE_ROOT/bin/tmux-rename-window-popup" ~/.local/bin/tmux-rename-window-popup
ln -sf "$AIPANE_ROOT/bin/tmux-session-picker" ~/.local/bin/tmux-session-picker
ln -sf "$AIPANE_ROOT/bin/tmux-session-pick" ~/.local/bin/tmux-session-pick
ln -sf "$AIPANE_ROOT/bin/tmux-close-window-popup" ~/.local/bin/tmux-close-window-popup
ln -sf "$AIPANE_ROOT/bin/tmux-colour-palette" ~/.local/bin/tmux-colour-palette
ln -sf "$AIPANE_ROOT/bin/tmux-window-jump" ~/.local/bin/tmux-window-jump
ln -sf "$AIPANE_ROOT/bin/tmux-layout-cycle" ~/.local/bin/tmux-layout-cycle
ln -sf "$AIPANE_ROOT/bin/tmux-pane-sync" ~/.local/bin/tmux-pane-sync
ln -sf "$AIPANE_ROOT/bin/tmux-status-autohide" ~/.local/bin/tmux-status-autohide
ln -sf "$AIPANE_ROOT/bin/aipane-activity" ~/.local/bin/aipane-activity
ln -sf "$AIPANE_ROOT/bin/tmux-window-wrap" ~/.local/bin/tmux-window-wrap
ln -sf "$AIPANE_ROOT/bin/ai-restart" ~/.local/bin/ai-restart
ln -sf "$AIPANE_ROOT/bin/aipane-dsh-tui-pill" ~/.local/bin/aipane-dsh-tui-pill
ln -sf "$AIPANE_ROOT/bin/aipane-sessions" ~/.local/bin/aipane-sessions
```

重命名弹窗要求 `PATH` 中存在 `fzf`。

**Ghostty**（`~/.config/ghostty/config`）— 个人外观 + include：

```ini
config-file = /path/to/aipane/conf/ghostty-tmux.conf
```

**tmux**（`~/.tmux.conf`）：

```tmux
source-file ~/.aipane/conf/tmux-workstation.conf
source-file ~/.aipane/conf/tmux-window-wrap.conf
```

| 路径 | 作用 |
|------|------|
| `conf/ghostty-tmux.conf` | Cmd 桥 + Shift+Enter |
| `conf/tmux-workstation.conf` | prefix、键位、广播、状态栏样式 |
| `conf/tmux-window-wrap.conf` | 窗口列表多行 |
| `bin/aipane-doctor` | 只读检查安装与 Agent Activity 布线 |
| `bin/tmux-rename-window-popup` | 中央弹窗、稳定目标的窗口重命名 UI |
| `bin/tmux-session-picker` | 交互式 AI 会话与窗格拾取器弹窗（`Cmd+Opt+P` / `prefix+Q`） |
| `bin/tmux-session-pick` | 同窗口无弹窗空间多格 AI 会话复制选格控制器（`Cmd+Opt+Shift+Y` / `prefix+Y`，`f` 切换青色 `agent:sid` / 品红纯 `sid`） |
| `bin/tmux-colour-palette` | 终端索引色表（`0–255`） |
| `bin/tmux-window-jump` | 同数字连按、精确 index 的窗口选择器 |
| `bin/tmux-layout-cycle` | 3 态布局循环与 4+ 窗格列优先网格切换器（`prefix Space`） |
| `bin/tmux-pane-sync` | pane 级 `synchronize-panes` 子集广播与无弹窗数字直选控制器 |
| `bin/tmux-status-autohide` | 可选的按 session 状态栏自动隐藏状态机（`@aipane-status-auto-hide`） |
| `bin/tmux-window-wrap` | 渲染 CLI |
| `bin/aipane-activity` | Agent Activity CLI |
| `bin/aipane-sessions` | 零索引跨 Agent 本地会话检索与导出 CLI（`list` / `find` / `read`） |
| `skills/aipane-sessions/SKILL.md` | 面向 Agent 的 `aipane-sessions` Skill |
| `bin/ai-restart` | 原地安全重启并续接可恢复的 AI pane |
| `bin/aipane-restore-executor` | 带验证、重试和持久 pending 意图的恢复执行器 |
| [`integrations/`](integrations/README.md) | Agent 生命周期集成 |
| `tests/test_agent_activity.py` | Agent Activity 行为测试 |
| `tests/test_agent_activity_integrations.py` | Agent Activity 契约测试 |
| `tests/test_restore_executor.py` | 恢复验证、重试与 pending 意图测试 |
| `tests/test_tmux_window_jump.py` | window-jump 行为 + 真 tmux 测试 |
| `tests/test_tmux_window_wrap.py` | window-wrap 单元 + 真 tmux 测试 |
| `tests/test_workstation_fragments.py` | conf 片段结构测试 |
| [`docs/ghostty-tmux-workstation.md`](docs/ghostty-tmux-workstation.md) | 安装与所有权 |
| [`docs/cheatsheet.md`](docs/cheatsheet.md) | 键位速查 |
| [`docs/tmux-window-wrap.md`](docs/tmux-window-wrap.md) | 换行与 Agent Activity 说明 |

安装后或拉取 workstation 变更后运行 `aipane-doctor`。

改 workstation conf 或 wrap 渲染器后：

```bash
python3 "$AIPANE_ROOT/tests/test_aipane_doctor.py"
python3 "$AIPANE_ROOT/tests/test_agent_activity.py"
python3 "$AIPANE_ROOT/tests/test_agent_activity_integrations.py"
python3 "$AIPANE_ROOT/tests/test_tmux_window_jump.py"
python3 "$AIPANE_ROOT/tests/test_workstation_fragments.py"
python3 "$AIPANE_ROOT/tests/test_tmux_window_wrap.py"
```

若 Ghostty 已在运行，用 **Cmd+Shift+,**（`reload_config`）重载配置以加载 include。

## 可选配置

在加载 `init.zsh` 之前设置覆盖值：

```bash
export AIPANE_CLAUDE_LAUNCH_CMD="claude --dangerously-skip-permissions"
export AIPANE_CODEX_LAUNCH_CMD="codex --yolo"
export AIPANE_DSH_LAUNCH_CMD="dsh-tui"
export AIPANE_GROK_LAUNCH_CMD="grok --always-approve"
export AIPANE_PI_LAUNCH_CMD="pi"
export AIPANE_KIMI_LAUNCH_CMD="kimi --auto"
export AIPANE_AGY_LAUNCH_CMD="agy"
```

加载这些覆盖值后，`ai --help` 会显示实际生效的启动命令。

可选的 Claude Code 模型菜单及安装方式见
[Claude Code 模型菜单](docs/claude-model-picker.md)。

## `ai` 启动器

工具键及其默认命令：

| 键 | 工具 | 默认命令 |
|---|---|---|
| `c` | Claude Code | `claude --dangerously-skip-permissions` |
| `x` | Codex | `codex --yolo` |
| `d` | dsh-TUI | `dsh-tui` |
| `g` | Grok | `grok --always-approve` |
| `p` | Pi | `pi` |
| `k` | Kimi Code | `kimi --auto` |
| `a` | Antigravity CLI | `agy` |

示例：

```bash
ai x                                      # 在当前 shell 中运行单个工具
ai x resume <session-id>                  # 向单个工具透传参数
ai x -- --help                            # 把类似 ai 选项的参数传给工具
ai --new x resume <session-id>            # 在新的 tmux 窗口或会话中运行

ai cxdg                                   # 每个字符对应一个窗格
ai cxp                                    # 交互选择三窗格布局
ai cxp --layout main-right                # 跳过三窗格布局选择
ai -l columns cxp
ai --new cxdg
ai cc                                     # 重复的键会启动重复的工具
```

可用布局：

- `auto`：按窗格宽高比自适应网格，并跳过三窗格提示
- `main-left`、`main-right`：仅适用于恰好三个窗格的非对称布局
- `columns`、`rows`：每个工具独占一列或一行
- `1,2`、`2,1` 等自定义列数量；各数字之和必须等于工具数量

只有工具串包含一个工具时才能透传参数。多工具调用带额外参数会被拒绝，避免把不兼容参数同时发给多个 CLI。

在 tmux 内，窗格布局会直接在当前窗格内原地切分，不影响同窗口的其他窗格；使用 `--new` 可改为新建窗口。在 tmux 外，窗格调用会创建临时会话并自动 attach。

## 重启 AI Pane

`ai-restart` 在原 tmux pane 中重启并续接可恢复的 AI 会话。
完整预览、失败记录处理和固定运行版本的安装统一见
[`会话恢复与稳定运行版本`](docs/recovery-runtime.md)。

macOS 完成通知 Adapter 与声音覆盖入口统一记录在
[`docs/agent-notifications.md`](docs/agent-notifications.md)。

dsh-TUI 的活动状态、精确会话恢复、通知与 Web 配置入口见
[`docs/dsh-integration.md`](docs/dsh-integration.md)。

Antigravity CLI 的状态、精确恢复和通知安装入口见
[`docs/antigravity-integration.md`](docs/antigravity-integration.md)。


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

`skills/` 提供 8 个统一以 `aipane-*` 命名的中文 Agent Skills。除 `aipane-sessions` 依赖本机 `aipane-sessions` CLI 外，其余 7 个通用工作流技能均不依赖终端工作台，可按需独立安装：

```bash
# 通过 skills CLI 安装全部技能
npx skills add Async23/aipane

# 或按需安装单个独立技能
npx skills add Async23/aipane --skill aipane-cold-critique
```

完整技能目录、逐项运行依赖、手动复制/软链方式与测试命令见 [skills/README.md](skills/README.md)。

## 项目结构

```text
.
├── init.zsh                 # zsh 入口
├── aipane.zsh               # 兼容入口
├── lib/core.zsh
├── lib/agent_activity.py    # Agent Activity 策略与证据 Adapter
├── lib/agent_notifications.py # 通知适配与投递策略
├── cmd/                     # ai/pane 与 kill* 命令
├── bin/
│   ├── aipane-cleanup
│   ├── aipane-doctor
│   ├── aipane-activity
│   ├── aipane-claude-activity
│   ├── ai-restart
│   ├── ai-restore
│   ├── aipane-restore-executor
│   ├── rod-cleanup
│   ├── tmux-rename-window-popup
│   ├── tmux-colour-palette
│   ├── tmux-window-jump
│   └── tmux-window-wrap     # 可选状态栏渲染器
├── conf/                    # 可选；不会被 init.zsh 加载
│   ├── ghostty-tmux.conf
│   ├── tmux-workstation.conf
│   └── tmux-window-wrap.conf
├── integrations/            # AI Tool Agent Activity Adapter
│   ├── antigravity/
│   ├── claude/
│   ├── codex/
│   ├── dsh/
│   ├── grok/
│   ├── kimi/
│   └── pi/
├── skills/                  # aipane-* Agent Skills（完整索引见 skills/README.md）
├── docs/
│   ├── agent-notifications.md
│   ├── cheatsheet.md
│   ├── ghostty-tmux-workstation.md
│   └── tmux-window-wrap.md
└── tests/
    ├── ai-contracts.zsh
    ├── ai-p-launches-pi.zsh
    ├── aipane-cleanup-modes.sh
    ├── aipane-cleanup-contracts.sh
    ├── init-reload.zsh
    ├── test_ai_restart.py
    ├── test_aipane_doctor.py
    ├── test_agent_activity.py
    ├── test_agent_activity_integrations.py
    ├── test_agent_notification_sounds.py
    ├── test_agent_notifications.py
    ├── test_kimi_notify.py
    ├── test_session_restore.py
    ├── test_tmux_window_jump.py
    ├── test_tmux_window_wrap.py
    └── test_workstation_fragments.py
```

## 验证

```bash
zsh -n init.zsh aipane.zsh cmd/*.zsh lib/*.zsh tests/*.zsh
sh -n bin/aipane-cleanup bin/aipane-claude-activity bin/rod-cleanup bin/tmux-colour-palette bin/tmux-rename-window-popup bin/tmux-window-jump tests/*.sh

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

# 可选工作台 / window-wrap
python3 tests/test_ai_restart.py
python3 tests/test_aipane_doctor.py
python3 tests/test_agent_activity.py
python3 tests/test_agent_activity_integrations.py
python3 tests/test_agent_notification_sounds.py
python3 tests/test_agent_notifications.py
python3 tests/test_kimi_notify.py
python3 tests/test_session_restore.py
python3 tests/test_restore_executor.py
node --experimental-strip-types --test tests/pi-session-binding.test.mjs
python3 tests/test_tmux_window_jump.py
python3 tests/test_workstation_fragments.py
python3 tests/test_tmux_window_wrap.py
python3 tests/test_skills_cold_critique.py
```

## 许可证

MIT

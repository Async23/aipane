---
name: aipane-agent-theme
description: 在线批量检查或切换 tmux 中运行态 agy（Antigravity CLI）与 codex（OpenAI Codex CLI）的配色主题，无需重启会话或打断上下文，支持按 Agent、session/window/pane/全会话筛选、指定精确主题或跟随明暗模式，并在切换后核验面板关闭与空闲恢复。用户说“把 tmux 里的 agy/codex 换主题”“把某会话或全部 Agent 切到浅色/深色”“检查/同步运行态 Agent 主题”或点名 /aipane-agent-theme 时使用；不用于未支持的 Agent，也不用于改配置后重启会话。
user-invocable: true
argument-hint: "[--check] [--agent agy|codex|all] [--theme <主题名> | --appearance light|dark|auto] [--session <会话> | --all-sessions]"
---

# aipane 运行态 Agent 主题批量切换契约

在不重启进程、不打断已有对话/Swarm/后台任务的前提下，通过各自交互式面板批量检查或在线切换 tmux 中运行态 `agy`（`/config`）与 `codex`（`/theme`）的配色主题。本技能不修改启动器源码，也不处理未适配的其他 Agent。

## 1. 意图路由与目标主题解析

- **只读检查**：用户仅询问当前各窗格主题/状态，或指定 `--check` / `--dry-run` 时，只运行只读检查，不向任何窗格发键、不写入文件。
- **Agent 选择（`--agent`）**：支持 `agy`、`codex`、`all`（可重复或逗号分隔）。
  - `--check` 与 `--appearance` 未指定 `--agent` 时默认覆盖全部已支持 Agent（`agy,codex`）。
  - 指定 `--theme` 且未传 `--agent` 时，若主题名仅属于某一 Agent 则自动路由；同时匹配多方或无法识别时须报错并澄清。
- **精确主题（`--theme`，兼容别名 `--scheme`）**：
  - `agy` 接受其 9 个内置主题（`terminal`、`light`、`solarized light`、`colorblind-friendly light`、`dark`、`solarized dark`、`colorblind-friendly dark`、`tokyo night`、`adaptive`），不得将 `dark` / `light` 误混为 `solarized dark` / `solarized light`。
  - `codex` 接受内置主题（kebab-case，如 `catppuccin-latte`、`solarized-light`、`dracula`）及 `$CODEX_HOME/themes/*.tmTheme` 自定义主题（默认 `~/.codex/themes/`）；若新版 Codex 新增了未入表的内置主题，可附加 `--allow-unlisted-codex-theme` 交由 `/theme` 现场校验。
- **泛指明暗（`--appearance light|dark|auto`）**：用户仅说“换成浅色/亮色”“换成深色/暗色”或“跟随系统明暗”且未点名具体主题时使用：
  - `agy` 按 `AGY_LIGHT_SCHEME` / `AGY_DARK_SCHEME` 解析，默认 `solarized light` / `solarized dark`。
  - `codex` 按 `CODEX_LIGHT_THEME` / `CODEX_DARK_THEME` 解析，默认跟随 Codex 上游自适应默认值 `catppuccin-latte` / `catppuccin-mocha`（可在 shell 配置中设为自定义 `.tmTheme`）。
  - `auto` 在 macOS 上读取系统明暗外观（或 `AIPANE_APPEARANCE_OVERRIDE` / `AGY_APPEARANCE_OVERRIDE`）。
- **范围默认**：未指定范围时默认作用于当前 tmux session；用户指定 session/window/pane 或“全部会话”时对应传 `--session` / `--window` / `--pane` / `--all-sessions`。目标无法唯一确定时先澄清，不猜测。

## 2. 确定性脚本入口

所有发现、状态判断、按键驱动与切换后核验统一交由零依赖脚本执行（Python 3.9+ 标准库）：

```bash
# 只读盘点全部会话中 agy 与 codex 的当前状态与就绪态
python3 <skill目录>/scripts/agent_theme.py --check --all-sessions --json

# 仅将全部会话中的 codex 按明暗配置切换为浅色（读取 CODEX_LIGHT_THEME）
python3 <skill目录>/scripts/agent_theme.py --agent codex --appearance light --all-sessions --json

# 将指定会话的 agy 精确切换为 solarized dark
python3 <skill目录>/scripts/agent_theme.py --agent agy --theme "solarized dark" --session <会话> --json

# 同时将全部会话中的 agy 与 codex 同步为系统明暗外观
python3 <skill目录>/scripts/agent_theme.py --appearance auto --all-sessions --json
```

- 需要保持全局配置文件字节不变时附加 `--preserve-settings`；其余选项见 `--help`。
- 退出码：`0` 全部成功或仅检查完成；`1` 存在切换/核验失败窗格；`2` 参数错误、目标主题无效或 tmux 范围不可达。

## 3. 硬边界与安全红线（A 类）

1. **只走在线面板，严禁重启或改布局**：运行中的 `agy` 与 `codex` 均不会热加载磁盘主题配置。严禁终止/重启进程（会丢失实时会话与后台任务），也不得临时缩放或 zoom 用户 tmux 窗格。
2. **非空闲窗格一律跳过，绝不盲发按键**：处于 tmux copy-mode、正运行工具/流式输出（含 Codex `steer` 模式下虽显示输入框但状态栏/标题为 `Working` / `Thinking` / `Waiting` / 旋转符 / `Action Required`）、已有未发送草稿、已打开叠层面板，或当前正在执行本轮任务的自身窗格（`$TMUX_PANE`）必须跳过（若实时配色或同轮已确认色板已匹配目标，记为 `already_target`）。
3. **窄矮窗格与子串歧义保护**：
   - `agy` 窗格裁剪掉 `> Color Scheme` 时，仅允许唯一 ANSI 指纹主题（`solarized dark`、`solarized light`、`tokyo night`）步进核验；共享色值组（`dark`/`colorblind-friendly dark`、`light`/`colorblind-friendly light`、`terminal`/`adaptive`）必须干净关闭面板并跳过。
   - `codex` 在 `/theme` 过滤结果中须核对选中项 `› <主题名>` 精确匹配目标（避免 `github`/`inspired-github`、`base16`/`base16-256` 子串误选）；若窗格过矮裁剪掉全部候选行无法核验，必须 `Esc` 干净取消并跳过，严禁盲按回车。
4. **配置文件副作用与 Codex 背景探测边界**：
   - 在线切换会即时持久化到 `~/.gemini/antigravity-cli/settings.json`（`agy`）与 `$CODEX_HOME/config.toml`（`codex`）。未传 `--preserve-settings` 时须据实汇报各受影响文件是否被重写、内容是否变化及其非 Git 仓库状态。
   - Codex 仅在进程启动时通过 OSC 10/11 探测一次终端背景；detached 会话中启动的窗格会缓存为 `terminal_bg=unprobed`（输入框维持细横线），在线 `/theme` 仅切换语法高亮与状态栏色板，不会改变该启动期缓存，汇报中需对存在此类窗格的情况加以说明。

## 4. 完成态验收与交付报告（B 类）

每个纳入范围的窗格必须落到唯一终态：`switched`（已切换）/ `already_target`（已是目标主题）/ `checked`（仅检查）/ `skipped`（已跳过）/ `failed`（失败）。标记 `switched` 须同时满足三项后验：

1. 交互面板已彻底关闭（`agy` 无 `Settings` / `Search:` 残留，`codex` 无 `Select Syntax Theme` / `enter select` 残留）。
2. 输入框恢复为空闲态，无残留 `/config`、`/theme` 或过滤关键词。
3. 实时状态核验通过（`agy` 重新捕获的 ANSI 配色与目标一致；`codex` 在确认前已于 `/theme` 精确核对选中项且退出后状态恢复干净）。

交付给用户时包含：

1. 作用范围、目标 Agent/主题与终态计数摘要。
2. 带序号对照表：`序号 | Agent | Pane 位置 | Pane ID | 会话标题 | 切换前 | 切换后 | 结果 | 说明`（无匹配窗格时直接说明）。
3. 如有跳过、失败或 `terminal_bg=unprobed` 视觉差异项，逐项给出原因与处理建议；末尾如实说明受影响的全局配置文件（`settings.json` / `config.toml`）是否被重写、内容是否变化及其非 Git 仓库状态。

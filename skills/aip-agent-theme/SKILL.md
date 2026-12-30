---
name: aip-agent-theme
description: 在线切换或检查 tmux 中运行的 agy（Antigravity CLI）和 codex（OpenAI Codex CLI）主题。直接调用 /aip-agent-theme 时，按系统当前明暗同步全部会话，无需确认。可限定范围、指定主题或只读检查。
user-invocable: true
argument-hint: "默认同步全部会话并跟随系统 [--check] [--agent agy|codex|all] [--theme <主题名> | --appearance light|dark|auto] [--session <会话> | --window <窗口> | --pane <ID> | --all-sessions] [--preserve-settings] [--no-temp-resize]"
---

# 同步 tmux 中的 Agent 主题

**单独调用 `/aip-agent-theme` 或 `$aip-agent-theme` 就执行一次同步。** 按系统当前明暗切换全部 tmux 会话中的 `agy` 和 `codex`，允许各自的 CLI 保存主题设置。直接执行并核验，无需先跑 `--check` 或询问动作、范围、Agent 和配置保存偏好。

在本技能目录下执行默认命令。

```bash
python3 scripts/agent_theme.py --appearance auto --all-sessions --json
```

## 何时执行

- 用户要求**同步或切换**时，显式指定的选项覆盖对应默认值。只指定 Agent 或范围也直接跟随系统。
- 用户询问当前主题或状态、要求预览、指定 `--check` 或 `--dry-run` 时，**只读检查**后结束，不发键、不写配置。仅在用户给出预览目标时传入明暗或主题。
- 用户仅询问用法、讨论或修改技能时，**不操作窗格**。

只有用户指定的目标冲突、无法识别或无法唯一定位，或脚本无法确定所需的系统明暗时，才问尚未确定的那一项。无匹配窗格时直接报告，不扩大范围。

## 限定范围与保存设置

- 未限定范围时显式传 `--all-sessions`。限定范围时用 `--session 0`（完整会话名）、`--window 0:1` 或 `--pane %123` **替换** `--all-sessions`，脚本会拒绝混用。明确要求“当前会话”时可省略范围参数，脚本会按 `$TMUX_PANE` 定位。
- 检查和按明暗同步默认包含两种 Agent。用户只选一种时传 `--agent agy` 或 `--agent codex`。指定精确主题且未限定 Agent 时，让脚本按主题名匹配所属 Agent。
- 仅在用户要求保留原配置时加 `--preserve-settings`。它在切换后恢复已有配置文件的原始字节，过程中仍可能写盘。

```bash
# 只同步全部会话中的 Codex
python3 scripts/agent_theme.py --agent codex --appearance auto --all-sessions --json

# 只同步会话 0 中的两种 Agent
python3 scripts/agent_theme.py --appearance auto --session 0 --json

# 只读检查全部会话
python3 scripts/agent_theme.py --check --all-sessions --json
```

## 明暗与精确主题

- 说“浅色 / 亮色”或“深色 / 暗色”时，用 `--appearance light` 或 `--appearance dark` 替换 `--appearance auto`。`auto` 读取 macOS 当前外观，可用 `AIPANE_APPEARANCE_OVERRIDE` 或 `AGY_APPEARANCE_OVERRIDE` 覆盖。
- `agy` 读取 `AGY_LIGHT_SCHEME` / `AGY_DARK_SCHEME`，默认 `solarized light` / `solarized dark`。`codex` 读取 `CODEX_LIGHT_THEME` / `CODEX_DARK_THEME`，默认 `catppuccin-latte` / `catppuccin-mocha`。
- 点名主题时用 `--theme`（别名 `--scheme`）替换 `--appearance`。`agy` 的 `dark`、`light` 与 `solarized dark`、`solarized light` 是不同主题。`codex` 可选内置主题及 `$CODEX_HOME/themes/*.tmTheme`，新内置主题未入表时可显式指定 `--agent codex --allow-unlisted-codex-theme` 交给面板核验。

## 在线切换与核验

只通过脚本驱动 `agy` 的 `/config` 和 `codex` 的 `/theme`。不重启进程，默认不改动布局，保留脚本的安全检查。

- 自身窗格、复制模式、运行中或等待操作、有未发送草稿、已打开面板或无法确认空闲的窗格不发键（也不会临时放大）。已有实时证据证明主题匹配时记为 `already_target`，否则跳过。
- 脚本先按原尺寸切换。窄矮窗格中，`agy` 看不到主题名时先尝试唯一 ANSI 配色。偶发面板未打开或命令漏接时自动重试一次。
- Codex 的历史提问与主题选项都用 `›` 开头。脚本只认输入框回显的完整 `/theme` 命令，并在当前主题面板内核对选中项。只有唯一选中项匹配目标时才确认，无法核实时取消，禁止手工补按回车。
- 仅在原地尝试仍因窗格尺寸裁切无法识别/核验时，脚本自动按最低打扰顺序临时放大并在 `finally` 中原样还原（传 `--no-temp-resize` 可关闭）：
  - **后台窗口**（无任何 attached client 正在查看）：优先临时 `zoom`（零闪屏、零抢焦点、不给同窗兄弟窗格发 `SIGWINCH`）；若整个后台窗口本身过小则临时放大该窗口并还原 `window-size` 选项与布局。
  - **当前可见窗口**：优先不抢焦点的 `resize-pane -x/-y` + `select-layout` 逐像素还原（键盘焦点始终留在用户当前窗格）；仅在被相邻分屏完全锁死无法扩大时才短暂 `zoom` 并还原原布局与缩放状态。
- 只有目标主题通过核验、面板关闭、输入框恢复空闲且无残留命令时才记为 `switched`。只读检查中 `codex` 的 `unverified` 保持未核实，不能用全局配置推断运行态主题。

## 默认只报告摘要和异常

根据脚本 JSON 汇报范围、各 Agent 的目标主题和非零计数（`switched`、`already_target`、`checked`、`skipped`、`failed`）。只读检查改报检测到的主题和就绪状态。逐窗格明细仅在用户要求时给出。

- 跳过和失败按原因合并，列出相关窗格位置和必要的处理建议。`terminal_bg=unprobed` 只汇总数量，说明在线切换不会改变 Codex 启动时缓存的终端背景。
- 根据 `config_files` 简述 `~/.gemini/antigravity-cli/settings.json` 和 `$CODEX_HOME/config.toml` 是否重写、内容是否变化或已恢复。无改动时合并成一句。`CODEX_HOME` 默认是 `~/.codex`。
- 退出码 `0` 仍可能有跳过项，`1` 表示有切换或核验失败，`2` 表示参数、目标或范围错误。以实际结果结束，无需再问下一步。

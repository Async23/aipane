---
name: aipane-agy-theme
description: 在线批量检查或切换 tmux 中运行态 agy（Antigravity CLI）的配色主题，无需重启会话或打断上下文，支持按 session/window/pane/全会话筛选、指定任意内置主题或跟随明暗模式，并在切换后核验面板关闭与实时配色。用户说“把 tmux 里的 agy 换主题”“把某会话的 agy 换成 solarized dark/light”“检查/同步 agy 明暗主题”或点名 /aipane-agy-theme 时使用；不用于非 agy Agent，也不用于改配置后重启会话。
user-invocable: true
argument-hint: "[--check] [--scheme <主题名> | --appearance light|dark|auto] [--session <会话> | --all-sessions]"
---

# aipane 运行态 agy 主题批量切换契约

在不重启 `agy`、不打断已有对话/Swarm/后台任务的前提下，通过 `agy` 交互式 `/config` 面板批量检查或在线切换 tmux 窗格中的 `agy` 配色主题。本技能只处理运行态 `agy`，不改动其他 Agent，也不修改启动器源码。

## 1. 意图路由与目标主题解析

- **只读检查**：用户仅询问当前各窗格是什么主题，或指定 `--check` / `--dry-run` 时，只运行只读检查，不向任何窗格发送按键、不写入文件。
- **执行切换**：明确指定目标主题或明暗方向时直接批量切换。
  - **精确主题（`--scheme`）**：用户点名具体主题（`terminal`、`light`、`solarized light`、`colorblind-friendly light`、`dark`、`solarized dark`、`colorblind-friendly dark`、`tokyo night`、`adaptive`）时原样传递；不得把 `dark` / `light` 误混为 `solarized dark` / `solarized light`。
  - **泛指明暗（`--appearance`）**：用户仅说“换成深色/暗色”“换成浅色/亮色”或“同步为系统明暗”且未点名具体主题时，使用 `--appearance dark|light|auto`（按环境变量 `AGY_DARK_SCHEME` / `AGY_LIGHT_SCHEME` 解析，默认对应 `solarized dark` / `solarized light`）。
- **范围默认**：未指定范围时默认作用于当前 tmux session；用户明确给出 session/window/pane 或“全部会话”时对应传 `--session` / `--window` / `--pane` / `--all-sessions`。目标主题无法唯一确定时先向用户澄清，不猜测。

## 2. 确定性脚本入口

所有发现、状态判断、按键驱动与切换后核验统一交由零依赖脚本执行（Python 3.9+ 标准库）：

```bash
# 只读盘点当前或指定 session 的 agy 配色与就绪态
python3 <skill目录>/scripts/agy_theme.py --check --session <会话> --json

# 批量切换指定精确主题（如 solarized dark / tokyo night）
python3 <skill目录>/scripts/agy_theme.py --scheme "solarized dark" --session <会话> --json

# 批量按明暗模式切换（默认映射到 solarized dark / solarized light）
python3 <skill目录>/scripts/agy_theme.py --appearance dark --all-sessions --json
```

- 需要保持全局 `~/.gemini/antigravity-cli/settings.json` 字节不变时附加 `--preserve-settings`；其余选项见 `--help`。
- 退出码：`0` 全部成功或仅检查完成；`1` 存在切换/核验失败窗格；`2` 参数错误、目标主题无效或 tmux 范围不可达。

## 3. 硬边界与安全红线（A 类）

1. **只走在线 `/config`，严禁重启或改布局**：运行中的 `agy` 不会热加载磁盘 `settings.json`，启动时 `aipane` 传入的 `--settings {"colorScheme":...}` 也只在内存生效直到被 `/config` 覆盖。严禁终止/重启 `agy` 进程（会丢失实时会话与后台任务），也不得临时缩放或 zoom 用户 tmux 窗格。
2. **非空闲窗格一律跳过，绝不盲发按键**：处于 tmux copy-mode、正运行工具/流式输出（提示框上方有旋转指示符或运行态标记）、已有未发送草稿文本、已打开叠层面板，或当前正在执行本轮任务的自身窗格（`$TMUX_PANE`）必须跳过（若自身窗格实时配色已匹配目标，记为 `already_target`）。
3. **极矮窗格的歧义保护**：当窗格高度过小导致 `/config` 裁剪掉 `> Color Scheme` 选项文字时，仅对具备唯一实时 ANSI 指纹的主题（`solarized dark`、`solarized light`、`tokyo night`）允许按实测配色步进核验；对共享边框/提示符色值的主题组（`dark` 与 `colorblind-friendly dark`、`light` 与 `colorblind-friendly light`、`terminal` 与 `adaptive`），必须干净关闭面板并记为跳过，严禁盲猜步数。
4. **全局配置副作用透明**：`/config` 切换会立即将最终主题持久化到 `~/.gemini/antigravity-cli/settings.json`。未传 `--preserve-settings` 时须据实汇报该文件是否被重写及内容是否变化。

## 4. 完成态验收与交付报告（B 类）

每个纳入范围的 `agy` 窗格必须落到唯一终态：`switched`（已切换）/ `already_target`（已是目标主题）/ `checked`（仅检查）/ `skipped`（已跳过）/ `failed`（失败）。标记 `switched` 须同时满足三项后验：

1. `/config` 设置面板已彻底关闭（提示框下方无 `Settings` / `Search:` 残留）。
2. 输入框恢复为空闲态，无残留 `/config` 或 `color` 字符。
3. 重新捕获的实时 ANSI 配色与目标主题一致（唯一指纹主题要求精确匹配，共享指纹组要求命中对应色系且切换前已在面板中精确核对文本）。

交付给用户时包含：

1. 范围、目标主题与终态计数摘要。
2. 带序号对照表：`序号 | Pane 位置 | Pane ID | 会话标题 | 切换前 | 切换后 | 结果 | 说明`（无 `agy` 窗格时直接说明）。
3. 如有跳过或失败项，逐项给出原因与处理建议（例如当前窗格正忙可在回复结束后重试、草稿窗格请先清空或发完消息）；末尾如实说明 `~/.gemini/antigravity-cli/settings.json` 是否被重写及其非 Git 仓库状态。

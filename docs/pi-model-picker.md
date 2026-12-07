# Pi 模型与思考档位菜单

`bin/aipane-pi-launch` 为 Pi CLI（`ai p` 或直接调用 `pi`）提供启动前的模型与思考档位选择菜单，复用 `lib/tui_picker.py` 的无模式 `fzf` 内核（缺 `fzf` 或终端过小时自动退化为文字菜单）。

## 交互方式

- **无模式筛选**：搜索框始终保持可见，直接输入文字实时筛选。
- **主行导航罗盘**：`↑`/`↓`、`Ctrl+J`/`Ctrl+K`、`Ctrl+N`/`Ctrl+P` 或 `Tab`/`Shift+Tab` 切换模型；`Ctrl+H`/`Ctrl+L`（空搜索框下也支持 `←`/`→`，以及 `Option+h`/`Option+l`、`Option+,`/`Option+.`）原地调节当前模型的思考档位。
- **按模型 / 全部档位双视图**：默认按模型单行展示各模型实际支持的思考档位（如 `low · [HIGH] · max`），每个模型仅展示其在 `models.json` `thinkingLevelMap` 中真正支持的档位。输入多词或档位关键字（如 `deepseek max`、`grok xh`、`kimi off`）时自动展开为全部档位列表；按 `Ctrl+T` 手动切换视图，`Ctrl+R` 重载本机 `models.json` / `settings.json`。
- **确认与取消**：按 `Enter` 立即以空格分隔的 `--provider <p> --model <id> --thinking <lvl>` 启动（非思考模型省略 `--thinking`）；按 `Esc` 逐层回退（非空时先清空筛选并折叠回按模型视图，空时取消启动，退出码 130）；`Ctrl+C` 直接取消。

## 安装与启用

通过不可变运行版本发布器安装（与 `ai-restart`、`aipane-agy-launch` 共享同一只读发布副本）：

```bash
python3 bin/aipane-release install --source /path/to/aipane
aipane-doctor
```

在 `~/.config/aipane/env.zsh`（或 `~/.zshrc` 中 `source init.zsh` 之前）设置：

```zsh
export AIPANE_PI_LAUNCH_CMD="$HOME/.local/bin/aipane-pi-launch"
```

若希望直接运行 `pi` 时同样经过启动器，可在 `~/.zshrc` 中加入：

```zsh
pi() { command "$HOME/.local/bin/aipane-pi-launch" "$@"; }
```

## 目录来源与三方偏好协调

1. **模型目录**：按 `--agent-dir` → `PI_CODING_AGENT_DIR` → `~/.pi/agent` 读取 `models.json` 与 `settings.json`。当 `settings.json` 配置了 `enabledModels` 时按其顺序过滤和排列，否则展示 `models.json` 中的全部非禁用模型。若存在 `~/.claude/model-routing.json`（或 `AIPANE_PI_BILLING_METADATA`），会额外补充各模型的计费/额度来源标签；缺失时优雅回退为提供方名称。
2. **安全边界**：启动器会硬性过滤并拒绝任何包含 `antigravity` 的提供方或模型 ID，绝不通过 Pi 调用 Antigravity 凭证。
3. **默认选择与记忆**：确认选择后，启动器原子写入 `$AIPANE_STATE_DIR/pi/picker-state.json`（`--agent-dir` 指向非默认目录时独立隔离）。默认预选顺序为：
   - `AIPANE_PI_DEFAULT_MODEL` 环境变量
   - 手动 `--session` / `--fork` / `--continue` / 已存在 `--session-id` 对应会话 JSONL 中最近一次 `model_change` 与 `thinking_level_change`
   - 三方协调记忆：对比 `settings.json` 当前默认模型/档位与 `last_seen_settings_*`；在 Pi 会话内执行 `/model` 修改 `settings.json` 默认值时自动采用新值，而无关配置写入不会覆盖启动器记忆
   - `settings.json` 中的 `defaultProvider`/`defaultModel` 与 `modelThinkingLevels` / `defaultThinkingLevel`
4. **单次档位覆盖**：传入 `--thinking <level>` 但未传 `--model` 时，菜单会将各支持模型临时预定位到该档位，且不覆写其他未改动模型的记忆档位。

## 透传与环境隔离

以下情况自动跳过菜单、直接透传至原生 `pi`：

- 子命令：`install`、`remove`、`uninstall`、`update`、`list`、`config`、`auth`、`mcp`
- 元信息/导出选项：`-h`/`--help`、`-v`/`--version`、`--list-models`、`--export`
- 非交互模式：`-p`/`--print`、`--mode json`、`--mode rpc`，或 stdin/stdout 非 TTY
- 显式指定模型：`--model <pattern>`（亦支持 `-m <pattern>` 简写并规范化为空格分隔的 `--model`）
- 原生会话选择：`-r`/`--resume`（直接进入 Pi 自身会话选择器，避免双层弹窗并保留目标会话原模型）
- 自动恢复：`AIPANE_AUTO_RESUME=1`（由 `bin/ai-restore` 注入，启动器消费后清除该变量，不读写记忆状态）

`ai p` 裸启动时会收到 `lib/session.zsh` 预分配的全新 `--session-id <uuid>`；由于该会话文件尚未落盘，启动器仍正常弹出模型菜单，并将 `--session-id <uuid>` 透传给 Pi。

启动器默认在 `execve` 前剥离 `ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`、`ANTHROPIC_SMALL_FAST_MODEL`、`ANTHROPIC_DEFAULT_*_MODEL` 与 `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY`，避免在 Claude Code 子终端中启动 Pi 时将无关 Anthropic 凭证混入 Pi 模型列表（如需保留可设 `AIPANE_PI_KEEP_ANTHROPIC_ENV=1`）。可通过 `AIPANE_PI_BIN` 显式指定原生 `pi` 路径。

## 验证

```bash
python3 -m unittest tests/test_pi_launch.py tests/test_tui_picker.py -v
aipane-doctor
```

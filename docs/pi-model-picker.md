# Pi 模型与思考档位菜单

`bin/aipane-pi-launch` 为 Pi CLI（`ai p` 或直接调用 `pi`）提供启动前的模型与思考档位选择菜单，复用 `lib/tui_picker.py` 的无模式 `fzf` 内核（缺 `fzf` 或终端过小时自动退化为文字菜单）。

## 交互方式

三个启动菜单的共同操作和差异见[启动菜单能力对照](model-inventory.md#启动菜单能力对照)。

- **筛选**时可直接输入名称、完整 ID、提供方、用量来源、上下文、输出上限、输入类型或档位。宽窗和窄窗都能搜索隐藏字段，例如 `图片`、`image`、`xhigh` 或 `xh`。预选行会标明模型来自本次指定、恢复会话、上次选择还是默认配置。
- **主行导航与原地调档**：`↑`/`↓`（以及 `Ctrl+J`/`Ctrl+K`、`Ctrl+N`/`Ctrl+P`、`Tab`/`Shift+Tab`）切换模型；**无论搜索框是否为空**，`←`/`→`（以及 `Shift+←`/`Shift+→`、`Ctrl+H`/`Ctrl+L`、`Option+h`/`Option+l`、`Option+,`/`Option+.`）均原地调节当前模型的思考档位，到达最小或最大支持档位时夹紧不回绕（零多余重绘）。如需移动搜索框内光标，可使用 `Option+←`/`Option+→` 或 `Ctrl+B`/`Ctrl+F`。
- **按模型 / 全部档位双视图**：默认按模型单行展示各模型在 `models.json` `thinkingLevelMap` 中实际支持的思考档位（如 `low · [HIGH] · max`，窄宽分屏下自动围绕当前档位开窗且不截断标签），快捷键提示固定显示在底部栏不被预览截断。多词模型名筛选（如 `claude opus`、`gpt sol`、`qwen max`）保持在按模型视图与记忆档位；仅当查询包含匹配模型实际支持的档位关键字（如 `deepseek max`、`opus high`、`grok xh`）时自动展开为全部档位列表。按 `Ctrl+T` 手动切换视图。
- 按 **Ctrl+R** 重读本机 `models.json` 和 `settings.json`。刷新保留查询、提供方筛选和仍有效的手动选择。列表重新排序时，光标会跟随模型和档位。按 **Ctrl+O** 可以单独编辑并保存当前模型的压缩窗口。
- 按 **Enter** 以 `--provider <p> --model <id>` 启动 Pi。选中具体档位时，启动器追加 `--thinking <lvl>`。标有「原生默认」的模型和非思考模型都省略此参数。按 **Esc** 依次清空筛选、折叠全部档位、取消启动，取消时退出码为 130。按 **Ctrl+C** 可直接取消。

文字菜单支持输入 `r` 刷新，或用 `序号 档位`、`名称 档位` 直接选择，例如 `1 high`、`kimi xh`。若匹配多个组合，可在缩小后的列表里继续选。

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

菜单按 `thinkingLevelMap` 中声明的上游值列出档位。例如，同一模型把 `minimal` 和 `low` 都映射到 `low` 时，两个视图只列出 `low`。过去记住的 `minimal`、会话中记录的档位和单次 `--thinking minimal` 都会选中这一档。如果上游值在 Pi 中没有同名的可用档位，菜单保留一个能发出该值的 Pi 档位。

Pi 把缺省映射交给提供方。对于自定义模型，菜单只补充能由已有声明确定的档位。例如，OpenAI 的 effort 接口会原样传递省略映射的标准档位，所以 `{"minimal": "low"}` 也可用 `low` 启动。只有 `reasoning: true`、没有具体档位声明的模型，以及 OpenAI 兼容配置关闭了所有思考控制字段的模型，都显示「原生默认」。

如果 Pi 只向提供方发送开启或关闭，菜单显示 `off` 和 `on`。模型明确把所有可选正档归为同一个上游值，同时支持关闭时，也使用这两个名称。选中 `on` 会传入能启用思考的 Pi 原生档位。可以用 `模型名 on` 搜索，已保存的档位和单次 `--thinking` 参数仍然有效。当适配器还会发送不同的思考预算时，菜单保留可区分的档位。

1. **模型目录**：按 `--agent-dir` → `PI_CODING_AGENT_DIR` → `~/.pi/agent` 读取 `models.json` 与 `settings.json`。当 `settings.json` 配置了 `enabledModels` 时按其顺序过滤和排列，否则展示 `models.json` 中的全部非禁用模型。若存在 `~/.claude/model-routing.json`（或 `AIPANE_PI_BILLING_METADATA`），会额外补充各模型的计费/额度来源标签；缺失时优雅回退为提供方名称。
2. **安全边界**：启动器会硬性过滤并拒绝任何包含 `antigravity` 的提供方或模型 ID，绝不通过 Pi 调用 Antigravity 凭证。
3. **默认选择与记忆**：确认选择后，启动器原子写入 `$AIPANE_STATE_DIR/pi/picker-state.json`（`--agent-dir` 指向非默认目录时独立隔离）。默认预选顺序为：
   - `AIPANE_PI_DEFAULT_MODEL` 环境变量
   - 手动 `--session` / `--fork` / `--continue` / 已存在 `--session-id` 对应会话 JSONL 中最近一次 `model_change` 与 `thinking_level_change`
   - 三方协调记忆：对比 `settings.json` 当前默认模型/档位与 `last_seen_settings_*`；在 Pi 会话内执行 `/model` 修改 `settings.json` 默认值时自动采用新值，而无关配置写入不会覆盖启动器记忆
   - `settings.json` 中的 `defaultProvider`/`defaultModel` 与 `modelThinkingLevels` / `defaultThinkingLevel`
4. **单次档位覆盖与提供方筛选**：
   - 传入 `--thinking <level>` 但未传 `--model` 时，启动器会先校验并规范化档位（支持 `off`/`minimal`/`low`/`medium`/`high`/`xhigh`/`max` 及 `min`/`med`/`xh` 等别名，无效值直接报错），菜单将各支持模型临时预定位到该档位；若直接确认启动而不额外调档，不会覆写所选模型及未改动模型在 `picker-state.json` 中已记住的思考档位；若在菜单内手动调档，则记录新档位。
   - 传入 `--provider <provider>` 但未传 `--model` 时，菜单仅展示该提供方下的可用模型（`Ctrl+R` 重载时同样保持该筛选），若该提供方无可用模型则直接给出可用提供方提示并报错。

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

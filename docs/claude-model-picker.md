# Claude Code 模型菜单

`integrations/claude/model-launch.py` 为 Claude Code 提供启动前的模型与推理档位菜单，
复用共享终端选择器 `lib/tui_picker.py`，并按所选模型设置上下文容量与推理档位。
菜单确认选择后，下次打开时会默认选中这个模型（以及你手动调整过的推理档位）。
同一个 Claude 配置目录中的选择记录跨终端、跨项目共享。

三个启动菜单的共同操作和差异见[启动菜单能力对照](model-inventory.md#启动菜单能力对照)。

- **筛选**时可直接输入模型名、ID、提供方、用量来源、上下文或档位。若共享清单中的 Claude 路线和上下文与本机一致，菜单还会显示输出上限与输入类型，并支持搜索 `图片`、`image` 等关键词。输入 `qwen max` 等模型名会保留模型视图，输入 `kimi xh` 等模型加档位的组合会自动展开可选档位。
- **选模型**：按 `↑`/`↓`、`Ctrl+J`/`Ctrl+K`、`Ctrl+N`/`Ctrl+P` 或 `Tab`/`Shift+Tab` 首尾循环移动。
- **调推理档位**：无论搜索框是否为空，直接按 `←`/`→`、`Shift+←`/`Shift+→`、`Ctrl+H`/`Ctrl+L`、`Option+h`/`Option+l` 或 `Option+,`/`Option+.` 在当前模型的档位条（`默认 · low · med · high · xh · max`）间即时切换，到达首尾档位自动止步不回绕；需要移动搜索框光标时可用 `Option+←`/`Option+→` 或 `Ctrl+B`/`Ctrl+F`。
- **视图切换与启动**：按 `Ctrl+T` 在“按模型”与“全部档位”视图间切换；按一次 `Enter` 立即启动。
- 按 **Ctrl+R** 重读 `settings.json` 和 `model-routing.json`。刷新后保留搜索词、仍可用的当前模型和手动调整过的有效档位。按 **Ctrl+O** 可以单独编辑并保存当前模型的压缩窗口。
- **逐层回退**：按 `Esc` 依次清空筛选词 → 折叠“全部档位”视图回到模型视图 → 取消启动；`Ctrl+C` 随时直接取消。

没有 `fzf` 或终端过小（小于 `44×12`）时回退为文字菜单，可输入 `r` 刷新，或输入 `序号 档位`、`名称 档位` 直接选择，例如 `1 high`、`kimi max`。

## 安装

需要 Python 3、安装在 `~/.local/bin/claude` 的 Claude Code，以及本机的
`settings.json` 和 `model-routing.json`。安装 `fzf` 可使用交互列表；
没有 `fzf` 或终端过小时使用文字菜单。

```bash
AIPANE_ROOT="${AIPANE_ROOT:-$HOME/.aipane}"
mkdir -p ~/.local/bin
ln -sf "$AIPANE_ROOT/integrations/claude/model-launch.py" ~/.local/bin/claude-window
```

在 `~/.zshrc` 中、加载 `init.zsh` 之前设置：

```zsh
export AIPANE_CLAUDE_LAUNCH_CMD="$HOME/.local/bin/claude-window --dangerously-skip-permissions"
```

新终端中的 `ai c` 使用该菜单。现有终端可直接执行上述 `export` 使其生效。

## 默认选择与记忆

手动打开菜单时，按以下顺序确定默认模型：

1. 显式提供的模型默认值：`--settings` 的 `env.ANTHROPIC_MODEL`、环境变量
   `ANTHROPIC_MODEL`、`--settings` 的 `model`，按此顺序取第一个有效值。
2. `--continue` 或 `--resume` 对应会话最近使用的模型。
3. 当前配置目录中，最近一次在启动菜单确认的模型。
4. `settings.json` 的 `model`。

如果最终默认模型不在菜单中，选中第一个可用模型。记忆中的模型必须同时存在于
`modelPicker.options` 和 `model-routing.json`，失效的记忆会直接跳过。

确认选择后，启动器将模型 ID 原子写入配置目录下的 `model-picker-state.json`；
如果你在菜单中主动调整了某模型的推理档位（且与该模型的基础默认档位不同），还会一并记录该模型的档位偏好与对应的基础默认档位，下次打开自动恢复。一旦 `model-routing.json` 的 `default_effort` 或 `settings.json` 的 `effortLevel` 发生变化（配置漂移），旧的档位记忆会自动让位给新配置；切回基础默认档位时也会自动清理多余记录。
默认目录是 `~/.claude`；设置 `CLAUDE_CONFIG_DIR` 时，各配置目录分别记忆。
取消菜单保留原记录。`settings.json` 保持不变。记录损坏或无法读取时使用后续默认值；
记录无法写入时提示原因，仍继续启动本次所选模型。

`--model` 直接指定模型并跳过菜单，不更新菜单记忆。非交互运行、`-p`、后台运行和
带 `AIPANE_AUTO_RESUME=1` 的自动恢复也不读取或更新菜单记忆。自动恢复沿用会话模型，
无法确定时要求显式指定 `--model`。在 Claude 会话内部切换模型不会更新启动菜单记忆。

删除当前配置目录中的 `model-picker-state.json` 即可清除记忆。

## 模型配置

`settings.json` 的 `modelPicker.options` 提供模型 ID 和显示名称；
`model-routing.json` 的 `models` 为每个 ID 提供 `context_tokens` 和可选的
`billing_source`。启动器只展示同时出现在这两处的模型。配置与认证信息保留在本机。

如果默认路由使用 CLIProxyAPI，可在 `model-routing.json` 顶层设置
`"effort_catalog": "cliproxyapi"`。打开菜单时，启动器使用当前配置的
`ANTHROPIC_BASE_URL` 和认证信息读取一次 `GET /muse-code/models`，按完整模型 ID
读取该路由支持的档位。显式填写的 `effort_levels` 优先。命名提供方使用各自的路由配置。
网关离线或缺少某个模型时，该模型沿用本地路由声明或原生默认档位。

启动时会设置该模型的上下文容量，会话内的模型菜单只显示同一提供方、同一容量的模型。
自动恢复标记与恢复执行器的配合见 [恢复运行规则](recovery-runtime.md)。

在模型的 `model-routing.json` 条目中，用 `effort_levels` 声明该路由实际支持的档位，
例如 `"effort_levels": ["low", "high"]`。菜单提供「默认」和列表里 Claude Code 能传入的档位。
空数组 `[]` 表示固定档位。缺少能力信息时，菜单提供「默认」，如果此路由配置了有效的
`default_effort`，还会提供这一档。显式列表优先于路由默认值，例如上述路由会忽略
`"default_effort": "max"`。

启动菜单在模型可用的档位中，依次采用下列来源的首个有效值。同一配置文件先检查指定模型，
再检查顶层设置。

1. 环境变量 `CLAUDE_CODE_EFFORT_LEVEL`，包括配置文件 `env` 中的值。
2. 启动命令的 `--effort`，仅对本次启动生效。
3. `--settings` 中的 `modelSettings.<模型>.effortLevel` 或顶层 `effortLevel`。
4. 新建会话时，`model-picker-state.json` 中与当前基础默认档位匹配的手动选择。
5. 新建会话时，路由的 `default_effort`。
6. 用户 `settings.json` 的 `modelSettings.<模型>.effortLevel` 或顶层 `effortLevel`。
7. 其余情况由 Claude Code 使用当前会话或模型的默认档位。

显式传入 `--effort ultracode` 时，支持 `xhigh` 的模型会预选 `xhigh`。确认该档位会保留
Ultracode 开关，手动改档后按菜单选择启动。

用 `--resume` 或 `--continue` 恢复会话时，菜单默认跟随原会话。环境变量、启动参数、附加设置
和菜单里的手动选择仍对本次恢复生效，新建会话的档位记忆会保留。对于固定路由，或选用「默认」
却会被已有设置强制指定具体档位时，启动器为本次进程设置 `CLAUDE_CODE_EFFORT_LEVEL=auto`。
它让 Claude Code 省略具体档位，且在本次会话中优先于 `/effort`。[Claude Code 推理档位说明](https://code.claude.com/docs/en/model-config#send-no-effort-level)

### Google Vertex AI

在 `model-routing.json` 中为 Google 原生 Claude 模型设置 `"provider": "vertex"`。
模型 ID 使用 Google 发布的原名，例如 `claude-sonnet-5-5`。顶层 `vertex.credentials`
指向 Google 服务账号 JSON 或包含 `service_account` 的 CLIProxyAPI 凭证。
启动器读取其中的项目和代理，也支持通过 `vertex.project_id`、`vertex.https_proxy`
和 `vertex.region` 指定，区域默认为 `global`。

使用封装凭证时，启动器将标准凭证同步到该 Claude 配置目录的
`cache/vertex-adc/service-account.json`，目录权限为 `0700`，文件权限为 `0600`。
后台会话可持续刷新访问令牌，源密钥轮换后再次启动即可更新副本。
`vertex.model_defaults` 可以按 Claude Code 环境变量名设置各模型别名及子代理模型。
跨提供方切换时重新运行启动器。云端模型准入和配额由 Google Cloud 项目单独管理。

## 自动信任工作目录

在本机 `model-routing.json` 顶层设置 `"auto_trust_workspace": true` 后，
启动器会在交互启动和自动恢复前，将当前目录、所在 Git 仓库及 worktree 的主检出
登记为已信任，跳过 `Accessing workspace` 确认。以后打开的新项目也会自动登记。
这表示你选择自动信任通过该启动器打开的目录，包括其中的项目设置、hooks 和 MCP 配置。

Claude Code 在家目录中接受信任时只记住本次会话，所以家目录通常每次启动都会再问。
启动器直接写入配置中的 `projects[路径].hasTrustDialogAccepted`，也覆盖这种情况。
写入使用与 Claude 相同的配置锁，保留其他配置，并以原子替换避免文件写到一半。
配置损坏或无法写入时，保留原文件，提示原因并继续启动，由 Claude 显示原有确认。

该选项默认关闭；删除该字段或设为 `false` 后停止自动登记，已保存的信任记录仍保留。
它只控制目录信任；工具执行授权仍由 Claude 的权限模式控制。直接运行原生
`~/.local/bin/claude` 不经过启动器。配置文件位置遵循 `CLAUDE_CONFIG_DIR` 和
旧版 `.config.json` 的选择规则，多个配置目录分别记录信任。

## 验证

```bash
python3 -m unittest discover -s tests -p 'test_claude_model_*.py'
```

测试使用临时配置和占位 Claude 程序，覆盖跨进程模型与档位记忆、配置漂移回退、取消、模型移除、配置隔离、
恢复优先级、真实 `fzf` 交互（含过滤态 `←`/`→` 调档、边界止步、自动展开与逐层 `Esc`）、自动信任、worktree 和并发写入，不调用模型 API。

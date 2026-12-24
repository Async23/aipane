# 共享模型清单与 `ai all` 路线

`aipane-models` 让 Claude Code、Pi 和 MiniMax Code 共用模型名称、上下文、输出上限、输入类型和思考档位等信息。三个客户端仍各自管理账号和会话。只想在 `ai all` 中查看已有配置时，直接运行 `ai all --full` 即可。

## 第一次接入本机网关

在仓库根目录运行 `./install.sh`，确认 `~/.local/bin` 在 `PATH` 中，且 `python3` 能导入 PyYAML 6。先在 Pi 中配置并验证本机 HTTP 提供方。以下示例使用 Pi 提供方名 `aiproxy`，只接受 `127.0.0.1`、`localhost` 或 `[::1]` 的本机地址。

```sh
aipane-models init --provider aiproxy --gateway
aipane-models sync --dry-run
aipane-models sync
aipane-models check --gateway
```

- `init` 从 Pi 已启用的模型和 Claude 的同名路线建立 `~/.config/aipane/models.json`，已有清单时会停止。用 `AIPANE_MODELS_CONFIG` 可以指定其他路径。重复传入 `--provider` 可同时导入其他本机提供方。已有 Claude 路线的条目默认写入 `cpm`，其余条目默认写入 `pm`。
- `--gateway` 要求网关支持 `GET /muse-code/models`。初始化时只在线核对第一个提供方，检查时可用 `--provider` 指定目标。普通 `init`、`sync`、`check` 和打开菜单均可离线操作。目录可见性无法证明远端额度或本机隧道可用。
- `sync --dry-run` 列出会变动的文件。`sync` 先校验所有目标，再分批暂存并替换有变化的文件。若写入失败会尝试回滚。首次接入建议先备份个人配置，尤其是含有注释的 YAML。MiniMax 的 `custom_provider` 区块会重新序列化。
- `check` 只读。退出码 `0` 表示已同步，`1` 表示有待同步文件，`2` 表示清单、配置或网关检查失败。

按 [MiniMax Code 安装说明](mcode-integration.md#pre-launch-model-picker) 启用启动器。MiniMax Code 的 Agent 功能仍然需要原生账号登录。首次使用时请先在原生客户端完成登录。

在新终端运行 `ai m` 查看模型，运行 `ai m provider list --json` 检查原生客户端识别的提供方。输出可能包含个人配置，请勿公开整份结果。`ai m -- --help` 可以查看原生客户端的参数。

## 后续新增或修改模型

如果网关已登记模型，可先预览再同步。将示例中的 `org/example` 换成网关实际返回的模型 ID。

```sh
aipane-models add org/example --billing "团队额度" --dry-run
aipane-models add org/example --billing "团队额度"
aipane-models check
```

`add` 默认作用于 `cpm`。只给 MiniMax Code 添加时传入 `--targets m`。网关缺少容量信息时，用 `--context` 和 `--output` 指定已确认的 token 数。网关返回的隐藏模型、明确不支持工具调用的模型以及标为 Antigravity 的模型会被排除。CLIProxyAPI 的目录和认证只用于明确配置的本机路线。

已有条目直接编辑清单，再运行 `sync --dry-run`、`sync` 和 `check`。一个模型条目的示例如下。

```json
{
  "provider": "aiproxy",
  "id": "org/example",
  "name": "Example",
  "targets": "cpm",
  "context": 200000,
  "output": 16000,
  "input": ["text", "image"],
  "reasoning": true,
  "thinking": {"low": "low", "high": "high"},
  "effort": "high",
  "billing": "团队额度"
}
```

- `provider` 和 `id` 共同标识条目。Claude 的路线按模型 ID 存储，同一 ID 只能指定一个 Claude 提供方。非默认 Claude 路线须在 `model-routing.json` 中预先配置，再在条目中指定 `claude_provider`。
- `pi_context`、`pi_output`、`claude_label` 和 `claude_efforts` 可保留各客户端的差异。`effort` 为 MiniMax 的模型默认档位，也用于初始化 Pi 中尚未设置的档位。Pi 中已手动选择的档位会保留。
- Claude 和 Pi 的压缩窗口仍由 `~/.config/aipane/compaction-windows.json` 管理。`--compact` 只在首次登记时设置初始窗口。MiniMax 使用自己的全局压缩规则。
- 同步合并已登记的配置，保留无关模型、默认模型和额外设置。删除清单条目或缩减 `targets` 只停止后续同步。需要移除已有模型时，在对应客户端中单独删除。

## 认证与配置边界

清单和菜单记忆只保存引用及模型信息。请勿在清单中粘贴密钥。MiniMax 的 `custom_provider.aipane-<提供方>` 使用环境变量引用。启动器核对提供方、协议和本机地址后，在启动原生客户端时从 Pi 的 `auth.json` 读取同名提供方的 API Key，也可读取 Pi 配置中的字面量密钥。启动器不会执行取密钥的脚本。原生 `mcode` 直接启动时需要自行提供这些环境变量。显式使用其他 `--profile` 时跳过自动加载。

## `ai all` 如何识别路线

**MiniMax Code** 同时读取 `provider` 和 `custom_provider`。原生模型保留 `minimax/模型名`，自定义模型会以 `custom_provider:aipane-aiproxy/org/example` 形式传给 `--model`。手动输入支持 `m:aipane-aiproxy org/example`。一次性指定的模型可能和会话默认值不同。`ai all` 统计最近使用记录时优先采用该会话最近一条用量记录中的模型，缺少用量记录时再读取会话设置。

**Codex** 读取 `config.toml`、`<名称>.config.toml` 及旧版 `[profiles.<名称>]`。具名路线列出它声明的模型及 `model_catalog_json` 中的模型。只有提供方、缺少模型目录时，可手动输入 `x:路线名 模型ID`。同名时优先使用 profile。默认账号的模型缓存只供默认路线使用。

若某个 Codex profile 需要使用同一台本机网关，可在清单顶层加入以下字段。示例假定 profile 名为 `local`，使用已在 Codex 主配置中声明的 `relay` 提供方，其 `base_url` 与 Pi 的 `aiproxy` 一致，且 `env_key` 也与示例一致。

```json
{
  "codex_profiles": {
    "local": {
      "provider": "relay",
      "pi_provider": "aiproxy",
      "env_key": "RELAY_API_KEY",
      "model": "org/example",
      "effort": "high"
    }
  }
}
```

该设置只对 `ai all` 选择这个 profile 启动的 Codex 进程生效。直接运行 `ai x` 或 `codex` 仍沿用原配置。无需复用 Pi 认证时，省略 `pi_provider` 和 `env_key`。

**dsh-TUI** 读取启用的 Cordis 插件中声明的 `config.provider` 和 `config.models`。模型由插件代码动态生成时，可在该插件目录 `~/.dsh/plugins/<插件名>/aipane-models.json` 写入以下声明。插件升级后应核对声明是否仍然匹配。

```json
{
  "provider": "example",
  "models": [
    {"id": "org/example", "name": "Example", "contextWindow": 200000,
     "efforts": ["low", "high"], "effectiveEffort": "high"}
  ]
}
```

扫描目录不会执行插件代码。默认路线按 dsh-TUI 的完整显式配置、已保存的 `/model` 选择、`agent-default-model` 的顺序确定。选择其他模型时，启动器用单次 `--patch` 同时指定界面与底层模型，保留原来的用户配置。

# 各入口怎样发现技能

按 2026-12-15 核对的 CLI 和 [Agent Skills 规范](https://agentskills.io/specification) 编写。脚本从 `ai --help` 读取本机入口，不执行其中的启动命令。换版本、预设、插件或配置目录后，原生列表优先。

## 范围与命名

共享根为 `~/.agents/skills`。可移植单元采用 `<名称>/SKILL.md`，YAML 头保留 `name` 和 `description`，目录名与名称一致。链接整个目录可保留脚本和资源。目录软链与只链接 `SKILL.md` 在部分宿主上行为不同。

| 序号 | 入口与原始资料 | 用户级来源 | 项目范围与影响可见性的规则 |
|---:|---|---|---|
| 1 | [Claude Code](https://code.claude.com/docs/en/skills) `c` | `~/.claude/skills`、已启用插件 | `.claude/skills` 可随工作路径加载。插件使用 `插件名:技能名`。个人目录需单独暴露。兼容的旧 commands 另核对。 |
| 2 | [Codex](https://developers.openai.com/codex/skills/) `x` | 共享根、`$CODEX_HOME/skills`（通常为 `~/.codex/skills`）、系统与管理员来源 | 从工作目录向上到仓库根查找 `.agents/skills`。核对 `[[skills.config]]` 的 name、path、enabled 和 `agents/openai.yaml` 的隐式调用策略。上层插件清单可为软链来源加前缀。 |
| 3 | [dsh-TUI](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/skills.md) `d` | `$DSH_HOME/skills`（通常为 `~/.dsh/skills`）、共享根、预设及随包目录 | 默认文件提供器依次考虑项目 `.dsh/skills`、项目 `.agents/skills`、自定义根、用户专用根、共享根、随包技能。预设可改为按需搜索。 |
| 4 | [Grok CLI](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/08-skills.md) `g` | `~/.grok/skills`、共享根、兼容目录、插件与内置 | 逐层查找 `.grok/skills`、`.agents/skills`。核对 `[compat.claude]`、`[compat.cursor]` 和 `[skills]` 中的 paths、ignore、disabled。以 `grok inspect --json` 的来源和禁用状态为准。 |
| 5 | [Pi](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/skills.md) `p` | `~/.pi/agent/skills`、共享根、settings 的 skills 和包 | `.pi/skills` 与项目 `.agents/skills`。递归搜索遇到一个技能后停止深入。核对扩展过滤，使用 skill-control 时检查 blockedPaths。显式调用为 `/skill:名称`。 |
| 6 | [Kimi Code](https://www.kimi.com/code/docs/en/kimi-code-cli/customization/skills) `k` | `$KIMI_CODE_HOME/skills`（通常为 `~/.kimi-code/skills`）、共享根 | 项目根 `.kimi-code/skills` 和 `.agents/skills`。同一范围优先专用目录，`--skills-dir` 替换自动发现。嵌套包还取决于子技能声明。 |
| 7 | [Antigravity CLI](https://antigravity.google/docs/skills/) `a` | `~/.gemini/config/skills`、共享根及 CLI 兼容目录 | 项目 `.agents/skills`，另核对 `skills.json`、插件、版本目录及启动器 `--add-dir`。aipane 的 agy 启动器还会补入家目录范围内含共享技能的父目录。默认按直接子目录发现。 |
| 8 | [MiniMax Code](https://github.com/MiniMax-AI/minimax-code/blob/009354d/packages/local-runtime/src/skills/roots.ts) `m` | Agent 专用及 `~/.minimax/skills`、可配置的外部根、内置库 | 核对 `skills.external.enabled`、sources 和 walkUp。默认读取工作区 `.minimax/skills`、`.claude/skills`、`.agents/skills`，外部用户根依次为 Claude、Codex、共享根。 |

## 影响实际加载结果的细节

- **Codex** 按顺序应用 `[[skills.config]]`，每条使用 `name` 或 `path` 中的一种。名称按实际限定名匹配，路径按解析软链后的 `SKILL.md` 匹配。同一技能最后命中的规则生效，后面的 `enabled = true` 可撤销前面的禁用。两种选择器也可相互覆盖，同时填写两者的单条规则会被忽略。
- **Grok** 单独检查 Claude 的用户插件安装记录及 Grok 的 `[plugins]` 设置。关闭 `[compat.claude] skills` 后，已启用插件的技能仍可出现在 `grok inspect --json` 中并标为 `disabled`。查看 `plugin_entries` 的禁用状态和同名冲突，用户技能的 `invocable_as` 可能为 `user:名称`。不要把插件是否启用、插件技能是否可用和同名冲突合成一个判断。
- **Antigravity** 在家目录运行时，`~/.agents/skills` 属于工作区。在家目录的子目录内，`ai a` 会为存在共享技能的父目录补入 `--add-dir`，共享根优先于 `~/.gemini/config/skills`。在家目录外且未显式添加家目录时，个人专用目录优先。跨目录对比时用 `--workspace` 指定场景。
- **MiniMax** 的独立技能加载器忽略 `disable-model-invocation` 和 `user-invocable`。其 `manual` 和 `hidden_command` 不沿用 Claude 的声明。MiniMax 和 Codex 都支持目录软链，单独将 `SKILL.md` 链到其他文件的入口会被忽略，见 `unsupported`。

## 判读

- JSON 的 `summary` 给出并集、共同覆盖和同名差异数。`visible` 按声明名归一，保留各自的路径、调用名和 `SKILL.md` 的 SHA-256 摘要。相同摘要只证明该入口文件一致，脚本、资源和权限要另查。`manual` 提示文件中声明的限制，宿主是否遵守取决于实现。Claude 和 Pi 可用 `disable-model-invocation` 保留手动入口。Codex 的 `allow_implicit_invocation: false` 不等于 `enabled = false`。
- MiniMax 的 `plugin_cache` 只表明磁盘上有插件文件。可用 `mcode plugin list --json` 核对已安装并启用的版本，再用当前会话的技能列表确认实际命令。缓存和内置目录可能包含已停用、条件加载或被同名技能遮挡的条目。
- `different_text` 统计同名用户副本及被选中的插件入口文件是否不同，包含优先级较低的副本。`different_effective_text` 仅比较本次各入口选中的文件。前者为真、后者为假时，当前入口内容一致，换工作目录后仍可能发生变化。
- `--workspace` 标出项目到仓库根的候选路径，供定位同名遮挡。它不模拟信任状态、远端会话、所有扩展、预设、清单和上下文预算。宿主专属插件、单文件命令、系统目录、内置命令与缓存不纳入用户技能同步。已识别且可用的插件别名可满足同名覆盖。
- 需要证明某项真的可用时，核对同一工作目录和相同启动配置下的原生列表。Claude 可看 `/skills` 和插件清单，Codex 可用 [App Server](https://developers.openai.com/codex/app-server/) 的 `skills/list`，Grok 可用上表命令。其余以实际选择器、技能提供器或工作区 API 为准。不要为盘点发模型请求或在当前 tmux 窗格执行单工具 `ai <代码>`。
- 有些宿主在当前上下文只保留摘要、裁剪列表或推迟加载。新进程能发现而旧会话没有时，优先使用宿主重载功能。不要终止正在运行的会话。

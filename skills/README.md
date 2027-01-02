# aipane Agent Skills

`aipane` 提供 **21 个中文 Agent Skills**，其中 **5 个**配套终端工作台，**16 个**通用工作流技能可独立复用。

## 技能目录

每个技能的完整规则、触发边界与验收标准以其各自的 `SKILL.md` 为唯一事实来源：

| 序号 | 分类 | 技能名称 | 用途说明 | 运行依赖 | 入口 |
|---:|---|---|---|---|---|
| 1 | 工作台配套 | `aip-sessions` | 零索引查询、定位并读取跨 8 个编程 Agent 的本地会话历史与同窗口 tmux pane 交接 | 本机已安装 `aipane-sessions` CLI | [SKILL.md](aip-sessions/SKILL.md) |
| 2 | 工作台配套 | `aip-agent-upgrade` | 原地升级本机 Agent CLI，选中 Pi 时一并更新用户级扩展包。支持 `--check` 只读核对、`--pre`/`--channel` 轨道控制与真实入口/`aipane-doctor` 集成验收 | Python 3.9+；本机已加载 `ai` 的 `aipane` 工作台与各 Agent 原安装来源 | [SKILL.md](aip-agent-upgrade/SKILL.md) |
| 3 | 工作台配套 | `aip-agent-theme` | 直接调用时按系统当前明暗同步全部 tmux 会话中的 `agy` 和 `codex` 主题，无需重启。可限定 Agent、会话、窗口或窗格，指定主题，或用 `--check` 只读检查 | Python 3.9+、`tmux` 和运行中的 `agy` / `codex` CLI。无需 `aipane` 启动器 | [SKILL.md](aip-agent-theme/SKILL.md) |
| 4 | 代码与文档治理 | `aip-semantic-residue-review` | 概念、状态模型或接口契约变更后，全仓审计旧逻辑、旧假设与过期分支残留 | 无（纯文档，可独立复用） | [SKILL.md](aip-semantic-residue-review/SKILL.md) |
| 5 | 代码与文档治理 | `aip-readme-governance` | 约束 README 只承载稳定入口与权威文档索引，避免多处重复维护 | 无（纯文档，可独立复用） | [SKILL.md](aip-readme-governance/SKILL.md) |
| 6 | 独立评审与思考 | `aip-cold-critique` | 切断长上下文，按体裁用零前情、隔离配置的多通道异构模型做对抗挑刺（可选开放问题先行异构只读探路 `--mode scout`），支持 Codex `fast` 档、逐路落盘续跑并直接交付精简校准结论 | Python 3.9+；本地 CLI（与 `aipane` 对齐的 8 个 Agent：`claude`/`codex`/`dsh`/`grok`/`pi`/`kimi`/`agy`/`mcode`）或 OpenAI 兼容 API（可独立复用） | [SKILL.md](aip-cold-critique/SKILL.md) |
| 7 | 独立评审与思考 | `aip-first-principles` | 从底层约束、边界前提与可核验证据分析架构缺陷与方案取舍 | 无（纯文档，可独立复用） | [SKILL.md](aip-first-principles/SKILL.md) |
| 8 | 写作与知识库 | `aip-article-polish` | 将素材、初稿或内部复盘去过程残留、按需做“领域移植”深度脱敏，改写为视角统一的公开独立长文 | 无（纯文档，可独立复用） | [SKILL.md](aip-article-polish/SKILL.md) |
| 9 | 写作与知识库 | `aip-obsidian-cli` | 查搜管理走官方 Obsidian CLI（不占 MCP 上下文），写正文走 Agent 原生文件编辑并回读校验 | 官方 `obsidian` CLI（可独立复用） | [SKILL.md](aip-obsidian-cli/SKILL.md) |
| 10 | Skill 编写规范 | `aip-skill-craft` | 编写、精简与重构 `SKILL.md` 和 `AGENTS.md` 的内容分层与删减测试 | 无（纯文档，可独立复用） | [SKILL.md](aip-skill-craft/SKILL.md) |
| 11 | 图表与可视化 | `aip-er-diagram` | 按真实代码/表结构画精简 ER 图：只画实体与基数、省略字段，手写 SVG 布局渲染 PNG 并读回自检，附基数速查表与 Mermaid 文本版 | 无（纯文档）；渲染需 `rsvg-convert` 或等效 SVG→PNG 渲染器 | [SKILL.md](aip-er-diagram/SKILL.md) |
| 12 | 图表与可视化 | `aip-image-annotate` | 在原图上无损叠加高精度标注（线框、荧光高亮、箭头、编号徽章、标签、马赛克打码、聚光灯），内置保真门禁、草图差分定位、明暗底自适应墨迹吸附与逐通道像素零劣化审计 | Python 3.9+（门禁与剪贴板零依赖；渲染需 Pillow） | [SKILL.md](aip-image-annotate/SKILL.md) |
| 13 | 图表与可视化 | `aip-excalidraw` | 绘制、增量修改与分级校验标准 `.excalidraw` 及 Obsidian `.excalidraw.md` 图，内置零依赖辅助脚本支持紧凑摘要、插件 2.30.0+ 原生 CLI 原子补丁、声明式分区排版与手改保护 | Python 3.9+；标准格式可选 `excalidraw-canvas` CLI，Obsidian 格式需官方 `obsidian` CLI 与 Excalidraw 插件（可独立复用） | [SKILL.md](aip-excalidraw/SKILL.md) |
| 14 | 复盘与度量 | `aip-postmortem` | 面向已完成的多 Agent 协作任务做证据驱动的事后复盘：确定性采集跨 CLI/Swarm/子 Agent/Git 时间线与遥测，按角色评估各模型档位表现，幂等落盘可跨次聚合的复盘账本，并渲染精确比例 SVG/PNG 耗时拓扑图与 Markdown 报告 | Python 3.9+（纯标准库，可独立复用）；可选本机 `aipane-sessions` CLI 与 `rsvg-convert` 等 SVG→PNG 光栅化器（缺失时优雅降级） | [SKILL.md](aip-postmortem/SKILL.md) |
| 15 | 工作台配套 | `aip-skill-sync` | 按实际启动入口盘点技能并集、禁用、插件别名和同名差异，按需补齐缺失软链 | `ai`、Python 3.11+、PyYAML 6 | [SKILL.md](aip-skill-sync/SKILL.md) |
| 16 | 工作台配套 | `aip-skill-update` | 按真实来源核对版本，快进干净 Git 仓库，校验并更新锁定安装，按原渠道处理厂商和插件 | `aip-skill-sync` 及其依赖、Git | [SKILL.md](aip-skill-update/SKILL.md) |
| 17 | 独立评审与思考 | `aip-xqc-with-qc` | 接手复杂任务，主动发现遗漏，用独立证据核验会改变决策的假设和实际结果 | 无（纯文档，可独立复用） | [SKILL.md](aip-xqc-with-qc/SKILL.md) |
| 18 | 会话收尾 | `aip-bye` | 说“能关吗”即可核实退出会中断什么、还有什么没收尾，以及新会话能否接手 | 无（纯文档，可独立复用） | [SKILL.md](aip-bye/SKILL.md) |
| 19 | 独立评审与思考 | `aip-anchor` | 从熟悉的例子理解新知识，辨别类比的边界，找到下次能用的判断线索 | 无（纯文档，可独立复用） | [SKILL.md](aip-anchor/SKILL.md) |
| 20 | 独立评审与思考 | `aip-quiz` | 把用户当作已经学会的人，直接出题，按回答追问，只补没想通的地方 | 无（纯文档，可独立复用） | [SKILL.md](aip-quiz/SKILL.md) |
| 21 | 搜索与核实 | `aip-web-search` | 按渠道搜索、读页或检索 X，预览请求并保留上游返回的业务字段 | Python 3.11+、PyYAML 6，按需配置对应 Key 或官方 CLI | [SKILL.md](aip-web-search/SKILL.md) |

### 多渠道联网搜索

运行 [`aip-web-search`](aip-web-search/SKILL.md) 离线查看各渠道的操作和配置状态。当前 Agent 按任务选择来源，各家可能分别计费。用 `aip-web-search codex find --help` 查看页内查找示例。

图中实线表示可选路径，金色虚线表示按需续期。图下方的 Kimi → DeepSeek 顺序仅适用于旧版自动读页。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="aip-web-search/assets/architecture-dark.png">
  <img src="aip-web-search/assets/architecture-light.png" alt="本机 aip-web-search 的六家云端搜索路径和按需认证" width="100%">
</picture>

[安装与配置](aip-web-search/references/usage.md) · [各家接口和权限](aip-web-search/references/architecture.md)

### 就当我已经学会了，考考我

刚拿到一篇文章，还没读也可以试。贴上材料或接着上文说一句就行。

> $aip-quiz 先考我第一篇。

每次只问一题。理由讲清了就换题，猜对了就追问依据，卡住了就补上那一点。想看同一道题如何随回答变化，见[试用题](aip-quiz/tests/cases.md)。

### 给新知识找个抓手

刚弄懂一件事，觉得在哪里见过，却说不出两者有什么联系时，可以接着上文发一句 `$aip-anchor`。

> 同一个模型名，后台却换了版本。这种设计叫什么？和封装有关吗？

可以从 Git 分支名和提交号的区别入手。分支名可以指向新提交，提交号依然能指向原来的提交。下次想复现结果时，就知道该核对自己记下的是固定版本，还是一个会改变指向的名字。

直接用当前对话即可。需要回看旧例时，可选用 `aip-sessions` 技能（依赖本机 `aipane-sessions` CLI）或 `aip-obsidian-cli`。更多示例见[七组试用题](aip-anchor/tests/cases.md)。

### 能关了吗？

在当前会话里问“能关吗”，也可以直接点名 `$aip-bye`。要检查其他目标，可以说“隔壁那个窗格能关吗”或“整个窗口能关吗”。技能会给出判断，窗口由你自己关。

> 可以关。导入结果已经保存，操作手册里的表名也和实际一致了。明天按手册就能继续。

> 先别关整个窗口。右下角的导出还在写文件，关窗会中断。等它显示导出成功就可以关。

### xQc with QC

> **We are all xQc outside our domains of expertise.**
>
> 在各自的专业领域之外，我们都是 xQc。

*When you're having an xQc moment.* 你知道要什么，却没把握列全问题，甚至不知道该怎么验收。QC 取自 Quality Control，指把发现遗漏和验证结果也委托给 Agent。

在支持 `$` 点名的宿主里，接着已有任务调用即可。

```text
$aip-xqc-with-qc

这事我把控不了，你来。时间、Token 管够。
```

## 安装方式

### 方式一：通过 `skills` CLI 安装（推荐）

```bash
# 安装全部技能
npx skills add Async23/aipane

# 仅安装指定技能（不依赖 aipane 终端工作台时可按需挑选）
npx skills add Async23/aipane --skill aip-cold-critique
npx skills add Async23/aipane --skill aip-semantic-residue-review
```

### 方式二：按需复制或软链单个技能目录

将所需技能目录复制到你的 Agent 技能目录（例如 `~/.agents/skills/`、`~/.claude/skills/` 或项目级 `.agents/skills/`）：

```bash
git clone https://github.com/Async23/aipane.git ~/.aipane
cp -r ~/.aipane/skills/aip-semantic-residue-review ~/.agents/skills/
# 若已在本机维护 aipane 仓库，也可使用软链保持同步
ln -sfn ~/.aipane/skills/aip-cold-critique ~/.agents/skills/aip-cold-critique
```

## 同步与更新工作台技能

把两个技能装在同级目录。它们用 Python 3.11+ 的 `tomllib` 解析宿主 TOML 配置，用 PyYAML 6 的 `safe_load` 读取多行技能声明和 YAML 配置。搜索技能也使用 PyYAML 解析 dsh 配置。以下命令均在仓库根目录运行。

```bash
python3 -B skills/aip-skill-sync/scripts/sync.py --check
python3 -B skills/aip-skill-update/scripts/update.py --offline
python3 -B skills/aip-skill-update/scripts/update.py --check --only SKILL_NAME
```

同步只增补缺失的目录链接。更新按实际来源处理，同一个 Git 检出中的技能会一起更新。写入需使用 `--apply`。第三方检出目录之外的仓库及当前脚本所在仓库默认只查，需用 `--allow-repo` 逐个指定才能快进。详细规则见[宿主发现范围](aip-skill-sync/references/hosts.md)与[更新渠道和恢复](aip-skill-update/references/providers.md)。

## 边界说明

- **运行时解耦**。工作台配套技能的依赖见上表。其余 16 个技能均可独立使用。
- **命名空间**：本目录全部技能统一使用 `aip-*` 前缀，避免与宿主内置技能或社区同名技能冲突（工作台命令使用 `aipane-*` 前缀，搜索技能与本机命令同名，均为 `aip-web-search`）。`v0.1.0` 曾以 `aipane-*` 前缀发布其中首批 8 个技能，现已统一迁移至 `aip-*`。
- **元数据入口**：本目录全部技能统一以各自 `SKILL.md` 为唯一元数据入口，不附带 `agents/openai.yaml` 等单宿主展示配置（由 `tests/test_skills_layout.py` 校验）。
- **触发方式**。在支持 `disable-model-invocation` 的宿主中，`aip-cold-critique` 需点名调用。其余技能可按自然语言意图触发。
- **按需配置**：`aip-obsidian-cli` 需要在个人 `AGENTS.md` 或调用指令中指定实际 Vault 名称；`aip-cold-critique` 至少需要配置一个可用后端（默认在执行前展示单轮确认菜单供选择数量/模型/effort，也支持通过 `COLD_CRITIQUE_CHANNELS` 设定预设默认通道）；`aip-postmortem` 可选通过 `AIPANE_POSTMORTEM_DIR` 与 `AIPANE_POSTMORTEM_REPORT_DIR` 自定义账本与报告镜像目录，详见各自 `SKILL.md`。

## 自测

```bash
# 独立运行技能目录内单元测试
python3 -m unittest discover -s skills/aip-cold-critique/tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-agent-upgrade/tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-agent-theme/tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-image-annotate/tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-excalidraw/tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-postmortem/tests -p 'test_*.py'

# 强制运行图片标注技能的 Pillow 像素级与零劣化审计测试（需已安装 Pillow）
AIPANE_IMAGE_ANNOTATE_REQUIRE_PIL=1 python3 -m unittest discover -s skills/aip-image-annotate/tests -p 'test_*.py'

# 通过仓库顶层桥接测试同时校验技能契约与配套脚本
python3 tests/test_skills_cold_critique.py
python3 tests/test_skills_agent_upgrade.py
python3 tests/test_skills_agent_theme.py
python3 tests/test_skills_image_annotate.py
python3 tests/test_skills_excalidraw.py
python3 tests/test_skills_postmortem.py
python3 tests/test_skills_sync_update.py
python3 tests/test_skills_web_search.py
python3 tests/test_skills_layout.py
```

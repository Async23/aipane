---
name: aipane-cold-critique
description: 物理切断长上下文，将结论、方案、文章或代码对照投入零前情异构评审通道做客观挑刺；遇到开放检索/排障新问题时支持先并行异构只读探路（--mode scout），合并事实后再零前情冷审收敛。仅在用户点名 /aipane-cold-critique 或明确要求“冷审”“反附和盲测”“零前情挑刺”时使用。
disable-model-invocation: true
user-invocable: true
argument-hint: "[可选：新问题、文件路径、指定通道（支持 + 与 +fast），或直接审上轮结论]"
---

# 零前情对抗冷审契约

打破长上下文“顺着说”与同源盲区：先确保待审事实扎实（开放问题可先并跑异构只读探路），再剥离前情交给彼此独立的异构模型纯文本挑刺，最终向用户直接交付清晰可落地的结论。

## 1. 隔离与剥壳边界

1. **禁止同会话自辩**：严禁在当前上下文内自评替代外部冷审，也不得在收到冷审结果后替原稿强行辩解；对冷审指出的疑点，必须回查一手源码、文档或本机配置核实。
2. **剥壳留前提与事实显式化**：
   - **手动剥壳**：去掉寒暄、上下文指代（如“正如刚才所说”）与个人/企业敏感实体；**必须把已核实的本机配置、真实数据统计、界面/截图布局事实与 OS/版本号显式写进初稿**（`critique` 通道无工具且脚本会剥离外链图床，未写明的现状会逼着评审通道按旧记忆瞎猜）。
   - **脚本自动剥壳**：`--mode critique` 默认剥离 YAML frontmatter、文末参考/检查章节与外链 URL（保留锚文本）；`--mode scout` 自动保留外链 URL 供检索；加 `--redact-paths` 脱敏本机主目录路径。
3. **真实隔离与会话清理**：所有通道统一经 `scripts/run_cold_critique.py` 并发执行（对齐 `aipane` 的 8 个本地 CLI：`claude`/`codex`/`dsh`/`grok`/`pi`/`kimi`/`agy`/`mcode`，外加 OpenAI 兼容 API；`critique` 在新建空临时目录禁工具/沙箱运行，`scout` 在 `--cwd` 只读运行）；各后端可用状态、隔离级别与 `effort` 支持以 `--list-backends --json` 为唯一事实来源。脚本默认自动清理 `agy` 临时孤儿会话（排查时可加 `--keep-sessions` 保留）；`mcode exec` 无独立会话删除子命令，冷审运行目录隔离在新建空临时目录中，不干扰工作区 `--continue`。

## 2. 三类输入路由与单轮确认

1. **按输入类型路由**：
   - **已有待审物**（上轮结论、本地文章/方案、隔壁 pane 输出）：剥壳后直跑 `--mode critique`，按体裁选 `--profile`（`decision` 方案选型与排障拍板、`summary` 观点总结、`article` 公开长文、`code` 代码/架构对照）。
   - **封闭事实新问题**（约束已在当前仓库/本机查清，核心在方案取舍）：先核实本机事实写出紧凑可证伪初稿落盘，再跑 `--mode critique --profile decision`。
   - **开放检索 / 多源摸排新问题（双源取证 → 冷审收敛）**：当结论依赖外部网页/开源生态检索或跨目录未知线索、单路搜索易漏关键候选时，调用方在自身检索核验的同时，并发运行 `run_cold_critique.py --mode scout` 拉起 **1 路异构只读通道**（如宿主为 `agy` 拉 `codex`，宿主为 `codex` 拉 `agy`/`claude`）对原问题独立取证；将双方经核实的事实与候选合并成初稿落盘后，再跑 `--mode critique` 做零前情挑刺。
2. **跳过确认条件**：用户已指定通道/模型（支持 `+` 串联多通道、`codex:...@max+fast` 或 `(fast)` 加速档及常见分隔符变体）、要求“沿用上次”，或声明“按默认直接跑”时直接执行。
3. **默认单轮确认菜单**：其余情况先运行 `python3 <skill目录>/scripts/run_cold_critique.py --list-backends --json`，一次性展示动态预设（来自 `presets`，配置了 `COLD_CRITIQUE_CHANNELS` 则置为预设 1；日常优先 `high`/`xhigh`，关键终稿开 `max`）及各后端可用摘要，供用户选号或自由指定组合。

## 3. 脚本调用

仅依赖 Python 3.9+ 标准库。通道语法：`<backend>[:<model>][@<effort>][+fast][#<ENV_PREFIX>]`（支持 `codex`/`agy`/`claude`/`grok`/`dsh`/`pi`/`kimi`/`mcode`/`openai` 及别名 `antigravity`、`dsh-tui`、`minimax`、`minimax-code`；`-c` 支持用 `,`/`;`/` + `一次串接多路；`--fast` 可对本次全部 `codex` 通道开加速档；超时默认按 effort 设值：`300s`/`900s`/`1200s`，`--timeout 0` 不设超时）。

```bash
# 探测可用后端、隔离级别、模型摘要与真异构推荐预设
python3 <skill目录>/scripts/run_cold_critique.py --list-backends --json

# 开放检索问题：先拉 1 路异构只读探路（保留外链 URL，只读当前工作区/网页）
python3 <skill目录>/scripts/run_cold_critique.py \
  --mode scout --out-dir /path/to/scout_run --json -c codex:6.2-astra@max+fast --file /path/to/question.md

# 零前情冷审（方案拍板用 decision；审文章/代码改 article/code；也可纳入 mcode 等异构通道）
python3 <skill目录>/scripts/run_cold_critique.py \
  --mode critique --profile decision --out-dir /path/to/cold_run --redact-paths --json \
  -c "codex:6.2-astra@max+fast + claude:k3@max + mcode:M4@high" --file /path/to/target.md

# 若个别通道超时或失败，用相同 --out-dir 加 --resume 仅补跑未成功通道
python3 <skill目录>/scripts/run_cold_critique.py \
  --profile decision --out-dir /path/to/cold_run --resume --redact-paths --json \
  -c "codex:6.2-astra@max+fast + claude:k3@max + agy:neon@xhigh" --file /path/to/target.md
```

## 4. 证据边界与精简交付契约

**证据边界**：冷审产出的是可逐条核对的反驳清单，不是自动裁决；须核对区分**原命题真硬伤**、**无工具通道凭旧记忆误判**与**剥壳漏写前提**。

**面向最终读者的说人话交付（默认一次读懂，不刷屏审稿订正报告）**：

1. **直接给最终结论与拍板建议（放最前）**：用日常语言直接回答当前问题，给出推荐做法、适用前提与下一步动作。**若用户直接带新问题调用（未读过后台初稿），正文禁止汇报“相比初稿撤回/修改了什么”；禁止照搬冷审通道的评审黑话（如“分类轴混杂”“正交焊死”），抽象反驳一律转化为贴近当前场景的一句话具体反例**。
2. **关键校准点（仅在审已有结论/文稿或存在关键方案分歧时保留，限 2–4 条）**：每条一句话讲清“改了什么及具体原因”。
3. **校准记录与底稿（文末 2–3 行收口）**：附通道成败耗时摘要及 `--out-dir` 下的探路记录（若有）、初稿、剥壳稿与冷审 JSON 路径。仅当用户明确要求逐条审校时，才展开全量清单。

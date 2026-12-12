# 跨次聚合查询、报告排版与可选生态集成

本文件覆盖 `rollup` 跨次查询、`sample_band` 统计护栏、Markdown/Mermaid 与 SVG/PNG 交付规范、个人笔记库挂载配方，以及向其他技能的可选交接契约。

## 1. 跨次只读聚合（`rollup`）与 `sample_band`

### 常用查询命令

```bash
# 按模型档位（canonical_key）聚合近 90 天表现，可按角色过滤
python3 <skill目录>/scripts/postmortem.py rollup --group-by model --days 90 --json
python3 <skill目录>/scripts/postmortem.py rollup --group-by model --role reviewer --days 90 --json

# 按角色（及角色×模型）聚合耗时均值/中位/P90、成功率、返工率与审查指标
python3 <skill目录>/scripts/postmortem.py rollup --group-by role --days 90 --json

# 按脱敏拓扑签名（shape_signature）聚合复用频次、成功率（按 outcome）、返工率与平均/中位/P90 墙钟
python3 <skill目录>/scripts/postmortem.py rollup --group-by shape --days 180 --json

# 手工编辑或删除 runs/*/*.run.json 后，逐份重新校验并重建派生索引（非法/含凭据记录记入 skipped_files）
python3 <skill目录>/scripts/postmortem.py rollup --rebuild-index [--root <ledger_dir>] --json
```

### 各分组核心聚合口径

- **审查比率口径（统一）**：`factual_precision = sum(review_factual_hits) / sum(review_findings_total)`（仅计入同时观测到分子的 span）；`review_acceptance_rate = sum(review_accepted_fixes) / sum(review_findings_total)`（仅计入同时观测到采纳数的 span，绝不把缺测分子当成 `0`）。
- **角色与形状统计**：`role` 与 `shape` 分组均输出 `avg_duration_s`、`median_duration_s`、`p90_duration_s`、`success_rate`（`outcome == "completed"` 占比）与 `rework_rate`；人类可读文本表对 `role` 拆分为独立的 `Role` 与 `Model` 列并对 `|` 做转义，避免列错位。
- **长尾计数口径**：仅当 `is_straggler == true` 且 `tail_over_median_s > 0` 时计入长尾次数。

### `sample_band` 置信度护栏

`scripts/schema.py::sample_band(count)` 为每组聚合结果附加样本量分档，避免根据 1–2 次偶然表现过早下结论：

| 序号 | 样本量 `n` | `sample_band` | 解读与行动边界 |
| ---: | :---: | :--- | :--- |
| 1 | `n < 3` | `insufficient_data` | 仅陈述已观察到的事实与待验证假设；**不要据此建议永久剔除或固化某模型/档位** |
| 2 | `3 <= n <= 7` | `early_signal` | 可呈现初步趋势（如某模型连续拖长尾或审查命中稳定），需明示样本仍有限 |
| 3 | `n >= 8` | `calibrated` | 具备稳定实证参考价值，可用于团队编排选型、effort 档位取舍与候选形状模板化决策 |

> **零自动结晶红线**：即便某 `shape_signature` 在 `rollup --group-by shape` 中高成功率出现 ≥3 次，也只输出只读建议由用户拍板，绝不自动改写任何 `SKILL.md`、`AGENTS.md` 或编排配置。

## 2. 渲染产物、光栅化与 Markdown/Mermaid 约定

执行 `postmortem.py render --run <run.json>` 前会先跑 `validate_run`（失败退出 `3`，零目录创建与写盘），通过后在 `--out-dir`（默认 `<ledger_root>/reports/YYYY-MM/`）确定性产出：

1. **`<run_id>.svg`**：纯 Python stdlib 生成的四带编辑风静态矢量图（顶栏 KPI → 基于真实 `topology.edges[]` 的宏观拓扑带 → 严格线性泳道甘特与微徽章 → 底栏耗时占比与最多 3 条精选结论卡）；内置全部具体 Hex 色值（样式/属性零 CSS `var()`，防止 `rsvg-convert` 渲染为纯黑）与 `compact` / `standard` / `dense` 自适应密度，时间默认按事件当地时区展示；长尾斜纹仅基于真实 `tail_over_median_s > 0` 绘制，绝不虚构回退比例。
2. **`<run_id>.png`**：自动按优先级探测光栅化器并用目标目录内独有临时文件原子落盘生成 2× PNG，落盘前校验真实 PNG 结构（`IHDR` 2× 尺寸、非空 `IDAT`、`IEND`）：
   - 探测顺序：`rsvg-convert` → `resvg` → 无头 Chromium（`chrome-headless-shell` / `chromium` / `google-chrome`，带 `--headless --disable-gpu --use-mock-keychain --password-store=basic` 与临时 `--user-data-dir`）→ `inkscape`；
   - 规避已知陷阱：不调用 `magick` 渲染多字体栈 SVG，不调用 `qlmanage -t`（会强行填充为正方形）；
   - 未指定 `--require-png` 时若无可用光栅化器，保持退出码 `0`，跳过 PNG 并在回执中标记 `png_status` 降级，SVG 与 Markdown 仍完整可用；仅在显式传 `--require-png` 且无可用光栅化器时退出 `4`。
3. **`<run_id>.md`**：人类可读的完整复盘报告（对不可信历史标题/文本做上下文转义，嵌图固定使用安全替代文本 `![Postmortem timeline](<safe_filename>)`）：
   - **YAML Frontmatter**：包含 `schema_version`、`run_id`、`date`、`title`、`task_kind`、`outcome`、`shape_signature`、`wall_s`、`models`、`tags`，可直接被 Obsidian 等双链笔记检索。
   - **内联 Mermaid `flowchart LR`**：渲染真实 `topology.edges[]`（仅在 `edges` 为空时按序串联）并使用无碰撞节点 ID（`n0`, `n1`, ...）与双引号标签；精确时间比例由紧随其后的本地图片承担。
   - **完整结论、墙钟占比与去重缺口提示**：保留全部 `takeaways[]`（不截断）；阶段耗时占比以真实 `timing.wall_s` 为分母（阶段重叠时显式标注）；重复 `coverage_gaps` 按 `(code, impact/detail)` 合并展示并列出受影响参与者；阶段、模型评分、决策与摩擦表格均以 `序号` 为首列，空维度省略。

## 3. 个人笔记库与环境变量配置配方（公开技能解耦）

公开技能本身**不硬编码**任何个人路径、Vault 名称或本地看图工具。个人工作环境通过环境变量与个人 `AGENTS.md` 零侵入挂载：

### 方式一：通过环境变量自动镜像报告（通用）

```bash
# 可选：自定义账本存储根目录（默认 ~/.local/share/aipane/postmortems）
export AIPANE_POSTMORTEM_DIR="$HOME/data/aipane-postmortems"

# 可选：每次 render 时自动镜像一份 <run_id>.md 与 <run_id>.png（或 .svg）到笔记目录
export AIPANE_POSTMORTEM_REPORT_DIR="$HOME/Vault/Postmortems"
```

单次调用也可用 `--report-dir ~/Vault/Postmortems` 覆盖环境变量。

### 方式二：在个人 `AGENTS.md` 挂载 Obsidian CLI 与本地看图规则（示例）

用户可在自己的全局 `AGENTS.md` 中按需补充如下偏好规则（示例路径请替换为本人实际目录）：

```markdown
- 使用 `aipane-postmortem` 完成复盘时，通过 `--report-dir ~/Vault/Postmortems` 将 `.md` 与视觉图同步到个人笔记库；若启用了 `aipane-obsidian-cli`，写入后按该技能契约回读校验；终端交付图片时按本机看图软件规则打开。
```

## 4. 按需跨技能交接（Opt-In，绝不默认自动触发）

| 序号 | 用户显式诉求 | 交接目标 | 交接方式与约束 |
| ---: | :--- | :--- | :--- |
| 1 | “把这次拓扑转成可手改的白板 DAG” | `aipane-excalidraw` | 从 `run.json` 提取 `topology.phases`、`topology.edges` 与 `shape_signature`，交由 `aipane-excalidraw` 生成 `.excalidraw` 或 `.excalidraw.md` |
| 2 | “把这份内部复盘改写成可公开发布的技术文章” | `aipane-article-polish` | 以落盘的 `<run_id>.md` 为输入交由 `aipane-article-polish` 做领域移植与深度脱敏 |
| 3 | “做一张发社交平台/公众号的插画海报” | `--prompt-out <path>` + 宿主生图工具 | 执行 `postmortem.py render --run <run.json> --prompt-out <path>` 生成严格锚定 `run.json` 事实数据的生图提示词，再交由用户指定的图像生成工具，不捏造数值 |
| 4 | “请外部模型零前情盲评这份复盘报告” | 用户手工 `/aipane-cold-critique` | **`aipane-cold-critique` 设为 `disable-model-invocation: true`，严禁由本技能自动触发**；仅在用户主动询问时提示其手工运行 `/aipane-cold-critique` 审查 `<run_id>.md` |

## 5. 双通道一屏终端摘要结构

完整证据表与细节一律留在 `<run_id>.md` 与 `.run.json`，终端回复建议控制在 15–25 行内，依次包含：

1. **一句话总评**：任务结果、总墙钟 / 累计算时 / 并行加速比、关键路径瓶颈与返工轮数。
2. **模型真实表现（2–4 条）**：格式为 `harness:model@effort（角色 · 分档 · 严谨度）` + 一句带证据锚点的硬事实结论。
3. **高价值待办（1–3 条）**：按可回收时间或防回归杠杆排序，指向具体摩擦或可观察拓扑形状。
4. **产物路径与数据声明**：列出 `.md`、`.run.json` 与 `.png`（或 `.svg`）绝对路径；如有 `coverage_gaps`、光栅化降级或未确认 `candidates`，末尾简明交代。

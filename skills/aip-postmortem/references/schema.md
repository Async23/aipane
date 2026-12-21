# `aipane.postmortem.run.v1` Schema 与校验规范

本文件定义 `scripts/schema.py` 与 `scripts/ledger.py` 强制执行的 `aipane.postmortem.run.v1` 数据契约、受控枚举、Token 归一化公式、`coverage_gaps` 编码与最小合法样例。

## 1. 账本目录布局与幂等契约

```text
<ledger_root>/
├── drafts/
│   └── <run_id>.run.json        # collect 未指定 --out / --out-dir 时的默认草稿落点
├── runs/
│   └── YYYY-MM/
│       └── <run_id>.run.json    # 权威单次运行记录（按 run_id 原子幂等覆盖）
├── reports/
│   └── YYYY-MM/
│       ├── <run_id>.md          # render 未指定 --out-dir 时的默认渲染落点
│       ├── <run_id>.svg
│       └── <run_id>.png
└── index.jsonl                  # 派生单行摘要索引（按 run_id 原子 upsert，可重建）
```

- 默认 `<ledger_root>` 优先级：`--root` > `$AIPANE_POSTMORTEM_DIR` > `$XDG_DATA_HOME/aipane/postmortems` > `~/.local/share/aipane/postmortems`。
- **`run_id` 安全文件名约束**：`run_id` 必须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` 且不得包含 `..`（禁止通配符 `*`/`?`/`[`/`]`、路径分隔符与空格）。`commit` 与 `render` 均在建目录与写盘前通过 `validate_run` 校验，并用 `safe_child_path` 强制所有派生文件留在目标目录内。
- **确定性防碰撞 `run_id` 生成**：`collect` 默认生成 `YYYYMMDD-HHMMSS-<short8>-<scope6>`，其中时间戳为事件当地时区时刻，`<scope6>` 为 `(harness, full_session_id, selected_episode_bounds)` 的 SHA-256 前 6 位，确保同一会话不同 `--episode` 范围互不覆盖。
- **幂等与跨月安全**：重复提交同一 `run_id` 会先构造校验索引行、原子写入新文件并经 `.ledger.lock` 原子刷新 `index.jsonl`，确认成功后再按字面路径清理旧月份副本，绝不因写入失败丢失原件。
- 手工修正 `.run.json`（如补充事后缺陷或 `human_override`）后，执行 `postmortem.py rollup --rebuild-index` 会逐份重跑 `validate_run` 并从合法 `runs/*/*.run.json` 重建 `index.jsonl`（非法或含凭据的文件记入 `skipped_files` 且不回写原件）。
- **脱敏与凭据清洗**：`sanitize_text` / `sanitize_obj` 在草稿、标准输出、账本与渲染前将常见凭据替换为 `[REDACTED]`，并将 `$HOME/...` 与 `file://$HOME/...` 统一归一化为 `~` / `file://~/...`。

## 2. 顶层结构与字段定义

| 序号 | 顶层字段 | 类型 | 产出层 | 说明 |
| ---: | :--- | :--- | :---: | :--- |
| 1 | `schema_version` | `string` | Tier 0 | 固定为 `"aipane.postmortem.run.v1"` |
| 2 | `run_id` | `string` | Tier 0 | 非空唯一安全标识，须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`（无 `..`），采集默认格式 `YYYYMMDD-HHMMSS-<short8>-<scope6>` |
| 3 | `generated_at` | `string` | Tier 0 | ISO 8601 生成时间戳（带时区偏移或 `Z`） |
| 4 | `title` | `string` | Tier 0/1 | 简洁任务标题，非空 |
| 5 | `task_kind` | `enum` | Tier 1 | 见第 3 节 `TASK_KINDS` |
| 6 | `outcome` | `enum` | Tier 1 | 见第 3 节 `OUTCOMES` |
| 7 | `root_session` | `object` | Tier 0 | 主控会话：`harness`、`session_id`、`model`、`effort`、`canonical_key`、`pane_id`、`episode_step_range` |
| 8 | `repos` | `array` | Tier 0 | 触达仓库：`name`、`root`（已 `~` 脱敏）、`branch`、`commits[{sha, ts, subject, files, insertions, deletions}]`、`dirty_files[]` |
| 9 | `timing` | `object` | Tier 0 | `started_at`、`ended_at`、`wall_s`、`active_compute_s`、`parallel_speedup`、`human_wait_s`、`critical_path[]`、`stragglers[]` |
| 10 | `topology` | `object` | Tier 0/1 | `shape_signature`、`fanout_width_max`、`review_fix_cycles`、`external_panes`、`swarm_workers`、`nested_subagents`、`phases[]`、`edges[]`、`crystallization` |
| 11 | `actors` | `array` | Tier 0 | 持久化参与者（供多轮复用泳道）：`actor_id`、`lane_key`、`label`、`harness`、`model`、`effort`、`canonical_key`、`session_id`、`pane_id`、`parent_actor_id`、`provenance`、`artifacts[]` |
| 12 | `spans` | `array` | Tier 0/1 | 按阶段切分的执行跨度：`span_id`、`actor_id`、`phase_id`、`role`、`started_at`、`ended_at`、`duration_s`、`is_critical`、`is_straggler`、`telemetry`、`eval` |
| 13 | `decisions` | `array` | Tier 1 | 关键共识与分歧记录；每项须含非空 `topic`、`winning_choice`、`evidence_ref`（可选 `id`、`winning_proponents[]`、`rejected_alternatives[]`、`revisit_trigger`） |
| 14 | `friction` | `array` | Tier 0/1 | 工具/环境摩擦记录；每项须含非空 `category`、`summary`、`evidence_ref`（可选 `id`、`severity`、`occurrences`、`est_wasted_s`、`backlog_action`） |
| 15 | `takeaways` | `array` | Tier 1 | 1–4 条高密度复盘结论，每项 `{label, text}`，供 SVG 底栏与终端一屏摘要直接消费 |
| 16 | `candidates` | `array` | Tier 0 | 仅靠同仓库+重叠时间窗发现、无显式关联锚点的 `time_cwd_candidate` 候选列表；不计入 KPI，待用户确认 |
| 17 | `coverage_gaps` | `array` | Tier 0 | 数据盲区或降级说明，防止缺失字段被误当成 `0` |

### 嵌套对象关键字段

- **`timing.stragglers[]`**：`phase_id`、`slowest_actor_id`、`canonical_key`、`max_s`、`median_s`、`min_s`、`tail_over_median_s`。
- **`topology.phases[]`**：`id`、`index`、`label`、`category`、`topology`、`started_at`、`ended_at`、`duration_s`、`span_ids[]`、`rework_from_phase`（非返工阶段为 `null`）。
- **`topology.edges[]`**：`from_phase`、`to_phase`、`kind`、`label`。
- **`topology.crystallization`**：`reusability_tier`、`hard_constraints[]`、`soft_guardrails[]`、`overridden_defaults[]`、`suggestion`。
- **`spans[].telemetry`**：
  - `turns`、`tool_calls`、`tool_errors`、`error_samples[]`、`polling_calls`、`wait_s`
  - `tokens`：`prompt_total`、`input_uncached`、`cache_read`、`cache_write`、`output_total`、`reasoning_output`、`cache_hit_ratio`、`cache_miss_spikes[]`
  - `cost`：`usd`（未知为 `null`）、`provenance`（`COST_PROVENANCES`）
- **`spans[].eval`**（草稿阶段可为 `null`；只要写入任意定性字段即强制要求非空 `evidence[]`）：
  - `verification_rigor`（`RIGOR_LEVELS`）、`contribution_class`（`CONTRIBUTION_CLASSES`）
  - `role_metrics`（按角色计数对象；审查核心键 `review_findings_total`/`findings_total`、`review_factual_hits`/`findings_factually_valid`、`review_accepted_fixes`/`findings_accepted_fixed`，详见 [rubric.md](rubric.md)）
  - `strength_tags[]`、`weakness_tags[]`
  - `badges[]`：每项 `{kind, text}`（`kind` 属于 `BADGE_KINDS`，静态 SVG 每条最多展示 2 枚）
  - `evidence[]`：每项 `{kind, summary, ref}`（`summary` 与 `ref` 均须非空）
  - `human_override`（可选人类覆写说明，默认 `null`）

## 3. 受控枚举全表（与 `scripts/schema.py` 严格一致）

| 序号 | 常量名 | 合法值 |
| ---: | :--- | :--- |
| 1 | `HARNESSES` | `agy`, `codex`, `claude`, `grok`, `kimi`, `dsh`, `pi`, `mcode`, `other` |
| 2 | `TASK_KINDS` | `feature_design_and_ship`, `bug_investigation`, `research_and_design`, `refactor`, `ops_or_automation`, `other` |
| 3 | `OUTCOMES` | `completed`, `partial`, `failed`, `aborted` |
| 4 | `PHASE_CATEGORIES` | `prep`, `think`, `build`, `review`, `ship`, `wait` |
| 5 | `PHASE_TOPOLOGIES` | `serial`, `fanout`, `swarm`, `review`, `rework` |
| 6 | `EDGE_KINDS` | `sequence`, `fan_out`, `fan_in`, `rework` |
| 7 | `PROVENANCE_VALUES` | `root`, `swarm_member`, `native_child`, `live_sibling`, `brief_backlink`, `explicit_ref`, `manual`, `time_cwd_candidate` |
| 8 | `ROLES` | `coordinator`, `roundtable_designer`, `researcher`, `implementer`, `reviewer`, `verifier`, `subagent`, `other` |
| 9 | `RIGOR_LEVELS` | `L0_armchair`, `L1_code_cited`, `L2_calc_or_static`, `L3_runtime_probed` |
| 10 | `CONTRIBUTION_CLASSES` | `anchor`, `strong_complement`, `solid_baseline`, `mixed_risk`, `low_yield` |
| 11 | `COST_PROVENANCES` | `provider_reported`, `client_estimated`, `unavailable` |
| 12 | `BADGE_KINDS` | `adopt`, `bug`, `flaw`, `speed` |
| 13 | `REUSABILITY_TIERS` | `one_off`, `emerging`, `template_candidate` |

### `canonical_model_key` 规范

`canonical_model_key(harness, model, effort)` 统一格式为 `"<harness>:<model>@<effort>"`：

- `effort` 为空或 `None` 时省略 `@<effort>`（例如 `"claude:sonnet"`）。
- `model` 缺失时输出 `"<harness>:unknown"`（例如 `"codex:unknown"`）。

## 4. 遥测与 Token 归一化规则

1. **Prompt Token 双向语义归一化与缺失保留（`normalize_tokens`）**：
   - **严格保留未观测 `None`**：任何未被日志上报的字段（`raw_input`、`raw_cache_read`、`raw_cache_write`、`raw_output`、`raw_reasoning`）均保持 `null`，严禁将缺失值转写为 `0`。
   - **包含缓存型（`codex`、`grok`）**：原始 `raw_input` 已包含 `cache_read`（及 `cache_write`），因此 `prompt_total = raw_input`；仅当 `raw_input` 非空且至少观测到 `cache_read` 或 `cache_write` 时计算 `input_uncached = max(0, raw_input - (raw_cache_read or 0) - (raw_cache_write or 0))`，否则 `input_uncached = null`。
   - **不含缓存型（`agy`、`claude`、`kimi`、`dsh`、`pi`、`mcode`、`other`）**：原始 `raw_input` 仅为未命中部分，因此 `input_uncached = raw_input`；当 `raw_input` 非空时 `prompt_total = raw_input + (raw_cache_read or 0) + (raw_cache_write or 0)`，否则 `prompt_total = null`。
   - **缓存命中率**：仅当 `cache_read` 非空且 `prompt_total > 0` 时计算 `cache_hit_ratio = round(min(1.0, cache_read / prompt_total), 4)`，否则为 `null`。
2. **流式重复与累计快照修正**：
   - `claude` 日志按 `message.id` 去重，仅保留同一 `message.id` 的最终记录再求和。
   - `codex` 复用同一会话执行多轮任务时，按 `task_started` 边界对累计 `total_token_usage` 做相邻轮次差分，避免多阶段重复计入。
   - `codex` / `claude` / `kimi` / `agy` 等产生的嵌套子 Agent 须通过原生父子边纳入统计，防止隐性 Token 放大被遗漏。
3. **真实耗时与费用口径**：
   - 跨度起止时刻仅取自日志内轮次时间戳，严禁使用文件 `mtime` 或窗格关闭时刷写的 `updated_at`。
   - `cost.provenance` 严禁将代理端估算值（`client_estimated`）与真实账单（`provider_reported`）混入同一美元汇总；未知时记 `usd: null`、`provenance: "unavailable"`。

## 5. 标准 `coverage_gaps` 编码

`collect.py` 产出的每条缺口为结构化对象 `{"code": "<编码>", "actor_id": "<actor_id 或 null>", "impact": "<说明>"}`（`schema.py` 与 `render.py` 优先读取 `impact`，同时兼容 `detail` 与纯字符串条目）：

| 序号 | 常见编码 | 含义与处理方式 |
| ---: | :--- | :--- |
| 1 | `no_aipane_sessions_on_path` | 本机未安装 `aipane-sessions`，已降级为直接扫描本地会话目录或 `aipane-identity` |
| 2 | `agy_reasoning_tokens_unavailable` | Antigravity 日志未单独拆出 `reasoning_output`，该字段记为 `null` |
| 3 | `cost_synthetic_custom_endpoint` | Claude 费用为自定义端点下的客户端估算值（`client_estimated`），不混入实付统计 |
| 4 | `zstd_binary_unavailable` | 遇到 `.zst` / `.zstd` 压缩会话日志但系统未安装 `zstd`，已跳过该压缩源 |
| 5 | `git_binary_unavailable` | `PATH` 中未找到 `git`，已跳过仓库提交与工作区状态采集 |
| 6 | `uncommitted_dirty_tree` | 复盘时目标仓库存在未提交改动，已只读记录于 `repos[].dirty_files` |
| 7 | `include_target_not_found` | 显式传入的 `--include` 会话引用在已配置 CLI 目录中未找到 |
| 8 | `claude_log_expired_gt_30d` | Claude Code 本地会话日志超过保留期已被清理，仅余元数据或摘要 |
| 9 | `closed_pane_unlinked` | 存在已关闭窗格未命中显式引用或简报反查，可能存在未收录参与者 |
| 10 | `cost_unavailable` | 对应 CLI 未上报费用字段，`cost.usd` 记为 `null` |

## 6. `validate_run` 十条硬校验规则（退出码 `3`）

任一规则失败均阻止 `commit` 与 `render`（建目录与写盘前拒绝），返回退出码 `3` 与不含原始敏感文本的结构化错误列表（永不因类型错误抛出未捕获异常）：

1. `schema_version == "aipane.postmortem.run.v1"`；`run_id` 须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` 且不含 `..`；`title`、`root_session.harness`、`root_session.session_id` 非空；`generated_at` 若存在须带时区偏移。
2. `outcome` 属于 `OUTCOMES`，`task_kind` 属于 `TASK_KINDS`；所有顶层与嵌套容器/标量（`repos`、`takeaways`、`candidates`、`coverage_gaps`、数字/布尔计数等）先过类型守卫再做枚举或成员校验。
3. `timing.started_at`、`timing.ended_at`（及已提供的 `phases[]` / `spans[]` 起止时间）均须为带时区的 ISO 8601 时间戳，满足 `ended_at >= started_at` 且 `|duration_s - (ended_at - started_at)| <= 2.0s`；`wall_s` 与各时长均为非负数。
4. `actors[]` 中 `actor_id` 唯一、`harness` 属于 `HARNESSES`、`canonical_key` 非空；`parent_actor_id` 若非空须指向已存在的其他 `actor_id`（禁止自引用）。
5. `spans[]` 中 `span_id` 唯一、`actor_id` 存在于 `actors[]`、`role` 属于 `ROLES`、`duration_s >= 0`；若 `phase_id` 非空须存在于 `topology.phases[]`。
6. `topology.phases[]` 中 `id` 唯一、`category` 属于 `PHASE_CATEGORIES`、`topology` 属于 `PHASE_TOPOLOGIES`；全量引用完整性：`phase.span_ids[]` 与 `timing.critical_path[]` 均须指向有效 `span_id`，`edges[].{from_phase, to_phase}` 与 `rework_from_phase` 指向有效 `phase.id`，`timing.stragglers[].{phase_id, slowest_actor_id}` 指向有效阶段与参与者。
7. **反附和与证据锚点门禁**：草稿可保留 `span.eval: null`；只要 `span.eval` 出现任意定性字段（`contribution_class`、`verification_rigor`、非空 `badges`、`strength_tags`/`weakness_tags`、或任意 `role_metrics`/扁平评估计数），`eval.evidence` **必须为非空列表且每项含非空 `summary` 与 `ref`**。所有整数计数须为非负 `int`（拒绝 `bool`），审查分子（`factual_hits`、`accepted_fixes` 及子计数）均须有 `findings_total` 且不得超过 `findings_total`。
8. `decisions[]` 每项必须含非空 `topic`、`winning_choice`、`evidence_ref`。
9. `friction[]` 每项必须含非空 `category`、`summary`、`evidence_ref`（`occurrences` 若存在须为非负整数，`est_wasted_s` 须为非负数）。
10. **凭据防泄漏门禁**：整份序列化 JSON 不得命中 `SECRET_PATTERNS`（含 `Authorization: Bearer`、`sk-` / `sk-ant-` / `sk-proj-`、`AIzaSy`、`ghp_`/`gho_`/`github_pat_`、`xox[baprs]-`、`AKIA` 与 PEM 私钥头）；报错只输出字段/模式名，绝不回显原始值。

## 7. 最小合法 `run.json` 样例

以下合成样例可通过 `postmortem.py validate` 校验（使用脱敏路径与通用模型示例）：

```json
{
  "schema_version": "aipane.postmortem.run.v1",
  "run_id": "20261212-101500-a1b2c3d4-9e8f7a",
  "generated_at": "2026-12-12T10:45:00+08:00",
  "title": "Status badge highlight design and verification",
  "task_kind": "feature_design_and_ship",
  "outcome": "completed",
  "root_session": {
    "harness": "agy",
    "session_id": "a1b2c3d4-0000-4000-8000-000000000001",
    "model": "pro",
    "effort": "xhigh",
    "canonical_key": "agy:pro@xhigh",
    "pane_id": "%10",
    "episode_step_range": [0, 42]
  },
  "repos": [
    {
      "name": "demo-app",
      "root": "~/projects/demo-app",
      "branch": "main",
      "commits": [
        {
          "sha": "1a2b3c4",
          "ts": "2026-12-12T10:42:10+08:00",
          "subject": "feat(ui): highlight waiting status badge",
          "files": 4,
          "insertions": 182,
          "deletions": 14
        }
      ],
      "dirty_files": []
    }
  ],
  "timing": {
    "started_at": "2026-12-12T10:15:00+08:00",
    "ended_at": "2026-12-12T10:43:00+08:00",
    "wall_s": 1680,
    "active_compute_s": 2520,
    "parallel_speedup": 1.5,
    "human_wait_s": 30,
    "critical_path": ["sp_coord_1", "sp_rev_1", "sp_coord_2"],
    "stragglers": []
  },
  "topology": {
    "shape_signature": "prep => swarm(build=1) => review => ship",
    "fanout_width_max": 2,
    "review_fix_cycles": 1,
    "external_panes": 1,
    "swarm_workers": 1,
    "nested_subagents": 0,
    "phases": [
      {
        "id": "p1",
        "index": 1,
        "label": "摸底与规划",
        "category": "prep",
        "topology": "serial",
        "started_at": "2026-12-12T10:15:00+08:00",
        "ended_at": "2026-12-12T10:20:00+08:00",
        "duration_s": 300,
        "span_ids": ["sp_coord_1"],
        "rework_from_phase": null
      },
      {
        "id": "p2",
        "index": 2,
        "label": "实现与独立审查",
        "category": "review",
        "topology": "review",
        "started_at": "2026-12-12T10:20:00+08:00",
        "ended_at": "2026-12-12T10:40:00+08:00",
        "duration_s": 1200,
        "span_ids": ["sp_rev_1"],
        "rework_from_phase": null
      },
      {
        "id": "p3",
        "index": 3,
        "label": "验收与提交",
        "category": "ship",
        "topology": "serial",
        "started_at": "2026-12-12T10:40:00+08:00",
        "ended_at": "2026-12-12T10:43:00+08:00",
        "duration_s": 180,
        "span_ids": ["sp_coord_2"],
        "rework_from_phase": null
      }
    ],
    "edges": [
      { "from_phase": "p1", "to_phase": "p2", "kind": "sequence", "label": "" },
      { "from_phase": "p2", "to_phase": "p3", "kind": "sequence", "label": "2/2 valid P2 fixed" }
    ],
    "crystallization": {
      "reusability_tier": "emerging",
      "hard_constraints": ["read_only_reviewer=true", "max_review_rounds=1"],
      "soft_guardrails": ["real-bugs-only"],
      "overridden_defaults": [],
      "suggestion": "Track >=3 runs before promoting to a reusable template."
    }
  },
  "actors": [
    {
      "actor_id": "agy:a1b2c3d4",
      "lane_key": "agy:a1b2c3d4",
      "label": "Coordinator",
      "harness": "agy",
      "model": "pro",
      "effort": "xhigh",
      "canonical_key": "agy:pro@xhigh",
      "session_id": "a1b2c3d4-0000-4000-8000-000000000001",
      "pane_id": "%10",
      "parent_actor_id": null,
      "provenance": "root",
      "artifacts": ["~/projects/demo-app/docs/spec.md"]
    },
    {
      "actor_id": "codex:b2c3d4e5",
      "lane_key": "codex:b2c3d4e5",
      "label": "Reviewer",
      "harness": "codex",
      "model": "gpt-5",
      "effort": "max",
      "canonical_key": "codex:gpt-5@max",
      "session_id": "b2c3d4e5-0000-4000-8000-000000000002",
      "pane_id": "%11",
      "parent_actor_id": "agy:a1b2c3d4",
      "provenance": "live_sibling",
      "artifacts": ["~/projects/demo-app/scratch/review.md"]
    }
  ],
  "spans": [
    {
      "span_id": "sp_coord_1",
      "actor_id": "agy:a1b2c3d4",
      "phase_id": "p1",
      "role": "coordinator",
      "started_at": "2026-12-12T10:15:00+08:00",
      "ended_at": "2026-12-12T10:20:00+08:00",
      "duration_s": 300,
      "is_critical": true,
      "is_straggler": false,
      "telemetry": {
        "turns": 6,
        "tool_calls": 14,
        "tool_errors": 0,
        "error_samples": [],
        "polling_calls": 0,
        "wait_s": 30,
        "tokens": {
          "prompt_total": 180000,
          "input_uncached": 12000,
          "cache_read": 168000,
          "cache_write": 0,
          "output_total": 4200,
          "reasoning_output": null,
          "cache_hit_ratio": 0.9333,
          "cache_miss_spikes": []
        },
        "cost": { "usd": null, "provenance": "unavailable" }
      },
      "eval": null
    },
    {
      "span_id": "sp_rev_1",
      "actor_id": "codex:b2c3d4e5",
      "phase_id": "p2",
      "role": "reviewer",
      "started_at": "2026-12-12T10:20:00+08:00",
      "ended_at": "2026-12-12T10:40:00+08:00",
      "duration_s": 1200,
      "is_critical": true,
      "is_straggler": false,
      "telemetry": {
        "turns": 8,
        "tool_calls": 19,
        "tool_errors": 0,
        "error_samples": [],
        "polling_calls": 0,
        "wait_s": null,
        "tokens": {
          "prompt_total": 420000,
          "input_uncached": 21000,
          "cache_read": 399000,
          "cache_write": 0,
          "output_total": 6100,
          "reasoning_output": 3200,
          "cache_hit_ratio": 0.95,
          "cache_miss_spikes": []
        },
        "cost": { "usd": null, "provenance": "unavailable" }
      },
      "eval": {
        "verification_rigor": "L3_runtime_probed",
        "contribution_class": "anchor",
        "role_metrics": {
          "review_findings_total": 2,
          "review_factual_hits": 2,
          "review_accepted_fixes": 2
        },
        "strength_tags": ["adversarial_repro", "edge_case_hunting"],
        "weakness_tags": [],
        "badges": [{ "kind": "bug", "text": "2/2 P2 命中" }],
        "evidence": [
          {
            "kind": "unique_catch",
            "summary": "Reproduced light-theme contrast regression and duplicate status wake in isolated tests.",
            "ref": "~/projects/demo-app/scratch/review.md#L12-L48"
          }
        ],
        "human_override": null
      }
    },
    {
      "span_id": "sp_coord_2",
      "actor_id": "agy:a1b2c3d4",
      "phase_id": "p3",
      "role": "coordinator",
      "started_at": "2026-12-12T10:40:00+08:00",
      "ended_at": "2026-12-12T10:43:00+08:00",
      "duration_s": 180,
      "is_critical": true,
      "is_straggler": false,
      "telemetry": {
        "turns": 3,
        "tool_calls": 6,
        "tool_errors": 0,
        "error_samples": [],
        "polling_calls": 0,
        "wait_s": 0,
        "tokens": {
          "prompt_total": 90000,
          "input_uncached": 6000,
          "cache_read": 84000,
          "cache_write": 0,
          "output_total": 1500,
          "reasoning_output": null,
          "cache_hit_ratio": 0.9333,
          "cache_miss_spikes": []
        },
        "cost": { "usd": null, "provenance": "unavailable" }
      },
      "eval": null
    }
  ],
  "decisions": [
    {
      "id": "d1",
      "topic": "Inactive waiting badge contrast on light and dark themes",
      "winning_choice": "Use theme-aware soft highlight capsule with explicit contrast floor >= 4.5:1",
      "winning_proponents": ["agy:pro@xhigh"],
      "rejected_alternatives": [
        {
          "option": "Colored bold text with no background",
          "proponents": ["claude:fast@max"],
          "reason": "Fails readability on mid-gray status bar backgrounds"
        }
      ],
      "revisit_trigger": "If theme defaults replace the status bar background color",
      "evidence_ref": "~/projects/demo-app/docs/spec.md#L18-L35"
    }
  ],
  "friction": [
    {
      "id": "f1",
      "category": "polling_wait_overhead",
      "severity": "medium",
      "occurrences": 4,
      "est_wasted_s": 45,
      "summary": "Repeated manual status checks while waiting for sibling reviewer pane",
      "evidence_ref": "commit:1a2b3c4",
      "backlog_action": "Use an event-driven pane wait helper instead of manual sleep loops"
    }
  ],
  "takeaways": [
    {
      "label": "核心结论",
      "text": "跨模型只读审查命中 2/2 真实 P2 缺陷，整体 28m 交付无未闭环回归。"
    }
  ],
  "candidates": [],
  "coverage_gaps": [
    {
      "code": "agy_reasoning_tokens_unavailable",
      "actor_id": "agy:a1b2c3d4",
      "impact": "Antigravity transcripts do not emit separate reasoning_output token counts"
    }
  ]
}
```

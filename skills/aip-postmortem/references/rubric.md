# 模型评估准则、反附和红线与拓扑形状规范

本文件指导在 `collect` 产出客观遥测草稿后，如何撰写**经得起跨次聚合检验**的语义评估（`spans[].eval`、`decisions[]`、`friction[]`、`topology.shape_signature`）。

## 1. 三层认知分离（Epistemic Tiers）

复盘账本将客观数据与主观判断严格隔离，防止客套话污染长期模型画像：

| 序号 | 认知层级 | 归属字段 | 生产者 | 模型可修改？ | 核心原则 |
| ---: | :--- | :--- | :--- | :---: | :--- |
| 1 | **Tier 0：确定性遥测** | `root_session`、`repos`、`timing`、`actors`、`spans[].telemetry`、`coverage_gaps` | `scripts/collect.py` | 否 | 一切耗时、Token、工具错误与 diffstat 仅取自本地日志与 Git；缺失留 `null`，严禁估算 |
| 2 | **Tier 1：证据锚定研判** | `spans[].eval`、`decisions[]`、`friction[]`、`takeaways[]`、`topology.crystallization` | 复盘 Agent + 人类 `human_override` | 受约束可写 | 凡出现任意定性评估字段（分档、严谨度、徽章、标签、角色计数）均须绑定 `evidence` / `evidence_ref`，否则被 `validate` 拒收 |
| 3 | **Tier 2：跨次确定性聚合** | `postmortem.py rollup` 输出 | `scripts/ledger.py` | 否 | 按 `(canonical_key, role)` 与 `shape_signature` 统计，强制附带 `sample_band` 样本量保护 |

## 2. 反附和红线（为什么禁用 1–10 分）

1. **禁止裸 1–10 主观打分**：LLM 默认给任何通顺回复打 8–9 分，跨 20 次运行后所有模型都会坍缩到同一均分，失去区分度。
2. **对抗篇幅偏见与速度偏见**：长篇大论不等于高信噪比；最快完成不等于贡献最大。评估只看**结果增量**（被采纳的独特方案、独有抓出的真实缺陷、可复现的实证探测）与**真实风险**（引入致命缺陷或破坏既有契约）。
3. **禁止用平均分掩盖硬伤**：一份包含高价值洞察、但同时提出“默认主题下对比度不可读”或“破坏文档公开契约”方案的回复，必须判为 `mixed_risk` 并显式列出 `fatal_flaws`，不能用“综合良好”抹平。
4. **区分宿主摩擦与模型失误**：跨会话目录写权限拦截、外部速率限制、工具超时等属于环境/编排摩擦（记入 `friction[]`），不得误归罪为模型能力缺陷。
5. **计入子 Agent 隐性算力与真实长尾边界**：若父参与者（如审查模型）内部拉起了嵌套子 Agent，评估其延迟与 Token 性价比时必须合并子 Agent 消耗，避免低估真实成本。并行组长尾仅在 `is_straggler == true` 且 `tail_over_median_s > 0`（严格超过中位数）时成立，并列完成绝不判为长尾。

## 3. 验证严谨度阶梯（`verification_rigor`：`L0–L3`）

基于工具调用与产物内容做客观定级（可直接从日志核查）：

| 序号 | 枚举值 | 客观判据 | 典型证据 |
| ---: | :--- | :--- | :--- |
| 1 | `L0_armchair` | 纯凭记忆或通用经验推演，未检查目标仓代码或运行态 | 零源码/日志读取工具调用，仅输出概念性建议 |
| 2 | `L1_code_cited` | 实际读取了目标文件并准确引用了具体符号、配置键或行号 | 引用 `src/module.py:142`、具体函数名与调用链 |
| 3 | `L2_calc_or_static` | 在读码基础上进行了定量核算、对比度/复杂度计算或跨文件静态契约审计 | 列出配色对比度矩阵、多文件调用方盘点或测试断言陷阱 |
| 4 | `L3_runtime_probed` | 真实运行了命令、单元测试、隔离复现脚本或底层依赖源码查证来证明结论 | 实跑复现脚本输出、隔离测试通过率、真实运行时状态探针 |

## 4. 贡献分档（`contribution_class`：5 个离散桶）

| 序号 | 枚举值 | 判定标准 | 常见误判防范 |
| ---: | :--- | :--- | :--- |
| 1 | `anchor` | 决定性塑造了最终落地的架构/规格，或在关键质量门禁中承担主力真缺陷拦截 | 不要把同一轮圆桌里所有人都标成 `anchor`；一阶段通常只有 0–2 个 `anchor` |
| 2 | `strong_complement` | 零致命硬伤，且贡献了 ≥1 个其他参与者未覆盖的独特采纳点、关键陷阱预警或实证探针 | 即使不是主方案作者，只要有独特有效增量且无硬伤即属此档 |
| 3 | `solid_baseline` | 事实基本准确、方向符合共识，但相对更快或更省的同行没有独特增量 | 回答很长、很礼貌但全被他人覆盖，或长尾拖慢并行组且零独特贡献，仍属 `solid_baseline` |
| 4 | `mixed_risk` | 有可取洞察，但夹带 ≥1 个若直接采纳会导致线上回归、不可读或契约破坏的硬伤 | 即使速度排前二、结构工整，只要存在未自查的硬伤就应标 `mixed_risk` |
| 5 | `low_yield` | 偏离核心约束、超时/报错中断、大量误报噪音，或净收益为负 | 纯机械超时须核对是否由环境故障引起，必要时补记 `friction[]` |

## 5. 按角色的客观计数指标（`eval.role_metrics`）

只填写与当前 `span.role` 对应的指标；无法核验的指标省略，不填虚构数字：

| 序号 | `span.role` | 推荐 `role_metrics` 键 | 核心解读问题 |
| ---: | :--- | :--- | :--- |
| 1 | `roundtable_designer` / `researcher` | `unique_adopted_ideas`、`unique_catches`、`fatal_flaws`、`factual_slips`、`shared_consensus_hits` | 谁给出了真正落地的独特设计？谁引入了危险提案？ |
| 2 | `reviewer` | `review_findings_total`（别名 `findings_total`）、`review_factual_hits`（别名 `findings_factually_valid`）、`review_accepted_fixes`（别名 `findings_accepted_fixed`）、`findings_p0_p1`、`findings_p2`、`findings_deferred_with_reason`、`findings_false_positive_or_defensive`、`findings_runtime_reproduced` | 区分**事实准确率** `factual_precision = review_factual_hits / review_findings_total` 与**采纳修复率** `review_acceptance_rate = review_accepted_fixes / review_findings_total`（各项分子均须为非负整数且 `<= review_findings_total`；未观测分子保持缺省，不按 `0` 计入分母） |
| 3 | `implementer` | `files_owned_count`、`loc_added`、`loc_deleted`、`scope_compliance`（`clean` / `minor_drift` / `violated`）、`first_pass_tests_green`、`review_escapes_caused`、`rework_s` | 首次实现是否守住文件边界并一轮跑绿？后续漏出了几个真缺陷？ |
| 4 | `verifier` | `test_cases_run`、`e2e_probes_run`、`bugs_caught_pre_review`、`false_alarms`、`review_escapes_missed` | 自检/验证者是否提前拦截了缺陷，还是存在同族模型验证盲区？ |
| 5 | `coordinator` | `synthesis_s`、`selective_review_triage`、`manual_poll_commands`、`harness_errors_recovered`、`dirty_tree_preserved` | 收敛决策是否果断？是否因人工轮询浪费等待时间？是否守住脏工作区？ |
| 6 | `subagent` / `other` | `parent_span_id`、`tasks_completed` | 用于向父参与者归集真实算力与耗时成本 |

## 6. 受控徽章与能力标签词表

- **`badges[]`**（用于静态 SVG 泳道末端，每条 span 建议 **0–2 枚**、每枚 ≤ 12 个中文字符或等价短词）：
  - `adopt`：核心方案或关键设计被采纳（例：`主干方案采纳`、`命中测试锁`）。
  - `bug`：真问题命中或验证拦截（例：`5/6 P2 命中`、`提前拦回归`）。
  - `flaw`：硬伤、契约破坏或拖慢长尾（例：`2项硬伤`、`长尾0独创`）。
  - `speed`：速度或成本显著占优（例：`最快`、`缓存99%`；视觉中性低权重，绝不压过质量徽章）。
- **`strength_tags[]`（推荐受控词）**：`spec_architecture`、`contrast_ergonomics`、`runtime_probing`、`adversarial_repro`、`edge_case_hunting`、`source_level_debugging`、`fast_turnaround`、`concise_signal`、`clean_first_pass_impl`、`fast_rework`、`strict_scope_hygiene`、`test_helper_awareness`、`first_principles_framing`。
- **`weakness_tags[]`（推荐受控词）**：`slow_straggler`、`token_heavy`、`verbose_padding`、`visual_contrast_blindspot`、`contract_breaking_proposal`、`factual_slip`、`missed_edge_case`、`same_family_verification_blindspot`、`scope_creep_unverified_caller`、`defensive_nitpick`、`config_bloat_bias`、`tool_error_retry`。

## 7. 脱敏拓扑签名（`topology.shape_signature`）

`shape_signature` 描述**可复用的协作拓扑形状**，**严禁嵌入具体模型名、供应商名或 effort 档位**（阵容与形状分离，确保数月后模型改名仍可跨次聚合）：

- **基本原语**：
  - 串行阶段：`prep`、`synthesize`、`review`、`verify`、`ship`
  - 并行扇出：`fanout(<category>,<width>)`，例如 `fanout(think,4)`、`fanout(research,3)`
  - 编排工作组：`swarm(<role>=<n> => <role>=<m>)`，例如 `swarm(build=2 => verify=1)`
  - 限轮返工回路：`loop(<from> => <to>)`，例如 `loop(review => fix)`
  - 阶段串联符：`=>`
- **常见签名示例**：
  - 单步实现 + 跨模型审查：`prep => build => review => ship`
  - 并行调研 + 汇总：`prep => fanout(think,4) => synthesize`
  - 多方圆桌 + Swarm 实现验证 + 一轮审修闭环：`prep => fanout(think,6) => swarm(build=2 => verify=1) => loop(review => fix) => ship`
- **结晶分级（`topology.crystallization.reusability_tier`）**：
  - `one_off`：单次临时拼装，暂无复用价值。
  - `emerging`：结构清晰但同类运行不足 3 次，先观察不模板化。
  - `template_candidate`：已验证高收益，可结合 `rollup --group-by shape` 出现 ≥3 次时供人类决定是否沉淀为工作流模板（同时明确区分 `hard_constraints` 硬约束、`soft_guardrails` 软护栏与本次被人工覆写的 `overridden_defaults`）。

## 8. 脱敏评分样例

### 样例 A：圆桌设计者（`anchor` + `L3_runtime_probed`）

```json
{
  "verification_rigor": "L3_runtime_probed",
  "contribution_class": "anchor",
  "role_metrics": {
    "unique_adopted_ideas": 3,
    "unique_catches": 2,
    "fatal_flaws": 0,
    "factual_slips": 0
  },
  "strength_tags": ["spec_architecture", "contrast_ergonomics", "runtime_probing"],
  "weakness_tags": ["missed_edge_case"],
  "badges": [{ "kind": "adopt", "text": "主干方案采纳" }],
  "evidence": [
    {
      "kind": "unique_adopted_idea",
      "summary": "Proposed theme-aware soft capsule palette and short-circuit format preserving existing cache tests.",
      "ref": "~/projects/demo-app/scratch/spec.md#L22-L41"
    },
    {
      "kind": "blindspot",
      "summary": "Missed linked shared-window ordering edge case later caught in independent review.",
      "ref": "~/projects/demo-app/scratch/review.md#L9-L24"
    }
  ],
  "human_override": null
}
```

### 样例 B：速度快但含致命硬伤的圆桌设计者（`mixed_risk`）

```json
{
  "verification_rigor": "L2_calc_or_static",
  "contribution_class": "mixed_risk",
  "role_metrics": {
    "unique_adopted_ideas": 0,
    "unique_catches": 1,
    "fatal_flaws": 2,
    "factual_slips": 1
  },
  "strength_tags": ["fast_turnaround"],
  "weakness_tags": ["visual_contrast_blindspot", "contract_breaking_proposal", "factual_slip"],
  "badges": [
    { "kind": "flaw", "text": "2项硬伤" },
    { "kind": "speed", "text": "次快" }
  ],
  "evidence": [
    {
      "kind": "fatal_flaw",
      "summary": "Proposed foreground-only red text with no background (1.04:1 contrast on default gray bar) and resetting active counter against documented layout contract.",
      "ref": "~/projects/demo-app/scratch/reply_b.md#L48-L76"
    }
  ],
  "human_override": null
}
```

### 样例 C：跨模型只读审查者（`anchor` + 嵌套子 Agent 算力归集）

```json
{
  "verification_rigor": "L3_runtime_probed",
  "contribution_class": "anchor",
  "role_metrics": {
    "review_findings_total": 6,
    "review_factual_hits": 6,
    "review_accepted_fixes": 5,
    "findings_p0_p1": 0,
    "findings_p2": 6,
    "findings_deferred_with_reason": 1,
    "findings_false_positive_or_defensive": 0
  },
  "strength_tags": ["adversarial_repro", "edge_case_hunting", "source_level_debugging"],
  "weakness_tags": ["token_heavy"],
  "badges": [{ "kind": "bug", "text": "5/6 P2 命中" }],
  "evidence": [
    {
      "kind": "unique_catch",
      "summary": "5/6 P2 findings accepted and fixed (1 intentionally deferred); parent + 2 spawned review subagents totaled 11.8M prompt tokens.",
      "ref": "~/projects/demo-app/scratch/review.md#L1-L120"
    }
  ],
  "human_override": null
}
```

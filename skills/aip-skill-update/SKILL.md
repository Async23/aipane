---
name: aip-skill-update
description: 检查或更新 aipane 各 Agent 可见技能的版本。识别 Git 软链、skills CLI 安装记录、厂商安装包、插件、内置技能与手动副本，保留本地修改。对齐可见性用 aip-skill-sync，升级 Agent CLI 用 aip-agent-upgrade。
argument-hint: "[--offline | --check | --apply] [--only NAME] [--repos-dir DIR] [--allow-repo DIR]"
---

# 按真实来源更新技能

与 `aip-skill-sync` 成对安装，复用其只读盘点。需要 Python 3.11+、PyYAML 6 和 Git。以用户技能并集为起点，按实际安装源更新一次。子技能随父包更新，插件与内置版本单独核对。

## 意图与范围

以下路径相对本技能目录。只讨论做法或盘点来源时离线。询问新版、仅点名或指定 `--check` 时只查版本。明确要求更新才执行写入，未限定时覆盖已安装的技能。

```sh
python3 -B scripts/update.py --offline --json
python3 -B scripts/update.py --check --json
python3 -B scripts/update.py --apply --only NAME
python3 -B scripts/update.py --apply --only NAME --allow-repo /path/to/maintained-repo
python3 -B scripts/update.py --apply --repos-dir /path/to/local/checkouts
```

`--only` 可重复。一个 Git 检出或插件包可能包含多个技能，先说明整个更新单元及影响范围。用户限定只改其中一个且无法拆分时保留该组。脚本默认只离线盘点。只读检查不拉取 Git 对象，不替换目录或写锁。有 MiniMax 插件缓存时，检查和执行模式会用 `mcode plugin list --json` 核实安装和启用状态。

## 来源与执行

- Git 只快进有跟踪分支的干净检出。默认将 `~/code/oss` 下的直接子仓库作为第三方检出，`--repos-dir` 可改变此范围。其他仓库和当前脚本所在仓库默认只查。明确要求同步自有仓库时，加 `--allow-repo 仓库根目录`，可重复。它只放行对应仓库，限制本次目标还需 `--only`。
- 对全局 `~/.agents/.skill-lock.json` 中可核验的 GitHub 默认分支安装，比对完整 Git 目录哈希，读取来源匹配的本地 Git 对象，备份原目录与锁记录。对百炼公开库按 `--source oss` 核对登记版本，`bailian` 中 `visible=false` 的独立安装只报告，不纳入默认更新。
- 其余来源、缺少检出、无跟踪分支、本地修改和版本冲突按 [各渠道更新与恢复](references/providers.md) 继续处理。脚本中的 `vendor-required`、`plugin-required`、`host-managed`、`unverified` 都有待核对。单项受阻时继续独立来源。按宿主网络和授权边界处理下载、安装器副作用及本地补丁。
- 保留原渠道与定制，不恢复已移走的技能，不把历史同名锁记录套到软链上。现有 Agent CLI、权限、插件启用状态和新技能安装不在默认更新范围内。

## 验收

- 仅有远端提交不同不能证明该技能有新版，先核实目标技能路径或实际版本再下结论。JSON 中 `primary_counts` 按用户技能名去重，`sources` 保留同名各来源，`statuses` 按安装单元计数，供内部核对口径。
- 已更新项须核实更新前版本或哈希、权威目标、最终实测、原入口可读和必要依赖验证；更新后用同范围 `--check` 与同步技能的只读盘点复核新增、缺失、禁用与同名冲突。出现意外缺失时优先恢复本批可安全恢复的内容。

## 汇报（默认表格、按例外展开）

面向人快速扫读，用通俗话讲清结果与下一步，不铺全量明细或内部字段名；仅在失败、受阻或用户追问时展开细节。

1. **结论先行**：1–2 句说清本次是只读检查还是已执行更新，以及真正有新版、已更新或异常的项数。
2. **变动项主表**：默认用精简 Markdown 表格列出**有新版、待核对、已更新、受阻或失败**的项目（≤5 列，首列从 1 连续递增）：`序号 | 技能 / 更新单元 | 来源与状态 | 版本或日期变化 | 处理方式`。版本变化优先写 `旧 → 新` 或日期，无语义版本号时不必堆提交哈希。
3. **背景项简表**：已是最新、远端有新提交但已装技能未变、无只读查新接口、随宿主升级、本地自维护及无新影响的盘点附注，合并为一张简短分类表（≤4 列，首列序号）：`序号 | 分类 | 涉及范围 | 状态说明`，不逐项罗列仓库、哈希或目录清单。
4. **收口**：发生写入、恢复或失败时附备份位置或原提交；只读检查结尾直接询问用户先更新哪一批。

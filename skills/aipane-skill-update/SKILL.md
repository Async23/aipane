---
name: aipane-skill-update
description: 检查或更新 aipane 各 Agent 可见技能的版本。识别 Git 软链、skills CLI 安装记录、厂商安装包、插件、内置技能与手动副本，保留本地修改。对齐可见性用 aipane-skill-sync，升级 Agent CLI 用 aipane-agent-upgrade。
argument-hint: "[--offline | --check | --apply] [--only NAME] [--repos-dir DIR] [--allow-repo DIR]"
---

# 按真实来源更新技能

与 `aipane-skill-sync` 成对安装，复用其只读盘点。需要 Python 3.11+、PyYAML 6 和 Git。以用户技能并集为起点，按实际安装源更新一次。子技能随父包更新，插件与内置版本单独核对。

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

已更新项须有更新前版本或哈希、权威目标、最终实测、原入口可读和必要依赖验证。用同范围 `--check` 检查版本，复跑同步技能的只读盘点，对比新增、缺失、禁用与同名冲突。出现意外缺失时优先恢复本批可安全恢复的内容，报告备份或原提交。

按来源列出已更新、已是最新、仅检查、需宿主升级、保留本地改动、待确认来源、已恢复或失败。JSON 中 `primary_counts` 按用户技能名去重，`sources` 保留同名的各个安装来源，`statuses` 按安装单元计数。附未完成项的原因和可行处理方式。仅有远端提交不同不能证明该技能有新版。

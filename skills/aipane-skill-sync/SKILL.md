---
name: aipane-skill-sync
description: 盘点或对齐 aipane 各 Agent 的技能可见性。用户询问哪些技能只在部分 Agent 出现、同名内容有何差异、希望同步技能或补齐软链时使用。更新版本用 aipane-skill-update。
argument-hint: "[--check | --apply] [--only NAME] [--promote NAME] [--include-nested] [--workspace DIR]"
---

# 对齐各 Agent 的技能

以本机 `ai --help` 的实际入口为范围。判断同一个技能时同时保留声明名、宿主调用名、实际来源和正文摘要。区分能被发现、能手动点名、能由模型自动选择这三件事。

## 使用

Python 3.11+ 和 PyYAML 6。下列路径相对本技能目录。盘点、提问、讨论方案或只点名时仅预览。用户明确要求同步或安装时，对请求范围执行 `--apply`。

```sh
python3 -B scripts/sync.py --check --json
python3 -B scripts/sync.py --check --workspace "$PWD"
python3 -B scripts/sync.py --apply
python3 -B scripts/sync.py --apply --only NAME
python3 -B scripts/sync.py --apply --source /path/to/skills/NAME
python3 -B scripts/sync.py --apply --promote NAME
python3 -B scripts/sync.py --apply --include-nested
```

- 默认以 `~/.agents/skills/<名称>` 为共享入口。原生读取该目录的宿主无需再建链接。缺少入口的宿主只增补指向共享入口的目录软链。已有插件提供的同名技能保留命名空间，报告正文差异。
- `--only`、`--source` 和 `--promote` 可重复，出现时仅处理这些目标。`--source` 用于安装明确指定的原目录。宿主独有的用户技能经明确指定 `--promote` 后才向其他宿主公开。宿主专用、来源冲突或需要私有依赖的目录先核实可移植性。
- 用户要求子技能也能单独调用时加 `--include-nested`。仅将包内 `skills/<子名>/SKILL.md` 映射给缺少子项的宿主，依赖文件留在原包。验证子技能依赖的相对路径仍能解析。
- `--workspace` 指定核对启动范围的工作目录，默认使用当前目录。它会影响 Antigravity 的用户技能优先级。项目内技能另列候选与重名项。项目内容、内置技能、禁用项和插件缓存不向全局复制。不得覆盖现有文件、外部软链、断链或改写用户的禁用策略。

## 验收

脚本 JSON 中 `skills` 是用户技能并集，`visible` 是按配置推算的候选。插件专有项和磁盘内置候选在 `agents` 单列。实际加载有疑问、存在自定义路径或涉及项目、插件时，按 [宿主规则与核验方法](references/hosts.md) 核对原生列表。报告证据层级，未实测的推断保留标记。

执行后用同一范围再跑 `--check`，确认没有待创建的同批链接，逐项解释剩余差异。分别报告磁盘副本差异和各入口选中的文件差异，列出新增数、共同可见数、禁用项、无法处理的来源及需要重载的宿主。只撤回本轮新增且目标仍一致的链接。更新版本另用 `aipane-skill-update`。

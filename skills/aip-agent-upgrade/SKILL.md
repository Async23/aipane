---
name: aip-agent-upgrade
description: 检查或原地升级本机 aipane 管理的编程 Agent CLI（全部或指定子集）。升级 Pi 时一并更新用户级扩展包。支持 --check 只读核对与 --pre/--channel 轨道选择。不用于项目依赖或 aipane 自身升级。
user-invocable: true
argument-hint: "[可选：工具代码/名称（默认全部） | --check | --pre | --channel <轨道>]"
---

# aipane 本机 Agent 升级契约

将 `aipane` 实际启动的编程 Agent 原地升级到目标版本，并用真实工作台入口证明原有集成可用。保留 `aipane` 仓库源码不变。

## 1. 意图路由与授权边界

- **执行升级**：直接调用 `/aip-agent-upgrade` 或明确要求升级/更新时，默认覆盖实时清单中全部已安装工具；指定代码、工具串（如 `cx`）、产品名或 CLI 名时仅处理命中项。
- **只读检查**：指定 `--check`、`--dry-run` 或仅询问是否有新版时，严格只读，不下载包体、不替换文件、不写缓存、锁文件或窗格登记。
- **纯问答/讨论**：仅询问升级做法或讨论本技能时直接回答，不执行命令。
- **边界收口**：无法唯一识别的目标名称先澄清；缺失底层文件的工具记为`未安装`，首次安装另需授权。

## 2. 脚本入口（默认单会话并发）

所有确定性盘点、并发探测、锁串行升级、双路校验与基线 diff 统一由 Python 3.9+ 标准库脚本 `scripts/upgrade.py` 完成（路径已归一化为 `~`，日志已脱敏）：

```bash
python3 -B <skill目录>/scripts/upgrade.py check --json [--only <sel>] [--pre | --channel <轨道>] [--offline] [--confirm-above-bytes <N>] [--confirm-batch-above-bytes <N>] [--timeout <S>]
python3 -B <skill目录>/scripts/upgrade.py apply --json [--only <sel>] [--plan - | <file>] [--expect <k>=<ver> ...] [--pre | --channel <轨道>] [--allow-gate <gate> ...] [--confirm-above-bytes <N>] [--confirm-batch-above-bytes <N>] [--force-extensions] [--smoke auto|none|all] [--timeout <S>] [--allow-self]
python3 -B <skill目录>/scripts/upgrade.py verify --json [--only <sel>] [--smoke auto|none|all] [--timeout <S>]
```

- 退出码：`0` 正常完成（`check` 有新版也返回 `0`，看 JSON `action`/`status`）；`1` 执行或验收失败（`failed`/`rolled-back`）；`2` 契约或参数错误（`ai --help` 不可用、`Tools:` 格式漂移或参数无效，stdout 为空，停止并现场核对 `ai --help`，严禁凭记忆套用旧名单；内部离线盘点见 `scripts/inventory.py`）；`3` 部分未完成或被闸门拦截（`check` 含 `probe-error`/`timeout`/`offline-skipped`，不得视为`已是最新`；`apply` 至少一项触发 `gates` 且无执行失败）。
- 典型链路：只读检查一轮 `check` 后出报告；常规升级在 `check` 后核对 `advisories`、下载体积与目标主机，再用 `apply --expect <k>=<ver>`（或管道 `--plan -`）防 TOCTOU 漂移并一次收口。仅当某项出现 `blocked`、`failed`、`rolled-back`、`self-upgrade-last` 或 `unknown-adapter` 时，按需读取 [适配器与恢复要点](references/adapters.md)。
- **窗格登记副作用边界**：在 tmux 中直接调用单工具 `ai <代码>` 会写入当前窗格会话登记（`_aipane_registry_record`）。检查与探测绝不在当前窗格调用 `ai <代码>`；交互式冒烟仅在隔离临时 tmux 会话中进行，并注入 `AIPANE_REGISTRY=/dev/null` 与 `AIPANE_NO_SESSION_ID=1`（脚本仅对本批变更且非自举的目标自动执行）。

## 3. 对象、渠道与红线（A 类硬边界）

1. **原地原渠道**：只更新 `aipane` 实际生效的安装，保留原包管理器、原 `prefix`、包装入口、可选依赖及所需构建/校验脚本（由包元数据动态推导）。`shadows`（同名 PATH 副本或桌面端 Cask）只报告，不得顶替升级或另装影子副本。
2. **轨道纪律**：默认跟随各安装当前轨道（`stable`/`latest`）；单个预发布后缀不代表订阅了预览轨，已装版本高于 `stable` 时不得视为降级目标。仅显式传入 `--pre` 或 `--channel <轨道>` 时切轨，且仅作用于本次选中目标。
3. **耦合组件与本地补丁**：动态核对强耦合引擎与前端（如 `dsh`/`dsh-tui`、共用引擎的其他 profile、`engines.node`、`peerDependencies`/已验证版本与包管理器 `allowBuilds`/release-age 规则），严禁绕过供应链约束。生效引擎或 Node 不兼容时硬拦截；前端已最新且生效引擎已验证、仅上游未来引擎未验证时按提醒单注。发现 `dirty-source` 或本地补丁时，先核对上游是否已合入并备妥可恢复备份再替换。
4. **网络、流量与磁盘边界**：执行 `apply` 前按单包 `estimated_bytes`、批次累计 `batch_estimated_bytes`（含 `unknown_size_count`）、重定向最终主机 `final_hosts`、`proxy_env_vars`（仅变量名）与 `disk_free_bytes` 对照当前宿主生效的网络、镜像与代理策略；宿主设阈值时传 `--confirm-above-bytes` / `--confirm-batch-above-bytes`。误走受限出口立即停传。
5. **非交互、自举与并行粒度**：子进程统一关闭标准输入（`</dev/null`）、设超时并在超时后清理进程组；严禁终止用户其他运行中会话。`is_self_ancestor: true` 留到最后处理（默认输出 `self-upgrade-last` 与手动收尾命令；仅确认可安全原子替换且不中断宿主时传 `--allow-self`）。常规升级由单协调会话调用脚本内置并发（共用 `lock_domain` 自动串行）；仅在用户显式要求多 Agent 编排（如 `/swarm`）或对多项受阻/故障目标做并行深度排查时，才按非自举工具代码 1 对 1 拆分节点。
6. **确认闸门**：明确发起升级即授权常规同源稳定升级与必要可恢复备份，不逐项打断。仅对命中的目标暂停（其余独立目标继续）：`dirty-source`/未合入本地补丁、`breaking-major`（先读更新日志）、未显式请求的 `cross-track`、`coupling-conflict`、`plan-drift`（`check` 与 `apply` 间目标漂移）、`unknown-origin`/`unknown-adapter`、触发 `size-threshold`/宿主网络红线、`ext-git-dirty`/`ext-git-ahead`、`probe-error`/`offline-skipped`，或需中断当前宿主的 `self-ancestor`。经确认后才传 `--allow-gate` / `--allow-self`。

### Pi 用户级扩展包

- 仅在选中已安装的 Pi（`p`）时检查或更新扩展；只读检查绝不运行更新命令，无只读证据的扩展记为`未检查`。
- 以 `pi list --no-approve` 为唯一来源：仅对 `git:` 包的脏工作树或独有提交硬拦截（`ext-git-dirty`/`ext-git-ahead`）；本地路径包脏树记为提醒（`ext-local-dirty`），不阻塞 `npm:` 包更新。
- 执行升级时，在主程序就绪（已升级或已是最新）后用同一生效入口带 `--no-approve` 更新扩展（排除项目配置）；仅当无 `git:` 包且全部 `npm:` 包已只读核实为最新时可跳过（证据记 `verified-noop-via-registry`，`--force-extensions` 可强制执行）。
- 主程序与扩展分开报告，工具计数只算主程序。退出码 `0` 但输出含 `Skipped package updates (offline mode)` 时须记为离线跳过，不得认定为`已是最新`。

## 4. 完成态验收标准（B 类）

每个纳入范围的工具必须落到唯一终态：`已升级` / `已是最新` / `仅检查` / `未安装` / `已拦截` / `已回退` / `失败`。标记`已升级`须同时满足：

1. **双路版本一致**：新进程验证底层真实文件与实际 Launch Command（`</dev/null`）均输出目标版本，且原生依赖自检与全部 `bin` 软链通过。
2. **真实入口与集成验证**：在真实配置与插件路径下验证变更项（`verify` 的隔离临时 tmux 冒烟仅验证入口启动，不含自定义 `launch_command` 标志或环境变量；`g` 变更时对照 `grok inspect` 基线 diff）；无法无头覆盖的层级如实标注。
3. **工作台生态检查**：本批有变更后对照升级前基线运行 `aipane-doctor`（忽略动态计数，区分原有与新增问题）；升级原生 Claude Code 且存在 `aipane-patch-claude-stop` 时运行 `--check`（缺依赖记`未检查`）。
4. **失败可回退**：证实新版本破坏集成且可安全恢复本次变更时，还原旧版与配套状态，重走真实入口确认可用，并如实报告回退后的实测版本。

## 5. 交付报告（简短、按例外展开）

默认面向人快速扫读，不输出审计式长报告或重复模板字段；完整原始细节仅在失败、被拦截或用户追问时展开。

1. **结论先行**：1–2 行写清查询时间与**非零**终态计数（省略零值状态）。无变化项（`已是最新`、`未安装`）合并一句话点名带过，不逐行铺表；有更高预览版或同名桌面端更新时用一句话顺带一提。
2. **精简表**：仅当存在变动、待升或异常项时画带序号短表（`序号 | 工具 | 版本 | 结果 | 备注`，≤5 列）。`版本`写 `旧 → 新`（未变写单版本）；已变更项在备注附核实过的官方发布说明或版本元数据直达链接。路径、`prefix`、轨道与原始日志不塞进表格，除非该字段本身是异常原因。
3. **仅报需要行动或有变化的事项**（用短句，无则省略）：
   - 被拦截/失败项：卡在哪、怎么解。
   - 生态与补丁：只报**新增**的 `aipane-doctor` 回归或补丁异常；无新增时一句带过，不复述原有老告警或未安装依赖的跳过明细。
   - 旧会话重启：只报工具名与数量并提示 `ai-restart`，不罗列 PID 清单。
   - Pi 扩展：全部最新时一句带过，不逐个列包名；仅单列有更新、失败、离线跳过或受阻的包。
   - 备份与回滚：仅在实际生成备份或本次发生回退/失败时给出路径或命令；验证未覆盖的关键层级（如未跑交互对话）一行点明即可。
4. 路径归一化为 `~`，不泄露私有配置或凭证。

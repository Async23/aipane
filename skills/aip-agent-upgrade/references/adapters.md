# 适配器边界与故障恢复要点

仅在 `scripts/upgrade.py` 返回 `blocked`、`failed`、`rolled-back`、`self-upgrade-last`、`unknown-adapter` 或出现新增 `aipane-doctor` 回归时按需查阅；常规直通路径无需加载。

| 序号 | 适配器 / 对象 | 只读探针与关键不变量 | 常见拦截、故障与恢复 |
|---:|---|---|---|
| 1 | `npm`（通用，含原生可选依赖 CLI） | 优先遵循生效 npm registry 配置（`npm_config_registry` / `.npmrc` 作用域）。`install-v1+json` 会省略 `scripts`，`hasInstallScript: true` 时必须再拉 `GET /{pkg}/{ver}`；`.tgz` 用 `GET` + `Range: bytes=0-0` 获取精确体积与重定向最终主机，缺 `206`/`Content-Range` 时回退 `unpackedSize`（标 `unpacked-upper`）。`check` 只做内存检查（如含 SQLite 原生模块则纯 Node `:memory:` `SELECT 1`），不执行可能联网覆盖文件的构建/预编译校验脚本。 | 升级命令由包元数据动态推导 `--include=optional --ignore-scripts=false --allow-scripts=...` 并保留原 `--prefix`。验完所有 `package.json` `bin` 软链指向包内目标。若原生模块缺失或加载失败，按原 `prefix` 回装上一版本并重验 `bin` 与内存查询。 |
| 2 | `homebrew-cask` / `homebrew-formula` | `check` 优先直读 `formulae.brew.sh/api/{cask,formula}/<token>.json` 与资产 `HEAD`（零锁、零 tap 拉取）；仅 API 缺失或自定义 tap 时带 `HOMEBREW_NO_AUTO_UPDATE=1` 回退 `brew info`。共用 `lock_domain: "homebrew"` 自动串行。 | 自定义 tap、本地 pin 或 `auto_updates` 可能与 API JSON 漂移：核实生效安装路径与真实版本。同名桌面端 Cask（如桌面版 `claude`）仅作阴影提示，绝不顶替 CLI。 |
| 3 | `claude-native` | 查官方 `downloads.claude.ai/claude-code-releases/{latest,stable}` 与对应 `manifest.json` 体积；不要用滞后或桌面端 Homebrew Cask 判断新版。无轨道覆写时，已装版本高于 `stable` 不视为降级或冲突。 | 升级后同时核对原生二进制与工作台包装入口版本；若 `aipane-patch-claude-stop` 存在，执行 `--check`，缺外部依赖时如实记为`未检查`，不阻塞主程序验收。 |
| 4 | `grok-native` | `check` 严格走只读 HTTP（`x.ai/cli/{stable,alpha}`，必要时 GCS 兜底 + 资产 `HEAD`），绝不调用会写本地状态文件的 `grok update --check --json`。 | 升级 `g` 时对照升级前/后 `grok inspect` 基线，分离原有第三方 hook 报错与本次回归；若存在同胞软链或守护/leader 进程，核对软链完整并提示用户重启旧会话。 |
| 5 | `dsh` / `dsh-tui` 耦合 | 动态解析生效 `dsh` 软链版本、其他 profile 下陈旧副本漂移、共用该引擎的兄弟 profile、`pnpm-workspace.yaml`（`minimumReleaseAgeExclude`、`allowBuilds`）、`UPSTREAM_VALIDATED_VERSION(S)` / `peerDependencies` 与本机 `node` 对 `engines.node` 的满足情况。 | 遇 `coupling-conflict` 时先判断是受限于本机 Node 版本还是引擎与前端不兼容：保留原供应链放行规则，不擅自禁用 release-age 或构建限制；必要时锁定兼容版本组合同步变更或暂停该组。 |
| 6 | `pi` + 用户级扩展包 | 严格解析 `pi list --no-approve`，不以锁文件或 `npm/package.json` 代替实际启用列表。仅 `git:` 包的脏工作树/独有提交触发硬拦截；本地路径包脏树仅作 `ext-local-dirty` 提醒。 | 主程序已升级但某个扩展失败时，保留主程序实测结果并单列失败包及原因。若命令退出码为 `0` 但输出含 `Skipped package updates (offline mode)`，按离线跳过报告，不标为最新。 |
| 7 | `kimi-native` | 查 `code.kimi.com/kimi-code/latest.json` 及灰度/rollout 字段；静态 JSON 可能与实际 `kimi upgrade` 服务端放量结果不一致。 | 若清单版本高于实际升级后版本或发生回退，以新进程实测版本为准并说明灰度差异，不强行重复重试。 |
| 8 | `agy-native` | 用不跟随重定向的 `HEAD` 查 `github.com/google-antigravity/antigravity-cli/releases/latest`，不采信本地 updater 短周期跳过缓存或上次成功记录。 | 当前宿主即目标（`is_self_ancestor: true`）时默认输出 `self-upgrade-last`：等其余目标全部收口后给出手动升级与重启命令，避免破坏性原地覆盖；冒烟跳过自举目标，避免产生未初始化会话库文件。 |
| 9 | 通用异常与回滚 | 遇 `unknown-adapter`、`dirty-source`、`size-threshold` 或新增 `aipane-doctor` 回归时停下对应目标。 | 依次核对：① 未合入补丁是否已被上游包含；② `estimated_bytes` 与 `batch_estimated_bytes`、`final_hosts`、`disk_free_bytes` 是否满足宿主网络与空间条件；③ 恢复备份或重装旧版后执行 `upgrade.py verify --only <key> --json` 复验真实入口与 `doctor`；④ 将未解问题、备份路径与旧会话重启提示写入最终报告。 |

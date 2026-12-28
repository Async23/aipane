# 安装与使用

单独安装「多渠道联网搜索」技能可运行 `npx skills add Async23/aipane --skill aip-web-search`。在 Codex 中用 `$aip-web-search` 点名，例如 `$aip-web-search 用 MiniMax 搜索 Python 官方教程，再用 Kimi 读取原文`。

终端命令与技能同名，运行需要 Python 3.11+ 和 uv。进入仓库的 `skills/aip-web-search` 目录或单独安装后的技能目录，安装命令并离线检查配置。各家服务独立配置，选择你需要的来源即可。

```bash
uv tool install --editable .
aip-web-search doctor --json
```

需要 MCP 时，安装命令改用 `uv tool install --editable '.[mcp]'`。临时使用可跳过安装，在技能目录执行 `uv run --locked aip-web-search` 并加上相同参数。各子命令支持的选项见 `--help`。

### 从 0.4 及更早版本升级

1. 在 `~/.config` 下将原搜索工具的配置目录整体改名为 `aip-web-search`，保留文件权限。设置过 `XDG_CONFIG_HOME` 时，在该目录下操作。目标已存在时先核对两份配置，避免覆盖凭证。
2. 将脚本和 MCP 客户端的启动命令更新为 `aip-web-search`。MCP 工具名为 `aip_web_search` 和 `aip_web_fetch`。本工具专用的环境变量改用 `AIP_WEB_SEARCH_` 前缀，各家官方变量名照旧。
3. 运行 `aip-web-search doctor --json` 确认来源状态。若旧版由 uv 安装，用 `uv tool list` 确认旧包名，再用 `uv tool uninstall <旧包名>` 卸载。

## 配置凭证

Kimi 使用 Kimi Code 会员 Key。MiniMax 使用中国区 [M Plan 订阅 Key](https://platform.minimax.cn/docs/m-plan/quickstart)。从密码管理器通过标准输入传入即可，避免写入命令行历史。凭证文件为 `~/.config/aip-web-search/credentials.json`，权限为 `0600`。

```bash
your-secret-command | aip-web-search credentials set kimi --stdin
your-plan-key-command | aip-web-search credentials set minimax --stdin
```

按下列优先级选择凭证。

1. Kimi：`AIP_WEB_SEARCH_KIMI_API_KEY`、`KIMI_CODE_API_KEY` → 本工具凭证文件 → Kimi Code 配置中的静态 Key。
2. DeepSeek：`AIP_WEB_SEARCH_DEEPSEEK_API_KEY`、`DEEPSEEK_API_KEY` → 本工具凭证文件 → dsh 的 `.credentials.yaml` → Kimi Code 中已有的 DeepSeek Key。
3. Codex：`CODEX_HOME/auth.json`，默认 `~/.codex/auth.json` 的 ChatGPT 登录态。
4. Grok：`GROK_HOME/auth.json`，默认 `~/.grok/auth.json` 的单一登录账号。
5. MiniMax 依次读取 `AIP_WEB_SEARCH_MINIMAX_API_KEY`、`MINIMAX_MPLAN_API_KEY` 和本工具保存的订阅 Key。只向 `api.minimax.cn` 请求，不读取通用 `MINIMAX_API_KEY`。订阅用完后可能继续消耗积分包，详见 [M Plan 用量说明](https://platform.minimax.cn/docs/m-plan/faq)。
6. Google 使用 PATH 中已登录的原版 [Antigravity CLI](https://antigravity.google/docs/cli/headless/)，验证版本为 1.6.4。`doctor` 显示 `cli_found` 仅表示找到可执行文件。搜索消耗该账户的额度，程序不会读取或转发 Google OAuth 凭证，也不会切换到 Gemini API Key。

`XDG_CONFIG_HOME` 改变本工具用户配置目录；`KIMI_CODE_HOME`、`DSH_HOME` 改变相应客户端目录。`doctor` 只检查本地配置，不发送网络请求，也不证明 Key 有效。

## 搜索与抓取

从 0.6 起，`search` 默认同时搜索本机已配置的渠道，最多六家。每家都可能占用订阅额度或消耗余额。先用 `aip-web-search doctor --json` 查看 `auto_search` 和读页顺序 `fallback`。离线检查无法确认远端登录、可用额度或网络状况。

```bash
aip-web-search search 'Python 官方教程' --query-for codex 'Python tutorial site:docs.python.org' --raw
aip-web-search search 'Python 教程' --provider minimax --limit 3 --json
aip-web-search search 'Python 教程' --provider google --timeout 60 --json
aip-web-search search 'Python release' --provider codex --limit 3 --json
aip-web-search search 'from:ThePSF Python' --provider grok --kind x --json
aip-web-search fetch 'https://www.python.org/' --provider deepseek --json
```

一个开放式任务通常只需首轮并行。可重复指定 `--query-for 渠道 检索词`，每家最多一次，其余渠道使用主查询。程序只执行给定的查询，筛选、核实和补搜由调用者决定。每家最多展示 `--limit` 条。命令在各家完成或超时后汇总返回。需要边读边搜时，可并发执行多条单渠道命令，随到随用。

`--provider` 只请求指定的一家。定向补搜、指定来源或有费用限制时用它。`--kind x` 只使用 Grok。自动读页只在 Kimi、DeepSeek 和 Codex 中按序尝试，遇到请求失败、空正文或常见验证页才换源，剩余时间会给后续渠道留出份额。若 `truncated` 为真，先看同次请求的 `raw` 或调整 `--max-chars`。原文仍缺关键段落时，再指定另一家。

可在 `~/.config/aip-web-search/config.toml` 中缩小自动搜索范围并安排读页顺序。下面的配置只启用三家。省略 `providers` 时默认使用所有可用渠道。旧配置 `fallback` 在未设置 `providers` 时仍限定自动调用范围，升级后范围内的网页搜索会同时发出。

```toml
providers = ["kimi", "codex", "deepseek"]
timeout = 40
# codex_model = "你已获授权的 Codex 模型"
# grok_model = "你已获授权的 Grok 模型"
# codex_effort = "xhigh"
# grok_effort = "xhigh"
```

`codex_effort`、`grok_effort` 可选 `low`、`medium`、`high`、`xhigh`，配置后发送为
`reasoning.effort`；未配置时不发送该参数。模型与强度须由对应接口及账号支持。
运行中的 MCP 服务需要重启才能载入修改后的配置。

## 本机统计

运行 `aip-web-search stats` 或 `aip-web-search stats --json` 查看按渠道和操作累计的调用次数、成功数、成功率、平均耗时、展示数和候选数。每次渠道尝试计一次，包含失败。跳过未配置渠道、认证重试和服务商内部的工具调用不单独计数。读页没有候选链接，链接数记为零。统计不代表账单。

CLI 和 MCP 共用配置目录下的 `stats.sqlite3`，只保存累计数值及渠道和操作名。没有查询词、网址、正文、错误详情或凭证。要分析本次任务的独有链接或最终采用情况，使用当次响应和实际引文。统计写入失败时响应附带 `stats_warning`，无需重发请求。

## 保留上游信息

本机 CLI 的 `--raw` 自动输出 JSON，保留正常结果，并按实际调用顺序附加 `raw[]`。它复用这次请求。自动回退或认证重试可能产生多条记录。需要留存时，用私有文件保存，避免在聊天中粘贴整份数据。

```bash
aip-web-search search 'Python 语言参考' --provider kimi --limit 5 --raw
aip-web-search search 'Python 语言参考' --provider deepseek --deepseek-content --limit 3 --raw
aip-web-search search 'Python 语言参考' --provider codex --codex-length long --raw
aip-web-search fetch 'https://www.python.org/' --provider kimi --max-chars 1000 --raw
```

每个命令独立执行。要从同一份结果反复筛选，可运行以下示例。第一行限制新建文件只有本人可读写。

```bash
umask 077
aip-web-search search 'Python 语言参考' --provider kimi --raw > search.json
jq '.available_results, (.results | length)' search.json
jq '.raw[-1].response.search_results[] | {title, url, site_name, content}' search.json
```

- 每家先按完整网址去重，再用 `--limit` 限制展示条数。部分服务也会用它控制检索量。`available_results` 是各家去重后、限制展示前的候选数之和，同一网页可能被多家搜到。普通结果的摘要上限为 2,000 字符，回答上限为 12,000 字符。超出时标记 `snippet_truncated` 或 `answer_truncated`。不同来源的排序分数仅在各自服务内有意义。
- `--deepseek-content` 只影响 DeepSeek，在 `results[].content` 返回可用的页面内容。字段可能为空或不完整。按[接口说明](https://api-docs.deepseek.com/api/search/)，指定 DeepSeek 的 CLI 搜索允许最长 10,000 字符、最多 50 条。自动模式和 MCP 仍限制为 4,000 字符、每家 20 条。
- `--codex-length short|medium|long` 只影响 Codex，通过 `output` 返回带引用的摘录。长度和条数由上游决定。这两个参数也支持自动网页搜索，都会启用 JSON，独立于 `--raw`，可能增加响应体积和用量。
- Grok 的 `answer_links` 提取回答中的网址。`evidence` 按完整网址匹配搜索工具返回的候选（`search`）、打开页面记录（`open_page`）及引用标注（`url_citation`）。空数组表示没有匹配记录。网页支持哪些论断需要另行核实。

HTTP 记录包含应用层请求体、可用的状态码和响应类型，以及脱敏的 JSON 或文本响应。保留单次 8 MiB 的传输上限，成功响应在本地去重、截取条数和裁剪文字之前记录。认证头、Cookie、加密字段及 HTTP 错误页不导出。Google 记录本机 `agy` 参数、`search_web` 工具事件和最终回答、用量等字段，排除初始化信息、其他内部事件和标准错误。无法看到 Google 内部的 HTTP 报文。脱敏后仍可能包含搜索词、网页正文和带私有参数的链接。MCP 不提供原始记录。

## 输出与退出码

JSON 输出带 `schema_version: 1`、`ok`、`operation`。只要一家成功即可使用结果。`attempts` 按配置顺序列出各渠道耗时、成功状态和结果数或错误。`skipped` 列出自动模式跳过的未配置渠道。

一家成功时 `provider` 为该家，保留原有顶层字段。多家成功时 `provider` 为 `multiple`，`results` 保留各家顺序与来源，跨家重复链接仍保留。`available_results` 为各家候选数之和，`distinct_urls` 只对展示的网址去掉锚点后去重。`details` 按渠道保存额外字段，如 `details.codex.output`、`details.grok.answer_links` 和 `details.google.usage`。读页返回正文、格式、原始字符数和截断标记。

`0` 表示成功；`1` 表示所选来源全部失败；`2` 表示参数、配置或本地执行错误；`130` 表示取消。网络和额度错误不应解释为“网上没有资料”，应查看 `attempts`。

## MCP 接入其他 Agent

安装可选依赖：

```bash
uv sync --extra mcp
uv tool install --editable '.[mcp]'
```

同机个人使用可走 stdio，命令为 `aip-web-search`，参数为 `["mcp"]`。共享 HTTP 入口从自动和指定渠道中排除 Google。远程客户端使用 Streamable HTTP，并预先配置共享 Bearer 凭证。本项目不提供 OAuth 登录页面。

HTTP 只需生成一次独立的共享凭证。

```bash
python3 - <<'PY'
import os, secrets
from pathlib import Path
root = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config'))
p = root / 'aip-web-search/mcp-token'
p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write(secrets.token_urlsafe(48) + '\n')
PY
aip-web-search mcp --transport streamable-http --host 127.0.0.1 --port 9019
```

远程接入时，把 `--host` 换成搜索端的实际 Tailscale IPv4。客户端连接 `http://<搜索端 Tailscale IP>:9019/mcp`，在 `Authorization: Bearer ...` 中使用共享凭证文件的内容；通过私有部署配置传递，不写入 Git。只需共享这一个凭证，各家的 Key 与登录文件留在搜索端。两端都要在线且能通过 Tailscale 互通。容器内可使用 `--host 0.0.0.0 --allowed-host 'search:*'`，仅连接私有 Docker 网络，不发布宿主端口。

本技能目录中的 Dockerfile 包含搜索程序和固定版本的 Codex、Grok 客户端。用技能目录作为构建上下文，在部署机器上分别登录。共享凭证只用于本服务的鉴权。

## 开发验证

```bash
uv run --locked --extra mcp python -m unittest discover -s tests -v
uv run --locked ruff check .
uv run --locked ruff format --check .
uv build
```

测试使用临时凭证和模拟传输。实际联调按需执行上面的搜索和抓取命令。两者的调用路径见[架构图](architecture.md)。

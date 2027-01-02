# 安装与使用

单独安装「搜索与读页」技能可运行 `npx skills add Async23/aipane --skill aip-web-search`。在 Codex 中用 `$aip-web-search` 点名，例如 `$aip-web-search 用 MiniMax 搜索 Python 官方教程，再用 Kimi 读取原文`。

终端命令与技能同名，运行需要 Python 3.11+ 和 uv。进入仓库的 `skills/aip-web-search` 目录或单独安装后的技能目录，安装命令并离线检查配置。各家服务独立配置，选择你需要的来源即可。

```bash
uv tool install --editable .
aip-web-search
```

需要 MCP 时，安装命令改用 `uv tool install --editable '.[mcp]'`。临时使用可跳过安装，在技能目录执行 `uv run --locked aip-web-search` 并加上相同参数。各子命令支持的选项见 `--help`。

## 选渠道，核对一次请求

`aip-web-search` 离线列出操作与配置状态。需要程序读取时用 `aip-web-search catalog --json`，每项都有可复制的 `example` 和结果字段提示。想排查哪个配置文件生效，用 `aip-web-search doctor --json`。本机找到凭证或客户端，仍需实际调用才能确认权限和额度。

```sh
aip-web-search deepseek search --help
aip-web-search deepseek search 'RFC 9309' --count 3 --need-content --dry-run
```

这条预览的 `meta.request` 为 `{"query":"RFC 9309","count":3,"need_content":true}`。去掉 `--dry-run` 就会发送该请求。预览与发送共用参数构造代码。预览不加载登录凭证、不执行外部客户端、不计入统计。Codex 每次单独生成请求 ID。

按渠道调用时，程序只执行选定的一项操作，不自动换源。以下示例各自独立，运行会消耗相应渠道的用量。

```sh
aip-web-search kimi search 'RFC 9309' --search-mode links
aip-web-search minimax search 'Robots Exclusion Protocol'
aip-web-search codex search_query 'robots.txt' --domain rfc-editor.org
aip-web-search codex find 'https://www.rfc-editor.org/rfc/rfc9309.html' 'Crawlers'
aip-web-search grok x_search '查找 @ThePSF 关于 Python 发布的帖子，给出原帖链接'
aip-web-search agy search_web 'RFC 9309'
```

`--count` 只在已接入该字段的搜索中出现。请求 10 条可能只收到 5 条。Kimi 的 `--count` 会在本地报错，调用者可自行从 `response.search_results` 选取任意条目。各操作的[参数依据与权限](architecture.md)可独立核对。

## 读取响应

- `meta` 记录渠道、操作、业务参数、耗时及实际取得的 HTTP 状态或客户端退出码。HTTP 401 后如有重试，`http_attempts` 按顺序记录状态码，未取得状态码的位置为 `null`。
- `response` 是解码、脱敏后的上游 JSON 或文本。不会重排、去重、补标题、合并摘要或按字符数裁剪。空数组、空值和缺失字段保持原样。Google 只交付允许导出的搜索事件与最终结果字段。
- `error` 表示参数、认证、传输或已识别的业务错误，可能与 `response` 同时存在。例如 MiniMax 报额度不足时可同时检查 HTTP 状态和业务码。未收到内容时不会伪造空列表。HTTP 200 可能只有登录提示，需检查目标段落。检索条数、正文完整性和新鲜度由上游决定。
- 每份 HTTP 响应或客户端事件流上限为 8 MiB，超出会明确报错。HTTP 头、错误页、客户端内部上下文和标准错误不导出。已知凭证、敏感键值和加密字段会被替换成 `[REDACTED]`，`meta.redacted` 标记受影响的部分。查询词、链接和正文仍可能含私密信息。勿在对话中粘贴整份响应。
- 退出码 `0` 表示预览完成或取得响应且未识别出错误，`1` 表示渠道调用失败，`2` 表示参数或配置有误，`130` 表示取消。命令语法错误会在标准错误输出提示。

### 结果很长时

宿主可能只展示命令输出的一部分。下例用 `mktemp` 保留同一次请求的输出，分别检查状态、返回长度和匹配段落，读完后自动清理。若要多次查看，可在子 shell 中加入自己的筛选命令。

```sh
(
  umask 077
  result=$(mktemp) || exit 1
  trap 'rm -f "$result"' EXIT
  aip-web-search codex open 'https://www.rfc-editor.org/rfc/rfc9309.html' --response-length long > "$result"
  jq '{status: .meta.http_status, error, length: (.response.output | length)}' "$result"
  jq -r '.response.output // empty' "$result" | grep -i -C 2 'crawlers'
)
```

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

`XDG_CONFIG_HOME` 改变本工具用户配置目录。`KIMI_CODE_HOME`、`DSH_HOME` 改变相应客户端目录。`doctor` 只检查本地配置，不发送网络请求，也不证明 Key 有效。

## 客户端配置

在 `~/.config/aip-web-search/config.toml` 中按需配置超时、模型和推理强度。按渠道调用直接使用指定来源。`providers` 和旧配置 `fallback` 只影响兼容接口的自动模式，`providers` 优先。

```toml
providers = ["kimi", "codex", "deepseek"]
timeout = 40
# codex_model = "你已获授权的 Codex 模型"
# grok_model = "你已获授权的 Grok 模型"
# codex_effort = "xhigh"
# grok_effort = "xhigh"
```

`codex_effort`、`grok_effort` 可选 `low`、`medium`、`high`、`xhigh`，配置后发送为
`reasoning.effort`，未配置时不发送该参数。模型与强度须由对应接口及账号支持。
运行中的 MCP 服务需要重启才能载入修改后的配置。

## 本机统计

`aip-web-search stats` 或 `aip-web-search stats --json` 按渠道和操作查看累计次数、成功数和平均耗时。`direct.*` 对应按渠道调用，每次执行计一次，认证重试和服务内部工具调用不单独计数。这里的成功按退出码判断。只有兼容模式统计展示链接和候选链接数。统计无法代替账单。

配置目录下的 `stats.sqlite3` 只记录累计数值及渠道和操作名，不保存查询词、网址、正文、错误详情或凭证。统计写入失败时响应带有 `stats_warning`，无需为此重发请求。

## 旧版命令兼容

旧脚本仍可使用顶层 `search` 与 `fetch`。例如 `aip-web-search search 'RFC 9309' --provider kimi --raw` 对应的新命令是 `aip-web-search kimi search 'RFC 9309'`。旧命令把原始记录附在 `raw[]`，新命令直接查看 `response`。

- 顶层 `search` 默认并行请求所有已配置的来源，各家可能分别计费。指定 `--provider` 可选一家。自动模式支持 `--query-for`。每家按网址去重并限制展示条数，默认 5 条。
- 顶层 `fetch` 默认在 Kimi、DeepSeek 和 Codex 间按序尝试，默认裁剪到 20,000 字符。自动模式的实际顺序见 `doctor --json` 中的 `fallback`。
- 兼容 JSON 使用 `schema_version: 1`，查看 `attempts` 和 `skipped` 了解执行情况。只要一家成功，`ok` 即为真。兼容 MCP 使用这一结果格式，不提供 `--raw` 或新命令的 `response`。

### 从 0.4 及更早版本升级

1. 在 `~/.config` 下将原搜索工具的配置目录整体改名为 `aip-web-search`，保留文件权限。设置过 `XDG_CONFIG_HOME` 时，在该目录下操作。目标已存在时先核对两份配置，避免覆盖凭证。
2. 将脚本和 MCP 客户端的启动命令更新为 `aip-web-search`。MCP 工具名为 `aip_web_search` 和 `aip_web_fetch`。本工具专用的环境变量改用 `AIP_WEB_SEARCH_` 前缀，各家官方变量名照旧。
3. 运行 `aip-web-search doctor --json` 确认来源状态。若旧版由 uv 安装，用 `uv tool list` 确认旧包名，再用 `uv tool uninstall <旧包名>` 卸载。

## MCP 接入其他 Agent

需要 MCP 时可以在技能目录安装可选依赖。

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

远程接入时，把 `--host` 换成搜索端的实际 Tailscale IPv4。客户端连接 `http://<搜索端 Tailscale IP>:9019/mcp`，在 `Authorization: Bearer ...` 中使用共享凭证文件的内容。通过私有部署配置传递，不写入 Git。只需共享这一个凭证，各家的 Key 与登录文件留在搜索端。两端都要在线且能通过 Tailscale 互通。容器内可使用 `--host 0.0.0.0 --allowed-host 'search:*'`，仅连接私有 Docker 网络，不发布宿主端口。

本技能目录中的 Dockerfile 包含搜索程序和固定版本的 Codex、Grok 客户端。用技能目录作为构建上下文，在部署机器上分别登录。共享凭证只用于本服务的鉴权。

## 开发验证

```bash
uv run --locked --extra mcp python -m unittest discover -s tests -v
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp ruff format --check .
uv build
```

测试使用临时凭证和模拟传输。实际联调按需执行上面的搜索和读页命令，调用路径见[架构图](architecture.md)。

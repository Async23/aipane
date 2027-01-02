# 六家搜索服务怎样接入

`aip-web-search <渠道> <操作>` 每次只向选中的渠道发送任务。当前 Agent 选择查询、渠道与证据。本机代码负责参数、认证、传输、脱敏和累计计数。图中实线代表可选路径，金色虚线表示按需续期。图下方的 Kimi → DeepSeek 顺序仅适用于旧版自动读页。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/architecture-dark.png">
  <img src="../assets/architecture-light.png" alt="五家服务由本机直接请求。Google 经过 Antigravity。Codex 与 Grok 的命令行客户端按需续期。" width="100%">
</picture>

## 怎样核实参数

下表列出 2027-01-02 核对的接入范围。官方文档描述对应接口，客户端代码只能说明该版本怎样调用。当前命令究竟会发送什么，可用 `--dry-run` 检查。未接入的参数在本机报错，不能据此判断其他客户端或套餐是否支持。

| 序号 | 渠道 | 操作与上游依据 | 返回材料 |
|---|---|---|---|
| 1 | DeepSeek | [搜索](https://api-docs.deepseek.com/guides/search/)与[读页](https://api-docs.deepseek.com/api/fetch/)。搜索只填关键词时只发送 `query`。 | `results[]` 分别保留 `snippet`、`summary`、`content` 等。读页查看 `title`、`content`。 |
| 2 | Kimi | 客户端的[搜索请求](https://github.com/MoonshotAI/kimi-code/blob/0b2e803d5e71afaab45212bb2ee6117ecbf8bbc9/packages/agent-core-v2/src/app/auth/webSearch/providers/moonshot-web-search.ts#L56-L60)与[读页请求](https://github.com/MoonshotAI/kimi-code/blob/0b2e803d5e71afaab45212bb2ee6117ecbf8bbc9/packages/agent-core-v2/src/app/web/providers/moonshot-fetch-url.ts#L50-L87)。另在 Kimi Code 2.11.1 中观察到 `search_mode: "links"`，可显式指定。 | `search_results[]` 保留站点、日期、`snippet` 和 `content` 等。读页请求 Markdown。 |
| 3 | MiniMax | [中国区 M Plan](https://platform.minimax.cn/docs/m-plan/mcp-guide) 的[请求实现](https://github.com/MiniMax-AI/MiniMax-Coding-Plan-MCP/blob/5dbf3494d7dac35d154958e0c1dab03910b89bbd/minimax_mcp/server.py#L76-L96)发送 `q`。 | `organic[].link` 保持原名。HTTP 200 时仍需看 `base_resp.status_code`。 |
| 4 | Codex | [客户端命令结构](https://github.com/openai/codex/blob/ddf04ad26789d040f9ef6a96736f76602e35a6cc/codex-rs/codex-api/src/search.rs#L30-L106)和[请求路径](https://github.com/openai/codex/blob/ddf04ad26789d040f9ef6a96736f76602e35a6cc/codex-rs/codex-api/src/endpoint/search.rs#L31-L50)。本机用 URL 调用 `open` 或 `find`。 | 分别查看 `results[]`、`output` 中的引用、行号或访问提示。 |
| 5 | Grok | 通过 Responses 接口要求模型使用[网页搜索](https://docs.grok.com/developers/tools/web-search)或 [X 搜索](https://docs.grok.com/developers/tools/x-search)。输入原样写入 `input`。 | 查看 `output[]` 中的工具记录、消息和引用标注，以及 `usage`。模型提到某个链接本身无法证明它读过页面。 |
| 6 | Google | 本机官方 [Antigravity CLI](https://antigravity.google/docs/cli/headless/) 执行 `search_web`。预览可核对发给客户端的完整提示和参数。 | `search_web[]` 保留工具事件中的业务字段，`result` 保留回答、用量等。引用可能是跳转链接。客户端没有公开 Google 内部的 HTTP 报文。 |

表中的返回字段相对 `response` 而言，具体字段以当次响应为准。搜索里的 `content` 可能只是一个片段。读页也可能拿到旧版本、验证页或部分文字。判断引用是否成立，需要看目标段落、发布日期和上下文。

## 认证与运行边界

- 五家 HTTP 服务使用固定端点，拒绝带凭证跟随重定向。输入 URL 要求使用 HTTP(S)，拒绝内嵌凭证、本机域名和非公网 IP 字面量。本机只向渠道发送 URL。
- Codex 和 Grok 的令牌接近到期或首次遇到 HTTP 401 时，由官方客户端续期。分别使用 `codex app-server` 的 `account/read(refreshToken=true)` 和 `grok models`。程序重读登录态，最多重试一次。账号是否有权使用接口由服务端决定。
- Google 仅供本人使用，登录态由官方客户端管理。程序使用临时工作目录、受限环境和沙箱，按[权限规则](https://antigravity.google/docs/permissions/?tab=cli)禁止文件读写、命令、其他网页工具及 MCP。出现其他工具事件或未报告搜索完成时返回错误。请使用受信任的本机客户端和配置，遵守 [Antigravity 使用条款](https://antigravity.google/terms/)。
- 兼容 MCP 只交付整理后的结果。本机 stdio 可用 Google，共享 HTTP 排除 Google，校验 Bearer 凭证、Host 与 Origin。不同 MCP 请求串行执行，凭证和登录文件留在运行服务的机器。

更新客户端后，可对照[本机请求定义](../scripts/aip_web_search/operations.py)和[离线测试](../tests/test_direct.py)检查字段，再按需用公开样本复测。[安装、配置和返回约定](usage.md)

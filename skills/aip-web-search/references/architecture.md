# 六家搜索服务怎样接入

当前 Agent 读完 `SKILL.md`，按任务选择来源，运行本机命令 `aip-web-search` 发起请求。CLI 和 MCP 共用同一套适配器。下图从本机向上读，每条实线代表一种可选调用，金色虚线只在需要续期时出现。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/architecture-dark.png">
  <img src="../assets/architecture-light.png" alt="五家服务由本机直接请求。Google 经过 Antigravity。Codex 与 Grok 的命令行客户端按需续期。" width="100%">
</picture>

| 序号 | 提供方 | 搜索 | 读取指定网页正文 | 认证方式 |
|---|---|---|---|---|
| 1 | MiniMax | `POST /v1/coding_plan/search` | 未接入 | 国内 M Plan 订阅 Key |
| 2 | Kimi Code | `/coding/v1/search` | `/coding/v1/fetch` | 会员 Key |
| 3 | DeepSeek | `/v1/tools/search` | `/v1/tools/fetch` | API Key |
| 4 | Codex | `/codex/alpha/search` 的 `search_query` | 同接口的 `open` 命令 | Codex CLI 登录态 |
| 5 | Grok | `/v1/responses` 的 `web_search` 或 `x_search` | 未接入 | Grok CLI 登录态 |
| 6 | Google | 官方 Antigravity CLI 的 `search_web` | 未接入 | 由本机 `agy` 管理 |

## 谁在执行搜索

MiniMax、Kimi、DeepSeek 和 Codex 返回网页列表。MiniMax 按[官方 M Plan 搜索说明](https://platform.minimax.cn/docs/m-plan/mcp-guide)和[请求实现](https://github.com/MiniMax-AI/MiniMax-Coding-Plan-MCP/blob/5dbf3494d7dac35d154958e0c1dab03910b89bbd/minimax_mcp/server.py#L76-L96)提交关键词 `q`，检查 `base_resp.status_code`，再把 `organic` 中的 `link` 映射为 `url`。无需安装 mmx。Kimi 和 DeepSeek 读页返回 Markdown，Codex 的 `codex_page` 保留行号和引用。

Grok 接收一次模型请求，云端工具检索网页或 X。Google 由本机原版 [Antigravity CLI 无界面模式](https://antigravity.google/docs/cli/headless/)完成整轮搜索。程序检查 `search_web` 完成事件、最终状态和回答中的链接。Google 的引用可能是跳转链接，回答中的链接仍需核实。两者都把 `answer` 与 `results` 分开返回。

## 凭证与运行边界

Codex、Grok 的搜索请求从本机直接发往官方地址。令牌接近到期或首次遇到 HTTP 401 时，分别由 `codex app-server` 的 `account/read(refreshToken=true)` 和 `grok models` 负责续期。程序重读登录态，最多重试一次。客户端升级可能影响这些接口，升级后请重新验证。

Google 搜索只供本人使用，凭证始终由官方客户端管理。每次请求有独立临时工作目录、受限的环境变量和时间预算。按[权限规则](https://antigravity.google/docs/permissions/?tab=cli)禁用文件读写、命令、网页读取与浏览器操作、下载和 MCP，禁用斜杠命令及技能展开。工具事件中出现其他工具时，整次搜索判为失败。请只使用受信任的本机客户端和用户配置，遵守 [Antigravity 使用条款](https://antigravity.google/terms/)。

## 路由与远程调用

本机 [`--raw` 记录](usage.md#保留上游信息)与日常结果来自同一次调用。保留服务商字段可以核对排序依据、检索过程和展示上限以外的候选。

| 序号 | 提供方 | 上游记录中的信息 |
|---|---|---|
| 1 | MiniMax | `response.organic[]` 中的原始顺序、`link` 和完整摘要 |
| 2 | Kimi | `response.search_results[]` 中的 `content`、站点名、日期 |
| 3 | DeepSeek | `response.results[]` 中相互独立的 `snippet`、`summary`、`content`、`authority` 和 `rerank_score` |
| 4 | Codex | `response.results[]` 中的域名、引用 ID 和 `response.output` 中的原文摘录 |
| 5 | Grok | `response.output[]` 中每次工具搜索、打开的网页、消息和引用标注，以及 `response.usage` |
| 6 | Google | `search_web[]` 中的工具状态、`response.response` 中的回答和 `response.usage` |

Grok 的默认列表优先展示回答中出现且有工具或引用记录的网址，再展示已打开页面和其他候选。只在模型文字中出现的链接单列在 `answer_links`，不会独自构成一次搜索成功。

Agent 决定首轮各家检索词、补搜方向和需要核实的网页。自动网页搜索同时请求已配置的渠道，汇总成功结果和各家耗时。指定来源只请求一家。自动读页按序换源，跳过只支持搜索的渠道。本机按渠道累计调用统计，字段见[本机统计](usage.md#本机统计)。

HTTP 请求使用固定服务端点，禁止携带凭证跟随重定向。抓取检查 URL 协议、内嵌凭证和本机或私网地址。网页内容和生成的回答均为外部资料。

MCP 提供 `aip_web_search` 和 `aip_web_fetch`。本机 stdio 可用全部搜索来源。共享 HTTP 入口从工具参数和自动搜索中排除 Google，保留其他五家。HTTP 服务校验共享 Bearer 凭证、Host 与 Origin。不同 MCP 请求按序处理，单次搜索内部仍然并行。部署时只向受信客户端开放。凭证和登录文件均保留在运行服务的机器。

[安装、配置和调用示例](usage.md)

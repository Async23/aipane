"""The local operation catalog and the requests shared by both CLI interfaces."""

import uuid
from dataclasses import dataclass

from . import antigravity
from .config import Config

_CODEX = "https://chatgpt.com/backend-api/codex/alpha/search"
_GROK = "https://api.x.ai/v1/responses"


@dataclass(frozen=True)
class Operation:
    summary: str
    endpoint: str | None
    field: str
    output: str
    example: str
    options: tuple[str, ...] = ()
    markdown: bool = False

    @property
    def reads_url(self):
        return self.field in ("url", "ref_id")

    @property
    def arguments(self):
        if "pattern" in self.options:
            return "URL PATTERN"
        return "URL" if self.reads_url else "QUERY"


OPERATIONS = {
    "deepseek": {
        "search": Operation(
            "搜索网页，可附带已收录的内容",
            "https://api.deepseek.com/v1/tools/search",
            "query",
            "response.results[] 中的 snippet、summary、content 等字段",
            "'Robots Exclusion Protocol' --count 3 --need-content",
            ("count", "need_content", "ori_question"),
        ),
        "fetch": Operation(
            "按 URL 读页，返回标题和 Markdown",
            "https://api.deepseek.com/v1/tools/fetch",
            "url",
            "response.title、response.content",
            "https://www.rfc-editor.org/rfc/rfc9309.html",
        ),
    },
    "kimi": {
        "search": Operation(
            "搜索网页，查看链接、站点和内容",
            "https://api.kimi.com/coding/v1/search",
            "text_query",
            "response.search_results[]，保留 content 等原字段",
            "'RFC 9309' --search-mode links",
            ("search_mode",),
        ),
        "fetch": Operation(
            "按 URL 读页，请求 Markdown 文本",
            "https://api.kimi.com/coding/v1/fetch",
            "url",
            "response 字符串，发送 Accept: text/markdown",
            "https://www.rfc-editor.org/rfc/rfc9309.html",
            markdown=True,
        ),
    },
    "minimax": {
        "search": Operation(
            "用中国区 M Plan 搜索网页",
            "https://api.minimax.cn/v1/coding_plan/search",
            "q",
            "response.organic[].link、response.base_resp.status_code",
            "'RFC 9309'",
        ),
    },
    "codex": {
        "search_query": Operation(
            "搜索网页，可指定域名和近期天数",
            _CODEX,
            "q",
            "response.results[]、response.output",
            "'robots.txt' --domain rfc-editor.org",
            ("domains", "recency", "response_length"),
        ),
        "open": Operation(
            "按 URL 读页，可定位到行",
            _CODEX,
            "ref_id",
            "response.output 及服务返回的 results",
            "https://www.rfc-editor.org/rfc/rfc9309.html --response-length long",
            ("lineno", "response_length"),
        ),
        "find": Operation(
            "在指定网页查找文字，查看上下文",
            _CODEX,
            "ref_id",
            "response.output 及服务返回的 results",
            "https://www.rfc-editor.org/rfc/rfc9309.html 'Crawlers'",
            ("pattern", "response_length"),
        ),
    },
    "grok": {
        name: Operation(
            f"请模型调用{target}搜索，查看工具记录、回答和引用",
            _GROK,
            "input",
            "response.output[] 中的工具事件和消息、response.usage",
            example,
            ("max_output_tokens",),
        )
        for name, target, example in (
            ("web_search", "网页", "'查找 RFC 9309，给出原始链接'"),
            ("x_search", " X ", "'查找 @ThePSF 关于 Python 发布的帖子，给出原帖链接'"),
        )
    },
    "agy": {
        "search_web": Operation(
            "由本机 Antigravity 调用 Google 搜索，仅限本人",
            None,
            "query",
            "response.search_web[] 和 response.result 中的回答、引用与用量",
            "'RFC 9309'",
        ),
    },
}


def build_request(config: Config, provider, operation, value, *, timeout, **options):
    """Construct the actual POST body or agy arguments without loading credentials."""
    if provider == "agy":
        return {"argv": antigravity.command(value, timeout, **options)}
    spec = OPERATIONS[provider][operation]
    if provider == "codex":
        length = options.pop("response_length", None)
        commands = {operation: [{spec.field: value, **options}]}
        if length is not None:
            commands["response_length"] = length
        body = {"id": str(uuid.uuid4()), "model": config.model(provider), "commands": commands}
        effort = config.codex_effort
    elif provider == "grok":
        body = {
            "model": config.model(provider),
            "input": value,
            "tools": [{"type": operation}],
            "tool_choice": "required",
            "store": False,
            **options,
        }
        effort = config.grok_effort
    else:
        return {spec.field: value, **options}
    if effort:
        body["reasoning"] = {"effort": effort}
    return body

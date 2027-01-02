import re
import time

from . import antigravity
from .config import FETCH_PROVIDERS, Config
from .credentials import Credentials
from .errors import SearchError
from .http import Http
from .operations import OPERATIONS, build_request
from .results import grok_results, page, sources

# Some readers return a successful HTTP response containing only the interstitial.
_BLOCK_PAGE = re.compile(
    r"^(?:L0:\s*)?(?:[#*]+\s*|title:\s*|<title>\s*)?"
    r"(?:40[13] (?:forbidden|unauthorized)|access denied|just a moment\.{3}|"
    r"checking your browser|verify (?:that )?you are human|验证码|安全验证)"
    r"(?:\s*$|\s*[-|*<])",
    re.IGNORECASE,
)


class Providers:
    def __init__(
        self, config: Config, credentials: Credentials, http: Http | None = None, *, raw=None
    ):
        self.config = config
        self.credentials = credentials
        self.http = http or Http()
        self.raw = raw

    def _post(self, provider: str, endpoint: str, payload: dict, timeout: float, *, markdown=False):
        deadline = time.monotonic() + timeout
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SearchError("timeout", "认证和请求已用完本次时间预算")
            credential = self.credentials.get(provider, force=attempt == 1, timeout=remaining)
            headers = {"Authorization": f"Bearer {credential.token}"}
            if provider == "codex":
                headers["ChatGPT-Account-Id"] = credential.account_id
                headers["originator"] = "aip_web_search"
            if markdown:
                headers["Accept"] = "text/markdown"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SearchError("timeout", "认证已用完本次时间预算")
            try:
                if self.raw is None:
                    return self.http.post(endpoint, payload, headers, remaining)
                exchange = {"provider": provider, "transport": "http"}
                self.raw.append(exchange)
                return self.http.post(endpoint, payload, headers, remaining, exchange=exchange)
            except SearchError as error:
                if error.status == 401 and provider in ("codex", "grok") and attempt == 0:
                    continue
                raise

    def send(self, provider, operation, payload, timeout):
        """Send one prepared request. Only the compatibility interface projects results."""
        spec = OPERATIONS[provider][operation]
        if provider == "agy":
            return antigravity.run(payload["argv"], timeout, raw=self.raw)
        return self._post(provider, spec.endpoint, payload, timeout, markdown=spec.markdown)

    def _request(self, provider, operation, value, timeout, **options):
        payload = build_request(self.config, provider, operation, value, timeout=timeout, **options)
        return self.send(provider, operation, payload, timeout)

    def search(
        self, provider, query, *, limit, kind, timeout, deepseek_content=False, codex_length=None
    ):
        if kind == "x" and provider != "grok":
            raise SearchError("unsupported_operation", "X 搜索仅由 Grok 提供")
        if provider == "grok":
            tool = "x_search" if kind == "x" else "web_search"
            prompt = (
                f"Search for: {query}\nReturn up to {limit} relevant source URLs with citations."
            )
            data = self._request(provider, tool, prompt, timeout, max_output_tokens=1200)
            return grok_results(self._object(data), limit, tool)
        if provider == "google":
            rows, answer, usage = antigravity.web_search(query, limit, timeout, raw=self.raw)
            return page(sources(rows, provider), limit, answer=answer, usage=usage)
        if provider not in OPERATIONS:
            raise SearchError("invalid_provider", f"未知提供方：{provider}")
        operation, options = "search", {}
        if provider == "codex":
            operation, options = "search_query", {"response_length": codex_length or "short"}
        elif provider == "deepseek":
            options = {"count": limit, "need_content": deepseek_content}
        data = self._object(self._request(provider, operation, query, timeout, **options))
        if provider == "minimax":
            self.check_minimax(data)
            rows = data.get("organic")
            if isinstance(rows, list):
                rows = [{**row, "url": row.get("link")} for row in rows if isinstance(row, dict)]
        else:
            rows = data.get("search_results" if provider == "kimi" else "results")
        if not isinstance(rows, list):
            raise SearchError("invalid_response", f"{provider} 没有返回搜索结果数组")
        result = page(sources(rows, provider, include_content=deepseek_content), limit)
        if codex_length:
            result["output"] = data.get("output", "")
        return result

    def fetch(self, provider, url, *, max_chars, timeout):
        if provider not in FETCH_PROVIDERS:
            raise SearchError(
                "unsupported_operation", f"{provider} 不支持 fetch，请选 kimi、deepseek 或 codex"
            )
        if provider == "codex":
            data = self._object(
                self._request(provider, "open", url, timeout, response_length="long")
            )
            content = data.get("output")
            title = url
            content_format = "codex_page"
        elif provider == "deepseek":
            data = self._object(self._request(provider, "fetch", url, timeout))
            content, title = data.get("content"), data.get("title", url)
            content_format = "markdown"
        else:
            content = self._request(provider, "fetch", url, timeout)
            title, content_format = url, "markdown"
        if not isinstance(content, str) or not content.strip():
            raise SearchError("empty_content", f"{provider} 没有返回网页正文")
        if _BLOCK_PAGE.match(content.lstrip().split("\n", 1)[0]):
            raise SearchError("blocked_page", f"{provider} 返回了访问限制或验证页")
        return {
            "url": url,
            "title": title,
            "content": content[:max_chars],
            "content_format": content_format,
            "content_length": len(content),
            "truncated": len(content) > max_chars,
        }

    @staticmethod
    def check_minimax(data):
        # M Plan can return a business error with HTTP 200. Keep diagnostics code-only.
        base = data.get("base_resp")
        if not isinstance(base, dict) or type(base.get("status_code")) is not int:
            raise SearchError("invalid_response", "MiniMax 缺少有效状态码")
        status = base["status_code"]
        if status:
            code = {
                1001: "timeout",
                1002: "rate_limited",
                1004: "unauthorized",
                1008: "quota_exceeded",
                1039: "rate_limited",
                2013: "invalid_query",
                2049: "unauthorized",
            }.get(status, "upstream_error")
            raise SearchError(code, f"MiniMax M Plan 搜索失败（服务码 {status}）")

    @staticmethod
    def _object(data):
        if not isinstance(data, dict):
            raise SearchError("invalid_response", "提供方没有返回 JSON 对象")
        return data

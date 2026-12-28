import time
import uuid
from urllib.parse import urlsplit

from . import antigravity
from .config import FETCH_PROVIDERS, Config
from .credentials import Credentials
from .errors import SearchError
from .http import Http

ENDPOINTS = {
    "kimi_search": "https://api.kimi.com/coding/v1/search",
    "kimi_fetch": "https://api.kimi.com/coding/v1/fetch",
    "deepseek_search": "https://api.deepseek.com/v1/tools/search",
    "deepseek_fetch": "https://api.deepseek.com/v1/tools/fetch",
    "codex": "https://chatgpt.com/backend-api/codex/alpha/search",
    "grok": "https://api.x.ai/v1/responses",
    "minimax": "https://api.minimax.cn/v1/coding_plan/search",
}


def sources(rows, provider, limit):
    output, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url", "")
        if not isinstance(url, str) or url in seen:
            continue
        try:
            parts = urlsplit(url)
            if (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or parts.username is not None
            ):
                continue
        except ValueError:
            continue
        seen.add(url)
        output.append(
            {
                "title": str(row.get("title") or url),
                "url": url,
                "snippet": str(row.get("snippet") or row.get("summary") or "")[:2000],
                "provider": provider,
                **({"date": row["date"]} if row.get("date") else {}),
            }
        )
        if len(output) >= limit:
            break
    return output


class Providers:
    def __init__(self, config: Config, credentials: Credentials, http: Http | None = None):
        self.config = config
        self.credentials = credentials
        self.http = http or Http()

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
                headers["originator"] = "agent_search"
            if markdown:
                headers["Accept"] = "text/markdown"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SearchError("timeout", "认证已用完本次时间预算")
            try:
                return self.http.post(endpoint, payload, headers, remaining)
            except SearchError as error:
                if error.status == 401 and provider in ("codex", "grok") and attempt == 0:
                    continue
                raise

    def search(self, provider, query, *, limit, kind, timeout):
        if kind == "x" and provider != "grok":
            raise SearchError("unsupported_operation", "X 搜索仅由 Grok 提供")
        if provider == "grok":
            return self._grok_search(query, limit, kind, timeout)
        if provider == "google":
            rows, answer, usage = antigravity.web_search(query, limit, timeout)
            results = sources(rows, provider, limit)
            if not results:
                raise SearchError("no_results", "Antigravity 搜索未提供可用的引用链接")
            return {"results": results, "answer": answer, "usage": usage}
        if provider == "minimax":
            data = self._post(provider, ENDPOINTS[provider], {"q": query}, timeout)
            rows = self._minimax_rows(self._object(data))
        elif provider == "codex":
            payload = self._codex_payload(
                {"search_query": [{"q": query}], "response_length": "short"}
            )
            data = self._post(provider, ENDPOINTS[provider], payload, timeout)
            rows = self._object(data).get("results")
        elif provider == "kimi":
            data = self._post(provider, ENDPOINTS["kimi_search"], {"text_query": query}, timeout)
            rows = self._object(data).get("search_results")
        elif provider == "deepseek":
            if len(query) > 128:
                raise SearchError("invalid_query", "DeepSeek 查询不能超过 128 个字符")
            data = self._post(
                provider,
                ENDPOINTS["deepseek_search"],
                {"query": query, "count": limit, "need_content": False},
                timeout,
            )
            rows = self._object(data).get("results")
        else:
            raise SearchError("invalid_provider", f"未知提供方：{provider}")
        if not isinstance(rows, list):
            raise SearchError("invalid_response", f"{provider} 没有返回搜索结果数组")
        results = sources(rows, provider, limit)
        if not results:
            raise SearchError("no_results", f"{provider} 没有返回可用链接")
        return {"results": results}

    def fetch(self, provider, url, *, max_chars, timeout):
        if provider not in FETCH_PROVIDERS:
            raise SearchError(
                "unsupported_operation", f"{provider} 不支持 fetch，请选 kimi、deepseek 或 codex"
            )
        if provider == "codex":
            payload = self._codex_payload({"open": [{"ref_id": url}], "response_length": "long"})
            data = self._object(self._post(provider, ENDPOINTS[provider], payload, timeout))
            content = data.get("output")
            title = url
            content_format = "codex_page"
        elif provider == "deepseek":
            data = self._object(
                self._post(provider, ENDPOINTS["deepseek_fetch"], {"url": url}, timeout)
            )
            content, title = data.get("content"), data.get("title", url)
            content_format = "markdown"
        else:
            content = self._post(
                provider, ENDPOINTS["kimi_fetch"], {"url": url}, timeout, markdown=True
            )
            title, content_format = url, "markdown"
        if not isinstance(content, str) or not content.strip():
            raise SearchError("empty_content", f"{provider} 没有返回网页正文")
        return {
            "url": url,
            "title": title,
            "content": content[:max_chars],
            "content_format": content_format,
            "content_length": len(content),
            "truncated": len(content) > max_chars,
        }

    @staticmethod
    def _minimax_rows(data):
        # M Plan can return a business error with HTTP 200. Never echo status_msg or the Key.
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
        rows = data.get("organic")
        if not isinstance(rows, list):
            raise SearchError("invalid_response", "MiniMax 缺少 organic 搜索结果")
        return [{**row, "url": row.get("link")} for row in rows if isinstance(row, dict)]

    def _codex_payload(self, commands):
        payload = {
            "id": str(uuid.uuid4()),
            "model": self.config.model("codex"),
            "commands": commands,
        }
        if self.config.codex_effort:
            payload["reasoning"] = {"effort": self.config.codex_effort}
        return payload

    def _grok_search(self, query, limit, kind, timeout):
        tool = "x_search" if kind == "x" else "web_search"
        payload = {
            "model": self.config.model("grok"),
            "input": (
                f"Search for: {query}\nReturn up to {limit} relevant source URLs with citations."
            ),
            "tools": [{"type": tool}],
            "tool_choice": "required",
            "max_output_tokens": 1200,
            "store": False,
        }
        if self.config.grok_effort:
            payload["reasoning"] = {"effort": self.config.grok_effort}
        data = self._object(self._post("grok", ENDPOINTS["grok"], payload, timeout))
        rows, text = [], []
        usage = data.get("usage", {})
        performed = usage.get("server_side_tool_usage_details", {}).get(f"{tool}_calls", 0)
        for item in data.get("output", []):
            if item.get("type") == "web_search_call":
                performed += 1
                rows.extend(item.get("action", {}).get("sources", []))
            if item.get("type") != "message":
                continue
            for block in item.get("content", []):
                if block.get("type") != "output_text":
                    continue
                text.append(block.get("text", ""))
                for citation in block.get("annotations", []):
                    if citation.get("type") == "url_citation":
                        rows.append(citation.get("url_citation", citation))
        if not performed:
            raise SearchError("search_not_performed", "Grok 未报告实际调用搜索工具")
        results = sources(rows, "grok", limit)
        if not results:
            raise SearchError("no_results", "Grok 完成了请求，但没有返回带引用的搜索结果")
        return {"results": results, "answer": "\n".join(text)[:12000], "usage": usage}

    @staticmethod
    def _object(data):
        if not isinstance(data, dict):
            raise SearchError("invalid_response", "提供方没有返回 JSON 对象")
        return data

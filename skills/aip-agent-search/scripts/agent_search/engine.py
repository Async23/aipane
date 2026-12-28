import ipaddress
import time
from urllib.parse import urlsplit

from .config import FETCH_PROVIDERS, PROVIDERS, Config
from .credentials import Credentials
from .errors import SearchError
from .providers import Providers


class SearchEngine:
    def __init__(self, config=None, *, credentials=None, providers=None, raw=None):
        self.config = config or Config()
        self.credentials = credentials or Credentials(self.config)
        self.providers = providers or Providers(self.config, self.credentials, raw=raw)

    def doctor(self):
        return {
            "schema_version": 1,
            "ok": True,
            "operation": "doctor",
            "network_checked": False,
            "fallback": list(self.config.fallback),
            "providers": [self.credentials.describe(name) for name in PROVIDERS],
        }

    def search(
        self,
        query,
        *,
        provider="auto",
        limit=5,
        kind="web",
        timeout=None,
        allow_google=True,
        deepseek_content=False,
        codex_length=None,
    ):
        query = query.strip()
        max_query, max_limit = (10000, 50) if provider == "deepseek" else (4000, 20)
        if not query or len(query) > max_query or "\x00" in query:
            raise SearchError("invalid_query", f"查询长度必须在 1 到 {max_query} 个字符之间")
        if not 1 <= limit <= max_limit:
            raise SearchError("invalid_limit", f"结果数量必须在 1 到 {max_limit} 之间")
        if deepseek_content and provider != "deepseek":
            raise SearchError("invalid_provider", "--deepseek-content 需指定 --provider deepseek")
        if codex_length is not None and (
            provider != "codex" or codex_length not in ("short", "medium", "long")
        ):
            raise SearchError(
                "invalid_provider", "--codex-length 需指定 --provider codex 和有效长度"
            )
        if kind not in ("web", "x"):
            raise SearchError("invalid_kind", "搜索类型必须是 web 或 x")
        candidates = ("grok",) if provider == "auto" and kind == "x" else self._candidates(provider)
        if not allow_google:
            candidates = tuple(name for name in candidates if name != "google")
            if not candidates:
                raise SearchError("unsupported_operation", "Google 仅限本机 CLI 和 stdio MCP")
        return self._run(
            "search",
            candidates,
            timeout,
            lambda name, remaining: self.providers.search(
                name,
                query,
                limit=limit,
                kind=kind,
                timeout=remaining,
                deepseek_content=deepseek_content,
                codex_length=codex_length,
            ),
            {"query": query, "kind": kind},
        )

    def fetch(self, url, *, provider="auto", max_chars=20000, timeout=None):
        validate_url(url)
        if not 100 <= max_chars <= 200000:
            raise SearchError("invalid_limit", "正文字符上限必须在 100 到 200000 之间")
        candidates = self._candidates(provider)
        if provider == "auto":
            candidates = tuple(name for name in candidates if name in FETCH_PROVIDERS)
            if not candidates:
                raise SearchError("unsupported_operation", "回退配置中没有支持 fetch 的来源")
        return self._run(
            "fetch",
            candidates,
            timeout,
            lambda name, remaining: self.providers.fetch(
                name, url, max_chars=max_chars, timeout=remaining
            ),
            {"url": url},
        )

    def _candidates(self, provider):
        if provider == "auto":
            return self.config.fallback
        if provider not in PROVIDERS:
            raise SearchError("invalid_provider", f"未知提供方：{provider}")
        return (provider,)

    def _run(self, operation, candidates, timeout, call, context):
        timeout = self.config.timeout if timeout is None else timeout
        if not 1 <= timeout <= 300:
            raise SearchError("invalid_timeout", "超时必须在 1 到 300 秒之间")
        started = time.monotonic()
        attempts = []
        for name in candidates:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                break
            attempt_started = time.monotonic()
            try:
                result = call(name, remaining)
            except SearchError as error:
                attempts.append(
                    {
                        "provider": name,
                        "ok": False,
                        "error": error.to_dict(),
                        "elapsed_ms": round((time.monotonic() - attempt_started) * 1000),
                    }
                )
                continue
            attempts.append(
                {
                    "provider": name,
                    "ok": True,
                    "elapsed_ms": round((time.monotonic() - attempt_started) * 1000),
                }
            )
            return {
                "schema_version": 1,
                "ok": True,
                "operation": operation,
                "provider": name,
                **context,
                **result,
                "attempts": attempts,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
        return {
            "schema_version": 1,
            "ok": False,
            "operation": operation,
            **context,
            "error": {"code": "all_providers_failed", "message": "所选来源均未返回可用结果"},
            "attempts": attempts,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }


def validate_url(url):
    try:
        value = urlsplit(url)
        if (
            value.scheme not in ("http", "https")
            or not value.hostname
            or value.username
            or value.password
        ):
            raise ValueError
        hostname = value.hostname.lower()
        if hostname == "localhost" or hostname.endswith((".localhost", ".local")):
            raise ValueError
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError
    except ValueError:
        raise SearchError("invalid_url", "抓取地址必须是无内嵌凭证的公网 HTTP(S) URL") from None

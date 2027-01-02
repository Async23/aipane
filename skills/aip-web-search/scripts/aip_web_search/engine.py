import ipaddress
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import stats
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
        info = [self.credentials.describe(name) for name in PROVIDERS]
        ready = {p["provider"] for p in info if p["state"] != "unavailable"}
        selected = [name for name in self.config.providers if name in ready]
        return {
            "schema_version": 1,
            "ok": True,
            "operation": "doctor",
            "network_checked": False,
            "auto_search": selected,
            "fallback": [name for name in selected if name in FETCH_PROVIDERS],
            "providers": info,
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
        query_for=None,
    ):
        query = query.strip()
        max_query, max_limit = (10000, 50) if provider == "deepseek" else (4000, 20)
        if not query or len(query) > max_query or "\x00" in query:
            raise SearchError("invalid_query", f"查询长度必须在 1 到 {max_query} 个字符之间")
        if not 1 <= limit <= max_limit:
            raise SearchError("invalid_limit", f"结果数量必须在 1 到 {max_limit} 之间")
        if deepseek_content and (kind != "web" or provider not in ("auto", "deepseek")):
            raise SearchError("invalid_provider", "--deepseek-content 仅用于 DeepSeek 网页搜索")
        if codex_length is not None and (
            kind != "web"
            or provider not in ("auto", "codex")
            or codex_length not in ("short", "medium", "long")
        ):
            raise SearchError("invalid_provider", "--codex-length 仅用于 Codex 网页搜索")
        if kind not in ("web", "x"):
            raise SearchError("invalid_kind", "搜索类型必须是 web 或 x")
        auto = provider == "auto" and kind == "web"
        if kind == "x" and provider == "auto":
            provider = "grok"
        names = self._candidates(provider)
        if not allow_google:
            names = tuple(n for n in names if n != "google")
            if not names:
                raise SearchError("unsupported_operation", "Google 仅限本机 CLI 和 stdio MCP")

        queries = {}
        for name, text in query_for or ():
            if not auto or name not in names or name in queries:
                raise SearchError("invalid_provider", "--query-for 仅用于自动网页搜索，每家一次")
            text = text.strip()
            if not text or len(text) > max_query or "\x00" in text:
                raise SearchError("invalid_query", "请提供有效的分渠道查询词")
            queries[name] = text
        return self._run(
            "search",
            names,
            timeout,
            auto,
            lambda name, budget: self.providers.search(
                name,
                queries.get(name, query),
                limit=limit,
                kind=kind,
                timeout=budget,
                deepseek_content=deepseek_content and name == "deepseek",
                codex_length=codex_length if name == "codex" else None,
            ),
            {"query": query, "kind": kind, **({"query_for": queries} if queries else {})},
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
            provider == "auto",
            lambda name, remaining: self.providers.fetch(
                name, url, max_chars=max_chars, timeout=remaining
            ),
            {"url": url},
        )

    def _candidates(self, provider):
        if provider == "auto":
            return self.config.providers
        if provider not in PROVIDERS:
            raise SearchError("invalid_provider", f"未知提供方：{provider}")
        return (provider,)

    def _run(self, operation, names, timeout, auto, call, context):
        timeout = self.config.timeout if timeout is None else timeout
        if not 1 <= timeout <= 300:
            raise SearchError("invalid_timeout", "超时必须在 1 到 300 秒之间")
        started = time.monotonic()
        skipped = []
        if auto:
            skipped = [n for n in names if self.credentials.describe(n)["state"] == "unavailable"]
            names = [n for n in names if n not in skipped]

        def attempt(name, slots=1):
            begin = time.monotonic()
            budget = (timeout - (begin - started)) / slots
            info = {"provider": name, "ok": False}
            result = None
            try:
                if budget <= 0:
                    raise SearchError("timeout", "已用完本次时间预算")
                result = call(name, budget)
                if operation == "search":
                    info.update(
                        returned=len(result["results"]),
                        available_results=result["available_results"],
                    )
                info["ok"] = True
            except SearchError as error:
                info["error"] = error.to_dict()
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                info["error"] = {"code": "provider_error", "message": "客户端或上游数据异常"}
            info["elapsed_ms"] = round((time.monotonic() - begin) * 1000)
            return info, result if info["ok"] else None

        if operation == "search" and len(names) > 1:
            with ThreadPoolExecutor(max_workers=len(names)) as pool:
                calls = list(pool.map(attempt, names))
        else:
            calls = []
            for name in names:
                calls.append(attempt(name, len(names) - len(calls)))
                if calls[-1][0]["ok"]:
                    break

        attempts = [a for a, _ in calls]
        hits = {a["provider"]: data for a, data in calls if data is not None}
        output = {
            "schema_version": 1,
            "operation": operation,
            **context,
            "ok": bool(hits),
            "attempts": attempts,
            "skipped": skipped,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }
        action = "x_search" if context.get("kind") == "x" else operation
        if attempts and not stats.record(self.config, action, attempts):
            output["stats_warning"] = "本次统计写入失败"
        if not names:
            output["error"] = {
                "code": "no_providers",
                "message": "没有已配置的可用来源，请运行 doctor",
            }
        elif not hits:
            output["error"] = {
                "code": "all_providers_failed",
                "message": "所选来源均未返回可用结果",
            }
        elif len(hits) == 1:
            name, data = next(iter(hits.items()))
            output.update(provider=name, **data)
        else:
            output.update(combine_results(hits))
        return output


def combine_results(hits):
    """Keep each source's order and evidence. Count distinct links without re-ranking."""
    rows, details = [], {}
    available = 0
    for name, data in hits.items():
        rows.extend(data["results"])
        available += data["available_results"]
        extra = {k: v for k, v in data.items() if k not in ("results", "available_results")}
        if extra:
            details[name] = extra
    return {
        "provider": "multiple",
        "results": rows,
        "available_results": available,
        "distinct_urls": len({row["url"].partition("#")[0] for row in rows}),
        "details": details,
    }


def validate_url(url):
    try:
        value = urlsplit(url)
        if (
            value.scheme not in ("http", "https")
            or not value.hostname
            or value.username is not None
            or value.password is not None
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

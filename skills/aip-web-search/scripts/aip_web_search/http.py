import json
import urllib.error
import urllib.request
from http.client import HTTPException

from . import __version__
from .errors import SearchError, export_part, redact


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect)

    def post(
        self, url: str, payload: dict, headers: dict, timeout: float, *, exchange=None
    ) -> dict | str:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"aip-web-search/{__version__}",
                **headers,
            },
            method="POST",
        )
        secrets = tuple(
            str(v).removeprefix("Bearer ")
            for k, v in headers.items()
            if k.lower() in ("authorization", "chatgpt-account-id")
        )
        if exchange is not None:
            exchange["request"] = {
                "method": "POST",
                "url": url,
                "body": export_part(exchange, "request", payload, secrets),
            }
        try:
            with self.opener.open(request, timeout=timeout) as response:
                if exchange is not None:
                    exchange["status"] = response.status
                    exchange["content_type"] = response.headers.get_content_type()
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise SearchError("response_too_large", "提供方返回内容超过 8 MiB")
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) != len(raw):
                    raise SearchError("incomplete_response", "接收长度与 HTTP Content-Length 不符")
                try:
                    data = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise SearchError("invalid_response", "上游响应不是有效的 UTF-8 文本") from None
                if "json" in response.headers.get("Content-Type", "").lower():
                    try:
                        data = json.loads(data)
                    except (ValueError, RecursionError):
                        raise SearchError("invalid_response", "提供方没有返回有效 JSON") from None
                if exchange is not None:
                    try:
                        data = export_part(exchange, "response", data, secrets)
                    except RecursionError:
                        raise SearchError("invalid_response", "上游 JSON 嵌套过深") from None
                    exchange["response"] = data
                return data
        except urllib.error.HTTPError as error:
            if exchange is not None:
                exchange["status"] = error.code
            try:
                raw = error.read(4096).decode("utf-8", errors="replace")
            except (OSError, HTTPException):
                raw = ""
            finally:
                error.close()
            code = {
                401: "unauthorized",
                403: "forbidden",
                429: "rate_limited",
            }.get(error.code, "upstream_error")
            # An error page may reflect arbitrary auth or proxy diagnostics.
            message = redact(raw, secrets)[:1000] if exchange is None else ""
            raise SearchError(code, message or f"HTTP {error.code}", status=error.code) from None
        except TimeoutError:
            raise SearchError("timeout", "提供方请求超时") from None
        except HTTPException:
            raise SearchError("invalid_response", "HTTP 响应不完整或格式异常") from None
        except (urllib.error.URLError, OSError) as error:
            raise SearchError("network_error", redact(str(error), secrets)[:500]) from None

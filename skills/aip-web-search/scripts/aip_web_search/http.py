import json
import urllib.error
import urllib.request

from . import __version__
from .errors import SearchError, redact, sanitized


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
                "body": sanitized(payload, secrets),
            }
        try:
            with self.opener.open(request, timeout=timeout) as response:
                if exchange is not None:
                    exchange["status"] = response.status
                    exchange["content_type"] = response.headers.get_content_type()
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise SearchError("response_too_large", "提供方返回内容超过 8 MiB")
                data = raw.decode("utf-8", errors="replace")
                if "json" in response.headers.get("Content-Type", "").lower():
                    try:
                        data = json.loads(data)
                    except (ValueError, RecursionError):
                        raise SearchError("invalid_response", "提供方没有返回有效 JSON") from None
                if exchange is not None:
                    try:
                        data = sanitized(data, secrets)
                    except RecursionError:
                        raise SearchError("invalid_response", "上游 JSON 嵌套过深") from None
                    exchange["response"] = data
                return data
        except urllib.error.HTTPError as error:
            if exchange is not None:
                exchange["status"] = error.code
            try:
                raw = error.read(4096).decode("utf-8", errors="replace")
            except OSError:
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
        except (urllib.error.URLError, OSError) as error:
            raise SearchError("network_error", redact(str(error), secrets)[:500]) from None

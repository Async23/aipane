import json
import urllib.error
import urllib.request

from . import __version__
from .errors import SearchError, redact


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect)

    def post(self, url: str, payload: dict, headers: dict, timeout: float) -> dict | str:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"agent-search/{__version__}",
                **headers,
            },
            method="POST",
        )
        secrets = tuple(str(x).removeprefix("Bearer ") for x in headers.values())
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise SearchError("response_too_large", "提供方返回内容超过 8 MiB")
                text = raw.decode("utf-8", errors="replace")
                if "json" in response.headers.get("Content-Type", ""):
                    try:
                        return json.loads(text)
                    except ValueError:
                        raise SearchError("invalid_response", "提供方没有返回有效 JSON") from None
                return text
        except urllib.error.HTTPError as error:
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
            raise SearchError(
                code, redact(raw, secrets)[:1000] or f"HTTP {error.code}", status=error.code
            ) from None
        except TimeoutError:
            raise SearchError("timeout", "提供方请求超时") from None
        except (urllib.error.URLError, OSError) as error:
            raise SearchError("network_error", redact(str(error), secrets)[:500]) from None

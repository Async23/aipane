import re

_PRIVATE = {
    "authorization",
    "proxyauthorization",
    "cookie",
    "setcookie",
    "password",
    "secret",
    "apikey",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "token",
    "clientsecret",
    "chatgptaccountid",
    "accountid",
    "userid",
    "sessionid",
    "sessiontoken",
    "encryptedcontent",
    "encryptedoutput",
    "safetyidentifier",
    "promptcachekey",
    "privatekey",
    "oauth",
    "signature",
}


class SearchError(Exception):
    def __init__(self, code: str, message: str, *, status: int | None = None):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)

    def to_dict(self) -> dict:
        result = {"code": self.code, "message": redact(self.message)}
        if self.status is not None:
            result["http_status"] = self.status
        return result


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    text = re.sub(r"\b(?:sk-|xai-)[A-Za-z0-9_-]{8,}", "[REDACTED]", text)
    return re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[REDACTED]", text)


def sanitized(value, secrets=()):
    """Strip auth metadata from decoded provider data without flattening its schema."""
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            name = key.lower().replace("-", "").replace("_", "")
            key = redact(key, secrets)
            result[key] = "[REDACTED]" if name in _PRIVATE else sanitized(child, secrets)
        return result
    if isinstance(value, list):
        return [sanitized(item, secrets) for item in value]
    if isinstance(value, str):
        return re.sub(r"(?i)\bBearer\s+[\w.+/=-]+", "Bearer [REDACTED]", redact(value, secrets))
    return value


def export_part(exchange, part, value, secrets=()):
    """Record which part changed without reporting removed values or private paths."""
    safe = sanitized(value, secrets)
    if safe != value and part not in exchange.get("redacted", ()):
        exchange.setdefault("redacted", []).append(part)
    return safe

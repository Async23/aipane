import re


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

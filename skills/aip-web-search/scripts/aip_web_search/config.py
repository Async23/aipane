import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import SearchError

KEY_PROVIDERS = ("kimi", "deepseek", "minimax")
FETCH_PROVIDERS = ("kimi", "deepseek", "codex")
PROVIDERS = (*FETCH_PROVIDERS, "grok", "minimax", "google")


@dataclass
class Config:
    home: Path = field(default_factory=Path.home)
    directory: Path | None = None
    providers: tuple[str, ...] = PROVIDERS
    timeout: float = 40
    codex_model: str | None = None
    grok_model: str | None = None
    codex_effort: str | None = None
    grok_effort: str | None = None

    def __post_init__(self):
        if self.directory is None:
            root = Path(os.environ.get("XDG_CONFIG_HOME", str(self.home / ".config")))
            self.directory = root / "aip-web-search"

    @property
    def credentials_file(self) -> Path:
        return self.directory / "credentials.json"

    def native_home(self, provider: str) -> Path:
        variable, default = {
            "codex": ("CODEX_HOME", ".codex"),
            "grok": ("GROK_HOME", ".grok"),
            "kimi": ("KIMI_CODE_HOME", ".kimi-code"),
            "deepseek": ("DSH_HOME", ".dsh"),
        }[provider]
        return Path(os.environ.get(variable, str(self.home / default))).expanduser()

    def model(self, provider: str) -> str:
        explicit = self.codex_model if provider == "codex" else self.grok_model
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        data = read_toml(self.native_home(provider) / "config.toml")
        if provider == "codex":
            value = data.get("model")
            return value.strip() if isinstance(value, str) and value.strip() else "gpt-5.5"
        models = data.get("models")
        if isinstance(models, dict):
            for key in ("web_search", "default"):
                value = models.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return "grok-4.7"


def read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise SearchError("invalid_config", f"无法读取配置：{path}") from None


def load_config(path: Path | None = None) -> Config:
    result = Config()
    path = path or result.directory / "config.toml"
    data = read_toml(path)
    # Honor the existing list of accounts even when upgrading from serial search.
    if "providers" in data or "fallback" in data:
        order = data.get("providers", data.get("fallback"))
        if not isinstance(order, list) or not order or any(x not in PROVIDERS for x in order):
            raise SearchError("invalid_config", "providers 必须是非空的提供方名称数组")
        result.providers = tuple(dict.fromkeys(order))
    if "timeout" in data:
        value = data["timeout"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 300:
            raise SearchError("invalid_config", "timeout 必须在 1 到 300 秒之间")
        result.timeout = value
    for name in ("codex_model", "grok_model"):
        if name in data:
            if not isinstance(data[name], str) or not data[name].strip():
                raise SearchError("invalid_config", f"{name} 必须是非空字符串")
            setattr(result, name, data[name])
    for name in ("codex_effort", "grok_effort"):
        if name in data:
            if data[name] not in ("low", "medium", "high", "xhigh"):
                raise SearchError("invalid_config", f"{name} 必须是 low、medium、high 或 xhigh")
            setattr(result, name, data[name])
    return result

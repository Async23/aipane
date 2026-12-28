import base64
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

from .config import FETCH_PROVIDERS, KEY_PROVIDERS, Config, read_toml
from .errors import SearchError
from .native_auth import NativeAuth, native_executable


@dataclass
class Credential:
    token: str = field(repr=False)
    source: str
    account_id: str | None = None
    expires_at: float | None = None

    @property
    def needs_refresh(self):
        return self.expires_at is not None and self.expires_at <= time.time() + 120


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        if not isinstance(value, dict):
            raise ValueError
        return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise SearchError("invalid_credentials", f"无法读取凭证文件：{path}") from None


def token_expiry(token: str) -> float | None:
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        value = claims.get("exp")
        return float(value) if isinstance(value, (int, float)) else None
    except (ValueError, IndexError, KeyError):
        return None


class Credentials:
    def __init__(self, config: Config, native: NativeAuth | None = None):
        self.config = config
        self.native = native or NativeAuth()

    def get(
        self,
        provider: str,
        *,
        refresh: bool = True,
        force: bool = False,
        timeout: float | None = None,
    ) -> Credential:
        value = self._read(provider)
        if provider in ("codex", "grok") and refresh and (force or value.needs_refresh):
            self.native.refresh(
                provider, self.config, self.config.timeout if timeout is None else timeout
            )
            value = self._read(provider)
            if value.needs_refresh:
                raise SearchError(
                    "login_required", f"官方 {provider} CLI 未能恢复有效登录态，请在客户端重新登录"
                )
        return value

    def _read(self, provider: str) -> Credential:
        if provider in KEY_PROVIDERS:
            return self._key(provider)
        if provider not in ("codex", "grok"):
            raise SearchError("unsupported_operation", f"{provider} 由官方客户端管理登录态")
        path = self.config.native_home(provider) / "auth.json"
        data = read_json(path)
        if provider == "codex":
            row = data.get("tokens") or {}
            token = row.get("access_token")
            if token and row.get("account_id"):
                return Credential(token, str(path), row["account_id"], token_expiry(token))
        else:
            candidates = [data] if "key" in data else list(data.values())
            candidates = [
                x
                for x in candidates
                if isinstance(x, dict) and x.get("key") and x.get("auth_mode") != "api_key"
            ]
            if len(candidates) > 1:
                raise SearchError(
                    "ambiguous_credentials", "Grok 存在多个登录账号，请在官方 CLI 中选择账号"
                )
            if candidates:
                row = candidates[0]
                token = row["key"]
                expires = token_expiry(token)
                if expires is None and row.get("expires_at"):
                    try:
                        expires = datetime.fromisoformat(
                            row["expires_at"].replace("Z", "+00:00")
                        ).timestamp()
                    except (ValueError, TypeError):
                        pass
                return Credential(token, str(path), expires_at=expires)
        raise SearchError(
            "missing_credentials", f"没有找到 {provider} 登录凭证，请先在官方 CLI 登录"
        )

    def _key(self, provider: str) -> Credential:
        envs = {
            "kimi": ("AIP_WEB_SEARCH_KIMI_API_KEY", "KIMI_CODE_API_KEY"),
            "deepseek": ("AIP_WEB_SEARCH_DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY"),
            "minimax": ("AIP_WEB_SEARCH_MINIMAX_API_KEY", "MINIMAX_MPLAN_API_KEY"),
        }[provider]
        for name in envs:
            value = os.environ.get(name, "").strip()
            if value:
                return Credential(value, f"env:{name}")
        local = read_json(self.config.credentials_file).get(provider)
        if isinstance(local, str) and local.strip():
            return Credential(local.strip(), str(self.config.credentials_file))
        if provider == "minimax":
            raise SearchError(
                "missing_credentials",
                "请用 aip-web-search credentials set minimax --stdin 配置 M Plan 订阅 Key",
            )
        if provider == "deepseek":
            path = self.config.native_home("deepseek") / ".credentials.yaml"
            try:
                value = yaml.safe_load(path.read_text()) or {}
            except FileNotFoundError:
                value = {}
            except (OSError, yaml.YAMLError):
                raise SearchError("invalid_credentials", f"无法读取 dsh 凭证：{path}") from None
            token = value.get("refs", {}).get("DEEPSEEK_API_KEY")
            if isinstance(token, str) and token.strip():
                return Credential(token.strip(), str(path))
        config = read_toml(self.config.native_home("kimi") / "config.toml")
        if provider == "deepseek":
            row = config.get("providers", {}).get("deepseek", {})
        else:
            row = config.get("services", {}).get("moonshot_search", {})
            if not row.get("api_key"):
                row = config.get("providers", {}).get("managed:kimi-code", {})
        token = row.get("api_key")
        if isinstance(token, str) and token.strip():
            return Credential(token.strip(), str(self.config.native_home("kimi") / "config.toml"))
        raise SearchError(
            "missing_credentials",
            f"没有找到 {provider} API Key；请使用 credentials set {provider} --stdin",
        )

    def set_key(self, provider: str, token: str):
        if provider not in KEY_PROVIDERS or not token.strip():
            raise SearchError("invalid_credentials", "请提供有效的服务名称和非空 API Key")
        token = token.strip()
        if any(x.isspace() for x in token):
            raise SearchError("invalid_credentials", "API Key 中不能包含空白字符")
        path = self.config.credentials_file
        data = read_json(path)
        data[provider] = token
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".credentials-")
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w") as handle:
                json.dump(data, handle)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def describe(self, provider: str) -> dict:
        capabilities = ["search"]
        if provider in FETCH_PROVIDERS:
            capabilities.append("fetch")
        if provider == "grok":
            capabilities.append("x_search")
        info = {"provider": provider, "capabilities": capabilities}
        try:
            if provider == "google":
                executable = shutil.which("agy")
                if not executable:
                    raise SearchError(
                        "missing_dependency", "请安装并登录官方 Antigravity CLI (agy)"
                    )
                return {**info, "state": "cli_found", "auth": "cli_login", "executable": executable}
            credential = self.get(provider, refresh=False)
            result = {
                **info,
                "state": "refresh_required" if credential.needs_refresh else "configured",
                "auth": "api_key" if provider in KEY_PROVIDERS else "native_login",
                "credential_source": credential.source,
            }
            if provider in ("codex", "grok"):
                result["refresh_delegate"] = native_executable(provider, self.config)
            return result
        except SearchError as error:
            return {**info, "state": "unavailable", "error": error.to_dict()}
        except (AttributeError, TypeError, ValueError, OSError, OverflowError):
            # A malformed native account must not prevent other accounts from running.
            error = SearchError("invalid_credentials", f"无法读取 {provider} 的登录配置")
            return {**info, "state": "unavailable", "error": error.to_dict()}

"""Resolve opt-in credential bindings for ai all's named Codex profiles."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from pathlib import Path

import compaction_sync as cs
import model_config as cfg
import model_sync


def bind_profile(profile: str, command: list[str], env: dict[str, str]) -> None:
    home = Path(env.get("HOME") or Path.home())
    inventory = cfg.read_registry(env, home)
    route = inventory.get("codex_profiles", {}).get(profile, {})
    source = route.get("pi_provider")
    if not source:
        return
    # This adapter never changes a provider URL or prints a key. The profile
    # must explicitly select the expected, preconfigured loopback provider.
    if (not re.fullmatch(r"[\w.-]+", profile) or not command or Path(command[0]).name != "codex"
            or command.count("--profile") != 1 or command[command.index("--profile") + 1] != profile
            or any(x.startswith(("--profile=", "-p", "--config", "--oss")) or
                   "model_providers" in x or "model_provider=" in x for x in command[1:])):
        raise ValueError("Codex 启动参数与提供方配置冲突，未加载本机认证")
    root = Path(env.get("CODEX_HOME") or home / ".codex").expanduser()
    main = tomllib.loads((root / "config.toml").read_text(encoding="utf-8"))
    path = root / (profile + ".config.toml")
    prefs = (tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file()
             else main.get("profiles", {}).get(profile, {}))
    provider = prefs.get("model_provider")
    data = main["model_providers"][provider]
    spec = inventory["providers"][source]
    variable = data.get("env_key")
    if (provider != route["provider"] or prefs.get("model_providers") or prefs.get("openai_base_url")
            or model_sync._local_url(data.get("base_url", "")) != spec["base_url"]
            or not re.fullmatch(r"[A-Za-z_]\w*_(?:API_KEY|TOKEN)", variable or "")
            or variable != route.get("env_key")):
        raise ValueError("Codex 请求地址、提供方或认证变量变更，未加载本机认证")
    env[variable] = model_sync.pi_key(cs.resolve_paths(env=env), source, spec)


if __name__ == "__main__":
    try:
        profile_name, *argv = sys.argv[1:]
        environment = dict(os.environ)
        bind_profile(profile_name, argv, environment)
        os.execvpe(argv[0], argv, environment)
    except (ValueError, OSError, KeyError, AttributeError, IndexError, TypeError, cs.CompactionSyncError):
        print("aipane: Codex 路线启动失败，请核对 profile 和本机网关配置", file=sys.stderr)
        raise SystemExit(1)

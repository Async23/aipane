"""Shared configuration readers for model discovery and local projections."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar


def registry_path(env: Mapping[str, str], home: Path) -> Path:
    return Path(env.get("AIPANE_MODELS_CONFIG") or home / ".config/aipane/models.json").expanduser()


def mcode_path(env: Mapping[str, str], home: Path) -> Path:
    for key in ("MCODE_CONFIG_DIR", "MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
        raw = env.get(key, "").strip()
        if raw:
            base = home / raw[2:] if raw.startswith("~/") else Path(raw)
            if base.suffix.lower() in (".yaml", ".yml") and base.is_file():
                return base
            return base / "config.yaml"
    return home / ".minimax/config.yaml"


def safe_yaml(text: str, path: Path, *, cordis: bool = False) -> Any:
    """Do not echo configuration lines (possibly credentials) in parse failures."""
    import yaml

    class Loader(yaml.SafeLoader):
        # Match the YAML 1.2 booleans used by the native CLI. Keep "on"/"off"
        # and date-like model names as strings.
        yaml_implicit_resolvers: ClassVar[dict] = {
            key: [(tag, pat) for tag, pat in items
                  if tag not in {"tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp"}]
            for key, items in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

        def construct_mapping(self, node, deep=False):
            keys = set()
            for key, _ in node.value:
                if key.tag == "tag:yaml.org,2002:merge":
                    continue
                if key.value in keys:
                    raise ValueError(f"YAML 字段重复，已跳过 {path}")
                keys.add(key.value)
            return super().construct_mapping(node, deep=deep)

    if cordis:
        # A Cordis patch may contain !!js expressions. Never evaluate them.
        Loader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: None)
    Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile("^(true|false)$", re.IGNORECASE), list("tTfF"))
    try:
        return yaml.load(text, Loader=Loader)
    except (yaml.YAMLError, TypeError, RecursionError):
        raise ValueError(f"无法解析 YAML 文件 {path}") from None


def mcode_config(text: str, path: Path) -> dict:
    data = safe_yaml(text, path)
    if data is None:
        return {}
    if not isinstance(data, dict) or any(
        field in data and not isinstance(data[field], dict) for field in ("provider", "custom_provider")
    ):
        raise ValueError(f"MiniMax Code 配置和提供方必须是映射，已跳过 {path}")
    return data


def safe_id(value: object) -> bool:
    return (isinstance(value, str) and bool(value) and not value.startswith("-")
            and not re.search(r"[\x00-\x20\x7f]", value) and "antigravity" not in value.casefold())


def read_registry(env: Mapping[str, str], home: Path) -> dict[str, Any]:
    path = registry_path(env, home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"模型清单版本不支持 {path}")
    return data

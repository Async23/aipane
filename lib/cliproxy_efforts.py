"""Model-specific effort metadata from CLIProxyAPI's local model catalog."""

from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from urllib.parse import urlsplit


def _catalog(env: dict) -> dict[str, list[str]]:
    url = env.get("ANTHROPIC_BASE_URL")
    if not isinstance(url, str):
        return {}
    base = urlsplit(url)
    if base.scheme not in ("http", "https") or not base.hostname or base.query or base.fragment:
        return {}
    connect = HTTPSConnection if base.scheme == "https" else HTTPConnection
    headers = {}
    if token := env.get("ANTHROPIC_AUTH_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    if key := env.get("ANTHROPIC_API_KEY"):
        headers["x-api-key"] = key
    path = base.path.rstrip("/").removesuffix("/v1") + "/muse-code/models"
    connection = connect(base.hostname, base.port, timeout=1)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return {}
        payload = json.load(response)
    finally:
        connection.close()
    result = {}
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return result
    for row in payload["data"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        metadata = row.get("metadata")
        info = metadata.get("muse-code") if isinstance(metadata, dict) else None
        if not isinstance(info, dict):
            continue
        variants = info.get("variants")
        if isinstance(variants, dict):
            efforts = [
                item["reasoningEffort"] for item in variants.values()
                if isinstance(item, dict) and isinstance(item.get("reasoningEffort"), str)
            ]
            if efforts or not variants:
                result[row["id"]] = efforts
        elif info.get("reasoning") is False:
            result[row["id"]] = []
    return result


def picker_routes(metadata: dict, settings: dict, extra: dict) -> dict:
    """Fill undeclared default-gateway routes at menu startup. Explicit route lists take precedence."""
    routes = metadata["models"]
    if metadata.get("effort_catalog") != "cliproxyapi":
        return routes
    needed = {
        model for model, route in routes.items()
        if not route.get("provider") and "effort_levels" not in route
    }
    if not needed:
        return routes
    env = dict(os.environ)
    if isinstance(settings.get("env"), dict):
        env.update(settings["env"])
    overrides = extra.get("env")
    if isinstance(overrides, dict):
        if overrides.get("ANTHROPIC_BASE_URL", env.get("ANTHROPIC_BASE_URL")) != env.get("ANTHROPIC_BASE_URL"):
            return routes
        env.update(overrides)
    try:
        levels = _catalog(env)
    except (OSError, HTTPException, ValueError):
        return routes
    enriched = dict(routes)
    for model in needed.intersection(levels):
        enriched[model] = {**routes[model], "effort_levels": levels[model]}
    return enriched

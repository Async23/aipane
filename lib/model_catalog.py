"""Aggregate, normalize, and deduplicate local models across aipane's 8 AI CLIs.

Offline-first by default: reads only local configs and caches without spawning
CLIs or making network calls unless ``refresh=True`` is explicitly requested.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tomllib
from typing import Any

import agent_tones
import agy_catalog
import agy_launch
import agy_sessions
import cliproxy_efforts
import pi_launch
import model_config


TOOL_ORDER: tuple[str, ...] = ("c", "x", "d", "g", "p", "k", "a", "m")
TOOL_INDEX: dict[str, int] = {tool: idx for idx, tool in enumerate(TOOL_ORDER)}

TOOL_NAMES: dict[str, str] = {
    "c": "Claude Code",
    "x": "Codex",
    "d": "dsh-TUI",
    "g": "Grok",
    "p": "Pi",
    "k": "Kimi Code",
    "a": "Antigravity",
    "m": "MiniMax Code",
}

TOOL_SHORT_NAMES: dict[str, str] = {
    "c": "Claude",
    "x": "Codex",
    "d": "dsh",
    "g": "Grok",
    "p": "Pi",
    "k": "Kimi",
    "a": "agy",
    "m": "MCode",
}

TOOL_HARNESS: dict[str, str] = {
    "c": "claude",
    "x": "codex",
    "d": "dsh",
    "g": "grok",
    "p": "pi",
    "k": "kimi",
    "a": "antigravity",
    "m": "mcode",
}

TOOL_LAUNCH_ENV: dict[str, tuple[str, str]] = {
    "c": ("AIPANE_CLAUDE_LAUNCH_CMD", "claude --dangerously-skip-permissions"),
    "x": ("AIPANE_CODEX_LAUNCH_CMD", "codex --yolo -c check_for_update_on_startup=false"),
    "d": ("AIPANE_DSH_LAUNCH_CMD", "dsh-tui"),
    "g": ("AIPANE_GROK_LAUNCH_CMD", "grok --always-approve"),
    "p": ("AIPANE_PI_LAUNCH_CMD", "pi"),
    "k": ("AIPANE_KIMI_LAUNCH_CMD", "kimi --auto"),
    "a": ("AIPANE_AGY_LAUNCH_CMD", "agy"),
    "m": ("AIPANE_MCODE_LAUNCH_CMD", "mcode"),
}

NATIVE_TOOL_FOR_TONE: dict[str, str] = {
    "c": "c",
    "x": "x",
    "a": "a",
    "g": "g",
    "d": "d",
    "k": "k",
    "m": "m",
    "q": "",
    "n": "",
}

TONE_SORT_ORDER: dict[str, int] = {
    code: idx for idx, code in enumerate(("c", "x", "a", "g", "d", "k", "m", "q", "n"))
}

# Prefixes that represent transport/proxy shells rather than model brand namespaces.
_EXTRA_STRIP_PREFIXES: tuple[str, ...] = (
    "colab/",
    "nine-router/",
    "9r/",
    "vertex-ai/",
)

_BRAND_PREFIX_TO_NAMESPACE: tuple[tuple[str, str], ...] = (
    ("kimi-code/", "kimi"),
    ("moonshot/", "kimi"),
    ("moonshotai/", "kimi"),
    ("managed:kimi-code", "kimi"),
    ("kimi", "kimi"),
    ("deepseek-official/", "deepseek"),
    ("deepseek-api/", "deepseek"),
    ("deepseek-ai/", "deepseek"),
    ("deepseek/", "deepseek"),
    ("deepseek", "deepseek"),
    ("minimax-mplan/", "minimax"),
    ("minimax-cn/", "minimax"),
    ("minimaxai/", "minimax"),
    ("minimax/", "minimax"),
    ("mplan/", "minimax"),
    ("minimax", "minimax"),
    ("xai/", "grok"),
    ("xai", "grok"),
)

_ROUTE_PREFIX_LABELS: dict[str, str] = {
    "openrouter": "OpenRouter",
    "gcp": "GCP",
    "vertex": "Vertex",
    "bedrock": "Bedrock",
    "minimax": "MiniMax",
    "minimax-cn": "MiniMax",
    "ollama": "Ollama",
    "colab": "Colab",
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "google": "Google",
    "deepseek": "DeepSeek",
    "qwen": "Qwen",
    "dashscope": "DashScope",
    "bailian": "百炼",
    "xai": "xAI",
    "moonshot": "Moonshot",
    "zhipu": "Zhipu",
}

_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$")
# Intentionally omits `-max` so models like `qwen4-max` and `qwen3.8-max` stay intact.
# `-max` is stripped only when the caller explicitly passes `strip_max_effort=True`.
_SAFE_EFFORT_SUFFIX_RE = re.compile(
    r"-(?:(?:low|medium|med|high|xhigh|minimal|min)-thinking|"
    r"low|medium|med|high|xhigh|ultra|minimal|min|thinking|think|auto|off)$"
)
_MAX_EFFORT_SUFFIX_RE = re.compile(r"-max$")
_VERSION_DASH_RE = re.compile(r"(?<![0-9])(\d)-(\d)(?=$|[^0-9bk])")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ENV_VALUE_OPTS = frozenset({"-u", "-C", "-P", "-S", "--unset", "--chdir", "--split-string"})

_ALL_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {*(p.lower() for p in agent_tones.PROVIDER_PREFIXES), *_EXTRA_STRIP_PREFIXES},
        key=len,
        reverse=True,
    )
)

_ENV_CLAUDE_FALLBACK_ALIASES: tuple[tuple[str, str], ...] = (
    ("opus", "ANTHROPIC_DEFAULT_OPUS_MODEL"),
    ("sonnet", "ANTHROPIC_DEFAULT_SONNET_MODEL"),
    ("haiku", "ANTHROPIC_DEFAULT_HAIKU_MODEL"),
)


@dataclass(frozen=True)
class ModelCandidate:
    """One concrete launchable `(harness, route, model)` entry."""

    key: str
    tool: str
    tool_name: str
    harness: str
    model_id: str
    canonical_id: str
    display_name: str
    provider: str = ""
    route: str = ""
    route_label: str = ""
    billing_source: str = ""
    default_effort: str = ""
    supported_efforts: tuple[str, ...] = ()
    context_window: int = 0
    hidden: bool = False
    is_default_route: bool = True
    is_tool_default: bool = False
    launch_args: tuple[str, ...] = ()
    search_extra: str = ""
    needs_dsh_patch: bool = False
    dsh_provider: str = ""
    dsh_model: str = ""
    max_tokens: int = 0
    inputs: tuple[str, ...] = ()
    context_options: tuple[int, ...] = ()
    compaction_trigger: int | float | None = None


@dataclass(frozen=True)
class ModelGroup:
    """A canonical model deduplicated across one or more launchable candidates."""

    canonical_id: str
    display_name: str
    tone: str
    candidates: tuple[ModelCandidate, ...]
    tools: tuple[str, ...]


@dataclass(frozen=True)
class AggregatedCatalog:
    """Full catalog produced by :func:`load_catalog`."""

    groups: tuple[ModelGroup, ...]
    installed_tools: tuple[str, ...]
    missing_tools: tuple[str, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)


def state_root(env: Mapping[str, str] | None = None) -> Path:
    src = os.environ if env is None else env
    explicit = (src.get("AIPANE_STATE_DIR") or "").strip()
    home = _home_dir(src)
    if explicit:
        return _expand_home(explicit, home)
    xdg = (src.get("XDG_DATA_HOME") or "").strip()
    data = _expand_home(xdg, home) if xdg else home / ".local/share"
    return data / "aipane"


def _home_dir(env: Mapping[str, str]) -> Path:
    raw = (env.get("HOME") or "").strip()
    return Path(raw) if raw else Path.home()


def _expand_home(raw: str, home: Path) -> Path:
    text = raw.strip()
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    return Path(os.path.expandvars(text))


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_toml_dict(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_str(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _safe_int(value: object) -> int:
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def extract_launch_argv(command: str) -> list[str]:
    """Extract executable and trailing args from an `AIPANE_*_LAUNCH_CMD` string.

    Skips leading `env` invocations, their options, and `KEY=VALUE` assignments.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        if tok == "env" or Path(tok).name == "env":
            idx += 1
            while idx < n:
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if _ENV_ASSIGN_RE.match(sub):
                    idx += 1
                    continue
                if sub in _ENV_VALUE_OPTS:
                    idx += 2
                    continue
                if sub.startswith("-") and sub != "-":
                    idx += 1
                    continue
                break
            continue
        break
    return tokens[idx:]


def resolve_executable(token: str, env: Mapping[str, str]) -> Path | None:
    if not token:
        return None
    home = _home_dir(env)
    expanded = _expand_home(token, home)
    if "/" in token:
        return expanded if expanded.is_file() and os.access(expanded, os.X_OK) else None
    found = shutil.which(token, path=env.get("PATH"))
    return Path(found) if found else None


def _uses_claude_window(argv: Sequence[str], executable: Path) -> bool:
    if not argv:
        return False
    first_name = Path(argv[0]).name
    if first_name in ("claude-window", "model-launch.py"):
        return True
    try:
        resolved = executable.resolve()
    except OSError:
        return False
    return resolved.name == "model-launch.py" and resolved.parent.name == "claude"


def _namespace_hint(text: str) -> str:
    low = text.strip().lower()
    for prefix, ns in _BRAND_PREFIX_TO_NAMESPACE:
        if low.startswith(prefix):
            return ns
    return ""


def _strip_known_prefixes(raw: str) -> tuple[str, str]:
    """Strip known router/proxy and provider prefixes; return `(rest, last_brand_ns)`."""
    text = raw.strip()
    brand_ns = ""
    changed = True
    while changed:
        changed = False
        low = text.lower()
        for prefix in _ALL_PREFIXES:
            if low.startswith(prefix):
                hint = _namespace_hint(prefix)
                if hint:
                    brand_ns = hint
                text = text[len(prefix):].strip()
                changed = True
                break
        if changed:
            continue
        bm = agent_tones._BEDROCK_PREFIX_RE.match(text)  # type: ignore[attr-defined]
        if bm:
            hint = _namespace_hint(bm.group(1))
            if hint:
                brand_ns = hint
            text = text[bm.end():].strip()
            changed = True
    return text.strip(), brand_ns


def _has_brand_prefix(norm: str) -> bool:
    return bool(
        re.match(
            r"^(?:claude|gpt|codex|o[134](?:-|\.)|gemini|grok|kimi|moonshot|"
            r"deepseek|minimax|qwen|qwq|glm|mimo|llama|mistral|composer|orchestrator)(?:$|[-\d.:])",
            norm,
        )
    )


def canonicalize_model_id(
    raw_id: str,
    *,
    provider: str = "",
    strip_max_effort: bool = False,
) -> str:
    """Compute a deterministic cross-harness canonical model identifier.

    Preserves `:tag` (e.g. `mimo-v2.6:9b`), context suffixes (e.g. `-256k`),
    and variant tags (e.g. `-dealignai`). Does not merge distinct names whose
    equivalence is uncertain (e.g. `deepseek-v4-flash` vs `deepseek-flash`).
    """
    text = _clean_str(raw_id)
    if not text:
        return ""
    text = text.split("·", 1)[0].strip()
    text = re.sub(r"\s*\([^)]*\)\s*", " ", text).strip()
    text = re.sub(r"\s*\[[^\]]*\]\s*", " ", text).strip()
    if not text:
        return ""

    stripped, ns_from_prefix = _strip_known_prefixes(text)
    if not stripped:
        stripped = text
    norm = re.sub(r"[\s_]+", "-", stripped.lower()).strip("-")
    if not norm:
        return ""

    while True:
        updated = _DATE_SUFFIX_RE.sub("", norm)
        updated = _SAFE_EFFORT_SUFFIX_RE.sub("", updated)
        if strip_max_effort:
            updated = _MAX_EFFORT_SUFFIX_RE.sub("", updated)
        if updated == norm or not updated:
            break
        norm = updated

    # Normalize single-digit version hyphens (e.g. 5-5 -> 5.5) without touching 4-35b or k3-256k.
    while True:
        updated = _VERSION_DASH_RE.sub(r"\1.\2", norm)
        if updated == norm:
            break
        norm = updated

    ns = ns_from_prefix or _namespace_hint(provider)
    if ns and not _has_brand_prefix(norm):
        if ns == "kimi" and re.match(r"^k\d", norm):
            norm = f"kimi-{norm}"
        elif ns == "deepseek" and re.match(r"^(?:v\d|r\d|flash|chat|reasoner|coder)", norm):
            norm = f"deepseek-{norm}"
        elif ns == "minimax" and re.match(r"^m\d", norm):
            norm = f"minimax-{norm}"
        elif ns == "grok" and re.match(r"^\d", norm):
            norm = f"grok-{norm}"

    return norm


def _route_label_from_model_prefix(model_id: str) -> tuple[str, bool]:
    """Return `(label, is_default_route)` inferred from a leading provider slash prefix."""
    if "/" not in model_id:
        return "", True
    head = model_id.split("/", 1)[0].strip().lower()
    if head == "aiproxy":
        rest = model_id.split("/", 1)[1]
        if "/" in rest:
            return _route_label_from_model_prefix(rest)
        return "", True
    label = _ROUTE_PREFIX_LABELS.get(head, head)
    is_default = head not in {"openrouter", "gcp", "vertex", "bedrock", "minimax", "ollama", "colab"}
    return label, is_default


_TRAILING_EFFORT_WORD_RE = re.compile(
    r"\s+(?:low|medium|med|high|xhigh|max|ultra|minimal)$", re.IGNORECASE
)


def _clean_display_label(raw_label: str, *, strip_trailing_effort: bool = False) -> str:
    text = _clean_str(raw_label)
    if not text:
        return ""
    text = text.split("·", 1)[0].strip()
    text = re.sub(r"\s*\[[^\]]*\]\s*", " ", text).strip()
    text = re.sub(r"\s*\((?:low|medium|high|xhigh|max|ultra|minimal)\)\s*$", "", text, flags=re.I).strip()
    text = re.sub(r"\s+via\s+\S.*$", "", text, flags=re.I).strip()
    if strip_trailing_effort:
        text = _TRAILING_EFFORT_WORD_RE.sub("", text).strip()
    return text


def _choose_group_display_name(canonical_id: str, candidates: Sequence[ModelCandidate]) -> str:
    def _score(cand: ModelCandidate) -> tuple[int, int, int, int, str]:
        is_alias = not cand.is_default_route
        label = _clean_display_label(cand.display_name, strip_trailing_effort=is_alias)
        if not label:
            return (9, 9, 0, 999, canonical_id)
        has_upper = 0 if any(ch.isupper() for ch in label) else 1
        has_space = 0 if " " in label else 1
        is_raw = 1 if label.lower() == cand.model_id.lower() or "/" in label else 0
        too_short = 1 if len(label) < 4 else 0
        return (0 if cand.is_default_route else 1, is_raw + too_short, has_upper + has_space, len(label), label)

    best = min(candidates, key=_score)
    label = _clean_display_label(best.display_name, strip_trailing_effort=not best.is_default_route)
    return label or canonical_id


def _load_claude(
    env: Mapping[str, str],
    home: Path,
    argv: Sequence[str],
    executable: Path,
    *,
    include_hidden: bool,
    refresh: bool,
) -> tuple[list[ModelCandidate], list[str]]:
    del include_hidden
    cfg_raw = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    cfg_dir = _expand_home(cfg_raw, home) if cfg_raw else home / ".claude"
    settings = _read_json_dict(cfg_dir / "settings.json")
    routing = _read_json_dict(cfg_dir / "model-routing.json")
    settings_model = _clean_str(settings.get("model"))
    settings_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    env_effort = _clean_str(
        env.get("CLAUDE_CODE_EFFORT_LEVEL") or settings_env.get("CLAUDE_CODE_EFFORT_LEVEL")
    )
    top_effort = _clean_str(settings.get("effortLevel"))
    model_settings = settings.get("modelSettings") if isinstance(settings.get("modelSettings"), dict) else {}

    picker = settings.get("modelPicker") if isinstance(settings.get("modelPicker"), dict) else {}
    raw_options = picker.get("options") if isinstance(picker.get("options"), list) else []
    raw_routes = routing.get("models") if isinstance(routing.get("models"), dict) else {}

    uses_window = _uses_claude_window(argv, executable)
    candidates: list[ModelCandidate] = []
    warnings: list[str] = []

    if uses_window and raw_options and raw_routes:
        routes_map: dict[str, Any] = dict(raw_routes)
        if refresh and routing.get("effort_catalog") == "cliproxyapi":
            try:
                routes_map = cliproxy_efforts.picker_routes(routing, settings, {})
            except Exception as exc:
                warnings.append(f"Claude 档位目录刷新失败: {exc}")
        seen: set[str] = set()
        for opt in raw_options:
            if not isinstance(opt, dict):
                continue
            model_id = _clean_str(opt.get("model") or opt.get("value") or opt.get("id"))
            if not model_id or model_id in seen or model_id not in routes_map:
                continue
            route_entry = routes_map.get(model_id)
            if not isinstance(route_entry, dict):
                continue
            seen.add(model_id)
            provider = _clean_str(route_entry.get("provider"))
            prefix_label, prefix_default = _route_label_from_model_prefix(model_id)
            route_label = _ROUTE_PREFIX_LABELS.get(provider.lower(), provider) if provider else prefix_label
            is_default_route = prefix_default and provider.lower() not in {"ollama", "colab", "vertex"}
            billing = _clean_str(route_entry.get("billing_source"))
            ctx = _safe_int(route_entry.get("context_tokens"))
            ms = model_settings.get(model_id) if isinstance(model_settings.get(model_id), dict) else {}
            def_effort = (
                env_effort
                or _clean_str(route_entry.get("default_effort"))
                or _clean_str(ms.get("effortLevel"))
                or top_effort
            )
            raw_levels = route_entry.get("effort_levels")
            efforts = tuple(
                _clean_str(x) for x in raw_levels if isinstance(x, str) and _clean_str(x)
            ) if isinstance(raw_levels, list) else ()
            label = _clean_str(opt.get("label") or route_entry.get("label") or model_id)
            canon = canonicalize_model_id(model_id, provider=provider)
            if not canon:
                continue
            candidates.append(
                ModelCandidate(
                    key=f"c:{provider}:{model_id}",
                    tool="c",
                    tool_name=TOOL_NAMES["c"],
                    harness=TOOL_HARNESS["c"],
                    model_id=model_id,
                    canonical_id=canon,
                    display_name=label,
                    provider=provider,
                    route=provider,
                    route_label=route_label or "默认",
                    billing_source=billing,
                    default_effort=def_effort,
                    supported_efforts=efforts,
                    context_window=ctx,
                    is_default_route=is_default_route,
                    is_tool_default=(model_id == settings_model),
                    launch_args=("--model", model_id),
                )
            )
        return candidates, warnings

    # Generic fallback when claude-window / model-routing.json is not configured.
    fallback_items: list[tuple[str, str]] = []
    seen_fb: set[str] = set()

    def _add_fb(mid: str, label: str = "") -> None:
        cleaned = _clean_str(mid)
        if cleaned and cleaned not in seen_fb:
            seen_fb.add(cleaned)
            fallback_items.append((cleaned, _clean_str(label) or cleaned))

    for opt in raw_options:
        if isinstance(opt, dict):
            _add_fb(
                _clean_str(opt.get("model") or opt.get("value") or opt.get("id")),
                _clean_str(opt.get("label")),
            )
    if not fallback_items and isinstance(settings.get("availableModels"), list):
        for item in settings["availableModels"]:
            if isinstance(item, str):
                _add_fb(item)
    if settings_model:
        _add_fb(settings_model)
    if not fallback_items:
        for alias, env_key in _ENV_CLAUDE_FALLBACK_ALIASES:
            mapped = _clean_str(env.get(env_key) or settings_env.get(env_key))
            _add_fb(mapped or alias, alias.capitalize() if not mapped else mapped)

    for model_id, label in fallback_items:
        canon = canonicalize_model_id(model_id)
        if not canon:
            continue
        prefix_label, prefix_default = _route_label_from_model_prefix(model_id)
        ms = model_settings.get(model_id) if isinstance(model_settings.get(model_id), dict) else {}
        def_effort = env_effort or _clean_str(ms.get("effortLevel")) or top_effort
        candidates.append(
            ModelCandidate(
                key=f"c::{model_id}",
                tool="c",
                tool_name=TOOL_NAMES["c"],
                harness=TOOL_HARNESS["c"],
                model_id=model_id,
                canonical_id=canon,
                display_name=label,
                route_label=prefix_label or "默认",
                default_effort=def_effort,
                is_default_route=prefix_default,
                is_tool_default=(model_id == settings_model),
                launch_args=("--model", model_id),
            )
        )
    return candidates, warnings


def _load_pi(
    env: Mapping[str, str],
    home: Path,
    *,
    include_hidden: bool,
) -> tuple[list[ModelCandidate], list[str]]:
    env_dict = dict(env)
    env_dict.setdefault("HOME", str(home))
    agent_dir = pi_launch.resolve_agent_dir([], env_dict)
    catalog = pi_launch.load_pi_catalog(agent_dir, environment=env_dict)
    def_prov = _clean_str(catalog.settings.get("defaultProvider"))
    def_model = _clean_str(catalog.settings.get("defaultModel"))
    default_key = f"{def_prov}/{def_model}" if def_prov and def_model else def_model

    candidates: list[ModelCandidate] = []
    seen: set[str] = set()

    def _emit(
        provider: str,
        provider_label: str,
        model_id: str,
        display_name: str,
        billing: str,
        ctx: int,
        def_thinking: str,
        levels: tuple[str, ...],
        *,
        hidden: bool,
    ) -> None:
        if pi_launch.is_forbidden_model(provider, model_id):
            return
        full_key = f"{provider}/{model_id}"
        if full_key in seen:
            return
        seen.add(full_key)
        canon = canonicalize_model_id(model_id, provider=provider)
        if not canon:
            return
        sub_label, sub_default = _route_label_from_model_prefix(model_id)
        route_label = f"{provider_label} · {sub_label}" if sub_label and sub_label.lower() != provider_label.lower() else provider_label
        is_default_route = sub_default and provider.lower() not in {"ollama", "colab"}
        candidates.append(
            ModelCandidate(
                key=f"p:{provider}:{model_id}",
                tool="p",
                tool_name=TOOL_NAMES["p"],
                harness=TOOL_HARNESS["p"],
                model_id=model_id,
                canonical_id=canon,
                display_name=display_name or model_id,
                provider=provider,
                route=provider,
                route_label=route_label or "默认",
                billing_source=billing,
                default_effort=def_thinking,
                supported_efforts=levels,
                context_window=ctx,
                hidden=hidden,
                is_default_route=is_default_route,
                is_tool_default=(full_key == default_key),
                launch_args=("--provider", provider, "--model", model_id),
                search_extra=f"{provider} {full_key}",
            )
        )

    for entry in catalog.models:
        _emit(
            entry.provider,
            entry.provider_label,
            entry.model_id,
            entry.display_name,
            entry.billing_source,
            entry.context_window,
            entry.default_thinking,
            entry.thinking_levels,
            hidden=False,
        )

    if include_hidden:
        models_data = _read_json_dict(agent_dir / "models.json")
        raw_providers = models_data.get("providers") if isinstance(models_data.get("providers"), dict) else {}
        billing_map = pi_launch.load_billing_metadata(env_dict)
        for prov_name, prov_cfg in raw_providers.items():
            if not isinstance(prov_name, str) or not isinstance(prov_cfg, dict):
                continue
            prov_label = _clean_str(prov_cfg.get("name")) or prov_name
            entries = prov_cfg.get("models") if isinstance(prov_cfg.get("models"), list) else []
            for item in entries:
                if not isinstance(item, dict):
                    continue
                mid = _clean_str(item.get("id"))
                if not mid:
                    continue
                key = f"{prov_name}/{mid}"
                if key in seen:
                    continue
                _emit(
                    prov_name,
                    prov_label,
                    mid,
                    _clean_str(item.get("name")) or mid,
                    billing_map.get(key) or billing_map.get(mid) or prov_label,
                    _safe_int(item.get("contextWindow")),
                    "",
                    (),
                    hidden=True,
                )

    return candidates, []


def _load_agy(
    env: Mapping[str, str],
    home: Path,
    argv: Sequence[str],
    executable: Path,
    *,
    refresh: bool,
) -> tuple[list[ModelCandidate], list[str]]:
    env_dict = dict(env)
    env_dict.setdefault("HOME", str(home))
    uses_launcher = agy_sessions.uses_agy_launcher(list(argv))
    all_routes = agy_launch.load_routes(env_dict)
    if uses_launcher:
        ordered_route_names = ["plan"] + [r for r in all_routes if r != "plan"]
        routes = {name: all_routes[name] for name in ordered_route_names if name in all_routes}
    else:
        plan_cfg = all_routes.get("plan") or agy_launch.RouteConfig(name="plan", label="订阅")
        routes = {"plan": plan_cfg}

    picker_state = agy_launch.load_picker_state(env_dict)
    effort_by_family = (
        picker_state.get("effort_by_family")
        if isinstance(picker_state.get("effort_by_family"), dict)
        else {}
    )
    last_by_route = (
        picker_state.get("last_model_by_route")
        if isinstance(picker_state.get("last_model_by_route"), dict)
        else {}
    )
    agy_settings = agy_launch.read_agy_settings(env_dict)
    settings_model = _clean_str(agy_settings.get("model"))

    native_bin: Path | None = None
    if refresh:
        try:
            native_bin = agy_launch.native_agy_binary(env_dict) if uses_launcher else executable
        except Exception:
            native_bin = None

    candidates: list[ModelCandidate] = []
    warnings: list[str] = []
    seen_keys: set[str] = set()

    for route_name, route_cfg in routes.items():
        catalog: agy_catalog.Catalog | None = None
        if refresh and native_bin is not None:
            try:
                route_env, extra_args = agy_launch.build_route_environment(route_cfg, env_dict)
                catalog = agy_catalog.fetch_live_catalog(
                    native_bin,
                    route=route_name,
                    extra_args=extra_args,
                    env=route_env,
                    environment_for_cache=env_dict,
                    timeout=12.0,
                )
            except Exception as exc:
                warnings.append(f"Antigravity ({route_name}) 刷新失败: {exc}")
        if catalog is None:
            catalog = agy_catalog.load_cached_catalog(route_name, environment=env_dict)
        if catalog is None:
            remembered_slug = _clean_str(last_by_route.get(route_name))
            catalog = agy_catalog.fallback_catalog(
                route_name,
                settings_model=settings_model if route_name == "plan" else "",
                remembered_slug=remembered_slug,
            )

        for family in catalog.families:
            if not family.has_effort_axis and len(family.variants) > 1:
                variant_entries = [(v, v.display_name, False, ()) for v in family.variants]
            else:
                remembered_eff = _clean_str(effort_by_family.get(f"{route_name}:{family.name}"))
                chosen = catalog.resolve_family_and_effort(family.name, remembered_eff or None)
                if chosen is None:
                    chosen = family.variants[0]
                efforts = tuple(
                    v.effort or v.variant_label for v in family.variants if (v.effort or v.variant_label)
                ) if family.has_effort_axis else ()
                variant_entries = [(chosen, family.name, family.has_effort_axis, efforts)]

            for chosen, disp_name, has_axis, efforts in variant_entries:
                canon = canonicalize_model_id(
                    disp_name if has_axis else chosen.slug,
                    strip_max_effort=has_axis,
                )
                if not canon:
                    continue
                cand_key = f"a:{route_name}:{canon}"
                if cand_key in seen_keys:
                    continue
                seen_keys.add(cand_key)
                launch_args: tuple[str, ...]
                if uses_launcher and route_name != "plan":
                    launch_args = (f"--route={route_name}", "--model", chosen.slug)
                else:
                    launch_args = ("--model", chosen.slug)
                is_default = route_name == "plan" and bool(settings_model) and (
                    chosen.slug.casefold() == settings_model.casefold()
                    or chosen.display_name.casefold() == settings_model.casefold()
                    or disp_name.casefold() == _clean_display_label(settings_model).casefold()
                )
                all_slugs = " ".join(v.slug for v in family.variants) if has_axis else chosen.slug
                candidates.append(
                    ModelCandidate(
                        key=cand_key,
                        tool="a",
                        tool_name=TOOL_NAMES["a"],
                        harness=TOOL_HARNESS["a"],
                        model_id=chosen.slug,
                        canonical_id=canon,
                        display_name=disp_name,
                        provider=route_name,
                        route=route_name,
                        route_label=route_cfg.label or route_name,
                        billing_source=route_cfg.label or route_name,
                        default_effort=chosen.effort or (chosen.variant_label if has_axis else ""),
                        supported_efforts=efforts,
                        is_default_route=(route_name == "plan"),
                        is_tool_default=is_default,
                        launch_args=launch_args,
                        search_extra=f"{route_name} {all_slugs}",
                    )
                )

    return candidates, warnings


def codex_routes(
    env: Mapping[str, str], home: Path,
) -> dict[str, tuple[str, tuple[str, ...], dict]]:
    """Resolve v2 profile files, legacy profiles, and standalone providers.

    A provider name alone makes manual routing possible, but does not establish
    that it serves every model cached for the default OpenAI account.
    """
    root = _expand_home(env.get("CODEX_HOME") or "~/.codex", home)
    cfg = _read_toml_dict(root / "config.toml")
    providers = cfg.get("model_providers") or {}
    profiles = dict(cfg.get("profiles") or {})
    for path in sorted(root.glob("*.config.toml")):
        profiles[path.name.removesuffix(".config.toml")] = _read_toml_dict(path)
    routes: dict[str, tuple[str, tuple[str, ...], dict]] = {}
    for provider, data in providers.items():
        if model_config.safe_id(provider) and isinstance(data, dict):
            routes[provider] = (provider, ("-c", f"model_provider={json.dumps(provider)}"), data)
    try:
        overrides = model_config.read_registry(env, home).get("codex_profiles", {})
    except (OSError, ValueError):
        overrides = {}
    if not isinstance(overrides, dict):
        overrides = {}
    for name, data in profiles.items():
        if not isinstance(data, dict) or not model_config.safe_id(name) or "/" in name:
            continue
        provider = _clean_str(data.get("model_provider"))
        if not model_config.safe_id(provider):
            continue
        if provider not in providers and provider not in (data.get("model_providers") or {}) and provider != "openai":
            continue
        args = ("--profile", name)
        override = overrides.get(name) or {}
        if not isinstance(override, dict) or override.get("provider", provider) != provider:
            override = {}
        if model_config.safe_id(override.get("model")):
            data = {**data, "model": override["model"]}
        if model_config.safe_id(effort := override.get("effort")):
            data = {**data, "model_reasoning_effort": effort}
            args += ("-c", f"model_reasoning_effort={json.dumps(effort)}")
        routes[name] = (provider, args, data)
    return routes


def _load_codex(
    env: Mapping[str, str],
    home: Path,
    *,
    include_hidden: bool,
) -> tuple[list[ModelCandidate], list[str]]:
    cfg_raw = (env.get("CODEX_HOME") or "").strip()
    cfg_dir = _expand_home(cfg_raw, home) if cfg_raw else home / ".codex"
    cfg = _read_toml_dict(cfg_dir / "config.toml")
    default_model = _clean_str(cfg.get("model"))
    default_effort = _clean_str(cfg.get("model_reasoning_effort"))

    cache = _read_json_dict(cfg_dir / "models_cache.json")
    raw_models = cache.get("models") if isinstance(cache.get("models"), list) else []
    candidates: list[ModelCandidate] = []
    seen: set[str] = set()

    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        slug = _clean_str(entry.get("slug") or entry.get("id"))
        if not slug or slug in seen:
            continue
        is_hidden = (
            str(entry.get("visibility") or "").strip().lower() == "hide"
            or entry.get("hidden") is True
        )
        if is_hidden and not include_hidden:
            continue
        seen.add(slug)
        canon = canonicalize_model_id(slug)
        if not canon:
            continue
        raw_levels = entry.get("supported_reasoning_levels")
        efforts: list[str] = []
        if isinstance(raw_levels, list):
            for lvl in raw_levels:
                if isinstance(lvl, dict) and _clean_str(lvl.get("effort")):
                    efforts.append(_clean_str(lvl.get("effort")))
                elif isinstance(lvl, str) and _clean_str(lvl):
                    efforts.append(_clean_str(lvl))
        eff = default_effort or _clean_str(entry.get("default_reasoning_level"))
        if efforts and eff and eff not in efforts:
            eff = _clean_str(entry.get("default_reasoning_level")) or eff
        candidates.append(
            ModelCandidate(
                key=f"x::{slug}",
                tool="x",
                tool_name=TOOL_NAMES["x"],
                harness=TOOL_HARNESS["x"],
                model_id=slug,
                canonical_id=canon,
                display_name=_clean_str(entry.get("display_name")) or slug,
                route_label="默认",
                default_effort=eff,
                supported_efforts=tuple(efforts),
                context_window=_safe_int(entry.get("context_window")),
                hidden=is_hidden,
                is_default_route=True,
                is_tool_default=(slug == default_model),
                launch_args=("--model", slug),
            )
        )

    if default_model and default_model not in seen:
        canon = canonicalize_model_id(default_model)
        if canon:
            candidates.insert(
                0,
                ModelCandidate(
                    key=f"x::{default_model}",
                    tool="x",
                    tool_name=TOOL_NAMES["x"],
                    harness=TOOL_HARNESS["x"],
                    model_id=default_model,
                    canonical_id=canon,
                    display_name=default_model,
                    route_label="默认",
                    default_effort=default_effort,
                    is_default_route=True,
                    is_tool_default=True,
                    launch_args=("--model", default_model),
                ),
            )

    for route, (provider, args, data) in codex_routes(env, home).items():
        primary = _clean_str(data.get("model"))
        entries: dict[str, dict] = {primary: {}} if primary else {}
        local_catalog = _clean_str(data.get("model_catalog_json"))
        if local_catalog:
            path = _expand_home(local_catalog, home)
            entries_raw = _read_json_dict(path if path.is_absolute() else cfg_dir / path).get("models")
            for entry in entries_raw if isinstance(entries_raw, list) else []:
                if isinstance(entry, dict):
                    entries[_clean_str(entry.get("slug") or entry.get("id"))] = entry
        for mid, item in entries.items():
            hidden = item.get("visibility") == "hide" or item.get("hidden") is True
            if not model_config.safe_id(mid) or (hidden and not include_hidden):
                continue
            candidates.append(ModelCandidate(
                key=f"x:{route}:{mid}", tool="x", tool_name=TOOL_NAMES["x"],
                harness=TOOL_HARNESS["x"], model_id=mid,
                canonical_id=canonicalize_model_id(mid, provider=provider),
                display_name=_clean_str(item.get("display_name")) or mid,
                route=route, route_label=route, provider=provider,
                context_window=_safe_int(item.get("context_window") or data.get("model_context_window")),
                default_effort=_clean_str(data.get("model_reasoning_effort") or item.get("default_reasoning_level")),
                launch_args=(*args, "--model", mid), is_default_route=False,
                hidden=hidden, search_extra=f"{provider} {route} {mid}",
            ))
    return candidates, []


def _parse_grok_models_stdout(stdout: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "-", "=")):
            continue
        token = line.split("\t", 1)[0].split(None, 1)[0].strip()
        if not token or token.lower() in {"id", "model", "models", "available"}:
            continue
        if token.startswith("error:") or " " in token:
            continue
        if token not in seen:
            seen.add(token)
            found.append(token)
    return found


def _load_grok(
    env: Mapping[str, str],
    home: Path,
    executable: Path,
    *,
    include_hidden: bool,
    refresh: bool,
) -> tuple[list[ModelCandidate], list[str]]:
    cfg_raw = (env.get("GROK_HOME") or "").strip()
    cfg_dir = _expand_home(cfg_raw, home) if cfg_raw else home / ".grok"
    cfg = _read_toml_dict(cfg_dir / "config.toml")
    models_sec = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    default_model = _clean_str(models_sec.get("default"))
    default_effort = _clean_str(models_sec.get("default_reasoning_effort"))

    warnings: list[str] = []
    live_ids: list[str] = []
    if refresh:
        try:
            proc = subprocess.run(
                [str(executable), "models"],
                capture_output=True,
                text=True,
                timeout=8.0,
                env=dict(env),
                check=False,
            )
            if proc.returncode == 0:
                live_ids = _parse_grok_models_stdout(proc.stdout)
            else:
                warnings.append(f"Grok models 刷新失败（exit {proc.returncode}）")
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"Grok models 刷新失败: {exc}")

    cache = _read_json_dict(cfg_dir / "models_cache.json")
    raw_cache = cache.get("models")
    candidates: list[ModelCandidate] = []
    seen_ids: set[str] = set()

    def _emit_official(mid: str, info: Mapping[str, Any]) -> None:
        cleaned = _clean_str(mid)
        if not cleaned or cleaned in seen_ids:
            return
        is_hidden = info.get("hidden") is True
        if is_hidden and not include_hidden:
            return
        seen_ids.add(cleaned)
        canon = canonicalize_model_id(cleaned, provider="xai")
        if not canon:
            return
        raw_effs = info.get("reasoning_efforts")
        efforts: list[str] = []
        if isinstance(raw_effs, list):
            for item in raw_effs:
                if isinstance(item, dict):
                    val = _clean_str(item.get("value") or item.get("id"))
                    if val:
                        efforts.append(val)
                elif isinstance(item, str) and _clean_str(item):
                    efforts.append(_clean_str(item))
        eff = default_effort or _clean_str(info.get("reasoning_effort"))
        candidates.append(
            ModelCandidate(
                key=f"g::{cleaned}",
                tool="g",
                tool_name=TOOL_NAMES["g"],
                harness=TOOL_HARNESS["g"],
                model_id=cleaned,
                canonical_id=canon,
                display_name=_clean_str(info.get("name")) or cleaned,
                route_label="默认",
                default_effort=eff,
                supported_efforts=tuple(efforts),
                context_window=_safe_int(info.get("context_window")),
                hidden=is_hidden,
                is_default_route=True,
                is_tool_default=(cleaned == default_model),
                launch_args=("--model", cleaned),
            )
        )

    if isinstance(raw_cache, dict):
        for key, val in raw_cache.items():
            if not isinstance(key, str):
                continue
            info = val.get("info") if isinstance(val, dict) and isinstance(val.get("info"), dict) else (val if isinstance(val, dict) else {})
            _emit_official(_clean_str(info.get("id")) or key, info)
    elif isinstance(raw_cache, list):
        for item in raw_cache:
            if isinstance(item, dict):
                info = item.get("info") if isinstance(item.get("info"), dict) else item
                _emit_official(_clean_str(info.get("id") or info.get("name") or info.get("model")), info)
            elif isinstance(item, str):
                _emit_official(item, {})

    for mid in live_ids:
        _emit_official(mid, {})

    # Custom `[model.<alias>]` definitions from config.toml.
    raw_aliases = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    for alias, entry in raw_aliases.items():
        if not isinstance(alias, str) or not isinstance(entry, dict):
            continue
        cleaned_alias = _clean_str(alias)
        if not cleaned_alias or cleaned_alias in seen_ids:
            continue
        seen_ids.add(cleaned_alias)
        underlying = _clean_str(entry.get("model")) or cleaned_alias
        strip_max = cleaned_alias.lower().startswith("router-") or underlying.lower().endswith("(max)")
        canon = canonicalize_model_id(underlying, strip_max_effort=strip_max)
        if not canon:
            continue
        disp = _clean_str(entry.get("name")) or cleaned_alias
        paren_eff = re.search(r"\((low|medium|med|high|xhigh|max|ultra|minimal)\)\s*$", underlying, re.I)
        alias_effort = paren_eff.group(1).lower() if paren_eff else (
            _clean_str(entry.get("reasoning_effort")) or default_effort
        )
        candidates.append(
            ModelCandidate(
                key=f"g:alias:{cleaned_alias}",
                tool="g",
                tool_name=TOOL_NAMES["g"],
                harness=TOOL_HARNESS["g"],
                model_id=cleaned_alias,
                canonical_id=canon,
                display_name=disp,
                route="alias",
                route_label=cleaned_alias,
                billing_source=_clean_str(entry.get("name")),
                default_effort=alias_effort,
                context_window=_safe_int(entry.get("context_window")),
                is_default_route=False,
                is_tool_default=(cleaned_alias == default_model),
                launch_args=("--model", cleaned_alias),
                search_extra=f"{cleaned_alias} {underlying}",
            )
        )

    if default_model and default_model not in seen_ids:
        canon = canonicalize_model_id(default_model, provider="xai")
        if canon:
            candidates.insert(
                0,
                ModelCandidate(
                    key=f"g::{default_model}",
                    tool="g",
                    tool_name=TOOL_NAMES["g"],
                    harness=TOOL_HARNESS["g"],
                    model_id=default_model,
                    canonical_id=canon,
                    display_name=default_model,
                    route_label="默认",
                    default_effort=default_effort,
                    is_default_route=True,
                    is_tool_default=True,
                    launch_args=("--model", default_model),
                ),
            )

    return candidates, warnings


def _load_kimi(
    env: Mapping[str, str],
    home: Path,
) -> tuple[list[ModelCandidate], list[str]]:
    cfg_raw = (env.get("KIMI_HOME") or "").strip()
    if cfg_raw:
        cfg_path = _expand_home(cfg_raw, home) / "config.toml"
    else:
        primary = home / ".kimi-code" / "config.toml"
        cfg_path = primary if primary.is_file() else home / ".kimi" / "config.toml"
    cfg = _read_toml_dict(cfg_path)
    default_model = _clean_str(cfg.get("default_model"))
    thinking = cfg.get("thinking") if isinstance(cfg.get("thinking"), dict) else {}
    default_effort = "" if thinking.get("enabled") is False else _clean_str(thinking.get("effort"))

    raw_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    candidates: list[ModelCandidate] = []
    seen: set[str] = set()

    for alias_key, entry in raw_models.items():
        if not isinstance(alias_key, str) or not isinstance(entry, dict):
            continue
        alias = _clean_str(alias_key)
        if not alias or alias in seen:
            continue
        seen.add(alias)
        provider = _clean_str(entry.get("provider"))
        underlying = _clean_str(entry.get("model")) or alias
        canon = canonicalize_model_id(underlying, provider=provider)
        if not canon:
            continue
        route_label = provider.removeprefix("managed:") if provider else "默认"
        is_default_route = provider.startswith("managed:") or provider == "kimi-code"
        candidates.append(
            ModelCandidate(
                key=f"k:{provider}:{alias}",
                tool="k",
                tool_name=TOOL_NAMES["k"],
                harness=TOOL_HARNESS["k"],
                model_id=alias,
                canonical_id=canon,
                display_name=canon if "/" in alias else alias,
                provider=provider,
                route=provider,
                route_label=route_label,
                default_effort=default_effort,
                context_window=_safe_int(entry.get("max_context_size")),
                is_default_route=is_default_route,
                is_tool_default=(alias == default_model),
                launch_args=("--model", alias),
                search_extra=f"{alias} {underlying} {provider}",
            )
        )

    if default_model and default_model not in seen:
        canon = canonicalize_model_id(default_model, provider="kimi")
        if canon:
            candidates.insert(
                0,
                ModelCandidate(
                    key=f"k::{default_model}",
                    tool="k",
                    tool_name=TOOL_NAMES["k"],
                    harness=TOOL_HARNESS["k"],
                    model_id=default_model,
                    canonical_id=canon,
                    display_name=canon,
                    route_label="默认",
                    default_effort=default_effort,
                    is_default_route=True,
                    is_tool_default=True,
                    launch_args=("--model", default_model),
                ),
            )

    return candidates, []


def _strip_yaml_scalar(raw: str) -> str:
    text = raw.strip()
    if not text or text.startswith("#"):
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return _clean_str(text[1:-1])
    if " #" in text:
        text = text.split(" #", 1)[0].rstrip()
    return _clean_str(text)


def _resolve_mcode_config_path(env: Mapping[str, str], home: Path) -> Path:
    return model_config.mcode_path(env, home)


def _load_mcode(
    env: Mapping[str, str],
    home: Path,
    *,
    include_hidden: bool = False,
) -> tuple[list[ModelCandidate], list[str]]:
    """Keep full MCode model keys, including the namespace and any nested slashes."""
    path = _resolve_mcode_config_path(env, home)
    try:
        cfg = model_config.mcode_config(path.read_text(encoding="utf-8"), path)
    except FileNotFoundError:
        return [], []
    except ImportError:
        items, _ = _load_mcode_legacy(env, home)
        return items, ["未安装 PyYAML，MiniMax Code 仅扫描基础目录"]
    default = _clean_str(cfg.get("defaultModel"))
    prefs = cfg.get("defaultModelThinking")
    default_effort = _clean_str(prefs.get("effort")) if isinstance(prefs, dict) else ""
    default_ctx = _safe_int(cfg.get("defaultModelContextWindow"))
    management = cfg.get("contextManagement")
    trigger = management.get("compactionTriggerAt") if isinstance(management, dict) else None
    if not (type(trigger) is int and trigger > 0 or type(trigger) is float and 0 < trigger <= 1):
        trigger = None
    candidates: list[ModelCandidate] = []
    seen: set[str] = set()
    for section, prefix in (("provider", ""), ("custom_provider", "custom_provider:")):
        providers = cfg.get(section) or {}
        for name, prov in providers.items():
            if not isinstance(prov, dict) or not model_config.safe_id(name):
                continue
            provider = prefix + name
            models = prov.get("models") or {}
            if not isinstance(models, dict):
                continue
            order = prov.get("model_order")
            ids = list(order) if isinstance(order, list) else []
            for mid in [*ids, *models]:
                if not model_config.safe_id(mid) or mid not in models:
                    continue
                info = models[mid] or {}
                if not isinstance(info, dict):
                    continue
                full_id = f"{provider}/{mid}"
                if full_id in seen:
                    continue
                seen.add(full_id)
                hidden = prov.get("enabled") is False or info.get("enabled") is False
                if hidden and not include_hidden:
                    continue
                thinking = info["thinking"] if isinstance(info.get("thinking"), dict) else {}
                raw_levels = thinking.get("effortOptions")
                efforts = tuple(dict.fromkeys(
                    x.strip() for x in raw_levels if isinstance(x, str) and x.strip()
                )) if isinstance(raw_levels, list) else ()
                eff = _clean_str(thinking.get("defaultEffort"))
                is_default = default == full_id or (not prefix and default == mid)
                limits = info["limit"] if isinstance(info.get("limit"), dict) else {}
                ctx = _safe_int(limits.get("context"))
                sizes = info.get("contextWindowOptions")
                windows = tuple(dict.fromkeys(
                    x for x in sizes if type(x) is int and x > 0
                )) if isinstance(sizes, list) else ()
                modalities = info.get("modalities")
                inputs = modalities.get("input") if isinstance(modalities, dict) else None
                capabilities = info.get("capabilities")
                if not isinstance(inputs, list) and isinstance(capabilities, dict):
                    if capabilities.get("support_image") is True:
                        inputs = ["text", "image"]
                    elif capabilities.get("support_image") is False:
                        inputs = ["text"]
                if is_default:
                    ctx = max(default_ctx, ctx)
                    eff = default_effort or eff
                label = _clean_str(prov.get("name")) or name
                if prefix:
                    sub_label, _ = _route_label_from_model_prefix(mid)
                    if sub_label:
                        label = f"{sub_label} · {label}"
                title = _clean_str(info.get("name"))
                candidates.append(ModelCandidate(
                    key=f"m:{provider}:{full_id}", tool="m", tool_name=TOOL_NAMES["m"],
                    harness=TOOL_HARNESS["m"], model_id=full_id,
                    canonical_id=canonicalize_model_id(mid, provider=name),
                    display_name=title if title and (prefix or len(title) >= len(mid)) else mid,
                    provider=provider, route=provider, route_label=label, hidden=hidden,
                    default_effort=eff if eff != "default" else "", supported_efforts=efforts,
                    context_window=ctx, is_default_route=not prefix, is_tool_default=is_default,
                    max_tokens=_safe_int(limits.get("output")), context_options=windows,
                    inputs=tuple(x for x in inputs if isinstance(x, str)) if isinstance(inputs, list) else (),
                    compaction_trigger=trigger,
                    launch_args=("--model", full_id), search_extra=f"{mid} {full_id} {label}",
                ))
    if model_config.safe_id(default) and default not in seen and not any(c.is_tool_default for c in candidates):
        candidates.insert(0, ModelCandidate(
            key=f"m::{default}", tool="m", tool_name=TOOL_NAMES["m"], harness=TOOL_HARNESS["m"],
            model_id=default, canonical_id=canonicalize_model_id(default),
            display_name=default.split("/", 1)[-1], route_label="默认", default_effort=default_effort,
            context_window=default_ctx, is_tool_default=True, launch_args=("--model", default),
        ))
    return candidates, []


def _load_mcode_legacy(
    env: Mapping[str, str],
    home: Path,
) -> tuple[list[ModelCandidate], list[str]]:
    """Stdlib-only read-only scan of MiniMax Code's `config.yaml` (never reads secrets)."""
    cfg_path = _resolve_mcode_config_path(env, home)
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], []

    default_model = ""
    default_effort = ""
    default_ctx = 0
    provider_names: dict[str, str] = {}
    ordered_by_provider: dict[str, list[str]] = {}
    models_by_provider: dict[str, dict[str, dict[str, Any]]] = {}

    top_section = ""
    provider_indent: int | None = None
    cur_provider = ""
    prov_sub = ""
    prov_sub_indent: int | None = None
    model_indent: int | None = None
    cur_model = ""
    model_sub = ""
    model_sub_indent: int | None = None
    in_effort_options = False
    effort_options_indent: int | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            top_section = ""
            provider_indent = None
            cur_provider = ""
            prov_sub = ""
            prov_sub_indent = None
            model_indent = None
            cur_model = ""
            model_sub = ""
            model_sub_indent = None
            in_effort_options = False
            effort_options_indent = None
            if ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            k = key.strip()
            v = _strip_yaml_scalar(val)
            if k == "defaultModel" and v:
                default_model = v
            elif k == "defaultModelContextWindow" and v:
                default_ctx = _safe_int(v)
            elif k in ("provider", "defaultModelThinking") and not v:
                top_section = k
            continue

        if top_section == "defaultModelThinking":
            if ":" in stripped:
                k, val = stripped.split(":", 1)
                if k.strip() == "effort":
                    default_effort = _strip_yaml_scalar(val)
            continue

        if top_section != "provider":
            continue

        if provider_indent is None:
            provider_indent = indent
        if indent == provider_indent and ":" in stripped and not stripped.startswith("-"):
            k, val = stripped.split(":", 1)
            cur_provider = _strip_yaml_scalar(k)
            prov_sub = ""
            prov_sub_indent = None
            model_indent = None
            cur_model = ""
            model_sub = ""
            model_sub_indent = None
            in_effort_options = False
            effort_options_indent = None
            if cur_provider and not _strip_yaml_scalar(val):
                models_by_provider.setdefault(cur_provider, {})
                ordered_by_provider.setdefault(cur_provider, [])
            continue
        if not cur_provider or indent < provider_indent:
            continue

        if prov_sub_indent is None or indent <= prov_sub_indent:
            if ":" in stripped and not stripped.startswith("-"):
                prov_sub_indent = indent
                k, val = stripped.split(":", 1)
                ks = k.strip()
                vs = _strip_yaml_scalar(val)
                model_indent = None
                cur_model = ""
                model_sub = ""
                model_sub_indent = None
                in_effort_options = False
                effort_options_indent = None
                if ks == "name" and vs:
                    provider_names[cur_provider] = vs
                    prov_sub = ""
                elif ks in ("models", "model_order") and not vs:
                    prov_sub = ks
                else:
                    prov_sub = ""
            continue

        if prov_sub == "model_order":
            if stripped.startswith("-"):
                item = _strip_yaml_scalar(stripped[1:])
                if item:
                    ordered_by_provider.setdefault(cur_provider, []).append(item)
            continue

        if prov_sub != "models":
            continue

        if model_indent is None:
            model_indent = indent
        if indent == model_indent and ":" in stripped and not stripped.startswith("-"):
            k, _ = stripped.split(":", 1)
            cur_model = _strip_yaml_scalar(k)
            model_sub = ""
            model_sub_indent = None
            in_effort_options = False
            effort_options_indent = None
            if cur_model:
                models_by_provider.setdefault(cur_provider, {}).setdefault(cur_model, {})
            continue
        if not cur_model or indent < model_indent:
            continue

        meta = models_by_provider[cur_provider][cur_model]
        if in_effort_options and effort_options_indent is not None and indent <= effort_options_indent and not stripped.startswith("-"):
            in_effort_options = False
            effort_options_indent = None

        if in_effort_options and stripped.startswith("-"):
            opt = _strip_yaml_scalar(stripped[1:])
            if opt and opt != "default":
                meta.setdefault("efforts", []).append(opt)
            continue

        if model_sub_indent is not None and indent <= model_sub_indent:
            model_sub = ""
            model_sub_indent = None
            in_effort_options = False
            effort_options_indent = None

        if ":" not in stripped:
            continue
        k, val = stripped.split(":", 1)
        ks = k.strip()
        vs = _strip_yaml_scalar(val)
        if ks in ("apiKey", "api_key", "token", "secret", "password"):
            continue
        if model_sub == "":
            if ks == "name" and vs and "name" not in meta:
                meta["name"] = vs
            elif ks in ("limit", "thinking") and not vs:
                model_sub = ks
                model_sub_indent = indent
        elif model_sub == "limit" and ks == "context" and vs:
            meta["context"] = _safe_int(vs)
        elif model_sub == "thinking":
            if ks == "effortOptions" and not vs:
                in_effort_options = True
                effort_options_indent = indent
            elif ks == "defaultEffort" and vs and vs != "default":
                meta["default_effort"] = vs

    candidates: list[ModelCandidate] = []
    seen: set[str] = set()
    for prov, defs in models_by_provider.items():
        prov_label = provider_names.get(prov) or prov
        order = list(ordered_by_provider.get(prov, ()))
        for mid in defs:
            if mid not in order:
                order.append(mid)
        for mid in order:
            if mid not in defs:
                continue
            full_id = f"{prov}/{mid}" if "/" not in mid else mid
            if full_id in seen:
                continue
            seen.add(full_id)
            meta = defs[mid]
            canon = canonicalize_model_id(mid, provider=prov)
            if not canon:
                continue
            is_def = full_id == default_model or mid == default_model
            ctx = _safe_int(meta.get("context"))
            if is_def and default_ctx > ctx:
                ctx = default_ctx
            eff = default_effort or _clean_str(meta.get("default_effort"))
            efforts = tuple(meta.get("efforts") or ())
            raw_name = _clean_str(meta.get("name"))
            # Prefer full model ID when provider config uses a very short alias like "M3".
            disp = raw_name if raw_name and len(raw_name) >= len(mid) else mid
            candidates.append(
                ModelCandidate(
                    key=f"m:{prov}:{full_id}",
                    tool="m",
                    tool_name=TOOL_NAMES["m"],
                    harness=TOOL_HARNESS["m"],
                    model_id=full_id,
                    canonical_id=canon,
                    display_name=disp,
                    provider=prov,
                    route=prov,
                    route_label=prov_label,
                    default_effort=eff,
                    supported_efforts=efforts,
                    context_window=ctx,
                    is_default_route=True,
                    is_tool_default=is_def,
                    launch_args=("--model", full_id),
                    search_extra=f"{mid} {full_id} {prov_label}",
                )
            )

    if default_model and default_model not in seen:
        canon = canonicalize_model_id(default_model, provider="minimax")
        if canon:
            candidates.insert(
                0,
                ModelCandidate(
                    key=f"m::{default_model}",
                    tool="m",
                    tool_name=TOOL_NAMES["m"],
                    harness=TOOL_HARNESS["m"],
                    model_id=default_model,
                    canonical_id=canon,
                    display_name=default_model.split("/")[-1],
                    route_label="默认",
                    default_effort=default_effort,
                    context_window=default_ctx,
                    is_default_route=True,
                    is_tool_default=True,
                    launch_args=("--model", default_model),
                ),
            )

    return candidates, []


def _dsh_plugins(entries: object, root: Path, seen: set[int]) -> list[dict]:
    """Inspect only enabled Cordis nodes and declarative model manifests."""
    if not isinstance(entries, list) or id(entries) in seen:
        return []
    seen.add(id(entries))
    found: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("disabled") or entry.get("enabled") is False:
            continue
        for section in ("insert", "children"):
            found.extend(_dsh_plugins(entry.get(section), root, seen))
        name = _clean_str(entry.get("name"))
        plugin = _clean_str(entry.get("id"))
        cfg = entry.get("config") or {}
        if isinstance(cfg, dict) and cfg.get("provider") and cfg.get("models"):
            found.append(cfg)
        if not name:
            continue
        # Restrict sidecar discovery to plugins under the configured DSH home.
        folders = [root / "plugins" / key for key in (plugin, name) if key and "/" not in key]
        if Path(name).is_absolute():
            folders.insert(0, Path(name).parent)
        for folder in folders:
            path = (folder / "aipane-models.json").resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                continue
            data = _read_json_dict(path)
            found.extend(data.get("providers", [data]))
            break
    return found


def _load_dsh(
    env: Mapping[str, str],
    home: Path,
    *,
    include_hidden: bool = False,
) -> tuple[list[ModelCandidate], list[str]]:
    root = _expand_home(env.get("DSH_HOME") or "~/.dsh", home)
    # A full TUI route wins over /model, then the harness default. Never
    # combine a provider from one source with a model from a different one.
    routes: dict[str, tuple[str, str]] = {}

    def remember(key: str, data: object) -> None:
        if not isinstance(data, dict):
            return
        pid, mid = _clean_str(data.get("provider")), _clean_str(data.get("model"))
        if model_config.safe_id(pid) and model_config.safe_id(mid):
            routes[key] = (pid, mid.removeprefix(pid + "/"))

    remember("persisted", _read_json_dict(home / ".dsh-tui/model.json"))
    plugins: list[dict] = []
    warnings: list[str] = []
    for rel in ("profiles/dsh-tui/cordis.patch.yml", "profiles/headless/cordis.patch.yml"):
        path = root / rel
        if not path.is_file():
            continue
        raw = path.read_text(encoding="utf-8", errors="replace")
        try:
            entries = model_config.safe_yaml(raw, path, cordis=True)
        except (ImportError, ValueError):
            # Preserve the base launch even if a Cordis runtime tag is unknown.
            warnings.append("dsh 插件目录读取失败，请检查 PyYAML 和 Cordis 配置")
            for key in ("dsh-tui", "agent-default-model"):
                block = re.search(rf"id:\s*{key}\s*(.*?)(?=\n-\s+id:|\Z)", raw, re.DOTALL)
                if block:
                    fields = dict(re.findall(r"^\s*(provider|model):\s*['\"]?([^\s'\"#]+)", block[1], re.MULTILINE))
                    remember(key, fields)
            break
        plugins.extend(_dsh_plugins(entries, root, set()))
        for entry in entries or []:
            if not isinstance(entry, dict) or entry.get("disabled") or entry.get("enabled") is False:
                continue
            if entry.get("id") in ("agent-default-model", "dsh-tui"):
                remember(entry["id"], entry.get("config"))
        break
    default = (routes.get("dsh-tui") or routes.get("persisted") or routes.get("agent-default-model")
               or ("deepseek-official", "deepseek-flash"))
    # The built-in aliases are DeepSeek entries, never fabricated plugin models.
    rows: dict[tuple[str, str], dict] = {default: {}}
    if "agent-default-model" in routes:
        rows.setdefault(routes["agent-default-model"], {})
    for mid in ("deepseek-flash", "deepseek-chat", "deepseek-reasoner"):
        rows.setdefault(("deepseek-official", mid), {})
    for plugin in plugins:
        if not isinstance(plugin, dict) or plugin.get("enabled") is False:
            continue
        pid = plugin.get("provider") or plugin.get("id")
        models = plugin.get("models")
        if not model_config.safe_id(pid):
            continue
        if isinstance(models, dict):
            models = [dict(v or {}, id=k) for k, v in models.items() if isinstance(v, dict) or v is None]
        for raw_item in models if isinstance(models, list) else []:
            item = {"id": raw_item} if isinstance(raw_item, str) else raw_item
            if isinstance(item, dict) and model_config.safe_id(item.get("id")):
                rows[pid, item["id"]] = item
    candidates: list[ModelCandidate] = []
    for (prov, mid), info in rows.items():
        is_def = (prov, mid) == default
        hidden = info.get("enabled") is False
        if (hidden and not include_hidden) or not model_config.safe_id(prov) or not model_config.safe_id(mid):
            continue
        full_id = f"{prov}/{mid}"
        candidates.append(ModelCandidate(
            key=f"d:{prov}:{mid}", tool="d", tool_name=TOOL_NAMES["d"], harness=TOOL_HARNESS["d"],
            model_id=full_id, canonical_id=canonicalize_model_id(mid, provider=prov),
            display_name=_clean_str(info.get("name")) or mid, provider=prov, route=prov,
            route_label=prov, context_window=_safe_int(info.get("contextWindow")),
            supported_efforts=tuple(x for x in info.get("efforts", []) if isinstance(x, str)),
            default_effort=_clean_str(info.get("effectiveEffort")), hidden=hidden,
            is_default_route=prov == "deepseek-official", is_tool_default=is_def,
            needs_dsh_patch=not is_def, dsh_provider=prov, dsh_model=mid, search_extra=full_id,
        ))
    return candidates, warnings


def materialize_launch_args(
    candidate: ModelCandidate,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return final CLI args for launching `candidate`, writing any needed dsh patch file."""
    if not candidate.needs_dsh_patch:
        return candidate.launch_args
    patch_dir = state_root(env) / "all" / "patches"
    patch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = (
        "  config:\n"
        f"    provider: {json.dumps(candidate.dsh_provider or 'deepseek-official', ensure_ascii=False)}\n"
        f"    model: {json.dumps(candidate.dsh_model, ensure_ascii=False)}\n"
    )
    # An explicit dsh-tui config and a persisted /model both outrank the
    # agent default. Pin the selected pair on both nodes for this launch.
    body = "".join(f"- id: {key}\n{config}" for key in ("agent-default-model", "dsh-tui"))
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    patch_path = patch_dir / f"{digest}.yml"
    if not patch_path.is_file() or patch_path.read_text(encoding="utf-8", errors="replace") != body:
        tmp = patch_dir / f".{digest}.{os.getpid()}.tmp"
        tmp.write_text(body, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(patch_path)
    return ("--patch", str(patch_path))


def load_catalog(
    *,
    env: Mapping[str, str] | None = None,
    include_hidden: bool = False,
    refresh: bool = False,
) -> AggregatedCatalog:
    """Scan all installed aipane AI CLIs and return deduplicated :class:`ModelGroup`s."""
    src = os.environ if env is None else env
    home = _home_dir(src)

    installed: list[str] = []
    missing: list[str] = []
    warnings: list[str] = []
    all_candidates: list[ModelCandidate] = []

    for tool in TOOL_ORDER:
        env_var, default_cmd = TOOL_LAUNCH_ENV[tool]
        raw_cmd = (src.get(env_var) or default_cmd).strip()
        argv = extract_launch_argv(raw_cmd)
        executable = resolve_executable(argv[0], src) if argv else None
        if executable is None:
            missing.append(tool)
            continue
        installed.append(tool)
        try:
            if tool == "c":
                items, warns = _load_claude(src, home, argv, executable, include_hidden=include_hidden, refresh=refresh)
            elif tool == "x":
                items, warns = _load_codex(src, home, include_hidden=include_hidden)
            elif tool == "d":
                items, warns = _load_dsh(src, home, include_hidden=include_hidden)
            elif tool == "g":
                items, warns = _load_grok(src, home, executable, include_hidden=include_hidden, refresh=refresh)
            elif tool == "p":
                items, warns = _load_pi(src, home, include_hidden=include_hidden)
            elif tool == "k":
                items, warns = _load_kimi(src, home)
            elif tool == "a":
                items, warns = _load_agy(src, home, argv, executable, refresh=refresh)
            elif tool == "m":
                items, warns = _load_mcode(src, home, include_hidden=include_hidden)
            else:
                items, warns = [], []
        except Exception as exc:
            warnings.append(f"{TOOL_NAMES[tool]} 目录读取失败: {exc}")
            continue
        all_candidates.extend(items)
        warnings.extend(warns)

    grouped: dict[str, list[ModelCandidate]] = {}
    for cand in all_candidates:
        bucket = grouped.setdefault(cand.canonical_id, [])
        if any(existing.key == cand.key for existing in bucket):
            continue
        bucket.append(cand)

    groups: list[ModelGroup] = []
    for canon_id, items in grouped.items():
        disp = _choose_group_display_name(canon_id, items)
        # Resolve brand tone from the canonical ID / native candidate.
        sample_harness = items[0].harness
        tone = agent_tones.resolve_agent_tone(sample_harness, canon_id, disp)
        if tone == agent_tones.NEUTRAL_TONE:
            for item in items:
                candidate_tone = agent_tones.resolve_agent_tone(item.harness, item.model_id, item.display_name)
                if candidate_tone != agent_tones.NEUTRAL_TONE:
                    tone = candidate_tone
                    break
        unique_tools = tuple(sorted({item.tool for item in items}, key=lambda t: TOOL_INDEX[t]))
        groups.append(
            ModelGroup(
                canonical_id=canon_id,
                display_name=disp,
                tone=tone,
                candidates=tuple(items),
                tools=unique_tools,
            )
        )

    return AggregatedCatalog(
        groups=tuple(groups),
        installed_tools=tuple(installed),
        missing_tools=tuple(missing),
        warnings=tuple(warnings),
    )


def sort_candidates(
    group: ModelGroup,
    preferred_keys: Sequence[str] = (),
) -> tuple[ModelCandidate, ...]:
    """Order a model's candidates: remembered first, then native/default route, then tool order."""
    pref_rank = {key: idx for idx, key in enumerate(preferred_keys)}
    native_tool = NATIVE_TOOL_FOR_TONE.get(group.tone, "")

    def _key(cand: ModelCandidate) -> tuple[int, int, int, int, int, int, str, str]:
        return (
            pref_rank.get(cand.key, 10_000),
            0 if (native_tool and cand.tool == native_tool and cand.is_default_route) else 1,
            0 if cand.is_default_route else 1,
            0 if (native_tool and cand.tool == native_tool) else 1,
            0 if cand.is_tool_default else 1,
            TOOL_INDEX.get(cand.tool, 99),
            cand.route_label.casefold(),
            cand.model_id.casefold(),
        )

    return tuple(sorted(group.candidates, key=_key))


def sort_groups(
    groups: Sequence[ModelGroup],
    last_models: Sequence[str] = (),
) -> tuple[ModelGroup, ...]:
    """Order Step-1 models: recently picked first, then tone family, default status, count, name."""
    recent_rank = {cid: idx for idx, cid in enumerate(last_models)}

    def _key(group: ModelGroup) -> tuple[int, int, int, int, str]:
        has_default = 0 if any(c.is_tool_default for c in group.candidates) else 1
        return (
            recent_rank.get(group.canonical_id, 10_000),
            TONE_SORT_ORDER.get(group.tone, 99),
            has_default,
            -len(group.tools),
            group.display_name.casefold(),
        )

    return tuple(sorted(groups, key=_key))


def strip_control_chars(value: str) -> str:
    return "".join(ch for ch in value if ch.isprintable() and ch not in "\x1f\r\n\0")


def with_launch_args(candidate: ModelCandidate, args: tuple[str, ...]) -> ModelCandidate:
    return replace(candidate, launch_args=args)

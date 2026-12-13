"""Unified Pi CLI launcher: local catalog, inline thinking picker, session recovery, env hygiene."""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field, replace
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
import time
from typing import Any

import compaction_sync
from tui_picker import (
    DynamicBindings,
    PickerPage,
    PickerRow,
    PickerServer,
    SEARCH_PAD_WIDTH,
    WIDE_THRESHOLD,
    cell,
    cell_width,
    color_enabled,
    display_text,
    fit_columns,
    format_effort_bar,
    format_records,
    fzf_action,
    picker_columns,
    reload_action,
    select,
    style_accent,
    style_badge,
    style_bold,
    style_dim,
    write_records_atomic,
)


PI_SUBCOMMANDS = frozenset({
    "install",
    "remove",
    "uninstall",
    "update",
    "list",
    "config",
    "auth",
    "mcp",
})

THINKING_ORDER = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
THINKING_RANK = {name: idx for idx, name in enumerate(THINKING_ORDER)}
THINKING_SHORT = {
    "off": "off",
    "minimal": "min",
    "low": "low",
    "medium": "med",
    "high": "high",
    "xhigh": "xh",
    "max": "max",
}
THINKING_ALIASES = {
    "off": "off",
    "none": "off",
    "min": "minimal",
    "minimal": "minimal",
    "low": "low",
    "med": "medium",
    "medium": "medium",
    "high": "high",
    "xh": "xhigh",
    "xhigh": "xhigh",
    "extra": "xhigh",
    "max": "max",
}
THINKING_SEARCH_ALIASES: dict[str, tuple[str, ...]] = {
    "off": ("off", "none"),
    "minimal": ("minimal", "min"),
    "low": ("low",),
    "medium": ("medium", "med"),
    "high": ("high",),
    "xhigh": ("xhigh", "xh", "extra"),
    "max": ("max",),
}
AUTO_FLAT_TOKENS = (*THINKING_ALIASES, "on")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")

FOOTER_MODEL_EMPTY_WIDE = "↑/↓ 选 · ←/→ 调档 · Ctrl+O 压缩 · Ctrl+T 展开 · Ctrl+R 刷新 · Enter"
FOOTER_MODEL_EMPTY_NARROW = "←/→ 调档 · Ctrl+O 压缩 · Enter · Esc"
FOOTER_MODEL_ACTIVE_WIDE = "↑/↓ 选 · ←/→ 调档 · Ctrl+O 压缩 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
FOOTER_MODEL_ACTIVE_NARROW = "↑/↓ 选 · ←/→ 调档 · Esc 清空 · Enter"
FOOTER_FLAT_EMPTY_WIDE = "↑/↓ 选 · Ctrl+O 压缩 · Ctrl+T 按模型 · Ctrl+R 刷新 · Enter · Esc 返回"
FOOTER_FLAT_EMPTY_NARROW = "Ctrl+O 压缩 · Enter · Esc 返回"
FOOTER_FLAT_ACTIVE_WIDE = "↑/↓ 选 · Ctrl+O 压缩 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
FOOTER_FLAT_ACTIVE_NARROW = "↑/↓ 选 · Esc 清空 · Enter 启动"

# Environment variables stripped so Pi launched from inside Claude Code does not
# inherit Claude Code's gateway or Anthropic credentials into its model list.
ANTHROPIC_ENV_STRIP = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",
)

# Pi 1.8.0 space-separated options that consume one following value argument.
PASSTHROUGH_VALUE_OPTIONS = frozenset({
    "--api-key",
    "--system-prompt",
    "--append-system-prompt",
    "--name",
    "-n",
    "--models",
    "--tools",
    "-t",
    "--exclude-tools",
    "-xt",
    "--extension",
    "-e",
    "--skill",
    "--prompt-template",
    "--theme",
    "--use-theme",
})

EXTRACTED_VALUE_OPTIONS = frozenset({
    "--provider",
    "--model",
    "-m",
    "--thinking",
    "--mode",
    "--session",
    "--session-id",
    "--fork",
    "--session-dir",
    "--agent-dir",
})


@dataclass(frozen=True)
class PiModel:
    provider: str
    model_id: str
    display_name: str
    context_window: int
    max_tokens: int
    reasoning: bool
    inputs: tuple[str, ...]
    thinking_levels: tuple[str, ...]
    default_thinking: str
    billing_source: str
    provider_label: str
    thinking_aliases: dict[str, str] = field(default_factory=dict)
    compaction_window: int | None = None
    compaction_disabled: bool = False

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model_id}"

    @property
    def adjustable(self) -> bool:
        return len(self.thinking_levels) > 1

    def normalize_thinking(self, requested: str | None) -> str:
        return canonical_thinking(requested, self.thinking_aliases)

    def clamp_thinking(self, requested: str | None) -> str:
        return clamp_thinking_level(self.thinking_levels, self.normalize_thinking(requested))

    def thinking_label(self, level: str) -> str:
        return "on" if level == self.thinking_aliases.get("on") else level

    def thinking_search_terms(self, level: str) -> tuple[str, ...]:
        tokens = [level, *(alias for alias, target in self.thinking_aliases.items() if target == level)]
        return tuple(term for token in tokens if token for term in THINKING_SEARCH_ALIASES.get(token, (token,)))


@dataclass(frozen=True)
class PiCatalog:
    models: tuple[PiModel, ...]
    settings: dict[str, Any]

    def picker_snapshot(self) -> dict[str, Any]:
        defaults = ("defaultProvider", "defaultModel", "defaultThinkingLevel", "modelThinkingLevels", "compaction")
        return {
            "models": [asdict(model) for model in self.models],
            "settings": {key: self.settings[key] for key in defaults if key in self.settings},
        }

    @classmethod
    def from_picker_snapshot(cls, data: dict[str, Any]) -> PiCatalog:
        models = tuple(
            PiModel(**{
                **item,
                "inputs": tuple(item["inputs"]),
                "thinking_levels": tuple(item["thinking_levels"]),
            })
            for item in data["models"]
        )
        return cls(models=models, settings=data["settings"])

    def by_key(self) -> dict[str, PiModel]:
        return {item.key: item for item in self.models}

    def resolve_identifier(self, value: str | None) -> PiModel | None:
        """Resolve 'provider/id', bare 'id', or display name (case-insensitive)."""
        if not value or not isinstance(value, str):
            return None
        needle = value.strip()
        if not needle:
            return None
        lowered = needle.casefold()
        for item in self.models:
            if item.key.casefold() == lowered:
                return item
        for item in self.models:
            if item.model_id.casefold() == lowered:
                return item
        for item in self.models:
            if item.display_name.casefold() == lowered:
                return item
        return None


@dataclass
class ParsedArgs:
    passthrough: bool
    subcommand: str
    remaining: list[str]
    raw_argv: list[str]
    provider: str | None
    model: str | None
    thinking: str | None
    mode: str | None
    session_ref: str | None
    session_id: str | None
    fork_ref: str | None
    session_dir: str | None
    agent_dir: str | None
    continue_session: bool
    resume_picker: bool
    non_interactive_flag: bool


def is_forbidden_model(provider: str | None, model_id: str | None) -> bool:
    """Hard guard: never surface or launch Antigravity OAuth/proxy models in Pi."""
    for part in (provider, model_id):
        if isinstance(part, str) and "antigravity" in part.casefold():
            return True
    return False


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        os.chmod(temporary, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def compact_tokens(value: int) -> str:
    if value <= 0:
        return "—"
    if value == 1_048_576:
        return "1M"
    if value >= 1_000_000:
        rounded = value / 1_000_000
        return f"{rounded:.1f}M".replace(".0M", "M")
    if value >= 1_000:
        rounded = value / 1_000
        return f"{rounded:.1f}K".replace(".0K", "K") if value % 1_000 else f"{value // 1_000}K"
    return str(value)


def state_dir(environment: dict[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    data = Path(env.get("XDG_DATA_HOME") or Path(env.get("HOME", str(Path.home()))) / ".local/share")
    return Path(env.get("AIPANE_STATE_DIR") or data / "aipane") / "pi"


def resolve_agent_dir(
    cli_agent_dir: str | None = None,
    environment: dict[str, str] | None = None,
) -> Path:
    env = os.environ if environment is None else environment
    if cli_agent_dir:
        return Path(cli_agent_dir).expanduser()
    override = env.get("PI_CODING_AGENT_DIR")
    if override:
        return Path(override).expanduser()
    return Path(env.get("HOME", str(Path.home()))) / ".pi/agent"


def picker_state_path(
    *,
    cli_agent_dir: str | None = None,
    environment: dict[str, str] | None = None,
) -> Path:
    base = state_dir(environment)
    if cli_agent_dir:
        default_dir = resolve_agent_dir(None, environment).resolve()
        explicit_dir = Path(cli_agent_dir).expanduser().resolve()
        if explicit_dir != default_dir:
            digest = hashlib.sha256(str(explicit_dir).encode("utf-8")).hexdigest()[:12]
            return base / f"picker-state-{digest}.json"
    return base / "picker-state.json"


def native_pi_binary(
    environment: dict[str, str] | None = None,
    *,
    launcher_script: Path | None = None,
) -> Path:
    env = os.environ if environment is None else environment
    override = env.get("AIPANE_PI_BIN") or env.get("PI_BIN")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise FileNotFoundError(f"找不到指定的 pi 可执行文件: {candidate}")

    self_resolved = launcher_script.resolve() if launcher_script is not None else None
    home_shim = Path(env.get("HOME", str(Path.home()))) / ".local/bin/pi"
    try:
        home_shim_resolved = home_shim.resolve()
    except OSError:
        home_shim_resolved = home_shim

    def _is_usable(path: Path) -> bool:
        if not (path.is_file() and os.access(path, os.X_OK)):
            return False
        if self_resolved is not None:
            try:
                if path.resolve() == self_resolved:
                    return False
            except OSError:
                pass
        return True

    for fixed in (Path("/opt/homebrew/bin/pi"), Path("/usr/local/bin/pi")):
        if _is_usable(fixed):
            return fixed

    fallback_shim: Path | None = None
    for entry in env.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "pi"
        if not _is_usable(candidate):
            continue
        try:
            if candidate.resolve() == home_shim_resolved:
                fallback_shim = candidate
                continue
        except OSError:
            pass
        return candidate

    if fallback_shim is not None:
        return fallback_shim
    raise FileNotFoundError("找不到原生 pi 可执行文件（可设置 AIPANE_PI_BIN）")


def build_pi_environment(base_env: dict[str, str]) -> dict[str, str]:
    env = dict(base_env)
    env.pop("AIPANE_AUTO_RESUME", None)
    if env.get("AIPANE_PI_KEEP_ANTHROPIC_ENV") != "1":
        for key in ANTHROPIC_ENV_STRIP:
            env.pop(key, None)
    return env


def parse_args(argv: list[str]) -> ParsedArgs:
    """Single source of truth for Pi 1.8.0 CLI option & subcommand parsing."""
    raw_argv = list(argv)
    remaining: list[str] = []
    provider: str | None = None
    model: str | None = None
    thinking: str | None = None
    mode: str | None = None
    session_ref: str | None = None
    session_id: str | None = None
    fork_ref: str | None = None
    session_dir: str | None = None
    agent_dir: str | None = None
    continue_session = False
    resume_picker = False
    non_interactive_flag = False
    passthrough = False
    subcommand = ""
    seen_positional = False

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            remaining.extend(argv[index:])
            break

        option = arg.split("=", 1)[0]
        if option in ("-h", "--help", "-v", "--version", "--list-models", "--export"):
            passthrough = True
            remaining.extend(argv[index:])
            break

        if option in EXTRACTED_VALUE_OPTIONS:
            if "=" in arg:
                value = arg.split("=", 1)[1]
            else:
                if index + 1 >= len(argv):
                    raise ValueError(f"{option} 后面缺少值")
                value = argv[index + 1]
                index += 1
            if option == "--provider":
                provider = value
            elif option in ("--model", "-m"):
                model = value
            elif option == "--thinking":
                thinking = value
            elif option == "--mode":
                mode = value
                if value in ("json", "rpc"):
                    non_interactive_flag = True
                remaining.extend(["--mode", value])
            elif option == "--session":
                session_ref = value
                remaining.extend(["--session", value])
            elif option == "--session-id":
                session_id = value
                remaining.extend(["--session-id", value])
            elif option == "--fork":
                fork_ref = value
                remaining.extend(["--fork", value])
            elif option == "--session-dir":
                session_dir = value
                remaining.extend(["--session-dir", value])
            elif option == "--agent-dir":
                agent_dir = value
                remaining.extend(["--agent-dir", value])
        elif option in PASSTHROUGH_VALUE_OPTIONS:
            if "=" in arg:
                remaining.append(arg)
            else:
                if index + 1 >= len(argv):
                    raise ValueError(f"{option} 后面缺少值")
                remaining.extend([arg, argv[index + 1]])
                index += 1
        elif arg in ("-p", "--print"):
            non_interactive_flag = True
            remaining.append(arg)
            if index + 1 < len(argv):
                nxt = argv[index + 1]
                if not nxt.startswith("@") and (not nxt.startswith("-") or nxt.startswith("---")):
                    remaining.append(nxt)
                    index += 1
        elif arg in ("-c", "--continue"):
            continue_session = True
            remaining.append(arg)
        elif arg in ("-r", "--resume"):
            resume_picker = True
            remaining.append(arg)
        elif arg.startswith("-") or arg.startswith("@"):
            remaining.append(arg)
        else:
            if not seen_positional and not non_interactive_flag and arg in PI_SUBCOMMANDS:
                passthrough = True
                subcommand = arg
                remaining.extend(argv[index:])
                break
            seen_positional = True
            remaining.append(arg)
        index += 1

    return ParsedArgs(
        passthrough=passthrough,
        subcommand=subcommand,
        remaining=remaining,
        raw_argv=raw_argv,
        provider=provider,
        model=model,
        thinking=thinking,
        mode=mode,
        session_ref=session_ref,
        session_id=session_id,
        fork_ref=fork_ref,
        session_dir=session_dir,
        agent_dir=agent_dir,
        continue_session=continue_session,
        resume_picker=resume_picker,
        non_interactive_flag=non_interactive_flag,
    )


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_billing_metadata(environment: dict[str, str] | None = None) -> dict[str, str]:
    """Optionally read billing_source labels from model-routing.json when present."""
    env = os.environ if environment is None else environment
    explicit = env.get("AIPANE_PI_BILLING_METADATA")
    if explicit is not None:
        if not explicit.strip():
            return {}
        path = Path(explicit).expanduser()
    else:
        claude_dir = Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME", str(Path.home()))) / ".claude")
        path = claude_dir.expanduser() / "model-routing.json"
    data = _read_json_object(path)
    models = data.get("models")
    if not isinstance(models, dict):
        return {}
    result: dict[str, str] = {}
    for key, row in models.items():
        if isinstance(key, str) and isinstance(row, dict):
            source = row.get("billing_source")
            if isinstance(source, str) and source.strip():
                result[key.strip()] = display_text(source)
    return result


def _completions_thinking_controls(model: dict[str, Any], provider: dict[str, Any]) -> set[str]:
    """Thinking fields emitted by Pi's explicitly configured OpenAI Completions encoder."""
    compat: dict[str, Any] = {}
    templates: dict[str, dict] = {"chatTemplateArgs": {}, "chatTemplateKwargs": {}}
    for config in (provider, model):
        raw = config.get("compat")
        if isinstance(raw, dict):
            compat.update(raw)
            for name, fields in templates.items():
                if isinstance(raw.get(name), dict):
                    fields.update(raw[name])
    fmt = compat.get("thinkingFormat")
    controls: set[str] = set()
    if compat.get("thinkingTokenBudgetField") or compat.get("supportsThinkingTokenBudget"):
        controls.add("thinking.budget")
    if fmt in ("qwen-chat-template", "qwen", "deepseek", "ant-ling", "zai", "together"):
        controls.add("thinking.enabled")
    if fmt in ("chat-template", "baseten"):
        fields = templates["chatTemplateArgs" if fmt == "baseten" else "chatTemplateKwargs"]
        for spec in fields.values():
            if isinstance(spec, dict) and spec.get("$var") in ("thinking.enabled", "thinking.effort", "thinking.budget"):
                controls.add(spec["$var"])
    if fmt in ("openrouter", "string-thinking") or (
        fmt not in ("chat-template", "qwen-chat-template") and compat.get("supportsReasoningEffort") is not False
    ):
        controls.add("thinking.effort")
    return controls


def model_thinking_choices(
    model: dict[str, Any], provider: dict[str, Any],
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Return selectable Pi tokens and the equivalent spellings used by saved preferences."""
    if not model.get("reasoning"):
        return (), {}
    raw_map = model.get("thinkingLevelMap")
    mapping = raw_map if isinstance(raw_map, dict) else {}
    api = model.get("api") or provider.get("api")
    controls = _completions_thinking_controls(model, provider) if api == "openai-completions" else {"thinking.effort"}
    if not controls:
        return (), {}
    toggle = "thinking.enabled" in controls
    budget = "thinking.budget" in controls
    effort = "thinking.effort" in controls
    openai = api in ("openai-completions", "openai-responses", "azure-openai-responses", "openai-codex-responses")
    standard = ("minimal", "low", "medium", "high")
    explicit = {token: mapping[token] for token in THINKING_ORDER if isinstance(mapping.get(token), str) and mapping[token]}
    groups: dict[tuple[str, str], list[str]] = {}
    choices: set[str] = set()
    if "off" in explicit or (toggle and "off" not in mapping):
        if openai and effort and not toggle:
            groups[(explicit["off"], "")] = ["off"]
        else:
            choices.add("off")
    for token in THINKING_ORDER[1:]:
        # An explicit budget/switch supports Pi's standard inputs. For an
        # effort-only API, a missing identity mapping needs an actual reference to its output.
        implicit = token in standard and token not in mapping and (
            budget or not effort or (openai and token in explicit.values())
        )
        if token not in explicit and not implicit:
            continue
        output = explicit.get(token, token) if effort else ""
        budget_level = ("high" if token in ("xhigh", "max") else token) if budget else ""
        groups.setdefault((output, budget_level), []).append(token)

    aliases: dict[str, str] = {}
    for (output, budget_level), tokens in groups.items():
        native = ("off" if output == "none" else output) or budget_level
        declared = [token for token in tokens if token in explicit] or tokens
        chosen = native if native in tokens else ("medium" if "medium" in declared else declared[0])
        choices.add(chosen)
        aliases.update((token, chosen) for token in tokens if token != chosen)
        if not budget and output in THINKING_ORDER[1:] and output not in explicit and output != chosen:
            aliases[output] = chosen

    positive = choices - {"off"}
    if len(positive) == 1 and (controls == {"thinking.enabled"} or (
        "off" in choices and len(set(explicit) - {"off"}) > 1
    )):
        aliases["on"] = positive.pop()

    return tuple(token for token in THINKING_ORDER if token in choices), aliases


def canonical_thinking(value: str | None, aliases: dict[str, str] | None = None) -> str:
    if not value or not isinstance(value, str):
        return ""
    raw = value.strip().casefold()
    token = THINKING_ALIASES.get(raw, raw if aliases and raw in aliases else "")
    return aliases.get(token, token) if aliases else token


def clamp_thinking_level(levels: tuple[str, ...], requested: str | None) -> str:
    if not levels:
        return ""
    canonical = canonical_thinking(requested)
    if canonical in levels:
        return canonical
    if canonical in THINKING_RANK:
        idx = THINKING_RANK[canonical]
        for pos in range(idx - 1, -1, -1):
            if THINKING_ORDER[pos] in levels:
                return THINKING_ORDER[pos]
        for pos in range(idx + 1, len(THINKING_ORDER)):
            if THINKING_ORDER[pos] in levels:
                return THINKING_ORDER[pos]
    if "high" in levels:
        return "high"
    return levels[-1]


def _split_pattern_thinking(pattern: str) -> tuple[str, str]:
    if ":" not in pattern:
        return pattern, ""
    base, suffix = pattern.rsplit(":", 1)
    canonical = canonical_thinking(suffix)
    if canonical:
        return base, canonical
    return pattern, ""


def load_pi_catalog(
    agent_dir: Path,
    *,
    environment: dict[str, str] | None = None,
) -> PiCatalog:
    """Build Pi's selectable model catalog from models.json + settings.json."""
    settings = _read_json_object(agent_dir / "settings.json")
    models_data = _read_json_object(agent_dir / "models.json")
    billing = load_billing_metadata(environment)

    raw_providers = models_data.get("providers")
    if not isinstance(raw_providers, dict):
        raw_providers = {}

    per_model_thinking = settings.get("modelThinkingLevels")
    if not isinstance(per_model_thinking, dict):
        per_model_thinking = {}
    global_thinking = str(settings.get("defaultThinkingLevel") or "").strip()

    all_models: list[PiModel] = []
    for provider_name, provider_cfg in raw_providers.items():
        if not isinstance(provider_name, str) or not isinstance(provider_cfg, dict):
            continue
        provider_label = display_text(provider_cfg.get("name") or provider_name)
        entries = provider_cfg.get("models")
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or "").strip()
            if not model_id or is_forbidden_model(provider_name, model_id):
                continue
            key = f"{provider_name}/{model_id}"
            levels, aliases = model_thinking_choices(item, provider_cfg)
            preferred = per_model_thinking.get(key)
            if not isinstance(preferred, str) or not preferred.strip():
                preferred = global_thinking
            default_thinking = clamp_thinking_level(levels, canonical_thinking(preferred, aliases))
            raw_inputs = item.get("input")
            inputs = tuple(
                str(x).strip()
                for x in (raw_inputs if isinstance(raw_inputs, list) else ["text"])
                if isinstance(x, str) and x.strip()
            ) or ("text",)
            source = billing.get(key) or billing.get(model_id) or provider_label
            raw_ctx = item.get("contextWindow")
            if raw_ctx is None:
                ctx_window = compaction_sync.PI_DEFAULT_CONTEXT_WINDOW
            else:
                try:
                    ctx_window = int(raw_ctx)
                except (TypeError, ValueError):
                    ctx_window = compaction_sync.PI_DEFAULT_CONTEXT_WINDOW
                if ctx_window <= 0:
                    ctx_window = compaction_sync.PI_DEFAULT_CONTEXT_WINDOW
            try:
                max_tokens = int(item.get("maxTokens") or 0)
            except (TypeError, ValueError):
                max_tokens = 0
            effective_settings = compaction_sync.merge_pi_effective_settings(settings, cwd=Path.cwd())
            cmp_disabled = not compaction_sync.pi_compaction_enabled(effective_settings)
            compaction_window = compaction_sync.effective_pi_compaction_window(
                provider_name, model_id, ctx_window, effective_settings,
            )
            all_models.append(
                PiModel(
                    provider=provider_name,
                    model_id=model_id,
                    display_name=display_text(item.get("name") or model_id),
                    context_window=ctx_window,
                    max_tokens=max_tokens,
                    reasoning=bool(item.get("reasoning", False)),
                    inputs=inputs,
                    thinking_levels=levels,
                    default_thinking=default_thinking,
                    billing_source=source,
                    provider_label=provider_label,
                    thinking_aliases=aliases,
                    compaction_window=compaction_window,
                    compaction_disabled=cmp_disabled,
                )
            )

    raw_enabled = settings.get("enabledModels")
    ordered: list[PiModel] = []
    seen: set[str] = set()
    if isinstance(raw_enabled, list) and raw_enabled:
        for raw_pat in raw_enabled:
            if not isinstance(raw_pat, str) or not raw_pat.strip():
                continue
            base_pat, pat_thinking = _split_pattern_thinking(raw_pat.strip())
            if is_forbidden_model(base_pat, base_pat):
                continue
            lower_pat = base_pat.casefold()
            has_glob = any(ch in base_pat for ch in "*?[")
            matches: list[PiModel] = []
            for entry in all_models:
                if entry.key in seen:
                    continue
                if has_glob:
                    if fnmatch.fnmatchcase(entry.key.casefold(), lower_pat) or fnmatch.fnmatchcase(
                        entry.model_id.casefold(), lower_pat
                    ):
                        matches.append(entry)
                elif entry.key.casefold() == lower_pat or entry.model_id.casefold() == lower_pat:
                    matches.append(entry)
            for match in matches:
                seen.add(match.key)
                if pat_thinking and match.thinking_levels and match.key not in per_model_thinking:
                    match = replace(match, default_thinking=match.clamp_thinking(pat_thinking))
                ordered.append(match)

    final_models = tuple(ordered) if ordered else tuple(all_models)
    return PiCatalog(models=final_models, settings=settings)


def _encoded_cwd_dir(cwd: Path) -> str:
    resolved = os.path.realpath(str(cwd))
    stripped = re.sub(r"^[/\\]", "", resolved)
    return "--" + re.sub(r"[/\\:]", "-", stripped) + "--"


def _resolve_dir_for_cwd(raw: str, cwd: Path) -> Path | None:
    text = raw.strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve()
    except OSError:
        return path


def _session_roots(
    *,
    cwd: Path,
    agent_dir: Path,
    settings: dict[str, Any],
    cli_session_dir: str | None,
    environment: dict[str, str] | None,
) -> list[tuple[Path, bool]]:
    env = os.environ if environment is None else environment
    project_settings = _read_json_object(cwd / ".pi/settings.json")
    project_sdir = str(project_settings.get("sessionDir") or "").strip()
    global_sdir = str(settings.get("sessionDir") or "").strip()
    env_sdir = str(env.get("PI_CODING_AGENT_SESSION_DIR") or "").strip()
    default_root = agent_dir / "sessions"
    encoded_dir = default_root / _encoded_cwd_dir(cwd)

    candidates = [
        (cli_session_dir or "", False),
        (env_sdir, False),
        (project_sdir, False),
        (global_sdir, False),
        (str(encoded_dir), False),
        (str(default_root), True),
    ]
    roots: list[tuple[Path, bool]] = []
    seen: set[Path] = set()
    for raw, allow_deep in candidates:
        resolved = _resolve_dir_for_cwd(raw, cwd)
        if resolved is not None and resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            roots.append((resolved, allow_deep))
    return roots


def _read_session_header(path: Path) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as stream:
            header = json.loads(stream.readline())
    except (OSError, UnicodeError, ValueError):
        return None
    if (
        isinstance(header, dict)
        and header.get("type") == "session"
        and not ("createdAt" in header and "timestamp" not in header)
    ):
        return header
    return None


def _session_matches_cwd(header: dict[str, Any], expected_cwd: str) -> bool:
    cwd_val = header.get("cwd")
    if not isinstance(cwd_val, str) or not cwd_val:
        return False
    return os.path.normcase(os.path.realpath(cwd_val)) == expected_cwd


def _iter_jsonl_files(root: Path, *, allow_deep: bool):
    if not allow_deep:
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl") and entry.is_file():
                        yield Path(entry.path)
        except OSError:
            return
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(".jsonl"):
                yield Path(dirpath) / name


def _filename_matches_session_id(name: str, needle_lower: str) -> bool:
    lowered = name.casefold()
    return lowered.endswith(f"_{needle_lower}.jsonl") or lowered == f"{needle_lower}.jsonl"


def _locate_session_file(
    *,
    cwd: Path,
    agent_dir: Path,
    settings: dict[str, Any],
    session_ref: str | None,
    session_id: str | None,
    fork_ref: str | None,
    continue_session: bool,
    cli_session_dir: str | None,
    environment: dict[str, str] | None,
) -> Path | None:
    resolved_cwd = os.path.realpath(str(cwd))
    expected_cwd = os.path.normcase(resolved_cwd)
    roots = _session_roots(
        cwd=Path(resolved_cwd),
        agent_dir=agent_dir,
        settings=settings,
        cli_session_dir=cli_session_dir,
        environment=environment,
    )

    ref = session_ref or fork_ref
    if ref:
        explicit = _resolve_dir_for_cwd(ref, Path(resolved_cwd))
        if explicit is not None and explicit.is_file():
            return explicit
        needle = ref.strip().casefold()
        for root, allow_deep in roots:
            # Fast path: filename-embedded session id (`<ts>_<id>.jsonl`) before opening all headers.
            fast_matches: list[Path] = []
            for cand in _iter_jsonl_files(root, allow_deep=allow_deep):
                stem_lower = cand.stem.casefold()
                _, _, suffix = stem_lower.rpartition("_")
                if suffix.startswith(needle) or stem_lower.startswith(needle):
                    hdr = _read_session_header(cand)
                    if hdr is None:
                        continue
                    sid = str(hdr.get("id") or "").casefold()
                    if sid == needle or sid.startswith(needle):
                        fast_matches.append(cand)
            if fast_matches:
                fast_matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return fast_matches[0]
            matches: list[Path] = []
            for cand in _iter_jsonl_files(root, allow_deep=allow_deep):
                hdr = _read_session_header(cand)
                if hdr is None:
                    continue
                sid = str(hdr.get("id") or "").casefold()
                if sid == needle or sid.startswith(needle):
                    matches.append(cand)
            if matches:
                matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return matches[0]
        return None

    if session_id:
        needle = session_id.strip().casefold()
        # Pass 1 (O(1) file opens): Pi names session files `<timestamp>_<session-id>.jsonl`.
        # Match filenames directly across all roots without opening unrelated session headers.
        for root, allow_deep in roots:
            fast_candidates = [
                cand
                for cand in _iter_jsonl_files(root, allow_deep=allow_deep)
                if _filename_matches_session_id(cand.name, needle)
            ]
            if not fast_candidates:
                continue
            try:
                fast_candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            except OSError:
                pass
            for cand in fast_candidates:
                hdr = _read_session_header(cand)
                if (
                    hdr is not None
                    and str(hdr.get("id") or "").casefold() == needle
                    and _session_matches_cwd(hdr, expected_cwd)
                ):
                    return cand

        # Pass 2 (header scan fallback): only scan local non-recursive roots (plus top-level
        # default_root) so a brand-new bare `ai p --session-id <uuid>` never opens every
        # historical session file across all unrelated projects.
        for root, _allow_deep in roots:
            candidates = list(_iter_jsonl_files(root, allow_deep=False))
            if not candidates:
                continue
            try:
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            except OSError:
                continue
            for cand in candidates:
                hdr = _read_session_header(cand)
                if (
                    hdr is not None
                    and str(hdr.get("id") or "").casefold() == needle
                    and _session_matches_cwd(hdr, expected_cwd)
                ):
                    return cand
        return None

    if continue_session:
        for root, allow_deep in roots:
            if allow_deep:
                continue
            try:
                candidates = sorted(
                    _iter_jsonl_files(root, allow_deep=False),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                continue
            for cand in candidates:
                hdr = _read_session_header(cand)
                if hdr is not None and _session_matches_cwd(hdr, expected_cwd):
                    return cand
    return None


def resolve_session_selection(
    *,
    cwd: Path,
    agent_dir: Path,
    settings: dict[str, Any],
    parsed: ParsedArgs,
    environment: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Return (provider/model_id, thinking_level) from the target Pi session JSONL."""
    if not (parsed.session_ref or parsed.fork_ref or parsed.session_id or parsed.continue_session):
        return None, None
    path = _locate_session_file(
        cwd=cwd,
        agent_dir=agent_dir,
        settings=settings,
        session_ref=parsed.session_ref,
        session_id=parsed.session_id,
        fork_ref=parsed.fork_ref,
        continue_session=parsed.continue_session,
        cli_session_dir=parsed.session_dir,
        environment=environment,
    )
    if path is None:
        return None, None
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            limit = 4 * 1024 * 1024
            stream.seek(max(0, size - limit))
            if size > limit:
                stream.readline()
            lines = stream.read().splitlines()
    except OSError:
        return None, None

    model_key: str | None = None
    thinking_level: str | None = None
    fallback_model: str | None = None
    for raw_line in reversed(lines):
        try:
            entry = json.loads(raw_line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        if model_key is None and kind == "model_change":
            prov = str(entry.get("provider") or "").strip()
            mid = str(entry.get("modelId") or "").strip()
            if prov and mid and not is_forbidden_model(prov, mid):
                model_key = f"{prov}/{mid}"
        elif thinking_level is None and kind == "thinking_level_change":
            lvl = canonical_thinking(entry.get("thinkingLevel"))
            if lvl:
                thinking_level = lvl
        elif fallback_model is None and kind == "message":
            msg = entry.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                prov = str(msg.get("provider") or "").strip()
                mid = str(msg.get("model") or "").strip()
                if prov and mid and not is_forbidden_model(prov, mid):
                    fallback_model = f"{prov}/{mid}"
        if model_key is not None and thinking_level is not None:
            break
    return model_key or fallback_model, thinking_level


def load_picker_state(
    *,
    cli_agent_dir: str | None = None,
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    path = picker_state_path(cli_agent_dir=cli_agent_dir, environment=environment)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == 1:
            return data
    except (OSError, ValueError):
        pass
    return {
        "version": 1,
        "last_model": "",
        "thinking_by_model": {},
        "last_seen_settings_model": "",
        "last_seen_settings_thinking": "",
    }


def _settings_default_model_key(catalog: PiCatalog) -> str:
    prov = str(catalog.settings.get("defaultProvider") or "").strip()
    mid = str(catalog.settings.get("defaultModel") or "").strip()
    if prov and mid:
        resolved = catalog.resolve_identifier(f"{prov}/{mid}")
        return resolved.key if resolved is not None else f"{prov}/{mid}"
    if mid:
        resolved = catalog.resolve_identifier(mid)
        return resolved.key if resolved is not None else mid
    return ""


def _settings_default_thinking_for(catalog: PiCatalog, model_key: str) -> str:
    per_model = catalog.settings.get("modelThinkingLevels")
    if isinstance(per_model, dict):
        raw = per_model.get(model_key)
        if isinstance(raw, str) and raw.strip():
            return canonical_thinking(raw)
    return canonical_thinking(catalog.settings.get("defaultThinkingLevel"))


def save_picker_state(
    *,
    state: dict[str, Any],
    chosen: PiModel,
    chosen_thinking: str,
    thinking_map: dict[str, str],
    stepped_keys: set[str] | None,
    catalog: PiCatalog,
    thinking_lock: str | None = None,
    cli_agent_dir: str | None = None,
    environment: dict[str, str] | None = None,
) -> None:
    updated = copy.deepcopy(state)
    updated["version"] = 1
    updated["last_model"] = chosen.key
    stored_thinking = updated.setdefault("thinking_by_model", {})
    if not isinstance(stored_thinking, dict):
        stored_thinking = {}
        updated["thinking_by_model"] = stored_thinking
    keys_to_save = set(stepped_keys) if stepped_keys is not None else set(thinking_map.keys())
    for key in keys_to_save:
        level = thinking_map.get(key)
        if isinstance(key, str) and isinstance(level, str) and level:
            stored_thinking[key] = level
    # One-shot `--thinking` lock should not overwrite chosen.key's remembered thinking
    # unless the user explicitly adjusted it (stepped_keys) in the picker.
    lock_active = bool(canonical_thinking(thinking_lock))
    if chosen_thinking and (not lock_active or (stepped_keys is not None and chosen.key in stepped_keys)):
        stored_thinking[chosen.key] = chosen_thinking
    settings_model = _settings_default_model_key(catalog)
    updated["last_seen_settings_model"] = settings_model
    updated["last_seen_settings_thinking"] = _settings_default_thinking_for(catalog, settings_model)
    updated["updated_at"] = time.time()
    try:
        atomic_write_json(
            picker_state_path(cli_agent_dir=cli_agent_dir, environment=environment),
            updated,
        )
    except OSError as error:
        print(
            f"aipane-pi-launch: 无法记住本次选择（{error}）；仍使用 {chosen.key} 启动",
            file=sys.stderr,
        )


def resolve_default_selection(
    *,
    catalog: PiCatalog,
    picker_state: dict[str, Any],
    session_model: str | None,
    session_thinking: str | None,
    thinking_lock: str | None,
    environment: dict[str, str],
) -> tuple[PiModel, dict[str, str]]:
    """Resolve (initial_model, thinking_by_model) via precedence lattice + 3-way reconciliation."""
    settings_model_key = _settings_default_model_key(catalog)
    settings_thinking = _settings_default_thinking_for(catalog, settings_model_key)
    last_seen_model = str(picker_state.get("last_seen_settings_model") or "").strip()
    last_seen_thinking = str(picker_state.get("last_seen_settings_thinking") or "").strip()
    settings_model = catalog.by_key().get(settings_model_key)
    if settings_model:
        settings_thinking = settings_model.normalize_thinking(settings_thinking)
        last_seen_thinking = settings_model.normalize_thinking(last_seen_thinking)

    settings_model_changed = bool(
        settings_model_key and last_seen_model and settings_model_key != last_seen_model
    )
    settings_thinking_changed = bool(
        settings_thinking and last_seen_thinking and settings_thinking != last_seen_thinking
    )

    env_default = str(environment.get("AIPANE_PI_DEFAULT_MODEL") or "").strip()
    remembered_key = str(picker_state.get("last_model") or "").strip()

    candidates: list[str | None] = [env_default, session_model]
    if settings_model_changed:
        candidates.extend([settings_model_key, remembered_key])
    else:
        candidates.extend([remembered_key, settings_model_key])

    chosen: PiModel | None = None
    for candidate in candidates:
        resolved = catalog.resolve_identifier(candidate)
        if resolved is not None:
            chosen = resolved
            break
    if chosen is None:
        chosen = catalog.models[0]

    # Seed per-model thinking from settings.json (modelThinkingLevels / defaultThinkingLevel).
    thinking_by_model: dict[str, str] = {
        entry.key: entry.default_thinking
        for entry in catalog.models
        if entry.thinking_levels
    }

    # Overlay remembered per-model thinking levels when still valid.
    raw_mem = picker_state.get("thinking_by_model")
    if isinstance(raw_mem, dict):
        for entry in catalog.models:
            if not entry.thinking_levels:
                continue
            mem_level = entry.normalize_thinking(raw_mem.get(entry.key))
            if mem_level and mem_level in entry.thinking_levels:
                thinking_by_model[entry.key] = mem_level

    # Respect native in-session thinking drift in settings.json for the settings default model.
    if settings_thinking_changed and settings_model_key in thinking_by_model:
        if settings_model is not None and settings_thinking in settings_model.thinking_levels:
            thinking_by_model[settings_model_key] = settings_thinking

    # Session resume overrides the resumed model's active thinking level.
    if session_model and session_thinking:
        resumed = catalog.resolve_identifier(session_model)
        if resumed is not None and resumed.thinking_levels:
            thinking_by_model[resumed.key] = resumed.clamp_thinking(session_thinking)

    # Explicit --thinking without --model pre-positions every supporting model row.
    if thinking_lock:
        locked = canonical_thinking(thinking_lock)
        if locked:
            for entry in catalog.models:
                if entry.thinking_levels:
                    thinking_by_model[entry.key] = entry.clamp_thinking(locked)

    return chosen, thinking_by_model


def filter_catalog_by_provider(catalog: PiCatalog, provider: str | None) -> PiCatalog:
    """Filter catalog to a specific provider key (case-insensitive)."""
    if not provider or not provider.strip():
        return catalog
    needle = provider.strip().casefold()
    matched = tuple(entry for entry in catalog.models if entry.provider.casefold() == needle)
    if not matched:
        available = sorted({entry.provider for entry in catalog.models})
        hint = f"（可用提供方：{', '.join(available)}）" if available else ""
        raise ValueError(f"未找到提供方 {provider} 的可用模型{hint}")
    return PiCatalog(models=matched, settings=catalog.settings)


def _row_display_name(entry: PiModel) -> str:
    """Trim redundant ' · <provider>' suffix when billing_source already displays it."""
    name = entry.display_name
    if " · " in name:
        head, suffix = name.rsplit(" · ", 1)
        head = head.strip()
        suffix = suffix.strip()
        if head and suffix and suffix.casefold() in entry.billing_source.casefold():
            return head
    return name


def _model_name_words(entry: PiModel) -> set[str]:
    parts = f"{entry.display_name} {entry.model_id}".casefold()
    return {word for word in _WORD_SPLIT_RE.split(parts) if word}


def _model_identity_haystack(entry: PiModel) -> str:
    return (
        f"{entry.key} {entry.model_id} {entry.display_name} "
        f"{entry.provider} {entry.provider_label} {entry.billing_source}"
    ).casefold()


def should_auto_flat(catalog: PiCatalog, query: str) -> bool:
    """Return True iff query has 2+ tokens with a genuine thinking-level filter token.

    Multi-word model names like 'claude opus', 'gpt sol', 'deepseek flash', and
    model names containing an effort word like 'qwen max' ('Qwen 3.8 Max', which
    has no 'max' thinking level) stay in model view.
    """
    tokens = query.strip().casefold().split()
    if len(tokens) < 2:
        return False
    for idx, tok in enumerate(tokens):
        if tok not in AUTO_FLAT_TOKENS:
            continue
        other_tokens = tokens[:idx] + tokens[idx + 1 :]
        if not other_tokens:
            continue
        matched_models = [
            entry
            for entry in catalog.models
            if all(ot in _model_identity_haystack(entry) for ot in other_tokens)
        ]
        if not matched_models:
            continue
        if any(tok in _model_name_words(m) for m in matched_models):
            continue
        if any(m.normalize_thinking(tok) in m.thinking_levels for m in matched_models):
            return True
    return False


def _format_thinking_bar(
    entry: PiModel,
    active_level: str,
    *,
    wide: bool,
    max_width: int | None = None,
    color: bool = True,
) -> str:
    if not entry.thinking_levels:
        label = "原生默认" if entry.reasoning else "无思考"
        if not wide:
            label = "默认" if entry.reasoning else "—"
        return format_effort_bar(
            (),
            "",
            wide=wide,
            short_map=THINKING_SHORT,
            fixed_label=label,
            max_width=max_width,
            color=color,
        )
    labels = tuple(entry.thinking_label(level) for level in entry.thinking_levels)
    if not entry.adjustable:
        only = labels[0]
        short = THINKING_SHORT.get(only, only)
        if not wide:
            return style_dim(f"[{short.upper()}]", color=color)
        return format_effort_bar(
            labels,
            only,
            wide=True,
            short_map=THINKING_SHORT,
            fixed_label="固定",
            max_width=max_width,
            color=color,
        )
    return format_effort_bar(
        labels,
        entry.thinking_label(active_level),
        wide=wide,
        short_map=THINKING_SHORT,
        fixed_label="固定",
        max_width=max_width,
        color=color,
    )


def _build_subtitles(
    catalog: PiCatalog,
    *,
    thinking_lock: str | None,
    provider_filter: str | None,
) -> tuple[str, str]:
    canonical_lock = canonical_thinking(thinking_lock)
    wide_parts = [f"共 {len(catalog.models)} 个模型"]
    narrow_parts = [f"{len(catalog.models)} 模型"]
    if provider_filter:
        wide_parts.append(f"提供方 {provider_filter}")
        narrow_parts.append(provider_filter)
    if canonical_lock:
        wide_parts.append(f"预置档位 {canonical_lock}")
        narrow_parts.append(f"预置 {canonical_lock}")
    return " · ".join(wide_parts), " · ".join(narrow_parts)


def build_picker_page(
    catalog: PiCatalog,
    *,
    view: str,
    thinking_by_model: dict[str, str],
    default_key: str,
    thinking_lock: str | None = None,
    provider_filter: str | None = None,
    columns: int | None = None,
    color: bool | None = None,
) -> PickerPage:
    use_color = color_enabled() if color is None else color
    term_columns = shutil.get_terminal_size().columns if columns is None else columns
    view_tag = "全部档位" if view == "flat" else "按模型"
    border_label = f" Pi · 选择模型 · {view_tag} "
    subtitle_wide, subtitle_narrow = _build_subtitles(
        catalog,
        thinking_lock=thinking_lock,
        provider_filter=provider_filter,
    )

    rows: list[PickerRow] = []
    default_index = 1
    badge_column = (4, ("标记", "默认"))
    context_column = (6, ["上下文", *(compact_tokens(m.context_window) for m in catalog.models)])
    source_column = (8, ["提供方", *(m.billing_source for m in catalog.models)])

    def active_level(entry: PiModel) -> str:
        return entry.clamp_thinking(thinking_by_model.get(entry.key, entry.default_thinking))

    if view == "flat":
        flat_items: list[tuple[PiModel, str, str]] = []
        for entry in catalog.models:
            for level in entry.thinking_levels or ("",):
                label = entry.thinking_label(level) or ("原生默认" if entry.reasoning else "")
                flat_items.append((entry, level, label))

        name_column = (20, ["模型 · 档位", *(
            f"{_row_display_name(entry)} ({label})" if label else _row_display_name(entry)
            for entry, _, label in flat_items
        )])
        _, ctx_width, source_width, name_width = fit_columns(
            term_columns, badge_column, context_column, source_column, name_column,
        )
        _, narrow_name_w = fit_columns(term_columns, badge_column, name_column, compact=True)
        header_wide = (
            f"{cell('模型 · 档位', name_width)}  {cell('上下文', ctx_width)}  "
            f"{cell('提供方', source_width)}  标记"
        )
        header_narrow = f"{cell('模型 · 档位', narrow_name_w)}  标记"
        for idx, (entry, level, label) in enumerate(flat_items, 1):
            name = _row_display_name(entry)
            suffix = f" {style_accent(f'({label})', color=use_color)}" if label else ""
            plain_label = f"{entry.display_name} ({label})" if label else entry.display_name
            ctx_short = compact_tokens(entry.context_window)
            is_default = entry.key == default_key and level == active_level(entry)
            badge = "默认" if is_default else ""
            if is_default:
                default_index = idx
            wide = (
                f"{cell(name, name_width, suffix=suffix)}  "
                f"{cell(style_dim(ctx_short, color=use_color), ctx_width)}  "
                f"{cell(style_dim(entry.billing_source, color=use_color), source_width)}"
                + (f"  {style_badge(badge, color=use_color)}" if badge else "")
            ).rstrip()
            narrow = (
                f"{cell(name, narrow_name_w, suffix=suffix)}"
                + (f"  {style_badge(badge, color=use_color)}" if badge else "")
            ).rstrip()
            out_detail = compact_tokens(entry.max_tokens) if entry.max_tokens else "未知"
            if entry.compaction_disabled:
                cmp_part = " · 压缩 关"
            elif isinstance(entry.compaction_window, int) and entry.compaction_window > 0:
                cmp_part = f" · 压缩 {compaction_sync.format_window_label(entry.compaction_window)}"
            else:
                cmp_part = ""
            if level:
                level_note = f"思考档位：{style_accent(label, color=use_color)}{cmp_part} · 来源：{entry.billing_source}"
            elif entry.reasoning:
                level_note = f"使用 Pi 原生默认{cmp_part} · 来源：{entry.billing_source}"
            else:
                level_note = f"非思考模型{cmp_part} · 来源：{entry.billing_source}"
            if cell_width(level_note) > 72:
                level_note = cell(level_note, 72).rstrip()
            title_line = (
                f"{style_bold(entry.key, color=use_color)}  "
                f"{style_dim(f'({entry.display_name})', color=use_color)}"
            )
            meta_line = f"上下文 {ctx_short} · 输出 {out_detail} · {'/'.join(entry.inputs)}"
            if cell_width(meta_line) > 72:
                meta_line = cell(meta_line, 72).rstrip()
            details = "\n".join([
                title_line,
                level_note,
                meta_line,
            ])
            level_aliases = entry.thinking_search_terms(level)
            search_tokens = " ".join(filter(None, [
                entry.key,
                entry.model_id,
                entry.display_name,
                entry.provider,
                entry.provider_label,
                entry.billing_source,
                ctx_short,
                *level_aliases,
            ]))
            rows.append(
                PickerRow(
                    key=f"variant:{entry.key}:{level}",
                    wide_summary=wide,
                    narrow_summary=narrow,
                    details=details,
                    search_text=search_tokens,
                    plain_label=plain_label,
                )
            )
    else:
        active_models = [(entry, active_level(entry)) for entry in catalog.models]
        name_column = (16, ["模型", *(_row_display_name(m) for m in catalog.models)])
        wide_bars = ["思考档位 (←/→)", *(
            _format_thinking_bar(m, level, wide=True, color=False) for m, level in active_models
        )]
        narrow_bars = ["档位", *(
            _format_thinking_bar(m, level, wide=False, color=False) for m, level in active_models
        )]
        _, ctx_width, source_width, name_width, thinking_width = fit_columns(
            term_columns, badge_column, context_column, source_column, name_column, (14, wide_bars),
        )
        _, narrow_thinking_w, narrow_name_w = fit_columns(
            term_columns, badge_column, (6, narrow_bars), name_column, compact=True,
        )
        header_wide = (
            f"{cell('模型', name_width)}  {cell('思考档位 (←/→)', thinking_width)}  "
            f"{cell('上下文', ctx_width)}  {cell('提供方', source_width)}  标记"
        )
        header_narrow = f"{cell('模型', narrow_name_w)}  {cell('档位', narrow_thinking_w)}  标记"

        for idx, (entry, active) in enumerate(active_models, 1):
            badge = "默认" if entry.key == default_key else ""
            if badge:
                default_index = idx
            row_name = _row_display_name(entry)
            bar_wide = _format_thinking_bar(
                entry,
                active,
                wide=True,
                max_width=thinking_width,
                color=use_color,
            )
            bar_narrow = _format_thinking_bar(
                entry,
                active,
                wide=False,
                max_width=narrow_thinking_w,
                color=use_color,
            )
            ctx_short = compact_tokens(entry.context_window)
            wide = (
                f"{cell(row_name, name_width)}  {cell(bar_wide, thinking_width)}  "
                f"{cell(style_dim(ctx_short, color=use_color), ctx_width)}  "
                f"{cell(style_dim(entry.billing_source, color=use_color), source_width)}"
                + (f"  {style_badge(badge, color=use_color)}" if badge else "")
            ).rstrip()
            narrow = (
                f"{cell(row_name, narrow_name_w)}  {cell(bar_narrow, narrow_thinking_w)}"
                + (f"  {style_badge(badge, color=use_color)}" if badge else "")
            ).rstrip()
            out_detail = compact_tokens(entry.max_tokens) if entry.max_tokens else "未知"
            if entry.compaction_disabled:
                cmp_part = " · 压缩 关"
            elif isinstance(entry.compaction_window, int) and entry.compaction_window > 0:
                cmp_part = f" · 压缩 {compaction_sync.format_window_label(entry.compaction_window)}"
            else:
                cmp_part = ""
            if entry.adjustable:
                avail = " / ".join(entry.thinking_label(level) for level in entry.thinking_levels)
                lvl_line = f"思考档位：{avail}{cmp_part}  {style_dim('←/→ 调节', color=use_color)}"
                if cell_width(lvl_line) > 72:
                    lvl_line = f"思考：{avail}{cmp_part}"
            elif entry.thinking_levels:
                lvl_line = f"固定思考档位：{entry.thinking_label(entry.thinking_levels[0])}{cmp_part}"
            elif entry.reasoning:
                lvl_line = f"使用 Pi 原生默认{cmp_part}"
            else:
                lvl_line = f"非思考模型（不传递 --thinking）{cmp_part}"
            if cell_width(lvl_line) > 72:
                lvl_line = cell(lvl_line, 72).rstrip()
            title_line = (
                f"{style_bold(entry.key, color=use_color)}  "
                f"{style_dim(f'({entry.display_name})', color=use_color)}"
            )
            meta_line = f"上下文 {ctx_short} · 输出 {out_detail} · {'/'.join(entry.inputs)} · {entry.billing_source}"
            if cell_width(meta_line) > 72:
                meta_line = cell(meta_line, 72).rstrip()
            details = "\n".join([
                title_line,
                lvl_line,
                meta_line,
            ])
            level_tokens: list[str] = []
            for lvl in entry.thinking_levels:
                level_tokens.extend(entry.thinking_search_terms(lvl))
            search_tokens = " ".join(filter(None, [
                entry.key,
                entry.model_id,
                entry.display_name,
                entry.provider,
                entry.provider_label,
                entry.billing_source,
                ctx_short,
                *level_tokens,
            ]))
            plain = f"{entry.display_name} ({entry.thinking_label(active)})" if active else entry.display_name
            rows.append(
                PickerRow(
                    key=f"model:{entry.key}",
                    wide_summary=wide,
                    narrow_summary=narrow,
                    details=details,
                    search_text=search_tokens,
                    plain_label=plain,
                )
            )

    return PickerPage(
        header_wide=header_wide,
        header_narrow=header_narrow,
        rows=tuple(rows),
        default_index=default_index,
        border_label=border_label,
        subtitle=subtitle_wide,
        subtitle_narrow=subtitle_narrow,
        ghost="名称或档位，如 grok xh",
    )


def _write_label_files(ui_state: dict[str, Any]) -> None:
    Path(ui_state["family_label_file"]).write_text(" Pi · 选择模型 · 按模型 ", encoding="utf-8")
    Path(ui_state["flat_label_file"]).write_text(" Pi · 选择模型 · 全部档位 ", encoding="utf-8")


def _load_ui_state(state_file: Path) -> dict[str, Any]:
    return json.loads(state_file.read_text(encoding="utf-8"))


def _save_ui_state(state_file: Path, ui_state: dict[str, Any]) -> None:
    atomic_write_json(state_file, ui_state)


class _PiPickerSession:
    """Shared state machine for both the warm AF_UNIX socket server and subprocess helper."""

    def __init__(
        self,
        *,
        state_file: Path,
        ui_state: dict[str, Any],
        env: dict[str, str],
        catalog: PiCatalog | None = None,
    ) -> None:
        self.state_file = state_file
        self.ui_state = ui_state
        self.env = env
        self._catalog = catalog
        if catalog is None and "catalog" in ui_state:
            self._catalog = PiCatalog.from_picker_snapshot(ui_state["catalog"])

    def _load_filtered_catalog(self) -> PiCatalog:
        loaded = load_pi_catalog(Path(self.ui_state["agent_dir"]), environment=self.env)
        provider_filter = self.ui_state.get("provider_filter")
        if provider_filter and loaded.models:
            try:
                loaded = filter_catalog_by_provider(loaded, provider_filter)
            except ValueError:
                return PiCatalog(models=(), settings=loaded.settings)
        return loaded

    def _sync_catalog_thinking(self, loaded: PiCatalog) -> None:
        stepped = set(self.ui_state.get("stepped_keys") or [])
        lock = canonical_thinking(self.ui_state.get("thinking_lock"))
        prev_defaults = self.ui_state.get("settings_defaults")
        if not isinstance(prev_defaults, dict):
            prev_defaults = {}
        new_defaults: dict[str, str] = {}
        for entry in loaded.models:
            if not entry.thinking_levels:
                self.ui_state["thinking"].pop(entry.key, None)
                continue
            new_defaults[entry.key] = entry.default_thinking
            existing = self.ui_state["thinking"].get(entry.key)
            if entry.key in stepped and existing:
                self.ui_state["thinking"][entry.key] = entry.clamp_thinking(existing)
            elif lock:
                self.ui_state["thinking"][entry.key] = entry.clamp_thinking(lock)
            elif not existing:
                self.ui_state["thinking"][entry.key] = entry.default_thinking
            elif entry.default_thinking != prev_defaults.get(entry.key):
                self.ui_state["thinking"][entry.key] = entry.default_thinking
            elif existing not in entry.thinking_levels:
                self.ui_state["thinking"][entry.key] = entry.clamp_thinking(existing)
        self.ui_state["settings_defaults"] = new_defaults

    def _get_catalog(self, *, force_reload: bool = False) -> PiCatalog:
        if self._catalog is None or force_reload:
            loaded = self._load_filtered_catalog()
            if loaded.models:
                self._catalog = loaded
                self._sync_catalog_thinking(loaded)
                if "catalog" in self.ui_state:
                    self.ui_state["catalog"] = loaded.picker_snapshot()
        if self._catalog is None:
            return PiCatalog(models=(), settings={})
        return self._catalog

    def current_page(
        self,
        view: str | None = None,
        *,
        catalog: PiCatalog | None = None,
        columns: int | None = None,
    ) -> PickerPage:
        target_view = view or self.ui_state["view"]
        active_catalog = catalog if catalog is not None else self._get_catalog(force_reload=False)
        cols = picker_columns() if columns is None else columns
        use_color = bool(self.ui_state.get("color", color_enabled(self.env)))
        shortlist = self.ui_state.get("shortlist")
        if target_view == "shortlist" and isinstance(shortlist, list) and shortlist:
            flat_page = build_picker_page(
                active_catalog,
                view="flat",
                thinking_by_model=self.ui_state["thinking"],
                default_key=self.ui_state["default_key"],
                thinking_lock=self.ui_state.get("thinking_lock"),
                provider_filter=self.ui_state.get("provider_filter"),
                columns=cols,
                color=use_color,
            )
            by_key = {row.key: row for row in flat_page.rows}
            rows = tuple(
                by_key[f"variant:{item[0]}:{item[1]}"]
                for item in shortlist
                if isinstance(item, list) and len(item) == 2 and f"variant:{item[0]}:{item[1]}" in by_key
            )
            if rows:
                return PickerPage(
                    header_wide=flat_page.header_wide,
                    header_narrow=flat_page.header_narrow,
                    rows=rows,
                    default_index=1,
                    border_label=" Pi · 匹配档位（Esc/Ctrl+T 返回） " if view is None else " Pi · 匹配档位（输入 r 返回全部模型） ",
                    subtitle=flat_page.subtitle,
                    subtitle_narrow=flat_page.subtitle_narrow,
                    ghost=flat_page.ghost,
                )
            # Shortlist became empty: cleanly collapse state back to model view.
            self.ui_state["shortlist"] = []
            self.ui_state["view"] = "model"
            Path(self.ui_state["manual_flat_flag"]).unlink(missing_ok=True)
            Path(self.ui_state["auto_flat_flag"]).unlink(missing_ok=True)
            target_view = "model"
        return build_picker_page(
            active_catalog,
            view="flat" if target_view == "flat" else "model",
            thinking_by_model=self.ui_state["thinking"],
            default_key=self.ui_state["default_key"],
            thinking_lock=self.ui_state.get("thinking_lock"),
            provider_filter=self.ui_state.get("provider_filter"),
            columns=cols,
            color=use_color,
        )

    def _build_records(self, *, catalog: PiCatalog, view: str) -> tuple[PickerPage, str]:
        use_color = bool(self.ui_state.get("color", color_enabled(self.env)))
        cols = picker_columns()
        pad_width = max(SEARCH_PAD_WIDTH, cols + 40)
        page = self.current_page(view, catalog=catalog, columns=cols)
        return page, format_records(page, search_pad_width=pad_width, color=use_color)

    def _reload_action(
        self,
        *,
        view: str,
        records: str,
        pos: int | str | None = None,
        border_label: str | None = None,
        header: str | None = None,
        footer: str | None = None,
    ) -> str:
        raw_records_file = self.ui_state.get("records_file")
        if raw_records_file:
            target = Path(raw_records_file)
            write_records_atomic(target, records)
            return reload_action(
                target,
                pos=pos,
                border_label=border_label,
                header=header,
                footer=footer,
            )
        helper_cmd = " ".join(shlex.quote(p) for p in self.ui_state["helper_command"])
        state_q = shlex.quote(str(self.state_file))
        parts = [fzf_action("reload-sync", f"{helper_cmd} render --state {state_q} --view {view}")]
        if pos is not None and str(pos).strip():
            parts.append(f"pos({str(pos).strip()})")
        if border_label is not None:
            parts.append(fzf_action("change-border-label", border_label))
        if header is not None:
            parts.append(fzf_action("change-header", header))
        if footer is not None:
            parts.append(fzf_action("change-footer", footer))
        return "+".join(parts)

    def _model_pos(self, catalog: PiCatalog, model_key: str) -> int:
        for idx, item in enumerate(catalog.models, 1):
            if item.key == model_key:
                return idx
        return 1

    def _flat_pos(self, catalog: PiCatalog, model_key: str) -> int:
        pref = self.ui_state["thinking"].get(model_key, "")
        flat_idx = 0
        for item in catalog.models:
            levels = item.thinking_levels or ("",)
            for lvl in levels:
                flat_idx += 1
                if item.key == model_key and (not lvl or lvl == pref or not pref):
                    return flat_idx
        return 1

    def render(self, view: str | None = None) -> str:
        target_view = view or self.ui_state["view"]
        catalog = self._get_catalog(force_reload=False)
        if not catalog.models:
            raw_records_file = self.ui_state.get("records_file")
            if raw_records_file and Path(raw_records_file).is_file():
                return Path(raw_records_file).read_text(encoding="utf-8")
            return ""
        _, records = self._build_records(catalog=catalog, view=target_view)
        return records

    def refresh(self) -> str:
        catalog = self._get_catalog(force_reload=True)
        if not catalog.models:
            raw_records_file = self.ui_state.get("records_file")
            if raw_records_file and Path(raw_records_file).is_file():
                return Path(raw_records_file).read_text(encoding="utf-8")
            return ""
        if self.ui_state.get("view") == "shortlist" and self.ui_state.get("shortlist"):
            page, records = self._build_records(catalog=catalog, view="shortlist")
            if page.border_label.startswith(" Pi · 匹配档位"):
                _save_ui_state(self.state_file, self.ui_state)
                raw_records_file = self.ui_state.get("records_file")
                if raw_records_file:
                    write_records_atomic(Path(raw_records_file), records)
                return records
        self.ui_state["shortlist"] = []
        view = "flat" if (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ) else "model"
        self.ui_state["view"] = view
        _save_ui_state(self.state_file, self.ui_state)
        _, records = self._build_records(catalog=catalog, view=view)
        raw_records_file = self.ui_state.get("records_file")
        if raw_records_file:
            write_records_atomic(Path(raw_records_file), records)
        return records

    def step(self, key: str, delta: int, pos: str) -> str:
        if not key.startswith("model:"):
            return ""
        if (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ):
            return ""
        model_key = key.removeprefix("model:")
        catalog = self._get_catalog(force_reload=False)
        entry = catalog.by_key().get(model_key)
        if entry is None or not entry.adjustable:
            return ""
        levels = list(entry.thinking_levels)
        current = self.ui_state["thinking"].get(entry.key, entry.default_thinking)
        idx = levels.index(current) if current in levels else 0
        next_idx = max(0, min(len(levels) - 1, idx + delta))
        if next_idx == idx:
            return ""
        next_level = levels[next_idx]
        self.ui_state["thinking"][entry.key] = next_level
        stepped = self.ui_state.setdefault("stepped_keys", [])
        initial_thinking = self.ui_state.get("initial_thinking")
        if isinstance(initial_thinking, dict) and initial_thinking.get(entry.key) == next_level:
            if entry.key in stepped:
                stepped.remove(entry.key)
        elif entry.key not in stepped:
            stepped.append(entry.key)
        _save_ui_state(self.state_file, self.ui_state)
        _, records = self._build_records(catalog=catalog, view="model")
        return self._reload_action(view="model", records=records, pos=pos)

    def sync_query(self, key: str, pos: str, query: str) -> str:
        del pos
        if self.ui_state.get("view") == "shortlist":
            return ""
        manual_flag = Path(self.ui_state["manual_flat_flag"])
        auto_flag = Path(self.ui_state["auto_flat_flag"])
        if manual_flag.exists():
            return ""
        catalog = self._get_catalog(force_reload=False)
        if not catalog.models:
            return ""
        want_flat = should_auto_flat(catalog, query)
        is_auto = auto_flag.exists()
        if want_flat == is_auto:
            return ""
        if want_flat:
            auto_flag.write_text("1", encoding="utf-8")
            self.ui_state["view"] = "flat"
            _save_ui_state(self.state_file, self.ui_state)
            label = Path(self.ui_state["flat_label_file"]).read_text(encoding="utf-8")
            _, records = self._build_records(catalog=catalog, view="flat")
            return self._reload_action(view="flat", records=records, border_label=label)

        auto_flag.unlink(missing_ok=True)
        self.ui_state["view"] = "model"
        _save_ui_state(self.state_file, self.ui_state)
        label = Path(self.ui_state["family_label_file"]).read_text(encoding="utf-8")
        page, records = self._build_records(catalog=catalog, view="model")
        target_pos: int | None = None
        if not query.strip():
            target_pos = page.default_index
            if key.startswith("variant:"):
                model_key, _, _ = key.removeprefix("variant:").rpartition(":")
                if model_key in catalog.by_key():
                    target_pos = self._model_pos(catalog, model_key)
        return self._reload_action(
            view="model",
            records=records,
            pos=target_pos,
            border_label=label,
        )

    def toggle_view(self, key: str, pos: str, query: str) -> str:
        del pos
        manual_flag = Path(self.ui_state["manual_flat_flag"])
        auto_flag = Path(self.ui_state["auto_flat_flag"])
        currently_flat = (
            manual_flag.exists()
            or auto_flag.exists()
            or self.ui_state.get("view") == "shortlist"
        )
        self.ui_state["shortlist"] = []
        catalog = self._get_catalog(force_reload=False)
        if not catalog.models:
            return ""

        if currently_flat:
            manual_flag.unlink(missing_ok=True)
            auto_flag.unlink(missing_ok=True)
            self.ui_state["view"] = "model"
            target_pos = 1
            if key.startswith("variant:"):
                rest = key.removeprefix("variant:")
                model_key, _, level = rest.rpartition(":")
                if model_key in catalog.by_key():
                    prev_level = self.ui_state["thinking"].get(model_key, "")
                    if level and level != prev_level:
                        self.ui_state["thinking"][model_key] = level
                        stepped = self.ui_state.setdefault("stepped_keys", [])
                        initial_thinking = self.ui_state.get("initial_thinking")
                        if isinstance(initial_thinking, dict) and initial_thinking.get(model_key) == level:
                            if model_key in stepped:
                                stepped.remove(model_key)
                        elif model_key not in stepped:
                            stepped.append(model_key)
                    target_pos = self._model_pos(catalog, model_key)
            _save_ui_state(self.state_file, self.ui_state)
            label = Path(self.ui_state["family_label_file"]).read_text(encoding="utf-8")
            _, records = self._build_records(catalog=catalog, view="model")
            return self._reload_action(
                view="model",
                records=records,
                pos=target_pos if not query.strip() else None,
                border_label=label,
            )

        manual_flag.write_text("1", encoding="utf-8")
        auto_flag.unlink(missing_ok=True)
        self.ui_state["view"] = "flat"
        target_pos = 1
        if key.startswith("model:"):
            model_key = key.removeprefix("model:")
            target_pos = self._flat_pos(catalog, model_key)
        _save_ui_state(self.state_file, self.ui_state)
        label = Path(self.ui_state["flat_label_file"]).read_text(encoding="utf-8")
        _, records = self._build_records(catalog=catalog, view="flat")
        return self._reload_action(
            view="flat",
            records=records,
            pos=target_pos if not query.strip() else None,
            border_label=label,
        )

    def _entry_from_key(self, key: str) -> PiModel | None:
        if key.startswith("model:"):
            model_key = key.removeprefix("model:")
        elif key.startswith("variant:"):
            model_key, _, _ = key.removeprefix("variant:").rpartition(":")
        else:
            return None
        return self._get_catalog(force_reload=False).by_key().get(model_key)

    def _edit_result_path(self) -> Path | None:
        raw = self.ui_state.get("edit_result_file")
        return Path(raw) if isinstance(raw, str) and raw else None

    def _write_edit_result(self, payload: dict[str, Any]) -> None:
        target = self._edit_result_path()
        if target is not None:
            atomic_write_json(target, payload)

    def _consume_edit_result(self) -> dict[str, Any] | None:
        target = self._edit_result_path()
        if target is None or not target.exists():
            return None
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        finally:
            target.unlink(missing_ok=True)
        return data if isinstance(data, dict) else None

    def edit_compaction(self, key: str) -> bool:
        entry = self._entry_from_key(key)
        if entry is None:
            self._write_edit_result({"status": "cancelled"})
            return False
        agent_dir = Path(self.ui_state["agent_dir"])
        paths = compaction_sync.resolve_paths(env=self.env, pi_agent_dir=agent_dir)
        global_pi = compaction_sync._read_json_dict(paths.pi_settings_path)
        effective_pi = compaction_sync.merge_pi_effective_settings(global_pi, cwd=Path.cwd())
        cmp_disabled = not compaction_sync.pi_compaction_enabled(effective_pi)
        live_window = compaction_sync.effective_pi_compaction_window(
            entry.provider, entry.model_id, entry.context_window, effective_pi,
        )
        cur_note = "已关闭 (compaction.enabled=false)" if cmp_disabled else ""
        report = compaction_sync.edit_compaction_interactive(
            model_id=entry.model_id,
            display_label=entry.display_name,
            context_tokens=entry.context_window,
            current_window=live_window,
            current_note=cur_note,
            paths=paths,
            pi_provider=entry.provider,
            require_target="pi",
            color=bool(self.ui_state.get("color", color_enabled(self.env))),
        )
        if report is None:
            self._write_edit_result({"status": "cancelled"})
            return False
        self._write_edit_result({"status": "saved", "key": key, "window": report.window})
        return True

    def sync_compaction(self, key: str, pos: str, query: str = "") -> str:
        if self._entry_from_key(key) is None:
            return ""
        edit_result = self._consume_edit_result()
        if edit_result is not None and edit_result.get("status") != "saved":
            return ""
        # Preserve the existing catalog snapshot (Ctrl+R remains the sole catalog refresher);
        # only refresh compaction_window in-place from settings.json (+ trusted project settings).
        catalog = self._get_catalog(force_reload=False)
        if not catalog.models:
            return ""
        agent_dir = Path(self.ui_state["agent_dir"])
        fresh_global = _read_json_object(agent_dir / "settings.json")
        effective_pi = compaction_sync.merge_pi_effective_settings(fresh_global, cwd=Path.cwd())
        cmp_disabled = not compaction_sync.pi_compaction_enabled(effective_pi)
        updated_models = tuple(
            replace(
                entry,
                compaction_window=compaction_sync.effective_pi_compaction_window(
                    entry.provider, entry.model_id, entry.context_window, effective_pi,
                ),
                compaction_disabled=cmp_disabled,
            )
            for entry in catalog.models
        )
        merged_settings = dict(catalog.settings)
        if "compaction" in fresh_global:
            merged_settings["compaction"] = fresh_global["compaction"]
        updated_catalog = PiCatalog(models=updated_models, settings=merged_settings)
        self._catalog = updated_catalog
        if "catalog" in self.ui_state:
            self.ui_state["catalog"] = updated_catalog.picker_snapshot()

        if self.ui_state.get("view") == "shortlist" and self.ui_state.get("shortlist"):
            view = "shortlist"
        elif (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ):
            view = "flat"
        else:
            view = "model"
        self.ui_state["view"] = view
        page, records = self._build_records(catalog=updated_catalog, view=view)
        _save_ui_state(self.state_file, self.ui_state)

        target_pos: int | str = pos
        if not query.strip():
            for idx, row in enumerate(page.rows, 1):
                if row.key == key:
                    target_pos = idx
                    break
        return self._reload_action(view=self.ui_state["view"], records=records, pos=target_pos)

    def dispatch(self, raw_line: str) -> str:
        parts = raw_line.rstrip("\r\n").split("\x1f")
        if not parts or not parts[0]:
            return ""
        action = parts[0]
        if action == "step":
            key = parts[1] if len(parts) > 1 else ""
            delta = int(parts[2]) if len(parts) > 2 and parts[2] else 1
            pos = parts[3] if len(parts) > 3 and parts[3] else "1"
            return self.step(key, delta, pos)
        if action == "render":
            view = parts[1] if len(parts) > 1 and parts[1] else None
            return self.render(view)
        if action == "sync-query":
            key = parts[1] if len(parts) > 1 else ""
            pos = parts[2] if len(parts) > 2 else "1"
            query = parts[3] if len(parts) > 3 else ""
            return self.sync_query(key, pos, query)
        if action == "toggle-view":
            key = parts[1] if len(parts) > 1 else ""
            pos = parts[2] if len(parts) > 2 else "1"
            query = parts[3] if len(parts) > 3 else ""
            return self.toggle_view(key, pos, query)
        if action == "refresh":
            return self.refresh()
        if action == "sync-compaction":
            key = parts[1] if len(parts) > 1 else ""
            pos = parts[2] if len(parts) > 2 and parts[2] else "1"
            query = parts[3] if len(parts) > 3 else ""
            return self.sync_compaction(key, pos, query)
        return ""


def handle_helper_command(argv: list[str]) -> int:
    """Internal fzf action callbacks (`--_picker-helper <action> ...`)."""
    action = argv[0]
    state_file = Path(argv[argv.index("--state") + 1])
    ui_state = _load_ui_state(state_file)
    env = dict(os.environ)
    session = _PiPickerSession(state_file=state_file, ui_state=ui_state, env=env)

    if action == "render":
        view = argv[argv.index("--view") + 1] if "--view" in argv else ui_state["view"]
        sys.stdout.write(session.render(view))
        return 0
    if action == "refresh":
        sys.stdout.write(session.refresh())
        return 0
    if action == "step":
        key = argv[argv.index("--key") + 1] if "--key" in argv else ""
        delta = int(argv[argv.index("--delta") + 1]) if "--delta" in argv else 1
        pos = argv[argv.index("--pos") + 1] if "--pos" in argv else "1"
        sys.stdout.write(session.step(key, delta, pos))
        return 0
    if action == "sync-query":
        key = argv[argv.index("--key") + 1] if "--key" in argv else ""
        pos = argv[argv.index("--pos") + 1] if "--pos" in argv else "1"
        query = argv[argv.index("--query") + 1] if "--query" in argv else ""
        sys.stdout.write(session.sync_query(key, pos, query))
        return 0
    if action == "toggle-view":
        key = argv[argv.index("--key") + 1] if "--key" in argv else ""
        pos = argv[argv.index("--pos") + 1] if "--pos" in argv else "1"
        query = argv[argv.index("--query") + 1] if "--query" in argv else ""
        sys.stdout.write(session.toggle_view(key, pos, query))
        return 0
    if action == "edit-compaction":
        key = argv[argv.index("--key") + 1] if "--key" in argv else ""
        session.edit_compaction(key)
        return 0
    if action == "sync-compaction":
        key = argv[argv.index("--key") + 1] if "--key" in argv else ""
        pos = argv[argv.index("--pos") + 1] if "--pos" in argv else "1"
        query = argv[argv.index("--query") + 1] if "--query" in argv else ""
        sys.stdout.write(session.sync_compaction(key, pos, query))
        return 0
    raise ValueError(f"未知选择器动作: {action}")


def run_interactive_picker(
    *,
    catalog: PiCatalog,
    agent_dir: Path,
    launcher_script: Path,
    initial_model: PiModel,
    thinking_by_model: dict[str, str],
    thinking_lock: str | None,
    base_env: dict[str, str],
    provider_filter: str | None = None,
) -> tuple[PiModel, str, dict[str, str], set[str], PiCatalog]:
    term_columns = picker_columns()
    use_color = color_enabled(base_env)
    canonical_lock = canonical_thinking(thinking_lock) or None
    page = build_picker_page(
        catalog,
        view="model",
        thinking_by_model=thinking_by_model,
        default_key=initial_model.key,
        thinking_lock=canonical_lock,
        provider_filter=provider_filter,
        columns=term_columns,
        color=use_color,
    )

    with tempfile.TemporaryDirectory(prefix="pip-") as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = Path(tmp)
        state_file = tmp_dir / "ui-state.json"
        auto_flag = tmp_dir / "auto_flat.flag"
        manual_flag = tmp_dir / "manual_flat.flag"
        family_label_file = tmp_dir / "label_model.txt"
        flat_label_file = tmp_dir / "label_flat.txt"
        records_file = tmp_dir / "r.dat"
        edit_result_file = tmp_dir / "edit-compaction.json"
        sock_path = tmp_dir / "s"
        helper_command = (sys.executable, str(launcher_script), "--_picker-helper")
        ui_state: dict[str, Any] = {
            "view": "model",
            "thinking": dict(thinking_by_model),
            "initial_thinking": dict(thinking_by_model),
            "settings_defaults": {
                entry.key: entry.default_thinking
                for entry in catalog.models
                if entry.thinking_levels
            },
            "stepped_keys": [],
            "default_key": initial_model.key,
            "agent_dir": str(agent_dir),
            "thinking_lock": canonical_lock,
            "provider_filter": provider_filter,
            "color": use_color,
            "helper_command": list(helper_command),
            "auto_flat_flag": str(auto_flag),
            "manual_flat_flag": str(manual_flag),
            "family_label_file": str(family_label_file),
            "flat_label_file": str(flat_label_file),
            "records_file": str(records_file),
            "edit_result_file": str(edit_result_file),
        }
        _write_label_files(ui_state)
        write_records_atomic(
            records_file,
            format_records(page, search_pad_width=max(SEARCH_PAD_WIDTH, term_columns + 40), color=use_color),
        )
        _save_ui_state(state_file, ui_state)

        session = _PiPickerSession(
            state_file=state_file,
            ui_state=ui_state,
            env=base_env,
            catalog=catalog,
        )

        text_state: dict[str, Any] = {"catalog": catalog}

        def text_resolver(query: str) -> str | PickerPage | None:
            lowered = query.casefold()
            if lowered == "r":
                reloaded = session._get_catalog(force_reload=True)
                if reloaded.models:
                    text_state["catalog"] = reloaded
                manual_flag.unlink(missing_ok=True)
                auto_flag.unlink(missing_ok=True)
                ui_state["shortlist"] = []
                ui_state["view"] = "model"
                _save_ui_state(state_file, ui_state)
                return session.current_page("model")
            cur_cat = text_state["catalog"]
            tokens = lowered.split()
            if should_auto_flat(cur_cat, lowered) or (len(tokens) == 1 and tokens[0] in AUTO_FLAT_TOKENS):
                matches: list[tuple[PiModel, str]] = []
                for entry in cur_cat.models:
                    entry_haystack = _model_identity_haystack(entry)
                    name_words = _model_name_words(entry)
                    levels = entry.thinking_levels or ("",)
                    for lvl in levels:
                        ok = True
                        for tok in tokens:
                            want_lvl = entry.normalize_thinking(tok)
                            if tok in AUTO_FLAT_TOKENS and tok not in name_words:
                                if not want_lvl or lvl != want_lvl:
                                    ok = False
                                    break
                            elif tok not in entry_haystack:
                                ok = False
                                break
                        if ok:
                            matches.append((entry, lvl))
                if len(matches) == 1:
                    chosen_entry, chosen_lvl = matches[0]
                    return f"variant:{chosen_entry.key}:{chosen_lvl}"
                if len(matches) > 1:
                    manual_flag.write_text("1", encoding="utf-8")
                    auto_flag.unlink(missing_ok=True)
                    ui_state["shortlist"] = [[entry.key, lvl] for entry, lvl in matches]
                    ui_state["view"] = "shortlist"
                    _save_ui_state(state_file, ui_state)
                    return session.current_page("shortlist")
            return None

        with PickerServer(session, sock_path, env=base_env) as server:
            used_socket = server.socket_path is not None
            if not used_socket:
                ui_state["catalog"] = catalog.picker_snapshot()
                _save_ui_state(state_file, ui_state)
            bindings = DynamicBindings(
                helper_command=helper_command,
                state_file=state_file,
                auto_flat_flag=auto_flag,
                manual_flat_flag=manual_flag,
                family_label_file=family_label_file,
                flat_label_file=flat_label_file,
                next_pos_file=None,
                socket_path=server.socket_path,
                nc_executable=server.nc_executable,
                allow_step=True,
                allow_view_toggle=True,
                allow_route_toggle=False,
                allow_refresh=True,
                allow_compaction_edit=True,
                render_on_resize=True,
                auto_flat_tokens=AUTO_FLAT_TOKENS,
                use_query_view_sync=True,
                empty_query_hint_wide=FOOTER_MODEL_EMPTY_WIDE,
                empty_query_hint_narrow=FOOTER_MODEL_EMPTY_NARROW,
                active_query_hint_wide=FOOTER_MODEL_ACTIVE_WIDE,
                active_query_hint_narrow=FOOTER_MODEL_ACTIVE_NARROW,
                flat_empty_hint_wide=FOOTER_FLAT_EMPTY_WIDE,
                flat_empty_hint_narrow=FOOTER_FLAT_EMPTY_NARROW,
                flat_active_hint_wide=FOOTER_FLAT_ACTIVE_WIDE,
                flat_active_hint_narrow=FOOTER_FLAT_ACTIVE_NARROW,
            )
            selected_key = select(
                page,
                bindings=bindings,
                text_resolver=text_resolver,
                extra_text_prompt="名称 档位 (如 deepseek max) · r 重载",
                page_builder=session.current_page,
            )
        final_ui = _load_ui_state(state_file)
        final_catalog = session._catalog or text_state["catalog"]
        if not used_socket:
            final_catalog = PiCatalog.from_picker_snapshot(final_ui["catalog"])

    stepped_keys = set(final_ui.get("stepped_keys") or [])
    if selected_key.startswith("variant:"):
        rest = selected_key.removeprefix("variant:")
        model_key, _, chosen_thinking = rest.rpartition(":")
        chosen = final_catalog.by_key().get(model_key)
        if chosen is None:
            raise ValueError(f"所选模型无效: {selected_key}")
        # Explicit variant selection (e.g. flat view or text "grok xh") overrides lock when different.
        if chosen_thinking:
            locked_clamped = chosen.clamp_thinking(canonical_lock) if canonical_lock else ""
            if not canonical_lock or chosen_thinking != locked_clamped:
                stepped_keys.add(chosen.key)
                final_ui["thinking"][chosen.key] = chosen_thinking
    elif selected_key.startswith("model:"):
        model_key = selected_key.removeprefix("model:")
        chosen = final_catalog.by_key().get(model_key)
        if chosen is None:
            raise ValueError(f"所选模型无效: {model_key}")
        raw_level = final_ui["thinking"].get(chosen.key, chosen.default_thinking)
        chosen_thinking = chosen.clamp_thinking(raw_level)
    else:
        chosen = final_catalog.resolve_identifier(selected_key)
        if chosen is None:
            raise ValueError(f"无法识别所选模型: {selected_key}")
        chosen_thinking = chosen.clamp_thinking(final_ui["thinking"].get(chosen.key, chosen.default_thinking))

    return chosen, chosen_thinking, dict(final_ui["thinking"]), stepped_keys, final_catalog


def _explicit_model_argv(parsed: ParsedArgs) -> list[str]:
    args: list[str] = []
    if parsed.provider:
        args.extend(["--provider", parsed.provider])
    if parsed.model:
        args.extend(["--model", parsed.model])
    if parsed.thinking:
        args.extend(["--thinking", parsed.thinking])
    return args


def launch(
    argv: list[str],
    *,
    launcher_script: Path,
    env: dict[str, str] | None = None,
) -> int:
    base_env = dict(os.environ if env is None else env)
    if argv and argv[0] == "--_picker-helper":
        return handle_helper_command(argv[1:])

    automatic_recovery = base_env.get("AIPANE_AUTO_RESUME", "") == "1"
    exec_env = build_pi_environment(base_env)
    parsed = parse_args(argv)
    binary = native_pi_binary(base_env, launcher_script=launcher_script)

    if is_forbidden_model(parsed.provider, parsed.model):
        raise ValueError("禁止在 Pi 中使用 Antigravity 模型或凭证")

    # 1. Subcommands & meta flags (--help/--version/--list-models/--export/install/...): passthrough.
    if parsed.passthrough:
        os.execve(str(binary), ["pi", *parsed.raw_argv], exec_env)
        return 0

    interactive = (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and not parsed.non_interactive_flag
    )

    # 2. Auto-recovery, explicit --model/-m, native --resume picker, or non-interactive: skip picker.
    if automatic_recovery or parsed.model is not None or parsed.resume_picker or not interactive:
        final_argv = ["pi", *_explicit_model_argv(parsed), *parsed.remaining]
        os.execve(str(binary), final_argv, exec_env)
        return 0

    # 3. Validate one-shot --thinking lock (canonicalize aliases like xh -> xhigh; fail fast on bogus values).
    canonical_lock: str | None = None
    if parsed.thinking is not None:
        canonical_lock = canonical_thinking(parsed.thinking)
        if not canonical_lock:
            raise ValueError(
                f"不支持的思考档位: {parsed.thinking}（可选：{'/'.join(THINKING_ORDER)}）"
            )

    # 4. Load Pi catalog; if no custom models configured, pass straight through to native Pi.
    resolved_agent_dir = resolve_agent_dir(parsed.agent_dir, base_env)
    catalog = load_pi_catalog(resolved_agent_dir, environment=base_env)
    if not catalog.models:
        final_argv = ["pi", *_explicit_model_argv(parsed), *parsed.remaining]
        os.execve(str(binary), final_argv, exec_env)
        return 0

    provider_filter = parsed.provider.strip() if parsed.provider and parsed.provider.strip() else None
    if provider_filter:
        catalog = filter_catalog_by_provider(catalog, provider_filter)

    # 5. Interactive pick path with 3-way preference reconciliation & session recovery.
    picker_state = load_picker_state(cli_agent_dir=parsed.agent_dir, environment=base_env)
    session_model, session_thinking = resolve_session_selection(
        cwd=Path.cwd(),
        agent_dir=resolved_agent_dir,
        settings=catalog.settings,
        parsed=parsed,
        environment=base_env,
    )
    initial_model, thinking_by_model = resolve_default_selection(
        catalog=catalog,
        picker_state=picker_state,
        session_model=session_model,
        session_thinking=session_thinking,
        thinking_lock=canonical_lock,
        environment=base_env,
    )
    chosen, chosen_thinking, updated_thinking, stepped_keys, final_catalog = run_interactive_picker(
        catalog=catalog,
        agent_dir=resolved_agent_dir,
        launcher_script=launcher_script,
        initial_model=initial_model,
        thinking_by_model=thinking_by_model,
        thinking_lock=canonical_lock,
        base_env=base_env,
        provider_filter=provider_filter,
    )
    if is_forbidden_model(chosen.provider, chosen.model_id):
        raise ValueError("禁止在 Pi 中使用 Antigravity 模型或凭证")

    save_picker_state(
        state=picker_state,
        chosen=chosen,
        chosen_thinking=chosen_thinking,
        thinking_map=updated_thinking,
        stepped_keys=stepped_keys,
        catalog=final_catalog,
        thinking_lock=canonical_lock,
        cli_agent_dir=parsed.agent_dir,
        environment=base_env,
    )
    thinking_badge = f" ({chosen.thinking_label(chosen_thinking)})" if chosen_thinking else ""
    ctx_badge = compact_tokens(chosen.context_window)
    print(
        f"启动 {chosen.display_name}{thinking_badge} · {ctx_badge} · {chosen.billing_source}",
        file=sys.stderr,
    )
    final_argv = ["pi", "--provider", chosen.provider, "--model", chosen.model_id]
    if chosen_thinking:
        final_argv.extend(["--thinking", chosen_thinking])
    final_argv.extend(parsed.remaining)
    os.execve(str(binary), final_argv, exec_env)
    return 0

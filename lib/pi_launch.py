"""Unified Pi CLI launcher: local catalog, inline thinking picker, session recovery, env hygiene."""

from __future__ import annotations

import copy
from dataclasses import dataclass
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

from tui_picker import (
    DynamicBindings,
    PickerPage,
    PickerRow,
    PickerServer,
    cell,
    cell_width,
    display_text,
    format_records,
    select,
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

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model_id}"

    @property
    def adjustable(self) -> bool:
        return len(self.thinking_levels) > 1


@dataclass(frozen=True)
class PiCatalog:
    models: tuple[PiModel, ...]
    settings: dict[str, Any]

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


def supported_thinking_levels(model_def: dict[str, Any]) -> tuple[str, ...]:
    """Match Pi 1.8.0 @earendil-works/pi-ai getSupportedThinkingLevels()."""
    if not model_def.get("reasoning"):
        return ()
    tmap = model_def.get("thinkingLevelMap")
    if not isinstance(tmap, dict):
        return ("off", "minimal", "low", "medium", "high")
    levels: list[str] = []
    for level in THINKING_ORDER:
        if level in tmap:
            if tmap[level] is None:
                continue
            levels.append(level)
        elif level not in ("xhigh", "max"):
            levels.append(level)
    return tuple(levels)


def canonical_thinking(value: str | None) -> str:
    if not value or not isinstance(value, str):
        return ""
    return THINKING_ALIASES.get(value.strip().casefold(), "")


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
            levels = supported_thinking_levels(item)
            preferred = per_model_thinking.get(key)
            if not isinstance(preferred, str) or not preferred.strip():
                preferred = global_thinking
            default_thinking = clamp_thinking_level(levels, preferred)
            raw_inputs = item.get("input")
            inputs = tuple(
                str(x).strip()
                for x in (raw_inputs if isinstance(raw_inputs, list) else ["text"])
                if isinstance(x, str) and x.strip()
            ) or ("text",)
            source = billing.get(key) or billing.get(model_id) or provider_label
            try:
                ctx_window = int(item.get("contextWindow") or 0)
            except (TypeError, ValueError):
                ctx_window = 0
            try:
                max_tokens = int(item.get("maxTokens") or 0)
            except (TypeError, ValueError):
                max_tokens = 0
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
                    match = PiModel(
                        provider=match.provider,
                        model_id=match.model_id,
                        display_name=match.display_name,
                        context_window=match.context_window,
                        max_tokens=match.max_tokens,
                        reasoning=match.reasoning,
                        inputs=match.inputs,
                        thinking_levels=match.thinking_levels,
                        default_thinking=clamp_thinking_level(match.thinking_levels, pat_thinking),
                        billing_source=match.billing_source,
                        provider_label=match.provider_label,
                    )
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
            iterator = root.rglob("*.jsonl") if allow_deep else root.glob("*.jsonl")
            matches: list[Path] = []
            try:
                for cand in iterator:
                    if not cand.is_file():
                        continue
                    hdr = _read_session_header(cand)
                    if hdr is None:
                        continue
                    sid = str(hdr.get("id") or "")
                    if sid.casefold() == needle or sid.casefold().startswith(needle):
                        matches.append(cand)
            except OSError:
                continue
            if matches:
                matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return matches[0]
        return None

    if session_id:
        needle = session_id.strip().casefold()
        for root, allow_deep in roots:
            iterator = root.rglob("*.jsonl") if allow_deep else root.glob("*.jsonl")
            try:
                candidates = sorted(
                    (c for c in iterator if c.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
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
                    (c for c in root.glob("*.jsonl") if c.is_file()),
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
    if chosen_thinking:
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
            mem_level = canonical_thinking(raw_mem.get(entry.key))
            if mem_level and mem_level in entry.thinking_levels:
                thinking_by_model[entry.key] = mem_level

    # Respect native in-session thinking drift in settings.json for the settings default model.
    if settings_thinking_changed and settings_model_key in thinking_by_model:
        entry = catalog.by_key().get(settings_model_key)
        if entry is not None and settings_thinking in entry.thinking_levels:
            thinking_by_model[settings_model_key] = settings_thinking

    # Session resume overrides the resumed model's active thinking level.
    if session_model and session_thinking:
        resumed = catalog.resolve_identifier(session_model)
        if resumed is not None and resumed.thinking_levels:
            thinking_by_model[resumed.key] = clamp_thinking_level(resumed.thinking_levels, session_thinking)

    # Explicit --thinking without --model pre-positions every supporting model row.
    if thinking_lock:
        locked = canonical_thinking(thinking_lock)
        if locked:
            for entry in catalog.models:
                if entry.thinking_levels:
                    thinking_by_model[entry.key] = clamp_thinking_level(entry.thinking_levels, locked)

    return chosen, thinking_by_model


def _format_thinking_bar(entry: PiModel, active_level: str, *, wide: bool) -> str:
    if not entry.thinking_levels:
        return "无思考" if wide else "—"
    if not entry.adjustable:
        short = THINKING_SHORT.get(entry.thinking_levels[0], entry.thinking_levels[0])
        return f"固定 ({short})" if wide else f"[{short.upper()}]"
    if not wide:
        short = THINKING_SHORT.get(active_level, active_level)
        return f"[{short.upper()}]"
    parts: list[str] = []
    for level in entry.thinking_levels:
        short = THINKING_SHORT.get(level, level)
        parts.append(f"[{short.upper()}]" if level == active_level else short)
    return " · ".join(parts)


def build_picker_page(
    catalog: PiCatalog,
    *,
    view: str,
    thinking_by_model: dict[str, str],
    default_key: str,
    thinking_lock: str | None = None,
) -> PickerPage:
    view_tag = "全部档位" if view == "flat" else "按模型"
    border_label = f" Pi · 选择模型 · {view_tag} "
    subtitle_parts = ["本次启动使用所选模型", "Ctrl+T 切视图", "Ctrl+R 重载配置"]
    if thinking_lock:
        subtitle_parts.append(f"预置档位 {thinking_lock}")
    subtitle = " · ".join(subtitle_parts)

    rows: list[PickerRow] = []
    default_index = 1

    if view == "flat":
        flat_items: list[tuple[PiModel, str]] = []
        for entry in catalog.models:
            if entry.thinking_levels:
                for lvl in entry.thinking_levels:
                    flat_items.append((entry, lvl))
            else:
                flat_items.append((entry, ""))

        def _flat_label(entry: PiModel, level: str) -> str:
            if not level:
                return entry.display_name
            return f"{entry.display_name} ({level})"

        name_width = min(34, max(20, *(cell_width(_flat_label(e, l)) for e, l in flat_items)))
        source_width = min(24, max(14, *(cell_width(m.billing_source) for m in catalog.models)))
        header_wide = f"{cell('模型 · 档位', name_width)}  {cell('上下文', 6)}  提供方"
        header_narrow = f"{cell('模型 · 档位', 28)}  标记"
        default_active = thinking_by_model.get(default_key, "")

        for idx, (entry, level) in enumerate(flat_items, 1):
            label = _flat_label(entry, level)
            ctx_short = compact_tokens(entry.context_window)
            is_default = entry.key == default_key and (not level or level == default_active)
            badge = "默认" if is_default else ""
            if is_default:
                default_index = idx
            wide = (
                f"{cell(label, name_width)}  {cell(ctx_short, 6)}  "
                f"{cell(entry.billing_source, source_width)}" + (f"  {badge}" if badge else "")
            ).rstrip()
            narrow = f"{cell(label, 28)}" + (f"  {badge}" if badge else "")
            ctx_detail = f"{entry.context_window:,}" if entry.context_window else "未知"
            out_detail = compact_tokens(entry.max_tokens) if entry.max_tokens else "未知"
            level_note = f"思考档位：{level}" if level else "非思考模型"
            details = "\n".join([
                f"{entry.key}  ({entry.display_name})",
                f"{level_note} · 来源：{entry.billing_source}",
                f"上下文 {ctx_detail} tokens · 最大输出 {out_detail} · 输入 {'/'.join(entry.inputs)}",
            ])
            short_lvl = THINKING_SHORT.get(level, level)
            search_tokens = " ".join(filter(None, [
                entry.key,
                entry.model_id,
                entry.display_name,
                entry.provider,
                entry.billing_source,
                level,
                short_lvl,
            ]))
            rows.append(
                PickerRow(
                    key=f"variant:{entry.key}:{level}",
                    wide_summary=wide,
                    narrow_summary=narrow.rstrip(),
                    details=details,
                    search_text=search_tokens,
                    plain_label=label,
                )
            )
    else:
        name_width = min(24, max(16, *(cell_width(m.display_name) for m in catalog.models)))
        max_bar_w = max(
            (
                max(
                    cell_width(_format_thinking_bar(m, lvl, wide=True))
                    for lvl in (m.thinking_levels or ("",))
                )
                for m in catalog.models
            ),
            default=20,
        )
        thinking_width = max(cell_width("思考档位 (Ctrl+H/L)"), min(38, max_bar_w))
        source_width = min(24, max(14, *(cell_width(m.billing_source) for m in catalog.models)))
        header_wide = (
            f"{cell('模型', name_width)}  {cell('思考档位 (Ctrl+H/L)', thinking_width)}  "
            f"{cell('上下文', 6)}  提供方"
        )
        header_narrow = f"{cell('模型', 22)}  {cell('档位', 8)}"

        for idx, entry in enumerate(catalog.models, 1):
            active = thinking_by_model.get(entry.key, entry.default_thinking)
            if entry.thinking_levels and active not in entry.thinking_levels:
                active = clamp_thinking_level(entry.thinking_levels, active)
            badge = "默认" if entry.key == default_key else ""
            if badge:
                default_index = idx
            bar_wide = _format_thinking_bar(entry, active, wide=True)
            bar_narrow = _format_thinking_bar(entry, active, wide=False)
            ctx_short = compact_tokens(entry.context_window)
            wide = (
                f"{cell(entry.display_name, name_width)}  {cell(bar_wide, thinking_width)}  "
                f"{cell(ctx_short, 6)}  {cell(entry.billing_source, source_width)}"
                + (f"  {badge}" if badge else "")
            ).rstrip()
            narrow = (
                f"{cell(entry.display_name, 22)}  {cell(bar_narrow, 8)}"
                + (f"  {badge}" if badge else "")
            ).rstrip()
            ctx_detail = f"{entry.context_window:,}" if entry.context_window else "未知"
            out_detail = compact_tokens(entry.max_tokens) if entry.max_tokens else "未知"
            if entry.adjustable:
                avail = " / ".join(entry.thinking_levels)
                lvl_line = f"可选思考档位：{avail}（Ctrl+H/L 调节）"
            elif entry.thinking_levels:
                lvl_line = f"固定思考档位：{entry.thinking_levels[0]}"
            else:
                lvl_line = "非思考模型（不传递 --thinking）"
            details = "\n".join([
                f"{entry.key}  ({entry.display_name})",
                lvl_line,
                f"上下文 {ctx_detail} · 最大输出 {out_detail} · 输入 {'/'.join(entry.inputs)} · {entry.billing_source}",
            ])
            search_tokens = " ".join([
                entry.key,
                entry.model_id,
                entry.display_name,
                entry.provider,
                entry.billing_source,
                *entry.thinking_levels,
                *(THINKING_SHORT.get(lvl, lvl) for lvl in entry.thinking_levels),
            ])
            plain = f"{entry.display_name} ({active})" if active else entry.display_name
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
        subtitle=subtitle,
        ghost="输入名称或档位，如 deepseek max / grok xh / kimi off",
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

    def _get_catalog(self, *, force_reload: bool = False) -> PiCatalog:
        if self._catalog is None or force_reload:
            loaded = load_pi_catalog(Path(self.ui_state["agent_dir"]), environment=self.env)
            if loaded.models:
                self._catalog = loaded
                for entry in loaded.models:
                    if entry.thinking_levels and entry.key not in self.ui_state["thinking"]:
                        self.ui_state["thinking"][entry.key] = entry.default_thinking
        assert self._catalog is not None
        return self._catalog

    def _build_records(self, *, catalog: PiCatalog, view: str) -> tuple[PickerPage, str]:
        page = build_picker_page(
            catalog,
            view=view,
            thinking_by_model=self.ui_state["thinking"],
            default_key=self.ui_state["default_key"],
            thinking_lock=self.ui_state.get("thinking_lock"),
        )
        return page, format_records(page)

    def _reload_action(self, *, view: str, records: str) -> str:
        raw_records_file = self.ui_state.get("records_file")
        if raw_records_file:
            target = Path(raw_records_file)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(records, encoding="utf-8")
            os.replace(tmp, target)
            return f"reload-sync(cat {shlex.quote(str(target))})"
        helper_cmd = " ".join(shlex.quote(p) for p in self.ui_state["helper_command"])
        state_q = shlex.quote(str(self.state_file))
        return f"reload-sync({helper_cmd} render --state {state_q} --view {view})"

    def render(self, view: str | None = None) -> str:
        target_view = "flat" if view == "flat" else "model"
        catalog = self._get_catalog(force_reload=False)
        _, records = self._build_records(catalog=catalog, view=target_view)
        return records

    def refresh(self) -> str:
        catalog = self._get_catalog(force_reload=True)
        _save_ui_state(self.state_file, self.ui_state)
        view = "flat" if (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ) else "model"
        _, records = self._build_records(catalog=catalog, view=view)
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
        self.ui_state["thinking"][entry.key] = levels[(idx + delta) % len(levels)]
        stepped = self.ui_state.setdefault("stepped_keys", [])
        if entry.key not in stepped:
            stepped.append(entry.key)
        _save_ui_state(self.state_file, self.ui_state)
        Path(self.ui_state["next_pos_file"]).write_text(f"{pos}\n", encoding="utf-8")
        _, records = self._build_records(catalog=catalog, view="model")
        return self._reload_action(view="model", records=records)

    def toggle_view(self, key: str, pos: str, query: str) -> str:
        del pos
        manual_flag = Path(self.ui_state["manual_flat_flag"])
        auto_flag = Path(self.ui_state["auto_flat_flag"])
        next_pos_file = Path(self.ui_state["next_pos_file"])
        currently_flat = manual_flag.exists() or auto_flag.exists()
        catalog = self._get_catalog(force_reload=False)

        if currently_flat:
            manual_flag.unlink(missing_ok=True)
            auto_flag.unlink(missing_ok=True)
            self.ui_state["view"] = "model"
            target_pos = 1
            if key.startswith("variant:"):
                rest = key.removeprefix("variant:")
                model_key, _, level = rest.rpartition(":")
                if model_key in catalog.by_key():
                    if level:
                        self.ui_state["thinking"][model_key] = level
                    for idx, item in enumerate(catalog.models, 1):
                        if item.key == model_key:
                            target_pos = idx
                            break
            _save_ui_state(self.state_file, self.ui_state)
            if not query.strip():
                next_pos_file.write_text(f"{target_pos}\n", encoding="utf-8")
            else:
                next_pos_file.unlink(missing_ok=True)
            label = Path(self.ui_state["family_label_file"]).read_text(encoding="utf-8")
            _, records = self._build_records(catalog=catalog, view="model")
            return self._reload_action(view="model", records=records) + f"+change-border-label({label})"

        manual_flag.write_text("1", encoding="utf-8")
        auto_flag.unlink(missing_ok=True)
        self.ui_state["view"] = "flat"
        target_pos = 1
        if key.startswith("model:"):
            model_key = key.removeprefix("model:")
            pref = self.ui_state["thinking"].get(model_key, "")
            flat_idx = 0
            for item in catalog.models:
                levels = item.thinking_levels or ("",)
                for lvl in levels:
                    flat_idx += 1
                    if item.key == model_key and (not lvl or lvl == pref or not pref):
                        target_pos = flat_idx
                        break
                else:
                    continue
                break
        _save_ui_state(self.state_file, self.ui_state)
        if not query.strip():
            next_pos_file.write_text(f"{target_pos}\n", encoding="utf-8")
        else:
            next_pos_file.unlink(missing_ok=True)
        label = Path(self.ui_state["flat_label_file"]).read_text(encoding="utf-8")
        _, records = self._build_records(catalog=catalog, view="flat")
        return self._reload_action(view="flat", records=records) + f"+change-border-label({label})"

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
        if action == "toggle-view":
            key = parts[1] if len(parts) > 1 else ""
            pos = parts[2] if len(parts) > 2 else "1"
            query = parts[3] if len(parts) > 3 else ""
            return self.toggle_view(key, pos, query)
        if action == "refresh":
            return self.refresh()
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
    if action == "toggle-view":
        key = argv[argv.index("--key") + 1] if "--key" in argv else ""
        pos = argv[argv.index("--pos") + 1] if "--pos" in argv else "1"
        query = argv[argv.index("--query") + 1] if "--query" in argv else ""
        sys.stdout.write(session.toggle_view(key, pos, query))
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
) -> tuple[PiModel, str, dict[str, str], set[str], PiCatalog]:
    page = build_picker_page(
        catalog,
        view="model",
        thinking_by_model=thinking_by_model,
        default_key=initial_model.key,
        thinking_lock=thinking_lock,
    )

    with tempfile.TemporaryDirectory(prefix="pip-") as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = Path(tmp)
        state_file = tmp_dir / "ui-state.json"
        auto_flag = tmp_dir / "auto_flat.flag"
        manual_flag = tmp_dir / "manual_flat.flag"
        family_label_file = tmp_dir / "label_model.txt"
        flat_label_file = tmp_dir / "label_flat.txt"
        next_pos_file = tmp_dir / "next_pos.txt"
        records_file = tmp_dir / "r.dat"
        sock_path = tmp_dir / "s"
        next_pos_file.write_text(f"{page.default_index}\n", encoding="utf-8")
        helper_command = (sys.executable, str(launcher_script), "--_picker-helper")
        ui_state: dict[str, Any] = {
            "view": "model",
            "thinking": dict(thinking_by_model),
            "stepped_keys": [],
            "default_key": initial_model.key,
            "agent_dir": str(agent_dir),
            "thinking_lock": thinking_lock,
            "helper_command": list(helper_command),
            "auto_flat_flag": str(auto_flag),
            "manual_flat_flag": str(manual_flag),
            "family_label_file": str(family_label_file),
            "flat_label_file": str(flat_label_file),
            "next_pos_file": str(next_pos_file),
            "records_file": str(records_file),
        }
        _write_label_files(ui_state)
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
                reloaded = load_pi_catalog(agent_dir, environment=base_env)
                if reloaded.models:
                    text_state["catalog"] = reloaded
                    for entry in reloaded.models:
                        if entry.thinking_levels and entry.key not in ui_state["thinking"]:
                            ui_state["thinking"][entry.key] = entry.default_thinking
                    _save_ui_state(state_file, ui_state)
                cur_cat: PiCatalog = text_state["catalog"]
                return build_picker_page(
                    cur_cat,
                    view="model",
                    thinking_by_model=ui_state["thinking"],
                    default_key=ui_state["default_key"],
                    thinking_lock=thinking_lock,
                )
            tokens = lowered.split()
            if len(tokens) >= 2 or (len(tokens) == 1 and tokens[0] in THINKING_ALIASES):
                cur_cat = text_state["catalog"]
                matches: list[tuple[PiModel, str]] = []
                for entry in cur_cat.models:
                    levels = entry.thinking_levels or ("",)
                    for lvl in levels:
                        short = THINKING_SHORT.get(lvl, lvl)
                        haystack = f"{entry.key} {entry.display_name} {entry.billing_source} {lvl} {short}".casefold()
                        if all(tok in haystack for tok in tokens):
                            matches.append((entry, lvl))
                if len(matches) == 1:
                    chosen_entry, chosen_lvl = matches[0]
                    return f"variant:{chosen_entry.key}:{chosen_lvl}"
            return None

        with PickerServer(session, sock_path, env=base_env) as server:
            bindings = DynamicBindings(
                helper_command=helper_command,
                state_file=state_file,
                auto_flat_flag=auto_flag,
                manual_flat_flag=manual_flag,
                family_label_file=family_label_file,
                flat_label_file=flat_label_file,
                next_pos_file=next_pos_file,
                socket_path=server.socket_path,
                nc_executable=server.nc_executable,
                allow_step=True,
                allow_view_toggle=True,
                allow_route_toggle=False,
                allow_refresh=True,
                empty_query_hint_wide=(
                    "打词直达 (如 deepseek max / grok xh) · Ctrl+J/K 选 · Ctrl+H/L 调档 · Enter 启动 · Esc 取消"
                ),
            )
            selected_key = select(
                page,
                bindings=bindings,
                text_resolver=text_resolver,
                extra_text_prompt="r 重载",
            )
        final_ui = _load_ui_state(state_file)
        final_catalog = session._catalog or text_state["catalog"]

    if selected_key.startswith("variant:"):
        rest = selected_key.removeprefix("variant:")
        model_key, _, chosen_thinking = rest.rpartition(":")
        chosen = final_catalog.by_key().get(model_key)
        if chosen is None:
            raise ValueError(f"所选模型无效: {selected_key}")
    elif selected_key.startswith("model:"):
        model_key = selected_key.removeprefix("model:")
        chosen = final_catalog.by_key().get(model_key)
        if chosen is None:
            raise ValueError(f"所选模型无效: {model_key}")
        raw_level = final_ui["thinking"].get(chosen.key, chosen.default_thinking)
        chosen_thinking = clamp_thinking_level(chosen.thinking_levels, raw_level) if chosen.thinking_levels else ""
    else:
        chosen = final_catalog.resolve_identifier(selected_key)
        if chosen is None:
            raise ValueError(f"无法识别所选模型: {selected_key}")
        chosen_thinking = (
            clamp_thinking_level(chosen.thinking_levels, final_ui["thinking"].get(chosen.key, chosen.default_thinking))
            if chosen.thinking_levels
            else ""
        )

    stepped_keys = set(final_ui.get("stepped_keys") or [])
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

    # 3. Load Pi catalog; if no custom models configured, pass straight through to native Pi.
    resolved_agent_dir = resolve_agent_dir(parsed.agent_dir, base_env)
    catalog = load_pi_catalog(resolved_agent_dir, environment=base_env)
    if not catalog.models:
        final_argv = ["pi", *_explicit_model_argv(parsed), *parsed.remaining]
        os.execve(str(binary), final_argv, exec_env)
        return 0

    # 4. Interactive pick path with 3-way preference reconciliation & session recovery.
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
        thinking_lock=parsed.thinking,
        environment=base_env,
    )
    chosen, chosen_thinking, updated_thinking, stepped_keys, final_catalog = run_interactive_picker(
        catalog=catalog,
        agent_dir=resolved_agent_dir,
        launcher_script=launcher_script,
        initial_model=initial_model,
        thinking_by_model=thinking_by_model,
        thinking_lock=parsed.thinking,
        base_env=base_env,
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
        cli_agent_dir=parsed.agent_dir,
        environment=base_env,
    )
    thinking_badge = f" ({chosen_thinking})" if chosen_thinking else ""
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

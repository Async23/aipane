"""Unified Antigravity CLI launcher: catalog, picker, theme, skills, routes, recovery."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from agy_catalog import (
    Catalog,
    EFFORT_ALIASES,
    EFFORT_SHORT,
    ModelFamily,
    ModelVariant,
    atomic_write_json,
    binary_signature,
    build_catalog,
    fallback_catalog,
    fetch_live_catalog,
    format_quota_for_group,
    is_cache_stale,
    load_cached_catalog,
    load_quota_snapshot,
    model_encodes_effort,
    offline_gemini4_slug,
    quota_group_for_model,
    quota_snapshot_path,
    state_dir,
    try_background_refresh,
)
import agy_sessions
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
    picker_columns,
    reload_action,
    select,
    strip_ansi,
    style_badge,
    style_bold,
    style_dim,
    style_warn,
    write_records_atomic,
)


SUBCOMMANDS = frozenset({
    "acp",
    "agent",
    "agents",
    "changelog",
    "help",
    "install",
    "mcp",
    "mic-serve",
    "models",
    "plugin",
    "plugins",
    "remote-control",
    "update",
})
VALUE_OPTIONS = frozenset({
    "-p",
    "-i",
    "-r",
    "--add-dir",
    "--agent",
    "--conversation",
    "--resume",
    "--effort",
    "--input-format",
    "--json-schema",
    "--log-file",
    "--mode",
    "--model",
    "--output-format",
    "--print",
    "--print-timeout",
    "--project",
    "--prompt",
    "--prompt-interactive",
    "--settings",
    "--route",
    "--aipane-route",
})
PLAN_ENV_UNSET = ("AGY_ADC_AUTH",)
GCP_ENV_UNSET = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "CLOUD_CODE_URL",
)


@dataclass(frozen=True)
class RouteConfig:
    name: str
    label: str
    project: str = ""
    location: str = "global"
    credentials: str = ""
    https_proxy: str = ""
    no_proxy: str = "localhost,127.0.0.1"


@dataclass
class ParsedArgs:
    passthrough: bool
    subcommand: str
    remaining: list[str]
    model: str | None
    effort: str | None
    settings_values: list[str]
    route: str | None
    conversation_id: str | None
    continue_session: bool
    non_interactive_flag: bool
    add_dirs: list[str]


def cli_home(environment: dict[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    return Path(env.get("HOME", str(Path.home()))) / ".gemini/antigravity-cli"


def native_agy_binary(environment: dict[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    override = env.get("AIPANE_AGY_BIN") or env.get("AGY_BIN")
    if override:
        return Path(override).expanduser()
    home_bin = Path(env.get("HOME", str(Path.home()))) / ".local/bin/agy"
    if home_bin.exists():
        return home_bin
    raise FileNotFoundError(f"找不到原生 agy 可执行文件: {home_bin}")


def launch_config_path(environment: dict[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    override = env.get("AIPANE_AGY_LAUNCH_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = Path(env.get("XDG_CONFIG_HOME") or Path(env.get("HOME", str(Path.home()))) / ".config")
    return xdg / "aipane/agy-launch.json"


def load_routes(environment: dict[str, str] | None = None) -> dict[str, RouteConfig]:
    routes: dict[str, RouteConfig] = {
        "plan": RouteConfig(name="plan", label="订阅配额"),
    }
    path = launch_config_path(environment)
    if not path.is_file():
        return routes
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return routes
    raw_routes = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(raw_routes, dict):
        return routes
    gcp = raw_routes.get("gcp")
    if isinstance(gcp, dict) and gcp.get("project") and gcp.get("disabled") is not True:
        routes["gcp"] = RouteConfig(
            name="gcp",
            label=display_text(gcp.get("label") or "GCP 按量"),
            project=str(gcp["project"]).strip(),
            location=str(gcp.get("location") or "global").strip(),
            credentials=str(Path(str(gcp.get("credentials") or "")).expanduser()) if gcp.get("credentials") else "",
            https_proxy=str(gcp.get("https_proxy") or "").strip(),
            no_proxy=str(gcp.get("no_proxy") or "localhost,127.0.0.1").strip(),
        )
    return routes


def parse_args(argv: list[str]) -> ParsedArgs:
    """Single source of truth for Antigravity CLI option & subcommand parsing."""
    remaining: list[str] = []
    model: str | None = None
    effort: str | None = None
    settings_values: list[str] = []
    route: str | None = None
    conversation_id: str | None = None
    continue_session = False
    non_interactive_flag = False
    add_dirs: list[str] = []
    passthrough = False
    subcommand = ""

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            remaining.extend(argv[index:])
            break
        option = arg.split("=", 1)[0]
        if option in ("-h", "--help", "--version"):
            passthrough = True
            remaining.extend(argv[index:])
            break
        if option in VALUE_OPTIONS:
            if "=" in arg:
                value = arg.split("=", 1)[1]
                consumed = [arg]
            else:
                if index + 1 >= len(argv):
                    raise ValueError(f"{option} 后面缺少值")
                value = argv[index + 1]
                consumed = [arg, value]
                index += 1
            if option == "--model":
                model = value
            elif option == "--effort":
                effort = value
            elif option == "--settings":
                settings_values.append(value)
            elif option in ("--route", "--aipane-route"):
                route = value.strip().lower()
            elif option in ("--conversation", "--resume", "-r"):
                conversation_id = value
                remaining.extend(consumed)
            elif option == "--add-dir":
                add_dirs.append(value)
                remaining.extend(consumed)
            else:
                if option in ("-p", "--print", "--prompt"):
                    non_interactive_flag = True
                remaining.extend(consumed)
        elif arg.startswith("-"):
            if arg in ("-c", "--continue"):
                continue_session = True
            remaining.append(arg)
        else:
            # First positional argument selects an agy subcommand.
            passthrough = True
            subcommand = arg
            remaining.extend(argv[index:])
            break
        index += 1

    return ParsedArgs(
        passthrough=passthrough,
        subcommand=subcommand,
        remaining=remaining,
        model=model,
        effort=effort,
        settings_values=settings_values,
        route=route,
        conversation_id=conversation_id,
        continue_session=continue_session,
        non_interactive_flag=non_interactive_flag,
        add_dirs=add_dirs,
    )


def detect_color_scheme(environment: dict[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    light = env.get("AGY_LIGHT_SCHEME", "solarized light")
    dark = env.get("AGY_DARK_SCHEME", "solarized dark")
    appearance = env.get("AGY_APPEARANCE_OVERRIDE")
    if appearance is None:
        try:
            completed = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            appearance = completed.stdout.strip() if completed.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            appearance = ""
    return dark if appearance.strip().lower() == "dark" else light


def load_settings_arg(raw: str) -> dict[str, Any]:
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError as error:
            raise ValueError(f"--settings 不是有效的 JSON: {error}") from error
    else:
        path = Path(raw).expanduser()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"无法读取 --settings 文件 {path}: {error}") from error
    if not isinstance(data, dict):
        raise ValueError("--settings 必须是 JSON 对象")
    return data


def deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dict(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def compose_settings(
    *,
    scheme: str,
    route_cfg: RouteConfig,
    user_settings_list: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deep-merge monoid: Theme (+) Route (+) UserSettings."""
    result: dict[str, Any] = {"colorScheme": scheme}
    if route_cfg.name == "gcp" and route_cfg.project:
        result = deep_merge_dict(
            result,
            {
                "modelProvider": "",
                "gcp": {
                    "project": route_cfg.project,
                    "location": route_cfg.location or "global",
                },
            },
        )
    for layer in user_settings_list:
        result = deep_merge_dict(result, layer)
    return result


def build_route_environment(
    route_cfg: RouteConfig,
    base_env: dict[str, str],
) -> tuple[dict[str, str], list[str]]:
    """Return (env_for_agy, extra_agy_args_for_models_query)."""
    env = dict(base_env)
    env["AIPANE_AGY_ROUTE"] = route_cfg.name
    if route_cfg.name == "gcp":
        for key in GCP_ENV_UNSET:
            env.pop(key, None)
        env["AGY_ADC_AUTH"] = "true"
        if route_cfg.credentials:
            env["GOOGLE_APPLICATION_CREDENTIALS"] = route_cfg.credentials
        if route_cfg.project:
            env["GOOGLE_CLOUD_PROJECT"] = route_cfg.project
            env["GOOGLE_CLOUD_QUOTA_PROJECT"] = route_cfg.project
        if route_cfg.location:
            env["GOOGLE_CLOUD_LOCATION"] = route_cfg.location
        if route_cfg.https_proxy:
            env.setdefault("HTTPS_PROXY", route_cfg.https_proxy)
            env.setdefault("HTTP_PROXY", env["HTTPS_PROXY"])
        if route_cfg.no_proxy:
            env.setdefault("NO_PROXY", route_cfg.no_proxy)
        settings = json.dumps(
            {
                "modelProvider": "",
                "gcp": {"project": route_cfg.project, "location": route_cfg.location or "global"},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return env, ["--settings", settings]

    for key in PLAN_ENV_UNSET:
        env.pop(key, None)
    return env, []


def inherit_skill_dirs(
    cwd: Path,
    home: Path,
    explicit_add_dirs: list[str],
) -> list[str]:
    """Return missing parent directories (nearest first, up to HOME) with .agents/skills."""
    resolved_home = home.resolve()
    resolved_cwd = cwd.resolve()
    existing = set()
    for raw in explicit_add_dirs:
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = resolved_cwd / candidate
        try:
            existing.add(candidate.resolve())
        except OSError:
            existing.add(candidate)

    inherited: list[str] = []
    current = resolved_cwd
    while current != resolved_home and current.is_relative_to(resolved_home):
        current = current.parent
        if (current / ".agents" / "skills").is_dir() and current not in existing:
            inherited.extend(["--add-dir", str(current)])
            existing.add(current)
    return inherited


def read_agy_settings(environment: dict[str, str] | None = None) -> dict[str, Any]:
    path = cli_home(environment) / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def picker_state_path(environment: dict[str, str] | None = None) -> Path:
    return state_dir(environment) / "picker-state.json"


def load_picker_state(environment: dict[str, str] | None = None) -> dict[str, Any]:
    path = picker_state_path(environment)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == 1:
            return data
    except (OSError, ValueError):
        pass
    return {
        "version": 1,
        "last_route": "plan",
        "last_model_by_route": {},
        "effort_by_family": {},
        "last_seen_settings_model": "",
    }


def save_picker_state(
    *,
    state: dict[str, Any],
    route: str,
    variant: ModelVariant,
    settings_model: str,
    environment: dict[str, str] | None = None,
) -> None:
    updated = copy.deepcopy(state)
    updated["version"] = 1
    updated["last_route"] = route
    by_route = updated.setdefault("last_model_by_route", {})
    if not isinstance(by_route, dict):
        by_route = {}
        updated["last_model_by_route"] = by_route
    by_route[route] = variant.slug
    by_family = updated.setdefault("effort_by_family", {})
    if not isinstance(by_family, dict):
        by_family = {}
        updated["effort_by_family"] = by_family
    if variant.variant_label and variant.variant_label != "fixed":
        by_family[f"{route}:{variant.family}"] = variant.variant_label
    updated["last_seen_settings_model"] = settings_model
    updated["updated_at"] = time.time()
    try:
        atomic_write_json(picker_state_path(environment), updated)
    except OSError as error:
        print(
            f"aipane-agy-launch: 无法记住本次选择（{error}）；仍使用 {variant.slug} 启动",
            file=sys.stderr,
        )


def resolve_continue_conversation_id(cwd: Path, environment: dict[str, str] | None = None) -> str | None:
    path = cli_home(environment) / "cache/last_conversations.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    target = str(cwd.resolve())
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str) and agy_sessions.SID.fullmatch(value):
            try:
                if str(Path(key).resolve()) == target:
                    return value
            except OSError:
                if key == target:
                    return value
    return None


@dataclass(frozen=True)
class SessionModel:
    model: str = ""
    route: str = ""
    effort: str = ""


def resolve_session_model(sid: str, environment: dict[str, str] | None = None) -> SessionModel:
    """Use the selected session's binding, then the last recorded planner response."""
    if not sid or not agy_sessions.SID.fullmatch(sid):
        return SessionModel()
    home = cli_home(environment)
    binding = agy_sessions._read(agy_sessions.session_path(sid, home, environment)) or {}
    resolved_home = str(home.resolve())
    if binding.get("session_id", sid) != sid or binding.get("home", resolved_home) != resolved_home:
        binding = {}
    route = binding.get("route")
    route = route.strip() if isinstance(route, str) else ""
    model = binding.get("model")
    if isinstance(model, str) and model.strip():
        effort = binding.get("effort")
        return SessionModel(model.strip(), route, effort.strip() if isinstance(effort, str) else "")
    transcript = home / "brain" / sid / ".system_generated/logs/transcript.jsonl"
    try:
        with transcript.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            limit = 4 * 1024 * 1024
            stream.seek(max(0, size - limit))
            if size > limit:
                stream.readline()
            lines = stream.read().splitlines()
        for raw_line in reversed(lines):
            try:
                step = json.loads(raw_line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE":
                continue
            candidate = step.get("model")
            if isinstance(candidate, str) and candidate.strip():
                return SessionModel(candidate.strip(), route)
    except OSError:
        pass
    return SessionModel(route=route)


def resume_variant(catalog: Catalog, saved: SessionModel, effort_override: str | None) -> ModelVariant | None:
    """Require an exact match. The picker's family default can silently change effort."""
    if catalog.source == "fallback":
        return None
    variant = catalog.resolve_identifier(saved.model)
    effort = _canonical_effort_lock(effort_override or saved.effort)
    if not effort:
        return variant
    if variant and not effort_override:
        return variant if variant.effort == effort else None
    family = variant.family if variant else saved.model
    match = catalog.resolve_family_and_effort(family, effort)
    if not match and not variant:
        match = catalog.resolve_identifier(f"{saved.model}-{effort}")
    return match if match and match.effort == effort else None


def get_catalog_for_route(
    binary: Path,
    route_cfg: RouteConfig,
    *,
    base_env: dict[str, str],
    settings_model: str = "",
    remembered_slug: str = "",
    force_refresh: bool = False,
    allow_background_refresh: bool = True,
    launcher_script: Path | None = None,
    quiet: bool = False,
) -> Catalog:
    sig = binary_signature(binary)
    cached = load_cached_catalog(route_cfg.name, environment=base_env)
    route_env, extra_args = build_route_environment(route_cfg, base_env)

    if not force_refresh and cached is not None:
        if allow_background_refresh and launcher_script is not None and is_cache_stale(cached, sig):
            try_background_refresh(launcher_script, route=route_cfg.name, environment=base_env)
        return cached

    if not quiet and not force_refresh and sys.stderr.isatty():
        print(f"正在拉取 Antigravity 模型列表（{route_cfg.label}）…", file=sys.stderr, flush=True)
    try:
        return fetch_live_catalog(
            binary,
            route=route_cfg.name,
            extra_args=extra_args,
            env=route_env,
            environment_for_cache=base_env,
            persist=True,
            reuse_fresh_cache=not force_refresh,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if cached is not None:
            if not quiet:
                print(
                    f"aipane-agy-launch: 在线刷新失败（{error}），继续使用本地缓存",
                    file=sys.stderr,
                )
            return Catalog(
                route=cached.route,
                fetched_at=cached.fetched_at,
                binary_signature=cached.binary_signature,
                variants=cached.variants,
                families=cached.families,
                source="stale-cache",
            )
        if not quiet:
            print(
                f"aipane-agy-launch: 无法获取模型列表（{error}），使用保底目录",
                file=sys.stderr,
            )
        return fallback_catalog(
            route_cfg.name,
            settings_model=settings_model,
            remembered_slug=remembered_slug,
            binary_sig=sig,
        )


_QUOTA_ZERO_RE = re.compile(r"(?:^|[\s/周])0%")


def _canonical_effort_lock(effort_lock: str | None) -> str | None:
    if not effort_lock or not isinstance(effort_lock, str):
        return None
    cleaned = effort_lock.strip().casefold()
    if not cleaned:
        return None
    return EFFORT_ALIASES.get(cleaned, cleaned)


def _apply_effort_lock(
    catalog: Catalog,
    route_name: str,
    efforts: dict[str, str],
    effort_lock: str | None,
    *,
    overwrite_existing: bool = True,
) -> None:
    canonical_lock = _canonical_effort_lock(effort_lock)
    if not canonical_lock:
        return
    for family in catalog.families:
        fam_key = f"{route_name}:{family.name}"
        if not overwrite_existing and fam_key in efforts:
            continue
        for variant in family.variants:
            if variant.effort == canonical_lock or variant.variant_label.casefold() == canonical_lock:
                efforts[fam_key] = variant.variant_label
                break


def _format_effort_bar(
    family: ModelFamily,
    active_label: str,
    *,
    wide: bool,
    max_width: int | None = None,
    color: bool = True,
) -> str:
    if not family.adjustable:
        effort = family.variants[0].effort
        if effort:
            short = EFFORT_SHORT.get(effort, effort)
            fixed_label = "固定" if wide else f"固定({short})"
            return format_effort_bar(
                [effort],
                effort,
                wide=wide,
                short_map=EFFORT_SHORT,
                fixed_label=fixed_label,
                max_width=max_width,
                color=color,
            )
        return format_effort_bar(
            [],
            "",
            wide=wide,
            short_map=EFFORT_SHORT,
            fixed_label="固定",
            max_width=max_width,
            color=color,
        )
    levels = [variant.variant_label for variant in family.variants]
    return format_effort_bar(
        levels,
        active_label,
        wide=wide,
        short_map=EFFORT_SHORT,
        fixed_label="固定",
        max_width=max_width,
        color=color,
    )


def _style_quota_cell(q_compact: str, *, color: bool) -> str:
    if not q_compact:
        return style_dim("—", color=color)
    if "待刷新" in q_compact or _QUOTA_ZERO_RE.search(q_compact):
        return style_warn(q_compact, color=color)
    return style_dim(q_compact, color=color)


def _catalog_freshness_note(catalog: Catalog, now: float) -> str:
    if catalog.source == "fallback":
        return "离线保底目录（Ctrl+R 同步）"
    if catalog.source == "stale-cache":
        return "离线缓存（Ctrl+R 重试）"
    if catalog.fetched_at <= 0:
        return ""
    age = max(0.0, now - catalog.fetched_at)
    if age < 60:
        return "刚同步"
    if age < 3600:
        return f"{int(age // 60)}m 前同步"
    return f"{int(age // 3600)}h 前同步"


def _picker_subtitles(effort_lock: str | None) -> tuple[str, str]:
    canonical = _canonical_effort_lock(effort_lock)
    if canonical:
        return (
            f"预置档位 {canonical} · ←/→ 可随时调整",
            f"预置档位 {canonical}",
        )
    return (
        "多词按模型筛选，加档位词自动展开",
        "输入筛选，加档位自动展开",
    )


def _variant_match_tokens(variant: ModelVariant) -> set[str]:
    tokens: set[str] = set()
    if variant.effort:
        tokens.add(variant.effort.casefold())
        short = EFFORT_SHORT.get(variant.effort)
        if short:
            tokens.add(short.casefold())
        for alias, canon in EFFORT_ALIASES.items():
            if canon == variant.effort:
                tokens.add(alias.casefold())
    if variant.variant_label and variant.variant_label != "fixed":
        lbl = variant.variant_label.casefold()
        tokens.add(lbl)
        short = EFFORT_SHORT.get(lbl)
        if short:
            tokens.add(short.casefold())
    return tokens


def _collect_auto_flat_tokens(catalogs: list[Catalog]) -> tuple[str, ...]:
    tokens: list[str] = list(EFFORT_ALIASES.keys())
    seen = set(tokens)
    for catalog in catalogs:
        for variant in catalog.variants:
            if variant.variant_label and variant.variant_label != "fixed":
                lbl = variant.variant_label.casefold()
                if lbl not in seen:
                    seen.add(lbl)
                    tokens.append(lbl)
    return tuple(tokens)


def _should_auto_flat(catalog: Catalog, query: str) -> bool:
    """Expand to flat only when a multi-word query targets an actual effort/variant tag."""
    tokens = query.strip().casefold().split()
    if len(tokens) < 2:
        return False
    # If every token matches a family name directly (e.g. "claude opus", "gemini 4 neon",
    # "gemini 3.8 flash", "gemini carbon"), keep family view so ←/→ stepping stays active.
    for family in catalog.families:
        fam_lower = family.name.casefold()
        if all(tok in fam_lower for tok in tokens):
            return False
    for family in catalog.families:
        if not family.adjustable:
            continue
        fam_lower = family.name.casefold()
        for variant in family.variants:
            v_tokens = _variant_match_tokens(variant)
            slug_lower = variant.slug.casefold()
            for idx, tok in enumerate(tokens):
                if tok not in v_tokens:
                    continue
                others = [t for i, t in enumerate(tokens) if i != idx]
                if all(t in fam_lower or t in slug_lower for t in others):
                    return True
    return False


def _filtered_pos(page: PickerPage, target_key: str, query: str) -> int:
    """Compute 1-based fzf position of target_key under --exact --no-sort filtering."""
    tokens = query.strip().casefold().split()
    if not tokens:
        for idx, row in enumerate(page.rows, 1):
            if row.key == target_key:
                return idx
        return page.default_index
    matched_pos = 0
    for row in page.rows:
        haystack = f"{strip_ansi(row.wide_summary)} {row.search_text}".casefold()
        if all(tok in haystack for tok in tokens):
            matched_pos += 1
            if row.key == target_key:
                return matched_pos
    return 1


def build_picker_page(
    catalog: Catalog,
    *,
    route_cfg: RouteConfig,
    view: str,
    efforts: dict[str, str],
    default_slug: str,
    quota_snapshot: dict[str, Any] | None,
    has_multiple_routes: bool,
    scheme: str,
    effort_lock: str | None = None,
    columns: int | None = None,
    color: bool | None = None,
) -> PickerPage:
    del has_multiple_routes
    use_color = color_enabled() if color is None else color
    term_columns = shutil.get_terminal_size().columns if columns is None else columns
    now = time.time()
    freshness = _catalog_freshness_note(catalog, now)
    view_tag = "全部变体" if view == "flat" else "模型家族"
    border_label = f" Antigravity · {route_cfg.label} · {view_tag} "
    subtitle, subtitle_narrow = _picker_subtitles(effort_lock)

    rows: list[PickerRow] = []
    default_index = 1
    badge_column = (4, ("标记", "默认"))

    # Show the quota column only on plan route when at least one row has a quota readout.
    quota_cache: dict[str, tuple[str, str]] = {}
    if route_cfg.name == "plan" and quota_snapshot:
        for group in ("gemini", "3p", "argon"):
            quota_cache[group] = format_quota_for_group(group, quota_snapshot, now=now)

    def _quota_for(display_name: str) -> tuple[str, str]:
        if route_cfg.name != "plan":
            return "", f"按量计费 · GCP {route_cfg.project} ({route_cfg.location})"
        group = quota_group_for_model(display_name)
        return quota_cache.get(group, ("", ""))

    if view == "flat":
        effective_default = catalog.resolve_identifier(default_slug) or catalog.variants[0]
        effective_default_slug = effective_default.slug
        flat_rows = [(variant, *_quota_for(variant.display_name)) for variant in catalog.variants]
        quotas = [quota for _, quota, _ in flat_rows]
        quota_column = (8, ["配额余量", *quotas] if any(quotas) else [])
        name_column = (20, ["模型变体", *(v.display_name for v in catalog.variants)])
        _, quota_width, name_width = fit_columns(
            term_columns, badge_column, quota_column, name_column,
        )
        _, narrow_name_w = fit_columns(term_columns, badge_column, name_column, compact=True)
        if quota_width:
            header_wide = f"{cell('模型变体', name_width)}  {cell('配额余量', quota_width)}  标记"
        else:
            header_wide = f"{cell('模型变体', name_width)}  标记"
        header_narrow = f"{cell('模型变体', narrow_name_w)}  标记"

        for idx, (variant, q_compact, q_detail) in enumerate(flat_rows, 1):
            is_default = variant.slug == effective_default_slug
            if is_default:
                default_index = idx
            badge = style_badge("默认", color=use_color) if is_default else ""
            suffix = variant.display_name[len(variant.family):]
            badge_suffix = f"  {badge}" if badge else ""
            wide = cell(variant.family, name_width, suffix=suffix)
            if quota_width:
                q_styled = _style_quota_cell(q_compact, color=use_color)
                wide += f"  {cell(q_styled, quota_width)}"
            wide = (wide + badge_suffix).rstrip()
            narrow = (cell(variant.family, narrow_name_w, suffix=suffix) + badge_suffix).rstrip()
            meta_parts = [f"主题 {scheme}"]
            if freshness:
                meta_parts.append(freshness)
            detail_lines = [
                f"{style_bold(variant.display_name, color=use_color)}  {style_dim(variant.slug, color=use_color)}",
                q_detail or f"路由：{route_cfg.label}",
                style_dim(" · ".join(meta_parts), color=use_color),
            ]
            short_effort = EFFORT_SHORT.get(variant.variant_label, variant.variant_label)
            search_tokens = " ".join(
                part
                for part in (
                    variant.slug,
                    variant.display_name,
                    variant.family,
                    variant.variant_label,
                    short_effort,
                    q_compact,
                )
                if part
            )
            rows.append(
                PickerRow(
                    key=f"slug:{variant.slug}",
                    wide_summary=wide,
                    narrow_summary=narrow,
                    details="\n".join(detail_lines),
                    search_text=search_tokens,
                    plain_label=variant.display_name,
                )
            )
    else:
        default_variant = catalog.resolve_identifier(default_slug)
        default_family = default_variant.family if default_variant else catalog.families[0].name
        resolved_rows: list[tuple[ModelFamily, ModelVariant, str, str]] = []
        for family in catalog.families:
            fam_key = f"{route_cfg.name}:{family.name}"
            preferred_label = efforts.get(fam_key, "")
            active_variant = family.variants[0]
            if preferred_label:
                for candidate in family.variants:
                    if candidate.variant_label == preferred_label or candidate.effort == preferred_label:
                        active_variant = candidate
                        break
            else:
                active_variant = next(
                    (v for v in family.variants if v.slug == family.default_variant_slug),
                    family.variants[0],
                )
            q_compact, q_detail = _quota_for(active_variant.display_name)
            resolved_rows.append((family, active_variant, q_compact, q_detail))

        quotas = [quota for _, _, quota, _ in resolved_rows]
        quota_column = (8, ["配额余量", *quotas] if any(quotas) else [])
        name_column = (16, ["模型家族", *(f.name for f in catalog.families)])
        wide_bars = ["推理档位 (←/→)", *(
            _format_effort_bar(f, v.variant_label, wide=True, color=False)
            for f, v, _, _ in resolved_rows
        )]
        narrow_bars = ["档位", *(
            _format_effort_bar(f, v.variant_label, wide=False, color=False)
            for f, v, _, _ in resolved_rows
        )]
        min_effort = max(cell_width("推理档位 (←/→)"), max(map(cell_width, narrow_bars)))
        _, quota_width, name_width, effort_width = fit_columns(
            term_columns, badge_column, quota_column, name_column, (min_effort, wide_bars),
        )
        _, narrow_effort_w, narrow_name_w = fit_columns(
            term_columns, badge_column, (8, narrow_bars), name_column, compact=True,
        )
        if quota_width:
            header_wide = (
                f"{cell('模型家族', name_width)}  {cell('推理档位 (←/→)', effort_width)}  "
                f"{cell('配额余量', quota_width)}  标记"
            )
        else:
            header_wide = f"{cell('模型家族', name_width)}  {cell('推理档位 (←/→)', effort_width)}  标记"
        header_narrow = f"{cell('模型家族', narrow_name_w)}  {cell('档位', narrow_effort_w)}  标记"

        for idx, (family, active_variant, q_compact, q_detail) in enumerate(resolved_rows, 1):
            is_default = family.name == default_family
            if is_default:
                default_index = idx
            badge = style_badge("默认", color=use_color) if is_default else ""
            bar_wide = _format_effort_bar(
                family,
                active_variant.variant_label,
                wide=True,
                max_width=effort_width,
                color=use_color,
            )
            bar_narrow = _format_effort_bar(
                family,
                active_variant.variant_label,
                wide=False,
                max_width=narrow_effort_w,
                color=use_color,
            )
            if quota_width:
                q_styled = _style_quota_cell(q_compact, color=use_color)
                wide = (
                    f"{cell(family.name, name_width)}  {cell(bar_wide, effort_width)}  "
                    f"{cell(q_styled, quota_width)}" + (f"  {badge}" if badge else "")
                ).rstrip()
            else:
                wide = (
                    f"{cell(family.name, name_width)}  {cell(bar_wide, effort_width)}"
                    + (f"  {badge}" if badge else "")
                ).rstrip()
            narrow = (
                f"{cell(family.name, narrow_name_w)}  {cell(bar_narrow, narrow_effort_w)}"
                + (f"  {badge}" if badge else "")
            ).rstrip()

            avail_short = " / ".join(
                EFFORT_SHORT.get(v.variant_label, v.variant_label) for v in family.variants
            )
            meta_parts = [
                f"可选：{avail_short}" if family.adjustable else "固定配置（不可调档）",
                scheme,
            ]
            if freshness:
                meta_parts.append(freshness)
            detail_lines = [
                f"{style_bold(active_variant.display_name, color=use_color)}  {style_dim(active_variant.slug, color=use_color)}",
                q_detail or f"路由：{route_cfg.label}",
                style_dim(" · ".join(meta_parts), color=use_color),
            ]
            search_tokens = " ".join([
                family.name,
                active_variant.slug,
                q_compact,
                *(v.slug for v in family.variants),
                *(v.variant_label for v in family.variants),
                *(EFFORT_SHORT.get(v.variant_label, v.variant_label) for v in family.variants),
            ])
            rows.append(
                PickerRow(
                    key=f"family:{family.name}",
                    wide_summary=wide,
                    narrow_summary=narrow,
                    details="\n".join(detail_lines),
                    search_text=search_tokens,
                    plain_label=active_variant.display_name,
                )
            )

    return PickerPage(
        header_wide=header_wide,
        header_narrow=header_narrow,
        rows=tuple(rows),
        default_index=default_index,
        border_label=border_label,
        subtitle=subtitle,
        subtitle_narrow=subtitle_narrow,
        ghost="名称或档位，如 neon xh",
    )


def _write_label_files(ui_state: dict[str, Any], route_cfg: RouteConfig) -> None:
    Path(ui_state["family_label_file"]).write_text(
        f" Antigravity · {route_cfg.label} · 模型家族 ",
        encoding="utf-8",
    )
    Path(ui_state["flat_label_file"]).write_text(
        f" Antigravity · {route_cfg.label} · 全部变体 ",
        encoding="utf-8",
    )


def _load_ui_state(state_file: Path) -> dict[str, Any]:
    return json.loads(state_file.read_text(encoding="utf-8"))


def _save_ui_state(state_file: Path, ui_state: dict[str, Any]) -> None:
    atomic_write_json(state_file, ui_state)


_PickerServer = PickerServer


class _PickerSession:
    """Shared state machine for both the warm socket server and subprocess helper."""

    def __init__(
        self,
        *,
        state_file: Path,
        ui_state: dict[str, Any],
        routes: dict[str, RouteConfig],
        env: dict[str, str],
        catalogs: dict[str, Catalog] | None = None,
        quota_snapshot: dict[str, Any] | None = None,
        quota_mtime_ns: int | None = None,
    ) -> None:
        self.state_file = state_file
        self.ui_state = ui_state
        self.routes = routes
        self.env = env
        self.catalogs: dict[str, Catalog] = dict(catalogs or {})
        self._quota_mtime_ns = quota_mtime_ns
        self._quota_snapshot = quota_snapshot
        self._quota_loaded = quota_snapshot is not None or quota_mtime_ns is not None

    def _route_cfg(self) -> RouteConfig:
        return self.routes.get(self.ui_state["route"]) or self.routes["plan"]

    def _use_color(self) -> bool:
        return color_enabled(self.env)

    def _launcher_script(self) -> Path | None:
        raw = self.ui_state.get("launcher_script")
        return Path(raw) if isinstance(raw, str) and raw else None

    def _current_quota(self) -> dict[str, Any] | None:
        qpath = quota_snapshot_path(self.env)
        try:
            mtime_ns: int | None = qpath.stat().st_mtime_ns
        except OSError:
            mtime_ns = None
        if not self._quota_loaded or mtime_ns != self._quota_mtime_ns:
            self._quota_snapshot = load_quota_snapshot(self.env) if mtime_ns is not None else None
            self._quota_mtime_ns = mtime_ns
            self._quota_loaded = True
        return self._quota_snapshot

    def _catalog(self, route_cfg: RouteConfig, *, force_refresh: bool = False) -> Catalog:
        if not force_refresh:
            if route_cfg.name in self.catalogs:
                return self.catalogs[route_cfg.name]
            snapshot = self.ui_state.get("catalogs", {}).get(route_cfg.name)
            if snapshot is not None:
                return build_catalog(**snapshot)
        catalog = get_catalog_for_route(
            Path(self.ui_state["binary"]),
            route_cfg,
            base_env=self.env,
            settings_model=self.ui_state.get("settings_model", ""),
            remembered_slug=self.ui_state.get("default_by_route", {}).get(route_cfg.name, ""),
            force_refresh=force_refresh,
            allow_background_refresh=not force_refresh,
            launcher_script=self._launcher_script(),
            quiet=True,
        )
        self._remember_catalog(catalog)
        return catalog

    def _remember_catalog(self, catalog: Catalog) -> None:
        self.catalogs[catalog.route] = catalog
        if "catalogs" in self.ui_state:
            self.ui_state["catalogs"][catalog.route] = {
                "raw_rows": [(v.slug, v.display_name) for v in catalog.variants],
                "route": catalog.route,
                "fetched_at": catalog.fetched_at,
                "binary_sig": catalog.binary_signature,
                "source": catalog.source,
            }
            _save_ui_state(self.state_file, self.ui_state)

    def current_page(
        self,
        view: str | None = None,
        *,
        route_cfg: RouteConfig | None = None,
        catalog: Catalog | None = None,
        columns: int | None = None,
    ) -> PickerPage:
        active_route = route_cfg or self._route_cfg()
        target_view = view or self.ui_state["view"]
        active_catalog = catalog if catalog is not None else self._catalog(active_route, force_refresh=False)
        return build_picker_page(
            active_catalog,
            route_cfg=active_route,
            view=target_view,
            efforts=self.ui_state["efforts"],
            default_slug=self.ui_state["default_by_route"].get(active_route.name, ""),
            quota_snapshot=self._current_quota(),
            has_multiple_routes=len(self.routes) > 1,
            scheme=self.ui_state["scheme"],
            effort_lock=self.ui_state.get("effort_lock"),
            color=self._use_color(),
            columns=picker_columns() if columns is None else columns,
        )

    def _build_records(self, *, route_cfg: RouteConfig, catalog: Catalog, view: str) -> tuple[PickerPage, str]:
        columns = picker_columns()
        page = self.current_page(view, route_cfg=route_cfg, catalog=catalog, columns=columns)
        pad_width = max(SEARCH_PAD_WIDTH, columns + 40)
        return page, format_records(page, search_pad_width=pad_width, color=self._use_color())

    def _reload_action(
        self,
        *,
        records: str,
        pos: int | str | None = None,
        border_label: str | None = None,
        header: str | None = None,
    ) -> str:
        target = Path(self.ui_state["records_file"])
        write_records_atomic(target, records)
        return reload_action(target, pos=pos, border_label=border_label, header=header)

    def render(self, view: str | None = None) -> str:
        route_cfg = self._route_cfg()
        target_view = view or self.ui_state["view"]
        catalog = self._catalog(route_cfg, force_refresh=False)
        _, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view=target_view)
        return records

    def refresh(self) -> str:
        route_cfg = self._route_cfg()
        catalog = self._catalog(route_cfg, force_refresh=True)
        effort_lock = self.ui_state.get("effort_lock")
        if effort_lock:
            _apply_effort_lock(
                catalog,
                route_cfg.name,
                self.ui_state["efforts"],
                effort_lock,
                overwrite_existing=False,
            )
            _save_ui_state(self.state_file, self.ui_state)
        view = "flat" if (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ) else "family"
        _, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view=view)
        return records

    def step(self, key: str, delta: int, pos: str) -> str:
        if not key.startswith("family:"):
            return ""
        if (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ):
            return ""
        route_cfg = self._route_cfg()
        family_name = key.removeprefix("family:")
        catalog = self._catalog(route_cfg, force_refresh=False)
        family = catalog.by_family().get(family_name)
        if family is None or not family.adjustable:
            return ""
        fam_key = f"{route_cfg.name}:{family.name}"
        current_label = self.ui_state["efforts"].get(fam_key, "")
        labels = [v.variant_label for v in family.variants]
        if current_label in labels:
            idx = labels.index(current_label)
        else:
            default_v = next(
                (v for v in family.variants if v.slug == family.default_variant_slug),
                family.variants[0],
            )
            idx = labels.index(default_v.variant_label)
        next_idx = max(0, min(len(labels) - 1, idx + delta))
        if next_idx == idx:
            return ""
        next_label = labels[next_idx]
        self.ui_state["efforts"][fam_key] = next_label
        _save_ui_state(self.state_file, self.ui_state)
        _, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view="family")
        return self._reload_action(records=records, pos=pos)

    def sync_query(self, key: str, pos: str, query: str) -> str:
        del pos
        manual_flag = Path(self.ui_state["manual_flat_flag"])
        if manual_flag.exists():
            return ""
        auto_flag = Path(self.ui_state["auto_flat_flag"])
        route_cfg = self._route_cfg()
        catalog = self._catalog(route_cfg, force_refresh=False)
        want_flat = _should_auto_flat(catalog, query)

        q_norm = " ".join(query.strip().casefold().split())
        suppressed = str(self.ui_state.get("suppress_auto_flat_query") or "")
        if suppressed:
            if q_norm and suppressed.startswith(q_norm):
                want_flat = False
            else:
                self.ui_state["suppress_auto_flat_query"] = ""
                _save_ui_state(self.state_file, self.ui_state)

        currently_auto_flat = auto_flag.exists()
        if want_flat and not currently_auto_flat:
            auto_flag.write_text("1", encoding="utf-8")
            self.ui_state["view"] = "flat"
            _save_ui_state(self.state_file, self.ui_state)
            label = Path(self.ui_state["flat_label_file"]).read_text(encoding="utf-8")
            _, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view="flat")
            return self._reload_action(records=records, pos=1, border_label=label)

        if not want_flat and currently_auto_flat:
            auto_flag.unlink(missing_ok=True)
            self.ui_state["view"] = "family"
            _save_ui_state(self.state_file, self.ui_state)
            label = Path(self.ui_state["family_label_file"]).read_text(encoding="utf-8")
            page, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view="family")
            target_pos = page.default_index
            if query.strip():
                target_key = ""
                if key.startswith("slug:"):
                    variant = catalog.resolve_identifier(key.removeprefix("slug:"))
                    if variant is not None:
                        target_key = f"family:{variant.family}"
                target_pos = _filtered_pos(page, target_key, query) if target_key else 1
            return self._reload_action(records=records, pos=target_pos, border_label=label)

        return ""

    def toggle_view(self, key: str, pos: str, query: str) -> str:
        del pos
        route_cfg = self._route_cfg()
        manual_flag = Path(self.ui_state["manual_flat_flag"])
        auto_flag = Path(self.ui_state["auto_flat_flag"])
        currently_auto = auto_flag.exists() and not manual_flag.exists()
        currently_flat = manual_flag.exists() or auto_flag.exists()
        catalog = self._catalog(route_cfg, force_refresh=False)
        if currently_flat:
            manual_flag.unlink(missing_ok=True)
            auto_flag.unlink(missing_ok=True)
            self.ui_state["view"] = "family"
            if currently_auto and query.strip():
                self.ui_state["suppress_auto_flat_query"] = " ".join(query.strip().casefold().split())
            else:
                self.ui_state["suppress_auto_flat_query"] = ""
            target_key = ""
            if key.startswith("slug:"):
                v = catalog.resolve_identifier(key.removeprefix("slug:"))
                if v is not None:
                    self.ui_state["efforts"][f"{route_cfg.name}:{v.family}"] = v.variant_label
                    target_key = f"family:{v.family}"
            _save_ui_state(self.state_file, self.ui_state)
            label = Path(self.ui_state["family_label_file"]).read_text(encoding="utf-8")
            page, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view="family")
            target_pos = _filtered_pos(page, target_key, query) if target_key else (1 if query.strip() else page.default_index)
            return self._reload_action(records=records, pos=target_pos, border_label=label)

        manual_flag.write_text("1", encoding="utf-8")
        auto_flag.unlink(missing_ok=True)
        self.ui_state["view"] = "flat"
        self.ui_state["suppress_auto_flat_query"] = ""
        target_key = ""
        if key.startswith("family:"):
            fam_name = key.removeprefix("family:")
            pref = self.ui_state["efforts"].get(f"{route_cfg.name}:{fam_name}", "")
            v = catalog.resolve_family_and_effort(fam_name, pref)
            if v is not None:
                target_key = f"slug:{v.slug}"
        _save_ui_state(self.state_file, self.ui_state)
        label = Path(self.ui_state["flat_label_file"]).read_text(encoding="utf-8")
        page, records = self._build_records(route_cfg=route_cfg, catalog=catalog, view="flat")
        target_pos = _filtered_pos(page, target_key, query) if target_key else (1 if query.strip() else page.default_index)
        return self._reload_action(records=records, pos=target_pos, border_label=label)

    def toggle_route(self, query: str) -> str:
        route_cfg = self._route_cfg()
        names = list(self.routes.keys())
        if len(names) <= 1:
            return ""
        next_route = names[(names.index(route_cfg.name) + 1) % len(names)]
        next_cfg = self.routes[next_route]
        self.ui_state["route"] = next_route
        _write_label_files(self.ui_state, next_cfg)
        view = "flat" if (
            Path(self.ui_state["manual_flat_flag"]).exists()
            or Path(self.ui_state["auto_flat_flag"]).exists()
        ) else "family"
        self.ui_state["view"] = view
        catalog = self._catalog(next_cfg, force_refresh=False)

        effort_lock = self.ui_state.get("effort_lock")
        canonical_lock = _canonical_effort_lock(effort_lock)
        applied_routes = set(self.ui_state.get("applied_lock_routes") or [])
        if canonical_lock and next_route not in applied_routes:
            _apply_effort_lock(catalog, next_route, self.ui_state["efforts"], canonical_lock, overwrite_existing=True)
            applied_routes.add(next_route)
            self.ui_state["applied_lock_routes"] = sorted(applied_routes)
            default_slug = self.ui_state["default_by_route"].get(next_route, "")
            resolved = catalog.resolve_identifier(default_slug) or catalog.variants[0]
            locked = catalog.resolve_family_and_effort(resolved.family, canonical_lock)
            if locked is not None and (
                locked.effort == canonical_lock or locked.variant_label.casefold() == canonical_lock
            ):
                self.ui_state["default_by_route"][next_route] = locked.slug

        _save_ui_state(self.state_file, self.ui_state)
        page, records = self._build_records(route_cfg=next_cfg, catalog=catalog, view=view)
        if not query.strip():
            target_pos = page.default_index
        else:
            default_key = page.rows[page.default_index - 1].key if page.rows else ""
            target_pos = _filtered_pos(page, default_key, query) if default_key else 1
        label = (
            Path(self.ui_state["flat_label_file"]).read_text(encoding="utf-8")
            if view == "flat"
            else Path(self.ui_state["family_label_file"]).read_text(encoding="utf-8")
        )
        is_narrow = picker_columns() < WIDE_THRESHOLD
        status_header: str | None = None
        if catalog.source == "stale-cache":
            self.ui_state["custom_header_active"] = True
            _save_ui_state(self.state_file, self.ui_state)
            status_header = (
                f"{next_cfg.label}：离线缓存（Ctrl+R 重试）"
                if is_narrow
                else f"{next_cfg.label}：在线刷新失败，继续使用缓存（Ctrl+R 重试）"
            )
        elif catalog.source == "fallback":
            self.ui_state["custom_header_active"] = True
            _save_ui_state(self.state_file, self.ui_state)
            status_header = (
                f"{next_cfg.label}：保底目录（Ctrl+R 同步）"
                if is_narrow
                else f"{next_cfg.label}：无法拉取目录，使用保底目录（Ctrl+R 同步）"
            )
        elif self.ui_state.get("custom_header_active"):
            self.ui_state["custom_header_active"] = False
            _save_ui_state(self.state_file, self.ui_state)
            status_header = page.subtitle_narrow if is_narrow else page.subtitle
        return self._reload_action(
            records=records,
            pos=target_pos,
            border_label=label,
            header=status_header,
        )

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
        if action == "toggle-route":
            query = parts[1] if len(parts) > 1 else ""
            return self.toggle_route(query)
        if action == "refresh":
            return self.refresh()
        return ""


def handle_helper_command(argv: list[str]) -> int:
    """Internal fzf action callbacks (`--_picker-helper <action> ...`)."""
    action = argv[0]
    state_file = Path(argv[argv.index("--state") + 1])
    ui_state = _load_ui_state(state_file)
    env = dict(os.environ)
    session = _PickerSession(
        state_file=state_file,
        ui_state=ui_state,
        routes=load_routes(env),
        env=env,
    )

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
    if action == "toggle-route":
        query = argv[argv.index("--query") + 1] if "--query" in argv else ""
        sys.stdout.write(session.toggle_route(query))
        return 0

    raise ValueError(f"未知选择器动作: {action}")


def resolve_default_selection(
    *,
    routes: dict[str, RouteConfig],
    parsed: ParsedArgs,
    merged_user_settings: dict[str, Any],
    agy_settings: dict[str, Any],
    picker_state: dict[str, Any],
    session_model: str | None,
    session_route: str | None,
    env: dict[str, str],
) -> tuple[str, str]:
    """Resolve (initial_route, initial_model_identifier) via precedence lattice + 3-way reconciliation."""
    settings_model = str(agy_settings.get("model") or "").strip()
    last_seen = str(picker_state.get("last_seen_settings_model") or "").strip()

    # 1. Determine route priority: explicit flag > session route > settings drift > remembered.
    settings_changed = bool(settings_model and last_seen and settings_model != last_seen)

    if parsed.route and parsed.route in routes:
        route = parsed.route
    elif session_route and session_route in routes:
        route = session_route
    elif settings_changed:
        route = "plan"
    else:
        remembered_route = str(picker_state.get("last_route") or "plan")
        route = remembered_route if remembered_route in routes else "plan"

    # 2. Determine model priority: --settings#model > AIPANE_AGY_DEFAULT_MODEL > session model > 3-way reconciled memory > settings.json.
    explicit_default = str(merged_user_settings.get("model") or "").strip()
    if not explicit_default:
        explicit_default = str(env.get("AIPANE_AGY_DEFAULT_MODEL") or "").strip()
    if explicit_default:
        return route, explicit_default
    if session_model:
        return route, session_model

    by_route = picker_state.get("last_model_by_route")
    remembered = str(by_route.get(route) or "").strip() if isinstance(by_route, dict) else ""

    if route == "plan" and settings_changed:
        return route, settings_model
    if remembered:
        return route, remembered
    if settings_model:
        return route, settings_model
    return route, ""


def _build_footer_hints(*, has_multiple_routes: bool) -> dict[str, str]:
    if has_multiple_routes:
        return {
            "empty_query_hint_wide": "↑/↓ · ←/→ 调档 · Ctrl+G 路线 · Ctrl+T 展开 · Ctrl+R 刷新 · Enter 启动",
            "empty_query_hint_narrow": "↑/↓ 选 · ←/→ 调档 · Enter · Esc 取消",
            "active_query_hint_wide": "↑/↓ 选 · ←/→ 调档 · Enter 启动 · Esc 清空 · Ctrl+C 取消",
            "active_query_hint_narrow": "↑/↓ 选 · ←/→ 调档 · Esc 清空 · Enter",
            "flat_empty_hint_wide": "↑/↓ 选 · Ctrl+G 路线 · Ctrl+R 刷新 · Enter 启动 · Esc 返回",
            "flat_empty_hint_narrow": "↑/↓ 选 · Enter 启动 · Esc 返回",
            "flat_active_hint_wide": "↑/↓ 选 · Enter 启动 · Esc 清空 · Ctrl+C 取消",
            "flat_active_hint_narrow": "↑/↓ 选 · Esc 清空 · Enter 启动",
        }
    return {
        "empty_query_hint_wide": "↑/↓ 选 · ←/→ 调档 · Ctrl+T 展开 · Ctrl+R 刷新 · Enter 启动 · Esc 取消",
        "empty_query_hint_narrow": "↑/↓ 选 · ←/→ 调档 · Enter · Esc 取消",
        "active_query_hint_wide": "↑/↓ 选 · ←/→ 调档 · Enter 启动 · Esc 清空 · Ctrl+C 取消",
        "active_query_hint_narrow": "↑/↓ 选 · ←/→ 调档 · Esc 清空 · Enter",
        "flat_empty_hint_wide": "↑/↓ 选 · Ctrl+T 返回 · Ctrl+R 刷新 · Enter 启动 · Esc 返回",
        "flat_empty_hint_narrow": "↑/↓ 选 · Enter 启动 · Esc 返回",
        "flat_active_hint_wide": "↑/↓ 选 · Enter 启动 · Esc 清空 · Ctrl+C 取消",
        "flat_active_hint_narrow": "↑/↓ 选 · Esc 清空 · Enter 启动",
    }


def run_interactive_picker(
    *,
    binary: Path,
    launcher_script: Path,
    routes: dict[str, RouteConfig],
    catalog: Catalog,
    initial_model_id: str,
    picker_state: dict[str, Any],
    settings_model: str,
    scheme: str,
    effort_lock: str | None,
    base_env: dict[str, str],
) -> tuple[RouteConfig, ModelVariant]:
    route_cfg = routes[catalog.route]
    by_route = picker_state.get("last_model_by_route")
    efforts: dict[str, str] = {}
    raw_efforts = picker_state.get("effort_by_family")
    if isinstance(raw_efforts, dict):
        efforts.update({str(k): str(v) for k, v in raw_efforts.items()})

    # Apply reconciled initial model's effort to its family for this session.
    resolved_initial = catalog.resolve_identifier(initial_model_id)
    if resolved_initial is None:
        resolved_initial = catalog.variants[0]
    if resolved_initial.variant_label and resolved_initial.variant_label != "fixed":
        efforts[f"{route_cfg.name}:{resolved_initial.family}"] = resolved_initial.variant_label

    # If caller passed --effort without --model, pre-position every supporting family to that effort.
    applied_lock_routes: list[str] = []
    canonical_lock = _canonical_effort_lock(effort_lock)
    if canonical_lock:
        _apply_effort_lock(catalog, route_cfg.name, efforts, canonical_lock, overwrite_existing=True)
        applied_lock_routes.append(route_cfg.name)
        locked_initial = catalog.resolve_family_and_effort(resolved_initial.family, canonical_lock)
        if locked_initial is not None:
            resolved_initial = locked_initial

    default_by_route: dict[str, str] = {route_cfg.name: resolved_initial.slug}
    known_catalogs: list[Catalog] = [catalog]
    for name in routes:
        if name != route_cfg.name:
            if isinstance(by_route, dict) and isinstance(by_route.get(name), str):
                default_by_route[name] = by_route[name]
            other_cached = load_cached_catalog(name, environment=base_env)
            if other_cached is not None:
                known_catalogs.append(other_cached)

    use_color = color_enabled(base_env)
    quota = load_quota_snapshot(base_env)
    page = build_picker_page(
        catalog,
        route_cfg=route_cfg,
        view="family",
        efforts=efforts,
        default_slug=resolved_initial.slug,
        quota_snapshot=quota,
        has_multiple_routes=len(routes) > 1,
        scheme=scheme,
        effort_lock=effort_lock,
        color=use_color,
        columns=picker_columns(),
    )

    with tempfile.TemporaryDirectory(prefix="agyp-") as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = Path(tmp)
        state_file = tmp_dir / "ui-state.json"
        auto_flag = tmp_dir / "auto_flat.flag"
        manual_flag = tmp_dir / "manual_flat.flag"
        family_label_file = tmp_dir / "label_family.txt"
        flat_label_file = tmp_dir / "label_flat.txt"
        records_file = tmp_dir / "r.dat"
        sock_path = tmp_dir / "s"
        helper_command = (sys.executable, str(launcher_script), "--_picker-helper")
        ui_state: dict[str, Any] = {
            "route": route_cfg.name,
            "view": "family",
            "efforts": efforts,
            "default_by_route": default_by_route,
            "binary": str(binary),
            "launcher_script": str(launcher_script),
            "settings_model": settings_model,
            "scheme": scheme,
            "effort_lock": effort_lock,
            "applied_lock_routes": applied_lock_routes,
            "suppress_auto_flat_query": "",
            "custom_header_active": False,
            "helper_command": list(helper_command),
            "auto_flat_flag": str(auto_flag),
            "manual_flat_flag": str(manual_flag),
            "family_label_file": str(family_label_file),
            "flat_label_file": str(flat_label_file),
            "records_file": str(records_file),
        }
        _write_label_files(ui_state, route_cfg)
        _save_ui_state(state_file, ui_state)

        try:
            initial_quota_mtime: int | None = quota_snapshot_path(base_env).stat().st_mtime_ns
        except OSError:
            initial_quota_mtime = None
        session = _PickerSession(
            state_file=state_file,
            ui_state=ui_state,
            routes=routes,
            env=base_env,
            catalogs={route_cfg.name: catalog},
            quota_snapshot=quota,
            quota_mtime_ns=initial_quota_mtime,
        )

        # Plain-text fallback resolver: supports direct "neon xh" / "opus low", "g" route switch, "r" refresh.
        text_state = {"route": route_cfg.name, "catalog": catalog}

        def text_resolver(query: str) -> str | PickerPage | None:
            lowered = query.casefold()
            if lowered == "g" and len(routes) > 1:
                names = list(routes.keys())
                nxt = names[(names.index(text_state["route"]) + 1) % len(names)]
                text_state["route"] = nxt
                ui_state["route"] = nxt
                nxt_cfg = routes[nxt]
                _write_label_files(ui_state, nxt_cfg)
                nxt_cat = get_catalog_for_route(
                    binary,
                    nxt_cfg,
                    base_env=base_env,
                    settings_model=settings_model,
                    remembered_slug=ui_state["default_by_route"].get(nxt, ""),
                    allow_background_refresh=True,
                    launcher_script=launcher_script,
                )
                if canonical_lock and nxt not in ui_state["applied_lock_routes"]:
                    _apply_effort_lock(nxt_cat, nxt, ui_state["efforts"], canonical_lock, overwrite_existing=True)
                    ui_state["applied_lock_routes"] = sorted({*ui_state["applied_lock_routes"], nxt})
                    default_slug = ui_state["default_by_route"].get(nxt, "")
                    resolved = nxt_cat.resolve_identifier(default_slug) or nxt_cat.variants[0]
                    locked = nxt_cat.resolve_family_and_effort(resolved.family, canonical_lock)
                    if locked is not None and (
                        locked.effort == canonical_lock or locked.variant_label.casefold() == canonical_lock
                    ):
                        ui_state["default_by_route"][nxt] = locked.slug
                text_state["catalog"] = nxt_cat
                session._remember_catalog(nxt_cat)
                _save_ui_state(state_file, ui_state)
                return session.current_page("family")
            if lowered == "r":
                cur_cfg = routes[text_state["route"]]
                refreshed = get_catalog_for_route(
                    binary,
                    cur_cfg,
                    base_env=base_env,
                    settings_model=settings_model,
                    force_refresh=True,
                    allow_background_refresh=False,
                )
                if canonical_lock:
                    _apply_effort_lock(refreshed, cur_cfg.name, ui_state["efforts"], canonical_lock, overwrite_existing=False)
                text_state["catalog"] = refreshed
                session._remember_catalog(refreshed)
                _save_ui_state(state_file, ui_state)
                return session.current_page("family")
            tokens = lowered.split()
            if len(tokens) >= 2 or (len(tokens) == 1 and tokens[0] in EFFORT_ALIASES):
                cur_cat: Catalog = text_state["catalog"]
                matches = [
                    v for v in cur_cat.variants
                    if all(
                        (
                            tok in f"{v.slug} {v.display_name} {v.variant_label} {EFFORT_SHORT.get(v.variant_label, v.variant_label)}".casefold()
                            or EFFORT_ALIASES.get(tok, tok) in f"{v.slug} {v.display_name} {v.variant_label}".casefold()
                        )
                        for tok in tokens
                    )
                ]
                if len(matches) == 1:
                    return f"slug:{matches[0].slug}"
            return None

        extra_text = (
            "名称 档位(如 neon low) · g 切路由 · r 同步"
            if len(routes) > 1
            else "名称 档位(如 neon low) · r 同步"
        )
        footer_hints = _build_footer_hints(has_multiple_routes=len(routes) > 1)
        auto_flat_tokens = lambda: _collect_auto_flat_tokens([*known_catalogs, *session.catalogs.values()])
        with _PickerServer(session, sock_path, env=base_env) as server:
            used_socket = server.socket_path is not None
            if not used_socket:
                ui_state["catalogs"] = {}
                session._remember_catalog(catalog)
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
                allow_route_toggle=len(routes) > 1,
                allow_refresh=True,
                render_on_resize=True,
                auto_flat_tokens=auto_flat_tokens,
                use_query_view_sync=True,
                **footer_hints,
            )
            selected_key = select(
                page,
                bindings=bindings,
                text_resolver=text_resolver,
                extra_text_prompt=extra_text,
                page_builder=session.current_page,
            )
        final_ui = _load_ui_state(state_file)

    final_route_cfg = routes.get(final_ui["route"]) or route_cfg
    if used_socket:
        final_catalog = session.catalogs[final_route_cfg.name]
    else:
        final_catalog = build_catalog(**final_ui["catalogs"][final_route_cfg.name])
    if selected_key.startswith("slug:"):
        chosen = final_catalog.resolve_identifier(selected_key.removeprefix("slug:"))
        if chosen is None:
            raise ValueError(f"所选模型无效: {selected_key}")
    elif selected_key.startswith("family:"):
        fam_name = selected_key.removeprefix("family:")
        pref = final_ui["efforts"].get(f"{final_route_cfg.name}:{fam_name}", "")
        chosen = final_catalog.resolve_family_and_effort(fam_name, pref)
        if chosen is None:
            raise ValueError(f"所选模型家族无效: {fam_name}")
    else:
        chosen = final_catalog.resolve_identifier(selected_key)
        if chosen is None:
            raise ValueError(f"无法识别所选模型: {selected_key}")
    return final_route_cfg, chosen


def canonicalize_explicit_model_args(
    model: str | None,
    effort: str | None,
    *,
    catalog: Catalog | None = None,
) -> list[str]:
    """Emit legal agy --model/--effort args respecting v1.5.13+ validation rules.

    Verified empirically: passing --effort alongside a display name or variant slug
    that already encodes effort fails even when effort matches.
    """
    args: list[str] = []
    if model:
        args.extend(["--model", model])
        if effort and not model_encodes_effort(model, catalog=catalog):
            args.extend(["--effort", effort])
    elif effort:
        args.extend(["--effort", effort])
    return args


def _resolve_model_candidate(
    catalog: Catalog,
    model: str,
    effort: str | None,
) -> tuple[ModelVariant | None, str | None]:
    variant = catalog.resolve_identifier(model)
    if variant is not None:
        return variant, (None if variant.effort else effort)
    canonical_effort = _canonical_effort_lock(effort)
    if canonical_effort:
        match = catalog.resolve_family_and_effort(model, canonical_effort)
        if match is None:
            match = catalog.resolve_identifier(f"{model}-{canonical_effort}")
        if match is not None and match.effort == canonical_effort:
            return match, None
    return None, effort


def resolve_explicit_model_for_launch(
    model: str | None,
    effort: str | None,
    *,
    binary: Path,
    route_cfg: RouteConfig,
    base_env: dict[str, str],
    allow_live_refresh: bool = True,
) -> tuple[str | None, str | None, Catalog | None]:
    """Resolve an explicit or auto-recovered model identifier to a stable catalog slug."""
    if not model or not isinstance(model, str):
        return model, effort, None
    stripped = model.strip()
    if not stripped:
        return None, effort, None

    sig = binary_signature(binary)
    catalog = load_cached_catalog(route_cfg.name, environment=base_env)
    sig_changed = bool(catalog is not None and sig and catalog.binary_signature != sig)
    variant, next_effort = (
        _resolve_model_candidate(catalog, stripped, effort)
        if catalog is not None
        else (None, effort)
    )

    if allow_live_refresh and (
        catalog is None
        or sig_changed
        or (variant is None and is_cache_stale(catalog, sig))
    ):
        route_env, extra_args = build_route_environment(route_cfg, base_env)
        try:
            catalog = fetch_live_catalog(
                binary,
                route=route_cfg.name,
                extra_args=extra_args,
                env=route_env,
                environment_for_cache=base_env,
                persist=True,
                reuse_fresh_cache=True,
            )
            variant, next_effort = _resolve_model_candidate(catalog, stripped, effort)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    if variant is not None:
        return variant.slug, next_effort, catalog

    synthesized = offline_gemini4_slug(stripped, effort)
    if synthesized is not None:
        return synthesized, None, catalog
    return stripped, effort, catalog


def _maybe_quarantine_shadowed_db(session_id: str | None, env: dict[str, str]) -> None:
    """Quarantine an empty/incomplete .db shell right before execve when it shadows a .pb."""
    if not session_id or not agy_sessions.SID.fullmatch(session_id):
        return
    try:
        result = agy_sessions.quarantine_shadowed_db(session_id, cli_home(env), environment=env)
    except OSError as error:
        print(
            f"aipane-agy-launch: 会话 {session_id} 预检隔离失败（{error}），跳过并继续启动",
            file=sys.stderr,
        )
        return
    if result:
        note = "（已见 transcript）" if result.get("has_transcript") else ""
        print(
            f"aipane-agy-launch: 检测到会话 {session_id} 存在空壳 .db 遮蔽非空 .pb"
            f"（{result['pb_size']}B{note}），已备份移至 {result['backup_dir']} 后继续恢复",
            file=sys.stderr,
        )


def launch(argv: list[str], *, launcher_script: Path, env: dict[str, str] | None = None) -> int:
    base_env = dict(os.environ if env is None else env)
    if argv and argv[0] == "--_picker-helper":
        return handle_helper_command(argv[1:])
    if argv and argv[0] == "--_refresh-catalog":
        route_name = argv[1] if len(argv) > 1 else "plan"
        routes = load_routes(base_env)
        route_cfg = routes.get(route_name) or routes["plan"]
        binary = native_agy_binary(base_env)
        route_env, extra_args = build_route_environment(route_cfg, base_env)
        try:
            fetch_live_catalog(
                binary,
                route=route_cfg.name,
                extra_args=extra_args,
                env=route_env,
                environment_for_cache=base_env,
                persist=True,
                reuse_fresh_cache=True,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return 1
        return 0

    # Consume automatic-recovery marker before handing control to native agy.
    automatic_recovery = base_env.pop("AIPANE_AUTO_RESUME", "") == "1"
    parsed = parse_args(argv)
    binary = native_agy_binary(base_env)
    routes = load_routes(base_env)

    if parsed.route and parsed.route not in routes:
        available = ", ".join(routes.keys())
        raise ValueError(f"未知路由 {parsed.route!r}（当前可用: {available}）")

    # 1. Subcommands & meta flags (--help/--version/models/mcp/acp/update/...): passthrough.
    if parsed.passthrough:
        exec_env = base_env
        extra_args: list[str] = []
        if parsed.route:
            exec_env, extra_args = build_route_environment(routes[parsed.route], base_env)
        os.execve(str(binary), ["agy", *extra_args, *parsed.remaining], exec_env)
        return 0

    user_settings_list = [load_settings_arg(raw) for raw in parsed.settings_values]
    merged_user_settings: dict[str, Any] = {}
    for layer in user_settings_list:
        merged_user_settings = deep_merge_dict(merged_user_settings, layer)

    agy_settings = read_agy_settings(base_env)
    settings_model = str(agy_settings.get("model") or "").strip()
    scheme = detect_color_scheme(base_env)
    cwd = Path.cwd()
    home = Path(base_env.get("HOME", str(Path.home())))

    interactive = (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and not parsed.non_interactive_flag
    )

    session_id = parsed.conversation_id
    if not session_id and parsed.continue_session:
        session_id = resolve_continue_conversation_id(cwd, base_env)
    saved = resolve_session_model(session_id or "", base_env)

    inherited_dirs = inherit_skill_dirs(cwd, home, parsed.add_dirs)

    # --continue is a workspace hint and may resolve to a different conversation.
    manual_sid = parsed.conversation_id if interactive and not automatic_recovery else None
    picked = None
    if automatic_recovery or parsed.model is not None or not interactive:
        env_route = (base_env.get("AIPANE_AGY_ROUTE") or "").strip().lower()
        if parsed.route:
            route_name = parsed.route
        elif automatic_recovery and env_route in routes:
            route_name = env_route
        elif saved.route in routes:
            route_name = saved.route
        elif env_route in routes and base_env.get("AGY_ADC_AUTH") == "true":
            route_name = env_route
        else:
            route_name = "plan"
        route_cfg = routes[route_name]
        chosen_model = parsed.model
        chosen_effort = parsed.effort
        if automatic_recovery and chosen_model is None and saved.model:
            chosen_model = saved.model
            if chosen_effort is None and saved.effort:
                chosen_effort = saved.effort
        resolved_model, resolved_effort, resolved_catalog = resolve_explicit_model_for_launch(
            chosen_model,
            chosen_effort,
            binary=binary,
            route_cfg=route_cfg,
            base_env=base_env,
        )
        model_args = canonicalize_explicit_model_args(
            resolved_model,
            resolved_effort,
            catalog=resolved_catalog,
        )
    else:
        if manual_sid:
            agy_sessions.check_manual_resume(manual_sid, cli_home(base_env), base_env)
        picker_state = load_picker_state(base_env)
        # Legacy transcripts do not record a route. Never inherit a paid route
        # from an unrelated session just because it was the last one picked.
        session_route = saved.route or ("plan" if manual_sid else None)
        initial_route, initial_model_id = resolve_default_selection(
            routes=routes,
            parsed=parsed,
            merged_user_settings=merged_user_settings,
            agy_settings=agy_settings,
            picker_state=picker_state,
            session_model=saved.model,
            session_route=session_route,
            env=base_env,
        )
        route_cfg = routes[initial_route]
        by_route = picker_state.get("last_model_by_route")
        catalog = get_catalog_for_route(
            binary, route_cfg, base_env=base_env, settings_model=settings_model,
            remembered_slug=by_route.get(initial_route, "") if isinstance(by_route, dict) else "",
            launcher_script=launcher_script,
        )
        chosen = None
        if (manual_sid and saved.model and not merged_user_settings.get("model")
                and (parsed.route or session_route in routes)):
            chosen = resume_variant(catalog, saved, parsed.effort)
        if chosen is None:
            route_cfg, chosen = run_interactive_picker(
                binary=binary,
                launcher_script=launcher_script,
                routes=routes,
                catalog=catalog,
                initial_model_id=initial_model_id,
                picker_state=picker_state,
                settings_model=settings_model,
                scheme=scheme,
                effort_lock=parsed.effort,
                base_env=base_env,
            )
            picked = chosen
        # The variant slug already encodes effort. Native agy rejects an extra --effort.
        model_args = ["--model", chosen.slug]

    if manual_sid:
        agy_sessions.begin_manual_resume(manual_sid, cli_home(base_env), base_env)
    if picked:
        save_picker_state(
            state=picker_state,
            route=route_cfg.name,
            variant=picked,
            settings_model=settings_model,
            environment=base_env,
        )
        print(f"启动 {picked.display_name} · {route_cfg.label} · {scheme}", file=sys.stderr)
    exec_env, _ = build_route_environment(route_cfg, base_env)
    composed = compose_settings(
        scheme=scheme,
        route_cfg=route_cfg,
        user_settings_list=user_settings_list,
    )
    final_argv = [
        "agy",
        *inherited_dirs,
        "--settings",
        json.dumps(composed, ensure_ascii=False, separators=(",", ":")),
        *model_args,
        *parsed.remaining,
    ]
    _maybe_quarantine_shadowed_db(session_id, base_env)
    os.execve(str(binary), final_argv, exec_env)
    return 0

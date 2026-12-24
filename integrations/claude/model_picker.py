"""Terminal model and reasoning-effort picker for the Claude Code launcher.

Adapts Claude's model routing, settings.json effort defaults, and per-model
effort stepping onto the shared ``lib/tui_picker.py`` fzf 0.70+ TUI core.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

_LIB_DIR = str(Path(__file__).resolve().parents[2] / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import compaction_sync
import model_config
import tui_picker
from cliproxy_efforts import picker_routes
from tui_picker import cell, cell_width, compact_tokens, display_text


SETTINGS_EFFORT_LEVELS = ("low", "medium", "high", "xhigh")
NATIVE_EFFORT_LEVELS = (*SETTINGS_EFFORT_LEVELS, "max")
EFFORT_ENV = "CLAUDE_CODE_EFFORT_LEVEL"
EFFORT_SHORT_MAP: dict[str, str] = {
    "default": "默认",
    "medium": "med",
    "xhigh": "xh",
}
EFFORT_SEARCH_SYNONYMS = {
    level: " ".join(tui_picker.EFFORT_SEARCH_TERMS[level]) for level in ("default", *NATIVE_EFFORT_LEVELS)
}
EFFORT_ALIASES = {alias: level for level, terms in EFFORT_SEARCH_SYNONYMS.items() for alias in terms.split()}
EFFORT_ALIASES["extra_high"] = "xhigh"
AUTO_FLAT_TOKENS = tuple(EFFORT_ALIASES)
SOURCE_LABELS: dict[str, str] = {
    "env": EFFORT_ENV,
    "cli": "CLI --effort",
    "extra": "--settings",
    "manual": "本次手动",
    "remembered": "上次选择",
    "route": "路由默认",
    "settings": "settings.json",
    "resume": "跟随会话",
    "auto": "跟随 Claude Code",
    "fixed": "固定档位",
}

BORDER_LABEL_MODEL = " Claude Code · 选择模型 "
BORDER_LABEL_FLAT = " Claude Code · 全部档位 "
GHOST_TEXT = tui_picker.MODEL_SEARCH_HINT

EMPTY_HINT_WIDE = "↑/↓ 选 · ←/→ 调档 · Ctrl+O 压缩 · Ctrl+T 展开 · Ctrl+R 刷新 · Enter"
EMPTY_HINT_NARROW = "←/→ 调档 · Ctrl+O 压缩 · Enter · Esc"
ACTIVE_HINT_WIDE = "↑/↓ 选 · ←/→ 调档 · Ctrl+O 压缩 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
ACTIVE_HINT_NARROW = "↑/↓ 选 · ←/→ 调档 · Esc 清空 · Enter"
FLAT_EMPTY_HINT_WIDE = "↑/↓ 选 · Ctrl+O 压缩 · Ctrl+T 按模型 · Ctrl+R 刷新 · Enter · Esc 返回"
FLAT_EMPTY_HINT_NARROW = "Ctrl+O 压缩 · Enter · Esc 返回"
FLAT_ACTIVE_HINT_WIDE = "↑/↓ 选 · Ctrl+O 压缩 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
FLAT_ACTIVE_HINT_NARROW = "↑/↓ 选 · Esc 清空 · Enter 启动"


@dataclass(frozen=True)
class ModelSelection:
    model: str
    effort: str | None = None
    effort_source: str = "auto"
    explicit_effort: bool = False
    base_effort: str = "default"
    levels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModelEntry:
    index: int
    model: str
    label: str
    description: str
    context_tokens: int
    auto_compact_window: int | None
    billing_source: str
    provider: str
    levels: tuple[str, ...]
    initial_effort: str
    initial_source: str
    base_effort: str
    compaction_override_note: str = ""
    inventory_provider: str = ""
    max_tokens: int = 0
    inputs: tuple[str, ...] = ()


def _entry_from_dict(item: Mapping[str, Any]) -> ModelEntry:
    return ModelEntry(**{**item, "levels": tuple(item["levels"]), "inputs": tuple(item.get("inputs", ()))})


def canonical_effort(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    level = value.strip().casefold()
    if level in ("default", "auto", "unset"):
        return "default"
    return level if level in NATIVE_EFFORT_LEVELS else None


def cli_requests_ultracode(value: str | None) -> bool:
    return value is not None and value.strip().casefold() == "ultracode"


def model_effort_levels(route: Mapping[str, Any]) -> tuple[str, ...]:
    raw = route.get("effort_levels")
    if not isinstance(raw, (list, tuple)):
        default = canonical_effort(route.get("default_effort"))
        return ("default", default) if default in NATIVE_EFFORT_LEVELS else ("default",)
    declared = {canonical_effort(item) for item in raw}
    declared.discard(None)
    if not declared:
        return ()
    return ("default", *(level for level in NATIVE_EFFORT_LEVELS if level in declared))


def model_settings(data: Mapping[str, Any], model: str) -> Mapping[str, Any]:
    per_model = data.get("modelSettings")
    selected = per_model.get(model) if isinstance(per_model, Mapping) else None
    return selected if isinstance(selected, Mapping) else {}


def settings_effort(data: Mapping[str, Any] | None, model: str, levels: tuple[str, ...]) -> str | None:
    if not isinstance(data, Mapping):
        return None
    for scope in (model_settings(data, model), data):
        level = canonical_effort(scope.get("effortLevel"))
        if level in levels:
            return level
    return None


def configured_effort_env(settings: Mapping[str, Any] | None, extra: Mapping[str, Any] | None) -> object:
    for data in (extra, settings):
        env = data.get("env") if isinstance(data, Mapping) else None
        if isinstance(env, Mapping) and EFFORT_ENV in env:
            return env[EFFORT_ENV]
    return os.environ.get(EFFORT_ENV)


def resolve_model_effort(
    model: str,
    route: Mapping[str, Any],
    *,
    settings: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    cli_effort: str | None = None,
    remembered_efforts: Mapping[str, str] | None = None,
    remembered_base_efforts: Mapping[str, str] | None = None,
    is_resume: bool = False,
) -> tuple[tuple[str, ...], str, str, str]:
    """Resolve (levels, initial_effort, initial_source, base_effort) for a model."""
    levels = model_effort_levels(route)
    if not levels:
        return (), "", "fixed", "default"

    route_default = canonical_effort(route.get("default_effort"))
    settings_level = settings_effort(settings, model, levels)

    if route_default in levels:
        base_effort, base_source = route_default, "route"
    elif settings_level is not None:
        base_effort, base_source = settings_level, "settings"
    else:
        base_effort, base_source = "default", "auto"

    extra_level = settings_effort(extra, model, levels)
    env_level = canonical_effort(configured_effort_env(settings, extra))
    cli_canon = "xhigh" if cli_requests_ultracode(cli_effort) else canonical_effort(cli_effort)

    if env_level in levels:
        initial, source = env_level, "env"
    elif cli_canon in levels:
        initial, source = cli_canon, "cli"
    elif extra_level is not None:
        initial, source = extra_level, "extra"
    elif is_resume:
        initial, source = "default", "resume"
    else:
        rem = canonical_effort((remembered_efforts or {}).get(model))
        rem_base = canonical_effort((remembered_base_efforts or {}).get(model))
        if rem is not None and rem_base == base_effort and rem in levels:
            initial, source = rem, "remembered"
        else:
            initial, source = base_effort, base_source

    return levels, initial, source, base_effort


def _compaction_override_note(
    model: str,
    *,
    settings: Mapping[str, Any] | None,
    extra: Mapping[str, Any] | None,
    cli_autocompact: str | None = None,
) -> str:
    """Return a concise note if env / CLI / --settings overrides persisted compaction."""
    env_val = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "").strip()
    for data in (extra, settings):
        env_map = data.get("env") if isinstance(data, Mapping) else None
        if isinstance(env_map, Mapping) and str(env_map.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") or "").strip():
            env_val = str(env_map["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]).strip()
            break
    if env_val:
        return f"本次由 env={env_val} 覆盖"
    if cli_autocompact and cli_autocompact.strip():
        return f"本次由 --autocompact {cli_autocompact.strip()} 覆盖"
    if isinstance(extra, Mapping):
        ms = extra.get("modelSettings")
        m_val = ms.get(model, {}).get("autoCompactWindow") if isinstance(ms, Mapping) and isinstance(ms.get(model), Mapping) else None
        val = m_val if m_val is not None else extra.get("autoCompactWindow")
        if val == "auto":
            return "本次由 --settings auto 覆盖"
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return f"本次由 --settings {compact_tokens(val)} 覆盖"
    return ""


def _inventory_metadata() -> dict[str, dict]:
    """Optional display information, never a source of Claude routes or effort levels."""
    try:
        rows = model_config.read_registry(os.environ, Path.home()).get("models")
    except (OSError, ValueError):
        return {}
    if not isinstance(rows, list):
        return {}
    return {
        row["id"]: row for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
        and "c" in str(row.get("targets", "cpm"))
    }


def _build_entries(
    choices: list[dict],
    models: Mapping[str, Mapping[str, Any]],
    *,
    settings: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    cli_effort: str | None = None,
    cli_autocompact: str | None = None,
    remembered_efforts: Mapping[str, str] | None = None,
    remembered_base_efforts: Mapping[str, str] | None = None,
    is_resume: bool = False,
) -> tuple[ModelEntry, ...]:
    entries: list[ModelEntry] = []
    inventory = _inventory_metadata()
    for idx, option in enumerate(choices, 1):
        model = option["model"]
        route = models[model]
        info = inventory.get(model, {})
        if ((info.get("claude_provider") or "") != (route.get("provider") or "")
                or info.get("context") != route.get("context_tokens")):
            info = {}
        inputs = info.get("input")
        levels, initial, source, base_effort = resolve_model_effort(
            model,
            route,
            settings=settings,
            extra=extra,
            cli_effort=cli_effort,
            remembered_efforts=remembered_efforts,
            remembered_base_efforts=remembered_base_efforts,
            is_resume=is_resume,
        )
        c_kind, c_val = compaction_sync.resolve_claude_compaction_state(model, settings)
        if c_kind == "auto":
            raw_compact = None
        elif c_kind == "fixed":
            raw_compact = c_val
        else:
            raw_compact = route.get("auto_compact_window")
        auto_compact = int(raw_compact) if isinstance(raw_compact, int) and raw_compact > 0 else None
        override_note = _compaction_override_note(
            model, settings=settings, extra=extra, cli_autocompact=cli_autocompact,
        )
        entries.append(
            ModelEntry(
                index=idx,
                model=model,
                label=display_text(option.get("label") or model),
                description=display_text(option.get("description") or ""),
                context_tokens=int(route["context_tokens"]),
                auto_compact_window=auto_compact,
                billing_source=display_text(route.get("billing_source") or "未配置用量来源"),
                provider=display_text(route.get("provider") or ""),
                levels=levels,
                initial_effort=initial,
                initial_source=source,
                base_effort=base_effort,
                compaction_override_note=override_note,
                inventory_provider=display_text(info.get("provider") or ""),
                max_tokens=info["output"] if type(info.get("output")) is int else 0,
                inputs=tuple(display_text(x) for x in inputs if isinstance(x, str)) if isinstance(inputs, list) else (),
            )
        )
    return tuple(entries)


def _effort_display_token(level: str) -> str:
    short = EFFORT_SHORT_MAP.get(level, level)
    return short.upper() if short.isascii() else short


def _picker_overrides(extra: Mapping[str, Any] | None) -> dict:
    """Whitelist only presentation/effort fields for the standalone fzf helper."""
    def model_fields(data: Mapping) -> dict:
        return {key: data[key] for key in ("effortLevel", "autoCompactWindow")
                if isinstance(data.get(key), (str, int))}

    extra = extra or {}
    values = model_fields(extra)
    models = extra.get("modelSettings")
    if isinstance(models, Mapping):
        values["modelSettings"] = {key: model_fields(row) for key, row in models.items() if isinstance(row, Mapping)}
    env = extra.get("env")
    if isinstance(env, Mapping):
        values["env"] = {key: env[key] for key in (EFFORT_ENV, "CLAUDE_CODE_AUTO_COMPACT_WINDOW")
                         if isinstance(env.get(key), (str, int))}
        # Never send credentials from a different gateway when --settings
        # overrides the connection used for the initial discovery.
        if any(key in env for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")):
            values["keep_discovered_levels"] = True
    return values


class ClaudePickerSession:
    """In-memory and helper-serializable state machine for the Claude model picker."""

    def __init__(
        self,
        entries: tuple[ModelEntry, ...],
        default_model: str,
        *,
        default_badge: str = "默认",
        is_resume: bool = False,
        cli_effort: str | None = None,
        cli_autocompact: str | None = None,
        overrides: dict | None = None,
        columns: int | None = None,
        color: bool | None = None,
        workdir: Path | None = None,
        active_efforts: dict[str, str] | None = None,
        stepped_models: set[str] | None = None,
    ) -> None:
        self.entries = entries
        self.by_index = {e.index: e for e in entries}
        self.by_model = {e.model: e for e in entries}
        self.default_model = default_model if default_model in self.by_model else entries[0].model
        self.default_badge = display_text(default_badge) or "默认"
        self.is_resume = is_resume
        self.cli_effort = cli_effort
        self.cli_autocompact = cli_autocompact
        self.overrides = overrides or {}
        self._columns = columns
        self.color = tui_picker.color_enabled() if color is None else color
        self.workdir = workdir
        self.state_file = workdir / "state.json" if workdir else None
        self.records_file = workdir / "records.dat" if workdir else None
        self.auto_flat_flag = workdir / "auto_flat.flag" if workdir else None
        self.manual_flat_flag = workdir / "manual_flat.flag" if workdir else None
        self.family_label_file = workdir / "label_model.txt" if workdir else None
        self.flat_label_file = workdir / "label_flat.txt" if workdir else None
        self.edit_result_file = workdir / "edit-compaction.json" if workdir else None
        self.active_efforts: dict[str, str] = (
            dict(active_efforts)
            if active_efforts is not None
            else {e.model: e.initial_effort for e in entries}
        )
        self.stepped_models: set[str] = set(stepped_models or ())

    @property
    def columns(self) -> int:
        return self._columns if self._columns is not None else tui_picker.picker_columns()

    def init_workdir_files(self) -> None:
        assert self.family_label_file is not None
        assert self.flat_label_file is not None
        self.family_label_file.write_text(BORDER_LABEL_MODEL, encoding="utf-8")
        self.flat_label_file.write_text(BORDER_LABEL_FLAT, encoding="utf-8")
        self.save_state()

    def save_state(self) -> None:
        if self.state_file is None:
            return
        payload = {
            "entries": [asdict(entry) for entry in self.entries],
            "default_model": self.default_model,
            "default_badge": self.default_badge,
            "is_resume": self.is_resume,
            "cli_effort": self.cli_effort,
            "cli_autocompact": self.cli_autocompact,
            "overrides": self.overrides,
            "columns": self._columns,
            "color": self.color,
            "active_efforts": self.active_efforts,
            "stepped_models": sorted(self.stepped_models),
        }
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def reload_mutable_state(self) -> None:
        if self.state_file is None or not self.state_file.exists():
            return
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.active_efforts = dict(data.get("active_efforts", self.active_efforts))
        self.stepped_models = set(data.get("stepped_models", ()))
        raw_entries = data.get("entries")
        if isinstance(raw_entries, list) and raw_entries:
            updated = tuple(_entry_from_dict(item) for item in raw_entries)
            self.entries = updated
            self.by_index = {e.index: e for e in updated}
            self.by_model = {e.model: e for e in updated}
            self.default_model = data["default_model"]
            self.default_badge = data["default_badge"]

    @classmethod
    def load_state(cls, state_file: Path) -> ClaudePickerSession:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        entries = tuple(_entry_from_dict(item) for item in data["entries"])
        return cls(
            entries,
            str(data["default_model"]),
            default_badge=str(data.get("default_badge", "默认")),
            is_resume=bool(data.get("is_resume", False)),
            cli_effort=data.get("cli_effort"),
            cli_autocompact=data.get("cli_autocompact"),
            overrides=data.get("overrides"),
            columns=data.get("columns"),
            color=bool(data.get("color", False)),
            workdir=state_file.parent,
            active_efforts=dict(data.get("active_efforts", {})),
            stepped_models=set(data.get("stepped_models", ())),
        )

    def _is_flat_active(self) -> bool:
        return bool(
            (self.manual_flat_flag is not None and self.manual_flat_flag.exists())
            or (self.auto_flat_flag is not None and self.auto_flat_flag.exists())
        )

    def refresh(self) -> bool:
        paths = compaction_sync.resolve_paths()
        settings = compaction_sync._read_json_dict(paths.claude_settings_path)
        metadata = compaction_sync._read_json_dict(paths.claude_routing_path)
        if not settings or not metadata or not isinstance(metadata.get("models"), dict):
            return False
        try:
            options = settings["modelPicker"]["options"]
            choices = [row for row in options if row.get("model") in metadata["models"]]
            if not choices:
                return False
            if self.overrides.get("keep_discovered_levels"):
                routes = metadata["models"]
                for model, route in routes.items():
                    old = self.by_model.get(model)
                    if old and not old.provider and not route.get("provider"):
                        route.setdefault("effort_levels", old.levels)
            else:
                routes = picker_routes(metadata, settings, self.overrides)
            state = compaction_sync._read_json_dict(paths.claude_dir / "model-picker-state.json") or {}
            entries = _build_entries(
                choices, routes, settings=settings, extra=self.overrides,
                cli_effort=self.cli_effort, cli_autocompact=self.cli_autocompact, is_resume=self.is_resume,
                remembered_efforts=state.get("effort_by_model"),
                remembered_base_efforts=state.get("base_effort_by_model"),
            )
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            return False
        # Preserve manual edits by model identity, never by a stale row number.
        self.entries = entries
        self.by_index = {e.index: e for e in entries}
        self.by_model = {e.model: e for e in entries}
        self.stepped_models = {
            e.model for e in entries if e.model in self.stepped_models
            and self.active_efforts.get(e.model) in e.levels
        }
        self.active_efforts = {
            e.model: self.active_efforts[e.model] if e.model in self.stepped_models else e.initial_effort
            for e in entries
        }
        if self.default_model not in self.by_model or self.default_badge == "默认":
            model = settings.get("model")
            self.default_model = model if isinstance(model, str) and model in self.by_model else entries[0].model
            self.default_badge = "默认"
        self.save_state()
        return True

    def refresh_view(self, key: str, query: str) -> str:
        old = self._entry_from_key(key)
        refreshed = self.refresh()
        if refreshed and not key and not self._is_flat_active() and self._should_auto_flat(query):
            assert self.auto_flat_flag is not None
            self.auto_flat_flag.touch()
        entry = self.by_model.get(old.model) if old else None
        target = ""
        if entry:
            target = f"m:{entry.index}"
            if self._is_flat_active():
                level = key.split(":", 2)[-1]
                if level not in entry.levels:
                    level = self.active_efforts[entry.model]
                target = f"v:{entry.index}:{level}"
        page = self.current_page()
        assert self.records_file is not None
        return tui_picker.refresh_action(page, self.records_file, target, query, columns=self.columns, color=self.color,
                                         warning="" if refreshed else "目录刷新失败，保留原列表")

    def _effort_source_for(self, entry: ModelEntry) -> str:
        if not entry.levels:
            return "fixed"
        if entry.model in self.stepped_models:
            return "manual"
        return entry.initial_source

    def _subtitles(self) -> tuple[str, str]:
        if self.is_resume:
            return (
                "恢复会话（推理默认跟随原会话）· Ctrl+T 展开",
                "恢复会话 · Ctrl+T 展开",
            )
        shown = next((entry.initial_effort for entry in self.entries if entry.initial_source == "cli"), None)
        if shown:
            return (
                f"支持 {shown} 的模型已预选该档 · Ctrl+T 展开",
                f"支持时预选 {shown} · Ctrl+T 展开",
            )
        return ("确认即启动 · Ctrl+T 展开全部档位", "Ctrl+T 展开档位 · Ctrl+R 刷新")

    def _entry_details(self, entry: ModelEntry, level: str, *, flat: bool) -> str:
        use_color = self.color
        width = self.columns - tui_picker.ROW_CHROME_WIDTH
        title = tui_picker.style_bold(entry.model, color=use_color)
        if self.columns < tui_picker.WIDE_THRESHOLD and entry.model == self.default_model:
            title += " · " + tui_picker.style_badge(self.default_badge, color=use_color)
        provider = "Vertex" if entry.provider == "vertex" else entry.provider
        source = " · ".join(filter(None, (provider, entry.billing_source)))
        capacity = f"上下文 {compact_tokens(entry.context_tokens)}"
        limits = tui_picker.model_capabilities(entry.max_tokens, entry.inputs)
        if limits:
            capacity += " · " + limits
        if entry.auto_compact_window:
            source += f" · 压缩 {compaction_sync.format_window_label(entry.auto_compact_window)}"
        if entry.compaction_override_note:
            source += " · " + entry.compaction_override_note

        if not entry.levels:
            line2 = f"推理 {tui_picker.style_dim('固定（该模型不支持调档）', color=use_color)}"
        elif flat:
            pill = tui_picker.style_accent(f"[{_effort_display_token(level)}]", color=use_color)
            if level == "default":
                note = "跟随会话默认档位" if self.is_resume else "不传 --effort，由 Claude Code 决定"
            elif level == entry.initial_effort and "xhigh" in entry.levels and cli_requests_ultracode(self.cli_effort):
                note = "保留 --effort ultracode"
            else:
                note = f"启动传入 --effort {level}"
            line2 = f"推理 {pill} {tui_picker.style_dim('· ' + note, color=use_color)}"
        else:
            src_label = SOURCE_LABELS.get(self._effort_source_for(entry), "默认")
            full_bar = tui_picker.format_effort_bar(
                entry.levels,
                level,
                wide=True,
                short_map=EFFORT_SHORT_MAP,
                max_width=max(8, width - cell_width(f"推理 （{src_label}）")),
                color=use_color,
            )
            line2 = f"推理 {full_bar}{tui_picker.style_dim(f'（{src_label}）', color=use_color)}"

        if cell_width(title + " · " + source) <= width:
            title += tui_picker.style_dim(" · " + source, color=use_color)
            source = ""
        lines = [title, line2, capacity]
        if source:
            lines.append(source)
        # The inventory generator also writes the capacities into description.
        # Retain custom notes without showing the two numbers twice.
        note = re.sub(r"^上下文 [\d.]+[KMGT]i? · 压缩窗口 [\d.]+[KMGT]i?(?: · |$)", "", entry.description)
        if note and note != entry.billing_source:
            lines.append(tui_picker.style_dim(note, color=use_color))
        return "\n".join(lines)

    def _base_search_text(self, entry: ModelEntry) -> str:
        parts = [
            entry.model,
            entry.label,
            entry.billing_source,
            entry.provider,
            entry.inventory_provider,
            compact_tokens(entry.context_tokens),
            str(entry.context_tokens),
            tui_picker.capability_search(entry.max_tokens, entry.inputs),
            compaction_sync.format_window_label(entry.auto_compact_window) if entry.auto_compact_window else "",
        ]
        if entry.description:
            parts.append(entry.description)
        return " ".join(part for part in parts if part)

    def build_page(self, view: str = "model") -> tui_picker.PickerPage:
        use_color = self.color
        if view == "flat":
            effort_header = "推理"
            narrow_bars = wide_bars = [effort_header, *(
                f"[{_effort_display_token(level)}]" if level else "固定"
                for entry in self.entries for level in (entry.levels or ("",))
            )]
        else:
            effort_header = "推理 (←/→)"
            wide_bars = [effort_header]
            narrow_bars = ["推理"]
            for entry in self.entries:
                level = self.active_efforts.get(entry.model, entry.initial_effort)
                wide_bars.append(tui_picker.format_effort_bar(
                    entry.levels, level, short_map=EFFORT_SHORT_MAP, color=False,
                ))
                narrow_bars.append(tui_picker.format_effort_bar(
                    entry.levels, level, wide=False, short_map=EFFORT_SHORT_MAP, color=False,
                ))
        names = ["模型", *(entry.label for entry in self.entries)]
        context_column = (6, ["上下文", *(compact_tokens(e.context_tokens) for e in self.entries)])
        sources = ["用量来源", *(entry.billing_source for entry in self.entries)]
        min_effort = max(cell_width(effort_header), max(map(cell_width, narrow_bars)))
        badge_w, ctx_w, source_w, name_w, effort_w = tui_picker.fit_columns(
            self.columns, (4, ("标记", self.default_badge)), context_column,
            (8, sources), (16, names), (min_effort, wide_bars),
        )
        narrow_ctx_w, narrow_effort_w, narrow_name_w = tui_picker.fit_columns(
            self.columns, context_column, (6, narrow_bars), (14, names), compact=True,
        )
        header_wide = (
            f"{cell('模型', name_w)}  {cell(effort_header, effort_w)}  "
            f"{cell('上下文', ctx_w)}  {cell('用量来源', source_w)}  {cell('标记', badge_w)}"
        )
        header_narrow = (
            f"{cell('模型', narrow_name_w)}  {cell('推理', narrow_effort_w)}  "
            f"{cell('上下文', narrow_ctx_w)}"
        )
        rows: list[tui_picker.PickerRow] = []
        default_index = 1
        if view == "flat":
            for entry in self.entries:
                ctx_text = compact_tokens(entry.context_tokens)
                ctx_styled = tui_picker.style_dim(ctx_text, color=use_color)
                src_styled = tui_picker.style_dim(entry.billing_source, color=use_color)
                active_for_model = self.active_efforts.get(entry.model, entry.initial_effort)
                levels = entry.levels or ("",)
                for lvl in levels:
                    if lvl:
                        pill = tui_picker.style_accent(
                            f"[{_effort_display_token(lvl)}]", color=use_color
                        )
                        syn = EFFORT_SEARCH_SYNONYMS.get(lvl, lvl)
                        plain_lvl = EFFORT_SHORT_MAP.get(lvl, lvl)
                        plain_label = f"{entry.label} · {ctx_text} · 推理 {plain_lvl}"
                    else:
                        pill = tui_picker.style_dim("固定", color=use_color)
                        syn = "固定 fixed"
                        plain_label = f"{entry.label} · {ctx_text}"
                    is_default_row = entry.model == self.default_model and lvl == active_for_model
                    if is_default_row:
                        default_index = len(rows) + 1
                    badge = (
                        tui_picker.style_badge(self.default_badge, color=use_color)
                        if is_default_row
                        else ""
                    )
                    wide_row = (
                        f"{cell(entry.label, name_w)}  {cell(pill, effort_w)}  "
                        f"{cell(ctx_styled, ctx_w)}  {cell(src_styled, source_w)}"
                        + (f"  {cell(badge, badge_w)}" if badge else "")
                    )
                    narrow_row = (
                        f"{cell(entry.label, narrow_name_w)}  {cell(pill, narrow_effort_w)}  "
                        f"{cell(ctx_styled, narrow_ctx_w)}"
                    )
                    rows.append(
                        tui_picker.PickerRow(
                            key=f"v:{entry.index}:{lvl}",
                            wide_summary=wide_row,
                            narrow_summary=narrow_row,
                            details=self._entry_details(entry, lvl, flat=True),
                            search_text=f"{self._base_search_text(entry)} {syn} {badge}",
                            plain_label=plain_label,
                        )
                    )
            sub_w, sub_n = self._subtitles()
            return tui_picker.PickerPage(
                header_wide=header_wide,
                header_narrow=header_narrow,
                rows=tuple(rows),
                default_index=default_index,
                border_label=BORDER_LABEL_FLAT,
                preview_lines=4,
                match_effort_words=True,
                subtitle=sub_w,
                subtitle_narrow=sub_n,
                ghost=GHOST_TEXT,
                item_name="模型",
            )

        for entry, full_bar in zip(self.entries, wide_bars[1:]):
            active = self.active_efforts.get(entry.model, entry.initial_effort)
            ctx_text = compact_tokens(entry.context_tokens)
            ctx_styled = tui_picker.style_dim(ctx_text, color=use_color)
            src_styled = tui_picker.style_dim(entry.billing_source, color=use_color)
            bar_w = tui_picker.format_effort_bar(
                entry.levels,
                active,
                wide=True,
                short_map=EFFORT_SHORT_MAP,
                max_width=effort_w,
                color=use_color,
            )
            bar_n = tui_picker.format_effort_bar(
                entry.levels,
                active,
                wide=False,
                short_map=EFFORT_SHORT_MAP,
                max_width=narrow_effort_w,
                color=use_color,
            )
            is_default = entry.model == self.default_model
            if is_default:
                default_index = entry.index
            badge = (
                tui_picker.style_badge(self.default_badge, color=use_color)
                if is_default
                else ""
            )
            wide_row = (
                f"{cell(entry.label, name_w)}  {cell(bar_w, effort_w)}  "
                f"{cell(ctx_styled, ctx_w)}  {cell(src_styled, source_w)}"
                + (f"  {cell(badge, badge_w)}" if badge else "")
            )
            narrow_row = (
                f"{cell(entry.label, narrow_name_w)}  {cell(bar_n, narrow_effort_w)}  "
                f"{cell(ctx_styled, narrow_ctx_w)}"
            )
            if active and active != "default":
                plain_label = f"{entry.label} · {ctx_text} · 推理 {active}"
            else:
                plain_label = f"{entry.label} · {ctx_text}"
            rows.append(
                tui_picker.PickerRow(
                    key=f"m:{entry.index}",
                    wide_summary=wide_row,
                    narrow_summary=narrow_row,
                    details=self._entry_details(entry, active, flat=False),
                    search_text=" ".join((
                        self._base_search_text(entry), full_bar, badge,
                        *(EFFORT_SEARCH_SYNONYMS.get(level, level) for level in entry.levels),
                    )),
                    plain_label=plain_label,
                )
            )
        sub_w, sub_n = self._subtitles()
        return tui_picker.PickerPage(
            header_wide=header_wide,
            header_narrow=header_narrow,
            rows=tuple(rows),
            default_index=default_index,
            border_label=BORDER_LABEL_MODEL,
            preview_lines=4,
            match_effort_words=True,
            subtitle=sub_w,
            subtitle_narrow=sub_n,
            ghost=GHOST_TEXT,
            item_name="模型",
        )

    def _write_records(self, view: str) -> str:
        assert self.records_file is not None
        recs = self.render(view)
        tui_picker.write_records_atomic(self.records_file, recs)
        return recs

    def _set_effort(self, entry: ModelEntry, level: str) -> None:
        self.active_efforts[entry.model] = level
        if level == entry.initial_effort:
            self.stepped_models.discard(entry.model)
        else:
            self.stepped_models.add(entry.model)

    def step(self, key: str, delta: int, pos: str, *, persist: bool = False) -> str:
        if self._is_flat_active() or not key.startswith("m:"):
            return ""
        try:
            idx = int(key.split(":", 1)[1])
        except ValueError:
            return ""
        entry = self.by_index.get(idx)
        if entry is None or len(entry.levels) < 2:
            return ""
        current = self.active_efforts.get(entry.model, entry.initial_effort)
        cur_idx = entry.levels.index(current) if current in entry.levels else 0
        nxt_idx = max(0, min(len(entry.levels) - 1, cur_idx + delta))
        if nxt_idx == cur_idx:
            return ""  # Clamped at min/max boundary: zero flicker
        self._set_effort(entry, entry.levels[nxt_idx])
        if persist:
            self.save_state()
        self._write_records("model")
        assert self.records_file is not None
        return tui_picker.reload_action(self.records_file, pos=pos)

    def _entry_identity_words(self, entry: ModelEntry) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", f"{entry.label} {entry.model}".casefold()))

    def _should_auto_flat(self, query: str) -> bool:
        return tui_picker.effort_filter(query, EFFORT_ALIASES, (
            (f"{entry.label} {entry.model}", self._base_search_text(entry), entry.levels)
            for entry in self.entries
        ))

    def sync_query(self, key: str, pos: str, query: str) -> str:
        del key, pos
        if self.manual_flat_flag is not None and self.manual_flat_flag.exists():
            return ""
        want_flat = self._should_auto_flat(query)
        assert self.auto_flat_flag is not None
        assert self.records_file is not None
        if want_flat and not self.auto_flat_flag.exists():
            self.auto_flat_flag.write_text("1", encoding="utf-8")
            self._write_records("flat")
            return tui_picker.reload_action(
                self.records_file,
                border_label=BORDER_LABEL_FLAT,
            )
        if not want_flat and self.auto_flat_flag.exists():
            self.auto_flat_flag.unlink(missing_ok=True)
            self._write_records("model")
            return tui_picker.reload_action(
                self.records_file,
                border_label=BORDER_LABEL_MODEL,
            )
        return ""

    def toggle_view(self, key: str, pos: str, query: str) -> str:
        del pos
        assert self.manual_flat_flag is not None
        assert self.auto_flat_flag is not None
        assert self.records_file is not None
        entry = self._entry_from_key(key)
        target = ""
        if self._is_flat_active():
            self.manual_flat_flag.unlink(missing_ok=True)
            self.auto_flat_flag.unlink(missing_ok=True)
            if entry:
                target = f"m:{entry.index}"
                level = key.split(":", 2)[-1]
                if level in entry.levels:
                    self._set_effort(entry, level)
                    self.save_state()
        else:
            self.manual_flat_flag.touch()
            self.auto_flat_flag.unlink(missing_ok=True)
            if entry:
                target = f"v:{entry.index}:{self.active_efforts[entry.model]}"
        return tui_picker.refresh_action(self.current_page(), self.records_file, target, query,
                                         columns=self.columns, color=self.color)

    def current_page(self, view: str | None = None) -> tui_picker.PickerPage:
        if view is None:
            view = "flat" if self._is_flat_active() else "model"
        return self.build_page("flat" if view == "flat" else "model")

    def render(self, view: str | None = None) -> str:
        page = self.current_page(view)
        pad_width = max(tui_picker.SEARCH_PAD_WIDTH, self.columns + 40)
        return tui_picker.format_records(page, search_pad_width=pad_width, color=self.color)

    def _entry_from_key(self, key: str) -> ModelEntry | None:
        parts = key.split(":", 2)
        if len(parts) >= 2 and parts[0] in ("m", "v") and parts[1].isdecimal():
            return self.by_index.get(int(parts[1]))
        return None

    def _write_edit_result(self, payload: Mapping[str, Any]) -> None:
        if self.edit_result_file is None:
            return
        tmp = self.edit_result_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.edit_result_file)

    def _consume_edit_result(self) -> dict[str, Any] | None:
        if self.edit_result_file is None or not self.edit_result_file.exists():
            return None
        try:
            data = json.loads(self.edit_result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        finally:
            self.edit_result_file.unlink(missing_ok=True)
        return data if isinstance(data, dict) else None

    def edit_compaction(self, key: str) -> bool:
        entry = self._entry_from_key(key)
        if entry is None:
            self._write_edit_result({"status": "cancelled"})
            return False
        paths = compaction_sync.resolve_paths()
        claude_settings = compaction_sync._read_json_dict(paths.claude_settings_path)
        claude_routing = compaction_sync._read_json_dict(paths.claude_routing_path)
        c_kind, live_window = compaction_sync.resolve_claude_compaction_state(
            entry.model, claude_settings, claude_routing,
        )
        cur_note = ""
        if c_kind == "auto":
            cur_note = "auto（Claude 自动默认）"
        elif entry.compaction_override_note and live_window is not None:
            cur_note = f"{compaction_sync.format_window_label(live_window)}（{entry.compaction_override_note}）"
        report = compaction_sync.edit_compaction_interactive(
            model_id=entry.model,
            display_label=entry.label,
            context_tokens=entry.context_tokens,
            current_window=live_window if c_kind == "fixed" else entry.auto_compact_window,
            current_note=cur_note,
            paths=paths,
            require_target="claude",
            color=self.color,
        )
        if report is None:
            self._write_edit_result({"status": "cancelled"})
            return False
        self._write_edit_result({"status": "saved", "key": key, "model": entry.model, "window": report.window})
        return True

    def sync_compaction(self, key: str, pos: str, query: str = "", *, persist: bool = False) -> str:
        del persist
        if self._entry_from_key(key) is None:
            return ""
        edit_result = self._consume_edit_result()
        if edit_result is not None and edit_result.get("status") != "saved":
            return ""
        paths = compaction_sync.resolve_paths()
        claude_settings = compaction_sync._read_json_dict(paths.claude_settings_path)
        claude_routing = compaction_sync._read_json_dict(paths.claude_routing_path)
        store = compaction_sync.load_store(paths.store_path)

        picker_desc: dict[str, str] = {}
        if isinstance(claude_settings, Mapping):
            opts = (claude_settings.get("modelPicker") or {}).get("options")
            if isinstance(opts, list):
                for item in opts:
                    if isinstance(item, Mapping) and isinstance(item.get("model"), str):
                        desc = item.get("description")
                        if isinstance(desc, str):
                            picker_desc[item["model"]] = display_text(desc)

        updated_entries: list[ModelEntry] = []
        changed = False
        for entry in self.entries:
            c_kind, c_val = compaction_sync.resolve_claude_compaction_state(
                entry.model, claude_settings, claude_routing,
            )
            if c_kind == "auto":
                new_win = None
            elif c_kind == "fixed":
                new_win = c_val
            elif entry.model in store:
                new_win = store[entry.model]
            else:
                new_win = entry.auto_compact_window
            new_desc = picker_desc.get(entry.model, entry.description)
            if new_win != entry.auto_compact_window or new_desc != entry.description:
                changed = True
                updated_entries.append(
                    replace(entry, auto_compact_window=new_win, description=new_desc)
                )
            else:
                updated_entries.append(entry)

        if changed:
            self.entries = tuple(updated_entries)
            self.by_index = {e.index: e for e in self.entries}
            self.by_model = {e.model: e for e in self.entries}
            if self.state_file is not None:
                self.save_state()
        view = "flat" if self._is_flat_active() else "model"
        page = self.current_page(view)
        pad_width = max(tui_picker.SEARCH_PAD_WIDTH, self.columns + 40)
        recs = tui_picker.format_records(page, search_pad_width=pad_width, color=self.color)
        assert self.records_file is not None
        tui_picker.write_records_atomic(self.records_file, recs)

        # Locate the edited row by exact key; if the active filter query no longer matches
        # the updated row (e.g. searching "950K" then changing to 450K), clear the query so
        # Enter never silently launches a different model.
        target_pos: int | str = pos
        need_clear_query = False
        query_tokens = [tok for tok in query.strip().casefold().split() if tok]
        for idx, row in enumerate(page.rows, 1):
            if row.key == key:
                if query_tokens:
                    haystack = (
                        f"{tui_picker.strip_ansi(row.wide_summary)} {row.search_text}"
                    ).casefold()
                    if not all(tok in haystack for tok in query_tokens):
                        need_clear_query = True
                        target_pos = idx
                else:
                    target_pos = idx
                break
        return tui_picker.reload_action(
            self.records_file,
            pos=target_pos,
            clear_query=need_clear_query,
        )

    def dispatch(self, raw: str) -> str:
        parts = raw.rstrip("\r\n").split("\x1f")
        action = parts[0] if parts else ""
        if action == "refresh-view":
            return self.refresh_view(parts[1], parts[2])
        if action == "step":
            key = parts[1] if len(parts) > 1 else ""
            delta = int(parts[2]) if len(parts) > 2 and parts[2] else 1
            pos = parts[3] if len(parts) > 3 else "1"
            return self.step(key, delta, pos, persist=False)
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
        if action == "sync-compaction":
            key = parts[1] if len(parts) > 1 else ""
            pos = parts[2] if len(parts) > 2 else "1"
            query = parts[3] if len(parts) > 3 else ""
            return self.sync_compaction(key, pos, query, persist=False)
        if action == "render":
            view = parts[1] if len(parts) > 1 else None
            return self.render(view)
        return ""

    def resolve_text_input(self, value: str) -> str | tui_picker.PickerPage | None:
        """Allow plain-text fallback inputs like '1 max' or 'kimi high'."""
        if value.strip().casefold() == "r":
            if not self.refresh():
                print("目录刷新失败，保留原列表", file=sys.stderr)
            return self.current_page()
        tokens = value.strip().casefold().split()
        if len(tokens) < 2:
            return None
        last_effort = EFFORT_ALIASES.get(tokens[-1])
        if last_effort is None:
            return None
        prefix = tokens[:-1]
        # Numeric index + effort (e.g. "1 max", "2 low").
        if len(prefix) == 1 and prefix[0].isdecimal():
            entry = self.by_index.get(int(prefix[0]))
            if entry is not None and last_effort in entry.levels:
                return f"v:{entry.index}:{last_effort}"
            return None
        # If the trailing effort token is literally a whole word in a single
        # matching model's name (e.g. "qwen max" -> "Qwen 3.8 Max"), let normal
        # model matching pick that model with its default effort.
        direct = [
            e
            for e in self.entries
            if all(tok in self._base_search_text(e).casefold() for tok in prefix)
            and tokens[-1] in self._entry_identity_words(e)
        ]
        if len(direct) == 1:
            return None
        matches = [
            e
            for e in self.entries
            if all(tok in self._base_search_text(e).casefold() for tok in prefix)
            and last_effort in e.levels
        ]
        if len(matches) == 1:
            return f"v:{matches[0].index}:{last_effort}"
        return None

    def resolve_selection(self, selected_key: str) -> ModelSelection:
        parts = selected_key.split(":", 2)
        entry = self.by_index.get(int(parts[1])) if len(parts) >= 2 and parts[1].isdecimal() else None
        if entry is None:
            raise ValueError("模型选择器没有返回有效选项")
        if parts[0] == "v" and len(parts) == 3:
            chosen = parts[2]
            explicit = chosen != entry.initial_effort
        elif parts[0] == "m" and len(parts) == 2:
            chosen = self.active_efforts.get(entry.model, entry.initial_effort)
            explicit = entry.model in self.stepped_models
        else:
            raise ValueError("模型选择器没有返回有效选项")
        if chosen not in (entry.levels or ("",)):
            raise ValueError(f"{entry.model} 没有可选档位 {chosen!r}")
        return ModelSelection(
            model=entry.model,
            levels=entry.levels,
            effort=chosen if chosen in NATIVE_EFFORT_LEVELS else None,
            effort_source="manual" if explicit else entry.initial_source,
            explicit_effort=explicit,
            base_effort=entry.base_effort,
        )


def picker_records(
    choices: list[dict],
    models: dict,
    default: str,
    *,
    settings: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    cli_effort: str | None = None,
    color: bool | None = None,
) -> str:
    entries = _build_entries(
        choices,
        models,
        settings=settings,
        extra=extra,
        cli_effort=cli_effort,
    )
    session = ClaudePickerSession(entries, default, color=color)
    return tui_picker.format_records(session.build_page("model"), color=session.color)


def select_with_text(
    choices: list[dict],
    models: dict,
    default: str,
    *,
    settings: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    cli_effort: str | None = None,
    is_resume: bool = False,
) -> str:
    entries = _build_entries(
        choices,
        models,
        settings=settings,
        extra=extra,
        cli_effort=cli_effort,
        is_resume=is_resume,
    )
    session = ClaudePickerSession(entries, default, is_resume=is_resume, cli_effort=cli_effort, color=False)
    selected_key = tui_picker.select_with_text(
        session.build_page("model"),
        text_resolver=session.resolve_text_input,
        extra_prompt="可输入「序号 档位」",
    )
    return session.resolve_selection(selected_key).model


def _make_short_tempdir() -> tempfile.TemporaryDirectory[str]:
    base = tempfile.gettempdir()
    if len(os.fsencode(base)) > 64 and Path("/tmp").is_dir():
        return tempfile.TemporaryDirectory(prefix="cp-", dir="/tmp")
    return tempfile.TemporaryDirectory(prefix="cp-")


def select_model_and_effort(
    options: list[dict],
    models: Mapping[str, Mapping[str, Any]],
    default: str,
    *,
    settings: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    cli_effort: str | None = None,
    cli_autocompact: str | None = None,
    remembered_efforts: Mapping[str, str] | None = None,
    remembered_base_efforts: Mapping[str, str] | None = None,
    is_resume: bool = False,
    default_badge: str = "默认",
) -> ModelSelection:
    choices = [option for option in options if option.get("model") in models]
    if not choices:
        raise ValueError("没有找到可选择的模型")
    if default not in {option["model"] for option in choices}:
        default = choices[0]["model"]

    entries = _build_entries(
        choices,
        models,
        settings=settings,
        extra=extra,
        cli_effort=cli_effort,
        cli_autocompact=cli_autocompact,
        remembered_efforts=remembered_efforts,
        remembered_base_efforts=remembered_base_efforts,
        is_resume=is_resume,
    )
    with _make_short_tempdir() as td:
        workdir = Path(td)
        session = ClaudePickerSession(
            entries,
            default,
            default_badge=default_badge,
            is_resume=is_resume,
            cli_effort=cli_effort,
            cli_autocompact=cli_autocompact,
            overrides=_picker_overrides(extra),
            workdir=workdir,
        )
        session.init_workdir_files()
        page = session.build_page("model")
        with tui_picker.PickerServer(session, workdir / "s.sock") as server:
            bindings = tui_picker.DynamicBindings(
                helper_command=(sys.executable, str(Path(__file__).resolve()), "--_picker-helper"),
                state_file=session.state_file,
                auto_flat_flag=session.auto_flat_flag,
                manual_flat_flag=session.manual_flat_flag,
                family_label_file=session.family_label_file,
                flat_label_file=session.flat_label_file,
                next_pos_file=None,
                socket_path=server.socket_path,
                nc_executable=server.nc_executable,
                allow_step=True,
                allow_view_toggle=True,
                allow_route_toggle=False,
                allow_refresh=True,
                refresh_with_key=True,
                allow_compaction_edit=True,
                render_on_resize=True,
                auto_flat_tokens=AUTO_FLAT_TOKENS,
                use_query_view_sync=True,
                empty_query_hint_wide=EMPTY_HINT_WIDE,
                empty_query_hint_narrow=EMPTY_HINT_NARROW,
                active_query_hint_wide=ACTIVE_HINT_WIDE,
                active_query_hint_narrow=ACTIVE_HINT_NARROW,
                flat_empty_hint_wide=FLAT_EMPTY_HINT_WIDE,
                flat_empty_hint_narrow=FLAT_EMPTY_HINT_NARROW,
                flat_active_hint_wide=FLAT_ACTIVE_HINT_WIDE,
                flat_active_hint_narrow=FLAT_ACTIVE_HINT_NARROW,
            )
            selected_key = tui_picker.select(
                page,
                bindings=bindings,
                text_resolver=session.resolve_text_input,
                extra_text_prompt="可输入「序号 档位」 · r 刷新",
                page_builder=session.current_page,
            )
            if not server.socket_path:
                session.reload_mutable_state()
        selection = session.resolve_selection(selected_key)

    entry = session.by_model[selection.model]
    effort_suffix = f" · 推理 {selection.effort}" if selection.effort else ""
    print(
        f"启动 {entry.label} · 上下文 {compact_tokens(entry.context_tokens)}{effort_suffix}",
        file=sys.stderr,
    )
    return selection


def select_model(options: list[dict], models: dict, default: str) -> str:
    return select_model_and_effort(options, models, default).model


def _run_picker_helper(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_step = sub.add_parser("step")
    p_step.add_argument("--state", required=True)
    p_step.add_argument("--key", default="")
    p_step.add_argument("--delta", type=int, default=1)
    p_step.add_argument("--pos", default="1")

    p_sync = sub.add_parser("sync-query")
    p_sync.add_argument("--state", required=True)
    p_sync.add_argument("--key", default="")
    p_sync.add_argument("--pos", default="1")
    p_sync.add_argument("--query", default="")

    p_toggle = sub.add_parser("toggle-view")
    p_toggle.add_argument("--state", required=True)
    p_toggle.add_argument("--key", default="")
    p_toggle.add_argument("--pos", default="1")
    p_toggle.add_argument("--query", default="")

    p_render = sub.add_parser("render")
    p_render.add_argument("--state", required=True)
    p_render.add_argument("--view")

    p_refresh = sub.add_parser("refresh-view")
    p_refresh.add_argument("--state", required=True)
    p_refresh.add_argument("--key", default="")
    p_refresh.add_argument("--query", default="")

    p_edit_cmp = sub.add_parser("edit-compaction")
    p_edit_cmp.add_argument("--state", required=True)
    p_edit_cmp.add_argument("--key", default="")

    p_sync_cmp = sub.add_parser("sync-compaction")
    p_sync_cmp.add_argument("--state", required=True)
    p_sync_cmp.add_argument("--key", default="")
    p_sync_cmp.add_argument("--pos", default="1")
    p_sync_cmp.add_argument("--query", default="")

    ns = parser.parse_args(argv)
    session = ClaudePickerSession.load_state(Path(ns.state))
    if ns.cmd == "refresh-view":
        out = session.refresh_view(ns.key, ns.query)
    elif ns.cmd == "step":
        out = session.step(ns.key, ns.delta, ns.pos, persist=True)
    elif ns.cmd == "sync-query":
        out = session.sync_query(ns.key, ns.pos, ns.query)
    elif ns.cmd == "toggle-view":
        out = session.toggle_view(ns.key, ns.pos, ns.query)
    elif ns.cmd == "render":
        out = session.render(ns.view)
    elif ns.cmd == "edit-compaction":
        session.edit_compaction(ns.key)
        out = ""
    elif ns.cmd == "sync-compaction":
        out = session.sync_compaction(ns.key, ns.pos, ns.query, persist=True)
    else:
        out = ""
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--_picker-helper":
        raise SystemExit(_run_picker_helper(sys.argv[2:]))

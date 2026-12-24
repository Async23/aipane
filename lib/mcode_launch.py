"""Optional MCode launch picker. Native account, permissions and session IDs stay intact."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path

import agy_catalog
import compaction_sync as cs
import model_catalog as mc
import model_config as cfg
import model_sync
import tui_picker as ui


def state_path(env: Mapping[str, str]) -> Path:
    home = mc._home_dir(env)
    config = cfg.mcode_path(env, home)
    base = mc.state_root(env) / "mcode"
    if config != home / ".minimax/config.yaml":
        base /= hashlib.sha256(str(config.resolve()).encode()).hexdigest()[:16]
    return base / "picker-state.json"


def _settings_default(items: Sequence[mc.ModelCandidate]) -> str:
    return next((c.model_id for c in items if c.is_tool_default), "")


def _preference(items: Sequence[mc.ModelCandidate], env: Mapping[str, str]) -> tuple[str, str]:
    choices = {item.model_id for item in items}
    override = env.get("AIPANE_MCODE_DEFAULT_MODEL", "")
    if override in choices:
        return override, "指定"
    state = mc._read_json_dict(state_path(env))
    default = _settings_default(items)
    last = state.get("model")
    if state.get("last_default") == default and isinstance(last, str) and last in choices:
        return last, "上次"
    return default, "默认"


def preferred(items: Sequence[mc.ModelCandidate], env: Mapping[str, str]) -> str:
    return _preference(items, env)[0]


def _source(candidate: mc.ModelCandidate) -> str:
    prefix = "custom_provider:"
    if candidate.provider.startswith(prefix):
        return candidate.provider[len(prefix):].removeprefix("aipane-")
    return candidate.route_label or candidate.provider or "默认"


def _billing(inventory: dict) -> dict[str, str]:
    return {
        f"custom_provider:{model_sync._route_key(row['provider'])}/{row['id']}": ui.display_text(row.get("billing") or "")
        for row in inventory.get("models", []) if "m" in row.get("targets", "cpm")
    }


def _inventory(env: Mapping[str, str], home: Path) -> dict:
    inventory = cfg.read_registry(env, home)
    if inventory.get("models") or inventory.get("providers"):
        model_sync.validate(inventory)
    return inventory


def _compression(item: mc.ModelCandidate) -> str:
    trigger = item.compaction_trigger
    if not trigger:
        return "原生压缩"
    label = f"{trigger * 100:g}%" if trigger <= 1 else cs.format_window_label(int(trigger))
    return f"全局压缩 {label}"


def _identity(item: mc.ModelCandidate, cost: str) -> str:
    return ui.display_text(" ".join((
        item.model_id, item.display_name, item.canonical_id, item.route_label, _source(item), cost,
        ui.model_search_aliases(item.model_id, item.display_name),
        ui.compact_tokens(item.context_window), str(item.context_window), _compression(item),
        ui.capability_search(item.max_tokens, item.inputs),
        *(ui.compact_tokens(x) for x in item.context_options),
    )))


def _level_label(level: str) -> str:
    if level == "default":
        return "默认"
    return ui.display_text(ui.DEFAULT_EFFORT_SHORT.get(level, level))


def _level_list(labels: Sequence[str], width: int) -> str:
    """Keep whole level names even in a narrow split."""
    for sep in (" · ", " "):
        text = sep.join(labels)
        if ui.cell_width(text) <= width:
            return text
    for end in range(len(labels) - 1, 0, -1):
        text = " ".join(labels[:end]) + " …"
        if ui.cell_width(text) <= width:
            return text
    return "…"


def picker_page(items: Sequence[mc.ModelCandidate], *, env: Mapping[str, str], columns: int,
                billing: Mapping[str, str], expanded: bool = False) -> ui.PickerPage:
    """Both views have one action per model. MCode's TUI cannot accept an effort."""
    selected, badge = _preference(items, env)
    color = ui.color_enabled(env)
    names = [ui.display_text(c.display_name) for c in items]
    sources = [ui.display_text(billing.get(c.model_id) or _source(c)) for c in items]
    contexts = [ui.compact_tokens(c.context_window) for c in items]
    levels: list[tuple[str, ...]] = []
    for item in items:
        supported = item.supported_efforts
        if expanded and supported:
            levels.append(tuple(_level_label(level) for level in supported))
        elif item.default_effort:
            levels.append((_level_label(item.default_effort),))
        elif len(supported) == 1:
            levels.append((_level_label(supported[0]),))
        else:
            levels.append(("原生",))
    heading = "可用档位" if expanded else "配置档位"
    label_column = (4, ("标记", badge))
    name_column = (16, ["模型", *names])
    context_column = (6, ["上下文", *contexts])
    level_min = max((ui.cell_width(" ".join(row)) for row in levels), default=0)
    level_column = (max(8, min(24, level_min)), [heading, *(" · ".join(row) for row in levels)])
    badge_w, ctx_w, src_w, name_w, level_w = ui.fit_columns(
        columns, label_column, context_column, (8, ["用量来源", *sources]), name_column, level_column,
    )
    compact_label = (0, ()) if expanded and columns < 54 and level_min > 15 else label_column
    narrow_badge, narrow_level, narrow_name = ui.fit_columns(
        columns, compact_label, level_column, name_column, compact=True,
    )

    def line(name: str, labels: Sequence[str], ctx: str, source: str, marker: str, *, compact: bool) -> str:
        level = _level_list(labels, narrow_level if compact else level_w)
        if labels != (heading,):
            level = ui.style_accent(level, color=color)
        if compact:
            cells = (ui.cell(name, narrow_name), ui.cell(level, narrow_level))
            if narrow_badge:
                cells += (ui.cell(marker, narrow_badge),)
        else:
            cells = (ui.cell(name, name_w), ui.cell(level, level_w), ui.cell(ctx, ctx_w),
                     ui.cell(source, src_w), ui.cell(marker, badge_w))
        return "  ".join(cells).rstrip()

    rows = []
    index = 1
    for n, (item, name, level, ctx, source) in enumerate(zip(items, names, levels, contexts, sources), 1):
        marker = badge if item.model_id == selected else ""
        if marker:
            index = n
        cost = ui.display_text(billing.get(item.model_id) or item.route_label or source)
        supported = " / ".join(ui.display_text(x) for x in item.supported_efforts)
        configured = f" · 配置 {_level_label(item.default_effort)}" if item.default_effort else ""
        if ui.cell_width(f"可用 {supported}{configured}") > columns - ui.ROW_CHROME_WIDTH:
            supported = " ".join(_level_label(x) for x in item.supported_efforts)
        level_line = (f"可用 {supported}" if supported else "档位由原生管理") + configured
        context = " / ".join(ui.compact_tokens(size) for size in item.context_options) or ctx
        limits = ui.model_capabilities(item.max_tokens, item.inputs)
        details = "\n".join((
            ui.style_bold(ui.display_text(item.model_id), color=color),
            level_line,
            " · ".join(filter(None, (f"上下文 {context}", limits))),
            f"{cost} · {_compression(item)}",
        ))
        tokens = [term for x in item.supported_efforts for term in ui.EFFORT_SEARCH_TERMS.get(x, (x,))]
        search = ui.display_text(" ".join((
            _identity(item, cost), *tokens, item.default_effort, marker,
        )))
        cells = (name, level, ui.style_dim(ctx, color=color),
                 ui.style_dim(source, color=color), ui.style_badge(marker, color=color))
        rows.append(ui.PickerRow(
            key=item.model_id, wide_summary=line(*cells, compact=False), narrow_summary=line(*cells, compact=True),
            details=details, search_text=search,
            plain_label=f"{name} · {source} · {ctx} · {level_line}",
        ))
    header = ("模型", (heading,), "上下文", "用量来源", "标记")
    return ui.PickerPage(
        header_wide=line(*header, compact=False), header_narrow=line(*header, compact=True),
        rows=tuple(rows), default_index=index,
        border_label=EXPANDED_LABEL if expanded else MODEL_LABEL,
        subtitle="只选择本次模型 · 档位仅供筛选，启动后用 /model 调整",
        subtitle_narrow="只选模型 · /model 调档",
        ghost=ui.MODEL_SEARCH_HINT, preview_lines=5,
        model_search=True,
    )


MODEL_LABEL = " MiniMax Code · 选择模型 "
EXPANDED_LABEL = " MiniMax Code · 可用档位（只读） "
LEVEL_ALIASES = {alias: level for level, terms in ui.EFFORT_SEARCH_TERMS.items() for alias in terms}
CATALOG_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


class MCodePicker:
    """Keep one public catalog snapshot for resize, filter, and helper fallback."""

    def __init__(self, workdir: Path, env: Mapping[str, str], items: list[mc.ModelCandidate],
                 billing: dict[str, str]) -> None:
        self.env = env
        self.items = items
        self.billing = billing
        self.state_file = workdir / "state.json"
        self.records = workdir / "records.dat"
        self.auto = workdir / "auto"
        self.manual = workdir / "manual"

    def save(self) -> None:
        # Only catalog metadata crosses into the helper, never registry routes or config.yaml.
        agy_catalog.atomic_write_json(self.state_file, {
            "items": [asdict(item) for item in self.items], "billing": self.billing,
        })

    @classmethod
    def load(cls, path: Path, env: Mapping[str, str]) -> MCodePicker:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(path.parent, env, [mc.ModelCandidate(**item) for item in data["items"]], data["billing"])

    def page(self) -> ui.PickerPage:
        return picker_page(self.items, env=self.env, columns=ui.picker_columns(), billing=self.billing,
                           expanded=self.auto.exists() or self.manual.exists())

    def refresh(self) -> bool:
        home = mc._home_dir(self.env)
        try:
            items, _ = mc._load_mcode(self.env, home)
            billing = _billing(_inventory(self.env, home))
        except CATALOG_ERRORS:
            return False
        if not items:
            return False
        self.items, self.billing = items, billing
        self.save()
        return True

    def text_input(self, query: str) -> ui.PickerPage | None:
        if query.casefold() != "r":
            return None
        if not self.refresh():
            print(REFRESH_FAILED, file=sys.stderr)
        return self.page()

    def _expand_for(self, query: str) -> bool:
        return ui.effort_filter(query, LEVEL_ALIASES, (
            (f"{item.display_name} {item.model_id}", _identity(item, self.billing.get(item.model_id, "")),
             item.supported_efforts) for item in self.items
        ))

    def dispatch(self, request: str) -> str:
        action, *parts = request.rstrip("\r\n").split("\x1f")
        warning = ""
        if action == "render":
            return ui.format_records(self.page())
        if action == "refresh-view":
            key, query = parts
            if not self.refresh():
                warning = REFRESH_FAILED
            elif not key and not self.manual.exists() and self._expand_for(query):
                self.auto.touch()
        elif action == "toggle-view":
            key, _, query = parts
            if self.manual.exists() or self.auto.exists():
                self.manual.unlink(missing_ok=True)
                self.auto.unlink(missing_ok=True)
            else:
                self.manual.touch()
        elif action == "sync-query":
            key, _, query = parts
            if self.manual.exists():
                return ""
            expanded = self._expand_for(query)
            if expanded == self.auto.exists():
                return ""
            if expanded:
                self.auto.touch()
            else:
                self.auto.unlink(missing_ok=True)
        else:
            return ""
        page = self.page()
        return ui.refresh_action(page, self.records, key, query, columns=ui.picker_columns(), warning=warning)

    def select(self) -> str:
        family, flat = self.state_file.parent / "model-label", self.state_file.parent / "flat-label"
        family.write_text(MODEL_LABEL, encoding="utf-8")
        flat.write_text(EXPANDED_LABEL, encoding="utf-8")
        with ui.PickerServer(self, self.state_file.parent / "s", env=dict(self.env)) as server:
            if not server.socket_path:
                self.save()
            bindings = ui.DynamicBindings(
                helper_command=(sys.executable, str(Path(__file__).resolve())),
                state_file=self.state_file, socket_path=server.socket_path, nc_executable=server.nc_executable,
                allow_step=False, allow_view_toggle=True, allow_refresh=True, refresh_with_key=True,
                manual_flat_flag=self.manual, auto_flat_flag=self.auto, family_label_file=family, flat_label_file=flat,
                auto_flat_tokens=tuple(LEVEL_ALIASES), use_query_view_sync=True, render_on_resize=True,
                empty_query_hint_wide="↑/↓ 选 · Ctrl+T 可用档位 · Ctrl+R 刷新 · Enter 启动 · Esc 取消",
                empty_query_hint_narrow="Ctrl+T 档位 · Ctrl+R 刷新 · Enter",
                active_query_hint_wide="↑/↓ 选 · Ctrl+T 可用档位 · Ctrl+R 刷新 · Enter 启动 · Esc 清空",
                flat_empty_hint_wide="↑/↓ 选 · Ctrl+T 按模型 · Ctrl+R 刷新 · Enter 启动 · Esc 返回",
                flat_empty_hint_narrow="Ctrl+T 返回 · Ctrl+R 刷新 · Enter",
                flat_active_hint_wide="↑/↓ 选 · Ctrl+T 按模型 · Ctrl+R 刷新 · Enter 启动 · Esc 清空",
            )
            selected = ui.select(self.page(), bindings=bindings, text_resolver=self.text_input,
                                 extra_text_prompt="档位仅筛选，/model 调档 · r 刷新", page_builder=self.page)
            if not server.socket_path:
                self.items = self.load(self.state_file, self.env).items
        if selected not in {item.model_id for item in self.items}:
            raise ValueError("所选模型不在当前目录中")
        return selected


REFRESH_FAILED = "目录刷新失败，保留原列表"


def _inject_keys(env: dict[str, str], home: Path, inventory: dict) -> None:
    """Export local references only to the native client, never to the picker."""
    routes = inventory.get("providers", {})
    path = cfg.mcode_path(env, home)
    if not routes or not path.is_file():
        return
    native = cfg.mcode_config(path.read_text(encoding="utf-8"), path)
    custom = native.get("custom_provider") or {}
    paths = cs.resolve_paths(env=env)
    for pid, route in routes.items():
        entry = custom.get(model_sync._route_key(pid))
        if not entry:
            continue
        var = model_sync.key_variable(pid)
        opts = entry.get("options") or {}
        if (opts.get("baseURL") != route.get("base_url") or opts.get("apiKey") != model_sync.key_reference(pid)
                or entry.get("api") != route.get("api")):
            print(f"aipane: {pid} 配置已变化，不加载其认证", file=sys.stderr)
            continue
        try:
            env[var] = model_sync.pi_key(paths, pid, route)
        except (ValueError, cs.CompactionSyncError):
            print(f"aipane: {pid} 本机认证不可用，请核对 Pi 配置", file=sys.stderr)


def launch(argv: Sequence[str]) -> int:
    env = dict(os.environ)
    home = mc._home_dir(env)
    for key in tuple(env):
        if key.startswith("AIPANE_MCODE_") and key.endswith("_KEY"):
            env.pop(key)
    path = env.pop("AIPANE_MCODE_BIN", "") or "mcode"
    binary = shutil.which(path)
    if not binary or Path(binary).resolve() == Path(sys.argv[0]).resolve():
        raise ValueError("找不到独立的 mcode 可执行文件")
    auto = env.pop("AIPANE_AUTO_RESUME", "") == "1"
    args = list(argv)
    other_profile = any(x == "--profile" or x.startswith("--profile=") for x in args)
    inventory = {}
    if not other_profile and not any(x in ("--help", "-h", "--version", "-V") for x in args):
        try:
            inventory = _inventory(env, home)
        except CATALOG_ERRORS:
            print("aipane: 模型清单读取失败，沿用 MiniMax Code 自身的认证", file=sys.stderr)
    use_menu = not auto and not args and sys.stdin.isatty() and sys.stderr.isatty() and sys.stdout.isatty()
    if use_menu:
        items, warnings = mc._load_mcode(env, home)
        for warning in warnings:
            print(warning, file=sys.stderr)
        if items:
            with tempfile.TemporaryDirectory(prefix="mp-") as directory:
                picker = MCodePicker(Path(directory), env, items, _billing(inventory))
                selected = picker.select()
                items = picker.items
            args = ["--model", selected]
            try:
                agy_catalog.atomic_write_json(state_path(env), {
                    "version": 1, "model": selected, "last_default": _settings_default(items),
                })
            except OSError:
                print("aipane: 无法保存选择，仍使用所选模型启动", file=sys.stderr)
            choice = next(item for item in items if item.model_id == selected)
            print(f"启动 {ui.display_text(choice.display_name)} · {ui.compact_tokens(choice.context_window)}"
                  f" · {ui.display_text(_source(choice))}", file=sys.stderr)
            # Refresh may have added a provider while the menu was open.
            try:
                inventory = _inventory(env, home)
            except CATALOG_ERRORS:
                inventory = {}
    try:
        _inject_keys(env, home, inventory)
    except (OSError, ImportError, ValueError, KeyError, TypeError, AttributeError, cs.CompactionSyncError):
        print("aipane: 无法加载本机网关认证，请检查 PyYAML 和本机配置", file=sys.stderr)
    os.execve(binary, [binary, *args], env)
    return 0


if __name__ == "__main__":
    # Internal fzf helper when the in-process socket is unavailable.
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("action", choices=["refresh-view", "toggle-view", "sync-query", "render"])
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--key", default="")
    parser.add_argument("--pos", default="")
    parser.add_argument("--query", default="")
    opts = parser.parse_args()
    session = MCodePicker.load(opts.state, os.environ)
    fields = [opts.action, opts.key, opts.query]
    if opts.action != "refresh-view":
        fields.insert(2, opts.pos)
    sys.stdout.write(session.dispatch("\x1f".join(fields)))

"""Optional MCode launch picker. Native account, permissions and session IDs stay intact."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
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


def preferred(items: Sequence[mc.ModelCandidate], env: Mapping[str, str]) -> str:
    choices = {item.model_id for item in items}
    override = env.get("AIPANE_MCODE_DEFAULT_MODEL", "")
    if override in choices:
        return override
    state = mc._read_json_dict(state_path(env))
    default = _settings_default(items)
    if state.get("last_default") == default and state.get("model") in choices:
        return state["model"]
    return default


def _source(candidate: mc.ModelCandidate) -> str:
    prefix = "custom_provider:"
    if candidate.provider.startswith(prefix):
        return candidate.provider[len(prefix):].removeprefix("aipane-")
    return candidate.route_label or candidate.provider or "默认"


def picker_page(items: Sequence[mc.ModelCandidate], *, env: Mapping[str, str], columns: int,
                billing: Mapping[str, str]) -> ui.PickerPage:
    selected = preferred(items, env)
    color = ui.color_enabled(env)
    labels = [ui.display_text(c.display_name) for c in items]
    sources = [ui.display_text(_source(c)) for c in items]
    contexts = [cs.format_window_label(c.context_window) if c.context_window else "—" for c in items]
    wide = ui.fit_columns(columns, (18, labels), (10, [*sources, "提供方"]), (6, [*contexts, "上下文"]))
    narrow = ui.fit_columns(columns, (16, labels), (8, [*sources, "提供方"]), compact=True)

    def format_line(title: str, source: str, ctx: str, compact: bool) -> str:
        widths = narrow if compact else wide
        cells = [ui.style_bold(ui.cell(title, widths[0]), color=color),
                 ui.style_accent(ui.cell(source, widths[1]), color=color)]
        if not compact:
            cells.append(ui.style_dim(ui.cell(ctx, widths[2]), color=color))
        return "  ".join(cells)

    rows = []
    index = 1
    for n, (item, title, source, ctx) in enumerate(zip(items, labels, sources, contexts), 1):
        if item.model_id == selected:
            index = n
        cost = ui.display_text(billing.get(item.model_id) or item.route_label)
        levels = " / ".join(ui.display_text(e) for e in item.supported_efforts if e != "default")
        hint = f"思考 {levels} · /model 调整" if levels else "沿用模型默认设置"
        rows.append(ui.PickerRow(
            key=item.model_id,
            wide_summary=format_line(title, source, ctx, False),
            narrow_summary=format_line(title, source, ctx, True),
            details=f"{item.model_id}\n{cost} · 上下文 {ctx}\n{hint}",
            search_text=f"{item.model_id} {title} {source} {cost} {item.canonical_id}",
            plain_label=f"{title} · {source} · {ctx}",
        ))
    return ui.PickerPage(
        header_wide=format_line("模型", "提供方", "上下文", False),
        header_narrow=format_line("模型", "提供方", "", True),
        rows=tuple(rows), default_index=index, border_label=" MiniMax Code ",
        subtitle="选择本次会话的模型 · 不修改原生默认值", subtitle_narrow="选择本次会话模型",
        ghost="搜索模型、提供方或额度来源", preview_lines=3,
    )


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
            inventory = cfg.read_registry(env, home)
            if inventory.get("models") or inventory.get("providers"):
                model_sync.validate(inventory)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            print("aipane: 模型清单读取失败，沿用 MiniMax Code 自身的认证", file=sys.stderr)
            inventory = {}
    use_menu = (not auto and not args and sys.stdin.isatty() and sys.stderr.isatty()
                and sys.stdout.isatty() and env.get("TERM") != "dumb")
    if use_menu:
        items, warnings = mc._load_mcode(env, home)
        for warning in warnings:
            print(warning, file=sys.stderr)
        if items:
            billing = {f"custom_provider:{model_sync._route_key(m['provider'])}/{m['id']}": m.get("billing", "")
                       for m in inventory.get("models", []) if "m" in m.get("targets", "cpm")}

            def page() -> ui.PickerPage:
                return picker_page(items, env=env, columns=ui.picker_columns(), billing=billing)

            selected = ui.select(page(), page_builder=page)
            if selected not in {item.model_id for item in items}:
                raise ValueError("所选模型不在当前目录中")
            args = ["--model", selected]
            agy_catalog.atomic_write_json(state_path(env), {
                "version": 1, "model": selected, "last_default": _settings_default(items),
            })
    try:
        _inject_keys(env, home, inventory)
    except (OSError, ImportError, ValueError, KeyError, TypeError, AttributeError, cs.CompactionSyncError):
        print("aipane: 无法加载本机网关认证，请检查 PyYAML 和本机配置", file=sys.stderr)
    os.execve(binary, [binary, *args], env)
    return 0

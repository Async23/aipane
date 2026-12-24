"""Single-screen, history-first interactive multi-pane launcher for `ai all`.

Default view shows `(agent, route, model)` combos actually used in the past N
days (ranked by frequency, then recency), plus each unused installed agent's
default model so every harness stays visible with minimal keystrokes:
  - `Tab` / `Shift+Tab`: toggle multi-select (Space filters the search query)
  - `Ctrl+G`: toggle 1 most-used combo per installed agent (instant showcase)
  - `Ctrl+T`: toggle between "常用" (recent) and "全部" (full exact catalog),
              preserving checked items, cursor position, and search query
  - `Ctrl+O`: manually enter an unlisted `<tool>[:route] <model_id>` entry
  - `Ctrl+R`: refresh remote/CLI catalogs and rescan usage history
  - `Enter`: launch checked items (or the highlighted item if none checked)
  - `Esc`: clear query -> back to recent view (when in full view) -> cancel
  - `Ctrl+C`: cancel immediately

Prints one record per line to stdout using ASCII Unit Separator (0x1f):
    <tool>\x1f<arg1>\x1f<arg2>...
Exit codes: 0 accepted, 1 error, 2 bad usage / non-TTY, 130 cancelled.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import agy_catalog
import agy_sessions
import model_catalog as mc
import tui_picker
import usage_history as uh


_FIELD_SEP = "\x1f"

_TONE_ANSI: dict[str, str] = {
    "c": "33",  # amber / yellow (Claude)
    "x": "32",  # green (OpenAI / Codex)
    "a": "34",  # blue (Gemini / Antigravity)
    "g": "33",  # yellow (Grok)
    "k": "36",  # cyan (Kimi)
    "q": "35",  # magenta (Qwen)
    "m": "35",  # magenta (MiniMax)
    "d": "34",  # blue (DeepSeek)
}


def _style_tone(text: str, tone: str, *, color: bool) -> str:
    code = _TONE_ANSI.get(tone, "")
    if not color or not code or not text:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _format_context(tokens: int) -> str:
    if tokens <= 0:
        return ""
    if tokens >= 1_000_000:
        val = tokens / 1_000_000
        return f"{val:.1f}M".replace(".0M", "M")
    if tokens >= 1_000:
        return f"{round(tokens / 1_000)}K"
    return str(tokens)


def state_path(env: Mapping[str, str] | None = None) -> Path:
    return mc.state_root(env) / "all" / "state.json"


def load_state(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = state_path(env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or data.get("version") != 1:
        return {"version": 1, "last_keys": []}
    raw_keys = data.get("last_keys")
    last_keys = [x for x in raw_keys if isinstance(x, str) and x] if isinstance(raw_keys, list) else []
    return {"version": 1, "last_keys": last_keys}


def save_state(last_keys: Sequence[str], *, env: Mapping[str, str] | None = None) -> None:
    payload = {
        "version": 1,
        "last_keys": list(last_keys),
        "updated_at": time.time(),
    }
    try:
        agy_catalog.atomic_write_json(state_path(env), payload)
    except OSError as exc:
        print(f"ai all: 无法保存选择记录（{exc}）", file=sys.stderr)


def _with_notice(base: str, notice: str) -> str:
    if not notice:
        return base
    return f"注意: {tui_picker.display_text(notice)} · {base}"


def _catalog_index(
    catalog: mc.AggregatedCatalog,
) -> tuple[list[mc.ModelCandidate], dict[str, mc.ModelCandidate], dict[str, str], dict[str, str]]:
    """Return `(flat_candidates, by_key, group_display_by_canon, group_tone_by_canon)`."""
    flat: list[mc.ModelCandidate] = []
    by_key: dict[str, mc.ModelCandidate] = {}
    disp_map: dict[str, str] = {}
    tone_map: dict[str, str] = {}
    for group in catalog.groups:
        disp_map[group.canonical_id] = group.display_name
        tone_map[group.canonical_id] = group.tone
        for cand in group.candidates:
            if cand.key in by_key:
                continue
            by_key[cand.key] = cand
            flat.append(cand)
    return flat, by_key, disp_map, tone_map


def _usage_sort_key(
    cand: mc.ModelCandidate,
    usage: Mapping[str, uh.UsageStats],
    disp_map: Mapping[str, str],
) -> tuple[int, int, float, int, int, str]:
    st = usage.get(cand.key)
    count = st.count if st else 0
    last_used = st.last_used if st else 0.0
    label = disp_map.get(cand.canonical_id, cand.display_name).casefold()
    return (
        0 if count > 0 else 1,
        -count,
        -last_used,
        mc.TOOL_INDEX.get(cand.tool, 99),
        0 if cand.is_default_route else 1,
        label,
    )


def _catalog_sort_key(
    cand: mc.ModelCandidate,
    usage: Mapping[str, uh.UsageStats],
    disp_map: Mapping[str, str],
    tone_map: Mapping[str, str],
) -> tuple[int, int, float, int, int, str, int, int, str, str]:
    st = usage.get(cand.key)
    count = st.count if st else 0
    last_used = st.last_used if st else 0.0
    label = disp_map.get(cand.canonical_id, cand.display_name).casefold()
    tone = tone_map.get(cand.canonical_id, "n")
    return (
        0 if count > 0 else 1,
        -count,
        -last_used,
        mc.TONE_SORT_ORDER.get(tone, 99),
        0 if cand.is_default_route else 1,
        label,
        0 if cand.is_tool_default else 1,
        mc.TOOL_INDEX.get(cand.tool, 99),
        cand.route_label.casefold(),
        cand.model_id.casefold(),
    )


def _default_candidate_for_tool(
    tool: str,
    flat: Sequence[mc.ModelCandidate],
) -> mc.ModelCandidate | None:
    tool_cands = [c for c in flat if c.tool == tool and not c.hidden]
    if not tool_cands:
        tool_cands = [c for c in flat if c.tool == tool]
    if not tool_cands:
        return None
    tool_cands.sort(
        key=lambda c: (
            0 if c.is_tool_default else 1,
            0 if c.is_default_route else 1,
            c.model_id.casefold(),
        )
    )
    return tool_cands[0]


def _pick_per_tool_top(
    installed_tools: Sequence[str],
    flat: Sequence[mc.ModelCandidate],
    usage: Mapping[str, uh.UsageStats],
    disp_map: Mapping[str, str],
    *,
    max_panes: int,
) -> tuple[str, ...]:
    """Choose the single highest-usage (or default) candidate per installed agent."""
    winners: list[mc.ModelCandidate] = []
    for tool in installed_tools:
        used = [c for c in flat if c.tool == tool and c.key in usage and usage[c.key].count > 0]
        if used:
            used.sort(key=lambda c: _usage_sort_key(c, usage, disp_map))
            winners.append(used[0])
        else:
            fallback = _default_candidate_for_tool(tool, flat)
            if fallback is not None:
                winners.append(fallback)
    winners.sort(key=lambda c: _usage_sort_key(c, usage, disp_map))
    if max_panes > 0:
        winners = winners[:max_panes]
    return tuple(c.key for c in winners)


def _visible_candidates(
    mode: str,
    *,
    catalog: mc.AggregatedCatalog,
    flat: Sequence[mc.ModelCandidate],
    custom: Sequence[mc.ModelCandidate],
    usage: Mapping[str, uh.UsageStats],
    disp_map: Mapping[str, str],
    tone_map: Mapping[str, str],
    selected_keys: Sequence[str],
) -> tuple[list[mc.ModelCandidate], set[str]]:
    """Return `(ordered_candidates, fallback_default_keys)` for the current view mode."""
    by_key = {c.key: c for c in flat}
    for c in custom:
        by_key[c.key] = c

    fallback_keys: set[str] = set()
    if mode == "all":
        combined = list(custom) + list(flat)
        seen: set[str] = set()
        unique: list[mc.ModelCandidate] = []
        for c in combined:
            if c.key not in seen:
                seen.add(c.key)
                unique.append(c)
        unique.sort(
            key=lambda c: (
                0 if c.route == "manual" else 1,
                *_catalog_sort_key(c, usage, disp_map, tone_map),
            )
        )
        return unique, fallback_keys

    # Recent view: used combos + one default fallback per unused installed tool + any checked/custom.
    used_list = [c for c in flat if c.key in usage and usage[c.key].count > 0]
    used_list.sort(key=lambda c: _usage_sort_key(c, usage, disp_map))
    used_tools = {c.tool for c in used_list}

    included: list[mc.ModelCandidate] = list(used_list)
    seen_recent = {c.key for c in included}

    # Keep any checked or manually added entries visible even when switching back from "all".
    extra_selected: list[mc.ModelCandidate] = []
    for key in (*selected_keys, *(c.key for c in custom)):
        cand = by_key.get(key)
        if cand is not None and cand.key not in seen_recent:
            seen_recent.add(cand.key)
            extra_selected.append(cand)
    if extra_selected:
        included = extra_selected + included

    for tool in catalog.installed_tools:
        if tool in used_tools:
            continue
        fallback = _default_candidate_for_tool(tool, flat)
        if fallback is not None and fallback.key not in seen_recent:
            seen_recent.add(fallback.key)
            fallback_keys.add(fallback.key)
            included.append(fallback)

    if not included:
        # Defensive fallback when no tool has a default entry.
        included = sorted(flat, key=lambda c: _catalog_sort_key(c, usage, disp_map, tone_map))[:20]

    return included, fallback_keys


def parse_manual_spec(
    raw: str,
    *,
    env: Mapping[str, str],
) -> mc.ModelCandidate:
    """Parse `<tool>[:route] <model_id>` into a launchable :class:`ModelCandidate`."""
    text = raw.strip()
    parts = text.split(None, 1)
    if len(parts) != 2 or not parts[1].strip():
        raise ValueError("格式应为 <工具键>[:路线] <模型ID>，例如 c qwen4-max 或 a:gcp gemini-4-neon-xhigh")
    head, model_id = parts[0].strip(), parts[1].strip()
    if ":" in head:
        tool, route = head.split(":", 1)
        tool = tool.strip().lower()
        route = route.strip()
    else:
        tool, route = head.lower(), ""
    if tool not in mc.TOOL_ORDER:
        raise ValueError(f"未知工具键 '{tool}'（可选: c/x/d/g/p/k/a/m）")
    if any(ch in model_id for ch in ("\0", "\n", "\r", _FIELD_SEP)):
        raise ValueError("模型 ID 不能包含控制字符")
    if any(ch in route for ch in ("\0", "\n", "\r", _FIELD_SEP)):
        raise ValueError("路线名不能包含控制字符")

    needs_dsh_patch = False
    dsh_provider = ""
    dsh_model = ""
    provider = route
    launch_args: tuple[str, ...]

    if tool == "a":
        agy_cmd = (env.get("AIPANE_AGY_LAUNCH_CMD") or "agy").strip()
        uses_launcher = agy_sessions.uses_agy_launcher(mc.extract_launch_argv(agy_cmd))
        route_low = route.lower()
        if route_low and route_low != "plan":
            if not uses_launcher:
                raise ValueError("指定 Antigravity 路线需要启用 aipane-agy-launch")
            launch_args = (f"--route={route_low}", "--model", model_id)
        else:
            launch_args = ("--model", model_id)
    elif tool == "x" and route:
        target = mc.codex_routes(env, mc._home_dir(env)).get(route)
        if target is None:
            raise ValueError("未找到对应的 Codex profile 或 provider")
        provider, args, _ = target
        launch_args = (*args, "--model", model_id)
    elif tool == "m" and route:
        full_id = f"{route}/{model_id}"
        if not route.startswith("custom_provider:"):
            rows, _ = mc._load_mcode(env, mc._home_dir(env))
            if any(c.provider == f"custom_provider:{route}" for c in rows) and not any(c.provider == route for c in rows):
                full_id = f"custom_provider:{route}/{model_id}"
        launch_args = ("--model", full_id)
    elif tool == "p":
        if route:
            launch_args = ("--provider", route, "--model", model_id)
        elif "/" in model_id:
            prov, rest = model_id.split("/", 1)
            provider = prov
            launch_args = ("--provider", prov, "--model", rest)
            model_id = rest
        else:
            launch_args = ("--model", model_id)
    elif tool == "d":
        needs_dsh_patch = True
        if route:
            dsh_provider, dsh_model = route, model_id
        elif "/" in model_id:
            dsh_provider, dsh_model = model_id.split("/", 1)
        else:
            dsh_provider, dsh_model = "deepseek-official", model_id
        provider = dsh_provider
        launch_args = ()
    else:
        launch_args = ("--model", model_id)

    canon = mc.canonicalize_model_id(model_id, provider=provider, strip_max_effort=(tool == "a")) or model_id
    route_label = f"{route} · 手动" if route else "手动"
    return mc.ModelCandidate(
        key=f"manual:{tool}:{route}:{model_id}",
        tool=tool,
        tool_name=mc.TOOL_NAMES[tool],
        harness=mc.TOOL_HARNESS[tool],
        model_id=model_id,
        canonical_id=canon,
        display_name=model_id,
        provider=provider,
        route="manual",
        route_label=route_label,
        is_default_route=False,
        launch_args=launch_args,
        search_extra=f"manual 手动 {route} {model_id}",
        needs_dsh_patch=needs_dsh_patch,
        dsh_provider=dsh_provider,
        dsh_model=dsh_model,
    )


def _prompt_manual_entry() -> str:
    print(
        "\n手动添加（格式: <c/x/d/g/p/k/a/m>[:路线] <模型ID>，如 c qwen4-max / a:gcp gemini-4-neon-xhigh，留空返回）: ",
        end="",
        file=sys.stderr,
        flush=True,
    )
    raw = sys.stdin.readline()
    return raw.strip() if raw else ""


def _build_page(
    candidates: Sequence[mc.ModelCandidate],
    *,
    mode: str,
    days: int,
    total_catalog_count: int,
    installed_count: int,
    usage: Mapping[str, uh.UsageStats],
    fallback_keys: set[str],
    disp_map: Mapping[str, str],
    tone_map: Mapping[str, str],
    last_keys: set[str],
    max_panes: int,
    cursor_key: str,
    notice: str,
    columns: int,
    color: bool,
    now: float,
) -> tuple[tui_picker.PickerPage, str, str]:
    inner = max(36, columns - tui_picker.ROW_CHROME_WIDTH)
    agent_w = 12
    usage_w = 14
    effort_w = 10
    fixed = agent_w + usage_w + effort_w + 8
    flex = max(24, inner - fixed)
    model_w = max(18, min(30, int(flex * 0.56)))
    route_w = max(10, flex - model_w)

    rows: list[tui_picker.PickerRow] = []
    default_index = 1
    for idx, cand in enumerate(candidates, 1):
        if cursor_key and cand.key == cursor_key:
            default_index = idx
        agent_tag = f"[{cand.tool}] {mc.TOOL_SHORT_NAMES[cand.tool]}"
        agent_styled = _style_tone(agent_tag, cand.tool if cand.tool != "p" else "n", color=color)

        clean_name = disp_map.get(cand.canonical_id) or cand.display_name or cand.model_id
        tone = tone_map.get(cand.canonical_id, "n")
        model_styled = _style_tone(tui_picker.display_text(clean_name), tone, color=color)

        route_plain = cand.route_label or "默认"
        if cand.billing_source and cand.billing_source.lower() != route_plain.lower():
            if len(route_plain) <= 10 and len(cand.billing_source) <= 14:
                route_plain = f"{route_plain} · {cand.billing_source}"
        if cand.hidden:
            route_plain = f"{route_plain} (隐藏)"

        st = usage.get(cand.key)
        if cand.route == "manual":
            usage_plain = "手动"
        elif st is not None and st.count > 0:
            age = uh.format_relative_age(st.last_used, now=now)
            usage_plain = f"{st.count}次 · {age}" if age else f"{st.count}次"
        elif cand.key in fallback_keys:
            usage_plain = "默认"
        elif cand.key in last_keys:
            usage_plain = "上次"
        else:
            usage_plain = "—"

        usage_styled = tui_picker.style_dim(usage_plain, color=color) if st is None else usage_plain
        effort_plain = cand.default_effort or "—"
        effort_styled = tui_picker.style_dim(effort_plain, color=color)

        wide_summary = (
            f"{tui_picker.cell(agent_styled, agent_w)}  "
            f"{tui_picker.cell(model_styled, model_w)}  "
            f"{tui_picker.cell(tui_picker.style_dim(route_plain, color=color), route_w)}  "
            f"{tui_picker.cell(usage_styled, usage_w)}  "
            f"{tui_picker.cell(effort_styled, effort_w)}"
        ).rstrip()

        narrow_usage = f"{st.count}次" if (st is not None and st.count > 0) else usage_plain
        narrow_model = f"[{cand.tool}] {clean_name}"
        if cand.route_label and cand.route_label != "默认" and len(cand.route_label) <= 10:
            narrow_model = f"{narrow_model} ({cand.route_label})"
        narrow_summary = (
            f"{tui_picker.cell(narrow_model, max(16, inner - 10))}  "
            f"{tui_picker.style_dim(narrow_usage, color=color)}"
        ).rstrip()

        detail_lines = [
            f"Agent: {mc.TOOL_NAMES[cand.tool]} ({cand.tool}) · 路线: {cand.route_label or '默认'}"
            + (" · 工具默认" if cand.is_tool_default else "")
            + (" · 隐藏" if cand.hidden else ""),
            f"模型 ID: {cand.model_id}"
            + (f" · 上下文: {_format_context(cand.context_window)}" if cand.context_window else ""),
        ]
        if st is not None and st.count > 0:
            age = uh.format_relative_age(st.last_used, now=now)
            detail_lines.append(f"近 {days} 天使用: {st.count} 次 · 最近 {age}" + (" · 上次启动" if cand.key in last_keys else ""))
        elif cand.route == "manual":
            detail_lines.append("来源: 本次手动指定")
        elif cand.billing_source:
            detail_lines.append(f"计费/来源: {cand.billing_source}")
        if cand.billing_source and st is not None and st.count > 0:
            detail_lines.append(f"计费/来源: {cand.billing_source}")
        if cand.default_effort or cand.supported_efforts:
            eff_line = f"默认档位: {cand.default_effort or '跟随配置'}"
            if cand.supported_efforts:
                eff_line += f"（支持: {' / '.join(cand.supported_efforts)}）"
            detail_lines.append(eff_line)

        search_text = " ".join(
            tok
            for tok in (
                cand.tool,
                cand.harness,
                cand.tool_name,
                cand.canonical_id,
                clean_name,
                cand.display_name,
                cand.model_id,
                cand.route,
                cand.route_label,
                cand.billing_source,
                cand.default_effort,
                cand.search_extra,
            )
            if tok
        )
        plain_label = f"[{cand.tool}] {clean_name} · {cand.route_label or '默认'} ({usage_plain})"
        rows.append(
            tui_picker.PickerRow(
                key=cand.key,
                wide_summary=wide_summary,
                narrow_summary=narrow_summary,
                details="\n".join(detail_lines),
                search_text=search_text,
                plain_label=plain_label,
            )
        )

    header_wide = (
        f"{tui_picker.cell('Agent', agent_w)}  "
        f"{tui_picker.cell('模型', model_w)}  "
        f"{tui_picker.cell('路线 / 来源' if route_w >= 11 else '路线', route_w)}  "
        f"{tui_picker.cell('使用', usage_w)}  "
        f"{tui_picker.cell('档位', effort_w)}"
    ).rstrip()
    header_narrow = "Agent / 模型"

    limit_part = f" · 上限 {max_panes} 格" if max_panes > 0 else ""
    if mode == "recent":
        border_label = f" ai all · 常用（近 {days} 天） "
        tpl_wide = f"已选 __COUNT__{limit_part} · 显示 {len(candidates)} / 全部 {total_catalog_count}（{installed_count} 个 Agent）"
        tpl_narrow = f"已选 __COUNT__" + (f" / {max_panes}" if max_panes > 0 else "") + f" · 常用 {len(candidates)}"
        ghost = "输入 Agent、模型或路线筛选（Ctrl+T 展开全部）"
    else:
        border_label = " ai all · 全部目录 "
        tpl_wide = f"已选 __COUNT__{limit_part} · 共 {len(candidates)} 个精确组合（{installed_count} 个 Agent）"
        tpl_narrow = f"已选 __COUNT__" + (f" / {max_panes}" if max_panes > 0 else "") + f" · 全部 {len(candidates)}"
        ghost = "精确筛选 Agent / 路线 / 模型（Ctrl+O 手动输入）"

    tpl_wide = _with_notice(tpl_wide, notice)
    tpl_narrow = _with_notice(tpl_narrow, notice) if notice else tpl_narrow

    page = tui_picker.PickerPage(
        header_wide=header_wide,
        header_narrow=header_narrow,
        rows=tuple(rows),
        default_index=default_index,
        border_label=border_label,
        subtitle=tpl_wide.replace("__COUNT__", "0"),
        subtitle_narrow=tpl_narrow.replace("__COUNT__", "0"),
        ghost=ghost,
        item_name="组合",
        preview_lines=4,
    )
    return page, tpl_wide, tpl_narrow


def run_wizard(
    *,
    env: Mapping[str, str] | None = None,
    include_hidden: bool = False,
    refresh: bool = False,
    full: bool = False,
    days: int = uh.DEFAULT_DAYS,
    max_panes: int = 0,
    select_fn: Callable[..., tui_picker.MultiSelectResult] = tui_picker.select_multi,
    loader_fn: Callable[..., mc.AggregatedCatalog] = mc.load_catalog,
    usage_fn: Callable[..., dict[str, uh.UsageStats]] = uh.scan_usage,
    prompt_manual_fn: Callable[[], str] = _prompt_manual_entry,
) -> tuple[mc.ModelCandidate, ...]:
    """Run the single-screen history-first picker and return chosen candidates in order."""
    src_env = os.environ if env is None else env
    state = load_state(src_env)
    last_keys = set(state.get("last_keys") or ())

    if refresh and sys.stderr.isatty():
        print("ai all: 正在刷新模型列表与使用记录…", file=sys.stderr)
    catalog = loader_fn(env=src_env, include_hidden=include_hidden, refresh=refresh)
    if not catalog.installed_tools:
        raise ValueError("未检测到已安装的 AI CLI（支持: c/x/d/g/p/k/a/m）")
    flat, by_key, disp_map, tone_map = _catalog_index(catalog)
    if not flat:
        raise ValueError("未发现可用模型，请检查各工具配置或尝试 --refresh")

    usage = usage_fn(catalog, env=src_env, days=days, use_cache=not refresh)

    mode = "all" if full else "recent"
    selected_keys: tuple[str, ...] = ()
    cursor_key = ""
    query = ""
    custom_candidates: list[mc.ModelCandidate] = []
    notice = "；".join(catalog.warnings[:2]) if catalog.warnings else ""

    while True:
        columns, _ = tui_picker.picker_size()
        use_color = tui_picker.color_enabled(src_env)
        now = time.time()
        all_by_key = {**by_key, **{c.key: c for c in custom_candidates}}
        selected_keys = tuple(k for k in selected_keys if k in all_by_key)

        visible, fallback_keys = _visible_candidates(
            mode,
            catalog=catalog,
            flat=flat,
            custom=custom_candidates,
            usage=usage,
            disp_map=disp_map,
            tone_map=tone_map,
            selected_keys=selected_keys,
        )
        page, tpl_w, tpl_n = _build_page(
            visible,
            mode=mode,
            days=days,
            total_catalog_count=len(flat) + len(custom_candidates),
            installed_count=len(catalog.installed_tools),
            usage=usage,
            fallback_keys=fallback_keys,
            disp_map=disp_map,
            tone_map=tone_map,
            last_keys=last_keys,
            max_panes=max_panes,
            cursor_key=cursor_key,
            notice=notice,
            columns=columns,
            color=use_color,
            now=now,
        )

        if mode == "recent":
            footer_w = "Tab 多选 · Ctrl+G 每家1个 · Ctrl+T 全部目录 · Ctrl+O 手动 · Enter 启动 · Esc 取消"
            footer_n = "Tab 多选 · Ctrl+G 每家1个 · Ctrl+T 全部 · Enter"
            empty_hint = f"常用（近 {days} 天）中无匹配 · 按 Ctrl+T 展开全部（{len(flat)} 项）或 Ctrl+O 手动指定"
            text_hints = ("g 每家1个", "a 全部目录", "m 手动输入")
        else:
            footer_w = "Tab 多选 · Ctrl+G 每家1个 · Ctrl+T 仅常用 · Ctrl+O 手动 · Enter 启动 · Esc 返回"
            footer_n = "Tab 多选 · Ctrl+T 常用 · Enter 启动 · Esc 返回"
            empty_hint = "目录中无匹配 · 按 Ctrl+R 刷新或 Ctrl+O 手动输入 <工具键> <模型ID>"
            text_hints = ("g 每家1个", "a 仅常用", "m 手动输入")

        res = select_fn(
            page,
            initial_selected=selected_keys,
            initial_query=query,
            allow_back=(mode == "all"),
            allow_refresh=True,
            extra_actions={
                "ctrl-t": "toggle-view",
                "ctrl-g": "select-top",
                "ctrl-o": "manual",
            },
            text_commands={
                "a": "toggle-view",
                "all": "toggle-view",
                "t": "toggle-view",
                "g": "select-top",
                "top": "select-top",
                "m": "manual",
                "manual": "manual",
            },
            text_command_hints=text_hints,
            max_count_hint=max_panes if max_panes > 0 else None,
            subtitle_template_wide=tpl_w,
            subtitle_template_narrow=tpl_n,
            footer_wide=footer_w,
            footer_narrow=footer_n,
            empty_preview_hint=empty_hint,
        )

        if res.action == "toggle-view":
            selected_keys = tuple(res.keys)
            cursor_key = res.current_key
            query = res.query
            mode = "all" if mode == "recent" else "recent"
            notice = ""
            continue

        if res.action == "back":
            selected_keys = tuple(res.keys)
            cursor_key = res.current_key
            query = ""
            mode = "recent"
            notice = ""
            continue

        if res.action == "select-top":
            top_keys = _pick_per_tool_top(
                catalog.installed_tools, flat, usage, disp_map, max_panes=max_panes
            )
            if set(res.keys) == set(top_keys) and top_keys:
                selected_keys = ()
                notice = "已清空勾选"
            else:
                selected_keys = top_keys
                notice = f"已勾选 {len(top_keys)} 个 Agent 最常用组合（按 Enter 直接启动）"
            cursor_key = res.current_key
            query = ""
            continue

        if res.action == "manual":
            selected_keys = tuple(res.keys)
            cursor_key = res.current_key
            query = res.query
            raw_spec = prompt_manual_fn()
            if not raw_spec:
                notice = ""
                continue
            try:
                cand = parse_manual_spec(raw_spec, env=src_env)
            except ValueError as exc:
                notice = str(exc)
                continue
            custom_candidates = [c for c in custom_candidates if c.key != cand.key]
            custom_candidates.insert(0, cand)
            if cand.key not in selected_keys:
                selected_keys = (*selected_keys, cand.key)
            cursor_key = cand.key
            query = ""
            notice = f"已添加并勾选 [{cand.tool}] {cand.model_id}"
            continue

        if res.action == "refresh":
            if sys.stderr.isatty():
                print("ai all: 正在刷新模型列表与使用记录…", file=sys.stderr)
            refreshed = loader_fn(env=src_env, include_hidden=include_hidden, refresh=True)
            if refreshed.groups:
                catalog = refreshed
                flat, by_key, disp_map, tone_map = _catalog_index(catalog)
                usage = usage_fn(catalog, env=src_env, days=days, use_cache=False)
                notice = (
                    "；".join(catalog.warnings[:2])
                    if catalog.warnings
                    else f"已刷新（{len(flat)} 项）"
                )
            else:
                notice = "刷新未获取到模型，保留原列表"
            selected_keys = tuple(res.keys)
            cursor_key = res.current_key
            query = res.query
            continue

        if res.action != "accept":
            raise KeyboardInterrupt

        picked = tuple(all_by_key[k] for k in res.keys if k in all_by_key)
        if not picked:
            raise ValueError("未选择任何组合")
        selected_keys = tuple(c.key for c in picked)
        cursor_key = selected_keys[0]
        query = res.query

        if max_panes > 0 and len(picked) > max_panes:
            notice = f"已选 {len(picked)} 项，超出当前上限 {max_panes} 格，请减少勾选或加 -n"
            continue

        save_state(selected_keys, env=src_env)
        return picked


def encode_launch_records(
    candidates: Sequence[mc.ModelCandidate],
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Serialize chosen candidates as newline-delimited 0x1f-separated records."""
    lines: list[str] = []
    for cand in candidates:
        if cand.tool not in mc.TOOL_ORDER:
            raise ValueError(f"非法工具键: {cand.tool!r}")
        args = mc.materialize_launch_args(cand, env=env)
        fields = [cand.tool, *args]
        for field in fields:
            if any(ch in field for ch in ("\0", "\n", "\r", _FIELD_SEP)):
                raise ValueError(f"启动参数包含非法控制字符: {field!r}")
        lines.append(_FIELD_SEP.join(fields))
    return "\n".join(lines) + ("\n" if lines else "")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai all", add_help=True)
    parser.add_argument("--max-panes", type=int, default=0, help="Maximum panes allowed in target area (0 = unbounded)")
    parser.add_argument("--days", type=int, default=uh.DEFAULT_DAYS, help="History window in days (default: 30)")
    parser.add_argument("--full", action="store_true", help="Open directly in the full exact-catalog view")
    parser.add_argument("--include-hidden", action="store_true", help="Include hidden/disabled models")
    parser.add_argument("--refresh", action="store_true", help="Force refresh remote/CLI model catalogs and usage cache")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.days < 1:
        print("ai all: --days 必须是正整数", file=sys.stderr)
        return 2
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        print("ai all: 需要交互式终端（TTY）", file=sys.stderr)
        return 2
    try:
        chosen = run_wizard(
            env=os.environ,
            include_hidden=args.include_hidden,
            refresh=args.refresh,
            full=args.full,
            days=args.days,
            max_panes=max(0, args.max_panes),
        )
        output = encode_launch_records(chosen, env=os.environ)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print(f"ai all: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(output)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

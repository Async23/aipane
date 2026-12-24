"""Reusable modeless terminal picker built on fzf 0.70+ with plain-text fallback.

This module owns terminal layout, ANSI-aware Unicode cell width alignment,
shared effort-bar formatting, fzf action wiring, responsive resizing, hidden
search-token matching, and readable non-fzf fallback. It intentionally knows
nothing about Claude, Antigravity, Pi, quotas, or model routing.
"""

from __future__ import annotations

import codecs
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import select as _select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
from typing import Any, Callable
import unicodedata


WIDE_THRESHOLD = 78
MIN_FZF_COLUMNS = 44
MIN_FZF_LINES = 12
# Horizontal chrome consumed by fzf (--border=sharp, --padding=0,1, pointer/gutter,
# and internal margin/scrollbar): usable inner width for rows, headers, and footer is
# `columns - ROW_CHROME_WIDTH` (36 cells at 44 cols, 70 at 78 cols).
ROW_CHROME_WIDTH = 8
# FZF_COLUMNS excludes both padded border edges and --padding=0,1.
FZF_FRAME_WIDTH = 6
SEARCH_PAD_WIDTH = 320
MODEL_SEARCH_HINT = "模型名、来源、档位可组合"

DEFAULT_EFFORT_SHORT: dict[str, str] = {
    "minimal": "min",
    "medium": "med",
    "xhigh": "xh",
    "extra_high": "xh",
}

# These are searchable spellings only. Each launcher still decides which
# levels the provider accepts and which (if any) it can pass to the CLI.
EFFORT_SEARCH_TERMS: dict[str, tuple[str, ...]] = {
    "default": ("default", "auto", "默认"),
    "off": ("off", "none"),
    "minimal": ("minimal", "min"),
    "low": ("low",),
    "medium": ("medium", "med"),
    "high": ("high",),
    "xhigh": ("xhigh", "xh", "extra"),
    "max": ("max",),
}
# Without word boundaries, "high" also matches "xhigh" and "min"/"max"
# match every MiniMax route. Leave partial names and fzf operators alone.
EFFORT_WORDS = ("high", "min", "max")

DEFAULT_AUTO_FLAT_TOKENS: tuple[str, ...] = (
    "off",
    "min",
    "minimal",
    "low",
    "med",
    "medium",
    "high",
    "xh",
    "xhigh",
    "extra",
    "max",
)

DEFAULT_STEP_EMPTY_WIDE = "↑/↓ 选 · ←/→ 调档 · Enter 启动 · Esc 取消"
DEFAULT_STEP_EMPTY_NARROW = "↑/↓ 选 · ←/→ 调档 · Enter · Esc 取消"
DEFAULT_STEP_ACTIVE_WIDE = "↑/↓ 选 · ←/→ 调档 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
DEFAULT_STEP_ACTIVE_NARROW = "↑/↓ 选 · ←/→ 调档 · Esc 清空 · Enter"

DEFAULT_NOSTEP_EMPTY_WIDE = "↑/↓ 选 · Enter 启动 · Esc 取消"
DEFAULT_NOSTEP_EMPTY_NARROW = "↑/↓ 选 · Enter 启动 · Esc 取消"
DEFAULT_NOSTEP_ACTIVE_WIDE = "↑/↓ 选 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
DEFAULT_NOSTEP_ACTIVE_NARROW = "↑/↓ 选 · Esc 清空 · Enter 启动"

DEFAULT_FLAT_EMPTY_WIDE = "↑/↓ 选 · Enter 启动 · Esc 返回"
DEFAULT_FLAT_EMPTY_NARROW = "↑/↓ 选 · Enter 启动 · Esc 返回"
DEFAULT_FLAT_ACTIVE_WIDE = "↑/↓ 选 · Enter 启动 · Esc 清空 · Ctrl+C 取消"
DEFAULT_FLAT_ACTIVE_NARROW = "↑/↓ 选 · Esc 清空 · Enter 启动"

ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ZERO_WIDTH_CHARS = frozenset({"\u200b", "\u200c", "\u200d", "\ufeff", "\ufe0e", "\ufe0f"})
_ACTION_DELIMITERS: tuple[tuple[str, str], ...] = (
    ("[", "]"),
    ("(", ")"),
    ("{", "}"),
    ("<", ">"),
    ("~", "~"),
    ("|", "|"),
    ("!", "!"),
    ("^", "^"),
    ("@", "@"),
    ("%", "%"),
)


@dataclass(frozen=True)
class PickerRow:
    key: str
    wide_summary: str
    narrow_summary: str
    details: str
    search_text: str = ""
    plain_label: str = ""


@dataclass(frozen=True)
class PickerPage:
    header_wide: str
    header_narrow: str
    rows: tuple[PickerRow, ...]
    default_index: int = 1
    border_label: str = " 选择模型 "
    subtitle: str = "本次启动使用所选模型"
    ghost: str = "输入名称筛选"
    item_name: str = "模型"
    subtitle_narrow: str = ""
    wide_threshold: int = WIDE_THRESHOLD
    preview_lines: int | None = None
    model_search: bool = False


@dataclass(frozen=True)
class MultiSelectResult:
    """Outcome returned by :func:`select_multi`."""

    action: str  # "accept", "back", "refresh", or a custom key in `extra_actions`
    keys: tuple[str, ...] = ()
    current_key: str = ""
    query: str = ""


_MULTI_BACK_EXIT = 10
_MULTI_REFRESH_EXIT = 11
_MULTI_EXTRA_EXIT_BASE = 20


@dataclass(frozen=True)
class DynamicBindings:
    """Optional stateful callbacks invoked by fzf on navigation or view shifts."""

    helper_command: tuple[str, ...]
    state_file: Path
    auto_flat_flag: Path | None = None
    manual_flat_flag: Path | None = None
    family_label_file: Path | None = None
    flat_label_file: Path | None = None
    next_pos_file: Path | None = None
    socket_path: Path | None = None
    nc_executable: str | None = None
    allow_step: bool = True
    allow_view_toggle: bool = True
    allow_route_toggle: bool = False
    allow_refresh: bool = True
    refresh_with_key: bool = False
    allow_compaction_edit: bool = False
    auto_flat_tokens: tuple[str, ...] | Callable[[], tuple[str, ...]] | None = None
    use_query_view_sync: bool = False
    empty_query_hint_wide: str = DEFAULT_STEP_EMPTY_WIDE
    empty_query_hint_narrow: str | tuple[str, str] = DEFAULT_STEP_EMPTY_NARROW
    active_query_hint_wide: str = DEFAULT_STEP_ACTIVE_WIDE
    active_query_hint_narrow: str | tuple[str, str] = DEFAULT_STEP_ACTIVE_NARROW
    flat_empty_hint_wide: str = DEFAULT_FLAT_EMPTY_WIDE
    flat_empty_hint_narrow: str | tuple[str, str] = DEFAULT_FLAT_EMPTY_NARROW
    flat_active_hint_wide: str = DEFAULT_FLAT_ACTIVE_WIDE
    flat_active_hint_narrow: str | tuple[str, str] = DEFAULT_FLAT_ACTIVE_NARROW
    render_on_resize: bool = False


def picker_size() -> tuple[int, int]:
    """Get the pane (columns, lines) from stderr's TTY before falling back to stdout/defaults."""
    try:
        size = os.get_terminal_size(sys.stderr.fileno())
        if size.columns > 0 and size.lines > 0:
            return size.columns, size.lines
    except (OSError, ValueError):
        pass
    size = shutil.get_terminal_size()
    return size.columns, size.lines


def picker_columns() -> int:
    """Get the pane width in the picker process or an fzf action subprocess."""
    try:
        columns = os.get_terminal_size(sys.stderr.fileno()).columns
        if columns > 0:
            return columns
    except (OSError, ValueError):
        pass
    inner = os.environ.get("FZF_COLUMNS", "")
    if inner.isdecimal() and int(inner) > 0:
        return int(inner) + FZF_FRAME_WIDTH
    return shutil.get_terminal_size().columns


def color_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True unless NO_COLOR is set in the environment."""
    environ = os.environ if env is None else env
    return "NO_COLOR" not in environ


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI escape sequences from text."""
    return ANSI_CSI_RE.sub("", text)


def display_text(value: object) -> str:
    """Normalize arbitrary text for plain-text display (ANSI- and control-safe)."""
    cleaned = strip_ansi(str(value))
    return " ".join("".join(c if (c.isprintable() or c == "\u200d") else " " for c in cleaned).split())


def compact_tokens(value: int) -> str:
    """Label decimal and binary model tiers consistently across pickers."""
    if value <= 0:
        return "—"
    if value >= 1_048_576 and value % 1_048_576 == 0:
        return f"{value // 1_048_576}M"
    if value >= 1_000_000:
        return f"{value / 1_000_000:g}M"
    if value >= 1_024 and value % 1_024 == 0 and value % 1_000 != 0:
        return f"{value // 1_024}K"
    if value >= 1_000:
        return f"{value / 1_000:g}K"
    return str(value)


def model_capabilities(output: int, inputs: Sequence[str]) -> str:
    """Only show output and input limits actually declared by this route."""
    parts = []
    if output > 0:
        parts.append(f"输出 {compact_tokens(output)}")
    if inputs:
        parts.append("/".join(display_text(item) for item in inputs))
    return " · ".join(parts)


def capability_search(output: int, inputs: Sequence[str]) -> str:
    return " ".join(filter(None, (
        compact_tokens(output) if output else "",
        *(display_text(item) for item in inputs),
        "图片 图像" if "image" in inputs else "",
        "文本" if "text" in inputs else "",
    )))


def model_search_aliases(*names: str) -> str:
    """Index version shortcuts from names and IDs only, never from quota or token limits."""
    aliases: list[str] = []
    for name in names:
        label = display_text(name).casefold().split(" · ", 1)[0].rsplit("/", 1)[-1]
        # Kimi K3.2 Flash -> k32, 32 flash, 3.2f, 32flash.
        joined = re.sub(r"(?<=[0-9])\.(?=[0-9])", "", label)
        if joined != label:
            aliases.extend((joined, re.sub(r"[-_ ]+", "", label), re.sub(r"[-_ ]+", "", joined)))
        # Give version numbers and model sizes (e.g. 35B) a word boundary.
        aliases.extend(re.findall(r"(?<![0-9])[0-9]{2}(?![0-9])", joined))
    return " ".join(dict.fromkeys(aliases))


def effort_filter(
    query: str, aliases: Mapping[str, str],
    models: Iterable[tuple[str, str, Sequence[str]]],
) -> bool:
    """Expand 'kimi high', but leave a literal model name like 'qwen max' alone."""
    tokens = query.strip().casefold().split()
    levels = [tok for tok in tokens if tok in aliases]
    others = [tok for tok in tokens if tok not in aliases]
    if not levels or not others:
        return False
    supported = False
    for identity, search_text, choices in models:
        if not matches_terms(search_text, others):
            continue
        words = set(re.findall(r"[a-z0-9]+", identity.casefold()))
        if all(token in words for token in levels):
            return False
        if any(aliases[token] in choices for token in levels):
            supported = True
    return supported


def matches_terms(haystack: str, words: Sequence[str], *, model_search: bool = True) -> bool:
    """Mirror the picker search for text input, refresh and automatic effort expansion."""
    text = strip_ansi(haystack).casefold()
    return all(
        re.search(rf"(?<![a-z0-9]){word}(?![a-z0-9])", text) is not None
        if model_search and (word in EFFORT_WORDS or re.fullmatch(r"[0-9]{2}", word)) else word in text
        for word in words
    )


def _model_search() -> str:
    """Override only the fzf search expression. Never interpret a query as shell code."""
    patterns = ["".join(f"[{c}{c.upper()}]" for c in token) for token in EFFORT_WORDS]
    # Bare 32 finds K3.2, while 32K still searches capacities.
    patterns.append("[0-9][0-9]")
    terms = "|".join(f'*" "{pattern}" "*' for pattern in patterns)
    return (
        f'case " $FZF_QUERY " in {terms}) '
        'set -f; sep=""; for word in $FZF_QUERY; do '
        f'case "$word" in {"|".join(patterns)}) word="\'$word\'" ;; esac; '
        'printf "%s%s" "$sep" "$word"; sep=" "; done ;; '
        '*) printf "%s" "$FZF_QUERY" ;; esac'
    )


def style_dim(text: str, *, color: bool = True) -> str:
    return f"\x1b[2m{text}\x1b[0m" if color and text else text


def style_bold(text: str, *, color: bool = True) -> str:
    return f"\x1b[1m{text}\x1b[0m" if color and text else text


def style_accent(text: str, *, color: bool = True) -> str:
    return f"\x1b[1;34m{text}\x1b[0m" if color and text else text


def style_badge(text: str, *, color: bool = True) -> str:
    return f"\x1b[36m{text}\x1b[0m" if color and text else text


def style_warn(text: str, *, color: bool = True) -> str:
    return f"\x1b[33m{text}\x1b[0m" if color and text else text


def _is_zero_width(ch: str) -> bool:
    if ch in _ZERO_WIDTH_CHARS or unicodedata.combining(ch):
        return True
    return unicodedata.category(ch) in ("Cf", "Mn", "Me")


def _char_width(ch: str) -> int:
    if _is_zero_width(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def _is_regional_indicator(ch: str) -> bool:
    return 0x1F1E6 <= ord(ch) <= 0x1F1FF


def _is_vs16_promotable(ch: str) -> bool:
    return ord(ch) >= 0x2000 or ch in ("\u00a9", "\u00ae")


def _next_cluster(text: str, pos: int) -> tuple[str, int, int]:
    """Read one visible grapheme cluster starting at pos -> (cluster, width, next_pos)."""
    length = len(text)
    ch = text[pos]
    end = pos + 1
    if _is_zero_width(ch):
        return ch, 0, end

    width = _char_width(ch)
    if _is_regional_indicator(ch) and end < length and _is_regional_indicator(text[end]):
        end += 1
        width = 2

    saw_vs16 = False
    saw_keycap = False
    while end < length:
        nxt = text[end]
        if nxt == "\x1b":
            break
        if nxt == "\ufe0f":
            saw_vs16 = True
            end += 1
            continue
        if nxt == "\u20e3":
            saw_keycap = True
            end += 1
            continue
        if nxt == "\u200d":
            end += 1
            if end < length and text[end] != "\x1b" and not _is_zero_width(text[end]) and ord(text[end]) >= 0x2000:
                end += 1
                width = max(width, 2)
            continue
        if 0x1F3FB <= ord(nxt) <= 0x1F3FF and width >= 1 and ord(ch) >= 0x2000:
            end += 1
            width = max(width, 2)
            continue
        if _is_zero_width(nxt):
            end += 1
            continue
        break

    if width == 1:
        if saw_vs16 and _is_vs16_promotable(ch):
            width = 2
        elif saw_keycap and ch in "#*0123456789":
            width = 2

    return text[pos:end], width, end


def cell_width(text: str) -> int:
    """Measure visible terminal cell width, ignoring ANSI CSI sequences."""
    plain = strip_ansi(text)
    pos = 0
    length = len(plain)
    total = 0
    while pos < length:
        _, step, pos = _next_cluster(plain, pos)
        total += step
    return total


def cell(text: str, width: int, *, suffix: str = "") -> str:
    """Fit text to a terminal cell width, keeping a variant suffix visible when possible."""
    if width <= 0:
        return ""
    if suffix:
        suffix_width = cell_width(suffix)
        if suffix_width < width < cell_width(text) + suffix_width:
            return cell(text, width - suffix_width) + suffix
        text += suffix
    visible = cell_width(text)
    if visible <= width:
        return text + " " * (width - visible)

    budget = max(0, width - 1)
    parts: list[str] = []
    used = 0
    has_ansi = False
    pos = 0
    length = len(text)
    done = False

    while pos < length and not done:
        match = ANSI_CSI_RE.match(text, pos)
        if match:
            parts.append(match.group(0))
            has_ansi = True
            pos = match.end()
            continue
        cluster, step, next_pos = _next_cluster(text, pos)
        pos = next_pos
        if used + step > budget:
            done = True
            break
        parts.append(cluster)
        used += step

    if has_ansi:
        truncated = "".join(parts) + "…\x1b[0m"
    else:
        truncated = "".join(parts) + "…"
    pad = max(0, width - cell_width(truncated))
    return truncated + (" " * pad)


def fit_columns(
    columns: int, *fields: tuple[int, Iterable[str]], compact: bool = False,
) -> tuple[int, ...]:
    """Fit aligned columns. Each field supplies a useful minimum and all its visible labels.

    In a tight layout, complete labels in field priority order before growing partial labels.
    An empty field takes no space or gap. The inactive layout uses its minimum pane width.
    """
    if compact:
        columns = columns if columns < WIDE_THRESHOLD else MIN_FZF_COLUMNS
    else:
        columns = max(columns, WIDE_THRESHOLD)
    lengths = [{cell_width(text) for text in set(labels)} for _, labels in fields]
    natural = tuple(max(sizes, default=0) for sizes in lengths)
    gaps = 2 * max(0, sum(bool(sizes) for sizes in lengths) - 1)
    remaining = max(0, columns - ROW_CHROME_WIDTH - gaps)
    if sum(natural) <= remaining:
        return natural
    widths = []
    for (minimum, _), wanted in zip(fields, natural):
        width = min(minimum, wanted, remaining)
        widths.append(width)
        remaining -= width

    for index, sizes in enumerate(lengths):
        current = widths[index]
        fit = max((size for size in sizes if current < size <= current + remaining), default=current)
        widths[index] = fit
        remaining -= fit - current
    for index, wanted in enumerate(natural):
        growth = min(remaining, wanted - widths[index])
        widths[index] += growth
        remaining -= growth
    return tuple(widths)


def format_effort_bar(
    levels: Sequence[str],
    active: str,
    *,
    wide: bool = True,
    short_map: Mapping[str, str] | None = None,
    fixed_label: str = "固定",
    max_width: int | None = None,
    color: bool = True,
) -> str:
    """Render an inline segmented effort/thinking bar with ANSI hierarchy and safe windowing."""
    mapping = DEFAULT_EFFORT_SHORT if short_map is None else short_map

    def _short(level: str) -> str:
        return mapping.get(level, mapping.get(level.casefold(), level))

    def _fit(rendered: str) -> str:
        if max_width is not None and cell_width(rendered) > max_width:
            return cell(rendered, max_width).rstrip()
        return rendered

    if not levels:
        return _fit(style_dim(fixed_label, color=color))

    if len(levels) == 1:
        only = levels[0]
        if not only or only.casefold() == "fixed":
            return _fit(style_dim(fixed_label, color=color))
        tok = _short(only)
        if wide and fixed_label and "(" not in fixed_label and tok not in fixed_label:
            return _fit(style_dim(f"{fixed_label} ({tok})", color=color))
        return _fit(style_dim(fixed_label or tok, color=color))

    # Locate active index (exact match first, then case-insensitive fallback).
    active_idx = 0
    if active in levels:
        active_idx = list(levels).index(active)
    else:
        active_cf = active.casefold()
        for idx, lvl in enumerate(levels):
            if lvl.casefold() == active_cf:
                active_idx = idx
                break

    plain_tokens: list[str] = []
    styled_tokens: list[str] = []
    for idx, lvl in enumerate(levels):
        tok = _short(lvl)
        if idx == active_idx:
            upper = tok.upper() if tok.isascii() else tok
            pill = f"[{upper}]"
            plain_tokens.append(pill)
            styled_tokens.append(style_accent(pill, color=color))
        else:
            plain_tokens.append(tok)
            styled_tokens.append(style_dim(tok, color=color))

    if not wide:
        return _fit(styled_tokens[active_idx])

    sep_plain = " · "
    sep_styled = style_dim(sep_plain, color=color)
    sep_w = cell_width(sep_plain)
    tok_widths = [cell_width(p) for p in plain_tokens]

    full_w = sum(tok_widths) + sep_w * (len(levels) - 1)
    if max_width is None or full_w <= max_width:
        return sep_styled.join(styled_tokens)

    # Gracefully window around active_idx so pill brackets are never sliced mid-token.
    left_arrow = "‹ "
    right_arrow = " ›"
    left_w = cell_width(left_arrow)
    right_w = cell_width(right_arrow)

    def _window_width(lo: int, hi: int) -> int:
        body = sum(tok_widths[lo : hi + 1]) + sep_w * (hi - lo)
        return body + (left_w if lo > 0 else 0) + (right_w if hi < len(levels) - 1 else 0)

    lo = hi = active_idx
    if _window_width(lo, hi) > max_width:
        # Even `‹ [ACT] ›` does not fit; try bare active pill without arrows.
        if tok_widths[active_idx] <= max_width:
            return styled_tokens[active_idx]
        return cell(styled_tokens[active_idx], max_width).rstrip()

    # Alternate expanding left/right around active_idx to keep context balanced.
    prefer_right = True
    while True:
        can_right = hi + 1 < len(levels) and _window_width(lo, hi + 1) <= max_width
        can_left = lo - 1 >= 0 and _window_width(lo - 1, hi) <= max_width
        if not can_right and not can_left:
            break
        if prefer_right:
            if can_right:
                hi += 1
            elif can_left:
                lo -= 1
        else:
            if can_left:
                lo -= 1
            elif can_right:
                hi += 1
        prefer_right = not prefer_right

    prefix = style_dim(left_arrow, color=color) if lo > 0 else ""
    suffix = style_dim(right_arrow, color=color) if hi < len(levels) - 1 else ""
    return prefix + sep_styled.join(styled_tokens[lo : hi + 1]) + suffix


def fzf_action(name: str, arg: str) -> str:
    """Wrap an fzf action argument using a delimiter not present in arg."""
    for open_d, close_d in _ACTION_DELIMITERS:
        if open_d not in arg and close_d not in arg:
            return f"{name}{open_d}{arg}{close_d}"
    safe = arg.replace("~", "-")
    return f"{name}~{safe}~"


def write_records_atomic(target: Path, records: str) -> None:
    """Atomically write NUL-delimited fzf records to target."""
    tmp = target.with_suffix(".tmp")
    tmp.write_text(records, encoding="utf-8")
    os.replace(tmp, target)


def reload_action(
    records_file: Path,
    *,
    pos: int | str | None = None,
    border_label: str | None = None,
    header: str | None = None,
    footer: str | None = None,
    clear_query: bool = False,
) -> str:
    """Build a synchronized reload action chain with optional cursor position and chrome updates."""
    parts: list[str] = []
    if clear_query:
        parts.append("clear-query")
    parts.append(fzf_action("reload-sync", f"cat {_sh_quote(records_file)}"))
    if pos is not None and str(pos).strip():
        parts.append(f"pos({str(pos).strip()})")
    if border_label is not None:
        parts.append(fzf_action("change-border-label", border_label))
    if header is not None:
        parts.append(fzf_action("change-header", header))
    if footer is not None:
        parts.append(fzf_action("change-footer", footer))
    return "+".join(parts)


def refresh_action(
    page: PickerPage, records_file: Path, key: str, query: str, *, columns: int,
    warning: str = "", color: bool | None = None,
) -> str:
    """Keep a surviving selection across inserts/reordering in an unsorted list."""
    pad_width = max(SEARCH_PAD_WIDTH, columns + 40)
    write_records_atomic(records_file, format_records(page, search_pad_width=pad_width, color=color))
    wide = columns >= page.wide_threshold
    header = page.subtitle if wide else page.subtitle_narrow or page.subtitle
    words = query.casefold().split()
    position = 0
    target = None
    for row in page.rows:
        summary = row.wide_summary if wide else row.narrow_summary
        if not matches_terms(f"{summary} {row.search_text}", words, model_search=page.model_search):
            continue
        position += 1
        if row.key == key:
            target = position
            break
    # fzf clamps an inline pos() against the *previous* list if reload-sync
    # grows the result set. A delayed load from a previous toggle must also
    # leave the pending position for the right list.
    index = target or (1 if words else page.default_index)
    pending_key = key if target is not None else ""
    write_records_atomic(records_file.parent / "refresh.pos", f"{index} {len(page.rows)} {pending_key}\n")
    return reload_action(
        records_file,
        pos=index,
        border_label=page.border_label,
        header=warning or header,
    )


def _sanitize_field(text: str, *, keep_ansi: bool) -> str:
    cleaned = text if keep_ansi else strip_ansi(text)
    return cleaned.replace("\0", " ").replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _append_hidden_search(visible: str, search: str, pad_width: int) -> str:
    if not search:
        return visible
    pad = max(2, pad_width - cell_width(visible))
    reset = "\x1b[0m" if "\x1b" in visible else ""
    return f"{visible}{reset}{' ' * pad}{search}"


def format_records(
    page: PickerPage,
    *,
    search_pad_width: int = SEARCH_PAD_WIDTH,
    color: bool | None = None,
) -> str:
    """Encode a PickerPage into NUL-delimited, tab-separated fzf records.

    When row.search_text is set, it is also appended off-screen (past pad_width)
    to wide_summary and narrow_summary so fzf matches hidden metadata while
    --no-hscroll --ellipsis= keeps the visible columns clean.
    """
    keep_ansi = color_enabled() if color is None else color
    hdr_wide = _sanitize_field(page.header_wide, keep_ansi=keep_ansi)
    hdr_narrow = _sanitize_field(page.header_narrow, keep_ansi=keep_ansi)
    records = [f"\t{hdr_wide}\t{hdr_narrow}\t\t"]
    for row in page.rows:
        search = display_text(row.search_text)
        wide_vis = _sanitize_field(row.wide_summary, keep_ansi=keep_ansi)
        narrow_vis = _sanitize_field(row.narrow_summary, keep_ansi=keep_ansi)
        wide_field = _append_hidden_search(wide_vis, search, search_pad_width)
        narrow_field = _append_hidden_search(narrow_vis, search, search_pad_width)
        details = row.details if keep_ansi else strip_ansi(row.details)
        details = details.replace("\0", " ").replace("\t", " ")
        records.append(f"{row.key}\t{wide_field}\t{narrow_field}\t{details}\t{search}")
    return "\0".join(records) + "\0"


def _sh_quote(value: object) -> str:
    return shlex.quote(str(value))


def _normalize_hint(hint: str | tuple[str, str]) -> str:
    if isinstance(hint, tuple):
        return " · ".join(part.strip() for part in hint if part.strip())
    return hint


def _resolve_footer_hints(
    bindings: DynamicBindings | None,
    item_name: str,
) -> dict[str, str]:
    """Return all 8 footer hint strings (primary/flat x empty/active x wide/narrow)."""
    if bindings is None:
        action = "启动" if item_name == "模型" else "确认"
        empty_w = f"输入名称筛选 · ↑/↓ 选 · Enter {action} · Esc 取消"
        empty_n = f"↑/↓ 选 · Enter {action} · Esc 取消"
        active_w = f"↑/↓ 选 · Enter {action} · Esc 清空 · Ctrl+C 取消"
        active_n = f"↑/↓ 选 · Esc 清空 · Enter {action}"
        return {
            "empty_wide": empty_w,
            "empty_narrow": empty_n,
            "active_wide": active_w,
            "active_narrow": active_n,
            "flat_empty_wide": empty_w,
            "flat_empty_narrow": empty_n,
            "flat_active_wide": active_w,
            "flat_active_narrow": active_n,
        }

    empty_w = bindings.empty_query_hint_wide
    empty_n = _normalize_hint(bindings.empty_query_hint_narrow)
    active_w = bindings.active_query_hint_wide
    active_n = _normalize_hint(bindings.active_query_hint_narrow)
    if not bindings.allow_step:
        if empty_w == DEFAULT_STEP_EMPTY_WIDE:
            empty_w = DEFAULT_NOSTEP_EMPTY_WIDE
        if empty_n == DEFAULT_STEP_EMPTY_NARROW:
            empty_n = DEFAULT_NOSTEP_EMPTY_NARROW
        if active_w == DEFAULT_STEP_ACTIVE_WIDE:
            active_w = DEFAULT_NOSTEP_ACTIVE_WIDE
        if active_n == DEFAULT_STEP_ACTIVE_NARROW:
            active_n = DEFAULT_NOSTEP_ACTIVE_NARROW

    return {
        "empty_wide": empty_w,
        "empty_narrow": empty_n,
        "active_wide": active_w,
        "active_narrow": active_n,
        "flat_empty_wide": bindings.flat_empty_hint_wide,
        "flat_empty_narrow": _normalize_hint(bindings.flat_empty_hint_narrow),
        "flat_active_wide": bindings.flat_active_hint_wide,
        "flat_active_narrow": _normalize_hint(bindings.flat_active_hint_narrow),
    }


def _sh_footer_fn(hints: Mapping[str, str], wide_threshold: int) -> str:
    """Build a POSIX /bin/sh helper `_f <is_flat>` printing the right change-footer action."""
    ew = _sh_quote(fzf_action("change-footer", hints["empty_wide"]))
    en = _sh_quote(fzf_action("change-footer", hints["empty_narrow"]))
    aw = _sh_quote(fzf_action("change-footer", hints["active_wide"]))
    an = _sh_quote(fzf_action("change-footer", hints["active_narrow"]))
    few = _sh_quote(fzf_action("change-footer", hints["flat_empty_wide"]))
    fen = _sh_quote(fzf_action("change-footer", hints["flat_empty_narrow"]))
    faw = _sh_quote(fzf_action("change-footer", hints["flat_active_wide"]))
    fan = _sh_quote(fzf_action("change-footer", hints["flat_active_narrow"]))
    return (
        "_f() { "
        'if [ "${FZF_LINES:-99}" -lt 10 ]; then printf "%s" "change-footer[]"; return; fi; '
        'if [ "$1" = "1" ]; then '
        'if [ -n "$FZF_QUERY" ]; then '
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {wide_threshold} ]; then printf "%s" {faw}; else printf "%s" {fan}; fi; '
        "else "
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {wide_threshold} ]; then printf "%s" {few}; else printf "%s" {fen}; fi; '
        "fi; "
        "else "
        'if [ -n "$FZF_QUERY" ]; then '
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {wide_threshold} ]; then printf "%s" {aw}; else printf "%s" {an}; fi; '
        "else "
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {wide_threshold} ]; then printf "%s" {ew}; else printf "%s" {en}; fi; '
        "fi; "
        "fi; "
        "}; "
    )


def _sh_is_flat_expr(bindings: DynamicBindings | None) -> str:
    checks: list[str] = []
    if bindings is not None and bindings.allow_view_toggle:
        if bindings.manual_flat_flag is not None:
            checks.append(f"[ -f {_sh_quote(bindings.manual_flat_flag)} ]")
        if bindings.auto_flat_flag is not None:
            checks.append(f"[ -f {_sh_quote(bindings.auto_flat_flag)} ]")
    if not checks:
        return "is_flat=0"
    return f"if {' || '.join(checks)}; then is_flat=1; else is_flat=0; fi"


def _sh_append_footer(var_name: str, is_flat_expr: str) -> str:
    """Shell snippet that appends +change-footer[...] unless var already sets footer."""
    return (
        f"{is_flat_expr}; "
        'ft=$(_f "$is_flat"); '
        f'if [ -n "${var_name}" ]; then '
        f'case "${var_name}" in '
        f'*change-footer*) printf "%s" "${var_name}" ;; '
        f'*) printf "%s+%s" "${var_name}" "$ft" ;; '
        "esac; "
        'else printf "%s" "$ft"; fi'
    )


def _preview_script(item_name: str) -> str:
    """Render detail lines only (keybind hints stay pinned in the native fzf footer)."""
    return (
        "if [ -n {1} ]; then printf '%s\\n' {4}; "
        f"else printf '%s\\n' {_sh_quote('没有匹配的' + item_name)} '按 Esc 或 Ctrl+U 清空筛选。'; fi; "
        ": {q}"
    )


def _fzf_preview_lines(lines: int, preview_lines: int | None = None) -> int:
    """Compute preview pane height for the current terminal height."""
    if preview_lines is not None:
        return max(1, min(preview_lines, max(1, lines - 10)))
    return 3 if lines >= 18 else 2


def _fzf_height_ceiling(
    row_count: int,
    *,
    dynamic: bool = False,
    preview_lines: int | None = None,
) -> int:
    """Compute the integer --height ceiling so fzf expands naturally when a small pane zooms."""
    tall_preview = max(1, preview_lines) if preview_lines is not None else 3
    if dynamic:
        desired_rows = max(row_count + 2, 6)
        visible_rows = min(desired_rows, 24)
        return max(MIN_FZF_LINES, visible_rows + tall_preview + 8)
    visible_rows = min(max(row_count, 1), 24)
    return max(MIN_FZF_LINES, visible_rows + tall_preview + 9)


def _fzf_height(
    row_count: int,
    lines: int,
    *,
    dynamic: bool = False,
    preview_lines: int | None = None,
) -> tuple[int, int]:
    """Compute responsive (total_height, preview_lines) that fit split panes."""
    preview = _fzf_preview_lines(lines, preview_lines)
    chrome = preview + 8  # border(2) + header(1) + prompt(1) + header-line(1) + preview-top(1) + footer(2)
    available = max(2, lines - chrome)
    # Give dynamic pickers a small headroom (+2 rows, floor 6) so Ctrl+R / Ctrl+G / Ctrl+T
    # reveals newly added models without wasting half the screen on small catalogs.
    desired_rows = max(row_count + 2, 6) if dynamic else max(row_count, 5)
    visible_rows = min(desired_rows, min(24, available))
    total = min(lines, visible_rows + chrome)
    return max(min(MIN_FZF_LINES, lines), total), preview


def _sanitize_case_tokens(tokens: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tokens:
        tok = re.sub(r"[^a-z0-9._+-]", "", raw.strip().lower())
        if tok and tok not in seen:
            seen.add(tok)
            cleaned.append(tok)
    return tuple(cleaned)


def _build_dynamic_binds(
    bindings: DynamicBindings,
    page: PickerPage,
    hints: Mapping[str, str],
    wide_threshold: int,
    resize_script: str,
    resize_header_flag: str,
) -> list[str]:
    helper = " ".join(_sh_quote(part) for part in bindings.helper_command)
    state = _sh_quote(bindings.state_file)
    has_view_files = (
        bindings.allow_view_toggle
        and bindings.auto_flat_flag is not None
        and bindings.manual_flat_flag is not None
        and bindings.family_label_file is not None
        and bindings.flat_label_file is not None
    )
    auto_flag = _sh_quote(bindings.auto_flat_flag) if bindings.auto_flat_flag else ""
    manual_flag = _sh_quote(bindings.manual_flat_flag) if bindings.manual_flat_flag else ""
    fam_label = _sh_quote(bindings.family_label_file) if bindings.family_label_file else ""
    flat_label = _sh_quote(bindings.flat_label_file) if bindings.flat_label_file else ""
    use_socket = bool(bindings.socket_path and bindings.nc_executable)
    sock = _sh_quote(bindings.socket_path) if use_socket else ""
    nc = _sh_quote(bindings.nc_executable) if use_socket else ""
    footer_fn = _sh_footer_fn(hints, wide_threshold)
    is_flat_expr = _sh_is_flat_expr(bindings)
    binds: list[str] = []

    row_key = "key={1}; "
    on_change = ""
    if bindings.refresh_with_key:
        # The old list may still be on screen, or the new one may have
        # arrived without its load event. In both cases the intended row
        # is the one queued by the previous toggle/refresh.
        move = _sh_quote(bindings.state_file.parent / "refresh.pos")
        row_key += (
            f'if [ -f {move} ]; then read -r p n pending < {move}; '
            'if [ -n "$pending" ]; then key=$pending; FZF_POS=$p; fi; fi; '
        )
        # A changed search has its own result set and cursor.
        on_change = f'if [ -f {move} ]; then rm -f {move}; fi; '

    wait_for_reload = ""
    if page.model_search:
        # fzf can process Enter from the same paste before replacing the old
        # matches. Queue it for this search only. A new edit cancels it.
        pending = _sh_quote(bindings.state_file.parent / "search.pending")
        on_change += f'echo searching > {pending}; '
        binds.append(
            f'--bind=enter:transform:if [ -s {pending} ]; then echo enter > {pending}; '
            'else echo accept-non-empty; fi'
        )
        binds.append(
            f'--bind=result:transform:if [ -s {pending} ]; then read -r state < {pending}; '
            f': > {pending}; if [ "$state" = enter ]; then echo accept-non-empty; fi; fi'
        )
        # Auto-expansion can first return a match from the old model list.
        # Only the reloaded list contains the requested effort.
        wait_for_reload = 'case "$out" in *reload-sync*) printf "unbind(result)+" ;; esac; '

    def step_cmd(delta: int) -> str:
        if use_socket:
            return f"{row_key}printf 'step\\037%s\\037{delta}\\037%s\\n' \"$key\" \"$FZF_POS\" | {nc} -U {sock}"
        return f'{row_key}{helper} step --state {state} --key "$key" --delta {delta} --pos "$FZF_POS"'

    def render_cmd(view: str = "") -> str:
        if use_socket:
            fields = f"\\037{view}" if view else ""
            return f"printf 'render{fields}\\n' | {nc} -U {sock}"
        return f"{helper} render --state {state}" + (f" --view {view}" if view else "")

    def sync_query_cmd() -> str:
        if use_socket:
            return f"key={{1}}; printf 'sync-query\\037%s\\037%s\\037%s\\n' \"$key\" \"$FZF_POS\" \"$FZF_QUERY\" | {nc} -U {sock}"
        return f'key={{1}}; {helper} sync-query --state {state} --key "$key" --pos "$FZF_POS" --query "$FZF_QUERY"'

    def toggle_view_cmd() -> str:
        if use_socket:
            return f"{row_key}printf 'toggle-view\\037%s\\037%s\\037%s\\n' \"$key\" \"$FZF_POS\" \"$FZF_QUERY\" | {nc} -U {sock}"
        return f'{row_key}{helper} toggle-view --state {state} --key "$key" --pos "$FZF_POS" --query "$FZF_QUERY"'

    def toggle_route_cmd() -> str:
        if use_socket:
            return f"printf 'toggle-route\\037%s\\n' \"$FZF_QUERY\" | {nc} -U {sock}"
        return f'{helper} toggle-route --state {state} --query "$FZF_QUERY"'

    def refresh_cmd() -> str:
        if use_socket:
            return f"printf 'refresh\\n' | {nc} -U {sock}"
        return f"{helper} refresh --state {state}"

    def sync_compaction_cmd() -> str:
        if use_socket:
            return (
                "printf 'sync-compaction\\037%s\\037%s\\037%s\\n' "
                f"\"$key\" \"$FZF_POS\" \"$FZF_QUERY\" | {nc} -U {sock}"
            )
        return (
            f'{helper} sync-compaction --state {state} '
            '--key "$key" --pos "$FZF_POS" --query "$FZF_QUERY"'
        )

    if resize_header_flag:
        render = f"{render_cmd()} && : > {resize_header_flag}"
        reload_view = _sh_quote(fzf_action("reload-sync", render))
        resize_script += (
            f'; printf "+%s" {reload_view}; '
            'if [ "${FZF_POS:-0}" -gt 0 ]; then printf "+pos(%s)" "$FZF_POS"; fi'
        )
    binds.append(f"--bind=resize:transform:{resize_script}")

    if bindings.allow_step:
        # Unconditional effort stepping on arrows, Shift+arrows, and Ctrl/Alt home-row
        # compass — works identically whether the search box is empty or filtered.
        # Alt+Left / Alt+Right (plus Ctrl+B/F/A/E) remain available for query cursor edits.
        step_left = step_cmd(-1)
        step_right = step_cmd(1)
        for key in ("left", "shift-left", "ctrl-h", "alt-h", "alt-,"):
            binds.append(f"--bind={key}:transform:{step_left}")
        for key in ("right", "shift-right", "ctrl-l", "alt-l", "alt-."):
            binds.append(f"--bind={key}:transform:{step_right}")
        binds.append("--bind=alt-left:backward-char,alt-right:forward-char")

    if has_view_files:
        # Ctrl+T toggles between primary (model/family) view and flat view,
        # updating the pinned footer right after the view flag flips.
        binds.append(
            f"--bind=ctrl-t:transform:{footer_fn}"
            f"out=$({toggle_view_cmd()}); "
            f"{_sh_append_footer('out', is_flat_expr)}"
        )

        # Smart auto-flat + footer sync on query edits:
        # - Never explodes multi-word model names (like "claude opus" or "gemini 4").
        # - Only considers auto-flat when query has 2+ words and a standalone token
        #   matching auto_flat_tokens (or when already in auto_flat and collapsing).
        raw_tokens = (
            DEFAULT_AUTO_FLAT_TOKENS
            if bindings.auto_flat_tokens is None
            else (bindings.auto_flat_tokens() if callable(bindings.auto_flat_tokens) else bindings.auto_flat_tokens)
        )
        safe_tokens = _sanitize_case_tokens(raw_tokens)
        if safe_tokens:
            token_pattern = "|".join(safe_tokens)
            token_check = (
                'q=$(printf "%s" "$FZF_QUERY" | tr "[:upper:]" "[:lower:]"); '
                'q="${q#"${q%%[![:space:]]*}"}"; '
                'q="${q%"${q##*[![:space:]]}"}"; '
                "has_tok=0; "
                'case "$q" in '
                '*" "*) set -f; for tok in $q; do '
                f'case "$tok" in {token_pattern}) has_tok=1; break ;; esac; '
                "done; set +f ;; "
                "esac; "
            )
        else:
            token_check = "has_tok=0; "

        if bindings.use_query_view_sync:
            change_script = (
                f"{footer_fn}"
                f'if [ -f {manual_flag} ]; then _f 1; exit 0; fi; '
                f"{token_check}"
                f'if [ "$has_tok" = "1" ] || [ -f {auto_flag} ]; then '
                f"out=$({sync_query_cmd()}); "
                f"{wait_for_reload}"
                f"{_sh_append_footer('out', is_flat_expr)}; "
                "else "
                "_f 0; "
                "fi"
            )
        else:
            reload_flat_q = _sh_quote(fzf_action("reload-sync", render_cmd("flat")))
            reload_fam_q = _sh_quote(fzf_action("reload-sync", render_cmd("family")))
            label_act_fn = (
                '_lbl() { case "$1" in *"["*|*"]"*) printf "change-border-label~%s~" "$1" ;; '
                '*) printf "change-border-label[%s]" "$1" ;; esac; }; '
            )
            change_script = (
                f"{footer_fn}{label_act_fn}"
                f'if [ -f {manual_flag} ]; then _f 1; exit 0; fi; '
                f"{token_check}"
                'if [ "$has_tok" = "1" ]; then '
                f"if [ ! -f {auto_flag} ]; then "
                f": > {auto_flag}; "
                f'lbl=$(cat {flat_label} 2>/dev/null || printf " 选择模型 "); '
                f'printf "%s+%s+%s" {reload_flat_q} "$(_lbl "$lbl")" "$(_f 1)"; '
                "else _f 1; fi; "
                "else "
                f"if [ -f {auto_flag} ]; then "
                f"rm -f {auto_flag}; "
                f'lbl=$(cat {fam_label} 2>/dev/null || printf " 选择模型 "); '
                f'printf "%s+%s+%s" {reload_fam_q} "$(_lbl "$lbl")" "$(_f 0)"; '
                "else _f 0; fi; "
                "fi"
            )
        search = fzf_action("transform-search", _model_search()) + "+" if page.model_search else ""
        binds.append(f"--bind=change:{search}transform:{on_change}{change_script}")

        # Layered Esc: clear query -> collapse flat view -> abort.
        esc_script = (
            f"{footer_fn}"
            'if [ -n "$FZF_QUERY" ]; then '
            "printf '%s' 'clear-query'; "
            f"elif [ -f {manual_flag} ] || [ -f {auto_flag} ]; then "
            f"out=$({toggle_view_cmd()}); "
            f"{_sh_append_footer('out', is_flat_expr)}; "
            "else "
            "printf '%s' 'abort'; "
            "fi"
        )
        binds.append(f"--bind=esc:transform:{esc_script}")
    else:
        binds.append(f"--bind=change:transform:{on_change}{footer_fn}_f 0")
        binds.append(
            '--bind=esc:transform:if [ -n "$FZF_QUERY" ]; then '
            "printf '%s' 'clear-query'; else printf '%s' 'abort'; fi"
        )

    if bindings.allow_route_toggle:
        binds.append(
            f"--bind=ctrl-g:transform:{footer_fn}"
            f"out=$({toggle_route_cmd()}); "
            'if [ -n "$out" ]; then '
            f"{is_flat_expr}; "
            'ft=$(_f "$is_flat"); '
            'case "$out" in *change-footer*) printf "%s" "$out" ;; *) printf "%s+%s" "$out" "$ft" ;; esac; '
            "fi"
        )

    if bindings.allow_refresh and bindings.refresh_with_key:
        # The parent/standalone helper sees the old row identity before it
        # replaces the catalog. An ordinal alone can point at another model.
        if use_socket:
            command = (
                f"{row_key}printf 'refresh-view\\037%s\\037%s\\n' "
                f'"$key" "$FZF_QUERY" | {nc} -U {sock}'
            )
        else:
            command = f'{row_key}{helper} refresh-view --state {state} --key "$key" --query="$FZF_QUERY"'
        binds.append(
            f"--bind=ctrl-r:transform:{footer_fn}out=$({command}); "
            f"{_sh_append_footer('out', is_flat_expr)}"
        )
    elif bindings.allow_refresh:
        sync_hdr = fzf_action("change-header", "正在同步最新模型列表…")
        reload_ref_q = _sh_quote(fzf_action("reload-sync", refresh_cmd()))
        hdr_wide_q = _sh_quote(fzf_action("change-header", page.subtitle))
        hdr_narrow_q = _sh_quote(fzf_action("change-header", page.subtitle_narrow or page.subtitle))
        binds.append(
            f"--bind=ctrl-r:{sync_hdr}+transform:"
            f'if [ "${{FZF_COLUMNS:-80}}" -ge {wide_threshold} ]; then hdr={hdr_wide_q}; else hdr={hdr_narrow_q}; fi; '
            'if [ -n "$FZF_POS" ]; then '
            f'printf "%s+pos(%s)+%s" {reload_ref_q} "$FZF_POS" "$hdr"; '
            "else "
            f'printf "%s+%s" {reload_ref_q} "$hdr"; '
            "fi"
        )

    if bindings.allow_compaction_edit:
        has_row = row_key + 'if test -n "$key" && test "${FZF_POS:-0}" -gt 0; then '
        edit_exec = fzf_action("execute", f'{has_row}{helper} edit-compaction --state {state} --key "$key"; fi')
        binds.append(f"--bind=ctrl-o:{edit_exec}+transform:{has_row}{sync_compaction_cmd()}; fi")

    return binds


def socket_client_binary(env: dict[str, str] | None = None) -> str | None:
    """Return a local AF_UNIX socket client (macOS /usr/bin/nc) unless disabled."""
    environ = os.environ if env is None else env
    if environ.get("AIPANE_PICKER_NO_SOCKET") == "1":
        return None
    if sys.platform == "darwin" and os.access("/usr/bin/nc", os.X_OK):
        return "/usr/bin/nc"
    return None


class PickerServer:
    """In-process AF_UNIX callback server eliminating per-keystroke Python cold starts."""

    def __init__(
        self,
        handler: Any,
        sock_path: Path,
        *,
        env: dict[str, str] | None = None,
        concurrent: bool = False,
    ) -> None:
        self._handler = handler
        self._requested_path = sock_path
        self._env = os.environ if env is None else env
        self._concurrent = concurrent
        self.socket_path: Path | None = None
        self.nc_executable: str | None = None
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> PickerServer:
        nc = socket_client_binary(self._env)
        if not nc or len(str(self._requested_path).encode("utf-8")) >= 100:
            return self
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self._requested_path))
            os.chmod(self._requested_path, 0o600)
            srv.listen(32 if self._concurrent else 16)
            srv.settimeout(0.2)
        except OSError:
            srv.close()
            self._requested_path.unlink(missing_ok=True)
            return self
        self._sock = srv
        self.socket_path = self._requested_path
        self.nc_executable = nc
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _dispatch(self, request: str) -> str:
        dispatch = getattr(self._handler, "dispatch", None)
        if callable(dispatch):
            return str(dispatch(request) or "")
        return str(self._handler(request) or "")

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(1.0)
            chunks: list[bytes] = []
            total = 0
            try:
                while total < 16384:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if b"\n" in chunk:
                        break
            except OSError:
                return
            if not chunks:
                return
            request = b"".join(chunks).decode("utf-8", errors="replace")
            try:
                response = self._dispatch(request)
            except Exception:
                response = ""
            if response:
                try:
                    conn.sendall(response.encode("utf-8"))
                except OSError:
                    pass

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._concurrent:
                threading.Thread(
                    target=self._handle_conn,
                    args=(conn,),
                    daemon=True,
                ).start()
            else:
                self._handle_conn(conn)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._sock is not None:
            if self.socket_path is not None:
                try:
                    wakeup = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    wakeup.settimeout(0.1)
                    wakeup.connect(str(self.socket_path))
                    wakeup.close()
                except OSError:
                    pass
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self.socket_path is not None:
            self.socket_path.unlink(missing_ok=True)


def _on_tmux_main_screen(env: Mapping[str, str]) -> bool:
    pane = env.get("TMUX_PANE")
    if not pane or not env.get("TMUX"):
        return False
    try:
        tty = os.ttyname(sys.stderr.fileno())
        screen = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", pane, "#{alternate_on} #{pane_tty} #{alternate-screen}"],
            stderr=subprocess.DEVNULL, text=True, env=env, timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    parts = screen.rstrip("\n").split(" ", 2)
    return len(parts) >= 2 and parts[0] == "0" and parts[1] == tty and (len(parts) < 3 or parts[2] != "0")


def select_with_fzf(
    page: PickerPage,
    *,
    executable: str,
    bindings: DynamicBindings | None = None,
) -> str:
    columns, lines = picker_size()
    use_color = color_enabled()
    is_wide = columns >= page.wide_threshold
    fzf_wide_threshold = page.wide_threshold - FZF_FRAME_WIDTH
    default_index = max(1, min(page.default_index, len(page.rows)))
    preview_lines = _fzf_preview_lines(lines, page.preview_lines)
    height_ceiling = _fzf_height_ceiling(
        len(page.rows),
        dynamic=bindings is not None,
        preview_lines=page.preview_lines,
    )
    height_flag = f"--height={height_ceiling}"

    hints = _resolve_footer_hints(bindings, page.item_name)
    initial_flat = bool(
        bindings is not None
        and bindings.allow_view_toggle
        and (
            (bindings.manual_flat_flag is not None and bindings.manual_flat_flag.exists())
            or (bindings.auto_flat_flag is not None and bindings.auto_flat_flag.exists())
        )
    )
    if initial_flat:
        initial_footer = hints["flat_empty_wide"] if is_wide else hints["flat_empty_narrow"]
    else:
        initial_footer = hints["empty_wide"] if is_wide else hints["empty_narrow"]
    initial_header = page.subtitle if is_wide else (page.subtitle_narrow or page.subtitle)

    resize_header_flag = ""
    start_bind = ""
    load_actions: list[str] = []
    position_file = bindings.next_pos_file if bindings is not None else None
    if bindings is not None and bindings.refresh_with_key:
        position_file = bindings.state_file.parent / "refresh.pos"
        start_bind = f"start:pos({default_index}),"
    if position_file is not None:
        next_pos_q = _sh_quote(position_file)
        restore_position = (
            f"if [ -f {next_pos_q} ]; then "
            f'read -r p n unused < {next_pos_q} 2>/dev/null || true; '
            'if [ -n "$p" ] && { [ -z "$n" ] || [ "$n" = "$FZF_TOTAL_COUNT" ]; }; then '
            f'rm -f {next_pos_q}; printf "pos(%s)" "$p"; fi; fi'
        )
        load_actions.append(fzf_action("transform", restore_position))
    elif bindings is not None and bindings.render_on_resize:
        start_bind = f"start:pos({default_index}),"
    else:
        load_actions.append(f"pos({default_index})+unbind(load)")

    if bindings is not None and page.model_search:
        # A result suppressed during auto-expansion may already be in the
        # same event batch as load. Consume a queued Enter after restoring pos.
        load_actions.append("rebind(result)+trigger(result)")
    if bindings is not None and bindings.render_on_resize:
        # A streaming reload-sync can cache the previous header. Refresh it once
        # the resized rows have loaded, after any requested position is applied.
        resize_header_flag = _sh_quote(str(bindings.state_file) + ".resize-header")
        load_actions.append(
            f"transform:if [ -f {resize_header_flag} ]; then rm -f {resize_header_flag}; "
            'printf "%s" "change-header-lines(0)+change-header-lines(1)"; fi'
        )
    load_bind = f"--bind={start_bind}load:{'+'.join(load_actions)}"
    footer_fn = _sh_footer_fn(hints, fzf_wide_threshold)
    is_flat_expr = _sh_is_flat_expr(bindings)
    hdr_wide_q = _sh_quote(fzf_action("change-header", page.subtitle))
    hdr_narrow_q = _sh_quote(fzf_action("change-header", page.subtitle_narrow or page.subtitle))

    try:
        tty_path: str | None = os.ttyname(sys.stderr.fileno())
    except (OSError, ValueError):
        tty_path = None
    if tty_path:
        tty_size_sh = (
            f"_sz=$(stty size < {_sh_quote(tty_path)} 2>/dev/null); "
            '_l=${_sz%% *}; '
            'case "$_l" in ""|0|*[!0-9]*) _l="" ;; esac; '
        )
    else:
        tty_size_sh = '_l=""; '
    preview_tall_lines = (10 + max(1, page.preview_lines)) if page.preview_lines is not None else 18
    lines_fallback_sh = (
        'if [ -z "$_l" ]; then '
        'case "${FZF_LINES:-}" in '
        '""|*[!0-9]*) ;; '
        f'*) if [ "$FZF_LINES" -gt 0 ] && {{ [ "$((FZF_LINES + 2))" -lt {height_ceiling} ] '
        f'|| [ "$((FZF_LINES + 2))" -ge {preview_tall_lines} ]; }}; then '
        '_l=$((FZF_LINES + 2)); fi ;; '
        "esac; "
        "fi; "
    )
    if page.preview_lines is not None:
        desired_preview = max(1, page.preview_lines)
        pv_sh = (
            '_pv=""; '
            'if [ -n "$_l" ]; then '
            '_max_pv=$((_l - 10)); '
            'if [ "$_max_pv" -lt 1 ]; then _max_pv=1; fi; '
            f"_pv={desired_preview}; "
            'if [ "$_pv" -gt "$_max_pv" ]; then _pv=$_max_pv; fi; '
            "fi; "
        )
    else:
        pv_sh = (
            '_pv=""; '
            'if [ -n "$_l" ]; then '
            'if [ "$_l" -ge 18 ]; then _pv=3; else _pv=2; fi; '
            "fi; "
        )
    if page.subtitle_narrow:
        normal_wide = (
            f'printf "show-header+show-preview+change-with-nth(2)+%s+%s" {hdr_wide_q} "$(_f "$is_flat")"'
        )
        normal_narrow = (
            f'printf "show-header+show-preview+change-with-nth(3)+%s+%s" {hdr_narrow_q} "$(_f "$is_flat")"'
        )
    else:
        normal_wide = 'printf "show-header+show-preview+change-with-nth(2)+%s" "$(_f "$is_flat")"'
        normal_narrow = 'printf "show-header+show-preview+change-with-nth(3)+%s" "$(_f "$is_flat")"'
    resize_script = (
        f"{footer_fn}{is_flat_expr}; "
        f"{tty_size_sh}{lines_fallback_sh}"
        f'if [ -n "$_l" ] && [ "$_l" -lt {MIN_FZF_LINES} ]; then '
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {fzf_wide_threshold} ]; then '
        'printf "%s" "hide-header+hide-preview+change-with-nth(2)+change-footer[]"; '
        "else "
        'printf "%s" "hide-header+hide-preview+change-with-nth(3)+change-footer[]"; '
        "fi; "
        "else "
        f"{pv_sh}"
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {fzf_wide_threshold} ]; then '
        f"{normal_wide}; "
        "else "
        f"{normal_narrow}; "
        "fi; "
        'if [ -n "$_pv" ] && [ "$_pv" != "${FZF_PREVIEW_LINES:-}" ]; then '
        'printf "+change-preview-window(down,%s,wrap,border-top)" "$_pv"; '
        "fi; "
        "fi"
    )

    command = [
        executable,
        "--read0",
        "--print0",
        "--delimiter=\t",
        "--with-nth=" + ("2" if is_wide else "3"),
        "--accept-nth=1",
        "--header-lines=1",
        "--no-multi-line",
        "--no-multi",
        "--layout=reverse",
        height_flag,
        "--border=sharp",
        f"--border-label={page.border_label}",
        "--border-label-pos=3",
        "--padding=0,1",
        "--header-first",
        f"--header={initial_header}",
        "--prompt=搜索 › ",
        f"--ghost={page.ghost}",
        "--info=inline-right",
        "--exact",
        "--no-sort",
        "--cycle",
        "--no-hscroll",
        "--ellipsis=",
        "--highlight-line",
        "--pointer=›",
        "--gutter= ",
        f"--footer={initial_footer}",
        "--footer-border=line",
        "--preview=" + _preview_script(page.item_name),
        f"--preview-window=down,{preview_lines},wrap,border-top",
        "--sync",
        "--no-tty-default",
        "--with-shell=/bin/sh -c",
        load_bind,
        "--bind=enter:accept-non-empty,double-click:accept-non-empty,ctrl-c:abort,"
        "ctrl-j:down,ctrl-k:up,ctrl-n:down,ctrl-p:up,tab:down,shift-tab:up,ctrl-u:clear-query",
    ]
    if bindings is not None:
        command.extend(_build_dynamic_binds(
            bindings, page, hints, fzf_wide_threshold, resize_script, resize_header_flag
        ))
        if page.model_search:
            command.append("--ignore-case")
    else:
        command.append(f"--bind=resize:transform:{resize_script}")
        command.append(f"--bind=change:transform:{footer_fn}_f 0")
        command.append(
            '--bind=esc:transform:if [ -n "$FZF_QUERY" ]; then '
            "printf '%s' 'clear-query'; else printf '%s' 'abort'; fi"
        )
    if use_color:
        command.append("--ansi")
        command.append(
            "--color=16,fg:-1,bg:-1,fg+:-1:reverse,bg+:-1,"
            "hl:4:bold,hl+:4:reverse:bold,pointer:4:bold,prompt:4:bold,"
            "header:-1:dim,footer:-1:dim,info:-1:dim,border:4,label:4:bold,gutter:-1,"
            "preview-fg:-1,preview-bg:-1"
        )
    else:
        command.append("--color=bw")

    pad_width = max(SEARCH_PAD_WIDTH, columns + 40)
    env = {key: value for key, value in os.environ.items() if not key.startswith("FZF_")}
    # tmux reflows its main screen on resize, including old inline picker rows.
    alternate_screen = _on_tmux_main_screen(env)
    proc: subprocess.Popen[str] | None = None
    try:
        with _TerminationGuard():
            if alternate_screen:
                sys.stderr.write("\x1b[?1049h\x1b[H")
                sys.stderr.flush()
            try:
                proc = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    env=env,
                )
                stdout, _ = proc.communicate(
                    input=format_records(page, search_pad_width=pad_width, color=use_color)
                )
            except BaseException:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except (OSError, subprocess.SubprocessError):
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except (OSError, subprocess.SubprocessError):
                            pass
                raise
            finally:
                if alternate_screen:
                    sys.stderr.write("\x1b[?1049l")
                    sys.stderr.flush()
    except _TerminatedSignal as terminated:
        _redeliver_signal(terminated.signum)
        raise KeyboardInterrupt
    returncode = proc.returncode
    if returncode in (1, 130, -2):
        raise KeyboardInterrupt
    if returncode != 0:
        hint = "；可通过 --model 指定模型" if page.item_name == "模型" else ""
        raise ValueError(f"{page.item_name}选择器退出（状态 {returncode}）{hint}")
    selected = stdout.rstrip("\0\n")
    if not selected:
        raise ValueError(f"{page.item_name}选择器没有返回有效选项")
    # Enter can beat the load event even after the new results are visible.
    # The old numeric position may point to a completely different model.
    if bindings is not None and bindings.refresh_with_key and position_file is not None:
        try:
            pending = position_file.read_text(encoding="utf-8").rstrip("\n").split(" ", 2)
        except FileNotFoundError:
            return selected
        if len(pending) == 3 and pending[2]:
            return pending[2]
    return selected


class _UpgradeToFzf(Exception):
    """Internal signal to upgrade from plain-text fallback to fzf once the pane grows."""

    def __init__(self, page: PickerPage) -> None:
        super().__init__()
        self.page = page


class _TerminatedSignal(BaseException):
    """Internal signal raised on SIGTERM/SIGHUP/SIGQUIT so cleanup runs before exit."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class _TerminationGuard:
    """Temporarily catch SIGTERM/SIGHUP/SIGQUIT so TTY/alt-screen cleanup runs."""

    def __init__(self) -> None:
        self._saved: list[tuple[int, Any]] = []

    def __enter__(self) -> _TerminationGuard:
        def _on_term(signum: int, _frame: Any) -> None:
            raise _TerminatedSignal(signum)

        try:
            for sig_name in ("SIGTERM", "SIGHUP", "SIGQUIT"):
                signum = getattr(signal, sig_name, None)
                if signum is None:
                    continue
                prev = signal.getsignal(signum)
                if prev != signal.SIG_IGN:
                    signal.signal(signum, _on_term)
                    self._saved.append((signum, prev))
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        for signum, prev in reversed(self._saved):
            try:
                signal.signal(signum, prev)
            except (OSError, ValueError):
                pass
        self._saved.clear()


def _redeliver_signal(signum: int) -> None:
    """Re-raise a caught signal under its restored disposition."""
    os.kill(os.getpid(), signum)


def _cc_byte(cc: Sequence[Any], index: int, default: int) -> int | None:
    if index < 0 or index >= len(cc):
        return default
    raw = cc[index]
    val = raw[0] if isinstance(raw, (bytes, bytearray)) and raw else (raw if isinstance(raw, int) else -1)
    if val in (0, 0xFF) or val < 0:
        return None
    return val


def _is_text_input_char(ch: str) -> bool:
    return (
        ch.isprintable()
        or ch in ("\u200d", "\ufe0e", "\ufe0f")
        or bool(unicodedata.combining(ch))
    )


def _pop_last_cluster(chars: list[str]) -> int:
    """Remove the last visible grapheme cluster from chars and return its erased cell width."""
    if not chars:
        return 0
    text = "".join(chars)
    pos = 0
    length = len(text)
    last_start = 0
    last_width = 0
    while pos < length:
        last_start = pos
        _, last_width, pos = _next_cluster(text, pos)
    del chars[last_start:]
    return last_width


class _TextTTYSession:
    """Single cbreak + SIGWINCH/termination session across plain-text prompt retries."""

    def __init__(self, stdin_fd: int) -> None:
        self.stdin_fd = stdin_fd
        self.old_attrs: list[Any] | None = None
        self.wake_r = -1
        self.wake_w = -1
        self.old_sigwinch: Any = None
        self._term_guard = _TerminationGuard()
        self._term_guard_entered = False
        self._bracketed_paste_enabled = False
        self.pending_bytes = bytearray()
        self.esc_state: str | None = None
        self.csi_params = bytearray()
        self.in_paste = False
        self._skip_next_lf = False
        self.v_eof: int | None = 0x04
        self.v_erase: int | None = 0x7F
        self.v_kill: int | None = 0x15
        self.v_werase: int | None = 0x17

    def __enter__(self) -> _TextTTYSession:
        self.old_attrs = termios.tcgetattr(self.stdin_fd)
        cc = self.old_attrs[6]
        self.v_eof = _cc_byte(cc, termios.VEOF, 0x04)
        self.v_erase = _cc_byte(cc, termios.VERASE, 0x7F)
        self.v_kill = _cc_byte(cc, termios.VKILL, 0x15)
        vwerase_idx = getattr(termios, "VWERASE", -1)
        self.v_werase = _cc_byte(cc, vwerase_idx, 0x17)

        new_attrs = termios.tcgetattr(self.stdin_fd)
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        self.old_sigwinch = signal.getsignal(signal.SIGWINCH)

        def _on_sigwinch(_signum: int, _frame: Any) -> None:
            try:
                os.write(self.wake_w, b"w")
            except OSError:
                pass

        try:
            self._term_guard.__enter__()
            self._term_guard_entered = True
            new_attrs[0] &= ~termios.ICRNL
            new_attrs[3] &= ~(termios.ICANON | termios.ECHO)
            new_attrs[3] |= termios.ISIG
            new_attrs[6][termios.VMIN] = 1
            new_attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.stdin_fd, termios.TCSANOW, new_attrs)
            signal.signal(signal.SIGWINCH, _on_sigwinch)
            sys.stderr.write("\x1b[?2004h")
            sys.stderr.flush()
            self._bracketed_paste_enabled = True
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.old_sigwinch is not None:
            try:
                signal.signal(signal.SIGWINCH, self.old_sigwinch)
            except (OSError, ValueError):
                pass
            self.old_sigwinch = None
        if self.old_attrs is not None:
            try:
                # Restore termios BEFORE emitting \x1b[?2004l so TCSAFLUSH never
                # blocks waiting for a stopped PTY reader to drain our own write.
                has_unread = bool(_select.select([self.stdin_fd], [], [], 0)[0])
                when = termios.TCSANOW if has_unread else termios.TCSAFLUSH
                termios.tcsetattr(self.stdin_fd, when, self.old_attrs)
            except (OSError, termios.error):
                pass
            self.old_attrs = None
        if self._bracketed_paste_enabled:
            try:
                sys.stderr.write("\x1b[?2004l")
                sys.stderr.flush()
            except OSError:
                pass
            self._bracketed_paste_enabled = False
        for fd in (self.wake_r, self.wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.wake_r = -1
        self.wake_w = -1
        if self._term_guard_entered:
            self._term_guard.__exit__(exc_type, exc, tb)
            self._term_guard_entered = False

    def has_pending_input(self) -> bool:
        while True:
            if self.pending_bytes:
                if self._skip_next_lf and self.pending_bytes[0] == 0x0A:
                    self.pending_bytes.pop(0)
                    self._skip_next_lf = False
                    continue
                return True
            try:
                ready, _, _ = _select.select([self.stdin_fd], [], [], 0)
            except (InterruptedError, OSError):
                return False
            if not ready:
                return False
            chunk = os.read(self.stdin_fd, 1)
            if not chunk:
                return False
            if self._skip_next_lf and chunk[0] == 0x0A:
                self._skip_next_lf = False
                continue
            self.pending_bytes.extend(chunk)
            return True

    def _peek_byte(self, timeout: float = 0.02) -> int | None:
        if self.pending_bytes:
            return self.pending_bytes[0]
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.0, deadline - time.monotonic())
            try:
                ready, _, _ = _select.select([self.stdin_fd], [], [], rem)
            except InterruptedError:
                if time.monotonic() >= deadline:
                    return None
                continue
            if not ready:
                return None
            more = os.read(self.stdin_fd, 1)
            if not more:
                return None
            self.pending_bytes.extend(more)
            return self.pending_bytes[0]

    def _drain_wake(self) -> None:
        while True:
            try:
                if not os.read(self.wake_r, 1024):
                    break
            except BlockingIOError:
                break

    def read_line(self, upgrade_check: Callable[[], bool]) -> tuple[str | None, bool]:
        """Read one line while waking on SIGWINCH to upgrade only when idle and empty."""
        if (
            not self.has_pending_input()
            and self.esc_state is None
            and not self.in_paste
            and upgrade_check()
        ):
            return None, True

        chars: list[str] = []
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending_utf8 = False

        while True:
            if not self.pending_bytes:
                try:
                    readable, _, _ = _select.select([self.stdin_fd, self.wake_r], [], [])
                except InterruptedError:
                    continue
                if self.stdin_fd in readable:
                    chunk = os.read(self.stdin_fd, 1)
                    if not chunk:
                        if chars:
                            sys.stderr.write("\n")
                            sys.stderr.flush()
                            return "".join(chars) + "\n", False
                        return "", False
                    self.pending_bytes.extend(chunk)
                if self.wake_r in readable:
                    self._drain_wake()

            while self.pending_bytes:
                byte = self.pending_bytes.pop(0)
                if self._skip_next_lf:
                    self._skip_next_lf = False
                    if byte == 0x0A:
                        continue
                if self.esc_state == "csi":
                    if 0x40 <= byte <= 0x7E:
                        seq = bytes(self.csi_params) + bytes((byte,))
                        self.csi_params.clear()
                        self.esc_state = None
                        if seq == b"200~":
                            self.in_paste = True
                        elif seq == b"201~":
                            self.in_paste = False
                        continue
                    if 0x20 <= byte <= 0x3F:
                        if len(self.csi_params) < 32:
                            self.csi_params.append(byte)
                        continue
                    # Control or invalid byte aborts an incomplete CSI sequence and is processed normally.
                    self.csi_params.clear()
                    self.esc_state = None
                if self.esc_state == "ss3":
                    self.esc_state = None
                    if byte >= 0x20 and byte != 0x7F:
                        continue
                if byte == 0x1B:
                    nxt = self._peek_byte(0.02)
                    if nxt is not None:
                        if nxt == 0x5B:  # CSI: ESC [ ... final(0x40..0x7E)
                            self.pending_bytes.pop(0)
                            self.esc_state = "csi"
                            self.csi_params.clear()
                            continue
                        if nxt == 0x4F:  # SS3: ESC O <byte>
                            self.pending_bytes.pop(0)
                            self.esc_state = "ss3"
                            continue
                        if nxt in (0x0D, 0x0A) and not chars and not pending_utf8 and not self.in_paste:
                            self.pending_bytes.pop(0)
                            if nxt == 0x0D:
                                self._skip_next_lf = True
                            sys.stderr.write("\n")
                            sys.stderr.flush()
                            return "\x1b\n", False
                        if nxt != 0x03:
                            self.pending_bytes.pop(0)
                        continue
                    if not chars and not pending_utf8 and not self.in_paste:
                        sys.stderr.write("\n")
                        sys.stderr.flush()
                        return "\x1b\n", False
                    continue
                if byte in (0x0D, 0x0A):
                    if self.in_paste:
                        continue
                    if byte == 0x0D:
                        self._skip_next_lf = True
                        if self._peek_byte(0.0) == 0x0A:
                            self.pending_bytes.pop(0)
                            self._skip_next_lf = False
                    decoder.reset()
                    sys.stderr.write("\n")
                    sys.stderr.flush()
                    return "".join(chars) + "\n", False
                if byte == 0x03:
                    decoder.reset()
                    raise KeyboardInterrupt
                if self.v_eof is not None and byte == self.v_eof:
                    if self.in_paste:
                        continue
                    if not chars and not pending_utf8:
                        sys.stderr.write("\n")
                        sys.stderr.flush()
                        return "", False
                    decoder.reset()
                    sys.stderr.write("\n")
                    sys.stderr.flush()
                    return "".join(chars) + "\n", False
                if byte in (0x7F, 0x08) or (self.v_erase is not None and byte == self.v_erase):
                    if pending_utf8:
                        decoder.reset()
                        pending_utf8 = False
                    elif chars:
                        erase_w = _pop_last_cluster(chars)
                        if erase_w:
                            sys.stderr.write("\b \b" * erase_w)
                            sys.stderr.flush()
                    continue
                if self.v_kill is not None and byte == self.v_kill:
                    if pending_utf8:
                        decoder.reset()
                        pending_utf8 = False
                    if chars:
                        total_w = cell_width("".join(chars))
                        chars.clear()
                        if total_w:
                            sys.stderr.write("\b \b" * total_w)
                            sys.stderr.flush()
                    continue
                if self.v_werase is not None and byte == self.v_werase:
                    if pending_utf8:
                        decoder.reset()
                        pending_utf8 = False
                    if chars:
                        old_w = cell_width("".join(chars))
                        while chars and chars[-1].isspace():
                            chars.pop()
                        while chars and not chars[-1].isspace():
                            chars.pop()
                        erase_w = max(0, old_w - cell_width("".join(chars)))
                        if erase_w:
                            sys.stderr.write("\b \b" * erase_w)
                            sys.stderr.flush()
                    continue
                if byte == 0x09:  # Tab -> horizontal space so pasted tabular tokens stay separated
                    chars.append(" ")
                    sys.stderr.write(" ")
                    sys.stderr.flush()
                    continue
                if byte < 0x20:
                    continue
                text = decoder.decode(bytes((byte,)), False)
                pending_utf8 = bool(decoder.getstate()[0])
                if text:
                    echoed: list[str] = []
                    for ch in text:
                        if ch == "\u00a0":
                            ch = " "
                        if _is_text_input_char(ch):
                            chars.append(ch)
                            echoed.append(ch)
                    if echoed:
                        sys.stderr.write("".join(echoed))
                        sys.stderr.flush()

            if (
                not chars
                and not pending_utf8
                and not self.has_pending_input()
                and self.esc_state is None
                and not self.in_paste
                and upgrade_check()
            ):
                return None, True


def select_with_text(
    page: PickerPage,
    *,
    text_resolver: Callable[[str], str | PickerPage | None] | None = None,
    extra_prompt: str = "",
    _upgrade_check: Callable[[], bool] | None = None,
) -> str:
    """Readable fallback for a small/dumb terminal or a missing fzf."""
    use_resize_reader = (
        _upgrade_check is not None
        and sys.stdin.isatty()
        and sys.stderr.isatty()
    )

    def _run(tty_session: _TextTTYSession | None) -> str:
        current = page
        while True:
            if (
                tty_session is not None
                and _upgrade_check is not None
                and not tty_session.has_pending_input()
                and _upgrade_check()
            ):
                raise _UpgradeToFzf(current)
            default_index = max(1, min(current.default_index, len(current.rows)))
            default_row = current.rows[default_index - 1]
            default_label = display_text(default_row.plain_label or default_row.narrow_summary)
            print(f"\n{display_text(current.border_label)}", file=sys.stderr)
            for index, row in enumerate(current.rows, 1):
                label = display_text(row.plain_label or row.narrow_summary)
                badge = " · 默认" if index == default_index else ""
                print(f"  {index:>2}. {label}{badge}", file=sys.stderr)
            while True:
                suffix = f" · {extra_prompt}" if extra_prompt else ""
                print(
                    f"序号或名称 · 回车选 {default_label}{suffix} · q 取消: ",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
                if tty_session is not None and _upgrade_check is not None:
                    raw, upgraded = tty_session.read_line(_upgrade_check)
                    if upgraded:
                        raise _UpgradeToFzf(current)
                    assert raw is not None
                else:
                    raw = sys.stdin.readline()
                if not raw:
                    raise KeyboardInterrupt
                value = raw.strip()
                if value.casefold() in ("q", "quit", "exit") or value == "\x1b":
                    raise KeyboardInterrupt
                if not value:
                    return default_row.key
                if value.isdecimal() and 1 <= int(value) <= len(current.rows):
                    return current.rows[int(value) - 1].key
                if text_resolver is not None:
                    resolved = text_resolver(value)
                    if isinstance(resolved, PickerPage):
                        current = resolved
                        if (
                            tty_session is not None
                            and _upgrade_check is not None
                            and not tty_session.has_pending_input()
                            and _upgrade_check()
                        ):
                            raise _UpgradeToFzf(current)
                        break
                    if isinstance(resolved, str) and resolved:
                        return resolved
                lowered = value.casefold()
                tokens = lowered.split()
                matched = [
                    (idx, row)
                    for idx, row in enumerate(current.rows, 1)
                    if matches_terms(
                        f"{row.key} {row.wide_summary} {row.narrow_summary} {row.search_text}",
                        tokens, model_search=current.model_search,
                    )
                ]
                if len(matched) == 1:
                    return matched[0][1].key
                if matched:
                    print(
                        f"匹配到多个{current.item_name}，请输入更完整的名称或序号：",
                        file=sys.stderr,
                    )
                    for idx, row in matched:
                        label = display_text(row.plain_label or row.narrow_summary)
                        print(f"  {idx:>2}. {label}", file=sys.stderr)
                else:
                    print(
                        f"没有匹配的{current.item_name}，请重新输入。",
                        file=sys.stderr,
                    )

    if not use_resize_reader:
        return _run(None)
    try:
        with _TextTTYSession(sys.stdin.fileno()) as tty_session:
            return _run(tty_session)
    except _TerminatedSignal as terminated:
        _redeliver_signal(terminated.signum)
        raise KeyboardInterrupt


def select(
    page: PickerPage,
    *,
    bindings: DynamicBindings | None = None,
    text_resolver: Callable[[str], str | PickerPage | None] | None = None,
    extra_text_prompt: str = "",
    page_builder: Callable[[], PickerPage] | None = None,
) -> str:
    if not page.rows:
        raise ValueError(f"没有找到可选择的{page.item_name}")
    executable = shutil.which("fzf")
    is_tty = (
        sys.stdin.isatty()
        and sys.stderr.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
    )
    can_fzf_env = bool(executable and is_tty)

    def _can_upgrade() -> bool:
        cols, lns = picker_size()
        return cols >= MIN_FZF_COLUMNS and lns >= MIN_FZF_LINES

    current_page = page
    while True:
        columns, lines = picker_size()
        if (
            can_fzf_env
            and executable is not None
            and columns >= MIN_FZF_COLUMNS
            and lines >= MIN_FZF_LINES
        ):
            return select_with_fzf(
                current_page,
                executable=executable,
                bindings=bindings,
            )
        try:
            return select_with_text(
                current_page,
                text_resolver=text_resolver,
                extra_prompt=extra_text_prompt,
                _upgrade_check=_can_upgrade if can_fzf_env else None,
            )
        except _UpgradeToFzf as upgrade:
            sys.stderr.write("\n")
            sys.stderr.flush()
            current_page = page_builder() if page_builder is not None else upgrade.page
            if not current_page.rows:
                raise ValueError(f"没有找到可选择的{current_page.item_name}")


def _resolve_multi_footer_hints(
    item_name: str,
    *,
    allow_back: bool,
    allow_refresh: bool,
    footer_wide: str | None = None,
    footer_narrow: str | None = None,
) -> dict[str, str]:
    esc_label = "Esc 返回" if allow_back else "Esc 取消"
    ref_part = " · Ctrl+R 刷新" if allow_refresh else ""
    empty_w = footer_wide or f"Tab 多选 · ↑/↓ 移动 · Enter 确认{ref_part} · {esc_label}"
    empty_n = footer_narrow or f"Tab 多选 · Enter 确认 · {esc_label}"
    active_w = f"Tab 多选 · ↑/↓ 移动 · Enter 确认 · Esc 清空 · Ctrl+C 取消"
    active_n = "Tab 多选 · Esc 清空 · Enter 确认"
    return {
        "empty_wide": empty_w,
        "empty_narrow": empty_n,
        "active_wide": active_w,
        "active_narrow": active_n,
        "flat_empty_wide": empty_w,
        "flat_empty_narrow": empty_n,
        "flat_active_wide": active_w,
        "flat_active_narrow": active_n,
    }


def _sh_count_header_fn(
    template_wide: str,
    template_narrow: str,
    wide_threshold: int,
    max_count_hint: int | None,
) -> str:
    """Build POSIX /bin/sh `_h()` emitting `change-header` with live selection count."""
    over_suffix = "（超出上限）" if max_count_hint is not None and max_count_hint > 0 else ""
    sample = template_wide + template_narrow + over_suffix
    open_d, close_d = "[", "]"
    for od, cd in _ACTION_DELIMITERS:
        if od not in sample and cd not in sample:
            open_d, close_d = od, cd
            break
    else:
        open_d, close_d = "~", "~"
        template_wide = template_wide.replace("~", "-")
        template_narrow = template_narrow.replace("~", "-")
        over_suffix = over_suffix.replace("~", "-")

    def _fmt_branch(tpl: str) -> str:
        if "__COUNT__" in tpl:
            pre, post = tpl.split("__COUNT__", 1)
            return (
                f'printf "%s%s%s%s%s%s" {_sh_quote("change-header" + open_d)} '
                f'{_sh_quote(pre)} "$_c" {_sh_quote(post)} "$_ov" {_sh_quote(close_d)}'
            )
        return (
            f'printf "%s%s%s%s" {_sh_quote("change-header" + open_d)} '
            f'{_sh_quote(tpl)} "$_ov" {_sh_quote(close_d)}'
        )

    if max_count_hint is not None and max_count_hint > 0:
        over_sh = f'if [ "$_c" -gt {int(max_count_hint)} ]; then _ov={_sh_quote(over_suffix)}; else _ov=""; fi; '
    else:
        over_sh = '_ov=""; '
    return (
        "_h() { "
        '_c="${FZF_SELECT_COUNT:-0}"; '
        'case "$_c" in ""|*[!0-9]*) _c=0 ;; esac; '
        f"{over_sh}"
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {wide_threshold} ]; then '
        f"{_fmt_branch(template_wide)}; "
        "else "
        f"{_fmt_branch(template_narrow)}; "
        "fi; "
        "}; "
    )


def _render_count_subtitle(template: str, count: int, max_count_hint: int | None) -> str:
    text = template.replace("__COUNT__", str(count))
    if max_count_hint is not None and max_count_hint > 0 and count > max_count_hint:
        text += "（超出上限）"
    return text


def _dedupe_keys(keys: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            ordered.append(key)
    return tuple(ordered)


def _multi_preview_script(item_name: str, empty_hint: str = "") -> str:
    second = empty_hint or "按 Esc 或 Ctrl+U 清空筛选。"
    return (
        "if [ -n {1} ]; then printf '%s\\n' {4}; "
        f"else printf '%s\\n' {_sh_quote('没有匹配的' + item_name)} {_sh_quote(second)}; fi; "
        ": {q}"
    )


def select_multi_with_fzf(
    page: PickerPage,
    *,
    executable: str,
    initial_selected: Sequence[str] = (),
    initial_query: str = "",
    allow_back: bool = False,
    allow_refresh: bool = False,
    extra_actions: Mapping[str, str] | None = None,
    max_count_hint: int | None = None,
    subtitle_template_wide: str | None = None,
    subtitle_template_narrow: str | None = None,
    footer_wide: str | None = None,
    footer_narrow: str | None = None,
    empty_preview_hint: str = "",
) -> MultiSelectResult:
    """Multi-select picker backed by fzf 0.70+ (Tab/Shift-Tab toggles; Space filters)."""
    columns, lines = picker_size()
    use_color = color_enabled()
    is_wide = columns >= page.wide_threshold
    fzf_wide_threshold = page.wide_threshold - FZF_FRAME_WIDTH
    default_index = max(1, min(page.default_index, len(page.rows)))
    preview_lines = _fzf_preview_lines(lines, page.preview_lines)
    height_ceiling = _fzf_height_ceiling(
        len(page.rows),
        dynamic=allow_refresh,
        preview_lines=page.preview_lines,
    )
    height_flag = f"--height={height_ceiling}"

    key_to_index = {row.key: idx for idx, row in enumerate(page.rows, 1)}
    initial_indices: list[int] = []
    for key in _dedupe_keys(initial_selected):
        idx = key_to_index.get(key)
        if idx is not None:
            initial_indices.append(idx)

    tpl_wide = subtitle_template_wide if subtitle_template_wide is not None else page.subtitle
    tpl_narrow = (
        subtitle_template_narrow
        if subtitle_template_narrow is not None
        else (page.subtitle_narrow or tpl_wide)
    )
    has_live_count = (
        "__COUNT__" in tpl_wide
        or "__COUNT__" in tpl_narrow
        or (max_count_hint is not None and max_count_hint > 0)
    )
    initial_header_wide = _render_count_subtitle(tpl_wide, len(initial_indices), max_count_hint)
    initial_header_narrow = _render_count_subtitle(tpl_narrow, len(initial_indices), max_count_hint)
    initial_header = initial_header_wide if is_wide else initial_header_narrow

    hints = _resolve_multi_footer_hints(
        page.item_name,
        allow_back=allow_back,
        allow_refresh=allow_refresh,
        footer_wide=footer_wide,
        footer_narrow=footer_narrow,
    )
    initial_footer = hints["empty_wide"] if is_wide else hints["empty_narrow"]
    footer_fn = _sh_footer_fn(hints, fzf_wide_threshold)
    header_fn = (
        _sh_count_header_fn(tpl_wide, tpl_narrow, fzf_wide_threshold, max_count_hint)
        if has_live_count
        else ""
    )

    load_actions: list[str] = []
    for idx in initial_indices:
        load_actions.append(f"pos({idx})+select")
    load_actions.append(f"pos({default_index})")
    if has_live_count:
        load_actions.append(fzf_action("transform", f"{header_fn}_h"))
    if initial_query:
        load_actions.append(fzf_action("change-query", initial_query))
    load_actions.append("unbind(load)")
    load_bind = f"--bind=load:{'+'.join(load_actions)}"

    try:
        tty_path: str | None = os.ttyname(sys.stderr.fileno())
    except (OSError, ValueError):
        tty_path = None
    if tty_path:
        tty_size_sh = (
            f"_sz=$(stty size < {_sh_quote(tty_path)} 2>/dev/null); "
            '_l=${_sz%% *}; '
            'case "$_l" in ""|0|*[!0-9]*) _l="" ;; esac; '
        )
    else:
        tty_size_sh = '_l=""; '
    preview_tall_lines = (10 + max(1, page.preview_lines)) if page.preview_lines is not None else 18
    lines_fallback_sh = (
        'if [ -z "$_l" ]; then '
        'case "${FZF_LINES:-}" in '
        '""|*[!0-9]*) ;; '
        f'*) if [ "$FZF_LINES" -gt 0 ] && {{ [ "$((FZF_LINES + 2))" -lt {height_ceiling} ] '
        f'|| [ "$((FZF_LINES + 2))" -ge {preview_tall_lines} ]; }}; then '
        '_l=$((FZF_LINES + 2)); fi ;; '
        "esac; "
        "fi; "
    )
    if page.preview_lines is not None:
        desired_preview = max(1, page.preview_lines)
        pv_sh = (
            '_pv=""; '
            'if [ -n "$_l" ]; then '
            '_max_pv=$((_l - 10)); '
            'if [ "$_max_pv" -lt 1 ]; then _max_pv=1; fi; '
            f"_pv={desired_preview}; "
            'if [ "$_pv" -gt "$_max_pv" ]; then _pv=$_max_pv; fi; '
            "fi; "
        )
    else:
        pv_sh = (
            '_pv=""; '
            'if [ -n "$_l" ]; then '
            'if [ "$_l" -ge 18 ]; then _pv=3; else _pv=2; fi; '
            "fi; "
        )
    if has_live_count:
        normal_wide = 'printf "show-header+show-preview+change-with-nth(2)+%s+%s" "$(_h)" "$(_f 0)"'
        normal_narrow = 'printf "show-header+show-preview+change-with-nth(3)+%s+%s" "$(_h)" "$(_f 0)"'
    elif page.subtitle_narrow:
        hdr_wide_q = _sh_quote(fzf_action("change-header", tpl_wide))
        hdr_narrow_q = _sh_quote(fzf_action("change-header", tpl_narrow))
        normal_wide = f'printf "show-header+show-preview+change-with-nth(2)+%s+%s" {hdr_wide_q} "$(_f 0)"'
        normal_narrow = f'printf "show-header+show-preview+change-with-nth(3)+%s+%s" {hdr_narrow_q} "$(_f 0)"'
    else:
        normal_wide = 'printf "show-header+show-preview+change-with-nth(2)+%s" "$(_f 0)"'
        normal_narrow = 'printf "show-header+show-preview+change-with-nth(3)+%s" "$(_f 0)"'

    resize_script = (
        f"{footer_fn}{header_fn}"
        f"{tty_size_sh}{lines_fallback_sh}"
        f'if [ -n "$_l" ] && [ "$_l" -lt {MIN_FZF_LINES} ]; then '
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {fzf_wide_threshold} ]; then '
        'printf "%s" "hide-header+hide-preview+change-with-nth(2)+change-footer[]"; '
        "else "
        'printf "%s" "hide-header+hide-preview+change-with-nth(3)+change-footer[]"; '
        "fi; "
        "else "
        f"{pv_sh}"
        f'if [ "${{FZF_COLUMNS:-80}}" -ge {fzf_wide_threshold} ]; then '
        f"{normal_wide}; "
        "else "
        f"{normal_narrow}; "
        "fi; "
        'if [ -n "$_pv" ] && [ "$_pv" != "${FZF_PREVIEW_LINES:-}" ]; then '
        'printf "+change-preview-window(down,%s,wrap,border-top)" "$_pv"; '
        "fi; "
        "fi"
    )

    command = [
        executable,
        "--read0",
        "--print0",
        "--delimiter=\t",
        "--with-nth=" + ("2" if is_wide else "3"),
        "--accept-nth=1",
        "--header-lines=1",
        "--no-multi-line",
        "--multi",
        "--marker=✓",
        "--layout=reverse",
        height_flag,
        "--border=sharp",
        f"--border-label={page.border_label}",
        "--border-label-pos=3",
        "--padding=0,1",
        "--header-first",
        f"--header={initial_header}",
        "--prompt=搜索 › ",
        f"--ghost={page.ghost}",
        "--info=inline-right",
        "--exact",
        "--no-sort",
        "--cycle",
        "--no-hscroll",
        "--ellipsis=",
        "--highlight-line",
        "--pointer=›",
        "--gutter= ",
        f"--footer={initial_footer}",
        "--footer-border=line",
        "--preview=" + _multi_preview_script(page.item_name, empty_preview_hint),
        f"--preview-window=down,{preview_lines},wrap,border-top",
        "--sync",
        "--no-tty-default",
        "--with-shell=/bin/sh -c",
        load_bind,
        "--bind=enter:accept-non-empty,double-click:accept-non-empty,ctrl-c:abort,"
        "ctrl-j:down,ctrl-k:up,ctrl-n:down,ctrl-p:up,tab:toggle+down,shift-tab:toggle+up,"
        "ctrl-u:clear-query",
        f"--bind=resize:transform:{resize_script}",
        f"--bind=change:transform:{footer_fn}_f 0",
    ]
    if has_live_count:
        command.append(f"--bind=multi:transform:{header_fn}_h")

    action_codes: dict[int, str] = {}
    action_keys: list[tuple[str, int]] = []
    if allow_refresh:
        action_codes[_MULTI_REFRESH_EXIT] = "refresh"
        action_keys.append(("ctrl-r", _MULTI_REFRESH_EXIT))
    if extra_actions:
        for offset, (key_name, action_name) in enumerate(extra_actions.items()):
            code = _MULTI_EXTRA_EXIT_BASE + offset
            action_codes[code] = action_name
            action_keys.append((key_name, code))

    needs_snapshot = bool(allow_back or action_codes)
    tmp_dir_ctx = tempfile.TemporaryDirectory(prefix="aipane-mp-") if needs_snapshot else None
    saved_keys_file: Path | None = None
    current_key_file: Path | None = None
    saved_query_file: Path | None = None
    try:
        save_snippet = ""
        if tmp_dir_ctx is not None:
            tmp_dir = Path(tmp_dir_ctx.name)
            saved_keys_file = tmp_dir / "selected"
            current_key_file = tmp_dir / "current"
            saved_query_file = tmp_dir / "query"
            saved_q = _sh_quote(saved_keys_file)
            cur_q = _sh_quote(current_key_file)
            qry_q = _sh_quote(saved_query_file)
            save_snippet = (
                f'if [ "${{FZF_SELECT_COUNT:-0}}" -gt 0 ]; then printf "%s\\n" {{+1}} > {saved_q}; '
                f"else : > {saved_q}; fi; "
                f'printf "%s\\n" {{1}} > {cur_q}; '
                f'printf "%s" "$FZF_QUERY" > {qry_q}; '
            )

        if allow_back:
            command.append(
                '--bind=esc:transform:if [ -n "$FZF_QUERY" ]; then '
                "printf '%s' 'clear-query'; "
                f"else {save_snippet}printf '%s' 'become(exit {_MULTI_BACK_EXIT})'; fi"
            )
        else:
            command.append(
                '--bind=esc:transform:if [ -n "$FZF_QUERY" ]; then '
                "printf '%s' 'clear-query'; else printf '%s' 'abort'; fi"
            )

        for key_name, code in action_keys:
            command.append(
                f"--bind={key_name}:transform:{save_snippet}printf '%s' 'become(exit {code})'"
            )

        def _read_snapshot() -> tuple[tuple[str, ...], str, str]:
            saved_keys: list[str] = []
            cur_key = ""
            saved_query = ""
            if saved_keys_file is not None and saved_keys_file.is_file():
                saved_keys = [
                    line for line in saved_keys_file.read_text(encoding="utf-8").splitlines() if line
                ]
            if current_key_file is not None and current_key_file.is_file():
                lines_out = [
                    line for line in current_key_file.read_text(encoding="utf-8").splitlines() if line
                ]
                if lines_out:
                    cur_key = lines_out[0]
            if saved_query_file is not None and saved_query_file.is_file():
                saved_query = saved_query_file.read_text(encoding="utf-8")
            return _dedupe_keys(saved_keys), cur_key, saved_query

        if use_color:
            command.append("--ansi")
            command.append(
                "--color=16,fg:-1,bg:-1,fg+:-1:reverse,bg+:-1,"
                "hl:4:bold,hl+:4:reverse:bold,pointer:4:bold,marker:2:bold,prompt:4:bold,"
                "header:-1:dim,footer:-1:dim,info:-1:dim,border:4,label:4:bold,gutter:-1,"
                "preview-fg:-1,preview-bg:-1"
            )
        else:
            command.append("--color=bw")

        pad_width = max(SEARCH_PAD_WIDTH, columns + 40)
        env = {key: value for key, value in os.environ.items() if not key.startswith("FZF_")}
        alternate_screen = _on_tmux_main_screen(env)
        proc: subprocess.Popen[str] | None = None
        try:
            with _TerminationGuard():
                if alternate_screen:
                    sys.stderr.write("\x1b[?1049h\x1b[H")
                    sys.stderr.flush()
                try:
                    proc = subprocess.Popen(
                        command,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        text=True,
                        env=env,
                    )
                    stdout, _ = proc.communicate(
                        input=format_records(page, search_pad_width=pad_width, color=use_color)
                    )
                except BaseException:
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=1.5)
                        except (OSError, subprocess.SubprocessError):
                            try:
                                proc.kill()
                                proc.wait(timeout=0.5)
                            except (OSError, subprocess.SubprocessError):
                                pass
                    raise
                finally:
                    if alternate_screen:
                        sys.stderr.write("\x1b[?1049l")
                        sys.stderr.flush()
        except _TerminatedSignal as terminated:
            _redeliver_signal(terminated.signum)
            raise KeyboardInterrupt
        returncode = proc.returncode
        if allow_back and returncode == _MULTI_BACK_EXIT:
            s_keys, s_cur, s_qry = _read_snapshot()
            return MultiSelectResult("back", s_keys, s_cur, s_qry)
        if returncode in action_codes:
            s_keys, s_cur, s_qry = _read_snapshot()
            return MultiSelectResult(action_codes[returncode], s_keys, s_cur, s_qry)
        if returncode in (1, 130, -2):
            raise KeyboardInterrupt
        if returncode != 0:
            raise ValueError(f"{page.item_name}选择器退出（状态 {returncode}）")
        keys = _dedupe_keys(part for part in stdout.split("\0") if part)
        if not keys:
            raise ValueError(f"{page.item_name}选择器没有返回有效选项")
        return MultiSelectResult("accept", keys)
    finally:
        if tmp_dir_ctx is not None:
            tmp_dir_ctx.cleanup()


def select_multi_with_text(
    page: PickerPage,
    *,
    initial_selected: Sequence[str] = (),
    allow_back: bool = False,
    allow_refresh: bool = False,
    text_commands: Mapping[str, str] | None = None,
    text_command_hints: Sequence[str] = (),
    max_count_hint: int | None = None,
    _upgrade_check: Callable[[], bool] | None = None,
) -> MultiSelectResult:
    """Readable multi-select fallback for a small/dumb terminal or a missing fzf."""
    use_resize_reader = (
        _upgrade_check is not None
        and sys.stdin.isatty()
        and sys.stderr.isatty()
    )
    valid_keys = {row.key for row in page.rows}
    selected = _dedupe_keys(key for key in initial_selected if key in valid_keys)
    selected_set = set(selected)

    def _run(tty_session: _TextTTYSession | None) -> MultiSelectResult:
        if (
            tty_session is not None
            and _upgrade_check is not None
            and not tty_session.has_pending_input()
            and _upgrade_check()
        ):
            raise _UpgradeToFzf(page)
        default_index = max(1, min(page.default_index, len(page.rows)))
        default_row = page.rows[default_index - 1]
        default_label = display_text(default_row.plain_label or default_row.narrow_summary)
        limit_note = f"（上限 {max_count_hint}）" if max_count_hint is not None and max_count_hint > 0 else ""
        print(f"\n{display_text(page.border_label)}{limit_note}", file=sys.stderr)
        if page.subtitle:
            print(display_text(page.subtitle), file=sys.stderr)
        for index, row in enumerate(page.rows, 1):
            label = display_text(row.plain_label or row.narrow_summary)
            mark = "x" if row.key in selected_set else " "
            badge = " · 默认" if index == default_index else ""
            print(f"  [{mark}] {index:>2}. {label}{badge}", file=sys.stderr)
        extras: list[str] = list(text_command_hints)
        if allow_refresh:
            extras.append("r 刷新")
        if allow_back:
            extras.append("b 返回")
        extras.append("q 取消")
        enter_hint = f"沿用已选 {len(selected)} 项" if selected else f"选 {default_label}"
        while True:
            print(
                f"序号或名称（空格/逗号多选）· 回车{enter_hint} · {' · '.join(extras)}: ",
                end="",
                file=sys.stderr,
                flush=True,
            )
            if tty_session is not None and _upgrade_check is not None:
                raw, upgraded = tty_session.read_line(_upgrade_check)
                if upgraded:
                    raise _UpgradeToFzf(page)
                assert raw is not None
            else:
                raw = sys.stdin.readline()
            if not raw:
                raise KeyboardInterrupt
            value = raw.strip()
            if value == "\x1b":
                if allow_back:
                    return MultiSelectResult("back", selected, default_row.key)
                raise KeyboardInterrupt
            lowered = value.casefold()
            if lowered in ("q", "quit", "exit"):
                raise KeyboardInterrupt
            if allow_back and lowered in ("b", "back"):
                return MultiSelectResult("back", selected, default_row.key)
            if allow_refresh and lowered in ("r", "refresh"):
                return MultiSelectResult("refresh", selected, default_row.key)
            if text_commands and lowered in text_commands:
                return MultiSelectResult(text_commands[lowered], selected, default_row.key)
            if not value:
                return MultiSelectResult("accept", selected if selected else (default_row.key,))
            tokens = [tok for tok in re.split(r"[\s,]+", value) if tok]
            picked: list[str] = []
            failed = False
            for tok in tokens:
                if tok.isdecimal() and 1 <= int(tok) <= len(page.rows):
                    picked.append(page.rows[int(tok) - 1].key)
                    continue
                tl = tok.casefold()
                matched = [
                    (idx, row)
                    for idx, row in enumerate(page.rows, 1)
                    if tl
                    in strip_ansi(
                        f"{row.key} {row.wide_summary} {row.narrow_summary} {row.search_text}"
                    ).casefold()
                ]
                if len(matched) == 1:
                    picked.append(matched[0][1].key)
                elif matched:
                    print(f"“{tok}”匹配到多个{page.item_name}，请改用序号：", file=sys.stderr)
                    for idx, row in matched[:8]:
                        label = display_text(row.plain_label or row.narrow_summary)
                        print(f"  {idx:>2}. {label}", file=sys.stderr)
                    failed = True
                    break
                else:
                    print(f"没有匹配“{tok}”的{page.item_name}，请重新输入。", file=sys.stderr)
                    failed = True
                    break
            if not failed and picked:
                return MultiSelectResult("accept", _dedupe_keys(picked))

    if not use_resize_reader:
        return _run(None)
    try:
        with _TextTTYSession(sys.stdin.fileno()) as tty_session:
            return _run(tty_session)
    except _TerminatedSignal as terminated:
        _redeliver_signal(terminated.signum)
        raise KeyboardInterrupt


def select_multi(
    page: PickerPage,
    *,
    initial_selected: Sequence[str] = (),
    initial_query: str = "",
    allow_back: bool = False,
    allow_refresh: bool = False,
    extra_actions: Mapping[str, str] | None = None,
    text_commands: Mapping[str, str] | None = None,
    text_command_hints: Sequence[str] = (),
    max_count_hint: int | None = None,
    subtitle_template_wide: str | None = None,
    subtitle_template_narrow: str | None = None,
    footer_wide: str | None = None,
    footer_narrow: str | None = None,
    empty_preview_hint: str = "",
    page_builder: Callable[[], PickerPage] | None = None,
) -> MultiSelectResult:
    """Select one or more rows via fzf --multi, falling back to plain text when needed."""
    if not page.rows:
        raise ValueError(f"没有找到可选择的{page.item_name}")
    executable = shutil.which("fzf")
    is_tty = (
        sys.stdin.isatty()
        and sys.stderr.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
    )
    can_fzf_env = bool(executable and is_tty)

    def _can_upgrade() -> bool:
        cols, lns = picker_size()
        return cols >= MIN_FZF_COLUMNS and lns >= MIN_FZF_LINES

    current_page = page
    while True:
        columns, lines = picker_size()
        if (
            can_fzf_env
            and executable is not None
            and columns >= MIN_FZF_COLUMNS
            and lines >= MIN_FZF_LINES
        ):
            return select_multi_with_fzf(
                current_page,
                executable=executable,
                initial_selected=initial_selected,
                initial_query=initial_query,
                allow_back=allow_back,
                allow_refresh=allow_refresh,
                extra_actions=extra_actions,
                max_count_hint=max_count_hint,
                subtitle_template_wide=subtitle_template_wide,
                subtitle_template_narrow=subtitle_template_narrow,
                footer_wide=footer_wide,
                footer_narrow=footer_narrow,
                empty_preview_hint=empty_preview_hint,
            )
        try:
            return select_multi_with_text(
                current_page,
                initial_selected=initial_selected,
                allow_back=allow_back,
                allow_refresh=allow_refresh,
                text_commands=text_commands,
                text_command_hints=text_command_hints,
                max_count_hint=max_count_hint,
                _upgrade_check=_can_upgrade if can_fzf_env else None,
            )
        except _UpgradeToFzf as upgrade:
            sys.stderr.write("\n")
            sys.stderr.flush()
            current_page = page_builder() if page_builder is not None else upgrade.page
            if not current_page.rows:
                raise ValueError(f"没有找到可选择的{current_page.item_name}")

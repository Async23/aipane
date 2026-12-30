#!/usr/bin/env python3
"""Inspect or live-switch color themes of running coding Agent TUI panes in tmux.

Stdlib-only (Python 3.9+). Currently supports:
- `agy` (Antigravity CLI) via its interactive `/config` panel.
- `codex` (OpenAI Codex CLI) via its interactive `/theme` picker.

Running conversations, swarms, and background tasks stay intact without restarting
agent processes or changing tmux pane layouts.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterator, Sequence

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.9/3.10 fallback
    tomllib = None  # type: ignore[assignment]


SUPPORTED_AGENTS: tuple[str, ...] = ("agy", "codex")

# ---------------------------------------------------------------------------
# AGY theme definitions & empirically verified ANSI signatures
# ---------------------------------------------------------------------------

AGY_CANONICAL_SCHEMES: tuple[str, ...] = (
    "terminal",
    "light",
    "solarized light",
    "colorblind-friendly light",
    "dark",
    "solarized dark",
    "colorblind-friendly dark",
    "tokyo night",
    "adaptive",
)

AGY_SCHEME_SYNONYMS: dict[str, str] = {
    "terminal": "terminal",
    "light": "light",
    "solarized light": "solarized light",
    "solarized-light": "solarized light",
    "solarized_light": "solarized light",
    "solarizedlight": "solarized light",
    "colorblind-friendly light": "colorblind-friendly light",
    "colorblind-friendly-light": "colorblind-friendly light",
    "colorblind_friendly_light": "colorblind-friendly light",
    "colorblind friendly light": "colorblind-friendly light",
    "dark": "dark",
    "solarized dark": "solarized dark",
    "solarized-dark": "solarized dark",
    "solarized_dark": "solarized dark",
    "solarizeddark": "solarized dark",
    "colorblind-friendly dark": "colorblind-friendly dark",
    "colorblind-friendly-dark": "colorblind-friendly dark",
    "colorblind_friendly_dark": "colorblind-friendly dark",
    "colorblind friendly dark": "colorblind-friendly dark",
    "tokyo night": "tokyo night",
    "tokyo-night": "tokyo night",
    "tokyo_night": "tokyo night",
    "tokyonight": "tokyo night",
    "adaptive": "adaptive",
}

# Empirically verified on agy v1.5.27/v1.5.28 across truecolor (38;2;...) and
# 256-color (38;5;...) tmux captures. Each tuple maps (divider_fg, prompt_fg)
# to the exact candidate scheme(s) sharing that palette signature.
AGY_PALETTE_PAIR_MAP: dict[tuple[str, str], tuple[str, ...]] = {
    # solarized dark (unique)
    ("38;2;7;54;66", "38;2;38;139;210"): ("solarized dark",),
    ("38;5;23", "38;5;32"): ("solarized dark",),
    # solarized light (unique)
    ("38;2;238;232;213", "38;2;38;139;210"): ("solarized light",),
    ("38;5;254", "38;5;32"): ("solarized light",),
    # tokyo night (unique)
    ("38;2;65;72;104", "38;2;122;162;247"): ("tokyo night",),
    ("38;5;239", "38;5;111"): ("tokyo night",),
    # light & colorblind-friendly light share divider/prompt colors
    ("38;2;218;220;224", "38;2;66;133;244"): ("light", "colorblind-friendly light"),
    ("38;5;253", "38;5;69"): ("light", "colorblind-friendly light"),
    # dark & colorblind-friendly dark share divider/prompt colors
    ("38;2;60;64;67", "38;2;138;180;248"): ("dark", "colorblind-friendly dark"),
    ("38;5;238", "38;5;111"): ("dark", "colorblind-friendly dark"),
    # terminal & adaptive (before terminal bg reply) share standard bright-black/blue
    ("90", "94"): ("terminal", "adaptive"),
}

AGY_DIVIDER_ONLY_MAP: dict[str, tuple[str, ...]] = {
    "38;2;7;54;66": ("solarized dark",),
    "38;5;23": ("solarized dark",),
    "38;2;238;232;213": ("solarized light",),
    "38;5;254": ("solarized light",),
    "38;2;65;72;104": ("tokyo night",),
    "38;5;239": ("tokyo night",),
    "38;2;218;220;224": ("light", "colorblind-friendly light"),
    "38;5;253": ("light", "colorblind-friendly light"),
    "38;2;60;64;67": ("dark", "colorblind-friendly dark"),
    "38;5;238": ("dark", "colorblind-friendly dark"),
    "90": ("terminal", "adaptive"),
}

# Empirically verified on agy v1.6.3 under seasonalThemesOptIn="winter-2026"
# across truecolor and 256-color captures. Kept separate from divider colors
# because 38;2;60;64;67 / 38;5;238 identify light/colorblind-light here,
# whereas on dividers they identify dark/colorblind-dark.
AGY_EXITED_CONFIG_FG_MAP: dict[str, tuple[str, ...]] = {
    "38;2;147;161;161": ("solarized dark",),
    "38;5;109": ("solarized dark",),
    "38;2;88;110;117": ("solarized light",),
    "38;5;60": ("solarized light",),
    "38;2;154;165;206": ("tokyo night",),
    "38;5;110": ("tokyo night",),
    "38;2;60;64;67": ("light", "colorblind-friendly light"),
    "38;5;238": ("light", "colorblind-friendly light"),
    "38;2;189;193;198": ("dark", "colorblind-friendly dark"),
    "38;5;146": ("dark", "colorblind-friendly dark"),
    "37": ("terminal", "adaptive"),
}

# Family-only fallback from the `>` prompt glyph when neither a monochrome
# divider nor an "Exited /config" line is visible. Never yields `exact` alone.
AGY_PROMPT_ONLY_MAP: dict[str, tuple[str, ...]] = {
    "38;2;38;139;210": ("solarized dark", "solarized light"),
    "38;5;32": ("solarized dark", "solarized light"),
    "38;2;66;133;244": ("light", "colorblind-friendly light"),
    "38;5;69": ("light", "colorblind-friendly light"),
    "38;2;138;180;248": ("dark", "colorblind-friendly dark"),
    "38;2;122;162;247": ("tokyo night",),
    "38;5;111": ("dark", "colorblind-friendly dark", "tokyo night"),
    "94": ("terminal", "adaptive"),
}

AGY_UNIQUE_ANSI_SCHEMES: frozenset[str] = frozenset(
    {"solarized dark", "solarized light", "tokyo night"}
)

AGY_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "auto mode:",
    "default mode:",
    "accept edits:",
    "accept-edits:",
    "plan mode:",
    "ask anything",
    "type a message",
    "type your message",
    "send a message",
)

AGY_MAX_CYCLE_STEPS = 14

TEMP_ENLARGE_MIN_WIDTH = 64
TEMP_ENLARGE_MIN_HEIGHT = 22

# ---------------------------------------------------------------------------
# Codex theme definitions
# ---------------------------------------------------------------------------

# 32 bundled two-face themes + davinci (verified on codex-cli 0.175.0).
CODEX_BUILTIN_THEMES: tuple[str, ...] = (
    "1337",
    "ansi",
    "base16",
    "base16-256",
    "base16-eighties-dark",
    "base16-mocha-dark",
    "base16-ocean-dark",
    "base16-ocean-light",
    "catppuccin-frappe",
    "catppuccin-latte",
    "catppuccin-macchiato",
    "catppuccin-mocha",
    "coldark-cold",
    "coldark-dark",
    "dark-neon",
    "davinci",
    "dracula",
    "github",
    "gruvbox-dark",
    "gruvbox-light",
    "inspired-github",
    "monokai-extended",
    "monokai-extended-bright",
    "monokai-extended-light",
    "monokai-extended-origin",
    "nord",
    "one-half-dark",
    "one-half-light",
    "solarized-dark",
    "solarized-light",
    "sublime-snazzy",
    "two-dark",
    "zenburn",
)

CODEX_DEFAULT_LIGHT_THEME = "catppuccin-latte"
CODEX_DEFAULT_DARK_THEME = "catppuccin-mocha"

CODEX_NON_TUI_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "exec",
        "e",
        "review",
        "login",
        "logout",
        "mcp",
        "mcp-server",
        "app-server",
        "completion",
        "sandbox",
        "debug",
        "apply",
        "cloud",
        "features",
        "help",
        "--help",
        "-h",
        "--version",
        "-V",
    }
)

CODEX_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "ask codex to do anything",
    "improve documentation",
    "explain this codebase",
    "find and fix",
    "write tests",
    "summarize recent",
    "type your message",
)

CODEX_PICKER_MARKERS: tuple[str, ...] = (
    "Select Syntax Theme",
    "Type to filter themes",
    "enter select · esc back",
    "enter select",
)

CODEX_OVERLAY_FOOTER_MARKERS: tuple[str, ...] = (
    "enter select · esc back",
    "enter to confirm · esc to cancel",
    "press a number to choose",
    "esc to dismiss",
    "type to filter themes",
    "type to search shortcuts",
    "type to filter pets",
)

CODEX_BUSY_RUN_STATES: frozenset[str] = frozenset(
    {"working", "thinking", "waiting", "starting"}
)

CODEX_MAX_FILTER_STEPS = 16
CODEX_MIN_CACHE_PALETTE_COLORS = 3

# ---------------------------------------------------------------------------
# Shared regexes & constants
# ---------------------------------------------------------------------------

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
SGR_SEQ_RE = re.compile(r"\x1b\[([0-9;]*)m")
RGB_FG_RE = re.compile(r"38;2;(\d+;\d+;\d+)")
RGB_BG_RE = re.compile(r"48;2;(\d+);(\d+);(\d+)")
DIVIDER_PLAIN_RE = re.compile(r"^\s*─{10,}\s*$")
SEARCH_DIVIDER_PLAIN_RE = re.compile(r"^\s*─{5,}\s*$")
EXITED_CONFIG_FG_RE = re.compile(
    r"\x1b\[(?:[0-9;]*;)?(38;2;\d+;\d+;\d+|38;5;\d+|3[0-7]|9[0-7])(?:;[0-9;]*)*m"
    r"Exited /config(?:\s+command)?\b"
)
COLOR_SCHEME_LINE_RE = re.compile(r">\s*Color Scheme\s+(.+)$", re.MULTILINE)
BRAILLE_SPINNER_CHARS = frozenset("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣷⣯⣟⡿⢿⣻⣽⣾")
BUSY_PHRASES: tuple[str, ...] = (
    "esc to cancel",
    "esc to interrupt",
)
INTERPRETER_BASENAME_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|node|ruby|perl)$", re.IGNORECASE
)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class PaneInfo:
    agent: str
    location: str
    session: str
    window_index: str
    pane_index: str
    pane_id: str
    pane_tty: str
    current_command: str
    in_mode: bool
    width: int
    height: int
    title: str
    launch_args: str = ""
    launch_theme: str | None = None


@dataclass(frozen=True)
class ThemeDetection:
    candidates: tuple[str, ...]
    exact: str | None
    divider_sgr: str
    prompt_sgr: str

    @property
    def label(self) -> str:
        if self.exact:
            return self.exact
        if self.candidates:
            return " / ".join(self.candidates)
        return "unknown"


@dataclass(frozen=True)
class Readiness:
    state: str  # idle | busy | copy_mode | overlay_open | has_draft | no_prompt | self_pane
    detail: str = ""


@dataclass(frozen=True)
class ConfigSnapshot:
    path: Path
    raw_bytes: bytes | None
    theme: str | None
    stat_key: tuple[int, int] | None


@dataclass(frozen=True)
class WindowGeometry:
    window_id: str
    window_width: int
    window_height: int
    window_panes: int
    window_zoomed: bool
    window_layout: str
    window_size_option: str
    active_pane_id: str | None
    last_pane_id: str | None
    pane_width: int
    pane_height: int


class TmuxError(RuntimeError):
    """Raised when a tmux invocation fails."""


class TmuxClient:
    """Thin wrapper around tmux CLI for easy mocking and isolated-socket tests."""

    def __init__(
        self,
        *,
        tmux_bin: str = "tmux",
        socket_name: str | None = None,
        socket_path: str | None = None,
    ) -> None:
        self.tmux_bin = tmux_bin
        self.socket_name = socket_name
        self.socket_path = socket_path

    def _base_cmd(self) -> list[str]:
        cmd = [self.tmux_bin]
        if self.socket_name:
            cmd.extend(["-L", self.socket_name])
        elif self.socket_path:
            cmd.extend(["-S", self.socket_path])
        return cmd

    def run(self, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = self._base_cmd() + list(args)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
        except FileNotFoundError as exc:
            raise TmuxError(f"tmux executable not found: {self.tmux_bin}") from exc
        except subprocess.TimeoutExpired as exc:
            raise TmuxError(f"tmux command timed out: {' '.join(cmd)}") from exc
        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise TmuxError(f"tmux {' '.join(args)} failed ({proc.returncode}): {err}")
        return proc

    def list_panes(self, *, scope_args: Sequence[str]) -> list[str]:
        fmt = "\t".join(
            [
                "#{session_name}:#{window_index}.#{pane_index}",
                "#{session_name}",
                "#{window_index}",
                "#{pane_index}",
                "#{pane_id}",
                "#{pane_tty}",
                "#{pane_current_command}",
                "#{pane_in_mode}",
                "#{pane_width}",
                "#{pane_height}",
                "#{pane_title}",
            ]
        )
        proc = self.run(["list-panes", *scope_args, "-F", fmt])
        return [line for line in proc.stdout.splitlines() if line.strip()]

    def current_session(self, self_pane_id: str | None = None) -> str:
        args = ["display-message", "-p"]
        if self_pane_id:
            args.extend(["-t", self_pane_id])
        args.append("#{session_name}")
        return self.run(args).stdout.strip()

    def capture_pane(self, pane_id: str, *, ansi: bool = False) -> str:
        args = ["capture-pane", "-p"]
        if ansi:
            args.insert(1, "-e")
        args.extend(["-t", pane_id])
        return self.run(args).stdout

    def send_literal(self, pane_id: str, text: str) -> None:
        self.run(["send-keys", "-t", pane_id, "-l", text])

    def send_key(self, pane_id: str, key: str) -> None:
        self.run(["send-keys", "-t", pane_id, key])

    def list_viewed_window_ids(self) -> set[str]:
        proc = self.run(["list-clients", "-F", "#{window_id}"], check=False)
        if proc.returncode != 0:
            return set()
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    def get_window_geometry(self, pane_id: str) -> WindowGeometry:
        win_fmt = "\t".join(
            [
                "#{window_id}",
                "#{window_width}",
                "#{window_height}",
                "#{window_panes}",
                "#{window_zoomed_flag}",
                "#{window_layout}",
            ]
        )
        win_raw = self.run(["display-message", "-p", "-t", pane_id, win_fmt]).stdout.strip()
        parts = win_raw.split("\t", 5)
        if len(parts) < 6:
            raise TmuxError(f"unexpected window geometry output for {pane_id}: {win_raw!r}")
        win_id, w_str, h_str, panes_str, zoomed_str, layout = parts

        pane_fmt = "\t".join(
            ["#{pane_id}", "#{pane_active}", "#{pane_last}", "#{pane_width}", "#{pane_height}"]
        )
        pane_rows = self.run(["list-panes", "-t", win_id, "-F", pane_fmt]).stdout.splitlines()
        active_pane_id: str | None = None
        last_pane_id: str | None = None
        pane_w = 0
        pane_h = 0
        for row in pane_rows:
            cols = row.split("\t")
            if len(cols) < 5:
                continue
            pid, is_active, is_last, pw_str, ph_str = cols
            if is_active == "1":
                active_pane_id = pid
            if is_last == "1":
                last_pane_id = pid
            if pid == pane_id:
                pane_w = int(pw_str) if pw_str.isdigit() else 0
                pane_h = int(ph_str) if ph_str.isdigit() else 0

        ws_proc = self.run(
            ["show-window-options", "-t", win_id, "-v", "window-size"],
            check=False,
        )
        ws_opt = ws_proc.stdout.strip() if ws_proc.returncode == 0 else ""

        return WindowGeometry(
            window_id=win_id,
            window_width=int(w_str) if w_str.isdigit() else 0,
            window_height=int(h_str) if h_str.isdigit() else 0,
            window_panes=int(panes_str) if panes_str.isdigit() else 1,
            window_zoomed=(zoomed_str == "1"),
            window_layout=layout,
            window_size_option=ws_opt,
            active_pane_id=active_pane_id,
            last_pane_id=last_pane_id,
            pane_width=pane_w,
            pane_height=pane_h,
        )

    def get_pane_dimensions(self, pane_id: str) -> tuple[int, int]:
        raw = self.run(
            ["display-message", "-p", "-t", pane_id, "#{pane_width}\t#{pane_height}"]
        ).stdout.strip()
        parts = raw.split("\t")
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise TmuxError(f"unexpected pane dimensions for {pane_id}: {raw!r}")
        return int(parts[0]), int(parts[1])

    def resize_pane_zoom(self, pane_id: str) -> None:
        self.run(["resize-pane", "-Z", "-t", pane_id])

    def resize_pane(
        self, pane_id: str, *, width: int | None = None, height: int | None = None
    ) -> None:
        args = ["resize-pane", "-t", pane_id]
        if width is not None:
            args.extend(["-x", str(width)])
        if height is not None:
            args.extend(["-y", str(height)])
        if len(args) > 3:
            self.run(args)

    def resize_window(
        self, window_id: str, *, width: int | None = None, height: int | None = None
    ) -> None:
        args = ["resize-window", "-t", window_id]
        if width is not None:
            args.extend(["-x", str(width)])
        if height is not None:
            args.extend(["-y", str(height)])
        if len(args) > 3:
            self.run(args)

    def set_window_size_option(self, window_id: str, value: str | None) -> None:
        if value:
            self.run(["set-window-option", "-t", window_id, "window-size", value])
        else:
            self.run(["set-window-option", "-t", window_id, "-u", "window-size"], check=False)

    def select_layout(self, window_id: str, layout: str) -> None:
        self.run(["select-layout", "-t", window_id, layout])

    def select_pane(self, pane_id: str) -> None:
        self.run(["select-pane", "-t", pane_id])


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def extract_fg_color(ansi_line: str) -> str:
    """Return the first foreground color SGR token (38;2;..., 38;5;..., or 30-37/90-97)."""
    for seq in SGR_SEQ_RE.findall(ansi_line):
        if not seq:
            continue
        parts = seq.split(";")
        i = 0
        while i < len(parts):
            code = parts[i]
            if code in {"48", "58"} and i + 1 < len(parts):
                if parts[i + 1] == "2":
                    i += 5
                    continue
                if parts[i + 1] == "5":
                    i += 3
                    continue
            if code == "38" and i + 4 < len(parts) and parts[i + 1] == "2":
                return ";".join(parts[i : i + 5])
            if code == "38" and i + 2 < len(parts) and parts[i + 1] == "5":
                return ";".join(parts[i : i + 3])
            if code.isdigit():
                num = int(code)
                if (30 <= num <= 37) or (90 <= num <= 97):
                    return code
            i += 1
    return ""


def extract_monochrome_fg_color(ansi_line: str) -> str:
    """Return the foreground SGR token if the line uses exactly one foreground color.

    Returns empty string for unstyled lines and multi-color gradients (such as
    winter-2026 seasonal composer dividers).
    """
    colors: set[str] = set()
    for seq in SGR_SEQ_RE.findall(ansi_line):
        if not seq:
            continue
        parts = seq.split(";")
        i = 0
        while i < len(parts):
            code = parts[i]
            if code in {"48", "58"} and i + 1 < len(parts):
                if parts[i + 1] == "2":
                    i += 5
                    continue
                if parts[i + 1] == "5":
                    i += 3
                    continue
            if code == "38" and i + 4 < len(parts) and parts[i + 1] == "2":
                colors.add(";".join(parts[i : i + 5]))
                i += 5
                continue
            if code == "38" and i + 2 < len(parts) and parts[i + 1] == "5":
                colors.add(";".join(parts[i : i + 3]))
                i += 3
                continue
            if code.isdigit():
                num = int(code)
                if (30 <= num <= 37) or (90 <= num <= 97):
                    colors.add(code)
            i += 1
    if len(colors) == 1:
        return next(iter(colors))
    return ""


def _normalize_tty(tty: str) -> str:
    cleaned = tty.strip()
    if cleaned.startswith("/dev/"):
        return cleaned[5:]
    return cleaned


def _tilde_path(path: Path) -> str:
    home = str(Path.home())
    raw = str(path)
    if raw == home:
        return "~"
    if raw.startswith(home + os.sep):
        return "~" + raw[len(home) :]
    return raw


def _wait_until(
    fn: Callable[[], str],
    predicate: Callable[[str], bool],
    *,
    timeout: float,
    interval: float = 0.12,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    last = ""
    while True:
        last = fn()
        if predicate(last):
            return True, last
        if time.monotonic() >= deadline:
            return False, last
        sleep_fn(interval)


@contextmanager
def _temporary_enlarge_pane(
    tmux: TmuxClient,
    pane: PaneInfo,
    *,
    min_width: int = TEMP_ENLARGE_MIN_WIDTH,
    min_height: int = TEMP_ENLARGE_MIN_HEIGHT,
    timeout: float = 4.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Iterator[tuple[PaneInfo, str] | None]:
    """Temporarily give a clipped pane enough room to read its TUI picker, then restore.

    Strategy priority (least disruptive first):
    1. Background window (not displayed on any attached tmux client):
       - If the window itself is large enough and multi-pane: zoom only this pane
         (`background_zoom`) -> zero flash, zero focus steal, zero sibling SIGWINCH.
       - If the window itself is smaller than min_width x min_height: resize the
         background window (plus zoom if multi-pane) (`background_window_resize`),
         then restore exact size and `window-size` option.
    2. Foreground window (currently displayed by an attached client):
       - Prefer focus-preserving `resize-pane -x/-y` (`foreground_resize`) so keyboard
         focus never leaves the user's active pane, then restore `window_layout` byte-for-byte.
       - Only if boxed in by splits so `resize-pane` cannot grow the pane at all,
         fall back to brief `foreground_zoom` and restore exact zoom + active/last pane.
    """
    if not hasattr(tmux, "get_window_geometry"):
        yield None
        return

    try:
        geom = tmux.get_window_geometry(pane.pane_id)
        viewed_windows = tmux.list_viewed_window_ids()
    except TmuxError:
        yield None
        return

    is_background = geom.window_id not in viewed_windows
    orig_w = geom.pane_width or pane.width
    orig_h = geom.pane_height or pane.height
    need_w = orig_w < min_width
    need_h = orig_h < min_height
    if not need_w and not need_h:
        yield None
        return

    strategy: str | None = None
    zoomed_target = False
    unzoomed_orig = False
    resized_window = False
    resized_pane = False
    enlarged_result: tuple[PaneInfo, str] | None = None

    try:
        try:
            if is_background:
                win_too_small = (need_w and geom.window_width < min_width) or (
                    need_h and geom.window_height < min_height
                )
                if win_too_small:
                    if geom.window_zoomed and geom.active_pane_id:
                        tmux.resize_pane_zoom(geom.active_pane_id)
                        unzoomed_orig = True
                    target_win_w = (
                        max(geom.window_width, min_width) if need_w else geom.window_width
                    )
                    target_win_h = (
                        max(geom.window_height, min_height) if need_h else geom.window_height
                    )
                    tmux.resize_window(
                        geom.window_id, width=target_win_w, height=target_win_h
                    )
                    resized_window = True
                    if geom.window_panes > 1:
                        tmux.resize_pane_zoom(pane.pane_id)
                        zoomed_target = True
                    strategy = "background_window_resize"
                elif geom.window_panes > 1 and not (
                    geom.window_zoomed and geom.active_pane_id == pane.pane_id
                ):
                    if geom.window_zoomed and geom.active_pane_id:
                        tmux.resize_pane_zoom(geom.active_pane_id)
                        unzoomed_orig = True
                    tmux.resize_pane_zoom(pane.pane_id)
                    zoomed_target = True
                    strategy = "background_zoom"
            else:
                if geom.window_panes > 1 and not (
                    geom.window_zoomed and geom.active_pane_id == pane.pane_id
                ):
                    can_grow_w = need_w and geom.window_width > orig_w + 2
                    can_grow_h = need_h and geom.window_height > orig_h + 2
                    if can_grow_w or can_grow_h:
                        req_w = min(geom.window_width - 2, min_width) if can_grow_w else None
                        req_h = min(geom.window_height - 2, min_height) if can_grow_h else None
                        tmux.resize_pane(pane.pane_id, width=req_w, height=req_h)
                        resized_pane = True
                        cur_w, cur_h = tmux.get_pane_dimensions(pane.pane_id)
                        if cur_w > orig_w or cur_h > orig_h:
                            strategy = "foreground_resize"
                        elif geom.window_width > orig_w or geom.window_height > orig_h:
                            tmux.select_layout(geom.window_id, geom.window_layout)
                            resized_pane = False
                            cur_geom = tmux.get_window_geometry(pane.pane_id)
                            if cur_geom.window_zoomed and cur_geom.active_pane_id:
                                tmux.resize_pane_zoom(cur_geom.active_pane_id)
                                unzoomed_orig = True
                            tmux.resize_pane_zoom(pane.pane_id)
                            zoomed_target = True
                            strategy = "foreground_zoom"
                    elif geom.window_width > orig_w or geom.window_height > orig_h:
                        if geom.window_zoomed and geom.active_pane_id:
                            tmux.resize_pane_zoom(geom.active_pane_id)
                            unzoomed_orig = True
                        tmux.resize_pane_zoom(pane.pane_id)
                        zoomed_target = True
                        strategy = "foreground_zoom"

            if strategy is not None:
                def _dims_text() -> str:
                    w, h = tmux.get_pane_dimensions(pane.pane_id)
                    return f"{w}x{h}"

                _wait_until(
                    _dims_text,
                    lambda s: (
                        int(s.split("x")[0]) > orig_w or int(s.split("x")[1]) > orig_h
                    ),
                    timeout=min(1.5, timeout),
                    interval=0.05,
                    sleep_fn=sleep_fn,
                )
                new_w, new_h = tmux.get_pane_dimensions(pane.pane_id)
                if new_w > orig_w or new_h > orig_h:
                    sleep_fn(0.15)
                    enlarged_result = (
                        replace(pane, width=new_w, height=new_h),
                        strategy,
                    )
        except TmuxError:
            enlarged_result = None

        yield enlarged_result
    finally:
        if zoomed_target:
            try:
                cur_geom = tmux.get_window_geometry(pane.pane_id)
                if cur_geom.window_zoomed:
                    tmux.resize_pane_zoom(pane.pane_id)
            except TmuxError:
                pass
        if resized_window:
            try:
                tmux.resize_window(
                    geom.window_id,
                    width=geom.window_width,
                    height=geom.window_height,
                )
            except TmuxError:
                pass
            try:
                tmux.set_window_size_option(
                    geom.window_id, geom.window_size_option or None
                )
            except TmuxError:
                pass
        if (resized_window and geom.window_panes > 1) or resized_pane:
            try:
                tmux.select_layout(geom.window_id, geom.window_layout)
            except TmuxError:
                pass
        if zoomed_target or unzoomed_orig or resized_window:
            if geom.last_pane_id and geom.last_pane_id != geom.active_pane_id:
                try:
                    tmux.select_pane(geom.last_pane_id)
                except TmuxError:
                    pass
            if geom.active_pane_id:
                try:
                    tmux.select_pane(geom.active_pane_id)
                except TmuxError:
                    pass
        if geom.window_zoomed and geom.active_pane_id and (
            zoomed_target or unzoomed_orig or resized_window or resized_pane
        ):
            try:
                cur_geom = tmux.get_window_geometry(pane.pane_id)
                if not cur_geom.window_zoomed:
                    tmux.resize_pane_zoom(geom.active_pane_id)
            except TmuxError:
                pass


def resolve_appearance_mode(
    appearance: str,
    *,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    defaults_reader: Callable[[], str] | None = None,
) -> str:
    """Resolve light|dark|auto into canonical 'light' or 'dark'."""
    environ = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    mode = appearance.strip().lower()
    if mode not in {"light", "dark", "auto"}:
        raise ValueError(f"Unsupported appearance {appearance!r}; expected light, dark, or auto")

    if mode != "auto":
        return mode

    override = environ.get("AIPANE_APPEARANCE_OVERRIDE") or environ.get("AGY_APPEARANCE_OVERRIDE")
    if override is not None and override.strip():
        return "dark" if override.strip().lower() == "dark" else "light"

    if plat == "darwin":
        if defaults_reader is not None:
            detected = defaults_reader()
        else:
            try:
                proc = subprocess.run(
                    ["defaults", "read", "-g", "AppleInterfaceStyle"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                detected = proc.stdout.strip() if proc.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                detected = ""
        return "dark" if detected.strip().lower() == "dark" else "light"

    raise ValueError(
        "Cannot auto-detect OS appearance on this platform; "
        "pass --theme <name>, --appearance light|dark, or set AIPANE_APPEARANCE_OVERRIDE"
    )


def _restore_file_atomic(target_path: Path, orig_bytes: bytes, *, mode: int = 0o600) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(orig_bytes)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_config_snapshot(
    path: Path, theme_extractor: Callable[[bytes], str | None]
) -> ConfigSnapshot:
    if not path.is_file():
        return ConfigSnapshot(path=path, raw_bytes=None, theme=None, stat_key=None)
    st = path.stat()
    raw = path.read_bytes()
    return ConfigSnapshot(
        path=path,
        raw_bytes=raw,
        theme=theme_extractor(raw),
        stat_key=(st.st_ino, st.st_mtime_ns),
    )


def _extract_agy_settings_theme(raw: bytes) -> str | None:
    try:
        data = json.loads(raw.decode("utf-8"))
        val = data.get("colorScheme") if isinstance(data, dict) else None
        return str(val) if isinstance(val, str) else None
    except (UnicodeDecodeError, ValueError):
        return None


def _extract_codex_config_theme(raw: bytes) -> str | None:
    if tomllib is not None:
        try:
            data = tomllib.loads(raw.decode("utf-8"))
            tui = data.get("tui")
            if isinstance(tui, dict) and isinstance(tui.get("theme"), str):
                return tui["theme"]
            return None
        except (UnicodeDecodeError, ValueError):
            pass

    # Fallback parser for Python 3.9/3.10 or partially non-standard files.
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    in_tui = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_tui = stripped == "[tui]"
            continue
        if in_tui:
            match = re.match(r'^theme\s*=\s*(?:"([^"]+)"|\'([^\']+)\')', stripped)
            if match:
                return match.group(1) or match.group(2)
    return None


# ---------------------------------------------------------------------------
# Process & tmux pane discovery
# ---------------------------------------------------------------------------


def _is_agy_command_args(args: str) -> bool:
    parts = args.strip().split()
    if not parts:
        return False
    first_name = Path(parts[0]).name
    if first_name == "agy":
        return True
    if len(parts) >= 2 and INTERPRETER_BASENAME_RE.match(first_name):
        return Path(parts[1]).name == "agy"
    return False


def _is_codex_command_args(args: str) -> bool:
    parts = args.strip().split()
    if not parts:
        return False
    first_name = Path(parts[0]).name
    rest: list[str]
    if first_name == "codex":
        rest = parts[1:]
    elif len(parts) >= 2 and INTERPRETER_BASENAME_RE.match(first_name) and Path(parts[1]).name == "codex":
        rest = parts[2:]
    else:
        return False

    # Exclude non-interactive subcommands (codex exec / mcp / app-server / login ...).
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in {"--help", "-h", "--version", "-V"}:
            return False
        if tok in {"-c", "--config", "-m", "--model", "-C", "--cd", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval", "--disable", "--enable"}:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok not in CODEX_NON_TUI_SUBCOMMANDS
    return True


def _parse_agy_launch_scheme(args: str) -> str | None:
    match = re.search(r'"colorScheme"\s*:\s*"([^"]+)"', args)
    if not match:
        return None
    try:
        return normalize_agy_scheme(match.group(1))
    except ValueError:
        return match.group(1).strip()


def _parse_codex_launch_theme(args: str) -> str | None:
    match = re.search(r'(?:-c|--config)\s+["\']?tui\.theme=([^\s"\']+)["\']?', args)
    if not match:
        return None
    return match.group(1).strip().strip("\"'")


def collect_tty_agent_processes(
    agents: Sequence[str] = SUPPORTED_AGENTS,
    ps_output: str | None = None,
) -> dict[tuple[str, str], str]:
    """Map (agent, normalized_tty) -> full command args from `ps`."""
    if ps_output is None:
        try:
            proc = subprocess.run(
                ["ps", "-eo", "tty=,args="],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=True,
            )
            ps_output = proc.stdout
        except (OSError, subprocess.SubprocessError):
            return {}

    wanted = set(agents)
    mapping: dict[tuple[str, str], str] = {}
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        tty_raw, args = parts
        tty_norm = _normalize_tty(tty_raw)
        if "agy" in wanted and _is_agy_command_args(args):
            mapping[("agy", tty_norm)] = args
        if "codex" in wanted and _is_codex_command_args(args):
            mapping[("codex", tty_norm)] = args
    return mapping


def discover_agent_panes(
    tmux: TmuxClient,
    *,
    agents: Sequence[str] = SUPPORTED_AGENTS,
    sessions: Sequence[str] = (),
    windows: Sequence[str] = (),
    pane_ids: Sequence[str] = (),
    all_sessions: bool = False,
    self_pane_id: str | None = None,
    ps_output: str | None = None,
) -> tuple[str, list[PaneInfo]]:
    scope_desc_parts: list[str] = []
    raw_rows: list[str] = []

    if all_sessions:
        if sessions or windows or pane_ids:
            raise TmuxError("--all-sessions cannot be combined with --session, --window or --pane")
        scope_desc_parts.append("all-sessions")
        raw_rows.extend(tmux.list_panes(scope_args=["-a"]))
    else:
        if not (sessions or windows or pane_ids):
            curr_sess = tmux.current_session(self_pane_id)
            if not curr_sess:
                raise TmuxError("Cannot determine current tmux session; pass --session or --all-sessions")
            sessions = (curr_sess,)
        for sess in sessions:
            if not sess or ":" in sess:
                raise TmuxError("--session requires a session name, e.g. --session 0 (use --window for 0:1)")
            scope_desc_parts.append(f"session:{sess}")
            # Even with -s, list-panes resolves -t as a window. Anchor the exact session.
            raw_rows.extend(tmux.list_panes(scope_args=["-s", "-t", f"={sess}:"]))
        for win in windows:
            scope_desc_parts.append(f"window:{win}")
            raw_rows.extend(tmux.list_panes(scope_args=["-t", win]))
        if pane_ids:
            wanted_ids = set(pane_ids)
            scope_desc_parts.append("panes:" + ",".join(pane_ids))
            all_rows = tmux.list_panes(scope_args=["-a"])
            matched_ids: set[str] = set()
            for row in all_rows:
                cols = row.split("\t")
                if len(cols) >= 5 and cols[4] in wanted_ids:
                    raw_rows.append(row)
                    matched_ids.add(cols[4])
            missing = [pid for pid in pane_ids if pid not in matched_ids]
            if missing:
                raise TmuxError(f"Requested pane(s) not found: {', '.join(missing)}")

    wanted_agents = tuple(a for a in SUPPORTED_AGENTS if a in set(agents))
    tty_procs = collect_tty_agent_processes(wanted_agents, ps_output=ps_output)
    seen_panes: set[str] = set()
    panes: list[PaneInfo] = []

    for row in raw_rows:
        cols = row.split("\t", 10)
        if len(cols) < 11:
            continue
        loc, sess, win_idx, pane_idx, pid, tty, cmd, in_mode, w_str, h_str, title = cols
        if pid in seen_panes:
            continue
        tty_norm = _normalize_tty(tty)

        matched_agent: str | None = None
        launch_args = ""
        # Prefer direct pane_current_command match when unambiguous, else ps match on tty.
        if cmd in wanted_agents:
            matched_agent = cmd
            launch_args = tty_procs.get((cmd, tty_norm), "")
        else:
            for ag in wanted_agents:
                args_str = tty_procs.get((ag, tty_norm), "")
                if args_str:
                    matched_agent = ag
                    launch_args = args_str
                    break

        if matched_agent is None:
            continue

        seen_panes.add(pid)
        launch_theme = (
            _parse_agy_launch_scheme(launch_args)
            if matched_agent == "agy"
            else _parse_codex_launch_theme(launch_args)
        )
        panes.append(
            PaneInfo(
                agent=matched_agent,
                location=loc,
                session=sess,
                window_index=win_idx,
                pane_index=pane_idx,
                pane_id=pid,
                pane_tty=tty_norm,
                current_command=cmd,
                in_mode=(in_mode != "0"),
                width=int(w_str) if w_str.isdigit() else 0,
                height=int(h_str) if h_str.isdigit() else 0,
                title=title,
                launch_args=launch_args,
                launch_theme=launch_theme,
            )
        )

    return ", ".join(scope_desc_parts), panes


# ---------------------------------------------------------------------------
# AGY adapter
# ---------------------------------------------------------------------------


def normalize_agy_scheme(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw.strip().lower())
    if cleaned in AGY_SCHEME_SYNONYMS:
        return AGY_SCHEME_SYNONYMS[cleaned]
    valid = ", ".join(AGY_CANONICAL_SCHEMES)
    raise ValueError(f"Unsupported agy color scheme {raw!r}. Valid schemes: {valid}")


def resolve_agy_appearance(
    appearance: str,
    *,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    defaults_reader: Callable[[], str] | None = None,
) -> str:
    environ = os.environ if env is None else env
    mode = resolve_appearance_mode(
        appearance, env=environ, platform=platform, defaults_reader=defaults_reader
    )
    raw_scheme = (
        environ.get("AGY_DARK_SCHEME", "solarized dark")
        if mode == "dark"
        else environ.get("AGY_LIGHT_SCHEME", "solarized light")
    )
    return normalize_agy_scheme(raw_scheme)


def _find_agy_prompt_divider_indices(plain_lines: Sequence[str]) -> tuple[int, int] | None:
    """Find the (top_div, bottom_div) index pair enclosing the agy `>` prompt box."""
    div_idxs = [i for i, line in enumerate(plain_lines) if DIVIDER_PLAIN_RE.match(line)]
    if len(div_idxs) < 2:
        return None
    for k in range(len(div_idxs) - 1, 0, -1):
        top, bottom = div_idxs[k - 1], div_idxs[k]
        if bottom - top > 12:
            continue
        inner = [s.strip() for s in plain_lines[top + 1 : bottom] if s.strip()]
        if any(s.startswith(">") for s in inner):
            return top, bottom
    return None


def _find_agy_monochrome_divider_fg(
    ansi_lines: Sequence[str],
    plain_lines: Sequence[str],
    pair: tuple[int, int] | None,
) -> str:
    """Return a monochrome divider foreground color, skipping seasonal gradients.

    Priority:
    1. Prompt box top/bottom divider (when monochrome).
    2. `/config` Search input underline directly beneath `Search:`.
    3. Any other monochrome full-width divider below the prompt (e.g. Swarm bar).
    4. When no prompt box is visible, the bottom-most monochrome divider.
    """
    if pair is not None:
        top, bottom = pair
        div_fg = extract_monochrome_fg_color(ansi_lines[top]) or extract_monochrome_fg_color(
            ansi_lines[bottom]
        )
        if div_fg:
            return div_fg
        for idx in range(bottom + 1, len(plain_lines) - 1):
            if plain_lines[idx].lstrip().startswith("Search:") and SEARCH_DIVIDER_PLAIN_RE.match(
                plain_lines[idx + 1]
            ):
                sdiv_fg = extract_monochrome_fg_color(ansi_lines[idx + 1])
                if sdiv_fg:
                    return sdiv_fg
        for idx in range(len(plain_lines) - 1, bottom, -1):
            if DIVIDER_PLAIN_RE.match(plain_lines[idx]):
                other_fg = extract_monochrome_fg_color(ansi_lines[idx])
                if other_fg:
                    return other_fg
        return ""

    for idx in range(len(plain_lines) - 1, -1, -1):
        if DIVIDER_PLAIN_RE.match(plain_lines[idx]):
            div_fg = extract_monochrome_fg_color(ansi_lines[idx])
            if div_fg:
                return div_fg
    return ""


def _extract_agy_exited_config_fg(
    ansi_lines: Sequence[str],
    plain_lines: Sequence[str],
) -> str:
    """Return the foreground SGR token of the latest `⎿ Exited /config` status line."""
    for idx in range(len(plain_lines) - 1, -1, -1):
        if not plain_lines[idx].lstrip().startswith("⎿"):
            continue
        match = EXITED_CONFIG_FG_RE.search(ansi_lines[idx])
        if match:
            return match.group(1)
    return ""


def detect_agy_ansi_theme(captured_ansi: str) -> ThemeDetection:
    ansi_lines = captured_ansi.splitlines()
    plain_lines = [strip_ansi(line) for line in ansi_lines]
    pair = _find_agy_prompt_divider_indices(plain_lines)

    prompt_fg = ""
    if pair is not None:
        top, bottom = pair
        for idx in range(top + 1, bottom):
            if plain_lines[idx].lstrip().startswith(">"):
                prompt_fg = extract_fg_color(ansi_lines[idx])
                break

    div_fg = _find_agy_monochrome_divider_fg(ansi_lines, plain_lines, pair)

    candidates: tuple[str, ...] = ()
    exact: str | None = None
    if div_fg and prompt_fg and (div_fg, prompt_fg) in AGY_PALETTE_PAIR_MAP:
        candidates = AGY_PALETTE_PAIR_MAP[(div_fg, prompt_fg)]
        exact = candidates[0] if len(candidates) == 1 else None
    elif div_fg and div_fg in AGY_DIVIDER_ONLY_MAP:
        candidates = AGY_DIVIDER_ONLY_MAP[div_fg]
        exact = candidates[0] if len(candidates) == 1 else None
    else:
        exited_fg = _extract_agy_exited_config_fg(ansi_lines, plain_lines)
        if exited_fg and exited_fg in AGY_EXITED_CONFIG_FG_MAP:
            exited_cands = AGY_EXITED_CONFIG_FG_MAP[exited_fg]
            if prompt_fg and prompt_fg in AGY_PROMPT_ONLY_MAP:
                prompt_cands = set(AGY_PROMPT_ONLY_MAP[prompt_fg])
                intersect = tuple(s for s in exited_cands if s in prompt_cands)
                candidates = intersect
            else:
                candidates = exited_cands
            exact = candidates[0] if len(candidates) == 1 else None
        elif prompt_fg and prompt_fg in AGY_PROMPT_ONLY_MAP:
            # Prompt color alone only narrows the theme family; never mark exact.
            candidates = AGY_PROMPT_ONLY_MAP[prompt_fg]
            exact = None

    return ThemeDetection(
        candidates=candidates,
        exact=exact,
        divider_sgr=div_fg,
        prompt_sgr=prompt_fg,
    )


def _agy_below_prompt_lines(plain_text: str) -> list[str]:
    lines = plain_text.splitlines()
    pair = _find_agy_prompt_divider_indices(lines)
    if pair is not None:
        return lines[pair[1] + 1 :]
    return lines


def _is_agy_settings_overlay_open(plain_text: str) -> bool:
    region = _agy_below_prompt_lines(plain_text)
    if any(line.lstrip().startswith("Search:") for line in region):
        return True
    non_empty = [line.strip() for line in region if line.strip()]
    return bool(non_empty) and non_empty[0] == "Settings"


def _is_agy_placeholder_prompt(prompt_text: str) -> bool:
    stripped = prompt_text.strip()
    if stripped == ">":
        return True
    if not stripped.startswith(">"):
        return False
    body = stripped[1:].strip().lower()
    if not body:
        return True
    return any(body.startswith(prefix) for prefix in AGY_PLACEHOLDER_PREFIXES)


def classify_agy_readiness(
    pane: PaneInfo,
    plain_text: str,
    *,
    self_pane_id: str | None = None,
    include_self: bool = False,
) -> Readiness:
    if pane.in_mode:
        return Readiness("copy_mode", "pane is in tmux copy-mode")

    if _is_agy_settings_overlay_open(plain_text):
        return Readiness("overlay_open", "Settings overlay is already open")

    plain_lines = plain_text.splitlines()
    pair = _find_agy_prompt_divider_indices(plain_lines)
    if pair is None:
        return Readiness("no_prompt", "prompt box dividers not visible (modal or starting up)")

    top_div, bottom_div = pair

    if self_pane_id and pane.pane_id == self_pane_id and not include_self:
        return Readiness("self_pane", "current executing pane ($TMUX_PANE)")

    above_non_empty = [line.strip() for line in plain_lines[:top_div] if line.strip()][-4:]
    for line in above_non_empty:
        if line and line[0] in BRAILLE_SPINNER_CHARS:
            return Readiness("busy", f"active spinner above prompt: {line[:60]}")
        if line.startswith("○ Running ("):
            return Readiness("busy", f"running tool above prompt: {line[:60]}")

    below_text = "\n".join(plain_lines[bottom_div + 1 :]).lower()
    for phrase in BUSY_PHRASES:
        if phrase in below_text:
            return Readiness("busy", f"active turn indicator: {phrase}")

    prompt_lines = [line.strip() for line in plain_lines[top_div + 1 : bottom_div] if line.strip()]
    if not prompt_lines:
        return Readiness("no_prompt", "empty prompt region")
    if len(prompt_lines) > 1 or not _is_agy_placeholder_prompt(prompt_lines[0]):
        preview = " | ".join(prompt_lines)[:80]
        return Readiness("has_draft", f"unsent input in prompt: {preview}")

    return Readiness("idle", "")


def _clean_agy_config_value(raw_val: str) -> str:
    val = re.sub(r"\s*\(.*$", "", raw_val.strip())
    return re.sub(r"\s+", " ", val.strip().lower())


def parse_agy_color_scheme_value(plain_text: str) -> str | None:
    region = "\n".join(_agy_below_prompt_lines(plain_text))
    match = COLOR_SCHEME_LINE_RE.search(region)
    if not match:
        return None
    return _clean_agy_config_value(match.group(1))


def agy_config_value_matches_target(
    displayed_value: str | None,
    target_scheme: str,
    ansi_detection: ThemeDetection,
) -> bool:
    if not displayed_value:
        return (
            target_scheme in AGY_UNIQUE_ANSI_SCHEMES
            and ansi_detection.exact == target_scheme
        )
    if displayed_value == target_scheme:
        return True
    # Narrow panes may truncate or wrap the value either with an ellipsis
    # ("solarized ...") or hard-clipped at the pane edge without one
    # ("solarized dar", "colorblind-fr", "solarized").
    prefix = displayed_value.rstrip(".…").strip()
    if prefix and target_scheme.startswith(prefix):
        prefix_matches = [s for s in AGY_CANONICAL_SCHEMES if s.startswith(prefix)]
        if len(prefix_matches) == 1:
            if (
                target_scheme in AGY_UNIQUE_ANSI_SCHEMES
                and ansi_detection.candidates
                and ansi_detection.exact != target_scheme
            ):
                return False
            return True
        if ansi_detection.exact == target_scheme:
            return True
        if ansi_detection.candidates:
            narrowed = [s for s in prefix_matches if s in ansi_detection.candidates]
            if narrowed == [target_scheme]:
                return True
    return False


def _close_agy_settings_overlay(
    tmux: TmuxClient,
    pane_id: str,
    *,
    timeout: float,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    tmux.send_key(pane_id, "Escape")
    _wait_until(
        lambda: tmux.capture_pane(pane_id, ansi=False),
        lambda s: "Search: color" not in s,
        timeout=min(1.5, timeout),
        sleep_fn=sleep_fn,
    )
    sleep_fn(0.12)
    tmux.send_key(pane_id, "Escape")
    closed, cap = _wait_until(
        lambda: tmux.capture_pane(pane_id, ansi=False),
        lambda s: not _is_agy_settings_overlay_open(s),
        timeout=timeout,
        sleep_fn=sleep_fn,
    )
    if not closed:
        tmux.send_key(pane_id, "Escape")
        closed, cap = _wait_until(
            lambda: tmux.capture_pane(pane_id, ansi=False),
            lambda s: not _is_agy_settings_overlay_open(s),
            timeout=min(2.0, timeout),
            sleep_fn=sleep_fn,
        )
    return closed, cap


def _post_verify_agy_pane(
    tmux: TmuxClient,
    pane_id: str,
    target_scheme: str,
    *,
    closed_ok: bool,
    verified_open_det: ThemeDetection | None = None,
) -> tuple[bool, ThemeDetection, str]:
    cap_ansi = tmux.capture_pane(pane_id, ansi=True)
    cap_plain = strip_ansi(cap_ansi)
    det = detect_agy_ansi_theme(cap_ansi)

    if not closed_ok or _is_agy_settings_overlay_open(cap_plain):
        return False, det, "Settings overlay remained open"

    pair = _find_agy_prompt_divider_indices(cap_plain.splitlines())
    if pair is None:
        return False, det, "prompt dividers missing after closing Settings"
    top_div, bottom_div = pair
    prompt_lines = [l.strip() for l in cap_plain.splitlines()[top_div + 1 : bottom_div] if l.strip()]
    if not prompt_lines or len(prompt_lines) > 1 or not _is_agy_placeholder_prompt(prompt_lines[0]):
        return False, det, f"prompt not clean after switch: {prompt_lines}"

    if target_scheme in AGY_UNIQUE_ANSI_SCHEMES:
        if det.exact == target_scheme:
            return True, det, ""
        # Narrow short seasonal panes (e.g. 24x15) may push "Exited /config" off-screen
        # once a banner sits above the composer; accept only when live /config ANSI
        # already verified the exact scheme and post-close family does not contradict it.
        if (
            det.exact is None
            and verified_open_det is not None
            and verified_open_det.exact == target_scheme
            and (not det.candidates or target_scheme in det.candidates)
        ):
            return True, verified_open_det, ""
        return False, det, f"ANSI post-check mismatch: expected {target_scheme}, got {det.label}"
    else:
        if det.candidates and target_scheme not in det.candidates:
            return False, det, f"ANSI palette family mismatch: expected {target_scheme}, got {det.label}"

    return True, det, ""


def inspect_agy_pane(
    tmux: TmuxClient,
    pane: PaneInfo,
    *,
    target_theme: str | None = None,
    self_pane_id: str | None = None,
    include_self: bool = False,
) -> dict[str, object]:
    cap_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
    cap_plain = strip_ansi(cap_ansi)
    det = detect_agy_ansi_theme(cap_ansi)
    readiness = classify_agy_readiness(
        pane,
        cap_plain,
        self_pane_id=self_pane_id,
        include_self=include_self,
    )
    row: dict[str, object] = {
        "agent": "agy",
        "location": pane.location,
        "pane_id": pane.pane_id,
        "title": pane.title,
        "size": f"{pane.width}x{pane.height}",
        "launch_theme": pane.launch_theme,
        "terminal_bg": None,
        "before_theme": det.label,
        "after_theme": det.label,
        "readiness": readiness.state,
        "status": "checked",
        "reason": readiness.detail,
    }
    if target_theme:
        if target_theme in AGY_UNIQUE_ANSI_SCHEMES and det.exact == target_theme:
            row["would_action"] = "already_target"
        elif readiness.state != "idle":
            row["would_action"] = f"skip ({readiness.state})"
        else:
            row["would_action"] = f"switch -> {target_theme}"
    return row


def _should_retry_agy_transient(result: dict[str, object]) -> bool:
    if result.get("status") != "failed":
        return False
    reason = str(result.get("reason") or "")
    return (
        "Settings panel did not open after /config" in reason
        or "Color Scheme setting not visible after filtering 'color'" in reason
    )


def _should_temp_enlarge_agy(pane: PaneInfo, result: dict[str, object]) -> bool:
    status = result.get("status")
    reason = str(result.get("reason") or "")
    if status == "skipped" and reason.startswith("pane_too_short_ambiguous"):
        return True
    if status == "failed" and (
        pane.height < TEMP_ENLARGE_MIN_HEIGHT or pane.width < TEMP_ENLARGE_MIN_WIDTH
    ):
        return (
            "Color Scheme setting not visible after filtering 'color'" in reason
            or "Settings panel did not open after /config" in reason
            or "not reached within" in reason
        )
    return False


def _switch_agy_pane_once(
    tmux: TmuxClient,
    pane: PaneInfo,
    target_scheme: str,
    *,
    timeout: float = 4.0,
    step_delay: float = 0.22,
    self_pane_id: str | None = None,
    include_self: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    cap_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
    cap_plain = strip_ansi(cap_ansi)
    before_det = detect_agy_ansi_theme(cap_ansi)
    readiness = classify_agy_readiness(
        pane,
        cap_plain,
        self_pane_id=self_pane_id,
        include_self=include_self,
    )

    result: dict[str, object] = {
        "agent": "agy",
        "location": pane.location,
        "pane_id": pane.pane_id,
        "title": pane.title,
        "size": f"{pane.width}x{pane.height}",
        "launch_theme": pane.launch_theme,
        "terminal_bg": None,
        "before_theme": before_det.label,
        "after_theme": before_det.label,
        "readiness": readiness.state,
        "status": "",
        "reason": "",
    }

    if target_scheme in AGY_UNIQUE_ANSI_SCHEMES and before_det.exact == target_scheme:
        result["status"] = "already_target"
        result["after_theme"] = target_scheme
        return result

    if readiness.state != "idle":
        result["status"] = "skipped"
        result["reason"] = f"{readiness.state}: {readiness.detail}" if readiness.detail else readiness.state
        return result

    tmux.send_literal(pane.pane_id, "/config")
    _wait_until(
        lambda: tmux.capture_pane(pane.pane_id, ansi=False),
        lambda s: "/config" in s,
        timeout=min(2.0, timeout),
        sleep_fn=sleep_fn,
    )
    sleep_fn(0.12)
    tmux.send_key(pane.pane_id, "Enter")

    opened, open_plain = _wait_until(
        lambda: tmux.capture_pane(pane.pane_id, ansi=False),
        lambda s: _is_agy_settings_overlay_open(s),
        timeout=timeout,
        sleep_fn=sleep_fn,
    )
    if not opened:
        if "/config" in open_plain:
            tmux.send_key(pane.pane_id, "Escape")
            sleep_fn(0.1)
            tmux.send_key(pane.pane_id, "C-u")
        result["status"] = "failed"
        result["reason"] = "Settings panel did not open after /config"
        return result

    # Allow split-frame overlay render and Search input focus binding to settle
    # before sending the filter query (prevents dropped 'color' input races).
    if "Search:" not in open_plain:
        sleep_fn(min(0.15, step_delay))
        open_plain = tmux.capture_pane(pane.pane_id, ansi=False)
    else:
        sleep_fn(min(0.12, step_delay))

    is_short_clipped = "Search:" not in open_plain

    tmux.send_literal(pane.pane_id, "color")
    if not is_short_clipped:
        filtered, filter_plain = _wait_until(
            lambda: tmux.capture_pane(pane.pane_id, ansi=False),
            lambda s: "Search: color" in s and "Color Scheme" in s,
            timeout=timeout,
            sleep_fn=sleep_fn,
        )
        if not filtered:
            if "Search: color" in filter_plain and "Color Scheme" not in filter_plain:
                is_short_clipped = True
            else:
                _close_agy_settings_overlay(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
                result["status"] = "failed"
                result["reason"] = "Color Scheme setting not visible after filtering 'color'"
                return result
    else:
        sleep_fn(max(0.25, step_delay))

    if is_short_clipped and target_scheme not in AGY_UNIQUE_ANSI_SCHEMES:
        _close_agy_settings_overlay(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
        result["status"] = "skipped"
        result["reason"] = (
            f"pane_too_short_ambiguous: height={pane.height} clips Color Scheme text "
            f"and {target_scheme!r} shares ANSI colors with another scheme"
        )
        return result

    matched = False
    steps_taken = 0
    seen_states: list[tuple[str, tuple[str, ...]]] = []
    last_val: str | None = None
    last_det = before_det

    for step in range(AGY_MAX_CYCLE_STEPS + 1):
        cur_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
        cur_plain = strip_ansi(cur_ansi)
        last_det = detect_agy_ansi_theme(cur_ansi)
        last_val = parse_agy_color_scheme_value(cur_plain)

        if not is_short_clipped:
            if agy_config_value_matches_target(last_val, target_scheme, last_det):
                matched = True
                steps_taken = step
                break
            if last_val:
                state_key = (last_val, last_det.candidates)
                if state_key in seen_states[:-1]:
                    break
                if not seen_states or seen_states[-1] != state_key:
                    seen_states.append(state_key)
        else:
            if last_det.exact == target_scheme:
                matched = True
                steps_taken = step
                break

        if step == AGY_MAX_CYCLE_STEPS:
            break
        tmux.send_key(pane.pane_id, "Right")
        sleep_fn(step_delay)

    closed_ok, _ = _close_agy_settings_overlay(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)

    if not matched:
        result["status"] = "failed"
        result["after_theme"] = last_det.label
        result["reason"] = (
            f"target {target_scheme!r} not reached within {AGY_MAX_CYCLE_STEPS} steps "
            f"(last_val={last_val!r}, last_ansi={last_det.label})"
        )
        return result

    ok, post_det, err_detail = _post_verify_agy_pane(
        tmux,
        pane.pane_id,
        target_scheme,
        closed_ok=closed_ok,
        verified_open_det=last_det,
    )
    if not ok:
        result["status"] = "failed"
        result["after_theme"] = post_det.label
        result["reason"] = err_detail
        return result

    result["status"] = "already_target" if steps_taken == 0 else "switched"
    result["after_theme"] = target_scheme
    result["steps"] = steps_taken
    return result


def switch_agy_pane(
    tmux: TmuxClient,
    pane: PaneInfo,
    target_scheme: str,
    *,
    timeout: float = 4.0,
    step_delay: float = 0.22,
    self_pane_id: str | None = None,
    include_self: bool = False,
    allow_temp_resize: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    result = _switch_agy_pane_once(
        tmux,
        pane,
        target_scheme,
        timeout=timeout,
        step_delay=step_delay,
        self_pane_id=self_pane_id,
        include_self=include_self,
        sleep_fn=sleep_fn,
    )

    if _should_retry_agy_transient(result):
        sleep_fn(min(0.25, step_delay))
        retry_res = _switch_agy_pane_once(
            tmux,
            pane,
            target_scheme,
            timeout=timeout,
            step_delay=step_delay,
            self_pane_id=self_pane_id,
            include_self=include_self,
            sleep_fn=sleep_fn,
        )
        if retry_res.get("status") in {"switched", "already_target"}:
            retry_res["retried"] = True
            return retry_res
        if retry_res.get("status") != "skipped" or str(retry_res.get("reason", "")).startswith(
            "pane_too_short_"
        ):
            result = retry_res

    if allow_temp_resize and _should_temp_enlarge_agy(pane, result):
        with _temporary_enlarge_pane(
            tmux,
            pane,
            timeout=timeout,
            sleep_fn=sleep_fn,
        ) as enlarged:
            if enlarged is not None:
                enlarged_pane, strategy = enlarged
                _wait_until(
                    lambda: tmux.capture_pane(enlarged_pane.pane_id, ansi=False),
                    lambda s: classify_agy_readiness(
                        enlarged_pane,
                        s,
                        self_pane_id=self_pane_id,
                        include_self=include_self,
                    ).state
                    == "idle",
                    timeout=min(2.0, timeout),
                    interval=0.08,
                    sleep_fn=sleep_fn,
                )
                enlarged_res = _switch_agy_pane_once(
                    tmux,
                    enlarged_pane,
                    target_scheme,
                    timeout=timeout,
                    step_delay=step_delay,
                    self_pane_id=self_pane_id,
                    include_self=include_self,
                    sleep_fn=sleep_fn,
                )
                enlarged_res["size"] = f"{pane.width}x{pane.height}"
                enlarged_res["temp_enlarged"] = strategy
                return enlarged_res

    return result


# ---------------------------------------------------------------------------
# Codex adapter
# ---------------------------------------------------------------------------


def discover_codex_custom_themes(codex_home: Path) -> list[str]:
    """List custom theme names (*.tmTheme stems) under <codex_home>/themes."""
    themes_dir = codex_home / "themes"
    if not themes_dir.is_dir():
        return []
    names: list[str] = []
    seen_lower: set[str] = set()
    try:
        entries = sorted(themes_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for path in entries:
        if path.suffix == ".tmTheme" and path.is_file() and path.stem:
            key = path.stem.lower()
            if key not in seen_lower:
                seen_lower.add(key)
                names.append(path.stem)
    return names


def list_codex_available_themes(codex_home: Path) -> list[str]:
    names = list(CODEX_BUILTIN_THEMES)
    seen = {n.lower() for n in names}
    for custom in discover_codex_custom_themes(codex_home):
        if custom.lower() not in seen:
            seen.add(custom.lower())
            names.append(custom)
    names.sort(key=lambda s: (s.lower(), s))
    return names


def normalize_codex_theme(
    raw: str,
    *,
    codex_home: Path,
    allow_unlisted: bool = False,
) -> str:
    cleaned = raw.strip()
    if not cleaned or CONTROL_CHAR_RE.search(cleaned):
        raise ValueError(f"Invalid codex theme name: {raw!r}")

    available = list_codex_available_themes(codex_home)
    by_lower = {name.lower(): name for name in available}
    key = cleaned.lower()
    if key in by_lower:
        return by_lower[key]

    if allow_unlisted:
        return cleaned

    custom = discover_codex_custom_themes(codex_home)
    hint = f" (custom in {_tilde_path(codex_home / 'themes')}: {', '.join(custom)})" if custom else ""
    raise ValueError(
        f"Unsupported codex theme {raw!r}{hint}. "
        "Pass an installed built-in/custom theme name, or --allow-unlisted-codex-theme."
    )


def resolve_codex_appearance(
    appearance: str,
    *,
    codex_home: Path,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    defaults_reader: Callable[[], str] | None = None,
    allow_unlisted: bool = False,
) -> str:
    environ = os.environ if env is None else env
    mode = resolve_appearance_mode(
        appearance, env=environ, platform=platform, defaults_reader=defaults_reader
    )
    raw_theme = (
        environ.get("CODEX_DARK_THEME", CODEX_DEFAULT_DARK_THEME)
        if mode == "dark"
        else environ.get("CODEX_LIGHT_THEME", CODEX_DEFAULT_LIGHT_THEME)
    )
    return normalize_codex_theme(
        raw_theme, codex_home=codex_home, allow_unlisted=allow_unlisted
    )


def _find_codex_composer_line_index(plain_lines: Sequence[str]) -> int | None:
    """Locate the bottom-most Codex composer line starting with `›`."""
    # Ignore trailing blank terminal rows (common on freshly started or freshly
    # enlarged panes) and search the bottom 12 content lines.
    end = len(plain_lines) - 1
    while end >= 0 and not plain_lines[end].strip():
        end -= 1
    if end < 0:
        return None
    start = max(0, end - 11)
    for idx in range(end, start - 1, -1):
        stripped = plain_lines[idx].lstrip()
        if stripped.startswith("›"):
            return idx
    return None


def _codex_theme_command_echoed(plain_text: str) -> bool:
    lines = plain_text.splitlines()
    idx = _find_codex_composer_line_index(lines)
    return idx is not None and lines[idx].lstrip()[1:].strip() == "/theme"


def _has_codex_normal_footer(plain_lines: Sequence[str]) -> bool:
    non_empty = [line.strip().lower() for line in plain_lines if line.strip()]
    tail = "\n".join(non_empty[-3:])
    return (
        "for agents" in tail
        or "for shortcuts" in tail
        or "ctrl+c quit" in tail
        or "f2 to view" in tail
    )


def _is_codex_picker_open(plain_text: str) -> bool:
    raw_lines = plain_text.splitlines()
    lines = [line.strip() for line in raw_lines if line.strip()]
    if not lines or _has_codex_normal_footer(lines[-1:]):
        return False
    bottom_tail = "\n".join(lines[-4:]).lower()
    if (
        "enter select" in bottom_tail
        or "esc back" in bottom_tail
        or "type to filter themes" in bottom_tail
    ):
        return True
    # If the normal composer footer is visible at the bottom, anything above it is scrollback.
    if _has_codex_normal_footer(raw_lines):
        return False
    tail_region = "\n".join(lines[-14:])
    if any(marker in tail_region for marker in CODEX_PICKER_MARKERS):
        return True
    # Short-pane fallback: side-by-side or stacked diff preview + selected theme entry.
    if ("fn greet(" in tail_region or "fn summarize(" in tail_region) and any(
        line.startswith("›") for line in lines[-8:]
    ):
        return True
    return False


def _is_codex_other_overlay_open(plain_text: str) -> bool:
    non_empty = [line.strip().lower() for line in plain_text.splitlines() if line.strip()]
    if _has_codex_normal_footer(non_empty[-1:]):
        return False
    bottom_tail = "\n".join(non_empty[-4:])
    return any(marker in bottom_tail for marker in CODEX_OVERLAY_FOOTER_MARKERS)


def _is_codex_composer_placeholder(ansi_line: str, plain_line: str) -> bool:
    stripped_plain = plain_line.lstrip()
    if not stripped_plain.startswith("›"):
        return False
    body_plain = stripped_plain[1:].strip()
    if not body_plain:
        return True
    body_lower = body_plain.lower().rstrip(".…")
    for prefix in CODEX_PLACEHOLDER_PREFIXES:
        if prefix.startswith(body_lower) or body_lower.startswith(prefix):
            return True

    # Codex renders any placeholder text (including custom/whimsy prompts) with SGR dim (2).
    # Verify whether ALL non-whitespace text after `›` is rendered in dim style.
    pos = ansi_line.find("›")
    if pos < 0:
        return False
    after = ansi_line[pos + 1 :]
    dim_active = False
    saw_text = False
    idx = 0
    while idx < len(after):
        if after[idx] == "\x1b" and idx + 1 < len(after) and after[idx + 1] == "[":
            end = after.find("m", idx + 2)
            if end < 0:
                break
            codes = [c for c in after[idx + 2 : end].split(";") if c]
            if not codes:
                dim_active = False
            c_idx = 0
            while c_idx < len(codes):
                code = codes[c_idx]
                if code in {"38", "48", "58"} and c_idx + 1 < len(codes):
                    if codes[c_idx + 1] == "2":
                        c_idx += 5
                        continue
                    if codes[c_idx + 1] == "5":
                        c_idx += 3
                        continue
                if code == "0":
                    dim_active = False
                elif code == "2":
                    dim_active = True
                elif code == "22":
                    dim_active = False
                c_idx += 1
            idx = end + 1
            continue
        ch = after[idx]
        if not ch.isspace():
            saw_text = True
            if not dim_active:
                return False
        idx += 1
    return saw_text


def _codex_status_lines(ansi_lines: Sequence[str], plain_lines: Sequence[str]) -> list[str]:
    """Return ANSI lines corresponding to the Codex status line below the composer."""
    prompt_idx = _find_codex_composer_line_index(plain_lines)
    start = prompt_idx + 1 if prompt_idx is not None else max(0, len(ansi_lines) - 8)
    result: list[str] = []
    for idx in range(start, len(ansi_lines)):
        p = plain_lines[idx].strip()
        if not p:
            continue
        if DIVIDER_PLAIN_RE.match(plain_lines[idx]):
            continue
        low = p.lower()
        # Stop at footer shortcut hint line.
        if (
            "for agents" in low
            or "for shortcuts" in low
            or "ctrl+c quit" in low
            or "f2 to view" in low
        ):
            continue
        result.append(ansi_lines[idx])
    return result


def detect_codex_terminal_bg(captured_ansi: str) -> str:
    """Detect whether a running Codex process probed a light/dark bg or stayed unprobed."""
    ansi_lines = captured_ansi.splitlines()
    plain_lines = [strip_ansi(line) for line in ansi_lines]
    prompt_idx = _find_codex_composer_line_index(plain_lines)
    if prompt_idx is None:
        return "unknown"

    # Inspect composer line and the padding line directly above it for shaded RGB background.
    check_indices = [i for i in (prompt_idx - 1, prompt_idx) if 0 <= i < len(ansi_lines)]
    for idx in check_indices:
        match = RGB_BG_RE.search(ansi_lines[idx])
        if match:
            r, g, b = int(match.group(1)), int(match.group(2)), int(match.group(3))
            luma = 0.299 * r + 0.587 * g + 0.114 * b
            return "light" if luma >= 128.0 else "dark"

    # Hairline dividers around composer indicate default_bg() was None at process startup.
    above_div = prompt_idx > 0 and bool(DIVIDER_PLAIN_RE.match(plain_lines[prompt_idx - 1]))
    below_div = prompt_idx + 1 < len(plain_lines) and bool(
        DIVIDER_PLAIN_RE.match(plain_lines[prompt_idx + 1])
    )
    if above_div or below_div:
        return "unprobed"
    return "unknown"


def extract_codex_status_palette(captured_ansi: str) -> tuple[str, ...]:
    """Extract sorted unique RGB foreground colors from the Codex status line."""
    ansi_lines = captured_ansi.splitlines()
    plain_lines = [strip_ansi(line) for line in ansi_lines]
    status_ansi = _codex_status_lines(ansi_lines, plain_lines)
    colors = sorted(set(RGB_FG_RE.findall("\n".join(status_ansi))))
    return tuple(colors)


def format_palette_fingerprint(palette: Sequence[str]) -> str:
    if not palette:
        return ""
    digest = hashlib.sha256(",".join(palette).encode("ascii")).hexdigest()
    return digest[:6]


def classify_codex_readiness(
    pane: PaneInfo,
    captured_ansi: str,
    *,
    self_pane_id: str | None = None,
    include_self: bool = False,
) -> Readiness:
    if pane.in_mode:
        return Readiness("copy_mode", "pane is in tmux copy-mode")

    ansi_lines = captured_ansi.splitlines()
    plain_lines = [strip_ansi(line) for line in ansi_lines]
    plain_text = "\n".join(plain_lines)

    if _is_codex_picker_open(plain_text) or _is_codex_other_overlay_open(plain_text):
        return Readiness("overlay_open", "Codex picker or modal overlay is already open")

    prompt_idx = _find_codex_composer_line_index(plain_lines)
    if prompt_idx is None:
        return Readiness("no_prompt", "Codex composer prompt (›) not visible")

    if self_pane_id and pane.pane_id == self_pane_id and not include_self:
        return Readiness("self_pane", "current executing pane ($TMUX_PANE)")

    # Check pane title activity markers (Codex sets spinner / Action Required in title).
    title_stripped = pane.title.strip()
    if title_stripped and title_stripped[0] in BRAILLE_SPINNER_CHARS:
        return Readiness("busy", f"active spinner in pane title: {title_stripped[:60]}")
    if "action required" in title_stripped.lower():
        return Readiness("busy", f"approval pending in pane title: {title_stripped[:60]}")

    # Inspect up to 4 non-empty lines directly above the composer (skipping top hairline).
    above_end = prompt_idx
    if above_end > 0 and DIVIDER_PLAIN_RE.match(plain_lines[above_end - 1]):
        above_end -= 1
    above_non_empty = [line.strip() for line in plain_lines[:above_end] if line.strip()][-4:]
    for line in above_non_empty:
        low = line.lower()
        if any(ch in line for ch in BRAILLE_SPINNER_CHARS):
            return Readiness("busy", f"active spinner above composer: {line[:60]}")
        if any(phrase in low for phrase in BUSY_PHRASES):
            return Readiness("busy", f"active turn indicator: {line[:60]}")
        if "waiting for approval" in low or "would you like to run" in low:
            return Readiness("busy", f"approval prompt visible: {line[:60]}")

    # Inspect status-line segments for Codex run-state tokens (Working / Thinking / Waiting / Starting).
    status_ansi = _codex_status_lines(ansi_lines, plain_lines)
    status_plain = " · ".join(strip_ansi(line).strip() for line in status_ansi)
    for seg in status_plain.split("·"):
        token = seg.strip().lower()
        if token in CODEX_BUSY_RUN_STATES:
            return Readiness("busy", f"Codex status run-state is {seg.strip()}")

    # Check composer line itself for unsent user draft text.
    if not _is_codex_composer_placeholder(ansi_lines[prompt_idx], plain_lines[prompt_idx]):
        preview = plain_lines[prompt_idx].strip()[:80]
        return Readiness("has_draft", f"unsent input in composer: {preview}")

    # Check for multi-line draft lines inside composer box before bottom hairline divider.
    if prompt_idx + 1 < len(plain_lines):
        for idx in range(prompt_idx + 1, min(len(plain_lines), prompt_idx + 6)):
            if DIVIDER_PLAIN_RE.match(plain_lines[idx]):
                if idx > prompt_idx + 1:
                    inner = [l.strip() for l in plain_lines[prompt_idx + 1 : idx] if l.strip()]
                    if inner:
                        return Readiness("has_draft", f"multiline draft in composer: {inner[0][:60]}")
                break

    return Readiness("idle", "")


def _codex_picker_lines(plain_text: str) -> list[str]:
    """Scope both selection and search results to the latest theme panel.

    Codex leaves conversation text above the panel. User messages use the
    same cursor as selected rows, and the panel shrinks after filtering.
    """
    if not _is_codex_picker_open(plain_text):
        return []
    lines = [line.strip() for line in plain_text.splitlines() if line.strip()]
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].startswith(("Select Syntax Theme", "Type to filter themes")):
            return lines[idx:]
        if lines[idx].startswith("Select ") or (
            idx < len(lines) - 1 and "enter select" in lines[idx].lower()
        ):
            # Never cross another menu or a previous popup's footer.
            break
    return []


def parse_codex_picker_selected(plain_text: str) -> tuple[str | None, bool, bool]:
    """Return (theme_name, is_current, is_truncated) for one unambiguous row."""
    selected = [line[1:].strip() for line in _codex_picker_lines(plain_text) if line.startswith("›")]
    if len(selected) != 1:
        return None, False, False
    # Separate the right-hand code preview in wide panes.
    left_col = re.split(r"\s{2,}", selected[0], maxsplit=1)[0]
    if not left_col or left_col.startswith("/theme") or left_col.lower().startswith("ask codex"):
        return None, False, False
    is_current = "(current)" in left_col
    truncated = left_col.endswith(("…", "..."))
    cleaned = re.sub(r"\s*\((?:custom|current)\)", "", left_col)
    if truncated:
        # A narrow pane can truncate the tag itself, e.g. "kanagawa (cur…".
        cleaned = re.sub(r"\s*\([a-zA-Z]*(?:\.{1,3}|…)?\s*$", "", cleaned)
    cleaned = cleaned.rstrip(".…").strip()
    return (cleaned, is_current, truncated) if cleaned else (None, False, False)


def codex_picker_row_matches(
    parsed_name: str | None,
    target_theme: str,
    *,
    truncated: bool,
    available_themes: Sequence[str],
    pane_width: int = 80,
) -> bool:
    if not parsed_name:
        return False
    p_low = parsed_name.lower()
    t_low = target_theme.lower()
    if p_low == t_low:
        return True

    # Narrow panes (e.g., 20 cols) may clip the row with or without an ellipsis.
    if (truncated or pane_width <= len(target_theme) + 6) and t_low.startswith(p_low):
        # Under active filter `target_theme`, only entries containing `target_theme` are listed.
        filtered_candidates = [name for name in available_themes if t_low in name.lower()]
        matching = [name for name in filtered_candidates if name.lower().startswith(p_low)]
        if len(matching) == 1 and matching[0].lower() == t_low:
            return True
    return False


def _close_codex_picker(
    tmux: TmuxClient,
    pane_id: str,
    *,
    timeout: float,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    tmux.send_key(pane_id, "Escape")
    closed, cap = _wait_until(
        lambda: tmux.capture_pane(pane_id, ansi=False),
        lambda s: not _is_codex_picker_open(s),
        timeout=min(2.0, timeout),
        sleep_fn=sleep_fn,
    )
    if not closed:
        tmux.send_key(pane_id, "Escape")
        closed, cap = _wait_until(
            lambda: tmux.capture_pane(pane_id, ansi=False),
            lambda s: not _is_codex_picker_open(s),
            timeout=min(2.0, timeout),
            sleep_fn=sleep_fn,
        )
    return closed, cap


def inspect_codex_pane(
    tmux: TmuxClient,
    pane: PaneInfo,
    *,
    target_theme: str | None = None,
    config_theme: str | None = None,
    self_pane_id: str | None = None,
    include_self: bool = False,
) -> dict[str, object]:
    cap_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
    bg_mode = detect_codex_terminal_bg(cap_ansi)
    palette = extract_codex_status_palette(cap_ansi)
    fp = format_palette_fingerprint(palette)
    readiness = classify_codex_readiness(
        pane,
        cap_ansi,
        self_pane_id=self_pane_id,
        include_self=include_self,
    )
    theme_label = f"unverified (palette #{fp})" if fp else "unverified"
    row: dict[str, object] = {
        "agent": "codex",
        "location": pane.location,
        "pane_id": pane.pane_id,
        "title": pane.title,
        "size": f"{pane.width}x{pane.height}",
        "launch_theme": pane.launch_theme,
        "config_theme": config_theme,
        "terminal_bg": bg_mode,
        "palette_fingerprint": fp or None,
        "before_theme": theme_label,
        "after_theme": theme_label,
        "readiness": readiness.state,
        "status": "checked",
        "reason": readiness.detail,
    }
    if target_theme:
        if readiness.state != "idle":
            row["would_action"] = f"skip ({readiness.state})"
        else:
            row["would_action"] = f"inspect /theme -> {target_theme}"
    return row


def _should_retry_codex_transient(result: dict[str, object]) -> bool:
    if result.get("status") != "failed":
        return False
    reason = str(result.get("reason") or "")
    return (
        "composer did not echo /theme" in reason
        or "Codex /theme picker did not open" in reason
        or "Codex /theme filter did not echo" in reason
    )


def _should_temp_enlarge_codex(pane: PaneInfo, result: dict[str, object]) -> bool:
    status = result.get("status")
    reason = str(result.get("reason") or "")
    if status == "skipped" and reason.startswith("pane_too_short_unverifiable"):
        return True
    if status == "failed" and (
        pane.height < TEMP_ENLARGE_MIN_HEIGHT or pane.width < TEMP_ENLARGE_MIN_WIDTH
    ):
        if "theme_not_found" in reason:
            return False
        return (
            "Codex /theme picker did not open" in reason
            or "Codex /theme filter did not echo" in reason
            or "not selectable in filtered picker" in reason
        )
    return False


def _switch_codex_pane_once(
    tmux: TmuxClient,
    pane: PaneInfo,
    target_theme: str,
    *,
    available_themes: Sequence[str],
    palette_cache: dict[tuple[str, tuple[str, ...]], str],
    timeout: float = 4.0,
    step_delay: float = 0.22,
    self_pane_id: str | None = None,
    include_self: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    cap_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
    bg_mode = detect_codex_terminal_bg(cap_ansi)
    before_palette = extract_codex_status_palette(cap_ansi)
    before_fp = format_palette_fingerprint(before_palette)
    before_label = f"unverified (palette #{before_fp})" if before_fp else "unverified"
    readiness = classify_codex_readiness(
        pane,
        cap_ansi,
        self_pane_id=self_pane_id,
        include_self=include_self,
    )

    result: dict[str, object] = {
        "agent": "codex",
        "location": pane.location,
        "pane_id": pane.pane_id,
        "title": pane.title,
        "size": f"{pane.width}x{pane.height}",
        "launch_theme": pane.launch_theme,
        "terminal_bg": bg_mode,
        "before_theme": before_label,
        "after_theme": before_label,
        "readiness": readiness.state,
        "status": "",
        "reason": "",
    }

    # Intra-run fast path: if an earlier pane in this run confirmed that this exact
    # (bg_mode, >=3-color status palette) belongs to target_theme, skip sending keys.
    cache_key = (bg_mode, before_palette)
    if (
        len(before_palette) >= CODEX_MIN_CACHE_PALETTE_COLORS
        and palette_cache.get(cache_key) == target_theme
    ):
        result["before_theme"] = target_theme
        result["after_theme"] = target_theme
        result["status"] = "already_target"
        return result

    if readiness.state != "idle":
        result["status"] = "skipped"
        result["reason"] = f"{readiness.state}: {readiness.detail}" if readiness.detail else readiness.state
        return result

    # 1. Open /theme picker
    tmux.send_literal(pane.pane_id, "/theme")
    echoed, _ = _wait_until(
        lambda: tmux.capture_pane(pane.pane_id, ansi=False),
        _codex_theme_command_echoed,
        timeout=min(2.0, timeout),
        sleep_fn=sleep_fn,
    )
    if not echoed:
        result["status"] = "failed"
        result["reason"] = "composer did not echo /theme"
        return result

    sleep_fn(0.12)
    tmux.send_key(pane.pane_id, "Enter")

    opened, open_plain = _wait_until(
        lambda: tmux.capture_pane(pane.pane_id, ansi=False),
        lambda s: _is_codex_picker_open(s),
        timeout=timeout,
        sleep_fn=sleep_fn,
    )
    if not opened:
        if _codex_theme_command_echoed(open_plain):
            tmux.send_key(pane.pane_id, "Escape")
            sleep_fn(0.1)
            tmux.send_key(pane.pane_id, "C-u")
        result["status"] = "failed"
        result["reason"] = "Codex /theme picker did not open"
        return result

    if not _codex_picker_lines(open_plain):
        _close_codex_picker(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
        result["status"] = "failed"
        result["reason"] = "Codex /theme picker did not open with a recognizable title or filter"
        return result

    # 2. Read authoritative current in-memory theme from preselected `(current)` row.
    pre_name, pre_is_cur, pre_trunc = parse_codex_picker_selected(open_plain)
    if pre_name:
        result["before_theme"] = pre_name

    if pre_is_cur and codex_picker_row_matches(
        pre_name,
        target_theme,
        truncated=pre_trunc,
        available_themes=available_themes,
        pane_width=pane.width,
    ):
        closed_ok, _ = _close_codex_picker(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
        post_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
        post_ready = classify_codex_readiness(
            pane, post_ansi, self_pane_id=self_pane_id, include_self=include_self
        )
        if not closed_ok or post_ready.state != "idle":
            result["status"] = "failed"
            result["reason"] = f"failed to cleanly cancel /theme picker (readiness={post_ready.state})"
            return result
        if len(before_palette) >= CODEX_MIN_CACHE_PALETTE_COLORS:
            palette_cache[cache_key] = target_theme
        result["before_theme"] = target_theme
        result["after_theme"] = target_theme
        result["status"] = "already_target"
        return result

    # 3. Filter picker by exact target_theme name.
    tmux.send_literal(pane.pane_id, target_theme)
    filter_probe = target_theme.lower()[: max(4, min(len(target_theme), pane.width - 6))]

    def filter_visible(plain_text: str) -> bool:
        lines = _codex_picker_lines(plain_text)
        # A theme name in the unfiltered list is not evidence that typing worked.
        if not lines or lines[0].startswith("Type to filter themes"):
            return False
        return any(
            line.lower().startswith((filter_probe, "no matches"))
            for line in lines
        )

    filtered, filter_plain = _wait_until(
        lambda: tmux.capture_pane(pane.pane_id, ansi=False),
        filter_visible,
        timeout=timeout,
        sleep_fn=sleep_fn,
    )
    if not filtered:
        if _is_codex_picker_open(filter_plain):
            _close_codex_picker(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
        result["status"] = "failed"
        result["reason"] = "Codex /theme filter did not echo the target"
        return result
    sleep_fn(0.12)

    # 4. Verify selected entry matches target_theme (stepping Down for substring collisions
    #    such as `github` vs `inspired-github` or `base16` vs `base16-256`).
    matched = False
    seen_rows: list[str] = []
    saw_no_matches = False
    saw_clipped_empty = False

    for step in range(CODEX_MAX_FILTER_STEPS + 1):
        cur_plain = tmux.capture_pane(pane.pane_id, ansi=False)
        rows = _codex_picker_lines(cur_plain)
        if not rows:
            result["status"] = "failed"
            result["reason"] = "Codex /theme picker disappeared before confirmation"
            return result
        if any(
            re.match(r"^no matches(?:\s{2,}|$)", line, re.I)
            for line in rows
        ):
            saw_no_matches = True
            break
        sel_name, _, sel_trunc = parse_codex_picker_selected(cur_plain)
        if sel_name is None:
            saw_clipped_empty = not any(line.startswith("›") for line in rows)
            break
        if codex_picker_row_matches(
            sel_name,
            target_theme,
            truncated=sel_trunc,
            available_themes=available_themes,
            pane_width=pane.width,
        ):
            matched = True
            break
        row_key = sel_name.lower()
        if row_key in seen_rows:
            break
        seen_rows.append(row_key)
        if step == CODEX_MAX_FILTER_STEPS:
            break
        tmux.send_key(pane.pane_id, "Down")
        sleep_fn(step_delay)

    if not matched:
        _close_codex_picker(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
        if saw_no_matches:
            result["status"] = "failed"
            result["reason"] = f"theme_not_found: {target_theme!r} had no matches in /theme picker"
        elif saw_clipped_empty:
            result["status"] = "skipped"
            result["reason"] = (
                f"pane_too_short_unverifiable: height={pane.height} clipped /theme list rows"
            )
        else:
            result["status"] = "failed"
            result["reason"] = f"target {target_theme!r} not selectable in filtered picker"
        return result

    # 5. Confirm selection with Enter and run 3-point post-verification.
    tmux.send_key(pane.pane_id, "Enter")

    def _is_post_clean(ansi_cap: str) -> bool:
        plain_cap = strip_ansi(ansi_cap)
        if _is_codex_picker_open(plain_cap):
            return False
        ready = classify_codex_readiness(
            pane, ansi_cap, self_pane_id=self_pane_id, include_self=include_self
        )
        return ready.state == "idle"

    clean_ok, post_ansi = _wait_until(
        lambda: tmux.capture_pane(pane.pane_id, ansi=True),
        _is_post_clean,
        timeout=timeout,
        interval=0.15,
        sleep_fn=sleep_fn,
    )
    post_plain = strip_ansi(post_ansi)
    if not clean_ok:
        post_ready = classify_codex_readiness(
            pane, post_ansi, self_pane_id=self_pane_id, include_self=include_self
        )
        result["status"] = "failed"
        result["reason"] = (
            "picker remained open after Enter"
            if _is_codex_picker_open(post_plain)
            else f"composer not idle after switch ({post_ready.state}: {post_ready.detail})"
        )
        return result

    after_palette = extract_codex_status_palette(post_ansi)
    after_bg = detect_codex_terminal_bg(post_ansi)
    if len(after_palette) >= CODEX_MIN_CACHE_PALETTE_COLORS:
        palette_cache[(after_bg, after_palette)] = target_theme

    result["after_theme"] = target_theme
    result["terminal_bg"] = after_bg
    result["status"] = "switched"
    if before_palette and after_palette:
        result["ansi_changed"] = after_palette != before_palette
    return result


def switch_codex_pane(
    tmux: TmuxClient,
    pane: PaneInfo,
    target_theme: str,
    *,
    available_themes: Sequence[str],
    palette_cache: dict[tuple[str, tuple[str, ...]], str],
    timeout: float = 4.0,
    step_delay: float = 0.22,
    self_pane_id: str | None = None,
    include_self: bool = False,
    allow_temp_resize: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    result = _switch_codex_pane_once(
        tmux,
        pane,
        target_theme,
        available_themes=available_themes,
        palette_cache=palette_cache,
        timeout=timeout,
        step_delay=step_delay,
        self_pane_id=self_pane_id,
        include_self=include_self,
        sleep_fn=sleep_fn,
    )

    if _should_retry_codex_transient(result):
        sleep_fn(min(0.25, step_delay))
        retry_res = _switch_codex_pane_once(
            tmux,
            pane,
            target_theme,
            available_themes=available_themes,
            palette_cache=palette_cache,
            timeout=timeout,
            step_delay=step_delay,
            self_pane_id=self_pane_id,
            include_self=include_self,
            sleep_fn=sleep_fn,
        )
        if retry_res.get("status") in {"switched", "already_target"}:
            retry_res["retried"] = True
            return retry_res
        if retry_res.get("status") != "skipped" or str(retry_res.get("reason", "")).startswith(
            "pane_too_short_"
        ):
            result = retry_res

    if allow_temp_resize and _should_temp_enlarge_codex(pane, result):
        with _temporary_enlarge_pane(
            tmux,
            pane,
            timeout=timeout,
            sleep_fn=sleep_fn,
        ) as enlarged:
            if enlarged is not None:
                enlarged_pane, strategy = enlarged
                _wait_until(
                    lambda: tmux.capture_pane(enlarged_pane.pane_id, ansi=True),
                    lambda s: classify_codex_readiness(
                        enlarged_pane,
                        s,
                        self_pane_id=self_pane_id,
                        include_self=include_self,
                    ).state
                    == "idle",
                    timeout=min(2.0, timeout),
                    interval=0.08,
                    sleep_fn=sleep_fn,
                )
                enlarged_res = _switch_codex_pane_once(
                    tmux,
                    enlarged_pane,
                    target_theme,
                    available_themes=available_themes,
                    palette_cache=palette_cache,
                    timeout=timeout,
                    step_delay=step_delay,
                    self_pane_id=self_pane_id,
                    include_self=include_self,
                    sleep_fn=sleep_fn,
                )
                enlarged_res["size"] = f"{pane.width}x{pane.height}"
                enlarged_res["temp_enlarged"] = strategy
                return enlarged_res

    return result


# ---------------------------------------------------------------------------
# Multi-agent orchestration & CLI
# ---------------------------------------------------------------------------


def resolve_agents_and_targets(
    *,
    requested_agents: Sequence[str],
    theme_arg: str | None,
    appearance_arg: str | None,
    check_mode: bool,
    codex_home: Path,
    allow_unlisted_codex: bool = False,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    defaults_reader: Callable[[], str] | None = None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Resolve active agent tuple and per-agent canonical target themes."""
    selected: list[str] = []
    if requested_agents:
        for item in requested_agents:
            for part in item.split(","):
                tok = part.strip().lower()
                if not tok:
                    continue
                if tok == "all":
                    for ag in SUPPORTED_AGENTS:
                        if ag not in selected:
                            selected.append(ag)
                elif tok in SUPPORTED_AGENTS:
                    if tok not in selected:
                        selected.append(tok)
                else:
                    raise ValueError(
                        f"Unsupported agent {tok!r}; expected one of: {', '.join(SUPPORTED_AGENTS)}, all"
                    )
    explicit_agents = bool(selected)

    if theme_arg:
        raw = theme_arg.strip()
        if explicit_agents:
            targets: dict[str, str] = {}
            for ag in selected:
                if ag == "agy":
                    targets["agy"] = normalize_agy_scheme(raw)
                else:
                    targets["codex"] = normalize_codex_theme(
                        raw, codex_home=codex_home, allow_unlisted=allow_unlisted_codex
                    )
            return tuple(selected), targets

        # No --agent specified: prefer exact canonical match before synonyms to avoid ambiguity.
        agy_exact = raw.lower() if raw.lower() in AGY_CANONICAL_SCHEMES else None
        codex_avail = {name.lower(): name for name in list_codex_available_themes(codex_home)}
        codex_exact = codex_avail.get(raw.lower())

        if agy_exact and not codex_exact:
            return ("agy",), {"agy": agy_exact}
        if codex_exact and not agy_exact:
            return ("codex",), {"codex": codex_exact}
        if agy_exact and codex_exact:
            raise ValueError(
                f"Theme {raw!r} matches both agy and codex; pass --agent agy or --agent codex"
            )

        # Try agy synonyms if codex didn't match.
        try:
            agy_norm = normalize_agy_scheme(raw)
            return ("agy",), {"agy": agy_norm}
        except ValueError:
            pass

        if allow_unlisted_codex:
            return ("codex",), {
                "codex": normalize_codex_theme(raw, codex_home=codex_home, allow_unlisted=True)
            }

        raise ValueError(
            f"Unknown theme {raw!r} for both agy and codex; "
            "specify --agent agy|codex with a valid theme name"
        )

    agents_tuple = tuple(selected) if explicit_agents else SUPPORTED_AGENTS

    if appearance_arg:
        targets = {}
        for ag in agents_tuple:
            if ag == "agy":
                targets["agy"] = resolve_agy_appearance(
                    appearance_arg,
                    env=env,
                    platform=platform,
                    defaults_reader=defaults_reader,
                )
            else:
                targets["codex"] = resolve_codex_appearance(
                    appearance_arg,
                    codex_home=codex_home,
                    env=env,
                    platform=platform,
                    defaults_reader=defaults_reader,
                    allow_unlisted=allow_unlisted_codex,
                )
        return agents_tuple, targets

    if check_mode:
        return agents_tuple, {}

    raise ValueError(
        "specify --theme <name> or --appearance <light|dark|auto>, or use --check for read-only inspection"
    )


def _format_human(payload: dict[str, object]) -> str:
    lines: list[str] = []
    mode = payload["mode"]
    agents = ",".join(payload["agents"])  # type: ignore[arg-type]
    scope = payload["scope"]
    targets = payload.get("targets") or {}
    assert isinstance(targets, dict)
    target_str = (
        ", ".join(f"{k}={v}" for k, v in targets.items()) if targets else "-"
    )
    counts = payload["counts"]
    assert isinstance(counts, dict)

    lines.append(f"Mode: {mode} | Agents: {agents} | Scope: {scope} | Target: {target_str}")
    if mode == "check":
        lines.append(f"Found {counts['total']} agent pane(s).")
    else:
        lines.append(
            "Counts: "
            f"switched={counts['switched']}, "
            f"already_target={counts['already_target']}, "
            f"skipped={counts['skipped']}, "
            f"failed={counts['failed']} "
            f"(total={counts['total']})"
        )

    panes = payload["panes"]
    assert isinstance(panes, list)
    if panes:
        lines.append("")
        lines.append("| # | Agent | Pane | ID | Before | After | Status | Title | Note |")
        lines.append("| ---: | --- | --- | --- | --- | --- | --- | --- | --- |")
        for idx, item in enumerate(panes, start=1):
            note = item.get("reason") or item.get("would_action") or ""
            bg = item.get("terminal_bg")
            if item.get("agent") == "codex" and bg == "unprobed":
                note = f"{note}; bg=unprobed".lstrip("; ")
            if item.get("retried"):
                note = f"{note}; retried".lstrip("; ")
            if item.get("temp_enlarged"):
                note = f"{note}; enlarged={item['temp_enlarged']}".lstrip("; ")
            title = str(item.get("title") or "").replace("|", "\\|")
            note_clean = str(note).replace("|", "\\|")
            lines.append(
                f"| {idx} | {item['agent']} | {item['location']} | {item['pane_id']} | "
                f"{item['before_theme']} | {item['after_theme']} | {item['status']} | "
                f"{title} | {note_clean} |"
            )

    cfg_files = payload.get("config_files")
    if isinstance(cfg_files, dict) and cfg_files:
        lines.append("")
        for ag, info in cfg_files.items():
            if not isinstance(info, dict):
                continue
            lines.append(
                f"Config ({ag}): {info['path']} "
                f"(before={info['before_theme']}, "
                f"after={info['after_theme']}, "
                f"rewritten={info['rewritten']}, "
                f"content_changed={info['content_changed']}, "
                f"restored={info['restored']})"
            )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_theme.py",
        description="Inspect or live-switch color themes of running agy/codex panes in tmux.",
    )
    parser.add_argument(
        "--agent",
        action="append",
        default=[],
        help="Target agent(s): agy, codex, or all (repeatable or comma-separated).",
    )
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument(
        "--theme",
        "--scheme",
        dest="theme",
        help=(
            "Exact theme name (e.g. agy: 'solarized dark', 'tokyo night'; "
            "codex: 'rose-pine-dawn', 'catppuccin-latte', 'kanagawa')."
        ),
    )
    target_group.add_argument(
        "--appearance",
        choices=("light", "dark", "auto"),
        help=(
            "Resolve per-agent target via AGY_{LIGHT,DARK}_SCHEME and "
            "CODEX_{LIGHT,DARK}_THEME (or macOS appearance for 'auto')."
        ),
    )
    parser.add_argument(
        "--check",
        "--dry-run",
        dest="check",
        action="store_true",
        help="Read-only inspection: list matching panes, detected themes, and readiness without sending keys.",
    )
    parser.add_argument(
        "--session",
        action="append",
        default=[],
        help="Exact tmux session name (repeatable). Defaults to current session when no scope flag is set.",
    )
    parser.add_argument(
        "--window",
        action="append",
        default=[],
        help="Target tmux window (e.g. 0:1; repeatable).",
    )
    parser.add_argument(
        "--pane",
        action="append",
        default=[],
        help="Target tmux pane ID (e.g. %%221; repeatable).",
    )
    parser.add_argument(
        "--all-sessions",
        action="store_true",
        help="Target all tmux sessions. Cannot be combined with --session, --window or --pane.",
    )
    parser.add_argument(
        "--include-self",
        action="store_true",
        help="Allow sending keys to $TMUX_PANE (off by default to avoid disrupting an active agent turn).",
    )
    parser.add_argument(
        "--preserve-settings",
        action="store_true",
        help="Restore touched global config files (agy settings.json / codex config.toml) to exact pre-run bytes.",
    )
    parser.add_argument(
        "--allow-unlisted-codex-theme",
        action="store_true",
        help="Allow a Codex theme name not in the known built-in list or $CODEX_HOME/themes (validated live in /theme).",
    )
    parser.add_argument(
        "--no-temp-resize",
        action="store_true",
        help="Disable automatic temporary pane/window enlargement fallback for clipped panes.",
    )
    parser.add_argument(
        "--agy-settings-path",
        "--settings-path",
        dest="agy_settings_path",
        default=str(Path.home() / ".gemini" / "antigravity-cli" / "settings.json"),
        help="Override path to agy settings.json (for testing).",
    )
    parser.add_argument(
        "--codex-home",
        default=os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"),
        help="Override CODEX_HOME directory (default: $CODEX_HOME or ~/.codex).",
    )
    parser.add_argument(
        "--codex-config-path",
        help="Override path to codex config.toml (default: <codex-home>/config.toml).",
    )
    parser.add_argument(
        "--socket",
        help="tmux server socket name (-L).",
    )
    parser.add_argument(
        "--socket-path",
        help="tmux server socket path (-S).",
    )
    parser.add_argument(
        "--tmux-bin",
        default=os.environ.get("AIPANE_TMUX_BIN", "tmux"),
        help="tmux executable path.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=4.0,
        help="Per-step UI poll timeout in seconds (default: 4.0).",
    )
    parser.add_argument(
        "--step-delay",
        type=float,
        default=0.22,
        help="Delay in seconds after each navigation arrow press (default: 0.22).",
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--json", action="store_true", help="Output structured JSON.")
    output_group.add_argument(
        "--human", action="store_true", help="Output human-readable summary table (default)."
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    codex_home = Path(args.codex_home).expanduser()
    codex_config_path = (
        Path(args.codex_config_path).expanduser()
        if args.codex_config_path
        else codex_home / "config.toml"
    )
    agy_settings_path = Path(args.agy_settings_path).expanduser()

    try:
        agents, targets = resolve_agents_and_targets(
            requested_agents=args.agent,
            theme_arg=args.theme,
            appearance_arg=args.appearance,
            check_mode=args.check,
            codex_home=codex_home,
            allow_unlisted_codex=args.allow_unlisted_codex_theme,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    tmux = TmuxClient(
        tmux_bin=args.tmux_bin,
        socket_name=args.socket,
        socket_path=args.socket_path,
    )
    self_pane_id = os.environ.get("TMUX_PANE") or None

    try:
        scope_desc, panes = discover_agent_panes(
            tmux,
            agents=agents,
            sessions=args.session,
            windows=args.window,
            pane_ids=args.pane,
            all_sessions=args.all_sessions,
            self_pane_id=self_pane_id,
        )
    except TmuxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    snapshots: dict[str, ConfigSnapshot] = {}
    extractors: dict[str, Callable[[bytes], str | None]] = {
        "agy": _extract_agy_settings_theme,
        "codex": _extract_codex_config_theme,
    }
    config_paths: dict[str, Path] = {
        "agy": agy_settings_path,
        "codex": codex_config_path,
    }
    for ag in agents:
        snapshots[ag] = _read_config_snapshot(config_paths[ag], extractors[ag])

    codex_available = list_codex_available_themes(codex_home) if "codex" in agents else []
    codex_palette_cache: dict[tuple[str, tuple[str, ...]], str] = {}

    results: list[dict[str, object]] = []
    if args.check:
        for pane in panes:
            if pane.agent == "agy":
                results.append(
                    inspect_agy_pane(
                        tmux,
                        pane,
                        target_theme=targets.get("agy"),
                        self_pane_id=self_pane_id,
                        include_self=args.include_self,
                    )
                )
            else:
                results.append(
                    inspect_codex_pane(
                        tmux,
                        pane,
                        target_theme=targets.get("codex"),
                        config_theme=snapshots["codex"].theme,
                        self_pane_id=self_pane_id,
                        include_self=args.include_self,
                    )
                )
    else:
        for pane in panes:
            if pane.agent == "agy":
                results.append(
                    switch_agy_pane(
                        tmux,
                        pane,
                        targets["agy"],
                        timeout=args.timeout,
                        step_delay=args.step_delay,
                        self_pane_id=self_pane_id,
                        include_self=args.include_self,
                        allow_temp_resize=not args.no_temp_resize,
                    )
                )
            else:
                results.append(
                    switch_codex_pane(
                        tmux,
                        pane,
                        targets["codex"],
                        available_themes=codex_available,
                        palette_cache=codex_palette_cache,
                        timeout=args.timeout,
                        step_delay=args.step_delay,
                        self_pane_id=self_pane_id,
                        include_self=args.include_self,
                        allow_temp_resize=not args.no_temp_resize,
                    )
                )

    config_reports: dict[str, dict[str, object]] = {}
    for ag in agents:
        snap = snapshots[ag]
        restored = False
        if not args.check and args.preserve_settings and snap.raw_bytes is not None:
            cur_bytes = snap.path.read_bytes() if snap.path.is_file() else None
            if cur_bytes != snap.raw_bytes:
                _restore_file_atomic(snap.path, snap.raw_bytes)
                restored = True
        after_snap = _read_config_snapshot(snap.path, extractors[ag])
        config_reports[ag] = {
            "path": _tilde_path(snap.path),
            "before_theme": snap.theme,
            "after_theme": after_snap.theme,
            "content_changed": (not args.check) and (after_snap.raw_bytes != snap.raw_bytes),
            "rewritten": (not args.check) and (after_snap.stat_key != snap.stat_key),
            "restored": restored,
        }

    def _tally(items: Sequence[dict[str, object]]) -> dict[str, int]:
        return {
            "total": len(items),
            "switched": sum(1 for r in items if r["status"] == "switched"),
            "already_target": sum(1 for r in items if r["status"] == "already_target"),
            "checked": sum(1 for r in items if r["status"] == "checked"),
            "skipped": sum(1 for r in items if r["status"] == "skipped"),
            "failed": sum(1 for r in items if r["status"] == "failed"),
        }

    counts: dict[str, object] = _tally(results)
    counts["by_agent"] = {
        ag: _tally([r for r in results if r["agent"] == ag]) for ag in agents
    }

    payload: dict[str, object] = {
        "mode": "check" if args.check else "switch",
        "agents": list(agents),
        "scope": scope_desc,
        "targets": targets,
        "counts": counts,
        "panes": results,
        "config_files": config_reports,
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_human(payload))

    return 1 if int(counts["failed"]) > 0 else 0  # type: ignore[arg-type]


if __name__ == "__main__":
    raise SystemExit(main())

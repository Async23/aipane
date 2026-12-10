#!/usr/bin/env python3
"""Inspect or live-switch color schemes of running `agy` TUI panes in tmux.

Stdlib-only (Python 3.9+). Uses `agy`'s interactive `/config` panel so running
conversations, swarms, and background tasks stay intact without restarting.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterable, Sequence


CANONICAL_SCHEMES: tuple[str, ...] = (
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

SCHEME_SYNONYMS: dict[str, str] = {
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
PALETTE_PAIR_MAP: dict[tuple[str, str], tuple[str, ...]] = {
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

DIVIDER_ONLY_MAP: dict[str, tuple[str, ...]] = {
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

UNIQUE_ANSI_SCHEMES: frozenset[str] = frozenset(
    {"solarized dark", "solarized light", "tokyo night"}
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
SGR_SEQ_RE = re.compile(r"\x1b\[([0-9;]*)m")
DIVIDER_PLAIN_RE = re.compile(r"^\s*─{10,}\s*$")
COLOR_SCHEME_LINE_RE = re.compile(r">\s*Color Scheme\s+(.+)$", re.MULTILINE)
BRAILLE_SPINNER_CHARS = frozenset("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
PLACEHOLDER_PREFIXES: tuple[str, ...] = (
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
BUSY_PHRASES: tuple[str, ...] = (
    "esc to cancel",
    "esc to interrupt",
)

MAX_CYCLE_STEPS = 14


@dataclass(frozen=True)
class PaneInfo:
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
    launch_scheme: str | None = None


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


def normalize_scheme(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw.strip().lower())
    if cleaned in SCHEME_SYNONYMS:
        return SCHEME_SYNONYMS[cleaned]
    valid = ", ".join(CANONICAL_SCHEMES)
    raise ValueError(f"Unsupported color scheme {raw!r}. Valid schemes: {valid}")


def resolve_appearance_scheme(
    appearance: str,
    *,
    env: dict[str, str] | None = None,
    platform: str | None = None,
    defaults_reader: Callable[[], str] | None = None,
) -> str:
    environ = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    mode = appearance.strip().lower()
    if mode not in {"light", "dark", "auto"}:
        raise ValueError(f"Unsupported appearance {appearance!r}; expected light, dark, or auto")

    if mode == "auto":
        override = environ.get("AGY_APPEARANCE_OVERRIDE")
        if override is not None and override.strip():
            mode = "dark" if override.strip().lower() == "dark" else "light"
        elif plat == "darwin":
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
            mode = "dark" if detected.strip().lower() == "dark" else "light"
        else:
            raise ValueError(
                "Cannot auto-detect OS appearance on this platform; "
                "pass --scheme <name>, --appearance light|dark, or set AGY_APPEARANCE_OVERRIDE"
            )

    raw_scheme = (
        environ.get("AGY_DARK_SCHEME", "solarized dark")
        if mode == "dark"
        else environ.get("AGY_LIGHT_SCHEME", "solarized light")
    )
    return normalize_scheme(raw_scheme)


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


def _find_prompt_divider_indices(plain_lines: Sequence[str]) -> tuple[int, int] | None:
    """Find the (top_div, bottom_div) index pair enclosing the prompt `>` box."""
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


def detect_ansi_theme(captured_ansi: str) -> ThemeDetection:
    ansi_lines = captured_ansi.splitlines()
    plain_lines = [strip_ansi(line) for line in ansi_lines]
    pair = _find_prompt_divider_indices(plain_lines)

    div_fg = ""
    prompt_fg = ""
    if pair is not None:
        top, bottom = pair
        div_fg = extract_fg_color(ansi_lines[top]) or extract_fg_color(ansi_lines[bottom])
        for idx in range(top + 1, bottom):
            if plain_lines[idx].lstrip().startswith(">"):
                prompt_fg = extract_fg_color(ansi_lines[idx])
                break
    else:
        for idx in range(len(plain_lines) - 1, -1, -1):
            if DIVIDER_PLAIN_RE.match(plain_lines[idx]):
                div_fg = extract_fg_color(ansi_lines[idx])
                if div_fg:
                    break

    candidates: tuple[str, ...] = ()
    if div_fg and prompt_fg and (div_fg, prompt_fg) in PALETTE_PAIR_MAP:
        candidates = PALETTE_PAIR_MAP[(div_fg, prompt_fg)]
    elif div_fg and div_fg in DIVIDER_ONLY_MAP:
        candidates = DIVIDER_ONLY_MAP[div_fg]

    exact = candidates[0] if len(candidates) == 1 else None
    return ThemeDetection(
        candidates=candidates,
        exact=exact,
        divider_sgr=div_fg,
        prompt_sgr=prompt_fg,
    )


def _normalize_tty(tty: str) -> str:
    cleaned = tty.strip()
    if cleaned.startswith("/dev/"):
        return cleaned[5:]
    return cleaned


def _parse_launch_color_scheme(args: str) -> str | None:
    match = re.search(r'"colorScheme"\s*:\s*"([^"]+)"', args)
    if not match:
        return None
    try:
        return normalize_scheme(match.group(1))
    except ValueError:
        return match.group(1).strip()


INTERPRETER_BASENAME_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|node|ruby|perl)$", re.IGNORECASE)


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


def collect_tty_agy_processes(ps_output: str | None = None) -> dict[str, str]:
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

    mapping: dict[str, str] = {}
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        tty_raw, args = parts
        if _is_agy_command_args(args):
            mapping[_normalize_tty(tty_raw)] = args
    return mapping


def discover_agy_panes(
    tmux: TmuxClient,
    *,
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
        scope_desc_parts.append("all-sessions")
        raw_rows.extend(tmux.list_panes(scope_args=["-a"]))
    elif sessions or windows or pane_ids:
        for sess in sessions:
            scope_desc_parts.append(f"session:{sess}")
            raw_rows.extend(tmux.list_panes(scope_args=["-s", "-t", sess]))
        for win in windows:
            scope_desc_parts.append(f"window:{win}")
            raw_rows.extend(tmux.list_panes(scope_args=["-t", win]))
        if pane_ids:
            wanted = set(pane_ids)
            scope_desc_parts.append("panes:" + ",".join(pane_ids))
            all_rows = tmux.list_panes(scope_args=["-a"])
            matched_ids: set[str] = set()
            for row in all_rows:
                cols = row.split("\t")
                if len(cols) >= 5 and cols[4] in wanted:
                    raw_rows.append(row)
                    matched_ids.add(cols[4])
            missing = [pid for pid in pane_ids if pid not in matched_ids]
            if missing:
                raise TmuxError(f"Requested pane(s) not found: {', '.join(missing)}")
    else:
        curr_sess = tmux.current_session(self_pane_id)
        if not curr_sess:
            raise TmuxError("Cannot determine current tmux session; pass --session or --all-sessions")
        scope_desc_parts.append(f"session:{curr_sess}")
        raw_rows.extend(tmux.list_panes(scope_args=["-s", "-t", curr_sess]))

    tty_agy = collect_tty_agy_processes(ps_output)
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
        launch_args = tty_agy.get(tty_norm, "")
        if cmd != "agy" and not launch_args:
            continue
        seen_panes.add(pid)
        panes.append(
            PaneInfo(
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
                launch_scheme=_parse_launch_color_scheme(launch_args),
            )
        )

    return ", ".join(scope_desc_parts), panes


def _below_prompt_lines(plain_text: str) -> list[str]:
    lines = plain_text.splitlines()
    pair = _find_prompt_divider_indices(lines)
    if pair is not None:
        return lines[pair[1] + 1 :]
    return lines


def _is_settings_overlay_open(plain_text: str) -> bool:
    region = _below_prompt_lines(plain_text)
    if any(line.lstrip().startswith("Search:") for line in region):
        return True
    non_empty = [line.strip() for line in region if line.strip()]
    return bool(non_empty) and non_empty[0] == "Settings"


def _is_placeholder_prompt(prompt_text: str) -> bool:
    stripped = prompt_text.strip()
    if stripped == ">":
        return True
    if not stripped.startswith(">"):
        return False
    body = stripped[1:].strip().lower()
    if not body:
        return True
    return any(body.startswith(prefix) for prefix in PLACEHOLDER_PREFIXES)


def classify_pane_readiness(
    pane: PaneInfo,
    plain_text: str,
    *,
    self_pane_id: str | None = None,
    include_self: bool = False,
) -> Readiness:
    if pane.in_mode:
        return Readiness("copy_mode", "pane is in tmux copy-mode")

    if _is_settings_overlay_open(plain_text):
        return Readiness("overlay_open", "Settings overlay is already open")

    plain_lines = plain_text.splitlines()
    pair = _find_prompt_divider_indices(plain_lines)
    if pair is None:
        return Readiness("no_prompt", "prompt box dividers not visible (modal or starting up)")

    top_div, bottom_div = pair

    # Check if this is the currently executing pane itself.
    if self_pane_id and pane.pane_id == self_pane_id and not include_self:
        return Readiness("self_pane", "current executing pane ($TMUX_PANE)")

    # Inspect up to 4 non-empty lines directly above the top prompt divider for active turn markers.
    above_non_empty = [line.strip() for line in plain_lines[:top_div] if line.strip()][-4:]
    for line in above_non_empty:
        if line and line[0] in BRAILLE_SPINNER_CHARS:
            return Readiness("busy", f"active spinner above prompt: {line[:60]}")
        if line.startswith("○ Running ("):
            return Readiness("busy", f"running tool above prompt: {line[:60]}")

    # Check bottom area for cancel/interrupt hints.
    below_text = "\n".join(plain_lines[bottom_div + 1 :]).lower()
    for phrase in BUSY_PHRASES:
        if phrase in below_text:
            return Readiness("busy", f"active turn indicator: {phrase}")

    # Inspect prompt box contents for unsent user draft text.
    prompt_lines = [line.strip() for line in plain_lines[top_div + 1 : bottom_div] if line.strip()]
    if not prompt_lines:
        return Readiness("no_prompt", "empty prompt region")
    if len(prompt_lines) > 1 or not _is_placeholder_prompt(prompt_lines[0]):
        preview = " | ".join(prompt_lines)[:80]
        return Readiness("has_draft", f"unsent input in prompt: {preview}")

    return Readiness("idle", "")


def _clean_config_value(raw_val: str) -> str:
    # Strip trailing override annotation like "(overridden by --settings)" (or truncated form).
    val = re.sub(r"\s*\(overr.*$", "", raw_val.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", val.strip().lower())


def parse_color_scheme_value(plain_text: str) -> str | None:
    region = "\n".join(_below_prompt_lines(plain_text))
    match = COLOR_SCHEME_LINE_RE.search(region)
    if not match:
        return None
    return _clean_config_value(match.group(1))


def config_value_matches_target(
    displayed_value: str | None,
    target_scheme: str,
    ansi_detection: ThemeDetection,
) -> bool:
    if not displayed_value:
        return False
    if displayed_value == target_scheme:
        return True
    # Handle narrow-pane truncation such as "solarized d..." or "solarized d…"
    if displayed_value.endswith("...") or displayed_value.endswith("…"):
        prefix = displayed_value.rstrip(".…").strip()
        if prefix and target_scheme.startswith(prefix):
            prefix_matches = [s for s in CANONICAL_SCHEMES if s.startswith(prefix)]
            if len(prefix_matches) == 1:
                return True
            if ansi_detection.exact == target_scheme:
                return True
            # Disambiguate using ANSI candidates if only one prefix match fits the palette.
            if ansi_detection.candidates:
                narrowed = [s for s in prefix_matches if s in ansi_detection.candidates]
                if narrowed == [target_scheme]:
                    return True
    return False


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


def _close_settings_overlay(
    tmux: TmuxClient,
    pane_id: str,
    *,
    timeout: float,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    # First Escape clears Search filter (if active); second closes Settings.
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
        lambda s: not _is_settings_overlay_open(s),
        timeout=timeout,
        sleep_fn=sleep_fn,
    )
    if not closed:
        tmux.send_key(pane_id, "Escape")
        closed, cap = _wait_until(
            lambda: tmux.capture_pane(pane_id, ansi=False),
            lambda s: not _is_settings_overlay_open(s),
            timeout=min(2.0, timeout),
            sleep_fn=sleep_fn,
        )
    return closed, cap


def _post_verify_pane(
    tmux: TmuxClient,
    pane_id: str,
    target_scheme: str,
    *,
    closed_ok: bool,
) -> tuple[bool, ThemeDetection, str]:
    cap_ansi = tmux.capture_pane(pane_id, ansi=True)
    cap_plain = strip_ansi(cap_ansi)
    det = detect_ansi_theme(cap_ansi)

    if not closed_ok or _is_settings_overlay_open(cap_plain):
        return False, det, "Settings overlay remained open"

    pair = _find_prompt_divider_indices(cap_plain.splitlines())
    if pair is None:
        return False, det, "prompt dividers missing after closing Settings"
    top_div, bottom_div = pair
    prompt_lines = [l.strip() for l in cap_plain.splitlines()[top_div + 1 : bottom_div] if l.strip()]
    if not prompt_lines or len(prompt_lines) > 1 or not _is_placeholder_prompt(prompt_lines[0]):
        return False, det, f"prompt not clean after switch: {prompt_lines}"

    if target_scheme in UNIQUE_ANSI_SCHEMES:
        if det.exact != target_scheme:
            return False, det, f"ANSI post-check mismatch: expected {target_scheme}, got {det.label}"
    else:
        if det.candidates and target_scheme not in det.candidates:
            return False, det, f"ANSI palette family mismatch: expected {target_scheme}, got {det.label}"

    return True, det, ""


def switch_pane_theme(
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
    before_det = detect_ansi_theme(cap_ansi)
    readiness = classify_pane_readiness(
        pane,
        cap_plain,
        self_pane_id=self_pane_id,
        include_self=include_self,
    )

    result: dict[str, object] = {
        "location": pane.location,
        "pane_id": pane.pane_id,
        "title": pane.title,
        "size": f"{pane.width}x{pane.height}",
        "launch_scheme": pane.launch_scheme,
        "before_theme": before_det.label,
        "after_theme": before_det.label,
        "readiness": readiness.state,
        "status": "",
        "reason": "",
    }

    # Fast path for uniquely-fingerprinted schemes already matching on screen.
    if target_scheme in UNIQUE_ANSI_SCHEMES and before_det.exact == target_scheme:
        result["status"] = "already_target"
        result["after_theme"] = target_scheme
        return result

    if readiness.state != "idle":
        result["status"] = "skipped"
        result["reason"] = f"{readiness.state}: {readiness.detail}" if readiness.detail else readiness.state
        return result

    # 1. Open /config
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
        lambda s: _is_settings_overlay_open(s),
        timeout=timeout,
        sleep_fn=sleep_fn,
    )
    if not opened:
        # Clean up if /config stayed sitting in the prompt input box.
        if "/config" in open_plain:
            tmux.send_key(pane.pane_id, "Escape")
            sleep_fn(0.1)
            tmux.send_key(pane.pane_id, "C-u")
        result["status"] = "failed"
        result["reason"] = "Settings panel did not open after /config"
        return result

    is_short_clipped = "Search:" not in open_plain

    # 2. Filter to Color Scheme
    tmux.send_literal(pane.pane_id, "color")
    if not is_short_clipped:
        filtered, filter_plain = _wait_until(
            lambda: tmux.capture_pane(pane.pane_id, ansi=False),
            lambda s: "Search: color" in s and "Color Scheme" in s,
            timeout=timeout,
            sleep_fn=sleep_fn,
        )
        if not filtered:
            # Re-check whether the pane height clipped the filtered line anyway.
            if "Search: color" in filter_plain and "Color Scheme" not in filter_plain:
                is_short_clipped = True
            else:
                _close_settings_overlay(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
                result["status"] = "failed"
                result["reason"] = "Color Scheme setting not visible after filtering 'color'"
                return result
    else:
        sleep_fn(max(0.25, step_delay))

    # Guard: clipped short pane + ambiguous ANSI target -> never guess blindly.
    if is_short_clipped and target_scheme not in UNIQUE_ANSI_SCHEMES:
        _close_settings_overlay(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)
        result["status"] = "skipped"
        result["reason"] = (
            f"pane_too_short_ambiguous: height={pane.height} clips Color Scheme text "
            f"and {target_scheme!r} shares ANSI colors with another scheme"
        )
        return result

    # 3. Inspect current value and cycle Right until target_scheme matches.
    matched = False
    steps_taken = 0
    seen_values: list[str] = []
    last_val: str | None = None
    last_det = before_det

    for step in range(MAX_CYCLE_STEPS + 1):
        cur_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
        cur_plain = strip_ansi(cur_ansi)
        last_det = detect_ansi_theme(cur_ansi)
        last_val = parse_color_scheme_value(cur_plain)

        if not is_short_clipped:
            if config_value_matches_target(last_val, target_scheme, last_det):
                matched = True
                steps_taken = step
                break
            if last_val:
                if last_val in seen_values and len(seen_values) >= 2:
                    break
                if last_val not in seen_values:
                    seen_values.append(last_val)
        else:
            if last_det.exact == target_scheme:
                matched = True
                steps_taken = step
                break

        if step == MAX_CYCLE_STEPS:
            break
        tmux.send_key(pane.pane_id, "Right")
        sleep_fn(step_delay)

    # 4. Close Settings cleanly regardless of match outcome.
    closed_ok, _ = _close_settings_overlay(tmux, pane.pane_id, timeout=timeout, sleep_fn=sleep_fn)

    if not matched:
        result["status"] = "failed"
        result["after_theme"] = last_det.label
        result["reason"] = (
            f"target {target_scheme!r} not reached within {MAX_CYCLE_STEPS} steps "
            f"(last_val={last_val!r}, last_ansi={last_det.label})"
        )
        return result

    # 5. Post-verify closed panel, clean prompt, and rendered theme.
    ok, post_det, err_detail = _post_verify_pane(
        tmux,
        pane.pane_id,
        target_scheme,
        closed_ok=closed_ok,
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


def inspect_pane(
    tmux: TmuxClient,
    pane: PaneInfo,
    *,
    target_scheme: str | None = None,
    self_pane_id: str | None = None,
    include_self: bool = False,
) -> dict[str, object]:
    cap_ansi = tmux.capture_pane(pane.pane_id, ansi=True)
    cap_plain = strip_ansi(cap_ansi)
    det = detect_ansi_theme(cap_ansi)
    readiness = classify_pane_readiness(
        pane,
        cap_plain,
        self_pane_id=self_pane_id,
        include_self=include_self,
    )
    row: dict[str, object] = {
        "location": pane.location,
        "pane_id": pane.pane_id,
        "title": pane.title,
        "size": f"{pane.width}x{pane.height}",
        "launch_scheme": pane.launch_scheme,
        "before_theme": det.label,
        "after_theme": det.label,
        "readiness": readiness.state,
        "status": "checked",
        "reason": readiness.detail,
    }
    if target_scheme:
        if target_scheme in UNIQUE_ANSI_SCHEMES and det.exact == target_scheme:
            row["would_action"] = "already_target"
        elif readiness.state != "idle":
            row["would_action"] = f"skip ({readiness.state})"
        else:
            row["would_action"] = f"switch -> {target_scheme}"
    return row


def _read_settings_snapshot(
    settings_path: Path,
) -> tuple[bytes | None, str | None, tuple[int, int] | None]:
    if not settings_path.is_file():
        return None, None, None
    st = settings_path.stat()
    raw = settings_path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"))
        scheme = data.get("colorScheme") if isinstance(data, dict) else None
    except (UnicodeDecodeError, ValueError):
        scheme = None
    return raw, scheme, (st.st_ino, st.st_mtime_ns)


def _restore_settings_atomic(settings_path: Path, orig_bytes: bytes) -> None:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=str(settings_path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(orig_bytes)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, settings_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _tilde_path(path: Path) -> str:
    home = str(Path.home())
    raw = str(path)
    if raw == home:
        return "~"
    if raw.startswith(home + os.sep):
        return "~" + raw[len(home) :]
    return raw


def _format_human(payload: dict[str, object]) -> str:
    lines: list[str] = []
    mode = payload["mode"]
    scope = payload["scope"]
    target = payload.get("target_scheme") or "-"
    counts = payload["counts"]
    assert isinstance(counts, dict)

    header = f"Mode: {mode} | Scope: {scope} | Target: {target}"
    lines.append(header)
    if mode == "check":
        lines.append(f"Found {counts['total']} agy pane(s).")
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
        lines.append("| # | Pane | ID | Before | After | Status | Title | Note |")
        lines.append("| ---: | --- | --- | --- | --- | --- | --- | --- |")
        for idx, item in enumerate(panes, start=1):
            note = item.get("reason") or item.get("would_action") or ""
            title = str(item.get("title") or "").replace("|", "\\|")
            note_clean = str(note).replace("|", "\\|")
            lines.append(
                f"| {idx} | {item['location']} | {item['pane_id']} | "
                f"{item['before_theme']} | {item['after_theme']} | {item['status']} | "
                f"{title} | {note_clean} |"
            )

    settings_info = payload.get("settings_file")
    if isinstance(settings_info, dict):
        lines.append("")
        lines.append(
            f"Settings file: {settings_info['path']} "
            f"(before={settings_info['before_scheme']}, "
            f"after={settings_info['after_scheme']}, "
            f"rewritten={settings_info['rewritten']}, "
            f"content_changed={settings_info['content_changed']}, "
            f"restored={settings_info['restored']})"
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy_theme.py",
        description="Inspect or live-switch color schemes of running `agy` panes in tmux.",
    )
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument(
        "--scheme",
        help="Exact agy colorScheme name (e.g. 'solarized dark', 'solarized light', 'tokyo night', 'dark', 'light').",
    )
    target_group.add_argument(
        "--appearance",
        choices=("light", "dark", "auto"),
        help="Resolve target via AGY_LIGHT_SCHEME / AGY_DARK_SCHEME (or macOS appearance for 'auto').",
    )
    parser.add_argument(
        "--check",
        "--dry-run",
        dest="check",
        action="store_true",
        help="Read-only inspection: list agy panes, detected themes, and readiness without sending keys.",
    )
    parser.add_argument(
        "--session",
        action="append",
        default=[],
        help="Target tmux session name (repeatable). Defaults to current session when no scope flag is set.",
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
        help="Target agy panes across all tmux sessions.",
    )
    parser.add_argument(
        "--include-self",
        action="store_true",
        help="Allow sending keys to $TMUX_PANE (off by default to avoid disrupting an active agent turn).",
    )
    parser.add_argument(
        "--preserve-settings",
        action="store_true",
        help="Restore ~/.gemini/antigravity-cli/settings.json to its exact pre-run bytes after switching.",
    )
    parser.add_argument(
        "--settings-path",
        default=str(Path.home() / ".gemini" / "antigravity-cli" / "settings.json"),
        help="Override path to agy settings.json (for testing).",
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
        help="Delay in seconds after each Right arrow press (default: 0.22).",
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--json", action="store_true", help="Output structured JSON.")
    output_group.add_argument("--human", action="store_true", help="Output human-readable summary table (default).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    target_scheme: str | None = None
    try:
        if args.scheme:
            target_scheme = normalize_scheme(args.scheme)
        elif args.appearance:
            target_scheme = resolve_appearance_scheme(args.appearance)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not args.check and not target_scheme:
        print(
            "error: specify --scheme <name> or --appearance <light|dark|auto>, or use --check for read-only inspection",
            file=sys.stderr,
        )
        return 2

    tmux = TmuxClient(
        tmux_bin=args.tmux_bin,
        socket_name=args.socket,
        socket_path=args.socket_path,
    )
    self_pane_id = os.environ.get("TMUX_PANE") or None
    settings_path = Path(args.settings_path).expanduser()

    try:
        scope_desc, panes = discover_agy_panes(
            tmux,
            sessions=args.session,
            windows=args.window,
            pane_ids=args.pane,
            all_sessions=args.all_sessions,
            self_pane_id=self_pane_id,
        )
    except TmuxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    orig_bytes, before_settings_scheme, orig_stat = _read_settings_snapshot(settings_path)

    results: list[dict[str, object]] = []
    if args.check:
        for pane in panes:
            results.append(
                inspect_pane(
                    tmux,
                    pane,
                    target_scheme=target_scheme,
                    self_pane_id=self_pane_id,
                    include_self=args.include_self,
                )
            )
    else:
        assert target_scheme is not None
        for pane in panes:
            results.append(
                switch_pane_theme(
                    tmux,
                    pane,
                    target_scheme,
                    timeout=args.timeout,
                    step_delay=args.step_delay,
                    self_pane_id=self_pane_id,
                    include_self=args.include_self,
                )
            )

    restored = False
    if not args.check and args.preserve_settings and orig_bytes is not None:
        current_bytes = settings_path.read_bytes() if settings_path.is_file() else None
        if current_bytes != orig_bytes:
            _restore_settings_atomic(settings_path, orig_bytes)
            restored = True

    after_bytes, after_settings_scheme, after_stat = _read_settings_snapshot(settings_path)
    settings_content_changed = (not args.check) and (after_bytes != orig_bytes)
    settings_rewritten = (not args.check) and (after_stat != orig_stat)

    counts = {
        "total": len(results),
        "switched": sum(1 for r in results if r["status"] == "switched"),
        "already_target": sum(1 for r in results if r["status"] == "already_target"),
        "checked": sum(1 for r in results if r["status"] == "checked"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
    }

    payload: dict[str, object] = {
        "mode": "check" if args.check else "switch",
        "scope": scope_desc,
        "target_scheme": target_scheme,
        "counts": counts,
        "panes": results,
        "settings_file": {
            "path": _tilde_path(settings_path),
            "before_scheme": before_settings_scheme,
            "after_scheme": after_settings_scheme,
            "content_changed": settings_content_changed,
            "rewritten": settings_rewritten,
            "restored": restored,
        },
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_human(payload))

    return 1 if counts["failed"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())

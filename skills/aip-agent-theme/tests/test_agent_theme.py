#!/usr/bin/env python3
"""Unit and isolated live-tmux tests for skills/aip-agent-theme/scripts/agent_theme.py."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agent_theme as mod  # noqa: E402


# ---------------------------------------------------------------------------
# Fake AGY helpers
# ---------------------------------------------------------------------------

AGY_PALETTES_TC: dict[str, tuple[str, str]] = {
    "terminal": ("90", "94"),
    "light": ("38;2;218;220;224", "38;2;66;133;244"),
    "solarized light": ("38;2;238;232;213", "38;2;38;139;210"),
    "colorblind-friendly light": ("38;2;218;220;224", "38;2;66;133;244"),
    "dark": ("38;2;60;64;67", "38;2;138;180;248"),
    "solarized dark": ("38;2;7;54;66", "38;2;38;139;210"),
    "colorblind-friendly dark": ("38;2;60;64;67", "38;2;138;180;248"),
    "tokyo night": ("38;2;65;72;104", "38;2;122;162;247"),
    "adaptive": ("90", "94"),
}


def render_fake_agy_screen(
    scheme: str,
    *,
    width: int = 80,
    height: int = 24,
    above: list[str] | None = None,
    prompt: str = ">",
    settings_open: bool = False,
    search_text: str = "",
    override_note: str = "",
    use_256: bool = False,
    hard_wrap: bool = False,
) -> str:
    palettes_256 = {
        "terminal": ("90", "94"),
        "light": ("38;5;253", "38;5;69"),
        "solarized light": ("38;5;254", "38;5;32"),
        "colorblind-friendly light": ("38;5;253", "38;5;69"),
        "dark": ("38;5;238", "38;5;111"),
        "solarized dark": ("38;5;23", "38;5;32"),
        "colorblind-friendly dark": ("38;5;238", "38;5;111"),
        "tokyo night": ("38;5;239", "38;5;111"),
        "adaptive": ("90", "94"),
    }
    div_sgr, prompt_sgr = (palettes_256 if use_256 else AGY_PALETTES_TC)[scheme]
    div = f"\x1b[{div_sgr}m" + ("─" * width) + "\x1b[39m"
    p_line = f"\x1b[{prompt_sgr}m{prompt}\x1b[39m"

    lines: list[str] = list(above or ["  assistant response complete."])
    lines.append(div)
    lines.append(p_line)
    lines.append(div)

    if settings_open:
        overlay = ["Settings", ""]
        if search_text:
            overlay.append(f"  Search: {search_text}")
            overlay.append("          " + "─" * 20)
            overlay.append("")
            if "color".startswith(search_text.lower()) or search_text.lower() in "color scheme":
                val_text = f"{scheme} {override_note}".strip()
                row = f"> Color Scheme {val_text}"
                if len(row) > width:
                    if hard_wrap:
                        overlay.append(row[:width])
                        overlay.append(row[width:])
                    else:
                        overlay.append(row[: width - 3] + "...")
                else:
                    overlay.append(row)
        else:
            overlay.append("  Search:")
            overlay.append("          " + "─" * 20)
            overlay.append("")
            overlay.append("> Agent Mode                   auto")
            overlay.append("  Animation Speed              medium")
        if height <= 8:
            lines.extend(overlay[:2])
        else:
            lines.extend(overlay)
    else:
        lines.append("  ~  Neon xhigh  ctx 10%")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Fake Codex helpers
# ---------------------------------------------------------------------------

CODEX_STATUS_PALETTES: dict[tuple[str, str], tuple[str, str, str, str]] = {
    ("kanagawa", "light"): ("90;118;112", "99;119;75", "171;87;97", "113;112;105"),
    ("kanagawa", "unprobed"): ("127;166;158", "154;184;117", "215;110;122", "114;113;106"),
    ("rose-pine-dawn", "light"): ("76;119;128", "147;104;45", "47;102;125", "112;110;133"),
    ("rose-pine-dawn", "unprobed"): ("93;145;155", "224;159;69", "47;102;125", "121;118;143"),
    ("github", "light"): ("30;90;150", "40;110;60", "150;50;70", "90;90;90"),
    ("inspired-github", "light"): ("35;95;155", "45;115;65", "155;55;75", "95;95;95"),
    ("catppuccin-latte", "light"): ("64;160;43", "30;102;245", "210;15;57", "108;111;133"),
    ("catppuccin-mocha", "light"): ("166;227;161", "137;180;250", "243;139;168", "166;173;200"),
}


def render_fake_codex_screen(
    theme: str,
    *,
    width: int = 100,
    height: int = 24,
    bg_mode: str = "light",
    above: list[str] | None = None,
    prompt_text: str | None = None,
    placeholder: str = "Ask Codex to do anything",
    extra_composer_lines: list[str] | None = None,
    status_cwd: str = "~",
    run_state: str = "Ready",
    picker_open: bool = False,
    picker_themes: list[tuple[str, bool]] | None = None,
    picker_query: str = "",
    picker_selected_idx: int = 0,
    clip_picker_rows: bool = False,
) -> str:
    lines: list[str] = list(above or ["  assistant response complete.", ""])
    c1, c2, c3, c4 = CODEX_STATUS_PALETTES.get(
        (theme, bg_mode), ("100;110;120", "130;140;150", "160;170;180", "190;200;210")
    )

    if picker_open:
        entries = picker_themes or [
            ("catppuccin-latte", False),
            ("catppuccin-mocha", False),
            ("github", False),
            ("inspired-github", False),
            ("kanagawa", True),
            ("rose-pine-dawn", True),
        ]
        q_low = picker_query.lower()
        filtered = [e for e in entries if (not q_low or q_low in e[0].lower())]
        lines.append("  Select Syntax Theme")
        lines.append("  Custom .tmTheme files can be added to the ~/.codex/themes directory.")
        lines.append("")
        lines.append(f"  {picker_query or 'Type to filter themes...'}")
        if not clip_picker_rows:
            if not filtered:
                lines.append("  no matches")
            else:
                sel = min(picker_selected_idx, len(filtered) - 1)
                for idx, (name, is_custom) in enumerate(filtered):
                    prefix = "› " if idx == sel else "  "
                    label = name
                    if is_custom:
                        label += " (custom)"
                    if name == theme:
                        label += " (current)"
                    if width >= 90:
                        row = f"{prefix}{label:<42}  32 + fn summarize(users: &[User])"
                    elif width <= 24:
                        row = f"{prefix}{label}"[: width - 1] + "…"
                    else:
                        row = f"{prefix}{label}"
                    lines.append(row)
        lines.append("  enter select · esc back")
        return "\n".join(lines)

    if bg_mode == "light":
        bg = "\x1b[48;2;240;234;227m"
        lines.append(bg)
        if prompt_text is None:
            lines.append(f"\x1b[1m\x1b[38;2;163;95;16m›\x1b[0m{bg} \x1b[2m{placeholder}\x1b[0m{bg}")
        else:
            lines.append(f"\x1b[1m\x1b[38;2;163;95;16m›\x1b[0m{bg} {prompt_text}")
        if extra_composer_lines:
            lines.extend(extra_composer_lines)
        lines.append("")
        status_prefix = "\x1b[49m  "
    elif bg_mode == "dark":
        bg = "\x1b[48;2;36;36;44m"
        lines.append(bg)
        if prompt_text is None:
            lines.append(f"\x1b[1m›\x1b[0m{bg} \x1b[2m{placeholder}\x1b[0m{bg}")
        else:
            lines.append(f"\x1b[1m›\x1b[0m{bg} {prompt_text}")
        lines.append("")
        status_prefix = "\x1b[49m  "
    else:
        div = "\x1b[38;2;128;128;128m" + ("─" * min(width, 75))
        lines.append(div)
        if prompt_text is None:
            lines.append(f"\x1b[1m\x1b[39m›\x1b[0m \x1b[2m{placeholder}\x1b[0m")
        else:
            lines.append(f"\x1b[1m\x1b[39m›\x1b[0m {prompt_text}")
        if extra_composer_lines:
            lines.extend(extra_composer_lines)
        lines.append(div)
        status_prefix = "\x1b[39m  "

    lines.append(
        f"{status_prefix}\x1b[38;2;{c1}mGPT-6.2-Astra max\x1b[39m · "
        f"\x1b[38;2;{c2}m{status_cwd}\x1b[39m · "
        f"\x1b[38;2;{c3}m{run_state}\x1b[39m · "
        f"\x1b[38;2;{c4}m0.175.0\x1b[39m"
    )
    lines.append("  ← for agents · ? for shortcuts                     ⚠ 2 warnings · f2 to view")
    return "\n".join(lines)


class FakeTmux:
    """In-memory tmux + multi-agent TUI state machine for deterministic unit tests."""

    def __init__(self, panes: dict[str, dict[str, object]]) -> None:
        self.panes = panes
        self.sent_events: list[tuple[str, str, str]] = []
        self.agy_ring = list(mod.AGY_CANONICAL_SCHEMES)
        self.codex_themes: list[tuple[str, bool]] = [
            ("base16", False),
            ("base16-256", False),
            ("catppuccin-latte", False),
            ("catppuccin-mocha", False),
            ("github", False),
            ("inspired-github", False),
            ("kanagawa", True),
            ("rose-pine-dawn", True),
        ]

    def current_session(self, self_pane_id: str | None = None) -> str:
        return "0"

    def list_panes(self, *, scope_args: list[str]) -> list[str]:
        rows: list[str] = []
        for st in self.panes.values():
            p: mod.PaneInfo = st["info"]  # type: ignore[assignment]
            rows.append(
                "\t".join(
                    [
                        p.location,
                        p.session,
                        p.window_index,
                        p.pane_index,
                        p.pane_id,
                        f"/dev/{p.pane_tty}",
                        p.current_command,
                        "1" if p.in_mode else "0",
                        str(p.width),
                        str(p.height),
                        p.title,
                    ]
                )
            )
        return rows

    def _filtered_codex_entries(self, st: dict[str, object]) -> list[tuple[str, bool]]:
        entries: list[tuple[str, bool]] = st.get("codex_themes") or self.codex_themes  # type: ignore[assignment]
        q = str(st.get("picker_query", "")).lower()
        return [e for e in entries if (not q or q in e[0].lower())]

    def capture_pane(self, pane_id: str, *, ansi: bool = False) -> str:
        st = self.panes[pane_id]
        p: mod.PaneInfo = st["info"]  # type: ignore[assignment]
        if p.agent == "agy":
            rendered = render_fake_agy_screen(
                str(st["scheme"]),
                width=p.width,
                height=p.height,
                above=st.get("above"),  # type: ignore[arg-type]
                prompt=str(st.get("prompt", ">")),
                settings_open=bool(st.get("settings_open", False)),
                search_text=str(st.get("search_text", "")),
                override_note=str(st.get("override_note", "")),
                use_256=bool(st.get("use_256", False)),
                hard_wrap=bool(st.get("hard_wrap", False)),
            )
        else:
            rendered = render_fake_codex_screen(
                str(st["theme"]),
                width=p.width,
                height=p.height,
                bg_mode=str(st.get("bg_mode", "light")),
                above=st.get("above"),  # type: ignore[arg-type]
                prompt_text=st.get("prompt_text"),  # type: ignore[arg-type]
                placeholder=str(st.get("placeholder", "Ask Codex to do anything")),
                extra_composer_lines=st.get("extra_composer_lines"),  # type: ignore[arg-type]
                status_cwd=str(st.get("status_cwd", "~")),
                run_state=str(st.get("run_state", "Ready")),
                picker_open=bool(st.get("picker_open", False)),
                picker_themes=st.get("codex_themes") or self.codex_themes,  # type: ignore[arg-type]
                picker_query=str(st.get("picker_query", "")),
                picker_selected_idx=int(st.get("picker_selected_idx", 0)),
                clip_picker_rows=bool(st.get("clip_picker_rows", False)),
            )
        return rendered if ansi else mod.strip_ansi(rendered)

    def send_literal(self, pane_id: str, text: str) -> None:
        self.sent_events.append((pane_id, "literal", text))
        st = self.panes[pane_id]
        p: mod.PaneInfo = st["info"]  # type: ignore[assignment]
        if p.agent == "agy":
            if st.get("settings_open"):
                st["search_text"] = str(st.get("search_text", "")) + text
            else:
                cur = str(st.get("prompt", ">"))
                st["prompt"] = ("> " + text) if cur == ">" else (cur + text)
            return

        # Codex literal input
        if st.get("picker_open"):
            # Simulate Codex's apply_filter preserving previously_selected if still matching!
            prev_filtered = self._filtered_codex_entries(st)
            prev_idx = int(st.get("picker_selected_idx", 0))
            prev_name = prev_filtered[prev_idx][0] if prev_filtered and prev_idx < len(prev_filtered) else None
            st["picker_query"] = str(st.get("picker_query", "")) + text
            new_filtered = self._filtered_codex_entries(st)
            if prev_name and any(e[0] == prev_name for e in new_filtered):
                st["picker_selected_idx"] = next(
                    i for i, e in enumerate(new_filtered) if e[0] == prev_name
                )
            else:
                st["picker_selected_idx"] = 0
        else:
            cur = st.get("prompt_text")
            st["prompt_text"] = text if cur is None else (str(cur) + text)

    def send_key(self, pane_id: str, key: str) -> None:
        self.sent_events.append((pane_id, "key", key))
        st = self.panes[pane_id]
        p: mod.PaneInfo = st["info"]  # type: ignore[assignment]
        if p.agent == "agy":
            if key == "Enter":
                if str(st.get("prompt", "")).strip() == "> /config" and not st.get("block_config"):
                    st["prompt"] = ">"
                    st["settings_open"] = True
                    st["search_text"] = ""
            elif key == "Right" and st.get("settings_open"):
                if "color" in str(st.get("search_text", "")).lower():
                    ring = st.get("custom_ring") or self.agy_ring
                    idx = ring.index(st["scheme"])
                    st["scheme"] = ring[(idx + 1) % len(ring)]
                    settings_file: Path | None = st.get("settings_file")  # type: ignore[assignment]
                    if settings_file is not None:
                        settings_file.write_text(
                            json.dumps({"colorScheme": st["scheme"]}, indent=2) + "\n",
                            encoding="utf-8",
                        )
            elif key == "Escape":
                if st.get("settings_open"):
                    if st.get("search_text"):
                        st["search_text"] = ""
                    else:
                        st["settings_open"] = False
            elif key == "C-u":
                st["prompt"] = ">"
            return

        # Codex key handling
        if key == "Enter":
            if not st.get("picker_open"):
                if str(st.get("prompt_text") or "").strip() == "/theme" and not st.get("block_theme"):
                    st["prompt_text"] = None
                    st["picker_open"] = True
                    st["picker_query"] = ""
                    entries = self._filtered_codex_entries(st)
                    cur_theme = str(st["theme"])
                    st["picker_selected_idx"] = next(
                        (i for i, e in enumerate(entries) if e[0] == cur_theme), 0
                    )
            else:
                filtered = self._filtered_codex_entries(st)
                if filtered:
                    sel = min(int(st.get("picker_selected_idx", 0)), len(filtered) - 1)
                    st["theme"] = filtered[sel][0]
                    cfg_file: Path | None = st.get("config_file")  # type: ignore[assignment]
                    if cfg_file is not None:
                        cfg_file.write_text(
                            f'[tui]\ntheme = "{st["theme"]}"\n',
                            encoding="utf-8",
                        )
                st["picker_open"] = False
                st["picker_query"] = ""
        elif key == "Down" and st.get("picker_open"):
            filtered = self._filtered_codex_entries(st)
            if filtered:
                st["picker_selected_idx"] = (int(st.get("picker_selected_idx", 0)) + 1) % len(filtered)
        elif key == "Escape":
            if st.get("picker_open"):
                st["picker_open"] = False
                st["picker_query"] = ""
        elif key == "C-u":
            st["prompt_text"] = None


def _make_pane(
    pane_id: str,
    *,
    agent: str = "agy",
    location: str = "0:1.1",
    width: int = 80,
    height: int = 24,
    in_mode: bool = False,
    title: str | None = None,
    launch_theme: str | None = None,
) -> mod.PaneInfo:
    return mod.PaneInfo(
        agent=agent,
        location=location,
        session=location.split(":")[0],
        window_index=location.split(":")[1].split(".")[0],
        pane_index=location.split(".")[1],
        pane_id=pane_id,
        pane_tty=f"ttys{pane_id.lstrip('%')}",
        current_command=agent,
        in_mode=in_mode,
        width=width,
        height=height,
        title=title if title is not None else agent,
        launch_theme=launch_theme,
    )


# ---------------------------------------------------------------------------
# Unit tests: Normalization, Resolution & Discovery
# ---------------------------------------------------------------------------


class NormalizationAndResolutionTests(unittest.TestCase):
    def test_all_sessions_rejects_narrower_scopes(self) -> None:
        for scope in ({"sessions": ["0"]}, {"windows": ["0:1"]}, {"pane_ids": ["%1"]}):
            with self.subTest(scope=scope), self.assertRaisesRegex(mod.TmuxError, "--all-sessions"):
                mod.discover_agent_panes(FakeTmux({}), all_sessions=True, ps_output="", **scope)

    def test_agy_normalize_scheme_exact_and_synonyms(self) -> None:
        for scheme in mod.AGY_CANONICAL_SCHEMES:
            self.assertEqual(mod.normalize_agy_scheme(scheme), scheme)
        self.assertEqual(mod.normalize_agy_scheme("Solarized-Dark"), "solarized dark")
        self.assertEqual(mod.normalize_agy_scheme("SOLARIZED_LIGHT"), "solarized light")
        self.assertEqual(mod.normalize_agy_scheme("tokyo-night"), "tokyo night")
        self.assertEqual(
            mod.normalize_agy_scheme("colorblind_friendly_dark"),
            "colorblind-friendly dark",
        )
        self.assertEqual(mod.normalize_agy_scheme("dark"), "dark")
        self.assertEqual(mod.normalize_agy_scheme("light"), "light")
        with self.assertRaises(ValueError):
            mod.normalize_agy_scheme("monokai")

    def test_codex_normalize_builtin_and_custom_themes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp)
            themes_dir = codex_home / "themes"
            themes_dir.mkdir()
            (themes_dir / "rose-pine-dawn.tmTheme").write_text("<plist/>", encoding="utf-8")
            (themes_dir / "Kanagawa.tmTheme").write_text("<plist/>", encoding="utf-8")

            self.assertEqual(
                mod.normalize_codex_theme("catppuccin-latte", codex_home=codex_home),
                "catppuccin-latte",
            )
            self.assertEqual(
                mod.normalize_codex_theme("ROSE-PINE-DAWN", codex_home=codex_home),
                "rose-pine-dawn",
            )
            self.assertEqual(
                mod.normalize_codex_theme("kanagawa", codex_home=codex_home),
                "Kanagawa",
            )
            with self.assertRaises(ValueError):
                mod.normalize_codex_theme("nonexistent-theme", codex_home=codex_home)
            self.assertEqual(
                mod.normalize_codex_theme(
                    "future-theme", codex_home=codex_home, allow_unlisted=True
                ),
                "future-theme",
            )
            with self.assertRaises(ValueError):
                mod.normalize_codex_theme("bad\nname", codex_home=codex_home, allow_unlisted=True)

    def test_process_matching_agy_and_codex(self) -> None:
        self.assertTrue(mod._is_agy_command_args("agy --model gemini-4-neon-xhigh"))
        self.assertTrue(mod._is_agy_command_args("/Users/u/.local/bin/agy --settings {}"))
        self.assertTrue(mod._is_agy_command_args("/opt/homebrew/bin/python3 /tmp/agy 2"))
        self.assertFalse(mod._is_agy_command_args("python3 scripts/agent_theme.py --check"))
        self.assertFalse(mod._is_agy_command_args("vim agy"))

        self.assertTrue(mod._is_codex_command_args("codex"))
        self.assertTrue(mod._is_codex_command_args("/opt/homebrew/bin/codex --yolo resume 01a2"))
        self.assertTrue(mod._is_codex_command_args("codex -c tui.theme=rose-pine-dawn resume abc"))
        self.assertTrue(mod._is_codex_command_args("node /usr/local/bin/codex --yolo"))
        self.assertFalse(mod._is_codex_command_args("codex exec 'say hi'"))
        self.assertFalse(mod._is_codex_command_args("codex mcp-server"))
        self.assertFalse(mod._is_codex_command_args("/opt/homebrew/bin/codex-code-mode-host"))
        self.assertFalse(mod._is_codex_command_args("python3 scripts/agent_theme.py --agent codex"))

    def test_appearance_and_multi_agent_target_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp)
            (codex_home / "themes").mkdir()
            (codex_home / "themes" / "rose-pine-dawn.tmTheme").write_text("<plist/>", encoding="utf-8")
            (codex_home / "themes" / "kanagawa.tmTheme").write_text("<plist/>", encoding="utf-8")

            # Defaults for both agents
            agents, targets = mod.resolve_agents_and_targets(
                requested_agents=(),
                theme_arg=None,
                appearance_arg="light",
                check_mode=False,
                codex_home=codex_home,
                env={},
            )
            self.assertEqual(agents, ("agy", "codex"))
            self.assertEqual(targets, {"agy": "solarized light", "codex": "catppuccin-latte"})

            # Custom env overrides + auto appearance on macOS
            agents2, targets2 = mod.resolve_agents_and_targets(
                requested_agents=("all",),
                theme_arg=None,
                appearance_arg="auto",
                check_mode=False,
                codex_home=codex_home,
                env={
                    "AGY_DARK_SCHEME": "tokyo-night",
                    "CODEX_DARK_THEME": "kanagawa",
                    "CODEX_LIGHT_THEME": "rose-pine-dawn",
                },
                platform="darwin",
                defaults_reader=lambda: "Dark",
            )
            self.assertEqual(agents2, ("agy", "codex"))
            self.assertEqual(targets2, {"agy": "tokyo night", "codex": "kanagawa"})

            # Auto-infer agent from unambiguous exact --theme
            ag_c, tg_c = mod.resolve_agents_and_targets(
                requested_agents=(),
                theme_arg="rose-pine-dawn",
                appearance_arg=None,
                check_mode=False,
                codex_home=codex_home,
            )
            self.assertEqual(ag_c, ("codex",))
            self.assertEqual(tg_c, {"codex": "rose-pine-dawn"})

            ag_a, tg_a = mod.resolve_agents_and_targets(
                requested_agents=(),
                theme_arg="solarized dark",
                appearance_arg=None,
                check_mode=False,
                codex_home=codex_home,
            )
            self.assertEqual(ag_a, ("agy",))
            self.assertEqual(tg_a, {"agy": "solarized dark"})

            ag_c2, tg_c2 = mod.resolve_agents_and_targets(
                requested_agents=(),
                theme_arg="solarized-dark",
                appearance_arg=None,
                check_mode=False,
                codex_home=codex_home,
            )
            self.assertEqual(ag_c2, ("codex",))
            self.assertEqual(tg_c2, {"codex": "solarized-dark"})

            # Explicit --agent all with codex-only theme must fail cleanly
            with self.assertRaises(ValueError):
                mod.resolve_agents_and_targets(
                    requested_agents=("all",),
                    theme_arg="rose-pine-dawn",
                    appearance_arg=None,
                    check_mode=False,
                    codex_home=codex_home,
                )


# ---------------------------------------------------------------------------
# Unit tests: AGY detection, readiness & state machine
# ---------------------------------------------------------------------------


class AgyTests(unittest.TestCase):
    def test_detect_agy_ansi_theme_truecolor_and_256(self) -> None:
        for use_256 in (False, True):
            for scheme in ("solarized dark", "solarized light", "tokyo night"):
                det = mod.detect_agy_ansi_theme(render_fake_agy_screen(scheme, use_256=use_256))
                self.assertEqual(det.exact, scheme)
            det_dark = mod.detect_agy_ansi_theme(render_fake_agy_screen("dark", use_256=use_256))
            self.assertIsNone(det_dark.exact)
            self.assertEqual(det_dark.candidates, ("dark", "colorblind-friendly dark"))

    def test_agy_readiness_guards(self) -> None:
        pane = _make_pane("%10", agent="agy")
        hist = mod.strip_ansi(
            render_fake_agy_screen(
                "solarized light",
                above=["Settings", "  Search: color", "All done."],
                prompt="> Auto mode: edits & safe commands auto-approved",
            )
        )
        self.assertEqual(mod.classify_agy_readiness(pane, hist).state, "idle")
        self.assertEqual(
            mod.classify_agy_readiness(
                pane, mod.strip_ansi(render_fake_agy_screen("solarized light", settings_open=True))
            ).state,
            "overlay_open",
        )
        self.assertEqual(
            mod.classify_agy_readiness(
                pane,
                mod.strip_ansi(
                    render_fake_agy_screen("solarized light", above=["⣯  Running command..."])
                ),
            ).state,
            "busy",
        )
        self.assertEqual(
            mod.classify_agy_readiness(
                pane, mod.strip_ansi(render_fake_agy_screen("solarized light", prompt="> draft"))
            ).state,
            "has_draft",
        )
        self.assertEqual(
            mod.classify_agy_readiness(_make_pane("%11", agent="agy", in_mode=True), hist).state,
            "copy_mode",
        )
        self.assertEqual(
            mod.classify_agy_readiness(pane, hist, self_pane_id="%10").state,
            "self_pane",
        )

    def test_agy_switch_normal_shared_and_short_clipped(self) -> None:
        p1 = _make_pane("%20", agent="agy")
        tmux = FakeTmux({"%20": {"info": p1, "scheme": "solarized light"}})
        res = mod.switch_agy_pane(tmux, p1, "solarized dark", sleep_fn=lambda _: None)
        self.assertEqual(res["status"], "switched")
        self.assertEqual(tmux.panes["%20"]["scheme"], "solarized dark")
        self.assertFalse(tmux.panes["%20"]["settings_open"])

        # Fast-path already_target sends zero keys
        tmux.sent_events.clear()
        res_idem = mod.switch_agy_pane(tmux, p1, "solarized dark", sleep_fn=lambda _: None)
        self.assertEqual(res_idem["status"], "already_target")
        self.assertEqual(tmux.sent_events, [])

        # Shared ANSI group exact distinction
        p2 = _make_pane("%21", agent="agy")
        tmux2 = FakeTmux({"%21": {"info": p2, "scheme": "dark"}})
        res2 = mod.switch_agy_pane(tmux2, p2, "colorblind-friendly dark", sleep_fn=lambda _: None)
        self.assertEqual(res2["status"], "switched")
        self.assertEqual(tmux2.panes["%21"]["scheme"], "colorblind-friendly dark")

        # Short clipped pane: unique succeeds, ambiguous safely skips
        p_short = _make_pane("%36", agent="agy", width=39, height=7)
        tmux3 = FakeTmux({"%36": {"info": p_short, "scheme": "solarized light"}})
        self.assertEqual(
            mod.switch_agy_pane(tmux3, p_short, "solarized dark", sleep_fn=lambda _: None)["status"],
            "switched",
        )
        res_amb = mod.switch_agy_pane(
            tmux3, p_short, "colorblind-friendly dark", sleep_fn=lambda _: None
        )
        self.assertEqual(res_amb["status"], "skipped")
        self.assertIn("pane_too_short_ambiguous", str(res_amb["reason"]))
        self.assertFalse(tmux3.panes["%36"]["settings_open"])

    def test_agy_narrow_hard_wrap_matching_and_no_seen_collision(self) -> None:
        # Exhaustive check: every scheme truncated at every width >= 1 (with or without ellipsis)
        # must match only itself when paired with its ANSI palette detection.
        for actual in mod.AGY_CANONICAL_SCHEMES:
            det = mod.detect_agy_ansi_theme(render_fake_agy_screen(actual))
            for k in range(1, len(actual) + 1):
                for suffix in ("", "...", "…"):
                    val = actual[:k].strip() + suffix
                    if not val.rstrip(".…"):
                        continue
                    for target in mod.AGY_CANONICAL_SCHEMES:
                        matched = mod.agy_config_value_matches_target(val, target, det)
                        self.assertEqual(
                            matched,
                            actual == target,
                            f"actual={actual!r}, val={val!r}, target={target!r}",
                        )
            # Missing text value falls back to unique ANSI schemes only
            for target in mod.AGY_CANONICAL_SCHEMES:
                expected = actual == target and target in mod.AGY_UNIQUE_ANSI_SCHEMES
                self.assertEqual(
                    mod.agy_config_value_matches_target(None, target, det),
                    expected,
                )

        # Truncated "(overridden ...)" marker is stripped cleanly
        self.assertEqual(mod._clean_agy_config_value("dark (ov"), "dark")
        self.assertEqual(mod._clean_agy_config_value("solarized dark ("), "solarized dark")

        # 28-col narrow pane wraps "> Color Scheme colorblind-friendly ..." to "colorblind-fr"
        # without ellipsis; switching across both colorblind schemes must succeed without
        # premature seen-state collision.
        for start, target in (
            ("solarized light", "solarized dark"),
            ("colorblind-friendly dark", "solarized dark"),
            ("solarized light", "tokyo night"),
            ("dark", "colorblind-friendly dark"),
            ("light", "colorblind-friendly light"),
        ):
            pane = _make_pane("%362", agent="agy", width=28, height=30)
            tmux = FakeTmux(
                {"%362": {"info": pane, "scheme": start, "hard_wrap": True}}
            )
            res = mod.switch_agy_pane(tmux, pane, target, sleep_fn=lambda _: None)
            self.assertEqual(
                res["status"],
                "switched",
                f"narrow switch {start!r} -> {target!r} failed: {res}",
            )
            self.assertEqual(tmux.panes["%362"]["scheme"], target)
            self.assertFalse(tmux.panes["%362"]["settings_open"])


class AgySeasonalBorderTests(unittest.TestCase):
    GRADIENT_DIV = (
        "\x1b[38;2;108;148;26m─────"
        "\x1b[38;2;56;146;44m─"
        "\x1b[38;2;20;150;96m──"
        "\x1b[38;2;15;147;133m─"
        "\x1b[38;2;33;135;190m─"
        "\x1b[38;2;81;121;204m─"
        "\x1b[38;2;139;105;200m───"
        "\x1b[38;2;119;92;197m──"
    )

    EXITED_TC: dict[str, str] = {
        "terminal": "37",
        "light": "38;2;60;64;67",
        "solarized light": "38;2;88;110;117",
        "colorblind-friendly light": "38;2;60;64;67",
        "dark": "38;2;189;193;198",
        "solarized dark": "38;2;147;161;161",
        "colorblind-friendly dark": "38;2;189;193;198",
        "tokyo night": "38;2;154;165;206",
        "adaptive": "37",
    }

    EXITED_256: dict[str, str] = {
        "terminal": "37",
        "light": "38;5;238",
        "solarized light": "38;5;60",
        "colorblind-friendly light": "38;5;238",
        "dark": "38;5;146",
        "solarized dark": "38;5;109",
        "colorblind-friendly dark": "38;5;146",
        "tokyo night": "38;5;110",
        "adaptive": "37",
    }

    PALETTES_256: dict[str, tuple[str, str]] = {
        "terminal": ("90", "94"),
        "light": ("38;5;253", "38;5;69"),
        "solarized light": ("38;5;254", "38;5;32"),
        "colorblind-friendly light": ("38;5;253", "38;5;69"),
        "dark": ("38;5;238", "38;5;111"),
        "solarized dark": ("38;5;23", "38;5;32"),
        "colorblind-friendly dark": ("38;5;238", "38;5;111"),
        "tokyo night": ("38;5;239", "38;5;111"),
        "adaptive": ("90", "94"),
    }

    def _render_seasonal(
        self,
        scheme: str,
        *,
        use_256: bool = False,
        include_swarm_div: bool = False,
        include_exited: bool = False,
        exited_wrapped: bool = False,
        settings_open: bool = False,
        search_div_len: int = 20,
        search_text: str = "color",
        display_val: str | None = None,
        prompt_sgr_override: str | None = None,
        above_extra: list[str] | None = None,
    ) -> str:
        div_sgr, prompt_sgr = (self.PALETTES_256 if use_256 else AGY_PALETTES_TC)[scheme]
        if prompt_sgr_override is not None:
            prompt_sgr = prompt_sgr_override
        exited_sgr = (self.EXITED_256 if use_256 else self.EXITED_TC)[scheme]
        lines: list[str] = list(above_extra or [])
        if include_exited:
            msg = "Exited /config" if exited_wrapped else "Exited /config command"
            lines.append(f"\x1b[1m\x1b[{prompt_sgr}m> /config\x1b[0m")
            lines.append(f"\x1b[1m\x1b[{prompt_sgr}m  ⎿  \x1b[0m\x1b[{exited_sgr}m{msg}\x1b[39m")
        lines.append(self.GRADIENT_DIV)
        lines.append(f"\x1b[{prompt_sgr}m>\x1b[39m")
        lines.append(self.GRADIENT_DIV)
        if settings_open:
            lines.append("Settings")
            lines.append("")
            lines.append(f"  Search: {search_text}")
            lines.append(f"          \x1b[{div_sgr}m" + ("─" * search_div_len) + "\x1b[39m")
            lines.append("")
            val = scheme if display_val is None else display_val
            lines.append(f"> Color Scheme {val}")
        else:
            if include_swarm_div:
                lines.append("  ● Swarm(demo)  Done")
                lines.append(f"\x1b[{div_sgr}m" + ("─" * 40) + "\x1b[39m")
            lines.append("  ~  Gemini Neon xhigh  ctx 10%")
        return "\n".join(lines)

    def test_extract_monochrome_fg_color_rejects_gradients_and_bg(self) -> None:
        self.assertEqual(mod.extract_monochrome_fg_color(self.GRADIENT_DIV), "")
        self.assertEqual(mod.extract_monochrome_fg_color("─" * 20), "")
        self.assertEqual(
            mod.extract_monochrome_fg_color("\x1b[38;2;238;232;213m──────────\x1b[39m"),
            "38;2;238;232;213",
        )
        # Background RGB bytes 30/31/32 must not be mistaken for ANSI fg codes 30-37.
        self.assertEqual(
            mod.extract_monochrome_fg_color("\x1b[48;2;30;31;32m──────────\x1b[49m"),
            "",
        )

    def test_detect_seasonal_via_search_divider_swarm_divider_and_exited_line(self) -> None:
        for use_256 in (False, True):
            for scheme in mod.AGY_CANONICAL_SCHEMES:
                # 1. /config Search underline works even in very narrow panes (8 dashes)
                det_search = mod.detect_agy_ansi_theme(
                    self._render_seasonal(
                        scheme, use_256=use_256, settings_open=True, search_div_len=8
                    )
                )
                # 2. Swarm bottom monochrome divider
                det_swarm = mod.detect_agy_ansi_theme(
                    self._render_seasonal(scheme, use_256=use_256, include_swarm_div=True)
                )
                # 3. Full and wrapped Exited /config status line
                det_exit = mod.detect_agy_ansi_theme(
                    self._render_seasonal(scheme, use_256=use_256, include_exited=True)
                )
                det_wrap = mod.detect_agy_ansi_theme(
                    self._render_seasonal(
                        scheme, use_256=use_256, include_exited=True, exited_wrapped=True
                    )
                )
                for label, det in (
                    ("search", det_search),
                    ("swarm", det_swarm),
                    ("exit", det_exit),
                    ("wrap", det_wrap),
                ):
                    if scheme in mod.AGY_UNIQUE_ANSI_SCHEMES:
                        self.assertEqual(det.exact, scheme, f"{label} 256={use_256} {scheme}: {det}")
                    else:
                        self.assertIsNone(det.exact, f"{label} 256={use_256} {scheme}: {det}")
                        self.assertIn(scheme, det.candidates, f"{label} 256={use_256} {scheme}: {det}")

        # Cross-context disambiguation: 38;2;60;64;67 / 38;5;238 means light family on
        # "Exited /config" but dark family on dividers.
        self.assertEqual(
            mod.detect_agy_ansi_theme(
                self._render_seasonal("light", include_exited=True)
            ).candidates,
            ("light", "colorblind-friendly light"),
        )
        self.assertEqual(
            mod.detect_agy_ansi_theme(
                self._render_seasonal("dark", include_swarm_div=True)
            ).candidates,
            ("dark", "colorblind-friendly dark"),
        )

        # Prompt-only fallback narrows family without setting exact.
        det_prompt_only = mod.detect_agy_ansi_theme(self._render_seasonal("solarized light"))
        self.assertIsNone(det_prompt_only.exact)
        self.assertEqual(det_prompt_only.candidates, ("solarized dark", "solarized light"))

        # Quoted text without `⎿` prefix must not be mistaken for Exited /config.
        det_quoted = mod.detect_agy_ansi_theme(
            self._render_seasonal(
                "solarized light",
                above_extra=["\x1b[38;2;147;161;161mExited /config command\x1b[39m"],
            )
        )
        self.assertIsNone(det_quoted.exact)

        # Contradicting prompt and Exited /config colors produce empty candidates.
        det_conflict = mod.detect_agy_ansi_theme(
            self._render_seasonal(
                "solarized dark",
                include_exited=True,
                prompt_sgr_override="38;2;138;180;248",
            )
        )
        self.assertIsNone(det_conflict.exact)
        self.assertEqual(det_conflict.candidates, ())

    def test_seasonal_switch_narrow_and_missing_post_exit(self) -> None:
        # Simulate a narrow 21x31 winter-2026 pane with hard-clipped "solari" in /config
        # and no visible Exited /config line after closing (e.g. pushed off-screen by banner).
        order = list(mod.AGY_CANONICAL_SCHEMES)
        state = {"scheme": "solarized dark", "open": False, "search": ""}
        owner = self

        class SeasonalTmux:
            def capture_pane(self, pane_id: str, *, ansi: bool = False) -> str:
                txt = owner._render_seasonal(
                    state["scheme"],
                    settings_open=state["open"],
                    search_text=state["search"],
                    search_div_len=11,
                    display_val=state["scheme"][:6],
                )
                return txt if ansi else mod.strip_ansi(txt)

            def send_literal(self, pane_id: str, text: str) -> None:
                if state["open"]:
                    state["search"] += text

            def send_key(self, pane_id: str, key: str) -> None:
                if key == "Enter" and not state["open"]:
                    state["open"] = True
                elif key == "Right" and state["open"]:
                    idx = order.index(state["scheme"])
                    state["scheme"] = order[(idx + 1) % len(order)]
                elif key == "Escape":
                    if state["search"]:
                        state["search"] = ""
                    else:
                        state["open"] = False

        pane = _make_pane("%35", agent="agy", width=21, height=31)
        res = mod.switch_agy_pane(SeasonalTmux(), pane, "solarized light", sleep_fn=lambda _: None)
        self.assertEqual(res["status"], "switched", res)
        self.assertEqual(state["scheme"], "solarized light")

        # Post-verify still rejects a contradicting post-close Exited /config color even
        # when the open /config frame matched target_scheme.
        open_det = mod.detect_agy_ansi_theme(
            self._render_seasonal("solarized light", settings_open=True, search_div_len=11)
        )

        class ContradictTmux:
            def capture_pane(self, pane_id: str, *, ansi: bool = False) -> str:
                txt = owner._render_seasonal("solarized dark", include_exited=True)
                return txt if ansi else mod.strip_ansi(txt)

        ok, _, err = mod._post_verify_agy_pane(
            ContradictTmux(),
            "%35",
            "solarized light",
            closed_ok=True,
            verified_open_det=open_det,
        )
        self.assertFalse(ok)
        self.assertIn("ANSI post-check mismatch", err)


# ---------------------------------------------------------------------------
# Unit tests: Codex detection, readiness & state machine
# ---------------------------------------------------------------------------


class CodexTests(unittest.TestCase):
    def test_detect_terminal_bg_and_status_palette(self) -> None:
        light_cap = render_fake_codex_screen("rose-pine-dawn", bg_mode="light")
        self.assertEqual(mod.detect_codex_terminal_bg(light_cap), "light")
        self.assertEqual(len(mod.extract_codex_status_palette(light_cap)), 4)

        dark_cap = render_fake_codex_screen("kanagawa", bg_mode="dark")
        self.assertEqual(mod.detect_codex_terminal_bg(dark_cap), "dark")

        unprobed_cap = render_fake_codex_screen("kanagawa", bg_mode="unprobed")
        self.assertEqual(mod.detect_codex_terminal_bg(unprobed_cap), "unprobed")
        self.assertEqual(len(mod.extract_codex_status_palette(unprobed_cap)), 4)

    def test_codex_readiness_guards_and_no_false_positives(self) -> None:
        pane = _make_pane("%50", agent="codex", title="日常开发")

        # Idle light-term and unprobed, including directory named ~/Working (must NOT false-trigger busy!)
        idle_light = render_fake_codex_screen(
            "kanagawa",
            bg_mode="light",
            above=["Select Syntax Theme", "done."],
            status_cwd="~/Working",
            run_state="Ready",
        )
        self.assertEqual(mod.classify_codex_readiness(pane, idle_light).state, "idle")

        # Custom dim placeholder must still count as idle
        custom_ph = render_fake_codex_screen(
            "kanagawa", bg_mode="unprobed", placeholder="Summarize my open PRs"
        )
        self.assertEqual(mod.classify_codex_readiness(pane, custom_ph).state, "idle")

        # Busy signals: status run-state, title spinner, Action Required, esc to interrupt
        busy_status = render_fake_codex_screen("kanagawa", run_state="Thinking")
        self.assertEqual(mod.classify_codex_readiness(pane, busy_status).state, "busy")

        spinner_pane = _make_pane("%51", agent="codex", title="⠹ 正在排查问题")
        self.assertEqual(mod.classify_codex_readiness(spinner_pane, idle_light).state, "busy")

        approval_pane = _make_pane("%52", agent="codex", title="[ ! ] Action Required | 任务")
        self.assertEqual(mod.classify_codex_readiness(approval_pane, idle_light).state, "busy")

        esc_busy = render_fake_codex_screen(
            "kanagawa", above=["• Working (12s • esc to interrupt)"]
        )
        self.assertEqual(mod.classify_codex_readiness(pane, esc_busy).state, "busy")

        # Drafts: single-line non-dim and multi-line draft
        draft_single = render_fake_codex_screen("kanagawa", prompt_text="fix the parser")
        self.assertEqual(mod.classify_codex_readiness(pane, draft_single).state, "has_draft")

        draft_multi = render_fake_codex_screen(
            "kanagawa", bg_mode="unprobed", extra_composer_lines=["  second line of draft"]
        )
        self.assertEqual(mod.classify_codex_readiness(pane, draft_multi).state, "has_draft")

        # Open overlay & copy-mode & self-pane
        picker_open = render_fake_codex_screen("kanagawa", picker_open=True)
        self.assertEqual(mod.classify_codex_readiness(pane, picker_open).state, "overlay_open")
        self.assertEqual(
            mod.classify_codex_readiness(
                _make_pane("%53", agent="codex", in_mode=True), idle_light
            ).state,
            "copy_mode",
        )
        self.assertEqual(
            mod.classify_codex_readiness(pane, idle_light, self_pane_id="%50").state,
            "self_pane",
        )

    def test_parse_codex_picker_selected_wide_narrow_and_collisions(self) -> None:
        wide_cap = mod.strip_ansi(
            render_fake_codex_screen(
                "kanagawa",
                width=120,
                picker_open=True,
                picker_query="rose-pine-dawn",
                picker_selected_idx=0,
            )
        )
        name, is_cur, trunc = mod.parse_codex_picker_selected(wide_cap)
        self.assertEqual(name, "rose-pine-dawn")
        self.assertFalse(is_cur)
        self.assertFalse(trunc)

        cur_cap = mod.strip_ansi(
            render_fake_codex_screen(
                "kanagawa",
                width=120,
                picker_open=True,
                picker_selected_idx=4,
            )
        )
        name2, is_cur2, _ = mod.parse_codex_picker_selected(cur_cap)
        self.assertEqual(name2, "kanagawa")
        self.assertTrue(is_cur2)

        narrow_cap = mod.strip_ansi(
            render_fake_codex_screen(
                "kanagawa",
                width=20,
                picker_open=True,
                picker_query="rose-pine-dawn",
                picker_selected_idx=0,
            )
        )
        name3, _, trunc3 = mod.parse_codex_picker_selected(narrow_cap)
        self.assertTrue(trunc3)
        self.assertEqual(name3, "rose-pine-dawn")
        self.assertTrue(
            mod.codex_picker_row_matches(
                name3,
                "rose-pine-dawn",
                truncated=trunc3,
                available_themes=["kanagawa", "rose-pine-dawn", "github"],
                pane_width=20,
            )
        )

        # Ultra-narrow truncation mid-name ("› rose-pine-d…")
        ultra_narrow = mod.strip_ansi(
            render_fake_codex_screen(
                "kanagawa",
                width=14,
                picker_open=True,
                picker_query="rose-pine-dawn",
                picker_selected_idx=0,
            )
        )
        name4, _, trunc4 = mod.parse_codex_picker_selected(ultra_narrow)
        self.assertTrue(trunc4)
        self.assertTrue(
            mod.codex_picker_row_matches(
                name4,
                "rose-pine-dawn",
                truncated=trunc4,
                available_themes=["kanagawa", "rose-pine-dawn", "github"],
                pane_width=14,
            )
        )

    def test_codex_switch_ignores_messages_above_the_current_picker(self) -> None:
        histories = [
            ["› Can you check the output?", "  Done."],
            ["› rose-pine-dawn (current)"],
            ["  Select Syntax Theme", "› rose-pine-dawn (current)", "  enter select · esc back"],
            ["› Why does /theme say no matches?", "  no matches"],
        ]
        for history in histories:
            with self.subTest(history=history):
                pane = _make_pane("%55", agent="codex", width=150, height=29)
                state = {"info": pane, "theme": "kanagawa", "above": history}
                tmux = FakeTmux({"%55": state})
                result = mod.switch_codex_pane(
                    tmux, pane, "rose-pine-dawn", available_themes=["kanagawa", "rose-pine-dawn"],
                    palette_cache={}, sleep_fn=lambda _: None,
                )
                self.assertEqual(result["status"], "switched", result)
                self.assertEqual(result["before_theme"], "kanagawa")
                self.assertEqual(state["theme"], "rose-pine-dawn")
                self.assertFalse(state["picker_open"])
                self.assertEqual(tmux.sent_events.count(("%55", "literal", "/theme")), 1)

    def test_codex_picker_needs_one_visible_selection_inside_the_panel(self) -> None:
        history = "› rose-pine-dawn (current)\n"
        footer = "\n  enter select · esc back"
        for body in (
            "  Select Syntax Theme\n  rose-pine-dawn",
            "  Select Syntax Theme\n› github\n› rose-pine-dawn",
            "  Select Model\n› github",
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    mod.parse_codex_picker_selected(history + body + footer),
                    (None, False, False),
                )
        # The selection can be above the last 18 visible lines on tall terminals.
        tall = "  Select Syntax Theme\n  Type to filter themes...\n› github (current)\n"
        tall += "  other\n" * 24
        self.assertEqual(mod.parse_codex_picker_selected(tall + footer), ("github", True, False))

    def test_codex_clipped_list_does_not_confirm_a_message_matching_the_target(self) -> None:
        pane = _make_pane("%56", agent="codex", height=8)
        state = {
            "info": pane, "theme": "kanagawa",
            "above": ["› rose-pine-dawn"], "clip_picker_rows": True,
        }
        tmux = FakeTmux({"%56": state})
        result = mod.switch_codex_pane(
            tmux, pane, "rose-pine-dawn", available_themes=["kanagawa", "rose-pine-dawn"],
            palette_cache={}, allow_temp_resize=False, sleep_fn=lambda _: None,
        )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(state["theme"], "kanagawa")
        self.assertFalse(state["picker_open"])
        self.assertEqual(tmux.sent_events.count(("%56", "key", "Enter")), 1)

    def test_codex_dropped_command_cannot_be_echoed_by_history(self) -> None:
        pane = _make_pane("%57", agent="codex", width=100)
        state = {"info": pane, "theme": "kanagawa", "above": ["› /theme"]}
        tmux = FakeTmux({"%57": state})
        tmux.send_literal = lambda *_: None
        result = mod.switch_codex_pane(
            tmux, pane, "github", available_themes=["kanagawa", "github"],
            palette_cache={}, timeout=0.01, sleep_fn=lambda _: None,
        )
        self.assertEqual(result["status"], "failed")
        self.assertNotIn(("%57", "key", "Enter"), tmux.sent_events)

    def test_codex_does_not_send_keys_if_the_picker_disappears_after_filtering(self) -> None:
        pane = _make_pane("%58", agent="codex", width=120)
        state = {"info": pane, "theme": "kanagawa", "above": ["› github"]}
        tmux = FakeTmux({"%58": state})

        def close_after_filter(_delay: float) -> None:
            if state.get("picker_query") == "github":
                state["picker_open"] = False
                state["prompt_text"] = "new draft"

        result = mod.switch_codex_pane(
            tmux, pane, "github", available_themes=["kanagawa", "github"],
            palette_cache={}, sleep_fn=close_after_filter,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(tmux.sent_events[-1], ("%58", "literal", "github"))
        self.assertEqual(state["prompt_text"], "new draft")
        self.assertEqual(state["theme"], "kanagawa")

    def test_codex_switch_substring_collision_and_palette_cache(self) -> None:
        avail = [
            "base16",
            "base16-256",
            "catppuccin-latte",
            "catppuccin-mocha",
            "github",
            "inspired-github",
            "kanagawa",
            "rose-pine-dawn",
        ]
        # Pane 1 starts on inspired-github; searching "github" keeps inspired-github selected first!
        p1 = _make_pane("%60", agent="codex", width=100, height=24)
        tmux = FakeTmux({"%60": {"info": p1, "theme": "inspired-github", "bg_mode": "light"}})
        cache: dict[tuple[str, tuple[str, ...]], str] = {}

        res = mod.switch_codex_pane(
            tmux, p1, "github", available_themes=avail, palette_cache=cache, sleep_fn=lambda _: None
        )
        self.assertEqual(res["status"], "switched")
        self.assertEqual(res["before_theme"], "inspired-github")
        self.assertEqual(res["after_theme"], "github")
        self.assertEqual(tmux.panes["%60"]["theme"], "github")
        self.assertFalse(tmux.panes["%60"]["picker_open"])

        # Pane 2 is busy but shares the exact confirmed >=3-color github palette -> already_target with 0 keys!
        p2 = _make_pane("%61", agent="codex", width=100, height=24, title="⠹ busy task")
        tmux.panes["%61"] = {
            "info": p2,
            "theme": "github",
            "bg_mode": "light",
            "run_state": "Working",
        }
        tmux.sent_events.clear()
        res2 = mod.switch_codex_pane(
            tmux, p2, "github", available_themes=avail, palette_cache=cache, sleep_fn=lambda _: None
        )
        self.assertEqual(res2["status"], "already_target")
        self.assertEqual(tmux.sent_events, [])

        # Pane 3 already on target with empty cache -> opens /theme, sees (current), presses Escape (no config write)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            orig_toml = '[tui]\ntheme = "kanagawa"\n'
            cfg.write_text(orig_toml, encoding="utf-8")
            p3 = _make_pane("%62", agent="codex", width=100, height=24)
            tmux3 = FakeTmux(
                {"%62": {"info": p3, "theme": "rose-pine-dawn", "bg_mode": "light", "config_file": cfg}}
            )
            res3 = mod.switch_codex_pane(
                tmux3, p3, "rose-pine-dawn", available_themes=avail, palette_cache={}, sleep_fn=lambda _: None
            )
            self.assertEqual(res3["status"], "already_target")
            self.assertEqual(cfg.read_text(encoding="utf-8"), orig_toml)

    def test_codex_no_matches_and_clipped_pane_cancel_cleanly(self) -> None:
        avail = ["kanagawa", "rose-pine-dawn"]
        p1 = _make_pane("%70", agent="codex")
        tmux = FakeTmux({"%70": {"info": p1, "theme": "kanagawa"}})
        res = mod.switch_codex_pane(
            tmux, p1, "nonexistent", available_themes=avail, palette_cache={}, sleep_fn=lambda _: None
        )
        self.assertEqual(res["status"], "failed")
        self.assertIn("theme_not_found", str(res["reason"]))
        self.assertFalse(tmux.panes["%70"]["picker_open"])
        self.assertEqual(tmux.panes["%70"]["theme"], "kanagawa")

        p2 = _make_pane("%71", agent="codex", height=4)
        tmux2 = FakeTmux({"%71": {"info": p2, "theme": "kanagawa", "clip_picker_rows": True}})
        res2 = mod.switch_codex_pane(
            tmux2, p2, "rose-pine-dawn", available_themes=avail, palette_cache={}, sleep_fn=lambda _: None
        )
        self.assertEqual(res2["status"], "skipped")
        self.assertIn("pane_too_short_unverifiable", str(res2["reason"]))
        self.assertFalse(tmux2.panes["%71"]["picker_open"])

    def test_preserve_settings_restores_both_agy_and_codex_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            agy_settings = tmp / "settings.json"
            orig_agy = '{\n  "colorScheme": "solarized light"\n}\n'
            agy_settings.write_text(orig_agy, encoding="utf-8")

            codex_home = tmp / "codex"
            (codex_home / "themes").mkdir(parents=True)
            (codex_home / "themes" / "rose-pine-dawn.tmTheme").write_text("<plist/>", encoding="utf-8")
            (codex_home / "themes" / "kanagawa.tmTheme").write_text("<plist/>", encoding="utf-8")
            codex_cfg = codex_home / "config.toml"
            orig_codex = '[tui]\ntheme = "kanagawa"\n'
            codex_cfg.write_text(orig_codex, encoding="utf-8")

            p_agy = _make_pane("%80", agent="agy", location="0:1.1")
            p_codex = _make_pane("%81", agent="codex", location="0:1.2", width=100)
            fake_tmux = FakeTmux(
                {
                    "%80": {"info": p_agy, "scheme": "solarized light", "settings_file": agy_settings},
                    "%81": {"info": p_codex, "theme": "kanagawa", "config_file": codex_cfg},
                }
            )
            orig_tmux_cls = mod.TmuxClient
            orig_sleep = mod.time.sleep
            orig_env = {k: os.environ.get(k) for k in ("AGY_DARK_SCHEME", "CODEX_DARK_THEME", "CODEX_LIGHT_THEME")}
            try:
                mod.TmuxClient = lambda **kwargs: fake_tmux  # type: ignore[assignment]
                mod.time.sleep = lambda _: None
                os.environ["AGY_DARK_SCHEME"] = "solarized dark"
                os.environ["CODEX_LIGHT_THEME"] = "rose-pine-dawn"
                os.environ["CODEX_DARK_THEME"] = "rose-pine-dawn"
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = mod.main(
                        [
                            "--appearance",
                            "dark",
                            "--session",
                            "0",
                            "--preserve-settings",
                            "--agy-settings-path",
                            str(agy_settings),
                            "--codex-home",
                            str(codex_home),
                            "--json",
                        ]
                    )
            finally:
                mod.TmuxClient = orig_tmux_cls
                mod.time.sleep = orig_sleep
                for k, v in orig_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["counts"]["switched"], 2)
            self.assertTrue(payload["config_files"]["agy"]["restored"])
            self.assertTrue(payload["config_files"]["codex"]["restored"])
            self.assertEqual(agy_settings.read_text(encoding="utf-8"), orig_agy)
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), orig_codex)


# ---------------------------------------------------------------------------
# Isolated live-tmux end-to-end tests (both fake agy and fake codex)
# ---------------------------------------------------------------------------


class LiveTmuxEndToEndTests(unittest.TestCase):
    """End-to-end test against an isolated tmux server with minimal fake agy & codex TUIs."""

    @unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
    def test_numeric_session_and_exact_name_matching(self) -> None:
        tmux = mod.TmuxClient(socket_name=f"aipane-theme-scope-{os.getpid()}")
        try:
            # Both sessions have a window 0. A bare target "0" can select it in "other".
            panes = []
            for name in ("0", "other"):
                result = tmux.run([
                    "-f", "/dev/null", "new-session", "-d", "-s", name,
                    "-P", "-F", "#{pane_id} #{pane_tty}", "cat",
                ])
                panes.append(result.stdout.split())
            first_id = panes[0][0]
            ps_output = "\n".join(f"{tty} agy" for _, tty in panes)

            for scope in ({"sessions": ["0"]}, {"self_pane_id": first_id}):
                with self.subTest(scope=scope):
                    desc, found = mod.discover_agent_panes(tmux, ps_output=ps_output, **scope)
                    self.assertEqual(desc, "session:0")
                    self.assertEqual([p.pane_id for p in found], [first_id])

            for invalid in ("oth", "", "0:0"):
                with self.subTest(invalid=invalid), self.assertRaises(mod.TmuxError):
                    mod.discover_agent_panes(tmux, sessions=[invalid], ps_output=ps_output)
            _, found = mod.discover_agent_panes(tmux, all_sessions=True, ps_output=ps_output)
            self.assertEqual({p.pane_id for p in found}, {pid for pid, _ in panes})
        finally:
            tmux.run(["kill-server"], check=False)

    def test_live_tmux_multi_agent_check_switch_and_idempotency(self) -> None:
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed")

        fake_agy_src = textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os, select, sys, termios, tty

            SCHEMES = [
                ("terminal", "90", "94"),
                ("light", "38;5;253", "38;5;69"),
                ("solarized light", "38;5;254", "38;5;32"),
                ("colorblind-friendly light", "38;5;253", "38;5;69"),
                ("dark", "38;5;238", "38;5;111"),
                ("solarized dark", "38;5;23", "38;5;32"),
                ("colorblind-friendly dark", "38;5;238", "38;5;111"),
                ("tokyo night", "38;5;239", "38;5;111"),
                ("adaptive", "90", "94"),
            ]
            idx = int(sys.argv[1]) if len(sys.argv) > 1 else 2
            short_mode = (len(sys.argv) > 2 and sys.argv[2] == "short")
            prompt_buf = ""
            settings_open = False
            search_buf = ""

            def render():
                name, div_c, p_c = SCHEMES[idx]
                w = 38 if short_mode else 76
                div = f"\\x1b[{div_c}m" + ("─" * w) + "\\x1b[39m"
                p_line = f"\\x1b[{p_c}m>{(' ' + prompt_buf) if prompt_buf else ''}\\x1b[39m"
                lines = ["  ready.", div, p_line, div]
                if settings_open:
                    if short_mode:
                        lines.append("Settings")
                    else:
                        lines.append("Settings")
                        lines.append("")
                        lines.append(f"  Search: {search_buf}")
                        lines.append("          ────────────────────")
                        lines.append("")
                        if "color".startswith(search_buf.lower()) and search_buf:
                            lines.append(f"> Color Scheme {name}")
                        else:
                            lines.append("> Agent Mode                   auto")
                else:
                    lines.append("  ~  Neon xhigh")
                sys.stdout.write("\\x1b[2J\\x1b[H" + "\\r\\n".join(lines))
                sys.stdout.flush()

            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                render()
                while True:
                    r, _, _ = select.select([fd], [], [], 0.2)
                    if not r:
                        continue
                    ch = os.read(fd, 16)
                    if not ch or ch == b"\\x03":
                        break
                    i = 0
                    while i < len(ch):
                        if ch[i:i+3] == b"\\x1b[C":
                            if settings_open and "color" in search_buf.lower():
                                idx = (idx + 1) % len(SCHEMES)
                            i += 3
                        elif ch[i:i+1] == b"\\x1b":
                            if settings_open:
                                if search_buf:
                                    search_buf = ""
                                else:
                                    settings_open = False
                            i += 1
                        elif ch[i:i+1] in (b"\\r", b"\\n"):
                            if not settings_open and prompt_buf.strip() == "/config":
                                prompt_buf = ""
                                settings_open = True
                                search_buf = ""
                            i += 1
                        else:
                            c = ch[i:i+1].decode("utf-8", errors="ignore")
                            if settings_open:
                                search_buf += c
                            else:
                                prompt_buf += c
                            i += 1
                    render()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            """
        )

        fake_codex_src = textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os, select, sys, termios, tty

            THEMES = [
                ("catppuccin-latte", False, ("64;160;43", "30;102;245", "210;15;57", "108;111;133")),
                ("catppuccin-mocha", False, ("166;227;161", "137;180;250", "243;139;168", "166;173;200")),
                ("github", False, ("30;90;150", "40;110;60", "150;50;70", "90;90;90")),
                ("inspired-github", False, ("35;95;155", "45;115;65", "155;55;75", "95;95;95")),
                ("kanagawa", True, ("90;118;112", "99;119;75", "171;87;97", "113;112;105")),
                ("rose-pine-dawn", True, ("76;119;128", "147;104;45", "47;102;125", "112;110;133")),
            ]
            current = sys.argv[1] if len(sys.argv) > 1 else "kanagawa"
            cfg_path = sys.argv[2] if len(sys.argv) > 2 else ""
            prompt_buf = ""
            picker_open = False
            query = ""
            sel_idx = 0

            def filtered():
                q = query.lower()
                return [t for t in THEMES if (not q or q in t[0].lower())]

            def palette_of(name):
                for t in THEMES:
                    if t[0] == name:
                        return t[2]
                return ("100;100;100", "110;110;110", "120;120;120", "130;130;130")

            def render():
                if picker_open:
                    items = filtered()
                    lines = [
                        "› An earlier message containing no matches",
                        "  Select Syntax Theme",
                        "  Custom .tmTheme files can be added to the ~/.codex/themes directory.",
                        "",
                        f"  {query or 'Type to filter themes...'}",
                    ]
                    if not items:
                        lines.append("  no matches")
                    else:
                        idx = min(sel_idx, len(items) - 1)
                        for i, (name, is_custom, _) in enumerate(items):
                            pref = "› " if i == idx else "  "
                            lbl = name + (" (custom)" if is_custom else "") + (" (current)" if name == current else "")
                            lines.append(f"{pref}{lbl:<36}  32 + fn summarize(users)")
                    lines.append("  enter select · esc back")
                else:
                    c1, c2, c3, c4 = palette_of(current)
                    bg = "\\x1b[48;2;240;234;227m"
                    p_str = (
                        f"\\x1b[1m›\\x1b[0m{bg} \\x1b[2mAsk Codex to do anything\\x1b[0m{bg}"
                        if not prompt_buf
                        else f"\\x1b[1m›\\x1b[0m{bg} {prompt_buf}"
                    )
                    lines = [
                        "  done.",
                        "",
                        bg,
                        p_str,
                        "",
                        f"\\x1b[49m  \\x1b[38;2;{c1}mGPT-6.2-Astra max\\x1b[39m · \\x1b[38;2;{c2}m~\\x1b[39m · \\x1b[38;2;{c3}mReady\\x1b[39m · \\x1b[38;2;{c4}m0.175.0\\x1b[39m",
                        "  ← for agents · ? for shortcuts",
                    ]
                sys.stdout.write("\\x1b[2J\\x1b[H" + "\\r\\n".join(lines))
                sys.stdout.flush()

            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                render()
                while True:
                    r, _, _ = select.select([fd], [], [], 0.2)
                    if not r:
                        continue
                    ch = os.read(fd, 32)
                    if not ch or ch == b"\\x03":
                        break
                    i = 0
                    while i < len(ch):
                        if ch[i:i+3] == b"\\x1b[B":
                            items = filtered()
                            if picker_open and items:
                                sel_idx = (sel_idx + 1) % len(items)
                            i += 3
                        elif ch[i:i+1] == b"\\x1b":
                            if picker_open:
                                picker_open = False
                                query = ""
                            i += 1
                        elif ch[i:i+1] in (b"\\r", b"\\n"):
                            if not picker_open:
                                if prompt_buf.strip() == "/theme":
                                    prompt_buf = ""
                                    picker_open = True
                                    query = ""
                                    items = filtered()
                                    sel_idx = next((k for k, t in enumerate(items) if t[0] == current), 0)
                            else:
                                items = filtered()
                                if items:
                                    current = items[min(sel_idx, len(items) - 1)][0]
                                    if cfg_path:
                                        with open(cfg_path, "w", encoding="utf-8") as fh:
                                            fh.write(f'[tui]\\ntheme = "{current}"\\n')
                                picker_open = False
                                query = ""
                            i += 1
                        else:
                            c = ch[i:i+1].decode("utf-8", errors="ignore")
                            if picker_open:
                                prev_items = filtered()
                                prev_name = prev_items[sel_idx][0] if prev_items and sel_idx < len(prev_items) else None
                                query += c
                                new_items = filtered()
                                if prev_name and any(t[0] == prev_name for t in new_items):
                                    sel_idx = next(k for k, t in enumerate(new_items) if t[0] == prev_name)
                                else:
                                    sel_idx = 0
                            else:
                                prompt_buf += c
                            i += 1
                    render()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            """
        )

        sock = f"aipane-agent-theme-test-{os.getpid()}"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fake_agy = tmp / "agy"
            fake_agy.write_text(fake_agy_src, encoding="utf-8")
            fake_agy.chmod(0o755)

            fake_codex = tmp / "codex"
            fake_codex.write_text(fake_codex_src, encoding="utf-8")
            fake_codex.chmod(0o755)

            fake_agy_settings = tmp / "settings.json"
            fake_agy_settings.write_text('{"colorScheme": "solarized light"}\n', encoding="utf-8")

            fake_codex_home = tmp / "codex_home"
            (fake_codex_home / "themes").mkdir(parents=True)
            (fake_codex_home / "themes" / "kanagawa.tmTheme").write_text("<plist/>", encoding="utf-8")
            (fake_codex_home / "themes" / "rose-pine-dawn.tmTheme").write_text("<plist/>", encoding="utf-8")
            fake_codex_cfg = fake_codex_home / "config.toml"
            fake_codex_cfg.write_text('[tui]\ntheme = "kanagawa"\n', encoding="utf-8")

            try:
                subprocess.run(["tmux", "-L", sock, "kill-server"], stderr=subprocess.DEVNULL)
                # Window 0: two agy panes (normal + 7-row short)
                subprocess.check_call(
                    [
                        "tmux", "-f", "/dev/null", "-L", sock,
                        "new-session", "-d", "-s", "demo", "-x", "100", "-y", "26",
                        str(fake_agy), "2",
                    ]
                )
                subprocess.check_call(
                    [
                        "tmux", "-L", sock, "split-window", "-t", "demo:0", "-v", "-l", "7",
                        str(fake_agy), "2", "short",
                    ]
                )
                # Window 1: two codex panes (kanagawa + inspired-github)
                subprocess.check_call(
                    [
                        "tmux", "-L", sock, "new-window", "-t", "demo",
                        str(fake_codex), "kanagawa", str(fake_codex_cfg),
                    ]
                )
                subprocess.check_call(
                    [
                        "tmux", "-L", sock, "split-window", "-t", "demo:1", "-v",
                        str(fake_codex), "inspired-github", str(fake_codex_cfg),
                    ]
                )

                # Wait until all 4 panes render initial prompts.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    c_agy = [
                        subprocess.check_output(
                            ["tmux", "-L", sock, "capture-pane", "-p", "-t", f"demo:0.{i}"], text=True
                        )
                        for i in (0, 1)
                    ]
                    c_codex = [
                        subprocess.check_output(
                            ["tmux", "-L", sock, "capture-pane", "-p", "-t", f"demo:1.{i}"], text=True
                        )
                        for i in (0, 1)
                    ]
                    if (
                        all("──────────" in c and ">" in c for c in c_agy)
                        and all("Ask Codex to do anything" in c for c in c_codex)
                    ):
                        break
                    time.sleep(0.1)

                env = os.environ.copy()
                env.pop("TMUX_PANE", None)
                env["AGY_DARK_SCHEME"] = "solarized dark"
                env["CODEX_LIGHT_THEME"] = "rose-pine-dawn"
                env["CODEX_DARK_THEME"] = "kanagawa"

                server_cmd = [
                    sys.executable,
                    str(SCRIPT_DIR / "agent_theme.py"),
                    "--socket", sock,
                    "--agy-settings-path", str(fake_agy_settings),
                    "--codex-home", str(fake_codex_home),
                    "--step-delay", "0.10",
                    "--json",
                ]
                base_cmd = [*server_cmd, "--session", "demo"]

                # 1. Read-only --check sees 2 agy + 2 codex
                chk = subprocess.run(
                    [*base_cmd, "--check"], capture_output=True, text=True, env=env, check=True
                )
                chk_data = json.loads(chk.stdout)
                self.assertEqual(chk_data["counts"]["total"], 4)
                self.assertEqual(chk_data["counts"]["by_agent"]["agy"]["total"], 2)
                self.assertEqual(chk_data["counts"]["by_agent"]["codex"]["total"], 2)

                # 2. Codex exact substring-collision test: inspired-github -> github
                sw_gh = subprocess.run(
                    [*base_cmd, "--agent", "codex", "--theme", "github"],
                    capture_output=True, text=True, env=env, check=True,
                )
                gh_data = json.loads(sw_gh.stdout)
                self.assertEqual(gh_data["counts"]["switched"], 2, sw_gh.stdout)
                self.assertEqual(gh_data["counts"]["failed"], 0, sw_gh.stdout)

                # 3. Unified multi-agent --appearance dark: agy -> solarized dark, codex -> kanagawa
                sw_dark = subprocess.run(
                    [*base_cmd, "--appearance", "dark"],
                    capture_output=True, text=True, env=env, check=True,
                )
                dark_data = json.loads(sw_dark.stdout)
                self.assertEqual(dark_data["counts"]["switched"], 4, sw_dark.stdout)
                self.assertEqual(dark_data["counts"]["failed"], 0, sw_dark.stdout)

                # 4. The skill's default sync is idempotent when the system is already dark.
                sw_idem = subprocess.run(
                    [*server_cmd, "--appearance", "auto", "--all-sessions"],
                    capture_output=True, text=True, check=True,
                    env={**env, "AIPANE_APPEARANCE_OVERRIDE": "dark"},
                )
                idem_data = json.loads(sw_idem.stdout)
                self.assertEqual(idem_data["scope"], "all-sessions")
                self.assertEqual(idem_data["targets"], {"agy": "solarized dark", "codex": "kanagawa"})
                self.assertEqual(idem_data["counts"]["already_target"], 4, sw_idem.stdout)
                self.assertEqual(idem_data["counts"]["switched"], 0, sw_idem.stdout)

                # 5. Switch codex to custom rose-pine-dawn via --appearance light
                sw_light = subprocess.run(
                    [*base_cmd, "--agent", "codex", "--appearance", "light"],
                    capture_output=True, text=True, env=env, check=True,
                )
                light_data = json.loads(sw_light.stdout)
                self.assertEqual(light_data["counts"]["switched"], 2, sw_light.stdout)
                self.assertEqual(light_data["config_files"]["codex"]["after_theme"], "rose-pine-dawn")
            finally:
                subprocess.run(["tmux", "-L", sock, "kill-server"], stderr=subprocess.DEVNULL)

    @unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
    def test_live_tmux_clipped_panes_auto_enlarge_and_restore_layout(self) -> None:
        """Verify clipped agy & codex panes auto-enlarge and restore exact tmux geometry."""
        adaptive_agy_src = textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os, select, shutil, signal, sys, termios, tty

            SCHEMES = [
                ("terminal", "90", "94"),
                ("light", "38;5;253", "38;5;69"),
                ("solarized light", "38;5;254", "38;5;32"),
                ("colorblind-friendly light", "38;5;253", "38;5;69"),
                ("dark", "38;5;238", "38;5;111"),
                ("solarized dark", "38;5;23", "38;5;32"),
                ("colorblind-friendly dark", "38;5;238", "38;5;111"),
                ("tokyo night", "38;5;239", "38;5;111"),
                ("adaptive", "90", "94"),
            ]
            idx = int(sys.argv[1]) if len(sys.argv) > 1 else 2
            prompt_buf = ""
            settings_open = False
            search_buf = ""

            def render(*_args):
                cols, rows = shutil.get_terminal_size((80, 24))
                name, div_c, p_c = SCHEMES[idx]
                w = max(20, min(cols - 2, 76))
                div = f"\\x1b[{div_c}m" + ("─" * w) + "\\x1b[39m"
                p_line = f"\\x1b[{p_c}m>{(' ' + prompt_buf) if prompt_buf else ''}\\x1b[39m"
                lines = ["  ready.", div, p_line, div]
                if settings_open:
                    if rows <= 10:
                        lines.append("Settings")
                    else:
                        lines.append("Settings")
                        lines.append("")
                        lines.append(f"  Search: {search_buf}")
                        lines.append("          ────────────────────")
                        lines.append("")
                        if "color".startswith(search_buf.lower()) and search_buf:
                            lines.append(f"> Color Scheme {name}")
                        else:
                            lines.append("> Agent Mode                   auto")
                else:
                    lines.append("  ~  Neon xhigh")
                sys.stdout.write("\\x1b[2J\\x1b[H" + "\\r\\n".join(lines))
                sys.stdout.flush()

            signal.signal(signal.SIGWINCH, render)
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                render()
                while True:
                    try:
                        r, _, _ = select.select([fd], [], [], 0.2)
                    except InterruptedError:
                        render()
                        continue
                    if not r:
                        continue
                    ch = os.read(fd, 16)
                    if not ch or ch == b"\\x03":
                        break
                    i = 0
                    while i < len(ch):
                        if ch[i:i+3] == b"\\x1b[C":
                            if settings_open and "color" in search_buf.lower():
                                idx = (idx + 1) % len(SCHEMES)
                            i += 3
                        elif ch[i:i+1] == b"\\x1b":
                            if settings_open:
                                if search_buf:
                                    search_buf = ""
                                else:
                                    settings_open = False
                            i += 1
                        elif ch[i:i+1] in (b"\\r", b"\\n"):
                            if not settings_open and prompt_buf.strip() == "/config":
                                prompt_buf = ""
                                settings_open = True
                                search_buf = ""
                            i += 1
                        else:
                            c = ch[i:i+1].decode("utf-8", errors="ignore")
                            if settings_open:
                                search_buf += c
                            else:
                                prompt_buf += c
                            i += 1
                    render()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            """
        )

        adaptive_codex_src = textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os, select, shutil, signal, sys, termios, tty

            THEMES = [
                ("kanagawa", True, ("90;118;112", "99;119;75", "171;87;97", "113;112;105")),
                ("rose-pine-dawn", True, ("76;119;128", "147;104;45", "47;102;125", "112;110;133")),
            ]
            cur_name = sys.argv[1] if len(sys.argv) > 1 else "kanagawa"
            prompt_buf = ""
            picker_open = False
            query = ""
            sel_idx = 0

            def filtered():
                q = query.lower()
                return [t for t in THEMES if (not q or q in t[0].lower())]

            def render(*_args):
                _cols, rows = shutil.get_terminal_size((80, 24))
                c1, c2, c3, c4 = next(t[2] for t in THEMES if t[0] == cur_name)
                if picker_open:
                    lines = ["  Select Syntax Theme", f"  {query or 'Type to filter themes...'}"]
                    if rows > 10:
                        items = filtered()
                        if not items:
                            lines.append("  no matches")
                        else:
                            idx = min(sel_idx, len(items) - 1)
                            for i, (name, is_custom, _) in enumerate(items):
                                pfx = "› " if i == idx else "  "
                                lbl = name + (" (custom)" if is_custom else "") + (" (current)" if name == cur_name else "")
                                lines.append(f"{pfx}{lbl}")
                    lines.append("  enter select · esc back")
                else:
                    bg = "\\x1b[48;2;240;234;227m"
                    p_txt = prompt_buf if prompt_buf else "\\x1b[2mAsk Codex to do anything\\x1b[0m"
                    lines = [
                        bg,
                        f"\\x1b[1m\\x1b[38;2;163;95;16m›\\x1b[0m{bg} {p_txt}{bg}",
                        "",
                        f"\\x1b[49m  \\x1b[38;2;{c1}mGPT\\x1b[39m · \\x1b[38;2;{c2}m~\\x1b[39m · \\x1b[38;2;{c3}mReady\\x1b[39m · \\x1b[38;2;{c4}m0.180.0\\x1b[39m",
                    ]
                sys.stdout.write("\\x1b[2J\\x1b[H" + "\\r\\n".join(lines))
                sys.stdout.flush()

            signal.signal(signal.SIGWINCH, render)
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                render()
                while True:
                    try:
                        r, _, _ = select.select([fd], [], [], 0.2)
                    except InterruptedError:
                        render()
                        continue
                    if not r:
                        continue
                    ch = os.read(fd, 16)
                    if not ch or ch == b"\\x03":
                        break
                    i = 0
                    while i < len(ch):
                        if ch[i:i+3] == b"\\x1b[B":
                            if picker_open and filtered():
                                sel_idx = (sel_idx + 1) % len(filtered())
                            i += 3
                        elif ch[i:i+1] == b"\\x1b":
                            picker_open = False
                            query = ""
                            i += 1
                        elif ch[i:i+1] in (b"\\r", b"\\n"):
                            if not picker_open and prompt_buf.strip() == "/theme":
                                prompt_buf = ""
                                picker_open = True
                                query = ""
                                sel_idx = next((j for j, t in enumerate(THEMES) if t[0] == cur_name), 0)
                            elif picker_open:
                                items = filtered()
                                if items:
                                    cur_name = items[min(sel_idx, len(items) - 1)][0]
                                picker_open = False
                                query = ""
                            i += 1
                        else:
                            c = ch[i:i+1].decode("utf-8", errors="ignore")
                            if picker_open:
                                query += c
                                sel_idx = 0
                            else:
                                prompt_buf += c
                            i += 1
                    render()
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            """
        )

        sock = f"aipane-theme-enlarge-{os.getpid()}"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fake_agy = tmp / "agy"
            fake_agy.write_text(adaptive_agy_src, encoding="utf-8")
            fake_agy.chmod(0o755)
            fake_codex = tmp / "codex"
            fake_codex.write_text(adaptive_codex_src, encoding="utf-8")
            fake_codex.chmod(0o755)
            fake_agy_settings = tmp / "settings.json"
            fake_agy_settings.write_text('{"colorScheme": "solarized light"}\n', encoding="utf-8")
            fake_codex_home = tmp / "codex_home"
            (fake_codex_home / "themes").mkdir(parents=True)
            (fake_codex_home / "themes" / "kanagawa.tmTheme").write_text("<plist/>", encoding="utf-8")
            (fake_codex_home / "themes" / "rose-pine-dawn.tmTheme").write_text("<plist/>", encoding="utf-8")

            tmux = mod.TmuxClient(socket_name=sock)
            try:
                tmux.run(["kill-server"], check=False)
                # Window 0 (100x26, 3 panes): pane0 active, pane1 short (7 rows) agy, pane2 last
                p0_id = tmux.run(
                    ["-f", "/dev/null", "new-session", "-d", "-s", "demo", "-x", "100", "-y", "26", "-P", "-F", "#{pane_id}", "cat"]
                ).stdout.strip()
                agy_pid = tmux.run(
                    ["split-window", "-t", "demo:0", "-v", "-l", "7", "-P", "-F", "#{pane_id}", str(fake_agy), "2"]
                ).stdout.strip()
                p2_id = tmux.run(
                    ["split-window", "-t", p0_id, "-h", "-P", "-F", "#{pane_id}", "cat"]
                ).stdout.strip()
                # Set deterministic last/active on non-agy panes
                tmux.run(["select-pane", "-t", p2_id])
                tmux.run(["select-pane", "-t", p0_id])

                # Window 1 (single-pane tiny background window 100x8): clipped codex
                tmux.run(["new-window", "-t", "demo", str(fake_codex), "kanagawa"])
                tmux.run(["resize-window", "-t", "demo:1", "-x", "100", "-y", "8"])
                tmux.run(["set-window-option", "-t", "demo:1", "-u", "window-size"])
                codex_pid = tmux.run(["display-message", "-p", "-t", "demo:1", "#{pane_id}"]).stdout.strip()

                # Wait for TUIs to render initial prompts
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    c_a = tmux.capture_pane(agy_pid, ansi=False)
                    c_c = tmux.capture_pane(codex_pid, ansi=False)
                    if "──────────" in c_a and ">" in c_a and "Ask Codex to do anything" in c_c:
                        break
                    time.sleep(0.1)

                w0_before = tmux.get_window_geometry(agy_pid)
                w1_before = tmux.get_window_geometry(codex_pid)

                # 1. With --no-temp-resize: both clipped panes skip cleanly without layout change
                env = os.environ.copy()
                env.pop("TMUX_PANE", None)
                base_cmd = [
                    sys.executable,
                    str(SCRIPT_DIR / "agent_theme.py"),
                    "--socket", sock,
                    "--agy-settings-path", str(fake_agy_settings),
                    "--codex-home", str(fake_codex_home),
                    "--step-delay", "0.10",
                    "--session", "demo",
                    "--json",
                ]
                no_resize_agy = subprocess.run(
                    [*base_cmd, "--agent", "agy", "--theme", "dark", "--no-temp-resize"],
                    capture_output=True, text=True, env=env, check=True,
                )
                self.assertEqual(json.loads(no_resize_agy.stdout)["counts"]["skipped"], 1)

                no_resize_codex = subprocess.run(
                    [*base_cmd, "--agent", "codex", "--theme", "rose-pine-dawn", "--no-temp-resize"],
                    capture_output=True, text=True, env=env, check=True,
                )
                self.assertEqual(json.loads(no_resize_codex.stdout)["counts"]["skipped"], 1)

                # 2. Default auto-enlarge ON: background_zoom for agy 'dark' + background_window_resize for 100x8 codex
                auto_agy = subprocess.run(
                    [*base_cmd, "--agent", "agy", "--theme", "dark"],
                    capture_output=True, text=True, env=env, check=True,
                )
                agy_payload = json.loads(auto_agy.stdout)
                self.assertEqual(agy_payload["counts"]["switched"], 1, auto_agy.stdout)
                self.assertEqual(agy_payload["panes"][0]["temp_enlarged"], "background_zoom")
                w0_after = tmux.get_window_geometry(agy_pid)
                self.assertEqual(w0_after, w0_before)

                auto_codex = subprocess.run(
                    [*base_cmd, "--agent", "codex", "--theme", "rose-pine-dawn"],
                    capture_output=True, text=True, env=env, check=True,
                )
                codex_payload = json.loads(auto_codex.stdout)
                self.assertEqual(codex_payload["counts"]["switched"], 1, auto_codex.stdout)
                self.assertEqual(codex_payload["panes"][0]["temp_enlarged"], "background_window_resize")
                w1_after = tmux.get_window_geometry(codex_pid)
                self.assertEqual(w1_after.window_width, 100)
                self.assertEqual(w1_after.window_height, 8)
                self.assertEqual(w1_after.window_size_option, "")

                # 3. Foreground window focus-safe resize: simulate window 0 viewed by an attached client
                orig_list_viewed = tmux.list_viewed_window_ids
                tmux.list_viewed_window_ids = lambda: {w0_before.window_id}  # type: ignore[method-assign]
                try:
                    _, discovered = mod.discover_agent_panes(tmux, agents=("agy",), pane_ids=(agy_pid,))
                    fg_res = mod.switch_agy_pane(
                        tmux,
                        discovered[0],
                        "colorblind-friendly dark",
                        step_delay=0.10,
                    )
                finally:
                    tmux.list_viewed_window_ids = orig_list_viewed  # type: ignore[method-assign]

                self.assertEqual(fg_res["status"], "switched", fg_res)
                self.assertEqual(fg_res["temp_enlarged"], "foreground_resize")
                w0_fg_after = tmux.get_window_geometry(agy_pid)
                self.assertEqual(w0_fg_after, w0_before)
            finally:
                tmux.run(["kill-server"], check=False)


class TempEnlargeAndRetryTests(unittest.TestCase):
    """Unit tests for transient retry and temporary enlarge strategy selection/restoration."""

    def test_agy_transient_color_filter_drop_retries_once_without_resize(self) -> None:
        p = _make_pane("%90", agent="agy", width=64, height=15)
        tmux = FakeTmux({"%90": {"info": p, "scheme": "solarized light"}})
        orig_send_literal = tmux.send_literal
        dropped_once = {"done": False}

        def flaky_send_literal(pane_id: str, text: str) -> None:
            if text == "color" and not dropped_once["done"]:
                dropped_once["done"] = True
                return
            orig_send_literal(pane_id, text)

        tmux.send_literal = flaky_send_literal  # type: ignore[method-assign]
        res = mod.switch_agy_pane(
            tmux, p, "solarized dark", timeout=0.05, step_delay=0.01, sleep_fn=lambda _: None
        )
        self.assertEqual(res["status"], "switched")
        self.assertTrue(res.get("retried"))
        self.assertNotIn("temp_enlarged", res)
        self.assertEqual(tmux.panes["%90"]["scheme"], "solarized dark")

    def test_codex_transient_open_failure_retries_once_without_resize(self) -> None:
        p = _make_pane("%91", agent="codex", width=100, height=24)
        tmux = FakeTmux({"%91": {"info": p, "theme": "kanagawa", "block_theme": True}})
        orig_send_key = tmux.send_key

        def flaky_send_key(pane_id: str, key: str) -> None:
            orig_send_key(pane_id, key)
            if key == "Enter" and tmux.panes[pane_id].get("block_theme"):
                tmux.panes[pane_id]["block_theme"] = False

        tmux.send_key = flaky_send_key  # type: ignore[method-assign]
        res = mod.switch_codex_pane(
            tmux,
            p,
            "rose-pine-dawn",
            available_themes=["kanagawa", "rose-pine-dawn"],
            palette_cache={},
            timeout=0.05,
            step_delay=0.01,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["status"], "switched")
        self.assertTrue(res.get("retried"))
        self.assertNotIn("temp_enlarged", res)

    def test_codex_retries_a_dropped_filter_without_stepping_through_the_full_list(self) -> None:
        pane = _make_pane("%92", agent="codex", width=120)
        state = {"info": pane, "theme": "kanagawa", "above": ["› github"]}
        tmux = FakeTmux({"%92": state})
        send = tmux.send_literal
        dropped = False

        def drop_first_filter(pane_id: str, text: str) -> None:
            nonlocal dropped
            if text == "github" and not dropped:
                dropped = True
                return
            send(pane_id, text)

        tmux.send_literal = drop_first_filter
        result = mod.switch_codex_pane(
            tmux, pane, "github", available_themes=["kanagawa", "github"],
            palette_cache={}, timeout=0.01, sleep_fn=lambda _: None,
        )
        self.assertNotIn(("%92", "key", "Down"), tmux.sent_events)
        self.assertTrue(result.get("retried"))
        self.assertEqual(result["status"], "switched")
        self.assertEqual(state["theme"], "github")
        self.assertFalse(state["picker_open"])

    def test_temporary_enlarge_restores_on_exception_and_never_touches_modal(self) -> None:
        class SpyGeometryTmux:
            def __init__(self, geom: mod.WindowGeometry, viewed: set[str]) -> None:
                self.geom = geom
                self.viewed = viewed
                self.cur_w = geom.pane_width
                self.cur_h = geom.pane_height
                self.cur_zoomed = geom.window_zoomed
                self.calls: list[tuple[object, ...]] = []

            def list_viewed_window_ids(self) -> set[str]:
                return set(self.viewed)

            def get_window_geometry(self, pane_id: str) -> mod.WindowGeometry:
                return mod.WindowGeometry(
                    window_id=self.geom.window_id,
                    window_width=self.geom.window_width,
                    window_height=self.geom.window_height,
                    window_panes=self.geom.window_panes,
                    window_zoomed=self.cur_zoomed,
                    window_layout=self.geom.window_layout,
                    window_size_option=self.geom.window_size_option,
                    active_pane_id=self.geom.active_pane_id,
                    last_pane_id=self.geom.last_pane_id,
                    pane_width=self.cur_w,
                    pane_height=self.cur_h,
                )

            def get_pane_dimensions(self, pane_id: str) -> tuple[int, int]:
                return self.cur_w, self.cur_h

            def resize_pane_zoom(self, pane_id: str) -> None:
                self.calls.append(("zoom", pane_id))
                self.cur_zoomed = not self.cur_zoomed
                if self.cur_zoomed and pane_id == "%2":
                    self.cur_w, self.cur_h = self.geom.window_width, self.geom.window_height
                elif not self.cur_zoomed:
                    self.cur_w, self.cur_h = self.geom.pane_width, self.geom.pane_height

            def resize_pane(self, pane_id: str, *, width: int | None = None, height: int | None = None) -> None:
                self.calls.append(("resize_pane", pane_id, width, height))
                if width:
                    self.cur_w = width
                if height:
                    self.cur_h = height

            def resize_window(self, window_id: str, *, width: int | None = None, height: int | None = None) -> None:
                self.calls.append(("resize_window", window_id, width, height))
                if width:
                    self.cur_w = width
                if height:
                    self.cur_h = height

            def set_window_size_option(self, window_id: str, value: str | None) -> None:
                self.calls.append(("set_ws", window_id, value))

            def select_layout(self, window_id: str, layout: str) -> None:
                self.calls.append(("select_layout", window_id, layout))

            def select_pane(self, pane_id: str) -> None:
                self.calls.append(("select_pane", pane_id))

        # Background window zoomed on %1: zooming %2 must restore %3 (last), %1 (active), and re-zoom %1 even on error.
        bg_geom = mod.WindowGeometry(
            window_id="@10",
            window_width=150,
            window_height=30,
            window_panes=3,
            window_zoomed=True,
            window_layout="ORIG_LAYOUT",
            window_size_option="",
            active_pane_id="%1",
            last_pane_id="%3",
            pane_width=24,
            pane_height=7,
        )
        spy_bg = SpyGeometryTmux(bg_geom, viewed={"@99"})
        pane = _make_pane("%2", width=24, height=7)
        with self.assertRaises(RuntimeError):
            with mod._temporary_enlarge_pane(spy_bg, pane, sleep_fn=lambda _: None) as enlarged:  # type: ignore[arg-type]
                self.assertIsNotNone(enlarged)
                assert enlarged is not None
                self.assertEqual(enlarged[1], "background_zoom")
                raise RuntimeError("boom")
        self.assertEqual(
            spy_bg.calls,
            [
                ("zoom", "%1"),
                ("zoom", "%2"),
                ("zoom", "%2"),
                ("select_pane", "%3"),
                ("select_pane", "%1"),
                ("zoom", "%1"),
            ],
        )

        # Foreground window: uses focus-safe resize_pane (no zoom, no select_pane) + select_layout restore.
        fg_geom = mod.WindowGeometry(
            window_id="@10",
            window_width=150,
            window_height=30,
            window_panes=3,
            window_zoomed=False,
            window_layout="ORIG_LAYOUT",
            window_size_option="",
            active_pane_id="%1",
            last_pane_id="%3",
            pane_width=24,
            pane_height=7,
        )
        spy_fg = SpyGeometryTmux(fg_geom, viewed={"@10"})
        with mod._temporary_enlarge_pane(spy_fg, pane, sleep_fn=lambda _: None) as enlarged_fg:  # type: ignore[arg-type]
            self.assertIsNotNone(enlarged_fg)
            assert enlarged_fg is not None
            self.assertEqual(enlarged_fg[1], "foreground_resize")
        self.assertEqual(
            spy_fg.calls,
            [
                ("resize_pane", "%2", 64, 22),
                ("select_layout", "@10", "ORIG_LAYOUT"),
            ],
        )

        # Modal (no_prompt) pane must never trigger temporary enlarge.
        modal_pane = _make_pane("%92", agent="agy", width=25, height=12)
        modal_tmux = FakeTmux({"%92": {"info": modal_pane, "scheme": "solarized light"}})
        modal_tmux.capture_pane = lambda pid, ansi=False: "Introducing Gemini Helium\nesc to dismiss\n> Auto mode"  # type: ignore[method-assign]
        modal_res = mod.switch_agy_pane(modal_tmux, modal_pane, "dark", sleep_fn=lambda _: None)
        self.assertEqual(modal_res["status"], "skipped")
        self.assertEqual(modal_res["readiness"], "no_prompt")
        self.assertNotIn("temp_enlarged", modal_res)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Unit and isolated live-tmux tests for skills/aipane-agy-theme/scripts/agy_theme.py."""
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

import agy_theme as mod  # noqa: E402


ANSI_PALETTES_TC: dict[str, tuple[str, str]] = {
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


def render_fake_screen(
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
    div_sgr, prompt_sgr = (palettes_256 if use_256 else ANSI_PALETTES_TC)[scheme]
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
                    row = row[: width - 3] + "..."
                overlay.append(row)
        else:
            overlay.append("  Search:")
            overlay.append("          " + "─" * 20)
            overlay.append("")
            overlay.append("> Agent Mode                   auto")
            overlay.append("  Animation Speed              medium")
        # Clip overlay if pane height is very short (e.g. height=7 -> only 'Settings' fits).
        if height <= 8:
            lines.extend(overlay[:2])
        else:
            lines.extend(overlay)
    else:
        lines.append("  ~  Neon xhigh  ctx 10%")

    return "\n".join(lines)


class FakeTmux:
    """In-memory tmux + agy TUI state machine for deterministic unit tests."""

    def __init__(self, panes: dict[str, dict[str, object]]) -> None:
        self.panes = panes
        self.sent_events: list[tuple[str, str, str]] = []
        self.ring = list(mod.CANONICAL_SCHEMES)

    def current_session(self, self_pane_id: str | None = None) -> str:
        return "0"

    def list_panes(self, *, scope_args: list[str]) -> list[str]:
        rows: list[str] = []
        for pid, st in self.panes.items():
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

    def capture_pane(self, pane_id: str, *, ansi: bool = False) -> str:
        st = self.panes[pane_id]
        p: mod.PaneInfo = st["info"]  # type: ignore[assignment]
        rendered = render_fake_screen(
            str(st["scheme"]),
            width=p.width,
            height=p.height,
            above=st.get("above"),  # type: ignore[arg-type]
            prompt=str(st.get("prompt", ">")),
            settings_open=bool(st.get("settings_open", False)),
            search_text=str(st.get("search_text", "")),
            override_note=str(st.get("override_note", "")),
            use_256=bool(st.get("use_256", False)),
        )
        return rendered if ansi else mod.strip_ansi(rendered)

    def send_literal(self, pane_id: str, text: str) -> None:
        self.sent_events.append((pane_id, "literal", text))
        st = self.panes[pane_id]
        if st.get("settings_open"):
            st["search_text"] = str(st.get("search_text", "")) + text
        else:
            cur = str(st.get("prompt", ">"))
            if cur == ">":
                st["prompt"] = "> " + text
            else:
                st["prompt"] = cur + text

    def send_key(self, pane_id: str, key: str) -> None:
        self.sent_events.append((pane_id, "key", key))
        st = self.panes[pane_id]
        if key == "Enter":
            if str(st.get("prompt", "")).strip() == "> /config" and not st.get("block_config"):
                st["prompt"] = ">"
                st["settings_open"] = True
                st["search_text"] = ""
        elif key == "Right" and st.get("settings_open"):
            if "color" in str(st.get("search_text", "")).lower():
                ring = st.get("custom_ring") or self.ring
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


def _make_pane(
    pane_id: str,
    *,
    location: str = "0:1.1",
    width: int = 80,
    height: int = 24,
    in_mode: bool = False,
    title: str = "agy",
    launch_scheme: str | None = "solarized light",
) -> mod.PaneInfo:
    return mod.PaneInfo(
        location=location,
        session=location.split(":")[0],
        window_index=location.split(":")[1].split(".")[0],
        pane_index=location.split(".")[1],
        pane_id=pane_id,
        pane_tty=f"ttys{pane_id.lstrip('%')}",
        current_command="agy",
        in_mode=in_mode,
        width=width,
        height=height,
        title=title,
        launch_scheme=launch_scheme,
    )


class NormalizationAndAppearanceTests(unittest.TestCase):
    def test_normalize_scheme_exact_and_synonyms(self) -> None:
        for scheme in mod.CANONICAL_SCHEMES:
            self.assertEqual(mod.normalize_scheme(scheme), scheme)
        self.assertEqual(mod.normalize_scheme("Solarized-Dark"), "solarized dark")
        self.assertEqual(mod.normalize_scheme("SOLARIZED_LIGHT"), "solarized light")
        self.assertEqual(mod.normalize_scheme("tokyo-night"), "tokyo night")
        self.assertEqual(
            mod.normalize_scheme("colorblind_friendly_dark"),
            "colorblind-friendly dark",
        )
        # Distinct schemes must never be conflated.
        self.assertEqual(mod.normalize_scheme("dark"), "dark")
        self.assertEqual(mod.normalize_scheme("light"), "light")
        with self.assertRaises(ValueError):
            mod.normalize_scheme("monokai")

    def test_agy_process_matching(self) -> None:
        self.assertTrue(mod._is_agy_command_args("agy --model gemini-4-neon-xhigh"))
        self.assertTrue(mod._is_agy_command_args("/Users/u/.local/bin/agy --settings {}"))
        self.assertTrue(mod._is_agy_command_args("/opt/homebrew/bin/python3 /tmp/agy 2"))
        self.assertFalse(mod._is_agy_command_args("python3 scripts/agy_theme.py --check"))
        self.assertFalse(mod._is_agy_command_args("vim agy"))
        self.assertFalse(mod._is_agy_command_args("grep agy"))

    def test_resolve_appearance_scheme(self) -> None:
        self.assertEqual(mod.resolve_appearance_scheme("dark", env={}), "solarized dark")
        self.assertEqual(mod.resolve_appearance_scheme("light", env={}), "solarized light")
        self.assertEqual(
            mod.resolve_appearance_scheme("dark", env={"AGY_DARK_SCHEME": "tokyo-night"}),
            "tokyo night",
        )
        self.assertEqual(
            mod.resolve_appearance_scheme(
                "auto",
                env={"AGY_APPEARANCE_OVERRIDE": "dark"},
                platform="linux",
            ),
            "solarized dark",
        )
        self.assertEqual(
            mod.resolve_appearance_scheme(
                "auto",
                env={},
                platform="darwin",
                defaults_reader=lambda: "Dark",
            ),
            "solarized dark",
        )
        self.assertEqual(
            mod.resolve_appearance_scheme(
                "auto",
                env={},
                platform="darwin",
                defaults_reader=lambda: "",
            ),
            "solarized light",
        )
        with self.assertRaises(ValueError):
            mod.resolve_appearance_scheme("auto", env={}, platform="linux")


class DetectionAndReadinessTests(unittest.TestCase):
    def test_detect_ansi_theme_truecolor_and_256(self) -> None:
        for use_256 in (False, True):
            for scheme in ("solarized dark", "solarized light", "tokyo night"):
                det = mod.detect_ansi_theme(render_fake_screen(scheme, use_256=use_256))
                self.assertEqual(det.exact, scheme, f"failed for {scheme} use_256={use_256}")

            det_dark = mod.detect_ansi_theme(render_fake_screen("dark", use_256=use_256))
            self.assertIsNone(det_dark.exact)
            self.assertEqual(det_dark.candidates, ("dark", "colorblind-friendly dark"))

            det_light = mod.detect_ansi_theme(render_fake_screen("light", use_256=use_256))
            self.assertIsNone(det_light.exact)
            self.assertEqual(det_light.candidates, ("light", "colorblind-friendly light"))

            det_term = mod.detect_ansi_theme(render_fake_screen("terminal", use_256=use_256))
            self.assertIsNone(det_term.exact)
            self.assertEqual(det_term.candidates, ("terminal", "adaptive"))

    def test_readiness_guards_and_no_false_overlay_from_history(self) -> None:
        pane = _make_pane("%10")

        # Conversation scrollback mentioning "Settings" and "Search:" above prompt must stay idle.
        hist_screen = mod.strip_ansi(
            render_fake_screen(
                "solarized light",
                above=["Settings", "  Search: color", "All done."],
                prompt="> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
            )
        )
        self.assertEqual(mod.classify_pane_readiness(pane, hist_screen).state, "idle")

        # Real Settings overlay below prompt -> overlay_open.
        overlay_screen = mod.strip_ansi(
            render_fake_screen("solarized light", settings_open=True)
        )
        self.assertEqual(mod.classify_pane_readiness(pane, overlay_screen).state, "overlay_open")

        # Busy spinner above prompt -> busy.
        busy_screen = mod.strip_ansi(
            render_fake_screen(
                "solarized light",
                above=["○ Running (pytest)", "⣯  Running command..."],
            )
        )
        self.assertEqual(mod.classify_pane_readiness(pane, busy_screen).state, "busy")

        # Unsent user draft -> has_draft.
        draft_screen = mod.strip_ansi(
            render_fake_screen("solarized light", prompt="> help me refactor auth")
        )
        self.assertEqual(mod.classify_pane_readiness(pane, draft_screen).state, "has_draft")

        # Copy mode -> copy_mode.
        cm_pane = _make_pane("%11", in_mode=True)
        idle_screen = mod.strip_ansi(render_fake_screen("solarized light"))
        self.assertEqual(mod.classify_pane_readiness(cm_pane, idle_screen).state, "copy_mode")

        # Self pane -> self_pane unless include_self=True.
        self.assertEqual(
            mod.classify_pane_readiness(pane, idle_screen, self_pane_id="%10").state,
            "self_pane",
        )
        self.assertEqual(
            mod.classify_pane_readiness(
                pane, idle_screen, self_pane_id="%10", include_self=True
            ).state,
            "idle",
        )

    def test_config_value_parsing_and_narrow_truncation(self) -> None:
        screen = mod.strip_ansi(
            render_fake_screen(
                "solarized dark",
                width=80,
                settings_open=True,
                search_text="color",
                override_note="(overridden by --settings)",
            )
        )
        self.assertEqual(mod.parse_color_scheme_value(screen), "solarized dark")

        # Truncated value on narrow pane disambiguated by unique ANSI palette.
        det_sd = mod.detect_ansi_theme(render_fake_screen("solarized dark"))
        self.assertTrue(mod.config_value_matches_target("solarized d...", "solarized dark", det_sd))
        self.assertFalse(mod.config_value_matches_target("solarized l...", "solarized dark", det_sd))


class SwitchStateMachineTests(unittest.TestCase):
    def test_fast_path_already_target_sends_zero_keys(self) -> None:
        pane = _make_pane("%1")
        tmux = FakeTmux({"%1": {"info": pane, "scheme": "solarized dark"}})
        res = mod.switch_pane_theme(tmux, pane, "solarized dark", sleep_fn=lambda _: None)
        self.assertEqual(res["status"], "already_target")
        self.assertEqual(tmux.sent_events, [])

    def test_self_pane_already_target_vs_needs_switch(self) -> None:
        p_dark = _make_pane("%1")
        tmux_dark = FakeTmux({"%1": {"info": p_dark, "scheme": "solarized dark"}})
        res_dark = mod.switch_pane_theme(
            tmux_dark, p_dark, "solarized dark", self_pane_id="%1", sleep_fn=lambda _: None
        )
        self.assertEqual(res_dark["status"], "already_target")

        p_light = _make_pane("%2")
        tmux_light = FakeTmux({"%2": {"info": p_light, "scheme": "solarized light"}})
        res_light = mod.switch_pane_theme(
            tmux_light, p_light, "solarized dark", self_pane_id="%2", sleep_fn=lambda _: None
        )
        self.assertEqual(res_light["status"], "skipped")
        self.assertIn("self_pane", str(res_light["reason"]))
        self.assertEqual(tmux_light.sent_events, [])

    def test_switch_normal_pane_solarized_light_to_dark(self) -> None:
        pane = _make_pane("%20")
        tmux = FakeTmux({"%20": {"info": pane, "scheme": "solarized light"}})
        res = mod.switch_pane_theme(tmux, pane, "solarized dark", sleep_fn=lambda _: None)
        self.assertEqual(res["status"], "switched")
        self.assertEqual(res["after_theme"], "solarized dark")
        self.assertEqual(tmux.panes["%20"]["scheme"], "solarized dark")
        self.assertFalse(tmux.panes["%20"]["settings_open"])

    def test_switch_shared_ansi_scheme_exact_and_already_target(self) -> None:
        pane = _make_pane("%21")
        tmux = FakeTmux({"%21": {"info": pane, "scheme": "dark"}})
        # Switch dark -> colorblind-friendly dark (same ANSI family, distinct text).
        res = mod.switch_pane_theme(
            tmux, pane, "colorblind-friendly dark", sleep_fn=lambda _: None
        )
        self.assertEqual(res["status"], "switched")
        self.assertEqual(tmux.panes["%21"]["scheme"], "colorblind-friendly dark")

        # Calling again on colorblind-friendly dark must detect 0 steps -> already_target.
        res2 = mod.switch_pane_theme(
            tmux, pane, "colorblind-friendly dark", sleep_fn=lambda _: None
        )
        self.assertEqual(res2["status"], "already_target")
        self.assertEqual(res2["steps"], 0)

    def test_short_clipped_pane_unique_vs_ambiguous_target(self) -> None:
        short_pane = _make_pane("%36", width=39, height=7)
        tmux = FakeTmux({"%36": {"info": short_pane, "scheme": "solarized light"}})
        # Unique ANSI target succeeds on 7-row clipped pane.
        res = mod.switch_pane_theme(tmux, short_pane, "solarized dark", sleep_fn=lambda _: None)
        self.assertEqual(res["status"], "switched")
        self.assertEqual(tmux.panes["%36"]["scheme"], "solarized dark")
        self.assertFalse(tmux.panes["%36"]["settings_open"])

        # Shared ANSI target on 7-row clipped pane is safely skipped and overlay closed.
        res_amb = mod.switch_pane_theme(
            tmux, short_pane, "colorblind-friendly dark", sleep_fn=lambda _: None
        )
        self.assertEqual(res_amb["status"], "skipped")
        self.assertIn("pane_too_short_ambiguous", str(res_amb["reason"]))
        self.assertFalse(tmux.panes["%36"]["settings_open"])

    def test_failure_when_settings_fails_to_open_clears_prompt(self) -> None:
        pane = _make_pane("%40")
        tmux = FakeTmux(
            {"%40": {"info": pane, "scheme": "solarized light", "block_config": True}}
        )
        res = mod.switch_pane_theme(
            tmux, pane, "solarized dark", timeout=0.05, sleep_fn=lambda _: None
        )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(tmux.panes["%40"]["prompt"], ">")

    def test_preserve_settings_restores_original_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = Path(tmpdir) / "settings.json"
            orig_content = '{\n  "colorScheme": "solarized light",\n  "altScreenMode": "always"\n}\n'
            settings_path.write_text(orig_content, encoding="utf-8")

            pane = _make_pane("%50")
            fake_tmux = FakeTmux(
                {
                    "%50": {
                        "info": pane,
                        "scheme": "solarized light",
                        "settings_file": settings_path,
                    }
                }
            )
            orig_tmux_cls = mod.TmuxClient
            orig_sleep = mod.time.sleep
            try:
                mod.TmuxClient = lambda **kwargs: fake_tmux  # type: ignore[assignment]
                mod.time.sleep = lambda _: None
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = mod.main(
                        [
                            "--scheme",
                            "solarized dark",
                            "--session",
                            "0",
                            "--preserve-settings",
                            "--settings-path",
                            str(settings_path),
                            "--json",
                        ]
                    )
            finally:
                mod.TmuxClient = orig_tmux_cls
                mod.time.sleep = orig_sleep

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["counts"]["switched"], 1)
            self.assertTrue(payload["settings_file"]["restored"])
            self.assertFalse(payload["settings_file"]["content_changed"])
            self.assertEqual(settings_path.read_text(encoding="utf-8"), orig_content)


class LiveTmuxEndToEndTests(unittest.TestCase):
    """End-to-end test against a real isolated tmux server with a minimal fake agy TUI."""

    def test_live_tmux_check_and_switch_normal_and_short_panes(self) -> None:
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed")

        fake_tui_src = textwrap.dedent(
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

        sock = f"aipane-agy-theme-test-{os.getpid()}"
        with tempfile.TemporaryDirectory() as tmpdir:
            # Name the executable 'agy' so ps/pane_current_command naturally identify it.
            fake_agy = Path(tmpdir) / "agy"
            fake_agy.write_text(fake_tui_src, encoding="utf-8")
            fake_agy.chmod(0o755)
            fake_settings = Path(tmpdir) / "settings.json"
            fake_settings.write_text('{"colorScheme": "solarized light"}\n', encoding="utf-8")

            try:
                subprocess.run(["tmux", "-L", sock, "kill-server"], stderr=subprocess.DEVNULL)
                subprocess.check_call(
                    [
                        "tmux",
                        "-f",
                        "/dev/null",
                        "-L",
                        sock,
                        "new-session",
                        "-d",
                        "-s",
                        "demo",
                        "-x",
                        "90",
                        "-y",
                        "24",
                        str(fake_agy),
                        "2",
                    ]
                )
                subprocess.check_call(
                    [
                        "tmux",
                        "-L",
                        sock,
                        "split-window",
                        "-t",
                        "demo",
                        "-v",
                        "-l",
                        "7",
                        str(fake_agy),
                        "2",
                        "short",
                    ]
                )

                # Wait until both panes render their initial prompt dividers.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    caps = [
                        subprocess.check_output(
                            ["tmux", "-L", sock, "capture-pane", "-p", "-t", f"demo:0.{idx}"],
                            text=True,
                        )
                        for idx in (0, 1)
                    ]
                    if all("──────────" in c and ">" in c for c in caps):
                        break
                    time.sleep(0.1)

                # 1. Read-only --check sees both panes in solarized light.
                chk = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_DIR / "agy_theme.py"),
                        "--socket",
                        sock,
                        "--session",
                        "demo",
                        "--check",
                        "--settings-path",
                        str(fake_settings),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                chk_data = json.loads(chk.stdout)
                self.assertEqual(chk_data["counts"]["total"], 2)
                self.assertTrue(
                    all(p["before_theme"] == "solarized light" for p in chk_data["panes"])
                )

                # 2. Switch both panes (normal + 7-row short pane) to solarized dark.
                sw = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_DIR / "agy_theme.py"),
                        "--socket",
                        sock,
                        "--session",
                        "demo",
                        "--scheme",
                        "solarized dark",
                        "--settings-path",
                        str(fake_settings),
                        "--step-delay",
                        "0.12",
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                sw_data = json.loads(sw.stdout)
                self.assertEqual(sw_data["counts"]["switched"], 2, sw.stdout)
                self.assertEqual(sw_data["counts"]["failed"], 0, sw.stdout)

                # 3. Re-running switch is idempotent (already_target).
                sw2 = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_DIR / "agy_theme.py"),
                        "--socket",
                        sock,
                        "--session",
                        "demo",
                        "--scheme",
                        "solarized dark",
                        "--settings-path",
                        str(fake_settings),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                sw2_data = json.loads(sw2.stdout)
                self.assertEqual(sw2_data["counts"]["already_target"], 2, sw2.stdout)
                self.assertEqual(sw2_data["counts"]["switched"], 0, sw2.stdout)
            finally:
                subprocess.run(["tmux", "-L", sock, "kill-server"], stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()

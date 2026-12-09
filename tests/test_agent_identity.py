#!/usr/bin/env python3
"""Unit and isolated-tmux integration tests for pane-local Agent identity."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import agent_identity  # noqa: E402
import live_sessions  # noqa: E402
import tui_picker  # noqa: E402
from agent_activity_contract import (  # noqa: E402
    PANE_IDENTITY_CHIP_OPTION,
    PANE_IDENTITY_OWNER_OPTION,
    PANE_IDENTITY_RECORD_OPTION,
)


def _load_picker():
    loader = importlib.machinery.SourceFileLoader("tmux_session_picker_ident_test", str(ROOT / "bin/tmux-session-picker"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class AgentIdentityFormattingTests(unittest.TestCase):
    def test_harness_keys_and_model_short_names(self) -> None:
        cases = [
            ("agy", "Gemini 4 Neon (XHigh)", "Gemini 4 Neon (XHigh)", "a/neon", "Neon"),
            ("claude", "qwen4-max", "Qwen 4 Max", "c/qwen4", "Qwen 4 Max"),
            ("claude", "kimi-k3", "Kimi K3", "c/k3", "Kimi K3"),
            ("claude", "kimi-k3.1-pro", "Kimi K3.1 Pro", "c/k3.1", "Kimi K3.1 Pro"),
            ("claude", "glm-5.4", "GLM 5.4", "c/glm5.4", "GLM 5.4"),
            ("claude", "openrouter/claude-opus-5.5", "Claude Opus 5.5 · OpenRouter", "c/opus5.5", "Opus 5.5"),
            ("claude", "mimo-v2.6:9b", "MiMo-V2.6 9B (Local)", "c/mimo9b", "MiMo 2.6 9B"),
            ("claude", "grok-4.7", "Grok 4.7", "c/grok4.7", "Grok 4.7"),
            ("grok", "grok-4.7", "", "g/4.7", "Grok 4.7"),
            ("grok", "grok-4.7-build-fast", "", "g/4.7f", "Grok 4.7 Fast"),
            ("codex", "gpt-6.2-astra", "", "x/astra", "6.2-Astra"),
            ("codex", "gpt-6.2-sol", "", "x/sol", "6.2-Sol"),
            ("dsh", "deepseek-flash", "", "d/flash", "DS V4.1 Flash"),
            ("pi", "qwen4-max", "", "p/qwen4", "Qwen 4 Max"),
            ("kimi", "kimi-code/k3.1-pro", "", "k/k3.1", "Kimi K3.1 Pro"),
            ("mcode", "minimax/MiniMax-M4", "", "m/m4", "MiniMax M4"),
            ("claude", "", "", "c", ""),
        ]
        for harness, model_id, display, expected_chip, expected_disp in cases:
            short, disp = agent_identity.format_model_names(harness, model_id, display)
            chip = agent_identity.format_chip(harness, short)
            self.assertEqual(chip, expected_chip, f"chip mismatch for {harness}:{model_id}")
            self.assertEqual(disp, expected_disp, f"display mismatch for {harness}:{model_id}")
            self.assertTrue(chip.isascii(), f"non-ASCII chip: {chip!r}")
            self.assertNotIn("[", chip)

    def test_effort_normalization(self) -> None:
        self.assertEqual(agent_identity.normalize_effort("XHigh"), "xhigh")
        self.assertEqual(agent_identity.normalize_effort("[max]"), "max")
        self.assertEqual(agent_identity.normalize_effort("med"), "medium")
        self.assertEqual(agent_identity.normalize_effort("default"), "")
        self.assertEqual(agent_identity.normalize_effort("none"), "")
        self.assertEqual(agent_identity.normalize_effort(None), "")

    def test_window_chip_collision_disambiguation(self) -> None:
        p1 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="custom-alpha-one", pane_id="%1",
        )
        p2 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="custom-alpha-two", pane_id="%2",
        )
        assert p1 is not None and p2 is not None
        # Force same initial chip to test disambiguation
        colliding = {
            "%1": agent_identity.PaneIdentity(**{**p1.__dict__, "chip": "c/alpha", "model_short": "alpha"}),
            "%2": agent_identity.PaneIdentity(**{**p2.__dict__, "chip": "c/alpha", "model_short": "alpha"}),
        }
        resolved = agent_identity.disambiguate_chips(colliding, {"%1": "@1", "%2": "@1"})
        self.assertNotEqual(resolved["%1"].chip, resolved["%2"].chip)


class AgentIdentityExtractorTests(unittest.TestCase):
    def test_all_eight_extractors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-ident-ext-") as td:
            root = Path(td)

            # 1. agy
            mid, disp, eff, src = agent_identity.extract_agy_identity({
                "model": {"id": "Gemini 4 Neon (XHigh)", "display_name": "Gemini 4 Neon (XHigh)", "effort": "xhigh"}
            })
            self.assertEqual((mid, eff, src), ("Gemini 4 Neon (XHigh)", "xhigh", "agy_statusline"))

            # 2. claude statusline + transcript + argv
            mid, disp, eff, src = agent_identity.extract_claude_statusline_payload({
                "model": {"id": "kimi-k3", "display_name": "Kimi K3"},
                "effort": {"level": "max"},
            })
            self.assertEqual((mid, disp, eff, src), ("kimi-k3", "Kimi K3", "max", "claude_statusline"))

            tr = root / "claude.jsonl"
            tr.write_text(
                json.dumps({"type": "user", "message": {"content": "<command-name>/effort</command-name><command-args>xhigh</command-args>"}}) + "\n"
                + json.dumps({"type": "assistant", "requestedModel": "qwen4-max", "message": {"model": "qwen4-max"}}) + "\n",
                encoding="utf-8",
            )
            mid, _, eff, src = agent_identity.extract_claude_identity(transcript_path=str(tr))
            self.assertEqual((mid, eff, src), ("qwen4-max", "xhigh", "claude_transcript"))

            # 3. codex rollout (thread_settings_applied beats turn_context)
            rollout = root / "codex.jsonl"
            rollout.write_text(
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "effort": "high"}}) + "\n"
                + json.dumps({"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {"model": "gpt-6.2-astra", "reasoning_effort": "max"}}}) + "\n",
                encoding="utf-8",
            )
            mid, _, eff, src = agent_identity.extract_codex_identity(rollout_path=str(rollout))
            self.assertEqual((mid, eff, src), ("gpt-6.2-astra", "max", "codex_rollout"))

            # 4. grok summary.json
            gsum = root / "summary.json"
            gsum.write_text(json.dumps({"current_model_id": "grok-4.7", "reasoning_effort": "xhigh"}), encoding="utf-8")
            mid, _, eff, src = agent_identity.extract_grok_identity(summary_path=str(gsum))
            self.assertEqual((mid, eff, src), ("grok-4.7", "xhigh", "grok_summary"))

            # 5. pi session jsonl
            pi_f = root / "pi.jsonl"
            pi_f.write_text(
                json.dumps({"type": "model_change", "provider": "aiproxy", "modelId": "qwen4-max"}) + "\n"
                + json.dumps({"type": "thinking_level_change", "thinkingLevel": "max"}) + "\n",
                encoding="utf-8",
            )
            mid, _, eff, src = agent_identity.extract_pi_identity(session_path=str(pi_f))
            self.assertEqual((mid, eff, src), ("qwen4-max", "max", "pi_session"))

            # 6. dsh runtime JSON (multi-root matches active session_id)
            mid, _, eff, src = agent_identity.extract_dsh_identity(
                runtime_record={
                    "roots": [
                        {"id": "bg", "model": "deepseek-v4-pro", "effort": "max"},
                        {"id": "fg", "model": "deepseek-flash", "effort": "high"},
                    ]
                },
                session_id="fg",
            )
            self.assertEqual((mid, eff, src), ("deepseek-flash", "high", "dsh_runtime"))

            # 6b. long (>300 KiB) codex rollout finds latest model/effort instead of falling back
            big_rollout = root / "big_codex.jsonl"
            pad = json.dumps({"type": "response_item", "payload": {"text": "x" * 8000}}) + "\n"
            big_rollout.write_text(
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "ultra"}}) + "\n"
                + (pad * 45),
                encoding="utf-8",
            )
            mid, _, eff, src = agent_identity.extract_codex_identity(rollout_path=str(big_rollout))
            self.assertEqual((mid, eff, src), ("gpt-6.2-astra", "ultra", "codex_rollout"))

            # 7. kimi wire.jsonl (head profile.bind + tail config.update)
            wire = root / "wire.jsonl"
            wire.write_text(
                json.dumps({"type": "profile.bind", "modelAlias": "kimi-code/k3", "thinkingEffort": "high"}) + "\n"
                + json.dumps({"type": "config.update", "modelAlias": "kimi-code/k3.1-pro", "thinkingEffort": "max"}) + "\n",
                encoding="utf-8",
            )
            mid, _, eff, src = agent_identity.extract_kimi_identity(wire_path=str(wire))
            self.assertEqual((mid, eff, src), ("kimi-code/k3.1-pro", "max", "kimi_wire"))

            # 8. mcode SQLite
            db = root / "runtime-state.sqlite"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE local_runtime_sessions (session_id TEXT PRIMARY KEY, extra_data_json TEXT)")
            conn.execute("CREATE TABLE local_runtime_token_usage (session_id TEXT, model TEXT, ts INTEGER)")
            conn.execute(
                "INSERT INTO local_runtime_sessions VALUES (?, ?)",
                ("mvs_1", json.dumps({"effectiveModel": "minimax/MiniMax-M4", "reasoningEffort": "high"})),
            )
            conn.commit()
            conn.close()
            mid, _, eff, src = agent_identity.extract_mcode_identity(db_path=db, session_id="mvs_1")
            self.assertEqual((mid, eff, src), ("minimax/MiniMax-M4", "high", "mcode_sqlite"))


class PickerIdentityColumnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.picker = _load_picker()

    def test_picker_shows_model_and_effort_columns_and_search_tokens(self) -> None:
        item = live_sessions.LivePaneSession(
            pane_id="%144",
            coord="0:4.2",
            session_name="0",
            window_id="@10",
            window_index="4",
            window_name="srdcloud",
            pane_index="2",
            pane_active=False,
            window_active=True,
            current_command="2.1.340",
            cwd="/Users/demo",
            pane_tty="/dev/ttys010",
            pane_title="公司有线网双网关变更",
            agent="claude",
            agent_alias="claude",
            session_id="9e3edb7c-ced8-4765-bd57-d3621d9be1e6",
            title="公司有线网双网关变更",
            authority="claude_sessions",
            activity="busy",
            model_id="qwen4-max",
            model_display="Qwen 4 Max",
            model_short="qwen4",
            effort="max",
            identity_chip="c/qwen4",
            identity_source="claude_statusline",
        )
        for width in (68, 76, 84):
            vis = self.picker.format_live_columns(
                item, in_origin_window=True, is_origin_pane=False, list_width=width, compact=False, color=False,
            )
            self.assertEqual(tui_picker.cell_width(vis), width)
            self.assertIn("Qwen 4 Max", vis)
            self.assertIn("max", vis)
            hdr = self.picker.format_header_row("live", list_width=width, primary_compact=False, color=False).split("\t")[5]
            self.assertEqual(tui_picker.cell_width(hdr), width)
            self.assertIn("MODEL", hdr)
            self.assertIn("EFFORT", hdr)

        # Compact width drops effort column cleanly while keeping exact cell width
        vis_comp = self.picker.format_live_columns(
            item, in_origin_window=True, is_origin_pane=False, list_width=50, compact=True, color=False,
        )
        self.assertEqual(tui_picker.cell_width(vis_comp), 50)
        self.assertIn("Qwen 4", vis_comp)

        tokens = self.picker._live_search_tokens(item, in_origin_window=True, is_origin_pane=False)
        for expected in ("qwen4-max", "Qwen 4 Max", "qwen4", "max", "c/qwen4"):
            self.assertIn(expected, tokens)

        # Preview includes Harness, Model, and effort
        with tempfile.TemporaryDirectory(prefix="ap-prev-") as td:
            tmp = Path(td)
            with mock.patch.object(self.picker.live_sessions, "list_live_panes", return_value=[item]), \
                 mock.patch.object(self.picker, "_tmux_run", return_value=subprocess.CompletedProcess([], 0, stdout="line1\n", stderr="")):
                srv = self.picker.SessionPickerServer(
                    origin_pane="%999",
                    origin_window="@10",
                    env={"HOME": td, "NO_COLOR": "1"},
                    include_disk=False,
                    columns=128,
                    records_file=tmp / "r",
                    raw_flag=tmp / "raw",
                )
                prev = srv.render_live_preview("%144", "claude", item.session_id, 60, 20)
                self.assertIn("Harness: Claude Code (c/qwen4)", prev)
                self.assertIn("Model: Qwen 4 Max (qwen4-max)  max  [claude_statusline]", prev)


class WorkstationBorderIdentityTmuxTests(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("tmux"):
            self.skipTest("tmux is required")
        self.sock = f"aipane-ident-test-{os.getpid()}-{id(self)}"
        self.env = {k: v for k, v in os.environ.items() if k not in {"TMUX", "TMUX_PANE"}}
        self._tmux("new-session", "-d", "-s", "t", "-n", "w", "sleep 120")
        self._tmux("source-file", str(ROOT / "conf/tmux-workstation.conf"))
        self.p1 = self._tmux("display-message", "-p", "-t", "t:w.1", "#{pane_id}").stdout.strip()

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.sock, "kill-server"], capture_output=True, check=False)

    def _tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-L", self.sock, *args],
            capture_output=True,
            text=True,
            env=self.env,
            check=True,
        )

    def test_border_shows_chip_when_busy_or_idle_and_hides_on_owner_mismatch(self) -> None:
        # Initially plain command (sleep): no chip
        border_plain = self._tmux("display-message", "-p", "-t", self.p1, "#{E:pane-border-format}").stdout
        self.assertEqual(self._tmux("display-message", "-p", "-t", self.p1, "#{E:@aipane-pane-ident}").stdout.strip(), "")
        self.assertNotIn("c/qwen4", border_plain)

        # Matching owner + busy -> both * and c/qwen4 shown
        self._tmux("set-option", "-p", "-t", self.p1, "@tmux-window-wrap-activity", "sleep")
        self._tmux("set-option", "-p", "-t", self.p1, PANE_IDENTITY_OWNER_OPTION, "sleep")
        self._tmux("set-option", "-p", "-t", self.p1, PANE_IDENTITY_CHIP_OPTION, "c/qwen4")
        border_busy = self._tmux("display-message", "-p", "-t", self.p1, "#{E:pane-border-format}").stdout
        self.assertIn(" * ", border_busy)
        self.assertIn(" c/qwen4", border_busy)

        # Idle (clear activity) -> * disappears, c/qwen4 PERSISTS!
        self._tmux("set-option", "-p", "-u", "-t", self.p1, "@tmux-window-wrap-activity")
        border_idle = self._tmux("display-message", "-p", "-t", self.p1, "#{E:pane-border-format}").stdout
        self.assertNotIn(" * ", border_idle)
        self.assertIn(" c/qwen4", border_idle)

        # Owner mismatch (simulated exit back to shell) -> c/qwen4 hides INSTANTLY!
        self._tmux("set-option", "-p", "-t", self.p1, PANE_IDENTITY_OWNER_OPTION, "codex")
        border_exited = self._tmux("display-message", "-p", "-t", self.p1, "#{E:pane-border-format}").stdout
        self.assertEqual(self._tmux("display-message", "-p", "-t", self.p1, "#{E:@aipane-pane-ident}").stdout.strip(), "")
        self.assertNotIn("c/qwen4", border_exited)

    def test_publish_diff_before_write_and_clear(self) -> None:
        # Create a pane whose command matches `codex` isn't required if we mock compatibility;
        # use real publish_pane_identity with patched command_compatible_with_harness for `sleep`.
        with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True):
            wrote1 = agent_identity.publish_pane_identity(
                self.p1,
                harness="codex",
                model_id="gpt-6.2-astra",
                effort="max",
                source="codex_rollout",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertTrue(wrote1)
            # Identical second publish must NOT write tmux options (Mode 2026 guard)
            wrote2 = agent_identity.publish_pane_identity(
                self.p1,
                harness="codex",
                model_id="gpt-6.2-astra",
                effort="max",
                source="codex_rollout",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertFalse(wrote2)

            # Model switch updates immediately
            wrote3 = agent_identity.publish_pane_identity(
                self.p1,
                harness="codex",
                model_id="gpt-6.2-sol",
                effort="xhigh",
                source="codex_rollout",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertTrue(wrote3)
            chip = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_CHIP_OPTION}}}").stdout.strip()
            self.assertEqual(chip, "x/sol")
            rec_raw = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip()
            rec = agent_identity.PaneIdentity.from_record_json(rec_raw)
            assert rec is not None
            self.assertEqual(rec.effort, "xhigh")

            # Authoritative snapshot clearing effort back to default must NOT keep stale xhigh
            wrote4 = agent_identity.publish_pane_identity(
                self.p1,
                harness="codex",
                model_id="gpt-6.2-sol",
                effort="",
                source="codex_rollout",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertTrue(wrote4)
            rec2 = agent_identity.PaneIdentity.from_record_json(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip()
            )
            assert rec2 is not None
            self.assertEqual(rec2.effort, "")

        # Clear removes all identity options; second clear is a no-op
        self.assertTrue(agent_identity.clear_pane_identity(self.p1, environment=self.env, socket_name=self.sock))
        self.assertFalse(agent_identity.clear_pane_identity(self.p1, environment=self.env, socket_name=self.sock))


if __name__ == "__main__":
    unittest.main()

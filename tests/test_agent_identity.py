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
import agent_tones  # noqa: E402
import live_sessions  # noqa: E402
import tui_picker  # noqa: E402
from agent_activity_contract import (  # noqa: E402
    PANE_IDENTITY_CHIP_OPTION,
    PANE_IDENTITY_OWNER_OPTION,
    PANE_IDENTITY_RECORD_OPTION,
    PANE_IDENTITY_TONE_OPTION,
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
            ("agy", "Gemini Helium (XHigh)", "Gemini Helium (XHigh)", "a/helium", "Helium"),
            ("agy", "Gemini 4 Helium (XHigh)", "Gemini 4 Helium (XHigh)", "a/helium", "Helium"),
            ("agy", "gemini-helium-xhigh", "", "a/helium", "Helium"),
            ("agy", "gemini-4-helium-xhigh", "", "a/helium", "Helium"),
            ("agy", "gemini-4-helium-tiered-high", "", "a/helium", "Helium"),
            ("agy", "gcp/gemini-helium", "", "a/helium", "Helium"),
            ("agy", "helium", "", "a/helium", "Helium"),
            ("agy", "Orchestrator (Neon)", "Orchestrator (Neon)", "a/orch-neon", "Orch Neon"),
            ("agy", "Orchestrator (Neon) [1m]", "Orchestrator (Neon) [1m]", "a/orch-neon", "Orch Neon"),
            ("agy", "Orchestrator [1m] (Neon)", "Orchestrator [1m] (Neon)", "a/orch-neon", "Orch Neon"),
            ("agy", "Orchestrator (Neon) · Google", "Orchestrator (Neon) · Google", "a/orch-neon", "Orch Neon"),
            ("agy", "Orchestrator (Neon) (XHigh)", "Orchestrator (Neon) (XHigh)", "a/orch-neon", "Orch Neon"),
            ("agy", "orchestrator-neon-xhigh", "", "a/orch-neon", "Orch Neon"),
            ("claude", "Orchestrator (Neon) [1m]", "Orchestrator (Neon) [1m]", "c/orch-neon", "Orch Neon"),
            ("claude", "Orchestrator [1m] (Neon)", "Orchestrator [1m] (Neon)", "c/orch-neon", "Orch Neon"),
            ("claude", "Orchestrator (Neon) · Google", "Orchestrator (Neon) · Google", "c/orch-neon", "Orch Neon"),
            ("claude", "Orchestrator (Neon) (XHigh)", "Orchestrator (Neon) (XHigh)", "c/orch-neon", "Orch Neon"),
            ("claude", "orchestrator-neon-xhigh", "", "c/orch-neon", "Orch Neon"),
            ("claude", "orchestrator-neon-custom", "", "c/orchestr", "orchestrator-neo"),
            ("agy", "Orchestrator (Carbon)", "Orchestrator (Carbon)", "a/orch-carb", "Orch Carbon"),
            ("agy", "Orchestrator (Argon)", "Orchestrator (Argon)", "a/orch-arg", "Orch Argon"),
            ("agy", "Orchestrator (Hydrogen)", "Orchestrator (Hydrogen)", "a/orch-hyd", "Orch Hydrogen"),
            ("agy", "Orchestrator (Helium)", "Orchestrator (Helium)", "a/orch-hel", "Orch Helium"),
            ("agy", "Orchestrator", "Orchestrator", "a/orch", "Orchestrator"),
            ("agy", "gemini-pro-orchestrator-neon", "", "a/orch-neon", "Orch Neon"),
            ("agy", "gemini-pro-orchestrator-carbon", "", "a/orch-carb", "Orch Carbon"),
            ("agy", "gemini-pro-orchestrator-argon", "", "a/orch-arg", "Orch Argon"),
            ("agy", "gemini-pro-orchestrator-hydrogen", "", "a/orch-hyd", "Orch Hydrogen"),
            ("agy", "gemini-pro-orchestrator-helium", "", "a/orch-hel", "Orch Helium"),
            ("agy", "gemini-pro-orchestrator", "Orchestrator (Carbon)", "a/orch-carb", "Orch Carbon"),
            ("agy", "gemini-pro-orchestrator", "", "a/orch", "Orchestrator"),
            ("claude", "orchestrator-v1", "", "c/orchestr", "orchestrator-v1"),
            ("codex", "orchestrator", "", "x/orchestr", "orchestrator"),
            ("pi", "my-orchestrator-agent", "", "p/my-orche", "my-orchestrator-"),
            ("dsh", "orchestrator", "", "d/orchestr", "orchestrator"),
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
            ("claude", "minimax/deepseek-flash", "", "c/ds-fl", "DS V4.1 Flash"),
            ("pi", "minimax/deepseek-flash", "", "p/ds-fl", "DS V4.1 Flash"),
            ("claude", "minimax-cn/deepseek-flash", "", "c/ds-fl", "DS V4.1 Flash"),
            ("claude", "mplan/deepseek-flash", "", "c/ds-fl", "DS V4.1 Flash"),
            ("claude", "bailian/qwen4-max", "", "c/qwen4", "Qwen 4 Max"),
            ("claude", "deepseek-api/deepseek-v3.2", "", "c/ds-v3.2", "DeepSeek v3.2"),
            ("claude", "deepseek-official/deepseek-v4-pro", "", "c/ds-v4", "DS V4 Pro"),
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
            harness="claude", owner="2.1.340", model_id="qwen4-max-alpha", pane_id="%1",
        )
        p2 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="qwen4-max-beta", pane_id="%2",
        )
        assert p1 is not None and p2 is not None
        self.assertEqual((p1.tone, p2.tone), ("q", "q"))
        # Force same initial chip to test disambiguation
        colliding = {
            "%1": agent_identity.PaneIdentity(**{**p1.__dict__, "chip": "c/qwen4", "model_short": "qwen4"}),
            "%2": agent_identity.PaneIdentity(**{**p2.__dict__, "chip": "c/qwen4", "model_short": "qwen4"}),
        }
        resolved = agent_identity.disambiguate_chips(colliding, {"%1": "@1", "%2": "@1"})
        self.assertNotEqual(resolved["%1"].chip, resolved["%2"].chip)
        # Disambiguation rewrites chip only; brand tone stays untouched
        self.assertEqual(resolved["%1"].tone, "q")
        self.assertEqual(resolved["%2"].tone, "q")

    def test_provider_prefixes_in_sync_with_agent_tones(self) -> None:
        self.assertEqual(agent_identity._PROVIDER_PREFIXES, agent_tones.PROVIDER_PREFIXES)
        prefix_keys = {p.rstrip("/-") for p in agent_tones.PROVIDER_PREFIXES}
        self.assertEqual(set(agent_identity._PROVIDER_SHORT_TAGS.keys()), prefix_keys)
        self.assertEqual(
            len(set(agent_identity._PROVIDER_SHORT_TAGS.values())),
            len(agent_identity._PROVIDER_SHORT_TAGS),
        )

    def test_window_chip_disambiguation_for_provider_prefix_siblings(self) -> None:
        # 1. Bare DeepSeek Flash vs MiniMax M Plan DeepSeek Flash in same window
        p1 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="deepseek-flash", pane_id="%1",
        )
        p2 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="minimax/deepseek-flash", pane_id="%2",
        )
        assert p1 is not None and p2 is not None
        self.assertEqual((p1.chip, p2.chip), ("c/ds-fl", "c/ds-fl"))
        resolved = agent_identity.disambiguate_chips({"%1": p1, "%2": p2}, {"%1": "@1", "%2": "@1"})
        self.assertEqual(resolved["%1"].chip, "c/ds-fl")
        self.assertEqual(resolved["%2"].chip, "c/ds-fl-mm")
        self.assertEqual((resolved["%1"].tone, resolved["%2"].tone), ("d", "d"))

        # 2. Bare Qwen 4 Max vs OpenRouter Qwen 4 Max in same window
        q1 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="qwen4-max", pane_id="%3",
        )
        q2 = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="openrouter/qwen4-max", pane_id="%4",
        )
        assert q1 is not None and q2 is not None
        q_res = agent_identity.disambiguate_chips({"%3": q1, "%4": q2}, {"%3": "@1", "%4": "@1"})
        self.assertEqual(q_res["%3"].chip, "c/qwen4")
        self.assertEqual(q_res["%4"].chip, "c/qwen4-or")
        self.assertEqual((q_res["%3"].tone, q_res["%4"].tone), ("q", "q"))

        # 3. Two prefixed channels without bare sibling (Pi)
        m1 = agent_identity.build_pane_identity(
            harness="pi", owner="pi", model_id="minimax/deepseek-flash", pane_id="%5",
        )
        m2 = agent_identity.build_pane_identity(
            harness="pi", owner="pi", model_id="openrouter/deepseek-flash", pane_id="%6",
        )
        assert m1 is not None and m2 is not None
        m_res = agent_identity.disambiguate_chips({"%5": m1, "%6": m2}, {"%5": "@1", "%6": "@1"})
        self.assertEqual(m_res["%5"].chip, "p/ds-fl-mm")
        self.assertEqual(m_res["%6"].chip, "p/ds-fl-or")

        # 4. Duplicate prefixed panes alongside bare keep consistent chips
        p2b = agent_identity.build_pane_identity(
            harness="claude", owner="2.1.340", model_id="minimax/deepseek-flash", pane_id="%7",
        )
        assert p2b is not None
        dup_res = agent_identity.disambiguate_chips(
            {"%1": p1, "%2": p2, "%7": p2b},
            {"%1": "@1", "%2": "@1", "%7": "@1"},
        )
        self.assertEqual(dup_res["%1"].chip, "c/ds-fl")
        self.assertEqual(dup_res["%2"].chip, "c/ds-fl-mm")
        self.assertEqual(dup_res["%7"].chip, "c/ds-fl-mm")

        # 5. Different windows do not disambiguate each other
        diff_win = agent_identity.disambiguate_chips({"%1": p1, "%2": p2}, {"%1": "@1", "%2": "@2"})
        self.assertEqual((diff_win["%1"].chip, diff_win["%2"].chip), ("c/ds-fl", "c/ds-fl"))

        # 6. Mixed 4-way model-body + prefix collision stays collision-free and within width limit
        mixed_models = [
            "deepseek-v4",
            "minimax/deepseek-v4",
            "deepseek-v4-pro",
            "minimax/deepseek-v4-pro",
        ]
        mixed_idents = {}
        mixed_wins = {}
        for idx, mid in enumerate(mixed_models, 10):
            ident = agent_identity.build_pane_identity(
                harness="claude", owner="2.1.340", model_id=mid, pane_id=f"%{idx}",
            )
            assert ident is not None
            mixed_idents[f"%{idx}"] = ident
            mixed_wins[f"%{idx}"] = "@1"
        mixed_res = agent_identity.disambiguate_chips(mixed_idents, mixed_wins)
        mixed_chips = [mixed_res[f"%{idx}"].chip for idx in range(10, 14)]
        self.assertEqual(len(set(mixed_chips)), 4, f"expected 4 distinct chips, got {mixed_chips}")
        for chip in mixed_chips:
            self.assertTrue(chip.isascii())
            self.assertLessEqual(len(chip.split("/", 1)[1]), 9)

    def test_agy_helium_and_orchestrator_non_collision_and_tones(self) -> None:
        neon = agent_identity.build_pane_identity(
            harness="agy", owner="agy", model_id="Gemini 4 Neon (XHigh)",
            display_name="Gemini 4 Neon (XHigh)", pane_id="%20",
        )
        orch_neon = agent_identity.build_pane_identity(
            harness="agy", owner="agy", model_id="Orchestrator (Neon)",
            display_name="Orchestrator (Neon)", pane_id="%21",
        )
        orch_carb = agent_identity.build_pane_identity(
            harness="agy", owner="agy", model_id="Orchestrator (Carbon)",
            display_name="Orchestrator (Carbon)", pane_id="%22",
        )
        helium = agent_identity.build_pane_identity(
            harness="agy", owner="agy", model_id="Gemini Helium (XHigh)",
            display_name="Gemini Helium (XHigh)", pane_id="%23",
        )
        assert neon is not None and orch_neon is not None and orch_carb is not None and helium is not None
        self.assertEqual((neon.tone, orch_neon.tone, orch_carb.tone, helium.tone), ("a", "a", "a", "a"))
        resolved = agent_identity.disambiguate_chips(
            {"%20": neon, "%21": orch_neon, "%22": orch_carb, "%23": helium},
            {"%20": "@1", "%21": "@1", "%22": "@1", "%23": "@1"},
        )
        self.assertEqual(resolved["%20"].chip, "a/neon")
        self.assertEqual(resolved["%21"].chip, "a/orch-neon")
        self.assertEqual(resolved["%22"].chip, "a/orch-carb")
        self.assertEqual(resolved["%23"].chip, "a/helium")
        for ident in resolved.values():
            self.assertEqual(ident.tone, "a")
            self.assertLessEqual(len(ident.chip.split("/", 1)[1]), 9)

        # Slug-as-ID Orchestrator variants keep distinct chips and tone "a"
        slug_cases = [
            ("gemini-pro-orchestrator-neon", "", "a/orch-neon"),
            ("gemini-pro-orchestrator-carbon", "", "a/orch-carb"),
            ("gemini-pro-orchestrator-argon", "", "a/orch-arg"),
            ("gemini-pro-orchestrator-hydrogen", "", "a/orch-hyd"),
            ("gemini-pro-orchestrator-helium", "", "a/orch-hel"),
            ("gemini-pro-orchestrator", "Orchestrator (Carbon)", "a/orch-carb"),
            ("gemini-pro-orchestrator", "", "a/orch"),
        ]
        for model_id, display, expected_chip in slug_cases:
            ident = agent_identity.build_pane_identity(
                harness="agy", owner="agy", model_id=model_id, display_name=display, pane_id="%30",
            )
            assert ident is not None
            self.assertEqual(ident.chip, expected_chip)
            self.assertEqual(ident.tone, "a")

        # Cross-harness generic orchestrator names stay non-Gemini
        for harness, owner, model_id in (
            ("claude", "2.1.340", "orchestrator-v1"),
            ("codex", "codex", "orchestrator"),
            ("pi", "pi", "my-orchestrator-agent"),
            ("dsh", "dsh", "orchestrator"),
        ):
            ident = agent_identity.build_pane_identity(
                harness=harness, owner=owner, model_id=model_id, pane_id="%31",
            )
            assert ident is not None
            self.assertFalse(ident.model_short.startswith("orch-") or ident.model_short == "orch")
            self.assertEqual(ident.tone, "n")

    def test_build_pane_identity_and_record_roundtrip_with_legacy_v1_compat(self) -> None:
        ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.340",
            model_id="qwen4-max",
            display_name="Qwen 4 Max",
            effort="max",
            source="claude_statusline",
            pane_id="%1",
        )
        assert ident is not None
        self.assertEqual(ident.chip, "c/qwen4")
        self.assertEqual(ident.tone, "q")

        rec_dict = ident.to_record_dict()
        self.assertEqual(rec_dict["version"], 1)
        self.assertEqual(rec_dict["tone"], "q")

        parsed = agent_identity.PaneIdentity.from_record_json(ident.to_record_json())
        assert parsed is not None
        self.assertEqual(parsed.tone, "q")
        self.assertEqual(parsed.semantic_key(), ident.semantic_key())

        # Legacy v1 JSON without `"tone"` derives tone from (harness, model_id, model_display)
        legacy_dict = dict(rec_dict)
        legacy_dict.pop("tone")
        legacy_parsed = agent_identity.PaneIdentity.from_record_json(json.dumps(legacy_dict))
        assert legacy_parsed is not None
        self.assertEqual(legacy_parsed.tone, "q")

        # Router CLI with non-brand model or empty model gets neutral tone "n"
        glm_ident = agent_identity.build_pane_identity(harness="claude", owner="2.1.340", model_id="glm-5.4")
        empty_claude = agent_identity.build_pane_identity(harness="claude", owner="2.1.340")
        empty_codex = agent_identity.build_pane_identity(harness="codex", owner="codex")
        assert glm_ident is not None and empty_claude is not None and empty_codex is not None
        self.assertEqual(glm_ident.tone, "n")
        self.assertEqual(empty_claude.tone, "n")
        self.assertEqual(empty_codex.tone, "x")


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
        source_batches: list[str] = []
        refresh_calls: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                if "source-file" in cmd:
                    source_batches.append(kwargs.get("input") or "")
                elif "run-shell" in cmd and "-C" in cmd:
                    refresh_calls.append(cmd)
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True), \
             mock.patch.object(agent_identity.subprocess, "run", side_effect=spy_run):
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
            self.assertEqual(len(source_batches), 1)
            self.assertIn(PANE_IDENTITY_TONE_OPTION, source_batches[0])
            self.assertNotIn("refresh-client -S", source_batches[0])
            self.assertEqual(len(refresh_calls), 1)
            tone1 = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip()
            self.assertEqual(tone1, "x")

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
            self.assertEqual(len(source_batches), 1)
            self.assertEqual(len(refresh_calls), 1)

            # Model switch updates immediately and issues separate best-effort refresh-client -S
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
            self.assertEqual(len(source_batches), 2)
            self.assertNotIn("refresh-client -S", source_batches[1])
            self.assertEqual(len(refresh_calls), 2)
            chip = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_CHIP_OPTION}}}").stdout.strip()
            self.assertEqual(chip, "x/sol")
            tone3 = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip()
            self.assertEqual(tone3, "x")
            rec_raw = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip()
            rec = agent_identity.PaneIdentity.from_record_json(rec_raw)
            assert rec is not None
            self.assertEqual(rec.effort, "xhigh")
            self.assertEqual(rec.tone, "x")

            # Authoritative snapshot clearing effort back to default must NOT keep stale xhigh
            # AND must NOT trigger refresh-client -S because owner/chip/tone did not change!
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
            self.assertEqual(len(source_batches), 3)
            self.assertEqual(len(refresh_calls), 2)
            self.assertNotIn(PANE_IDENTITY_OWNER_OPTION, source_batches[2])
            self.assertNotIn(PANE_IDENTITY_CHIP_OPTION, source_batches[2])
            self.assertNotIn(PANE_IDENTITY_TONE_OPTION, source_batches[2])
            rec2 = agent_identity.PaneIdentity.from_record_json(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip()
            )
            assert rec2 is not None
            self.assertEqual(rec2.effort, "")

            # Cross-brand switch updates @aipane-ident-tone and triggers separate refresh-client -S
            wrote5 = agent_identity.publish_pane_identity(
                self.p1,
                harness="claude",
                model_id="qwen4-max",
                effort="max",
                source="claude_statusline",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertTrue(wrote5)
            self.assertEqual(len(source_batches), 4)
            self.assertIn(PANE_IDENTITY_TONE_OPTION, source_batches[3])
            self.assertEqual(len(refresh_calls), 3)
            tone5 = self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip()
            self.assertEqual(tone5, "q")

            # Legacy pane missing @aipane-ident-tone scalar gets backfilled once, then zero-write
            self._tmux("set-option", "-p", "-u", "-t", self.p1, PANE_IDENTITY_TONE_OPTION)
            wrote6 = agent_identity.publish_pane_identity(
                self.p1,
                harness="claude",
                model_id="qwen4-max",
                effort="max",
                source="claude_statusline",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertTrue(wrote6)
            self.assertEqual(len(source_batches), 5)
            self.assertIn(PANE_IDENTITY_TONE_OPTION, source_batches[4])
            self.assertEqual(len(refresh_calls), 4)
            wrote7 = agent_identity.publish_pane_identity(
                self.p1,
                harness="claude",
                model_id="qwen4-max",
                effort="max",
                source="claude_statusline",
                environment=self.env,
                socket_name=self.sock,
            )
            self.assertFalse(wrote7)
            self.assertEqual(len(source_batches), 5)
            self.assertEqual(len(refresh_calls), 4)

        # Clear removes all identity options including @aipane-ident-tone; second clear is a no-op
        self.assertTrue(agent_identity.clear_pane_identity(self.p1, environment=self.env, socket_name=self.sock))
        self.assertEqual(
            self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
            "",
        )
        self.assertFalse(agent_identity.clear_pane_identity(self.p1, environment=self.env, socket_name=self.sock))

    def test_refresh_failure_and_refresh_false_do_not_poison_write_return_value(self) -> None:
        refresh_calls: list[list[str]] = []
        real_run = subprocess.run

        def failing_refresh_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "run-shell" in cmd and "-C" in cmd:
                refresh_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="client vanished")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True), \
             mock.patch.object(agent_identity.subprocess, "run", side_effect=failing_refresh_run):
            # 1. refresh=True with failing refresh still returns True when set-option succeeded
            self.assertTrue(
                agent_identity.publish_pane_identity(
                    self.p1,
                    harness="claude",
                    model_id="qwen4-max",
                    source="claude_statusline",
                    environment=self.env,
                    socket_name=self.sock,
                    refresh=True,
                )
            )
            self.assertEqual(len(refresh_calls), 1)
            self.assertEqual(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
                "q",
            )

            # 2. refresh=False skips refresh-client -S completely while still writing options
            self.assertTrue(
                agent_identity.publish_pane_identity(
                    self.p1,
                    harness="claude",
                    model_id="kimi-k3",
                    source="claude_statusline",
                    environment=self.env,
                    socket_name=self.sock,
                    refresh=False,
                )
            )
            self.assertEqual(len(refresh_calls), 1)
            self.assertEqual(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
                "k",
            )

            # 3. clear_pane_identity with failing refresh still returns True
            self.assertTrue(
                agent_identity.clear_pane_identity(
                    self.p1,
                    environment=self.env,
                    socket_name=self.sock,
                    refresh=True,
                )
            )
            self.assertEqual(len(refresh_calls), 2)
            self.assertEqual(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
                "",
            )

    def test_publish_lock_timeout_returns_false_without_blocking(self) -> None:
        import fcntl
        import hashlib
        import time

        with tempfile.TemporaryDirectory(prefix="aipane-lock-test-") as td:
            env = {**self.env, "XDG_STATE_HOME": td}
            pre = agent_identity._read_tmux_pane_identity_state(self.p1, environment=env, socket_name=self.sock)
            assert pre is not None
            lock_key = f"{pre['socket_path']}:{pre['server_pid']}"
            lock_dir = Path(td) / "aipane" / "identity-locks"
            lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            digest = hashlib.sha256(f"{lock_key}:{self.p1}".encode("utf-8")).hexdigest()[:16]
            lock_path = lock_dir / f"{digest}.lock"
            holder_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                t0 = time.monotonic()
                with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True):
                    wrote = agent_identity.publish_pane_identity(
                        self.p1,
                        harness="codex",
                        model_id="gpt-6.2-astra",
                        environment=env,
                        socket_name=self.sock,
                        lock_timeout=0.05,
                    )
                elapsed = time.monotonic() - t0
                self.assertFalse(wrote)
                self.assertLess(elapsed, 0.5)
            finally:
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
                os.close(holder_fd)

            # Once lock is released, publish with lock_timeout succeeds cleanly
            with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True):
                wrote_after = agent_identity.publish_pane_identity(
                    self.p1,
                    harness="codex",
                    model_id="gpt-6.2-astra",
                    environment=env,
                    socket_name=self.sock,
                    lock_timeout=0.5,
                )
            self.assertTrue(wrote_after)

    def test_publish_preserves_tone_for_opaque_model_with_long_display_name(self) -> None:
        with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True):
            # Initial publish resolves tone="c" from display_name even though compact display falls back to model_id
            self.assertTrue(
                agent_identity.publish_pane_identity(
                    self.p1,
                    harness="claude",
                    model_id="deployment-1234",
                    display_name="Claude Sonnet 4.5 Extended",
                    source="claude_statusline",
                    environment=self.env,
                    socket_name=self.sock,
                )
            )
            self.assertEqual(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
                "c",
            )
            # Subsequent partial publish without display_name must keep tone="c" (no c -> n oscillation)
            self.assertFalse(
                agent_identity.publish_pane_identity(
                    self.p1,
                    harness="claude",
                    model_id="deployment-1234",
                    display_name="",
                    source="claude_statusline",
                    environment=self.env,
                    socket_name=self.sock,
                )
            )
            self.assertEqual(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
                "c",
            )
            # Switching to a different opaque model_id DOES reclassify to "n"
            self.assertTrue(
                agent_identity.publish_pane_identity(
                    self.p1,
                    harness="claude",
                    model_id="deployment-9999",
                    display_name="",
                    source="claude_statusline",
                    environment=self.env,
                    socket_name=self.sock,
                )
            )
            self.assertEqual(
                self._tmux("display-message", "-p", "-t", self.p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(),
                "n",
            )

    def test_aipane_identity_cli_inspect_json_exposes_tone_and_tone_name(self) -> None:
        proc_invalid = subprocess.run(
            [sys.executable, str(ROOT / "bin/aipane-identity"), "inspect", "--pane", self.p1, "--socket-name", self.sock, "--json"],
            capture_output=True,
            text=True,
            env=self.env,
            check=True,
        )
        data_invalid = json.loads(proc_invalid.stdout)
        self.assertFalse(data_invalid["valid"])
        self.assertEqual(data_invalid["chip"], "")
        self.assertEqual(data_invalid["tone"], "")
        self.assertEqual(data_invalid["tone_name"], "")
        self.assertIsNone(data_invalid["identity"])

        loader = importlib.machinery.SourceFileLoader("aipane_identity_cli_test", str(ROOT / "bin/aipane-identity"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)
        with mock.patch.object(agent_identity, "command_compatible_with_harness", return_value=True):
            self.assertTrue(
                agent_identity.publish_pane_identity(
                    self.p1,
                    harness="claude",
                    model_id="kimi-k3",
                    display_name="Kimi K3",
                    effort="max",
                    source="claude_statusline",
                    environment=self.env,
                    socket_name=self.sock,
                )
            )
            import io
            buf = io.StringIO()
            with mock.patch.object(sys, "argv", ["aipane-identity", "inspect", "--pane", self.p1, "--socket-name", self.sock, "--json"]), \
                 mock.patch.object(sys, "stdout", buf):
                rc = cli_mod.main()
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["valid"])
            self.assertEqual(out["chip"], "c/k3")
            self.assertEqual(out["tone"], "k")
            self.assertEqual(out["tone_name"], "kimi")
            self.assertEqual(out["identity"]["tone"], "k")
            self.assertEqual(out["identity"]["chip"], "c/k3")


if __name__ == "__main__":
    unittest.main()

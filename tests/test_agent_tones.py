#!/usr/bin/env python3
"""Unit tests for lib/agent_tones.py: brand classification, anchor parsing, and OKLab ramps."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import agent_tones  # noqa: E402


class AgentTonesModuleIsolationTests(unittest.TestCase):
    def test_import_has_zero_heavy_or_detector_dependencies(self) -> None:
        program = (
            "import builtins, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "forbidden = {'sqlite3', 'subprocess', 'agent_identity', 'agent_activity', 'live_sessions'}\n"
            "orig_import = builtins.__import__\n"
            "def guarded(name, *args, **kwargs):\n"
            "    root = name.split('.', 1)[0]\n"
            "    if root in forbidden:\n"
            "        raise AssertionError('forbidden import: ' + name)\n"
            "    return orig_import(name, *args, **kwargs)\n"
            "builtins.__import__ = guarded\n"
            "import agent_tones\n"
            "assert agent_tones.resolve_agent_tone('claude', 'qwen4-max') == 'q'\n"
            "assert len(agent_tones.derive_oklab_ramp('9E561B', 'light')) == 13\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", program, str(ROOT / "lib")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class AgentTonesContractAndClassificationTests(unittest.TestCase):
    def test_constants_and_canonical_tone_code(self) -> None:
        self.assertEqual(agent_tones.TONE_CODES, ("c", "x", "a", "g", "k", "q", "m", "d"))
        self.assertEqual(agent_tones.NEUTRAL_TONE, "n")
        self.assertEqual(agent_tones.VALID_TONES, frozenset({"c", "x", "a", "g", "k", "q", "m", "d", "n"}))
        self.assertEqual(set(agent_tones.DEFAULT_TONE_ANCHORS.keys()), set(agent_tones.TONE_CODES))
        self.assertEqual(
            agent_tones.TONE_NAMES,
            {
                "c": "claude",
                "x": "openai",
                "a": "gemini",
                "g": "grok",
                "k": "kimi",
                "q": "qwen",
                "m": "minimax",
                "d": "deepseek",
                "n": "neutral",
            },
        )
        for code, name in agent_tones.TONE_NAMES.items():
            self.assertEqual(agent_tones.canonical_tone_code(code), code)
            self.assertEqual(agent_tones.canonical_tone_code(code.upper()), code)
            self.assertEqual(agent_tones.canonical_tone_code(name), code)
            self.assertEqual(agent_tones.canonical_tone_code(f"  {name.upper()}  "), code)
            self.assertEqual(agent_tones.tone_name(code), name)
            self.assertEqual(agent_tones.tone_name(name), name)

        for bad in ("", "   ", "z", "p", "unknown", "anthropic", "claude-code", None):
            self.assertEqual(agent_tones.canonical_tone_code(bad), "")  # type: ignore[arg-type]

    def test_model_family_classification_and_router_isolation(self) -> None:
        cases = [
            # Multi-model router (`claude`) routing to all 8 brands + explicit neutral
            ("claude", "kimi-k3", "Kimi K3", "k"),
            ("claude", "kimi-k3.1-pro", "Kimi K3.1 Pro", "k"),
            ("claude", "k2.5", "", "k"),
            ("claude", "k3hs", "", "k"),
            ("claude", "moonshot-v1-128k", "", "k"),
            ("claude", "qwen4-max", "Qwen 4 Max", "q"),
            ("claude", "qwq-32b", "", "q"),
            ("claude", "minimax/MiniMax-M4", "MiniMax M4", "m"),
            ("claude", "m4", "", "m"),
            ("claude", "m2.5", "", "m"),
            ("claude", "m3-pro", "", "m"),
            ("claude", "abab6.5s-chat", "", "m"),
            ("claude", "openrouter/claude-opus-5.5", "Claude Opus 5.5 · OpenRouter", "c"),
            ("claude", "claude-sonnet-4-6-20260301", "", "c"),
            ("claude", "claude-opus-4-6[1m]", "", "c"),
            ("claude", "opus[1m]", "", "c"),
            ("claude", "sonnet[1m]", "", "c"),
            ("claude", "sonnet-4.6", "", "c"),
            ("claude", "haiku-4.5", "", "c"),
            ("claude", "fable-1.0", "", "c"),
            ("claude", "glm-5.4", "GLM 5.4", "n"),
            ("claude", "mimo-v2.6:9b", "MiMo-V2.6 9B (Local)", "n"),
            ("claude", "grok-4.7", "Grok 4.7", "g"),
            ("claude", "deepseek-v4-pro", "", "d"),
            ("claude", "ds-r1", "", "d"),
            ("claude", "gpt-6.2-astra", "", "x"),
            ("claude", "o1-pro", "", "x"),
            ("claude", "o3-mini", "", "x"),
            ("claude", "o4-mini", "", "x"),
            ("claude", "codex-mini", "", "x"),
            ("claude", "sol", "", "x"),
            ("claude", "luna", "", "x"),
            ("claude", "terra", "", "x"),
            ("claude", "gemini-2.5-pro", "", "a"),
            ("claude", "neon", "", "a"),
            ("claude", "argon", "", "a"),
            ("claude", "carbon", "", "a"),
            ("claude", "hydrogen", "", "a"),
            ("claude", "helium", "", "a"),
            ("claude", "gemini-helium-xhigh", "", "a"),
            ("claude", "gemini-4-helium-xhigh", "", "a"),
            ("claude", "gemini-4-helium-tiered-high", "", "a"),
            ("claude", "gcp/gemini-helium", "", "a"),
            ("claude", "gemini-pro-orchestrator", "", "a"),
            ("claude", "gemini-pro-orchestrator-neon", "", "a"),
            ("claude", "gemini-pro-orchestrator-carbon", "", "a"),
            ("claude", "gemini-pro-orchestrator-argon", "", "a"),
            ("claude", "gemini-pro-orchestrator-hydrogen", "", "a"),
            ("claude", "gemini-pro-orchestrator-helium", "", "a"),
            ("claude", "Orchestrator (Neon)", "Orchestrator (Neon)", "a"),
            ("claude", "Orchestrator (Neon) [1m]", "Orchestrator (Neon) [1m]", "a"),
            ("claude", "Orchestrator [1m] (Neon)", "Orchestrator [1m] (Neon)", "a"),
            ("claude", "Orchestrator (Neon) · Google", "Orchestrator (Neon) · Google", "a"),
            ("claude", "Orchestrator (Neon) (XHigh)", "Orchestrator (Neon) (XHigh)", "a"),
            ("claude", "Orchestrator (Neon) (Custom)", "Orchestrator (Neon) (Custom)", "n"),
            ("claude", "orchestrator-neon-xhigh", "", "a"),
            ("claude", "orchestrator-carbon", "", "a"),
            ("claude", "orchestrator-v1", "", "n"),
            ("claude", "Orchestrator", "", "n"),
            ("claude", "Orchestrator (v1)", "", "n"),
            ("claude", "orchestrator-neon-custom", "", "n"),
            ("codex", "orchestrator", "", "n"),
            ("pi", "my-orchestrator-agent", "", "n"),
            ("dsh", "orchestrator", "", "n"),
            ("pi", "unknown/Orchestrator (Neon)", "", "n"),
            # Pi router
            ("pi", "qwen4-max", "", "q"),
            ("pi", "glm-5.4", "", "n"),
            ("pi", "custom-unknown-model", "", "n"),
            # Single-brand native CLIs (full IDs + native shorthands)
            ("agy", "Gemini 4 Neon (XHigh)", "Gemini 4 Neon (XHigh)", "a"),
            ("agy", "Gemini Helium (XHigh)", "Gemini Helium (XHigh)", "a"),
            ("agy", "Gemini 4 Helium (XHigh)", "Gemini 4 Helium (XHigh)", "a"),
            ("agy", "gemini-helium-xhigh", "", "a"),
            ("agy", "gemini-4-helium-tiered-high", "", "a"),
            ("agy", "gcp/gemini-helium", "", "a"),
            ("agy", "helium", "", "a"),
            ("agy", "Orchestrator (Neon)", "Orchestrator (Neon)", "a"),
            ("agy", "Orchestrator (Carbon)", "Orchestrator (Carbon)", "a"),
            ("agy", "Orchestrator (Argon)", "Orchestrator (Argon)", "a"),
            ("agy", "Orchestrator (Hydrogen)", "Orchestrator (Hydrogen)", "a"),
            ("agy", "Orchestrator (Helium)", "Orchestrator (Helium)", "a"),
            ("antigravity", "Orchestrator", "Orchestrator", "a"),
            ("antigravity", "orchestrator-v1", "", "n"),
            ("agy", "gemini-pro-orchestrator", "Orchestrator (Carbon)", "a"),
            ("agy", "gemini-pro-orchestrator", "", "a"),
            ("agy", "gemini-pro-orchestrator-neon", "", "a"),
            ("agy", "gemini-pro-orchestrator-argon", "", "a"),
            ("antigravity", "gemini-4-carbon", "", "a"),
            ("agy", "hydro", "", "a"),
            ("antigravity", "2.5-pro", "", "a"),
            ("codex", "gpt-6.2-astra", "", "x"),
            ("codex", "5.4", "", "x"),
            ("codex", "5.4-codex", "", "x"),
            ("grok", "grok-4.7", "", "g"),
            ("grok", "4.7", "", "g"),
            ("grok", "4.6", "", "g"),
            ("grok", "4.7f", "", "g"),
            ("dsh", "deepseek-flash", "", "d"),
            ("dsh", "flash", "", "d"),
            ("dsh", "chat", "", "d"),
            ("dsh", "reasoner", "", "d"),
            ("dsh", "v4-pro", "", "d"),
            ("dsh", "r1", "", "d"),
            ("kimi", "kimi-code/k3.1-pro", "", "k"),
            ("kimi", "moonshot/k2.5", "", "k"),
            ("mcode", "minimax/MiniMax-M4", "", "m"),
            # Explicit non-brand & out-of-table models return "n" even on single-brand CLIs
            ("codex", "glm-5.4", "", "n"),
            ("dsh", "mimo-v2.6:9b", "", "n"),
            ("codex", "llama3.3:70b", "", "n"),
            ("dsh", "llama3.3:70b", "", "n"),
            ("dsh", "mistral-large", "", "n"),
            ("grok", "llama3.3:70b", "", "n"),
            ("antigravity", "mistral-large", "", "n"),
            ("kimi", "llama3.3:70b", "", "n"),
            ("mcode", "llama3.3:70b", "", "n"),
            # Third-party K2 models must NEVER be misclassified as Kimi
            ("p", "LLM360/K2-Think-V2", "", "n"),
            ("c", "LLM360/K2-Think-V2", "", "n"),
            ("p", "openrouter/LLM360/K2-Think-V2", "", "n"),
            ("p", "IFM/K2-Think-V2", "", "n"),
            ("c", "K2-Think-V2", "", "n"),
            # AWS Bedrock model IDs (with and without cross-region prefix)
            ("p", "us.anthropic.claude-sonnet-4-20250514-v1:0", "", "c"),
            ("c", "us.anthropic.claude-sonnet-4-20250514-v1:0", "", "c"),
            ("p", "anthropic.claude-sonnet-4", "", "c"),
            ("c", "eu.anthropic.claude-3-5-sonnet-20241022-v2:0", "", "c"),
            ("p", "ap.anthropic.claude-opus-4-6-v1", "", "c"),
            ("p", "global.anthropic.claude-opus-4-6", "", "c"),
            ("p", "us.deepseek.r1-v1:0", "", "d"),
            ("p", "us.qwen.qwen3-coder-v1:0", "", "q"),
            ("p", "us.openai.gpt-oss-120b-1:0", "", "x"),
            ("p", "us.meta.llama3-3-70b-instruct-v1:0", "", "n"),
            # Model brand beats harness when cross-routed
            ("codex", "claude-opus-4-6", "", "c"),
            ("antigravity", "gpt-6.2-sol", "", "x"),
        ]
        for harness, model_id, display, expected in cases:
            with self.subTest(harness=harness, model_id=model_id, display=display):
                self.assertEqual(agent_tones.resolve_agent_tone(harness, model_id, display), expected)

    def test_missing_placeholder_and_unknown_model_fallbacks(self) -> None:
        placeholders = ("", "unknown", "<synthetic>", "default", "auto", "  UNKNOWN  ")
        expected_by_harness = {
            "c": "n",
            "claude": "n",
            "claude-code": "n",
            "p": "n",
            "pi": "n",
            "a": "a",
            "agy": "a",
            "antigravity": "a",
            "x": "x",
            "codex": "x",
            "g": "g",
            "grok": "g",
            "k": "k",
            "kimi": "k",
            "kimi-code": "k",
            "m": "m",
            "mcode": "m",
            "minimax-code": "m",
            "d": "d",
            "dsh": "d",
            "dsh-tui": "d",
            "": "n",
            "unknown-cli": "n",
        }
        for harness, expected in expected_by_harness.items():
            for model in placeholders:
                with self.subTest(harness=harness, model=model):
                    self.assertEqual(agent_tones.resolve_agent_tone(harness, model, ""), expected)

        # Router CLIs stay neutral on unrecognized custom models too
        self.assertEqual(agent_tones.resolve_agent_tone("claude", "custom-alpha-one", ""), "n")
        self.assertEqual(agent_tones.resolve_agent_tone("pi", "solar-pro", ""), "n")
        # Boundary guards: numeric collisions must not misclassify
        self.assertEqual(agent_tones.resolve_agent_tone("claude", "solar-pro", ""), "n")
        self.assertEqual(agent_tones.resolve_agent_tone("claude", "k2000-model", ""), "n")
        self.assertEqual(agent_tones.resolve_agent_tone("claude", "m20-local", ""), "n")
        self.assertEqual(agent_tones.resolve_agent_tone("claude", "o10-preview", ""), "n")

    def test_provider_prefix_date_effort_and_display_name_stripping(self) -> None:
        cases = [
            ("claude", "openrouter/anthropic/claude-opus-4-6-20260301-max", "", "c"),
            ("claude", "gcp/gemini-2.5-pro-2026-03-01", "", "a"),
            ("claude", "vertex/gemini-4-neon", "", "a"),
            ("claude", "aiproxy/qwen4-max", "", "q"),
            ("claude", "openai/gpt-5.4-high", "", "x"),
            ("claude", "xai/grok-4.7-xhigh", "", "g"),
            ("claude", "minimax/MiniMax-M4", "", "m"),
            ("claude", "kimi-code/k3.1-pro", "", "k"),
            ("claude", "deepseek/deepseek-v4-pro", "", "d"),
            ("claude", "ollama/qwen3:32b", "", "q"),
            ("claude", "ollama/mimo-v2.6:9b", "", "n"),
            ("claude", "cursor-bridge/claude-sonnet-4-6", "", "c"),
            ("claude", "cx/gpt-5.4", "", "x"),
            ("claude", "cu/claude-haiku-4-5", "", "c"),
            ("claude", "router-codex-gpt-5-5-xhigh", "", "x"),
            ("claude", "router-cursor-claude-opus-5.5", "", "c"),
            ("claude", "router-qwen4-max", "", "q"),
            ("claude", "google/gemini-3-flash", "", "a"),
            # Channel prefixes (MiniMax M Plan, Bailian, DeepSeek API/Official)
            ("claude", "minimax/deepseek-flash", "", "d"),
            ("pi", "minimax/deepseek-flash", "", "d"),
            ("mcode", "minimax/deepseek-flash", "", "d"),
            ("claude", "minimax/DeepSeek-Flash", "", "d"),
            ("claude", "minimax/deepseek-v4-pro", "", "d"),
            ("claude", "minimax-cn/deepseek-flash", "", "d"),
            ("pi", "minimax-cn/deepseek-flash", "", "d"),
            ("claude", "minimax-cn/MiniMax-M4", "", "m"),
            ("claude", "minimax-mplan/deepseek-flash", "", "d"),
            ("pi", "mplan/deepseek-flash", "", "d"),
            ("claude", "bailian/qwen4-max", "", "q"),
            ("pi", "bailian-token-plan/qwen4-max", "", "q"),
            ("claude", "deepseek-api/deepseek-v3.2", "", "d"),
            ("pi", "deepseek-official/deepseek-v4-pro", "", "d"),
            # Unknown slash namespaces starting with a brand word must NEVER match
            # the brand rule against the namespace prefix itself.
            ("claude", "minimax-us/deepseek-flash", "DeepSeek V4.1 Flash · MiniMax US", "d"),
            ("pi", "minimax-us/deepseek-flash", "", "n"),
            ("mcode", "minimax-us/deepseek-flash", "", "n"),
            ("claude", "minimax-proxy/claude-opus-4", "", "n"),
            ("claude", "deepseek-proxy/minimax-m4", "", "n"),
            ("claude", "qwen-proxy/deepseek-flash", "", "n"),
            ("claude", "minimaxcorp/other-model", "", "n"),
            ("claude", "minimaximal-7b", "", "n"),
            # Display name fallback when model_id is opaque or placeholder
            ("claude", "unknown", "Qwen 4 Max", "q"),
            ("claude", "opaque-endpoint-42", "Claude Opus 5.5 · OpenRouter", "c"),
            ("claude", "", "6.2-Astra", "x"),
            ("claude", "", "DS V4.1 Flash", "d"),
        ]
        for harness, model_id, display, expected in cases:
            with self.subTest(harness=harness, model_id=model_id, display=display):
                self.assertEqual(agent_tones.resolve_agent_tone(harness, model_id, display), expected)


class AgentTonesColorMathTests(unittest.TestCase):
    RED_ALERT_COLORS = ("C34043", "B4637A", "F00000")

    def test_oklab_ramps_satisfy_all_perceptual_and_contrast_invariants(self) -> None:
        hex_re = re.compile(r"^[0-9A-F]{6}$")
        red_hues = [agent_tones.oklab_hue_degrees(c) for c in self.RED_ALERT_COLORS]

        for scheme, bg_hex, min_peak_contrast in (
            ("light", "FAF4ED", 4.5),
            ("dark", "1F1F28", 6.0),
        ):
            idx = 0 if scheme == "light" else 1
            brand_hues: list[tuple[float, str]] = []
            for code in agent_tones.TONE_CODES:
                anchor = agent_tones.DEFAULT_TONE_ANCHORS[code][idx]
                ramp = agent_tones.derive_oklab_ramp(anchor, scheme)
                with self.subTest(scheme=scheme, code=code, anchor=anchor):
                    self.assertIsInstance(ramp, tuple)
                    self.assertEqual(len(ramp), 13)
                    self.assertEqual(len(set(ramp)), 13, f"duplicate ramp stops for {scheme}/{code}: {ramp}")
                    for stop in ramp:
                        self.assertRegex(stop, hex_re)
                    self.assertEqual(ramp[-1], anchor)

                    contrasts = [agent_tones.contrast_ratio(stop, bg_hex) for stop in ramp]
                    for i in range(12):
                        self.assertLess(
                            contrasts[i],
                            contrasts[i + 1],
                            f"non-monotonic contrast at step {i}->{i + 1} for {scheme}/{code}: {contrasts}",
                        )
                    self.assertGreaterEqual(contrasts[-1], min_peak_contrast)

                    hue = agent_tones.oklab_hue_degrees(anchor)
                    brand_hues.append((hue, code))
                    for red_hex, red_hue in zip(self.RED_ALERT_COLORS, red_hues):
                        dist = agent_tones.hue_angular_distance(hue, red_hue)
                        self.assertGreaterEqual(
                            dist,
                            24.0,
                            f"{scheme}/{code} ({anchor}) too close to red {red_hex}: {dist:.2f}°",
                        )

            brand_hues.sort()
            for i in range(len(brand_hues)):
                h1, c1 = brand_hues[i]
                h2, c2 = brand_hues[(i + 1) % len(brand_hues)]
                gap = agent_tones.hue_angular_distance(h1, h2)
                self.assertGreaterEqual(
                    gap,
                    24.0,
                    f"{scheme} neighbor gap {c1}<->{c2} too small: {gap:.2f}°",
                )

    def test_derive_oklab_ramp_validation_and_gamut_clipping(self) -> None:
        # Accepts optional leading '#' and lowercase
        self.assertEqual(
            agent_tones.derive_oklab_ramp("#9e561b", "LIGHT"),
            agent_tones.derive_oklab_ramp("9E561B", "light"),
        )
        # Extreme custom anchors keep exact peak, 13 unique stops, and strictly monotonic contrast
        for anchor, scheme in (
            ("000000", "light"),
            ("0000FF", "dark"),
            ("00FF00", "dark"),
            ("FFFFFF", "dark"),
        ):
            bg_hex = agent_tones.THEME_BACKGROUNDS[scheme]
            ramp = agent_tones.derive_oklab_ramp(anchor, scheme)
            with self.subTest(anchor=anchor, scheme=scheme):
                self.assertEqual(len(ramp), 13)
                self.assertEqual(len(set(ramp)), 13, f"duplicate stops for {anchor}/{scheme}: {ramp}")
                self.assertEqual(ramp[-1], anchor)
                for stop in ramp:
                    self.assertRegex(stop, r"^[0-9A-F]{6}$")
                contrasts = [agent_tones.contrast_ratio(stop, bg_hex) for stop in ramp]
                for i in range(12):
                    self.assertLess(
                        contrasts[i],
                        contrasts[i + 1],
                        f"non-monotonic contrast at {i}->{i + 1} for {anchor}/{scheme}: {contrasts}",
                    )

        # Degenerate anchors equal or nearly equal to background degrade gracefully without error
        for anchor, scheme in (
            ("FAF4ED", "light"),
            ("FAF4EE", "light"),
            ("1F1F28", "dark"),
            ("20202A", "dark"),
        ):
            bg_hex = agent_tones.THEME_BACKGROUNDS[scheme]
            ramp = agent_tones.derive_oklab_ramp(anchor, scheme)
            self.assertEqual(len(ramp), 13)
            self.assertEqual(ramp[-1], anchor)
            contrasts = [agent_tones.contrast_ratio(stop, bg_hex) for stop in ramp]
            for i in range(12):
                self.assertLessEqual(contrasts[i], contrasts[i + 1])

        # Invalid inputs raise ValueError
        with self.assertRaises(ValueError):
            agent_tones.derive_oklab_ramp("9E561B", "sepia")
        with self.assertRaises(ValueError):
            agent_tones.derive_oklab_ramp("ZZZZZZ", "light")

    def test_parse_tone_anchors_spec_overrides_and_fallbacks(self) -> None:
        self.assertEqual(agent_tones.parse_tone_anchors_spec(""), agent_tones.DEFAULT_TONE_ANCHORS)
        self.assertEqual(agent_tones.parse_tone_anchors_spec("   "), agent_tones.DEFAULT_TONE_ANCHORS)

        parsed = agent_tones.parse_tone_anchors_spec(
            "c:#112233/#aabbcc, q:445566/778899, , badcode:111111/222222, n:111111/222222, "
            "x:nothex/123456, g:12345/6789012, k:ABCDEF, m:223344/badhex"
        )
        self.assertEqual(parsed["c"], ("112233", "AABBCC"))
        self.assertEqual(parsed["q"], ("445566", "778899"))
        # Partial invalid side falls back only that side to default
        self.assertEqual(parsed["x"], (agent_tones.DEFAULT_TONE_ANCHORS["x"][0], "123456"))
        self.assertEqual(parsed["m"], ("223344", agent_tones.DEFAULT_TONE_ANCHORS["m"][1]))
        # Fully invalid entries fall back completely to defaults
        self.assertEqual(parsed["g"], agent_tones.DEFAULT_TONE_ANCHORS["g"])
        self.assertEqual(parsed["k"], agent_tones.DEFAULT_TONE_ANCHORS["k"])
        self.assertEqual(parsed["a"], agent_tones.DEFAULT_TONE_ANCHORS["a"])
        self.assertEqual(parsed["d"], agent_tones.DEFAULT_TONE_ANCHORS["d"])
        self.assertNotIn("n", parsed)
        self.assertNotIn("badcode", parsed)

        # Comma-containing malformed value on one side preserves the valid opposite side
        comma_spec = agent_tones.parse_tone_anchors_spec(
            "q:rgb(10,20,30)/112233, m:223344/rgb(1,2,3), c:invalid/AABBCC, a:DDEEFF/invalid"
        )
        self.assertEqual(comma_spec["q"], (agent_tones.DEFAULT_TONE_ANCHORS["q"][0], "112233"))
        self.assertEqual(comma_spec["m"], ("223344", agent_tones.DEFAULT_TONE_ANCHORS["m"][1]))
        self.assertEqual(comma_spec["c"], (agent_tones.DEFAULT_TONE_ANCHORS["c"][0], "AABBCC"))
        self.assertEqual(comma_spec["a"], ("DDEEFF", agent_tones.DEFAULT_TONE_ANCHORS["a"][1]))

        # Brand names also accepted
        by_name = agent_tones.parse_tone_anchors_spec("claude:102030/405060")
        self.assertEqual(by_name["c"], ("102030", "405060"))


if __name__ == "__main__":
    unittest.main()

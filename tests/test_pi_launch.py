"""Unit and end-to-end PTY tests for Pi catalog, inline thinking picker, session recovery, and env hygiene."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import pi_launch
import tui_picker


LAUNCHER = ROOT / "bin/aipane-pi-launch"
SID = "11111111-2222-4333-8444-555555555555"

SAMPLE_MODELS = {
    "providers": {
        "aiproxy": {
            "name": "Local AIProxy",
            "baseUrl": "http://127.0.0.1:8317/v1",
            "api": "openai-completions",
            "models": [
                {
                    "id": "gpt-6.2-astra",
                    "name": "GPT-6.2 Astra",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 272000,
                    "maxTokens": 128000,
                    "thinkingLevelMap": {
                        "off": None,
                        "minimal": "low",
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                        "xhigh": "xhigh",
                        "max": "max",
                    },
                },
                {
                    "id": "deepseek-flash",
                    "name": "DeepSeek V4.1 Flash",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 1000000,
                    "maxTokens": 384000,
                    "thinkingLevelMap": {
                        "off": None,
                        "minimal": None,
                        "low": "low",
                        "medium": None,
                        "high": "high",
                        "xhigh": None,
                        "max": "max",
                    },
                },
                {
                    "id": "kimi-k3",
                    "name": "Kimi K3",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 1000000,
                    "maxTokens": 262144,
                    "thinkingLevelMap": {
                        "off": "none",
                        "minimal": None,
                        "low": "low",
                        "medium": None,
                        "high": "high",
                        "xhigh": None,
                        "max": "max",
                    },
                },
                {
                    "id": "grok-4.7",
                    "name": "Grok 4.7",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 500000,
                    "maxTokens": 500000,
                    "thinkingLevelMap": {
                        "off": None,
                        "minimal": None,
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                        "xhigh": "xhigh",
                        "max": None,
                    },
                },
                {
                    "id": "gcp/gemini-4-argon",
                    "name": "Gemini 4 Argon",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 1048576,
                    "maxTokens": 1048576,
                    "thinkingLevelMap": {
                        "off": None,
                        "minimal": None,
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                        "xhigh": None,
                        "max": None,
                    },
                },
                {
                    "id": "plain-fast",
                    "name": "Plain Fast",
                    "reasoning": False,
                    "input": ["text"],
                    "contextWindow": 128000,
                    "maxTokens": 16384,
                },
                {
                    "id": "antigravity-leaked",
                    "name": "Forbidden Antigravity Model",
                    "reasoning": True,
                    "input": ["text"],
                    "contextWindow": 1000000,
                    "maxTokens": 65536,
                },
            ],
        },
        "antigravity": {
            "name": "Forbidden Provider",
            "models": [
                {
                    "id": "gemini-4-neon",
                    "name": "Leaked Neon",
                    "reasoning": True,
                    "contextWindow": 1000000,
                    "maxTokens": 65536,
                }
            ],
        },
    }
}

SAMPLE_SETTINGS = {
    "defaultProvider": "aiproxy",
    "defaultModel": "gpt-6.2-astra",
    "defaultThinkingLevel": "high",
    "enabledModels": [
        "aiproxy/gpt-6.2-astra",
        "aiproxy/deepseek-flash",
        "aiproxy/kimi-k3",
        "aiproxy/grok-4.7",
        "aiproxy/gcp/gemini-4-argon",
        "aiproxy/plain-fast",
        "aiproxy/antigravity-leaked",
    ],
    "modelThinkingLevels": {
        "aiproxy/gpt-6.2-astra": "max",
        "aiproxy/deepseek-flash": "high",
        "aiproxy/kimi-k3": "max",
        "aiproxy/grok-4.7": "xhigh",
        "aiproxy/gcp/gemini-4-argon": "medium",
    },
}

SAMPLE_BILLING = {
    "models": {
        "gpt-6.2-astra": {"billing_source": "OpenAI Codex 订阅"},
        "deepseek-flash": {"billing_source": "DeepSeek API"},
        "kimi-k3": {"billing_source": "Kimi Code 额度"},
        "grok-4.7": {"billing_source": "Grok Build 额度"},
        "gcp/gemini-4-argon": {"billing_source": "Google Cloud"},
    }
}

FAKE_PI = """#!/usr/bin/env python3
import json, os, sys

print("NATIVE=" + json.dumps({
    "args": sys.argv[1:],
    "auto_resume": os.environ.get("AIPANE_AUTO_RESUME"),
    "anthropic_key": os.environ.get("ANTHROPIC_API_KEY"),
    "anthropic_token": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    "anthropic_url": os.environ.get("ANTHROPIC_BASE_URL"),
    "gateway_disc": os.environ.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"),
    "custom_env": os.environ.get("KEEP_ME"),
}, ensure_ascii=False), flush=True)
"""


ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[a-zA-Z]")


def _read_until(master: int, needle: bytes, *, timeout: float = 6.0) -> bytes:
    buf = b""
    tail = b""
    deadline = time.monotonic() + timeout
    while needle not in ANSI_RE.sub(b"", buf):
        if time.monotonic() >= deadline:
            raise AssertionError(f"did not observe {needle!r}; tail={buf[-800:]!r}")
        if select.select([master], [], [], 0.05)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            pending = tail + chunk
            for _ in range(pending.count(b"\x1b[6n")):
                os.write(master, b"\x1b[1;1R")
            tail = pending[-8:]
            buf += chunk
    return buf


class PiCatalogUnitTests(unittest.TestCase):
    def test_catalog_orders_by_enabled_models_filters_antigravity_and_enriches_billing(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            agent = tmp / "agent"
            agent.mkdir()
            (agent / "models.json").write_text(json.dumps(SAMPLE_MODELS), encoding="utf-8")
            (agent / "settings.json").write_text(json.dumps(SAMPLE_SETTINGS), encoding="utf-8")
            billing = tmp / "model-routing.json"
            billing.write_text(json.dumps(SAMPLE_BILLING), encoding="utf-8")

            cat = pi_launch.load_pi_catalog(
                agent,
                environment={"AIPANE_PI_BILLING_METADATA": str(billing)},
            )
            keys = [m.key for m in cat.models]
            self.assertEqual(
                keys,
                [
                    "aiproxy/gpt-6.2-astra",
                    "aiproxy/deepseek-flash",
                    "aiproxy/kimi-k3",
                    "aiproxy/grok-4.7",
                    "aiproxy/gcp/gemini-4-argon",
                    "aiproxy/plain-fast",
                ],
            )
            by_key = cat.by_key()
            self.assertEqual(by_key["aiproxy/gpt-6.2-astra"].thinking_levels, ("low", "medium", "high", "xhigh", "max"))
            self.assertEqual(by_key["aiproxy/gpt-6.2-astra"].default_thinking, "max")
            self.assertEqual(by_key["aiproxy/gpt-6.2-astra"].billing_source, "OpenAI Codex 订阅")
            self.assertEqual(by_key["aiproxy/deepseek-flash"].thinking_levels, ("low", "high", "max"))
            self.assertEqual(by_key["aiproxy/kimi-k3"].thinking_levels, ("off", "low", "high", "max"))
            self.assertEqual(by_key["aiproxy/grok-4.7"].thinking_levels, ("low", "medium", "high", "xhigh"))
            self.assertEqual(by_key["aiproxy/grok-4.7"].default_thinking, "xhigh")
            self.assertEqual(by_key["aiproxy/plain-fast"].thinking_levels, ())
            self.assertEqual(by_key["aiproxy/plain-fast"].default_thinking, "")
            self.assertEqual(by_key["aiproxy/plain-fast"].billing_source, "Local AIProxy")

            # Portable fallback when billing metadata does not exist.
            cat_nobill = pi_launch.load_pi_catalog(
                agent,
                environment={"AIPANE_PI_BILLING_METADATA": str(tmp / "missing.json")},
            )
            self.assertEqual(cat_nobill.by_key()["aiproxy/deepseek-flash"].billing_source, "Local AIProxy")

    def test_clamp_thinking_falls_back_to_nearest_supported_level(self):
        self.assertEqual(pi_launch.clamp_thinking_level(("low", "medium", "high", "xhigh"), "max"), "xhigh")
        self.assertEqual(pi_launch.clamp_thinking_level(("high", "max"), "low"), "high")
        self.assertEqual(pi_launch.clamp_thinking_level(("off", "low", "high", "max"), "none"), "off")
        self.assertEqual(pi_launch.clamp_thinking_level((), "max"), "")

    def test_grouped_and_flat_offer_only_distinct_declared_efforts(self):
        definitions = [
            {"id": "grouped", "thinkingLevelMap": {"off": "none", "minimal": "high", "low": "low", "high": "high"}},
            {"id": "implicit", "thinkingLevelMap": {"minimal": "low"}},
            {"id": "distinct", "thinkingLevelMap": {"minimal": "light", "low": "low", "high": "light"}},
            {"id": "native"},
            {"id": "blocked", "thinkingLevelMap": {"off": None, "low": None}},
            {"id": "switch", "compat": {"thinkingFormat": "deepseek"}, "thinkingLevelMap": {"high": "high"}},
            {"id": "same", "thinkingLevelMap": {"off": "low", "low": "low"}},
            {"id": "disabled", "thinkingLevelMap": {"off": "none", "minimal": "none"}},
            {"id": "toggle", "compat": {"thinkingFormat": "deepseek"}, "thinkingLevelMap": {"off": "low", "low": "low"}},
        ]
        with tempfile.TemporaryDirectory() as raw:
            agent = Path(raw)
            provider = {"api": "openai-completions", "models": [{"reasoning": True, **d} for d in definitions]}
            (agent / "models.json").write_text(json.dumps({"providers": {"demo": provider}}))
            (agent / "settings.json").write_text(json.dumps({
                "defaultThinkingLevel": "minimal", "modelThinkingLevels": {"demo/switch": "high"},
            }))
            catalog = pi_launch.load_pi_catalog(agent, environment={"AIPANE_PI_BILLING_METADATA": ""})
        options = dict(default_key="demo/grouped", thinking_by_model={}, columns=158, color=False)
        grouped = pi_launch.build_picker_page(catalog, view="model", **options)
        flat = pi_launch.build_picker_page(catalog, view="flat", **options)
        rows = {r.key.removeprefix("model:"): r for r in grouped.rows}
        self.assertIn("off · low · [HIGH]", rows["demo/grouped"].wide_summary)
        self.assertIn("固定 (low)", rows["demo/implicit"].wide_summary)
        self.assertIn("[MIN] · low", rows["demo/distinct"].wide_summary)
        self.assertIn("off · [HIGH]", rows["demo/switch"].wide_summary)
        for key in ("demo/native", "demo/blocked"):
            self.assertIn("原生默认", rows[key].wide_summary)
            self.assertIn("原生默认", next(r.details for r in flat.rows if r.key == f"variant:{key}:"))
        self.assertEqual(
            [r.key.removeprefix("variant:demo/") for r in flat.rows],
            ["grouped:off", "grouped:low", "grouped:high", "implicit:low", "distinct:minimal",
             "distinct:low", "native:", "blocked:", "switch:off", "switch:high", "same:low",
             "disabled:off", "toggle:off", "toggle:low"],
        )
        self.assertEqual(flat.rows[flat.default_index - 1].key, "variant:demo/grouped:high")

    def test_parse_args_handles_subcommands_short_m_and_initial_prompt(self):
        p_sub = pi_launch.parse_args(["auth", "check"])
        self.assertTrue(p_sub.passthrough)
        self.assertEqual(p_sub.subcommand, "auth")

        p_prompt = pi_launch.parse_args(["refactor", "main.py"])
        self.assertFalse(p_prompt.passthrough)
        self.assertEqual(p_prompt.remaining, ["refactor", "main.py"])

        p_short = pi_launch.parse_args(["-m", "deepseek-flash", "--thinking=max", "--session-id", SID])
        self.assertEqual(p_short.model, "deepseek-flash")
        self.assertEqual(p_short.thinking, "max")
        self.assertEqual(p_short.session_id, SID)
        self.assertEqual(p_short.remaining, ["--session-id", SID])

        p_resume = pi_launch.parse_args(["-r"])
        self.assertTrue(p_resume.resume_picker)

        p_rpc = pi_launch.parse_args(["--mode", "rpc", "--no-session"])
        self.assertTrue(p_rpc.non_interactive_flag)

        p_list = pi_launch.parse_args(["--list-models", "deepseek"])
        self.assertTrue(p_list.passthrough)

    def test_layout_responsive_widths_openrouter_trim_and_seven_level_bar(self):
        models = {
            "providers": {
                "aiproxy": {
                    "name": "CLIProxyAPI (local)",
                    "models": [
                        {
                            "id": "openrouter/claude-opus-5.5",
                            "name": "Claude Opus 5.5 · OpenRouter",
                            "reasoning": True,
                            "input": ["text", "image"],
                            "contextWindow": 1000000,
                            "maxTokens": 128000,
                            "thinkingLevelMap": {
                                "off": "none",
                                "minimal": None,
                                "low": "low",
                                "medium": "medium",
                                "high": "high",
                                "xhigh": None,
                                "max": "max",
                            },
                        },
                        {
                            "id": "seven-level",
                            "name": "Seven Level Ultra",
                            "reasoning": True,
                            "input": ["text", "image"],
                            "contextWindow": 500000,
                            "maxTokens": 128000,
                            "thinkingLevelMap": {
                                "off": "none",
                                "minimal": "min",
                                "low": "low",
                                "medium": "medium",
                                "high": "high",
                                "xhigh": "xhigh",
                                "max": "max",
                            },
                        },
                        {
                            "id": "minimax-m4",
                            "name": "MiniMax M4",
                            "reasoning": True,
                            "input": ["text", "image"],
                            "contextWindow": 1000000,
                            "maxTokens": 262144,
                            "thinkingLevelMap": {
                                "off": None,
                                "minimal": None,
                                "low": "low",
                                "medium": "medium",
                                "high": "high",
                                "xhigh": "xhigh",
                                "max": "max",
                            },
                        },
                    ],
                }
            }
        }
        settings = {
            "defaultProvider": "aiproxy",
            "defaultModel": "minimax-m4",
            "defaultThinkingLevel": "max",
        }
        billing = {
            "models": {
                "openrouter/claude-opus-5.5": {"billing_source": "OpenRouter API"},
                "seven-level": {"billing_source": "OpenAI Codex 订阅"},
                "minimax-m4": {"billing_source": "MiniMax M Plan（中国区）"},
            }
        }
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            agent = tmp / "agent"
            agent.mkdir()
            (agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
            (agent / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            billing_path = tmp / "billing.json"
            billing_path.write_text(json.dumps(billing), encoding="utf-8")
            cat = pi_launch.load_pi_catalog(
                agent,
                environment={"AIPANE_PI_BILLING_METADATA": str(billing_path)},
            )
            thinking = {m.key: "max" for m in cat.models}
            for cols in (78, 80, 90, 100, 110):
                for view in ("model", "flat"):
                    page = pi_launch.build_picker_page(
                        cat,
                        view=view,
                        thinking_by_model=thinking,
                        default_key="aiproxy/minimax-m4",
                        thinking_lock="bogus",
                        columns=cols,
                        color=True,
                    )
                    budget = cols - 8
                    self.assertLessEqual(tui_picker.cell_width(page.header_wide), budget)
                    self.assertLessEqual(tui_picker.cell_width(page.header_narrow), 36)
                    self.assertIn("标记", page.header_wide)
                    self.assertNotIn("bogus", page.subtitle)
                    self.assertLessEqual(tui_picker.cell_width(page.ghost), 27)
                    for row in page.rows:
                        self.assertLessEqual(tui_picker.cell_width(row.wide_summary), budget)
                        self.assertLessEqual(tui_picker.cell_width(row.narrow_summary), 36)
                        for line in row.details.splitlines():
                            self.assertLessEqual(tui_picker.cell_width(line), 72)
                    if view == "model":
                        self.assertIn("思考档位 (←/→)", page.header_wide)
                        opus_row = next(r for r in page.rows if r.key.endswith("claude-opus-5.5"))
                        opus_plain = tui_picker.strip_ansi(opus_row.wide_summary)
                        self.assertIn("Claude Opus 5.5", opus_plain)
                        self.assertNotIn("· OpenR", opus_plain)
                        # 7-level bar never clips mid-bracket (complete [MAX] pill always intact).
                        seven_row = next(r for r in page.rows if r.key.endswith("seven-level"))
                        self.assertIn("[MAX]", tui_picker.strip_ansi(seven_row.wide_summary))
                        self.assertIn("OpenAI Codex 订阅", seven_row.wide_summary)
                        if cols >= 80:
                            self.assertIn("MiniMax M Plan（中国区）", page.rows[-1].wide_summary)

            for wide_footer in (
                pi_launch.FOOTER_MODEL_EMPTY_WIDE,
                pi_launch.FOOTER_MODEL_ACTIVE_WIDE,
                pi_launch.FOOTER_FLAT_EMPTY_WIDE,
                pi_launch.FOOTER_FLAT_ACTIVE_WIDE,
            ):
                self.assertLessEqual(tui_picker.cell_width(wide_footer), 70)
            for narrow_footer in (
                pi_launch.FOOTER_MODEL_EMPTY_NARROW,
                pi_launch.FOOTER_MODEL_ACTIVE_NARROW,
                pi_launch.FOOTER_FLAT_EMPTY_NARROW,
                pi_launch.FOOTER_FLAT_ACTIVE_NARROW,
            ):
                self.assertLessEqual(tui_picker.cell_width(narrow_footer), 36)

            # Without billing metadata, OpenRouter suffix is preserved in row display name.
            cat_nobill = pi_launch.load_pi_catalog(
                agent,
                environment={"AIPANE_PI_BILLING_METADATA": str(tmp / "missing.json")},
            )
            opus = cat_nobill.by_key()["aiproxy/openrouter/claude-opus-5.5"]
            self.assertEqual(pi_launch._row_display_name(opus), "Claude Opus 5.5 · OpenRouter")

    def test_full_model_variant_and_billing_labels_use_available_cells(self):
        name = "Claude 企业研究工作区 Extended Preview"
        source = "OpenRouter 企业订阅额度（亚太工作区）"
        entry = pi_launch.PiModel("demo", "preview", name, 1_000_000, 1000, True, ("text",),
                                  pi_launch.THINKING_ORDER, "max", source, "Demo")
        catalog = pi_launch.PiCatalog((entry,), {})
        for cols in (44, 76, 78, 158):
            for view in ("model", "flat"):
                with self.subTest(columns=cols, view=view):
                    page = pi_launch.build_picker_page(catalog, view=view, default_key=entry.key,
                                                       thinking_by_model={entry.key: "max"}, columns=cols)
                    row = page.rows[page.default_index - 1]
                    summary = tui_picker.strip_ansi(row.narrow_summary if cols < 78 else row.wide_summary)
                    self.assertLessEqual(tui_picker.cell_width(summary), cols - 8)
                    self.assertIn("默认", summary)
                    self.assertIn("(max)" if view == "flat" else "[MAX]", summary)
                    if cols in (76, 158):
                        self.assertIn(name, summary)
                    if cols == 158:
                        self.assertIn(source, summary)
                        if view == "model":
                            self.assertIn("off · min · low · med · high · xh · [MAX]", summary)
                    elif cols < 78:
                        self.assertNotIn("OpenRouter", summary)

    def test_should_auto_flat_distinguishes_model_names_from_thinking_tokens(self):
        models = json.loads(json.dumps(SAMPLE_MODELS))
        models["providers"]["aiproxy"]["models"].extend([
            {
                "id": "openrouter/claude-opus-5.5",
                "name": "Claude Opus 5.5 · OpenRouter",
                "reasoning": True,
                "thinkingLevelMap": {"off": "none", "minimal": None, "low": "low", "medium": "medium", "high": "high", "xhigh": None, "max": "max"},
            },
            {
                "id": "gpt-6.2-sol",
                "name": "GPT-6.2 Sol",
                "reasoning": True,
                "thinkingLevelMap": {"off": None, "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
            },
            {
                "id": "qwen3.8-max",
                "name": "Qwen 3.8 Max",
                "reasoning": True,
                "thinkingLevelMap": {"off": "none", "minimal": None, "low": "low", "medium": "medium", "high": None, "xhigh": "xhigh", "max": None},
            },
            {
                "id": "qwen3.8-flash",
                "name": "Qwen 3.8 Flash",
                "reasoning": True,
                "thinkingLevelMap": {"off": "none", "minimal": None, "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
            },
        ])
        with tempfile.TemporaryDirectory() as raw:
            agent = Path(raw)
            (agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
            (agent / "settings.json").write_text("{}", encoding="utf-8")
            cat = pi_launch.load_pi_catalog(agent, environment={"AIPANE_PI_BILLING_METADATA": ""})
            for stay_model in ("claude opus", "gpt sol", "deepseek flash", "qwen max", "qwen 3.8 max", "plain high", "max"):
                with self.subTest(stay_model=stay_model):
                    self.assertFalse(pi_launch.should_auto_flat(cat, stay_model))
            for go_flat in ("deepseek max", "opus high", "kimi off", "argon low", "grok xh", "qwen max xh"):
                with self.subTest(go_flat=go_flat):
                    self.assertTrue(pi_launch.should_auto_flat(cat, go_flat))

    def test_locate_session_file_fast_path_avoids_reading_unrelated_headers(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            agent = tmp / "agent"
            cwd = tmp / "proj"
            cwd.mkdir(parents=True)
            other_dir = agent / "sessions" / "--other-project--"
            other_dir.mkdir(parents=True)
            for idx in range(20):
                (other_dir / f"2026-12-07T00-00-{idx:02d}-000Z_aaaaaaaa-0000-4000-8000-{idx:012d}.jsonl").write_text(
                    json.dumps({"type": "session", "id": f"aaaaaaaa-0000-4000-8000-{idx:012d}", "cwd": "/other", "timestamp": "2026-12-07T00:00:00Z"}) + "\n",
                    encoding="utf-8",
                )
            encoded = agent / "sessions" / pi_launch._encoded_cwd_dir(cwd)
            encoded.mkdir(parents=True)
            target = encoded / f"2026-12-07T01-00-00-000Z_{SID}.jsonl"
            target.write_text(
                json.dumps({"type": "session", "id": SID, "cwd": str(cwd), "timestamp": "2026-12-07T01:00:00Z"}) + "\n",
                encoding="utf-8",
            )

            real_reader = pi_launch._read_session_header
            with mock.patch.object(pi_launch, "_read_session_header", wraps=real_reader) as spy:
                # Fresh unknown UUID only scans encoded_dir (1 file), never opens 20 unrelated project files!
                fresh_uuid = "99999999-9999-4999-8999-999999999999"
                miss = pi_launch._locate_session_file(
                    cwd=cwd, agent_dir=agent, settings={}, session_ref=None,
                    session_id=fresh_uuid, fork_ref=None, continue_session=False,
                    cli_session_dir=None, environment={},
                )
                self.assertIsNone(miss)
                self.assertLessEqual(spy.call_count, 1)

            with mock.patch.object(pi_launch, "_read_session_header", wraps=real_reader) as spy2:
                hit = pi_launch._locate_session_file(
                    cwd=cwd, agent_dir=agent, settings={}, session_ref=None,
                    session_id=SID, fork_ref=None, continue_session=False,
                    cli_session_dir=None, environment={},
                )
                self.assertEqual(hit, target)
                self.assertEqual(spy2.call_count, 1)

    def test_filter_catalog_by_provider_and_refresh_hardening(self):
        models = json.loads(json.dumps(SAMPLE_MODELS))
        models["providers"]["direct"] = {
            "name": "Direct API",
            "models": [{"id": "direct-one", "name": "Direct One", "reasoning": False, "contextWindow": 128000, "maxTokens": 16384}],
        }
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            agent = tmp / "agent"
            agent.mkdir()
            (agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
            (agent / "settings.json").write_text(json.dumps({"defaultThinkingLevel": "high"}), encoding="utf-8")
            cat = pi_launch.load_pi_catalog(agent, environment={"AIPANE_PI_BILLING_METADATA": ""})
            filtered = pi_launch.filter_catalog_by_provider(cat, "direct")
            self.assertEqual([m.key for m in filtered.models], ["direct/direct-one"])
            with self.assertRaises(ValueError) as ctx:
                pi_launch.filter_catalog_by_provider(cat, "unknown")
            self.assertIn("direct", str(ctx.exception))

            # Harden refresh(): broken JSON in subprocess mode (self._catalog=None) must not crash.
            state_file = tmp / "ui-state.json"
            records_file = tmp / "r.dat"
            records_file.write_text("cached-records\0", encoding="utf-8")
            ui_state = {
                "view": "model",
                "thinking": {"aiproxy/deepseek-flash": "high"},
                "settings_defaults": {"aiproxy/deepseek-flash": "high"},
                "stepped_keys": [],
                "default_key": "aiproxy/deepseek-flash",
                "agent_dir": str(agent),
                "thinking_lock": None,
                "provider_filter": None,
                "columns": 100,
                "color": False,
                "auto_flat_flag": str(tmp / "auto.flag"),
                "manual_flat_flag": str(tmp / "manual.flag"),
                "family_label_file": str(tmp / "fam.txt"),
                "flat_label_file": str(tmp / "flat.txt"),
                "records_file": str(records_file),
            }
            (agent / "models.json").write_text("{broken json", encoding="utf-8")
            session = pi_launch._PiPickerSession(state_file=state_file, ui_state=ui_state, env={"AIPANE_PI_BILLING_METADATA": ""}, catalog=None)
            self.assertEqual(session.refresh(), "cached-records\0")

            # Restore valid models.json and update settings.json modelThinkingLevels: refresh syncs unstepped defaults.
            (agent / "models.json").write_text(json.dumps(SAMPLE_MODELS), encoding="utf-8")
            updated_settings = json.loads(json.dumps(SAMPLE_SETTINGS))
            updated_settings["modelThinkingLevels"]["aiproxy/deepseek-flash"] = "max"
            (agent / "settings.json").write_text(json.dumps(updated_settings), encoding="utf-8")
            refreshed = session.refresh()
            self.assertIn("[MAX]", refreshed)
            self.assertEqual(session.ui_state["thinking"]["aiproxy/deepseek-flash"], "max")


class PiLauncherEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.state = self.home / "state"
        self.agent = self.home / ".pi/agent"
        self.agent.mkdir(parents=True)
        (self.agent / "models.json").write_text(json.dumps(SAMPLE_MODELS), encoding="utf-8")
        (self.agent / "settings.json").write_text(json.dumps(SAMPLE_SETTINGS), encoding="utf-8")
        self.claude_dir = self.home / ".claude"
        self.claude_dir.mkdir(parents=True)
        (self.claude_dir / "model-routing.json").write_text(json.dumps(SAMPLE_BILLING), encoding="utf-8")
        self.fake_pi = self.home / "bin/pi"
        self.fake_pi.parent.mkdir(parents=True)
        self.fake_pi.write_text(FAKE_PI, encoding="utf-8")
        self.fake_pi.chmod(0o755)

    def env(self, **extra) -> dict[str, str]:
        base = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "LANG": "en_US.UTF-8",
            "TERM": "xterm-256color",
            "AIPANE_STATE_DIR": str(self.state),
            "PI_CODING_AGENT_DIR": str(self.agent),
            "AIPANE_PI_BIN": str(self.fake_pi),
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "KEEP_ME": "preserved",
        }
        base.update(extra)
        return base

    def run_direct(self, args: list[str], *, cwd: Path | None = None, **extra_env):
        result = subprocess.run(
            [sys.executable, str(LAUNCHER), *args],
            cwd=cwd or self.home,
            env=self.env(**extra_env),
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("NATIVE=", result.stdout)
        return json.loads(result.stdout.split("NATIVE=", 1)[1].splitlines()[0])

    def spawn_pty(self, args: list[str], *, columns=110, lines=28, cwd: Path | None = None, **extra_env):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
        proc = subprocess.Popen(
            [sys.executable, str(LAUNCHER), *args],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd or self.home,
            env=self.env(**extra_env),
            start_new_session=True,
        )

        def cleanup():
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                proc.wait(timeout=3)
            os.close(master)
            os.close(slave)

        self.addCleanup(cleanup)
        return proc, master

    def _finish_pty(self, proc: subprocess.Popen, master: int) -> tuple[int, str]:
        raw = b""
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                raw += chunk
            elif proc.poll() is not None:
                break
        rc = proc.wait(timeout=3)
        return rc, raw.decode("utf-8", errors="replace")

    def _extract_native(self, text: str) -> dict:
        idx = text.rfind("NATIVE=")
        self.assertNotEqual(idx, -1, f"missing NATIVE= in output:\n{text[-800:]}")
        line = text[idx + len("NATIVE="):].splitlines()[0].strip()
        return json.loads(line)

    def test_passthrough_bypasses_env_strip_and_antigravity_rejection(self):
        # Subcommand passthrough strips ANTHROPIC_* vars.
        res = self.run_direct(
            ["auth", "check"],
            ANTHROPIC_API_KEY="secret-k",
            ANTHROPIC_AUTH_TOKEN="secret-t",
            ANTHROPIC_BASE_URL="http://127.0.0.1:8317",
            CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY="1",
        )
        self.assertEqual(res["args"], ["auth", "check"])
        self.assertIsNone(res["anthropic_key"])
        self.assertIsNone(res["anthropic_token"])
        self.assertIsNone(res["anthropic_url"])
        self.assertIsNone(res["gateway_disc"])
        self.assertEqual(res["custom_env"], "preserved")

        # AIPANE_PI_KEEP_ANTHROPIC_ENV=1 preserves Anthropic env when opted in.
        kept = self.run_direct(
            ["--version"],
            ANTHROPIC_API_KEY="kept-key",
            AIPANE_PI_KEEP_ANTHROPIC_ENV="1",
        )
        self.assertEqual(kept["anthropic_key"], "kept-key")

        # Short -m normalizes to space-separated --model.
        explicit = self.run_direct(["-m", "aiproxy/deepseek-flash", "--thinking=high"])
        self.assertEqual(explicit["args"], ["--model", "aiproxy/deepseek-flash", "--thinking", "high"])

        # AIPANE_AUTO_RESUME=1 skips picker and strips marker before execve.
        auto = self.run_direct(["--session-id", SID], AIPANE_AUTO_RESUME="1")
        self.assertEqual(auto["args"], ["--session-id", SID])
        self.assertIsNone(auto["auto_resume"])

        # -r / --resume skips picker even in a real PTY.
        proc, master = self.spawn_pty(["--resume"])
        rc, out = self._finish_pty(proc, master)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self._extract_native(out)["args"], ["--resume"])

        # Antigravity model/provider is hard-rejected.
        for bad_args in (["--model", "antigravity/claude"], ["-m", "gemini-antigravity"], ["--provider", "antigravity", "--model", "foo"]):
            with self.subTest(bad_args=bad_args):
                bad = subprocess.run(
                    [sys.executable, str(LAUNCHER), *bad_args],
                    cwd=self.home,
                    env=self.env(),
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(bad.returncode, 1)
                self.assertIn("Antigravity", bad.stderr)

    def test_pty_step_thinking_launch_memory_and_socket_fallback(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        for disable_socket in (False, True):
            with self.subTest(disable_socket=disable_socket):
                state_path = self.state / "pi/picker-state.json"
                if state_path.exists():
                    state_path.unlink()
                extra = {"AIPANE_PICKER_NO_SOCKET": "1"} if disable_socket else {}
                # Bare ai p passes a fresh --session-id <uuid>; picker must still open.
                proc, master = self.spawn_pty(["--session-id", SID], **extra)
                _read_until(master, b"GPT-6.2 Astra")
                # Move down to DeepSeek V4.1 Flash (default high, levels low/high/max), step right -> max, Enter.
                os.write(master, b"\x0a")  # Ctrl+J down
                time.sleep(0.15)
                os.write(master, b"\x0c")  # Ctrl+L step right -> max
                _read_until(master, b"[MAX]")
                os.write(master, b"\r")
                rc, out = self._finish_pty(proc, master)
                self.assertEqual(rc, 0, out)
                native = self._extract_native(out)
                self.assertEqual(
                    native["args"],
                    ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "max", "--session-id", SID],
                )
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["last_model"], "aiproxy/deepseek-flash")
                self.assertEqual(saved["thinking_by_model"]["aiproxy/deepseek-flash"], "max")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_resize_keeps_flat_context_query_and_the_open_catalog(self):
        proc, master = self.spawn_pty([], columns=158, AIPANE_PICKER_NO_SOCKET="1")
        _read_until(master, "提供方".encode())
        os.write(master, b"\x14")
        _read_until(master, "全部档位".encode())
        os.write(master, b"272K")
        _read_until(master, b"5/20")

        # Only Ctrl+R should replace the catalog the picker opened.
        (self.agent / "models.json").write_text(json.dumps({
            "providers": {"later": {"models": [{"id": "replacement", "name": "New model"}]}}
        }), encoding="utf-8")
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 52, 0, 0))
        os.killpg(proc.pid, signal.SIGWINCH)
        _read_until(master, "Esc 清空 · Enter 启动".encode())
        os.write(master, b"\r")
        rc, out = self._finish_pty(proc, master)
        self.assertEqual(rc, 0, out)
        self.assertIn("gpt-6.2-astra", self._extract_native(out)["args"])

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_tiny_pane_text_reload_upgrades_to_wide_fzf_on_zoom(self):
        proc, master = self.spawn_pty([], columns=39, lines=15)
        initial = _read_until(master, "q 取消:".encode("utf-8"))
        self.assertNotIn("搜索 ›".encode("utf-8"), initial)

        # Add a new model to models.json and reload in plain-text mode via `r`.
        updated = json.loads(json.dumps(SAMPLE_MODELS))
        updated["providers"]["aiproxy"]["models"].append({
            "id": "nova-zoom",
            "name": "Nova Zoom Model",
            "reasoning": True,
            "input": ["text"],
            "contextWindow": 512000,
            "maxTokens": 64000,
            "thinkingLevelMap": {"low": "low", "high": "high"},
        })
        (self.agent / "models.json").write_text(json.dumps(updated), encoding="utf-8")
        updated_settings = json.loads((self.agent / "settings.json").read_text(encoding="utf-8"))
        updated_settings["enabledModels"].append("aiproxy/nova-zoom")
        (self.agent / "settings.json").write_text(json.dumps(updated_settings), encoding="utf-8")
        os.write(master, b"r\r")
        reloaded = _read_until(master, "q 取消:".encode("utf-8"))
        self.assertIn(b"Nova Zoom Model", reloaded)
        self.assertNotIn("搜索 ›".encode("utf-8"), reloaded)

        # Zoom to 158x31: seamlessly upgrades to wide fzf with the reloaded model available.
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 158, 0, 0))
        os.killpg(proc.pid, signal.SIGWINCH)
        zoomed = _read_until(master, "提供方".encode("utf-8"))
        self.assertIn("搜索 ›".encode("utf-8"), ANSI_RE.sub(b"", zoomed))
        os.write(master, b"nova-zoom")
        _read_until(master, b"aiproxy/nova-zoom")
        os.write(master, b"\r")
        rc, out = self._finish_pty(proc, master)
        self.assertEqual(rc, 0, out)
        self.assertIn("nova-zoom", self._extract_native(out)["args"])

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_tiny_pane_shortlist_survives_zoom_upgrade_and_subsequent_resize(self):
        for no_socket in ("0", "1"):
            with self.subTest(no_socket=no_socket):
                proc, master = self.spawn_pty([], columns=39, lines=15, AIPANE_PICKER_NO_SOCKET=no_socket)
                _read_until(master, "q 取消:".encode("utf-8"))
                os.write(master, b"high\r")
                shortlist = _read_until(master, "q 取消:".encode("utf-8"))
                self.assertIn("匹配档位".encode("utf-8"), shortlist)
                self.assertIn(b"GPT-6.2 Astra (high)", shortlist)

                # Zoom 39x15 -> 158x31: preserves shortlist with fzf return label, Esc footer, and first high variant.
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 158, 0, 0))
                os.killpg(proc.pid, signal.SIGWINCH)
                zoomed = _read_until(master, "Esc/Ctrl+T 返回".encode("utf-8"))
                if "搜索 ›".encode("utf-8") not in zoomed:
                    zoomed += _read_until(master, "搜索 ›".encode("utf-8"))
                self.assertIn("匹配档位".encode("utf-8"), ANSI_RE.sub(b"", zoomed))
                # Ctrl+R keeps the shortlist view consistent with its border label.
                os.write(master, b"\x12")
                _read_until(master, b"aiproxy/gpt-6.2-astra")
                # Subsequent resize keeps the shortlist (does not snap back to full model catalog).
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                os.killpg(proc.pid, signal.SIGWINCH)
                _read_until(master, b"aiproxy/gpt-6.2-astra")
                os.write(master, b"\r")
                rc, out = self._finish_pty(proc, master)
                self.assertEqual(rc, 0, out)
                self.assertEqual(
                    self._extract_native(out)["args"],
                    ["--provider", "aiproxy", "--model", "gpt-6.2-astra", "--thinking", "high"],
                )

        # Esc on empty query from upgraded shortlist collapses cleanly back to full model list.
        proc2, master2 = self.spawn_pty([], columns=39, lines=15)
        _read_until(master2, "q 取消:".encode("utf-8"))
        os.write(master2, b"high\r")
        _read_until(master2, "q 取消:".encode("utf-8"))
        fcntl.ioctl(master2, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 158, 0, 0))
        os.killpg(proc2.pid, signal.SIGWINCH)
        z2 = _read_until(master2, "Esc/Ctrl+T 返回".encode("utf-8"))
        if "搜索 ›".encode("utf-8") not in z2:
            _read_until(master2, "搜索 ›".encode("utf-8"))
        os.write(master2, b"\x1b")
        collapsed = _read_until(master2, "Pi · 选择模型 · 按模型".encode("utf-8"))
        if "←/→ 调档".encode("utf-8") not in collapsed:
            _read_until(master2, "←/→ 调档".encode("utf-8"))
        if "←/→ 调节".encode("utf-8") not in collapsed:
            _read_until(master2, "←/→ 调节".encode("utf-8"))
        os.write(master2, b"\r")
        rc2, out2 = self._finish_pty(proc2, master2)
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(
            self._extract_native(out2)["args"],
            ["--provider", "aiproxy", "--model", "gpt-6.2-astra", "--thinking", "high"],
        )

    def test_pty_auto_expand_thinking_query_esc_cancel_and_ctrl_r_reload(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        # 1. Auto-expand on "kimi off" -> flat view -> Esc clears query & collapses -> Esc cancels (rc=130).
        proc, master = self.spawn_pty([])
        _read_until(master, b"GPT-6.2 Astra")
        os.write(master, b"kimi off")
        _read_until(master, "全部档位".encode("utf-8"))
        os.write(master, b"\x1b")  # Esc clears query and collapses back
        _read_until(master, "按模型".encode("utf-8"))
        os.write(master, b"\x1b")  # Second Esc cancels
        rc, _ = self._finish_pty(proc, master)
        self.assertEqual(rc, 130)
        self.assertFalse((self.state / "pi/picker-state.json").exists())

        # 2. Direct multi-word pick ("argon low") launches provider/id with slash cleanly.
        proc2, master2 = self.spawn_pty([])
        _read_until(master2, b"GPT-6.2 Astra")
        os.write(master2, b"argon low")
        _read_until(master2, b"Gemini 4 Argon (low)")
        os.write(master2, b"\r")
        rc2, out2 = self._finish_pty(proc2, master2)
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(
            self._extract_native(out2)["args"],
            ["--provider", "aiproxy", "--model", "gcp/gemini-4-argon", "--thinking", "low"],
        )

        # 3. Non-reasoning model omits --thinking; Ctrl+R reloads newly added model in BOTH socket and no-socket modes.
        for disable_socket, model_id, display_name in (
            (False, "fresh-zero", "Fresh Zero"),
            (True, "brand-new-nosock", "Brand New NoSock"),
        ):
            with self.subTest(disable_socket=disable_socket, model_id=model_id):
                extra = {"AIPANE_PICKER_NO_SOCKET": "1"} if disable_socket else {}
                proc3, master3 = self.spawn_pty([], **extra)
                _read_until(master3, "←/→ 调档".encode("utf-8"))
                updated_models = json.loads((self.agent / "models.json").read_text(encoding="utf-8"))
                updated_models["providers"]["aiproxy"]["models"].append({
                    "id": model_id,
                    "name": display_name,
                    "reasoning": False,
                    "input": ["text"],
                    "contextWindow": 200000,
                    "maxTokens": 32768,
                })
                (self.agent / "models.json").write_text(json.dumps(updated_models), encoding="utf-8")
                updated_settings = json.loads((self.agent / "settings.json").read_text(encoding="utf-8"))
                updated_settings["enabledModels"].append(f"aiproxy/{model_id}")
                (self.agent / "settings.json").write_text(json.dumps(updated_settings), encoding="utf-8")
                expected_total = len(updated_settings["enabledModels"]) - 1  # minus forbidden antigravity
                os.write(master3, b"\x12")  # Ctrl+R reload
                _read_until(master3, display_name.encode("utf-8"))
                os.write(master3, display_name.split()[0].encode("utf-8"))
                _read_until(master3, f"1/{expected_total}".encode("utf-8"))
                os.write(master3, b"\r")
                rc3, out3 = self._finish_pty(proc3, master3)
                self.assertEqual(rc3, 0, out3)
                self.assertEqual(
                    self._extract_native(out3)["args"],
                    ["--provider", "aiproxy", "--model", model_id],
                )

    def _run_text_pty(self, args: list[str], send_line: bytes, **extra_env) -> dict:
        proc, master = self.spawn_pty(args, TERM="dumb", **extra_env)
        _read_until(master, "序号或名称".encode("utf-8"))
        os.write(master, send_line)
        rc, out = self._finish_pty(proc, master)
        self.assertEqual(rc, 0, out)
        return self._extract_native(out)

    def test_legacy_thinking_preferences_launch_equivalent_tokens_and_native_defaults(self):
        models = [
            {"id": "shared", "thinkingLevelMap": {"off": "none", "minimal": "high", "low": "low", "high": "high"}},
            {"id": "translated", "thinkingLevelMap": {"minimal": "max", "low": "low", "high": "high", "max": None}},
            {"id": "native"},
        ]
        (self.agent / "models.json").write_text(json.dumps({"providers": {"demo": {
            "api": "openai-completions", "models": [{"reasoning": True, **model} for model in models],
        }}}))
        settings = {
            "defaultProvider": "demo", "defaultModel": "shared", "defaultThinkingLevel": "high",
            "enabledModels": ["demo/shared", "demo/translated:max", "demo/native"],
        }
        (self.agent / "settings.json").write_text(json.dumps(settings))
        state_path = self.state / "pi/picker-state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            "version": 1, "last_model": "demo/shared", "thinking_by_model": {"demo/shared": "minimal"},
            "last_seen_settings_model": "demo/shared", "last_seen_settings_thinking": "high",
        }
        state_path.write_text(json.dumps(state))

        def launch_model(model="shared", args=(), line=b"\n"):
            result = self._run_text_pty(list(args), line, AIPANE_PI_DEFAULT_MODEL=f"demo/{model}")
            return result["args"]

        base = ["--provider", "demo", "--model"]
        self.assertEqual(launch_model(), [*base, "shared", "--thinking", "high"])
        self.assertEqual(launch_model("translated"), [*base, "translated", "--thinking", "minimal"])

        # A spelling-only config change must preserve a different remembered effort.
        state["last_seen_settings_thinking"] = "minimal"
        state["thinking_by_model"]["demo/shared"] = "low"
        state_path.write_text(json.dumps(state))
        self.assertEqual(launch_model(), [*base, "shared", "--thinking", "low"])
        self.assertEqual(launch_model(args=["--thinking", "minimal"]), [*base, "shared", "--thinking", "high"])
        self.assertEqual(json.loads(state_path.read_text())["thinking_by_model"]["demo/shared"], "low")
        self.assertEqual(launch_model(line=b"shared minimal\n"), [*base, "shared", "--thinking", "high"])
        self.assertEqual(launch_model("translated", ["--thinking", "max"]), [*base, "translated", "--thinking", "minimal"])
        self.assertEqual(launch_model(args=["--thinking", "off"]), [*base, "shared", "--thinking", "off"])
        self.assertEqual(launch_model("native", ["--thinking", "high"]), [*base, "native"])

        direct = self.run_direct(["--model", "demo/shared", "--thinking", "minimal"])
        self.assertEqual(direct["args"], ["--model", "demo/shared", "--thinking", "minimal"])

    def test_encoder_without_effort_and_binary_controls_in_both_views_and_launch(self):
        declared = {"off": "none", "minimal": None, "low": "low", "medium": None, "high": "high"}
        models = [
            {"id": "ignored", "compat": {"supportsReasoningEffort": False}},
            {"id": "binary", "compat": {"thinkingFormat": "qwen-chat-template"}},
            {"id": "plain-binary", "thinkingLevelMap": {**declared, "low": "high"}},
            {"id": "native-switch", "compat": {"thinkingFormat": "qwen-chat-template"}, "thinkingLevelMap": {}},
            {"id": "budget", "compat": {"thinkingFormat": "qwen-chat-template", "thinkingTokenBudgetField": "thinking_budget"},
             "thinkingLevelMap": {**declared, "low": "high"}},
            {"id": "router", "compat": {"thinkingFormat": "openrouter", "supportsReasoningEffort": False}},
        ]
        provider = {"api": "openai-completions", "models": [
            {"reasoning": True, "thinkingLevelMap": declared, **model} for model in models
        ]}
        (self.agent / "models.json").write_text(json.dumps({"providers": {"demo": provider}}))
        (self.agent / "settings.json").write_text(json.dumps({"defaultThinkingLevel": "high"}))
        catalog = pi_launch.load_pi_catalog(self.agent, environment={"AIPANE_PI_BILLING_METADATA": ""})
        options = dict(default_key="demo/binary", thinking_by_model={}, columns=158, color=False)
        flat = pi_launch.build_picker_page(catalog, view="flat", **options)
        grouped = pi_launch.build_picker_page(catalog, view="model", **options)
        self.assertEqual([r.plain_label for r in flat.rows], [
            "ignored (原生默认)", "binary (off)", "binary (on)", "plain-binary (off)", "plain-binary (on)",
            "native-switch (off)", "native-switch (on)", "budget (off)", "budget (low)", "budget (high)",
            "router (off)", "router (low)", "router (high)",
        ])
        self.assertIn("原生默认", grouped.rows[0].wide_summary)
        for row in grouped.rows[1:4]:
            self.assertIn("off · [ON]", row.wide_summary)
            self.assertIn("off / on", row.details)
        for model, level, expected in (
            ("ignored", "high", []),
            ("binary", "high", ["--thinking", "low"]),
            ("binary", "off", ["--thinking", "off"]),
            ("plain-binary", "low", ["--thinking", "high"]),
            ("native-switch", "high", ["--thinking", "medium"]),
            ("budget", "low", ["--thinking", "low"]),
        ):
            with self.subTest(model=model, level=level):
                native = self._run_text_pty(["--thinking", level], b"\n", AIPANE_PI_DEFAULT_MODEL=f"demo/{model}")
                self.assertEqual(native["args"], ["--provider", "demo", "--model", model, *expected])
        native = self._run_text_pty([], b"plain-binary on\n")
        self.assertEqual(native["args"], ["--provider", "demo", "--model", "plain-binary", "--thinking", "high"])

    def test_three_way_reconciliation_session_recovery_and_thinking_lock(self):
        # 1. Text fallback in a dumb PTY: pick grok xh and confirm memory persists.
        native = self._run_text_pty([], b"grok xh\n")
        self.assertEqual(
            native["args"],
            ["--provider", "aiproxy", "--model", "grok-4.7", "--thinking", "xhigh"],
        )

        # 2. Unrelated settings.json rewrite does NOT clobber remembered grok-4.7.
        settings = json.loads((self.agent / "settings.json").read_text(encoding="utf-8"))
        settings["quietStartup"] = "header"
        (self.agent / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        native2 = self._run_text_pty([], b"\n")
        self.assertEqual(
            native2["args"],
            ["--provider", "aiproxy", "--model", "grok-4.7", "--thinking", "xhigh"],
        )

        # 3. Native in-session /model drift in settings.json overrides stale launcher memory.
        settings["defaultModel"] = "kimi-k3"
        (self.agent / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        native3 = self._run_text_pty([], b"\n")
        self.assertEqual(
            native3["args"],
            ["--provider", "aiproxy", "--model", "kimi-k3", "--thinking", "max"],
        )

        # 4. Manual --session <path> pre-selects the session JSONL's recorded model + thinking.
        session_file = self.agent / "sessions" / f"2026-12-07T00-00-00-000Z_{SID}.jsonl"
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_file.write_text(
            "\n".join([
                json.dumps({"type": "session", "version": 3, "id": SID, "cwd": str(self.home), "timestamp": "2026-12-07T00:00:00.000Z"}),
                json.dumps({"type": "model_change", "id": "m1", "provider": "aiproxy", "modelId": "deepseek-flash"}),
                json.dumps({"type": "thinking_level_change", "id": "t1", "thinkingLevel": "low"}),
            ]) + "\n",
            encoding="utf-8",
        )
        native4 = self._run_text_pty(["--session", str(session_file)], b"\n")
        self.assertEqual(
            native4["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "low", "--session", str(session_file)],
        )

        # 5. One-shot --thinking low pre-positions choice without clobbering untouched models' memory.
        native5 = self._run_text_pty(["--thinking", "low"], b"\n")
        self.assertEqual(
            native5["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "low"],
        )
        saved = json.loads((self.state / "pi/picker-state.json").read_text(encoding="utf-8"))
        # Untouched grok-4.7 keeps xhigh!
        self.assertEqual(saved["thinking_by_model"]["aiproxy/grok-4.7"], "xhigh")

    def test_pty_arrow_keys_empty_and_filtered_clamping_and_footer(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        # 1. Empty query: default GPT-6.2 Astra starts at [MAX] (upper bound); Right clamps (no wrap to min!),
        # Left steps to [XH]. Then type "deepseek" (filtered!), Down to Flash (default high), Right x2 clamps at max,
        # Left x3 clamps at low, Enter -> launches deepseek-flash --thinking low.
        proc, master = self.spawn_pty([])
        initial = _read_until(master, "←/→ 调档".encode("utf-8"))
        plain_init = ANSI_RE.sub(b"", initial).decode("utf-8", errors="replace")
        self.assertIn("←/→ 调档", plain_init)
        self.assertIn("↑/↓ 选", plain_init)
        # At upper bound MAX -> Right arrow must clamp (not wrap to minimal).
        os.write(master, b"\x1b[C\x1b[C")
        time.sleep(0.2)
        os.write(master, b"\x1b[D")  # Left -> xhigh
        _read_until(master, b"[XH]")
        # Now filter by "deepseek" (non-empty query) -> arrow keys must STILL step thinking!
        os.write(master, b"deepseek")
        _read_until(master, b"1/6")
        os.write(master, b"\x1b[C\x1b[C")  # high -> max -> clamped at max
        _read_until(master, b"[MAX]")
        os.write(master, b"\x1b[D\x1b[D\x1b[D")  # max -> high -> low -> clamped at low
        _read_until(master, b"[LOW]")
        os.write(master, b"\r")
        rc, out = self._finish_pty(proc, master)
        self.assertEqual(rc, 0, out)
        self.assertEqual(
            self._extract_native(out)["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "low"],
        )

    def test_pty_multiword_model_names_stay_in_model_view_and_deepseek_max_auto_flats(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        models = json.loads(json.dumps(SAMPLE_MODELS))
        models["providers"]["aiproxy"]["models"].extend([
            {
                "id": "openrouter/claude-opus-5.5",
                "name": "Claude Opus 5.5 · OpenRouter",
                "reasoning": True,
                "input": ["text", "image"],
                "contextWindow": 1000000,
                "maxTokens": 128000,
                "thinkingLevelMap": {"off": "none", "minimal": None, "low": "low", "medium": "medium", "high": "high", "xhigh": None, "max": "max"},
            },
            {
                "id": "gpt-6.2-sol",
                "name": "GPT-6.2 Sol",
                "reasoning": True,
                "input": ["text", "image"],
                "contextWindow": 500000,
                "maxTokens": 128000,
                "thinkingLevelMap": {"off": None, "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
            },
            {
                "id": "qwen3.8-max",
                "name": "Qwen 3.8 Max",
                "reasoning": True,
                "input": ["text", "image"],
                "contextWindow": 1000000,
                "maxTokens": 131072,
                "thinkingLevelMap": {"off": "none", "minimal": None, "low": "low", "medium": "medium", "high": None, "xhigh": "xhigh", "max": None},
            },
        ])
        settings = json.loads(json.dumps(SAMPLE_SETTINGS))
        settings["enabledModels"].extend([
            "aiproxy/openrouter/claude-opus-5.5",
            "aiproxy/gpt-6.2-sol",
            "aiproxy/qwen3.8-max",
        ])
        settings["modelThinkingLevels"].update({
            "aiproxy/openrouter/claude-opus-5.5": "high",
            "aiproxy/gpt-6.2-sol": "max",
            "aiproxy/qwen3.8-max": "xhigh",
        })
        billing = json.loads(json.dumps(SAMPLE_BILLING))
        billing["models"]["openrouter/claude-opus-5.5"] = {"billing_source": "OpenRouter API"}
        billing["models"]["qwen3.8-max"] = {"billing_source": "百炼 API（北京）"}
        (self.agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
        (self.agent / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        (self.claude_dir / "model-routing.json").write_text(json.dumps(billing), encoding="utf-8")

        # 1. "claude opus" stays in model view and preserves configured high (NOT downgraded to off).
        p1, m1 = self.spawn_pty([])
        _read_until(m1, b"GPT-6.2 Astra")
        os.write(m1, b"claude opus")
        _read_until(m1, b"1/9")
        time.sleep(0.15)
        os.write(m1, b"\r")
        rc1, out1 = self._finish_pty(p1, m1)
        self.assertEqual(rc1, 0, out1)
        self.assertEqual(
            self._extract_native(out1)["args"],
            ["--provider", "aiproxy", "--model", "openrouter/claude-opus-5.5", "--thinking", "high"],
        )

        # 2. "gpt sol" stays in model view and preserves max (NOT downgraded to minimal).
        p2, m2 = self.spawn_pty([])
        _read_until(m2, b"GPT-6.2 Sol")
        os.write(m2, b"gpt sol")
        _read_until(m2, b"1/9")
        time.sleep(0.15)
        os.write(m2, b"\r")
        rc2, out2 = self._finish_pty(p2, m2)
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(
            self._extract_native(out2)["args"],
            ["--provider", "aiproxy", "--model", "gpt-6.2-sol", "--thinking", "max"],
        )

        # 3. "qwen max" stays in model view (Qwen 3.8 Max has no max thinking) AND Left arrow steps xhigh -> medium.
        p3, m3 = self.spawn_pty([])
        _read_until(m3, b"Qwen 3.8 Max")
        os.write(m3, b"qwen max")
        _read_until(m3, b"1/9")
        time.sleep(0.15)
        os.write(m3, b"\x1b[D")  # xhigh -> medium
        _read_until(m3, b"[MED]")
        os.write(m3, b"\r")
        rc3, out3 = self._finish_pty(p3, m3)
        self.assertEqual(rc3, 0, out3)
        self.assertEqual(
            self._extract_native(out3)["args"],
            ["--provider", "aiproxy", "--model", "qwen3.8-max", "--thinking", "medium"],
        )

        # 4. "deepseek max" auto-expands to flat view and selects DeepSeek V4.1 Flash (max).
        p4, m4 = self.spawn_pty([])
        _read_until(m4, b"GPT-6.2 Astra")
        os.write(m4, b"deepseek max")
        _read_until(m4, "全部档位".encode("utf-8"))
        _read_until(m4, b"DeepSeek V4.1 Flash (max)")
        os.write(m4, b"\r")
        rc4, out4 = self._finish_pty(p4, m4)
        self.assertEqual(rc4, 0, out4)
        self.assertEqual(
            self._extract_native(out4)["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "max"],
        )

    def test_pty_hidden_search_text_wide_and_narrow(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        billing = json.loads(json.dumps(SAMPLE_BILLING))
        billing["models"]["kimi-k3"] = {"billing_source": "百炼 API（北京）"}
        (self.claude_dir / "model-routing.json").write_text(json.dumps(billing), encoding="utf-8")

        # Wide (110 cols): "gcp" matches hidden model_id `gcp/gemini-4-argon`;
        # "aiproxy", "medium", and "xhigh" also match via hidden search_text.
        p1, m1 = self.spawn_pty([], columns=110)
        _read_until(m1, "←/→ 调档".encode("utf-8"))
        os.write(m1, b"gcp")
        _read_until(m1, b"1/6")
        os.write(m1, b"\r")
        rc1, out1 = self._finish_pty(p1, m1)
        self.assertEqual(rc1, 0, out1)
        self.assertEqual(self._extract_native(out1)["args"][3], "gcp/gemini-4-argon")

        p1b, m1b = self.spawn_pty([], columns=110)
        _read_until(m1b, "←/→ 调档".encode("utf-8"))
        os.write(m1b, b"aiproxy")
        _read_until(m1b, b"6/6")
        os.write(m1b, b"\x15medium")  # Ctrl+U clear, then search full level name "medium"
        _read_until(m1b, b"3/6")
        os.write(m1b, b"\x15xhigh")   # Ctrl+U clear, then search full level name "xhigh"
        _read_until(m1b, b"2/6")
        os.write(m1b, b"\r")
        rc1b, out1b = self._finish_pty(p1b, m1b)
        self.assertEqual(rc1b, 0, out1b)
        self.assertIn(self._extract_native(out1b)["args"][3], ("gpt-6.2-astra", "grok-4.7"))

        # Narrow (60 cols): "codex" and "百炼" match via hidden search_text even though narrow row hides provider!
        p2, m2 = self.spawn_pty([], columns=60)
        _read_until(m2, "←/→ 调档".encode("utf-8"))
        os.write(m2, b"codex")
        _read_until(m2, b"1/6")
        os.write(m2, b"\r")
        rc2, out2 = self._finish_pty(p2, m2)
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(self._extract_native(out2)["args"][3], "gpt-6.2-astra")

        p3, m3 = self.spawn_pty([], columns=60)
        _read_until(m3, "←/→ 调档".encode("utf-8"))
        os.write(m3, "百炼".encode("utf-8"))
        _read_until(m3, b"1/6")
        os.write(m3, b"\r")
        rc3, out3 = self._finish_pty(p3, m3)
        self.assertEqual(rc3, 0, out3)
        self.assertEqual(self._extract_native(out3)["args"][3], "kimi-k3")

    def test_pty_layered_esc_from_ctrl_t_and_flat_toggle_records_stepped_keys(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        # 1. Ctrl+T -> manual flat view -> Esc collapses to model view (does NOT abort!) -> second Esc cancels cleanly.
        p1, m1 = self.spawn_pty([])
        _read_until(m1, "←/→ 调档".encode("utf-8"))
        os.write(m1, b"\x14")  # Ctrl+T -> flat view
        flat_buf = _read_until(m1, "Esc 返回".encode("utf-8"))
        flat_plain = ANSI_RE.sub(b"", flat_buf).decode("utf-8", errors="replace")
        self.assertIn("全部档位", flat_plain)
        self.assertNotIn("←/→ 调档", flat_plain)
        os.write(m1, b"\x1b")  # First Esc collapses back to model view
        back_buf = _read_until(m1, "←/→ 调档".encode("utf-8"))
        self.assertIn("按模型", ANSI_RE.sub(b"", back_buf).decode("utf-8", errors="replace"))
        os.write(m1, b"\x1b")  # Second Esc cancels
        rc1, out1 = self._finish_pty(p1, m1)
        self.assertEqual(rc1, 130)
        self.assertIn("已取消启动。", out1)
        self.assertNotIn("\r\n\r\n已取消启动。", out1)

        # 2. Ctrl+T -> navigate to GPT-6.2 Astra (xhigh) -> Ctrl+T back to model -> move down to DeepSeek -> Enter.
        # Verify GPT-6.2 Astra's level change via flat->model toggle is recorded in stepped_keys & saved!
        p2, m2 = self.spawn_pty([])
        _read_until(m2, "←/→ 调档".encode("utf-8"))
        os.write(m2, b"\x14")  # Ctrl+T -> focuses GPT-6.2 Astra (max)
        _read_until(m2, "思考档位：max".encode("utf-8"))
        os.write(m2, b"\x1b[A")  # Up -> GPT-6.2 Astra (xhigh)
        _read_until(m2, "思考档位：xhigh".encode("utf-8"))
        os.write(m2, b"\x14")  # Ctrl+T back to model view (should record gpt-6.2-astra -> xhigh)
        _read_until(m2, b"[XH]")
        os.write(m2, b"\x1b[B")  # Down -> DeepSeek V4.1 Flash
        _read_until(m2, b"DeepSeek V4.1 Flash")
        time.sleep(0.1)
        os.write(m2, b"\r")
        rc2, out2 = self._finish_pty(p2, m2)
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(self._extract_native(out2)["args"][3], "deepseek-flash")
        saved = json.loads((self.state / "pi/picker-state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["thinking_by_model"]["aiproxy/gpt-6.2-astra"], "xhigh")

    def test_pty_provider_filter_oneshot_thinking_persistence_and_invalid_thinking(self):
        if not shutil.which("fzf"):
            self.skipTest("fzf not installed")
        models = json.loads(json.dumps(SAMPLE_MODELS))
        models["providers"]["direct"] = {
            "name": "Direct API",
            "models": [
                {
                    "id": "direct-fast",
                    "name": "Direct Fast",
                    "reasoning": True,
                    "input": ["text"],
                    "contextWindow": 200000,
                    "maxTokens": 32768,
                    "thinkingLevelMap": {"off": None, "minimal": None, "low": "low", "medium": None, "high": "high", "xhigh": None, "max": None},
                }
            ],
        }
        settings = json.loads(json.dumps(SAMPLE_SETTINGS))
        settings["enabledModels"].append("direct/direct-fast")
        (self.agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
        (self.agent / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

        # 1. --provider direct filters picker to only direct models.
        p1, m1 = self.spawn_pty(["--provider", "direct"])
        _read_until(m1, b"Direct Fast")
        os.write(m1, b"\r")
        rc1, out1 = self._finish_pty(p1, m1)
        self.assertEqual(rc1, 0, out1)
        self.assertEqual(
            self._extract_native(out1)["args"],
            ["--provider", "direct", "--model", "direct-fast", "--thinking", "high"],
        )

        # 2. Unknown --provider fails fast with clear error in PTY.
        p_bad_prov, m_bad_prov = self.spawn_pty(["--provider", "nonexistent"])
        rc_bp, out_bp = self._finish_pty(p_bad_prov, m_bad_prov)
        self.assertEqual(rc_bp, 1)
        self.assertIn("nonexistent", out_bp)

        # 3. Invalid --thinking fails fast with clear error in PTY.
        p_bad_th, m_bad_th = self.spawn_pty(["--thinking", "bogus"])
        rc_bt, out_bt = self._finish_pty(p_bad_th, m_bad_th)
        self.assertEqual(rc_bt, 1)
        self.assertIn("bogus", out_bt)

        # 4. One-shot --thinking low does NOT overwrite chosen model's saved thinking unless stepped.
        state_path = self.state / "pi/picker-state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps({
            "version": 1,
            "last_model": "aiproxy/deepseek-flash",
            "thinking_by_model": {"aiproxy/deepseek-flash": "max", "aiproxy/grok-4.7": "xhigh"},
            "last_seen_settings_model": "aiproxy/gpt-6.2-astra",
            "last_seen_settings_thinking": "max",
        }), encoding="utf-8")

        p2, m2 = self.spawn_pty(["--thinking", "low"])
        _read_until(m2, b"DeepSeek V4.1 Flash")
        os.write(m2, b"\r")
        rc2, out2 = self._finish_pty(p2, m2)
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(
            self._extract_native(out2)["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "low"],
        )
        saved_after_lock = json.loads(state_path.read_text(encoding="utf-8"))
        # Saved thinking for chosen deepseek-flash MUST stay "max"!
        self.assertEqual(saved_after_lock["thinking_by_model"]["aiproxy/deepseek-flash"], "max")
        self.assertEqual(saved_after_lock["thinking_by_model"]["aiproxy/grok-4.7"], "xhigh")

        # 4b. Stepping away and back onto locked level still preserves saved memory ("max").
        p2b, m2b = self.spawn_pty(["--thinking", "low"])
        _read_until(m2b, "←/→ 调档".encode("utf-8"))
        os.write(m2b, b"\x1b[C")  # low -> high
        _read_until(m2b, b"[HIGH]")
        os.write(m2b, b"\x1b[D")  # high -> back to low
        _read_until(m2b, b"[LOW]")
        os.write(m2b, b"\r")
        rc2b, out2b = self._finish_pty(p2b, m2b)
        self.assertEqual(rc2b, 0, out2b)
        self.assertEqual(
            self._extract_native(out2b)["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "low"],
        )
        saved_after_roundtrip = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_after_roundtrip["thinking_by_model"]["aiproxy/deepseek-flash"], "max")

        # 5. Explicitly stepping during --thinking low DOES persist the newly stepped level.
        p3, m3 = self.spawn_pty(["--thinking", "low"])
        _read_until(m3, b"DeepSeek V4.1 Flash")
        os.write(m3, b"\x1b[C")  # low -> high
        _read_until(m3, b"[HIGH]")
        os.write(m3, b"\r")
        rc3, out3 = self._finish_pty(p3, m3)
        self.assertEqual(rc3, 0, out3)
        self.assertEqual(
            self._extract_native(out3)["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "high"],
        )
        saved_after_step = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_after_step["thinking_by_model"]["aiproxy/deepseek-flash"], "high")

        # 6. Text fallback ambiguous thinking query narrows into a numbered variant list.
        proc_amb, master_amb = self.spawn_pty([], TERM="dumb")
        _read_until(master_amb, "序号或名称".encode("utf-8"))
        os.write(master_amb, b"high\n")
        _read_until(master_amb, "匹配档位".encode("utf-8"))
        os.write(master_amb, b"2\n")
        rc_amb, out_amb = self._finish_pty(proc_amb, master_amb)
        self.assertEqual(rc_amb, 0, out_amb)
        self.assertEqual(
            self._extract_native(out_amb)["args"],
            ["--provider", "aiproxy", "--model", "deepseek-flash", "--thinking", "high"],
        )


if __name__ == "__main__":
    unittest.main()

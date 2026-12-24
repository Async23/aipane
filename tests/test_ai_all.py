"""Unit, real-PTY, and isolated-tmux tests for `ai all`."""

from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import agy_catalog
import all_launcher
import model_catalog as mc
import tui_picker
import usage_history as uh


def _make_exec(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _build_fixture_home(tmp: Path, *, use_agy_launcher: bool = True, use_claude_window: bool = True) -> tuple[Path, dict[str, str]]:
    home = tmp / "home"
    bin_dir = tmp / "bin"
    state_dir = tmp / "state"
    home.mkdir()
    bin_dir.mkdir()
    state_dir.mkdir()

    for name in ("claude", "claude-window", "codex", "dsh-tui", "pi", "kimi", "agy", "aipane-agy-launch", "mcode"):
        _make_exec(bin_dir / name)
    _make_exec(
        bin_dir / "grok",
        "#!/bin/sh\nif [ \"$1\" = models ]; then printf 'ID\\tNAME\\ngrok-4.7\\tGrok 4.7\\ngrok-5-live\\tGrok 5 Live\\n'; fi\n",
    )

    # Claude settings + model-routing
    claude_dir = home / ".claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "qwen4-max",
                "modelPicker": {
                    "options": [
                        {"model": "gpt-6.2-astra", "label": "GPT 6.2 Astra"},
                        {"model": "openrouter/claude-opus-5.5", "label": "Claude Opus 5.5"},
                        {"model": "qwen4-max", "label": "Qwen 4 Max"},
                        {"model": "openrouter/qwen4-max", "label": "Qwen 4 Max · OpenRouter"},
                        {"model": "qwen4-35b-a3b", "label": "Qwen 4 35B A3B"},
                        {"model": "qwen4-35b-a3b-dealignai", "label": "Qwen 4 35B DealignAI"},
                        {"model": "minimax/deepseek-flash", "label": "DeepSeek Flash"},
                        {"model": "mimo-v2.6:9b", "label": "MiMo-V2.6 9B"},
                        {"model": "only-in-picker", "label": "Only In Picker"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (claude_dir / "model-routing.json").write_text(
        json.dumps(
            {
                "models": {
                    "gpt-6.2-astra": {"context_tokens": 500000, "billing_source": "Sub A", "default_effort": "high"},
                    "openrouter/claude-opus-5.5": {"context_tokens": 200000, "billing_source": "OR"},
                    "qwen4-max": {"context_tokens": 1000000, "billing_source": "Default"},
                    "openrouter/qwen4-max": {"context_tokens": 1000000, "billing_source": "OR"},
                    "qwen4-35b-a3b": {"context_tokens": 262144},
                    "qwen4-35b-a3b-dealignai": {"context_tokens": 262144, "provider": "colab"},
                    "minimax/deepseek-flash": {"context_tokens": 400000, "billing_source": "MM"},
                    "mimo-v2.6:9b": {"context_tokens": 128000, "provider": "ollama"},
                    "only-in-routing": {"context_tokens": 100000},
                }
            }
        ),
        encoding="utf-8",
    )

    # Codex
    codex_dir = home / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "persistent"\n',
        encoding="utf-8",
    )
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6.3-astra",
                        "display_name": "GPT-6.3-Astra",
                        "visibility": "list",
                        "context_window": 272000,
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "persistent"}],
                    },
                    {
                        "slug": "gpt-6.2-astra",
                        "display_name": "GPT-6.2-Astra",
                        "visibility": "list",
                        "context_window": 272000,
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                    {
                        "slug": "gpt-reserve",
                        "display_name": "GPT Reserve",
                        "visibility": "hide",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # Pi
    pi_dir = home / ".pi" / "agent"
    pi_dir.mkdir(parents=True)
    (pi_dir / "settings.json").write_text(
        json.dumps(
            {
                "defaultProvider": "gw",
                "defaultModel": "openrouter/claude-opus-5.5",
                "defaultThinkingLevel": "high",
                "enabledModels": ["gw/openrouter/claude-opus-5.5", "ollama/mimo-v2.6:32b"],
            }
        ),
        encoding="utf-8",
    )
    (pi_dir / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "gw": {
                        "name": "Gateway",
                        "models": [
                            {"id": "openrouter/claude-opus-5.5", "name": "Claude Opus 5.5", "contextWindow": 200000},
                            {"id": "disabled-model", "name": "Disabled Model", "contextWindow": 64000},
                        ],
                    },
                    "antigravity": {
                        "name": "Forbidden",
                        "models": [{"id": "gemini-4-neon", "name": "Forbidden Neon"}],
                    },
                    "ollama": {
                        "name": "Ollama",
                        "models": [{"id": "mimo-v2.6:32b", "name": "MiMo 32B", "contextWindow": 128000}],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    # Antigravity routes, caches, picker state
    agy_cfg = home / ".config" / "aipane"
    agy_cfg.mkdir(parents=True)
    (agy_cfg / "agy-launch.json").write_text(
        json.dumps({"version": 1, "routes": {"gcp": {"project": "demo-proj", "label": "GCP PayG"}}}),
        encoding="utf-8",
    )
    agy_home = home / ".gemini" / "antigravity-cli"
    agy_home.mkdir(parents=True)
    (agy_home / "settings.json").write_text(json.dumps({"model": "gemini-4-neon-high"}), encoding="utf-8")

    env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "AIPANE_STATE_DIR": str(state_dir),
        "AIPANE_CLAUDE_LAUNCH_CMD": "claude-window --dangerously-skip-permissions" if use_claude_window else "claude",
        "AIPANE_CODEX_LAUNCH_CMD": "codex --yolo",
        "AIPANE_DSH_LAUNCH_CMD": "env DSH_PERMISSION_MODE=danger-full-access dsh-tui",
        "AIPANE_GROK_LAUNCH_CMD": "grok --always-approve",
        "AIPANE_PI_LAUNCH_CMD": "pi",
        "AIPANE_KIMI_LAUNCH_CMD": "env TERM_PROGRAM=ghostty kimi --auto",
        "AIPANE_AGY_LAUNCH_CMD": f"{bin_dir}/aipane-agy-launch" if use_agy_launcher else "agy",
        "AIPANE_MCODE_LAUNCH_CMD": "mcode",
    }

    agy_catalog.save_cached_catalog(
        agy_catalog.build_catalog(
            [
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
                ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
                ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
                ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
                ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
                ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
            ],
            route="plan",
            fetched_at=time.time(),
        ),
        environment=env,
    )
    agy_catalog.save_cached_catalog(
        agy_catalog.build_catalog(
            [
                ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
                ("claude-opus-5-5-max", "Claude Opus 5.5 (Max)"),
                ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
            ],
            route="gcp",
            fetched_at=time.time(),
        ),
        environment=env,
    )
    agy_catalog.atomic_write_json(
        state_dir / "agy" / "picker-state.json",
        {
            "version": 1,
            "last_route": "plan",
            "last_model_by_route": {"plan": "gemini-4-neon-xhigh"},
            "effort_by_family": {"plan:Gemini 4 Neon": "xhigh", "gcp:Claude Opus 5.5": "max"},
            "last_seen_settings_model": "gemini-4-neon-high",
        },
    )

    # Grok
    grok_dir = home / ".grok"
    grok_dir.mkdir()
    (grok_dir / "config.toml").write_text(
        '[models]\ndefault = "grok-4.7"\ndefault_reasoning_effort = "xhigh"\n'
        '[model.router-codex-sol-high]\nmodel = "cx/gpt-5.6-sol(high)"\nname = "Codex GPT 5.6 Sol high via router"\n',
        encoding="utf-8",
    )
    (grok_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": {
                    "grok-4.7": {"info": {"id": "grok-4.7", "name": "Grok 4.7", "hidden": False}},
                    "grok-secret": {"info": {"id": "grok-secret", "name": "Grok Secret", "hidden": True}},
                }
            }
        ),
        encoding="utf-8",
    )

    # Kimi
    kimi_dir = home / ".kimi-code"
    kimi_dir.mkdir()
    (kimi_dir / "config.toml").write_text(
        'default_model = "kimi-code/k3"\n'
        '[thinking]\nenabled = true\neffort = "high"\n'
        '[models."kimi-code/k3"]\nprovider = "managed:kimi-code"\nmodel = "k3"\nmax_context_size = 1048576\n'
        '[models."kimi-code/k3-256k"]\nprovider = "managed:kimi-code"\nmodel = "k3-256k"\nmax_context_size = 262144\n'
        '[models."deepseek/v4-flash"]\nprovider = "deepseek"\nmodel = "deepseek-v4-flash"\nmax_context_size = 1048576\n',
        encoding="utf-8",
    )

    # MCode
    mcode_dir = home / ".minimax"
    mcode_dir.mkdir()
    (mcode_dir / "config.yaml").write_text(
        "defaultModel: minimax/MiniMax-M4\n"
        "defaultModelThinking:\n"
        "  effort: max\n"
        "provider:\n"
        "  minimax:\n"
        "    name: MiniMax\n"
        "    apiKey: should-never-be-read\n"
        "    models:\n"
        "      MiniMax-M4:\n"
        "        name: M4\n"
        "        limit:\n"
        "          context: 400000\n"
        "        thinking:\n"
        "          effortOptions:\n"
        "            - low\n"
        "            - max\n"
        "      DeepSeek-Flash:\n"
        "        name: DeepSeek-Flash-1214\n"
        "    model_order:\n"
        "      - MiniMax-M4\n"
        "      - DeepSeek-Flash\n",
        encoding="utf-8",
    )

    # dsh
    dsh_dir = home / ".dsh" / "profiles" / "dsh-tui"
    dsh_dir.mkdir(parents=True)
    (dsh_dir / "cordis.patch.yml").write_text(
        "- id: agent-default-model\n  config:\n    provider: deepseek-official\n    model: deepseek-flash\n",
        encoding="utf-8",
    )

    return home, env


class ModelCatalogTests(unittest.TestCase):
    def test_extract_launch_argv_strips_env_wrappers(self) -> None:
        self.assertEqual(
            mc.extract_launch_argv("env TERM_PROGRAM=ghostty -u FOO kimi --auto"),
            ["kimi", "--auto"],
        )
        self.assertEqual(
            mc.extract_launch_argv("FOO=1 BAR=2 '/path/with spaces/tool' --flag"),
            ["/path/with spaces/tool", "--flag"],
        )

    def test_canonicalize_model_id_rules(self) -> None:
        self.assertEqual(mc.canonicalize_model_id("qwen4-max"), "qwen4-max")
        self.assertEqual(mc.canonicalize_model_id("openrouter/qwen4-max"), "qwen4-max")
        self.assertEqual(mc.canonicalize_model_id("claude-opus-5-5-max", strip_max_effort=True), "claude-opus-5.5")
        self.assertEqual(mc.canonicalize_model_id("aiproxy/openrouter/claude-opus-5.5"), "claude-opus-5.5")
        self.assertEqual(mc.canonicalize_model_id("k3", provider="managed:kimi-code"), "kimi-k3")
        self.assertEqual(mc.canonicalize_model_id("kimi-code/k3-256k"), "kimi-k3-256k")
        self.assertNotEqual(
            mc.canonicalize_model_id("qwen4-35b-a3b"),
            mc.canonicalize_model_id("qwen4-35b-a3b-dealignai"),
        )
        self.assertNotEqual(
            mc.canonicalize_model_id("mimo-v2.6:9b"),
            mc.canonicalize_model_id("mimo-v2.6:32b"),
        )
        self.assertNotEqual(
            mc.canonicalize_model_id("deepseek-v4-flash", provider="deepseek"),
            mc.canonicalize_model_id("deepseek-flash", provider="deepseek-official"),
        )
        self.assertEqual(mc.canonicalize_model_id("minimax/DeepSeek-Flash"), "deepseek-flash")
        self.assertEqual(mc.canonicalize_model_id("cx/gpt-5.6-sol(high)"), "gpt-5.6-sol")

    def test_load_catalog_aggregation_and_routes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            _, env = _build_fixture_home(Path(td))
            cat = mc.load_catalog(env=env)
            self.assertEqual(cat.installed_tools, mc.TOOL_ORDER)
            self.assertEqual(cat.missing_tools, ())
            by_id = {g.canonical_id: g for g in cat.groups}

            # Claude intersection drops unmatched entries.
            self.assertNotIn("only-in-picker", by_id)
            self.assertNotIn("only-in-routing", by_id)

            # Hidden items excluded by default.
            self.assertNotIn("gpt-reserve", by_id)
            self.assertNotIn("grok-secret", by_id)
            self.assertNotIn("disabled-model", by_id)

            # Pi antigravity provider stays forbidden even with include_hidden.
            cat_all = mc.load_catalog(env=env, include_hidden=True)
            by_id_all = {g.canonical_id: g for g in cat_all.groups}
            self.assertIn("gpt-reserve", by_id_all)
            self.assertIn("grok-secret", by_id_all)
            self.assertIn("disabled-model", by_id_all)
            neon_tools = [c.tool for c in by_id_all["gemini-4-neon"].candidates]
            self.assertEqual(neon_tools, ["a"])

            # Antigravity respects effort_by_family and passes --route=gcp only for gcp.
            opus_cands = mc.sort_candidates(by_id["claude-opus-5.5"])
            self.assertEqual(len(opus_cands), 4)
            agy_plan = next(c for c in opus_cands if c.tool == "a" and c.route == "plan")
            agy_gcp = next(c for c in opus_cands if c.tool == "a" and c.route == "gcp")
            self.assertEqual(agy_plan.launch_args, ("--model", "claude-opus-5-5-low"))
            self.assertEqual(agy_gcp.launch_args, ("--route=gcp", "--model", "claude-opus-5-5-max"))
            # Subscription plan sorts before third-party/pay-as-you-go routes.
            self.assertEqual(opus_cands[0].key, agy_plan.key)

            # Orchestrator non-effort variants stay distinct.
            self.assertIn("gemini-pro-orchestrator-neon", by_id)
            self.assertIn("gemini-pro-orchestrator", by_id)

            # Qwen4 Max keeps both default and openrouter routes on Claude.
            qwen_cands = mc.sort_candidates(by_id["qwen4-max"])
            self.assertEqual([c.model_id for c in qwen_cands], ["qwen4-max", "openrouter/qwen4-max"])

            # Codex clamps unsupported `persistent` to default_reasoning_level on gpt-6.2-astra.
            astra_codex = next(c for c in by_id["gpt-6.2-astra"].candidates if c.tool == "x")
            self.assertEqual(astra_codex.default_effort, "low")
            astra63 = by_id["gpt-6.3-astra"].candidates[0]
            self.assertEqual(astra63.default_effort, "persistent")

            # Grok alias extracts parenthesized effort hint.
            sol_grok = by_id["gpt-5.6-sol"].candidates[0]
            self.assertEqual(sol_grok.default_effort, "high")
            self.assertEqual(sol_grok.model_id, "router-codex-sol-high")

            # dsh default launches bare; non-default materializes deterministic YAML patch.
            dsh_def = next(c for c in by_id["deepseek-flash"].candidates if c.tool == "d")
            self.assertEqual(mc.materialize_launch_args(dsh_def, env=env), ())
            dsh_reasoner = by_id["deepseek-reasoner"].candidates[0]
            p_args = mc.materialize_launch_args(dsh_reasoner, env=env)
            self.assertEqual(p_args[0], "--patch")
            self.assertTrue(Path(p_args[1]).is_file())
            self.assertIn("deepseek-reasoner", Path(p_args[1]).read_text(encoding="utf-8"))

            # Never leaks mcode apiKey into any searchable or display field.
            for g in cat_all.groups:
                for c in g.candidates:
                    self.assertNotIn("should-never-be-read", repr(c))

    def test_raw_agy_and_claude_fallback_and_missing_tools(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            _, env = _build_fixture_home(Path(td), use_agy_launcher=False, use_claude_window=False)
            env["AIPANE_KIMI_LAUNCH_CMD"] = "/nonexistent/kimi"
            cat = mc.load_catalog(env=env)
            self.assertIn("k", cat.missing_tools)
            self.assertNotIn("k", cat.installed_tools)
            by_id = {g.canonical_id: g for g in cat.groups}
            # Without aipane-agy-launch, gcp-only model is omitted.
            self.assertNotIn("gemini-4-argon", by_id)
            # Without claude-window, modelPicker option without routing still appears.
            self.assertIn("only-in-picker", by_id)

    def test_grok_refresh_adds_live_models(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            _, env = _build_fixture_home(Path(td))
            env["AIPANE_AGY_BIN"] = "/nonexistent/agy"
            cat = mc.load_catalog(env=env, refresh=True)
            by_id = {g.canonical_id: g for g in cat.groups}
            self.assertIn("grok-5-live", by_id)


class UsageHistoryTests(unittest.TestCase):
    def test_scan_usage_counts_merges_agy_and_caches(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aiall-uh-") as td:
            home, env = _build_fixture_home(Path(td))
            now = time.time()

            # Claude transcript (2 recent, 1 old beyond 7d)
            c_proj = home / ".claude" / "projects" / "demo"
            c_proj.mkdir(parents=True)
            for idx, (model, age_days) in enumerate([("qwen4-max", 1), ("qwen4-max", 2), ("gpt-6.2-astra", 20)]):
                p = c_proj / f"s{idx}.jsonl"
                p.write_text(json.dumps({"type": "assistant", "message": {"model": model}}) + "\n", encoding="utf-8")
                ts = now - age_days * 86400
                os.utime(p, (ts, ts))

            # Codex rollout in dated session dir
            from datetime import datetime, timezone
            dt = datetime.fromtimestamp(now - 3600, tz=timezone.utc)
            x_dir = home / ".codex" / "sessions" / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{dt.day:02d}"
            x_dir.mkdir(parents=True)
            xp = x_dir / "rollout-demo.jsonl"
            xp.write_text(
                json.dumps({"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {"model": "gpt-6.3-astra"}}}) + "\n",
                encoding="utf-8",
            )
            os.utime(xp, (now - 3600, now - 3600))

            # Pi session with provider + modelId
            p_dir = home / ".pi" / "agent" / "sessions" / "demo"
            p_dir.mkdir(parents=True)
            pp = p_dir / "pi1.jsonl"
            pp.write_text(
                json.dumps({"type": "model_change", "provider": "gw", "modelId": "openrouter/claude-opus-5.5"}) + "\n",
                encoding="utf-8",
            )
            os.utime(pp, (now - 1800, now - 1800))

            # Antigravity: one slug + one display name should both merge into a:plan:gemini-4-neon
            import agy_sessions
            for sid, model_val in [
                ("11111111-1111-4111-8111-111111111111", "gemini-4-neon-xhigh"),
                ("22222222-2222-4222-8222-222222222222", "Gemini 4 Neon (High)"),
            ]:
                t_dir = home / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs"
                t_dir.mkdir(parents=True)
                tp = t_dir / "transcript.jsonl"
                tp_full = t_dir / "transcript_full.jsonl"
                line = json.dumps({"type": "PLANNER_RESPONSE", "model": model_val}) + "\n"
                tp.write_text(line, encoding="utf-8")
                tp_full.write_text(line, encoding="utf-8")
                os.utime(tp, (now - 600, now - 600))
                os.utime(tp_full, (now - 600, now - 600))
                # Ensure discover_agent_files sees it (transcript_full or transcript)
                bind = agy_sessions.session_path(sid, home / ".gemini" / "antigravity-cli", env)
                bind.parent.mkdir(parents=True, exist_ok=True)
                bind.write_text(json.dumps({"session_id": sid, "route": "plan", "model": model_val}), encoding="utf-8")

            cat = mc.load_catalog(env=env)
            u7 = uh.scan_usage(cat, env=env, days=7, now=now)
            self.assertEqual(u7["c::qwen4-max"].count, 2)
            self.assertNotIn("c::gpt-6.2-astra", u7)
            self.assertEqual(u7["x::gpt-6.3-astra"].count, 1)
            self.assertEqual(u7["p:gw:openrouter/claude-opus-5.5"].count, 1)
            self.assertEqual(u7["a:plan:gemini-4-neon"].count, 2)
            self.assertTrue(uh.cache_path(env).is_file())

            # Warm scan reuses cache without re-parsing unchanged files.
            with patch.object(uh, "_parse_session_model", side_effect=AssertionError("should hit cache")):
                u7_warm = uh.scan_usage(cat, env=env, days=7, now=now)
                self.assertEqual(u7_warm["c::qwen4-max"].count, 2)

            # 30-day window picks up the older Claude session.
            u30 = uh.scan_usage(cat, env=env, days=30, now=now)
            self.assertEqual(u30["c::gpt-6.2-astra"].count, 1)


class AllLauncherWizardTests(unittest.TestCase):
    def _sample_catalog(self) -> mc.AggregatedCatalog:
        c_only = mc.ModelCandidate("x::solo", "x", "Codex", "codex", "solo", "solo", "Solo", is_tool_default=True, launch_args=("--model", "solo"))
        m1_x = mc.ModelCandidate("x::shared1", "x", "Codex", "codex", "shared1", "shared1", "Shared 1", launch_args=("--model", "shared1"))
        m1_c = mc.ModelCandidate("c::shared1", "c", "Claude Code", "claude", "shared1", "shared1", "Shared 1", is_tool_default=True, launch_args=("--model", "shared1"))
        m2_a = mc.ModelCandidate("a:plan:shared2", "a", "Antigravity", "antigravity", "s2-high", "shared2", "Shared 2", route="plan", is_tool_default=True, launch_args=("--model", "s2-high"))
        m2_g = mc.ModelCandidate("a:gcp:shared2", "a", "Antigravity", "antigravity", "s2-max", "shared2", "Shared 2", route="gcp", is_default_route=False, launch_args=("--route=gcp", "--model", "s2-max"))
        return mc.AggregatedCatalog(
            groups=(
                mc.ModelGroup("solo", "Solo", "x", (c_only,), ("x",)),
                mc.ModelGroup("shared1", "Shared 1", "x", (m1_x, m1_c), ("c", "x")),
                mc.ModelGroup("shared2", "Shared 2", "a", (m2_a, m2_g), ("a",)),
            ),
            installed_tools=("c", "x", "a"),
            missing_tools=("d", "g", "p", "k", "m"),
        )

    def test_recent_view_ranks_by_history_and_includes_unused_agent_default(self) -> None:
        cat = self._sample_catalog()
        now = time.time()
        usage = {
            "x::shared1": uh.UsageStats(15, now - 60),
            "c::shared1": uh.UsageStats(5, now - 300),
        }
        seen_rows: list[list[str]] = []

        def fake_select(page: tui_picker.PickerPage, **kwargs):
            seen_rows.append([r.key for r in page.rows])
            self.assertIn("常用", page.border_label)
            return tui_picker.MultiSelectResult("accept", ("x::shared1", "c::shared1"))

        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            env = {"HOME": td, "AIPANE_STATE_DIR": str(Path(td) / "state")}
            chosen = all_launcher.run_wizard(
                env=env,
                select_fn=fake_select,
                loader_fn=lambda **_: cat,
                usage_fn=lambda *a, **kw: usage,
            )
            self.assertEqual([c.key for c in chosen], ["x::shared1", "c::shared1"])
            # Recent combos first by count, plus default fallback for unused installed agent `a` (not unused `x::solo` / `a:gcp:shared2`).
            self.assertEqual(seen_rows[0], ["x::shared1", "c::shared1", "a:plan:shared2"])
            st = all_launcher.load_state(env)
            self.assertEqual(st["last_keys"], ["x::shared1", "c::shared1"])
            self.assertFalse((Path(td) / "state" / "agy" / "picker-state.json").exists())

    def test_toggle_view_preserves_selection_and_query_and_back_keeps_extra_item(self) -> None:
        cat = self._sample_catalog()
        usage = {"x::shared1": uh.UsageStats(10, time.time())}
        seen: list[tuple[str, tuple[str, ...], str, list[str]]] = []
        responses = iter(
            [
                tui_picker.MultiSelectResult("toggle-view", ("x::shared1",), "x::shared1", "gcp"),
                tui_picker.MultiSelectResult("back", ("x::shared1", "a:gcp:shared2"), "a:gcp:shared2", ""),
                tui_picker.MultiSelectResult("accept", ("x::shared1", "a:gcp:shared2")),
            ]
        )

        def fake_select(page: tui_picker.PickerPage, **kwargs):
            seen.append((
                page.border_label,
                tuple(kwargs.get("initial_selected") or ()),
                kwargs.get("initial_query", ""),
                [r.key for r in page.rows],
            ))
            return next(responses)

        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            env = {"HOME": td, "AIPANE_STATE_DIR": str(Path(td) / "state")}
            chosen = all_launcher.run_wizard(
                env=env,
                select_fn=fake_select,
                loader_fn=lambda **_: cat,
                usage_fn=lambda *a, **kw: usage,
            )
            self.assertEqual([c.key for c in chosen], ["x::shared1", "a:gcp:shared2"])
            # Call 1 -> full view with preserved selection and query "gcp"
            self.assertIn("全部", seen[1][0])
            self.assertEqual(seen[1][1], ("x::shared1",))
            self.assertEqual(seen[1][2], "gcp")
            self.assertEqual(len(seen[1][3]), 5)
            # Call 2 -> back to recent view; `a:gcp:shared2` checked in full view stays visible & selected!
            self.assertIn("常用", seen[2][0])
            self.assertEqual(seen[2][1], ("x::shared1", "a:gcp:shared2"))
            self.assertIn("a:gcp:shared2", seen[2][3])

    def test_select_top_toggles_one_per_agent_and_respects_max_panes(self) -> None:
        cat = self._sample_catalog()
        now = time.time()
        usage = {
            "x::shared1": uh.UsageStats(20, now),
            "c::shared1": uh.UsageStats(10, now - 10),
        }
        seen_sel: list[tuple[str, ...]] = []
        responses = iter(
            [
                tui_picker.MultiSelectResult("select-top", (), "x::shared1", "foo"),
                tui_picker.MultiSelectResult("select-top", ("x::shared1", "c::shared1"), "x::shared1", ""),
                tui_picker.MultiSelectResult("accept", ("x::shared1",)),
            ]
        )

        def fake_select(page: tui_picker.PickerPage, **kwargs):
            seen_sel.append(tuple(kwargs.get("initial_selected") or ()))
            return next(responses)

        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            env = {"HOME": td, "AIPANE_STATE_DIR": str(Path(td) / "state")}
            all_launcher.run_wizard(
                env=env,
                max_panes=2,
                select_fn=fake_select,
                loader_fn=lambda **_: cat,
                usage_fn=lambda *a, **kw: usage,
            )
            self.assertEqual(seen_sel[1], ("x::shared1", "c::shared1"))
            self.assertEqual(seen_sel[2], ())

    def test_manual_entry_and_parse_manual_spec(self) -> None:
        env = {"AIPANE_AGY_LAUNCH_CMD": "aipane-agy-launch"}
        cand_a = all_launcher.parse_manual_spec("a:gcp gemini-4-neon-xhigh", env=env)
        self.assertEqual(cand_a.launch_args, ("--route=gcp", "--model", "gemini-4-neon-xhigh"))
        cand_p = all_launcher.parse_manual_spec("p ollama/llama3.3", env=env)
        self.assertEqual(cand_p.launch_args, ("--provider", "ollama", "--model", "llama3.3"))
        cand_d = all_launcher.parse_manual_spec("d deepseek-reasoner", env=env)
        self.assertTrue(cand_d.needs_dsh_patch)
        with self.assertRaises(ValueError):
            all_launcher.parse_manual_spec("a:gcp gemini-4-neon", env={"AIPANE_AGY_LAUNCH_CMD": "agy"})
        with self.assertRaises(ValueError):
            all_launcher.parse_manual_spec("z some-model", env=env)
        with self.assertRaises(ValueError):
            all_launcher.parse_manual_spec("c", env=env)

        cat = self._sample_catalog()
        responses = iter(
            [
                tui_picker.MultiSelectResult("manual", ("x::solo",), "x::solo", ""),
                tui_picker.MultiSelectResult("accept", ("x::solo", "manual:c::custom-m")),
            ]
        )
        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            run_env = {"HOME": td, "AIPANE_STATE_DIR": str(Path(td) / "state"), **env}
            chosen = all_launcher.run_wizard(
                env=run_env,
                select_fn=lambda page, **kw: next(responses),
                loader_fn=lambda **_: cat,
                usage_fn=lambda *a, **kw: {},
                prompt_manual_fn=lambda: "c custom-m",
            )
            self.assertEqual([c.model_id for c in chosen], ["solo", "custom-m"])

    def test_capacity_limit_blocks_overflow_and_refresh_preserves_state(self) -> None:
        cat = self._sample_catalog()
        loader_calls: list[bool] = []
        usage_cache_flags: list[bool] = []
        subtitles: list[str] = []

        def fake_loader(*, refresh: bool = False, **kwargs):
            loader_calls.append(refresh)
            return cat

        def fake_usage(c, *, use_cache: bool = True, **kwargs):
            usage_cache_flags.append(use_cache)
            return {"x::solo": uh.UsageStats(2, time.time())}

        responses = iter(
            [
                tui_picker.MultiSelectResult("accept", ("x::solo", "c::shared1", "a:plan:shared2")),  # 3 > 2
                tui_picker.MultiSelectResult("refresh", ("x::solo",), "c::shared1", "shared"),
            ]
        )

        def fake_select(page: tui_picker.PickerPage, **kwargs):
            subtitles.append(page.subtitle)
            try:
                return next(responses)
            except StopIteration:
                self.assertEqual(tuple(kwargs.get("initial_selected") or ()), ("x::solo",))
                self.assertEqual(kwargs.get("initial_query"), "shared")
                self.assertIn("已刷新", page.subtitle)
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            env = {"HOME": td, "AIPANE_STATE_DIR": str(Path(td) / "state")}
            with self.assertRaises(KeyboardInterrupt):
                all_launcher.run_wizard(
                    env=env,
                    max_panes=2,
                    select_fn=fake_select,
                    loader_fn=fake_loader,
                    usage_fn=fake_usage,
                )
            self.assertIn("超出", subtitles[1])
            self.assertEqual(loader_calls, [False, True])
            self.assertEqual(usage_cache_flags, [True, False])
            self.assertFalse(all_launcher.state_path(env).exists())

    def test_encode_launch_records_and_reject_control_chars(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aiall-") as td:
            c1 = mc.ModelCandidate("a:gcp:x", "a", "Antigravity", "antigravity", "m", "x", "X", launch_args=("--route=gcp", "--model", "m with space"))
            c2 = mc.ModelCandidate("d:p:f", "d", "dsh-TUI", "dsh", "p/f", "f", "F", launch_args=())
            encoded = all_launcher.encode_launch_records((c1, c2), env={"HOME": td})
            self.assertEqual(encoded, "a\x1f--route=gcp\x1f--model\x1fm with space\nd\n")

            bad = mc.ModelCandidate("x::b", "x", "Codex", "codex", "b", "b", "B", launch_args=("--model", "bad\x1farg"))
            with self.assertRaises(ValueError):
                all_launcher.encode_launch_records((bad,), env={"HOME": td})


class MultiSelectPickerTests(unittest.TestCase):
    def _page(self) -> tui_picker.PickerPage:
        return tui_picker.PickerPage(
            header_wide="Item",
            header_narrow="Item",
            rows=(
                tui_picker.PickerRow("alpha", "Alpha", "Alpha", "d1", "alpha", "Alpha"),
                tui_picker.PickerRow("beta", "Beta", "Beta", "d2", "beta", "Beta"),
                tui_picker.PickerRow("gamma", "Gamma", "Gamma", "d3", "gamma", "Gamma"),
            ),
            default_index=2,
            border_label=" Test ",
            subtitle="Pick",
            item_name="项",
        )

    def test_text_fallback_multi_select(self) -> None:
        page = self._page()
        with patch("sys.stdin", io.StringIO("\n")), patch("sys.stderr", io.StringIO()):
            res = tui_picker.select_multi_with_text(page)
            self.assertEqual(res, tui_picker.MultiSelectResult("accept", ("beta",)))

        with patch("sys.stdin", io.StringIO("\n")), patch("sys.stderr", io.StringIO()):
            res = tui_picker.select_multi_with_text(page, initial_selected=("gamma", "alpha"))
            self.assertEqual(res, tui_picker.MultiSelectResult("accept", ("gamma", "alpha")))

        with patch("sys.stdin", io.StringIO("1, 3\n")), patch("sys.stderr", io.StringIO()):
            res = tui_picker.select_multi_with_text(page)
            self.assertEqual(res, tui_picker.MultiSelectResult("accept", ("alpha", "gamma")))

        with patch("sys.stdin", io.StringIO("b\n")), patch("sys.stderr", io.StringIO()):
            res = tui_picker.select_multi_with_text(page, allow_back=True)
            self.assertEqual(res.action, "back")

        with patch("sys.stdin", io.StringIO("r\n")), patch("sys.stderr", io.StringIO()):
            res = tui_picker.select_multi_with_text(page, initial_selected=("alpha",), allow_refresh=True)
            self.assertEqual(res, tui_picker.MultiSelectResult("refresh", ("alpha",), "beta"))

        with patch("sys.stdin", io.StringIO("q\n")), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                tui_picker.select_multi_with_text(page)

    @unittest.skipUnless(shutil.which("fzf"), "fzf is required for PTY test")
    def test_fzf_multi_select_pty(self) -> None:
        harness = (
            "import json, sys; sys.path.insert(0, sys.argv[1]); import tui_picker\n"
            "cfg = json.loads(sys.argv[2])\n"
            "rows = tuple(tui_picker.PickerRow(k, k.upper(), k.upper(), k, k, k) for k in cfg['rows'])\n"
            "page = tui_picker.PickerPage('Item', 'Item', rows, cfg.get('default', 1), ' T ', 'S', item_name='项')\n"
            "try:\n"
            "  r = tui_picker.select_multi(page, initial_selected=cfg.get('init', ()), initial_query=cfg.get('query', ''), allow_back=cfg.get('back', False), allow_refresh=cfg.get('refresh', False), extra_actions=cfg.get('extra'), max_count_hint=cfg.get('max'), subtitle_template_wide=cfg.get('tpl'), subtitle_template_narrow=cfg.get('tpl'))\n"
            "  print(json.dumps({'a': r.action, 'k': list(r.keys), 'c': r.current_key, 'q': r.query}), flush=True)\n"
            "except KeyboardInterrupt:\n"
            "  raise SystemExit(130)\n"
        )

        def run_case(cfg: dict, keys: list[bytes | tuple[bytes, bytes]]) -> tuple[int, str, bytes]:
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 20, 80, 0, 0))

            def preexec() -> None:
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

            env = {**os.environ, "TERM": "xterm-256color"}
            env.pop("TMUX", None)
            proc = subprocess.Popen(
                [sys.executable, "-c", harness, str(ROOT / "lib"), json.dumps(cfg)],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=slave,
                preexec_fn=preexec,
                env=env,
            )
            os.close(slave)
            buf = b""

            def drain(duration: float, until: bytes = b"") -> None:
                nonlocal buf
                start = len(buf)
                deadline = time.monotonic() + duration
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.02)
                    if not ready:
                        continue
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    # Newer fzf sends two cursor queries at startup. A read
                    # may contain both, or split either one across chunks.
                    pending = buf[-3:] + chunk
                    buf += chunk
                    for _ in range(pending.count(b"\x1b[6n")):
                        os.write(master, b"\x1b[1;1R")
                    if until and until in buf[start:]:
                        return
                if until:
                    self.fail(f"missing picker output {until!r}: {buf[-400:]!r}")

            try:
                drain(5, until=b"Item")
                for step in keys:
                    if proc.poll() is not None:
                        break
                    key, expected = step if isinstance(step, tuple) else (step, b"")
                    os.write(master, key)
                    drain(5 if expected else 0.2, until=expected)
                drain(0.3)
                # The harness only emits a small JSON response. Bound the
                # wait before reading it, even if fzf misses the final key.
                out, _ = proc.communicate(timeout=5)
                return proc.returncode, out.decode("utf-8", errors="replace").strip(), buf
            finally:
                os.close(master)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout is not None:
                    proc.stdout.close()

        rc, out, buf = run_case(
            {"rows": ["a", "b", "c"], "tpl": "SEL=__COUNT__", "max": 1},
            [(b"\t", b"SEL=1"), (b"\t", b"SEL=2"), b"\r"],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["k"], ["a", "b"])
        self.assertIn(b"SEL=2", buf)
        self.assertIn("超出上限".encode("utf-8"), buf)

        rc, out, _ = run_case({"rows": ["a", "b", "c"], "init": ["c", "a"], "default": 2}, [b"\r"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["k"], ["c", "a"])

        rc, out, _ = run_case({"rows": ["a", "b", "c"], "back": True}, [b"b", b"\x1b", b"\x1b"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["a"], "back")

        rc, out, _ = run_case({"rows": ["a", "b", "c"], "back": True}, [b"\x03"])
        self.assertEqual(rc, 130)

        rc, out, _ = run_case({"rows": ["a", "b", "c"], "refresh": True}, [b"\t", b"\x12"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["a"], "refresh")
        self.assertEqual(parsed["k"], ["a"])
        self.assertEqual(parsed["c"], "b")

        # Extra action (Ctrl+T) preserves checked item AND current query.
        rc, out, _ = run_case(
            {"rows": ["alpha", "beta", "gamma"], "extra": {"ctrl-t": "toggle"}},
            [b"\t", b"gam", b"\x14"],
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["a"], "toggle")
        self.assertEqual(parsed["k"], ["alpha"])
        self.assertEqual(parsed["q"], "gam")

        # Pre-selecting an item OUTSIDE initial_query keeps it checked while filtering to the query!
        rc, out, _ = run_case(
            {"rows": ["alpha", "beta", "gamma"], "init": ["alpha"], "query": "gam"},
            [b"\r"],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["k"], ["alpha"])

        # Back (Esc) preserves checked items.
        rc, out, _ = run_case({"rows": ["alpha", "beta"], "back": True}, [b"\t", b"\x1b"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["a"], "back")
        self.assertEqual(parsed["k"], ["alpha"])


@unittest.skipUnless(shutil.which("tmux") and shutil.which("zsh"), "tmux and zsh required")
class AiAllEndToEndTests(unittest.TestCase):
    def test_ai_all_launches_multi_pane_and_single_pane_in_isolated_tmux(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aiall-e2e-") as td:
            tmp = Path(td)
            fake_root = tmp / "root"
            (fake_root / "lib").mkdir(parents=True)
            for rel in ("init.zsh", "lib/core.zsh", "lib/session.zsh"):
                (fake_root / rel).symlink_to(ROOT / rel)
            (fake_root / "cmd").symlink_to(ROOT / "cmd")
            mode_file = tmp / "mode"
            log_file = tmp / "calls.log"
            stub = fake_root / "lib" / "all_launcher.py"
            stub.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "mode = Path(os.environ['STUB_MODE']).read_text().strip()\n"
                "Path(os.environ['STUB_ARGS']).write_text(' '.join(sys.argv[1:]) + '\\n')\n"
                "if mode == 'cancel':\n"
                "    sys.exit(130)\n"
                "if mode == 'single':\n"
                "    print('x\\x1f--model\\x1fgpt-6.3-astra')\n"
                "elif mode == 'three':\n"
                "    print('x\\x1f--model\\x1fgpt-6.3-astra')\n"
                "    print('a\\x1f--route=gcp\\x1f--model\\x1fclaude-opus-5-5-max')\n"
                "    print('d\\x1f--patch\\x1f/tmp/my patch/p.yml')\n",
                encoding="utf-8",
            )
            args_file = tmp / "stub-args"
            sock = f"aipane-ai-all-test-{os.getpid()}"
            tmux = shutil.which("tmux")
            assert tmux is not None
            subprocess.run(
                [tmux, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "158", "-y", "32", "sleep 120"],
                check=True,
            )
            try:
                def run_in_pty(zsh_cmd: str) -> tuple[int, str]:
                    master, slave = pty.openpty()
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 158, 0, 0))

                    def preexec() -> None:
                        os.setsid()
                        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

                    env = {
                        "HOME": str(tmp),
                        "PATH": os.environ.get("PATH", ""),
                        "TERM": "xterm-256color",
                        "TMUX": f"/tmp/tmux-{os.getuid()}/{sock},{os.getpid()},0",
                        "AIPANE_STATE_DIR": str(tmp / "state"),
                        "AIPANE_NO_SESSION_ID": "1",
                        "STUB_MODE": str(mode_file),
                        "STUB_ARGS": str(args_file),
                    }
                    script = (
                        f"tmux() {{ command {tmux} -L {sock} \"$@\"; }}\n"
                        f"export AIPANE_CODEX_LAUNCH_CMD=\"printf 'CODEX:%s\\\\n' >> {log_file}; :\"\n"
                        f"export AIPANE_AGY_LAUNCH_CMD=\"sleep 120\"\n"
                        f"export AIPANE_DSH_LAUNCH_CMD=\"sleep 120\"\n"
                        f"source {fake_root}/init.zsh\n"
                        f"AIPANE_ROOT={fake_root}\n"
                        f"{zsh_cmd}\n"
                    )
                    proc = subprocess.Popen(
                        ["zsh", "-fc", script],
                        stdin=slave,
                        stdout=slave,
                        stderr=slave,
                        preexec_fn=preexec,
                        env=env,
                    )
                    os.close(slave)
                    chunks: list[bytes] = []
                    while True:
                        ready, _, _ = select.select([master], [], [], 0.05)
                        if ready:
                            try:
                                data = os.read(master, 4096)
                            except OSError:
                                break
                            if not data:
                                break
                            chunks.append(data)
                        elif proc.poll() is not None:
                            break
                    os.close(master)
                    return proc.wait(timeout=10), b"".join(chunks).decode("utf-8", errors="replace")

                # Cancel returns 130 and spawns zero windows.
                mode_file.write_text("cancel")
                rc, pty_out = run_in_pty("ai --new all")
                self.assertEqual(rc, 130, pty_out)
                wins = subprocess.check_output([tmux, "-L", sock, "list-windows", "-t", "t", "-F", "#{window_id}"], text=True).splitlines()
                self.assertEqual(len(wins), 1)

                # Three panes skip the interactive 3-pane layout prompt and record distinct commands in registry.
                mode_file.write_text("three")
                rc, pty_out = run_in_pty("ai --new all --days 7 --full --refresh --include-hidden")
                self.assertEqual(rc, 0, pty_out)
                forwarded = args_file.read_text()
                self.assertIn("--max-panes 20", forwarded)
                self.assertIn("--days 7", forwarded)
                self.assertIn("--full", forwarded)
                self.assertIn("--refresh", forwarded)
                self.assertIn("--include-hidden", forwarded)
                wins = subprocess.check_output([tmux, "-L", sock, "list-windows", "-t", "t", "-F", "#{window_id}"], text=True).splitlines()
                self.assertEqual(len(wins), 2)
                panes = subprocess.check_output([tmux, "-L", sock, "list-panes", "-t", wins[-1], "-F", "#{pane_id}"], text=True).splitlines()
                self.assertEqual(len(panes), 3)
                registry = (tmp / "state" / "registry.jsonl").read_text()
                self.assertIn("gpt-6.3-astra", registry)
                self.assertIn("--route=gcp", registry)
                self.assertIn("claude-opus-5-5-max", registry)
                self.assertIn('"tool":"d"', registry)
                self.assertIn("my\\\\ patch", registry)

                # Single pane without --new runs inline without creating a new window.
                mode_file.write_text("single")
                rc, pty_out = run_in_pty("ai all")
                self.assertEqual(rc, 0, pty_out)
                wins_after = subprocess.check_output([tmux, "-L", sock, "list-windows", "-t", "t", "-F", "#{window_id}"], text=True).splitlines()
                self.assertEqual(len(wins_after), 2)
            finally:
                subprocess.run([tmux, "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()

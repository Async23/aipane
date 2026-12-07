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


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import pi_launch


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
            self.assertEqual(by_key["aiproxy/gpt-6.2-astra"].thinking_levels, ("minimal", "low", "medium", "high", "xhigh", "max"))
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

        # 3. Non-reasoning model omits --thinking; Ctrl+R reloads newly added model from models.json.
        proc3, master3 = self.spawn_pty([])
        _read_until(master3, b"Gemini 4 Argon")
        updated_models = json.loads((self.agent / "models.json").read_text(encoding="utf-8"))
        updated_models["providers"]["aiproxy"]["models"].append({
            "id": "fresh-zero",
            "name": "Fresh Zero",
            "reasoning": False,
            "input": ["text"],
            "contextWindow": 200000,
            "maxTokens": 32768,
        })
        (self.agent / "models.json").write_text(json.dumps(updated_models), encoding="utf-8")
        updated_settings = json.loads((self.agent / "settings.json").read_text(encoding="utf-8"))
        updated_settings["enabledModels"].append("aiproxy/fresh-zero")
        (self.agent / "settings.json").write_text(json.dumps(updated_settings), encoding="utf-8")
        os.write(master3, b"\x12")  # Ctrl+R reload
        _read_until(master3, b"Fresh Zero")
        os.write(master3, b"Fresh")
        _read_until(master3, b"1/7")
        os.write(master3, b"\r")
        rc3, out3 = self._finish_pty(proc3, master3)
        self.assertEqual(rc3, 0, out3)
        self.assertEqual(
            self._extract_native(out3)["args"],
            ["--provider", "aiproxy", "--model", "fresh-zero"],
        )

    def _run_text_pty(self, args: list[str], send_line: bytes, **extra_env) -> dict:
        proc, master = self.spawn_pty(args, TERM="dumb", **extra_env)
        _read_until(master, "序号或名称".encode("utf-8"))
        os.write(master, send_line)
        rc, out = self._finish_pty(proc, master)
        self.assertEqual(rc, 0, out)
        return self._extract_native(out)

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


if __name__ == "__main__":
    unittest.main()

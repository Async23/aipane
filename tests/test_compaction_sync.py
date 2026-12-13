"""Unit and real-PTY integration tests for unified Claude + Pi compaction sync and Ctrl+O editor."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest import mock


ANSI_RE = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "lib"))
sys.path.insert(0, str(REPO_ROOT / "integrations" / "claude"))

import compaction_sync  # noqa: E402
import model_picker  # noqa: E402
import pi_launch  # noqa: E402
import tui_picker  # noqa: E402


def _set_pty_size(fd: int, rows: int = 30, cols: int = 110) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _spawn_pty_with_ctty(
    argv: list[str], *, env: dict[str, str], rows: int = 30, cols: int = 110, cwd: Path | None = None
) -> tuple[subprocess.Popen[bytes], int, int]:
    master, slave = pty.openpty()
    _set_pty_size(slave, rows, cols)

    def _attach_ctty() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        argv,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=str(cwd) if cwd else None,
        env=env,
        close_fds=True,
        preexec_fn=_attach_ctty,
    )
    return proc, master, slave


def _read_until(fd: int, needle: bytes, *, timeout: float = 8.0) -> bytes:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    tail = b""
    while needle not in ANSI_RE.sub(b"", bytes(buf)):
        remaining = max(0.05, deadline - time.monotonic())
        if time.monotonic() >= deadline:
            plain = ANSI_RE.sub(b"", bytes(buf[-4000:])).decode("utf-8", errors="replace")
            raise AssertionError(f"Timed out waiting for {needle!r}; last output:\n{plain}")
        ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
        if not ready:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        pending = tail + chunk
        for _ in range(pending.count(b"\x1b[6n")):
            os.write(fd, b"\x1b[1;1R")
        tail = pending[-8:]
        buf.extend(chunk)
    return bytes(buf)


def _seed_fixture(root: Path) -> compaction_sync.CompactionPaths:
    claude_dir = root / "claude"
    pi_dir = root / "pi"
    store_path = root / "aipane" / "compaction-windows.json"
    claude_dir.mkdir(parents=True)
    pi_dir.mkdir(parents=True)

    (claude_dir / "model-routing.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    "openrouter/claude-opus-5.5": {
                        "label": "Claude Opus 5.5 · OpenRouter",
                        "context_tokens": 1_000_000,
                        "auto_compact_window": 950_000,
                        "billing_source": "OpenRouter API",
                    },
                    "qwen3.8-max": {
                        "label": "Qwen 3.8 Max",
                        "context_tokens": 1_000_000,
                        "auto_compact_window": 950_000,
                        "billing_source": "百炼 API（北京）",
                    },
                    "openrouter/qwen4-35b-a3b": {
                        "label": "Qwen 4 35B A3B · OpenRouter",
                        "context_tokens": 1_048_576,
                        "auto_compact_window": 950_000,
                        "billing_source": "OpenRouter API",
                    },
                    "mimo-v2.6:9b": {
                        "label": "MiMo-V2.6 9B (Local)",
                        "context_tokens": 131_072,
                        "auto_compact_window": 115_000,
                        "billing_source": "本地 Ollama（免费）",
                    },
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "openrouter/claude-opus-5.5",
                "theme": "auto",
                "modelPicker": {
                    "options": [
                        {
                            "model": "openrouter/claude-opus-5.5",
                            "label": "Claude Opus 5.5 · OpenRouter",
                            "description": "上下文 1M · 压缩窗口 950K · OpenRouter 按量计费",
                        },
                        {
                            "model": "qwen3.8-max",
                            "label": "Qwen 3.8 Max",
                            "description": "上下文 1M · 压缩窗口 950K · 百炼北京",
                        },
                        {
                            "model": "openrouter/qwen4-35b-a3b",
                            "label": "Qwen 4 35B A3B · OpenRouter",
                            "description": "上下文 1M · 压缩窗口 950K · OpenRouter 按量计费",
                        },
                        {
                            "model": "mimo-v2.6:9b",
                            "label": "MiMo-V2.6 9B (Local)",
                            "description": "上下文 128K · 压缩窗口 115K · 本地 Ollama（免费）",
                        },
                    ],
                    "replaceBuiltInOptions": True,
                },
                "modelSettings": {
                    "openrouter/claude-opus-5.5": {"autoCompactWindow": 950_000},
                    "openrouter/qwen4-35b-a3b": {"autoCompactWindow": 950_000},
                    "mimo-v2.6:9b": {"autoCompactWindow": 115_000},
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    (pi_dir / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "aiproxy": {
                        "name": "CLIProxyAPI (local)",
                        "baseUrl": "http://127.0.0.1:8317/v1",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "openrouter/claude-opus-5.5",
                                "name": "Claude Opus 5.5 · OpenRouter",
                                "reasoning": True,
                                "input": ["text", "image"],
                                "contextWindow": 1_000_000,
                                "maxTokens": 128_000,
                            },
                            {
                                "id": "qwen3.8-max",
                                "name": "Qwen 3.8 Max",
                                "reasoning": True,
                                "input": ["text"],
                                "contextWindow": 1_000_000,
                                "maxTokens": 65_536,
                            },
                            {
                                "id": "openrouter/qwen4-35b-a3b",
                                "name": "Qwen 4 35B A3B · OpenRouter",
                                "reasoning": True,
                                "input": ["text"],
                                "contextWindow": 1_048_576,
                                "maxTokens": 65_536,
                            },
                            {
                                "id": "gcp/gemini-4-neon",
                                "name": "Gemini 4 Neon",
                                "reasoning": True,
                                "input": ["text", "image"],
                                "contextWindow": 1_048_576,
                                "maxTokens": 65_536,
                            },
                        ],
                    },
                    "ollama": {
                        "name": "Ollama (local)",
                        "baseUrl": "http://127.0.0.1:11434/v1",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "mimo-v2.6:9b",
                                "name": "MiMo-V2.6 9B (Local)",
                                "reasoning": False,
                                "input": ["text"],
                                "contextWindow": 131_072,
                                "maxTokens": 16_384,
                            }
                        ],
                    },
                }
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    (pi_dir / "settings.json").write_text(
        json.dumps(
            {
                "defaultProvider": "aiproxy",
                "defaultModel": "openrouter/claude-opus-5.5",
                "defaultThinkingLevel": "high",
                "enabledModels": [
                    "aiproxy/openrouter/claude-opus-5.5",
                    "aiproxy/qwen3.8-max",
                    "aiproxy/openrouter/qwen4-35b-a3b",
                    "aiproxy/gcp/gemini-4-neon",
                    "ollama/mimo-v2.6:9b",
                ],
                "compaction": {
                    "enabled": True,
                    "reserveTokens": 22_000,
                    "keepRecentTokens": 24_000,
                    "modelOverrides": {
                        "aiproxy/openrouter/claude-opus-5.5": {
                            "reserveTokens": 50_000,
                            "keepRecentTokens": 30_000,
                        },
                        "aiproxy/qwen3.8-max": {
                            "reserveTokens": 50_000,
                            "keepRecentTokens": 30_000,
                        },
                        "aiproxy/openrouter/qwen4-35b-a3b": {
                            "reserveTokens": 50_000,
                            "keepRecentTokens": 30_000,
                        },
                        "aiproxy/gcp/gemini-4-neon": {
                            "reserveTokens": 98_576,
                            "keepRecentTokens": 30_000,
                        },
                        "ollama/mimo-v2.6:9b": {
                            "reserveTokens": 20_000,
                            "keepRecentTokens": 16_000,
                        },
                    },
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    return compaction_sync.CompactionPaths(
        store_path=store_path,
        claude_dir=claude_dir,
        pi_agent_dir=pi_dir,
    )


class CompactionSyncUnitTest(unittest.TestCase):
    def test_parse_compaction_input_valid_binary_and_malformed(self):
        self.assertEqual(compaction_sync.parse_compaction_input("400k", context_tokens=1_000_000), 400_000)
        self.assertEqual(compaction_sync.parse_compaction_input("512Ki", context_tokens=1_000_000), 524_288)
        self.assertEqual(compaction_sync.parse_compaction_input("1Mi", context_tokens=1_048_576), 1_048_576)
        self.assertEqual(compaction_sync.parse_compaction_input("0.5M", context_tokens=1_000_000), 500_000)
        self.assertEqual(compaction_sync.parse_compaction_input("524,288", context_tokens=1_000_000), 524_288)
        self.assertEqual(compaction_sync.parse_compaction_input("80%", context_tokens=500_000), 400_000)
        self.assertEqual(compaction_sync.parse_compaction_input("115K", context_tokens=131_072), 115_000)
        # Binary label round-trip consistency (P2 #15).
        self.assertEqual(compaction_sync.format_window_label(524_288), "512Ki")
        self.assertEqual(compaction_sync.format_window_label(512_000), "512K")
        self.assertEqual(compaction_sync.format_window_label(1_048_576), "1Mi")
        self.assertEqual(compaction_sync.format_window_label(1_000_000), "1M")

        # Malformed commas, huge 310-digit input, out-of-range (P2 #17).
        for bad in (
            "",
            "abc",
            "50k",
            "99999",
            "1.2M",
            "0%",
            "105%",
            "400.5",
            "1,5%",
            "10,0.25k",
            "1,23",
            "9" * 310,
        ):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ValueError):
                    compaction_sync.parse_compaction_input(bad, context_tokens=1_000_000)

    def test_fzf_choice_disambiguation_and_preset_validation(self):
        self.assertEqual(
            compaction_sync._resolve_fzf_editor_choice("40", "400000\t400K ...", context_tokens=1_000_000),
            400_000,
        )
        self.assertEqual(
            compaction_sync._resolve_fzf_editor_choice("450k", "400000\t400K ...", context_tokens=1_000_000),
            450_000,
        )
        self.assertEqual(
            compaction_sync._resolve_fzf_editor_choice("80%", "400000\t400K ...", context_tokens=1_000_000),
            800_000,
        )
        # Preset cannot bypass min validation even when filtered (P2 #16).
        with self.assertRaises(ValueError):
            compaction_sync._resolve_fzf_editor_choice("98", "98304\t98.3K ...", context_tokens=114_688)

        # Out-of-range current_window is excluded from presets; context == 100k gets valid preset.
        p_small = compaction_sync.suggest_presets(114_688, 98_304)
        self.assertTrue(all(v >= 100_000 for v, _ in p_small))
        p_exact_floor = compaction_sync.suggest_presets(100_000, None)
        self.assertEqual([v for v, _ in p_exact_floor], [100_000])

    def test_description_regex_edge_cases(self):
        upd = compaction_sync._update_description_compact_label
        self.assertEqual(upd("上下文 1M · 压缩窗口 950K · 备注", 400_000), "上下文 1M · 压缩窗口 400K · 备注")
        self.assertEqual(upd("压缩窗口 950,000 tokens", 400_000), "压缩窗口 400K tokens")
        self.assertEqual(upd("压缩窗口 950 K · 备注", 400_000), "压缩窗口 400K · 备注")
        self.assertEqual(upd("压缩窗口：512Ki · 备注", 400_000), "压缩窗口：400K · 备注")
        # Percentage stays untouched instead of becoming "400K%" (P2 #18).
        self.assertEqual(upd("压缩窗口 80% · 备注", 400_000), "压缩窗口 80% · 备注")

    def test_corrupted_store_refuses_overwrite_and_preserves_extra_fields(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            paths.store_path.parent.mkdir(parents=True, exist_ok=True)
            paths.store_path.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(compaction_sync.CompactionSyncError):
                compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=paths)
            # Corrupted file must NOT be wiped.
            self.assertEqual(paths.store_path.read_text(encoding="utf-8"), "{broken json")

            # Unsupported version must also refuse to overwrite.
            paths.store_path.write_text(json.dumps({"version": 99, "models": {}}), encoding="utf-8")
            with self.assertRaises(compaction_sync.CompactionSyncError):
                compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=paths)

            # Valid store with extra top-level metadata preserves those keys (P1 #1).
            paths.store_path.write_text(
                json.dumps({"version": 1, "note": "keep-me", "models": {"qwen3.8-max": 800_000}}),
                encoding="utf-8",
            )
            compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=paths)
            saved = json.loads(paths.store_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["note"], "keep-me")
            self.assertEqual(saved["models"]["qwen3.8-max"], 800_000)
            self.assertEqual(saved["models"]["openrouter/claude-opus-5.5"], 400_000)

    def test_multifile_failure_rolls_back_earlier_writes(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            compaction_sync.bootstrap_and_sync_all(paths=paths)
            orig_store = paths.store_path.read_text(encoding="utf-8")
            orig_claude = paths.claude_settings_path.read_text(encoding="utf-8")
            orig_pi = paths.pi_settings_path.read_text(encoding="utf-8")

            real_replace = Path.replace
            pi_real = paths.pi_settings_path.resolve()

            def failing_replace(self_path: Path, target: Path):
                if target.resolve() == pi_real:
                    raise PermissionError("simulated Pi commit failure")
                return real_replace(self_path, target)

            with mock.patch.object(Path, "replace", autospec=True, side_effect=failing_replace):
                with self.assertRaises(compaction_sync.CompactionSyncError):
                    compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 450_000, paths=paths)

            # All earlier committed files must be rolled back (P1 #3).
            self.assertEqual(paths.store_path.read_text(encoding="utf-8"), orig_store)
            self.assertEqual(paths.claude_settings_path.read_text(encoding="utf-8"), orig_claude)
            self.assertEqual(paths.pi_settings_path.read_text(encoding="utf-8"), orig_pi)

    def test_concurrent_proper_lockfile_and_symlink_preservation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _seed_fixture(root)
            # Replace claude settings.json with a symlink to a managed target (P2 #13).
            managed_target = root / "managed-claude-settings.json"
            shutil.move(str(paths.claude_settings_path), str(managed_target))
            paths.claude_settings_path.symlink_to(managed_target)

            # Verify lock contention with Pi's proper-lockfile `<settings.json>.lock` dir (P1 #2).
            pi_lock = Path(str(paths.pi_settings_path.resolve()) + ".lock")
            pi_lock.mkdir(mode=0o700)
            try:
                with mock.patch.object(compaction_sync, "_LOCK_TIMEOUT_SECS", 0.1):
                    with self.assertRaises(compaction_sync.CompactionSyncError):
                        compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 450_000, paths=paths)
            finally:
                pi_lock.rmdir()

            # Legacy regular-file `.lock` leftover must not block proper-lockfile directory lock.
            legacy_lock = Path(str(paths.store_path) + ".lock")
            legacy_lock.parent.mkdir(parents=True, exist_ok=True)
            legacy_lock.write_text("", encoding="utf-8")

            # Once lock released, write succeeds AND preserves the symlink!
            compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 450_000, paths=paths)
            self.assertFalse(legacy_lock.exists())
            self.assertTrue(paths.claude_settings_path.is_symlink())
            self.assertEqual(paths.claude_settings_path.resolve(), managed_target.resolve())
            cs = json.loads(managed_target.read_text(encoding="utf-8"))
            self.assertEqual(cs["modelSettings"]["openrouter/claude-opus-5.5"]["autoCompactWindow"], 450_000)

    def test_multiprovider_pi_isolation_and_no_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            pi_models = json.loads(paths.pi_models_path.read_text(encoding="utf-8"))
            pi_models["providers"]["prov_a"] = {
                "name": "Provider A",
                "models": [{"id": "shared-m", "name": "M-A", "contextWindow": 1_000_000}],
            }
            pi_models["providers"]["prov_b"] = {
                "name": "Provider B",
                "models": [{"id": "shared-m", "name": "M-B", "contextWindow": 200_000}],
            }
            paths.pi_models_path.write_text(json.dumps(pi_models, indent=2) + "\n", encoding="utf-8")
            ps = json.loads(paths.pi_settings_path.read_text(encoding="utf-8"))
            ps["compaction"]["modelOverrides"]["prov_a/shared-m"] = {"reserveTokens": 100_000}
            ps["compaction"]["modelOverrides"]["prov_b/shared-m"] = {"reserveTokens": 35_000}
            paths.pi_settings_path.write_text(json.dumps(ps, indent=2) + "\n", encoding="utf-8")

            # Editing prov_a/shared-m stores under pi_models and never touches prov_b/shared-m (P1 #4).
            compaction_sync.set_model_compaction("shared-m", 450_000, paths=paths, pi_provider="prov_a")
            compaction_sync.sync_all(paths=paths)
            ps_after = json.loads(paths.pi_settings_path.read_text(encoding="utf-8"))
            self.assertEqual(ps_after["compaction"]["modelOverrides"]["prov_a/shared-m"]["reserveTokens"], 550_000)
            self.assertEqual(ps_after["compaction"]["modelOverrides"]["prov_b/shared-m"]["reserveTokens"], 35_000)

            # Nonexistent explicit provider must NOT fall back to other providers.
            rep = compaction_sync.set_model_compaction("shared-m", 300_000, paths=paths, pi_provider="missing_prov")
            self.assertFalse(rep.pi_settings_matched)
            self.assertTrue(rep.warnings)

    def test_bootstrap_preserves_claude_auto_top_level_and_claude_only_settings(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            cs = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
            cs["autoCompactWindow"] = 300_000
            cs["modelSettings"]["openrouter/claude-opus-5.5"] = {"autoCompactWindow": "auto"}
            cs["modelSettings"]["claude-only-model"] = {"autoCompactWindow": 400_000}
            paths.claude_settings_path.write_text(json.dumps(cs, indent=2) + "\n", encoding="utf-8")

            store, _ = compaction_sync.bootstrap_and_sync_all(paths=paths)
            cs_after = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
            # Explicit "auto" preserved! (P1 #5)
            self.assertEqual(cs_after["modelSettings"]["openrouter/claude-opus-5.5"]["autoCompactWindow"], "auto")
            self.assertNotIn("openrouter/claude-opus-5.5", store)
            # Top-level 300K respected for qwen3.8-max instead of overwritten by routing 950K!
            self.assertEqual(store["qwen3.8-max"], 300_000)
            # Claude-only model preserved at 400K!
            self.assertEqual(store["claude-only-model"], 400_000)

    def test_pi_missing_settings_created_and_default_context_128k(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            paths.pi_settings_path.unlink()
            # Add a custom Pi model that omits contextWindow (Pi default = 128000, P1 #6).
            pm = json.loads(paths.pi_models_path.read_text(encoding="utf-8"))
            pm["providers"]["aiproxy"]["models"].append({"id": "omitted-ctx", "name": "Omitted Ctx"})
            paths.pi_models_path.write_text(json.dumps(pm, indent=2) + "\n", encoding="utf-8")

            rep = compaction_sync.set_model_compaction(
                "omitted-ctx", 110_000, paths=paths, pi_provider="aiproxy", require_target="pi"
            )
            self.assertTrue(rep.pi_settings_matched)
            self.assertTrue(paths.pi_settings_path.exists())
            ps = json.loads(paths.pi_settings_path.read_text(encoding="utf-8"))
            self.assertEqual(ps["compaction"]["modelOverrides"]["aiproxy/omitted-ctx"]["reserveTokens"], 18_000)

    def test_path_collision_rejected_and_empty_env_handled(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            colliding = compaction_sync.CompactionPaths(
                store_path=paths.claude_settings_path,
                claude_dir=paths.claude_dir,
                pi_agent_dir=paths.pi_agent_dir,
            )
            with self.assertRaises(compaction_sync.CompactionSyncError):
                compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=colliding)

            same_dir = compaction_sync.CompactionPaths(
                store_path=paths.store_path,
                claude_dir=paths.claude_dir,
                pi_agent_dir=paths.claude_dir,
            )
            with self.assertRaises(compaction_sync.CompactionSyncError):
                compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=same_dir)

            # Empty CLAUDE_CONFIG_DIR falls back to HOME/.claude (P1 #9).
            resolved = compaction_sync.resolve_paths(env={"HOME": td, "CLAUDE_CONFIG_DIR": ""})
            self.assertEqual(resolved.claude_dir, Path(td) / ".claude")

    def test_cross_target_range_check_and_idempotent_changed_flag(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            # Setting same value twice reports changed=False on second call (Nit #22).
            r1 = compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=paths)
            r2 = compaction_sync.set_model_compaction("openrouter/claude-opus-5.5", 400_000, paths=paths)
            self.assertTrue(r1.claude_settings_changed)
            self.assertFalse(r2.claude_settings_changed)
            self.assertFalse(r2.pi_settings_changed)

            # < 100K skips BOTH Claude routing and settings consistently (P2 #10).
            r_small = compaction_sync.set_model_compaction("mimo-v2.6:9b", 50_000, paths=paths)
            self.assertFalse(r_small.claude_routing_matched)
            self.assertFalse(r_small.claude_settings_matched)
            self.assertTrue(r_small.pi_settings_matched)
            cr = json.loads(paths.claude_routing_path.read_text(encoding="utf-8"))
            self.assertEqual(cr["models"]["mimo-v2.6:9b"]["auto_compact_window"], 115_000)

    def test_cli_bootstrap_set_and_show(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _seed_fixture(Path(td))
            env = {
                **os.environ,
                "CLAUDE_CONFIG_DIR": str(paths.claude_dir),
                "PI_CODING_AGENT_DIR": str(paths.pi_agent_dir),
                "AIPANE_COMPACTION_CONFIG": str(paths.store_path),
            }
            cli = [sys.executable, str(REPO_ROOT / "lib" / "compaction_sync.py")]
            for args in (["bootstrap"], ["set", "openrouter/claude-opus-5.5", "400k"], ["show"]):
                proc = subprocess.run(cli + args, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            show = subprocess.run(cli + ["show"], env=env, capture_output=True, text=True, check=False)
            self.assertIn("Claude", show.stdout)
            self.assertIn("400K", show.stdout)


@unittest.skipUnless(shutil.which("fzf"), "requires fzf for real PTY integration tests")
class CompactionPickerPTYTest(unittest.TestCase):
    def test_claude_filtered_950k_edit_keeps_edited_model_selected(self):
        """P1 #7: Filtering '950K', editing Opus to 450k, and hitting Enter must launch Opus, NOT Qwen."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _seed_fixture(root)
            env = {
                **os.environ,
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(paths.claude_dir),
                "PI_CODING_AGENT_DIR": str(paths.pi_agent_dir),
                "AIPANE_COMPACTION_CONFIG": str(paths.store_path),
                "NO_COLOR": "1",
                "TERM": "xterm-256color",
            }
            env.pop("AIPANE_PICKER_NO_SOCKET", None)

            driver = (
                "import json, sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(REPO_ROOT / 'integrations' / 'claude')!r}); "
                "import model_picker; "
                f"s = json.loads(Path({str(paths.claude_settings_path)!r}).read_text()); "
                f"m = json.loads(Path({str(paths.claude_routing_path)!r}).read_text())['models']; "
                "sel = model_picker.select_model_and_effort("
                "s['modelPicker']['options'], m, 'openrouter/claude-opus-5.5', settings=s); "
                "print('SELECTED:' + sel.model)"
            )
            proc, master, slave = _spawn_pty_with_ctty([sys.executable, "-c", driver], env=env)
            try:
                _read_until(master, "压缩 950K".encode("utf-8"))
                # Filter to '950K' (matches Opus, Qwen3.8, Qwen4).
                os.write(master, b"950K")
                _read_until(master, b"3/4")
                # Edit Opus from 950K -> 450k (Opus no longer matches '950K').
                os.write(master, b"\x0f")
                _read_until(master, "调整压缩窗口".encode("utf-8"))
                os.write(master, b"450k\r")
                _read_until(master, "压缩 450K".encode("utf-8"))
                # Hit Enter immediately: must still launch Opus!
                os.write(master, b"\r")
                out = _read_until(master, b"SELECTED:openrouter/claude-opus-5.5")
                self.assertIn(b"SELECTED:openrouter/claude-opus-5.5", ANSI_RE.sub(b"", out))
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
                os.close(master)
                os.close(slave)

    def test_claude_picker_consecutive_edits_and_empty_filter_guard(self):
        for no_socket in (False, True):
            with self.subTest(no_socket=no_socket):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    paths = _seed_fixture(root)
                    env = {
                        **os.environ,
                        "HOME": str(root),
                        "CLAUDE_CONFIG_DIR": str(paths.claude_dir),
                        "PI_CODING_AGENT_DIR": str(paths.pi_agent_dir),
                        "AIPANE_COMPACTION_CONFIG": str(paths.store_path),
                        "NO_COLOR": "1",
                        "TERM": "xterm-256color",
                    }
                    if no_socket:
                        env["AIPANE_PICKER_NO_SOCKET"] = "1"
                    else:
                        env.pop("AIPANE_PICKER_NO_SOCKET", None)

                    driver = (
                        "import json, sys; from pathlib import Path; "
                        f"sys.path.insert(0, {str(REPO_ROOT / 'integrations' / 'claude')!r}); "
                        "import model_picker; "
                        f"s = json.loads(Path({str(paths.claude_settings_path)!r}).read_text()); "
                        f"m = json.loads(Path({str(paths.claude_routing_path)!r}).read_text())['models']; "
                        "sel = model_picker.select_model_and_effort("
                        "s['modelPicker']['options'], m, 'openrouter/claude-opus-5.5', settings=s); "
                        "print('SELECTED:' + sel.model)"
                    )
                    proc, master, slave = _spawn_pty_with_ctty([sys.executable, "-c", driver], env=env)
                    try:
                        _read_until(master, "压缩 950K".encode("utf-8"))
                        # Empty filter + Ctrl+O must be a safe no-op (P2 #14).
                        os.write(master, b"no_such_model_xyz")
                        _read_until(master, b"0/4")
                        os.write(master, b"\x0f")
                        time.sleep(0.2)
                        os.write(master, b"\x15")  # Ctrl+U clear query
                        _read_until(master, b"4/4")

                        # Consecutive saves: 950K -> 450K -> 700K (P2 #20).
                        os.write(master, b"\x0f")
                        _read_until(master, "调整压缩窗口".encode("utf-8"))
                        os.write(master, b"450k\r")
                        _read_until(master, "压缩 450K".encode("utf-8"))

                        os.write(master, b"\x0f")
                        _read_until(master, "当前 450K".encode("utf-8"))
                        os.write(master, b"700k\r")
                        _read_until(master, "压缩 700K".encode("utf-8"))

                        os.write(master, b"\r")
                        out = _read_until(master, b"SELECTED:openrouter/claude-opus-5.5")
                        self.assertIn(b"SELECTED:openrouter/claude-opus-5.5", ANSI_RE.sub(b"", out))
                        proc.wait(timeout=5)
                        self.assertEqual(proc.returncode, 0)
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
                            proc.wait(timeout=3)
                        os.close(master)
                        os.close(slave)

                    self.assertEqual(compaction_sync.load_store(paths.store_path)["openrouter/claude-opus-5.5"], 700_000)
                    ps = json.loads(paths.pi_settings_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        ps["compaction"]["modelOverrides"]["aiproxy/openrouter/claude-opus-5.5"]["reserveTokens"],
                        300_000,
                    )

    def test_pi_cancel_preserves_catalog_and_save_syncs_both_with_narrow_preview(self):
        """P1 #8 & P2 #19: Pi Esc cancel does NOT reload reordered catalog; narrow 44x12 shows compaction."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _seed_fixture(root)
            env = {
                **os.environ,
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(paths.claude_dir),
                "PI_CODING_AGENT_DIR": str(paths.pi_agent_dir),
                "AIPANE_COMPACTION_CONFIG": str(paths.store_path),
                "NO_COLOR": "1",
                "TERM": "xterm-256color",
            }
            env.pop("AIPANE_PICKER_NO_SOCKET", None)

            launcher = REPO_ROOT / "bin" / "aipane-pi-launch"
            driver = (
                "import os, sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(REPO_ROOT / 'lib')!r}); "
                "import pi_launch; "
                f"agent = Path({str(paths.pi_agent_dir)!r}); "
                "cat = pi_launch.load_pi_catalog(agent, environment=os.environ); "
                "init = cat.by_key()['aiproxy/openrouter/claude-opus-5.5']; "
                "chosen, _, _, _, _ = pi_launch.run_interactive_picker("
                "catalog=cat, agent_dir=agent, "
                f"launcher_script=Path({str(launcher)!r}), "
                "initial_model=init, thinking_by_model={init.key: 'high'}, "
                "thinking_lock=None, base_env=dict(os.environ)); "
                "print('SELECTED:' + chosen.key + ':' + str(chosen.compaction_window))"
            )
            # Test on 78x17 (2-line preview!) so we verify P2 #19 visibility too.
            proc, master, slave = _spawn_pty_with_ctty([sys.executable, "-c", driver], env=env, rows=17, cols=78)
            try:
                _read_until(master, "压缩 950K".encode("utf-8"))
                # Open Ctrl+O, externally reorder enabledModels while modal is open, then press Esc!
                os.write(master, b"\x0f")
                _read_until(master, "调整压缩窗口".encode("utf-8"))
                ps = json.loads(paths.pi_settings_path.read_text(encoding="utf-8"))
                ps["enabledModels"] = [
                    "aiproxy/qwen3.8-max",
                    "aiproxy/openrouter/claude-opus-5.5",
                ]
                paths.pi_settings_path.write_text(json.dumps(ps, indent=2) + "\n", encoding="utf-8")
                os.write(master, b"\x1b")
                time.sleep(0.25)

                # Now edit to 600k and confirm: catalog order still preserved AND compaction updates!
                os.write(master, b"\x0f")
                _read_until(master, "调整压缩窗口".encode("utf-8"))
                os.write(master, b"50k\r")
                _read_until(master, "不能小于 100K".encode("utf-8"))
                os.write(master, b"\x15600k\r")
                _read_until(master, "压缩 600K".encode("utf-8"))
                os.write(master, b"\r")
                out = _read_until(master, b"SELECTED:aiproxy/openrouter/claude-opus-5.5:600000")
                self.assertIn(b"SELECTED:aiproxy/openrouter/claude-opus-5.5:600000", ANSI_RE.sub(b"", out))
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
                os.close(master)
                os.close(slave)

            cs = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
            self.assertEqual(cs["modelSettings"]["openrouter/claude-opus-5.5"]["autoCompactWindow"], 600_000)

    def test_full_launchers_end_to_end_with_fake_binaries(self):
        """P2 #20: End-to-end through model-launch.py and aipane-pi-launch (--agent-dir) to final exec argv."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = _seed_fixture(root)
            fake_bin = root / ".local" / "bin"
            fake_bin.mkdir(parents=True)
            fake_claude = fake_bin / "claude"
            fake_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print('FAKE_CLAUDE_ARGV:' + json.dumps(sys.argv[1:], ensure_ascii=False))\n",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            fake_pi = fake_bin / "pi"
            fake_pi.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print('FAKE_PI_ARGV:' + json.dumps(sys.argv[1:], ensure_ascii=False))\n",
                encoding="utf-8",
            )
            fake_pi.chmod(0o755)

            env = {
                **os.environ,
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(paths.claude_dir),
                "PI_CODING_AGENT_DIR": str(root / "unused-default-pi"),
                "AIPANE_COMPACTION_CONFIG": str(paths.store_path),
                "AIPANE_PI_BIN": str(fake_pi),
                "NO_COLOR": "1",
                "TERM": "xterm-256color",
            }
            env.pop("AIPANE_PICKER_NO_SOCKET", None)

            # 1. Full Claude model-launch.py: edit Opus 950K -> 420k, verify reloaded overlay description!
            proc, master, slave = _spawn_pty_with_ctty(
                [sys.executable, str(REPO_ROOT / "integrations" / "claude" / "model-launch.py")],
                env=env,
            )
            try:
                _read_until(master, "压缩 950K".encode("utf-8"))
                os.write(master, b"\x0f")
                _read_until(master, "调整压缩窗口".encode("utf-8"))
                os.write(master, b"420k\r")
                _read_until(master, "压缩 420K".encode("utf-8"))
                os.write(master, b"\r")
                out = _read_until(master, b"FAKE_CLAUDE_ARGV:")
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
                os.close(master)
                os.close(slave)

            plain_c = ANSI_RE.sub(b"", out).decode("utf-8", errors="replace")
            argv_line = next(ln for ln in plain_c.splitlines() if "FAKE_CLAUDE_ARGV:" in ln)
            c_argv = json.loads(argv_line.split("FAKE_CLAUDE_ARGV:", 1)[1])
            self.assertIn("--model", c_argv)
            overlay = json.loads(c_argv[c_argv.index("--settings") + 1])
            opus_opt = next(o for o in overlay["modelPicker"]["options"] if o["model"] == "openrouter/claude-opus-5.5")
            self.assertIn("压缩窗口 420K", opus_opt["description"])

            # 2. Full Pi aipane-pi-launch with explicit --agent-dir overriding PI_CODING_AGENT_DIR!
            proc2, master2, slave2 = _spawn_pty_with_ctty(
                [sys.executable, str(REPO_ROOT / "bin" / "aipane-pi-launch"), "--agent-dir", str(paths.pi_agent_dir)],
                env=env,
            )
            try:
                _read_until(master2, "压缩 950K".encode("utf-8"))
                os.write(master2, b"\x0f")
                _read_until(master2, "调整压缩窗口".encode("utf-8"))
                os.write(master2, b"550k\r")
                _read_until(master2, "压缩 550K".encode("utf-8"))
                os.write(master2, b"\r")
                out2 = _read_until(master2, b"FAKE_PI_ARGV:")
                proc2.wait(timeout=5)
                self.assertEqual(proc2.returncode, 0)
            finally:
                if proc2.poll() is None:
                    proc2.terminate()
                    proc2.wait(timeout=3)
                os.close(master2)
                os.close(slave2)

            plain_p = ANSI_RE.sub(b"", out2).decode("utf-8", errors="replace")
            p_line = next(ln for ln in plain_p.splitlines() if "FAKE_PI_ARGV:" in ln)
            p_argv = json.loads(p_line.split("FAKE_PI_ARGV:", 1)[1])
            self.assertIn("openrouter/claude-opus-5.5", p_argv)
            ps = json.loads(paths.pi_settings_path.read_text(encoding="utf-8"))
            self.assertEqual(
                ps["compaction"]["modelOverrides"]["aiproxy/openrouter/claude-opus-5.5"]["reserveTokens"],
                450_000,
            )
            cs2 = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
            self.assertEqual(cs2["modelSettings"]["openrouter/claude-opus-5.5"]["autoCompactWindow"], 550_000)


if __name__ == "__main__":
    unittest.main()

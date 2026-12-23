#!/usr/bin/env python3
"""Offline unit tests for probes.py and upgrade.py (zero real network/upgrades)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import unquote


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import inventory  # noqa: E402
import probes  # noqa: E402
import upgrade  # noqa: E402


def make_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class _MockServer:
    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02),
            daemon=True,
        )
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)


class RedactionAndSemverTests(unittest.TestCase):
    def test_redact_payload_scrubs_home_keys_values_tokens_and_queries(self) -> None:
        home = "/tmp/fakeuser"
        fake_env_token = "cc-" + "sk-" + "1234567890abcdef"
        fake_flag_token = "dummy-" + "flag-value"
        fake_jwt = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".payload.sig"
        fake_sk = "sk-" + "1234567890" + "abcdefghijklmnop"
        payload = {
            "disk_free_bytes": {f"{home}/data": 12345},
            "launch_command": (
                f"env DSH_PERMISSION_MODE=danger-full-access "
                f"ANTHROPIC_AUTH_TOKEN={fake_env_token} "
                f"{home}/.local/bin/tool --token {fake_flag_token}"
            ),
            "tail": (
                f"Authorization: Bearer {fake_jwt}\n"
                "GET https://example.com/dl?token=abc123&expires=9999\n"
                f"key {fake_sk}"
            ),
        }
        out = probes.redact_payload(payload, home)
        raw = json.dumps(out)
        for leak in (home, fake_env_token, fake_flag_token, fake_jwt.split(".")[0], "abc123", "9999", fake_sk[:13]):
            self.assertNotIn(leak, raw)
        self.assertIn("~/data", out["disk_free_bytes"])
        self.assertIn("DSH_PERMISSION_MODE=danger-full-access", out["launch_command"])

    def test_semver_ordering_and_ranges(self) -> None:
        self.assertEqual(probes.compare_semver("2.1.352", "2.1.353"), -1)
        self.assertEqual(probes.compare_semver("0.3.0-rc.2", "0.3.0-rc.4"), -1)
        self.assertEqual(probes.compare_semver("0.3.0-rc.4", "0.3.0"), -1)
        self.assertFalse(probes.matches_semver_range("24.22.2", "^24.22.3 || >=26.13.1"))
        self.assertTrue(probes.matches_semver_range("24.22.3", "^24.22.3 || >=26.13.1"))
        self.assertTrue(probes.matches_semver_range("24.22.2", "^22.19 || >=24"))
        self.assertTrue(probes.is_breaking_major("1.9.0", "2.0.0"))
        self.assertFalse(probes.is_breaking_major("0.8.9", "0.9.0"))

    def test_doctor_diff_ignores_dynamic_counters(self) -> None:
        before = {
            "findings": [
                probes.normalize_doctor_finding(
                    "WARN",
                    "Antigravity suspected orphan .db shells: 29 (unlocked 0-step .db without .pb/transcript, age >= 10m): 04a4f341-8c94-478b-8354-4f68de5d557b (+24 more)",
                ),
                probes.normalize_doctor_finding(
                    "WARN",
                    "Antigravity lock telemetry (last 7d, 10 logs): database_locked=2, another_opener=1 (out of 50 new conversations)",
                ),
            ]
        }
        after_same = {
            "findings": [
                probes.normalize_doctor_finding(
                    "WARN",
                    "Antigravity suspected orphan .db shells: 31 (unlocked 0-step .db without .pb/transcript, age >= 10m): aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee (+26 more)",
                ),
                probes.normalize_doctor_finding(
                    "WARN",
                    "Antigravity lock telemetry (last 7d, 12 logs): database_locked=5, another_opener=3 (out of 60 new conversations)",
                ),
            ]
        }
        self.assertEqual(
            probes.diff_doctor_reports(before, after_same),
            {"new_fails": [], "new_warns": [], "resolved": []},
        )
        after_new = {
            "findings": after_same["findings"] + [
                probes.normalize_doctor_finding("FAIL", "~/.local/bin/codex: broken symlink"),
            ]
        }
        diff = probes.diff_doctor_reports(before, after_new)
        self.assertEqual(len(diff["new_fails"]), 1)
        self.assertEqual(diff["new_warns"], [])

        # BUG-2: brand-new WARN sharing the same path prefix must NOT be swallowed
        base_dsh = {
            "findings": [
                probes.normalize_doctor_finding(
                    "WARN",
                    "~/.dsh/profiles/dsh-tui: native loader skipped a patch; check patch target IDs",
                )
            ]
        }
        after_dsh = {
            "findings": base_dsh["findings"] + [
                probes.normalize_doctor_finding("WARN", "~/.dsh/profiles/dsh-tui: new problem"),
            ]
        }
        dsh_diff = probes.diff_doctor_reports(base_dsh, after_dsh)
        self.assertEqual(dsh_diff["new_warns"], ["~/.dsh/profiles/dsh-tui: new problem"])

    def test_find_open_sessions_ignores_desktop_app_and_prefix_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brew_codex = Path(td) / "brew" / "bin" / "codex"
            brew_codex.parent.mkdir(parents=True)
            brew_codex.write_text("#!/bin/sh\n", encoding="utf-8")
            real_codex = os.path.realpath(str(brew_codex))
            inv_tools = [
                {
                    "key": "x",
                    "argv0": "codex",
                    "entry_path": str(brew_codex),
                    "resolved_path": real_codex,
                    "default_target": None,
                },
                {
                    "key": "p",
                    "argv0": "pi",
                    "entry_path": "/opt/homebrew/bin/pi",
                    "resolved_path": "/opt/homebrew/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
                    "default_target": None,
                },
            ]
            ps_rows = [
                (100, 1, "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex --app"),
                (101, 1, "codex-code-mode-host"),
                (102, 1, "codex --resume"),
                (103, 1, f"{brew_codex} --yolo"),
                (104, 1, "node /opt/homebrew/bin/pi"),
            ]
            sessions = probes.find_open_sessions(inv_tools, ps_rows)
            by_pid = {s["pid"]: s["key"] for s in sessions}
            self.assertNotIn(100, by_pid)
            self.assertNotIn(101, by_pid)
            self.assertEqual(by_pid.get(102), "x")
            self.assertEqual(by_pid.get(103), "x")
            self.assertEqual(by_pid.get(104), "p")

    def test_check_npm_bin_symlinks_supports_pnpm_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "dsh-tui"
            pkg = prof / "node_modules" / "@scope" / "tool"
            (pkg / "bin").mkdir(parents=True)
            entry = make_exec(pkg / "bin" / "tool.js", "#!/usr/bin/env node\n")
            mp = pkg / "package.json"
            mp.write_text(json.dumps({"name": "@scope/tool", "bin": {"tool": "./bin/tool.js"}}), encoding="utf-8")
            (prof / "pnpm-workspace.yaml").write_text("packages:\n  - .\n", encoding="utf-8")
            dot_bin = prof / "node_modules" / ".bin"
            dot_bin.mkdir(parents=True)
            os.symlink(entry, dot_bin / "tool")
            res = probes.check_npm_bin_symlinks(str(mp), str(prof))
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["checked"], ["tool"])
            self.assertEqual(res["broken"], [])

    def test_smoke_command_isolates_aipane_registry(self) -> None:
        cmd = upgrade.build_smoke_command("x", "aipane-upgrade-smoke-x-1", ["/opt/homebrew/bin/codex"])
        joined = " ".join(cmd)
        self.assertIn("AIPANE_REGISTRY=/dev/null", joined)
        self.assertIn("AIPANE_NO_SESSION_ID=1", joined)
        self.assertIn("new-session", cmd)
        self.assertIn("-d", cmd)

    def test_effective_npm_registry_scoped_npmrc_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".npmrc").write_text(
                "registry=https://default.example.test/\n"
                "@scoped:registry=https://scoped.example.test/\n"
                "//scoped.example.test/:_authToken=MUST_NOT_LEAK\n",
                encoding="utf-8",
            )
            self.assertEqual(
                probes.resolve_npm_registry("plain-pkg", home_dir=home, env={}),
                "https://default.example.test",
            )
            self.assertEqual(
                probes.resolve_npm_registry("@scoped/pkg", home_dir=home, env={}),
                "https://scoped.example.test",
            )
            self.assertEqual(
                probes.resolve_npm_registry(
                    "plain-pkg",
                    home_dir=home,
                    env={"npm_config_registry": "https://env.example.test/"},
                ),
                "https://env.example.test",
            )


class MockHttpAndUpgradeFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.bin_local = self.home / ".local" / "bin"
        self.bin_brew = self.root / "brew" / "bin"
        self.caskroom = self.root / "brew" / "Caskroom"
        self.fake_repo = self.root / "repo"
        for d in (self.bin_local, self.bin_brew, self.caskroom, self.fake_repo / "cmd", self.fake_repo / "lib"):
            d.mkdir(parents=True, exist_ok=True)
        self.events: list[str] = []
        self.log_file = self.root / "events.log"
        self.search_path = os.pathsep.join([str(self.bin_local), str(self.bin_brew), "/usr/bin", "/bin"])
        doc_patch = mock.patch.object(
            probes,
            "run_aipane_doctor",
            return_value={
                "status": "ok",
                "errors": 0,
                "warnings": 0,
                "findings": [],
                "diff": {"new_fails": [], "new_warns": [], "resolved": []},
            },
        )
        doc_patch.start()
        self.addCleanup(doc_patch.stop)

        # Start redirect target server (simulates separate CDN host)
        test_case = self

        class CdnHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/pkg.tgz"):
                    rng = self.headers.get("Range")
                    if rng == "bytes=0-0":
                        self.send_response(206)
                        self.send_header("Content-Range", "bytes 0-0/123456")
                        self.send_header("Content-Length", "1")
                        self.end_headers()
                        self.wfile.write(b"x")
                        return
                    self.send_response(200)
                    self.end_headers()
                    return
                if self.path.startswith("/unpacked.tgz"):
                    # No Content-Range / no Content-Length -> fallback to unpackedSize
                    self.send_response(200)
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_HEAD(self) -> None:
                if self.path.startswith("/codex.zip"):
                    self.send_response(200)
                    self.send_header("Content-Length", "654321")
                    self.end_headers()
                    return
                if self.path.startswith("/grok-bin"):
                    self.send_response(200)
                    self.send_header("Content-Length", "987654")
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

        self.cdn = _MockServer(CdnHandler)

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, obj: dict[str, object], status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_text(self, text: str, status: int = 200) -> None:
                raw = text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_HEAD(self) -> None:
                if self.path == "/github/releases/latest":
                    self.send_response(302)
                    self.send_header("Location", "https://github.com/example/agy/releases/tag/v1.9.0")
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self) -> None:
                p = unquote(self.path)
                cdn_url = test_case.cdn.base
                if p == "/@acme/agent":
                    # Simulates install-v1+json stripping `scripts`!
                    self._send_json({
                        "name": "@acme/agent",
                        "dist-tags": {"latest": "0.9.0"},
                        "versions": {
                            "0.9.0": {
                                "name": "@acme/agent",
                                "version": "0.9.0",
                                "hasInstallScript": True,
                                "dist": {
                                    "tarball": f"{cdn_url}/pkg.tgz",
                                    "unpackedSize": 999999,
                                },
                            }
                        },
                    })
                    return
                if p == "/@acme/agent/0.9.0":
                    test_case.events.append("fetched-full-ver-meta")
                    self._send_json({
                        "name": "@acme/agent",
                        "version": "0.9.0",
                        "scripts": {"postinstall": "node ./post.js"},
                        "optionalDependencies": {"native-mod": "1.0.0"},
                        "dist": {"tarball": f"{cdn_url}/pkg.tgz", "unpackedSize": 999999},
                    })
                    return
                if p == "/@acme/fallback":
                    self._send_json({
                        "name": "@acme/fallback",
                        "dist-tags": {"latest": "1.1.0"},
                        "versions": {
                            "1.1.0": {
                                "name": "@acme/fallback",
                                "version": "1.1.0",
                                "dist": {"tarball": f"{cdn_url}/unpacked.tgz", "unpackedSize": 77777},
                            }
                        },
                    })
                    return
                if p == "/ext-pkg":
                    self._send_json({
                        "name": "ext-pkg",
                        "dist-tags": {"latest": "1.0.0"},
                        "versions": {"1.0.0": {"name": "ext-pkg", "version": "1.0.0"}},
                    })
                    return
                if p == "/@deepseek-ai/dsh":
                    self._send_json({
                        "name": "@deepseek-ai/dsh",
                        "dist-tags": {"latest": "0.3.0-rc.4"},
                        "versions": {
                            "0.3.0-rc.4": {
                                "name": "@deepseek-ai/dsh",
                                "version": "0.3.0-rc.4",
                                "engines": {"node": "^24.22.3 || >=26.13.1"},
                            }
                        },
                    })
                    return
                if p == "/@deepseek-harness-tui/dsh-tui":
                    self._send_json({
                        "name": "@deepseek-harness-tui/dsh-tui",
                        "dist-tags": {"latest": "0.21.3"},
                        "versions": {
                            "0.21.3": {
                                "name": "@deepseek-harness-tui/dsh-tui",
                                "version": "0.21.3",
                                "engines": {"node": "^22.19 || >=24"},
                            }
                        },
                    })
                    return
                if p.startswith("/brew/cask/"):
                    token = p.rsplit("/", 1)[-1].removesuffix(".json")
                    self._send_json({
                        "token": token,
                        "version": "0.180.0",
                        "url": f"{cdn_url}/codex.zip",
                        "homepage": f"https://example.test/{token}",
                    })
                    return
                if p == "/claude/latest":
                    self._send_text("2.1.353")
                    return
                if p == "/claude/stable":
                    self._send_text("2.1.352")
                    return
                if p.startswith("/claude/manifest/"):
                    self._send_json({"platforms": {"darwin-arm64": {"size": 337000000}, "linux-x64": {"size": 337000000}}})
                    return
                if p == "/grok/stable":
                    self._send_text("", status=500)
                    return
                if p == "/grok/gcs/stable":
                    self._send_text("1.0.120")
                    return
                if p == "/grok/alpha" or p == "/grok/gcs/alpha":
                    self._send_text("1.0.121")
                    return
                if p == "/kimi/latest.json":
                    self._send_json({"version": "2.11.0", "rollout": {"tier": "canary"}})
                    return
                if p == "/kimi/latest":
                    self._send_text("2.11.0")
                    return
                self.send_response(404)
                self.end_headers()

        self.api = _MockServer(ApiHandler)
        self.endpoints = {
            "npm_registry": self.api.base,
            "brew_api_cask": f"{self.api.base}/brew/cask/{{token}}.json",
            "brew_api_formula": f"{self.api.base}/brew/formula/{{token}}.json",
            "claude_latest": f"{self.api.base}/claude/latest",
            "claude_stable": f"{self.api.base}/claude/stable",
            "claude_manifest": f"{self.api.base}/claude/manifest/{{version}}",
            "grok_stable": f"{self.api.base}/grok/stable",
            "grok_alpha": f"{self.api.base}/grok/alpha",
            "grok_gcs_stable": f"{self.api.base}/grok/gcs/stable",
            "grok_gcs_alpha": f"{self.api.base}/grok/gcs/alpha",
            "grok_binary": f"{self.cdn.base}/grok-bin?v={{version}}&p={{platform}}",
            "kimi_latest_json": f"{self.api.base}/kimi/latest.json",
            "kimi_latest_text": f"{self.api.base}/kimi/latest",
            "agy_releases_latest": f"{self.api.base}/github/releases/latest",
        }

    def tearDown(self) -> None:
        self.api.close()
        self.cdn.close()
        self._tmp.cleanup()

    def test_npm_install_v1_fetches_full_meta_and_range_size_and_grok_zero_write(self) -> None:
        # Setup fake npm pkg (@acme/agent 0.8.0 -> 0.9.0)
        pkg_dir = self.home / ".local" / "lib" / "node_modules" / "@acme" / "agent"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "package.json").write_text(
            json.dumps({"name": "@acme/agent", "version": "0.8.0", "bin": {"acme": "./cli.js"}}),
            encoding="utf-8",
        )
        entry = make_exec(pkg_dir / "cli.js", "#!/usr/bin/env sh\necho 0.8.0\n")
        os.symlink(entry, self.bin_local / "acme")

        # Setup fake npm fallback pkg (unpacked-upper)
        fb_dir = self.home / ".local" / "lib" / "node_modules" / "@acme" / "fallback"
        fb_dir.mkdir(parents=True)
        (fb_dir / "package.json").write_text(json.dumps({"name": "@acme/fallback", "version": "1.0.0"}), encoding="utf-8")
        fb_entry = make_exec(fb_dir / "cli.js", "#!/usr/bin/env sh\necho 1.0.0\n")
        os.symlink(fb_entry, self.bin_local / "fb")

        # Setup fake claude (installed 2.1.353 > stable 2.1.352 -> NO downgrade/conflict!)
        claude_bin = make_exec(self.home / ".local" / "share" / "claude" / "versions" / "2.1.353", "#!/usr/bin/env sh\necho '2.1.353 (Claude Code)'\n")
        os.symlink(claude_bin, self.bin_local / "claude")

        # Setup fake grok (fail if `update --check` is ever called!)
        grok_real = make_exec(
            self.home / ".grok" / "downloads" / "grok-1.0.116",
            f"#!/usr/bin/env sh\nif [ \"$1\" = \"update\" ] && [ \"$2\" = \"--check\" ]; then echo FORBIDDEN >> {self.log_file}; exit 99; fi\nif [ \"$1\" = \"--version\" ]; then echo 'grok 1.0.116 [stable]'; exit 0; fi\n",
        )
        grok_dir = self.home / ".grok" / "bin"
        grok_dir.mkdir(parents=True)
        os.symlink(grok_real, grok_dir / "grok")
        os.symlink(grok_real, grok_dir / "agent")
        os.symlink(grok_dir / "grok", self.bin_local / "grok")

        # Setup fake kimi (rollout advisory)
        make_exec(self.bin_local / "kimi", "#!/usr/bin/env sh\necho 2.10.1\n")

        # Setup fake agy (no-redirect GitHub 302)
        make_exec(self.bin_local / "agy", "#!/usr/bin/env sh\necho 1.6.1\n")

        help_file = self.root / "help.txt"
        help_file.write_text(
            "Tools:\n"
            "  m  Acme Agent   (acme)\n"
            "  f  Fallback     (fb)\n"
            "  c  Claude Code  (claude)\n"
            "  g  Grok         (grok)\n"
            "  k  Kimi Code    (kimi)\n"
            "  a  Antigravity  (agy)\n",
            encoding="utf-8",
        )

        rc, payload, _ = upgrade.execute(
            ["check", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
            npm_registry_override=self.api.base,
        )
        self.assertEqual(rc, 0)
        assert payload is not None
        by_k = {t["key"]: t for t in payload["tools"]}

        # install-v1+json stripped scripts -> full version meta fetched dynamically!
        self.assertIn("fetched-full-ver-meta", self.events)
        m = by_k["m"]
        self.assertEqual(m["network"]["estimated_bytes"], 123456)
        self.assertEqual(m["network"]["size_basis"], "exact")
        self.assertIn("--include=optional", m["planned_command"])
        self.assertIn("--ignore-scripts=false", m["planned_command"])
        self.assertIn("--allow-scripts=@acme/agent,native-mod", m["planned_command"])

        # Fallback unpackedSize
        f = by_k["f"]
        self.assertEqual(f["network"]["estimated_bytes"], 77777)
        self.assertEqual(f["network"]["size_basis"], "unpacked-upper")

        # Claude 2.1.353 > stable 2.1.352 -> up-to-date, zero conflict!
        c = by_k["c"]
        self.assertEqual(c["action"], "up-to-date")
        self.assertEqual(c["status"], "已是最新")
        self.assertEqual(c["gates"], [])

        # Grok GCS fallback + zero-write (never called `grok update --check`)
        self.assertFalse(self.log_file.exists())
        g = by_k["g"]
        self.assertEqual(g["versions"]["candidate"], "1.0.120")
        self.assertEqual(g["network"]["estimated_bytes"], 987654)
        self.assertTrue(any("agent->" in ev for ev in g["verify"]["evidence"]))

        # Kimi staged rollout advisory & non-interactive --yes flag
        k = by_k["k"]
        self.assertEqual(k["versions"]["candidate"], "2.11.0")
        self.assertIn("staged-rollout", k["advisories"])
        self.assertIn("--yes", k["planned_command"])

        # Agy no-redirect 302
        a = by_k["a"]
        self.assertEqual(a["versions"]["candidate"], "1.9.0")
        self.assertEqual(a["release_url"], "https://github.com/example/agy/releases/tag/v1.9.0")

        # Batch cumulative size reflects exact pending downloads (123456 + 77777 + 987654)
        self.assertEqual(payload["batch_estimated_bytes"], 123456 + 77777 + 987654)

    def test_dsh_coupling_conflict_gate(self) -> None:
        # Active dsh 0.2.2-rc.5
        dsh_real = self.home / ".local" / "share" / "dsh-releases" / "0.2.2-rc.5" / "node_modules" / "@deepseek-ai" / "dsh"
        dsh_real.mkdir(parents=True)
        (dsh_real / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2-rc.5"}), encoding="utf-8")
        dsh_bin = make_exec(dsh_real / "lib" / "bin.js", "#!/usr/bin/env sh\necho 0.2.2-rc.5\n")
        os.symlink(dsh_bin, self.bin_local / "dsh")

        # Stale sibling copy 0.2.1-rc.2 + sibling web profile
        stale = self.home / ".dsh" / "profiles" / "node_modules" / "@deepseek-ai" / "dsh"
        stale.mkdir(parents=True)
        (stale / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.1-rc.2"}), encoding="utf-8")
        web_prof = self.home / ".dsh" / "profiles" / "web"
        web_prof.mkdir(parents=True)
        (web_prof / "package.json").write_text(json.dumps({"name": "dsh-profile-web"}), encoding="utf-8")

        # dsh-tui profile with pnpm-workspace.yaml & contract.d.ts
        tui_prof = self.home / ".dsh" / "profiles" / "dsh-tui"
        tui_pkg = tui_prof / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
        (tui_pkg / "lib" / "types" / "dsh-adapter").mkdir(parents=True)
        (tui_pkg / "package.json").write_text(
            json.dumps({"name": "@deepseek-harness-tui/dsh-tui", "version": "0.21.3", "engines": {"node": "^22.19 || >=24"}}),
            encoding="utf-8",
        )
        (tui_pkg / "lib" / "types" / "dsh-adapter" / "contract.d.ts").write_text(
            'export declare const UPSTREAM_VALIDATED_VERSION = "0.3.0-rc.2";\n'
            'export declare const UPSTREAM_VALIDATED_VERSIONS: readonly ["0.2.2-rc.5", "0.3.0-rc.2"];\n',
            encoding="utf-8",
        )
        (tui_prof / "pnpm-workspace.yaml").write_text(
            "allowBuilds:\n  esbuild: false\nminimumReleaseAgeExclude:\n  - '@deepseek-harness-tui/dsh-tui@0.21.3'\n",
            encoding="utf-8",
        )
        tui_bin = make_exec(tui_pkg / "bin" / "dsh-tui.js", "#!/usr/bin/env sh\necho 0.21.3\n")
        os.symlink(tui_bin, self.bin_local / "dsh-tui")

        # Fake node 24.22.2 (fails dsh 0.3.0-rc.4 ^24.22.3)
        make_exec(self.bin_local / "node", "#!/usr/bin/env sh\necho v24.22.2\n")

        help_file = self.root / "help-d.txt"
        help_file.write_text("Tools:\n  d  dsh-TUI  (dsh-tui)\n", encoding="utf-8")

        rc, payload, _ = upgrade.execute(
            ["check", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
            npm_registry_override=self.api.base,
        )
        self.assertEqual(rc, 0)
        assert payload is not None
        d = payload["tools"][0]
        # Polish-1: already-latest dsh-tui with validated active dsh surfaces advisory, NOT hard gate
        self.assertEqual(d["coupling"]["status"], "ok")
        self.assertIn("coupling-upstream-conflict", d["advisories"])
        self.assertNotIn("coupling-conflict", d["gates"])
        self.assertEqual(d["action"], "up-to-date")
        self.assertEqual(d["planned_command"][0], "pnpm")
        self.assertIn("web", d["coupling"]["details"]["sibling_profiles"])
        self.assertEqual(d["coupling"]["details"]["stale_dsh_copies"][0]["version"], "0.2.1-rc.2")

        # Hard-gate when active dsh is NOT in validated set
        (tui_pkg / "lib" / "types" / "dsh-adapter" / "contract.d.ts").write_text(
            'export declare const UPSTREAM_VALIDATED_VERSION = "0.2.0-rc.1";\n'
            'export declare const UPSTREAM_VALIDATED_VERSIONS: readonly ["0.2.0-rc.1"];\n',
            encoding="utf-8",
        )
        rc_bad, payload_bad, _ = upgrade.execute(
            ["check", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
            npm_registry_override=self.api.base,
        )
        self.assertEqual(rc_bad, 0)
        assert payload_bad is not None
        d_bad = payload_bad["tools"][0]
        self.assertEqual(d_bad["coupling"]["status"], "conflict")
        self.assertIn("coupling-conflict", d_bad["gates"])
        self.assertEqual(d_bad["status"], "已拦截")

        # BUG-3: verify mode resets action to "verified" with gates=[]
        dot_bin = tui_prof / "node_modules" / ".bin"
        dot_bin.mkdir(parents=True)
        os.symlink(tui_bin, dot_bin / "dsh-tui")
        rc_ver, payload_ver, _ = upgrade.execute(
            ["verify", "--only", "d", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
            npm_registry_override=self.api.base,
        )
        self.assertEqual(rc_ver, 0)
        assert payload_ver is not None
        dv = payload_ver["tools"][0]
        self.assertEqual(dv["action"], "verified")
        self.assertEqual(dv["gates"], [])
        self.assertEqual(dv["verify"]["native_check"]["status"], "ok")

    def test_claude_default_channel_cross_track_gate(self) -> None:
        claude_bin = make_exec(
            self.home / ".local" / "share" / "claude" / "versions" / "2.1.353",
            "#!/usr/bin/env sh\necho '2.1.353 (Claude Code)'\n",
        )
        os.symlink(claude_bin, self.bin_local / "claude")
        help_file = self.root / "help-c.txt"
        help_file.write_text("Tools:\n  c  Claude Code  (claude)\n", encoding="utf-8")
        # No ~/.claude/settings.json channel -> defaults to latest; requesting --channel stable must gate cross-track
        rc, payload, _ = upgrade.execute(
            ["check", "--channel", "stable", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc, 0)
        assert payload is not None
        c = payload["tools"][0]
        self.assertIn("cross-track", c["gates"])
        self.assertEqual(c["status"], "已拦截")

    @unittest.skipUnless(shutil.which("git"), "git required")
    def test_pi_local_dirty_advisory_vs_git_dirty_gate_and_offline_skip_trap(self) -> None:
        # Setup fake Pi npm package at 1.0.0
        pi_pkg = self.root / "brew" / "lib" / "node_modules" / "@earendil-works" / "pi-coding-agent"
        pi_pkg.mkdir(parents=True)
        (pi_pkg / "package.json").write_text(
            json.dumps({"name": "@earendil-works/pi-coding-agent", "version": "1.0.0"}),
            encoding="utf-8",
        )
        ext_npm = self.home / ".pi" / "agent" / "npm" / "node_modules" / "ext-pkg"
        ext_npm.mkdir(parents=True)
        (ext_npm / "package.json").write_text(json.dumps({"name": "ext-pkg", "version": "1.0.0"}), encoding="utf-8")

        # Local dirty repo (must be advisory ONLY!)
        local_repo = self.root / "local-ext"
        local_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=local_repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=local_repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=local_repo, check=True)
        (local_repo / "package.json").write_text(json.dumps({"name": "local-ext", "version": "0.1.0"}), encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=local_repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=local_repo, check=True)
        (local_repo / "dirty.txt").write_text("wip\n", encoding="utf-8")

        # Mode file switches fake `pi list` / `pi update` behavior
        pi_mode = self.root / "pi-mode"
        pi_mode.write_text("local-clean", encoding="utf-8")
        pi_log = self.root / "pi.log"
        pi_script = f"""#!/usr/bin/env sh
MODE="$(cat {pi_mode})"
if [ "$1" = "--version" ]; then echo 1.0.0; exit 0; fi
if [ "$1" = "list" ]; then
  echo "User packages:"
  echo "  npm:ext-pkg"
  echo "    {ext_npm}"
  echo "  {local_repo}"
  echo "    {local_repo}"
  if [ "$MODE" = "git-dirty" ]; then
    echo "  git:github.com/example/ext"
    echo "    {local_repo}"
  fi
  exit 0
fi
if [ "$1" = "update" ]; then
  echo "$@" >> {pi_log}
  if [ "$MODE" = "offline-skip" ]; then
    echo "Skipped package updates (offline mode)"
    exit 0
  fi
  exit 0
fi
"""
        pi_entry = make_exec(pi_pkg / "dist" / "cli.js", pi_script)
        os.symlink(pi_entry, self.bin_brew / "pi")

        # Serve @earendil-works/pi-coding-agent at 1.0.0
        with mock.patch.object(
            probes,
            "fetch_npm_package",
            side_effect=lambda name, registry, timeout=8.0: {
                "ok": True,
                "url": f"{registry}/{name}",
                "final_host": "127.0.0.1",
                "data": {"dist-tags": {"latest": "1.0.0"}, "versions": {"1.0.0": {"name": name, "version": "1.0.0"}}},
            },
        ):
            help_file = self.root / "help-p.txt"
            help_file.write_text("Tools:\n  p  Pi  (pi)\n", encoding="utf-8")

            # 1. Local dirty repo -> advisory ONLY, verified-noop-via-registry!
            rc, payload, _ = upgrade.execute(
                ["apply", "--smoke", "none", "--json"],
                help_text_path=str(help_file),
                search_path=self.search_path,
                home=str(self.home),
                brew_caskroom=str(self.caskroom),
                repo_root=str(self.fake_repo),
                no_git=True,
                no_process_scan=True,
                endpoints=self.endpoints,
            )
            self.assertEqual(rc, 0)
            assert payload is not None
            p = payload["tools"][0]
            self.assertIn("ext-local-dirty", p["advisories"])
            self.assertNotIn("ext-git-dirty", p["gates"])
            self.assertIn("verified-noop-via-registry", p["verify"]["evidence"])
            self.assertFalse(pi_log.exists())

            # 2. --force-extensions + offline-skip exit 0 trap -> exit 3, blocked!
            pi_mode.write_text("offline-skip", encoding="utf-8")
            rc2, payload2, _ = upgrade.execute(
                ["apply", "--force-extensions", "--smoke", "none", "--json"],
                help_text_path=str(help_file),
                search_path=self.search_path,
                home=str(self.home),
                brew_caskroom=str(self.caskroom),
                repo_root=str(self.fake_repo),
                no_git=True,
                no_process_scan=True,
                endpoints=self.endpoints,
            )
            self.assertEqual(rc2, 3)
            assert payload2 is not None
            p2 = payload2["tools"][0]
            self.assertTrue(p2["extensions"]["offline_skipped"])
            self.assertEqual(p2["status"], "已拦截")
            self.assertIn("offline-skipped", p2["gates"])
            self.assertIn("update --extensions --no-approve", pi_log.read_text())

            # 3. git: dirty repo -> hard gate ext-git-dirty!
            pi_mode.write_text("git-dirty", encoding="utf-8")
            rc3, payload3, _ = upgrade.execute(
                ["apply", "--smoke", "none", "--json"],
                help_text_path=str(help_file),
                search_path=self.search_path,
                home=str(self.home),
                brew_caskroom=str(self.caskroom),
                repo_root=str(self.fake_repo),
                no_git=True,
                no_process_scan=True,
                endpoints=self.endpoints,
            )
            self.assertEqual(rc3, 3)
            assert payload3 is not None
            self.assertIn("ext-git-dirty", payload3["tools"][0]["gates"])
            # Polish-2: repo has no @{u} tracking branch -> advisory ext-git-no-upstream & git_ahead=None
            self.assertIn("ext-git-no-upstream", payload3["tools"][0]["advisories"])
            git_rows = [r for r in payload3["tools"][0]["extensions"]["packages"] if r["kind"] == "git"]
            self.assertIsNone(git_rows[0]["git_ahead"])
            self.assertTrue(git_rows[0].get("git_upstream_missing"))

    def test_lock_domain_serialization_toctou_and_timeout_killpg(self) -> None:
        # Two fake homebrew casks sharing lock_domain="homebrew"
        intervals_file = self.root / "brew-intervals.log"
        fake_brew = make_exec(
            self.bin_brew / "brew",
            f"""#!/usr/bin/env python3
from pathlib import Path
import sys, time
if sys.argv[1] == "upgrade":
    tok = sys.argv[-1]
    with open({str(intervals_file)!r}, "a") as fh:
        fh.write(f"START {{tok}} {{time.monotonic():.4f}}\\n")
    time.sleep(0.25)
    target = Path({str(self.caskroom)!r}) / tok / "0.179.0" / "bin" / tok
    target.write_text("#!/usr/bin/env sh\\necho 0.180.0\\n", encoding="utf-8")
    with open({str(intervals_file)!r}, "a") as fh:
        fh.write(f"END {{tok}} {{time.monotonic():.4f}}\\n")
    sys.exit(0)
sys.exit(1)
""",
        )
        del fake_brew
        for tok in ("cask-a", "cask-b"):
            b = make_exec(self.caskroom / tok / "0.179.0" / "bin" / tok, "#!/usr/bin/env sh\necho 0.179.0\n")
            os.symlink(b, self.bin_brew / tok)

        help_file = self.root / "help-brew.txt"
        help_file.write_text("Tools:\n  a  CaskA  (cask-a)\n  b  CaskB  (cask-b)\n", encoding="utf-8")

        # 1. TOCTOU --expect blocks cask-a, runs cask-b
        rc, payload, _ = upgrade.execute(
            ["apply", "--expect", "a=0.999.0", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc, 3)
        assert payload is not None
        by_k = {t["key"]: t for t in payload["tools"]}
        self.assertIn("plan-drift", by_k["a"]["gates"])
        self.assertEqual(by_k["b"]["status"], "已升级")
        self.assertEqual(by_k["b"]["versions"]["final"], "0.180.0")

        # 2. Both run concurrently -> lock_domain serializes them (zero overlap!)
        # Reset cask-b back to 0.179.0 so both casks require upgrading in this batch.
        (self.caskroom / "cask-b" / "0.179.0" / "bin" / "cask-b").write_text(
            "#!/usr/bin/env sh\necho 0.179.0\n",
            encoding="utf-8",
        )
        intervals_file.unlink(missing_ok=True)
        rc2, payload2, _ = upgrade.execute(
            ["apply", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc2, 0)
        lines = intervals_file.read_text().strip().splitlines()
        self.assertEqual(len(lines), 4)
        # First must END before second STARTs
        self.assertTrue(lines[0].startswith("START "))
        self.assertTrue(lines[1].startswith("END "))
        self.assertTrue(lines[2].startswith("START "))
        self.assertTrue(lines[3].startswith("END "))

        # 3. Malformed --plan exits 2 with empty stdout
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "upgrade.py"), "apply", "--plan", "-"],
            input="{not-json",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")

        # 4. Timeout killpg kills background child process
        pid_file = self.root / "child.pid"
        sleeper = make_exec(
            self.root / "sleeper.sh",
            f"#!/usr/bin/env sh\nsleep 30 &\necho $! > {pid_file}\nwait\n",
        )
        rc_t, _, err_t, timed_out = upgrade.run_managed_cmd([str(sleeper)], timeout=0.3)
        self.assertTrue(timed_out)
        self.assertNotEqual(rc_t, 0)
        self.assertIn("process group killed", err_t)
        time.sleep(0.2)
        if pid_file.is_file():
            child_pid = int(pid_file.read_text().strip())
            alive = True
            try:
                os.kill(child_pid, 0)
            except OSError:
                alive = False
            self.assertFalse(alive, f"orphan child pid {child_pid} still alive after killpg")

    def test_offline_check_exits_3_and_plan_stdin_roundtrip(self) -> None:
        make_exec(self.bin_local / "kimi", "#!/usr/bin/env sh\necho 2.10.1\n")
        help_file = self.root / "help-k.txt"
        help_file.write_text("Tools:\n  k  Kimi Code  (kimi)\n", encoding="utf-8")

        rc, payload, _ = upgrade.execute(
            ["check", "--offline", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc, 3)
        assert payload is not None
        self.assertEqual(payload["mode"], "offline")
        self.assertFalse(payload["ok"])
        self.assertIn("offline-skipped", payload["tools"][0]["gates"])

        # Valid --plan - read once from stdin
        plan_json = json.dumps({"tools": [{"key": "k", "versions": {"candidate": "9.9.9"}}]})
        with mock.patch.object(sys, "stdin", io.StringIO(plan_json)):
            exp = upgrade._load_plan_expectations("-")
        self.assertEqual(exp, {"k": "9.9.9"})

    def test_self_ancestor_gated_by_default(self) -> None:
        make_exec(self.bin_local / "agy", "#!/usr/bin/env sh\necho 1.6.1\n")
        help_file = self.root / "help-a.txt"
        help_file.write_text("Tools:\n  a  Antigravity  (agy)\n", encoding="utf-8")
        # Patch collect_process_table so agy looks like our parent
        fake_ps = [(os.getppid(), 1, "agy --session")]
        with mock.patch.object(inventory, "collect_process_table", return_value=fake_ps):
            inv = inventory.run_inventory(
                help_text_path=str(help_file),
                search_path=self.search_path,
                brew_caskroom=str(self.caskroom),
                home=str(self.home),
                repo_root=str(self.fake_repo),
                no_git=True,
                process_table=fake_ps,
                redact=False,
            )
        self.assertTrue(inv["tools"][0]["is_self_ancestor"])
        rec = probes.probe_single_tool(
            inv["tools"][0],
            home_dir=self.home,
            search_path=self.search_path,
            node_versions={},
            proxy_vars=[],
            pre=False,
            channel=None,
            offline=False,
            timeout=5.0,
            confirm_above_bytes=None,
            endpoints=self.endpoints,
            npm_registry_override=None,
        )
        self.assertEqual(rec["action"], "self-upgrade-last")
        self.assertEqual(rec["status"], "已拦截")
        self.assertIn("self-ancestor", rec["gates"])

    def test_homebrew_stale_index_triggers_single_brew_update_and_retry(self) -> None:
        state_file = self.root / "brew-updated"
        log_file = self.root / "brew-calls.log"
        make_exec(
            self.bin_brew / "brew",
            f"""#!/usr/bin/env python3
from pathlib import Path
import os, sys
log = Path({str(log_file)!r})
state = Path({str(state_file)!r})
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
with log.open("a", encoding="utf-8") as fh:
    fh.write(f"{{cmd}} {{' '.join(sys.argv[2:])}} NO_AUTO={{os.environ.get('HOMEBREW_NO_AUTO_UPDATE', '')}}\\n")
if cmd == "update":
    if os.environ.get("HOMEBREW_NO_AUTO_UPDATE"):
        sys.stderr.write("HOMEBREW_NO_AUTO_UPDATE should be unset during brew update\\n")
        sys.exit(2)
    state.write_text("1", encoding="utf-8")
    print("Updated Homebrew")
    sys.exit(0)
if cmd == "upgrade":
    tok = sys.argv[-1]
    if not state.exists():
        print(f"Warning: Not upgrading {{tok}}, the latest version is already installed")
        sys.exit(0)
    target = Path({str(self.caskroom)!r}) / tok / "0.179.0" / "bin" / tok
    target.write_text("#!/usr/bin/env sh\\necho 0.180.0\\n", encoding="utf-8")
    print(f"Upgraded {{tok}} to 0.180.0")
    sys.exit(0)
sys.exit(1)
""",
        )
        for tok in ("cask-a", "cask-b"):
            b = make_exec(self.caskroom / tok / "0.179.0" / "bin" / tok, "#!/usr/bin/env sh\necho 0.179.0\n")
            os.symlink(b, self.bin_brew / tok)

        help_file = self.root / "help-brew-stale.txt"
        help_file.write_text("Tools:\n  a  CaskA  (cask-a)\n  b  CaskB  (cask-b)\n", encoding="utf-8")

        rc, payload, _ = upgrade.execute(
            ["apply", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc, 0)
        assert payload is not None
        by_k = {t["key"]: t for t in payload["tools"]}
        self.assertEqual(by_k["a"]["status"], "已升级")
        self.assertEqual(by_k["a"]["versions"]["final"], "0.180.0")
        self.assertEqual(by_k["b"]["status"], "已升级")
        self.assertEqual(by_k["b"]["versions"]["final"], "0.180.0")

        calls = log_file.read_text(encoding="utf-8").splitlines()
        update_calls = [line for line in calls if line.startswith("update ")]
        self.assertEqual(len(update_calls), 1)
        self.assertTrue(
            any(
                "refreshed Homebrew index via brew update and retried" in ev
                for t in payload["tools"]
                for ev in t["verify"]["evidence"]
            )
        )

    def test_post_upgrade_unchanged_version_fails_and_keeps_sessions_unstale(self) -> None:
        make_exec(
            self.bin_brew / "brew",
            """#!/usr/bin/env sh
if [ "$1" = "update" ]; then
  echo "Already up-to-date."
  exit 0
fi
if [ "$1" = "upgrade" ]; then
  echo "Warning: Not upgrading codex, the latest version is already installed"
  exit 0
fi
exit 1
""",
        )
        b = make_exec(self.caskroom / "codex" / "0.179.0" / "bin" / "codex", "#!/usr/bin/env sh\necho 0.179.0\n")
        os.symlink(b, self.bin_brew / "codex")
        help_file = self.root / "help-codex-noop.txt"
        help_file.write_text("Tools:\n  x  Codex  (codex)\n", encoding="utf-8")

        fake_ps = [(4242, 1, f"{self.bin_brew / 'codex'} --resume")]
        with mock.patch.object(inventory, "collect_process_table", return_value=fake_ps):
            rc, payload, _ = upgrade.execute(
                ["apply", "--smoke", "none", "--json"],
                help_text_path=str(help_file),
                search_path=self.search_path,
                home=str(self.home),
                brew_caskroom=str(self.caskroom),
                repo_root=str(self.fake_repo),
                no_git=True,
                no_process_scan=False,
                endpoints=self.endpoints,
            )
        self.assertEqual(rc, 1)
        assert payload is not None
        x = payload["tools"][0]
        self.assertEqual(x["status"], "失败")
        self.assertEqual(x["action"], "verify-failed")
        self.assertEqual(x["versions"]["final"], "0.179.0")
        self.assertTrue(any("unchanged" in r for r in x["reasons"]))
        self.assertEqual(len(payload["open_sessions"]), 1)
        self.assertFalse(payload["open_sessions"][0]["stale"])

    def test_kimi_upgrade_passes_yes_and_handles_success_rollout_and_manual_noop(self) -> None:
        kimi_ver = self.root / "kimi-ver"
        kimi_mode = self.root / "kimi-mode"
        kimi_args_log = self.root / "kimi-args.log"
        kimi_ver.write_text("2.10.1", encoding="utf-8")
        kimi_mode.write_text("upgrade", encoding="utf-8")
        make_exec(
            self.bin_local / "kimi",
            f"""#!/usr/bin/env sh
if [ "$1" = "--version" ]; then
  cat {kimi_ver}
  exit 0
fi
if [ "$1" = "upgrade" ]; then
  echo "$@" >> {kimi_args_log}
  MODE="$(cat {kimi_mode})"
  if [ "$2" != "--yes" ]; then
    echo "A newer version of @moonshot-ai/kimi-code is available (2.10.1 -> 2.11.0)."
    echo "To update manually, run: curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash"
    exit 0
  fi
  if [ "$MODE" = "upgrade" ]; then
    printf "2.11.0\\n" > {kimi_ver}
    echo "Updated @moonshot-ai/kimi-code to 2.11.0."
    exit 0
  fi
  if [ "$MODE" = "rollout-hold" ]; then
    echo "Kimi Code is already up to date (v2.10.1)."
    exit 0
  fi
  if [ "$MODE" = "manual-noop" ]; then
    echo "A newer version of @moonshot-ai/kimi-code is available (2.10.1 -> 2.11.0)."
    echo "To update manually, run: curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash"
    exit 0
  fi
fi
exit 1
""",
        )
        help_file = self.root / "help-kimi-apply.txt"
        help_file.write_text("Tools:\n  k  Kimi Code  (kimi)\n", encoding="utf-8")

        # 1. Normal upgrade succeeds with --yes
        rc1, p1, _ = upgrade.execute(
            ["apply", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc1, 0)
        assert p1 is not None
        self.assertEqual(p1["tools"][0]["status"], "已升级")
        self.assertEqual(p1["tools"][0]["versions"]["final"], "2.11.0")
        self.assertIn("upgrade --yes", kimi_args_log.read_text(encoding="utf-8"))

        # 2. Rollout hold keeps version at 2.10.1 -> exit 3, gated staged-rollout (never 已升级)
        kimi_ver.write_text("2.10.1", encoding="utf-8")
        kimi_mode.write_text("rollout-hold", encoding="utf-8")
        rc2, p2, _ = upgrade.execute(
            ["apply", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc2, 3)
        assert p2 is not None
        self.assertEqual(p2["tools"][0]["status"], "已拦截")
        self.assertIn("staged-rollout", p2["tools"][0]["gates"])
        self.assertEqual(p2["tools"][0]["versions"]["final"], "2.10.1")

        # 3. Manual-only hint without installing -> exit 1, 失败
        kimi_ver.write_text("2.10.1", encoding="utf-8")
        kimi_mode.write_text("manual-noop", encoding="utf-8")
        rc3, p3, _ = upgrade.execute(
            ["apply", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc3, 1)
        assert p3 is not None
        self.assertEqual(p3["tools"][0]["status"], "失败")
        self.assertEqual(p3["tools"][0]["action"], "verify-failed")

    def test_post_upgrade_dual_path_mismatch_fails_verification(self) -> None:
        # Realistic wrapper-manual + default_target topology (mirrors claude-window -> claude)
        (self.fake_repo / "cmd" / "pane.zsh").write_text(
            "Tools:\n  c  Claude Code  (${AIPANE_CLAUDE_LAUNCH_CMD})\n",
            encoding="utf-8",
        )
        (self.fake_repo / "lib" / "core.zsh").write_text(
            'typeset -g AIPANE_CLAUDE_LAUNCH_CMD="${AIPANE_CLAUDE_LAUNCH_CMD:-claude}"\n',
            encoding="utf-8",
        )
        ver_file = self.root / "claude-real-ver"
        ver_file.write_text("2.1.352", encoding="utf-8")
        native_claude = make_exec(
            self.home / ".local" / "share" / "claude" / "versions" / "2.1.352",
            f"""#!/usr/bin/env sh
if [ "$1" = "--version" ]; then
  echo "$(cat {ver_file}) (Claude Code)"
  exit 0
fi
if [ "$1" = "update" ]; then
  printf "2.1.353\\n" > {ver_file}
  echo "Updated to 2.1.353"
  exit 0
fi
exit 1
""",
        )
        os.symlink(native_claude, self.bin_local / "claude")
        # Python wrapper keeps reporting stale 2.1.352 even after underlying binary upgrades to 2.1.353
        make_exec(
            self.bin_local / "claude-window",
            "#!/usr/bin/env python3\nimport sys\nif '--version' in sys.argv:\n    print('2.1.352 (Claude Code)')\n",
        )
        help_file = self.root / "help-wrap-mismatch.txt"
        help_file.write_text("Tools:\n  c  Claude Code  (claude-window)\n", encoding="utf-8")

        rc, payload, _ = upgrade.execute(
            ["apply", "--smoke", "none", "--json"],
            help_text_path=str(help_file),
            search_path=self.search_path,
            home=str(self.home),
            brew_caskroom=str(self.caskroom),
            repo_root=str(self.fake_repo),
            no_git=True,
            no_process_scan=True,
            endpoints=self.endpoints,
        )
        self.assertEqual(rc, 1)
        assert payload is not None
        c = payload["tools"][0]
        self.assertEqual(c["status"], "失败")
        self.assertEqual(c["action"], "verify-failed")
        self.assertFalse(c["versions"]["consistent"])
        self.assertEqual(c["versions"]["resolved_check"], "2.1.353")
        self.assertEqual(c["versions"]["launch_check"], "2.1.352")
        self.assertTrue(any("dual-path version mismatch" in r for r in c["reasons"]))


if __name__ == "__main__":
    unittest.main()

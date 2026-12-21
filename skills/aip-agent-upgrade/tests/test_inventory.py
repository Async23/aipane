#!/usr/bin/env python3
"""Offline unit tests and live help-format contract tests for inventory.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = SKILL_DIR / "scripts" / "inventory.py"
REPO_ROOT = SKILL_DIR.parents[1]

sys.path.insert(0, str(SCRIPT_PATH.parent))
import inventory  # noqa: E402


def make_executable(path: Path, content: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


SAMPLE_HELP = """Usage:
  ai [--new|-n] [--layout|-l <layout>] <tools_string> [tool_args...]

Tools:
  c  Claude Code   ({home}/.local/bin/claude-window --dangerously-skip-permissions)
  x  Codex         (codex --yolo)
  d  dsh-TUI       (env DSH_PERMISSION_MODE=danger-full-access {home}/.config/aipane/dsh-launch)
  p  Pi            (pi)
  m  MiniMax Code  (mcode)
  z  Missing Tool  (nonexistent-cli --flag)

Notes:
  Single-tool calls run in the current pane unless --new or --layout is used.
"""


class ParseHelpTests(unittest.TestCase):
    def test_parse_valid_help(self) -> None:
        text = SAMPLE_HELP.format(home="/fake/home")
        tools = inventory.parse_help_text(text)
        self.assertEqual([t["key"] for t in tools], ["c", "x", "d", "p", "m", "z"])
        self.assertEqual(tools[2]["label"], "dsh-TUI")
        self.assertEqual(
            tools[2]["launch_command"],
            "env DSH_PERMISSION_MODE=danger-full-access /fake/home/.config/aipane/dsh-launch",
        )

    def test_parse_missing_tools_section_raises(self) -> None:
        with self.assertRaises(inventory.InventoryError):
            inventory.parse_help_text("Usage:\n  ai <tools>\n")

    def test_parse_malformed_tool_line_fails_closed(self) -> None:
        bad = "Usage:\n\nTools:\n  c  Claude Code   (claude)\n  broken line without parens\n\nNotes:\n"
        with self.assertRaises(inventory.InventoryError):
            inventory.parse_help_text(bad)

    def test_extract_argv0_strips_env_and_assignments(self) -> None:
        argv0, rest, warns = inventory.extract_argv0(
            "env -u FOO BAR=1 BAZ='a b' /usr/local/bin/kimi --auto"
        )
        self.assertEqual(argv0, "/usr/local/bin/kimi")
        self.assertEqual(rest, ["--auto"])
        self.assertEqual(warns, [])

        argv0_b, rest_b, _ = inventory.extract_argv0("FOO=1 BAR=2 mcode --version")
        self.assertEqual(argv0_b, "mcode")
        self.assertEqual(rest_b, ["--version"])


class FilterToolsTests(unittest.TestCase):
    def test_filter_by_key_tool_string_label_argv0_and_default(self) -> None:
        tools = [
            {"key": "c", "label": "Claude Code", "launch_command": "/bin/claude-window"},
            {"key": "x", "label": "Codex", "launch_command": "codex --yolo"},
            {"key": "p", "label": "Pi", "launch_command": "/bin/aipane-pi-launch"},
        ]
        defaults = {"c": "claude", "x": "codex", "p": "pi"}

        sel, unmatched = inventory.filter_tools(tools, "cx", defaults)
        self.assertEqual([t["key"] for t in sel], ["c", "x"])
        self.assertEqual(unmatched, [])

        sel2, unmatched2 = inventory.filter_tools(tools, "claude,Pi,unknown-xyz", defaults)
        self.assertEqual([t["key"] for t in sel2], ["c", "p"])
        self.assertEqual(unmatched2, ["unknown-xyz"])


class InventoryEndToEndFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin_local = self.home / ".local" / "bin"
        self.bin_brew = self.root / "brew" / "bin"
        self.bin_extra = self.root / "extra" / "bin"
        self.caskroom = self.root / "brew" / "Caskroom"
        for d in (self.bin_local, self.bin_brew, self.bin_extra, self.caskroom):
            d.mkdir(parents=True, exist_ok=True)

        # Fake repo root with cmd/pane.zsh + lib/core.zsh for default CLI mapping
        self.fake_repo = self.root / "repo"
        (self.fake_repo / "cmd").mkdir(parents=True)
        (self.fake_repo / "lib").mkdir(parents=True)
        (self.fake_repo / "cmd" / "pane.zsh").write_text(
            "Tools:\n"
            "  c  Claude Code   (${AIPANE_CLAUDE_LAUNCH_CMD})\n"
            "  x  Codex         (${AIPANE_CODEX_LAUNCH_CMD})\n"
            "  d  dsh-TUI       (${AIPANE_DSH_LAUNCH_CMD})\n"
            "  p  Pi            (${AIPANE_PI_LAUNCH_CMD})\n"
            "  m  MiniMax Code  (${AIPANE_MCODE_LAUNCH_CMD})\n",
            encoding="utf-8",
        )
        (self.fake_repo / "lib" / "core.zsh").write_text(
            'typeset -g AIPANE_CLAUDE_LAUNCH_CMD="${AIPANE_CLAUDE_LAUNCH_CMD:-claude --dangerously-skip-permissions}"\n'
            'typeset -g AIPANE_CODEX_LAUNCH_CMD="${AIPANE_CODEX_LAUNCH_CMD:-codex --yolo}"\n'
            'typeset -g AIPANE_DSH_LAUNCH_CMD="${AIPANE_DSH_LAUNCH_CMD:-dsh-tui}"\n'
            'typeset -g AIPANE_PI_LAUNCH_CMD="${AIPANE_PI_LAUNCH_CMD:-pi}"\n'
            'typeset -g AIPANE_MCODE_LAUNCH_CMD="${AIPANE_MCODE_LAUNCH_CMD:-mcode}"\n',
            encoding="utf-8",
        )

        # 1. Claude: Python wrapper + native binary + Homebrew Desktop Cask shadow
        make_executable(self.bin_local / "claude-window", "#!/usr/bin/env python3\nprint('wrap')\n")
        native_claude = make_executable(
            self.home / ".local" / "share" / "claude" / "versions" / "2.1.340",
            b"\xcf\xfa\xed\xfeELF-binary",
        )
        os.symlink(native_claude, self.bin_local / "claude")
        (self.caskroom / "claude").mkdir()

        # 2. Codex: Homebrew cask + extra PATH shadow
        cask_codex = make_executable(
            self.caskroom / "codex" / "0.174.0" / "bin" / "codex",
            b"\xcf\xfa\xed\xfeCODEX",
        )
        os.symlink(cask_codex, self.bin_brew / "codex")
        make_executable(self.bin_extra / "codex", b"\xcf\xfa\xed\xfeSHADOW")

        # 3. dsh-TUI: POSIX sh wrapper -> symlink -> npm profile package
        dsh_pkg = self.home / ".dsh" / "profiles" / "dsh-tui" / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
        dsh_pkg.mkdir(parents=True)
        (dsh_pkg / "package.json").write_text(
            json.dumps({"name": "@deepseek-harness-tui/dsh-tui", "version": "0.20.2"}),
            encoding="utf-8",
        )
        dsh_entry = make_executable(dsh_pkg / "bin" / "dsh-tui.js", "#!/usr/bin/env node\n")
        os.symlink(dsh_entry, self.bin_local / "dsh-tui")
        make_executable(
            self.home / ".config" / "aipane" / "dsh-launch",
            "#!/bin/sh\nexport FOO=1\nexec dsh-tui \"$@\"\n",
        )

        # 4. Pi: POSIX sh wrapper -> brew symlink -> npm scoped package
        pi_pkg = self.root / "brew" / "lib" / "node_modules" / "@earendil-works" / "pi-coding-agent"
        pi_pkg.mkdir(parents=True)
        (pi_pkg / "package.json").write_text(
            json.dumps({"name": "@earendil-works/pi-coding-agent", "version": "1.8.0"}),
            encoding="utf-8",
        )
        pi_entry = make_executable(pi_pkg / "dist" / "cli.js", "#!/usr/bin/env node\n")
        os.symlink(pi_entry, self.bin_brew / "pi")
        make_executable(
            self.bin_local / "pi",
            f"#!/bin/sh\nunset ANTHROPIC_API_KEY\nexec {self.bin_brew / 'pi'} \"$@\"\n",
        )

        # 5. mcode: npm custom prefix ~/.local
        mcode_pkg = self.home / ".local" / "lib" / "node_modules" / "@minimax-ai" / "code"
        mcode_pkg.mkdir(parents=True)
        (mcode_pkg / "package.json").write_text(
            json.dumps({"name": "@minimax-ai/code", "version": "0.8.5"}),
            encoding="utf-8",
        )
        mcode_entry = make_executable(mcode_pkg / "cli.js", "#!/usr/bin/env node\n")
        os.symlink(mcode_entry, self.bin_local / "mcode")

        self.help_file = self.root / "ai-help.txt"
        self.help_file.write_text(SAMPLE_HELP.format(home=self.home), encoding="utf-8")
        self.search_path = os.pathsep.join(
            [str(self.bin_local), str(self.bin_brew), str(self.bin_extra)]
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(SCRIPT_PATH),
            "--help-text",
            str(self.help_file),
            "--path",
            self.search_path,
            "--brew-caskroom",
            str(self.caskroom),
            "--home",
            str(self.home),
            "--repo-root",
            str(self.fake_repo),
            "--no-git",
            "--no-process-scan",
            "--json",
        ]
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(cmd, capture_output=True, text=True, check=False)

    def test_full_fixture_inventory_and_redaction(self) -> None:
        proc = self.run_cli()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Constructive $HOME redaction: personal home path must never appear in stdout
        self.assertNotIn(str(self.home), proc.stdout)

        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["source"], "help-text")
        self.assertEqual(data["total_discovered"], 6)
        by_key = {item["key"]: item for item in data["tools"]}

        # Claude wrapper + default_target + Homebrew Desktop Cask shadow
        c = by_key["c"]
        self.assertEqual(c["resolution"], "wrapper-manual")
        self.assertTrue(c["via_wrapper"])
        self.assertEqual(c["default_target"]["resolved_path"], "~/.local/share/claude/versions/2.1.340")
        self.assertEqual(len(c["default_target"]["shadows"]), 1)
        self.assertEqual(c["default_target"]["shadows"][0]["kind"], "homebrew-cask")
        self.assertEqual(c["default_target"]["shadows"][0]["name"], "claude")

        # Codex Homebrew Cask + PATH shadow
        x = by_key["x"]
        self.assertEqual(x["resolution"], "binary")
        self.assertEqual(x["origin"]["kind"], "homebrew-cask")
        self.assertEqual(x["origin"]["package"], "codex")
        self.assertEqual(x["origin"]["version_hint"], "0.174.0")
        self.assertEqual(len(x["shadows"]), 1)
        self.assertEqual(x["shadows"][0]["kind"], "path")

        # dsh-TUI unwrapped through POSIX sh exec
        d = by_key["d"]
        self.assertTrue(d["via_wrapper"])
        self.assertEqual(d["resolution"], "package-entrypoint")
        self.assertEqual(d["origin"]["kind"], "npm")
        self.assertEqual(d["origin"]["package"], "@deepseek-harness-tui/dsh-tui")
        self.assertEqual(d["origin"]["version_hint"], "0.20.2")
        self.assertEqual(d["origin"]["prefix"], "~/.dsh/profiles/dsh-tui")

        # Pi unwrapped through ~/.local/bin/pi POSIX sh wrapper -> brew npm
        p = by_key["p"]
        self.assertTrue(p["via_wrapper"])
        self.assertEqual(p["resolution"], "package-entrypoint")
        self.assertEqual(p["origin"]["kind"], "npm")
        self.assertEqual(p["origin"]["package"], "@earendil-works/pi-coding-agent")
        self.assertEqual(p["origin"]["version_hint"], "1.8.0")

        # mcode npm under custom prefix ~/.local
        m = by_key["m"]
        self.assertEqual(m["resolution"], "package-entrypoint")
        self.assertEqual(m["origin"]["kind"], "npm")
        self.assertEqual(m["origin"]["package"], "@minimax-ai/code")
        self.assertEqual(m["origin"]["prefix"], "~/.local")
        self.assertEqual(m["origin"]["version_hint"], "0.8.5")

        # Missing tool
        z = by_key["z"]
        self.assertEqual(z["resolution"], "missing")
        self.assertIsNone(z["resolved_path"])

    def test_only_filter_and_human_mode(self) -> None:
        proc = self.run_cli(["--only", "claude,m,bogus"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual([t["key"] for t in data["tools"]], ["c", "m"])
        self.assertEqual(data["unmatched_filters"], ["bogus"])

        proc_human = self.run_cli(["--only", "x,m", "--human"])
        self.assertEqual(proc_human.returncode, 0, proc_human.stderr)
        self.assertIn("Codex", proc_human.stdout)
        self.assertIn("@minimax-ai/code", proc_human.stdout)

    def test_malformed_help_exits_2_with_empty_stdout(self) -> None:
        bad_help = self.root / "bad.txt"
        bad_help.write_text("Tools:\n  not-valid-line\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--help-text", str(bad_help)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("inventory:", proc.stderr)

    @unittest.skipUnless(shutil.which("git"), "git required for dirty-source test")
    def test_dirty_source_repo_vs_unrelated_file_in_multi_tool_repo(self) -> None:
        # Dedicated source checkout with uncommitted edit -> dirty-source
        src_repo = self.root / "custom-agent-src"
        src_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=src_repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=src_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=src_repo, check=True)
        bin_file = make_executable(src_repo / "bin" / "custom-agent", b"\xcf\xfa\xed\xfeBIN")
        extra_file = src_repo / "patch.txt"
        extra_file.write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=src_repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=src_repo, check=True)
        extra_file.write_text("v2-local-patch\n", encoding="utf-8")

        origin = inventory.classify_origin(str(bin_file))
        self.assertEqual(
            inventory.detect_local_delta(str(bin_file), str(bin_file), origin, self.home, skip_git=False),
            "dirty-source",
        )

        # Multi-tool repo (has cmd/pane.zsh) with unrelated dirty file -> none for clean wrapper
        multi_repo = self.root / "multi-repo"
        (multi_repo / "cmd").mkdir(parents=True)
        (multi_repo / "cmd" / "pane.zsh").write_text("# pane\n", encoding="utf-8")
        clean_wrap = make_executable(multi_repo / "bin" / "wrap", "#!/usr/bin/env python3\n")
        unrelated = multi_repo / "other.txt"
        unrelated.write_text("clean\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=multi_repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=multi_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=multi_repo, check=True)
        subprocess.run(["git", "add", "."], cwd=multi_repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=multi_repo, check=True)
        unrelated.write_text("modified\n", encoding="utf-8")

        wrap_origin = inventory.classify_origin(str(clean_wrap))
        self.assertEqual(
            inventory.detect_local_delta(str(clean_wrap), str(clean_wrap), wrap_origin, self.home, skip_git=False),
            "none",
        )

    def test_matches_ancestor_catches_two_char_pi_and_ignores_sh_su(self) -> None:
        self.assertTrue(inventory.matches_ancestor(["pi --no-color"], ["pi"]))
        self.assertTrue(inventory.matches_ancestor(["/opt/homebrew/bin/pi"], ["pi"]))
        self.assertTrue(inventory.matches_ancestor(["node /opt/homebrew/bin/pi"], ["pi"]))
        self.assertFalse(inventory.matches_ancestor(["sh -c echo"], ["sh"]))
        self.assertFalse(inventory.matches_ancestor(["su - root"], ["su"]))
        self.assertFalse(inventory.matches_ancestor(["echo pi-other"], ["pi"]))

    def test_run_inventory_in_process_and_collect_process_table(self) -> None:
        ppid = os.getppid()
        fake_ps = [(ppid, 1, "pi --interactive")]
        payload = inventory.run_inventory(
            help_text_path=str(self.help_file),
            search_path=self.search_path,
            brew_caskroom=str(self.caskroom),
            home=str(self.home),
            repo_root=str(self.fake_repo),
            no_git=True,
            process_table=fake_ps,
            only="p",
            redact=True,
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["tools"]), 1)
        self.assertTrue(payload["tools"][0]["is_self_ancestor"])
        self.assertEqual(inventory.collect_process_table(skip=True), [])


class LivePaneHelpContractTest(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("zsh") and (REPO_ROOT / "init.zsh").is_file(),
        "zsh and repo init.zsh required",
    )
    def test_repo_ai_help_parses_without_drift(self) -> None:
        proc = subprocess.run(
            ["zsh", "-fc", f'source "{REPO_ROOT / "init.zsh"}"; ai --help'],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tools = inventory.parse_help_text(proc.stdout)
        self.assertGreaterEqual(len(tools), 8)
        defaults = inventory.discover_default_argv0_map(REPO_ROOT)
        for tool in tools:
            self.assertIn(tool["key"], defaults)


if __name__ == "__main__":
    unittest.main()

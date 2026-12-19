import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from session_fixtures import write_jsonl


ROOT = Path(__file__).resolve().parents[1]
COMMAND = ROOT / "bin/aipane-resume"
INIT = ROOT / "init.zsh"
TOOLS = {"x": "CODEX", "c": "CLAUDE", "d": "DSH", "g": "GROK",
         "p": "PI", "k": "KIMI", "a": "AGY", "m": "MCODE"}
EXACT_ID_FLAGS = {"x": "resume", "c": "--resume", "d": "--resume", "g": "--resume",
                  "p": "--session", "k": "--session", "a": "--conversation", "m": "--session"}
NATIVE_PICKER_FLAGS = {"x": "resume", "c": "--resume", "p": "--resume",
                       "k": "--session", "m": "--session"}
RESUME_FORMS = ("-r",)
SID = "aa11aa11-1111-4111-8111-111111111111"
OTHER = "bb22bb22-2222-4222-8222-222222222222"


class ManualResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cwd = self.root / "project with spaces"
        self.cwd.mkdir()
        self.env = dict(os.environ, HOME=str(self.root), TERM="dumb", TMUX="", TMUX_PANE="",
                        GROK_HOME=str(self.root / ".grok"), DSH_TUI_SESSION_ROOT=str(self.root / "dsh-store"),
                        AIPANE_STATE_DIR=str(self.root / "state"))
        capture = "import json,sys; print(json.dumps(sys.argv[1:]))"
        for key, name in TOOLS.items():
            self.env[f"AIPANE_{name}_LAUNCH_CMD"] = shlex.join([sys.executable, "-c", capture, key])

    def run_air(self, *args, answer=""):
        return subprocess.run([str(COMMAND), *args], cwd=self.cwd, env=self.env,
                              input=answer, capture_output=True, text=True, timeout=10)

    def test_exact_ids_go_through_each_configured_launcher_as_one_argument(self):
        flags = {"x": "resume", "c": "--resume", "d": "--resume", "g": "--resume",
                 "p": "--session", "k": "--session", "a": "--conversation", "m": "--session"}
        for key, flag in flags.items():
            with self.subTest(key=key):
                sid = "opaque id ' with $ punctuation"
                result = self.run_air(key, sid)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), [key, flag, sid])

    def test_native_pickers_omit_the_id(self):
        for key, flag in {"x": "resume", "c": "--resume", "p": "--resume",
                          "k": "--session", "m": "--session"}.items():
            with self.subTest(key=key):
                result = self.run_air(key)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), [key, flag])

    def test_usage_cannot_become_a_new_launch(self):
        help_result = self.run_air("--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("m MiniMax Code", help_result.stdout)
        for args in [(), ("dx",), ("d", ""), ("x", "--last"), ("m", "--last"), ("x", "one", "two")]:
            with self.subTest(args=args):
                result = self.run_air(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_dsh_scopes_by_header_and_cancels_without_launching(self):
        store = Path(self.env["DSH_TUI_SESSION_ROOT"])
        for sid, cwd, origin in [(SID, self.cwd, "user"), (OTHER, self.root, "user"), ("child", self.cwd, "subagent")]:
            write_jsonl(store / "workspace" / sid / "session.v4.jsonl", [
                {"type": "session", "id": sid, "cwd": str(cwd), "origin": origin},
                {"type": "user/message", "data": {"source": {"kind": "user"}, "content": "chosen title"}},
            ])
        cancelled = self.run_air("d", answer="q\n")
        self.assertEqual(cancelled.returncode, 130, cancelled.stderr)
        self.assertEqual(cancelled.stdout, "")
        self.assertNotIn(OTHER, cancelled.stderr)
        self.assertNotIn("child", cancelled.stderr)
        result = self.run_air("d", answer="chosen title\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["d", "--resume", SID])

    def test_grok_uses_native_workspace_and_renamed_title(self):
        sessions = Path(self.env["GROK_HOME"]) / "sessions"
        for sid, cwd in [(SID, self.cwd), (OTHER, self.root)]:
            path = write_jsonl(sessions / "workspace" / sid / "updates.jsonl", [])
            (path.parent / "summary.json").write_text(json.dumps({
                "info": {"cwd": str(cwd)}, "generated_title": "renamed conversation",
            }))
        result = self.run_air("g", answer="renamed\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(OTHER, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["g", "--resume", SID])

    def test_antigravity_only_offers_local_resumable_cli_conversations(self):
        cli = self.root / ".gemini/antigravity-cli"
        (cli / "conversations").mkdir(parents=True)
        (cli / "cache").mkdir()
        index = {}
        for sid, surface in [(SID, "antigravity-cli"), (OTHER, "antigravity")]:
            (cli / "conversations" / f"{sid}.pb").write_bytes(b"trajectory")
            index[sid] = {"summary": {"Title": surface, "AppDataDir": surface,
                                      "WorkspaceURIs": [self.cwd.as_uri()]}}
        (cli / "cache/conversation_metadata.json").write_text(json.dumps({"conversations": index}))
        result = self.run_air("a", answer="1\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(OTHER, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["a", "--conversation", SID])

    def test_empty_workspace_never_resumes_latest(self):
        for key in ("d", "g", "a"):
            with self.subTest(key=key):
                result = self.run_air(key)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(str(self.cwd), result.stderr)
                self.assertEqual(result.stdout, "")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is unavailable")
    def test_agent_owns_the_foreground_terminal_in_tmux(self):
        report = self.root / "foreground"
        probe = ("import os,sys; from pathlib import Path; "
                 "Path(sys.argv[1]).write_text(str(os.getpid() == os.tcgetpgrp(0)))")
        self.env["AIPANE_CODEX_LAUNCH_CMD"] = shlex.join([sys.executable, "-c", probe, str(report)])
        tmux = ["tmux", "-S", str(self.root / "tmux.sock")]
        subprocess.run([*tmux, "-f", "/dev/null", "new-session", "-d", "-s", "air", "zsh", "-f"],
                       env=self.env, check=True, capture_output=True)
        self.addCleanup(subprocess.run, [*tmux, "kill-server"], env=self.env, capture_output=True)
        subprocess.run([*tmux, "send-keys", "-t", "air:", "-l", shlex.join([str(COMMAND), "x", SID])],
                       env=self.env, check=True)
        subprocess.run([*tmux, "send-keys", "-t", "air:", "Enter"], env=self.env, check=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if report.is_file() and report.read_text():
                break
            time.sleep(0.03)
        self.assertEqual(report.read_text(), "True")


class AiResumeSubcommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cwd = self.root / "project with spaces"
        self.cwd.mkdir()
        self.env = dict(os.environ, HOME=str(self.root), TERM="dumb", TMUX="", TMUX_PANE="",
                        GROK_HOME=str(self.root / ".grok"), DSH_TUI_SESSION_ROOT=str(self.root / "dsh-store"),
                        AIPANE_STATE_DIR=str(self.root / "state"), AIPANE_NO_SESSION_ID="1")
        for key in ("_AIPANE_INIT_VERSION", "_AIPANE_INIT_LOADED", "_AIPANE_CORE_VERSION", "_AIPANE_SESSION_VERSION"):
            self.env.pop(key, None)
        capture = "import json,sys; print(json.dumps(sys.argv[1:]))"
        for key, name in TOOLS.items():
            self.env[f"AIPANE_{name}_LAUNCH_CMD"] = shlex.join([sys.executable, "-c", capture, key])

    def run_ai(self, *args, answer="", env=None):
        return subprocess.run(
            ["zsh", "-fc", 'source "$1"; shift; ai "$@"', "ai-test", str(INIT), *args],
            cwd=self.cwd,
            env=self.env if env is None else env,
            input=answer,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def _seed_dsh_sessions(self):
        store = Path(self.env["DSH_TUI_SESSION_ROOT"])
        for sid, cwd, origin in [(SID, self.cwd, "user"), (OTHER, self.root, "user"), ("child", self.cwd, "subagent")]:
            write_jsonl(store / "workspace" / sid / "session.v4.jsonl", [
                {"type": "session", "id": sid, "cwd": str(cwd), "origin": origin},
                {"type": "user/message", "data": {"source": {"kind": "user"}, "content": "chosen title"}},
            ])

    def _seed_grok_sessions(self):
        sessions = Path(self.env["GROK_HOME"]) / "sessions"
        for sid, cwd in [(SID, self.cwd), (OTHER, self.root)]:
            path = write_jsonl(sessions / "workspace" / sid / "updates.jsonl", [])
            (path.parent / "summary.json").write_text(json.dumps({
                "info": {"cwd": str(cwd)}, "generated_title": "renamed conversation",
            }))

    def _seed_antigravity_sessions(self):
        cli = self.root / ".gemini/antigravity-cli"
        (cli / "conversations").mkdir(parents=True, exist_ok=True)
        (cli / "cache").mkdir(exist_ok=True)
        index = {}
        for sid, surface in [(SID, "antigravity-cli"), (OTHER, "antigravity")]:
            (cli / "conversations" / f"{sid}.pb").write_bytes(b"trajectory")
            index[sid] = {"summary": {"Title": surface, "AppDataDir": surface,
                                      "WorkspaceURIs": [self.cwd.as_uri()]}}
        (cli / "cache/conversation_metadata.json").write_text(json.dumps({"conversations": index}))

    def test_exact_ids_go_through_each_configured_launcher_as_one_argument(self):
        sid = "opaque id ' with $ punctuation"
        for sub in RESUME_FORMS:
            for key, flag in EXACT_ID_FLAGS.items():
                with self.subTest(sub=sub, key=key):
                    result = self.run_ai(sub, key, sid)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), [key, flag, sid])

    def test_native_pickers_omit_the_id(self):
        for sub in RESUME_FORMS:
            for key, flag in NATIVE_PICKER_FLAGS.items():
                with self.subTest(sub=sub, key=key):
                    result = self.run_ai(sub, key)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), [key, flag])

    def test_dsh_scopes_by_header_and_cancels_without_launching(self):
        self._seed_dsh_sessions()
        for sub in RESUME_FORMS:
            with self.subTest(sub=sub):
                cancelled = self.run_ai(sub, "d", answer="q\n")
                self.assertEqual(cancelled.returncode, 130, cancelled.stderr)
                self.assertEqual(cancelled.stdout, "")
                self.assertNotIn(OTHER, cancelled.stderr)
                self.assertNotIn("child", cancelled.stderr)
                result = self.run_ai(sub, "d", answer="chosen title\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), ["d", "--resume", SID])

    def test_grok_uses_native_workspace_and_renamed_title(self):
        self._seed_grok_sessions()
        for sub in RESUME_FORMS:
            with self.subTest(sub=sub):
                cancelled = self.run_ai(sub, "g", answer="q\n")
                self.assertEqual(cancelled.returncode, 130, cancelled.stderr)
                self.assertEqual(cancelled.stdout, "")
                self.assertNotIn(OTHER, cancelled.stderr)
                result = self.run_ai(sub, "g", answer="renamed\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(OTHER, result.stderr)
                self.assertEqual(json.loads(result.stdout), ["g", "--resume", SID])

    def test_antigravity_only_offers_local_resumable_cli_conversations(self):
        self._seed_antigravity_sessions()
        for sub in RESUME_FORMS:
            with self.subTest(sub=sub):
                cancelled = self.run_ai(sub, "a", answer="q\n")
                self.assertEqual(cancelled.returncode, 130, cancelled.stderr)
                self.assertEqual(cancelled.stdout, "")
                self.assertNotIn(OTHER, cancelled.stderr)
                result = self.run_ai(sub, "a", answer="1\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(OTHER, result.stderr)
                self.assertEqual(json.loads(result.stdout), ["a", "--conversation", SID])

    def test_occupied_antigravity_session_is_marked_and_blocked_even_with_an_explicit_id(self):
        self._seed_antigravity_sessions()
        lock = self.root / ".gemini/antigravity-cli/presence" / f"{SID}.lock"
        lock.parent.mkdir()
        with lock.open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            preview = self.run_ai("-r", "a", answer="q\n")
            self.assertEqual(preview.returncode, 130)
            self.assertIn("已打开", preview.stderr)
            for args in [("-r", "a"), ("-r", "a", SID)]:
                with self.subTest(args=args):
                    result = self.run_ai(*args, answer="1\n")
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("已打开", result.stderr)
                    self.assertEqual(result.stdout, "")
            air = subprocess.run([str(COMMAND), "a", SID], cwd=self.cwd, env=self.env,
                                 capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(air.returncode, 1, air.stderr)
            self.assertEqual(air.stdout, "")

        # Native agy leaves presence files behind after releasing their locks.
        result = self.run_ai("-r", "a", answer="1\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("已打开", result.stderr)
        self.assertEqual(json.loads(result.stdout), ["a", "--conversation", SID])

    def test_empty_workspace_never_resumes_latest(self):
        for sub in RESUME_FORMS:
            for key in ("d", "g", "a"):
                with self.subTest(sub=sub, key=key):
                    result = self.run_ai(sub, key)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(str(self.cwd), result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_help_and_invalid_usage_never_launch_a_fresh_session(self):
        for sub in RESUME_FORMS:
            for flag in ("--help", "-h"):
                with self.subTest(sub=sub, flag=flag):
                    result = self.run_ai(sub, flag)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("ai [--new|-n] -r <tool> [session-id]", result.stdout)
                    self.assertNotIn("resume|r", result.stdout)
                    self.assertEqual(result.stderr, "")

        invalid_cases = [
            ("-r",),
            ("-r", "dx"),
            ("-r", "d", ""),
            ("-r", "d", "   "),
            ("-r", "d", "bad\nid"),
            ("-r", "x", "--last"),
            ("-r", "m", "--last"),
            ("-r", "x", "one", "two"),
            ("-r", "-r", "x"),
            ("-r", "--unknown", "x"),
            ("--unknown", "-r", "x"),
            ("-r", "--layout", "rows", "x"),
            ("-l", "rows", "-r", "x"),
            ("--layout", "rows", "-r", "x", SID),
            ("-r", "--layout", "rows", "x", SID),
            ("-l", "rows", "-r", "x", SID),
            ("-r", "--layout=rows", "x", SID),
        ]
        for args in invalid_cases:
            with self.subTest(args=args):
                result = self.run_ai(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotEqual(result.stderr, "")

        # Out-of-scope `<agent>:<sid>` / `<tool>:<sid>` syntax must never be accepted.
        for bad_target in (f"codex:{SID}", f"x:{SID}"):
            with self.subTest(bad_target=bad_target):
                result = self.run_ai(bad_target)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("unknown tool", result.stderr)

    def test_removed_r_and_resume_subcommands_fail_as_unknown_tool(self):
        # Omit ("r", "--help") / ("resume", "--help") because main ai()
        # handles --help/-h even after tools_str is set.
        removed_cases = [
            ("r", "a"),
            ("r", "a", SID),
            ("resume", "a"),
            ("resume", "a", SID),
            ("--new", "r", "x"),
            ("--new", "resume", "x"),
        ]
        for args in removed_cases:
            with self.subTest(args=args):
                result = self.run_ai(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("unknown tool 'r'", result.stderr)

    def test_raw_passthrough_remains_untouched(self):
        cases = [
            (("x", "resume", SID), ["x", "resume", SID]),
            (("x", "resume", "opaque id ' with $ punctuation"),
             ["x", "resume", "opaque id ' with $ punctuation"]),
            (("g", "-r", SID), ["g", "-r", SID]),
            (("x", "--", "-r", SID), ["x", "-r", SID]),
            (("c", "--resume", SID), ["c", "--resume", SID]),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                result = self.run_ai(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is unavailable")
    def test_new_window_variants_and_picker_cancel_without_orphan_window(self):
        sock = self.root / "resume-tmux.sock"
        tmux = ["tmux", "-S", str(sock)]
        subprocess.run(
            [*tmux, "-f", "/dev/null", "new-session", "-d", "-s", "resume", "zsh", "-f"],
            env=self.env, check=True, capture_output=True,
        )
        self.addCleanup(subprocess.run, [*tmux, "kill-server"], env=self.env, capture_output=True)
        subprocess.run(
            [*tmux, "set-option", "-g", "default-command", "zsh -f"],
            env=self.env, check=True, capture_output=True,
        )
        info = subprocess.run(
            [*tmux, "display-message", "-t", "resume:", "-p", "#{pid} #{session_id} #{pane_id}"],
            env=self.env, check=True, capture_output=True, text=True,
        ).stdout.strip().split()
        pid, sess_id, pane_id = info[0], info[1].lstrip("$"), info[2]
        tmux_env = dict(self.env, TMUX=f"{sock},{pid},{sess_id}", TMUX_PANE=pane_id)

        def window_count():
            out = subprocess.run(
                [*tmux, "list-windows", "-t", "resume", "-F", "#{window_id}"],
                env=self.env, check=True, capture_output=True, text=True,
            ).stdout.strip().splitlines()
            return len(out)

        writer = (
            "import json, sys; from pathlib import Path; "
            "Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))"
        )
        variants = [
            ("short-n-before-flag", ("-n", "-r", "x", SID), SID),
            ("new-after-flag", ("-r", "--new", "x", SID), SID),
            ("short-n-after-flag", ("-r", "-n", "x", SID), SID),
            ("new-before-flag-opaque-id", ("--new", "-r", "x", "opaque id ' with $ punctuation"),
             "opaque id ' with $ punctuation"),
        ]
        for label, args, expected_sid in variants:
            with self.subTest(variant=label):
                report = self.root / f"{label}.json"
                run_env = dict(
                    tmux_env,
                    AIPANE_CODEX_LAUNCH_CMD=shlex.join([sys.executable, "-c", writer, str(report), "x"]),
                )
                before = window_count()
                result = self.run_ai(*args, env=run_env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(window_count(), before + 1)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if report.is_file() and report.read_text():
                        break
                    time.sleep(0.03)
                self.assertTrue(report.is_file(), f"no output captured for {label}")
                self.assertEqual(json.loads(report.read_text()), ["x", "resume", expected_sid])

        lock = self.root / ".gemini/antigravity-cli/presence" / f"{SID}.lock"
        lock.parent.mkdir(parents=True)
        with lock.open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            before = window_count()
            occupied = self.run_ai("--new", "-r", "a", SID, env=tmux_env)
            self.assertEqual(occupied.returncode, 1, occupied.stderr)
            self.assertIn("已打开", occupied.stderr)
            self.assertEqual(window_count(), before)

        # Empty workspace with --new must not create an extra tmux window.
        before = window_count()
        empty = self.run_ai("--new", "-r", "d", env=tmux_env)
        self.assertEqual(empty.returncode, 1, empty.stderr)
        self.assertEqual(empty.stdout, "")
        self.assertIn(str(self.cwd), empty.stderr)
        self.assertEqual(window_count(), before)

        # Cancelled picker with --new must exit 130 and leave no orphan tmux window.
        self._seed_dsh_sessions()
        before = window_count()
        cancelled = self.run_ai("--new", "-r", "d", answer="q\n", env=tmux_env)
        self.assertEqual(cancelled.returncode, 130, cancelled.stderr)
        self.assertEqual(cancelled.stdout, "")
        self.assertEqual(window_count(), before)


if __name__ == "__main__":
    unittest.main()

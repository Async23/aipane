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


COMMAND = Path(__file__).resolve().parents[1] / "bin/aipane-resume"
TOOLS = {"x": "CODEX", "c": "CLAUDE", "d": "DSH", "g": "GROK",
         "p": "PI", "k": "KIMI", "a": "AGY", "m": "MCODE"}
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


if __name__ == "__main__":
    unittest.main()

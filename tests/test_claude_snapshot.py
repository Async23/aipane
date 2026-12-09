"""Exercise the Claude snapshot and restore planner on a private tmux server."""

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
import uuid


ROOT = Path(__file__).resolve().parents[1]
VERSION = "2.1.340"
SELECTED = "12345678-1234-4123-8123-123456789abc"
OLDER = "abcdef01-abcd-4abc-8abc-abcdef012345"


@unittest.skipUnless(all(shutil.which(tool) for tool in ("tmux", "zsh", "cc")),
                     "tmux, zsh and a C compiler required for the foreground process fixture")
class ClaudeSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.binary = Path(temporary.name) / "claude" / "versions" / VERSION
        cls.binary.parent.mkdir(parents=True)
        # A native binary gives tmux a numeric process name. Claude's argv[0]
        # can still be "claude", and pane_pid still identifies the login shell.
        subprocess.run(["cc", "-x", "c", "-", "-o", str(cls.binary)], check=True, text=True,
                       input="""
            #include <stdio.h>
            #include <stdlib.h>
            #include <unistd.h>
            int main(void) {
                FILE *out = fopen(getenv("PID_FILE"), "w");
                if (!out) return 1;
                fprintf(out, "%d\\n", (int)getpid());
                fclose(out);
                pause();
                return 0;
            }
        """)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.config = self.home / "claude-config"
        self.sessions = self.config / "sessions"
        self.sessions.mkdir(parents=True)
        self.projects = self.config / "projects" / "fixture"
        self.projects.mkdir(parents=True)
        for sid in (SELECTED, OLDER):
            (self.projects / f"{sid}.jsonl").write_text(json.dumps({"sessionId": sid}) + "\n")
        self.tmux = ["tmux", "-L", f"claude-snapshot-{uuid.uuid4().hex}"]
        self.state = self.home / "state"
        self.state.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config),
                    "AIPANE_STATE_DIR": str(self.state), "AIPANE_TMUX": shlex.join(self.tmux),
                    "AIPANE_REGISTRY": str(self.state / "registry.jsonl"),
                    "AI_RESTORE_MAX_ATTEMPTS": "1", "AI_RESTORE_VERIFY_TIMEOUT": "1",
                    "AI_RESTORE_VERIFY_STABILITY": "0.04", "AI_RESTORE_POLL_INTERVAL": "0.02"}
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.addCleanup(lambda: subprocess.run([*self.tmux, "kill-server"], env=self.env,
                                               capture_output=True))
        fmt = "#{pane_id}\t#{pane_pid}\t#{socket_path}\t#{pid}\t#{session_name}:#{window_id}.#{pane_id}"
        fields = subprocess.check_output(
            [*self.tmux, "-f", "/dev/null", "new-session", "-d", "-P", "-F", fmt,
             "-s", "work", "-c", str(self.home), "zsh -f"], env=self.env, text=True).strip().split("\t")
        self.pane, self.shell_pid, socket, server, self.native_target = fields
        self.registry = {"sock": socket, "srv": server, "pane": self.pane, "tool": "c", "sid": ""}
        self.write_registry()

    def write_registry(self):
        Path(self.env["AIPANE_REGISTRY"]).write_text(json.dumps(self.registry) + "\n")

    def start_process(self, sid, *, argv0="claude", background=False):
        pid_path = self.home / ("background.pid" if background else "foreground.pid")
        command = shlex.join(["env", f"PID_FILE={pid_path}", "zsh", "-fc", 'exec -a "$0" "$@"',
                              argv0, str(self.binary), "--model", "fixture", "--effort", "high"])
        if background:
            command += " &"
        subprocess.run([*self.tmux, "send-keys", "-t", self.pane, command, "Enter"],
                       env=self.env, check=True)
        deadline = time.monotonic() + 5
        while not pid_path.is_file() or not pid_path.stat().st_size:
            if time.monotonic() >= deadline:
                self.fail("fixture process did not start in its tmux pane")
            time.sleep(0.02)
        pid = int(pid_path.read_text())
        self.assertNotEqual(pid, int(self.shell_pid))
        proc_start = subprocess.check_output(["ps", "-p", str(pid), "-o", "lstart="],
            env={**self.env, "TZ": "UTC", "LC_ALL": "C"}, text=True).strip()
        record = {"pid": pid, "procStart": proc_start, "version": VERSION, "kind": "interactive",
                  "tmux": self.native_target, "sessionId": sid, "cwd": str(self.home)}
        path = self.sessions / f"{pid}.json"
        path.write_text(json.dumps(record))
        return path, record

    def plan(self, full_command="claude --model fixture --effort high"):
        dump = self.home / "dump"
        dump.write_text(f"pane\twork\t0\t:win\t1\t0\t:title\t:{self.home}\t1\t{VERSION}\t:{full_command}\n")
        subprocess.run([sys.executable, str(ROOT / "bin/aipane-snapshot"), str(dump)],
                       env=self.env, check=True, text=True, capture_output=True)
        result = subprocess.run(["zsh", str(ROOT / "bin/ai-restore"), "--plan-json", "--dump", str(dump)],
                                env=self.env, check=True, text=True, capture_output=True)
        self.assertTrue(result.stdout.strip(), f"planner omitted {full_command}")
        return json.loads(result.stdout)

    def test_snapshot_resumes_the_native_foreground_selection_even_with_a_stale_argv_id(self):
        self.start_process(OLDER, background=True)
        path, record = self.start_process(SELECTED)
        # The native target was recorded before the same pane was moved or renamed.
        path.write_text(json.dumps({**record, "tmux": f"before:@17.{self.pane}"}))
        for command in ("claude --model fixture --effort high", f"claude --add-dir /work/{OLDER}",
                        f"/opt/claude/versions/{VERSION} --model fixture"):
            with self.subTest(command=command):
                item = self.plan(command)
                self.assertEqual((item["kind"], item["sid"], item["restorable"]),
                                 ("resume", SELECTED, True))
                self.assertIn(f"--resume {SELECTED}", item["command"])
                self.assertEqual(item["cwd"], str(self.home))
        (self.projects / f"{SELECTED}.jsonl").unlink()
        item = self.plan(f"claude --resume {OLDER}")
        self.assertEqual((item["kind"], item["sid"], item["restorable"]), ("invalid", SELECTED, False))

    def test_stale_or_foreign_process_records_do_not_bind_a_new_session(self):
        self.start_process(OLDER, background=True)
        path, record = self.start_process(SELECTED)
        for changes in ({"procStart": "Tue Dec  8 00:00:00 2026"}, {"pid": int(self.shell_pid)},
                        {"tmux": "work:@0.%987"}, {"cwd": str(self.home.parent)},
                        {"sessionId": "malformed"}):
            with self.subTest(changes=changes):
                path.write_text(json.dumps({**record, **changes}))
                item = self.plan()
                self.assertEqual((item["kind"], item["restorable"]), ("fresh", False))
        self.registry["sid"] = OLDER
        self.write_registry()
        self.assertEqual(self.plan()["sid"], OLDER)
        self.assertEqual(self.plan(f"claude --resume {SELECTED}")["sid"], SELECTED)

    def test_arbitrary_executable_with_numeric_tmux_name_cannot_authorize_a_binding(self):
        self.start_process(SELECTED, argv0="other-cli")
        self.assertEqual(self.plan()["kind"], "fresh")

    def test_restore_verifies_the_native_selection_without_relaunching_the_versioned_process(self):
        path, record = self.start_process(SELECTED, argv0=str(self.binary))
        self.assertEqual(self.plan(str(self.binary))["sid"], SELECTED)
        restore = [str(ROOT / "bin/ai-restore"), "--dump", str(self.home / "dump")]
        result = subprocess.run(restore, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        os.kill(record["pid"], 0)
        self.assertEqual(json.loads((self.state / "restore-pending.json").read_text())["items"], [])
        binding = json.loads(Path(self.env["AIPANE_REGISTRY"]).read_text().splitlines()[-1])
        self.assertEqual((binding["pane"], binding["sid"]), (self.pane, SELECTED))
        path.write_text(json.dumps({**record, "sessionId": OLDER}))
        result = subprocess.run(restore, env=self.env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("Claude no longer confirms", result.stderr)
        os.kill(record["pid"], 0)
        pending, = json.loads((self.state / "restore-pending.json").read_text())["items"]
        self.assertEqual(pending["sid"], SELECTED)

    def test_sealed_restart_keeps_the_live_pane_if_the_native_selection_changes_or_disappears(self):
        path, record = self.start_process(SELECTED)
        self.plan()
        (self.home / "last").symlink_to(self.home / "dump")
        subprocess.run([*self.tmux, "set-option", "-g", "@resurrect-dir", str(self.home)], check=True)
        wrapper = self.home / "switch-then-execute"
        executor = ROOT / "bin/aipane-restore-executor"
        self.env.update(AIPANE_RESURRECT_SAVE_SCRIPT=shutil.which("true"),
                        AIPANE_RESTART_EXECUTOR_COMMAND=str(wrapper))
        for selection in (OLDER, None):
            with self.subTest(selection=selection):
                path.write_text(json.dumps(record))
                update = (f"printf '%s' {shlex.quote(json.dumps({**record, 'sessionId': selection}))} > "
                          f"{shlex.quote(str(path))}" if selection else f"rm {shlex.quote(str(path))}")
                wrapper.write_text(f'#!/bin/sh\n{update}\nexec {shlex.quote(str(executor))} "$@"\n')
                wrapper.chmod(0o755)
                result = subprocess.run([str(ROOT / "bin/ai-restart"), "--yes", "--force"],
                                        env=self.env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("Claude selected session changed", result.stderr)
                os.kill(record["pid"], 0)
                self.assertFalse((self.state / "restore-pending.json").exists())

    def test_foreign_server_projection_cannot_supply_the_selected_session(self):
        self.start_process(SELECTED)
        self.assertEqual(self.plan()["sid"], SELECTED)
        projection = self.state / "coords-last.json"
        saved = projection.read_bytes()
        dump = self.home / "foreign-dump"
        layout = (self.home / "dump").read_bytes().split(b"aipane_sessions\t")[0]
        dump.write_bytes(layout)
        wrapper = self.home / "foreign-tmux"
        wrapper.write_text("#!/bin/sh\n"
                           "if [ \"$1\" = display-message ] && [ \"$3\" = -F ]; then\n"
                           "  printf '/tmp/other-server\\t123\\n'; exit 0\n"
                           "fi\n"
                           f"exec {shlex.join(self.tmux)} \"$@\"\n")
        wrapper.chmod(0o755)
        self.env["AIPANE_TMUX"] = str(wrapper)
        result = subprocess.run([sys.executable, str(ROOT / "bin/aipane-snapshot"), str(dump)],
                                env=self.env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(projection.read_bytes(), saved)
        self.assertEqual(dump.read_bytes(), layout)


if __name__ == "__main__":
    unittest.main()

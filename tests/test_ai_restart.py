"""Live-tmux regression tests for safe in-place AI Tool restarts."""

from __future__ import annotations

import errno
import json
import os
import pty
import select
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.parse
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTART = ROOT / "bin" / "ai-restart"


class AiRestartTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.tmp = Path(self.temp_dir.name)
        self.socket = f"ai-restart-test-{uuid.uuid4().hex}"
        self.tmux(
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "restart",
            "-c",
            str(self.tmp),
            "sleep",
            "120",
        )
        self.addCleanup(self.tmux, "kill-server", check=False)
        self.tmux("set-option", "-g", "default-shell", "/bin/sh")
        self.target = self.tmux(
            "display-message",
            "-p",
            "-t",
            "restart",
            "#{session_name}:#{window_index}.#{pane_index}",
        ).stdout.strip()
        self.pane_id = self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{pane_id}",
        ).stdout.strip()
        deadline = time.monotonic() + 3
        while (command := self.current_command()) != "sleep":
            if time.monotonic() >= deadline:
                self.fail(f"{self.pane_id} did not start sleep: {command!r}")
            time.sleep(0.01)
        self.restore_log = self.tmp / "restore.log"
        self.plan_log = self.tmp / "plan.log"
        self.save_log = self.tmp / "save.log"
        self.snapshot_log = self.tmp / "snapshot.log"
        self.resurrect_dir = self.tmp / "tmux" / "resurrect"
        self.make_fixtures()

    def tmux(self, *arguments, check=True):
        return subprocess.run(
            ["tmux", "-L", self.socket, *arguments],
            check=check,
            capture_output=True,
            text=True,
        )

    def make_fixtures(self):
        fake_agent_source = self.tmp / "claude.c"
        fake_agent_source.write_text(
            "#include <unistd.h>\nint main(void) { sleep(120); return 0; }\n",
            encoding="utf-8",
        )
        self.fake_agent = self.tmp / "claude"
        subprocess.run(
            ["cc", str(fake_agent_source), "-o", str(self.fake_agent)],
            check=True,
            capture_output=True,
            text=True,
        )

        self.fake_save = self.tmp / "save.sh"
        self.fake_save.write_text(
            textwrap.dedent(
                """\
                #!/bin/sh
                mkdir -p "$TEST_RESURRECT_DIR"
                : > "$TEST_RESURRECT_DIR/dump.txt"
                ln -sf dump.txt "$TEST_RESURRECT_DIR/last"
                printf 'saved\\n' >> "$TEST_SAVE_LOG"
                """
            ),
            encoding="utf-8",
        )
        self.fake_save.chmod(0o755)

        self.fake_snapshot = self.tmp / "snapshot.sh"
        self.fake_snapshot.write_text(
            "#!/bin/sh\nprintf 'snapshot\\n' >> \"$TEST_SNAPSHOT_LOG\"\n",
            encoding="utf-8",
        )
        self.fake_snapshot.chmod(0o755)

        self.fake_restore = self.tmp / "restore.py"
        self.fake_restore.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import sys

                targets = [
                    (os.environ["TEST_TARGET"], os.environ["TEST_AGENT_COMMAND"]),
                ]
                if second_target := os.environ.get("TEST_SECOND_TARGET"):
                    targets.append((second_target, os.environ["TEST_AGENT_COMMAND"]))

                if "--plan-json" in sys.argv:
                    with open(os.environ["TEST_PLAN_LOG"], "a", encoding="utf-8") as log:
                        log.write("plan\\n")
                    for target, command in targets:
                        print(json.dumps({
                            "target": target,
                            "tool": os.environ.get("TEST_TOOL", "claude"),
                            "kind": (
                                "invalid"
                                if os.environ.get("TEST_PLAN_INVALID") == "1"
                                else "resume"
                            ),
                            "restorable": os.environ.get("TEST_PLAN_INVALID") != "1",
                            "cwd": os.environ["TEST_CWD"],
                            "command": (
                                "/usr/bin/true"
                                if os.environ.get("TEST_RESTORE_LEAVES_SHELL") == "1"
                                else command
                            ),
                            "sid": os.environ.get("TEST_SID", ""),
                            **({"dsh_home": os.environ["TEST_DSH_HOME"],
                                "session_root": os.environ["TEST_DSH_SESSION_ROOT"]}
                               if "TEST_DSH_HOME" in os.environ else {}),
                        }))
                else:
                    with open(os.environ["TEST_RESTORE_LOG"], "a", encoding="utf-8") as log:
                        log.write("unexpected action invocation\\n")
                    raise SystemExit(9)
                """
            ),
            encoding="utf-8",
        )
        self.fake_restore.chmod(0o755)

    def environment(self):
        environment = os.environ.copy()
        environment.update(
            {
                "AIPANE_TMUX": f"tmux -L {self.socket}",
                "AIPANE_RESURRECT_SAVE_SCRIPT": str(self.fake_save),
                "AIPANE_SNAPSHOT_COMMAND": str(self.fake_snapshot),
                "AIPANE_AI_RESTORE_COMMAND": str(self.fake_restore),
                "TEST_TARGET": self.target,
                "TEST_CWD": str(self.tmp),
                "TEST_AGENT_COMMAND": str(self.fake_agent),
                "TEST_RESURRECT_DIR": str(self.resurrect_dir),
                "TEST_RESTORE_LOG": str(self.restore_log),
                "TEST_PLAN_LOG": str(self.plan_log),
                "TEST_SAVE_LOG": str(self.save_log),
                "TEST_SNAPSHOT_LOG": str(self.snapshot_log),
                "AIPANE_STATE_DIR": str(self.tmp / "aipane-state"),
                "AI_RESTORE_MAX_ATTEMPTS": "1",
                "AI_RESTORE_VERIFY_TIMEOUT": "0.35",
                "AI_RESTORE_VERIFY_STABILITY": "0.1",
                "AI_RESTORE_LAUNCH_DELAY": "0",
                "AI_RESTORE_POLL_INTERVAL": "0.01",
                "XDG_DATA_HOME": str(self.tmp),
            }
        )
        if getattr(self, "restore_leaves_shell", False):
            environment["TEST_RESTORE_LEAVES_SHELL"] = "1"
        if getattr(self, "plan_invalid", False):
            environment["TEST_PLAN_INVALID"] = "1"
        environment.update(getattr(self, "extra_environment", {}))
        return environment

    def run_restart(self, *arguments):
        return subprocess.run(
            [str(RESTART), *arguments],
            check=False,
            capture_output=True,
            text=True,
            env=self.environment(),
        )

    def current_command(self):
        return self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{pane_current_command}",
        ).stdout.strip()

    def write_pending(self, *, sid="pending-session", error="previous verification failed"):
        pending = self.tmp / "aipane-state/restore-pending.json"
        pending.parent.mkdir(exist_ok=True)
        identity = self.tmux("display-message", "-p", "-t", self.target,
                             "#{socket_path}|#{pid}").stdout.strip().split("|")
        pending.write_text(json.dumps({"version": 1, "items": [{
            "target": self.target, "tool": "claude", "kind": "resume",
            "restorable": True, "cwd": str(self.tmp), "sid": sid,
            "command": shlex.join([str(self.fake_agent), "--resume", sid]),
            "pane_id": self.pane_id, "socket_path": identity[0],
            "server_pid": identity[1], "created_at": time.time(),
            "last_error": error,
        }]}))
        return pending

    def reap_restart(self, pid, deadline):
        # Closing the PTY slave can precede a waitable exit on macOS.
        deadline = min(deadline, time.monotonic() + 0.5)
        while True:
            exited, status = os.waitpid(pid, os.WNOHANG)
            if exited:
                return status, False
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        try:
            os.kill(pid, signal.SIGKILL)
            killed = True
        except ProcessLookupError:
            killed = False
        return os.waitpid(pid, 0)[1], killed

    def run_restart_at_prompt(self, key, *arguments, mode):
        environment = self.environment()
        pid, master = pty.fork()
        if pid == 0:
            os.execve(str(RESTART), [str(RESTART), *arguments], environment)
        output = b""
        sent = False
        started = time.monotonic()
        deadline = started + 10
        read_end = "timeout"
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                if not select.select([master], [], [], remaining)[0]:
                    break
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    read_end = "EIO"
                    break
                if not chunk:
                    read_end = "EOF"
                    break
                output += chunk
                if not sent and b"[y/N]" in output:
                    written = os.write(master, key)
                    self.assertEqual(written, len(key), f"short PTY write: {mode=} {key=!r}")
                    sent = True
        finally:
            try:
                status, killed = self.reap_restart(pid, deadline)
            finally:
                os.close(master)
        code = os.waitstatus_to_exitcode(status)
        details = (
            f"{mode=} {key=!r} {sent=} elapsed={time.monotonic() - started:.3f}s "
            f"read_end={read_end} exit_code={code} {killed=} tail={output[-512:]!r}"
        )
        if read_end == "timeout":
            self.fail(f"Timed out reading ai-restart PTY: {details}")
        if killed:
            self.fail(f"Timed out waiting for ai-restart to exit after PTY close: {details}")
        self.assertTrue(sent, details)
        return code, output.decode(errors="replace")

    def test_cancel_confirmation_without_traceback_or_replacing_panes(self):
        panes = self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout
        for mode in ("restart", "unknown", "retry", "discard"):
            for key, expected_status in ((b"\x03", 130), (b"\x04", 0)):
                with self.subTest(mode=mode, key=key):
                    arguments = ("--force",) if mode == "restart" else ()
                    pending = None
                    if mode in ("retry", "discard"):
                        pending = self.write_pending()
                        before = pending.read_bytes()
                        if mode == "retry":
                            arguments = ("--retry",)
                        else:
                            preview = self.run_restart("--dry-run")
                            self.assertEqual(preview.returncode, 0, preview.stderr)
                            self.assertIn("ID=", preview.stdout)
                            identifier = preview.stdout.split("ID=", 1)[1].split()[0]
                            arguments = ("--discard-pending", identifier)
                    code, output = self.run_restart_at_prompt(key, *arguments, mode=mode)
                    self.assertEqual(code, expected_status, output)
                    self.assertIn("ai-restart: cancelled", output.splitlines(), output)
                    self.assertNotIn("Traceback", output)
                    self.assertNotIn("KeyboardInterrupt", output)
                    self.assertEqual(
                        self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout,
                        panes,
                    )
                    self.assertEqual(self.current_command(), "sleep")
                    self.assertFalse(self.restore_log.exists())
                    if pending:
                        self.assertEqual(pending.read_bytes(), before)

    def test_pending_preview_explains_recovery_scope_and_last_failure(self):
        pending = self.write_pending()
        before = pending.read_bytes()
        result = self.run_restart("--retry", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not the full set of running AI panes", result.stdout)
        self.assertIn("previous verification failed", result.stdout)
        self.assertIn("Full restart has not started", result.stdout)
        self.assertNotIn("run ai-restart again", result.stdout)
        self.assertFalse(self.save_log.exists())
        self.assertEqual(pending.read_bytes(), before)

    def test_full_preview_remains_available_with_pending_recovery(self):
        pending = self.write_pending()
        before = pending.read_bytes()
        result = self.run_restart("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("AI panes to restart:", result.stdout)
        self.assertIn("Outstanding recovery records", result.stdout)
        self.assertEqual(pending.read_bytes(), before)

    def test_discard_archives_one_record_without_touching_any_pane(self):
        pending = self.write_pending()
        before = self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout
        preview = self.run_restart("--dry-run")
        identifier = preview.stdout.split("ID=", 1)[1].split()[0]
        saved = self.save_log.read_text()
        result = self.run_restart("--discard-pending", identifier, "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(pending.read_text())
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["history"][-1]["resolution"], "discarded")
        self.assertEqual(payload["history"][-1]["sid"], "pending-session")
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout, before)
        self.assertEqual(self.save_log.read_text(), saved)

    def other_server(self):
        command = ["tmux", "-L", f"{self.socket}-other"]
        subprocess.run(
            [*command, "-f", "/dev/null", "new-session", "-d", "-s", "restart",
             "-c", str(self.tmp), "sleep 120"],
            check=True, capture_output=True,
        )
        self.addCleanup(subprocess.run, [*command, "kill-server"], capture_output=True)
        identity = subprocess.check_output(
            [*command, "display-message", "-p", "#{pane_id}\t#{socket_path}\t#{pid}"],
            text=True,
        ).strip().split("\t")
        return command, dict(zip(("pane_id", "socket_path", "server_pid"), identity))

    def test_foreign_server_pending_does_not_block_restart_preview(self):
        _, other_identity = self.other_server()
        pending = self.write_pending()
        payload = json.loads(pending.read_text())
        payload["items"][0].update(other_identity)
        pending.write_text(json.dumps(payload))
        before = pending.read_bytes()

        result = self.run_restart("--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("snapshot refreshed", result.stdout)
        self.assertNotIn("Recovery-only mode", result.stdout)
        self.assertIn("outside the current tmux server", result.stderr)
        self.assertEqual(pending.read_bytes(), before)
        self.assertEqual(self.current_command(), "sleep")

    def test_foreign_server_pending_prints_id_and_can_be_discarded(self):
        _, other_identity = self.other_server()
        pending = self.write_pending()
        payload = json.loads(pending.read_text())
        local_item = dict(payload["items"][0])
        foreign_item = {**local_item, **other_identity, "sid": "foreign-stale-session",
                        "command": "codex resume foreign-stale-session"}
        payload["items"] = [local_item, foreign_item]
        pending.write_text(json.dumps(payload))
        before = pending.read_bytes()
        panes_before = self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout

        preview = self.run_restart("--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("outside the current tmux server", preview.stderr)
        self.assertIn("ID:", preview.stderr)
        foreign_id = preview.stderr.split("ID: ", 1)[1].split(";", 1)[0].strip()

        dry_discard = self.run_restart("--discard-pending", foreign_id, "--dry-run")
        self.assertEqual(dry_discard.returncode, 0, dry_discard.stdout + dry_discard.stderr)
        self.assertIn("outside current tmux server", dry_discard.stdout)
        self.assertIn("Dry run: would archive", dry_discard.stdout)
        self.assertEqual(pending.read_bytes(), before)

        discard = self.run_restart("--discard-pending", foreign_id, "--yes")
        self.assertEqual(discard.returncode, 0, discard.stdout + discard.stderr)
        after = json.loads(pending.read_text())
        self.assertEqual([item["sid"] for item in after["items"]], ["pending-session"])
        self.assertEqual(after["history"][-1]["resolution"], "discarded")
        self.assertEqual(after["history"][-1]["sid"], "foreign-stale-session")
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout, panes_before)

        # Local discard preview refreshes moved pane coordinates rather than showing stale disk targets.
        local_id = preview.stdout.split("ID=", 1)[1].split()[0]
        stale = json.loads(pending.read_text())
        stale["items"][0]["target"] = "restart:99.9"
        pending.write_text(json.dumps(stale))
        moved_preview = self.run_restart("--discard-pending", local_id, "--dry-run")
        self.assertEqual(moved_preview.returncode, 0, moved_preview.stdout + moved_preview.stderr)
        self.assertIn(self.target, moved_preview.stdout)
        self.assertNotIn("restart:99.9", moved_preview.stdout)

    def test_retry_does_not_adopt_previous_server_or_unscoped_pending(self):
        for obsolete_fields in ({"server_pid": "0"}, {"socket_path": "", "server_pid": ""}):
            with self.subTest(obsolete_fields=obsolete_fields):
                pending = self.write_pending()
                payload = json.loads(pending.read_text())
                payload["items"][0].update(obsolete_fields)
                pending.write_text(json.dumps(payload))
                before = pending.read_bytes()

                result = self.run_restart("--retry", "--yes")

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("no pending recovery", result.stdout)
                self.assertFalse(self.save_log.exists())
                self.assertEqual(pending.read_bytes(), before)
                self.assertEqual(self.current_command(), "sleep")

    def test_unavailable_server_identity_does_not_skip_pending(self):
        pending = self.write_pending()
        before = pending.read_bytes()
        proxy = self.tmp / "tmux-unknown-server.py"
        proxy.write_text(textwrap.dedent(f'''\
            #!/usr/bin/env python3
            import subprocess, sys
            if sys.argv[-1] == "#{{socket_path}}\\t#{{pid}}":
                raise SystemExit(1)
            raise SystemExit(subprocess.run(["tmux", "-L", {self.socket!r}, *sys.argv[1:]]).returncode)
        '''))
        proxy.chmod(0o755)
        self.extra_environment = {"AIPANE_TMUX": str(proxy)}

        result = self.run_restart("--dry-run")

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("cannot identify the current tmux server", result.stderr)
        self.assertFalse(self.save_log.exists())
        self.assertEqual(pending.read_bytes(), before)

    def test_servers_retry_same_coordinate_without_losing_each_others_records(self):
        other_command, other_identity = self.other_server()
        pending = self.write_pending()
        payload = json.loads(pending.read_text())
        local = payload["items"][0]
        foreign = {**local, **other_identity}
        payload["items"].append(foreign)
        pending.write_text(json.dumps(payload))
        for command in (["tmux", "-L", self.socket], other_command):
            subprocess.run(
                [*command, "respawn-pane", "-k", "-t", self.target, local["command"]],
                check=True, capture_output=True,
            )
        before = {
            tuple(command): subprocess.check_output(
                [*command, "display-message", "-p", "-t", self.target, "#{pane_pid}"], text=True,
            ) for command in (["tmux", "-L", self.socket], other_command)
        }

        first = self.run_restart("--retry", "--yes")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("verified=1 pending=0", first.stdout)
        self.assertEqual(json.loads(pending.read_text())["items"], [foreign])

        self.extra_environment = {"AIPANE_TMUX": shlex.join(other_command)}
        second = self.run_restart("--retry", "--yes")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("verified=1 pending=0", second.stdout)
        self.assertEqual(json.loads(pending.read_text())["items"], [])
        for command, pid in before.items():
            self.assertEqual(subprocess.check_output(
                [*command, "display-message", "-p", "-t", self.target, "#{pane_pid}"], text=True,
            ), pid)
        self.assertFalse(self.save_log.exists())

    def configure_version_named_claude(self):
        # Reproduce macOS tmux reporting Claude's version as its short name,
        # while ps still exposes the actual foreground executable and argv.
        proxy = self.tmp / "tmux-version.py"
        proxy.write_text(textwrap.dedent(f'''\
            import subprocess, sys
            result = subprocess.run(["tmux", "-L", {self.socket!r}, *sys.argv[1:]],
                                    capture_output=True, text=True)
            output = result.stdout
            if "#{{pane_current_command}}" in sys.argv[-1]:
                output = output.replace("claude", "2.1.300")
            sys.stdout.write(output)
            sys.stderr.write(result.stderr)
            raise SystemExit(result.returncode)
        '''))
        self.extra_environment = {
            "AIPANE_TMUX": shlex.join([sys.executable, str(proxy)]),
            "TEST_SID": "version-named-session",
            "TEST_AGENT_COMMAND": shlex.join([
                str(self.fake_agent), "--resume", "version-named-session",
            ]),
        }

    def test_version_named_claude_is_verified_after_restart(self):
        self.configure_version_named_claude()
        result = self.run_restart("--yes", "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        self.assertEqual(json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"], [])

    def test_claude_python_launcher_can_finish_before_verification(self):
        sid = "11111111-1111-4111-8111-111111111111"
        self.tmux("respawn-pane", "-k", "-t", self.target,
                  shlex.join([str(self.fake_agent), "--resume", sid]))
        launcher = self.tmp / "claude-window"
        launcher.write_text(textwrap.dedent(f'''\
            #!/usr/bin/env python3
            import os, sys, time
            time.sleep(0.5)
            os.execv({str(self.fake_agent)!r}, [{str(self.fake_agent)!r}, *sys.argv[1:]])
        '''))
        launcher.chmod(0o755)
        self.extra_environment = {
            "TEST_SID": sid,
            "TEST_AGENT_COMMAND": "AIPANE_AUTO_RESUME=1 " + shlex.join([str(launcher), "--resume", sid]),
            "AI_RESTORE_VERIFY_TIMEOUT": "3",
        }

        result = self.run_restart("--yes", "--force")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        self.assertEqual(json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"], [])

    def test_claude_launcher_does_not_verify_an_unrelated_process(self):
        sid = "11111111-1111-4111-8111-111111111111"
        self.tmux("respawn-pane", "-k", "-t", self.target,
                  shlex.join([str(self.fake_agent), "--resume", sid]))
        launcher = self.tmp / "claude-window"
        launcher.write_text("#!/bin/sh\nexec /bin/sleep 120\n")
        launcher.chmod(0o755)
        self.extra_environment = {
            "TEST_SID": sid,
            "TEST_AGENT_COMMAND": "AIPANE_AUTO_RESUME=1 " + shlex.join([str(launcher), "--resume", sid]),
            "AI_RESTORE_VERIFY_TIMEOUT": "0.5",
        }

        result = self.run_restart("--yes", "--force")

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 pending", result.stdout)
        self.assertEqual(self.current_command(), "sleep")
        self.assertEqual(len(json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"]), 1)

    def test_claude_resume_is_verified_when_python_parent_stays_running(self):
        sid = "11111111-1111-4111-8111-111111111111"
        self.tmux("respawn-pane", "-k", "-t", self.target,
                  shlex.join([str(self.fake_agent), "--resume", sid]))
        launcher = self.tmp / "claude-window"
        launcher.write_text(textwrap.dedent(f'''\
            #!/usr/bin/env python3
            import subprocess, sys
            raise SystemExit(subprocess.call([{str(self.fake_agent)!r}, *sys.argv[1:]]))
        '''))
        launcher.chmod(0o755)
        self.extra_environment = {
            "TEST_SID": sid,
            "TEST_AGENT_COMMAND": "AIPANE_AUTO_RESUME=1 " + shlex.join([str(launcher), "--resume", sid]),
            "AI_RESTORE_VERIFY_TIMEOUT": "2",
        }

        result = self.run_restart("--yes", "--force")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        self.assertEqual(json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"], [])

    def test_claude_auto_recovery_does_not_verify_the_wrong_session(self):
        sid = "11111111-1111-4111-8111-111111111111"
        wrong_sid = "22222222-2222-4222-8222-222222222222"
        self.tmux("respawn-pane", "-k", "-t", self.target,
                  shlex.join([str(self.fake_agent), "--resume", sid]))
        launcher = self.tmp / "claude-window"
        launcher.write_text("#!/bin/sh\nexec " + shlex.join([str(self.fake_agent), "--resume", wrong_sid]) + "\n")
        launcher.chmod(0o755)
        self.extra_environment = {
            "TEST_SID": sid,
            "TEST_AGENT_COMMAND": "AIPANE_AUTO_RESUME=1 " + shlex.join([str(launcher), "--resume", sid]),
            "AI_RESTORE_VERIFY_TIMEOUT": "0.5",
        }

        result = self.run_restart("--yes", "--force")

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 pending", result.stdout)
        self.assertEqual(self.current_command(), "claude")
        self.assertEqual(len(json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"]), 1)

    def test_version_named_claude_pending_is_verified_without_relaunch(self):
        self.configure_version_named_claude()
        self.tmux("respawn-pane", "-k", "-t", self.target,
                  self.extra_environment["TEST_AGENT_COMMAND"])
        pending = self.write_pending(sid="version-named-session")
        before = self.tmux("display-message", "-p", "-t", self.target,
                           "#{pane_pid}").stdout
        result = self.run_restart("--retry", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified=1 pending=0", result.stdout)
        self.assertEqual(json.loads(pending.read_text())["items"], [])
        self.assertEqual(self.tmux("display-message", "-p", "-t", self.target,
                                   "#{pane_pid}").stdout, before)
        self.assertFalse(self.save_log.exists())

    def test_version_number_alone_does_not_identify_claude(self):
        unrelated = self.tmp / "2.1.300"
        shutil.copyfile(self.fake_agent, unrelated)
        unrelated.chmod(0o755)
        self.tmux("respawn-pane", "-k", "-t", self.target,
                  shlex.join([str(unrelated), "claude", "--resume", "pending-session"]))
        pending = self.write_pending()
        result = self.run_restart("--retry", "--yes")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.current_command(), "2.1.300")
        self.assertEqual(len(json.loads(pending.read_text())["items"]), 1)
        self.assertFalse(self.save_log.exists())

    def configure_codex_startup(self, *, loaded=False, exits=False, read_only=False, lock_message=False):
        """A real process that can outlive verification before bootstrap fails."""
        source = self.tmp / "codex.c"
        source.write_text(textwrap.dedent('''
            #include <stdio.h>
            #include <unistd.h>
            #include <string.h>
            int main(int argc, char **argv) {
                const char *mode = argv[1];
                if (strcmp(mode, "fail") == 0 && access(argv[4], F_OK) != 0) {
                    usleep(250000);
                    puts("Error: account/read failed during TUI bootstrap: workspace routing discovery timed out");
                    return 1;
                }
                if (strcmp(mode, "fail") == 0) mode = "a";
                FILE *rollout = NULL;
                if (strcmp(mode, "waiting") != 0) {
                    usleep(100000);
                    rollout = fopen(argv[2], mode);
                    if (!rollout) return 2;
                }
                if (argc > 5 && strcmp(argv[5], "lock-message") == 0) {
                    puts("This conversation is open in another app");
                    puts("Close it there and press R to continue here.");
                    puts("r retry   f fork   esc/ctrl-c/q exit");
                    fflush(stdout);
                }
                for (;;) pause();
            }
        '''))
        codex = self.tmp / "codex"
        subprocess.run(["cc", str(source), "-o", str(codex)], check=True,
                       capture_output=True, text=True)
        home = self.tmp / "codex-home"
        rollout = home / "sessions" / "rollout-original.jsonl"
        rollout.parent.mkdir(parents=True)
        sid = "11111111-1111-4111-8111-111111111111"
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": sid, "cwd": str(self.tmp),
        }}) + "\n")
        mode = "fail" if exits else ("r" if read_only else "a") if loaded else "waiting"
        self.network_ready = self.tmp / "network-ready"
        self.extra_environment = {
            "TEST_TOOL": "codex", "TEST_SID": sid,
            "TEST_AGENT_COMMAND": shlex.join([
                str(codex), mode, str(rollout), sid, str(self.network_ready),
                "lock-message" if lock_message else "plain",
            ]),
            "CODEX_HOME": str(home),
            "AI_RESTORE_VERIFY_STABILITY": "0.03",
            "AI_RESTORE_VERIFY_TIMEOUT": "0.7",
            "AI_RESTORE_CODEX_VERIFY_TIMEOUT": "0.7",
        }
        return rollout

    def test_codex_bootstrap_failure_after_stability_keeps_pending(self):
        self.configure_codex_startup(exits=True)
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        pending = json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())
        self.assertEqual(len(pending["items"]), 1)
        self.assertIn("1 pending", result.stdout)

    def test_duplicate_codex_session_is_rejected_before_replacing_any_pane(self):
        self.configure_codex_startup(loaded=True)
        second = self.tmux("split-window", "-d", "-P", "-F",
                           "#{session_name}:#{window_index}.#{pane_index}",
                           "-t", self.target, "sleep 120").stdout.strip()
        self.extra_environment["TEST_SECOND_TARGET"] = second
        before = self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout

        result = self.run_restart("--yes", "--force")

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("session conflict", result.stderr)
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout, before)
        self.assertFalse((self.tmp / "aipane-state/restore-pending.json").exists())

    def test_codex_writer_outside_plan_blocks_restart_before_respawn(self):
        self.configure_codex_startup(loaded=True)
        owner = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}",
                          self.extra_environment["TEST_AGENT_COMMAND"]).stdout.strip()
        sys.path.insert(0, str(ROOT / "lib"))
        from codex_sessions import session_loaded
        from recovery import Tmux
        deadline = time.monotonic() + 3
        adapter = Tmux(self.environment())
        while time.monotonic() < deadline:
            process = adapter.foreground_process(owner)
            if process and session_loaded(process[0], self.extra_environment["TEST_SID"],
                                          Path(self.extra_environment["CODEX_HOME"])):
                break
            time.sleep(0.02)
        else:
            self.fail("fixture writer did not load")
        before = self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already open for writing", result.stderr)
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout, before)

    def test_codex_waiting_for_account_never_counts_as_loaded(self):
        self.configure_codex_startup()
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 pending", result.stdout)

    def test_retry_reports_conversation_lock_without_restarting_process(self):
        self.configure_codex_startup(lock_message=True)
        self.assertNotEqual(self.run_restart("--yes", "--force").returncode, 0)
        pending_path = self.tmp / "aipane-state/restore-pending.json"
        payload = json.loads(pending_path.read_text())
        payload["items"][0]["last_error"] = "previous generic timeout"
        pending_path.write_text(json.dumps(payload))
        saved = self.save_log.read_text()

        result = self.run_restart("--retry", "--yes")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("open in another app", result.stderr)
        self.assertIn("press R", result.stderr)
        self.assertNotIn("rerun ai-restart --retry when ready", result.stderr)
        self.assertEqual(self.save_log.read_text(), saved)
        self.assertEqual(json.loads(pending_path.read_text())["items"][0]["attempts"], 1)

    def test_loaded_codex_with_lock_text_in_history_is_verified(self):
        self.configure_codex_startup(loaded=True, lock_message=True)
        result = self.run_restart("--yes", "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)

    def test_codex_writable_exact_rollout_confirms_recovery(self):
        self.configure_codex_startup(loaded=True)
        result = self.run_restart("--yes", "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        registry = self.tmp / "aipane-state/registry.jsonl"
        binding = json.loads(registry.read_text().splitlines()[-1])
        self.assertEqual((binding["pane"], binding["sid"]),
                         (self.pane_id, self.extra_environment["TEST_SID"]))

    def test_codex_reading_preview_is_not_a_loaded_session(self):
        self.configure_codex_startup(loaded=True, read_only=True)
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_codex_writable_other_session_is_not_verified(self):
        rollout = self.configure_codex_startup(loaded=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": "22222222-2222-4222-8222-222222222222",
        }}) + "\n")
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_explicit_retry_preserves_snapshot_and_follows_moved_pane(self):
        self.configure_codex_startup(exits=True)
        failed = self.run_restart("--yes", "--force")
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        # A later save no longer knows this conversation. Retry must use the
        # persisted command even without its original dump, at its stable pane ID.
        saved = self.save_log.read_text()
        snapshot = self.snapshot_log.read_text()
        pending_path = self.tmp / "aipane-state/restore-pending.json"
        pending = json.loads(pending_path.read_text())
        self.network_ready.touch()
        pending["items"][0]["created_at"] = time.time() - 86400
        pending_path.write_text(json.dumps(pending))
        elsewhere = self.tmp / "another workspace"
        elsewhere.mkdir()
        self.tmux("send-keys", "-l", "-t", self.pane_id, f"cd {shlex.quote(str(elsewhere))}")
        self.tmux("send-keys", "-t", self.pane_id, "Enter")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            cwd = self.tmux("display-message", "-p", "-t", self.pane_id,
                            "#{pane_current_path}").stdout.strip()
            if Path(cwd).resolve() == elsewhere.resolve():
                break
            time.sleep(.01)
        self.assertEqual(Path(cwd).resolve(), elsewhere.resolve())
        shutil.rmtree(self.resurrect_dir)
        self.plan_invalid = True
        self.tmux("move-window", "-s", self.target.split(":")[0] + ":0", "-t", "restart:5")
        unrelated = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}",
                              "-t", "restart:0", "sleep 120").stdout.strip()
        sibling = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}",
                            "-t", self.pane_id, "sleep 120").stdout.strip()
        self.tmux("set-window-option", "-t", self.pane_id, "synchronize-panes", "on")

        preview = self.run_restart("--retry", "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("pending", preview.stdout)
        result = self.run_restart("--retry", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pending recovery completed; run ai-restart again", result.stdout)
        self.assertEqual(self.save_log.read_text(), saved)
        self.assertEqual(self.snapshot_log.read_text(), snapshot)
        self.assertEqual(json.loads(pending_path.read_text())["items"], [])
        self.assertEqual(self.tmux("display-message", "-p", "-t", self.pane_id,
                                   "#{pane_current_command}").stdout.strip(), "codex")
        self.assertEqual(self.tmux("display-message", "-p", "-t", unrelated,
                                   "#{pane_current_command}").stdout.strip(), "sleep")
        self.assertEqual(self.tmux("display-message", "-p", "-t", sibling,
                                   "#{pane_current_command}").stdout.strip(), "sleep")
        self.assertEqual(self.tmux("display-message", "-p", "-t", self.pane_id,
                                   "#{synchronize-panes}").stdout.strip(), "0")
        restored_cwd = self.tmux("display-message", "-p", "-t", self.pane_id,
                                 "#{pane_current_path}").stdout.strip()
        self.assertEqual(Path(restored_cwd).resolve(), self.tmp.resolve())

    def test_retry_keeps_an_unverified_existing_codex_process_running(self):
        self.configure_codex_startup()
        self.assertNotEqual(self.run_restart("--yes", "--force").returncode, 0)
        tty = self.tmux("display-message", "-p", "-t", self.pane_id, "#{pane_tty}").stdout.strip()
        def codex_processes():
            rows = subprocess.check_output(["ps", "-t", tty.removeprefix("/dev/"),
                                            "-o", "pid=,command="], text=True)
            return [row.strip() for row in rows.splitlines() if str(self.tmp / "codex") in row]
        before = codex_processes()
        self.assertTrue(before)
        saved = self.save_log.read_text()
        self.extra_environment["AI_RESTORE_MAX_ATTEMPTS"] = "2"
        result = self.run_restart("--retry", "--yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codex_processes(), before)
        self.assertEqual(self.save_log.read_text(), saved)

    def test_retry_without_pending_does_not_start_a_new_restart(self):
        result = self.run_restart("--retry", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.save_log.exists())
        self.assertEqual(self.current_command(), "sleep")

    def test_corrupt_pending_stops_before_overwriting_snapshot(self):
        pending = self.tmp / "aipane-state/restore-pending.json"
        pending.parent.mkdir()
        pending.write_text('{"version": 1, "items": [')
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.save_log.exists())
        self.assertIn("cannot read pending recovery", result.stderr)
        self.assertEqual(pending.read_text(), '{"version": 1, "items": [')

    def configure_dsh_host(self, *, switch_after_sealing=False):
        """A real Node process with the selected-session protocol, isolated home."""
        home = self.tmp / "custom-dsh"
        sessions = self.tmp / "custom-session-store"
        selection = self.tmp / "selected-id"
        selection.write_text("session-selected")
        host = self.tmp / "dsh-host.mjs"
        host.write_text(textwrap.dedent('''
            import {mkdirSync,writeFileSync,readFileSync,renameSync} from 'node:fs';
            import {execFileSync} from 'node:child_process';
            const root=process.env.DSH_HOME+'/aipane/sessions';mkdirSync(root,{recursive:true});
            const parts=process.env.TMUX.split(',');
            const started=execFileSync('ps',['-p',String(process.pid),'-o','lstart='],{encoding:'utf8',env:{...process.env,LC_ALL:'C'}}).trim();
            const publish=()=>{
              const record={version:1,pid:process.pid,process_started:started,updated_at:Date.now(),
                pane_id:process.env.TMUX_PANE,socket:parts.slice(0,-2).join(','),server_pid:parts.at(-2),
                session_id:readFileSync(process.argv[2],'utf8'),cwd:process.cwd(),
                dsh_home:process.env.DSH_HOME,session_root:process.env.DSH_TUI_SESSION_ROOT};
              const file=root+'/'+process.pid+'.json';writeFileSync(file+'.tmp',JSON.stringify(record),{mode:0o600});renameSync(file+'.tmp',file);
            }; publish();setInterval(publish,20);
        '''))
        command = (f"DSH_HOME={shlex.quote(str(home))} DSH_TUI_SESSION_ROOT={shlex.quote(str(sessions))} "
                   + shlex.join([shutil.which("node"), str(host), str(selection)]))
        self.tmux("respawn-pane", "-k", "-t", self.target, "-c", str(self.tmp), command)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            files = list((home / "aipane/sessions").glob("*.json"))
            if files:
                self.dsh_original_pid = json.loads(files[0].read_text())["pid"]
                break
            time.sleep(.02)
        else:
            self.fail("isolated dsh protocol host did not start")
        captured = self.tmp / "captured-sealed-plan.json"
        executor = self.tmp / "capture-executor.py"
        executor.write_text(textwrap.dedent(f'''\
            #!/usr/bin/env python3
            import os,sys,shutil,time
            from pathlib import Path
            shutil.copyfile(sys.argv[sys.argv.index('--sealed-plan')+1], {str(captured)!r})
            if {switch_after_sealing!r}:
                Path({str(selection)!r}).write_text('session-after-confirmation')
                time.sleep(.15)
            os.execv({str(ROOT / 'bin/aipane-restore-executor')!r}, [{str(ROOT / 'bin/aipane-restore-executor')!r}, *sys.argv[1:]])
        '''))
        executor.chmod(0o755)
        self.extra_environment = {
            "TEST_TOOL": "dsh", "TEST_SID": "session-selected", "TEST_AGENT_COMMAND": command,
            "TEST_DSH_HOME": str(home), "TEST_DSH_SESSION_ROOT": str(sessions),
            # The test would previously pass if parent inherited this host's home.
            "DSH_HOME": str(self.tmp / "wrong-default-home"),
            "DSH_TUI_SESSION_ROOT": str(self.tmp / "wrong-default-store"),
            "AIPANE_RESTART_EXECUTOR_COMMAND": str(executor),
            "AI_RESTORE_VERIFY_TIMEOUT": "3", "AIPANE_BIND_COMMAND": str(ROOT / "bin/aipane-bind"),
        }
        return home, sessions, captured

    @unittest.skipUnless(shutil.which("node"), "node required")
    def test_dsh_custom_home_survives_sealed_plan_and_actual_executor_readiness(self):
        home, sessions, captured = self.configure_dsh_host()
        result = self.run_restart("--yes", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        item = json.loads(captured.read_text())["items"][0]
        self.assertEqual(item["dsh_home"], str(home))
        self.assertEqual(item["session_root"], str(sessions))
        records = [json.loads(path.read_text()) for path in (home / "aipane/sessions").glob("*.json")]
        self.assertTrue(any(record["pid"] != self.dsh_original_pid and record["session_id"] == "session-selected" for record in records))
        self.assertEqual(json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"], [])

    @unittest.skipUnless(shutil.which("node"), "node required")
    def test_dsh_idle_selection_changed_after_sealing_is_not_restarted(self):
        self.configure_dsh_host(switch_after_sealing=True)
        result = self.run_restart("--yes", "--force")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dsh selected session changed", result.stderr)
        self.assertIn("refresh the restart plan", result.stderr)
        os.kill(self.dsh_original_pid, 0)
        self.assertFalse((self.tmp / "aipane-state/restore-pending.json").exists())

    def test_dry_run_refreshes_snapshot_without_restarting_pane(self):
        result = self.run_restart("--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("claude", result.stdout)
        self.assertIn("Dry run", result.stdout)
        self.assertEqual(self.current_command(), "sleep")
        self.assertEqual(self.save_log.read_text(), "saved\n")
        self.assertEqual(self.snapshot_log.read_text(), "snapshot\n")
        self.assertFalse(self.restore_log.exists())

    def test_restart_preserves_grok_session_switched_in_same_process(self):
        original_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        current_sid = "11111111-2222-4333-8444-555555555555"
        grok = self.tmp / "grok"
        grok.write_bytes(self.fake_agent.read_bytes())
        grok.chmod(0o755)
        self.tmux(
            "respawn-pane", "-k", "-t", self.target,
            str(grok), "--session-id", original_sid,
        )
        identity = self.tmux(
            "display-message", "-p", "-t", self.target,
            "#{pane_pid}\t#{socket_path}\t#{pid}",
        ).stdout.strip().split("\t")
        agent_pid, socket_path, server_pid = identity
        state_dir = self.tmp / "aipane-state"
        state_dir.mkdir()
        registry = state_dir / "registry.jsonl"
        registry.write_text(json.dumps({
            "pane": self.pane_id, "sock": socket_path, "srv": server_pid,
            "tool": "g", "sid": original_sid,
        }) + "\n", encoding="utf-8")
        grok_home = self.tmp / "grok-home"
        for sid in (original_sid, current_sid):
            session = (
                grok_home / "sessions"
                / urllib.parse.quote(str(self.tmp), safe="") / sid
            )
            session.mkdir(parents=True)
            (session / "summary.json").write_text(json.dumps({
                "info": {"id": sid, "cwd": str(self.tmp)},
            }), encoding="utf-8")
            (session / "updates.jsonl").write_text(json.dumps({
                "timestamp": 1788632471,
                "params": {"sessionId": sid,
                           "update": {"sessionUpdate": "turn_completed"}},
            }) + "\n", encoding="utf-8")
        (grok_home / "active_sessions.json").write_text(json.dumps([{
            "session_id": current_sid, "pid": int(agent_pid),
            "cwd": str(self.tmp),
        }]), encoding="utf-8")
        session_name, coordinate = self.target.split(":")
        window, pane = coordinate.split(".")
        dump_line = "\t".join([
            "pane", session_name, window, "0", ":-", pane, "grok",
            f":{self.tmp}", "1", "grok", f":{grok} --session-id {original_sid}",
        ])
        self.fake_save.write_text(
            '#!/bin/sh\nmkdir -p "$TEST_RESURRECT_DIR"\n'
            'printf "%s\\n" "$TEST_GROK_DUMP" > "$TEST_RESURRECT_DIR/dump.txt"\n'
            'ln -sf dump.txt "$TEST_RESURRECT_DIR/last"\n',
            encoding="utf-8",
        )
        self.extra_environment = {
            "AIPANE_SNAPSHOT_COMMAND": str(ROOT / "bin" / "aipane-snapshot"),
            "AIPANE_AI_RESTORE_COMMAND": str(ROOT / "bin" / "ai-restore"),
            "AIPANE_REGISTRY": str(registry),
            "AIPANE_GROK_LAUNCH_CMD": f"{grok} --always-approve",
            "GROK_HOME": str(grok_home),
            "TEST_GROK_DUMP": dump_line,
        }

        result = self.run_restart("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan_result = subprocess.run(
            [str(ROOT / "bin" / "ai-restore"), "--plan-json", "--dump",
             str(self.resurrect_dir / "last")],
            check=True, capture_output=True, text=True, env=self.environment(),
        )
        plan = json.loads(plan_result.stdout)
        coords = json.loads((state_dir / "coords-last.json").read_text())
        self.assertEqual({
            "snapshot": coords[self.target]["sid"],
            "resume": plan["sid"],
        }, {"snapshot": current_sid, "resume": current_sid})
        self.assertEqual(plan["command"], f"{grok} --always-approve --resume {current_sid}")

        # This fixture only models session selection, so verify its stable
        # process through the executor's existing no-Grok-log fallback.
        self.extra_environment.update({
            "AIPANE_GROK_LOG": str(self.tmp / "absent-grok.log"),
            "AI_RESTORE_GROK_VERIFY_TIMEOUT": "1",
            "AI_RESTORE_GROK_FALLBACK_STABILITY": "0.1",
            "AIPANE_BIND_COMMAND": str(ROOT / "bin" / "aipane-bind"),
        })
        restarted = self.run_restart("--yes", "--force")
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", restarted.stdout)
        tty = self.tmux(
            "display-message", "-p", "-t", self.target, "#{pane_tty}",
        ).stdout.strip().removeprefix("/dev/")
        processes = subprocess.run(
            ["ps", "-t", tty, "-o", "command="],
            check=True, capture_output=True, text=True,
        ).stdout
        self.assertIn(f"{grok} --always-approve --resume {current_sid}", processes)
        self.assertNotIn(original_sid, processes)
        rebound = json.loads(registry.read_text().splitlines()[-1])
        self.assertEqual(rebound["pane"], self.pane_id)
        self.assertEqual(rebound["sid"], current_sid)

    def test_dry_run_preserves_sync(self):
        self.tmux(
            "set-window-option",
            "-t",
            self.target,
            "synchronize-panes",
            "on",
        )

        result = self.run_restart("--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        synchronized = self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{synchronize-panes}",
        ).stdout.strip()
        self.assertEqual(synchronized, "1")

    def test_busy_pane_aborts_the_whole_restart(self):
        self.tmux(
            "set-option",
            "-p",
            "-t",
            self.target,
            "@tmux-window-wrap-activity",
            "sleep",
        )

        result = self.run_restart("--yes")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("0.0 (BUSY)", result.stderr)
        self.assertEqual(self.current_command(), "sleep")
        self.assertFalse(self.restore_log.exists())

    def test_unreported_pane_cannot_be_accepted_by_yes_alone(self):
        result = self.run_restart("--yes")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot be accepted by --yes alone", result.stderr)
        self.assertEqual(self.current_command(), "sleep")
        self.assertFalse(self.restore_log.exists())

    def test_reported_idle_pane_restarts_without_force(self):
        self.tmux(
            "set-option",
            "-p",
            "-t",
            self.target,
            "@tmux-window-wrap-activity-reporter",
            "sleep",
        )

        result = self.run_restart("--yes")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        self.assertEqual(self.current_command(), "claude")
        self.assertEqual(self.plan_log.read_text(), "plan\n")
        self.assertFalse(self.restore_log.exists())

    def test_restore_command_that_leaves_a_shell_is_reported_failed(self):
        self.restore_leaves_shell = True
        self.tmux(
            "set-option",
            "-p",
            "-t",
            self.target,
            "@tmux-window-wrap-activity-reporter",
            "sleep",
        )

        result = self.run_restart("--yes")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(self.target, result.stderr)
        self.assertIn("verified 0 resumed; 1 pending", result.stdout)
        self.assertFalse(self.restore_log.exists())

    def test_invalid_session_is_reported_and_left_untouched(self):
        self.plan_invalid = True

        result = self.run_restart("--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Non-restorable AI panes left untouched", result.stdout)
        self.assertIn("no saved conversation", result.stdout)
        self.assertIn("no live, restorable AI panes found", result.stdout)
        self.assertEqual(self.current_command(), "sleep")
        self.assertFalse(self.restore_log.exists())

    def test_force_respawns_same_pane_via_the_recovery_executor(self):
        self.tmux(
            "set-option",
            "-p",
            "-t",
            self.target,
            "@tmux-window-wrap-activity",
            "sleep",
        )

        result = self.run_restart("--yes", "--force")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        self.assertEqual(self.current_command(), "claude")
        current_pane_id = self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{pane_id}",
        ).stdout.strip()
        self.assertEqual(current_pane_id, self.pane_id)
        restored_cwd = self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{pane_current_path}",
        ).stdout.strip()
        self.assertEqual(Path(restored_cwd).resolve(), self.tmp.resolve())
        self.assertEqual(self.plan_log.read_text(), "plan\n")
        self.assertFalse(self.restore_log.exists())

    def test_restart_disables_sync_before_restoring_distinct_panes(self):
        second_target = self.tmux(
            "split-window",
            "-h",
            "-P",
            "-F",
            "#{session_name}:#{window_index}.#{pane_index}",
            "-t",
            self.target,
            "-c",
            str(self.tmp),
            "sleep 120",
        ).stdout.strip()
        self.extra_environment = {"TEST_SECOND_TARGET": second_target}
        self.tmux(
            "set-window-option",
            "-t",
            self.target,
            "synchronize-panes",
            "on",
        )

        result = self.run_restart("--yes", "--force")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("disabled SYNC for", result.stdout)
        synchronized = self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{synchronize-panes}",
        ).stdout.strip()
        self.assertEqual(synchronized, "0")
        self.assertEqual(self.current_command(), "claude")
        second_command = self.tmux(
            "display-message",
            "-p",
            "-t",
            second_target,
            "#{pane_current_command}",
        ).stdout.strip()
        self.assertEqual(second_command, "claude")
        self.assertEqual(self.plan_log.read_text(), "plan\n")
        self.assertFalse(self.restore_log.exists())

    def test_batch_restart_does_not_interrupt_healthy_resumed_agents(self):
        interrupted = self.tmp / "agent-interrupted"
        source = self.tmp / "claude.c"
        source.write_text(
            "#include <signal.h>\n#include <stdio.h>\n#include <unistd.h>\n"
            "volatile sig_atomic_t stopped = 0;\n"
            "void stop(int signal) { stopped = 1; }\n"
            "int main(void) {\n"
            "  signal(SIGINT, stop);\n"
            "  while (!stopped) pause();\n"
            f"  FILE *log = fopen({json.dumps(str(interrupted))}, \"w\");\n"
            "  if (log) { fputs(\"interrupted\\n\", log); fclose(log); }\n"
            "  usleep(250000);\n"
            "  return 0;\n}\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["cc", str(source), "-o", str(self.fake_agent)],
            check=True,
            capture_output=True,
            text=True,
        )
        second_target = self.tmux(
            "split-window", "-h", "-P", "-F",
            "#{session_name}:#{window_index}.#{pane_index}",
            "-t", self.target, "-c", str(self.tmp), "sleep 120",
        ).stdout.strip()
        self.extra_environment = {
            "TEST_SECOND_TARGET": second_target,
            "AI_RESTORE_LAUNCH_DELAY": "0.4",
            "AI_RESTORE_MAX_ATTEMPTS": "2",
            "AI_RESTORE_RETRY_DELAY": "0",
            "AI_RESTORE_INTERRUPT_TIMEOUT": "0.05",
        }

        result = self.run_restart("--yes", "--force")

        self.assertFalse(interrupted.exists(), "restart interrupted a healthy Agent")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 2 AI pane(s) resumed", result.stdout)
        for target in (self.target, second_target):
            current = self.tmux(
                "display-message", "-p", "-t", target, "#{pane_current_command}",
            ).stdout.strip()
            self.assertEqual(current, "claude")

    def test_restart_clears_activity_metadata_from_replaced_process(self):
        for option, value in (
            ("@tmux-window-wrap-activity", "sleep"),
            ("@tmux-window-wrap-activity-reporter", "sleep"),
            ("@tmux-window-wrap-activity-updated-at", "1234"),
            ("@tmux-window-wrap-activity-record", '{"version":1}'),
        ):
            self.tmux("set-option", "-p", "-t", self.target, option, value)

        result = self.run_restart("--yes", "--force")

        self.assertEqual(result.returncode, 0, result.stderr)
        for option in (
            "@tmux-window-wrap-activity",
            "@tmux-window-wrap-activity-reporter",
            "@tmux-window-wrap-activity-updated-at",
            "@tmux-window-wrap-activity-record",
        ):
            value = self.tmux(
                "show-options",
                "-pqv",
                "-t",
                self.target,
                option,
            ).stdout.strip()
            self.assertEqual(value, "", option)

    def test_force_cannot_bypass_a_post_confirmation_guard_change(self):
        wrapper = self.tmp / "change-guard-then-execute.py"
        wrapper.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import os
                import shlex
                import subprocess
                import sys

                subprocess.run([
                    *shlex.split(os.environ["AIPANE_TMUX"]),
                    "set-option", "-p", "-t", os.environ["TEST_TARGET"],
                    "@tmux-window-wrap-activity", "changed-after-confirmation",
                ], check=True)
                os.execv({str((ROOT / 'bin' / 'aipane-restore-executor'))!r}, [
                    {str((ROOT / 'bin' / 'aipane-restore-executor'))!r},
                    *sys.argv[1:],
                ])
                """
            ),
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        self.extra_environment = {
            "AIPANE_RESTART_EXECUTOR_COMMAND": str(wrapper),
        }

        result = self.run_restart("--yes", "--force")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pane guard changed", result.stderr)
        self.assertEqual(self.current_command(), "sleep")
        self.assertFalse(self.restore_log.exists())

    def test_dry_run_resolves_terminal_codex_without_repairing_marker(self):
        fake_codex = self.tmp / "codex"
        fake_codex_source = self.tmp / "codex.c"
        fake_codex_source.write_text(
            "#include <unistd.h>\nint main(void) { sleep(120); return 0; }\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["cc", str(fake_codex_source), "-o", str(fake_codex)],
            check=True,
            capture_output=True,
            text=True,
        )
        self.tmux(
            "respawn-pane",
            "-k",
            "-t",
            self.target,
            str(fake_codex),
            "120",
        )
        self.assertEqual(self.current_command(), "codex")

        codex_home = self.tmp / ".codex"
        transcript = (
            codex_home
            / "sessions"
            / "2026"
            / "08"
            / "14"
            / "rollout-2026-08-14T19-00-41-thread-restart.jsonl"
        )
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "turn-restart",
                        "error": {"message": "remote compact failed"},
                        "completed_at": 1_786_707_036,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        history = sqlite3.connect(codex_home / "thread_history_1.sqlite")
        try:
            history.executescript(
                """
                CREATE TABLE thread_turns (
                    thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    rollout_ordinal INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    completed_at INTEGER,
                    PRIMARY KEY (thread_id, turn_id)
                );
                CREATE TABLE thread_history_projection_state (
                    thread_id TEXT PRIMARY KEY,
                    next_rollout_byte_offset INTEGER NOT NULL,
                    next_rollout_ordinal INTEGER NOT NULL
                );
                """
            )
            history.execute(
                "INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?)",
                (
                    "thread-restart",
                    "turn-restart",
                    1,
                    "failed",
                    1_786_707_036,
                ),
            )
            history.execute(
                "INSERT INTO thread_history_projection_state VALUES (?, ?, ?)",
                ("thread-restart", transcript.stat().st_size, 2),
            )
            history.commit()
        finally:
            history.close()
        identity = self.tmux(
            "display-message",
            "-p",
            "-t",
            self.target,
            "#{pane_id}\t#{pane_tty}\t#{socket_path}\t#{pid}\t#{pane_pid}",
        ).stdout.strip().split("\t")
        pane_id, pane_tty, socket_path, server_pid, process_pid = identity
        process_started_at = subprocess.run(
            ["ps", "-p", process_pid, "-o", "lstart="],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        record = json.dumps(
            {
                "version": 1,
                "revision": "revision-restart",
                "generation": "generation-restart",
                "owner": "codex",
                "reported": "busy",
                "updated_at": 1_786_706_587_976,
                "pane": {
                    "id": pane_id,
                    "tty": pane_tty,
                    "socket": socket_path,
                    "server_pid": server_pid,
                },
                "process": {
                    "pid": int(process_pid),
                    "started_at": process_started_at,
                },
                "root": {
                    "session_id": "thread-restart",
                    "turn_id": "turn-restart",
                    "transcript_path": str(transcript),
                    "codex_home": str(codex_home),
                },
            },
            separators=(",", ":"),
        )
        for option, value in (
            ("@tmux-window-wrap-activity", "codex"),
            ("@tmux-window-wrap-activity-reporter", "codex"),
            ("@tmux-window-wrap-activity-updated-at", "1786706587976"),
            ("@tmux-window-wrap-activity-record", record),
        ):
            self.tmux("set-option", "-p", "-t", self.target, option, value)
        self.extra_environment = {"CODEX_HOME": str(codex_home)}

        result = self.run_restart("--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("idle", result.stdout)
        self.assertNotIn("BUSY", result.stdout)
        marker = self.tmux(
            "show-options",
            "-pqv",
            "-t",
            self.target,
            "@tmux-window-wrap-activity",
        ).stdout.strip()
        self.assertEqual(marker, "codex")

    def test_mcode_node_process_title_is_verified_and_duplicate_session_rejected(self):
        sid = "mvs_0123456789abcdef0123456789abcdef"
        node_bin = shutil.which("node")
        if node_bin:
            script = self.tmp / "fake-mcode.js"
            script.write_text(
                'process.title = "minimax-code"; setInterval(() => {}, 1000);\n',
                encoding="utf-8",
            )
            launch_cmd = shlex.join([node_bin, str(script), "--session", sid])
        else:
            source = self.tmp / "minimax-code.c"
            source.write_text(
                "#include <unistd.h>\nint main(void) { sleep(120); return 0; }\n",
                encoding="utf-8",
            )
            binary = self.tmp / "minimax-code"
            subprocess.run(["cc", str(source), "-o", str(binary)], check=True, capture_output=True, text=True)
            launch_cmd = shlex.join([str(binary), "--session", sid])

        self.extra_environment = {
            "TEST_TOOL": "mcode",
            "TEST_SID": sid,
            "TEST_AGENT_COMMAND": launch_cmd,
            "MINIMAX_DATA_DIR": str(self.tmp / "minimax-data"),
            "AI_RESTORE_VERIFY_TIMEOUT": "3",
        }
        result = self.run_restart("--yes", "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified 1 AI pane(s) resumed", result.stdout)
        self.assertEqual(
            json.loads((self.tmp / "aipane-state/restore-pending.json").read_text())["items"],
            [],
        )
        registry = self.tmp / "aipane-state/registry.jsonl"
        binding = json.loads(registry.read_text().splitlines()[-1])
        self.assertEqual((binding["pane"], binding["tool"], binding["sid"]), (self.pane_id, "m", sid))

        # Two panes requesting the same mcode session must be rejected before respawn.
        second = self.tmux(
            "split-window", "-d", "-P", "-F",
            "#{session_name}:#{window_index}.#{pane_index}",
            "-t", self.target, "sleep 120",
        ).stdout.strip()
        self.extra_environment["TEST_SECOND_TARGET"] = second
        before = self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout
        duplicate = self.run_restart("--yes", "--force")
        self.assertNotEqual(duplicate.returncode, 0, duplicate.stdout)
        self.assertIn("session conflict", duplicate.stderr)
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}:#{pane_pid}").stdout, before)


if __name__ == "__main__":
    unittest.main()

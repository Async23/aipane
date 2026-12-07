"""Recovery execution tests: verification, retry, and durable pending intent."""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
EXECUTOR = ROOT / "bin" / "aipane-restore-executor"
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from recovery_plan import seal_plan
from recovery import (
    Attempt,
    RestoreExecutionError,
    RestoreExecutor,
    command_matches,
    is_mcode_command_line,
)
from dsh_sessions import is_dsh_command_line


GROK_SID = "94ea9701-d5e6-4c1f-a4ce-f876266e4629"
MCODE_SID = "mvs_0123456789abcdef0123456789abcdef"


class RestoreExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temp_dir.name)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.runtime_state = self.tmp / "runtime-state"
        self.runtime_state.write_text("zsh\n", encoding="utf-8")
        self.launch_count = self.tmp / "launch-count"
        self.launch_count.write_text("0\n", encoding="utf-8")
        self.tmux_log = self.tmp / "tmux.log"
        self.bind_log = self.tmp / "bind.log"
        self.grok_log = self.tmp / "grok.jsonl"
        self.grok_log.touch()
        self.plan_file = self.tmp / "plan.jsonl"
        self.fake_tmux = self.tmp / "tmux"
        self.fake_bind = self.tmp / "aipane-bind"
        self.write_fake_tmux()
        self.fake_bind.write_text(
            "#!/bin/sh\nprintf 'cwd=%s %s\\n' \"$PWD\" \"$*\" >> \"$BIND_LOG\"\n",
            encoding="utf-8",
        )
        self.fake_bind.chmod(0o755)

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_fake_tmux(self) -> None:
        self.fake_tmux.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                state_path = Path(os.environ["FAKE_RUNTIME_STATE"])
                if os.environ.get("FAKE_PER_PANE_STATE") == "1" and "-t" in args:
                    target = args[args.index("-t") + 1]
                    state_path = state_path.with_name(state_path.name + "-" + target)
                    if not state_path.exists():
                        state_path.write_text("zsh\\n", encoding="utf-8")
                log_path = Path(os.environ["TMUX_LOG"])
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(json.dumps(args) + "\\n")

                command = args[0] if args else ""
                if command == "has-session":
                    raise SystemExit(0)
                if command == "capture-pane":
                    print(os.environ.get(
                        "FAKE_CAPTURE_TEXT",
                        "Couldn't start Grok: startup timed out after 43s.",
                    ))
                    raise SystemExit(0)
                if command == "display-message":
                    if args[-1].startswith("#{"):
                        state = state_path.read_text(encoding="utf-8").strip()
                        value = args[-1]
                        replacements = {
                            "#{pane_current_command}": state,
                            "#{pane_id}": os.environ["FAKE_PANE_ID"],
                            "#{pane_pid}": "8484",
                            "#{pane_tty}": "/dev/aipane-test-nonexistent",
                            "#{socket_path}": "/private/tmp/tmux-test",
                            "#{pid}": "4242",
                            "#{session_name}": "0",
                            "#{window_index}": "4",
                            "#{pane_index}": "1",
                            "#{window_id}": "@1",
                            "#{synchronize-panes}": "0",
                            "#{@tmux-window-wrap-activity}": "",
                            "#{@tmux-window-wrap-activity-reporter}": "",
                            "#{@tmux-window-wrap-activity-updated-at}": "",
                            "#{@tmux-window-wrap-activity-record}": "",
                        }
                        if os.environ.get("FAKE_PER_PANE_STATE") == "1" and "-t" in args:
                            target = args[args.index("-t") + 1]
                            if ":" in target and "." in target:
                                session, coordinate = target.split(":")
                                window, pane = coordinate.split(".")
                                replacements["#{pane_id}"] = "%" + str(1000 + int(window) * 100 + int(pane))
                                replacements["#{session_name}"] = session
                                replacements["#{window_index}"] = window
                                replacements["#{pane_index}"] = pane
                        for marker, replacement in replacements.items():
                            value = value.replace(marker, replacement)
                        print(value)
                    raise SystemExit(0)
                if command == "show-option":
                    print("/bin/sh")
                    raise SystemExit(0)
                if command in {"set-window-option", "set-option"}:
                    raise SystemExit(0)
                if command == "respawn-pane":
                    pending = Path(os.environ["AIPANE_STATE_DIR"]) / "restore-pending.json"
                    target = args[args.index("-t") + 1]
                    persisted_targets = {
                        item["target"]
                        for item in json.loads(pending.read_text(encoding="utf-8"))["items"]
                    } if pending.exists() else set()
                    if target not in persisted_targets:
                        print("pending intent was not persisted", file=sys.stderr)
                        raise SystemExit(7)
                    if os.environ.get("FAKE_RESPAWN_FAIL") == "1":
                        print("synthetic respawn failure", file=sys.stderr)
                        raise SystemExit(8)
                    state_path.write_text("zsh\\n", encoding="utf-8")
                    raise SystemExit(0)
                if command == "send-keys":
                    if "Enter" in args:
                        mode = os.environ["FAKE_LAUNCH_MODE"]
                        count_path = Path(os.environ["FAKE_LAUNCH_COUNT"])
                        count = int(count_path.read_text(encoding="utf-8")) + 1
                        count_path.write_text(f"{count}\\n", encoding="utf-8")
                        if mode == "fail" or (mode == "fail-once" and count == 1):
                            state_path.write_text("zsh\\n", encoding="utf-8")
                        else:
                            state_path.write_text(
                                os.environ["FAKE_RUNNING_COMMAND"] + "\\n",
                                encoding="utf-8",
                            )
                            if mode != "running":
                                with Path(os.environ["GROK_LOG"]).open(
                                    "a", encoding="utf-8"
                                ) as grok_log:
                                    grok_log.write(json.dumps({
                                        "ts": "2026-08-17T03:04:49.935Z",
                                        "pid": 123,
                                        "lvl": "info",
                                        "sid": os.environ["GROK_SID"],
                                        "msg": "session loaded",
                                    }) + "\\n")
                    raise SystemExit(0)
                raise SystemExit(0)
                """
            ),
            encoding="utf-8",
        )
        self.fake_tmux.chmod(0o755)

    def grok_plan(self) -> dict[str, object]:
        return {
            "target": "0:4.1",
            "tool": "grok",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": f"grok --always-approve --resume {GROK_SID}",
            "sid": GROK_SID,
        }

    def run_executor(
        self,
        plan: list[dict[str, object]],
        *,
        launch_mode: str,
        max_attempts: int = 1,
        plan_json: bool = False,
        retry_pending: bool = False,
        report_json: bool = False,
        pane_id: str = "%42",
        guard_pane_id: str | None = None,
        sealed: bool = False,
        capture_text: str | None = None,
        running_command: str = "grok-1.0.4-maco",
        respawn_fail: bool = False,
        lock_held: bool = False,
        guard_overrides: dict[str, str] | None = None,
        launch_delay: float = 0,
        per_pane_state: bool = False,
        extra_environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        dump = self.tmp / "resurrect.txt"
        dump.touch()
        if sealed:
            guarded_plan = []
            for item in plan:
                guard = {
                    "pane_id": guard_pane_id or pane_id,
                    "socket_path": "/private/tmp/tmux-test",
                    "server_pid": "4242",
                    "pane_pid": "8484",
                    "current_command": self.runtime_state.read_text(
                        encoding="utf-8"
                    ).strip(),
                    "activity_marker": "",
                    "activity_reporter": "",
                    "activity_updated_at": "",
                    "activity_record": "",
                }
                if per_pane_state:
                    window, pane = item["target"].split(":")[1].split(".")
                    guard["pane_id"] = "%" + str(1000 + int(window) * 100 + int(pane))
                guard.update(guard_overrides or {})
                guarded_plan.append(
                    {
                        **item,
                        "guard": guard,
                    }
                )
            seal_plan(self.plan_file, dump, guarded_plan)
        else:
            self.plan_file.write_text(
                "".join(json.dumps(item) + "\n" for item in plan),
                encoding="utf-8",
            )
        env = os.environ.copy()
        env.update(
            {
                "AIPANE_STATE_DIR": str(self.state_dir),
                "CODEX_HOME": str(self.tmp / "codex-home"),
                "AIPANE_TMUX": str(self.fake_tmux),
                "AIPANE_BIND_COMMAND": str(self.fake_bind),
                "AIPANE_GROK_LOG": str(self.grok_log),
                "AI_RESTORE_MAX_ATTEMPTS": str(max_attempts),
                "AI_RESTORE_VERIFY_TIMEOUT": "0.15",
                "AI_RESTORE_VERIFY_STABILITY": "0.03",
                "AI_RESTORE_GROK_VERIFY_TIMEOUT": "0.15",
                "AI_RESTORE_RETRY_DELAY": "0.01",
                "AI_RESTORE_LAUNCH_DELAY": str(launch_delay),
                "AI_RESTORE_POLL_INTERVAL": "0.01",
                "FAKE_RUNTIME_STATE": str(self.runtime_state),
                "FAKE_PER_PANE_STATE": "1" if per_pane_state else "0",
                "FAKE_PANE_ID": pane_id,
                "FAKE_LAUNCH_COUNT": str(self.launch_count),
                "FAKE_LAUNCH_MODE": launch_mode,
                "FAKE_RUNNING_COMMAND": running_command,
                "FAKE_RESPAWN_FAIL": "1" if respawn_fail else "0",
                "TMUX_LOG": str(self.tmux_log),
                "BIND_LOG": str(self.bind_log),
                "GROK_LOG": str(self.grok_log),
                "GROK_SID": GROK_SID,
            }
        )
        if capture_text is not None:
            env["FAKE_CAPTURE_TEXT"] = capture_text
        env.update(extra_environment or {})
        if retry_pending:
            arguments = [str(EXECUTOR), "--retry-pending"]
        elif sealed:
            arguments = [
                str(EXECUTOR),
                "--sealed-plan",
                str(self.plan_file),
            ]
        else:
            arguments = [
                str(EXECUTOR),
                "--plan",
                str(self.plan_file),
                "--dump",
                str(dump),
            ]
        if plan_json:
            arguments.append("--plan-json")
        if report_json:
            arguments.append("--report-json")
        if lock_held:
            lock_path = self.state_dir / "restore-executor.lock"
            with lock_path.open("a", encoding="utf-8") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return subprocess.run(
                    arguments,
                    check=False,
                    capture_output=True,
                    text=True,
                    env=env,
                )
        return subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def pending_items(self) -> list[dict[str, object]]:
        pending = self.state_dir / "restore-pending.json"
        if not pending.exists():
            return []
        return json.loads(pending.read_text(encoding="utf-8"))["items"]

    def test_invalid_session_is_an_explicit_failure_without_launching(self):
        plan = {**self.grok_plan(), "tool": "dsh", "kind": "invalid",
                "restorable": False, "sid": "", "command": "dsh-tui"}
        result = self.run_executor([plan], launch_mode="ready")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid=1", result.stdout)
        self.assertIn("0:4.1", result.stderr)
        self.assertIn("dsh", result.stderr)
        self.assertEqual(self.launch_count.read_text().strip(), "0")
        self.assertEqual(self.pending_items(), [])

    def test_invalid_session_is_reported_while_valid_sessions_still_restore(self):
        invalid = {**self.grok_plan(), "target": "0:9.1", "tool": "dsh",
                   "kind": "invalid", "restorable": False,
                   "sid": "", "command": "dsh-tui"}
        result = self.run_executor([self.grok_plan(), invalid], launch_mode="ready", report_json=True)
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["verified"], 1)
        self.assertEqual(report["invalid"], 1)
        self.assertEqual(report["pending"], 0)
        self.assertIn("0:9.1", report["errors"][0])
        self.assertEqual(self.launch_count.read_text().strip(), "1")

    def test_fresh_skips_remain_successful_without_a_missing_session_warning(self):
        fresh = {**self.grok_plan(), "kind": "fresh", "restorable": False,
                 "sid": "", "command": "grok"}
        result = self.run_executor([fresh], launch_mode="ready", report_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["invalid"], 0)
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.launch_count.read_text().strip(), "0")

    def test_running_grok_is_not_verified_before_session_loaded(self):
        result = self.run_executor([self.grok_plan()], launch_mode="running")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pending=1", result.stdout)
        self.assertEqual(
            [item["target"] for item in self.pending_items()],
            ["0:4.1"],
        )
        self.assertFalse(self.bind_log.exists())

    def test_dsh_node_process_without_selected_session_never_counts_as_ready(self):
        plan = {**self.grok_plan(), "tool": "dsh", "command": "dsh-tui --resume exact-session",
                "sid": "exact-session", "dsh_home": str(self.tmp / "isolated-dsh")}
        result = self.run_executor([plan], launch_mode="ready", running_command="node", max_attempts=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pending=1", result.stdout)
        self.assertIn("did not select the requested session", self.pending_items()[0]["last_error"])
        self.assertFalse(self.bind_log.exists())

    def test_dsh_restore_never_interrupts_an_unrelated_existing_node_process(self):
        self.assertFalse(is_dsh_command_line("node /tmp/other.js /Users/test/.local/bin/dsh-tui"))
        self.assertFalse(is_dsh_command_line("node /tmp/other.js /installed/@deepseek-ai/dsh/lib/worker.js"))
        for command in ("node -e dsh", "node --eval dsh", "node -p dsh-tui", "node -r dsh other.js"):
            self.assertFalse(is_dsh_command_line(command))
        self.assertTrue(is_dsh_command_line("node /Users/test/.local/bin/dsh-tui"))
        self.runtime_state.write_text("node\n", encoding="utf-8")
        plan = {**self.grok_plan(), "tool": "dsh", "command": "dsh-tui --resume exact-session",
                "sid": "exact-session", "dsh_home": str(self.tmp / "isolated-dsh")}
        result = self.run_executor([plan], launch_mode="ready", running_command="node", max_attempts=2)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.bind_log.exists())
        self.assertEqual(self.launch_count.read_text().strip(), "0")
        self.assertFalse(any(row[0] == "send-keys" for row in map(json.loads, self.tmux_log.read_text().splitlines())))

    def test_unproven_existing_agent_is_deferred_without_interrupting_it(self):
        self.runtime_state.write_text("grok-1.0.4-maco\n", encoding="utf-8")

        result = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            max_attempts=2,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deferred=1", result.stdout)
        calls = [
            json.loads(line)
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertFalse(any(call[0] == "send-keys" for call in calls))

    def test_pending_intent_does_not_target_a_reused_pane_coordinate(self):
        failed = self.run_executor([self.grok_plan()], launch_mode="fail")
        self.assertNotEqual(failed.returncode, 0)
        sends_before = sum(
            json.loads(line)[0] == "send-keys"
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        )

        reused = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            max_attempts=2,
            pane_id="%99",
        )

        self.assertNotEqual(reused.returncode, 0)
        self.assertIn("deferred=1", reused.stdout)
        sends_after = sum(
            json.loads(line)[0] == "send-keys"
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(sends_after, sends_before)
        self.assertEqual(len(self.pending_items()), 1)

    def test_restoring_same_coordinate_preserves_foreign_server_intent(self):
        for sealed in (False, True):
            with self.subTest(sealed=sealed):
                foreign = {
                    **self.grok_plan(), "created_at": time.time() - 86400,
                    "updated_at": time.time() - 3600, "attempts": 7,
                    "last_error": "foreign failure", "source_dump": "foreign-dump",
                    "pane_id": "%9", "socket_path": "/private/tmp/another-server",
                    "server_pid": "4343",
                }
                (self.state_dir / "restore-pending.json").write_text(json.dumps({
                    "version": 1, "items": [foreign],
                }))
                self.runtime_state.write_text("zsh\n")

                result = self.run_executor([self.grok_plan()], launch_mode="ready", sealed=sealed)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("verified=1 pending=0", result.stdout)
                self.assertEqual(self.pending_items(), [foreign])

    def test_failed_restore_keeps_server_records_distinct(self):
        foreign = {
            **self.grok_plan(), "created_at": time.time() - 86400,
            "updated_at": time.time() - 3600, "attempts": 7,
            "last_error": "foreign failure", "source_dump": "foreign-dump",
            "pane_id": "%42", "socket_path": "/private/tmp/another-server",
            "server_pid": "4343",
        }
        (self.state_dir / "restore-pending.json").write_text(json.dumps({
            "version": 1, "items": [foreign],
        }))

        result = self.run_executor(
            [self.grok_plan()], launch_mode="fail",
            extra_environment={"AI_RESTORE_PENDING_MAX_AGE": "3600"},
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("pending=1", result.stdout)
        records = self.pending_items()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], foreign)
        local = records[1]
        self.assertEqual(local["target"], foreign["target"])
        self.assertEqual(local["socket_path"], "/private/tmp/tmux-test")
        self.assertEqual(local["server_pid"], "4242")
        self.assertEqual(local["attempts"], 1)
        self.assertGreater(local["created_at"], foreign["created_at"])
        preview = self.run_executor([], launch_mode="ready", plan_json=True, retry_pending=True)
        self.assertEqual(json.loads(preview.stdout)["socket_path"], local["socket_path"])

    def test_shared_pending_file_uses_shared_lock_with_another_state_directory(self):
        result = self.run_executor(
            [self.grok_plan()], launch_mode="ready", lock_held=True,
            extra_environment={
                "AIPANE_STATE_DIR": str(self.tmp / "other-state"),
                "AIPANE_RESTORE_PENDING": str(self.state_dir / "restore-pending.json"),
            },
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertFalse(self.tmux_log.exists())
        self.assertEqual(self.pending_items(), [])

    def test_pending_plan_retries_cleanly_when_new_snapshot_lost_the_pane(self):
        failed = self.run_executor([self.grok_plan()], launch_mode="fail")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(len(self.pending_items()), 1)

        shown = self.run_executor([], launch_mode="ready", plan_json=True, retry_pending=True)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        pending_plan = json.loads(shown.stdout)
        self.assertEqual(pending_plan["target"], "0:4.1")
        self.assertTrue(pending_plan["pending"])

        shown_with_same_snapshot = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            plan_json=True,
        )
        self.assertEqual(shown_with_same_snapshot.returncode, 0)
        self.assertNotIn("pending", json.loads(shown_with_same_snapshot.stdout))

        recovered = self.run_executor([], launch_mode="ready")

        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIn("verified=1", recovered.stdout)
        self.assertEqual(self.pending_items(), [])
        binding = self.bind_log.read_text(encoding="utf-8")
        self.assertIn(f"cwd={self.tmp.resolve()}", binding)
        self.assertIn(f"--tool g --sid {GROK_SID}", binding)

        tmux_calls = [
            json.loads(line)
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertTrue(
            any(call[0] == "send-keys" and "C-c" in call for call in tmux_calls)
        )
        self.assertTrue(
            any(call[0] == "send-keys" and "-R" in call for call in tmux_calls)
        )
        self.assertTrue(
            any(
                call[0] == "send-keys"
                and "-l" in call
                and f"cd -- {shlex.quote(str(self.tmp))} && {self.grok_plan()['command']}" in call
                for call in tmux_calls
            )
        )

    def test_snapshot_plan_never_inherits_pending_intent_at_a_reused_coordinate(self):
        failed = self.run_executor([self.grok_plan()], launch_mode="fail")
        self.assertNotEqual(failed.returncode, 0)
        pending = self.pending_items()
        fresh = {**self.grok_plan(), "sid": "", "kind": "fresh", "restorable": False}
        preview = self.run_executor([fresh], launch_mode="ready", plan_json=True, pane_id="%99")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["kind"], "fresh")
        self.assertEqual(json.loads(preview.stdout)["sid"], "")
        empty = self.run_executor([], launch_mode="ready", plan_json=True)
        self.assertEqual(empty.stdout.strip(), "")
        self.assertEqual(self.pending_items(), pending)

    def test_legacy_pending_without_stable_pane_identity_cannot_launch(self):
        failed = self.run_executor([self.grok_plan()], launch_mode="fail")
        self.assertNotEqual(failed.returncode, 0)
        path = self.state_dir / "restore-pending.json"
        payload = json.loads(path.read_text())
        payload["items"][0].pop("pane_id")
        path.write_text(json.dumps(payload))
        before = self.tmux_log.read_bytes()
        result = self.run_executor([], launch_mode="ready", retry_pending=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no stable pane identity", result.stderr)
        calls = [json.loads(line) for line in self.tmux_log.read_bytes()[len(before):].splitlines()]
        self.assertFalse(any(call[0] in {"send-keys", "respawn-pane", "set-option"} for call in calls))
        self.assertEqual(len(self.pending_items()), 1)

    def test_transient_failure_is_retried_and_verified_in_the_same_run(self):
        result = self.run_executor(
            [self.grok_plan()],
            launch_mode="fail-once",
            max_attempts=2,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified=1", result.stdout)
        self.assertEqual(self.pending_items(), [])
        calls = [
            json.loads(line)
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        ]
        literal_launches = [
            call
            for call in calls
            if call[0] == "send-keys"
            and "-l" in call
            and f"cd -- {shlex.quote(str(self.tmp))} && {self.grok_plan()['command']}" in call
        ]
        self.assertEqual(len(literal_launches), 2)

    def test_batch_launch_time_does_not_expire_unobserved_healthy_agents(self):
        plan = [
            {
                **self.grok_plan(),
                "target": target,
                "tool": "claude",
                "command": f"claude --resume {GROK_SID}",
            }
            for target in ("0:4.1", "0:4.2")
        ]

        result = self.run_executor(
            plan,
            launch_mode="running",
            running_command="claude",
            launch_delay=0.2,  # The first pane's 0.15s timeout passes before polling.
            per_pane_state=True,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified=2 pending=0", result.stdout)
        self.assertEqual(self.pending_items(), [])
        self.assertEqual(self.launch_count.read_text().strip(), "2")

    def test_existing_claude_is_found_when_an_mcp_process_is_listed_first(self):
        executor = RestoreExecutor({"AIPANE_STATE_DIR": str(self.state_dir),
                                    "AIPANE_TMUX": str(self.fake_tmux)})
        item = {"tool": "claude", "target": "0:4.1", "sid": GROK_SID}
        processes = [(10, "chrome-devtools-mcp --headless"),
                     (11, f"claude --resume {GROK_SID}")]
        with patch.object(executor.tmux, "foreground_processes", return_value=processes), \
             patch.object(executor.tmux, "pane_identity", return_value=None):
            self.assertTrue(executor.tool_running(item, "2.1.314"))
            self.assertTrue(executor.existing_tool_matches(item, "2.1.314"))

    def test_foreground_processes_orders_group_leader_before_wrapped_children(self):
        executor = RestoreExecutor({"AIPANE_STATE_DIR": str(self.state_dir),
                                    "AIPANE_TMUX": str(self.fake_tmux)})
        ps_output = textwrap.dedent(
            """\
            13557 54003 S+   npm exec @upstash/context7-mcp
            13558 54003 S+   /opt/shopping-mcp
            53845 53845 Ss   -zsh
            54003 54003 S+   /Users/alfheim/.local/bin/agy --dangerously-skip-permissions
            54009 54003 S+   /Applications/Pen.app/mcp-server
            """
        )
        with patch.object(
            executor.tmux,
            "run",
            return_value=subprocess.CompletedProcess(["tmux"], 0, "/dev/ttys109\n", ""),
        ), patch("recovery.subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 0, ps_output, "")) as ps_call:
            listed = executor.tmux.foreground_processes("0:9.1")
            first = executor.tmux.foreground_process("0:9.1")
        self.assertEqual(
            [pid for pid, _ in listed],
            [54003, 13557, 13558, 54009],
        )
        self.assertEqual(first, (54003, "/Users/alfheim/.local/bin/agy --dangerously-skip-permissions"))
        self.assertIn("pgid=", ps_call.call_args.args[0])

    def test_agy_ownership_allows_own_process_behind_mcp_child_and_rejects_foreign(self):
        executor = RestoreExecutor({"AIPANE_STATE_DIR": str(self.state_dir),
                                    "AIPANE_TMUX": str(self.fake_tmux)})
        item = {
            "target": "0:9.1",
            "tool": "agy",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": f"agy --conversation {GROK_SID}",
            "sid": GROK_SID,
            "agy_home": str(self.tmp / ".gemini/antigravity-cli"),
        }
        processes = [
            (13557, "npm exec @upstash/context7-mcp"),
            (54003, "/Users/alfheim/.local/bin/agy --dangerously-skip-permissions"),
        ]
        with patch.object(executor.tmux, "foreground_processes", return_value=processes), \
             patch("agy_sessions.session_writers", return_value={54003}):
            executor.validate_session_ownership([item])
        with patch.object(executor.tmux, "foreground_processes", return_value=processes), \
             patch("agy_sessions.session_writers", return_value={54003, 99999}):
            with self.assertRaisesRegex(RestoreExecutionError, "session conflict"):
                executor.validate_session_ownership([item])

    def test_codex_ownership_and_verify_find_codex_behind_mcp_child(self):
        codex_home = self.tmp / ".codex"
        executor = RestoreExecutor({
            "AIPANE_STATE_DIR": str(self.state_dir),
            "AIPANE_TMUX": str(self.fake_tmux),
            "CODEX_HOME": str(codex_home),
            "AI_RESTORE_VERIFY_STABILITY": "0.01",
            "AI_RESTORE_POLL_INTERVAL": "0.01",
        })
        other_sid = "11111111-1111-4111-8111-111111111111"
        item = {
            "target": "0:4.1",
            "tool": "codex",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": f"codex resume {GROK_SID}",
            "sid": GROK_SID,
            "codex_home": str(codex_home),
        }
        processes = [
            (12000, "chrome-devtools-mcp --headless"),
            (50000, f"codex --yolo resume {GROK_SID}"),
        ]
        with patch.object(executor.tmux, "foreground_processes", return_value=processes):
            with patch("recovery.session_writers", return_value={50000: [{"sid": GROK_SID}]}):
                executor.validate_session_ownership([item])
            with patch("recovery.session_writers", return_value={50000: [{"sid": other_sid}]}):
                with self.assertRaisesRegex(RestoreExecutionError, "selected session changed"):
                    executor.validate_session_ownership([item])
            with patch(
                "recovery.session_writers",
                return_value={50000: [{"sid": GROK_SID}], 88888: [{"sid": GROK_SID}]},
            ):
                with self.assertRaisesRegex(RestoreExecutionError, "session conflict"):
                    executor.validate_session_ownership([item])

        checked_pids: list[int] = []

        def fake_loaded(pid: int, sid: str, home: Path) -> bool:
            checked_pids.append(pid)
            return pid == 50000 and sid == GROK_SID and home == codex_home

        attempt = Attempt(
            item=dict(item),
            verify_timeout=0.5,
            grok_offset=None,
            existing_process=False,
            sent=True,
        )
        with patch.object(executor.tmux, "current_command", return_value="codex"), \
             patch.object(executor.tmux, "capture_visible", return_value=""), \
             patch.object(executor.tmux, "foreground_processes", return_value=processes), \
             patch("recovery.codex_session_loaded", side_effect=fake_loaded):
            verified, failures, blocked = executor.verify_round([attempt])
        self.assertEqual((len(verified), failures, blocked), (1, {}, {}))
        self.assertTrue(checked_pids)
        self.assertEqual(set(checked_pids), {50000})

    def test_existing_tool_and_dsh_retry_ignore_leading_mcp_child(self):
        executor = RestoreExecutor({"AIPANE_STATE_DIR": str(self.state_dir),
                                    "AIPANE_TMUX": str(self.fake_tmux)})
        kimi_item = {"tool": "kimi", "target": "0:4.1", "sid": GROK_SID}
        kimi_processes = [(10, "chrome-devtools-mcp"), (20, f"kimi --auto --session {GROK_SID}")]
        with patch.object(executor.tmux, "foreground_processes", return_value=kimi_processes), \
             patch.object(executor.tmux, "pane_identity", return_value=None):
            self.assertTrue(executor.existing_tool_matches(kimi_item, "kimi"))

        dsh_item = {
            "target": "0:4.1",
            "tool": "dsh",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": f"dsh-tui --resume {GROK_SID}",
            "sid": GROK_SID,
            "pane_id": "%4",
            "socket_path": "/private/tmp/tmux-test",
            "server_pid": "4242",
        }
        dsh_processes = [
            (10, "chrome-devtools-mcp"),
            (20, "node /opt/@deepseek-harness-tui/dsh-tui/bin/dsh-tui.js"),
        ]
        with patch.object(executor.tmux, "pane_identity", return_value=("%4", "/private/tmp/tmux-test", "4242")), \
             patch.object(executor.tmux, "current_command", return_value="node"), \
             patch.object(executor.tmux, "foreground_processes", return_value=dsh_processes), \
             patch.object(executor, "dsh_ready", return_value=False), \
             patch.object(executor.tmux, "send", return_value=False):
            attempt, error = executor.launch(dsh_item, interrupt_running=True)
        self.assertIsNone(attempt)
        self.assertEqual(error, "running Agent did not stop for retry")

    def test_codex_update_prompt_is_blocked_instead_of_verified(self):
        plan = {
            "target": "0:4.1",
            "tool": "codex",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": "codex resume thread-1",
            "sid": "",
        }

        result = self.run_executor(
            [plan],
            launch_mode="ready",
            sealed=True,
            running_command="codex",
            capture_text=(
                "Update available! 0.148.0 -> 0.149.0\n"
                "1. Update now\n2. Skip until next version"
            ),
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("blocked=1", result.stdout)
        self.assertNotIn("verified=1", result.stdout)
        self.assertEqual([item["target"] for item in self.pending_items()], ["0:4.1"])
        self.assertFalse(self.bind_log.exists())

    def test_codex_conversation_lock_reports_actionable_blocker(self):
        plan = {
            **self.grok_plan(), "tool": "codex",
            "command": "codex resume thread-1", "sid": "thread-1",
        }
        result = self.run_executor(
            [plan], launch_mode="ready", sealed=True, running_command="codex",
            report_json=True, max_attempts=2,
            extra_environment={"AI_RESTORE_CODEX_VERIFY_TIMEOUT": "0.15"},
            capture_text=(
                "This conversation is open in\nanother app\n"
                "r to retry\n"
                "Close it there and press R to continue\nhere.\n"
                "r retry   f fork   esc/ctrl-c/q exit"
            ),
        )
        self.assertNotEqual(result.returncode, 0)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual((report["verified"], report["pending"], report["blocked"]), (0, 1, 1))
        self.assertIn("open in another app", report["errors"][0])
        self.assertIn("press R", report["errors"][0])
        self.assertIn("0:4.1", report["errors"][0])
        self.assertIn("open in another app", self.pending_items()[0]["last_error"])
        self.assertEqual(self.launch_count.read_text().strip(), "1")
        self.assertFalse(self.bind_log.exists())

    def test_sealed_restart_persists_intent_before_respawn(self):
        result = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            sealed=True,
            respawn_fail=True,
        )

        self.assertNotEqual(result.returncode, 0)
        pending = self.pending_items()
        self.assertEqual([item["target"] for item in pending], ["0:4.1"])
        self.assertIn("synthetic respawn failure", pending[0]["last_error"])

    def test_sealed_restart_refuses_reused_pane_identity_before_respawn(self):
        result = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            sealed=True,
            pane_id="%99",
            guard_pane_id="%42",
        )

        self.assertNotEqual(result.returncode, 0)
        calls = [
            json.loads(line)
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertFalse(any(call[0] == "respawn-pane" for call in calls))
        self.assertFalse((self.state_dir / "restore-pending.json").exists())

    def test_sealed_restart_guards_process_and_activity_before_respawn(self):
        for changed_guard in (
            {"pane_pid": "9999"},
            {"activity_marker": "busy-after-confirmation"},
        ):
            with self.subTest(changed_guard=changed_guard):
                self.tmux_log.unlink(missing_ok=True)
                result = self.run_executor(
                    [self.grok_plan()],
                    launch_mode="ready",
                    sealed=True,
                    guard_overrides=changed_guard,
                )

                self.assertNotEqual(result.returncode, 0)
                calls = [
                    json.loads(line)
                    for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
                ]
                self.assertFalse(any(call[0] == "respawn-pane" for call in calls))

    def test_sealed_restart_executes_only_its_confirmed_targets(self):
        unrelated = {
            **self.grok_plan(),
            "target": "0:9.1",
            "created_at": time.time(),
            "updated_at": time.time(),
            "attempts": 1,
            "last_error": "older failure",
            "source_dump": "older-dump",
            "pane_id": "%90",
            "socket_path": "/private/tmp/tmux-test",
            "server_pid": "4242",
        }
        (self.state_dir / "restore-pending.json").write_text(
            json.dumps({"version": 1, "updated_at": time.time(), "items": [unrelated]}),
            encoding="utf-8",
        )

        result = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            sealed=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [
            json.loads(line)
            for line in self.tmux_log.read_text(encoding="utf-8").splitlines()
        ]
        literal_targets = [
            call[call.index("-t") + 1]
            for call in calls
            if call[0] == "send-keys" and "-l" in call
        ]
        self.assertEqual(literal_targets, ["0:4.1"])
        self.assertEqual([item["target"] for item in self.pending_items()], ["0:9.1"])

    def test_executor_lock_contention_is_nonzero_and_non_destructive(self):
        result = self.run_executor(
            [self.grok_plan()],
            launch_mode="ready",
            sealed=True,
            lock_held=True,
        )

        self.assertEqual(result.returncode, 3)
        self.assertIn("already running", result.stderr)
        self.assertFalse(self.tmux_log.exists())
        self.assertFalse((self.state_dir / "restore-pending.json").exists())

    def test_mcode_command_matching_distinguishes_minimax_code_from_plain_node(self):
        self.assertTrue(command_matches("mcode", "mcode", allow_ambiguous_node=False))
        self.assertTrue(command_matches("mcode", "minimax-code", allow_ambiguous_node=False))
        self.assertTrue(command_matches("mcode", "node", allow_ambiguous_node=True))
        self.assertFalse(command_matches("mcode", "node", allow_ambiguous_node=False))
        self.assertFalse(command_matches("mcode", "vim"))

        for cmd in (
            "minimax-code",
            "/Users/test/.local/bin/mcode --session " + MCODE_SID,
            "node /Users/test/.local/bin/mcode",
            "node /Users/test/.local/lib/node_modules/@minimax-ai/code/cli.js",
        ):
            with self.subTest(match=cmd):
                self.assertTrue(is_mcode_command_line(cmd))
        for cmd in (
            "node",
            "node /tmp/server.js",
            "node /tmp/other.js /Users/test/.local/bin/mcode",
            "node /tmp/node_modules/@minimax-ai/code-tools/cli.js",
            "node -e minimax-code",
            "python3 worker.py --label mcode",
        ):
            with self.subTest(reject=cmd):
                self.assertFalse(is_mcode_command_line(cmd))

    def test_mcode_restore_verifies_minimax_code_and_binds_tool_m(self):
        plan = {
            "target": "0:4.1",
            "tool": "mcode",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": f"mcode --session {MCODE_SID}",
            "sid": MCODE_SID,
        }
        result = self.run_executor(
            [plan],
            launch_mode="ready",
            running_command="minimax-code",
            max_attempts=1,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verified=1 pending=0", result.stdout)
        self.assertEqual(self.pending_items(), [])
        self.assertIn(f"--tool m --sid {MCODE_SID}", self.bind_log.read_text(encoding="utf-8"))

    def test_mcode_restore_never_verifies_or_interrupts_unrelated_node(self):
        plan = {
            "target": "0:4.1",
            "tool": "mcode",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.tmp),
            "command": f"mcode --session {MCODE_SID}",
            "sid": MCODE_SID,
        }
        # Existing plain node in pane: never interrupted across retries, never verified.
        self.runtime_state.write_text("node\n", encoding="utf-8")
        existing = self.run_executor([plan], launch_mode="ready", running_command="node", max_attempts=2)
        self.assertNotEqual(existing.returncode, 0)
        self.assertFalse(self.bind_log.exists())
        self.assertEqual(self.launch_count.read_text().strip(), "0")
        self.assertFalse(any(row[0] == "send-keys" for row in map(json.loads, self.tmux_log.read_text().splitlines())))

        # Newly launched process showing only plain node without mcode ps identity: never verified.
        self.runtime_state.write_text("zsh\n", encoding="utf-8")
        (self.state_dir / "restore-pending.json").unlink(missing_ok=True)
        launched = self.run_executor([plan], launch_mode="ready", running_command="node", max_attempts=1)
        self.assertNotEqual(launched.returncode, 0)
        self.assertIn("pending=1", launched.stdout)
        self.assertFalse(self.bind_log.exists())

    def test_mcode_existing_node_matches_only_when_foreground_is_minimax_code(self):
        registry = self.state_dir / "registry.jsonl"
        registry.write_text(
            json.dumps({
                "pane": "%42",
                "sock": "/private/tmp/tmux-test",
                "srv": "4242",
                "tool": "m",
                "sid": MCODE_SID,
            }) + "\n",
            encoding="utf-8",
        )
        executor = RestoreExecutor({
            "AIPANE_STATE_DIR": str(self.state_dir),
            "AIPANE_TMUX": str(self.fake_tmux),
            "AIPANE_REGISTRY": str(registry),
        })
        item = {"tool": "mcode", "target": "0:4.1", "sid": MCODE_SID}
        with patch.object(executor.tmux, "pane_identity", return_value=("%42", "/private/tmp/tmux-test", "4242")):
            with patch.object(
                executor.tmux,
                "foreground_processes",
                return_value=[(10, "chrome-devtools-mcp"), (20, "minimax-code")],
            ):
                self.assertTrue(executor.tool_running(item, "node"))
                self.assertTrue(executor.existing_tool_matches(item, "node"))
            with patch.object(
                executor.tmux,
                "foreground_processes",
                return_value=[(20, "node /tmp/server.js")],
            ):
                self.assertFalse(executor.tool_running(item, "node"))
                self.assertFalse(executor.existing_tool_matches(item, "node"))


if __name__ == "__main__":
    unittest.main()

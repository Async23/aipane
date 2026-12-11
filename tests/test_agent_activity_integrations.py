import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INTEGRATIONS = ROOT / "integrations"
WINDOW_WRAP = ROOT / "bin" / "tmux-window-wrap"
ACTIVITY = ROOT / "bin" / "aipane-activity"
CLAUDE_ACTIVITY = ROOT / "bin" / "aipane-claude-activity"
MCODE_ACTIVITY = ROOT / "bin" / "aipane-mcode-activity"
CODEX_NOTIFY = ROOT / "bin" / "aipane-codex-notify"
TMUX_CONFIG = ROOT / "conf" / "tmux-window-wrap.conf"
BUSY_COMMAND = "$HOME/.local/bin/aipane-activity report busy"
IDLE_COMMAND = "$HOME/.local/bin/aipane-activity report idle"
CLAUDE_ACTIVITY_COMMAND = "$HOME/.local/bin/aipane-claude-activity"
MCODE_ACTIVITY_COMMAND = "$HOME/.local/bin/aipane-mcode-activity"
MCODE_NOTIFY_COMMAND = "$HOME/.local/bin/aipane-mcode-notify"


def nested_commands(hook_groups):
    return [
        hook["command"]
        for group in hook_groups
        for hook in group.get("hooks", [])
    ]


class AgentActivityIntegrationTests(unittest.TestCase):
    def load_json_hooks(self, tool):
        path = INTEGRATIONS / tool / "hooks.json"
        return json.loads(path.read_text(encoding="utf-8"))["hooks"]

    def assert_nested_event(self, hooks, event, command):
        self.assertIn(command, nested_commands(hooks[event]))

    def test_canonical_cli_and_compatibility_adapter_share_projection(self):
        socket_name = f"aipane-activity-test-{uuid.uuid4().hex}"
        tmux = ["tmux", "-L", socket_name]
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        try:
            subprocess.run(
                [*tmux, "-f", "/dev/null", "new-session", "-d", "sleep 30"],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            )
            pane_id = subprocess.run(
                [*tmux, "display-message", "-p", "#{pane_id}"],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()
            hook_environment = {
                **environment,
                "AIPANE_TMUX": f"tmux -L {socket_name}",
                "TMUX_PANE": pane_id,
            }

            subprocess.run(
                [str(ACTIVITY), "report", "busy"],
                check=True,
                capture_output=True,
                text=True,
                env=hook_environment,
            )
            marker = subprocess.run(
                [
                    *tmux,
                    "show-options",
                    "-p",
                    "-q",
                    "-v",
                    "-t",
                    pane_id,
                    "@tmux-window-wrap-activity",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()
            self.assertEqual(marker, "sleep")

            subprocess.run(
                [
                    str(WINDOW_WRAP),
                    "activity",
                    "idle",
                    "--socket-name",
                    socket_name,
                    "--pane",
                    pane_id,
                ],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            )
            cleared = subprocess.run(
                [
                    *tmux,
                    "show-options",
                    "-p",
                    "-q",
                    "-v",
                    "-t",
                    pane_id,
                    "@tmux-window-wrap-activity",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()
            self.assertEqual(cleared, "")
        finally:
            subprocess.run(
                [*tmux, "kill-server"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

    def test_claude_hook_fragment_implements_turn_level_contract(self):
        hooks = self.load_json_hooks("claude")

        for event in (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "Stop",
            "StopFailure",
            "TeammateIdle",
            "SessionEnd",
        ):
            self.assert_nested_event(hooks, event, CLAUDE_ACTIVITY_COMMAND)
        self.assertNotIn(
            CLAUDE_ACTIVITY_COMMAND, nested_commands(hooks.get("PermissionRequest", []))
        )

    def test_claude_activity_adapter_tracks_teammate_lifecycle(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            activity_log = home / "activity.log"
            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-activity").chmod(0o755)

            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home),
                    "AIPANE_PYTHON": sys.executable,
                    "TMUX_PANE": "%7",
                    "CLAUDE_CODE_ENTRYPOINT": "cli",
                }
            )

            def report(payload):
                return subprocess.run(
                    [str(CLAUDE_ACTIVITY)],
                    input=json.dumps(payload),
                    check=False,
                    capture_output=True,
                    text=True,
                    env=environment,
                )

            main_start = {
                "hook_event_name": "SessionStart",
                "source": "startup",
            }
            teammate_start = {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "agent_type": "general-purpose",
            }
            pre_tool = {
                "hook_event_name": "PreToolUse",
                "agent_id": "sh-logo-search-a",
                "agent_type": "general-purpose",
                "tool_name": "WebSearch",
            }
            teammate_idle = {
                "hook_event_name": "TeammateIdle",
                "teammate_name": "sh-logo-search-a",
                "team_name": "session-05ca097e",
            }

            for payload in (
                main_start,
                teammate_start,
                pre_tool,
                teammate_idle,
                {"hook_event_name": "SessionStart", "source": "compact"},
            ):
                result = report(payload)
                self.assertEqual(result.returncode, 0, result.stderr)

            self.assertEqual(
                activity_log.read_text(),
                "".join(
                    (
                        "report idle --owner claude|" + json.dumps(main_start),
                        "report busy --owner claude|" + json.dumps(teammate_start),
                        "report busy --owner claude|" + json.dumps(pre_tool),
                        "report idle --owner claude|" + json.dumps(teammate_idle),
                    )
                ),
            )

    def test_claude_desktop_hooks_ignore_inherited_tmux_pane(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            activity_log = home / "activity.log"
            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-activity").chmod(0o755)
            environment = {
                **os.environ,
                "HOME": str(home),
                "AIPANE_PYTHON": sys.executable,
                # A desktop app launched by a terminal agent inherits these.
                "TMUX_PANE": "%115",
                "CODEX_THREAD_ID": "unrelated-terminal-session",
            }
            for entrypoint in ("claude-desktop", "claude-desktop-3p"):
                with self.subTest(entrypoint=entrypoint):
                    activity_log.unlink(missing_ok=True)
                    for event in (
                        "SessionStart", "UserPromptSubmit", "PreToolUse",
                        "Stop", "StopFailure", "TeammateIdle", "SessionEnd",
                    ):
                        result = subprocess.run(
                            [str(CLAUDE_ACTIVITY)],
                            input=json.dumps({
                                "hook_event_name": event,
                                "session_id": "desktop-session",
                                "agent_id": "desktop-child",
                                "agent_type": "general-purpose",
                                "tool_name": "WebFetch",
                            }),
                            capture_output=True,
                            text=True,
                            env={**environment, "CLAUDE_CODE_ENTRYPOINT": entrypoint},
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(
                        activity_log.exists(),
                        "Desktop hooks must not change the launching pane's activity",
                    )

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_nested_claude_hooks_preserve_codex_activity_and_indicator(self):
        socket_name = f"aipane-nested-claude-test-{uuid.uuid4().hex}"
        tmux = ["tmux", "-L", socket_name]
        with tempfile.TemporaryDirectory() as raw_tmp:
            fixture_home = Path(raw_tmp)
            executable = fixture_home / "codex"
            subprocess.run(
                ["cc", "-x", "c", "-o", str(executable), "-"],
                input="#include <unistd.h>\nint main(void) {sleep(60); return 0;}\n",
                text=True, capture_output=True, check=True,
            )
            local_bin = fixture_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            (local_bin / "aipane-activity").symlink_to(ACTIVITY)
            environment = {
                **os.environ,
                "HOME": str(fixture_home),
                "AIPANE_PYTHON": sys.executable,
                "AIPANE_TMUX": f"tmux -L {socket_name}",
                "CLAUDE_CODE_ENTRYPOINT": "cli",
            }
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)

            def run(arguments, payload=None):
                return subprocess.run(
                    arguments,
                    input=json.dumps(payload) if payload is not None else "",
                    env=environment, text=True, capture_output=True, check=True,
                ).stdout.strip()

            try:
                run([*tmux, "-f", "/dev/null", "new-session", "-d", str(executable)])
                pane = run([*tmux, "display-message", "-p", "#{pane_id}"])
                environment["TMUX_PANE"] = pane
                self.assertEqual(
                    run([*tmux, "display-message", "-p", "#{pane_current_command}"]),
                    "codex",
                )

                def projection():
                    return run([
                        *tmux, "show-options", "-pqv", "-t", pane,
                        "@tmux-window-wrap-activity-record",
                    ])

                def render():
                    return run([
                        str(WINDOW_WRAP), "render", "--socket-name", socket_name,
                        "--session-id", "0", "--width", "100", "--line", "0",
                        "--left-width", "0", "--right-width", "0",
                    ])

                for state in ("busy", "idle"):
                    for event in (
                        "SessionStart", "UserPromptSubmit", "PreToolUse", "Stop",
                        "StopFailure", "TeammateIdle", "SessionEnd",
                    ):
                        with self.subTest(parent_state=state, child_event=event):
                            run([str(ACTIVITY), "report", state], {
                                "session_id": "codex-parent",
                                "turn_id": "codex-turn",
                            })
                            original_record = projection()
                            run([str(CLAUDE_ACTIVITY)], {
                                "hook_event_name": event,
                                "source": "startup",
                                "session_id": "nested-claude-test",
                            })
                            self.assertEqual(
                                "▓" in render(), state == "busy",
                                "Nested Claude changed its parent's visible indicator",
                            )
                            self.assertEqual(projection(), original_record)
            finally:
                subprocess.run(
                    [*tmux, "kill-server"], env=environment,
                    capture_output=True, check=False,
                )

    def test_grok_hook_fragment_implements_turn_level_contract(self):
        hooks = self.load_json_hooks("grok")
        self.assert_nested_event(hooks, "UserPromptSubmit", BUSY_COMMAND)
        for event in ("SessionStart", "Stop", "StopFailure", "SessionEnd"):
            self.assert_nested_event(hooks, event, IDLE_COMMAND)

    def test_codex_does_not_report_idle_from_the_blockable_stop_hook(self):
        hooks = self.load_json_hooks("codex")

        self.assert_nested_event(hooks, "UserPromptSubmit", BUSY_COMMAND)
        self.assert_nested_event(hooks, "PreToolUse", BUSY_COMMAND)
        self.assertNotIn(IDLE_COMMAND, nested_commands(hooks.get("Stop", [])))
        for event in ("SessionStart", "SessionEnd"):
            self.assert_nested_event(hooks, event, IDLE_COMMAND)
        self.assertEqual(
            hooks["SessionStart"][0]["matcher"],
            "^(startup|resume|clear)$",
        )
        self.assertNotIn("StopFailure", hooks)

    def test_codex_notify_reports_idle_after_true_turn_completion(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            sessions = home / ".codex" / "sessions" / "2026" / "08" / "12"
            local_bin.mkdir(parents=True)
            sessions.mkdir(parents=True)
            activity_log = home / "activity.log"
            bind_log = home / "bind.log"
            notify_log = home / "notify.log"
            thread_id = "019ff4e2-e2b8-72e2-bbd9-4e9069fd8c48"
            session_meta = {
                "type": "session_meta",
                "payload": {
                    "id": thread_id,
                    "source": "cli",
                },
            }
            (sessions / f"rollout-2026-08-12T15-32-17-{thread_id}.jsonl").write_text(
                json.dumps(session_meta) + "\n",
                encoding="utf-8",
            )

            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-bind").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {bind_log}\n",
                encoding="utf-8",
            )
            notifier = home / "notify"
            notifier.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> {notify_log}\n",
                encoding="utf-8",
            )
            for command in (*local_bin.iterdir(), notifier):
                command.chmod(0o755)

            payload = json.dumps(
                {
                    "type": "agent-turn-complete",
                    "thread-id": thread_id,
                    "turn-id": "turn-root",
                }
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home),
                    "CODEX_HOME": str(home / ".codex"),
                    "AIPANE_PYTHON": sys.executable,
                    "AIPANE_CODEX_REAL_NOTIFY": str(notifier),
                    "TMUX_PANE": "%7",
                }
            )
            result = subprocess.run(
                [str(CODEX_NOTIFY), payload],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not bind_log.exists():
                time.sleep(0.01)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                activity_log.read_text(),
                f"report idle|{payload}",
            )
            self.assertIn(f"--tool x --sid {thread_id}", bind_log.read_text())
            self.assertEqual(notify_log.read_text(), payload + "\n")

    def test_codex_subagent_completion_keeps_parent_busy_and_binds_parent(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            sessions = home / ".codex" / "sessions" / "2026" / "08" / "12"
            sessions.mkdir(parents=True)
            activity_log = home / "activity.log"
            bind_log = home / "bind.log"
            notify_log = home / "notify.log"
            parent_id = "019ff626-3d48-7be3-9106-ed7cd1f2b1f8"
            child_id = "019ff628-1d69-7f01-a75a-028abb9ad39b"
            session_meta = {
                "type": "session_meta",
                "payload": {
                    "id": child_id,
                    "source": {
                        "subagent": {
                            "thread_spawn": {"parent_thread_id": parent_id}
                        }
                    },
                },
            }
            (sessions / f"rollout-2026-08-12T21-27-31-{child_id}.jsonl").write_text(
                json.dumps(session_meta) + "\n",
                encoding="utf-8",
            )

            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-bind").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {bind_log}\n",
                encoding="utf-8",
            )
            notifier = home / "notify"
            notifier.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> {notify_log}\n",
                encoding="utf-8",
            )
            for command in (*local_bin.iterdir(), notifier):
                command.chmod(0o755)

            payload = json.dumps(
                {"type": "agent-turn-complete", "thread-id": child_id}
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home),
                    "CODEX_HOME": str(home / ".codex"),
                    "AIPANE_PYTHON": sys.executable,
                    "AIPANE_CODEX_REAL_NOTIFY": str(notifier),
                    "TMUX_PANE": "%7",
                }
            )
            result = subprocess.run(
                [str(CODEX_NOTIFY), payload],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not bind_log.exists():
                time.sleep(0.01)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(activity_log.exists())
            self.assertIn(f"--tool x --sid {parent_id}", bind_log.read_text())
            self.assertNotIn(child_id, bind_log.read_text())
            self.assertEqual(notify_log.read_text(), payload + "\n")

    def test_codex_active_goal_completion_keeps_parent_busy(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            codex_home = home / ".codex"
            local_bin.mkdir(parents=True)
            codex_home.mkdir()
            activity_log = home / "activity.log"
            bind_log = home / "bind.log"
            notify_log = home / "notify.log"
            thread_id = "019ff626-3d48-7be3-9106-ed7cd1f2b1f8"
            sessions = codex_home / "sessions" / "2026" / "08" / "12"
            sessions.mkdir(parents=True)
            (sessions / f"rollout-2026-08-12T21-27-31-{thread_id}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {"id": thread_id, "source": "cli"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            connection = sqlite3.connect(codex_home / "goals_1.sqlite")
            try:
                connection.execute(
                    "CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY, status TEXT)"
                )
                connection.execute(
                    "INSERT INTO thread_goals(thread_id, status) VALUES (?, 'active')",
                    (thread_id,),
                )
                connection.commit()
            finally:
                connection.close()

            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-bind").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {bind_log}\n",
                encoding="utf-8",
            )
            notifier = home / "notify"
            notifier.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> {notify_log}\n",
                encoding="utf-8",
            )
            for command in (*local_bin.iterdir(), notifier):
                command.chmod(0o755)

            payload = json.dumps(
                {
                    "type": "agent-turn-complete",
                    "thread-id": thread_id,
                    "turn-id": "turn-goal",
                }
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home),
                    "CODEX_HOME": str(home / ".codex"),
                    "AIPANE_PYTHON": sys.executable,
                    "AIPANE_CODEX_REAL_NOTIFY": str(notifier),
                    "TMUX_PANE": "%7",
                }
            )
            result = subprocess.run(
                [str(CODEX_NOTIFY), payload],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not bind_log.exists():
                time.sleep(0.01)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                activity_log.read_text(),
                f"report busy|{payload}",
            )
            self.assertIn(f"--tool x --sid {thread_id}", bind_log.read_text())
            self.assertEqual(notify_log.read_text(), payload + "\n")

    def test_codex_goal_store_failure_keeps_parent_busy(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            codex_home = home / ".codex"
            sessions = codex_home / "sessions" / "2026" / "08" / "12"
            local_bin.mkdir(parents=True)
            sessions.mkdir(parents=True)
            activity_log = home / "activity.log"
            bind_log = home / "bind.log"
            notify_log = home / "notify.log"
            thread_id = "019ff626-3d48-7be3-9106-ed7cd1f2b1f8"
            (sessions / f"rollout-2026-08-12T21-27-31-{thread_id}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {"id": thread_id, "source": "cli"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (codex_home / "goals_1.sqlite").write_text(
                "not a sqlite database",
                encoding="utf-8",
            )
            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-bind").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {bind_log}\n",
                encoding="utf-8",
            )
            notifier = home / "notify"
            notifier.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> {notify_log}\n",
                encoding="utf-8",
            )
            for command in (*local_bin.iterdir(), notifier):
                command.chmod(0o755)
            payload = json.dumps(
                {
                    "type": "agent-turn-complete",
                    "thread-id": thread_id,
                    "turn-id": "turn-goal-unknown",
                }
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home),
                    "CODEX_HOME": str(home / ".codex"),
                    "AIPANE_PYTHON": sys.executable,
                    "AIPANE_CODEX_REAL_NOTIFY": str(notifier),
                    "TMUX_PANE": "%7",
                }
            )

            result = subprocess.run(
                [str(CODEX_NOTIFY), payload],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            # The binding callback is detached from the notification process.
            # Wait for its write before TemporaryDirectory removes its target.
            deadline = time.monotonic() + 2
            expected_bind = f"--tool x --sid {thread_id}\n"
            while time.monotonic() < deadline:
                if bind_log.exists() and bind_log.read_text() == expected_bind:
                    break
                time.sleep(0.01)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                activity_log.read_text(),
                f"report busy|{payload}",
            )
            self.assertEqual(bind_log.read_text(), expected_bind)
            self.assertEqual(notify_log.read_text(), payload + "\n")

    def test_codex_unknown_completion_cannot_clear_or_rebind_pane(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            activity_log = home / "activity.log"
            bind_log = home / "bind.log"
            notify_log = home / "notify.log"
            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-bind").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {bind_log}\n",
                encoding="utf-8",
            )
            notifier = home / "notify"
            notifier.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> {notify_log}\n",
                encoding="utf-8",
            )
            for command in (*local_bin.iterdir(), notifier):
                command.chmod(0o755)
            payload = json.dumps(
                {
                    "type": "agent-turn-complete",
                    "thread-id": "thread-without-rollout",
                    "turn-id": "turn-unknown",
                }
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home),
                    "AIPANE_PYTHON": sys.executable,
                    "AIPANE_CODEX_REAL_NOTIFY": str(notifier),
                    "TMUX_PANE": "%7",
                }
            )

            result = subprocess.run(
                [str(CODEX_NOTIFY), payload],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(activity_log.exists())
            self.assertFalse(bind_log.exists())
            self.assertEqual(notify_log.read_text(), payload + "\n")

    def test_codex_session_end_respects_three_second_timeout_limit(self):
        hooks = self.load_json_hooks("codex")

        session_end_hook = hooks["SessionEnd"][0]["hooks"][0]
        self.assertEqual(session_end_hook["timeout"], 3)

    def test_kimi_turn_started_hook_covers_non_user_turn_origins(self):
        path = INTEGRATIONS / "kimi" / "hooks.toml"
        hooks = tomllib.loads(path.read_text(encoding="utf-8"))["hooks"]
        commands = {hook["event"]: hook["command"] for hook in hooks}

        self.assertEqual(commands["TurnStarted"], BUSY_COMMAND)
        self.assertNotIn("UserPromptSubmit", commands)
        for event in ("SessionStart", "Stop", "StopFailure", "Interrupt", "SessionEnd"):
            self.assertEqual(commands[event], IDLE_COMMAND)
        self.assertNotIn("PermissionRequest", commands)
        self.assertNotIn("PermissionResult", commands)

    def test_renderer_has_no_terminal_title_activity_input(self):
        script = WINDOW_WRAP.read_text(encoding="utf-8")
        config = TMUX_CONFIG.read_text(encoding="utf-8")

        self.assertNotIn("pane_title", script)
        self.assertNotIn("pane_title", config)
        self.assertNotIn("CODEX_WORKING_SPINNER", script)

    def test_mcode_hook_fragment_implements_contract(self):
        raw = json.loads((INTEGRATIONS / "mcode" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIs(raw.get("enabled"), True)
        hooks = raw["hooks"]

        for event in (
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PreToolUse",
            "PermissionRequest",
            "PostToolUse",
            "Stop",
        ):
            self.assert_nested_event(hooks, event, MCODE_ACTIVITY_COMMAND)

        self.assert_nested_event(hooks, "PermissionRequest", MCODE_NOTIFY_COMMAND)
        self.assert_nested_event(hooks, "Stop", MCODE_NOTIFY_COMMAND)
        ask_groups = [
            group
            for group in hooks["PreToolUse"]
            if group.get("matcher") == "ask_user"
        ]
        self.assertEqual(len(ask_groups), 1)
        self.assertIn(MCODE_NOTIFY_COMMAND, nested_commands(ask_groups))

        for event, groups in hooks.items():
            for group in groups:
                matcher = group.get("matcher")
                if matcher is not None:
                    self.assertNotIn("(?", matcher, f"mcode rejects lookaround in {event}")
                for handler in group.get("hooks", []):
                    timeout = handler.get("timeout")
                    self.assertIsInstance(timeout, int)
                    self.assertGreaterEqual(timeout, 1)
                    self.assertLessEqual(timeout, 10)

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_mcode_activity_adapter_tracks_live_tmux_pane_and_binds_session(self):
        socket_name = f"aipane-mcode-activity-test-{uuid.uuid4().hex}"
        tmux = ["tmux", "-L", socket_name]
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            executable = tmp / "minimax-code"
            subprocess.run(
                ["cc", "-x", "c", "-o", str(executable), "-"],
                input="#include <unistd.h>\nint main(void) {sleep(60); return 0;}\n",
                text=True,
                capture_output=True,
                check=True,
            )
            state_dir = tmp / "state"
            registry = state_dir / "registry.jsonl"
            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            try:
                subprocess.run(
                    [*tmux, "-f", "/dev/null", "new-session", "-d", str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=environment,
                )
                deadline = time.monotonic() + 3.0
                pane_id = ""
                while time.monotonic() < deadline:
                    info = subprocess.run(
                        [*tmux, "display-message", "-p", "#{pane_id}\t#{pane_current_command}"],
                        check=True,
                        capture_output=True,
                        text=True,
                        env=environment,
                    ).stdout.strip().split("\t")
                    if len(info) == 2 and info[1] == "minimax-code":
                        pane_id = info[0]
                        break
                    time.sleep(0.05)
                self.assertTrue(pane_id, "minimax-code pane did not start")

                hook_env = {
                    **environment,
                    "HOME": str(tmp),
                    "AIPANE_STATE_DIR": str(state_dir),
                    "AIPANE_REGISTRY": str(registry),
                    "AIPANE_TMUX": f"tmux -L {socket_name}",
                    "TMUX_PANE": pane_id,
                }
                sid = "mvs_0123456789abcdef0123456789abcdef"

                def run_hook(payload):
                    proc = subprocess.run(
                        [str(MCODE_ACTIVITY)],
                        input=json.dumps(payload),
                        check=False,
                        capture_output=True,
                        text=True,
                        env=hook_env,
                        timeout=5,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout, "")

                def show_opt(name):
                    return subprocess.run(
                        [*tmux, "show-options", "-p", "-q", "-v", "-t", pane_id, name],
                        check=True,
                        capture_output=True,
                        text=True,
                        env=environment,
                    ).stdout.strip()

                run_hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(tmp)})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "")
                record = json.loads(show_opt("@tmux-window-wrap-activity-record"))
                self.assertEqual(record["agent"], "mcode")
                self.assertEqual(record["mcode"]["session_id"], sid)
                self.assertTrue(registry.is_file())
                bindings = [json.loads(line) for line in registry.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(bindings), 1)
                self.assertEqual(bindings[0]["tool"], "m")
                self.assertEqual(bindings[0]["sid"], sid)
                self.assertEqual(bindings[0]["pane"], pane_id)
                self.assertIsInstance(bindings[0]["srv"], str)

                run_hook({"hook_event_name": "UserPromptSubmit", "session_id": sid, "turn_id": "t1", "cwd": str(tmp)})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "minimax-code")
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "")

                run_hook({"hook_event_name": "PreToolUse", "tool_name": "ask_user", "session_id": sid, "turn_id": "t1"})
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "minimax-code")

                # Subagent Stop must not clear busy/waiting.
                run_hook({"hook_event_name": "Stop", "session_id": "mvs_sub", "agent_id": "sub-1"})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "minimax-code")
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "minimax-code")

                run_hook({"hook_event_name": "PostToolUse", "tool_name": "ask_user", "session_id": sid, "turn_id": "t1"})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "minimax-code")
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "")

                run_hook({"hook_event_name": "Stop", "session_id": sid, "turn_id": "t1"})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "")

                run_hook({"hook_event_name": "SessionEnd", "session_id": sid})
                self.assertEqual(show_opt("@tmux-window-wrap-activity-record"), "")
                self.assertEqual(show_opt("@tmux-window-wrap-activity-reporter"), "")
            finally:
                subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, text=True, env=environment)

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_mcode_delayed_session_end_does_not_clobber_dsh_runtime_on_node_pane(self):
        socket_name = f"aipane-mcode-dsh-guard-{uuid.uuid4().hex}"
        tmux = ["tmux", "-L", socket_name]
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            executable = tmp / "node"
            subprocess.run(
                ["cc", "-x", "c", "-o", str(executable), "-"],
                input="#include <unistd.h>\nint main(void) {sleep(60); return 0;}\n",
                text=True,
                capture_output=True,
                check=True,
            )
            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            try:
                subprocess.run(
                    [*tmux, "-f", "/dev/null", "new-session", "-d", str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=environment,
                )
                deadline = time.monotonic() + 3.0
                pane_id = ""
                while time.monotonic() < deadline:
                    info = subprocess.run(
                        [*tmux, "display-message", "-p", "#{pane_id}\t#{pane_current_command}"],
                        check=True,
                        capture_output=True,
                        text=True,
                        env=environment,
                    ).stdout.strip().split("\t")
                    if len(info) == 2 and info[1] == "node":
                        pane_id = info[0]
                        break
                    time.sleep(0.05)
                self.assertTrue(pane_id, "node pane did not start")

                dsh_record = json.dumps(
                    {
                        "version": 1,
                        "revision": "rev-dsh",
                        "owner": "node",
                        "reported": "busy",
                        "dsh_runtime": {"path": str(tmp / "dsh.json"), "pid": 99999, "sequence": 1},
                    },
                    separators=(",", ":"),
                )
                subprocess.run(
                    [*tmux, "set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "node"],
                    check=True,
                    env=environment,
                )
                subprocess.run(
                    [*tmux, "set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity-record", dsh_record],
                    check=True,
                    env=environment,
                )

                hook_env = {
                    **environment,
                    "HOME": str(tmp),
                    "AIPANE_TMUX": f"tmux -L {socket_name}",
                    "TMUX_PANE": pane_id,
                }
                proc = subprocess.run(
                    [str(MCODE_ACTIVITY)],
                    input=json.dumps(
                        {
                            "hook_event_name": "SessionEnd",
                            "session_id": "mvs_old0000000000000000000000000000",
                        }
                    ),
                    check=False,
                    capture_output=True,
                    text=True,
                    env=hook_env,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, "")

                remaining_record = subprocess.run(
                    [*tmux, "show-options", "-p", "-q", "-v", "-t", pane_id, "@tmux-window-wrap-activity-record"],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=environment,
                ).stdout.strip()
                remaining_marker = subprocess.run(
                    [*tmux, "show-options", "-p", "-q", "-v", "-t", pane_id, "@tmux-window-wrap-activity"],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=environment,
                ).stdout.strip()
                self.assertEqual(remaining_record, dsh_record)
                self.assertEqual(remaining_marker, "node")
            finally:
                subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, text=True, env=environment)

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_mcode_session_end_while_waiting_or_busy_wakes_once(self):
        import shlex

        socket_name = f"aipane-mcode-wake-test-{uuid.uuid4().hex}"
        tmux_bin = shutil.which("tmux") or "tmux"
        tmux = [tmux_bin, "-L", socket_name]
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            executable = tmp / "minimax-code"
            subprocess.run(
                ["cc", "-x", "c", "-o", str(executable), "-"],
                input="#include <unistd.h>\nint main(void) {sleep(60); return 0;}\n",
                text=True,
                capture_output=True,
                check=True,
            )
            tmux_log = tmp / "tmux.log"
            tmux_wrapper = tmp / "tmux-wrap.sh"
            tmux_wrapper.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(tmux_log))}\n"
                f"exec {shlex.quote(tmux_bin)} -L {shlex.quote(socket_name)} \"$@\"\n",
                encoding="utf-8",
            )
            tmux_wrapper.chmod(0o755)
            state_dir = tmp / "state"
            registry = state_dir / "registry.jsonl"
            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            try:
                subprocess.run(
                    [*tmux, "-f", "/dev/null", "new-session", "-d", str(executable)],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=environment,
                )
                deadline = time.monotonic() + 3.0
                pane_id = ""
                while time.monotonic() < deadline:
                    info = subprocess.run(
                        [*tmux, "display-message", "-p", "#{pane_id}\t#{pane_current_command}"],
                        check=True,
                        capture_output=True,
                        text=True,
                        env=environment,
                    ).stdout.strip().split("\t")
                    if len(info) == 2 and info[1] == "minimax-code":
                        pane_id = info[0]
                        break
                    time.sleep(0.05)
                self.assertTrue(pane_id, "minimax-code pane did not start")

                hook_env = {
                    **environment,
                    "HOME": str(tmp),
                    "AIPANE_STATE_DIR": str(state_dir),
                    "AIPANE_REGISTRY": str(registry),
                    "AIPANE_TMUX": shlex.quote(str(tmux_wrapper)),
                    "TMUX_PANE": pane_id,
                }
                sid = "mvs_0123456789abcdef0123456789abcdef"

                def run_hook(payload):
                    proc = subprocess.run(
                        [str(MCODE_ACTIVITY)],
                        input=json.dumps(payload),
                        check=False,
                        capture_output=True,
                        text=True,
                        env=hook_env,
                        timeout=5,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout, "")

                def show_opt(name):
                    return subprocess.run(
                        [*tmux, "show-options", "-p", "-q", "-v", "-t", pane_id, name],
                        check=True,
                        capture_output=True,
                        text=True,
                        env=environment,
                    ).stdout.strip()

                def wake_calls() -> int:
                    if not tmux_log.exists():
                        return 0
                    return sum(
                        1
                        for line in tmux_log.read_text(encoding="utf-8").splitlines()
                        if "set-environment -g TMUX_WINDOW_WRAP_GENERATION" in line
                    )

                # 1. SessionEnd while busy + waiting wakes exactly once.
                run_hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(tmp)})
                run_hook({"hook_event_name": "UserPromptSubmit", "session_id": sid, "turn_id": "t1", "cwd": str(tmp)})
                run_hook({"hook_event_name": "PreToolUse", "tool_name": "ask_user", "session_id": sid, "turn_id": "t1"})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "minimax-code")
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "minimax-code")
                tmux_log.write_text("", encoding="utf-8")

                run_hook({"hook_event_name": "SessionEnd", "session_id": sid})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "")
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "")
                self.assertEqual(show_opt("@tmux-window-wrap-activity-record"), "")
                self.assertEqual(wake_calls(), 1)

                # 2. SessionEnd while busy (not waiting) also wakes exactly once.
                run_hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(tmp)})
                run_hook({"hook_event_name": "UserPromptSubmit", "session_id": sid, "turn_id": "t2", "cwd": str(tmp)})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "minimax-code")
                self.assertEqual(show_opt("@tmux-window-wrap-waiting"), "")
                tmux_log.write_text("", encoding="utf-8")

                run_hook({"hook_event_name": "SessionEnd", "session_id": sid})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "")
                self.assertEqual(show_opt("@tmux-window-wrap-activity-record"), "")
                self.assertEqual(wake_calls(), 1)

                # 3. SessionEnd while idle (metadata-only) clears without waking.
                run_hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(tmp)})
                self.assertEqual(show_opt("@tmux-window-wrap-activity"), "")
                tmux_log.write_text("", encoding="utf-8")

                run_hook({"hook_event_name": "SessionEnd", "session_id": sid})
                self.assertEqual(show_opt("@tmux-window-wrap-activity-record"), "")
                self.assertEqual(show_opt("@tmux-window-wrap-activity-reporter"), "")
                self.assertEqual(wake_calls(), 0)
            finally:
                subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, text=True, env=environment)

    def test_claude_activity_bg_worker_touches_wake_file_without_touching_tmux(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp) / "home"
            xdg_state = Path(raw_tmp) / "xdg-state"
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            activity_log = home / "activity.log"
            (local_bin / "aipane-activity").write_text(
                "#!/bin/sh\n"
                f"printf '%s|' \"$*\" >> {activity_log}\n"
                f"cat >> {activity_log}\n",
                encoding="utf-8",
            )
            (local_bin / "aipane-activity").chmod(0o755)

            base_env = os.environ.copy()
            base_env.pop("TMUX", None)
            base_env.pop("TMUX_PANE", None)
            base_env.pop("CLAUDE_CODE_SESSION_KIND", None)
            base_env.pop("CLAUDE_JOB_DIR", None)
            base_env.pop("XDG_STATE_HOME", None)
            base_env["HOME"] = str(home)
            base_env["AIPANE_PYTHON"] = sys.executable

            # 1. CLAUDE_CODE_SESSION_KIND=bg with custom XDG_STATE_HOME.
            env_bg = {
                **base_env,
                "CLAUDE_CODE_SESSION_KIND": "bg",
                "XDG_STATE_HOME": str(xdg_state),
            }
            res1 = subprocess.run(
                [str(CLAUDE_ACTIVITY)],
                input=json.dumps({"hook_event_name": "Stop", "session_id": "5058f58b-1111"}),
                check=False,
                capture_output=True,
                text=True,
                env=env_bg,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertEqual(res1.stdout, "")
            wake_xdg = xdg_state / "aipane" / "claude-bg-wake"
            self.assertTrue(wake_xdg.is_file())
            first_token = wake_xdg.read_text(encoding="utf-8").strip()
            self.assertTrue(first_token)
            self.assertFalse(activity_log.exists())

            # Second bg hook updates the wake file cleanly.
            res2 = subprocess.run(
                [str(CLAUDE_ACTIVITY)],
                input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "5058f58b-1111"}),
                check=False,
                capture_output=True,
                text=True,
                env=env_bg,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            second_token = wake_xdg.read_text(encoding="utf-8").strip()
            self.assertTrue(second_token)
            self.assertNotEqual(first_token, second_token)
            self.assertFalse(activity_log.exists())

            # 2. CLAUDE_JOB_DIR non-empty without XDG_STATE_HOME falls back to ~/.local/state.
            env_job_dir = {
                **base_env,
                "CLAUDE_JOB_DIR": str(home / ".claude" / "jobs" / "5058f58b"),
            }
            res3 = subprocess.run(
                [str(CLAUDE_ACTIVITY)],
                input=json.dumps({"hook_event_name": "PreToolUse"}),
                check=False,
                capture_output=True,
                text=True,
                env=env_job_dir,
            )
            self.assertEqual(res3.returncode, 0, res3.stderr)
            wake_default = home / ".local" / "state" / "aipane" / "claude-bg-wake"
            self.assertTrue(wake_default.is_file())
            self.assertTrue(wake_default.read_text(encoding="utf-8").strip())
            self.assertFalse(activity_log.exists())

            # 3. When TMUX_PANE IS set, existing reporting path runs unchanged.
            env_pane = {
                **base_env,
                "TMUX_PANE": "%197",
                "CLAUDE_CODE_SESSION_KIND": "bg",
            }
            payload = {"hook_event_name": "UserPromptSubmit", "session_id": "fg-1"}
            res4 = subprocess.run(
                [str(CLAUDE_ACTIVITY)],
                input=json.dumps(payload),
                check=False,
                capture_output=True,
                text=True,
                env=env_pane,
            )
            self.assertEqual(res4.returncode, 0, res4.stderr)
            self.assertEqual(
                activity_log.read_text(encoding="utf-8"),
                "report busy --owner claude|" + json.dumps(payload),
            )


if __name__ == "__main__":
    unittest.main()

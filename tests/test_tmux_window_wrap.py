import fcntl
import io
import json
import os
import pty
import re
import runpy
import select
import shlex
import signal
import sqlite3
import statistics
import struct
import subprocess
import sys
import termios
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin/tmux-window-wrap"
CONFIG = ROOT / "conf/tmux-window-wrap.conf"
TEST_ACTIVITY_PALETTES = {
    "light": {
        "inactive": (
            "010101",
            "020202",
            "030303",
            "040404",
            "050505",
            "060606",
            "070707",
            "080808",
            "090909",
            "0A0A0A",
            "0B0B0B",
            "0C0C0C",
            "0D0D0D",
        ),
        "active": (
            "010000",
            "020000",
            "030000",
            "040000",
            "050000",
            "060000",
            "070000",
            "080000",
            "090000",
            "0A0000",
            "0B0000",
            "0C0000",
            "0D0000",
        ),
    },
    "dark": {
        "inactive": (
            "000100",
            "000200",
            "000300",
            "000400",
            "000500",
            "000600",
            "000700",
            "000800",
            "000900",
            "000A00",
            "000B00",
            "000C00",
            "000D00",
        ),
        "active": (
            "000001",
            "000002",
            "000003",
            "000004",
            "000005",
            "000006",
            "000007",
            "000008",
            "000009",
            "00000A",
            "00000B",
            "00000C",
            "00000D",
        ),
    },
}


class WindowWrapCliTests(unittest.TestCase):
    def patch_activity_factory(self, factory):
        patcher = mock.patch("agent_activity.AgentActivity", factory)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def maximum_tmux_format_depth(value):
        depth = 0
        maximum = 0
        index = 0
        while index < len(value):
            if value.startswith("#{", index):
                depth += 1
                maximum = max(maximum, depth)
                index += 2
                continue
            if value[index] == "}":
                depth -= 1
            index += 1
        return maximum

    def run_cli(self, arguments, payload):
        completed = subprocess.run(
            [SCRIPT, *arguments],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout

    def run_plan(self, payload):
        output = self.run_cli(["plan"], payload)
        return json.loads(output)

    def run_render(self, payload, line):
        return self.run_cli(["render", "--line", str(line)], payload).rstrip("\n")

    def test_render_does_not_load_activity_evidence_detectors(self):
        # Exercise a fresh CLI process: cached imports in the test runner hide
        # the startup cost paid on every window movement.
        program = (
            "import builtins, runpy, sys\n"
            "original_import = builtins.__import__\n"
            "def import_without_detectors(name, *args, **kwargs):\n"
            "    if name in {'agent_activity', 'sqlite3', 'dsh_activity'}:\n"
            "        raise AssertionError('render loaded evidence detector: ' + name)\n"
            "    return original_import(name, *args, **kwargs)\n"
            "builtins.__import__ = import_without_detectors\n"
            "sys.argv = [sys.argv[1], 'render', '--line', '0']\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        payload = {
            "width": 80, "left_width": 0, "right_width": 0, "active": "@1",
            "windows": [{"id": "@1", "index": "1", "name": "手册", "label": " 1:手册 "}],
        }
        completed = subprocess.run(
            [sys.executable, "-c", program, str(SCRIPT)],
            input=json.dumps(payload), text=True, capture_output=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("1:手册", completed.stdout)

    def test_activity_without_tmux_pane_is_a_silent_noop(self):
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)

        completed = subprocess.run(
            [SCRIPT, "activity", "busy"],
            text=True,
            capture_output=True,
            check=False,
            env=environment,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(completed.stderr, "")

    def test_agent_command_detection_uses_process_identity_not_arguments(self):
        namespace = runpy.run_path(str(SCRIPT))
        runs_agent = namespace["command_runs_ai_tool"]

        for command in (
            "/opt/homebrew/bin/codex --yolo",
            "/opt/homebrew/bin/grok-1.0.13-mac --always-approve",
            "node /tmp/node_modules/@anthropic-ai/claude-code/cli.js",
            "node /tmp/node_modules/@openai/codex/bin/codex.js",
            "npm exec --yes @openai/codex",
            "/Users/test/.local/bin/dsh --profile web",
            "node /Users/test/.local/bin/dsh-tui",
            "node /tmp/node_modules/@deepseek-ai/dsh/lib/bin.js --profile dsh-tui",
            "node /tmp/node_modules/@deepseek-harness-tui/dsh-tui/bin/dsh-tui.js",
            "npx @deepseek-ai/dsh",
            "claude --dangerously-skip-permissions --resume session-1",
            "node /tmp/node_modules/@mariozechner/pi-coding-agent/dist/cli.js",
            "/Users/test/.local/bin/mcode",
            "/Users/test/.local/bin/mcode --session mvs_0123456789abcdef0123456789abcdef",
            "minimax-code",
            "node /Users/test/.local/bin/mcode",
            "node /Users/test/.local/lib/node_modules/@minimax-ai/code/cli.js",
            "npx @minimax-ai/code",
            "npm exec --yes @minimax-ai/code@0.8.4",
        ):
            with self.subTest(command=command):
                self.assertTrue(runs_agent(command))

        for command in (
            "zsh",
            "node",
            "node /tmp/node_modules/vite/bin/vite.js",
            "npm install @openai/codex",
            "npm install @minimax-ai/code",
            "python3 worker.py --label codex",
            "sleep 30",
            "echo dsh",
            "echo mcode",
            "code .",
            "node worker.js --label dsh-tui",
            "node worker.js --label minimax-code",
            "node worker.js mcode",
            "node -e dsh",
            "node -e minimax-code",
            "node /tmp/node_modules/@deepseek-ai/dsh-tools/lib/bin.js",
            "node /tmp/node_modules/@deepseek-harness-tui/dsh-tui-utils/bin/main.js",
            "node /tmp/node_modules/@minimax-ai/code-tools/cli.js",
            "npm install @deepseek-ai/dsh",
            "npx echo dsh",
        ):
            with self.subTest(command=command):
                self.assertFalse(runs_agent(command))

    def test_agent_presence_counts_live_tools_once_per_pane_from_one_snapshot(self):
        namespace = runpy.run_path(str(SCRIPT))
        refresh = namespace["refresh_agent_presence"]
        separator = namespace["WINDOW_SEPARATOR"]
        rows = [
            ("%1", "100", "codex", ""),
            ("%2", "200", "yazi", ""),
            ("%3", "300", "2.1.319", ""),
            ("%4", "400", "node", ""),
            ("%5", "500", "zsh", ""),
            ("%6", "600", "node", ""),
            ("%7", "700", "node", ""),
        ]
        processes = {
            100: (1, "zsh"), 101: (100, "codex --yolo"),
            102: (101, "node /tmp/node_modules/@openai/codex/bin/codex.js"),
            200: (1, "zsh"), 201: (200, "yazi"),
            300: (1, "zsh"), 301: (300, "claude --resume session-1"),
            400: (1, "zsh"), 401: (400, "node /tmp/dsh-tui"),
            500: (1, "zsh"), 501: (500, "agent-browser daemon"),
            600: (1, "zsh"), 601: (600, "minimax-code"),
            700: (1, "zsh"), 701: (700, "node /tmp/server.js"),
        }
        runner = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout="\n".join(separator.join(row) for row in rows), stderr="",
        ))
        snapshot = mock.Mock(return_value=processes)
        with mock.patch.dict(refresh.__globals__, {
            "run_tmux": runner, "_process_table": snapshot,
        }):
            self.assertTrue(refresh("test"))
        snapshot.assert_called_once_with()
        self.assertEqual(runner.call_count, 2)
        writes = runner.call_args.kwargs["input"]
        self.assertIn("%1 @tmux-window-wrap-agent 100:codex", writes)
        self.assertIn("%3 @tmux-window-wrap-agent 300:2.1.319", writes)
        self.assertIn("%4 @tmux-window-wrap-agent 400:node", writes)
        self.assertIn("%6 @tmux-window-wrap-agent 600:node", writes)
        self.assertNotIn("%2", writes)
        self.assertNotIn("%5", writes)
        self.assertNotIn("%7", writes)

    def test_agent_presence_clears_exited_tools_and_keeps_unknown_snapshots(self):
        namespace = runpy.run_path(str(SCRIPT))
        refresh = namespace["refresh_agent_presence"]
        row = namespace["WINDOW_SEPARATOR"].join(("%1", "100", "node", "100:node"))
        for processes, changed in (
            ({100: (1, "node /tmp/dsh-tui")}, False),
            ({100: (1, "node /tmp/vite.js")}, True),
            ({}, False),
            (None, False),
        ):
            with self.subTest(processes=processes):
                runner = mock.Mock(return_value=subprocess.CompletedProcess(
                    [], 0, stdout=row + "\n", stderr="",
                ))
                with mock.patch.dict(refresh.__globals__, {
                    "run_tmux": runner, "_process_table": lambda: processes,
                }):
                    self.assertEqual(refresh("test"), changed)
                self.assertEqual(runner.call_count, 2 if changed else 1)
                if changed:
                    self.assertIn("@tmux-window-wrap-agent ''", runner.call_args.kwargs["input"])

    def test_agent_presence_skips_malformed_rows_and_updates_valid_panes(self):
        namespace = runpy.run_path(str(SCRIPT))
        refresh = namespace["refresh_agent_presence"]
        separator = namespace["WINDOW_SEPARATOR"]
        valid_row = separator.join(("%1", "100", "codex", ""))
        for malformed_row in (
            "",
            separator.join(("%2", "200")),
            separator.join(("%2", "", "codex", "200:codex")),
            separator.join(("%2", "not-a-pid", "codex", "200:codex")),
            separator.join(("%2", "0", "codex", "200:codex")),
            separator.join(("%2", "-200", "codex", "200:codex")),
        ):
            with self.subTest(row=malformed_row):
                runner = mock.Mock(return_value=subprocess.CompletedProcess(
                    [], 0, stdout=malformed_row + "\n" + valid_row + "\n", stderr="",
                ))
                snapshot = mock.Mock(return_value={100: (1, "codex --yolo")})
                with mock.patch.dict(refresh.__globals__, {
                    "run_tmux": runner, "_process_table": snapshot,
                }):
                    self.assertTrue(refresh("test"))
                snapshot.assert_called_once_with()
                self.assertEqual(runner.call_count, 2)
                self.assertEqual(
                    runner.call_args.kwargs["input"],
                    "set-option -pq -t %1 @tmux-window-wrap-agent 100:codex\n",
                )

    def test_agent_presence_preserves_unicode_line_separators_in_commands(self):
        namespace = runpy.run_path(str(SCRIPT))
        refresh = namespace["refresh_agent_presence"]
        for line_separator in ("\u0085", "\u2028", "\u2029"):
            with self.subTest(separator=f"U+{ord(line_separator):04X}"):
                command = f"worker{line_separator}name"
                row = namespace["WINDOW_SEPARATOR"].join(("%1", "100", command, ""))
                runner = mock.Mock(return_value=subprocess.CompletedProcess(
                    [], 0, stdout=row + "\n", stderr="",
                ))
                with mock.patch.dict(refresh.__globals__, {
                    "run_tmux": runner,
                    "_process_table": lambda: {100: (1, "codex --yolo")},
                }):
                    self.assertTrue(refresh("test"))
                self.assertEqual(runner.call_count, 2)
                self.assertIn(f"100:{command}", runner.call_args.kwargs["input"])

    def test_repeated_busy_report_still_invalidates_status_cache(self):
        namespace = runpy.run_path(str(SCRIPT))
        update_pane_activity = namespace["update_pane_activity"]
        script_globals = update_pane_activity.__globals__
        invalidations = []

        def fake_run_tmux(_socket_name, *arguments):
            if arguments[0] == "show-options":
                value = (
                    "codex"
                    if arguments[-1]
                    in {
                        "@tmux-window-wrap-activity",
                        "@tmux-window-wrap-activity-reporter",
                    }
                    else ""
                )
            elif arguments[0] == "display-message":
                value = namespace["WINDOW_SEPARATOR"].join(
                    (
                        "%1",
                        "codex",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "codex",
                        "codex",
                        "",
                        "",
                    )
                )
            elif arguments[0] == "set-option":
                value = ""
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(
                ["tmux", *arguments],
                0,
                stdout=value + "\n",
                stderr="",
            )

        script_globals["run_tmux"] = fake_run_tmux
        script_globals["invalidate_cache"] = invalidations.append

        update_pane_activity("test-socket", "%1", "busy")

        self.assertEqual(invalidations, ["test-socket"])

    def test_repeated_pre_tool_busy_does_not_rerender_status(self):
        namespace = runpy.run_path(str(SCRIPT))
        update_pane_activity = namespace["update_pane_activity"]
        script_globals = update_pane_activity.__globals__
        invalidations = []

        def fake_run_tmux(_socket_name, *arguments):
            if arguments[0] == "show-options":
                value = "codex"
            elif arguments[0] == "display-message":
                value = namespace["WINDOW_SEPARATOR"].join(
                    (
                        "%1",
                        "codex",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "codex",
                        "codex",
                        "codex",
                        "codex",
                    )
                )
            elif arguments[0] == "set-option":
                value = ""
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(
                ["tmux", *arguments],
                0,
                stdout=value + "\n",
                stderr="",
            )

        script_globals["run_tmux"] = fake_run_tmux
        script_globals["invalidate_cache"] = invalidations.append

        update_pane_activity(
            "test-socket",
            "%1",
            "busy",
            hook_event_name="PreToolUse",
        )

        self.assertEqual(invalidations, [])

    def test_repeated_status_line_busy_does_not_rerender_status(self):
        namespace = runpy.run_path(str(SCRIPT))
        update_pane_activity = namespace["update_pane_activity"]
        script_globals = update_pane_activity.__globals__
        invalidations = []
        current_marker = ""

        def fake_run_tmux(_socket_name, *arguments):
            nonlocal current_marker
            if arguments[0] == "display-message":
                value = namespace["WINDOW_SEPARATOR"].join(
                    (
                        "%1",
                        "agy",
                        "",
                        "",
                        "",
                        "",
                        "",
                        current_marker,
                        "agy" if current_marker else "",
                        "",
                        "",
                    )
                )
            elif arguments[0] == "set-option":
                if arguments[-2] == "@tmux-window-wrap-activity":
                    current_marker = arguments[-1]
                value = ""
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(
                ["tmux", *arguments],
                0,
                stdout=value + "\n",
                stderr="",
            )

        script_globals["run_tmux"] = fake_run_tmux
        script_globals["invalidate_cache"] = invalidations.append

        # Initial idle -> busy transition via StatusLine must still invalidate.
        update_pane_activity(
            "test-socket",
            "%1",
            "busy",
            hook_event_name="StatusLine",
        )
        self.assertEqual(invalidations, ["test-socket"])

        # Subsequent StatusLine ticks while already busy must not storm rerenders.
        update_pane_activity(
            "test-socket",
            "%1",
            "busy",
            hook_event_name="StatusLine",
        )
        self.assertEqual(invalidations, ["test-socket"])

    def test_codex_busy_report_writes_exact_activity_record_first(self):
        namespace = runpy.run_path(str(SCRIPT))
        update_pane_activity = namespace["update_pane_activity"]
        script_globals = update_pane_activity.__globals__
        from agent_activity import AgentActivity as activity_class
        events = []

        def fake_run_tmux(_socket_name, *arguments):
            events.append(arguments)
            if arguments[0] == "show-options":
                value = ""
            elif arguments[0] == "display-message":
                value = namespace["WINDOW_SEPARATOR"].join(
                    (
                        "%12",
                        "codex",
                        "",
                        "/dev/ttys031",
                        "/private/tmp/tmux/default",
                        "30402",
                        "",
                        "",
                        "",
                        "",
                        "",
                    )
                )
            elif arguments[0] == "set-option":
                value = ""
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(
                ["tmux", *arguments],
                0,
                stdout=value + "\n",
                stderr="",
            )

        script_globals["run_tmux"] = fake_run_tmux
        script_globals["invalidate_cache"] = lambda socket: events.append(
            ("invalidate-cache", socket)
        )
        self.patch_activity_factory(lambda **kwargs: activity_class(
            adapter=kwargs.get("adapter"),
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: {
                "pid": 6322,
                "started_at": "Fri Aug 14 19:00:41 2026",
            },
        ))

        update_pane_activity(
            "test-socket",
            "%12",
            "busy",
            hook_payload={
                "hook_event_name": "UserPromptSubmit",
                "session_id": "thread-1",
                "turn_id": "turn-1",
                "transcript_path": "/tmp/codex/sessions/turn-1.jsonl",
            },
        )

        record_write = next(
            event
            for event in events
            if event[:5]
            == (
                "set-option",
                "-p",
                "-t",
                "%12",
                "@tmux-window-wrap-activity-record",
            )
        )
        marker_write = events.index(
            (
                "set-option",
                "-p",
                "-t",
                "%12",
                "@tmux-window-wrap-activity",
                "codex",
            )
        )
        self.assertLess(events.index(record_write), marker_write)
        record = json.loads(record_write[-1])
        self.assertEqual(record["root"]["turn_id"], "turn-1")

    def test_animator_invalidates_cache_when_color_scheme_changes(self):
        namespace = runpy.run_path(str(SCRIPT))
        animate_status = namespace["animate_status"]
        script_globals = animate_status.__globals__
        owner = {"value": None}
        events = []

        class AnimationStopped(Exception):
            pass

        class FakeTime:
            @staticmethod
            def monotonic():
                return 0.0

            @staticmethod
            def sleep(_seconds):
                raise AssertionError("animation loop did not invalidate cache")

        def fake_run_tmux(_socket_name, *arguments):
            events.append(arguments)
            if arguments[0] == "set-environment":
                owner["value"] = arguments[-1]
            return subprocess.CompletedProcess(
                ["tmux", *arguments],
                0,
                stdout="",
                stderr="",
            )

        def stop_on_invalidation(socket_name):
            events.append(("invalidate-cache", socket_name))
            raise AnimationStopped

        script_globals["run_tmux"] = fake_run_tmux
        script_globals["animation_probe"] = lambda _socket: (
            owner["value"],
            False,
        )
        script_globals["detect_color_scheme"] = lambda: "dark"
        script_globals["invalidate_cache"] = stop_on_invalidation
        script_globals["time"] = FakeTime

        with self.assertRaises(AnimationStopped):
            animate_status("test-socket", 20)

        self.assertIn(
            (
                "set-option",
                "-g",
                "@tmux-window-wrap-color-scheme",
                "dark",
            ),
            events,
        )
        self.assertIn(("invalidate-cache", "test-socket"), events)

    def test_animator_logs_unhandled_exception_without_propagating(self):
        namespace = runpy.run_path(str(SCRIPT))
        run_with_error_log = namespace["run_animation_with_error_log"]

        def failing_animator(_socket_name, _fps, log):
            raise RuntimeError("animation probe failed")

        with tempfile.TemporaryDirectory() as raw_tmp:
            log_path = Path(raw_tmp) / "nested" / "animate.log"
            run_with_error_log(
                "test-socket",
                20,
                str(log_path),
                animator=failing_animator,
            )
            log_text = log_path.read_text(encoding="utf-8")

        self.assertIn("tmux-window-wrap animator crashed", log_text)
        self.assertIn("Traceback (most recent call last)", log_text)
        self.assertIn("RuntimeError: animation probe failed", log_text)

    def test_animator_logs_tmux_failure_during_startup(self):
        namespace = runpy.run_path(str(SCRIPT))
        run_with_error_log = namespace["run_animation_with_error_log"]
        script_globals = namespace["animate_status"].__globals__
        failure = subprocess.CalledProcessError(
            1,
            ["tmux", "set-environment", "-g", "PRIVATE_VALUE"],
            stderr="no server running",
        )
        script_globals["run_tmux"] = mock.Mock(side_effect=failure)

        with tempfile.TemporaryDirectory() as raw_tmp:
            log_path = Path(raw_tmp) / "animate.log"
            run_with_error_log("test-socket", 20, str(log_path))
            self.assertTrue(log_path.exists(), "startup failure left no log")
            log_text = log_path.read_text()

        self.assertIn("started", log_text)
        self.assertIn("tmux_error", log_text)
        self.assertIn("no server running", log_text)
        self.assertIn("stopped", log_text)
        self.assertNotIn("PRIVATE_VALUE", log_text)

    def test_animator_logs_activity_failure_during_probe(self):
        namespace = runpy.run_path(str(SCRIPT))
        run_with_error_log = namespace["run_animation_with_error_log"]
        script_globals = namespace["animate_status"].__globals__
        script_globals["run_tmux"] = mock.Mock()
        script_globals["animation_probe"] = mock.Mock(
            side_effect=namespace["ActivityError"]("invalid activity projection")
        )

        with tempfile.TemporaryDirectory() as raw_tmp:
            log_path = Path(raw_tmp) / "animate.log"
            run_with_error_log("test-socket", 20, str(log_path))
            self.assertTrue(log_path.exists(), "probe failure left no log")
            log_text = log_path.read_text()

        self.assertIn("activity_error", log_text)
        self.assertIn("invalid activity projection", log_text)
        self.assertIn("stopped", log_text)

    def test_animator_logs_frame_failure_with_its_stage(self):
        namespace = runpy.run_path(str(SCRIPT))
        script_globals = namespace["animate_status"].__globals__
        owner = {}

        def run_tmux(_socket, *arguments):
            if arguments[0] == "set-environment":
                owner["value"] = arguments[-1]
            if "TMUX_WINDOW_WRAP_ANIMATION_TICK" in arguments:
                raise subprocess.CalledProcessError(
                    1, ["tmux", *arguments], stderr="server exited"
                )

        script_globals["run_tmux"] = run_tmux
        script_globals["animation_probe"] = lambda _socket, log: (
            owner["value"], True
        )
        script_globals["animation_has_focused_client"] = lambda _socket: True
        script_globals["refresh_agent_presence"] = lambda _socket: False
        script_globals["detect_color_scheme"] = lambda: "light"
        script_globals["invalidate_cache"] = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "animate.log"
            namespace["run_animation_with_error_log"]("test", 20, str(path))
            events = [json.loads(line) for line in path.read_text().splitlines()]
        failure = next(event for event in events if event["event"] == "tmux_error")
        self.assertEqual(failure["stage"], "frame_update")
        self.assertEqual(failure["returncode"], 1)
        self.assertEqual(events[-1]["reason"], "tmux_error")

    def test_animator_heartbeats_without_logging_each_frame(self):
        namespace = runpy.run_path(str(SCRIPT))
        script_globals = namespace["animate_status"].__globals__
        log = mock.Mock(context={"owner": "test-owner"})
        ticks = []

        class FakeTime:
            now = 0.0

            @classmethod
            def monotonic(cls):
                return cls.now

            @classmethod
            def sleep(cls, seconds):
                cls.now += max(seconds, 0.01)

        def run_tmux(_socket, *arguments):
            if "TMUX_WINDOW_WRAP_ANIMATION_TICK" in arguments:
                ticks.append(int(arguments[arguments.index("TMUX_WINDOW_WRAP_ANIMATION_TICK") + 1]))

        script_globals["time"] = FakeTime
        script_globals["run_tmux"] = run_tmux
        script_globals["animation_probe"] = lambda _socket, log: (
            "test-owner" if FakeTime.now < 61 else "successor", True
        )
        script_globals["animation_has_focused_client"] = lambda _socket: True
        script_globals["refresh_agent_presence"] = lambda _socket: False
        script_globals["detect_color_scheme"] = lambda: "light"
        script_globals["invalidate_cache"] = mock.Mock()
        reason = namespace["animate_status"]("test", 20, log=log)

        self.assertEqual(reason, "superseded")
        self.assertGreater(len(ticks), 1000)
        self.assertTrue(all(b == (a + 1) % 24 for a, b in zip(ticks, ticks[1:])))
        events = [call.args[0] for call in log.emit.call_args_list]
        self.assertEqual(events.count("heartbeat"), 1)
        self.assertEqual(events.count("activity_changed"), 1)
        self.assertLess(len(events), 10)

    def test_animation_probe_logs_partial_errors_and_recovery(self):
        namespace = runpy.run_path(str(SCRIPT))
        controller = mock.Mock()
        controller.reconcile.side_effect = [
            mock.Mock(owner="owner", busy=True, errors=("%1: write failed",)),
            mock.Mock(owner="owner", busy=True, errors=()),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "animate.log"
            log = namespace["AnimationLog"](path)
            for _ in range(2):
                self.assertEqual(
                    namespace["animation_probe"]("test", controller, log),
                    ("owner", True),
                )
            events = [json.loads(line)["event"] for line in path.read_text().splitlines()]
        self.assertEqual(events, ["activity_probe_errors", "activity_probe_recovered"])

    def test_idle_animator_checks_activity_at_most_once_per_second(self):
        namespace = runpy.run_path(str(SCRIPT))
        script_globals = namespace["animate_status"].__globals__
        owner = {}
        probes = []

        class FakeTime:
            now = 0.0

            @classmethod
            def monotonic(cls):
                return cls.now

            @classmethod
            def sleep(cls, seconds):
                cls.now += max(seconds, 0.01)

        def run_tmux(_socket, *arguments):
            if arguments[:3] == ("set-environment", "-g", "TMUX_WINDOW_WRAP_ANIMATOR_OWNER"):
                owner["value"] = arguments[-1]

        def probe(_socket):
            probes.append(FakeTime.now)
            return (owner["value"] if FakeTime.now < 2 else "successor", False)

        script_globals["time"] = FakeTime
        script_globals["run_tmux"] = run_tmux
        script_globals["animation_probe"] = probe
        script_globals["refresh_agent_presence"] = lambda _socket: False
        script_globals["detect_color_scheme"] = lambda: "light"
        script_globals["invalidate_cache"] = mock.Mock()
        self.assertEqual(namespace["animate_status"]("test", 10), "superseded")
        self.assertEqual(len(probes), 3, f"idle activity scans at {probes}")
        self.assertTrue(all(b - a >= 1 for a, b in zip(probes, probes[1:])))

    def test_animator_reuses_reconcile_panes_and_throttles_presence_with_early_trigger(self):
        namespace = runpy.run_path(str(SCRIPT))
        script_globals = namespace["animate_status"].__globals__
        from agent_activity import (
            ActivityReconcileResult,
            ListedPaneActivity,
            PaneActivity,
            parse_process_snapshot,
        )

        owner = {}
        tmux_calls = []
        presence_calls = []

        class FakeTime:
            now = 0.0

            @classmethod
            def monotonic(cls):
                return cls.now

            @classmethod
            def sleep(cls, seconds):
                cls.now += max(seconds, 0.01)

        def fake_run_tmux(_socket, *arguments, input=None):
            tmux_calls.append((arguments, input))
            if arguments[:3] == ("set-environment", "-g", "TMUX_WINDOW_WRAP_ANIMATOR_OWNER"):
                owner["value"] = arguments[-1]
            return subprocess.CompletedProcess(["tmux", *arguments], 0, stdout="", stderr="")

        snapshot = parse_process_snapshot(
            "  100     1 Tue Nov 24 01:03:36 2026    16/75 S+   zsh\n"
            "  101   100 Tue Nov 24 01:03:37 2026    16/75 S+   codex --yolo\n"
        )
        # Reconcile ticks at t=0,1,2,3,4,5,6,7; command changes at t=2; superseded at t=8.
        tick_index = {"n": 0}

        class FakeController:
            def reconcile(self):
                t = FakeTime.now
                idx = tick_index["n"]
                tick_index["n"] += 1
                cmd = "zsh" if t < 2.0 else "codex"
                pane = PaneActivity(
                    pane_id="%1",
                    current_command=cmd,
                    pane_pid="100",
                    pane_tty="/dev/ttys075",
                )
                return ActivityReconcileResult(
                    owner=owner["value"] if t < 7.5 else "successor",
                    busy=False,
                    changed=False,
                    panes=(ListedPaneActivity(attached=True, pane=pane, agent_marker=""),),
                    process_snapshot=snapshot,
                )

        real_refresh = script_globals["refresh_agent_presence"]

        def spy_refresh(socket_name, *, listed_panes=None, processes=None):
            presence_calls.append((round(FakeTime.now, 2), listed_panes is not None, processes is not None))
            return real_refresh(socket_name, listed_panes=listed_panes, processes=processes)

        script_globals["time"] = FakeTime
        script_globals["run_tmux"] = fake_run_tmux
        script_globals["activity_controller"] = lambda _socket: FakeController()
        script_globals["refresh_agent_presence"] = spy_refresh
        script_globals["_DEFAULT_REFRESH_AGENT_PRESENCE"] = spy_refresh
        script_globals["_process_table"] = mock.Mock(
            side_effect=AssertionError("must reuse process_snapshot instead of calling _process_table"),
        )
        script_globals["detect_color_scheme"] = lambda: "light"
        script_globals["invalidate_cache"] = mock.Mock()

        self.assertEqual(namespace["animate_status"]("test", 10), "superseded")
        # Presence should run at t=0 (initial), t=2 (command changed zsh->codex), and t=7 (5s fallback after t=2).
        times = [entry[0] for entry in presence_calls]
        self.assertEqual(times, [0.0, 2.0, 7.0], f"unexpected presence schedule: {presence_calls}")
        self.assertTrue(all(has_panes and has_procs for _, has_panes, has_procs in presence_calls))
        # No list-panes call should be issued by refresh_agent_presence.
        self.assertFalse(any(args and args[0] == "list-panes" for args, _ in tmux_calls))

    def test_animation_probe_still_raises_when_snapshot_retry_fails(self):
        namespace = runpy.run_path(str(SCRIPT))
        probe = namespace["animation_probe"]
        controller = mock.Mock()
        controller.reconcile.return_value = mock.Mock(
            owner=None, busy=False, errors=("activity read failed",),
        )
        with mock.patch.dict(probe.__globals__, {"tmux_has_sessions": lambda _: True}):
            with self.assertRaisesRegex(namespace["ActivityError"], "activity read failed"):
                probe("test", controller)
        self.assertEqual(controller.reconcile.call_count, 2)

    def test_animation_tick_never_skips_breathing_levels(self):
        namespace = runpy.run_path(str(SCRIPT))
        next_animation_tick = namespace["next_animation_tick"]

        ticks = []
        tick = None
        for _ in range(26):
            tick = next_animation_tick(tick)
            ticks.append(tick)

        self.assertEqual(ticks, [*range(24), 0, 1])

    def test_animation_probe_reads_owner_without_panes(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        socket_name = f"window-wrap-empty-test-{uuid.uuid4().hex}"
        socket_path = (
            Path(os.environ.get("TMUX_TMPDIR", "/tmp"))
            / f"tmux-{os.getuid()}"
            / socket_name
        )
        environment = os.environ.copy()
        environment.pop("TMUX", None)

        def tmux(*arguments, check=True):
            return subprocess.run(
                ["tmux", "-L", socket_name, *arguments],
                text=True,
                capture_output=True,
                check=check,
                env=environment,
            )

        try:
            tmux(
                "-f",
                "/dev/null",
                "start-server",
                ";",
                "set-option",
                "-g",
                "exit-empty",
                "off",
            )
            owner = uuid.uuid4().hex
            tmux(
                "set-environment",
                "-g",
                "TMUX_WINDOW_WRAP_ANIMATOR_OWNER",
                owner,
            )

            self.assertEqual(
                animation_probe(socket_name),
                (owner, False),
            )
        finally:
            tmux("kill-server", check=False)
            socket_path.unlink(missing_ok=True)

    def test_animation_probe_only_accepts_matching_explicit_marker(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        script_globals = animation_probe.__globals__
        pane_format = {"value": ""}
        activity_source = {"value": "codex"}

        def fake_run_tmux(_socket_name, *arguments):
            pane_format["value"] = arguments[-1]
            record = namespace["WINDOW_SEPARATOR"].join(
                (
                    "owner",
                    "1",
                    "%1",
                    "codex",
                    "work:@1.%1",
                    "/dev/ttys001",
                    "",
                    "",
                    "",
                    activity_source["value"],
                    "",
                    "1000",
                    "",
                )
            )
            return subprocess.CompletedProcess(
                ["tmux", *arguments],
                0,
                stdout=record + "\n",
                stderr="",
            )

        script_globals["run_tmux"] = fake_run_tmux

        self.assertEqual(animation_probe("test-socket"), ("owner", True))
        self.assertNotIn("pane_title", pane_format["value"])

        activity_source["value"] = "zsh"
        self.assertEqual(animation_probe("test-socket"), ("owner", False))

    def test_animation_probe_clears_marker_from_newer_claude_idle_state(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        script_globals = animation_probe.__globals__
        separator = namespace["WINDOW_SEPARATOR"]
        events = []

        with tempfile.TemporaryDirectory() as raw_tmp:
            claude_config = Path(raw_tmp) / ".claude"
            sessions = claude_config / "sessions"
            sessions.mkdir(parents=True)
            (sessions / f"{os.getpid()}.json").write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "status": "idle",
                        "statusUpdatedAt": 2_000,
                        "tmux": "work:@8.%7",
                        "version": "2.1.229",
                    }
                ),
                encoding="utf-8",
            )

            def fake_run_tmux(_socket_name, *arguments):
                events.append(arguments)
                if arguments[0] == "list-panes":
                    record = separator.join(
                        (
                            "owner",
                            "1",
                            "%7",
                            "2.1.229",
                            "work:@8.%7",
                            "/dev/ttys007",
                            "",
                            "",
                            "",
                            "2.1.229",
                            "",
                            "1000",
                            "",
                        )
                    )
                    stdout = record + "\n"
                elif arguments[0] == "display-message":
                    stdout = separator.join(
                        (
                            "%7",
                            "2.1.229",
                            "work:@8.%7",
                            "/dev/ttys007",
                            "",
                            "",
                            "",
                            "2.1.229",
                            "",
                            "1000",
                            "",
                        )
                    ) + "\n"
                elif arguments[0] == "show-options":
                    stdout = {
                        "@tmux-window-wrap-activity": "2.1.229",
                        "@tmux-window-wrap-activity-updated-at": "1000",
                    }.get(arguments[-1], "") + "\n"
                else:
                    stdout = ""
                return subprocess.CompletedProcess(
                    ["tmux", *arguments],
                    0,
                    stdout=stdout,
                    stderr="",
                )

            script_globals["run_tmux"] = fake_run_tmux
            from agent_activity import AgentActivity as activity_class
            self.patch_activity_factory(lambda **kwargs: activity_class(
                adapter=kwargs.get("adapter"),
                process_exists=lambda _pid: True,
                process_tty=lambda _pid: "ttys007",
            ))
            script_globals["invalidate_cache"] = lambda socket: events.append(
                ("invalidate-cache", socket)
            )
            with mock.patch.dict(
                os.environ,
                {"CLAUDE_CONFIG_DIR": str(claude_config)},
            ):
                self.assertEqual(
                    animation_probe("test-socket"),
                    ("owner", False),
                )

        self.assertIn(
            (
                "set-option",
                "-p",
                "-u",
                "-t",
                "%7",
                "@tmux-window-wrap-activity",
            ),
            events,
        )
        self.assertIn(("invalidate-cache", "test-socket"), events)

    def test_animation_probe_clears_marker_after_grok_cancelled_turn(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        script_globals = animation_probe.__globals__
        separator = namespace["WINDOW_SEPARATOR"]
        events = []

        with tempfile.TemporaryDirectory() as raw_tmp:
            grok_home = Path(raw_tmp) / ".grok"
            workspace = Path(raw_tmp) / "workspace"
            session_id = "e841e6b4-e97e-4ef1-b0b8-a321c7e9f7ce"
            session_dir = (
                grok_home
                / "sessions"
                / urllib.parse.quote(str(workspace), safe="")
                / session_id
            )
            session_dir.mkdir(parents=True)
            (grok_home / "active_sessions.json").write_text(
                json.dumps(
                    [
                        {
                            "session_id": session_id,
                            "pid": os.getpid(),
                            "cwd": str(workspace),
                            "opened_at": "2026-08-14T02:59:46.917119Z",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            (session_dir / "updates.jsonl").write_text(
                "\n".join(
                    (
                        json.dumps(
                            {
                                "timestamp": 1_786_700_390,
                                "params": {
                                    "update": {
                                        "sessionUpdate": "hook_execution",
                                        "event_name": "user_prompt_submit",
                                    },
                                    "_meta": {
                                        "agentTimestampMs": 1_786_700_390_013,
                                    },
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": 1_786_700_391,
                                "params": {
                                    "update": {
                                        "sessionUpdate": "turn_completed",
                                        "stop_reason": "cancelled",
                                    },
                                    "_meta": {
                                        "agentTimestampMs": 1_786_700_391_390,
                                        "cancelTrigger": "esc",
                                    },
                                },
                            }
                        ),
                    )
                )
                + "\n",
                encoding="utf-8",
            )

            def fake_run_tmux(_socket_name, *arguments):
                events.append(arguments)
                if arguments[0] == "list-panes":
                    record = separator.join(
                        (
                            "owner",
                            "1",
                            "%7",
                            "grok-1.0.3-maco",
                            "work:@8.%7",
                            "/dev/ttys023",
                            "",
                            "",
                            "",
                            "grok-1.0.3-maco",
                            "",
                            "1786700389907",
                            "",
                        )
                    )
                    stdout = record + "\n"
                elif arguments[0] == "display-message":
                    stdout = separator.join(
                        (
                            "%7",
                            "grok-1.0.3-maco",
                            "work:@8.%7",
                            "/dev/ttys023",
                            "",
                            "",
                            "",
                            "grok-1.0.3-maco",
                            "",
                            "1786700389907",
                            "",
                        )
                    ) + "\n"
                elif arguments[0] == "show-options":
                    stdout = {
                        "@tmux-window-wrap-activity": "grok-1.0.3-maco",
                        "@tmux-window-wrap-activity-updated-at": "1786700389907",
                    }.get(arguments[-1], "") + "\n"
                else:
                    stdout = ""
                return subprocess.CompletedProcess(
                    ["tmux", *arguments],
                    0,
                    stdout=stdout,
                    stderr="",
                )

            script_globals["run_tmux"] = fake_run_tmux
            from agent_activity import AgentActivity as activity_class
            self.patch_activity_factory(lambda **kwargs: activity_class(
                adapter=kwargs.get("adapter"),
                process_exists=lambda _pid: True,
                process_tty=lambda _pid: "ttys023",
            ))
            script_globals["invalidate_cache"] = lambda socket: events.append(
                ("invalidate-cache", socket)
            )
            with mock.patch.dict(os.environ, {"GROK_HOME": str(grok_home)}):
                self.assertEqual(
                    animation_probe("test-socket"),
                    ("owner", False),
                )

        self.assertIn(
            (
                "set-option",
                "-p",
                "-u",
                "-t",
                "%7",
                "@tmux-window-wrap-activity",
            ),
            events,
        )
        self.assertIn(("invalidate-cache", "test-socket"), events)

    def test_animation_probe_repairs_stale_codex_busy_after_stable_evidence(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        script_globals = animation_probe.__globals__
        from agent_activity import AgentActivity as activity_class
        separator = namespace["WINDOW_SEPARATOR"]
        events = []

        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp) / ".codex"
            transcript = (
                codex_home
                / "sessions"
                / "2026"
                / "08"
                / "14"
                / "rollout-2026-08-14T19-00-41-thread-1.jsonl"
            )
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": "turn-1",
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
                    ("thread-1", "turn-1", 1, "failed", 1_786_707_036),
                )
                history.execute(
                    "INSERT INTO thread_history_projection_state VALUES (?, ?, ?)",
                    ("thread-1", transcript.stat().st_size, 2),
                )
                history.commit()
            finally:
                history.close()

            record = json.dumps(
                {
                    "version": 1,
                    "revision": "revision-1",
                    "generation": "generation-1",
                    "owner": "codex",
                    "reported": "busy",
                    "updated_at": 1_786_706_587_976,
                    "pane": {
                        "id": "%7",
                        "tty": "/dev/ttys031",
                        "socket": "/private/tmp/tmux/default",
                        "server_pid": "30402",
                    },
                    "process": {"pid": 6322, "started_at": "process-1"},
                    "root": {
                        "session_id": "thread-1",
                        "turn_id": "turn-1",
                        "transcript_path": str(transcript),
                        "codex_home": str(codex_home),
                    },
                },
                separators=(",", ":"),
            )

            def fake_run_tmux(_socket_name, *arguments):
                events.append(arguments)
                if arguments[0] == "list-panes":
                    value = separator.join(
                        (
                            "owner",
                            "1",
                            "%7",
                            "codex",
                            "work:@8.%7",
                            "/dev/ttys031",
                            "/private/tmp/tmux/default",
                            "30402",
                            "",
                            "codex",
                            "codex",
                            "1786706587976",
                            record,
                        )
                    )
                elif arguments[0] == "show-options":
                    option = arguments[-1]
                    value = {
                        "@tmux-window-wrap-activity": "codex",
                        "@tmux-window-wrap-activity-updated-at": "1786706587976",
                        "@tmux-window-wrap-activity-record": record,
                    }.get(option, "codex")
                elif arguments[0] == "display-message":
                    value = separator.join(
                        (
                            "%7",
                            "codex",
                            "work:@8.%7",
                            "/dev/ttys031",
                            "/private/tmp/tmux/default",
                            "30402",
                            "",
                            "codex",
                            "codex",
                            "1786706587976",
                            record,
                        )
                    )
                else:
                    value = ""
                return subprocess.CompletedProcess(
                    ["tmux", *arguments],
                    0,
                    stdout=value + "\n",
                    stderr="",
                )

            script_globals["run_tmux"] = fake_run_tmux
            self.patch_activity_factory(lambda **kwargs: activity_class(
                adapter=kwargs.get("adapter"),
                process_matches=lambda _process, _pane: True,
            ))
            script_globals["invalidate_cache"] = lambda socket: events.append(
                ("invalidate-cache", socket)
            )

            self.assertEqual(animation_probe("test-socket"), ("owner", True))
            self.assertEqual(animation_probe("test-socket"), ("owner", False))

        self.assertIn(
            (
                "set-option",
                "-p",
                "-u",
                "-t",
                "%7",
                "@tmux-window-wrap-activity",
            ),
            events,
        )

    def test_animation_probe_repairs_kimi_busy_after_missed_stop_hook(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        script_globals = animation_probe.__globals__
        from agent_activity import AgentActivity as activity_class
        separator = namespace["WINDOW_SEPARATOR"]
        events = []

        with tempfile.TemporaryDirectory() as raw_tmp:
            kimi_home = Path(raw_tmp) / ".kimi-code"
            session_id = "session_22d9202e-989b-459f-8ba3-2fafab56df19"
            session_dir = (
                kimi_home / "sessions" / "wd_removed_1234" / session_id
            )
            wire = session_dir / "agents" / "main" / "wire.jsonl"
            wire.parent.mkdir(parents=True)
            wire.write_text(
                "\n".join(
                    (
                        json.dumps(
                            {
                                "type": "turn.prompt",
                                "agentId": "main",
                                "time": 1_788_328_946_527,
                            }
                        ),
                        json.dumps(
                            {
                                "type": "turn.ended",
                                "agentId": "main",
                                "turnId": 0,
                                "reason": "completed",
                                "time": 1_788_329_146_727,
                            }
                        ),
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            (session_dir / "state.json").write_text(
                json.dumps(
                    {
                        "id": session_id,
                        "updatedAt": 1_788_329_146_728,
                        "lastTurnReason": "completed",
                    }
                ),
                encoding="utf-8",
            )
            (kimi_home / "session_index.jsonl").write_text(
                json.dumps(
                    {
                        "sessionId": session_id,
                        "sessionDir": str(session_dir),
                        "workDir": str(Path(raw_tmp) / "removed-workspace"),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            record = json.dumps(
                {
                    "version": 1,
                    "revision": "revision-kimi",
                    "generation": "generation-kimi",
                    "owner": "kimi",
                    "reported": "busy",
                    "updated_at": 1_788_328_946_526,
                    "pane": {
                        "id": "%7",
                        "tty": "/dev/ttys023",
                        "socket": "/private/tmp/tmux/default",
                        "server_pid": "30402",
                    },
                    "process": {"pid": 6322, "started_at": "process-1"},
                    "session": {
                        "id": session_id,
                        "kimi_home": str(kimi_home),
                    },
                },
                separators=(",", ":"),
            )

            def fake_run_tmux(_socket_name, *arguments):
                events.append(arguments)
                if arguments[0] == "list-panes":
                    value = separator.join(
                        (
                            "owner",
                            "1",
                            "%7",
                            "kimi",
                            "work:@8.%7",
                            "/dev/ttys023",
                            "/private/tmp/tmux/default",
                            "30402",
                            "",
                            "kimi",
                            "kimi",
                            "1788328946526",
                            record,
                        )
                    )
                elif arguments[0] == "show-options":
                    option = arguments[-1]
                    value = {
                        "@tmux-window-wrap-activity": "kimi",
                        "@tmux-window-wrap-activity-updated-at": (
                            "1788328946526"
                        ),
                        "@tmux-window-wrap-activity-record": record,
                    }.get(option, "kimi")
                elif arguments[0] == "display-message":
                    value = separator.join(
                        (
                            "%7",
                            "kimi",
                            "work:@8.%7",
                            "/dev/ttys023",
                            "/private/tmp/tmux/default",
                            "30402",
                            "",
                            "kimi",
                            "kimi",
                            "1788328946526",
                            record,
                        )
                    )
                else:
                    value = ""
                return subprocess.CompletedProcess(
                    ["tmux", *arguments],
                    0,
                    stdout=value + "\n",
                    stderr="",
                )

            script_globals["run_tmux"] = fake_run_tmux
            self.patch_activity_factory(lambda **kwargs: activity_class(
                adapter=kwargs.get("adapter"),
                process_matches=lambda _process, _pane: True,
            ))
            script_globals["invalidate_cache"] = lambda socket: events.append(
                ("invalidate-cache", socket)
            )

            with mock.patch.dict(
                os.environ,
                {"KIMI_CODE_HOME": str(kimi_home)},
            ):
                self.assertEqual(animation_probe("test-socket"), ("owner", True))
                self.assertEqual(animation_probe("test-socket"), ("owner", False))

        self.assertIn(
            (
                "set-option",
                "-p",
                "-u",
                "-t",
                "%7",
                "@tmux-window-wrap-activity",
            ),
            events,
        )

    def test_animation_probe_promotes_missed_codex_busy_hook(self):
        namespace = runpy.run_path(str(SCRIPT))
        animation_probe = namespace["animation_probe"]
        script_globals = animation_probe.__globals__
        from agent_activity import AgentActivity as activity_class
        separator = namespace["WINDOW_SEPARATOR"]
        events = []

        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp) / ".codex"
            transcript = (
                codex_home
                / "sessions"
                / "2026"
                / "08"
                / "14"
                / "rollout-2026-08-14T19-00-41-thread-running.jsonl"
            )
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "task_started",
                            "turn_id": "turn-running",
                            "started_at": 1_786_707_100,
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
                    ("thread-running", "turn-running", 1, "inProgress", None),
                )
                history.execute(
                    "INSERT INTO thread_history_projection_state VALUES (?, ?, ?)",
                    ("thread-running", transcript.stat().st_size, 2),
                )
                history.commit()
            finally:
                history.close()
            record = json.dumps(
                {
                    "version": 1,
                    "revision": "revision-idle",
                    "generation": "generation-session",
                    "owner": "codex",
                    "reported": "idle",
                    "updated_at": 1_786_707_000_000,
                    "pane": {
                        "id": "%7",
                        "tty": "/dev/ttys031",
                        "socket": "/private/tmp/tmux/default",
                        "server_pid": "30402",
                    },
                    "process": {"pid": 6322, "started_at": "process-1"},
                    "root": {
                        "session_id": "thread-running",
                        "turn_id": "",
                        "transcript_path": str(transcript),
                        "codex_home": str(codex_home),
                    },
                },
                separators=(",", ":"),
            )

            def fake_run_tmux(_socket_name, *arguments):
                events.append(arguments)
                if arguments[0] == "list-panes":
                    value = separator.join(
                        (
                            "owner",
                            "1",
                            "%7",
                            "codex",
                            "work:@8.%7",
                            "/dev/ttys031",
                            "/private/tmp/tmux/default",
                            "30402",
                            "",
                            "",
                            "codex",
                            "",
                            record,
                        )
                    )
                elif arguments[0] == "show-options":
                    value = {
                        "@tmux-window-wrap-activity-record": record,
                        "@tmux-window-wrap-activity-reporter": "codex",
                    }.get(arguments[-1], "")
                elif arguments[0] == "display-message":
                    value = separator.join(
                        (
                            "%7",
                            "codex",
                            "work:@8.%7",
                            "/dev/ttys031",
                            "/private/tmp/tmux/default",
                            "30402",
                            "",
                            "",
                            "codex",
                            "",
                            record,
                        )
                    )
                else:
                    value = ""
                return subprocess.CompletedProcess(
                    ["tmux", *arguments],
                    0,
                    stdout=value + "\n",
                    stderr="",
                )

            script_globals["run_tmux"] = fake_run_tmux
            self.patch_activity_factory(lambda **kwargs: activity_class(
                adapter=kwargs.get("adapter"),
                process_matches=lambda _process, _pane: True,
            ))
            script_globals["invalidate_cache"] = lambda socket: events.append(
                ("invalidate-cache", socket)
            )

            self.assertEqual(animation_probe("test-socket"), ("owner", True))
            self.assertEqual(animation_probe("test-socket"), ("owner", True))

        self.assertIn(
            (
                "set-option",
                "-p",
                "-t",
                "%7",
                "@tmux-window-wrap-activity",
                "codex",
            ),
            events,
        )

    def test_renderer_does_not_expose_activity_repair_protocol(self):
        namespace = runpy.run_path(str(SCRIPT))

        self.assertNotIn("repair_pane_activity", namespace)

    def test_windows_stay_on_one_line_when_they_fit(self):
        result = self.run_plan(
            {
                "width": 30,
                "left_width": 4,
                "right_width": 5,
                "active": "@2",
                "windows": [
                    {"id": "@1", "label": " 1:a "},
                    {"id": "@2", "label": " 2:bb "},
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 1, "lines": [["@1", "@2"]]},
        )

    def test_overflow_continues_on_the_second_line(self):
        result = self.run_plan(
            {
                "width": 20,
                "left_width": 4,
                "right_width": 5,
                "active": "@2",
                "windows": [
                    {"id": "@1", "label": " 1:a "},
                    {"id": "@2", "label": " 2:bb "},
                    {"id": "@3", "label": " 3:c "},
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 2, "lines": [["@1", "@2"], ["@3"]]},
        )

    def test_cjk_characters_use_terminal_column_width(self):
        result = self.run_plan(
            {
                "width": 18,
                "left_width": 2,
                "right_width": 4,
                "active": "@1",
                "windows": [
                    {"id": "@1", "label": " 1:手册 "},
                    {"id": "@2", "label": " 2:a "},
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 2, "lines": [["@1"], ["@2"]]},
        )

    def test_zero_width_unicode_marks_match_tmux_column_width(self):
        result = self.run_plan(
            {
                "width": 10,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "windows": [
                    {"id": "@1", "label": " 1:a\u200b "},
                    {"id": "@2", "label": " 2:e\u0301 "},
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 1, "lines": [["@1", "@2"]]},
        )

    def test_vs16_widens_preceding_narrow_character(self):
        result = self.run_plan(
            {
                "width": 10,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "windows": [
                    {"id": "@1", "label": " 1:a "},
                    {"id": "@2", "label": " 2:1\ufe0f\u20e3 "},
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 2, "lines": [["@1"], ["@2"]]},
        )

    def test_active_window_stays_visible_when_three_lines_are_full(self):
        result = self.run_plan(
            {
                "width": 20,
                "left_width": 4,
                "right_width": 5,
                "active": "@7",
                "windows": [
                    {"id": f"@{index}", "label": f" {index}:a "}
                    for index in range(1, 9)
                ],
            }
        )

        self.assertEqual(
            result,
            {
                "line_count": 3,
                "lines": [
                    ["@1", "@2"],
                    ["@3", "@4", "@5"],
                    ["@6", "@7", "@8"],
                ],
            },
        )

    def test_render_keeps_window_ranges_and_indents_the_second_line(self):
        payload = {
            "width": 20,
            "left_width": 4,
            "right_width": 5,
            "active": "@2",
            "windows": [
                {"id": "@1", "index": "1", "name": "a", "label": " 1:a "},
                {"id": "@2", "index": "2", "name": "bb", "label": " 2:bb "},
                {"id": "@3", "index": "3", "name": "c", "label": " 3:c "},
            ],
        }

        self.assertEqual(
            self.run_render(payload, 0),
            "#[range=window|1] #[fg=colour7]1:a #[norange]"
            "#[range=window|2]#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]"
            " 2:bb #[bg=default]#[fg=blue]#[default]#[norange]",
        )
        self.assertEqual(
            self.run_render(payload, 1),
            "    #[range=window|3] #[fg=colour7]3:c #[norange]",
        )

    def test_render_shows_multiple_agents_and_hides_zero_or_one(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@2",
            "windows": [
                {
                    "id": "@0", "index": "0", "name": "shell",
                    "label": " 0:shell ", "agent_count": 0,
                },
                {
                    "id": "@1",
                    "index": "1",
                    "name": "one",
                    "label": " 1:one ",
                    "agent_count": 1,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "many",
                    "label": " 2:many ",
                    "agent_count": 12,
                },
            ],
        }

        rendered = self.run_render(payload, 0)

        self.assertIn("0:shell ", rendered)
        self.assertNotIn("0₀:shell", rendered)
        self.assertIn("1:one ", rendered)
        self.assertNotIn("1₁:one", rendered)
        self.assertIn("2₁₂:many ", rendered)

    def test_render_supports_plain_and_off_pane_count_styles(self):
        expected_by_style = {
            "plain": "2[4]:many ",
            "off": "2:many ",
        }
        for style, expected in expected_by_style.items():
            with self.subTest(style=style):
                payload = {
                    "width": 80,
                    "left_width": 4,
                    "right_width": 5,
                    "active": "@2",
                    "pane_count_style": style,
                    "windows": [
                        {
                            "id": "@2",
                            "index": "2",
                            "name": "many",
                            "label": " 2:many ",
                            "agent_count": 4,
                        },
                    ],
                }

                self.assertIn(expected, self.run_render(payload, 0))

    def test_pane_count_text_styles_preserve_labels_and_wrapping(self):
        payload = {
            "width": 18,
            "left_width": 0,
            "right_width": 0,
            "active": "@2",
            "windows": [
                {
                    "id": "@1", "index": "1", "name": "one",
                    "label": " 1:one ",
                },
                {
                    "id": "@2", "index": "2", "name": "many",
                    "label": " 2:many ", "agent_count": 12,
                },
                {
                    "id": "@3", "index": "3", "name": "pair",
                    "label": " 3:pair ", "agent_count": 2,
                },
            ],
        }
        for count_style in ("subscript", "plain", "off"):
            with self.subTest(count_style=count_style):
                original = {**payload, "pane_count_style": count_style}
                styled = {
                    **original,
                    "pane_count_text_style": "fg=#4cd8f0,nobold",
                    "pane_count_active_text_style": "fg=#103b49,nobold",
                }
                layout = self.run_plan(original)
                self.assertEqual(self.run_plan(styled), layout)
                rows = []
                for line in range(layout["line_count"]):
                    before = self.run_render(original, line)
                    after = self.run_render(styled, line)
                    self.assertEqual(
                        re.sub(r"#\[[^\]]*\]", "", after),
                        re.sub(r"#\[[^\]]*\]", "", before),
                    )
                    rows.append(after)
                rendered = "".join(rows)
                self.assertIn("1:one", rendered)
                if count_style == "off":
                    self.assertNotIn("#[push-default]", rendered)
                    continue
                count = "₁₂" if count_style == "subscript" else "[12]"
                self.assertIn(
                    f"2#[push-default]#[fg=#103b49,nobold]{count}"
                    "#[default]#[pop-default]:many",
                    rendered,
                )
                self.assertIn("#[fg=#4cd8f0,nobold]", rendered)

    def test_pane_count_width_participates_in_wrapping(self):
        result = self.run_plan(
            {
                "width": 10,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "windows": [
                    {"id": "@1", "label": " 1:a "},
                    {
                        "id": "@2",
                        "label": " 2:b ",
                        "agent_count": 2,
                    },
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 2, "lines": [["@1"], ["@2"]]},
        )

    def test_busy_activity_stays_flush_with_subscript_window_index(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@2",
            "animation_tick": 0,
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "color_scheme": "light",
            "windows": [
                {
                    "id": "@2",
                    "index": "2",
                    "name": "many",
                    "label": " 2:many ",
                    "agent_count": 4,
                    "busy_activity_count": 3,
                },
            ],
        }

        rendered = self.run_render(payload, 0)

        self.assertIn("▓#[fg=colour15]2₄:many ", rendered)

    def test_single_busy_activity_breathes_without_dropping_a_frame(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "color_scheme": "light",
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "busy",
                    "label": " 1:busy ",
                    "busy_activity_count": 1,
                },
            ],
        }

        frames = []
        for animation_tick in range(24):
            payload["animation_tick"] = animation_tick
            frames.append(self.run_render(payload, 0))

        self.assertTrue(all(frame.count("▓") == 1 for frame in frames))
        self.assertEqual(len(set(frames)), 13)

    def test_render_offsets_busy_activity_by_half_a_cycle(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "color_scheme": "light",
            "windows": [
                {
                    "id": "@1",
                    "index": "18",
                    "name": "theme",
                    "label": " 18:theme ",
                    "busy_activity_count": 2,
                },
            ],
        }
        expected_levels = (
            (0, 12),
            (1, 11),
            (2, 10),
            (3, 9),
            (4, 8),
            (5, 7),
            (6, 6),
            (7, 5),
            (8, 4),
            (9, 3),
            (10, 2),
            (11, 1),
            (12, 0),
            (11, 1),
            (10, 2),
            (9, 3),
            (8, 4),
            (7, 5),
            (6, 6),
            (5, 7),
            (4, 8),
            (3, 9),
            (2, 10),
            (1, 11),
        )

        for animation_tick, levels in enumerate(expected_levels):
            with self.subTest(animation_tick=animation_tick):
                payload["animation_tick"] = animation_tick
                rendered = self.run_render(payload, 0)
                expected = "".join(
                    f"#[fg=#{TEST_ACTIVITY_PALETTES['light']['active'][level]}]▓"
                    for level in levels
                )
                self.assertIn(
                    "#[range=window|18]"
                    "#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]"
                    f"{expected}#[fg=colour15]18:theme ",
                    rendered,
                )

    def test_render_distributes_activity_phases_across_windows(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@3",
            "animation_tick": 1,
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "color_scheme": "light",
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "one",
                    "label": " 1:one ",
                    "busy_activity_count": 1,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "two",
                    "label": " 2:two ",
                    "busy_activity_count": 1,
                },
                {
                    "id": "@3",
                    "index": "3",
                    "name": "three",
                    "label": " 3:three ",
                    "busy_activity_count": 1,
                },
            ],
        }

        rendered = self.run_render(payload, 0)

        self.assertIn(
            "#[fg=#020202]▓#[fg=colour7]1:one ",
            rendered,
        )
        self.assertIn(
            "#[range=window|2]#[fg=colour7]"
            "#[fg=#0A0A0A]▓#[fg=colour7]2:two ",
            rendered,
        )
        self.assertIn(
            "#[fg=#080000]▓#[fg=colour15]3:three ",
            rendered,
        )

    def test_busy_activity_replaces_left_padding(self):
        windows = [
            {
                "id": "@1",
                "index": "1",
                "name": "a",
                "label": " 1:a ",
                "busy_activity_count": 2,
            },
            {"id": "@2", "index": "2", "name": "b", "label": " 2:b "},
        ]

        result = self.run_plan(
            {
                "width": 10,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "windows": windows,
            }
        )

        self.assertEqual(
            result,
            {"line_count": 2, "lines": [["@1"], ["@2"]]},
        )

    def test_render_can_defer_activity_frames_to_a_tmux_option(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "animation_option": "@tmux-window-wrap-animation-tick",
            "color_scheme_option": "@tmux-window-wrap-color-scheme",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@1",
                    "index": "18",
                    "name": "theme",
                    "label": " 18:theme ",
                    "busy_activity_count": 2,
                },
            ],
        }

        rendered = self.run_render(payload, 0)

        self.assertIn(
            "#{?#{==:#{@tmux-window-wrap-color-scheme},dark},",
            rendered,
        )
        self.assertIn(
            "#{m/r:^([0-9]|1[0-9]|2[0-3])$,"
            "#{@tmux-window-wrap-animation-tick}}",
            rendered,
        )
        self.assertIn(
            "#{e|<:#{@tmux-window-wrap-animation-tick},12}",
            rendered,
        )
        self.assertIn("#[fg=#000001]▓#[fg=#00000D]▓", rendered)
        self.assertIn("#[fg=#010000]▓#[fg=#0D0000]▓", rendered)
        self.assertIn(
            "}#[fg=colour15]18:theme ",
            rendered,
        )

    def test_deferred_activity_lookup_has_logarithmic_format_depth(self):
        rendered = self.run_render(
            {
                "width": 80,
                "left_width": 4,
                "right_width": 5,
                "active": "@1",
                "animation_option": "@tmux-window-wrap-animation-tick",
                "color_scheme_option": "@tmux-window-wrap-color-scheme",
                "windows": [
                    {
                        "id": "@1",
                        "index": "1",
                        "name": "busy",
                        "label": " 1:busy ",
                        "busy_activity_count": 1,
                    },
                ],
            },
            0,
        )

        self.assertLessEqual(self.maximum_tmux_format_depth(rendered), 10)

    def test_inactive_activity_restores_window_name_colour(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@2",
            "animation_tick": 0,
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "color_scheme": "dark",
            "windows": [
                {
                    "id": "@1",
                    "index": "18",
                    "name": "theme",
                    "label": " 18:theme ",
                    "busy_activity_count": 1,
                },
                {
                    "id": "@2",
                    "index": "19",
                    "name": "active",
                    "label": " 19:active ",
                },
            ],
        }

        rendered = self.run_render(payload, 0)

        self.assertIn(
            "#[fg=#000100]▓#[fg=colour7]18:theme ",
            rendered,
        )

    def test_render_indents_the_third_line(self):
        payload = {
            "width": 20,
            "left_width": 4,
            "right_width": 5,
            "active": "@7",
            "windows": [
                {
                    "id": f"@{index}",
                    "index": str(index),
                    "name": "a",
                    "label": f" {index}:a ",
                }
                for index in range(1, 8)
            ],
        }

        third_line = self.run_render(payload, 2)

        self.assertTrue(third_line.startswith("    "))
        self.assertIn("#[range=window|6]", third_line)
        self.assertIn("#[range=window|7]", third_line)
        self.assertIn(" 7:a ", third_line)

    def test_extreme_width_reduces_indent_to_keep_active_window_visible(self):
        payload = {
            "width": 9,
            "left_width": 9,
            "right_width": 0,
            "active": "@1",
            "windows": [
                {"id": "@1", "index": "1", "name": "a", "label": " 1:a "},
            ],
        }

        self.assertEqual(
            self.run_plan(payload),
            {"line_count": 2, "lines": [[], ["@1"]]},
        )
        self.assertEqual(
            self.run_render(payload, 1),
            "    #[range=window|1]#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]"
            " 1:a #[bg=default]#[fg=blue]#[default]#[norange]",
        )

    def test_oversized_overflow_label_still_makes_progress_across_lines(self):
        result = self.run_plan(
            {
                "width": 20,
                "left_width": 4,
                "right_width": 5,
                "active": "@1",
                "windows": [
                    {"id": "@1", "label": " 1:a "},
                    {"id": "@2", "label": " 2:abcdefghijklmnopqrst "},
                    {"id": "@3", "label": " 3:b "},
                ],
            }
        )

        self.assertEqual(
            result,
            {"line_count": 3, "lines": [["@1"], ["@2"], ["@3"]]},
        )

    def test_window_name_cannot_inject_tmux_status_styles(self):
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "x#[bg=red]y",
                    "label": " 1:x#[bg=red]y ",
                },
            ],
        }

        self.assertEqual(
            self.run_render(payload, 0),
            "#[range=window|1]#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]"
            " 1:x##[bg=red]y #[bg=default]#[fg=blue]#[default]#[norange]",
        )

    def test_waiting_window_renders_active_and_inactive_styles_without_width_change(self):
        namespace = runpy.run_path(str(SCRIPT))
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        self.assertEqual(
            namespace["WAITING_PANES_FORMAT"],
            "#{P:#{?#{!=:#{@tmux-window-wrap-waiting},},"
            "#{&&:#{!:#{pane_dead}},#{&&:#{==:#{@tmux-window-wrap-activity},"
            "#{pane_current_command}},#{==:#{@tmux-window-wrap-waiting},"
            "#{pane_current_command}}}},0}}",
        )
        self.assertEqual(
            namespace["WAITING_PANES_TAGGED_FORMAT"],
            "w" + namespace["WAITING_PANES_FORMAT"],
        )
        self.assertEqual(
            namespace["WAITING_WINDOW_FORMAT"],
            "#{m:*1*," + namespace["WAITING_PANES_FORMAT"] + "}",
        )
        for scheme in ("light", "dark"):
            for role in ("inactive", "active"):
                self.assertEqual(len(waiting_palettes[scheme][role]), 13)
            self.assertEqual(
                waiting_palettes[scheme]["active"],
                waiting_palettes[scheme]["inactive"],
            )

        # Non-waiting output must stay byte-for-byte identical whether waiting is
        # omitted or explicitly False.
        base_payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "animation_tick": 0,
            "color_scheme": "dark",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "one",
                    "label": " 1:one ",
                    "busy_activity_count": 1,
                    "agent_count": 2,
                    "synchronized": True,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "two",
                    "label": " 2:two ",
                    "busy_activity_count": 1,
                    "agent_count": 2,
                    "synchronized": True,
                },
            ],
        }
        explicit_false_payload = {
            **base_payload,
            "windows": [{**w, "waiting": False} for w in base_payload["windows"]],
        }
        self.assertEqual(
            self.run_render(explicit_false_payload, 0),
            self.run_render(base_payload, 0),
        )

        # Static dark and light active/inactive waiting styles (with & without ▓).
        inactive_tokens = {
            "dark": "#[bg=colour52]#[fg=colour224]",
            "light": "#[bg=colour224]#[fg=colour88]",
        }
        for scheme in ("dark", "light"):
            inactive_style = inactive_tokens[scheme]
            for busy_count in (0, 1):
                with self.subTest(scheme=scheme, busy_count=busy_count):
                    payload = {
                        "width": 80,
                        "left_width": 4,
                        "right_width": 5,
                        "active": "@1",
                        "animation_tick": 0,
                        "color_scheme": scheme,
                        "activity_palettes": TEST_ACTIVITY_PALETTES,
                        "windows": [
                            {
                                "id": "@1",
                                "index": "1",
                                "name": "act",
                                "label": " 1:act ",
                                "busy_activity_count": busy_count,
                                "waiting": True,
                            },
                            {
                                "id": "@2",
                                "index": "2",
                                "name": "bg",
                                "label": " 2:bg ",
                                "busy_activity_count": busy_count,
                                "waiting": True,
                            },
                        ],
                    }
                    non_waiting = {
                        **payload,
                        "windows": [
                            {**w, "waiting": False} for w in payload["windows"]
                        ],
                    }
                    rendered = self.run_render(payload, 0)
                    non_waiting_rendered = self.run_render(non_waiting, 0)

                    # Zero display-width change and identical wrapping plan.
                    self.assertEqual(self.run_plan(payload), self.run_plan(non_waiting))
                    self.assertEqual(
                        re.sub(r"#\[[^\]]*\]", "", rendered),
                        re.sub(r"#\[[^\]]*\]", "", non_waiting_rendered),
                    )
                    if busy_count == 1:
                        active_glyph = f"#[fg=#{waiting_palettes[scheme]['active'][0]}]▓"
                        inactive_glyph = f"#[fg=#{waiting_palettes[scheme]['inactive'][12]}]▓"
                        expected = (
                            f"#[range=window|1]{active_glyph}"
                            "#[bg=red]#[fg=colour231]#[bold]"
                            "1:act #[bg=default]#[default]#[norange]"
                            f"#[range=window|2]{inactive_glyph}{inactive_style}"
                            "2:bg#[default] #[norange]"
                        )
                    else:
                        expected = (
                            "#[range=window|1]#[bg=red]#[fg=colour231]#[bold]"
                            " 1:act #[bg=default]#[default]#[norange]"
                            f"#[range=window|2] {inactive_style}"
                            "2:bg#[default] #[norange]"
                        )
                    self.assertEqual(rendered, expected)

        # client_theme=True dynamic dispatch uses comma-free tokens with ▓ outside pill.
        scheme_ref = "#{?client_theme,#{client_theme},#{@tmux-window-wrap-color-scheme}}"
        dynamic_payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "animation_variable": "TMUX_WINDOW_WRAP_ANIMATION_TICK",
            "client_theme": True,
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "act",
                    "label": " 1:act ",
                    "busy_activity_count": 1,
                    "waiting": True,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "bg",
                    "label": " 2:bg ",
                    "busy_activity_count": 1,
                    "waiting": True,
                },
            ],
        }
        dynamic_rendered = self.run_render(dynamic_payload, 0)
        self.assertIn(
            "}#[bg=red]#[fg=colour231]#[bold]1:act #[bg=default]#[default]#[norange]",
            dynamic_rendered,
        )
        self.assertIn(
            "}#{?#{==:"
            + scheme_ref
            + ",dark},#[bg=colour52]#[fg=colour224],#[bg=colour224]#[fg=colour88]}2:bg#[default] #[norange]",
            dynamic_rendered,
        )
        self.assertNotIn("#[bg=colour52,fg=colour224]", dynamic_rendered)
        self.assertNotIn("#[bg=colour224,fg=colour88]", dynamic_rendered)

    def test_waiting_window_avoids_sub_element_clashes_and_preserves_phases_and_depth(self):
        namespace = runpy.run_path(str(SCRIPT))
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        window_width = namespace["window_width"]
        distribute_phases = namespace["distribute_activity_phases"]

        waiting_win = {
            "id": "@1",
            "index": "1",
            "name": "wait",
            "label": " 1:wait ▶ ",
            "agent_count": 2,
            "busy_activity_count": 2,
            "synchronized": True,
            "waiting": True,
        }
        normal_win = {
            "id": "@2",
            "index": "2",
            "name": "busy",
            "label": " 2:busy ",
            "agent_count": 2,
            "busy_activity_count": 1,
            "synchronized": False,
            "waiting": False,
        }
        non_waiting_copy = {**waiting_win, "waiting": False}

        # window_width() and distribute_activity_phases() are unchanged by waiting.
        for count_style in ("subscript", "plain", "off"):
            self.assertEqual(
                window_width(waiting_win, count_style),
                window_width(non_waiting_copy, count_style),
            )
        self.assertEqual(
            distribute_phases([waiting_win, normal_win]),
            distribute_phases([non_waiting_copy, normal_win]),
        )
        # 3 total busy cells -> phases (0, 8) for @1 and (16,) for @2.
        self.assertEqual(
            distribute_phases([waiting_win, normal_win]),
            {"@1": (0, 8), "@2": (16,)},
        )

        for active_id in ("@1", "@2"):
            for scheme in ("dark", "light"):
                for count_style in ("subscript", "plain"):
                    with self.subTest(
                        active_id=active_id,
                        scheme=scheme,
                        count_style=count_style,
                    ):
                        payload = {
                            "width": 80,
                            "left_width": 4,
                            "right_width": 5,
                            "active": active_id,
                            "animation_tick": 0,
                            "color_scheme": scheme,
                            "pane_count_style": count_style,
                            "pane_count_text_style": "fg=#f00000,bold",
                            "pane_count_active_text_style": "fg=#103b49,nobold",
                            "activity_palettes": TEST_ACTIVITY_PALETTES,
                            "windows": [waiting_win, normal_win],
                        }
                        rendered = self.run_render(payload, 0)
                        wait_seg, normal_seg = rendered.split("#[range=window|2]", 1)
                        normal_seg = "#[range=window|2]" + normal_seg

                        # Waiting window has zero sub-element style clashes.
                        self.assertNotIn("#f00000", wait_seg)
                        self.assertNotIn("#103b49", wait_seg)
                        self.assertNotIn("#[push-default]", wait_seg)
                        self.assertNotIn("#[fg=red]▶", wait_seg)
                        # Uses DEFAULT_WAITING_ACTIVITY_PALETTES, not TEST_ACTIVITY_PALETTES.
                        role = "active" if active_id == "@1" else "inactive"
                        # Tick 0 with phases (0, 8) -> levels (0, 8).
                        expected_glyphs = (
                            f"#[fg=#{waiting_palettes[scheme][role][0]}]▓"
                            f"#[fg=#{waiting_palettes[scheme][role][8]}]▓"
                        )
                        self.assertIn(expected_glyphs, wait_seg)
                        self.assertNotIn(TEST_ACTIVITY_PALETTES[scheme][role][0], wait_seg)

                        count_token = "₂" if count_style == "subscript" else "[2]"
                        if active_id == "@1":
                            self.assertIn(
                                f"#[range=window|1]{expected_glyphs}"
                                "#[bg=red]#[fg=colour231]#[bold]"
                                f"1{count_token}:wait ▶ #[bg=default]#[default]#[norange]",
                                wait_seg,
                            )
                        else:
                            expected_pill = (
                                "#[bg=colour52]#[fg=colour224]"
                                if scheme == "dark"
                                else "#[bg=colour224]#[fg=colour88]"
                            )
                            self.assertIn(
                                f"#[range=window|1]{expected_glyphs}{expected_pill}"
                                f"1{count_token}:wait ▶#[default] #[norange]",
                                wait_seg,
                            )
                        # Sibling non-waiting window keeps its normal count style & palette.
                        expected_sibling_style = (
                            "fg=#103b49,nobold"
                            if active_id == "@2"
                            else "fg=#f00000,bold"
                        )
                        self.assertIn(expected_sibling_style, normal_seg)

        # Logarithmic format depth <= 10 for waiting windows with client_theme +
        # deferred animation_variable, both with live_active=False and live_active=True.
        for live_active in (False, True):
            with self.subTest(live_active=live_active):
                rendered = self.run_render(
                    {
                        "width": 80,
                        "left_width": 4,
                        "right_width": 5,
                        "active": "@1",
                        "animation_variable": "TMUX_WINDOW_WRAP_ANIMATION_TICK",
                        "client_theme": True,
                        "live_active": live_active,
                        "windows": [waiting_win],
                    },
                    0,
                )
                self.assertLessEqual(self.maximum_tmux_format_depth(rendered), 10)
                if live_active:
                    self.assertIn("#{==:#{window_id},@1},#[range=window|1]", rendered)
                # Waiting window never references personal pane-count style options.
                self.assertNotIn("@tmux-window-wrap-pane-count-", rendered)
                self.assertNotIn("#[fg=red]▶", rendered)

    def test_static_tick_with_color_scheme_option_dispatches_dark_and_light_activity_palettes(self):
        namespace = runpy.run_path(str(SCRIPT))
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        scheme_options = (
            (
                {"client_theme": True},
                "#{?client_theme,#{client_theme},#{@tmux-window-wrap-color-scheme}}",
            ),
            (
                {"color_scheme_option": "@tmux-window-wrap-color-scheme"},
                "#{@tmux-window-wrap-color-scheme}",
            ),
        )
        for option_fields, scheme_ref in scheme_options:
            for waiting in (True, False):
                with self.subTest(option_fields=option_fields, waiting=waiting):
                    palettes = waiting_palettes if waiting else TEST_ACTIVITY_PALETTES
                    payload = {
                        "width": 80,
                        "left_width": 4,
                        "right_width": 5,
                        "active": "@1",
                        "animation_tick": 0,
                        "color_scheme": "light",
                        "activity_palettes": TEST_ACTIVITY_PALETTES,
                        **option_fields,
                        "windows": [
                            {
                                "id": "@1",
                                "index": "1",
                                "name": "act",
                                "label": " 1:act ",
                                "busy_activity_count": 1,
                                "waiting": waiting,
                            },
                            {
                                "id": "@2",
                                "index": "2",
                                "name": "bg",
                                "label": " 2:bg ",
                                "busy_activity_count": 1,
                                "waiting": waiting,
                            },
                            {
                                "id": "@3",
                                "index": "3",
                                "name": "idle",
                                "label": " 3:idle ",
                                "busy_activity_count": 0,
                                "waiting": waiting,
                            },
                        ],
                    }
                    rendered = self.run_render(payload, 0)
                    # Two busy windows -> phases (0,) for @1 and (12,) for @2.
                    expected_active = (
                        "#{?#{==:" + scheme_ref + ",dark},"
                        f"#[fg=#{palettes['dark']['active'][0]}]▓,"
                        f"#[fg=#{palettes['light']['active'][0]}]▓}}"
                    )
                    expected_inactive = (
                        "#{?#{==:" + scheme_ref + ",dark},"
                        f"#[fg=#{palettes['dark']['inactive'][12]}]▓,"
                        f"#[fg=#{palettes['light']['inactive'][12]}]▓}}"
                    )
                    self.assertIn(expected_active, rendered)
                    self.assertIn(expected_inactive, rendered)
                    # Window @3 has no busy panes; must not emit an empty conditional.
                    self.assertNotIn(",dark},,}", rendered)
                    if waiting:
                        self.assertIn(
                            "#[range=window|1]"
                            + expected_active
                            + "#[bg=red]#[fg=colour231]#[bold]1:act ",
                            rendered,
                        )
                        self.assertIn(
                            "#[range=window|2]"
                            + expected_inactive
                            + "#{?#{==:" + scheme_ref + ",dark},#[bg=colour52]#[fg=colour224],#[bg=colour224]#[fg=colour88]}2:bg#[default] #[norange]",
                            rendered,
                        )
                    else:
                        self.assertIn(expected_active + "#[fg=colour15]1:act ", rendered)
                        self.assertIn(expected_inactive + "#[fg=colour7]2:bg", rendered)
                    self.assertLessEqual(self.maximum_tmux_format_depth(rendered), 10)

    def test_config_tone_anchors_match_agent_tones_defaults(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        conf_text = CONFIG.read_text(encoding="utf-8")
        self.assertIn(
            "set -goq @tmux-window-wrap-activity-color-mode 'brand'",
            conf_text,
        )
        found = {}
        for match in re.finditer(
            r"^set -goq @aipane-tone-(light|dark)-([a-z]) '([0-9A-Fa-f]{6})'$",
            conf_text,
            re.MULTILINE,
        ):
            scheme, code, colour = match.groups()
            found.setdefault(code, {})[scheme] = colour
        self.assertEqual(set(found.keys()), set(agent_tones.DEFAULT_TONE_ANCHORS.keys()))
        for code, (expected_light, expected_dark) in agent_tones.DEFAULT_TONE_ANCHORS.items():
            self.assertEqual(found[code]["light"], expected_light)
            self.assertEqual(found[code]["dark"], expected_dark)
            self.assertIn(f",#{{@aipane-tone-light-{code}}},{expected_light}}}/", conf_text)
            self.assertIn(f",#{{@aipane-tone-dark-{code}}},{expected_dark}}}", conf_text)

    def test_single_theme_stdin_json_palette_does_not_require_unused_scheme_or_role(self):
        # Fixed light theme with only light.active provided (legacy single-theme JSON).
        light_active = list(TEST_ACTIVITY_PALETTES["light"]["active"])
        light_only_payload = {
            "width": 80,
            "left_width": 0,
            "right_width": 0,
            "active": "@1",
            "color_scheme": "light",
            "animation_tick": 0,
            "activity_palettes": {"light": {"active": light_active}},
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "act",
                    "label": " 1:act ",
                    "busy_activity_count": 1,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "idle",
                    "label": " 2:idle ",
                    "busy_activity_count": 0,
                },
            ],
        }
        rendered_mono = self.run_render(light_only_payload, 0)
        self.assertIn(f"#[fg=#{light_active[0]}]▓#[fg=colour15]1:act ", rendered_mono)

        # Animated single-theme (animation_variable set, no color_scheme_option) also stays single-theme.
        animated_mono = self.run_render(
            {
                **light_only_payload,
                "animation_variable": "TMUX_WINDOW_WRAP_ANIMATION_TICK",
            },
            0,
        )
        self.assertIn(f"#[fg=#{light_active[0]}]▓", animated_mono)

        # Fixed dark theme with only dark.inactive works for both mono inactive and brand neutral.
        dark_inactive = list(TEST_ACTIVITY_PALETTES["dark"]["inactive"])
        for mode in ("mono", "brand"):
            with self.subTest(mode=mode):
                rendered_dark = self.run_render(
                    {
                        "width": 80,
                        "left_width": 0,
                        "right_width": 0,
                        "active": "@2",
                        "color_scheme": "dark",
                        "animation_tick": 0,
                        "activity_color_mode": mode,
                        "activity_palettes": {"dark": {"inactive": dark_inactive}},
                        "windows": [
                            {
                                "id": "@1",
                                "index": "1",
                                "name": "bg",
                                "label": " 1:bg ",
                                "busy_activity_count": 1,
                                "busy_tones": ["n"],
                            },
                            {
                                "id": "@2",
                                "index": "2",
                                "name": "act",
                                "label": " 2:act ",
                                "busy_activity_count": 0,
                            },
                        ],
                    },
                    0,
                )
                self.assertIn(f"#[fg=#{dark_inactive[0]}]▓#[fg=colour7]1:bg ", rendered_dark)

        # Brand mode with all known brand tones needs neither other scheme nor inactive palette.
        rendered_branded = self.run_render(
            {
                "width": 80,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "color_scheme": "light",
                "animation_tick": 12,
                "activity_color_mode": "brand",
                "activity_palettes": {"light": {}},
                "windows": [
                    {
                        "id": "@1",
                        "index": "1",
                        "name": "qwen",
                        "label": " 1:qwen ",
                        "busy_activity_count": 1,
                        "busy_tones": ["q"],
                    },
                ],
            },
            0,
        )
        self.assertIn("#[range=window|1]#[fg=#7450A8]▓#[fg=blue]", rendered_branded)

    def test_brand_mode_render_does_not_load_activity_evidence_detectors(self):
        program = (
            "import builtins, runpy, sys\n"
            "original_import = builtins.__import__\n"
            "def import_without_detectors(name, *args, **kwargs):\n"
            "    if name in {'agent_activity', 'agent_identity', 'sqlite3', 'dsh_activity'}:\n"
            "        raise AssertionError('brand render loaded detector: ' + name)\n"
            "    return original_import(name, *args, **kwargs)\n"
            "builtins.__import__ = import_without_detectors\n"
            "sys.argv = [sys.argv[1], 'render', '--line', '0', '--activity-color-mode', 'brand']\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        payload = {
            "width": 80,
            "left_width": 0,
            "right_width": 0,
            "active": "@1",
            "color_scheme": "dark",
            "animation_tick": 12,
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "mix",
                    "label": " 1:mix ",
                    "busy_activity_count": 2,
                    "busy_tones": ["q", "k"],
                }
            ],
        }
        completed = subprocess.run(
            [sys.executable, "-B", "-c", program, str(SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("#[fg=#B995F0]▓", completed.stdout)

    def test_brand_tone_mono_mode_is_byte_identical_regression(self):
        base_payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@1",
            "animation_tick": 3,
            "color_scheme": "dark",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "act",
                    "label": " 1:act ",
                    "busy_activity_count": 3,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "bg",
                    "label": " 2:bg ",
                    "busy_activity_count": 3,
                },
            ],
        }
        with_tones = {
            **base_payload,
            "windows": [
                {**base_payload["windows"][0], "busy_tones": ["a", "x", "k"]},
                {**base_payload["windows"][1], "busy_tones": ["q", "m", "g"]},
            ],
        }
        for extra in (
            {},
            {"animation_variable": "TMUX_WINDOW_WRAP_ANIMATION_TICK", "client_theme": True},
            {"client_theme": True, "live_active": True},
        ):
            with self.subTest(extra=extra):
                baseline = self.run_render({**base_payload, **extra}, 0)
                omitted_mode = self.run_render({**with_tones, **extra}, 0)
                explicit_mono = self.run_render(
                    {**with_tones, **extra, "activity_color_mode": "mono"},
                    0,
                )
                cli_mono = self.run_cli(
                    ["render", "--line", "0", "--activity-color-mode", "mono"],
                    {**with_tones, **extra, "activity_color_mode": "brand"},
                ).rstrip("\n")
                self.assertEqual(omitted_mode, baseline)
                self.assertEqual(explicit_mono, baseline)
                self.assertEqual(cli_mono, baseline)

    def test_brand_mode_six_brand_mix_ramps_phases_width_depth_and_static_dispatch(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        window_width = namespace["window_width"]
        level_seq = namespace["ACTIVITY_LEVEL_SEQUENCE"]
        tones = ["a", "x", "k", "q", "m", "g"]
        phases = (0, 4, 8, 12, 16, 20)
        busy_win = {
            "id": "@1",
            "index": "1",
            "name": "six",
            "label": " 1:six ",
            "agent_count": 6,
            "busy_activity_count": 6,
            "busy_tones": tones,
        }
        plain_win = {k: v for k, v in busy_win.items() if k != "busy_tones"}
        for style in ("subscript", "plain", "off"):
            self.assertEqual(window_width(busy_win, style), window_width(plain_win, style))

        for scheme in ("light", "dark"):
            anchor_idx = 0 if scheme == "light" else 1
            ramps = [
                agent_tones.derive_oklab_ramp(
                    agent_tones.DEFAULT_TONE_ANCHORS[code][anchor_idx],
                    scheme,
                )
                for code in tones
            ]
            for active_id in ("@1", "@2"):
                for tick in (0, 5, 12, 19):
                    with self.subTest(scheme=scheme, active_id=active_id, tick=tick):
                        brand_payload = {
                            "width": 80,
                            "left_width": 4,
                            "right_width": 5,
                            "active": active_id,
                            "animation_tick": tick,
                            "color_scheme": scheme,
                            "activity_color_mode": "brand",
                            "activity_palettes": TEST_ACTIVITY_PALETTES,
                            "windows": [
                                busy_win,
                                {"id": "@2", "index": "2", "name": "idle", "label": " 2:idle "},
                            ],
                        }
                        mono_payload = {**brand_payload, "activity_color_mode": "mono"}
                        self.assertEqual(self.run_plan(brand_payload), self.run_plan(mono_payload))
                        rendered = self.run_render(brand_payload, 0)
                        mono_rendered = self.run_render(mono_payload, 0)
                        self.assertEqual(
                            re.sub(r"#\[[^\]]*\]", "", rendered),
                            re.sub(r"#\[[^\]]*\]", "", mono_rendered),
                        )
                        expected_glyphs = "".join(
                            f"#[fg=#{ramp[level_seq[(tick + phase) % len(level_seq)]]}]▓"
                            for ramp, phase in zip(ramps, phases)
                        )
                        if active_id == "@1":
                            self.assertIn(
                                f"#[range=window|1]{expected_glyphs}"
                                "#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]1₆:six "
                                "#[bg=default]#[fg=blue]#[default]#[norange]",
                                rendered,
                            )
                        else:
                            self.assertIn(
                                f"#[range=window|1]#[fg=colour7]{expected_glyphs}"
                                "#[fg=colour7]1₆:six #[norange]",
                                rendered,
                            )

        # Animated 24-frame lookup depth <= 10 for both live_active False and True.
        for live_active in (False, True):
            with self.subTest(live_active=live_active):
                rendered = self.run_render(
                    {
                        "width": 80,
                        "left_width": 4,
                        "right_width": 5,
                        "active": "@1",
                        "animation_variable": "TMUX_WINDOW_WRAP_ANIMATION_TICK",
                        "client_theme": True,
                        "live_active": live_active,
                        "activity_color_mode": "brand",
                        "windows": [busy_win],
                    },
                    0,
                )
                self.assertLessEqual(self.maximum_tmux_format_depth(rendered), 10)
                if live_active:
                    self.assertIn("#{==:#{window_id},@1},#[range=window|1]", rendered)

        # Static tick + --client-theme dual-theme dispatch.
        scheme_ref = "#{?client_theme,#{client_theme},#{@tmux-window-wrap-color-scheme}}"
        static_dual = self.run_cli(
            [
                "render",
                "--line",
                "0",
                "--client-theme",
                "--activity-color-mode",
                "brand",
            ],
            {
                "width": 80,
                "left_width": 4,
                "right_width": 5,
                "active": "@1",
                "animation_tick": 0,
                "windows": [
                    busy_win,
                    {"id": "@2", "index": "2", "name": "idle", "label": " 2:idle "},
                ],
            },
        ).rstrip("\n")
        expected_dark = "".join(
            f"#[fg=#{agent_tones.derive_oklab_ramp(agent_tones.DEFAULT_TONE_ANCHORS[code][1], 'dark')[level_seq[phase]]}]▓"
            for code, phase in zip(tones, phases)
        )
        expected_light = "".join(
            f"#[fg=#{agent_tones.derive_oklab_ramp(agent_tones.DEFAULT_TONE_ANCHORS[code][0], 'light')[level_seq[phase]]}]▓"
            for code, phase in zip(tones, phases)
        )
        self.assertIn(
            f"#[range=window|1]#{{?#{{==:{scheme_ref},dark}},{expected_dark},{expected_light}}}"
            "#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]1#[push-default]#[",
            static_dual,
        )
        self.assertIn("]₆#[default]#[pop-default]:six ", static_dual)
        self.assertNotIn(",dark},,}", static_dual)
        self.assertLessEqual(self.maximum_tmux_format_depth(static_dual), 10)

    def test_brand_mode_active_eviction_waiting_precedence_neutral_and_bad_anchors(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        # 1. Active window with 0 busy panes preserves leading space inside blue pill.
        idle_active = self.run_render(
            {
                "width": 80,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "activity_color_mode": "brand",
                "windows": [
                    {"id": "@1", "index": "1", "name": "idle", "label": " 1:idle ", "busy_activity_count": 0},
                ],
            },
            0,
        )
        self.assertEqual(
            idle_active,
            "#[range=window|1]#[fg=blue]#[bg=blue]#[fg=colour15]#[bold] 1:idle "
            "#[bg=default]#[fg=blue]#[default]#[norange]",
        )

        # 2. Brand + waiting=True stays 100% on waiting red path while sibling keeps brand.
        waiting_brand_payload = {
            "width": 80,
            "left_width": 0,
            "right_width": 0,
            "active": "@1",
            "animation_tick": 0,
            "color_scheme": "dark",
            "activity_color_mode": "brand",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "alert",
                    "label": " 1:alert ",
                    "busy_activity_count": 1,
                    "busy_tones": ["q"],
                    "waiting": True,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "work",
                    "label": " 2:work ",
                    "busy_activity_count": 1,
                    "busy_tones": ["k"],
                    "waiting": False,
                },
            ],
        }
        waiting_mono_payload = {**waiting_brand_payload, "activity_color_mode": "mono"}
        brand_out = self.run_render(waiting_brand_payload, 0)
        mono_out = self.run_render(waiting_mono_payload, 0)
        brand_w1, brand_w2 = brand_out.split("#[range=window|2]", 1)
        mono_w1, _ = mono_out.split("#[range=window|2]", 1)
        self.assertEqual(brand_w1, mono_w1)
        self.assertIn("#[range=window|1]#[fg=#A8424C]▓#[bg=red]#[fg=colour231]#[bold]", brand_w1)
        # Sibling window @2 (phase 12 -> peak index 12) uses Kimi dark anchor 59CCC8.
        self.assertIn("#[fg=#59CCC8]▓#[fg=colour7]2:work ", "#[range=window|2]" + brand_w2)

        # 3. Neutral ('n'), invalid tone ('z', ''), and mismatched length all use inactive gray ramp
        # for BOTH active and inactive windows in brand mode.
        for scheme in ("light", "dark"):
            inactive_ramp = TEST_ACTIVITY_PALETTES[scheme]["inactive"]
            active_ramp = TEST_ACTIVITY_PALETTES[scheme]["active"]
            for tones_field in (["n", "z"], ["?", ""], None, ["q"]):
                for active_id in ("@1", "@2"):
                    with self.subTest(scheme=scheme, tones_field=tones_field, active_id=active_id):
                        win = {
                            "id": "@1",
                            "index": "1",
                            "name": "neu",
                            "label": " 1:neu ",
                            "busy_activity_count": 2,
                        }
                        if tones_field is not None:
                            win["busy_tones"] = tones_field
                        out = self.run_render(
                            {
                                "width": 80,
                                "left_width": 0,
                                "right_width": 0,
                                "active": active_id,
                                "animation_tick": 0,
                                "color_scheme": scheme,
                                "activity_color_mode": "brand",
                                "activity_palettes": TEST_ACTIVITY_PALETTES,
                                "windows": [
                                    win,
                                    {"id": "@2", "index": "2", "name": "other", "label": " 2:other "},
                                ],
                            },
                            0,
                        )
                        # Two busy panes -> phases 0 and 12 -> levels 0 and 12 from inactive ramp.
                        expected = f"#[fg=#{inactive_ramp[0]}]▓#[fg=#{inactive_ramp[12]}]▓"
                        self.assertIn(expected, out)
                        self.assertNotIn(active_ramp[0], out)
                        self.assertNotIn(active_ramp[12], out)

        # 4. --tone-anchors valid override + bad hex fallback.
        custom_out = self.run_cli(
            [
                "render",
                "--line",
                "0",
                "--activity-color-mode",
                "brand",
                "--tone-anchors",
                "q:NOTHEX/#FF66CC,k:112233/BADHEX,bad:000000/FFFFFF,n:111111/222222",
            ],
            {
                "width": 80,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "animation_tick": 12,
                "color_scheme": "dark",
                "windows": [
                    {
                        "id": "@1",
                        "index": "1",
                        "name": "ov",
                        "label": " 1:ov ",
                        "busy_activity_count": 2,
                        "busy_tones": ["q", "k"],
                    }
                ],
            },
        ).rstrip("\n")
        # Tick 12 with phases (0, 12) -> levels (12, 0).
        expected_q_peak = agent_tones.derive_oklab_ramp("FF66CC", "dark")[12]
        expected_k_base = agent_tones.derive_oklab_ramp(
            agent_tones.DEFAULT_TONE_ANCHORS["k"][1],
            "dark",
        )[0]
        self.assertIn(f"#[fg=#{expected_q_peak}]▓#[fg=#{expected_k_base}]▓", custom_out)

        # 5. load_tmux_payload handles both 10-field legacy and 11-field new records + mismatch fallback.
        load_payload = namespace["load_tmux_payload"]
        sep = namespace["WINDOW_SEPARATOR"]
        args = namespace["argparse"].Namespace(
            session_id="$0",
            socket_name=None,
            width=80,
            left_width=0,
            right_width=0,
            activity_color_mode="brand",
            tone_anchors="q:7450A8/FF66CC",
        )
        rows = "\n".join(
            (
                sep.join(("@1", "1", "legacy", "1", "0", "101", "111", "0", "1", "10")),
                sep.join(("@2", "2", "modern", "0", "0", "101", "111", "0", "1", "10", "q0k")),
                sep.join(("@3", "3", "mismatch", "0", "0", "11", "11", "0", "1", "12", "q")),
                "client-width=90",
            )
        ) + "\n"
        fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=rows, stderr=""))
        with mock.patch.dict(load_payload.__globals__, {"run_tmux": fake_run}):
            payload = load_payload(args)
        self.assertEqual(payload["activity_color_mode"], "brand")
        self.assertEqual(
            namespace["_resolve_tone_anchors"](payload["tone_anchors"])["q"],
            ("7450A8", "FF66CC"),
        )
        self.assertEqual(payload["windows"][0]["busy_tones"], ["n", "n"])
        self.assertEqual(payload["windows"][1]["busy_tones"], ["q", "k"])
        self.assertEqual(payload["windows"][2]["busy_tones"], ["n", "n"])

    def test_waiting_r3_oklch_palette_formula_contrast_chroma_hue_and_cold_start(self):
        import math

        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        mono_palettes = namespace["DEFAULT_ACTIVITY_PALETTES"]

        def oklab_dist(h1, h2):
            l1, a1, b1 = agent_tones.hex_to_oklab(h1)
            l2, a2, b2 = agent_tones.hex_to_oklab(h2)
            return math.sqrt((l1 - l2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2)

        spec = {
            "light": ("FAF4ED", 17.0, 0.685, 0.470, 0.145, 0.178, 2.75, 6.80, 36.0, 36.0),
            "dark": ("1F1F28", 17.0, 0.520, 0.730, 0.135, 0.160, 2.75, 6.30, 30.5, 42.0),
        }
        hex_re = re.compile(r"^[0-9A-F]{6}$")
        for scheme, (bg, hue_deg, l0, l1, c0, c1, min_trough_cr, min_peak_cr, min_hc, min_hm) in spec.items():
            idx = 0 if scheme == "light" else 1
            ramp = waiting_palettes[scheme]["inactive"]
            self.assertEqual(waiting_palettes[scheme]["active"], ramp)
            self.assertEqual(len(ramp), 13)
            self.assertEqual(len(set(ramp)), 13)
            for stop in ramp:
                self.assertRegex(stop, hex_re)

            # Exact match to the 17° OKLCH raised-floor formula.
            h_rad = math.radians(hue_deg)
            expected = tuple(
                agent_tones.oklab_to_hex(
                    l0 + (l1 - l0) * (i / 12.0),
                    (c0 + (c1 - c0) * (i / 12.0)) * math.cos(h_rad),
                    (c0 + (c1 - c0) * (i / 12.0)) * math.sin(h_rad),
                )
                for i in range(13)
            )
            self.assertEqual(ramp, expected)

            # Strictly monotonic contrast & non-decreasing chroma with strong ΔL swing.
            crs = [agent_tones.contrast_ratio(stop, bg) for stop in ramp]
            oks = [agent_tones.hex_to_oklab(stop) for stop in ramp]
            ls = [v[0] for v in oks]
            cs = [math.hypot(v[1], v[2]) for v in oks]
            hs = [agent_tones.oklab_hue_degrees(stop) for stop in ramp]
            self.assertGreaterEqual(crs[0], min_trough_cr)
            self.assertGreaterEqual(crs[-1], min_peak_cr)
            self.assertGreaterEqual(abs(ls[-1] - ls[0]), 0.21)
            for i in range(12):
                self.assertLess(crs[i], crs[i + 1])
                self.assertLessEqual(cs[i], cs[i + 1] + 1e-4)

            # 13x13 perceptual hue & 3D OKLab ΔE separation from all 8 brand ramps and neutral.
            brand_ramps = {
                code: agent_tones.derive_oklab_ramp(
                    agent_tones.DEFAULT_TONE_ANCHORS[code][idx],
                    scheme,
                )
                for code in agent_tones.TONE_CODES
            }
            min_h_c = min(
                agent_tones.hue_angular_distance(h1, agent_tones.oklab_hue_degrees(s2))
                for h1 in hs
                for s2 in brand_ramps["c"]
            )
            min_h_m = min(
                agent_tones.hue_angular_distance(h1, agent_tones.oklab_hue_degrees(s2))
                for h1 in hs
                for s2 in brand_ramps["m"]
            )
            self.assertGreaterEqual(min_h_c, min_hc)
            self.assertGreaterEqual(min_h_m, min_hm)
            for code, br in brand_ramps.items():
                min_de = min(oklab_dist(s1, s2) for s1 in ramp for s2 in br)
                self.assertGreaterEqual(min_de, 0.085, f"{scheme} too close to {code}: {min_de:.3f}")
            min_de_neut = min(
                oklab_dist(s1, s2)
                for s1 in ramp
                for s2 in mono_palettes[scheme]["inactive"]
            )
            self.assertGreaterEqual(min_de_neut, 0.135)

        # Fresh CLI render of all-waiting windows in both mono & brand must not import agent_tones.
        for mode in ("mono", "brand"):
            with self.subTest(mode=mode):
                program = (
                    "import builtins, runpy, sys\n"
                    "original_import = builtins.__import__\n"
                    "def guarded(name, *args, **kwargs):\n"
                    "    if name in {'agent_tones', 'agent_activity', 'agent_identity', 'sqlite3'}:\n"
                    "        raise AssertionError('unexpected import: ' + name)\n"
                    "    return original_import(name, *args, **kwargs)\n"
                    "builtins.__import__ = guarded\n"
                    "sys.argv = [sys.argv[1], 'render', '--line', '0', '--activity-color-mode', sys.argv[2]]\n"
                    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
                )
                payload = {
                    "width": 80,
                    "left_width": 0,
                    "right_width": 0,
                    "active": "@1",
                    "color_scheme": "dark",
                    "animation_tick": 12,
                    "windows": [
                        {
                            "id": "@1",
                            "index": "1",
                            "name": "allwait",
                            "label": " 1:allwait ",
                            "busy_activity_count": 2,
                            "busy_tones": ["c", "x"],
                            "busy_waiting": [True, True],
                            "waiting": True,
                        }
                    ],
                }
                completed = subprocess.run(
                    [sys.executable, "-B", "-c", program, str(SCRIPT), mode],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertIn("#[fg=#FC7983]▓", completed.stdout)

    def test_mixed_waiting_and_running_panes_per_pane_palettes_precedence_and_compat(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        waiting_state = namespace["_window_waiting_state"]
        level_seq = namespace["ACTIVITY_LEVEL_SEQUENCE"]

        # 1. D4 _window_waiting_state precedence & backward-compatibility matrix.
        self.assertEqual(waiting_state({"waiting": True}, 2), (True, (True, True)))
        self.assertEqual(waiting_state({"waiting": True}, 0), (True, ()))
        self.assertEqual(waiting_state({"waiting": False, "busy_waiting": [True, False]}, 2), (False, (False, False)))
        self.assertEqual(waiting_state({"busy_waiting": [True, False]}, 2), (True, (True, False)))
        self.assertEqual(waiting_state({"busy_waiting": [False, False]}, 2), (False, (False, False)))
        self.assertEqual(waiting_state({"busy_waiting": "10"}, 2), (True, (True, False)))
        self.assertEqual(waiting_state({"waiting": True, "busy_waiting": [False, False]}, 2), (False, (False, False)))
        # Empty/malformed/numeric falsy waiting values must NOT suppress valid busy_waiting
        # (strict `is False` only).
        for non_false_waiting in (None, "", [], 0, 0.0):
            self.assertEqual(
                waiting_state({"waiting": non_false_waiting, "busy_waiting": [True, False]}, 2),
                (True, (True, False)),
            )
        # Mismatched length / invalid types / invalid string chars fall back to bool(waiting).
        for bad_bw in ([True], [True, False, True], ["0", "1"], [1, 0], "1x", 123):
            self.assertEqual(
                waiting_state({"waiting": True, "busy_waiting": bad_bw}, 2),
                (True, (True, True)),
            )
            self.assertEqual(
                waiting_state({"busy_waiting": bad_bw}, 2),
                (False, (False, False)),
            )

        # 2. Mixed waiting + running panes across brand/mono, light/dark, active/inactive.
        # 3 busy panes: [waiting(c), running(x), running(n)] -> phases (0, 8, 16) at tick 0 -> levels (0, 8, 8).
        mixed_win = {
            "id": "@1",
            "index": "1",
            "name": "mix",
            "label": " 1:mix ▶ ",
            "agent_count": 3,
            "busy_activity_count": 3,
            "busy_tones": ["c", "x", "n"],
            "busy_waiting": [True, False, False],
            "synchronized": True,
        }
        other_win = {"id": "@2", "index": "2", "name": "idle", "label": " 2:idle "}
        for mode in ("brand", "mono"):
            for scheme in ("light", "dark"):
                idx = 0 if scheme == "light" else 1
                wait_ramp = waiting_palettes[scheme]["inactive"]
                x_ramp = agent_tones.derive_oklab_ramp(
                    agent_tones.DEFAULT_TONE_ANCHORS["x"][idx],
                    scheme,
                )
                neut_ramp = TEST_ACTIVITY_PALETTES[scheme]["inactive"]
                for active_id in ("@1", "@2"):
                    with self.subTest(mode=mode, scheme=scheme, active_id=active_id):
                        payload = {
                            "width": 80,
                            "left_width": 0,
                            "right_width": 0,
                            "active": active_id,
                            "animation_tick": 0,
                            "color_scheme": scheme,
                            "activity_color_mode": mode,
                            "pane_count_text_style": "fg=#f00000,bold",
                            "pane_count_active_text_style": "fg=#fff5e8,bold",
                            "activity_palettes": TEST_ACTIVITY_PALETTES,
                            "windows": [mixed_win, other_win],
                        }
                        non_waiting = {
                            **payload,
                            "windows": [{**mixed_win, "waiting": False}, other_win],
                        }
                        rendered = self.run_render(payload, 0)
                        non_waiting_rendered = self.run_render(non_waiting, 0)
                        # Zero width delta & identical wrapping plan.
                        self.assertEqual(self.run_plan(payload), self.run_plan(non_waiting))
                        self.assertEqual(
                            re.sub(r"#\[[^\]]*\]", "", rendered),
                            re.sub(r"#\[[^\]]*\]", "", non_waiting_rendered),
                        )
                        p1 = x_ramp[level_seq[8]] if mode == "brand" else neut_ramp[level_seq[8]]
                        expected_glyphs = (
                            f"#[fg=#{wait_ramp[level_seq[0]]}]▓"
                            f"#[fg=#{p1}]▓"
                            f"#[fg=#{neut_ramp[level_seq[16]]}]▓"
                        )
                        w1_seg = rendered.split("#[range=window|2]", 1)[0]
                        self.assertNotIn("#f00000", w1_seg)
                        self.assertNotIn("#fff5e8", w1_seg)
                        self.assertNotIn("#[fg=red]▶", w1_seg)
                        self.assertNotIn(TEST_ACTIVITY_PALETTES[scheme]["active"][8], w1_seg)
                        if active_id == "@1":
                            self.assertEqual(
                                w1_seg,
                                f"#[range=window|1]{expected_glyphs}"
                                "#[bg=red]#[fg=colour231]#[bold]1₃:mix ▶ #[bg=default]#[default]#[norange]",
                            )
                        else:
                            pill = (
                                "#[bg=colour52]#[fg=colour224]"
                                if scheme == "dark"
                                else "#[bg=colour224]#[fg=colour88]"
                            )
                            self.assertEqual(
                                w1_seg,
                                f"#[range=window|1]{expected_glyphs}"
                                f"{pill}1₃:mix ▶#[default] #[norange]",
                            )

        # 3. Custom --tone-anchors must apply to running panes inside a mixed waiting window!
        custom_mixed = self.run_cli(
            [
                "render",
                "--line",
                "0",
                "--activity-color-mode",
                "brand",
                "--tone-anchors",
                "x:112233/55DD77",
            ],
            {
                "width": 80,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "animation_tick": 0,
                "color_scheme": "dark",
                "windows": [
                    {
                        "id": "@1",
                        "index": "1",
                        "name": "mix",
                        "label": " 1:mix ",
                        "busy_activity_count": 2,
                        "busy_tones": ["c", "x"],
                        "busy_waiting": [True, False],
                        "waiting": True,
                    }
                ],
            },
        ).rstrip("\n")
        # Phases (0, 12) at tick 0 -> waiting gets stop 0 (#A8424C), running 'x' gets peak (#55DD77).
        self.assertIn(
            "#[range=window|1]#[fg=#A8424C]▓#[fg=#55DD77]▓#[bg=red]#[fg=colour231]#[bold]1:mix ",
            custom_mixed,
        )

        # 4. Partial or malformed activity_palettes JSON falls back safely for running panes in waiting windows.
        default_dark_inactive = namespace["DEFAULT_ACTIVITY_PALETTES"]["dark"]["inactive"]
        for bad_palettes in (
            {"dark": {"active": list(TEST_ACTIVITY_PALETTES["dark"]["active"])}},
            {"dark": {"inactive": []}},
            {"dark": {"inactive": ["112233"]}},
            {"dark": {"inactive": None}},
            {"dark": {"inactive": ["NOTHEX"] * 13}},
            {"dark": None},
            "not-a-dict",
            None,
        ):
            with self.subTest(bad_palettes=bad_palettes):
                partial_out = self.run_render(
                    {
                        "width": 80,
                        "left_width": 0,
                        "right_width": 0,
                        "active": "@1",
                        "animation_tick": 0,
                        "color_scheme": "dark",
                        "activity_color_mode": "mono",
                        "activity_palettes": bad_palettes,
                        "windows": [
                            {
                                "id": "@1",
                                "index": "1",
                                "name": "p",
                                "label": " 1:p ",
                                "busy_activity_count": 2,
                                "busy_waiting": [True, False],
                                "waiting": True,
                            }
                        ],
                    },
                    0,
                )
                self.assertIn(
                    f"#[range=window|1]#[fg=#{waiting_palettes['dark']['inactive'][0]}]▓"
                    f"#[fg=#{default_dark_inactive[12]}]▓#[bg=red]",
                    partial_out,
                )

        # 5. live_active + client_theme + animation_variable depth <= 10 for mixed waiting window.
        for mode in ("brand", "mono"):
            rendered = self.run_render(
                {
                    "width": 80,
                    "left_width": 0,
                    "right_width": 0,
                    "active": "@1",
                    "animation_variable": "TMUX_WINDOW_WRAP_ANIMATION_TICK",
                    "client_theme": True,
                    "live_active": True,
                    "activity_color_mode": mode,
                    "windows": [mixed_win],
                },
                0,
            )
            self.assertLessEqual(self.maximum_tmux_format_depth(rendered), 10)
            self.assertIn("#{==:#{window_id},@1},#[range=window|1]", rendered)

    def test_load_tmux_payload_per_pane_waiting_legacy_and_truncated_rejection(self):
        namespace = runpy.run_path(str(SCRIPT))
        load_payload = namespace["load_tmux_payload"]
        snapshot_error = namespace["SnapshotError"]
        sep = namespace["WINDOW_SEPARATOR"]
        args = namespace["argparse"].Namespace(
            session_id="$0",
            socket_name=None,
            width=80,
            left_width=0,
            right_width=0,
            activity_color_mode="brand",
        )
        rows = "\n".join(
            (
                sep.join(("@1", "1", "mix1", "1", "0", "101", "111", "w100", "1", "10", "q0k")),
                sep.join(("@2", "2", "mix2", "0", "0", "101", "111", "w001", "1", "10", "q0k")),
                sep.join(("@3", "3", "none", "0", "0", "101", "111", "w000", "1", "10", "q0k")),
                sep.join(("@4", "4", "leg0", "0", "0", "101", "111", "0", "1", "10")),
                sep.join(("@5", "5", "leg1", "0", "0", "101", "111", "1", "1", "10", "c0x")),
                "client-width=90",
            )
        ) + "\n"
        fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=rows, stderr=""))
        with mock.patch.dict(load_payload.__globals__, {"run_tmux": fake_run}):
            payload = load_payload(args)
        by_id = {w["id"]: w for w in payload["windows"]}
        self.assertEqual((by_id["@1"]["waiting"], by_id["@1"]["busy_waiting"]), (True, [True, False]))
        self.assertEqual((by_id["@2"]["waiting"], by_id["@2"]["busy_waiting"]), (True, [False, True]))
        self.assertEqual((by_id["@3"]["waiting"], by_id["@3"]["busy_waiting"]), (False, [False, False]))
        self.assertEqual((by_id["@4"]["waiting"], by_id["@4"]["busy_waiting"]), (False, [False, False]))
        self.assertEqual((by_id["@5"]["waiting"], by_id["@5"]["busy_waiting"]), (True, [True, True]))

        # Truncated or malformed new-format waiting/width/cross-vector records must be rejected cleanly.
        malformed_rows = (
            sep.join(("@1", "1", "trunc1", "1", "0", "101", "111", "w10", "1", "10", "q0k")),
            sep.join(("@1", "1", "trunc2", "1", "0", "101", "111", "w", "1", "10", "q0k")),
            sep.join(("@1", "1", "badch", "1", "0", "101", "111", "w102", "1", "10", "q0k")),
            sep.join(("@1", "1", "orphan", "1", "0", "101", "111", "w010", "1", "10", "q0k")),
            sep.join(("@1", "1", "badleg", "1", "0", "101", "111", "2", "1", "10", "q0k")),
            sep.join(("@1", "1", "short", "1", "0", "101")),
            # Truncated/invalid/negative label_width -> SnapshotError (not raw ValueError).
            sep.join(("@1", "1", "emptyw", "1", "0", "101", "111", "w100", "1", "", "q0k")),
            sep.join(("@1", "1", "badw", "1", "0", "101", "111", "w100", "1", "abc", "q0k")),
            sep.join(("@1", "1", "negw", "1", "0", "101", "111", "w100", "1", "-3", "q0k")),
            # Cross-vector pane-length & alignment mismatches on w... records.
            sep.join(("@1", "1", "aglen", "1", "0", "1", "11", "w1", "1", "10", "cx")),
            sep.join(("@1", "1", "agch", "1", "0", "1", "2", "w1", "1", "10", "c")),
            sep.join(("@1", "1", "tonelen", "1", "0", "11", "11", "w10", "1", "10", "c")),
            sep.join(("@1", "1", "tonech", "1", "0", "1", "1", "w1", "1", "10", "z")),
            sep.join(("@1", "1", "toneshift", "1", "0", "10", "11", "w10", "1", "10", "0x")),
        )
        for bad_row in malformed_rows:
            with self.subTest(bad_row=bad_row):
                bad_run = mock.Mock(
                    return_value=subprocess.CompletedProcess([], 0, stdout=bad_row + "\n", stderr="")
                )
                with mock.patch.dict(load_payload.__globals__, {"run_tmux": bad_run}):
                    with self.assertRaises(snapshot_error):
                        load_payload(args)

        # In --store-rows and --store-option modes, SnapshotError skips publishing without exiting non-zero.
        main_fn = namespace["main"]
        for mode_flags in (
            ("--store-rows", "--request-id", "5", "--render-key", "k1"),
            ("--line", "0", "--store-option", "@tmux-window-wrap-row-0"),
        ):
            with self.subTest(mode_flags=mode_flags):
                store_run = mock.Mock(
                    return_value=subprocess.CompletedProcess([], 0, stdout=malformed_rows[0] + "\n", stderr="")
                )
                argv = [
                    str(SCRIPT),
                    "render",
                    *mode_flags,
                    "--session-id",
                    "$0",
                    "--width",
                    "80",
                    "--left-width",
                    "0",
                    "--right-width",
                    "0",
                ]
                with mock.patch.dict(main_fn.__globals__, {"run_tmux": store_run}):
                    with mock.patch.object(sys, "argv", argv):
                        main_fn()
                self.assertEqual(store_run.call_count, 1)

        # In standalone --line mode (no --store-*), SnapshotError exits 2 via parser.error.
        line_run = mock.Mock(
            return_value=subprocess.CompletedProcess([], 0, stdout=malformed_rows[6] + "\n", stderr="")
        )
        stderr_buf = io.StringIO()
        with mock.patch.dict(main_fn.__globals__, {"run_tmux": line_run}):
            with mock.patch.object(
                sys,
                "argv",
                [str(SCRIPT), "render", "--line", "0", "--session-id", "$0", "--width", "80", "--left-width", "0", "--right-width", "0"],
            ):
                with mock.patch("sys.stderr", stderr_buf):
                    with self.assertRaises(SystemExit) as cm:
                        main_fn()
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("malformed window width", stderr_buf.getvalue())

        # reconcile_status_heights skips a corrupted session while still updating healthy sessions,
        # and invalidate_cache still calls refresh_clients.
        invalidate = namespace["invalidate_cache"]
        updated_sessions = []
        refreshed_sockets = []
        good_row = sep.join(("@1", "1", "ok", "1", "0", "1", "1", "w0", "1", "6", "c")) + "\nclient-width=80\n"
        bad_width_row = malformed_rows[6] + "\nclient-width=80\n"

        def fake_invalidate_tmux(_socket, *tmux_args, **_kwargs):
            if tmux_args[0] == "set-environment":
                return subprocess.CompletedProcess([], 0, stdout="", stderr="")
            if tmux_args[0] == "list-sessions" and "#{session_attached}" in tmux_args[-1]:
                return subprocess.CompletedProcess(
                    [], 0, stdout=f"$1{sep}1\n$2{sep}1\n", stderr="",
                )
            if tmux_args[0] == "list-sessions":
                return subprocess.CompletedProcess([], 0, stdout="$1\n$2\n", stderr="")
            if tmux_args[0] == "display-message":
                return subprocess.CompletedProcess([], 0, stdout=f"4{sep}5\n", stderr="")
            if tmux_args[0] == "list-windows":
                sid = tmux_args[tmux_args.index("-t") + 1]
                return subprocess.CompletedProcess(
                    [], 0, stdout=bad_width_row if sid == "$1" else good_row, stderr="",
                )
            raise AssertionError(f"unexpected tmux call: {tmux_args}")

        with mock.patch.dict(
            invalidate.__globals__,
            {
                "run_tmux": fake_invalidate_tmux,
                "update_status_height": lambda _p, sid, _sock: updated_sessions.append(sid),
                "refresh_clients": lambda sock: refreshed_sockets.append(sock),
            },
        ):
            invalidate("sock-1")
        self.assertEqual(updated_sessions, ["$2"])
        self.assertEqual(refreshed_sockets, ["sock-1"])

        # ABA --render-key vs sampled snapshot verification (parser + --store-rows guard).
        parse_rk = namespace["_parse_render_key_waiting_vectors"]
        # Tricky window names containing '|', '__', '\\', UTF-8, and fake record text.
        tricky_raw = "手册_1__2|3_w0__@9_9_1_z"
        tricky_q = "手册_1__2\\|3_w0__@9_9_1_z"
        tricky_n = len(tricky_raw.encode("utf-8"))
        rk_w10 = (
            f"gen1|@1_1_{tricky_n}_{tricky_q}_0_cx_11_w10__"
            "@2_2_1_\\\\_0_0_0_w0__|$0_1_c_80_4_5__||subscript|...|brand|..."
        )
        self.assertEqual(parse_rk(rk_w10), {"@1": "w10", "@2": "w0"})
        # Legacy bare 0/1 render-key and custom/empty render-keys return None (never stall).
        rk_legacy = f"gen1|@1_1_{tricky_n}_{tricky_q}_0_cx_11_1__|$0_1_c_80_4_5__"
        self.assertIsNone(parse_rk(rk_legacy))
        self.assertIsNone(parse_rk("custom-key"))
        self.assertIsNone(parse_rk(""))
        self.assertIsNone(parse_rk(None))

        # ABA mismatch (render-key captured w10, snapshot read w01) -> skips publishing!
        snap_w01 = "\n".join(
            (
                sep.join(("@1", "1", tricky_raw, "1", "0", "11", "11", "w01", "1", "26", "cx")),
                sep.join(("@2", "2", "\\", "0", "0", "0", "0", "w0", "1", "5", "0")),
                "client-width=80",
            )
        ) + "\n"
        snap_w10 = "\n".join(
            (
                sep.join(("@1", "1", tricky_raw, "1", "0", "11", "11", "w10", "1", "26", "cx")),
                sep.join(("@2", "2", "\\", "0", "0", "0", "0", "w0", "1", "5", "0")),
                "client-width=80",
            )
        ) + "\n"
        for rk, snap, expected_calls in (
            (rk_w10, snap_w01, 1),     # ABA mismatch -> skip source-file commit
            (rk_w10, snap_w10, 2),     # exact match -> commits rows + render-key
            (rk_legacy, snap_w01, 2),  # old-conf bare 0/1 render-key -> never stalls upgrade
        ):
            with self.subTest(rk_type=expected_calls, matched=(snap == snap_w10)):
                aba_run = mock.Mock(
                    return_value=subprocess.CompletedProcess([], 0, stdout=snap, stderr="")
                )
                argv = [
                    str(SCRIPT),
                    "render",
                    "--store-rows",
                    "--request-id",
                    "7",
                    "--render-key",
                    rk,
                    "--session-id",
                    "$0",
                    "--width",
                    "80",
                    "--left-width",
                    "0",
                    "--right-width",
                    "0",
                ]
                with mock.patch.dict(main_fn.__globals__, {"run_tmux": aba_run}):
                    with mock.patch.object(sys, "argv", argv):
                        main_fn()
                self.assertEqual(aba_run.call_count, expected_calls)


class AnimationLogTests(unittest.TestCase):
    def setUp(self):
        self.log_class = runpy.run_path(str(SCRIPT))["AnimationLog"]

    def test_shared_log_rotation_keeps_complete_events_and_bounded_backups(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "animate.log"
            first = self.log_class(path, max_bytes=600, backups=3, owner="first")
            second = self.log_class(path, max_bytes=600, backups=3, owner="second")
            for index in range(40):
                (first if index % 2 else second).emit("test", sequence=index)
            files = [path, *(path.with_name(f"animate.log.{n}") for n in range(1, 4))]
            records = []
            for file in reversed(files):
                self.assertLessEqual(file.stat().st_size, 600)
                records.extend(json.loads(line) for line in file.read_text().splitlines())
            self.assertFalse(path.with_name("animate.log.4").exists())
        self.assertEqual(records[-1]["sequence"], 39)
        self.assertEqual(
            [record["sequence"] for record in records],
            list(range(records[0]["sequence"], 40)),
        )
        self.assertEqual({record["owner"] for record in records}, {"first", "second"})

    def test_log_write_failure_falls_back_to_stderr(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / "not-a-directory"
            parent.write_text("occupied")
            log = self.log_class(parent / "animate.log")
            with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                log.emit("started")
                output = stderr.getvalue()
        self.assertIn("log_write_failed", output)
        self.assertIn('"event": "started"', output)

    def test_identical_probe_errors_are_rate_limited_and_recovery_is_logged(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "animate.log"
            log = self.log_class(path)
            with mock.patch("tmux_animation_log.time.monotonic", side_effect=[0, 1, 60, 61]):
                log.probe_errors(["cannot read pane"])
                log.probe_errors(["cannot read pane"])
                log.probe_errors(["cannot read pane"])
                log.probe_errors([])
            events = [json.loads(line)["event"] for line in path.read_text().splitlines()]
        self.assertEqual(events, [
            "activity_probe_errors", "activity_probe_errors", "activity_probe_recovered"
        ])


class WindowWrapTmuxIntegrationTests(unittest.TestCase):
    TEST_AGENT_COMMAND = ("/bin/bash", "-c", "exec -a codex sleep 120")
    SLEEP_COMMAND = ("sleep", "120")

    def setUp(self):
        self.attached_clients = []
        self.animators = []
        self.config_animators = set()
        self.log_directory = tempfile.TemporaryDirectory()
        self.animation_log_path = Path(self.log_directory.name) / "animate.log"
        self.socket_name = f"window-wrap-test-{uuid.uuid4().hex}"
        self.tmux(
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "wrap",
            "-x",
            "80",
            "-y",
            "24",
            "-n",
            "a",
            *self.SLEEP_COMMAND,
        )
        self.tmux("new-window", "-d", "-t", "wrap", "-n", "手册", *self.SLEEP_COMMAND)
        self.tmux("new-window", "-d", "-t", "wrap", "-n", "c", *self.SLEEP_COMMAND)
        self.tmux("select-window", "-t", "wrap:1")
        self.session_id = self.tmux(
            "display-message", "-p", "-t", "wrap", "#{session_id}"
        ).stdout.strip()
        self.socket_path = Path(
            self.tmux(
                "display-message", "-p", "-t", "wrap", "#{socket_path}"
            ).stdout.strip()
        )
        self.wait_for_pane_command("wrap", "sleep")

    def tearDown(self):
        for animator in self.animators:
            if animator.poll() is None:
                animator.terminate()
                try:
                    animator.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    animator.kill()
                    animator.wait(timeout=2)
        if self.config_animators:
            self.tmux(
                "set-environment", "-g", "TMUX_WINDOW_WRAP_ANIMATOR_OWNER",
                "test-shutdown", check=False,
            )
            for pid in self.config_animators:
                self.wait_for_animation_event("stopped", pid)
        self.tmux("kill-server", check=False)
        for process, master_fd in self.attached_clients:
            try:
                os.close(master_fd)
            except OSError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1)
        self.socket_path.unlink(missing_ok=True)
        self.log_directory.cleanup()

    def start_animator(self, script=SCRIPT):
        process = subprocess.Popen(
            [str(script), "animate", "--socket-name", self.socket_name,
             "--log-file", str(self.animation_log_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.animators.append(process)
        return process

    def wait_for_animation_event(self, event, pid=None):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.animation_log_path.exists():
                for line in self.animation_log_path.read_text().splitlines():
                    record = json.loads(line)
                    matches_pid = (
                        record["pid"] == pid if pid is not None
                        else record["pid"] not in self.config_animators
                    )
                    if record["event"] == event and matches_pid:
                        return record
            time.sleep(0.02)
        self.fail(f"missing animator event {event} for PID {pid}")

    def test_animator_records_signal_and_restores_terminal_exit_behavior(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=signum):
                process = self.start_animator()
                self.wait_for_animation_event("theme_changed", process.pid)
                process.send_signal(signum)
                self.assertEqual(process.wait(timeout=3), 0)
                received = self.wait_for_animation_event("signal_received", process.pid)
                stopped = self.wait_for_animation_event("stopped", process.pid)
                self.assertEqual(received["signal"], signal.Signals(signum).name)
                self.assertEqual(stopped["reason"], "signal")

    def test_animator_records_clean_handoff_to_successor(self):
        first = self.start_animator()
        self.wait_for_animation_event("theme_changed", first.pid)
        second = self.start_animator()
        successor = self.wait_for_animation_event("theme_changed", second.pid)
        self.assertEqual(first.wait(timeout=3), 0)
        lost = self.wait_for_animation_event("ownership_lost", first.pid)
        stopped = self.wait_for_animation_event("stopped", first.pid)
        self.assertEqual(lost["successor"], successor["owner"])
        self.assertEqual(stopped["reason"], "superseded")
        self.assertIsNone(second.poll())

    def tmux(self, *arguments, check=True):
        return subprocess.run(
            ["tmux", "-L", self.socket_name, *arguments],
            text=True,
            capture_output=True,
            check=check,
        )

    def start_test_agents(self):
        first = self.tmux("display-message", "-p", "-t", "wrap:1", "#{pane_id}").stdout.strip()
        self.tmux("respawn-pane", "-k", "-t", first, *self.TEST_AGENT_COMMAND)
        second = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "wrap:1",
            *self.TEST_AGENT_COMMAND,
        ).stdout.strip()

        # The first presence snapshot needs both the post-exec name and argv[0].
        deadline = time.monotonic() + 3
        for pane in (first, second):
            while True:
                pid, command = self.tmux(
                    "display-message", "-p", "-t", pane, "#{pane_pid}|#{pane_current_command}",
                ).stdout.strip().split("|", 1)
                argv = subprocess.run(
                    ["ps", "-p", pid, "-o", "command="], text=True, capture_output=True,
                ).stdout.strip()
                if command == "sleep" and argv.startswith("codex "):
                    break
                if time.monotonic() >= deadline:
                    self.fail(f"test agent did not finish exec: {pane=} {pid=} {command=} {argv=}")
                time.sleep(0.01)
        return first, second

    def refresh_agent_presence(self):
        refresh = runpy.run_path(str(SCRIPT))["refresh_agent_presence"]
        refresh(self.socket_name)

    def wait_for_pane_command(self, target, expected="sleep", timeout=3.0):
        deadline = time.monotonic() + timeout
        commands = []
        while time.monotonic() < deadline:
            if target.startswith("%"):
                commands = [
                    self.tmux(
                        "display-message", "-p", "-t", target,
                        "#{pane_current_command}",
                    ).stdout.strip()
                ]
            elif ":" in target:
                commands = self.tmux(
                    "list-panes", "-t", target, "-F", "#{pane_current_command}",
                ).stdout.splitlines()
            else:
                commands = self.tmux(
                    "list-panes", "-s", "-t", target, "-F", "#{pane_current_command}",
                ).stdout.splitlines()
            if commands and all(command == expected for command in commands):
                return
            time.sleep(0.01)
        self.fail(
            f"panes in {target} did not settle to {expected!r}; got {commands!r}"
        )

    def _wait_for_sleep_panes_ready(self, target, timeout=3.0):
        deadline = time.monotonic() + timeout
        pending = []
        while time.monotonic() < deadline:
            if target.startswith("%"):
                lines = [
                    self.tmux(
                        "display-message", "-p", "-t", target,
                        "#{pane_current_command}|#{pane_start_command}",
                    ).stdout.strip()
                ]
            else:
                lines = self.tmux(
                    "list-panes", "-t", target, "-F",
                    "#{pane_current_command}|#{pane_start_command}",
                ).stdout.splitlines()
            pending = []
            for line in lines:
                current, _, start = line.partition("|")
                normalized_start = start.strip().lstrip("\"'")
                if normalized_start.startswith("sleep ") and current != "sleep":
                    pending.append((current, start))
            if not pending:
                return
            time.sleep(0.01)
        self.fail(
            f"sleep panes in {target} did not finish exec; pending={pending!r}"
        )

    def project_agent_panes(self, target):
        # Style tests consume the same cached presence projection as rendering.
        # Ensure newly split sleep panes have finished exec before snapshotting
        # #{pane_current_command}, otherwise the option can freeze a transient shell.
        self._wait_for_sleep_panes_ready(target)
        rows = self.tmux(
            "list-panes", "-t", target, "-F",
            "#{pane_id}|#{pane_pid}:#{pane_current_command}",
        ).stdout.splitlines()
        for row in rows:
            pane_id, marker = row.split("|", 1)
            self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-agent", marker)

    def render_runtime(
        self,
        line,
        width,
        animation_tick=0,
        pane_count_style=None,
        extra_arguments=(),
    ):
        arguments = [
            SCRIPT,
            "render",
            "--line",
            str(line),
            "--session-id",
            self.session_id,
            "--width",
            str(width),
            "--left-width",
            "4",
            "--right-width",
            "5",
            "--animation-tick",
            str(animation_tick),
            "--socket-name",
            self.socket_name,
        ]
        if pane_count_style is not None:
            arguments.extend(("--pane-count-style", pane_count_style))
        arguments.extend(extra_arguments)
        return subprocess.run(
            arguments,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.rstrip("\n")

    def set_pane_activity(self, pane_id, state):
        self._wait_for_sleep_panes_ready(pane_id)
        return subprocess.run(
            [
                SCRIPT,
                "activity",
                state,
                "--pane",
                pane_id,
                "--socket-name",
                self.socket_name,
            ],
            text=True,
            capture_output=True,
            check=True,
        )

    def attach_client(self, width, height=24):
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(
            slave_fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", height, width, 0, 0),
        )
        environment = os.environ.copy()
        environment["TERM"] = "xterm-256color"
        process = subprocess.Popen(
            ["tmux", "-L", self.socket_name, "attach-session", "-t", "wrap"],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            env=environment,
        )
        os.close(slave_fd)
        os.set_blocking(master_fd, False)
        self.attached_clients.append((process, master_fd))
        return process, master_fd

    def resize_client(self, process, master_fd, width, height=24):
        fcntl.ioctl(
            master_fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", height, width, 0, 0),
        )
        process.send_signal(signal.SIGWINCH)

    def drain_client_output(self, master_fd):
        while True:
            try:
                if not os.read(master_fd, 65536):
                    return
            except (BlockingIOError, OSError):
                return

    def wait_for_active_label(self, master_fd, label, timeout):
        deadline = time.monotonic() + timeout
        label_bytes = f" {label} ".encode()
        output = b""
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master_fd], [], [], 0.02)
            if not readable:
                continue
            try:
                output = (output + os.read(master_fd, 65536))[-16384:]
            except BlockingIOError:
                continue

            offset = 0
            while True:
                position = output.find(label_bytes, offset)
                if position == -1:
                    break
                style_prefix = output[max(0, position - 100) : position]
                if b"[44m" in style_prefix and b"[1m" in style_prefix:
                    return time.monotonic()
                offset = position + 1
        self.fail(f"active status style for {label!r} was not rendered in time")

    def wait_for_status_text(self, master_fd, text, timeout):
        deadline = time.monotonic() + timeout
        needle = text.encode()
        output = b""
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master_fd], [], [], 0.02)
            if not readable:
                continue
            try:
                output = (output + os.read(master_fd, 65536))[-16384:]
            except BlockingIOError:
                continue
            if needle in output:
                return time.monotonic()
        self.fail(
            f"status text {text!r} was not rendered in time; "
            f"output tail={output[-1000:]!r}"
        )

    def wait_for_status_label_arrow(self, master_fd, label, timeout):
        deadline = time.monotonic() + timeout
        label_bytes = label.encode()
        arrow = "▶".encode()
        output = b""
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master_fd], [], [], 0.02)
            if not readable:
                continue
            try:
                output = (output + os.read(master_fd, 65536))[-16384:]
            except BlockingIOError:
                continue
            offset = 0
            while True:
                position = output.find(label_bytes, offset)
                if position == -1:
                    break
                if arrow in output[position : position + 100]:
                    return time.monotonic()
                offset = position + 1
        self.fail(
            f"status label {label!r} with sync arrow was not rendered in time; "
            f"output tail={output[-1000:]!r}"
        )

    def wait_for_client_count(self, expected):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            completed = self.tmux(
                "list-clients", "-t", self.session_id, "-F", "#{client_width}"
            )
            widths = [int(value) for value in completed.stdout.splitlines()]
            if len(widths) == expected:
                return widths
            time.sleep(0.02)
        self.fail(f"expected {expected} attached clients")

    def wait_for_client_widths(self, expected):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            completed = self.tmux(
                "list-clients", "-t", self.session_id, "-F", "#{client_width}"
            )
            widths = sorted(int(value) for value in completed.stdout.splitlines())
            if widths == sorted(expected):
                return widths
            time.sleep(0.02)
        self.fail(f"client widths did not become {expected}")

    def wait_for_animation_tick_change(self, timeout=2):
        def current_tick():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ANIMATION_TICK}",
            ).stdout.strip()

        initial = current_tick()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if current_tick() != initial:
                return
            time.sleep(0.02)
        self.fail("animation tick did not advance")

    def complete_client_handshake(self, master_fd, marker, timeout=3):
        self.wait_for_status_text(master_fd, marker, timeout=timeout)
        # Answer primary DA and consume tmux's capability redraw before sampling.
        os.write(master_fd, b"\x1b[?1;2c")
        self.wait_for_status_text(master_fd, marker, timeout=timeout)

    def wait_for_client_focus(self, client_pid, focused, timeout=3.0):
        deadline = time.monotonic() + timeout
        target = str(client_pid)
        last_rows = []
        while time.monotonic() < deadline:
            rows = self.tmux(
                "list-clients", "-t", self.session_id, "-F",
                "#{client_pid}|#{client_flags}",
            ).stdout.splitlines()
            last_rows = rows
            for row in rows:
                pid, _, flags = row.partition("|")
                if pid == target:
                    is_focused = "focused" in flags.split(",")
                    if is_focused == focused:
                        return
            time.sleep(0.02)
        self.fail(
            f"client pid {client_pid} focused!={focused}; clients={last_rows!r}"
        )

    def committed_layout(self):
        generation, requested, rendered = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{TMUX_WINDOW_WRAP_GENERATION}|#{@tmux-window-wrap-render-request}|"
            "#{@tmux-window-wrap-rendered-request}",
        ).stdout.strip().split("|")
        return (generation, rendered) if requested and requested == rendered else None

    def source_window_wrap_config(
        self,
        animate=True,
        render_script=SCRIPT,
        *,
        ignore_screen_lock=True,
        power_mode="ac",
    ):
        config_text = CONFIG.read_text().replace(
            "$HOME/.local/bin/tmux-window-wrap",
            str(render_script),
        ).replace(
            "$HOME/.local/state/aipane/tmux-window-wrap-animate.log",
            str(self.animation_log_path),
        )
        if not animate:
            config_text = "\n".join(
                line for line in config_text.splitlines()
                if "tmux-window-wrap animate " not in line
            )
        # Fixture chrome that real users keep in personal ~/.tmux.conf — not in
        # the published conf fragment. Matches the integration assumptions used
        # before window-wrap was extracted from the full home config.
        env_lines = ""
        if ignore_screen_lock:
            env_lines += "set-environment -g TMUX_WINDOW_WRAP_IGNORE_SCREEN_LOCK 1\n"
        if power_mode:
            env_lines += f"set-environment -g TMUX_WINDOW_WRAP_POWER_MODE {power_mode}\n"
        preamble = (
            env_lines
            + "set -g mouse on\n"
            "set -g base-index 1\n"
            "setw -g pane-base-index 1\n"
            "set -g renumber-windows on\n"
            'set -g status-left "#[fg=blue]#[bold] #S "\n'
            'set -g status-right "'
            "#{?pane_synchronized,#[bg=yellow]#[fg=black]#[bold] SYNC #[default],}"
            '#[fg=colour7] %m-%d %H:%M "\n'
            "set -g status-left-length 30\n"
            "set -g status-right-length 200\n"
            "bind -n M-< swap-window -d -t :-1\n"
            "bind -n M-> swap-window -d -t :+1\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "tmux.conf"
            config_path.write_text(preamble + config_text)
            self.tmux("source-file", str(config_path))
        if animate:
            # Wait for this launch before teardown can revoke its ownership.
            # Otherwise a delayed job could recreate the deleted log directory.
            started = self.wait_for_animation_event("ownership_acquired")
            self.config_animators.add(started["pid"])

    def wait_for_status(self, expected, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.tmux(
                "display-message", "-p", "-t", self.session_id, "#{status}"
            ).stdout.strip()
            if status == expected:
                return time.monotonic()
            time.sleep(0.02)
        self.fail(f"status did not become {expected}")

    def test_runtime_snapshot_batches_window_and_client_queries(self):
        namespace = runpy.run_path(str(SCRIPT))
        load_payload = namespace["load_tmux_payload"]
        arguments = namespace["argparse"].Namespace(
            session_id=self.session_id, socket_name=self.socket_name,
            width=144, left_width=4, right_width=0,
        )
        # A label resembling the width record must remain a window name.
        self.tmux("rename-window", "-t", "wrap:2", "client-width=1")
        for widths, expected in (((), 144), ((80, 37), 37)):
            with self.subTest(widths=widths):
                for width in widths:
                    self.attach_client(width)
                if widths:
                    self.wait_for_client_count(len(widths))
                runner = mock.Mock(wraps=namespace["run_tmux"])
                with mock.patch.dict(load_payload.__globals__, {"run_tmux": runner}):
                    payload = load_payload(arguments)
                self.assertEqual(payload["width"], expected)
                self.assertEqual(len(payload["windows"]), 3)
                self.assertEqual(payload["windows"][-1]["name"], "client-width=1")
                self.assertEqual(
                    runner.call_count, 1,
                    "a render snapshot spawned multiple tmux processes",
                )

    def test_runtime_switches_between_one_two_and_three_status_lines(self):
        three_line_first = self.render_runtime(line=0, width=12)
        three_line_second = self.render_runtime(line=1, width=12)
        three_line_third = self.render_runtime(line=2, width=12)

        self.assertNotIn("0:a", three_line_first)
        self.assertTrue(three_line_second.startswith("    "))
        self.assertIn("0:a", three_line_second)
        self.assertTrue(three_line_third.startswith("    "))
        self.assertIn("1:手册", three_line_third)
        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "3",
        )

        first_line = self.render_runtime(line=0, width=20)
        second_line = self.render_runtime(line=1, width=20)

        self.assertIn("0:a", first_line)
        self.assertNotIn("1:手册", first_line)
        self.assertTrue(second_line.startswith("    "))
        self.assertIn("1:手册", second_line)
        self.assertIn("2:c", second_line)
        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "2",
        )

        wide_line = self.render_runtime(line=0, width=80)
        self.assertIn("0:a", wide_line)
        self.assertIn("1:手册", wide_line)
        self.assertIn("2:c", wide_line)
        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "on",
        )

    def test_runtime_wraps_vs16_emoji_before_final_label_is_clipped(self):
        self.tmux("rename-window", "-t", "wrap:0", "⬅️➡️")
        self.tmux("rename-window", "-t", "wrap:1", "F6")

        first_line = self.render_runtime(line=0, width=21)
        second_line = self.render_runtime(line=1, width=21)

        self.assertIn("0:⬅️➡️", first_line)
        self.assertNotIn("1:F6", first_line)
        self.assertIn("1:F6", second_line)

    def test_runtime_respects_disabled_vs16_widening(self):
        self.tmux(
            "set-option",
            "-s",
            "variation-selector-always-wide",
            "off",
        )
        self.tmux("rename-window", "-t", "wrap:0", "⬅️➡️")
        self.tmux("rename-window", "-t", "wrap:1", "F6")

        first_line = self.render_runtime(line=0, width=21)

        self.assertIn("0:⬅️➡️", first_line)
        self.assertIn("1:F6", first_line)

    def test_runtime_agent_count_excludes_other_panes_and_survives_zoom(self):
        first_pane, second_pane = self.start_test_agents()
        self.tmux("split-window", "-d", "-t", "wrap:1", *self.SLEEP_COMMAND)
        self.wait_for_pane_command("wrap:1")
        self.refresh_agent_presence()

        rendered = self.render_runtime(line=0, width=80)
        self.assertIn("1₂:手册", rendered)

        self.tmux("resize-pane", "-Z", "-t", first_pane)
        rendered = self.render_runtime(line=0, width=80)
        self.assertIn("1₂:手册", rendered)

        self.tmux("kill-pane", "-t", second_pane)
        self.refresh_agent_presence()
        rendered = self.render_runtime(line=0, width=80)
        self.assertIn("1:手册", rendered)
        self.assertNotIn("1₁:手册", rendered)

        self.tmux("respawn-pane", "-k", "-t", first_pane, *self.SLEEP_COMMAND)
        self.wait_for_pane_command(first_pane)
        self.refresh_agent_presence()
        rendered = self.render_runtime(line=0, width=80)
        self.assertIn("1:手册", rendered)
        self.assertNotIn("1₁:手册", rendered)

    def test_runtime_supports_plain_and_off_pane_count_styles(self):
        self.start_test_agents()
        self.refresh_agent_presence()

        plain = self.render_runtime(
            line=0,
            width=80,
            pane_count_style="plain",
        )
        off = self.render_runtime(
            line=0,
            width=80,
            pane_count_style="off",
        )

        self.assertIn("1[2]:手册", plain)
        self.assertIn("1:手册", off)
        self.assertNotIn("1₂:手册", off)

    def test_runtime_does_not_count_exited_agent_in_retained_pane(self):
        self.tmux("set-option", "-w", "-t", "wrap:1", "remain-on-exit", "on")
        self.start_test_agents()
        self.refresh_agent_presence()
        self.assertIn("1₂:手册", self.render_runtime(line=0, width=80))
        pid = int(self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_pid}",
        ).stdout.strip())
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.tmux("display-message", "-p", "-t", "wrap:1", "#{pane_dead}").stdout.strip() == "1":
                break
            time.sleep(0.01)
        self.assertEqual(self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_dead}",
        ).stdout.strip(), "1")
        # A retained pane must stop counting even before the next probe.
        rendered = self.render_runtime(line=0, width=80)
        self.assertIn("1:手册", rendered)
        self.assertNotIn("1₂:手册", rendered)

    def test_runtime_counts_each_busy_marker_in_the_same_window(self):
        first_pane = self.tmux(
            "display-message",
            "-p",
            "-t",
            "wrap:1",
            "#{pane_id}",
        ).stdout.strip()
        second_pane = self.tmux(
            "split-window",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            "wrap:1",
            *self.SLEEP_COMMAND,
        ).stdout.strip()
        self.set_pane_activity(first_pane, "busy")
        self.set_pane_activity(second_pane, "busy")
        self.project_agent_panes("wrap:1")

        rendered = self.render_runtime(line=0, width=80, animation_tick=0)
        self.assertEqual(rendered.count("▓"), 2)

        self.set_pane_activity(first_pane, "idle")
        rendered = self.render_runtime(line=0, width=80, animation_tick=1)
        self.assertEqual(rendered.count("▓"), 1)

        self.set_pane_activity(second_pane, "idle")
        rendered = self.render_runtime(line=0, width=80, animation_tick=2)
        self.assertIn("1₂:手册", rendered)
        self.assertNotIn("▓", rendered)

        self.set_pane_activity(second_pane, "busy")
        rendered = self.render_runtime(line=0, width=80, animation_tick=3)
        self.assertEqual(rendered.count("▓"), 1)

    def test_runtime_counts_externally_marked_pane_and_ignores_stale_marker(self):
        pane_id = self.tmux(
            "display-message",
            "-p",
            "-t",
            "wrap:1",
            "#{pane_id}",
        ).stdout.strip()
        self.tmux("select-pane", "-t", pane_id, "-T", "Kimi session")

        self.set_pane_activity(pane_id, "busy")

        marker = self.tmux(
            "show-options",
            "-p",
            "-q",
            "-v",
            "-t",
            pane_id,
            "@tmux-window-wrap-activity",
        ).stdout.strip()
        self.assertEqual(marker, "sleep")
        marker_updated_at = self.tmux(
            "show-options",
            "-p",
            "-q",
            "-v",
            "-t",
            pane_id,
            "@tmux-window-wrap-activity-updated-at",
        ).stdout.strip()
        self.assertTrue(marker_updated_at.isdecimal())
        rendered = self.render_runtime(line=0, width=80, animation_tick=0)
        self.assertEqual(rendered.count("▓"), 1)

        self.tmux(
            "set-option",
            "-p",
            "-t",
            pane_id,
            "@tmux-window-wrap-activity",
            "stale-command",
        )
        rendered = self.render_runtime(line=0, width=80, animation_tick=1)
        self.assertNotIn("▓", rendered)

        self.set_pane_activity(pane_id, "idle")
        marker = self.tmux(
            "show-options",
            "-p",
            "-q",
            "-v",
            "-t",
            pane_id,
            "@tmux-window-wrap-activity",
        ).stdout.strip()
        self.assertEqual(marker, "")
        reporter = self.tmux(
            "show-options",
            "-p",
            "-q",
            "-v",
            "-t",
            pane_id,
            "@tmux-window-wrap-activity-reporter",
        ).stdout.strip()
        self.assertEqual(reporter, "sleep")
        marker_updated_at = self.tmux(
            "show-options",
            "-p",
            "-q",
            "-v",
            "-t",
            pane_id,
            "@tmux-window-wrap-activity-updated-at",
        ).stdout.strip()
        self.assertEqual(marker_updated_at, "")

    def test_deferred_activity_matches_every_direct_frame_and_scheme(self):
        animation_option = "@tmux-window-wrap-test-animation-tick"
        color_scheme_option = "@tmux-window-wrap-test-color-scheme"
        deferred_option = "@tmux-window-wrap-test-deferred-frame"
        explicit_deferred_option = (
            "@tmux-window-wrap-test-explicit-deferred-frame"
        )
        client_deferred_option = "@tmux-window-wrap-test-client-deferred-frame"
        direct_option = "@tmux-window-wrap-test-direct-frame"
        payload = {
            "width": 80,
            "left_width": 4,
            "right_width": 5,
            "active": "@2",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "inactive",
                    "label": " 1:inactive ",
                    "busy_activity_count": 1,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "active",
                    "label": " 2:active ",
                    "busy_activity_count": 2,
                },
            ],
        }

        def render_payload(render_payload):
            return subprocess.run(
                [SCRIPT, "render", "--line", "0"],
                input=json.dumps(render_payload),
                text=True,
                capture_output=True,
                check=True,
            ).stdout.rstrip("\n")

        def expose_activity_colours(rendered):
            for scheme, roles in TEST_ACTIVITY_PALETTES.items():
                for role, colours in roles.items():
                    for level, colour in enumerate(colours):
                        token = f"<{scheme[0]}{role[0]}{level:02d}>"
                        rendered = rendered.replace(
                            f"#[fg=#{colour}]▓",
                            token,
                        )
            return rendered

        def expand_option(option_name):
            return self.tmux(
                "display-message",
                "-p",
                "-t",
                self.session_id,
                f"#{{E:{option_name}}}",
            ).stdout.rstrip("\n")

        deferred_payload = {
            **payload,
            "animation_option": animation_option,
            "color_scheme_option": color_scheme_option,
        }
        deferred = expose_activity_colours(render_payload(deferred_payload))
        self.tmux("set-option", "-g", deferred_option, deferred)
        client_deferred = expose_activity_colours(render_payload({
            **deferred_payload, "client_theme": True,
        }))
        self.tmux("set-option", "-g", client_deferred_option, client_deferred)

        for color_scheme in ("light", "dark"):
            explicit_deferred_payload = {
                **payload,
                "animation_option": animation_option,
                "color_scheme": color_scheme,
            }
            explicit_deferred = expose_activity_colours(
                render_payload(explicit_deferred_payload)
            )
            self.tmux(
                "set-option",
                "-g",
                explicit_deferred_option,
                explicit_deferred,
            )
            self.tmux(
                "set-option",
                "-g",
                color_scheme_option,
                color_scheme,
            )
            self.tmux(
                "set-option", "-g", "@tmux-window-wrap-color-scheme",
                color_scheme,
            )
            for animation_tick in range(24):
                with self.subTest(
                    color_scheme=color_scheme,
                    animation_tick=animation_tick,
                ):
                    self.tmux(
                        "set-option",
                        "-g",
                        animation_option,
                        str(animation_tick),
                    )
                    direct_payload = {
                        **payload,
                        "animation_tick": animation_tick,
                        "color_scheme": color_scheme,
                    }
                    direct = expose_activity_colours(
                        render_payload(direct_payload)
                    )
                    self.tmux("set-option", "-g", direct_option, direct)

                    self.assertEqual(
                        expand_option(deferred_option),
                        expand_option(direct_option),
                    )
                    self.assertEqual(
                        expand_option(explicit_deferred_option),
                        expand_option(direct_option),
                    )
                    self.assertEqual(
                        expand_option(client_deferred_option),
                        expand_option(direct_option),
                    )

    def test_animator_waits_for_first_session_after_config_load(self):
        self.tmux("set-option", "-g", "exit-empty", "off")
        self.tmux("kill-session", "-t", "wrap")
        self.source_window_wrap_config()
        time.sleep(0.5)

        self.tmux(
            "new-session",
            "-d",
            "-s",
            "wrap",
            "-x",
            "80",
            "-y",
            "24",
            "-n",
            "delayed",
            *self.SLEEP_COMMAND,
        )
        self.session_id = self.tmux(
            "display-message",
            "-p",
            "-t",
            "wrap",
            "#{session_id}",
        ).stdout.strip()
        pane_id = self.tmux(
            "display-message",
            "-p",
            "-t",
            "wrap:1",
            "#{pane_id}",
        ).stdout.strip()
        self.set_pane_activity(pane_id, "busy")

        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "▓", timeout=1)
        self.wait_for_animation_tick_change()

        seen_ticks = set()
        deadline = time.monotonic() + (3.0 if os.environ.get("CI") else 1.5)
        while time.monotonic() < deadline and len(seen_ticks) < 8:
            tick = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ANIMATION_TICK}",
            ).stdout.strip()
            seen_ticks.add(tick)
            time.sleep(0.01)

        self.assertGreaterEqual(
            len(seen_ticks),
            8,
            f"animator exited before the first session; saw {seen_ticks!r}",
        )

    def test_animation_probe_survives_session_created_during_empty_read(self):
        self.tmux("set-option", "-g", "exit-empty", "off")
        self.tmux("kill-session", "-t", "wrap")
        self.tmux("set-environment", "-g", "TMUX_WINDOW_WRAP_ANIMATOR_OWNER", "owner")
        namespace = runpy.run_path(str(SCRIPT))
        probe = namespace["animation_probe"]
        run_tmux = namespace["run_tmux"]
        created = False

        def create_session_after_empty_read(socket, *arguments, **kwargs):
            nonlocal created
            try:
                return run_tmux(socket, *arguments, **kwargs)
            except subprocess.CalledProcessError:
                if arguments[0] == "list-panes" and not created:
                    # list-panes saw no session, but the next list-sessions
                    # sees the newly created one. The earlier error is stale.
                    self.tmux("new-session", "-d", "-s", "wrap", *self.SLEEP_COMMAND)
                    created = True
                raise

        with mock.patch.dict(probe.__globals__, {"run_tmux": create_session_after_empty_read}):
            self.assertEqual(probe(self.socket_name), ("owner", False))
        self.assertTrue(created)

    def test_attached_status_advances_activity_at_default_fps(self):
        first_pane = self.tmux(
            "display-message",
            "-p",
            "-t",
            "wrap:1",
            "#{pane_id}",
        ).stdout.strip()
        second_pane = self.tmux(
            "split-window",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            "wrap:1",
            *self.SLEEP_COMMAND,
        ).stdout.strip()
        self.tmux("select-pane", "-t", first_pane, "-T", "presentation only")
        self.set_pane_activity(second_pane, "busy")
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "▓", timeout=1)
        self.wait_for_animation_tick_change()

        seen_ticks = set()
        deadline = time.monotonic() + (3.0 if os.environ.get("CI") else 1.5)
        while time.monotonic() < deadline and len(seen_ticks) < 8:
            tick = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ANIMATION_TICK}",
            ).stdout.strip()
            seen_ticks.add(tick)
            time.sleep(0.01)

        self.assertGreaterEqual(
            len(seen_ticks),
            8,
            f"expected at least eight animation ticks, saw {seen_ticks!r}",
        )

    def test_animation_pauses_without_focus_and_resumes(self):
        pane = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.set_pane_activity(pane, "busy")
        self.tmux("set-option", "-g", "focus-events", "on")
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "▓", timeout=2)
        self.wait_for_animation_tick_change()

        def tick():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ANIMATION_TICK}",
            ).stdout.strip()

        os.write(master_fd, b"\x1b[O")
        # Allow the once-per-second probe to observe the real terminal event.
        deadline = time.monotonic() + 1.3
        while time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            time.sleep(0.02)
        paused_tick = tick()
        self.drain_client_output(master_fd)
        time.sleep(0.4)
        self.assertEqual(tick(), paused_tick, "unfocused client kept animating")
        marker = self.tmux(
            "show-options", "-p", "-v", "-t", pane,
            "@tmux-window-wrap-activity",
        ).stdout.strip()
        self.assertTrue(marker, "pausing animation must not clear busy state")

        os.write(master_fd, b"\x1b[I")
        self.wait_for_status_text(master_fd, "▓", timeout=2)
        deadline = time.monotonic() + 1.5
        while tick() == paused_tick and time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            time.sleep(0.02)
        self.assertNotEqual(tick(), paused_tick, "focus-in did not resume animation")

    def test_animation_only_redraws_focused_clients(self):
        marker = "STATIC_FOCUS_CONTENT_9f3a11"
        pane = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.tmux(
            "respawn-pane", "-k", "-t", pane,
            "python3", "-c",
            f"import time; print({marker!r}, flush=True); time.sleep(120)",
        )
        self.set_pane_activity(pane, "busy")
        self.tmux("set-option", "-g", "focus-events", "on")
        self.tmux("set-option", "-g", "status-interval", "0")
        self.source_window_wrap_config()
        attached = [self.attach_client(width=80) for _ in range(2)]
        procs = [proc for proc, _ in attached]
        clients = [fd for _, fd in attached]
        self.wait_for_client_count(2)
        for fd in clients:
            self.complete_client_handshake(fd, marker, timeout=3)
            self.wait_for_status_text(fd, "▓", timeout=3)
        self.wait_for_animation_tick_change()
        os.write(clients[0], b"\x1b[O")
        self.wait_for_client_focus(procs[0].pid, focused=False, timeout=3.0)
        self.wait_for_client_focus(procs[1].pid, focused=True, timeout=3.0)
        # Flush any pre-focus-out frames still queued in tmux's client write
        # buffer until clients[0] stays quiet while clients[1] keeps animating.
        settle_deadline = time.monotonic() + (3.0 if os.environ.get("CI") else 2.0)
        quiet_since = time.monotonic()
        while time.monotonic() < settle_deadline:
            self.drain_client_output(clients[1])
            readable, _, _ = select.select([clients[0]], [], [], 0.02)
            if readable and os.read(clients[0], 65536):
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= 0.2:
                break
        # Measure a complete interval under one stable layout, starting at a
        # fresh focused animation frame on clients[1].
        for _ in range(3):
            layout = self.committed_layout()
            self.drain_client_output(clients[1])
            self.wait_for_status_text(clients[1], "▓", timeout=3)
            self.drain_client_output(clients[0])
            output = {fd: bytearray() for fd in clients}
            deadline = time.monotonic() + (2.0 if os.environ.get("CI") else 1.2)
            while time.monotonic() < deadline:
                readable, _, _ = select.select(clients, [], [], 0.02)
                for fd in readable:
                    output[fd].extend(os.read(fd, 65536))
            if layout is not None and self.committed_layout() == layout:
                break
        else:
            self.fail("no stable layout during animation sampling")
        self.assertEqual(output[clients[0]].count("▓".encode()), 0)
        self.assertGreaterEqual(output[clients[1]].count("▓".encode()), 5)

        # Real activity reports still refresh every client, including one in
        # the background; only the decorative animation skips it.
        for fd in clients:
            self.drain_client_output(fd)
        self.set_pane_activity(pane, "idle")
        self.wait_for_status_text(clients[0], "手册", timeout=2)

    def test_animation_redraws_status_without_repainting_panes_on_all_clients(self):
        marker = "STATIC_PANE_CONTENT_6c2b40"
        pane = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.tmux(
            "respawn-pane", "-k", "-t", pane,
            "python3", "-c",
            f"import time; print({marker!r}, flush=True); time.sleep(120)",
        )
        self.set_pane_activity(pane, "busy")
        self.source_window_wrap_config()
        clients = [self.attach_client(width=80)[1] for _ in range(2)]
        self.wait_for_client_count(2)
        for fd in clients:
            self.complete_client_handshake(fd, marker, timeout=3)
        self.wait_for_animation_tick_change()

        # Attaching a client can schedule a full layout redraw after animation starts.
        # Measure a complete interval under one layout, starting at a fresh status frame.
        for _ in range(3):
            layout = self.committed_layout()
            for fd in clients:
                self.drain_client_output(fd)
                self.wait_for_status_text(fd, "▓", timeout=2)
            output = {fd: bytearray() for fd in clients}
            deadline = time.monotonic() + (2.0 if os.environ.get("CI") else 1.2)
            while time.monotonic() < deadline:
                readable, _, _ = select.select(clients, [], [], 0.02)
                for fd in readable:
                    output[fd].extend(os.read(fd, 65536))
            if layout is not None and self.committed_layout() == layout:
                break
        else:
            self.fail("no stable layout during animation sampling")
        for fd in clients:
            with self.subTest(client=fd):
                self.assertGreaterEqual(output[fd].count("▓".encode()), 5)
                self.assertEqual(
                    output[fd].count(marker.encode()), 0,
                    "animation updates repainted the static pane body",
                )

    def test_config_upgrade_preserves_existing_render_request_order(self):
        # A running installation can launch the updated script before its old
        # status-format is reloaded. Its existing request IDs must stay ordered.
        self.tmux(
            "set-option", "-t", self.session_id,
            "@tmux-window-wrap-render-request", "100000",
        )
        subprocess.run(
            [str(SCRIPT), "render", "--store-rows", "--request-id", "100000",
             "--session-id", self.session_id, "--socket-name", self.socket_name,
             "--width", "80", "--left-width", "0", "--right-width", "0",
             "--animation-option", "@tmux-window-wrap-animation-tick"],
            text=True, capture_output=True, check=True,
        )
        self.tmux("rename-window", "-t", "wrap:1", "upgraded-layout")
        self.source_window_wrap_config(animate=False)
        _, master_fd = self.attach_client(width=80)
        self.wait_for_status_text(master_fd, "upgraded-layout", timeout=2)

    def test_store_rows_stages_payloads_and_rejects_stale_request_without_leftover_env(self):
        key_a = "gen-a|literal #{window_name} 'quoted'"
        subprocess.run(
            [str(SCRIPT), "render", "--store-rows", "--request-id", "20",
             "--render-key", key_a, "--session-id", self.session_id,
             "--socket-name", self.socket_name, "--width", "80",
             "--left-width", "0", "--right-width", "0",
             "--animation-variable", "TMUX_WINDOW_WRAP_ANIMATION_TICK"],
            text=True, capture_output=True, check=True,
        )
        row0 = self.tmux(
            "show-options", "-t", self.session_id, "-qv", "@tmux-window-wrap-row-0",
        ).stdout.rstrip("\n")
        stored_key = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{TMUX_WINDOW_WRAP_RENDER_KEY}",
        ).stdout.rstrip("\n")
        self.assertTrue(row0)
        self.assertEqual(stored_key, key_a)

        # Stale request ID must not overwrite rows or render key.
        subprocess.run(
            [str(SCRIPT), "render", "--store-rows", "--request-id", "19",
             "--render-key", "stale-key", "--session-id", self.session_id,
             "--socket-name", self.socket_name, "--width", "80",
             "--left-width", "0", "--right-width", "0",
             "--animation-variable", "TMUX_WINDOW_WRAP_ANIMATION_TICK"],
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(
            self.tmux(
                "show-options", "-t", self.session_id, "-qv", "@tmux-window-wrap-row-0",
            ).stdout.rstrip("\n"),
            row0,
        )
        self.assertEqual(
            self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_RENDER_KEY}",
            ).stdout.rstrip("\n"),
            key_a,
        )
        env_dump = self.tmux(
            "show-environment", "-t", self.session_id,
        ).stdout
        self.assertNotIn("TMUX_WINDOW_WRAP_STAGE_", env_dump)

    def test_format_timeout_keeps_previous_rows_without_opening_error_view(self):
        # Capture the actual run-shell argument after the status launcher has
        # expanded its formats and the outer shell has removed its quoting.
        # Replaying that argument also tests both shell-quoting layers.
        captured_path = Path(self.log_directory.name) / "render-command.json"
        launcher = Path(self.log_directory.name) / "capture-launcher"
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(captured_path)!r}).write_text(json.dumps(sys.argv[-1]))\n"
            "os.execvp('tmux', ['tmux', *sys.argv[1:]])\n"
        )
        launcher.chmod(0o755)
        self.source_window_wrap_config(animate=False)
        render_job = self.tmux(
            "show-options", "-gqv", "@tmux-window-wrap-render-job",
        ).stdout.strip()
        self.tmux(
            "set-option", "-g", "@tmux-window-wrap-render-job",
            render_job.replace("exec tmux ", f"exec {launcher} ", 1),
        )
        _, master_fd = self.attach_client(width=100)
        self.wait_for_active_label(master_fd, "1:手册", timeout=3)
        command = json.loads(captured_path.read_text())
        # Stop scheduling automatic redraws. Already launched jobs can still finish.
        self.tmux("set-option", "-t", self.session_id, "status", "off")
        pane = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()

        def state():
            return self.tmux(
                "display-message", "-p", "-t", pane,
                "#{pane_in_mode}|#{@tmux-window-wrap-rendered-request}|"
                "#{TMUX_WINDOW_WRAP_RENDER_KEY}|#{@tmux-window-wrap-row-0}|"
                "#{@tmux-window-wrap-row-1}|#{@tmux-window-wrap-row-2}",
            ).stdout

        # This always expands to empty text, but exceeds tmux 3.7b's 100 ms
        # budget even without verbose logging. It changes no renderer input.
        burn = "#{@unused}" * 1000000
        subprocess.run(
            ["tmux", "-L", self.socket_name, "source-file", "-"],
            input="set -g @test-format-work '" + burn + "'\n",
            text=True, capture_output=True, check=True,
        )
        work = "#{E:@test-format-work}"
        timed_out = [
            command.replace("--request-id ", work + "--request-id ", 1),
            command.replace("--pane-count-style ", work + "--pane-count-style ", 1),
            # A timeout inside the last value can return an empty/partial value
            # while the caller still appends a literal suffix. Execution must
            # itself require a final successful format expansion.
            command.replace("#{@tmux-window-wrap-activity-dark-active}", work, 1),
            command.replace("#{E:@tmux-window-wrap-tone-anchors}", work, 1),
        ]
        # Commit a complete frame above the request IDs from client startup.
        # A late background render can no longer change the baseline while
        # we measure whether each incomplete command leaves it untouched.
        self.tmux("set-option", "-t", self.session_id, "@tmux-window-wrap-render-request", "999")
        self.tmux("run-shell", "-t", pane, command)
        self.assertEqual(state().split("|", 2)[:2], ["0", "999"])

        for request, partial in enumerate(timed_out, start=1000):
            with self.subTest(request=request):
                self.tmux(
                    "set-option", "-t", self.session_id,
                    "@tmux-window-wrap-render-request", str(request),
                )
                before = state()
                completed = self.tmux(
                    "run-shell", "-t", pane, partial, check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(
                    state(), before,
                    "incomplete render changed rows or opened an error view",
                )

        # The next complete request still renders normally and advances the
        # committed number; a skipped request did not poison the render cache.
        self.tmux("run-shell", "-t", pane, command)
        committed = self.tmux(
            "display-message", "-p", "-t", pane,
            "#{pane_in_mode}|#{@tmux-window-wrap-rendered-request}",
        ).stdout.strip()
        self.assertEqual(committed, "0|1003")

    def wait_for_badge_colour(self, master_fd, colour, timeout=None):
        if timeout is None:
            timeout = 2.0 if os.environ.get("CI") else 0.5
        deadline = time.monotonic() + timeout
        output = b""
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master_fd], [], [], 0.01)
            if not readable:
                continue
            output = (output + os.read(master_fd, 65536))[-32768:]
            # Require the final SGR to colour the count itself, not a nearby cell.
            for match in re.finditer(
                rb"((?:\x1b\[[0-9;]*m)+)" + "₂".encode(), output,
            ):
                colours = re.findall(
                    rb"38;2;(\d+);(\d+);(\d+)", match.group(1),
                )
                if colours and tuple(map(int, colours[-1])) == colour:
                    return
        self.fail(f"badge RGB {colour} was not rendered; tail={output[-1000:]!r}")

    def configure_theme_badge(self):
        self.tmux("split-window", "-d", "-t", "wrap:0", *self.SLEEP_COMMAND)
        self.project_agent_panes("wrap:0")
        self.tmux("set-option", "-as", "terminal-features", ",xterm*:RGB")
        self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")
        self.tmux(
            "set-option", "-g", "@tmux-window-wrap-pane-count-light-style",
            "fg=#f00000,bold,noitalics,nounderscore",
        )
        self.tmux(
            "set-option", "-g", "@tmux-window-wrap-pane-count-dark-style",
            "fg=#4cd8f0,nobold,noitalics,nounderscore",
        )
        self.source_window_wrap_config(animate=False)

    def report_client_theme(self, master_fd, report, colour):
        self.drain_client_output(master_fd)
        # The same native theme report Ghostty sends to tmux (DSR 997).
        os.write(master_fd, f"\x1b[?997;{report}n".encode())
        self.wait_for_badge_colour(master_fd, colour)

    def test_client_theme_updates_badge_without_animator(self):
        self.configure_theme_badge()
        _, master_fd = self.attach_client(width=100)
        self.wait_for_client_count(1)
        self.wait_for_badge_colour(master_fd, (76, 216, 240), timeout=3)

        for report, colour in (
            (2, (240, 0, 0)), (1, (76, 216, 240)), (2, (240, 0, 0)),
        ):
            self.report_client_theme(master_fd, report, colour)
        self.assertEqual(
            self.tmux("list-clients", "-F", "#{client_theme}").stdout.strip(),
            "light",
        )
        # This intentionally stays stale: native reporting must work even then.
        self.assertEqual(
            self.tmux("show-options", "-gqv", "@tmux-window-wrap-color-scheme")
            .stdout.strip(),
            "dark",
        )

    def test_client_themes_are_independent_in_shared_cached_rows(self):
        self.configure_theme_badge()
        first_process, first_fd = self.attach_client(width=100)
        self.wait_for_client_count(1)
        self.wait_for_badge_colour(first_fd, (76, 216, 240), timeout=3)
        _, second_fd = self.attach_client(width=100)
        self.wait_for_client_count(2)
        self.wait_for_badge_colour(second_fd, (76, 216, 240), timeout=3)
        self.report_client_theme(first_fd, 1, (76, 216, 240))
        self.report_client_theme(second_fd, 2, (240, 0, 0))

        # A redraw on the dark client must not pick up the other client's theme.
        self.drain_client_output(first_fd)
        first_client = next(
            line.split("|", 1)[1]
            for line in self.tmux(
                "list-clients", "-F", "#{client_pid}|#{client_name}",
            ).stdout.splitlines()
            if line.split("|", 1)[0] == str(first_process.pid)
        )
        self.tmux("refresh-client", "-S", "-t", first_client)
        self.wait_for_badge_colour(first_fd, (76, 216, 240))
        self.report_client_theme(second_fd, 1, (76, 216, 240))
        self.report_client_theme(first_fd, 2, (240, 0, 0))

    def test_client_theme_updates_continuation_rows_and_active_count_style(self):
        self.configure_theme_badge()
        self.tmux("set-option", "-g", "status-left", "")
        self.tmux("set-option", "-g", "status-right", "")
        for index in range(3):
            self.tmux("rename-window", "-t", f"wrap:{index}", f"window{index}")
            if index:
                self.tmux("split-window", "-d", "-t", f"wrap:{index}", *self.SLEEP_COMMAND)
                self.project_agent_panes(f"wrap:{index}")
        _, master_fd = self.attach_client(width=15)
        self.wait_for_client_count(1)
        self.wait_for_status("3")
        self.wait_for_badge_colour(master_fd, (76, 216, 240), timeout=3)
        for line in range(3):
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                row = self.tmux(
                    "show-options", "-t", self.session_id, "-qv",
                    f"@tmux-window-wrap-row-{line}",
                ).stdout
                if "₂" in row:
                    break
                time.sleep(0.02)
            self.assertIn("₂", row)
        for report, colour, style in (
            (2, (240, 0, 0), "fg=#f00000,bold,noitalics,nounderscore"),
            (1, (76, 216, 240), "fg=#4cd8f0,nobold,noitalics,nounderscore"),
        ):
            self.report_client_theme(master_fd, report, colour)
            for line in range(3):
                expanded = self.tmux(
                    "display-message", "-p", "-t", self.session_id,
                    f"#{{E:@tmux-window-wrap-row-{line}}}",
                ).stdout
                self.assertIn(f"#[{style}]₂#[default]#[pop-default]", expanded)

        self.drain_client_output(master_fd)
        self.tmux(
            "set-option", "-g", "@tmux-window-wrap-pane-count-active-style",
            "fg=#fff5e8,bold,noitalics,nounderscore",
        )
        self.wait_for_badge_colour(master_fd, (255, 245, 232))
        self.report_client_theme(master_fd, 2, (240, 0, 0))
        active_row = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-row-1}",
        ).stdout
        self.assertIn("#[fg=#fff5e8,bold,noitalics,nounderscore]₂", active_row)

    def test_attached_status_falls_back_when_client_theme_is_unknown(self):
        pane_id = self.tmux(
            "display-message",
            "-p",
            "-t",
            "wrap:1",
            "#{pane_id}",
        ).stdout.strip()
        self.set_pane_activity(pane_id, "busy")
        self.tmux("split-window", "-d", "-t", "wrap:1", *self.SLEEP_COMMAND)
        self.project_agent_panes("wrap:1")
        count_styles = {
            "light": "fg=#1188bb nobold noitalics nounderscore",
            "dark": "fg=#55ddff,nobold,noitalics,nounderscore",
        }
        for scheme, style in count_styles.items():
            self.tmux(
                "set-option", "-g",
                f"@tmux-window-wrap-pane-count-{scheme}-style", style,
            )
        self.source_window_wrap_config(animate=False)
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "▓", timeout=1)

        # Under default brand mode, an unbranded ('n') active busy pane sits on
        # the default statusline background and uses the theme's inactive ramp.
        palette_markers = {
            "light": "D4D4D4",
            "dark": "50545C",
        }

        def cached_rows():
            return "".join(
                self.tmux(
                    "display-message", "-p", "-t", self.session_id,
                    f"#{{E:@tmux-window-wrap-row-{line}}}",
                ).stdout
                for line in range(3)
            )

        def wait_for_single_scheme(expected_scheme, timeout):
            deadline = time.monotonic() + timeout
            unexpected_scheme = (
                "dark" if expected_scheme == "light" else "light"
            )
            count_marker = (
                f"#[{count_styles[expected_scheme]}]₂"
                "#[default]#[pop-default]"
            )
            while time.monotonic() < deadline:
                rows = cached_rows()
                if (
                    palette_markers[expected_scheme] in rows
                    and palette_markers[unexpected_scheme] not in rows
                    and count_marker in rows
                    and count_styles[unexpected_scheme] not in rows
                ):
                    return
                time.sleep(0.02)
            self.fail(
                f"status cache did not switch to {expected_scheme} palette"
            )

        initial_scheme = self.tmux(
            "show-options",
            "-g",
            "-v",
            "@tmux-window-wrap-color-scheme",
        ).stdout.strip()
        wait_for_single_scheme(initial_scheme, timeout=2)

        next_scheme = "dark" if initial_scheme == "light" else "light"
        self.tmux(
            "set-option",
            "-g",
            "@tmux-window-wrap-color-scheme",
            next_scheme,
        )
        subprocess.run(
            [SCRIPT, "invalidate", "--socket-name", self.socket_name],
            text=True,
            capture_output=True,
            check=True,
        )

        wait_for_single_scheme(next_scheme, timeout=1)

    def test_attached_status_refreshes_agent_count_after_start_and_exit(self):
        self.tmux("respawn-pane", "-k", "-t", "wrap:1", *self.TEST_AGENT_COMMAND)
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "1:手册", timeout=3)
        self.drain_client_output(master_fd)

        started = time.monotonic()
        second_pane = self.tmux(
            "split-window",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            "wrap:1",
            *self.TEST_AGENT_COMMAND,
        ).stdout.strip()
        rendered = self.wait_for_status_text(
            master_fd,
            "1₂:手册",
            timeout=2.5,
        )
        self.assertLess(rendered - started, 2.5)

        self.drain_client_output(master_fd)
        started = time.monotonic()
        self.tmux("kill-pane", "-t", second_pane)
        rendered = self.wait_for_status_text(
            master_fd,
            "1:手册",
            timeout=2.5,
        )
        self.assertLess(rendered - started, 2.5)

        # Opening and closing an agent in an existing idle pane also refreshes.
        shell_pane = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}",
            "-t", "wrap:1", *self.SLEEP_COMMAND,
        ).stdout.strip()
        self.drain_client_output(master_fd)
        self.tmux("respawn-pane", "-k", "-t", shell_pane, *self.TEST_AGENT_COMMAND)
        self.wait_for_status_text(master_fd, "1₂:手册", timeout=2.5)
        self.drain_client_output(master_fd)
        self.tmux("respawn-pane", "-k", "-t", shell_pane, *self.SLEEP_COMMAND)
        self.wait_for_status_text(master_fd, "1:手册", timeout=2.5)

    def test_updating_animator_source_refreshes_existing_agent_count(self):
        checkout = Path(self.log_directory.name)
        (checkout / "lib").symlink_to(ROOT / "lib", target_is_directory=True)
        script = checkout / "bin" / SCRIPT.name
        script.parent.mkdir()
        source = SCRIPT.read_text()
        old_source = source.replace('        "agy",\n', "", 1)
        self.assertNotEqual(old_source, source)
        script.write_text(old_source)
        script.chmod(0o755)

        self.tmux("respawn-pane", "-k", "-t", "wrap:1", *self.TEST_AGENT_COMMAND)
        self.tmux(
            "split-window", "-d", "-t", "wrap:1",
            "/bin/bash", "-c", "exec -a agy sleep 120",
        )
        self.source_window_wrap_config(animate=False)
        animator = self.start_animator(script)
        self.wait_for_animation_event("theme_changed", animator.pid)
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "1:手册", timeout=3)
        self.assertIn("1:手册", self.render_runtime(line=0, width=80))
        self.drain_client_output(master_fd)

        replacement = script.with_suffix(".new")
        replacement.write_text(source)
        replacement.chmod(0o755)
        replacement.replace(script)

        self.wait_for_status_text(master_fd, "1₂:手册", timeout=3)
        self.assertIsNone(animator.poll())

    def test_runtime_accepts_unicode_line_separators_in_window_names(self):
        for separator in ("\u0085", "\u2028", "\u2029"):
            with self.subTest(separator=f"U+{ord(separator):04X}"):
                name = f"a{separator}b"
                self.tmux("rename-window", "-t", "wrap:2", name)
                rendered = self.render_runtime(line=0, width=80)
                self.assertIn(f"2:{name}", rendered)

        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, f"2:{name}", timeout=3)

    def test_session_uses_the_narrowest_attached_client_width(self):
        narrow_process, _ = self.attach_client(width=20)
        self.attach_client(width=80)
        self.assertEqual(sorted(self.wait_for_client_count(2)), [20, 80])

        self.render_runtime(line=0, width=80)

        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "2",
        )

        narrow_process.terminate()
        narrow_process.wait(timeout=1)
        self.assertEqual(self.wait_for_client_count(1), [80])
        self.render_runtime(line=0, width=80)
        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "on",
        )

    def test_detaching_narrow_client_restores_one_line_without_cached_delay(self):
        self.source_window_wrap_config()
        self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status("on")

        narrow_process, _ = self.attach_client(width=20)
        self.assertEqual(sorted(self.wait_for_client_count(2)), [20, 80])
        self.wait_for_status("3")

        narrow_process.terminate()
        narrow_process.wait(timeout=1)
        self.assertEqual(self.wait_for_client_count(1), [80])
        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        restored = self.wait_for_status("on", timeout=refresh_limit)
        self.assertLess(restored - started, refresh_limit)

    def test_resizing_narrow_client_refreshes_all_clients_without_cached_delay(self):
        self.source_window_wrap_config()
        _, wide_master = self.attach_client(width=80)
        self.wait_for_client_count(1)
        narrow_process, narrow_master = self.attach_client(width=20)
        self.assertIsNone(narrow_process.poll())
        self.assertEqual(self.wait_for_client_widths([20, 80]), [20, 80])
        self.wait_for_status("3")
        self.drain_client_output(wide_master)

        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        self.resize_client(narrow_process, narrow_master, width=80)
        self.assertEqual(self.wait_for_client_widths([80, 80]), [80, 80])
        restored = self.wait_for_status("on", timeout=refresh_limit)
        rendered = self.wait_for_status_text(wide_master, "2:c", timeout=refresh_limit)
        self.assertLess(max(restored, rendered) - started, refresh_limit)

        self.drain_client_output(wide_master)
        started = time.monotonic()
        self.resize_client(narrow_process, narrow_master, width=20)
        self.assertEqual(self.wait_for_client_widths([20, 80]), [20, 80])
        wrapped = self.wait_for_status("3", timeout=refresh_limit)
        rendered = self.wait_for_status_text(wide_master, "1:手册", timeout=refresh_limit)
        self.assertLess(max(wrapped, rendered) - started, refresh_limit)

    def test_cache_invalidation_preserves_explicitly_hidden_status(self):
        self.source_window_wrap_config()
        self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status("on")
        self.tmux("set-option", "-t", "wrap", "status", "off")

        subprocess.run(
            [
                SCRIPT,
                "invalidate",
                "--socket-name",
                self.socket_name,
            ],
            text=True,
            capture_output=True,
            check=True,
        )

        self.assertEqual(
            self.tmux("show-options", "-t", "wrap", "-v", "status")
            .stdout.strip(),
            "off",
        )

    def test_status_height_update_never_clobbers_concurrent_hide_or_stale_store_rows(self):
        namespace = runpy.run_path(str(SCRIPT))
        payload = {
            "width": 80,
            "left_width": 6,
            "right_width": 12,
            "active": "@1",
            "windows": [
                {
                    "id": "@1",
                    "index": "1",
                    "name": "solo",
                    "label": " 1:solo ",
                    "display_width": 8,
                    "synchronized": False,
                    "agent_count": 0,
                    "busy_activity_count": 0,
                }
            ],
            "pane_count_style": "subscript",
            "pane_count_text_style": "",
            "pane_count_active_text_style": "",
            "color_scheme": "light",
            "color_scheme_option": None,
            "client_theme": False,
            "animation_tick": 0,
            "animation_variable": None,
            "activity_palettes": namespace["DEFAULT_ACTIVITY_PALETTES"],
        }
        # 1. TOCTOU race: background invalidate reads unset session status ("")
        # before prefix+T / set-option hides the statusline, then commits late.
        command = namespace["status_height_command"](
            payload, self.session_id, self.socket_name
        )
        self.assertIsNotNone(command)
        self.tmux("set-option", "-t", self.session_id, "status", "off")
        namespace["run_tmux"](self.socket_name, *command)
        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "off",
        )

        # 2. Stale --store-rows request must not mutate status height before
        # request-id ordering rejects it.
        self.tmux("set-option", "-t", self.session_id, "status", "on")
        self.tmux(
            "set-option",
            "-t",
            self.session_id,
            "@tmux-window-wrap-rendered-request",
            "50",
        )
        subprocess.run(
            [
                str(SCRIPT),
                "render",
                "--store-rows",
                "--request-id",
                "49",
                "--session-id",
                self.session_id,
                "--socket-name",
                self.socket_name,
                "--width",
                "20",
                "--left-width",
                "0",
                "--right-width",
                "0",
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(
            self.tmux("show-options", "-t", self.session_id, "-v", "status")
            .stdout.strip(),
            "on",
        )

    def test_attached_client_executes_status_format_and_clicks_third_row(self):
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=20, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status("3")

        deadline = time.monotonic() + 3
        click = b"\x1b[<0;8;24M\x1b[<0;8;24m"
        started = time.monotonic()
        while time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            os.write(master_fd, click)
            active_index = self.tmux(
                "display-message", "-p", "-t", "wrap", "#{window_index}"
            ).stdout.strip()
            if active_index == "2":
                break
            time.sleep(0.05)
        else:
            self.fail("clicking the third status row did not select window 2")

        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        rendered = self.wait_for_active_label(master_fd, "2:c", timeout=refresh_limit)
        self.assertLess(rendered - started, refresh_limit)

    def test_window_switch_refreshes_active_style_without_cached_delay(self):
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80, height=24)
        self.wait_for_client_count(1)
        self.wait_for_active_label(master_fd, "1:手册", timeout=3)

        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        targets = (
            ("2", "2:c"),
            ("1", "1:手册"),
            ("2", "2:c"),
            ("1", "1:手册"),
        )
        for target_index, target_label in targets:
            with self.subTest(target=target_label):
                self.drain_client_output(master_fd)
                started = time.monotonic()
                self.tmux("select-window", "-t", f"wrap:{target_index}")
                rendered = self.wait_for_active_label(
                    master_fd,
                    target_label,
                    timeout=refresh_limit,
                )
                self.assertLess(rendered - started, refresh_limit)

    def store_runtime_row(self, line, before_store=None, width=12, extra_arguments=()):
        # Run the real CLI read/render/store path. A callback pauses the writer
        # after its snapshot is rendered, reproducing a late background job.
        namespace = runpy.run_path(str(SCRIPT))
        main = namespace["main"]
        render = namespace["render"]

        def render_then_pause(payload, row):
            result = render(payload, row)
            if before_store is not None:
                before_store()
            return result

        arguments = [
            str(SCRIPT), "render", "--line", str(line),
            "--session-id", self.session_id, "--socket-name", self.socket_name,
            "--width", str(width), "--left-width", "0", "--right-width", "0",
            "--client-theme", "--store-option", f"@tmux-window-wrap-row-{line}",
            *extra_arguments,
        ]
        with mock.patch("sys.argv", arguments), mock.patch("sys.stdout", io.StringIO()):
            with mock.patch.dict(main.__globals__, {"render": render_then_pause}):
                main()

    def assert_cached_selection(self, expected):
        rows = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-row-0}"
            "#{E:@tmux-window-wrap-row-1}"
            "#{E:@tmux-window-wrap-row-2}",
        ).stdout
        selected = [
            index for index, style in re.findall(
                r"#\[range=window\|(\d+)\](.*?)#\[norange\]", rows,
            ) if "#[bg=blue]" in style
        ]
        self.assertEqual(selected, [expected], f"highlighted windows: {selected}")

    def test_cached_rows_follow_selection_without_renderer(self):
        for line in range(3):
            self.store_runtime_row(line)
        self.assert_cached_selection("1")
        for index in ("0", "2", "1", "2", "0"):
            self.tmux("select-window", "-t", f"wrap:{index}")
            self.assert_cached_selection(index)

    def test_late_row_writer_cannot_restore_previous_selection(self):
        self.tmux("select-window", "-t", "wrap:0")
        for line in range(3):
            self.store_runtime_row(line)

        def switch_and_finish_newer_rows():
            self.tmux("select-window", "-t", "wrap:2")
            for line in range(3):
                self.store_runtime_row(line)

        self.store_runtime_row(0, before_store=switch_and_finish_newer_rows)
        self.assert_cached_selection("2")

    def test_cached_selection_preserves_literal_names_and_count_styles(self):
        name = "a,b}#{window_id}#[bg=red]'\"$HOME;set -g @oops 1"
        # rename-window itself expands formats; preserve the literal name.
        self.tmux("rename-window", "-t", "wrap:1", name.replace("#{", "##{"))
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", "#{window_name}")
            .stdout.strip(), name,
        )
        self.tmux("split-window", "-d", "-t", "wrap:1", *self.SLEEP_COMMAND)
        self.project_agent_panes("wrap:1")
        for option, style in (
            ("light", "fg=#123456,nobold"),
            ("active", "fg=#654321,bold"),
        ):
            self.tmux(
                "set-option", "-g", f"@tmux-window-wrap-pane-count-{option}-style",
                style,
            )
        self.store_runtime_row(0, width=100)
        for index, colour in (("1", "654321"), ("0", "123456"), ("1", "654321")):
            self.tmux("select-window", "-t", f"wrap:{index}")
            row = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-row-0}",
            ).stdout
            self.assertIn(":" + name.replace("#[", "##[") + " ", row)
            self.assertIn(f"#[fg=#{colour},", row)
            self.assertNotIn("#{?", row)
            self.assert_cached_selection(index)
        self.assertEqual(self.tmux("show-options", "-gqv", "@oops").stdout, "")

    def test_cached_selection_resolves_activity_palette_for_every_frame(self):
        render = runpy.run_path(str(SCRIPT))["render"]
        payload = {
            "width": 80, "left_width": 0, "right_width": 0, "active": "@1",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {"id": f"@{i}", "index": str(i), "name": f"busy{i}", "label": f" {i}:busy{i} ",
                 "busy_activity_count": i + 1}
                for i in (0, 1)
            ],
        }
        cached = render({
            **payload, "live_active": True, "client_theme": True,
            "animation_option": "@tmux-window-wrap-animation-tick",
        }, 0)
        self.tmux("set-option", "-t", self.session_id, "@cached", cached)
        for scheme in ("light", "dark"):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
            for index in ("0", "1"):
                self.tmux("select-window", "-t", f"wrap:{index}")
                for tick in range(24):
                    with self.subTest(scheme=scheme, index=index, tick=tick):
                        self.tmux(
                            "set-option", "-g", "@tmux-window-wrap-animation-tick", str(tick),
                        )
                        expanded = self.tmux(
                            "display-message", "-p", "-t", self.session_id, "#{E:@cached}",
                        ).stdout.rstrip("\n")
                        expected = render({
                            **payload, "active": f"@{index}",
                            "color_scheme": scheme, "animation_tick": tick,
                        }, 0)
                        self.assertEqual(expanded, expected)

    def test_cached_rows_store_large_busy_window_lists(self):
        for index in range(3, 5):
            self.tmux("new-window", "-d", "-t", "wrap", "-n", f"busy{index}", *self.SLEEP_COMMAND)
        for index in range(5):
            self.tmux(
                "set-option", "-p", "-t", f"wrap:{index}",
                "@tmux-window-wrap-activity", "sleep",
            )
        try:
            self.store_runtime_row(
                0, width=100,
                extra_arguments=("--animation-option", "@tmux-window-wrap-animation-tick"),
            )
        except subprocess.CalledProcessError as error:
            raise self.failureException(
                f"large cached row could not be stored: {error.stderr}"
            ) from None
        row = self.tmux(
            "show-options", "-qv", "-t", self.session_id, "@tmux-window-wrap-row-0",
        ).stdout
        # tmux command IPC rejects arguments above approximately 16 KiB.
        self.assertGreater(len(row.encode()), 16384)
        for index in ("1", "4", "0"):
            self.tmux("select-window", "-t", f"wrap:{index}")
            self.assert_cached_selection(index)

    def captured_selection(self):
        # An outer tmux pane is a real terminal emulator: capture its final
        # cells, not substrings from a stream of incremental ANSI updates.
        output = self.tmux("capture-pane", "-ep", "-t", "observer:").stdout
        selected = []
        blue = False
        for match in re.finditer(r"\x1b\[([0-9;]*)m|([^\x1b]+)", output):
            codes, text = match.groups()
            if codes is not None:
                for code in map(int, codes.split(";") if codes else ["0"]):
                    if code in (0, 49) or 40 <= code <= 47:
                        next_blue = code == 44
                        if next_blue and not blue:
                            selected.append("")
                        blue = next_blue
            elif blue:
                selected[-1] += text
        return [label.strip() for label in selected], output

    def test_terminal_selection_tracks_switches_across_all_status_rows(self):
        self.source_window_wrap_config(animate=False)
        self.tmux("set-option", "-g", "status-left", "")
        self.tmux("set-option", "-g", "status-right", "")
        self.tmux("set-option", "-g", "status-style", "bg=default,fg=default")
        for index in range(3, 8):
            self.tmux("new-window", "-d", "-t", "wrap", "-n", "x", *self.SLEEP_COMMAND)
        for index in range(8):
            self.tmux("rename-window", "-t", f"wrap:{index}", f"window{index}")
        self.tmux(
            "new-session", "-d", "-s", "observer", "-x", "24", "-y", "24",
            "env", "-u", "TMUX", "tmux", "-L", self.socket_name,
            "attach-session", "-t", "wrap",
        )
        self.wait_for_client_count(1)
        self.wait_for_status("3")
        switch_timeout = 2.0 if os.environ.get("CI") else 0.5
        for index in ("0", "7", "2", "6", "1", "5", "7", "0"):
            self.tmux("select-window", "-t", f"wrap:{index}")
            deadline = time.monotonic() + switch_timeout
            while time.monotonic() < deadline:
                selection, output = self.captured_selection()
                if selection == [f"{index}:window{index}"]:
                    break
                time.sleep(0.01)
            else:
                self.fail(f"selected {index}, terminal highlights {selection}: {output!r}")
            # Check that a later renderer completion does not restore stale
            # highlights after the first correct frame has already appeared.
            until = time.monotonic() + 0.15
            while time.monotonic() < until:
                selection, output = self.captured_selection()
                self.assertEqual(selection, [f"{index}:window{index}"], output)
                time.sleep(0.01)

    def test_alt_shift_arrows_refresh_reordered_window_without_cached_delay(self):
        # Match a busy workstation's window count and terminal width. Measure
        # multiple isolated presses so scheduler noise cannot decide the test.
        for index in range(3, 22):
            self.tmux("new-window", "-d", "-t", "wrap", "-n", f"window{index:02}", *self.SLEEP_COMMAND)
        self.source_window_wrap_config()
        self.tmux("set-option", "-s", "escape-time", "0")
        _, master_fd = self.attach_client(width=158, height=41)
        self.wait_for_client_count(1)
        self.wait_for_active_label(master_fd, "1:手册", timeout=3)
        step_timeout = 1.5 if os.environ.get("CI") else 0.5
        median_limit = 0.5 if os.environ.get("CI") else 0.12
        timings = []
        for key, target in ((b"\x1b>", "2"), (b"\x1b<", "1")) * 5:
            time.sleep(0.12)
            self.drain_client_output(master_fd)
            started = time.monotonic()
            os.write(master_fd, key)
            rendered = self.wait_for_active_label(master_fd, f"{target}:手册", timeout=step_timeout)
            timings.append(rendered - started)
            self.assertEqual(
                self.tmux("display-message", "-p", "-t", "wrap", "#{window_index}").stdout.strip(),
                target,
            )
        self.assertLess(
            statistics.median(timings), median_limit,
            f"window movement latency in ms: {[round(value * 1000, 1) for value in timings]}",
        )

    @unittest.skipIf(
        os.environ.get("CI"),
        "real-time 50ms key-repeat frame capture requires uncontended local CPU",
    )
    def test_held_move_key_renders_each_position_across_status_rows(self):
        for index in range(3, 17):
            self.tmux("new-window", "-d", "-t", "wrap", "-n", "x", *self.SLEEP_COMMAND)
        for index in range(17):
            self.tmux("rename-window", "-t", f"wrap:{index}", f"window{index:02}")
        # A render takes longer than one repeat interval. Each request must
        # survive the next key and retain the order it was asked to display.
        delayed_script = Path(self.log_directory.name) / "tmux-window-wrap"
        delayed_script.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys, time\n"
            "if sys.argv[1] == 'render':\n"
            "    time.sleep(0.08)\n"
            f"os.execv({str(SCRIPT)!r}, [{str(SCRIPT)!r}, *sys.argv[1:]])\n"
        )
        delayed_script.chmod(0o755)
        self.source_window_wrap_config(animate=False, render_script=delayed_script)
        self.tmux("set-option", "-s", "escape-time", "0")
        self.tmux("set-option", "-g", "status-left", "")
        self.tmux("set-option", "-g", "status-right", "")
        self.tmux("new-session", "-d", "-s", "observer", "-x", "100", "-y", "24", *self.SLEEP_COMMAND)
        self.tmux("set-option", "-t", "observer", "status", "off")
        self.tmux(
            "respawn-pane", "-k", "-t", "observer:",
            "env", "-u", "TMUX", "tmux", "-L", self.socket_name,
            "attach-session", "-t", "wrap",
        )
        self.wait_for_client_count(1)
        self.wait_for_status("3")

        def visible_position():
            rows = self.tmux("capture-pane", "-p", "-t", "observer:").stdout.splitlines()[-3:]
            text = " ".join(rows)
            labels = re.findall(r"\d+:window\d+", text)
            if labels:
                self.assertEqual(len(labels), 17, f"incomplete status frame: {rows}")
            match = re.search(r"(\d+):window01", text)
            return int(match[1]) if match else None

        deadline = time.monotonic() + 3
        while visible_position() != 1:
            self.assertLess(time.monotonic(), deadline, "initial status did not render")
            time.sleep(0.01)

        for key, expected in (
            ("M->", list(range(1, 14))),
            ("M-<", list(range(13, 0, -1))),
        ):
            with self.subTest(key=key):
                started = time.monotonic()
                errors = []

                def repeat_key():
                    try:
                        for press in range(12):
                            time.sleep(max(0, started + press * 0.05 - time.monotonic()))
                            self.tmux("send-keys", "-t", "observer:", key)
                    except Exception as error:
                        errors.append(error)

                sender = threading.Thread(target=repeat_key)
                sender.start()
                observed = [expected[0]]
                try:
                    while time.monotonic() - started < 1.1:
                        position = visible_position()
                        if position != observed[-1]:
                            observed.append(position)
                        time.sleep(0.002)
                finally:
                    sender.join(timeout=2)
                self.assertFalse(sender.is_alive(), "key sender did not finish")
                self.assertEqual(errors, [])
                self.assertEqual(observed, expected, "held movement skipped or reversed positions")

    def test_late_layout_writer_cannot_restore_previous_order_or_height(self):
        main = runpy.run_path(str(SCRIPT))["main"]
        original_render = main.__globals__["render"]

        def store_rows(width, before_store=None):
            paused = False

            def render_then_pause(payload, line):
                nonlocal paused
                row = original_render(payload, line)
                if before_store is not None and not paused:
                    paused = True
                    before_store()
                return row

            arguments = [
                str(SCRIPT), "render", "--store-rows", "--session-id", self.session_id,
                "--socket-name", self.socket_name, "--width", str(width),
                "--left-width", "0", "--right-width", "0",
            ]
            with mock.patch("sys.argv", arguments), mock.patch("sys.stdout", io.StringIO()):
                with mock.patch.dict(main.__globals__, {"render": render_then_pause}):
                    main()

        def finish_newer_layout():
            self.tmux("swap-window", "-d", "-s", "wrap:1", "-t", "wrap:2")
            store_rows(80)

        store_rows(8, before_store=finish_newer_layout)
        rows = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-row-0}#{E:@tmux-window-wrap-row-1}"
            "#{E:@tmux-window-wrap-row-2}",
        ).stdout
        self.assertIn("2:手册", rows)
        self.assertNotIn("1:手册", rows)
        self.assertEqual(self.tmux("show-options", "-Av", "-t", "wrap", "status").stdout.strip(), "on")

    def test_reordering_across_status_rows_never_loses_or_duplicates_labels(self):
        names = ("alpha", "beta", "gamma")
        for index, name in enumerate(names):
            self.tmux("rename-window", "-t", f"wrap:{index}", name)
        # Widen the real race between independent format jobs. Delaying the
        # first row must leave the previous complete layout visible until the
        # replacement layout is ready, including on a slower machine.
        delayed_script = Path(self.log_directory.name) / "tmux-window-wrap"
        delayed_script.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys, time\n"
            "args = sys.argv[1:]\n"
            "if args[0] == 'render' and ('--line' not in args or "
            "args[args.index('--line') + 1] == '0'):\n"
            "    time.sleep(0.08)\n"
            f"os.execv({str(SCRIPT)!r}, [{str(SCRIPT)!r}, *args])\n"
        )
        delayed_script.chmod(0o755)
        self.source_window_wrap_config(animate=False, render_script=delayed_script)
        self.tmux("set-option", "-g", "status-right", "")
        self.tmux("set-option", "-g", "status-style", "bg=default,fg=default")
        self.tmux("new-session", "-d", "-s", "observer", "-x", "25", "-y", "24", *self.SLEEP_COMMAND)
        self.tmux("set-option", "-t", "observer", "status", "off")
        self.tmux(
            "respawn-pane", "-k", "-t", "observer:",
            "env", "-u", "TMUX", "tmux", "-L", self.socket_name,
            "attach-session", "-t", "wrap",
        )
        self.wait_for_client_count(1)
        self.wait_for_status("2")

        def status_rows():
            return self.tmux("capture-pane", "-p", "-t", "observer:").stdout.splitlines()[-2:]

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if all(name in " ".join(status_rows()) for name in names):
                break
            time.sleep(0.01)
        else:
            self.fail("initial status rows did not render")

        for key, expected in (("M->", "2:beta"), ("M-<", "1:beta")) * 3:
            self.tmux("send-keys", "-t", "observer:", key)
            deadline = time.monotonic() + (2.0 if os.environ.get("CI") else 0.5)
            updated = False
            while time.monotonic() < deadline:
                rows = status_rows()
                labels = re.findall(r"\d+:(alpha|beta|gamma)", " ".join(rows))
                self.assertCountEqual(labels, names, f"incomplete status frame: {rows}")
                updated |= expected in " ".join(rows)
                time.sleep(0.005)
            self.assertTrue(updated, f"reordered label {expected} did not render")

    def test_closing_background_window_updates_label_before_it_can_be_clicked(self):
        self.source_window_wrap_config()
        self.tmux("move-window", "-r", "-t", "wrap")
        self.tmux("select-window", "-t", "wrap:2")
        self.tmux("new-window", "-d", "-t", "wrap", "-n", "d", *self.SLEEP_COMMAND)
        _, master_fd = self.attach_client(width=80, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "4:d", timeout=3)
        self.drain_client_output(master_fd)

        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        self.tmux("kill-window", "-t", "wrap:3")
        rendered = self.wait_for_status_text(master_fd, "3:d", timeout=refresh_limit)
        self.assertLess(rendered - started, refresh_limit)

        os.write(master_fd, b"\x1b[<0;22;24M\x1b[<0;22;24m")
        deadline = time.monotonic() + refresh_limit
        while time.monotonic() < deadline:
            active = self.tmux(
                "display-message",
                "-p",
                "-t",
                "wrap",
                "#{window_index}:#{window_name}",
            ).stdout.strip()
            if active == "3:d":
                break
            time.sleep(0.02)
        else:
            self.fail(f"click selected {active!r} instead of the visible 3:d label")

    def test_creating_background_window_refreshes_without_cached_delay(self):
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "2:c", timeout=3)
        self.drain_client_output(master_fd)

        refresh_limit = 1.5 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        self.tmux("new-window", "-d", "-t", "wrap", "-n", "d", *self.SLEEP_COMMAND)
        rendered = self.wait_for_status_text(master_fd, "3:d", timeout=refresh_limit)
        self.assertLess(rendered - started, refresh_limit)

    def test_swapping_background_windows_refreshes_without_cached_delay(self):
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "2:c", timeout=3)
        self.drain_client_output(master_fd)

        refresh_limit = 1.5 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        self.tmux("swap-window", "-s", "wrap:0", "-t", "wrap:2")
        rendered = self.wait_for_status_text(master_fd, "0:c", timeout=refresh_limit)
        self.assertLess(rendered - started, refresh_limit)

    def test_renaming_background_window_refreshes_without_cached_delay(self):
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "2:c", timeout=3)
        self.drain_client_output(master_fd)

        refresh_limit = 1.5 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        name = "quoted ' $() |"
        self.tmux("rename-window", "-t", "wrap:2", name)
        rendered = self.wait_for_status_text(master_fd, f"2:{name}", timeout=refresh_limit)
        self.assertLess(rendered - started, refresh_limit)

    def test_renaming_window_round_trip_restores_status_height_immediately(self):
        self.source_window_wrap_config()
        self.attach_client(width=40, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status("on")

        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        self.tmux(
            "rename-window",
            "-t",
            "wrap:2",
            "abcdefghijklmnopqrst",
        )
        self.wait_for_status("2", timeout=refresh_limit)

        started = time.monotonic()
        self.tmux("rename-window", "-t", "wrap:2", "c")
        restored = self.wait_for_status("on", timeout=refresh_limit)
        self.assertLess(restored - started, refresh_limit)

    def test_synchronizing_background_window_refreshes_without_cached_delay(self):
        self.tmux("rename-window", "-t", "wrap:2", "sync-target")
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "2:sync-target", timeout=3)
        self.drain_client_output(master_fd)

        refresh_limit = 2.0 if os.environ.get("CI") else 0.5
        started = time.monotonic()
        self.tmux(
            "set-window-option",
            "-t",
            "wrap:2",
            "synchronize-panes",
            "on",
        )
        rendered = self.wait_for_status_label_arrow(
            master_fd,
            "2:sync-target",
            timeout=refresh_limit,
        )
        self.assertLess(rendered - started, refresh_limit)

    def test_sourcing_config_preserves_external_indexed_hooks(self):
        external_hooks = {
            "client-light-theme": "set-environment -g EXTERNAL_LIGHT preserved",
            "client-dark-theme": "set-environment -g EXTERNAL_DARK preserved",
            "after-select-window": (
                "set-environment -g AIPANE_EXTERNAL_AFTER_SELECT preserved"
            ),
            "window-linked": (
                "set-environment -g AIPANE_EXTERNAL_WINDOW_LINKED preserved"
            ),
        }
        for hook, command in external_hooks.items():
            self.tmux("set-hook", "-g", f"{hook}[99]", command)

        self.source_window_wrap_config()

        for hook, command in external_hooks.items():
            configured = self.tmux("show-hooks", "-g", hook).stdout
            self.assertIn(command, configured)

    def test_sourcing_config_preserves_pane_count_style_override(self):
        overrides = {
            "@tmux-window-wrap-pane-count-style": "plain",
            "@tmux-window-wrap-pane-count-light-style": "fg=cyan nobold",
            "@tmux-window-wrap-pane-count-dark-style": "fg=brightcyan,nobold",
            "@tmux-window-wrap-pane-count-active-style": "fg=black,nobold",
        }
        for option, value in overrides.items():
            self.tmux("set-option", "-g", option, value)

        self.source_window_wrap_config()

        for option, value in overrides.items():
            configured = self.tmux(
                "show-options", "-g", "-v", option,
            ).stdout.strip()
            self.assertEqual(configured, value)

    def test_window_wrap_config_uses_one_renderer_for_all_status_rows(self):
        self.source_window_wrap_config()

        animation_fps = self.tmux(
            "show-options",
            "-g",
            "-v",
            "@tmux-window-wrap-animation-fps",
        ).stdout.strip()
        status_interval = self.tmux(
            "show-options", "-g", "-v", "status-interval"
        ).stdout.strip()
        color_scheme = self.tmux(
            "show-options",
            "-g",
            "-v",
            "@tmux-window-wrap-color-scheme",
        ).stdout.strip()
        pane_count_style = self.tmux(
            "show-options",
            "-g",
            "-v",
            "@tmux-window-wrap-pane-count-style",
        ).stdout.strip()
        first_row = self.tmux(
            "show-options", "-g", "-v", "status-format[0]"
        ).stdout.strip()
        second_row = self.tmux(
            "show-options", "-g", "-v", "status-format[1]"
        ).stdout.strip()
        third_row = self.tmux(
            "show-options", "-g", "-v", "status-format[2]"
        ).stdout.strip()
        render_job = self.tmux(
            "show-options", "-g", "-v", "@tmux-window-wrap-render-job"
        ).stdout.strip()

        self.assertEqual(animation_fps, "10")
        self.assertEqual(status_interval, "15")
        self.assertIn(color_scheme, {"light", "dark"})
        self.assertEqual(pane_count_style, "subscript")
        for palette_option in (
            "@tmux-window-wrap-activity-light-inactive",
            "@tmux-window-wrap-activity-light-active",
            "@tmux-window-wrap-activity-dark-inactive",
            "@tmux-window-wrap-activity-dark-active",
        ):
            palette = self.tmux(
                "show-options",
                "-g",
                "-v",
                palette_option,
            ).stdout.strip()
            self.assertEqual(len(palette.split(",")), 13)
        self.assertIn("#{T;=/#{status-left-length}:status-left}", first_row)
        self.assertIn("tmux-window-wrap render --store-rows", render_job)
        self.assertIn("#{E:@tmux-window-wrap-layout-key}", first_row)
        self.assertIn("#{TMUX_WINDOW_WRAP_RENDER_KEY}", first_row)
        self.assertIn("#{E:@tmux-window-wrap-render-job}", first_row)
        self.assertIn("#{T;=/#{status-right-length}:status-right}", first_row)
        self.assertEqual(second_row, "#[align=left]#{E:@tmux-window-wrap-row-1}")
        self.assertEqual(third_row, "#[align=left]#{E:@tmux-window-wrap-row-2}")
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        waiting_format = namespace["WAITING_PANES_TAGGED_FORMAT"]
        busy_tones_format = namespace["BUSY_PANE_TONES_FORMAT"]
        self.assertEqual(namespace["BRAND_TONE_CODES"], agent_tones.TONE_CODES)
        self.assertEqual(namespace["NEUTRAL_TONE"], agent_tones.NEUTRAL_TONE)
        self.assertEqual(
            self.tmux(
                "show-options", "-g", "-v", "@tmux-window-wrap-activity-color-mode"
            ).stdout.strip(),
            "brand",
        )
        for code, (expected_light, expected_dark) in agent_tones.DEFAULT_TONE_ANCHORS.items():
            self.assertEqual(
                self.tmux("show-options", "-g", "-v", f"@aipane-tone-light-{code}").stdout.strip(),
                expected_light,
            )
            self.assertEqual(
                self.tmux("show-options", "-g", "-v", f"@aipane-tone-dark-{code}").stdout.strip(),
                expected_dark,
            )
        cache_keys = (
            "TMUX_WINDOW_WRAP_GENERATION=#{TMUX_WINDOW_WRAP_GENERATION}",
            "TMUX_WINDOW_WRAP_WINDOWS=#{W:",
            "#{q:window_name}_#{||:#{e|>=:#{n:#{s/0//:#{P:#{pane_synchronized}}}},2},#{&&:#{==:#{window_panes},1},#{pane_synchronized}}}",
            busy_tones_format,
            waiting_format,
            "TMUX_WINDOW_WRAP_CLIENTS=#{L:",
            "#{q:client_name}_#{client_width}",
            "TMUX_WINDOW_WRAP_ACTIVE=#{q:window_id}:#{window_index}",
            "TMUX_WINDOW_WRAP_TONES=#{E:@tmux-window-wrap-tone-mode}_#{E:@tmux-window-wrap-tone-anchors}",
            "--animation-variable TMUX_WINDOW_WRAP_ANIMATION_TICK",
            "--client-theme",
            "--pane-count-style #{@tmux-window-wrap-pane-count-style}",
            "--light-inactive-palette "
            "#{@tmux-window-wrap-activity-light-inactive}",
            "--light-active-palette "
            "#{@tmux-window-wrap-activity-light-active}",
            "--dark-inactive-palette "
            "#{@tmux-window-wrap-activity-dark-inactive}",
            "--dark-active-palette "
            "#{@tmux-window-wrap-activity-dark-active}",
            "--activity-color-mode #{E:@tmux-window-wrap-tone-mode}",
            "--tone-anchors #{E:@tmux-window-wrap-tone-anchors}",
        )
        for cache_key in cache_keys:
            self.assertIn(cache_key, render_job.replace("##", "#"))
        layout_key = self.tmux(
            "show-options", "-g", "-v", "@tmux-window-wrap-layout-key"
        ).stdout.strip()
        self.assertIn(busy_tones_format, layout_key)
        self.assertIn(waiting_format, layout_key)
        self.assertIn(
            "|#{E:@tmux-window-wrap-tone-mode}|#{E:@tmux-window-wrap-tone-anchors}",
            layout_key,
        )
        expanded_anchors = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-tone-anchors}",
        ).stdout.strip()
        expected_anchors = ",".join(
            f"{code}:{agent_tones.DEFAULT_TONE_ANCHORS[code][0]}/{agent_tones.DEFAULT_TONE_ANCHORS[code][1]}"
            for code in ("c", "g", "x", "k", "a", "d", "q", "m")
        )
        self.assertEqual(expanded_anchors, expected_anchors)
        self.assertIn("TMUX_WINDOW_WRAP_ACTIVE_DEPENDENT", layout_key)
        self.assertNotIn("#{m/r:^.+$,#{@tmux-window-wrap-activity}}", layout_key)
        self.assertEqual(
            self.tmux("show-options", "-g", "-v", "@tmux-window-wrap-battery-fps").stdout.strip(),
            "4",
        )
        self.assertEqual(
            self.tmux("show-options", "-g", "-v", "@tmux-window-wrap-low-power-fps").stdout.strip(),
            "1",
        )
        self.assertNotIn("#[align=right", second_row)
        self.assertNotIn("#[align=right", third_row)
        self.assertIn("#{E:@tmux-window-wrap-row-0}", first_row)
        self.assertIn("#{E:@tmux-window-wrap-row-1}", second_row)
        self.assertIn("#{E:@tmux-window-wrap-row-2}", third_row)

        for hook in (
            "client-attached",
            "client-detached",
            "client-resized",
            "client-session-changed",
            "window-linked",
            "window-unlinked",
            "window-renamed",
            "session-renamed",
        ):
            configured = self.tmux("show-hooks", "-g", hook).stdout
            self.assertIn("tmux-window-wrap invalidate", configured)

        for hook in ("client-light-theme", "client-dark-theme"):
            configured = self.tmux("show-hooks", "-g", hook).stdout
            self.assertIn("refresh-client -S", configured)

        # conf must stay a public fragment: no personal prefix/plugins.
        conf_text = CONFIG.read_text()
        self.assertIn(
            "tmux-window-wrap animate "
            "--fps #{@tmux-window-wrap-animation-fps}",
            conf_text,
        )
        self.assertIn(
            '--error-log "$HOME/.local/state/aipane/'
            'tmux-window-wrap-animate.log"',
            conf_text,
        )
        self.assertNotIn("set -g prefix", conf_text)
        self.assertNotIn("@plugin", conf_text)
        self.assertNotIn("tpm", conf_text.lower())

    def test_animation_pauses_when_status_is_off_and_resumes(self):
        pane = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.set_pane_activity(pane, "busy")
        self.source_window_wrap_config()
        _, master_fd = self.attach_client(width=80)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "▓", timeout=2)
        self.wait_for_animation_tick_change()

        def tick():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ANIMATION_TICK}",
            ).stdout.strip()

        self.tmux("set-option", "-t", self.session_id, "status", "off")
        deadline = time.monotonic() + 1.4
        while time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            time.sleep(0.02)
        paused_tick = tick()
        time.sleep(0.45)
        self.assertEqual(
            tick(), paused_tick,
            "hidden status=off client kept advancing animation ticks",
        )

        self.tmux("set-option", "-t", self.session_id, "status", "on")
        deadline = time.monotonic() + 1.6
        while tick() == paused_tick and time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            time.sleep(0.02)
        self.assertNotEqual(tick(), paused_tick, "status=on did not resume animation")

    def test_unclipped_window_switch_skips_render_job_while_clipped_rerenders(self):
        self.source_window_wrap_config(animate=False)
        _, master_fd = self.attach_client(width=100, height=24)
        self.wait_for_client_count(1)
        self.wait_for_active_label(master_fd, "1:手册", timeout=3)

        # Wait for TMUX_WINDOW_WRAP_ACTIVE_DEPENDENT=0 to settle and converge.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            dep = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ACTIVE_DEPENDENT}",
            ).stdout.strip()
            key_eq = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{==:#{E:@tmux-window-wrap-layout-key},#{TMUX_WINDOW_WRAP_RENDER_KEY}}",
            ).stdout.strip()
            if dep == "0" and key_eq == "1":
                break
            time.sleep(0.05)
        self.assertEqual(dep, "0")
        self.assertEqual(key_eq, "1")

        before_req = int(
            self.tmux(
                "show-options", "-t", self.session_id, "-qv",
                "@tmux-window-wrap-render-request",
            ).stdout.strip()
        )
        for target_index, target_label in (("2", "2:c"), ("1", "1:手册"), ("2", "2:c")):
            self.drain_client_output(master_fd)
            self.tmux("select-window", "-t", f"wrap:{target_index}")
            self.wait_for_active_label(master_fd, target_label, timeout=1.0)
        time.sleep(0.2)
        after_req = int(
            self.tmux(
                "show-options", "-t", self.session_id, "-qv",
                "@tmux-window-wrap-render-request",
            ).stdout.strip()
        )
        self.assertEqual(
            after_req, before_req,
            "unclipped window switch must not spawn Python render jobs",
        )

        # Add enough windows to exceed 3 rows (clipped) and confirm ACTIVE_DEPENDENT=1.
        for idx in range(3, 35):
            self.tmux("new-window", "-d", "-t", "wrap", "-n", f"longwin{idx:02d}", *self.SLEEP_COMMAND)
        deadline = time.monotonic() + 3.0
        dep_clipped = ""
        while time.monotonic() < deadline:
            self.drain_client_output(master_fd)
            dep_clipped = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{TMUX_WINDOW_WRAP_ACTIVE_DEPENDENT}",
            ).stdout.strip()
            if dep_clipped == "1":
                break
            time.sleep(0.05)
        self.assertEqual(dep_clipped, "1")

    def test_live_active_waiting_window_preserves_special_name_and_slot_fresh_regex(self):
        namespace = runpy.run_path(str(SCRIPT))
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        name = "a,b}#{window_id}#[bg=red]'\"$HOME;set -g @oops 1"
        self.tmux("rename-window", "-t", "wrap:1", name.replace("#{", "##{"))
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", "#{window_name}")
            .stdout.strip(),
            name,
        )
        win_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{window_id}",
        ).stdout.strip()
        pane_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.tmux("split-window", "-d", "-t", "wrap:1", *self.SLEEP_COMMAND)
        self.project_agent_panes("wrap:1")
        self.tmux("set-window-option", "-t", "wrap:1", "synchronize-panes", "on")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-waiting", "sleep")
        for option, style in (
            ("light", "fg=#f00000,bold"),
            ("dark", "fg=#4cd8f0,nobold"),
            ("active", "fg=#654321,bold"),
        ):
            self.tmux(
                "set-option", "-g", f"@tmux-window-wrap-pane-count-{option}-style",
                style,
            )
        self.tmux("set-environment", "-gh", "TMUX_WINDOW_WRAP_ANIMATION_TICK", "0")
        self.store_runtime_row(
            0,
            width=120,
            extra_arguments=("--animation-variable", "TMUX_WINDOW_WRAP_ANIMATION_TICK"),
        )
        raw_row = self.tmux(
            "show-options", "-qv", "-t", self.session_id, "@tmux-window-wrap-row-0",
        ).stdout.rstrip("\n")
        self.assertIn(f"#{{==:#{{window_id}},{win_id}}},#[range=window|1]", raw_row)
        self.assertLessEqual(WindowWrapCliTests.maximum_tmux_format_depth(raw_row), 10)

        # Verify compatibility with workstation's @aipane-status-slot-fresh regex.
        workstation_text = (ROOT / "conf/tmux-workstation.conf").read_text(encoding="utf-8")
        slot_match = re.search(
            r"set -g @aipane-status-slot-fresh '([^']+)'", workstation_text
        )
        self.assertIsNotNone(slot_match)
        self.tmux("set-option", "-g", "@aipane-status-slot-fresh", slot_match.group(1))
        self.tmux(
            "set-option", "-g", "status-format[0]",
            "#{E:@tmux-window-wrap-row-0}",
        )
        fresh = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{E:@aipane-status-slot-fresh}",
        ).stdout.strip()
        self.assertEqual(fresh, "1")

        escaped_literal = name.replace("#[", "##[")
        for scheme in ("dark", "light"):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)

            # Active + waiting
            self.tmux("select-window", "-t", "wrap:1")
            active_row = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-row-0}",
            ).stdout
            self.assertIn(
                f"#[range=window|1]#[fg=#{waiting_palettes[scheme]['active'][0]}]▓"
                f"#[bg=red]#[fg=colour231]#[bold]"
                f"1₂:{escaped_literal} ▶ #[bg=default]#[default]#[norange]",
                active_row,
            )
            self.assertNotIn("#f00000", active_row)
            self.assertNotIn("#654321", active_row)
            self.assertNotIn("#[fg=red]▶", active_row)
            self.assertNotIn("#{?", active_row)

            # Inactive + waiting
            self.tmux("select-window", "-t", "wrap:0")
            inactive_row = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-row-0}",
            ).stdout
            expected_bg_fg = (
                "#[bg=colour52]#[fg=colour224]"
                if scheme == "dark"
                else "#[bg=colour224]#[fg=colour88]"
            )
            self.assertIn(
                f"#[range=window|1]#[fg=#{waiting_palettes[scheme]['inactive'][0]}]▓"
                f"{expected_bg_fg}"
                f"1₂:{escaped_literal} ▶#[default] #[norange]",
                inactive_row,
            )
            self.assertNotIn("#f00000", inactive_row)
            self.assertNotIn("#4cd8f0", inactive_row)
            self.assertNotIn("#[fg=red]▶", inactive_row)
            self.assertNotIn("#{?", inactive_row)
        self.assertEqual(self.tmux("show-options", "-gqv", "@oops").stdout, "")

    def test_cached_waiting_selection_matches_direct_render_for_every_frame_and_scheme(self):
        render = runpy.run_path(str(SCRIPT))["render"]
        payload = {
            "width": 80,
            "left_width": 0,
            "right_width": 0,
            "active": "@1",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@0",
                    "index": "0",
                    "name": "busy",
                    "label": " 0:busy ",
                    "busy_activity_count": 1,
                    "waiting": False,
                },
                {
                    "id": "@1",
                    "index": "1",
                    "name": "wait",
                    "label": " 1:wait ▶ ",
                    "busy_activity_count": 2,
                    "agent_count": 2,
                    "synchronized": True,
                    "waiting": True,
                },
            ],
        }
        cached = render(
            {
                **payload,
                "live_active": True,
                "client_theme": True,
                "animation_option": "@tmux-window-wrap-animation-tick",
            },
            0,
        )
        self.tmux("set-option", "-t", self.session_id, "@cached-wait", cached)
        for scheme in ("light", "dark"):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
            for index in ("0", "1"):
                self.tmux("select-window", "-t", f"wrap:{index}")
                for tick in range(24):
                    with self.subTest(scheme=scheme, index=index, tick=tick):
                        self.tmux(
                            "set-option",
                            "-g",
                            "@tmux-window-wrap-animation-tick",
                            str(tick),
                        )
                        expanded = self.tmux(
                            "display-message",
                            "-p",
                            "-t",
                            self.session_id,
                            "#{E:@cached-wait}",
                        ).stdout.rstrip("\n")
                        expected = render(
                            {
                                **payload,
                                "active": f"@{index}",
                                "color_scheme": scheme,
                                "animation_tick": tick,
                            },
                            0,
                        )
                        self.assertEqual(expanded, expected)

        # Also verify static-tick (no animation_variable) + client_theme + live_active
        # resolves matching dark/light palettes for both waiting and normal windows.
        static_cached = render(
            {
                **payload,
                "live_active": True,
                "client_theme": True,
                "animation_tick": 3,
            },
            0,
        )
        self.tmux("set-option", "-t", self.session_id, "@cached-wait-static", static_cached)
        for scheme in ("light", "dark"):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
            for index in ("0", "1"):
                self.tmux("select-window", "-t", f"wrap:{index}")
                with self.subTest(static=True, scheme=scheme, index=index):
                    expanded = self.tmux(
                        "display-message",
                        "-p",
                        "-t",
                        self.session_id,
                        "#{E:@cached-wait-static}",
                    ).stdout.rstrip("\n")
                    expected = render(
                        {
                            **payload,
                            "active": f"@{index}",
                            "color_scheme": scheme,
                            "animation_tick": 3,
                        },
                        0,
                    )
                    self.assertEqual(expanded, expected)

    def test_runtime_waiting_qualification_matrix_and_layout_key(self):
        namespace = runpy.run_path(str(SCRIPT))
        load_payload = namespace["load_tmux_payload"]
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        arguments = namespace["argparse"].Namespace(
            session_id=self.session_id,
            socket_name=self.socket_name,
            width=80,
            left_width=4,
            right_width=5,
        )
        self.source_window_wrap_config(animate=False)
        pane_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()

        def window_state():
            payload = load_payload(arguments)
            return next(w for w in payload["windows"] if w["index"] == "1")

        def expanded_layout_key():
            return self.tmux(
                "display-message",
                "-p",
                "-t",
                self.session_id,
                "#{E:@tmux-window-wrap-layout-key}",
            ).stdout.strip()

        # Baseline: neither activity nor waiting set -> not red.
        self.assertFalse(window_state()["waiting"])
        self.assertNotIn("#[bg=red]", self.render_runtime(line=0, width=80))

        # 1. Waiting-only transition on an already-busy pane (same generation
        #    and active window) must invalidate @tmux-window-wrap-layout-key and
        #    round-trip cleanly when ONLY @tmux-window-wrap-waiting is cleared.
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        state_busy = window_state()
        self.assertFalse(state_busy["waiting"])
        self.assertEqual(state_busy["busy_activity_count"], 1)
        k_busy = expanded_layout_key()
        rendered_busy = self.render_runtime(line=0, width=80, animation_tick=0)
        self.assertEqual(rendered_busy.count("▓"), 1)
        self.assertIn("#[bg=blue]", rendered_busy)
        self.assertNotIn("#[bg=red]", rendered_busy)

        # Set ONLY @tmux-window-wrap-waiting -> key changes, tab turns red, ▓ count unchanged.
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-waiting", "sleep")
        k_wait = expanded_layout_key()
        self.assertNotEqual(k_wait, k_busy)
        state_wait = window_state()
        self.assertTrue(state_wait["waiting"])
        self.assertEqual(state_wait["busy_activity_count"], 1)
        rendered_active = self.render_runtime(line=0, width=80, animation_tick=0)
        self.assertEqual(rendered_active.count("▓"), 1)
        self.assertIn(
            f"#[range=window|1]#[fg=#{waiting_palettes['light']['active'][0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]1:手册 ",
            rendered_active,
        )

        # When another window is active, wrap:1 renders inactive soft red pill with ▓ outside.
        self.tmux("select-window", "-t", "wrap:0")
        rendered_inactive = self.render_runtime(line=0, width=80, animation_tick=0)
        self.assertIn(
            f"#[range=window|1]#[fg=#{waiting_palettes['light']['inactive'][0]}]▓"
            "#[bg=colour224]#[fg=colour88]1:手册#[default] #[norange]",
            rendered_inactive,
        )
        self.tmux("select-window", "-t", "wrap:1")

        # Clear ONLY @tmux-window-wrap-waiting -> key returns to k_busy, tab
        # returns to non-red with busy ▓ intact.
        self.tmux("set-option", "-p", "-u", "-t", pane_id, "@tmux-window-wrap-waiting")
        self.assertEqual(expanded_layout_key(), k_busy)
        state_restored = window_state()
        self.assertFalse(state_restored["waiting"])
        self.assertEqual(state_restored["busy_activity_count"], 1)
        rendered_restored = self.render_runtime(line=0, width=80, animation_tick=0)
        self.assertEqual(rendered_restored, rendered_busy)
        self.assertEqual(rendered_restored.count("▓"), 1)
        self.assertNotIn("#[bg=red]", rendered_restored)

        # 2. Orphan waiting without activity -> NOT waiting, NOT red.
        self.tmux("set-option", "-p", "-u", "-t", pane_id, "@tmux-window-wrap-activity")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-waiting", "sleep")
        self.assertFalse(window_state()["waiting"])
        rendered_orphan = self.render_runtime(line=0, width=80)
        self.assertNotIn("#[bg=red]", rendered_orphan)
        self.assertNotIn("#[bg=colour224]", rendered_orphan)
        self.assertNotIn("#[bg=colour52]", rendered_orphan)

        # 3. Mismatched command -> NOT waiting, NOT red.
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-waiting", "codex")
        self.assertFalse(window_state()["waiting"])
        rendered_mismatch = self.render_runtime(line=0, width=80)
        self.assertNotIn("#[bg=red]", rendered_mismatch)
        self.assertIn("#[bg=blue]", rendered_mismatch)

        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "codex")
        self.assertFalse(window_state()["waiting"])
        self.assertNotIn("#[bg=red]", self.render_runtime(line=0, width=80))

        # 4. pane_dead=1 with matching activity + waiting -> NOT waiting, NOT red.
        self.tmux("set-option", "-w", "-t", "wrap:1", "remain-on-exit", "on")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-waiting", "sleep")
        self.assertTrue(window_state()["waiting"])
        pane_pid = int(
            self.tmux("display-message", "-p", "-t", pane_id, "#{pane_pid}").stdout.strip()
        )
        os.kill(pane_pid, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.tmux("display-message", "-p", "-t", pane_id, "#{pane_dead}").stdout.strip() == "1":
                break
            time.sleep(0.01)
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", pane_id, "#{pane_dead}").stdout.strip(),
            "1",
        )
        self.assertFalse(window_state()["waiting"])
        rendered_dead = self.render_runtime(line=0, width=80)
        self.assertNotIn("#[bg=red]", rendered_dead)
        self.assertNotIn("#[bg=colour224]", rendered_dead)

        # 5. Adding a second live waiting pane in the same window qualifies it again.
        live_pane = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "wrap:1", *self.SLEEP_COMMAND,
        ).stdout.strip()
        self.wait_for_pane_command(live_pane, "sleep")
        self.assertFalse(window_state()["waiting"])
        self.tmux("set-option", "-p", "-t", live_pane, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", live_pane, "@tmux-window-wrap-waiting", "sleep")
        self.assertTrue(window_state()["waiting"])
        self.assertEqual(window_state()["busy_waiting"], [True])
        self.assertIn(
            f"#[range=window|1]#[fg=#{waiting_palettes['light']['active'][0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]",
            self.render_runtime(line=0, width=80, animation_tick=0),
        )

    def test_live_mixed_waiting_and_running_cache_invalidation_swap_and_frames(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        render = namespace["render"]
        waiting_palettes = namespace["DEFAULT_WAITING_ACTIVITY_PALETTES"]
        self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")
        self.source_window_wrap_config(animate=False)
        self.tmux("set-environment", "-gh", "TMUX_WINDOW_WRAP_ANIMATION_TICK", "12")

        p1 = self.tmux("display-message", "-p", "-t", "wrap:1", "#{pane_id}").stdout.strip()
        p2 = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "wrap:1", *self.SLEEP_COMMAND,
        ).stdout.strip()
        p3 = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "wrap:1", *self.SLEEP_COMMAND,
        ).stdout.strip()
        self.wait_for_pane_command("wrap:1", "sleep")

        # Pane 1: Claude ('c') busy; Pane 2: idle; Pane 3: Codex ('x') busy.
        for pane, tone in ((p1, "c"), (p3, "x")):
            self.tmux("set-option", "-p", "-t", pane, "@tmux-window-wrap-activity", "sleep")
            self.tmux("set-option", "-p", "-t", pane, "@aipane-ident-owner", "sleep")
            self.tmux("set-option", "-p", "-t", pane, "@aipane-ident-tone", tone)

        _, master_fd = self.attach_client(width=100, height=24)
        self.wait_for_client_count(1)
        self.wait_for_status_text(master_fd, "1:手册", timeout=3)

        def wait_converged(timeout=3.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self.drain_client_output(master_fd)
                eq = self.tmux(
                    "display-message", "-p", "-t", self.session_id,
                    "#{==:#{E:@tmux-window-wrap-layout-key},#{TMUX_WINDOW_WRAP_RENDER_KEY}}",
                ).stdout.strip()
                if eq == "1":
                    return
                time.sleep(0.03)
            self.fail("layout-key did not converge with TMUX_WINDOW_WRAP_RENDER_KEY")

        def expanded_layout_key():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-layout-key}",
            ).stdout.strip()

        def expanded_row0():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-row-0}",
            ).stdout.rstrip("\n")

        wait_converged()
        # Tick 12 with 2 busy panes (phases 0, 12) -> pane 1 at level 12 (peak), pane 3 at level 0 (trough).
        c_ramp = agent_tones.derive_oklab_ramp(agent_tones.DEFAULT_TONE_ANCHORS["c"][1], "dark")
        x_ramp = agent_tones.derive_oklab_ramp(agent_tones.DEFAULT_TONE_ANCHORS["x"][1], "dark")
        w_ramp = waiting_palettes["dark"]["inactive"]

        # 0-wait (w000): active blue pill + [Claude peak, Codex trough].
        k_w000 = expanded_layout_key()
        self.assertIn("_w000__", k_w000)
        self.assertIn(
            f"#[range=window|1]#[fg=#{c_ramp[12]}]▓#[fg=#{x_ramp[0]}]▓"
            "#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]1:手册 ",
            expanded_row0(),
        )

        # 1-wait (w100): pane 1 waiting -> red pill + [R3 red peak, Codex trough].
        self.tmux("set-option", "-p", "-t", p1, "@tmux-window-wrap-waiting", "sleep")
        k_w100 = expanded_layout_key()
        self.assertNotEqual(k_w100, k_w000)
        self.assertIn("_w100__", k_w100)
        self.tmux("refresh-client", "-S")
        wait_converged()
        self.assertIn(
            f"#[range=window|1]#[fg=#{w_ramp[12]}]▓#[fg=#{x_ramp[0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]1:手册 ",
            expanded_row0(),
        )

        # 2-wait (w101): pane 3 ALSO enters waiting -> layout-key MUST change, both ▓ red!
        self.tmux("set-option", "-p", "-t", p3, "@tmux-window-wrap-waiting", "sleep")
        k_w101 = expanded_layout_key()
        self.assertNotEqual(k_w101, k_w100)
        self.assertIn("_w101__", k_w101)
        self.tmux("refresh-client", "-S")
        wait_converged()
        self.assertIn(
            f"#[range=window|1]#[fg=#{w_ramp[12]}]▓#[fg=#{w_ramp[0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]1:手册 ",
            expanded_row0(),
        )

        # 2-wait -> 1-wait on pane 3 (w001): layout-key changes, [Claude peak, R3 red trough]!
        self.tmux("set-option", "-p", "-u", "-t", p1, "@tmux-window-wrap-waiting")
        k_w001 = expanded_layout_key()
        self.assertNotEqual(k_w001, k_w101)
        self.assertNotEqual(k_w001, k_w100)
        self.assertIn("_w001__", k_w001)
        self.tmux("refresh-client", "-S")
        wait_converged()
        self.assertIn(
            f"#[range=window|1]#[fg=#{c_ramp[12]}]▓#[fg=#{w_ramp[0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]1:手册 ",
            expanded_row0(),
        )

        # Direct swap of which pane is waiting (w001 -> w100, same busy count & same
        # window-level waiting=True): layout-key MUST change and flip the two ▓ colors!
        self.tmux("set-option", "-p", "-t", p1, "@tmux-window-wrap-waiting", "sleep")
        self.tmux("set-option", "-p", "-u", "-t", p3, "@tmux-window-wrap-waiting")
        k_swapped = expanded_layout_key()
        self.assertNotEqual(k_swapped, k_w001)
        self.assertEqual(k_swapped, k_w100)
        self.assertIn("_w100__", k_swapped)
        self.tmux("refresh-client", "-S")
        wait_converged()
        self.assertIn(
            f"#[range=window|1]#[fg=#{w_ramp[12]}]▓#[fg=#{x_ramp[0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]1:手册 ",
            expanded_row0(),
        )

        # Back to 0-wait (w000): returns cleanly to blue active pill + both brand ramps.
        self.tmux("set-option", "-p", "-u", "-t", p1, "@tmux-window-wrap-waiting")
        self.assertEqual(expanded_layout_key(), k_w000)
        self.tmux("refresh-client", "-S")
        wait_converged()
        self.assertIn(
            f"#[range=window|1]#[fg=#{c_ramp[12]}]▓#[fg=#{x_ramp[0]}]▓"
            "#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]1:手册 ",
            expanded_row0(),
        )

        # Restore mixed w100 for swap-pane alignment, tricky-name layout-key parser,
        # @aipane-status-slot-fresh, legacy WAITING_WINDOW_FORMAT, and depth checks.
        self.tmux("set-option", "-p", "-t", p1, "@tmux-window-wrap-waiting", "sleep")
        self.tmux("refresh-client", "-S")
        wait_converged()

        # Verify legacy WAITING_WINDOW_FORMAT alias expands accurately on live tmux.
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", namespace["WAITING_WINDOW_FORMAT"]).stdout.strip(),
            "1",
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:0", namespace["WAITING_WINDOW_FORMAT"]).stdout.strip(),
            "0",
        )

        # Real `tmux swap-pane`: tmux swaps visual pane_index while #{P:...} keeps
        # iterating in pane_id order; verify BUSY / TONES / WAITING stay positionally aligned.
        pre_swap_busy = self.tmux("display-message", "-p", "-t", "wrap:1", namespace["BUSY_PANES_FORMAT"]).stdout.strip()
        pre_swap_tones = self.tmux("display-message", "-p", "-t", "wrap:1", namespace["BUSY_PANE_TONES_FORMAT"]).stdout.strip()
        pre_swap_wait = self.tmux("display-message", "-p", "-t", "wrap:1", namespace["WAITING_PANES_TAGGED_FORMAT"]).stdout.strip()
        self.tmux("swap-pane", "-d", "-s", p1, "-t", p3)
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", namespace["BUSY_PANES_FORMAT"]).stdout.strip(),
            pre_swap_busy,
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", namespace["BUSY_PANE_TONES_FORMAT"]).stdout.strip(),
            pre_swap_tones,
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", namespace["WAITING_PANES_TAGGED_FORMAT"]).stdout.strip(),
            pre_swap_wait,
        )
        self.assertIn(
            f"#[range=window|1]#[fg=#{w_ramp[12]}]▓#[fg=#{x_ramp[0]}]▓"
            "#[bg=red]#[fg=colour231]#[bold]1:手册 ",
            expanded_row0(),
        )

        # Live tricky window name with '|', '__', quotes, and #{...} round-trips
        # cleanly through _parse_render_key_waiting_vectors on the real tmux layout-key.
        tricky_live = "a|b__c'\"#{window_id}手册"
        self.tmux("rename-window", "-t", "wrap:2", tricky_live.replace("#{", "##{"))
        live_key = expanded_layout_key()
        parsed_live = namespace["_parse_render_key_waiting_vectors"](live_key)
        w1_id = self.tmux("display-message", "-p", "-t", "wrap:1", "#{window_id}").stdout.strip()
        w2_id = self.tmux("display-message", "-p", "-t", "wrap:2", "#{window_id}").stdout.strip()
        self.assertIsNotNone(parsed_live)
        self.assertEqual(parsed_live[w1_id], "w100")
        self.assertEqual(parsed_live[w2_id], "w0")
        self.tmux("rename-window", "-t", "wrap:2", "c")
        self.tmux("refresh-client", "-S")
        wait_converged()

        # Verify @aipane-status-slot-fresh and depth <= 10 on live mixed-waiting row.
        workstation_text = (ROOT / "conf/tmux-workstation.conf").read_text(encoding="utf-8")
        slot_match = re.search(
            r"set -g @aipane-status-slot-fresh '([^']+)'", workstation_text
        )
        self.assertIsNotNone(slot_match)
        self.tmux("set-option", "-g", "@aipane-status-slot-fresh", slot_match.group(1))
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", "#{E:@aipane-status-slot-fresh}").stdout.strip(),
            "1",
        )
        raw_row0 = self.tmux(
            "show-options", "-qv", "-t", self.session_id, "@tmux-window-wrap-row-0",
        ).stdout.rstrip("\n")
        self.assertLessEqual(WindowWrapCliTests.maximum_tmux_format_depth(raw_row0), 10)

        # Verify cached live_active + client_theme matches direct render across all 24 ticks
        # x light/dark x active/inactive x brand/mono for a mixed [waiting(c), running(x)] window.
        for mode in ("brand", "mono"):
            payload = {
                "width": 100,
                "left_width": 0,
                "right_width": 0,
                "active": "@1",
                "activity_color_mode": mode,
                "activity_palettes": TEST_ACTIVITY_PALETTES,
                "windows": [
                    {
                        "id": "@0",
                        "index": "0",
                        "name": "idle",
                        "label": " 0:idle ",
                        "busy_activity_count": 0,
                    },
                    {
                        "id": "@1",
                        "index": "1",
                        "name": "mix",
                        "label": " 1:mix ▶ ",
                        "agent_count": 2,
                        "busy_activity_count": 2,
                        "busy_tones": ["c", "x"],
                        "busy_waiting": [True, False],
                        "synchronized": True,
                        "waiting": True,
                    },
                ],
            }
            cached = render(
                {
                    **payload,
                    "live_active": True,
                    "client_theme": True,
                    "animation_option": "@tmux-window-wrap-animation-tick",
                },
                0,
            )
            subprocess.run(
                ["tmux", "-L", self.socket_name, "source-file", "-"],
                input=shlex.join(["set-option", "-t", self.session_id, "@cached-mix", cached]) + "\n",
                text=True,
                capture_output=True,
                check=True,
            )
            for scheme in ("light", "dark"):
                self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
                for index in ("0", "1"):
                    self.tmux("select-window", "-t", f"wrap:{index}")
                    for tick in range(24):
                        with self.subTest(mode=mode, scheme=scheme, index=index, tick=tick):
                            self.tmux(
                                "set-option", "-g", "@tmux-window-wrap-animation-tick", str(tick),
                            )
                            expanded = self.tmux(
                                "display-message", "-p", "-t", self.session_id,
                                "#{E:@cached-mix}",
                            ).stdout.rstrip("\n")
                            expected = render(
                                {
                                    **payload,
                                    "active": f"@{index}",
                                    "color_scheme": scheme,
                                    "animation_tick": tick,
                                },
                                0,
                            )
                            self.assertEqual(expanded, expected)

    def test_sourcing_config_preserves_brand_tone_overrides(self):
        overrides = {
            "@tmux-window-wrap-activity-color-mode": "mono",
            "@aipane-tone-light-q": "112233",
            "@aipane-tone-dark-q": "445566",
            "@aipane-tone-dark-c": "AABBCC",
        }
        for option, value in overrides.items():
            self.tmux("set-option", "-g", option, value)

        self.source_window_wrap_config(animate=False)

        for option, value in overrides.items():
            self.assertEqual(
                self.tmux("show-options", "-g", "-v", option).stdout.strip(),
                value,
            )

    def test_live_brand_mode_active_slot_fresh_and_cached_frames_match_direct_render(self):
        namespace = runpy.run_path(str(SCRIPT))
        render = namespace["render"]
        # 1. Special window name in brand + active + live_active keeps @aipane-status-slot-fresh intact.
        name = "a,b}#{window_id}#[bg=red]'\"$HOME;set -g @oops 1"
        self.tmux("rename-window", "-t", "wrap:1", name.replace("#{", "##{"))
        win_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{window_id}",
        ).stdout.strip()
        pane_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-owner", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "q")
        self.tmux("set-environment", "-gh", "TMUX_WINDOW_WRAP_ANIMATION_TICK", "12")
        self.store_runtime_row(
            0,
            width=120,
            extra_arguments=(
                "--animation-variable",
                "TMUX_WINDOW_WRAP_ANIMATION_TICK",
                "--activity-color-mode",
                "brand",
            ),
        )
        raw_row = self.tmux(
            "show-options", "-qv", "-t", self.session_id, "@tmux-window-wrap-row-0",
        ).stdout.rstrip("\n")
        self.assertIn(f"#{{==:#{{window_id}},{win_id}}},#[range=window|1]", raw_row)
        self.assertLessEqual(WindowWrapCliTests.maximum_tmux_format_depth(raw_row), 10)

        workstation_text = (ROOT / "conf/tmux-workstation.conf").read_text(encoding="utf-8")
        slot_match = re.search(
            r"set -g @aipane-status-slot-fresh '([^']+)'", workstation_text
        )
        self.assertIsNotNone(slot_match)
        self.tmux("set-option", "-g", "@aipane-status-slot-fresh", slot_match.group(1))
        self.tmux(
            "set-option", "-g", "status-format[0]",
            "#{E:@tmux-window-wrap-row-0}",
        )
        self.assertEqual(
            self.tmux(
                "display-message", "-p", "-t", "wrap:1", "#{E:@aipane-status-slot-fresh}",
            ).stdout.strip(),
            "1",
        )
        escaped_literal = name.replace("#[", "##[")
        for scheme, expected_hex in (("dark", "B995F0"), ("light", "7450A8")):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
            self.tmux("select-window", "-t", "wrap:1")
            active_row = self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-row-0}",
            ).stdout
            self.assertIn(
                f"#[range=window|1]#[fg=#{expected_hex}]▓#[fg=blue]#[bg=blue]"
                f"#[fg=colour15]#[bold]1:{escaped_literal} #[bg=default]#[fg=blue]#[default]#[norange]",
                active_row,
            )
            self.assertNotIn("#{?", active_row)
        self.assertEqual(self.tmux("show-options", "-gqv", "@oops").stdout, "")

        # 2. Cached live_active + client_theme matches direct render across all 24 ticks & schemes
        # for 6 mixed brands + neutral + waiting sibling.
        payload = {
            "width": 120,
            "left_width": 0,
            "right_width": 0,
            "active": "@0",
            "activity_color_mode": "brand",
            "activity_palettes": TEST_ACTIVITY_PALETTES,
            "windows": [
                {
                    "id": "@0",
                    "index": "0",
                    "name": "mix",
                    "label": " 0:mix ",
                    "busy_activity_count": 6,
                    "busy_tones": ["a", "x", "k", "q", "m", "g"],
                    "waiting": False,
                },
                {
                    "id": "@1",
                    "index": "1",
                    "name": "neu",
                    "label": " 1:neu ",
                    "busy_activity_count": 1,
                    "busy_tones": ["n"],
                    "waiting": False,
                },
                {
                    "id": "@2",
                    "index": "2",
                    "name": "wait",
                    "label": " 2:wait ",
                    "busy_activity_count": 1,
                    "busy_tones": ["c"],
                    "waiting": True,
                },
            ],
        }
        cached = render(
            {
                **payload,
                "live_active": True,
                "client_theme": True,
                "animation_option": "@tmux-window-wrap-animation-tick",
            },
            0,
        )
        self.assertLessEqual(WindowWrapCliTests.maximum_tmux_format_depth(cached), 10)
        subprocess.run(
            ["tmux", "-L", self.socket_name, "source-file", "-"],
            input=shlex.join(["set-option", "-t", self.session_id, "@cached-brand", cached]) + "\n",
            text=True,
            capture_output=True,
            check=True,
        )
        for scheme in ("light", "dark"):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
            for index in ("0", "1", "2"):
                self.tmux("select-window", "-t", f"wrap:{index}")
                for tick in range(24):
                    with self.subTest(scheme=scheme, index=index, tick=tick):
                        self.tmux(
                            "set-option", "-g", "@tmux-window-wrap-animation-tick", str(tick),
                        )
                        expanded = self.tmux(
                            "display-message", "-p", "-t", self.session_id,
                            "#{E:@cached-brand}",
                        ).stdout.rstrip("\n")
                        expected = render(
                            {
                                **payload,
                                "active": f"@{index}",
                                "color_scheme": scheme,
                                "animation_tick": tick,
                            },
                            0,
                        )
                        self.assertEqual(expanded, expected)

        # Static-tick + client_theme + live_active also matches direct render in brand mode.
        static_cached = render(
            {
                **payload,
                "live_active": True,
                "client_theme": True,
                "animation_tick": 5,
            },
            0,
        )
        self.tmux("set-option", "-t", self.session_id, "@cached-brand-static", static_cached)
        for scheme in ("light", "dark"):
            self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
            for index in ("0", "1", "2"):
                self.tmux("select-window", "-t", f"wrap:{index}")
                with self.subTest(static=True, scheme=scheme, index=index):
                    expanded = self.tmux(
                        "display-message", "-p", "-t", self.session_id,
                        "#{E:@cached-brand-static}",
                    ).stdout.rstrip("\n")
                    expected = render(
                        {
                            **payload,
                            "active": f"@{index}",
                            "color_scheme": scheme,
                            "animation_tick": 5,
                        },
                        0,
                    )
                    self.assertEqual(expanded, expected)

    def test_runtime_brand_tones_idle_noop_busy_switch_mode_toggle_and_anchor_override(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import agent_tones

        namespace = runpy.run_path(str(SCRIPT))
        busy_tones_format = namespace["BUSY_PANE_TONES_FORMAT"]
        self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")
        self.source_window_wrap_config(animate=False)
        self.tmux("set-environment", "-gh", "TMUX_WINDOW_WRAP_ANIMATION_TICK", "12")

        pane_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-owner", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "a")

        _, master_fd = self.attach_client(width=100, height=24)
        self.wait_for_client_count(1)
        self.wait_for_active_label(master_fd, "1:手册", timeout=3)

        def wait_converged(timeout=3.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self.drain_client_output(master_fd)
                eq = self.tmux(
                    "display-message", "-p", "-t", self.session_id,
                    "#{==:#{E:@tmux-window-wrap-layout-key},#{TMUX_WINDOW_WRAP_RENDER_KEY}}",
                ).stdout.strip()
                if eq == "1":
                    return
                time.sleep(0.03)
            self.fail("layout-key did not converge with TMUX_WINDOW_WRAP_RENDER_KEY")

        def render_request_count():
            raw = self.tmux(
                "show-options", "-t", self.session_id, "-qv",
                "@tmux-window-wrap-render-request",
            ).stdout.strip()
            return int(raw) if raw.isdecimal() else 0

        def expanded_row0():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-row-0}",
            ).stdout.rstrip("\n")

        def expanded_layout_key():
            return self.tmux(
                "display-message", "-p", "-t", self.session_id,
                "#{E:@tmux-window-wrap-layout-key}",
            ).stdout.strip()

        def pane_tone_flags():
            return self.tmux(
                "display-message", "-p", "-t", "wrap:1", busy_tones_format,
            ).stdout.strip()

        wait_converged()

        # 1. Idle pane changing @aipane-ident-tone keeps BUSY_PANE_TONES_FORMAT == '0',
        #    keeps layout-key unchanged, and MUST NOT increment @tmux-window-wrap-render-request.
        self.assertEqual(pane_tone_flags(), "0")
        idle_key = expanded_layout_key()
        before_idle_req = render_request_count()
        for next_tone in ("q", "m", "k", "n"):
            self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", next_tone)
            self.tmux("refresh-client", "-S")
            self.assertEqual(pane_tone_flags(), "0")
            self.assertEqual(expanded_layout_key(), idle_key)
        time.sleep(0.25)
        self.drain_client_output(master_fd)
        self.assertEqual(
            render_request_count(),
            before_idle_req,
            "idle pane tone changes must not trigger statusline render requests",
        )

        # 2. Mark pane busy with tone 'q' -> BUSY_PANE_TONES_FORMAT == 'q', rerenders with
        #    Qwen dark peak (#B995F0) OUTSIDE bg=blue.
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "q")
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        self.assertEqual(pane_tone_flags(), "q")
        self.tmux("refresh-client", "-S")
        wait_converged()
        req_after_q = render_request_count()
        self.assertGreater(req_after_q, before_idle_req)
        row_q = expanded_row0()
        self.assertIn(
            "#[range=window|1]#[fg=#B995F0]▓#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]1:手册 ",
            row_q,
        )

        # Verify qualification edge cases while busy: stale owner / invalid tone -> 'n'.
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "z")
        self.assertEqual(pane_tone_flags(), "n")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "q")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-owner", "other")
        self.assertEqual(pane_tone_flags(), "n")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-owner", "sleep")

        # 3. Busy pane switches @aipane-ident-tone q -> k -> triggers immediate rerender
        #    and updates rendered colour to Kimi dark peak (#59CCC8).
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "k")
        self.tmux("refresh-client", "-S")
        wait_converged()
        req_after_k = render_request_count()
        self.assertGreater(req_after_k, req_after_q)
        row_k = expanded_row0()
        self.assertIn(
            "#[range=window|1]#[fg=#59CCC8]▓#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]1:手册 ",
            row_k,
        )

        # 4. Toggle @tmux-window-wrap-activity-color-mode brand -> mono -> brand:
        #    triggers immediate redraw without waiting for status-interval!
        self.tmux("set-option", "-g", "@tmux-window-wrap-activity-color-mode", "mono")
        wait_converged()
        req_after_mono = render_request_count()
        self.assertGreater(req_after_mono, req_after_k)
        row_mono = expanded_row0()
        self.assertIn(
            "#[range=window|1]#[fg=blue]#[bg=blue]#[fg=colour15]#[bold]"
            "#[fg=#222D39]▓#[fg=colour15]1:手册 ",
            row_mono,
        )

        self.tmux("set-option", "-g", "@tmux-window-wrap-activity-color-mode", "brand")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "q")
        wait_converged()
        req_after_brand = render_request_count()
        self.assertGreater(req_after_brand, req_after_mono)
        self.assertIn("#[range=window|1]#[fg=#B995F0]▓#[fg=blue]", expanded_row0())

        # 5. Override @aipane-tone-dark-q to valid custom hex -> immediate redraw & new colour.
        self.tmux("set-option", "-g", "@aipane-tone-dark-q", "FF66CC")
        wait_converged()
        req_after_custom = render_request_count()
        self.assertGreater(req_after_custom, req_after_brand)
        expected_custom = agent_tones.derive_oklab_ramp("FF66CC", "dark")[12]
        self.assertIn(f"#[range=window|1]#[fg=#{expected_custom}]▓#[fg=blue]", expanded_row0())

        # 6. Shell-unsafe malformed override in @aipane-tone-dark-q must not break shell
        #    quoting or fail rendering; falls back safely to default Qwen dark anchor B995F0.
        self.tmux("set-option", "-g", "@aipane-tone-dark-q", "bad 'hex'; echo oops")
        wait_converged()
        req_after_bad = render_request_count()
        self.assertGreater(req_after_bad, req_after_custom)
        self.assertIn("#[range=window|1]#[fg=#B995F0]▓#[fg=blue]", expanded_row0())
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", pane_id, "#{pane_in_mode}").stdout.strip(),
            "0",
        )

        # 7. Comma-containing malformed light override ('rgb(10,20,30)') must fall back ONLY
        #    on the light side without corrupting a valid sibling dark override ('112233').
        self.tmux("set-option", "-g", "@aipane-tone-light-q", "rgb(10,20,30)")
        self.tmux("set-option", "-g", "@aipane-tone-dark-q", "112233")
        wait_converged()
        normalized_comma = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-tone-anchors}",
        ).stdout.strip()
        self.assertIn("q:7450A8/112233", normalized_comma)
        expected_dark_112233 = agent_tones.derive_oklab_ramp("112233", "dark")[12]
        self.assertIn(
            f"#[range=window|1]#[fg=#{expected_dark_112233}]▓#[fg=blue]",
            expanded_row0(),
        )
        # Switch scheme to light and verify light side uses default Qwen light anchor 7450A8.
        self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "light")
        self.assertIn("#[range=window|1]#[fg=#7450A8]▓#[fg=blue]", expanded_row0())
        self.tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")

        # 8. Actual newline inside an anchor option or mode option must normalize away so
        #    layout-key and TMUX_WINDOW_WRAP_RENDER_KEY converge without thrashing.
        self.tmux("set-option", "-g", "@aipane-tone-dark-q", "112233\nfoo")
        self.tmux("set-option", "-g", "@tmux-window-wrap-activity-color-mode", "brand\nbar")
        wait_converged()
        lk_after_newline = expanded_layout_key()
        self.assertNotIn("\n", lk_after_newline)
        self.assertIn("|brand|", lk_after_newline)
        self.assertIn("q:7450A8/B995F0", lk_after_newline)
        self.assertIn("#[range=window|1]#[fg=#B995F0]▓#[fg=blue]", expanded_row0())
        req_after_newline = render_request_count()
        self.tmux("refresh-client", "-S")
        time.sleep(0.25)
        self.drain_client_output(master_fd)
        self.assertEqual(
            render_request_count(),
            req_after_newline,
            "newline in tone/mode option failed to converge and kept spawning renders",
        )

    def test_runtime_dead_remain_on_exit_pane_zeroes_busy_count_and_brand_tone(self):
        namespace = runpy.run_path(str(SCRIPT))
        busy_panes_format = namespace["BUSY_PANES_FORMAT"]
        busy_tones_format = namespace["BUSY_PANE_TONES_FORMAT"]
        load_payload = namespace["load_tmux_payload"]
        arguments = namespace["argparse"].Namespace(
            session_id=self.session_id,
            socket_name=self.socket_name,
            width=80,
            left_width=4,
            right_width=5,
            activity_color_mode="brand",
        )
        self.source_window_wrap_config(animate=False)
        self.tmux("set-option", "-w", "-t", "wrap:1", "remain-on-exit", "on")
        pane_id = self.tmux(
            "display-message", "-p", "-t", "wrap:1", "#{pane_id}",
        ).stdout.strip()
        self.tmux("set-option", "-p", "-t", pane_id, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-owner", "sleep")
        self.tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", "q")

        def window_state():
            payload = load_payload(arguments)
            return next(w for w in payload["windows"] if w["index"] == "1")

        # Live busy pane contributes busy count=1 and tone='q'.
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", busy_panes_format).stdout.strip(),
            "1",
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", busy_tones_format).stdout.strip(),
            "q",
        )
        before_state = window_state()
        self.assertEqual(before_state["busy_activity_count"], 1)
        self.assertEqual(before_state["busy_tones"], ["q"])
        key_before = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-layout-key}",
        ).stdout.strip()
        rendered_before = self.render_runtime(
            line=0,
            width=80,
            animation_tick=12,
            extra_arguments=("--color-scheme", "dark", "--activity-color-mode", "brand"),
        )
        self.assertIn("#[range=window|1]#[fg=#B995F0]▓#[fg=blue]", rendered_before)

        # Terminate process under remain-on-exit=on: pane stays retained and
        # pane_current_command can still read 'sleep', yet busy count & tone must zero out.
        pane_pid = int(
            self.tmux("display-message", "-p", "-t", pane_id, "#{pane_pid}").stdout.strip()
        )
        os.kill(pane_pid, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.tmux("display-message", "-p", "-t", pane_id, "#{pane_dead}").stdout.strip() == "1":
                break
            time.sleep(0.01)
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", pane_id, "#{pane_dead}").stdout.strip(),
            "1",
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", busy_panes_format).stdout.strip(),
            "0",
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", busy_tones_format).stdout.strip(),
            "0",
        )
        dead_state = window_state()
        self.assertEqual(dead_state["busy_activity_count"], 0)
        self.assertEqual(dead_state["busy_tones"], [])
        key_after = self.tmux(
            "display-message", "-p", "-t", self.session_id,
            "#{E:@tmux-window-wrap-layout-key}",
        ).stdout.strip()
        self.assertNotEqual(key_after, key_before)
        rendered_dead = self.render_runtime(
            line=0,
            width=80,
            animation_tick=12,
            extra_arguments=("--color-scheme", "dark", "--activity-color-mode", "brand"),
        )
        self.assertEqual(rendered_dead.count("▓"), 0)
        self.assertIn("#[range=window|1]#[fg=blue]#[bg=blue]#[fg=colour15]#[bold] 1:手册 ", rendered_dead)

        # Adding a second live busy pane alongside the retained dead pane counts only the live one.
        live_pane = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "wrap:1", *self.SLEEP_COMMAND,
        ).stdout.strip()
        self.wait_for_pane_command(live_pane, "sleep")
        self.tmux("set-option", "-p", "-t", live_pane, "@tmux-window-wrap-activity", "sleep")
        self.tmux("set-option", "-p", "-t", live_pane, "@aipane-ident-owner", "sleep")
        self.tmux("set-option", "-p", "-t", live_pane, "@aipane-ident-tone", "k")
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", busy_panes_format).stdout.strip(),
            "01",
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "wrap:1", busy_tones_format).stdout.strip(),
            "0k",
        )
        mixed_state = window_state()
        self.assertEqual(mixed_state["busy_activity_count"], 1)
        self.assertEqual(mixed_state["busy_tones"], ["k"])
        rendered_mixed = self.render_runtime(
            line=0,
            width=80,
            animation_tick=12,
            extra_arguments=("--color-scheme", "dark", "--activity-color-mode", "brand"),
        )
        self.assertEqual(rendered_mixed.count("▓"), 1)
        self.assertIn("#[range=window|1]#[fg=#59CCC8]▓#[fg=blue]", rendered_mixed)


class PowerAndBackoffUnitTests(unittest.TestCase):
    def test_effective_animation_schedule_preserves_symmetric_extremes(self):
        ns = runpy.run_path(str(SCRIPT))
        sched = ns["effective_animation_schedule"]
        next_tick = ns["next_animation_tick"]
        seq = ns["ACTIVITY_LEVEL_SEQUENCE"]

        self.assertEqual(sched(10, "ac", battery_fps=4, low_power_fps=1), (10.0, 1))
        self.assertEqual(sched(10, "battery", battery_fps=4, low_power_fps=1), (4.0, 2))
        self.assertEqual(sched(10, "low_power", battery_fps=4, low_power_fps=1), (1.0, 12))
        self.assertEqual(sched(10, "low_power", battery_fps=4, low_power_fps=0), (0.0, 1))

        # Every chosen stride must visit both dimmest (0) and brightest (12) levels.
        for mode, b_fps, l_fps in (
            ("ac", 4, 1),
            ("battery", 4, 1),
            ("battery", 3, 1),
            ("low_power", 4, 1),
        ):
            eff_fps, stride = sched(10, mode, battery_fps=b_fps, low_power_fps=l_fps)
            self.assertGreater(eff_fps, 0)
            t = None
            levels = set()
            for _ in range(24):
                t = next_tick(t, stride)
                levels.add(seq[t])
            self.assertIn(0, levels)
            self.assertIn(12, levels)

    def test_layout_depends_on_active_distinguishes_clipped_and_wide_indent(self):
        ns = runpy.run_path(str(SCRIPT))
        depends = ns["layout_depends_on_active"]
        unclipped = {
            "width": 100, "left_width": 4, "right_width": 0, "active": "@1",
            "windows": [
                {"id": f"@{i}", "index": str(i), "name": f"w{i}", "label": f" {i}:w{i} "}
                for i in range(1, 15)
            ],
        }
        self.assertFalse(depends(unclipped))

        clipped = {
            "width": 40, "left_width": 4, "right_width": 0, "active": "@1",
            "windows": [
                {"id": f"@{i}", "index": str(i), "name": f"window{i}", "label": f" {i}:window{i} "}
                for i in range(1, 20)
            ],
        }
        self.assertTrue(depends(clipped))

        wide_indent = {
            "width": 20, "left_width": 10, "right_width": 0, "active": "@1",
            "windows": [
                {"id": "@1", "index": "1", "name": "short", "label": " 1:short "},
                {"id": "@2", "index": "2", "name": "verywidewindow", "label": " 2:verywidewindow "},
            ],
        }
        self.assertTrue(depends(wide_indent))

    def test_animator_pauses_when_screen_locked_and_adapts_battery_fps(self):
        ns = runpy.run_path(str(SCRIPT))
        g = ns["animate_status"].__globals__
        log = mock.Mock(context={"owner": "owner"})
        ticks = []
        locked = {"value": False}
        power = {"mode": "battery"}

        class FakeTime:
            now = 0.0

            @classmethod
            def monotonic(cls):
                return cls.now

            @classmethod
            def sleep(cls, seconds):
                cls.now += max(seconds, 0.01)

        def run_tmux(_socket, *arguments):
            if "TMUX_WINDOW_WRAP_ANIMATION_TICK" in arguments:
                ticks.append((
                    round(FakeTime.now, 2),
                    int(arguments[arguments.index("TMUX_WINDOW_WRAP_ANIMATION_TICK") + 1]),
                ))

        def probe(_socket, log=None):
            if FakeTime.now >= 6.0 and FakeTime.now < 10.0:
                locked["value"] = True
            else:
                locked["value"] = False
            if FakeTime.now >= 13.0:
                return ("successor", True)
            return ("owner", True)

        g["time"] = FakeTime
        g["run_tmux"] = run_tmux
        g["animation_probe"] = probe
        g["animation_has_focused_client"] = lambda _socket: True
        g["refresh_agent_presence"] = lambda _socket: False
        g["detect_color_scheme"] = lambda: "light"
        g["invalidate_cache"] = mock.Mock()
        g["screen_is_locked"] = lambda: locked["value"]
        g["detect_power_mode"] = lambda: power["mode"]

        reason = ns["animate_status"](
            "test", 10, log=log, battery_fps=4, low_power_fps=1,
        )
        self.assertEqual(reason, "superseded")
        # Battery 4 FPS uses stride 2 -> ~24 ticks in 0..6s, ZERO ticks during locked 7..10s, resumes after 10s.
        pre_lock = [t for ts, t in ticks if ts < 6.0]
        during_lock = [t for ts, t in ticks if 8.0 < ts < 10.0]
        post_lock = [t for ts, t in ticks if ts >= 10.0]
        self.assertGreaterEqual(len(pre_lock), 18)
        self.assertLessEqual(len(pre_lock), 28)
        self.assertTrue(all((b - a) % 24 == 2 for a, b in zip(pre_lock, pre_lock[1:])))
        self.assertEqual(during_lock, [])
        self.assertGreater(len(post_lock), 5)

    def test_animator_idle_probe_backs_off_and_skips_os_theme_when_clients_report_theme(self):
        ns = runpy.run_path(str(SCRIPT))
        g = ns["animate_status"].__globals__
        from agent_activity import ActivityReconcileResult, ListedPaneActivity, PaneActivity

        owner = {}
        probe_times = []
        theme_calls = []

        class FakeTime:
            now = 0.0

            @classmethod
            def monotonic(cls):
                return cls.now

            @classmethod
            def sleep(cls, seconds):
                cls.now += max(seconds, 0.01)

        def run_tmux(_socket, *arguments, input=None):
            if arguments[:3] == ("set-environment", "-g", "TMUX_WINDOW_WRAP_ANIMATOR_OWNER"):
                owner["value"] = arguments[-1]
            return subprocess.CompletedProcess(["tmux", *arguments], 0, stdout="", stderr="")

        pane = PaneActivity(pane_id="%1", current_command="zsh", pane_pid="100")

        class FakeController:
            def reconcile(self):
                probe_times.append(round(FakeTime.now, 2))
                return ActivityReconcileResult(
                    owner=owner["value"] if FakeTime.now < 25.0 else "successor",
                    busy=False,
                    changed=False,
                    panes=(ListedPaneActivity(attached=True, pane=pane, agent_marker=""),),
                    process_snapshot=None,
                    client_animation_ready=False,
                    clients_need_os_theme=False,
                )

        def spy_scheme():
            theme_calls.append(round(FakeTime.now, 2))
            return "light"

        g["time"] = FakeTime
        g["run_tmux"] = run_tmux
        g["activity_controller"] = lambda _socket: FakeController()
        g["refresh_agent_presence"] = lambda _socket, **_kw: False
        g["detect_color_scheme"] = spy_scheme
        g["invalidate_cache"] = mock.Mock()

        self.assertEqual(ns["animate_status"]("test", 10), "superseded")
        # After 10s steady idle, probe gaps widen from 1s to 5s.
        late_gaps = [
            b - a for a, b in zip(probe_times, probe_times[1:]) if a >= 10.0
        ]
        self.assertTrue(late_gaps, f"no post-backoff probes in {probe_times}")
        self.assertTrue(
            all(gap >= 4.9 for gap in late_gaps),
            f"expected 5s idle backoff gaps, got {probe_times}",
        )
        # Only the initial startup theme probe runs when clients_need_os_theme is False.
        self.assertEqual(len(theme_calls), 1, f"unexpected theme probes: {theme_calls}")


class ClaudeBgWakeWatcherTests(unittest.TestCase):
    @staticmethod
    def _load_namespace():
        return runpy.run_path(str(SCRIPT))

    def _assert_wakes(
        self,
        watcher,
        action,
        *,
        delay=0.015,
        timeout=2.0,
        coalesce_seconds=None,
    ):
        finished = threading.Event()
        errors = []

        def _worker():
            try:
                time.sleep(delay)
                action()
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        try:
            kwargs = (
                {}
                if coalesce_seconds is None
                else {"coalesce_seconds": coalesce_seconds}
            )
            woke = watcher.wait(timeout, **kwargs)
        finally:
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive(), "trigger thread did not finish")
        self.assertTrue(finished.is_set(), "trigger thread did not complete")
        if errors:
            raise errors[0]
        self.assertTrue(woke, "watcher did not wake on filesystem event")

    def test_wakes_within_100ms_on_attach_journal_create_and_delete(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            (claude_dir / "sessions").mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }
            journal_file = attach_dir / "gesture-1.json"

            with watcher_cls(env) as watcher:
                self.assertEqual(watcher.using_kqueue, hasattr(select, "kqueue"))
                self.assertFalse(watcher.wait(0.03))

                self._assert_wakes(
                    watcher,
                    lambda: journal_file.write_text('{"pid": 1234}', encoding="utf-8"),
                )
                self.assertFalse(watcher.wait(0.03))

                self._assert_wakes(watcher, journal_file.unlink)
                self.assertFalse(watcher.wait(0.03))

    def test_wakes_within_100ms_on_bg_worker_in_place_and_atomic_replace(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            (claude_dir / "daemon" / "attach-journal").mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            worker_path = sessions_dir / "4242.json"
            worker_path.write_text(
                json.dumps(
                    {
                        "pid": 4242,
                        "kind": "bg",
                        "jobId": "5058f58b",
                        "status": "busy",
                        "statusUpdatedAt": 1000,
                    }
                ),
                encoding="utf-8",
            )
            spare_path = sessions_dir / "4243.json"
            spare_path.write_text(
                json.dumps(
                    {
                        "pid": 4243,
                        "kind": "bg",
                        "jobId": "ae6bd05f",
                        "spare": True,
                        "status": "idle",
                    }
                ),
                encoding="utf-8",
            )
            interactive_path = sessions_dir / "4244.json"
            interactive_path.write_text(
                json.dumps(
                    {
                        "pid": 4244,
                        "tmux": "0:@1.%1",
                        "status": "idle",
                    }
                ),
                encoding="utf-8",
            )

            with watcher_cls(env, process_exists=lambda _pid: True) as watcher:
                if watcher.using_kqueue:
                    self.assertIn(worker_path, watcher.watched_paths)
                    self.assertNotIn(spare_path, watcher.watched_paths)
                    self.assertNotIn(interactive_path, watcher.watched_paths)

                # In-place modification (truncate + write)
                def write_in_place():
                    with open(worker_path, "w", encoding="utf-8") as handle:
                        json.dump(
                            {
                                "pid": 4242,
                                "kind": "bg",
                                "jobId": "5058f58b",
                                "status": "waiting",
                                "statusUpdatedAt": 2000,
                            },
                            handle,
                        )

                self._assert_wakes(watcher, write_in_place)

                # Atomic rename replacement
                def atomic_replace():
                    tmp = sessions_dir / ".4242.json.tmp"
                    tmp.write_text(
                        json.dumps(
                            {
                                "pid": 4242,
                                "kind": "bg",
                                "jobId": "5058f58b",
                                "status": "idle",
                                "statusUpdatedAt": 3000,
                            }
                        ),
                        encoding="utf-8",
                    )
                    os.replace(tmp, worker_path)

                self._assert_wakes(watcher, atomic_replace)

                # Subsequent in-place write on the NEW inode must still wake.
                self._assert_wakes(watcher, write_in_place)

    def test_wakes_within_100ms_on_claude_bg_wake_file_events(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            (claude_dir / "sessions").mkdir(parents=True)
            (claude_dir / "daemon" / "attach-journal").mkdir(parents=True)
            state_home = root / "state"
            aipane_state = state_home / "aipane"
            aipane_state.mkdir(parents=True)
            wake_path = aipane_state / "claude-bg-wake"
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            with watcher_cls(env) as watcher:
                self.assertEqual(watcher.wake_path, wake_path)

                # Unrelated file creation in ~/.local/state/aipane must not wake.
                unrelated = aipane_state / "unrelated.tmp"
                unrelated_done = threading.Event()

                def write_unrelated():
                    try:
                        time.sleep(0.01)
                        unrelated.write_text("noise\n", encoding="utf-8")
                    finally:
                        unrelated_done.set()

                thread = threading.Thread(target=write_unrelated, daemon=True)
                thread.start()
                try:
                    self.assertFalse(watcher.wait(0.05))
                finally:
                    thread.join(timeout=1.0)
                self.assertTrue(unrelated_done.is_set())

                # Initial creation of claude-bg-wake wakes immediately.
                self._assert_wakes(
                    watcher, lambda: wake_path.write_text("1\n", encoding="utf-8")
                )
                if watcher.using_kqueue:
                    self.assertIn(wake_path, watcher.watched_paths)
                    self.assertNotIn(aipane_state, watcher.watched_paths)

                # In-place write wakes immediately.
                self._assert_wakes(
                    watcher, lambda: wake_path.write_text("2\n", encoding="utf-8")
                )

                # Touch (mtime/attrib update only) wakes immediately.
                self._assert_wakes(watcher, lambda: os.utime(wake_path, None))

                # Atomic replace + subsequent touch both wake immediately.
                def atomic_replace():
                    tmp = aipane_state / ".claude-bg-wake.tmp"
                    tmp.write_text("3\n", encoding="utf-8")
                    os.replace(tmp, wake_path)

                self._assert_wakes(watcher, atomic_replace)
                self._assert_wakes(watcher, lambda: os.utime(wake_path, None))

    def test_lazy_attach_journal_creation_and_refresh_watches(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            (claude_dir / "sessions").mkdir(parents=True)
            daemon_dir = claude_dir / "daemon"
            daemon_dir.mkdir(parents=True)
            attach_dir = daemon_dir / "attach-journal"
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            with watcher_cls(env) as watcher:
                if watcher.using_kqueue:
                    self.assertIn(daemon_dir, watcher.watched_paths)
                    self.assertNotIn(attach_dir, watcher.watched_paths)

                attach_dir.mkdir()
                watcher.refresh_watches()
                if watcher.using_kqueue:
                    self.assertIn(attach_dir, watcher.watched_paths)
                    self.assertNotIn(daemon_dir, watcher.watched_paths)

                self._assert_wakes(
                    watcher,
                    lambda: (attach_dir / "g-lazy.json").write_text(
                        '{"pid": 555}', encoding="utf-8"
                    ),
                )

        # Also cover two-level lazy creation when neither daemon/ nor attach-journal/ exists.
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            claude_dir.mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            state_home = root / "state"
            state_home.mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            def create_nested_attach():
                attach_dir.mkdir(parents=True, exist_ok=True)
                (attach_dir / "g-nested.json").write_text(
                    '{"pid": 777}', encoding="utf-8"
                )

            with watcher_cls(env) as watcher:
                self._assert_wakes(watcher, create_nested_attach)
                if watcher.using_kqueue:
                    self.assertIn(attach_dir, watcher.watched_paths)

    def test_coalescing_merges_burst_events_and_close_releases_all_fds(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            wake_path = state_home / "aipane" / "claude-bg-wake"
            wake_path.write_text("0\n", encoding="utf-8")
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            worker_paths = []
            for idx in range(4):
                pid = 7000 + idx
                p = sessions_dir / f"{pid}.json"
                p.write_text(
                    json.dumps(
                        {
                            "pid": pid,
                            "kind": "bg",
                            "jobId": f"job0000{idx}",
                            "status": "busy",
                            "statusUpdatedAt": 1000 + idx,
                        }
                    ),
                    encoding="utf-8",
                )
                worker_paths.append(p)

            watcher = watcher_cls(
                env,
                max_worker_watches=2,
                process_exists=lambda _pid: True,
            )
            try:
                if watcher.using_kqueue:
                    watched_workers = [
                        p for p in worker_paths if p in watcher.watched_paths
                    ]
                    self.assertEqual(len(watched_workers), 2)
                    # Most recently updated workers are prioritized under the cap.
                    self.assertIn(worker_paths[3], watched_workers)
                    self.assertIn(worker_paths[2], watched_workers)

                opened_fds = list(watcher._by_fd.keys())
                kq_fd = watcher._kq.fileno() if watcher._kq is not None else None

                # Deliver event 1 to enter coalescing, then emit events 2 & 3
                # deterministically before the coalesce drain finishes so CI
                # thread jitter cannot push the burst past the 30ms window.
                in_coalesce = threading.Event()
                burst_done = threading.Event()
                burst_errors = []

                def burst():
                    try:
                        time.sleep(0.015)
                        wake_path.write_text("1\n", encoding="utf-8")
                        if watcher.using_kqueue:
                            if not in_coalesce.wait(timeout=2.0):
                                raise AssertionError("coalescer was not entered")
                        worker_paths[3].write_text(
                            json.dumps(
                                {
                                    "pid": 7003,
                                    "kind": "bg",
                                    "jobId": "job00003",
                                    "status": "idle",
                                    "statusUpdatedAt": 2000,
                                }
                            ),
                            encoding="utf-8",
                        )
                        (attach_dir / "g-burst.json").write_text(
                            '{"pid": 111}', encoding="utf-8"
                        )
                    except BaseException as exc:
                        burst_errors.append(exc)
                    finally:
                        burst_done.set()

                orig_coalesce = watcher._coalesce_kqueue

                def synced_coalesce(deadline, coalesce_seconds):
                    in_coalesce.set()
                    self.assertTrue(burst_done.wait(timeout=2.0))
                    return orig_coalesce(deadline, coalesce_seconds)

                if watcher.using_kqueue:
                    watcher._coalesce_kqueue = synced_coalesce

                thread = threading.Thread(target=burst, daemon=True)
                thread.start()
                try:
                    woke = watcher.wait(2.0, coalesce_seconds=0.03)
                finally:
                    watcher._coalesce_kqueue = orig_coalesce
                    thread.join(timeout=2.0)
                self.assertFalse(thread.is_alive())
                self.assertTrue(burst_done.is_set())
                if burst_errors:
                    raise burst_errors[0]
                self.assertTrue(woke)
                # All 3 burst events were drained into one wakeup (no leftover spin).
                self.assertFalse(watcher.wait(0.04))

                # A new write after wait() returns must wake normally.
                self._assert_wakes(
                    watcher, lambda: wake_path.write_text("2\n", encoding="utf-8")
                )
                self.assertFalse(watcher.wait(0.04))
            finally:
                watcher.close()

            # Idempotent close & zero leaked descriptors.
            watcher.close()
            self.assertEqual(watcher.watched_fd_count, 0)
            self.assertFalse(watcher.using_kqueue)
            for fd in opened_fds:
                with self.assertRaises(OSError):
                    os.fstat(fd)
            if kq_fd is not None:
                with self.assertRaises(OSError):
                    os.fstat(kq_fd)

    def test_portable_non_kqueue_fallback_wakes_without_kqueue(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            (claude_dir / "sessions").mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            wake_path = state_home / "aipane" / "claude-bg-wake"
            wake_path.write_text("0\n", encoding="utf-8")
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            with watcher_cls(
                env, use_kqueue=False, fallback_poll_interval=0.015
            ) as watcher:
                self.assertFalse(watcher.using_kqueue)
                self.assertEqual(watcher.watched_fd_count, 0)
                self.assertFalse(watcher.wait(0.03))

                self._assert_wakes(
                    watcher,
                    lambda: (attach_dir / "g-linux.json").write_text(
                        '{"pid": 1}', encoding="utf-8"
                    ),
                    delay=0.01,
                    coalesce_seconds=0.015,
                )
                self.assertFalse(watcher.wait(0.03))

                self._assert_wakes(
                    watcher,
                    lambda: wake_path.write_text("12345\n", encoding="utf-8"),
                    delay=0.01,
                    coalesce_seconds=0.015,
                )
                self.assertFalse(watcher.wait(0.03))

    def test_animate_status_wakes_immediately_from_idle_backoff_on_claude_bg_event(self):
        ns = self._load_namespace()
        g = ns["animate_status"].__globals__
        from agent_activity import (
            ActivityReconcileResult,
            ListedPaneActivity,
            PaneActivity,
        )

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            (claude_dir / "sessions").mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            wake_path = state_home / "aipane" / "claude-bg-wake"
            wake_path.write_text("0\n", encoding="utf-8")

            owner = {}
            probe_times = []
            first_probe_done = threading.Event()
            second_probe_done = threading.Event()
            created_watchers = []
            orig_watcher_cls = g["ClaudeBgWakeWatcher"]

            class TrackingWatcher(orig_watcher_cls):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    created_watchers.append(self)

            def fake_run_tmux(_socket, *arguments, input=None):
                if arguments[:3] == (
                    "set-environment",
                    "-g",
                    "TMUX_WINDOW_WRAP_ANIMATOR_OWNER",
                ):
                    owner["value"] = arguments[-1]
                return subprocess.CompletedProcess(
                    ["tmux", *arguments], 0, stdout="", stderr=""
                )

            pane = PaneActivity(pane_id="%1", current_command="2.1.341", pane_pid="100")

            class FakeController:
                def reconcile(self):
                    probe_times.append(time.monotonic())
                    count = len(probe_times)
                    if count == 1:
                        first_probe_done.set()
                    elif count == 2:
                        second_probe_done.set()
                    return ActivityReconcileResult(
                        owner=owner["value"] if count < 3 else "successor",
                        busy=False,
                        changed=False,
                        panes=(
                            ListedPaneActivity(
                                attached=True, pane=pane, agent_marker=""
                            ),
                        ),
                        process_snapshot=None,
                        client_animation_ready=False,
                        clients_need_os_theme=False,
                    )

            g["IDLE_PROBE_BACKOFF_DELAY"] = 0.0
            g["ACTIVITY_PROBE_INTERVAL"] = 5.0
            g["IDLE_ACTIVITY_PROBE_INTERVAL"] = 5.0
            g["THEME_PROBE_INTERVAL"] = 30.0
            g["ClaudeBgWakeWatcher"] = TrackingWatcher
            g["run_tmux"] = fake_run_tmux
            g["activity_controller"] = lambda _socket: FakeController()
            g["refresh_agent_presence"] = lambda _socket, **_kw: False
            g["detect_color_scheme"] = lambda: "light"
            g["invalidate_cache"] = mock.Mock()

            event_times = {}

            def drive_events():
                if not first_probe_done.wait(timeout=2.0):
                    return
                time.sleep(0.03)
                event_times["attach"] = time.monotonic()
                (attach_dir / "g-live.json").write_text(
                    '{"pid": 100}', encoding="utf-8"
                )
                if not second_probe_done.wait(timeout=2.0):
                    return
                time.sleep(0.03)
                event_times["wake"] = time.monotonic()
                wake_path.write_text("1\n", encoding="utf-8")

            driver = threading.Thread(target=drive_events, daemon=True)
            with mock.patch.dict(
                os.environ,
                {
                    "CLAUDE_CONFIG_DIR": str(claude_dir),
                    "XDG_STATE_HOME": str(state_home),
                },
            ):
                driver.start()
                try:
                    started = time.monotonic()
                    reason = ns["animate_status"]("test", 10)
                    total_elapsed = time.monotonic() - started
                finally:
                    driver.join(timeout=2.0)

            self.assertEqual(reason, "superseded")
            self.assertEqual(len(probe_times), 3)
            self.assertIn("attach", event_times)
            self.assertIn("wake", event_times)
            # Both events must wake well before the 5s idle backoff.
            self.assertLess(probe_times[1] - event_times["attach"], 1.5)
            self.assertLess(probe_times[2] - event_times["wake"], 1.5)
            self.assertLess(total_elapsed, 3.0)
            # Owned watcher must be closed automatically on exit.
            self.assertEqual(len(created_watchers), 1)
            self.assertEqual(created_watchers[0].watched_fd_count, 0)
            self.assertFalse(created_watchers[0].using_kqueue)

    def test_kqueue_preserves_live_worker_watch_across_transient_json_truncate(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            (claude_dir / "daemon" / "attach-journal").mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            worker_path = sessions_dir / "4242.json"
            worker_path.write_text(
                json.dumps(
                    {
                        "pid": 4242,
                        "kind": "bg",
                        "jobId": "5058f58b",
                        "status": "busy",
                        "statusUpdatedAt": 1000,
                    }
                ),
                encoding="utf-8",
            )
            alive = {4242}

            with watcher_cls(env, process_exists=lambda pid: pid in alive) as watcher:
                if watcher.using_kqueue:
                    self.assertIn(worker_path, watcher.watched_paths)
                    initial_fd = watcher._by_path[worker_path].fd

                # Truncate in-place to empty string, drain wake, and refresh_watches().
                with open(worker_path, "w", encoding="utf-8"):
                    pass
                self.assertTrue(watcher.wait(0.2, coalesce_seconds=0.0))
                watcher.refresh_watches()
                if watcher.using_kqueue:
                    self.assertIn(worker_path, watcher.watched_paths)
                    self.assertEqual(watcher._by_path[worker_path].fd, initial_fd)

                # Partial mid-write JSON must also preserve the live worker watch.
                with open(worker_path, "w", encoding="utf-8") as handle:
                    handle.write('{"pid": 4242, "kind": "bg", "status":')
                self.assertTrue(watcher.wait(0.2, coalesce_seconds=0.0))
                watcher.refresh_watches()
                if watcher.using_kqueue:
                    self.assertIn(worker_path, watcher.watched_paths)
                    self.assertEqual(watcher._by_path[worker_path].fd, initial_fd)

                # Follow-up valid "waiting" payload on the same inode wakes in <100ms.
                def write_waiting():
                    with open(worker_path, "w", encoding="utf-8") as handle:
                        json.dump(
                            {
                                "pid": 4242,
                                "kind": "bg",
                                "jobId": "5058f58b",
                                "status": "waiting",
                                "statusUpdatedAt": 2000,
                            },
                            handle,
                        )

                self._assert_wakes(watcher, write_waiting)

                # Cleanly evict once the file parses as non-bg or the process dies.
                worker_path.write_text(
                    json.dumps({"pid": 4242, "tmux": "0:@1.%1", "status": "idle"}),
                    encoding="utf-8",
                )
                watcher.refresh_watches()
                if watcher.using_kqueue:
                    self.assertNotIn(worker_path, watcher.watched_paths)

                write_waiting()
                watcher.refresh_watches()
                if watcher.using_kqueue:
                    self.assertIn(worker_path, watcher.watched_paths)

                alive.clear()
                with open(worker_path, "w", encoding="utf-8"):
                    pass
                watcher.refresh_watches()
                if watcher.using_kqueue:
                    self.assertNotIn(worker_path, watcher.watched_paths)

    def test_polling_fallback_preserves_wake_across_refresh_watches_preserve_wake(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            (claude_dir / "daemon" / "attach-journal").mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            worker_path = sessions_dir / "4242.json"
            worker_path.write_text(
                json.dumps(
                    {
                        "pid": 4242,
                        "kind": "bg",
                        "jobId": "5058f58b",
                        "status": "idle",
                        "statusUpdatedAt": 1000,
                    }
                ),
                encoding="utf-8",
            )

            with watcher_cls(
                env,
                use_kqueue=False,
                process_exists=lambda _pid: True,
                fallback_poll_interval=0.015,
            ) as watcher:
                watcher.refresh_watches()
                self.assertFalse(watcher.wait(0))

                # Change occurs after reconcile() read idle, before refresh_watches(preserve_wake=True).
                worker_path.write_text(
                    json.dumps(
                        {
                            "pid": 4242,
                            "kind": "bg",
                            "jobId": "5058f58b",
                            "status": "waiting",
                            "statusUpdatedAt": 2000,
                        }
                    ),
                    encoding="utf-8",
                )
                watcher.refresh_watches(preserve_wake=True)
                self.assertTrue(watcher.wait(0))
                # Once delivered, no spurious follow-up wakeup occurs.
                self.assertFalse(watcher.wait(0))

                # Unchanged refresh_watches(preserve_wake=True) does not spuriously wake.
                watcher.refresh_watches(preserve_wake=True)
                self.assertFalse(watcher.wait(0))

                # Explicit baseline refresh (preserve_wake=False) clears prior changes.
                worker_path.write_text(
                    json.dumps(
                        {
                            "pid": 4242,
                            "kind": "bg",
                            "jobId": "5058f58b",
                            "status": "busy",
                            "statusUpdatedAt": 3000,
                        }
                    ),
                    encoding="utf-8",
                )
                watcher.refresh_watches()
                self.assertFalse(watcher.wait(0))

    def test_first_time_discovery_watches_mid_write_roster_worker_session(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            daemon_dir = claude_dir / "daemon"
            (daemon_dir / "attach-journal").mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            empty_worker = sessions_dir / "5151.json"
            empty_worker.write_text("", encoding="utf-8")
            partial_worker = sessions_dir / "5152.json"
            partial_worker.write_text('{"pid": 5152, "kind": "bg"', encoding="utf-8")
            spare_worker = sessions_dir / "5153.json"
            spare_worker.write_text("", encoding="utf-8")
            dead_worker = sessions_dir / "5154.json"
            dead_worker.write_text("", encoding="utf-8")

            roster_path = daemon_dir / "roster.json"
            roster_doc = {
                "workers": {
                    "job05151": {
                        "replPid": 5151,
                        "dispatch": {"source": "fleet"},
                    },
                    "job05152": {
                        "pid": 5152,
                        "dispatch": {"source": "fleet"},
                    },
                    "job05153": {
                        "replPid": 5153,
                        "dispatch": {"source": "spare"},
                    },
                    "job05154": {
                        "replPid": 5154,
                        "dispatch": {"source": "fleet"},
                    },
                }
            }
            roster_path.write_text(json.dumps(roster_doc), encoding="utf-8")
            alive = {5151, 5152, 5153, 5155}

            with watcher_cls(env, process_exists=lambda pid: pid in alive) as watcher:
                if watcher.using_kqueue:
                    self.assertIn(empty_worker, watcher.watched_paths)
                    self.assertIn(partial_worker, watcher.watched_paths)
                    self.assertNotIn(spare_worker, watcher.watched_paths)
                    self.assertNotIn(dead_worker, watcher.watched_paths)

                # Subsequent in-place write of valid "waiting" JSON wakes in <100ms.
                def finish_write_5151():
                    with open(empty_worker, "w", encoding="utf-8") as handle:
                        json.dump(
                            {
                                "pid": 5151,
                                "kind": "bg",
                                "jobId": "job05151",
                                "status": "waiting",
                                "statusUpdatedAt": 2000,
                            },
                            handle,
                        )

                self._assert_wakes(watcher, finish_write_5151)

                # Dynamic spawn: roster updated + new empty session file created ->
                # watched immediately after creation wake, then in-place write wakes.
                new_worker = sessions_dir / "5155.json"
                roster_doc["workers"]["job05155"] = {
                    "replPid": 5155,
                    "dispatch": {"source": "fleet"},
                }
                roster_path.write_text(json.dumps(roster_doc), encoding="utf-8")

                self._assert_wakes(
                    watcher, lambda: new_worker.write_text("", encoding="utf-8")
                )
                if watcher.using_kqueue:
                    self.assertIn(new_worker, watcher.watched_paths)

                def finish_write_5155():
                    with open(new_worker, "w", encoding="utf-8") as handle:
                        json.dump(
                            {
                                "pid": 5155,
                                "kind": "bg",
                                "jobId": "job05155",
                                "status": "waiting",
                                "statusUpdatedAt": 3000,
                            },
                            handle,
                        )

                self._assert_wakes(watcher, finish_write_5155)

    def test_fake_clock_guards_coalesce_and_fallback_poll_budget(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        g = watcher_cls.__init__.__globals__
        self.assertEqual(g["CLAUDE_BG_WAKE_COALESCE_SECONDS"], 0.025)
        self.assertEqual(g["CLAUDE_BG_FALLBACK_POLL_INTERVAL"], 0.05)

        class FakeClock:
            def __init__(self):
                self.now = 0.0
                self.sleeps = []

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.sleeps.append(seconds)
                self.now += seconds

        fake_clock = FakeClock()
        g["_REAL_TIME"] = fake_clock
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            (claude_dir / "sessions").mkdir(parents=True)
            (claude_dir / "daemon" / "attach-journal").mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }
            with watcher_cls(env, use_kqueue=False) as watcher:
                base_sig = watcher._last_signature
                calls = {"n": 0}

                def changing_signature():
                    calls["n"] += 1
                    return base_sig if calls["n"] == 1 else ("changed",)

                watcher._stat_signature = changing_signature
                started = fake_clock.monotonic()
                woke = watcher.wait(1.0)
                elapsed = fake_clock.monotonic() - started
                self.assertTrue(woke)
                self.assertEqual(fake_clock.sleeps, [0.05, 0.025])
                self.assertLess(elapsed, 0.1)

    def test_coalesce_drains_queued_event_when_window_expires_after_consumer_stall(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        g = watcher_cls.__init__.__globals__
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            wake_path = state_home / "aipane" / "claude-bg-wake"
            wake_path.write_text("0\n", encoding="utf-8")
            worker_path = sessions_dir / "7100.json"
            worker_path.write_text(
                json.dumps(
                    {
                        "pid": 7100,
                        "kind": "bg",
                        "jobId": "job07100",
                        "status": "busy",
                        "statusUpdatedAt": 1000,
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            with watcher_cls(env, process_exists=lambda _pid: True) as watcher:
                if not watcher.using_kqueue:
                    self.skipTest("kqueue is not available on this platform")

                # Queue event 1 before wait(); then during the coalesce loop's
                # first control() call, emit event 2, let control() return it,
                # emit event 3 into the kernel queue, and simulate a consumer
                # pause pushing the clock past the 30ms coalesce deadline.
                wake_path.write_text("1\n", encoding="utf-8")
                real_kq = watcher._kq
                real_time = g["_REAL_TIME"]
                clock_offset = {"sec": 0.0}
                coalesce_calls = {"n": 0}

                class StallingClock:
                    @staticmethod
                    def monotonic():
                        return real_time.monotonic() + clock_offset["sec"]

                    @staticmethod
                    def sleep(seconds):
                        real_time.sleep(seconds)

                class InterceptKQueue:
                    def __getattr__(self, name):
                        return getattr(real_kq, name)

                    def control(self, changelist, max_events, timeout):
                        if (
                            changelist is None
                            and timeout is not None
                            and 0 < timeout <= 0.031
                            and coalesce_calls["n"] == 0
                        ):
                            coalesce_calls["n"] += 1
                            worker_path.write_text(
                                json.dumps(
                                    {
                                        "pid": 7100,
                                        "kind": "bg",
                                        "jobId": "job07100",
                                        "status": "idle",
                                        "statusUpdatedAt": 2000,
                                    }
                                ),
                                encoding="utf-8",
                            )
                            got = real_kq.control(changelist, max_events, timeout)
                            (attach_dir / "g-stall.json").write_text(
                                '{"pid": 222}', encoding="utf-8"
                            )
                            clock_offset["sec"] += 0.055
                            return got
                        return real_kq.control(changelist, max_events, timeout)

                watcher._kq = InterceptKQueue()
                g["_REAL_TIME"] = StallingClock
                try:
                    woke = watcher.wait(1.0, coalesce_seconds=0.03)
                finally:
                    watcher._kq = real_kq
                    g["_REAL_TIME"] = real_time

                self.assertTrue(woke)
                self.assertEqual(coalesce_calls["n"], 1)
                # Final bounded non-blocking drain must have consumed event 3.
                self.assertFalse(watcher.wait(0.04))
                # Independent write after wait() returns must still wake.
                wake_path.write_text("2\n", encoding="utf-8")
                self.assertTrue(watcher.wait(0.5))
                self.assertFalse(watcher.wait(0.04))

    def test_pending_wake_zero_timeout_drains_over_64_watched_fds(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            sessions_dir = claude_dir / "sessions"
            sessions_dir.mkdir(parents=True)
            attach_dir = claude_dir / "daemon" / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            (state_home / "aipane").mkdir(parents=True)
            wake_path = state_home / "aipane" / "claude-bg-wake"
            wake_path.write_text("0\n", encoding="utf-8")
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            worker_paths = []
            for idx in range(64):
                pid = 8000 + idx
                p = sessions_dir / f"{pid}.json"
                p.write_text(
                    json.dumps(
                        {
                            "pid": pid,
                            "kind": "bg",
                            "jobId": f"job{idx:05d}",
                            "status": "busy",
                            "statusUpdatedAt": 1000 + idx,
                        }
                    ),
                    encoding="utf-8",
                )
                worker_paths.append(p)

            with watcher_cls(env, process_exists=lambda _pid: True) as watcher:
                if not watcher.using_kqueue:
                    self.skipTest("kqueue is not available on this platform")
                # 64 worker fds + sessions_dir + attach_journal_dir + wake_path = 67 (> 64).
                self.assertEqual(watcher.watched_fd_count, 67)
                # Trigger every watched target and mark a pending wake via atomic replace.
                for idx, p in enumerate(worker_paths):
                    p.write_text(
                        json.dumps(
                            {
                                "pid": 8000 + idx,
                                "kind": "bg",
                                "jobId": f"job{idx:05d}",
                                "status": "idle",
                                "statusUpdatedAt": 2000 + idx,
                            }
                        ),
                        encoding="utf-8",
                    )
                (attach_dir / "g-many.json").write_text('{"pid": 1}', encoding="utf-8")
                (sessions_dir / "extra.tmp").write_text("x", encoding="utf-8")
                tmp_wake = state_home / "aipane" / ".claude-bg-wake.tmp"
                tmp_wake.write_text("1\n", encoding="utf-8")
                os.replace(tmp_wake, wake_path)
                watcher.refresh_watches(preserve_wake=True)

                # Zero-timeout wait drains all 67 ready fds in one wakeup.
                self.assertTrue(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))

    def test_kqueue_refresh_watches_preserve_wake_covers_topology_changes_and_stays_quiet(self):
        ns = self._load_namespace()
        watcher_cls = ns["ClaudeBgWakeWatcher"]
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            claude_dir = root / ".claude"
            daemon_dir = claude_dir / "daemon"
            attach_dir = daemon_dir / "attach-journal"
            attach_dir.mkdir(parents=True)
            state_home = root / "state"
            aipane_state = state_home / "aipane"
            aipane_state.mkdir(parents=True)
            wake_path = aipane_state / "claude-bg-wake"
            wake_path.write_text("0\n", encoding="utf-8")
            env = {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "XDG_STATE_HOME": str(state_home),
            }

            with watcher_cls(env, process_exists=lambda _pid: True) as watcher:
                if not watcher.using_kqueue:
                    self.skipTest("kqueue is not available on this platform")

                # Steady-state refresh and unrelated sibling write must not wake.
                watcher.refresh_watches(preserve_wake=True)
                self.assertFalse(watcher.wait(0.0))
                (claude_dir / "unrelated.txt").write_text("noise\n", encoding="utf-8")
                (aipane_state / "unrelated.tmp").write_text("noise\n", encoding="utf-8")
                watcher.refresh_watches(preserve_wake=True)
                self.assertFalse(watcher.wait(0.0))

                # 1. First creation of sessions/ + busy worker before refresh_watches(preserve_wake=True).
                sessions_dir = claude_dir / "sessions"
                sessions_dir.mkdir()
                worker_path = sessions_dir / "9001.json"
                worker_path.write_text(
                    json.dumps(
                        {
                            "pid": 9001,
                            "kind": "bg",
                            "jobId": "job09001",
                            "status": "busy",
                            "statusUpdatedAt": 1000,
                        }
                    ),
                    encoding="utf-8",
                )
                watcher.refresh_watches(preserve_wake=True)
                # A second no-change refresh must preserve an unconsumed pending wake.
                watcher.refresh_watches(preserve_wake=True)
                self.assertTrue(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))

                # 2. Watched worker mutates in-place to spare: True before refresh.
                worker_path.write_text(
                    json.dumps(
                        {
                            "pid": 9001,
                            "kind": "bg",
                            "jobId": "job09001",
                            "spare": True,
                            "status": "idle",
                            "statusUpdatedAt": 2000,
                        }
                    ),
                    encoding="utf-8",
                )
                watcher.refresh_watches(preserve_wake=True)
                self.assertTrue(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))

                # 3. attach-journal/ deleted before refresh.
                attach_dir.rmdir()
                watcher.refresh_watches(preserve_wake=True)
                self.assertTrue(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))

                # 4. Atomic replacement of wake_path before refresh.
                tmp_wake = aipane_state / ".claude-bg-wake.tmp"
                tmp_wake.write_text("1\n", encoding="utf-8")
                os.replace(tmp_wake, wake_path)
                watcher.refresh_watches(preserve_wake=True)
                self.assertTrue(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))

                # 5. wake_path deleted before refresh.
                wake_path.unlink()
                watcher.refresh_watches(preserve_wake=True)
                self.assertTrue(watcher.wait(0.0))
                self.assertFalse(watcher.wait(0.0))

                # Final steady-state check remains silent.
                watcher.refresh_watches(preserve_wake=True)
                self.assertFalse(watcher.wait(0.0))


if __name__ == "__main__":
    unittest.main()

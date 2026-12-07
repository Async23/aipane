"""Contract & PGID-survival tests for mcode hooks, notifications, and click-to-focus."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import mcode_hook  # noqa: E402

NOTIFY = ROOT / "bin" / "aipane-mcode-notify"
FOCUS = ROOT / "bin" / "aipane-mcode-focus"
COMPLETION_SOUNDS = {"Glass", "Ping", "Pop", "Purr", "Submarine", "Tink"}


class McodeHookHelpersTests(unittest.TestCase):
    def test_resolve_tmux_context_prefers_explicit_env_and_honors_empty_suppression(self) -> None:
        ctx = mcode_hook.resolve_tmux_context(
            {"TMUX_PANE": "%99", "TMUX": "/private/tmp/tmux-501/default,4321,0"}
        )
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.pane_id, "%99")
        self.assertEqual(ctx.socket_path, "/private/tmp/tmux-501/default")
        self.assertEqual(ctx.server_pid, "4321")
        self.assertEqual(ctx.tmux_env, "/private/tmp/tmux-501/default,4321,0")

        # Explicit empty TMUX_PANE suppresses host tmux lookup in tests.
        self.assertIsNone(mcode_hook.resolve_tmux_context({"TMUX_PANE": ""}))

    def test_resolve_tmux_context_walks_ppid_chain_and_scans_fallback_sockets(self) -> None:
        # Simulate detached hook (pid 300, tty=??) -> sh (200, tty=??) -> minimax-code (100, ttys043).
        ps_table = {
            300: "200 ??\n",
            200: "100 ??\n",
            100: "50 ttys043\n",
        }

        def fake_ps(pid: int) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                ["ps"], 0, stdout=ps_table.get(pid, "1 ??\n"), stderr=""
            )

        calls: list[list[str]] = []

        def fake_tmux(argv: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if "-S" in argv and argv[argv.index("-S") + 1] == "/private/tmp/tmux-501/custom":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout="%528\t/dev/ttys043\t/private/tmp/tmux-501/custom\t7777\n",
                    stderr="",
                )
            # Default server has other panes only.
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="%1\t/dev/ttys001\t/private/tmp/tmux-501/default\t1111\n",
                stderr="",
            )

        ctx = mcode_hook.resolve_tmux_context(
            {"PATH": "/usr/bin:/bin", "AIPANE_TMUX": "tmux"},
            pid=300,
            ps_runner=fake_ps,
            tmux_runner=fake_tmux,
            socket_scanner=lambda _env: [
                Path("/private/tmp/tmux-501/default"),
                Path("/private/tmp/tmux-501/custom"),
            ],
        )
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.pane_id, "%528")
        self.assertEqual(ctx.socket_path, "/private/tmp/tmux-501/custom")
        self.assertEqual(ctx.server_pid, "7777")
        self.assertEqual(ctx.tmux_env, "/private/tmp/tmux-501/custom,7777,0")
        # Default socket was not queried twice.
        self.assertEqual(len(calls), 2)

    def test_mcode_data_dir_priority(self) -> None:
        self.assertEqual(
            mcode_hook.mcode_data_dir({"HOME": "/tmp/h", "MINIMAX_DATA_DIR": "/tmp/mm", "MAVIS_DATA_DIR": "/tmp/mv"}),
            Path("/tmp/mm").absolute(),
        )
        self.assertEqual(
            mcode_hook.mcode_data_dir({"HOME": "/tmp/h", "MAVIS_DATA_DIR": "/tmp/mv"}),
            Path("/tmp/mv").absolute(),
        )
        self.assertEqual(
            mcode_hook.mcode_data_dir({"HOME": "/tmp/h"}),
            Path("/tmp/h/.minimax").absolute(),
        )

    def test_read_mcode_session_context_slices_utf16_canonical_text_range(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / ".minimax"
            rel_dir = "2026/12/07/03-04-09-233-session_test"
            session_dir = root / "v2" / "sessions" / rel_dir
            session_dir.mkdir(parents=True)
            db_path = root / "v2" / "sqlite" / "runtime-state.sqlite"
            db_path.parent.mkdir(parents=True)
            sid = "mvs_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute(
                    "CREATE TABLE local_runtime_sessions (session_id TEXT PRIMARY KEY, title TEXT, history_relative_dir TEXT)"
                )
                conn.execute(
                    "CREATE TABLE local_runtime_message_rows (session_id TEXT, role TEXT, created_at_ms INTEGER, data_json TEXT)"
                )
                conn.execute(
                    "INSERT INTO local_runtime_sessions VALUES (?, ?, ?)",
                    (sid, "Unicode Prompt Test", rel_dir),
                )

            # Prefix contains a 4-byte emoji (2 UTF-16 code units!) to verify UTF-16 offset slicing.
            preamble = "<system-reminder>🚀 preamble</system-reminder>\n"
            real_prompt = "请帮我修复 hooks 通知"
            full_text = preamble + real_prompt
            start_utf16 = len(preamble.encode("utf-16-le")) // 2
            end_utf16 = len(full_text.encode("utf-16-le")) // 2
            lines = [
                {
                    "message_id": "m1",
                    "turn_id": "t1",
                    "message": {
                        "role": "user",
                        "canonicalTextRange": {
                            "startOffset": start_utf16,
                            "endOffset": end_utf16,
                        },
                        "content": [{"type": "text", "text": full_text}],
                    },
                },
                {
                    "message_id": "m2",
                    "turn_id": "t1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "Internal thought"},
                            {"type": "text", "text": "已修复 hooks 通知。"},
                        ],
                    },
                },
            ]
            (session_dir / "messages.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in lines) + "\n",
                encoding="utf-8",
            )

            ctx = mcode_hook.read_mcode_session_context(sid, {"MINIMAX_DATA_DIR": str(root)})
            self.assertEqual(ctx["title"], "Unicode Prompt Test")
            self.assertEqual(ctx["prompt"], real_prompt)
            self.assertEqual(ctx["assistant"], "已修复 hooks 通知。")


class McodeNotifyCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.home = Path(self.temp_dir.name)
        self.state_dir = self.home / "state"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_notify(
        self,
        payload: dict[str, object] | None,
        args: list[str] | None = None,
        env_updates: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(self.home),
                "AIPANE_STATE_DIR": str(self.state_dir),
                "MINIMAX_DATA_DIR": str(self.home / ".minimax"),
                "TMUX_PANE": "",
            }
        )
        env.pop("MCODE_NOTIFY_SOUND", None)
        env.pop("MCODE_NOTIFY_DRY_RUN", None)
        if env_updates:
            env.update(env_updates)
        return subprocess.run(
            [str(NOTIFY), *(args or [])],
            input=json.dumps(payload) if payload is not None else "",
            text=True,
            capture_output=True,
            check=False,
            env=env,
            timeout=10,
        )

    def test_dry_run_preview_and_sound_override_are_read_only(self) -> None:
        payload = {
            "hook_event_name": "Stop",
            "session_id": "mvs_11111111111111111111111111111111",
            "turn_id": "turn-9",
            "cwd": "/tmp/demo-app",
            "last_assistant_message": "Finished refactoring mcode hooks.",
        }
        res = self.run_notify(payload, ["--dry-run"])
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["outcome"], "previewed")
        self.assertEqual(data["event"], "completed")
        self.assertEqual(data["title"], "demo-app")
        self.assertEqual(data["body"], "Finished refactoring mcode hooks.")
        self.assertIn(data["sound"], COMPLETION_SOUNDS)
        self.assertFalse(self.state_dir.exists())

        fixed = self.run_notify(
            payload,
            env_updates={"MCODE_NOTIFY_DRY_RUN": "1", "MCODE_NOTIFY_SOUND": "Submarine"},
        )
        self.assertEqual(json.loads(fixed.stdout)["sound"], "Submarine")

        ignored = self.run_notify(
            {"hook_event_name": "Stop", "session_id": "mvs_sub", "agent_id": "sub-1"},
            ["--preview"],
        )
        self.assertEqual(json.loads(ignored.stdout), {"outcome": "ignored", "reason": "subagent"})

    def test_test_notification_tracer_command(self) -> None:
        fake_tmux = self.home / "fake-tmux"
        fake_tmux.write_text(
            "#!/bin/sh\nprintf '$2\\tmain\\t@5\\t%%12\\t3\\t1\\tReady | Demo | MCode\\n'\n",
            encoding="utf-8",
        )
        fake_tmux.chmod(0o755)
        res = self.run_notify(
            None,
            ["--test-notification", "--dry-run"],
            {
                "TMUX_PANE": "%12",
                "TMUX": "/private/tmp/tmux-501/default,1234,0",
                "AIPANE_TMUX": str(fake_tmux),
            },
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["tracer"].startswith("tracer:"))
        self.assertEqual(data["outcome"], "previewed")
        self.assertEqual(data["pane_id"], "%12")
        self.assertIn("2:3:1 · MCode 通知验收 · 等待回答", data["notification"]["title"])
        self.assertIn(data["tracer"], data["notification"]["body"])
        self.assertIn("aipane-mcode-focus", data["notification"]["action"])
        self.assertIn("/private/tmp/tmux-501/default", data["notification"]["action"])

    def test_test_notification_exit_status_tracks_sender(self) -> None:
        app = self.home / "Test Notifier.app"
        env = {"AIPANE_MCODE_NOTIFIER_APP": str(app)}
        args = ["--test-notification"]
        missing = self.run_notify(None, args, env)
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(json.loads(missing.stdout)["channel"], "sender-missing")

        binary = app / "Contents/MacOS/mcode-notifier"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
        binary.chmod(0o755)
        denied = self.run_notify(None, args, env)
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(json.loads(denied.stdout)["channel"], "sender-exit-7")
        self.assertIn("System Settings", denied.stderr)

        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        accepted = self.run_notify(None, args, env)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["channel"], "custom-app")

    def test_async_worker_survives_mcode_pgid_sigkill_and_delivers_resolved_tmux(self) -> None:
        # Install a fake MCode Notifier.app that sleeps past the hook's PGID reap
        # and writes all received CLI arguments to a marker file.
        marker = self.home / "delivered.txt"
        notifier_bin = (
            self.home
            / "Applications"
            / "MCode Notifier.app"
            / "Contents"
            / "MacOS"
            / "mcode-notifier"
        )
        notifier_bin.parent.mkdir(parents=True)
        notifier_bin.write_text(
            f"#!/bin/sh\nsleep 0.8\nprintf '%s\\n' \"$@\" > {marker}\n",
            encoding="utf-8",
        )
        notifier_bin.chmod(0o755)

        fake_tmux = self.home / "fake-tmux"
        fake_tmux.write_text(
            "#!/bin/sh\nprintf '$5\\tdev\\t@8\\t%%528\\t1\\t0\\tDone | PGID Test | MCode\\n'\n",
            encoding="utf-8",
        )
        fake_tmux.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.home),
            "AIPANE_STATE_DIR": str(self.state_dir),
            "MINIMAX_DATA_DIR": str(self.home / ".minimax"),
            "AIPANE_TMUX": str(fake_tmux),
            "TMUX_PANE": "%528",
            "TMUX": "/private/tmp/tmux-501/default,5555,0",
        }
        payload = {
            "hook_event_name": "Stop",
            "session_id": "mvs_22222222222222222222222222222222",
            "turn_id": "turn-pgid",
            "cwd": "/tmp/pgid-proj",
            "last_assistant_message": "Survived PGID reap!",
        }

        # Spawn hook with start_new_session=True (exact mirror of mcode's detached:true),
        # wait for hook exit, then immediately send SIGKILL to -hook.pid!
        t0 = time.monotonic()
        hook_proc = subprocess.Popen(
            [str(NOTIFY)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env=env,
        )
        stdout, stderr = hook_proc.communicate(json.dumps(payload), timeout=5)
        elapsed = time.monotonic() - t0
        self.assertEqual(hook_proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        # Hook should exit quickly without blocking on the 0.8s notifier sleep.
        self.assertLess(elapsed, 0.65)

        try:
            os.killpg(hook_proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

        # The detached setsid() worker must survive SIGKILL(-hook_proc.pid) and finish delivery.
        deadline = time.monotonic() + 5.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), "detached notification worker was killed by PGID reap")
        lines = marker.read_text(encoding="utf-8").splitlines()
        self.assertIn("5:1:0 · PGID Test", lines)
        self.assertIn("Survived PGID reap!", lines)
        self.assertIn("-execute", lines)
        exec_arg = lines[lines.index("-execute") + 1]
        self.assertIn("aipane-mcode-focus", exec_arg)
        self.assertIn("/private/tmp/tmux-501/default", exec_arg)


@unittest.skipUnless(shutil.which("tmux"), "tmux required")
class McodeFocusTests(unittest.TestCase):
    def test_mcode_focus_selects_pane_falls_back_and_uses_agent_specific_log(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            socket = str(tmp / "tmux.sock")
            state_dir = tmp / "state"
            env = {
                **os.environ,
                "HOME": str(tmp),
                "AIPANE_STATE_DIR": str(state_dir),
                "AIPANE_MCODE_SKIP_ACTIVATE": "1",
            }
            env.pop("TMUX", None)
            env.pop("AIPANE_MCODE_FOCUS_LOG", None)

            def tmux(*args: str) -> str:
                return subprocess.run(
                    ["tmux", "-S", socket, *args],
                    check=True,
                    env=env,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            def focus(pane: str, sock: str = socket) -> None:
                subprocess.run(
                    [str(FOCUS), "mcode-focus-test", "@0", pane, "0", sock],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            default_log = state_dir / "mcode" / "focus.jsonl"
            try:
                tmux("-f", "/dev/null", "new-session", "-d", "-s", "mcode-focus-test", "sleep 60")
                tmux("split-window", "-t", "%0", "sleep 60")
                tmux("new-window", "-t", "mcode-focus-test", "sleep 60")

                focus("%0")
                self.assertEqual(
                    tmux("display-message", "-p", "-t", "mcode-focus-test", "#{window_id}:#{pane_id}"),
                    "@0:%0",
                )
                self.assertTrue(default_log.is_file())
                self.assertFalse((state_dir / "agy" / "focus.jsonl").exists())
                self.assertEqual(json.loads(default_log.read_text().splitlines()[-1])["status"], "pane-selected")

                tmux("kill-pane", "-t", "%0")
                tmux("select-window", "-t", "@1")
                focus("%0")
                self.assertEqual(
                    tmux("display-message", "-p", "-t", "mcode-focus-test", "#{window_id}"),
                    "@0",
                )
                self.assertEqual(json.loads(default_log.read_text().splitlines()[-1])["status"], "window-selected")

                focus("%1", str(tmp / "missing.sock"))
                self.assertEqual(json.loads(default_log.read_text().splitlines()[-1])["status"], "ghostty-only")
            finally:
                subprocess.run(["tmux", "-S", socket, "kill-server"], env=env, capture_output=True, check=False)


if __name__ == "__main__":
    unittest.main()

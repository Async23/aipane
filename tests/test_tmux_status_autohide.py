"""Live tmux regression tests for tmux-status-autohide state machine."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pty
import select
import shlex
import signal
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TMUX_WS = ROOT / "conf" / "tmux-workstation.conf"
TMUX_WRAP = ROOT / "conf" / "tmux-window-wrap.conf"
AUTOHIDE_BIN = ROOT / "bin" / "tmux-status-autohide"
WINDOW_WRAP_BIN = ROOT / "bin" / "tmux-window-wrap"


class TmuxStatusAutohideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.socket = f"status-autohide-{os.getpid()}-{id(self)}-{time.time_ns()}"
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self.temp_dir.name)
        local_bin = self.home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        (local_bin / "tmux-status-autohide").symlink_to(AUTOHIDE_BIN)
        (local_bin / "tmux-window-wrap").symlink_to(WINDOW_WRAP_BIN)

        self.env = os.environ.copy()
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env.pop("XDG_STATE_HOME", None)
        self.env.pop("AIPANE_STATUS_STATE_FILE", None)
        self.env["HOME"] = str(self.home)
        self.env["TERM"] = "xterm-256color"

        self.child_pid: int | None = None
        self.master_fd: int | None = None

    def stop_client_and_server(self) -> None:
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        if self.child_pid is not None:
            try:
                os.kill(self.child_pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            for _ in range(50):
                try:
                    if os.waitpid(self.child_pid, os.WNOHANG)[0]:
                        break
                except ChildProcessError:
                    break
                time.sleep(0.02)
            else:
                try:
                    os.kill(self.child_pid, signal.SIGKILL)
                    os.waitpid(self.child_pid, 0)
                except OSError:
                    pass
            self.child_pid = None
        server_pid = self.tmux("display-message", "-p", "#{pid}", check=False).stdout.strip()
        subprocess.run(
            ["tmux", "-L", self.socket, "kill-server"],
            check=False,
            capture_output=True,
            env=self.env,
        )
        # kill-server returns before the server process is gone. A new-session
        # sent to the dying server fails with "server exited unexpectedly".
        if server_pid.isdigit():
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    os.kill(int(server_pid), 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)

    def tearDown(self) -> None:
        self.stop_client_and_server()
        for _ in range(20):
            try:
                self.temp_dir.cleanup()
                break
            except OSError:
                time.sleep(0.05)

    @property
    def state_file(self) -> Path:
        return self.home / ".local" / "state" / "aipane" / "statusline-state.json"

    def tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-L", self.socket, *args],
            check=check,
            capture_output=True,
            text=True,
            env=self.env,
        )

    def drain(self) -> None:
        if self.master_fd is None:
            return
        while True:
            ready, _, _ = select.select([self.master_fd], [], [], 0)
            if not ready:
                break
            try:
                if not os.read(self.master_fd, 65536):
                    break
            except OSError:
                break

    def wait_until(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.drain()
            if predicate():
                return True
            time.sleep(0.03)
        self.drain()
        return bool(predicate())

    def start_attached(
        self,
        *,
        auto_hide: bool = True,
        timeout_ms: int = 500,
        with_wrap: bool = False,
        extra_windows: int = 2,
        expect_initial_state: str | None = None,
    ) -> str:
        self.tmux(
            "-f", "/dev/null", "new-session", "-d", "-s", "main",
            "-x", "100", "-y", "30", "sleep 120",
        )
        for idx in range(extra_windows):
            self.tmux("new-window", "-d", "-t", "main", "-n", f"w{idx + 2}", "sleep 120")
        if auto_hide:
            self.tmux("set-option", "-g", "@aipane-status-auto-hide", "on")
            self.tmux("set-option", "-g", "@aipane-status-auto-hide-ms", str(timeout_ms))
        self.tmux("source-file", str(TMUX_WS))
        self.tmux("move-window", "-r", "-t", "main")
        if with_wrap:
            self.tmux("source-file", str(TMUX_WRAP))
        sid = self.tmux("display-message", "-p", "-t", "main", "#{session_id}").stdout.strip()

        self.child_pid, self.master_fd = pty.fork()
        if self.child_pid == 0:
            termios.tcsetwinsize(0, (30, 100))
            os.execvpe(
                "tmux",
                ["tmux", "-L", self.socket, "attach-session", "-t", "main"],
                self.env,
            )
        os.set_blocking(self.master_fd, False)
        self.assertTrue(
            self.wait_until(lambda: bool(self.tmux("list-clients", "-F", "#{client_name}").stdout.strip()))
        )
        if auto_hide:
            expected = expect_initial_state or "hidden"
            if expected == "hidden":
                self.assertTrue(
                    self.wait_until(
                        lambda: self.status_of("main") == "off"
                        and self.state_of(sid).startswith("hidden|")
                        and self.global_autohide_mode() == "hidden",
                        timeout=3.0,
                    )
                )
            elif expected == "pinned":
                self.assertTrue(
                    self.wait_until(
                        lambda: self.status_of("main") != "off"
                        and self.state_of(sid).startswith("pinned|")
                        and self.global_autohide_mode() == "pinned",
                        timeout=3.0,
                    )
                )
        return sid

    def status_of(self, target: str) -> str:
        return self.tmux("display-message", "-p", "-t", target, "#{status}").stdout.strip()

    def global_env(self, name: str) -> str:
        res = self.tmux("show-environment", "-gh", name, check=False)
        if res.returncode != 0:
            return ""
        line = res.stdout.strip()
        prefix = f"{name}="
        return line[len(prefix) :] if line.startswith(prefix) else ""

    def state_of(self, sid: str) -> str:
        return self.global_env(f"AIPANE_STATUS_AUTOHIDE_{sid.lstrip('$')}")

    def global_autohide_mode(self) -> str:
        return self.global_env("AIPANE_STATUS_AUTOHIDE_GLOBAL")

    def run_autohide(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = shlex.join([str(self.home / ".local" / "bin" / "tmux-status-autohide"), *args])
        return self.tmux("run-shell", "-c", "/", cmd, check=check)

    def test_default_off_global_toggle_and_restart_persistence(self) -> None:
        self.start_attached(auto_hide=False, with_wrap=True, extra_windows=1)
        self.tmux(
            "new-session", "-d", "-s", "other", "-x", "100", "-y", "30", "sleep 120",
        )
        self.assertEqual(self.status_of("main"), "on")
        self.assertEqual(self.status_of("other"), "on")
        self.tmux("select-window", "-t", "main:=2")
        time.sleep(0.3)
        self.assertEqual(self.status_of("main"), "on")

        # Cmd+B hides all existing sessions and future sessions, and persists to disk.
        assert self.master_fd is not None
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(
            self.wait_until(
                lambda: self.status_of("main") == "off" and self.status_of("other") == "off"
            )
        )
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8")).get("manual"), "off")

        self.tmux("new-session", "-d", "-s", "fresh", "-x", "100", "-y", "30", "sleep 120")
        self.assertEqual(self.status_of("fresh"), "off")

        # Restart tmux server with workstation + window-wrap configs: stays off.
        self.stop_client_and_server()
        self.start_attached(auto_hide=False, with_wrap=True, extra_windows=1)
        self.assertEqual(self.status_of("main"), "off")
        self.tmux("new-session", "-d", "-s", "after_restart", "-x", "100", "-y", "30", "sleep 120")
        self.assertEqual(self.status_of("after_restart"), "off")

        # Cmd+B again restores all sessions and persists "on".
        assert self.master_fd is not None
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(
            self.wait_until(
                lambda: self.status_of("main") != "off" and self.status_of("after_restart") != "off"
            )
        )
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8")).get("manual"), "on")

    def test_window_ops_peek_slide_and_auto_hide(self) -> None:
        sid = self.start_attached(auto_hide=True, timeout_ms=550, extra_windows=2)
        self.assertEqual(self.status_of("main"), "off")
        self.assertTrue(self.state_of(sid).startswith("hidden|"))

        # Switch window -> peeks, then slides on second switch before expiring.
        self.tmux("select-window", "-t", "main:=2")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        self.assertTrue(self.state_of(sid).startswith("peeking|"))

        time.sleep(0.3)
        self.tmux("select-window", "-t", "main:=3")
        time.sleep(0.35)
        # First 550ms deadline has passed, sliding reset must still be visible.
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Rename window -> peeks and hides.
        self.tmux("rename-window", "-t", "main:=3", "renamed")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Swap window -> peeks and hides.
        self.tmux("swap-window", "-d", "-s", "main:=3", "-t", "main:=2")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # New window -> peeks and hides.
        self.tmux("new-window", "-d", "-t", "main", "-n", "w4", "sleep 120")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Close window -> peeks and hides.
        self.tmux("kill-window", "-t", "main:=4")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

    def test_drag_and_menu_hold_pause_countdown_until_release(self) -> None:
        sid = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=2)
        self.tmux("set-option", "-g", "status-position", "bottom")
        self.tmux(
            "set-option", "-g", "status-format[0]",
            "#[range=window|1]TAB1#[norange] #[range=window|2]TAB2#[norange]",
        )
        assert self.master_fd is not None

        # Peek via window switch, then press-and-hold MouseDown1Status on TAB2 (col 7, row 30).
        self.tmux("select-window", "-t", "main:=1")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        os.write(self.master_fd, b"\x1b[<0;7;30M")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).endswith("|drag")))

        # Must remain visible past the 450ms timeout while dragging.
        time.sleep(0.7)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")

        # Release on a pane (cancelled drag) -> returns to peeking, then auto-hides.
        os.write(self.master_fd, b"\x1b[<0;10;10m")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("peeking|")))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Peek again, then right-click TAB2 -> hold menu.
        self.tmux("select-window", "-t", "main:=2")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") != "off"))
        # Send focus-in so tmux marks the client focused (enables pane-focus-in on menu close).
        os.write(self.master_fd, b"\x1b[I")
        time.sleep(0.05)
        os.write(self.master_fd, b"\x1b[<2;7;30M\x1b[<2;7;30m")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).endswith("|menu")))

        # Must remain visible past the 450ms timeout while menu is open.
        time.sleep(0.7)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")

        # Dismiss menu with Escape -> pane-focus-in releases menu hold -> auto-hides.
        os.write(self.master_fd, b"\x1b")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("peeking|"), timeout=2.0))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

    def test_cmd_b_pins_unpins_and_survives_reload(self) -> None:
        sid = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=1)
        assert self.master_fd is not None

        # Hidden + Cmd+B (\x00T) -> Pinned globally.
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(
            self.wait_until(
                lambda: self.state_of(sid).startswith("pinned|")
                and self.global_autohide_mode() == "pinned"
            )
        )
        self.assertNotEqual(self.status_of("main"), "off")

        # Window switch while pinned does not start auto-hide.
        self.tmux("select-window", "-t", "main:=2")
        time.sleep(0.7)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertTrue(self.state_of(sid).startswith("pinned|"))

        # Reloading config preserves pinned state.
        self.tmux("source-file", str(TMUX_WS))
        time.sleep(0.2)
        self.assertEqual(self.global_autohide_mode(), "pinned")
        self.assertTrue(self.state_of(sid).startswith("pinned|"))
        self.assertNotEqual(self.status_of("main"), "off")

        # Pinned + Cmd+B -> Hidden immediately.
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off"))
        self.assertTrue(self.state_of(sid).startswith("hidden|"))
        self.assertEqual(self.global_autohide_mode(), "hidden")

        # Peeking + Cmd+B -> Pinned (cancels pending expire timer).
        self.tmux("select-window", "-t", "main:=1")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("peeking|")))
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("pinned|")))
        time.sleep(0.7)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")

    def test_global_pin_syncs_all_sessions_while_peeks_stay_scoped_and_prune(self) -> None:
        sid1 = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=1)
        sid2 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "other", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off"))

        # While hidden, peeking in `other` does not show `main`.
        self.tmux("new-window", "-d", "-t", "other", "sleep 120")
        self.assertTrue(self.wait_until(lambda: self.status_of("other") != "off"))
        self.assertEqual(self.status_of("main"), "off")
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off", timeout=2.0))

        # Cmd+B pins ALL existing sessions together, and future sessions start pinned too.
        assert self.master_fd is not None
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(
            self.wait_until(
                lambda: self.global_autohide_mode() == "pinned"
                and self.state_of(sid1).startswith("pinned|")
                and self.state_of(sid2).startswith("pinned|")
                and self.status_of("main") != "off"
                and self.status_of("other") != "off"
            )
        )

        sid3 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "third", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.state_of(sid3).startswith("pinned|")
                and self.status_of("third") != "off"
            )
        )

        # Killing `other` prunes only its per-session env var, never AIPANE_STATUS_AUTOHIDE_GLOBAL.
        self.tmux("kill-session", "-t", "other")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid2) == "", timeout=2.0))
        self.assertEqual(self.global_autohide_mode(), "pinned")
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertNotEqual(self.status_of("third"), "off")

        # Cmd+B unpins and hides ALL live sessions together, and future sessions start hidden.
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(
            self.wait_until(
                lambda: self.global_autohide_mode() == "hidden"
                and self.status_of("main") == "off"
                and self.status_of("third") == "off"
                and self.state_of(sid1).startswith("hidden|")
                and self.state_of(sid3).startswith("hidden|")
            )
        )

        sid4 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "fourth", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.state_of(sid4).startswith("hidden|")
                and self.status_of("fourth") == "off"
            )
        )

    def test_autohide_state_persists_across_server_restart_and_mode_isolation(self) -> None:
        self.start_attached(auto_hide=True, timeout_ms=450, with_wrap=True, extra_windows=1)
        assert self.master_fd is not None

        # Pin globally -> persisted on disk.
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.global_autohide_mode() == "pinned"))
        self.assertEqual(
            json.loads(self.state_file.read_text(encoding="utf-8")).get("auto_hide"),
            "pinned",
        )

        # Full tmux server restart using cold-start config (-f) must restore pinned
        # for both the initial session and later sessions (like tmux-resurrect).
        self.stop_client_and_server()
        conf = self.home / "cold.conf"
        conf.write_text(
            "set -g @aipane-status-auto-hide 'on'\n"
            "set -g @aipane-status-auto-hide-ms '450'\n"
            f"source-file {TMUX_WS}\n"
            f"source-file {TMUX_WRAP}\n",
            encoding="utf-8",
        )
        self.tmux("-f", str(conf), "new-session", "-d", "-s", "boot1", "-x", "100", "-y", "30", "sleep 120")
        sid_boot1 = self.tmux("display-message", "-p", "-t", "boot1", "#{session_id}").stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.global_autohide_mode() == "pinned"
                and self.state_of(sid_boot1).startswith("pinned|")
                and self.status_of("boot1") != "off",
                timeout=3.0,
            )
        )
        sid_boot2 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "boot2", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.state_of(sid_boot2).startswith("pinned|")
                and self.status_of("boot2") != "off",
                timeout=3.0,
            )
        )

        # Toggle to hidden -> restart -> restores hidden for initial & new sessions.
        self.tmux("run-shell", "-c", "/", '"$HOME/.local/bin/tmux-status-autohide" toggle #{q:session_id}')
        self.assertTrue(
            self.wait_until(
                lambda: self.global_autohide_mode() == "hidden"
                and self.status_of("boot1") == "off"
                and self.status_of("boot2") == "off",
                timeout=3.0,
            )
        )
        self.assertEqual(
            json.loads(self.state_file.read_text(encoding="utf-8")).get("auto_hide"),
            "hidden",
        )

        self.stop_client_and_server()
        self.tmux("-f", str(conf), "new-session", "-d", "-s", "boot3", "-x", "100", "-y", "30", "sleep 120")
        sid_boot3 = self.tmux("display-message", "-p", "-t", "boot3", "#{session_id}").stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.global_autohide_mode() == "hidden"
                and self.state_of(sid_boot3).startswith("hidden|")
                and self.status_of("boot3") == "off",
                timeout=3.0,
            )
        )

        # Switching @aipane-status-auto-hide to off and reloading clears auto-hide
        # residue and does NOT let auto_hide="hidden" trap manual mode in off.
        self.tmux("set-option", "-g", "@aipane-status-auto-hide", "off")
        self.tmux("source-file", str(TMUX_WS))
        self.assertEqual(self.status_of("boot3"), "on")
        self.assertEqual(self.global_autohide_mode(), "")
        self.assertEqual(self.state_of(sid_boot3), "")

    def test_cross_session_peek_cancelled_on_global_pin_and_corrupt_state_fallback(self) -> None:
        # Corrupt state file must safely fall back to default hidden without failing.
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text("{not valid json", encoding="utf-8")

        sid1 = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=1)
        sid2 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "other", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off"))

        # Start peeking in `other`, then immediately pin globally via Cmd+B in `main`.
        self.tmux("new-window", "-d", "-t", "other", "sleep 120")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid2).startswith("peeking|")))
        assert self.master_fd is not None
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(
            self.wait_until(
                lambda: self.global_autohide_mode() == "pinned"
                and self.state_of(sid1).startswith("pinned|")
                and self.state_of(sid2).startswith("pinned|")
            )
        )
        # Wait past the original 450ms expire timer: `other` must stay visible.
        time.sleep(0.7)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertNotEqual(self.status_of("other"), "off")

        # Smooth upgrade reload: legacy server with every live session pinned and no
        # global env or state file stays pinned after reloading TMUX_WS.
        self.state_file.unlink(missing_ok=True)
        self.tmux("set-environment", "-gu", "AIPANE_STATUS_AUTOHIDE_GLOBAL")
        self.tmux("source-file", str(TMUX_WS))
        self.assertEqual(self.global_autohide_mode(), "pinned")
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertNotEqual(self.status_of("other"), "off")

    def test_pick_hold_from_hidden_unset_and_peeking_with_idempotent_release(self) -> None:
        sid = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=2)
        snum = sid.lstrip("$")
        self.assertEqual(self.status_of("main"), "off")
        hidden_state = self.state_of(sid)
        self.assertTrue(hidden_state.startswith("hidden|"))

        # Existing drag/menu holds must remain no-ops from hidden.
        self.run_autohide("hold", "drag", sid)
        self.run_autohide("hold", "menu", sid)
        self.assertEqual(self.state_of(sid), hidden_state)
        self.assertEqual(self.status_of("main"), "off")

        # hold pick from hidden immediately wakes statusline and holds visible.
        self.run_autohide("hold", "pick", sid)
        self.assertNotEqual(self.status_of("main"), "off")
        first_hold = self.state_of(sid)
        self.assertTrue(first_hold.startswith("hold|"))
        self.assertTrue(first_hold.endswith("|pick"))

        # Idempotent double hold pick converges cleanly without duplicating reason.
        self.run_autohide("hold", "pick", sid)
        second_hold = self.state_of(sid)
        self.assertTrue(second_hold.startswith("hold|"))
        self.assertTrue(second_hold.endswith("|pick"))
        self.assertNotEqual(first_hold, second_hold)
        time.sleep(0.65)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertEqual(self.state_of(sid), second_hold)

        # Single release pick transitions to peeking and hides after expiry.
        self.run_autohide("release", "pick", sid)
        self.assertTrue(self.state_of(sid).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))
        hidden_after_release = self.state_of(sid)
        self.assertTrue(hidden_after_release.startswith("hidden|"))

        # Idempotent double release pick is a clean no-op.
        self.run_autohide("release", "pick", sid)
        self.assertEqual(self.state_of(sid), hidden_after_release)
        self.assertEqual(self.status_of("main"), "off")

        # hold pick from unset session env wakes statusline (drag/menu still no-op).
        self.tmux("set-environment", "-gu", f"AIPANE_STATUS_AUTOHIDE_{snum}")
        self.assertEqual(self.state_of(sid), "")
        self.run_autohide("hold", "drag", sid)
        self.run_autohide("hold", "menu", sid)
        self.assertEqual(self.state_of(sid), "")
        self.assertEqual(self.status_of("main"), "off")

        self.run_autohide("hold", "pick", sid)
        self.assertEqual(self.state_of(sid), "hold|1|pick")
        self.assertNotEqual(self.status_of("main"), "off")
        self.run_autohide("release", "pick", sid)
        self.assertTrue(self.state_of(sid).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # hold pick from peeking cancels pending expire timer and keeps visible.
        self.tmux("select-window", "-t", "main:=2")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("peeking|")))
        self.run_autohide("hold", "pick", sid)
        self.assertTrue(self.state_of(sid).endswith("|pick"))
        time.sleep(0.65)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertTrue(self.state_of(sid).endswith("|pick"))

        self.run_autohide("release", "pick", sid)
        self.assertTrue(self.state_of(sid).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

    def test_pick_hold_coexists_with_other_holds_and_respects_pinned_or_off(self) -> None:
        sid = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=2)

        # Coexistence with menu hold: releasing pick keeps hold active until menu releases.
        self.run_autohide("peek", sid)
        self.assertTrue(self.state_of(sid).startswith("peeking|"))
        self.run_autohide("hold", "menu", sid)
        self.assertTrue(self.state_of(sid).endswith("|menu"))
        self.run_autohide("hold", "pick", sid)
        self.assertTrue(self.state_of(sid).endswith("|menu,pick"))

        self.run_autohide("release", "pick", sid)
        self.assertTrue(self.state_of(sid).startswith("hold|"))
        self.assertTrue(self.state_of(sid).endswith("|menu"))
        time.sleep(0.65)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")
        self.assertTrue(self.state_of(sid).endswith("|menu"))

        self.run_autohide("release", "menu", sid)
        self.assertTrue(self.state_of(sid).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Coexistence with drag hold: releasing drag keeps pick hold active.
        self.run_autohide("peek", sid)
        self.run_autohide("hold", "drag", sid)
        self.run_autohide("hold", "pick", sid)
        self.assertTrue(self.state_of(sid).endswith("|drag,pick"))
        self.run_autohide("release", "drag", sid)
        self.assertTrue(self.state_of(sid).endswith("|pick"))
        time.sleep(0.65)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")
        self.run_autohide("release", "pick", sid)
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Global pinned mode: hold pick and release pick are no-ops.
        self.run_autohide("toggle", sid)
        pinned_state = self.state_of(sid)
        self.assertTrue(pinned_state.startswith("pinned|"))
        self.assertEqual(self.global_autohide_mode(), "pinned")
        self.run_autohide("hold", "pick", sid)
        self.assertEqual(self.state_of(sid), pinned_state)
        self.run_autohide("release", "pick", sid)
        self.assertEqual(self.state_of(sid), pinned_state)

        # Per-session pinned state (even without global env) is also a no-op.
        self.state_file.unlink(missing_ok=True)
        self.tmux("set-environment", "-gu", "AIPANE_STATUS_AUTOHIDE_GLOBAL")
        self.run_autohide("hold", "pick", sid)
        self.assertEqual(self.state_of(sid), pinned_state)

        # Auto-hide disabled: hold pick is a no-op and does not wake manual off status.
        self.tmux("set-option", "-g", "@aipane-status-auto-hide", "off")
        self.tmux("source-file", str(TMUX_WS))
        self.assertEqual(self.state_of(sid), "")
        self.tmux("set-option", "-t", "main", "status", "off")
        self.run_autohide("hold", "pick", sid)
        self.assertEqual(self.status_of("main"), "off")
        self.assertEqual(self.state_of(sid), "")

    def test_prune_releases_orphaned_or_detached_pick_hold_and_keeps_active(self) -> None:
        sid1 = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=1)
        sid2 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "other", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off"))

        win_main = self.tmux("display-message", "-p", "-t", "main", "#{window_id}").stdout.strip()
        win_other = self.tmux("display-message", "-p", "-t", "other", "#{window_id}").stdout.strip()

        # Active picker in attached session `main`: prune keeps pick hold visible.
        self.tmux("set-environment", "-gh", "AIPANE_CLOSE_PICK_99999", f"{win_main}|tok1|{sid1}")
        self.run_autohide("hold", "pick", sid1)
        self.assertTrue(self.state_of(sid1).endswith("|pick"))
        self.run_autohide("prune")
        self.assertTrue(self.state_of(sid1).endswith("|pick"))
        time.sleep(0.65)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")

        # Picker env belongs to a different session (`other`): prune releases pick on `main`.
        self.tmux("set-environment", "-gh", "AIPANE_CLOSE_PICK_99999", f"{win_other}|tok2|{sid2}")
        self.run_autohide("prune")
        self.assertTrue(self.state_of(sid1).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Linked window shared by `main` and `other`: picker owned by `other` must NOT
        # keep an orphaned pick hold alive on `main`.
        self.tmux("link-window", "-d", "-s", win_other, "-t", "main")
        linked_entries = set(
            self.tmux("list-windows", "-a", "-F", "#{window_id} #{session_id}").stdout.splitlines()
        )
        self.assertIn(f"{win_other} {sid1}", linked_entries)
        self.assertIn(f"{win_other} {sid2}", linked_entries)
        self.tmux("set-environment", "-gh", "AIPANE_CLOSE_PICK_99999", f"{win_other}|tok_linked|{sid2}")
        self.run_autohide("hold", "pick", sid1)
        self.assertTrue(self.state_of(sid1).endswith("|pick"))
        self.run_autohide("prune")
        self.assertTrue(self.state_of(sid1).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # No AIPANE_CLOSE_PICK_* env at all: prune releases orphaned pick hold on `main`.
        self.tmux("set-environment", "-gu", "AIPANE_CLOSE_PICK_99999")
        self.run_autohide("hold", "pick", sid1)
        self.assertTrue(self.state_of(sid1).endswith("|pick"))
        self.run_autohide("prune")
        self.assertTrue(self.state_of(sid1).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off", timeout=2.0))

        # Detached session (`other`, attached=0) holding pick is released by prune
        # even if a stale AIPANE_CLOSE_PICK_* points to that session.
        self.tmux("set-environment", "-gh", "AIPANE_CLOSE_PICK_88888", f"{win_other}|tok3|{sid2}")
        self.run_autohide("hold", "pick", sid2)
        self.assertNotEqual(self.status_of("other"), "off")
        self.assertTrue(self.state_of(sid2).endswith("|pick"))
        self.run_autohide("prune")
        self.assertTrue(self.state_of(sid2).startswith("peeking|"))
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off", timeout=2.0))


class TmuxStatusAutohidePruneQueryTests(unittest.TestCase):
    @staticmethod
    def _load_module():
        loader = importlib.machinery.SourceFileLoader("tmux_status_autohide_mod", str(AUTOHIDE_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    def test_prune_3field_pick_releases_linked_window_other_session_with_zero_list_windows(self) -> None:
        mod = self._load_module()
        calls: list[tuple[str, ...]] = []

        def fake_run_tmux(*args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[:2] == ("list-windows", "-a"):
                # Both $1 and $2 share linked window @1.
                return subprocess.CompletedProcess(["tmux", *args], 0, "@1 $1\n@1 $2\n", "")
            return subprocess.CompletedProcess(["tmux", *args], 0, "", "")

        # Session $1 (A) and $2 (B) share linked window @1; only $2 owns the picker.
        # Prune must release orphaned pick on $1, keep $2, and make zero list-windows calls.
        with (
            mock.patch.object(
                mod,
                "list_live_sessions",
                return_value=[("$1", "1", "on"), ("$2", "1", "on")],
            ),
            mock.patch.object(
                mod,
                "get_global_env_map",
                return_value={
                    "AIPANE_STATUS_AUTOHIDE_GLOBAL": "hidden",
                    "AIPANE_STATUS_AUTOHIDE_1": "hold|3|pick",
                    "AIPANE_STATUS_AUTOHIDE_2": "hold|4|pick",
                    "AIPANE_CLOSE_PICK_123": "@1|tok|$2",
                },
            ),
            mock.patch.object(mod, "is_enabled", return_value=True),
            mock.patch.object(mod, "run_tmux", side_effect=fake_run_tmux),
            mock.patch.object(mod, "cmd_release") as release_mock,
        ):
            self.assertEqual(mod.cmd_prune(), 0)
            self.assertFalse(any(call and call[0] == "list-windows" for call in calls))
            release_mock.assert_called_once_with("pick", "$1")

    def test_prune_legacy_2field_fallback_queries_list_windows_at_most_once(self) -> None:
        mod = self._load_module()

        # Normal prune without any pick hold must make zero list-windows calls.
        calls: list[tuple[str, ...]] = []

        def fake_run_tmux(*args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            return subprocess.CompletedProcess(["tmux", *args], 0, "", "")

        with (
            mock.patch.object(mod, "list_live_sessions", return_value=[("$1", "1", "off")]),
            mock.patch.object(
                mod,
                "get_global_env_map",
                return_value={
                    "AIPANE_STATUS_AUTOHIDE_GLOBAL": "hidden",
                    "AIPANE_STATUS_AUTOHIDE_1": "hidden|2|",
                    "AIPANE_CLOSE_PICK_123": "@1|tok|$1",
                },
            ),
            mock.patch.object(mod, "is_enabled", return_value=True),
            mock.patch.object(mod, "run_tmux", side_effect=fake_run_tmux),
            mock.patch.object(mod, "cmd_release") as release_mock,
        ):
            self.assertEqual(mod.cmd_prune(), 0)
            self.assertFalse(any(call and call[0] == "list-windows" for call in calls))
            release_mock.assert_not_called()

        # Legacy 2-field AIPANE_CLOSE_PICK_* with multiple attached sessions holding pick
        # falls back to at most one list-windows call.
        calls.clear()

        def fake_run_tmux_with_windows(*args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[:2] == ("list-windows", "-a"):
                return subprocess.CompletedProcess(["tmux", *args], 0, "@1 $1\n@2 $2\n", "")
            return subprocess.CompletedProcess(["tmux", *args], 0, "", "")

        with (
            mock.patch.object(
                mod,
                "list_live_sessions",
                return_value=[("$1", "1", "on"), ("$2", "1", "on")],
            ),
            mock.patch.object(
                mod,
                "get_global_env_map",
                return_value={
                    "AIPANE_STATUS_AUTOHIDE_GLOBAL": "hidden",
                    "AIPANE_STATUS_AUTOHIDE_1": "hold|3|pick",
                    "AIPANE_STATUS_AUTOHIDE_2": "hold|4|pick",
                    "AIPANE_CLOSE_PICK_123": "@1|tok",
                },
            ),
            mock.patch.object(mod, "is_enabled", return_value=True),
            mock.patch.object(mod, "run_tmux", side_effect=fake_run_tmux_with_windows),
            mock.patch.object(mod, "cmd_release") as release_mock,
        ):
            self.assertEqual(mod.cmd_prune(), 0)
            list_window_calls = [call for call in calls if call and call[0] == "list-windows"]
            self.assertEqual(len(list_window_calls), 1)
            self.assertEqual(list_window_calls[0], ("list-windows", "-a", "-F", "#{window_id} #{session_id}"))
            release_mock.assert_called_once_with("pick", "$2")


if __name__ == "__main__":
    unittest.main()

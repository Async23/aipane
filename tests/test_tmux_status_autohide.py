"""Live tmux regression tests for tmux-status-autohide state machine."""

from __future__ import annotations

import os
import pty
import select
import signal
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path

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
        self.env["HOME"] = str(self.home)
        self.env["TERM"] = "xterm-256color"

        self.child_pid: int | None = None
        self.master_fd: int | None = None

    def tearDown(self) -> None:
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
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
        subprocess.run(
            ["tmux", "-L", self.socket, "kill-server"],
            check=False,
            capture_output=True,
            env=self.env,
        )
        for _ in range(20):
            try:
                self.temp_dir.cleanup()
                break
            except OSError:
                time.sleep(0.05)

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
            self.assertTrue(
                self.wait_until(
                    lambda: self.status_of("main") == "off" and self.state_of(sid).startswith("hidden|"),
                    timeout=3.0,
                )
            )
        return sid

    def status_of(self, target: str) -> str:
        return self.tmux("display-message", "-p", "-t", target, "#{status}").stdout.strip()

    def state_of(self, sid: str) -> str:
        name = f"AIPANE_STATUS_AUTOHIDE_{sid.lstrip('$')}"
        res = self.tmux("show-environment", "-gh", name, check=False)
        if res.returncode != 0:
            return ""
        line = res.stdout.strip()
        prefix = f"{name}="
        return line[len(prefix) :] if line.startswith(prefix) else ""

    def test_default_off_preserves_manual_toggle(self) -> None:
        self.start_attached(auto_hide=False, extra_windows=1)
        self.assertEqual(self.status_of("main"), "on")
        self.tmux("select-window", "-t", "main:=2")
        time.sleep(0.3)
        self.assertEqual(self.status_of("main"), "on")

        assert self.master_fd is not None
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off"))
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "on"))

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

        # Hidden + Cmd+B (\x00T) -> Pinned.
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("pinned|")))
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
        self.assertTrue(self.state_of(sid).startswith("pinned|"))
        self.assertNotEqual(self.status_of("main"), "off")

        # Pinned + Cmd+B -> Hidden immediately.
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.status_of("main") == "off"))
        self.assertTrue(self.state_of(sid).startswith("hidden|"))

        # Peeking + Cmd+B -> Pinned (cancels pending expire timer).
        self.tmux("select-window", "-t", "main:=1")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("peeking|")))
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid).startswith("pinned|")))
        time.sleep(0.7)
        self.drain()
        self.assertNotEqual(self.status_of("main"), "off")

    def test_multi_session_isolation_and_prune(self) -> None:
        sid1 = self.start_attached(auto_hide=True, timeout_ms=450, extra_windows=1)
        sid2 = self.tmux(
            "new-session", "-d", "-P", "-F", "#{session_id}",
            "-s", "other", "-x", "100", "-y", "30", "sleep 120",
        ).stdout.strip()
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off"))

        # Pin main, peek other -> independent lifecycles.
        assert self.master_fd is not None
        os.write(self.master_fd, b"\x00T")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid1).startswith("pinned|")))

        self.tmux("new-window", "-d", "-t", "other", "sleep 120")
        self.assertTrue(self.wait_until(lambda: self.status_of("other") != "off"))
        self.assertTrue(self.wait_until(lambda: self.status_of("other") == "off", timeout=2.0))
        self.assertNotEqual(self.status_of("main"), "off")

        # Killing other prunes its hidden state env var.
        self.tmux("kill-session", "-t", "other")
        self.assertTrue(self.wait_until(lambda: self.state_of(sid2) == "", timeout=2.0))


if __name__ == "__main__":
    unittest.main()

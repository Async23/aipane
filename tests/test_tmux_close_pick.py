"""Live tmux behavioral tests for in-place spatial multi-pane close controller."""

from __future__ import annotations

import hashlib
import json
import os
import pty
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMUX_WS = ROOT / "conf" / "tmux-workstation.conf"
CLOSE_PICK_BIN = ROOT / "bin" / "tmux-close-pick"
SESSION_PICK_BIN = ROOT / "bin" / "tmux-session-pick"
PANE_SYNC_BIN = ROOT / "bin" / "tmux-pane-sync"
WINDOW_WRAP_BIN = ROOT / "bin" / "tmux-window-wrap"
AUTOHIDE_BIN = ROOT / "bin" / "tmux-status-autohide"


class TmuxClosePickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.node_bin = shutil.which("node")
        if not self.node_bin:
            self.skipTest("node is required for live AI pane close-pick tests")

        self.socket = f"close-pick-{os.getpid()}-{id(self)}-{time.time_ns()}"
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self.temp_dir.name)
        self.local_bin = self.home / ".local" / "bin"
        self.local_bin.mkdir(parents=True)
        (self.local_bin / "tmux-close-pick").symlink_to(CLOSE_PICK_BIN)
        (self.local_bin / "tmux-session-pick").symlink_to(SESSION_PICK_BIN)
        (self.local_bin / "tmux-pane-sync").symlink_to(PANE_SYNC_BIN)
        (self.local_bin / "tmux-window-wrap").symlink_to(WINDOW_WRAP_BIN)
        (self.local_bin / "tmux-status-autohide").symlink_to(AUTOHIDE_BIN)

        self.autohide_log = self.home / "autohide.log"
        self.autohide_spy = self._write_autohide_spy(self.autohide_log)

        self.env = os.environ.copy()
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env["HOME"] = str(self.home)
        self.env["TERM"] = "xterm-256color"
        self.env["AIPANE_TMUX"] = f"tmux -L {self.socket}"
        self.env["AIPANE_STATE_DIR"] = str(self.home / ".local/share/aipane")
        self.env["AIPANE_STATUS_AUTOHIDE_BIN"] = str(self.autohide_spy)
        self.env["AIPANE_STATUS_STATE_FILE"] = str(self.home / "statusline-state.json")

        self.clients: list[tuple[int, int]] = []
        self.output = bytearray()
        self.socket_path: str = ""

    def tearDown(self) -> None:
        for child_pid, master_fd in self.clients:
            try:
                os.close(master_fd)
            except OSError:
                pass
            try:
                os.kill(child_pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            for _ in range(50):
                try:
                    if os.waitpid(child_pid, os.WNOHANG)[0]:
                        break
                except ChildProcessError:
                    break
                time.sleep(0.02)
            else:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)
                except OSError:
                    pass
        subprocess.run(
            ["tmux", "-L", self.socket, "kill-server"],
            check=False,
            capture_output=True,
            env=self.env,
        )
        for key_src in (self.socket_path, f"tmux -L {self.socket}"):
            if not key_src:
                continue
            digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:12]
            for ext in ("json", "lock"):
                try:
                    (Path(tempfile.gettempdir()) / f"aipane-close-pick-{digest}.{ext}").unlink()
                except OSError:
                    pass
        self.temp_dir.cleanup()

    def _write_script(self, name: str, body: str) -> Path:
        path = self.home / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _write_autohide_spy(self, log_path: Path) -> Path:
        return self._write_script(
            "spy-autohide",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> {shlex.quote(str(log_path))}\n'
            "exit 0\n",
        )

    def _read_autohide_calls(self) -> list[str]:
        if not self.autohide_log.is_file():
            return []
        return [
            line.strip()
            for line in self.autohide_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-L", self.socket, *args],
            check=check,
            capture_output=True,
            text=True,
            env=self.env,
        )

    def run_pick(
        self,
        *args: str,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [str(CLOSE_PICK_BIN), *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def drain(self) -> None:
        for _, master_fd in self.clients:
            while True:
                try:
                    chunk = os.read(master_fd, 65536)
                    if not chunk:
                        break
                    self.output.extend(chunk)
                except (BlockingIOError, OSError):
                    break

    def wait_until(self, predicate, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.drain()
            if predicate():
                return True
            time.sleep(0.02)
        self.drain()
        return bool(predicate())

    def attach_client(self, session: str = "close") -> tuple[str, str, int]:
        before = set(self.list_clients().keys())
        child_pid, master_fd = pty.fork()
        if child_pid == 0:
            termios.tcsetwinsize(0, (40, 140))
            os.execvpe(
                "tmux",
                ["tmux", "-L", self.socket, "attach-session", "-t", session],
                self.env,
            )
        os.set_blocking(master_fd, False)
        self.clients.append((child_pid, master_fd))
        self.assertTrue(
            self.wait_until(lambda: bool(set(self.list_clients().keys()) - before))
        )
        clients = self.list_clients()
        new_pid = next(iter(set(clients.keys()) - before))
        return new_pid, clients[new_pid], master_fd

    def detach_client_index(self, idx: int) -> None:
        child_pid, master_fd = self.clients[idx]
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            os.kill(child_pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        for _ in range(50):
            try:
                if os.waitpid(child_pid, os.WNOHANG)[0]:
                    break
            except ChildProcessError:
                break
            time.sleep(0.02)

    def list_clients(self) -> dict[str, str]:
        res = self.tmux("list-clients", "-F", "#{client_pid}\x1f#{client_name}", check=False)
        if res.returncode != 0:
            return {}
        out: dict[str, str] = {}
        for line in res.stdout.splitlines():
            parts = line.split("\x1f", 1)
            if len(parts) == 2 and parts[0].isdigit():
                out[parts[0]] = parts[1]
        return out

    def client_key_table(self, client_name: str) -> str:
        res = self.tmux("display-message", "-p", "-c", client_name, "#{client_key_table}", check=False)
        return res.stdout.strip() if res.returncode == 0 else ""

    def window_opt(self, wid: str, name: str) -> str:
        return self.tmux("show-options", "-wqv", "-t", wid, name, check=False).stdout.strip()

    def window_opt_raw(self, wid: str, name: str) -> str:
        return self.tmux("show-options", "-wqv", "-t", wid, name, check=False).stdout.rstrip("\n")

    def pane_opt(self, pid: str, name: str) -> str:
        return self.tmux("show-options", "-pqv", "-t", pid, name, check=False).stdout.strip()

    def global_env(self, name: str) -> str:
        res = self.tmux("show-environment", "-gh", name, check=False)
        if res.returncode != 0:
            return ""
        line = res.stdout.strip()
        prefix = f"{name}="
        return line[len(prefix) :] if line.startswith(prefix) else ""

    def is_zoomed(self, wid: str) -> bool:
        return self.tmux("display-message", "-p", "-t", wid, "#{window_zoomed_flag}").stdout.strip() == "1"

    def active_pane(self, wid: str) -> str:
        return self.tmux("display-message", "-p", "-t", wid, "#{pane_id}").stdout.strip()

    def list_panes(self, wid: str) -> list[str]:
        res = self.tmux("list-panes", "-t", wid, "-F", "#{pane_id}", check=False)
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def list_windows(self) -> list[str]:
        res = self.tmux("list-windows", "-a", "-F", "#{window_id}", check=False)
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def last_messages(self) -> str:
        return self.tmux("show-messages", check=False).stdout

    def store_path(self) -> Path:
        assert self.socket_path
        digest = hashlib.sha256(self.socket_path.encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / f"aipane-close-pick-{digest}.json"

    def write_dsh_session(self, pane_id: str, sid: str) -> Path:
        pane_pid = int(self.tmux("display-message", "-p", "-t", pane_id, "#{pane_pid}").stdout.strip())
        sock_path = self.tmux("display-message", "-p", "#{socket_path}").stdout.strip()
        srv_pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        rt = self.home / ".dsh/aipane/sessions" / f"{pane_pid}.json"
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt.write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": pane_pid,
                    "pane_id": pane_id,
                    "socket": sock_path,
                    "server_pid": srv_pid,
                    "session_id": sid,
                    "cwd": str(self.home),
                    "updated_at": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )
        return rt

    def start_server(self, first_cmd: str = "cat", session: str = "close") -> tuple[str, str, str]:
        p1 = self.tmux(
            "-f", "/dev/null", "new-session", "-d", "-P", "-F", "#{pane_id}",
            "-s", session, "-x", "140", "-y", "40", first_cmd,
        ).stdout.strip()
        self.tmux("set-option", "-g", "base-index", "1")
        self.tmux("set-window-option", "-g", "pane-base-index", "1")
        self.tmux("set-option", "-g", "detach-on-destroy", "off")
        # Define the close-pick key table so tmux accepts `switch-client -T close-pick`.
        self.tmux("bind-key", "-T", "close-pick", "Escape", "switch-client", "-T", "root")
        for k in ("HOME", "AIPANE_TMUX", "AIPANE_STATE_DIR", "AIPANE_STATUS_AUTOHIDE_BIN", "AIPANE_STATUS_STATE_FILE"):
            self.tmux("set-environment", "-g", k, self.env[k])
        self.socket_path = self.tmux("display-message", "-p", "#{socket_path}").stdout.strip()
        wid = self.tmux("display-message", "-p", "-t", p1, "#{window_id}").stdout.strip()
        sid = self.tmux("display-message", "-p", "-t", p1, "#{session_id}").stdout.strip()
        # Re-index first pane to 1 if new-session started with base-index 0.
        self.tmux("move-window", "-s", wid, "-t", f"{session}:1", check=False)
        return sid, wid, p1

    def node_sleep_cmd(self) -> str:
        assert self.node_bin is not None
        return f"{self.node_bin} -e 'setTimeout(() => {{}}, 120000)'"

    def test_one_pane_rejection_two_pane_entry_repress_cancel_and_zoom_restore(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        cpid, cname, _ = self.attach_client()

        # 1-pane window must reject cleanly without setting state or calling autohide hold.
        res = self.run_pick("enter", wid, cpid, cname)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}"), "")
        self.assertEqual(self._read_autohide_calls(), [])
        self.assertIn("Close pick needs at least 2 panes (use Cmd+W)", self.last_messages())

        # Split to 2 panes, zoom origin p1, then enter -> unzooms, initializes empty draft & holds autohide.
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        self.tmux("select-pane", "-t", p1)
        self.tmux("resize-pane", "-Z", "-t", wid)
        self.assertTrue(self.is_zoomed(wid))

        res = self.run_pick("enter", wid, cpid, cname)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertFalse(self.is_zoomed(wid))
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), " ")
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "0")
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "draft")
        self.assertEqual(self.window_opt(wid, "@aipane-close-origin"), p1)
        self.assertEqual(self.window_opt(wid, "@aipane-close-cursor"), p1)
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "cat")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "cat")
        self.assertTrue(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}").startswith(f"{wid}|"))
        self.assertEqual(self._read_autohide_calls(), [f"hold pick {sid}"])

        # Re-pressing enter on same window by same client cancels cleanly, restores zoom & releases autohide.
        res = self.run_pick("enter", wid, cpid, cname)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.active_pane(wid), p1)
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "")
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}"), "")
        self.assertFalse(self.store_path().exists())
        self.assertEqual(self._read_autohide_calls(), [f"hold pick {sid}", f"release pick {sid}"])
        self.assertIn("Close pick cancelled", self.last_messages())

        # Empty-draft submit cancels cleanly + restores zoom without killing anything.
        self.run_pick("enter", wid, cpid, cname)
        self.assertFalse(self.is_zoomed(wid))
        res = self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.assertIn("Close pick cancelled (no panes selected)", self.last_messages())

    def test_selection_actions_cursor_cycling_ten_panes_and_pick_shells_skips_agent_and_unknown(self) -> None:
        sid, wid, p1 = self.start_server(self.node_sleep_cmd())
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        # Pane 4 is a dead pane (remain-on-exit on -> kind="dead", tag="dead").
        self.tmux("set-window-option", "-t", wid, "remain-on-exit", "on")
        p4 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p3, "true").stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.tmux("display-message", "-p", "-t", p4, "#{pane_dead}").stdout.strip() == "1"
            )
        )
        self.tmux("set-window-option", "-t", wid, "remain-on-exit", "off")
        self.tmux("select-layout", "-t", wid, "tiled")
        self.write_dsh_session(p1, "dsh-11111111-1111-4111-8111")
        self.tmux("select-pane", "-t", p2)

        # Custom pane-agent-status wrapper: p2 -> none, p3 -> unknown (fail-safe).
        wrap_stub = self._write_script(
            "stub-wrap-mixed",
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == 'pane-agent-status':\n"
            "    pane = sys.argv[sys.argv.index('--pane') + 1] if '--pane' in sys.argv else ''\n"
            f"    if pane == {p2!r}:\n"
            "        print('none')\n"
            "    else:\n"
            "        print('unknown')\n"
            "    sys.exit(0)\n"
            "sys.exit(0)\n",
        )
        env_stub = {"AIPANE_WINDOW_WRAP_BIN": str(wrap_stub)}
        cpid, cname, _ = self.attach_client()

        res = self.run_pick("enter", wid, cpid, cname, sid, env_overrides=env_stub)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "dsh")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "cat")
        self.assertEqual(self.pane_opt(p3, "@aipane-close-tag"), "unknown")
        self.assertEqual(self.pane_opt(p4, "@aipane-close-tag"), "dead")

        # pick-shells must select ONLY verified plain shell (p2) and dead (p4), skipping agent (p1) and unknown (p3).
        self.run_pick("pick-shells", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p2, p4])
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "2")

        # pick-invert flips {p2, p4} -> {p1, p3}.
        self.run_pick("pick-invert", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1, p3])

        # pick-others selects all except origin (p2) -> {p1, p3, p4}.
        self.run_pick("pick-others", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1, p3, p4])

        # pick-all selects all 4; pick-clear resets to empty.
        self.run_pick("pick-all", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1, p2, p3, p4])
        self.run_pick("pick-clear", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), " ")
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "0")

        # pick-index and pick-pane toggle individual panes; out-of-window pane shows notice without mutating.
        self.run_pick("pick-index", "1", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1])
        self.run_pick("pick-pane", p3, wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1, p3])
        self.run_pick("pick-pane", "%9999", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1, p3])
        self.run_pick("pick-index", "1", wid, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p3])
        self.run_pick("cancel", "--quiet", cpid, cname, env_overrides=env_stub)

        # >9 panes test: create 10 panes in a second window and verify cursor-prev/cursor-next + pick-cursor reach #10.
        w10 = self.tmux("new-window", "-P", "-F", "#{window_id}", "-t", "close", "cat").stdout.strip()
        p10_list = [self.list_panes(w10)[0]]
        for _ in range(9):
            new_p = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", w10, "cat").stdout.strip()
            self.tmux("select-layout", "-t", w10, "tiled")
            p10_list.append(new_p)
        p10_list = self.list_panes(w10)
        self.assertEqual(len(p10_list), 10)
        self.tmux("select-pane", "-t", p10_list[0])

        self.run_pick("enter", w10, cpid, cname, sid)
        self.assertEqual(self.window_opt(w10, "@aipane-close-cursor"), p10_list[0])
        # Wrap backward from pane #1 -> pane #10!
        self.run_pick("cursor-prev", w10, cpid, cname)
        self.assertEqual(self.window_opt(w10, "@aipane-close-cursor"), p10_list[9])
        self.run_pick("pick-cursor", w10, cpid, cname)
        self.assertEqual(self.window_opt(w10, "@aipane-close-draft").split(), [p10_list[9]])
        # Wrap forward from pane #10 -> pane #1 -> pane #2.
        self.run_pick("cursor-next", w10, cpid, cname)
        self.assertEqual(self.window_opt(w10, "@aipane-close-cursor"), p10_list[0])
        self.run_pick("cursor-next", w10, cpid, cname)
        self.assertEqual(self.window_opt(w10, "@aipane-close-cursor"), p10_list[1])
        # Single Enter closes plain pane #10 immediately.
        self.run_pick("submit", w10, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(len(self.list_panes(w10)), 9)
        self.assertNotIn(p10_list[9], self.list_panes(w10))

    def test_safe_non_ai_subset_closes_on_single_submit_focuses_origin_and_restores_zoom(self) -> None:
        sid, wid, p1 = self.start_server(self.node_sleep_cmd())
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, self.node_sleep_cmd()).stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        self.tmux("set-window-option", "-t", wid, "remain-on-exit", "on")
        p4 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p3, "true").stdout.strip()
        self.assertTrue(
            self.wait_until(
                lambda: self.tmux("display-message", "-p", "-t", p4, "#{pane_dead}").stdout.strip() == "1"
            )
        )
        self.tmux("set-window-option", "-t", wid, "remain-on-exit", "off")
        self.tmux("select-layout", "-t", wid, "tiled")
        self.write_dsh_session(p1, "dsh-11111111-1111-4111-8111")
        self.write_dsh_session(p2, "dsh-22222222-2222-4222-8222")
        self.tmux("select-pane", "-t", p1)
        self.tmux("resize-pane", "-Z", "-t", wid)
        self.assertTrue(self.is_zoomed(wid))
        cpid, cname, _ = self.attach_client()

        # Enter from zoomed state -> unzooms; pick-shells selects {p3 (cat), p4 (dead)}.
        self.run_pick("enter", wid, cpid, cname, sid)
        self.assertFalse(self.is_zoomed(wid))
        self.run_pick("pick-shells", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p3, p4])

        # Single submit closes both verified non-AI/dead panes immediately, restores focus & zoom to origin p1!
        res = self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.assertEqual(self.active_pane(wid), p1)
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "")
        self.assertFalse(self.store_path().exists())
        self.assertEqual(self._read_autohide_calls(), [f"hold pick {sid}", f"release pick {sid}"])
        self.assertIn("Closed 2 panes", self.last_messages())

    def test_risky_ai_and_unknown_two_step_confirm_back_disarm_and_activity_summary(self) -> None:
        sid, wid, p1 = self.start_server(self.node_sleep_cmd())
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        self.write_dsh_session(p1, "dsh-11111111-1111-4111-8111")
        # Mark p1 as busy (matching pane_current_command "node").
        p1_cmd = self.tmux("display-message", "-p", "-t", p1, "#{pane_current_command}").stdout.strip()
        self.tmux("set-option", "-p", "-t", p1, "@tmux-window-wrap-activity", p1_cmd)
        self.tmux("select-pane", "-t", p3)
        cpid, cname, _ = self.attach_client()

        # Enter with real tmux-window-wrap.
        self.run_pick("enter", wid, cpid, cname, sid)

        # Pressing y (confirm) directly from draft MUST NOT close!
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.run_pick("confirm", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "draft")
        self.assertIn(p1, self.list_panes(wid))
        self.assertIn("Press Enter first to review before pressing y", self.last_messages())

        # Submit with risky busy AI pane p1 + shell p2 -> enters confirm phase with summary.
        self.run_pick("pick-pane", p2, wid, cpid, cname)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "2 panes (1 AI, 1 busy)")
        self.assertEqual(self.list_panes(wid), [p1, p2, p3])

        # Second Enter (submit) in confirm MUST NOT close!
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.list_panes(wid), [p1, p2, p3])
        self.assertIn("Press y to close, n to edit, or Esc to cancel", self.last_messages())

        # 'n' (back) disarms confirm back to draft while preserving selection.
        self.run_pick("back", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "draft")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "")
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1, p2])

        # Re-enter confirm, then any cursor/pick action (cursor-next) MUST disarm confirm!
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.run_pick("cursor-next", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "draft")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "")
        # Confirming after disarm must NOT close.
        self.run_pick("confirm", wid, cpid, cname)
        self.assertEqual(self.list_panes(wid), [p1, p2, p3])

        # Mark p1 waiting as well, re-submit -> summary includes waiting, then confirm (y) closes {p1, p2}!
        self.tmux("set-option", "-p", "-t", p1, "@tmux-window-wrap-waiting", p1_cmd)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "2 panes (1 AI, 1 waiting)")
        self.run_pick("confirm", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p3])
        self.assertIn("Closed 2 panes", self.last_messages())

        # Fail-safe unknown pane test (detector unavailable -> AIPANE_WINDOW_WRAP_BIN missing).
        p4 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p3, "cat").stdout.strip()
        missing_env = {"AIPANE_WINDOW_WRAP_BIN": str(self.home / "does-not-exist-wrap")}
        self.run_pick("enter", wid, cpid, cname, sid, env_overrides=missing_env)
        self.assertEqual(self.pane_opt(p3, "@aipane-close-tag"), "unknown")
        self.assertEqual(self.pane_opt(p4, "@aipane-close-tag"), "unknown")
        # pick-shells must refuse all unknown panes.
        self.run_pick("pick-shells", wid, cpid, cname, env_overrides=missing_env)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "0")
        self.assertIn("No plain shell panes to select", self.last_messages())
        # Selecting one unknown pane must require confirm (y), never instant close!
        self.run_pick("pick-pane", p4, wid, cpid, cname, env_overrides=missing_env)
        self.run_pick("submit", wid, cpid, cname, env_overrides=missing_env)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "1 pane (1 unknown)")
        self.assertEqual(self.list_panes(wid), [p3, p4])
        self.run_pick("confirm", wid, cpid, cname, env_overrides=missing_env)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p3])

    def test_full_window_all_shells_requires_confirm_and_closes_window_atomically(self) -> None:
        sid, wid1, p1 = self.start_server("cat")
        # Create a second window so the session survives when wid1 is killed.
        wid2 = self.tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "close", "cat").stdout.strip()
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid1, "tiled")
        cpid, cname, _ = self.attach_client()

        self.run_pick("enter", wid1, cpid, cname, sid)
        self.run_pick("pick-all", wid1, cpid, cname)
        self.assertEqual(self.window_opt(wid1, "@aipane-close-draft-count"), "3")

        # Even with 0 AI panes, full-window selection MUST enter confirm with WINDOW summary!
        self.run_pick("submit", wid1, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid1, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid1, "@aipane-close-summary"), "WINDOW 3/3")
        self.assertIn(wid1, self.list_windows())

        # Second Enter does NOT kill window.
        self.run_pick("submit", wid1, cpid, cname)
        self.assertIn(wid1, self.list_windows())

        # Confirm (y) kills entire window atomically, returns client to root, releases autohide.
        self.run_pick("confirm", wid1, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertNotIn(wid1, self.list_windows())
        self.assertIn(wid2, self.list_windows())
        self.assertEqual(self.list_panes(wid1), [])
        self.assertFalse(self.store_path().exists())
        self.assertEqual(self._read_autohide_calls(), [f"hold pick {sid}", f"release pick {sid}"])
        self.assertIn("Closed window (3 panes)", self.last_messages())

    def test_origin_pane_killed_skips_zoom_restore_and_kills_non_origin_before_origin(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        p4 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p3, "cat").stdout.strip()
        p5 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p4, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        # Origin is p2 (middle pane), zoomed before entry.
        self.tmux("select-pane", "-t", p2)
        self.tmux("resize-pane", "-Z", "-t", wid)
        self.assertTrue(self.is_zoomed(wid))
        cpid, cname, _ = self.attach_client()

        # Spy tmux wrapper to capture exact kill-pane order and prove teardown precedes first kill.
        kill_log = self.home / "kill-order.log"
        real_tmux = shutil.which("tmux") or "tmux"
        tmux_spy = self._write_script(
            "spy-tmux",
            "#!/bin/sh\n"
            'args="$*"\n'
            'case "$args" in\n'
            '  *" kill-pane -t "*) \n'
            f'    draft=$({shlex.quote(real_tmux)} -L {shlex.quote(self.socket)} show-options -wqv -t {shlex.quote(wid)} @aipane-close-draft 2>/dev/null)\n'
            f'    envv=$({shlex.quote(real_tmux)} -L {shlex.quote(self.socket)} show-environment -gh AIPANE_CLOSE_PICK_{cpid} 2>/dev/null || true)\n'
            f'    printf "%s|draft=%s|env=%s\\n" "$args" "$draft" "$envv" >> {shlex.quote(str(kill_log))}\n'
            "    ;;\n"
            "esac\n"
            f'exec {shlex.quote(real_tmux)} "$@"\n',
        )
        spy_env = {"AIPANE_TMUX": f"{tmux_spy} -L {self.socket}"}

        self.run_pick("enter", wid, cpid, cname, sid, env_overrides=spy_env)
        self.assertFalse(self.is_zoomed(wid))
        # Select p1, p2 (origin), and p3 — leaving p4 and p5 (2 surviving panes).
        self.run_pick("pick-pane", p1, wid, cpid, cname, env_overrides=spy_env)
        self.run_pick("pick-pane", p2, wid, cpid, cname, env_overrides=spy_env)
        self.run_pick("pick-pane", p3, wid, cpid, cname, env_overrides=spy_env)

        self.run_pick("submit", wid, cpid, cname, env_overrides=spy_env)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p4, p5])
        # Even though 2 panes survive and window was zoomed, origin p2 was killed -> MUST NOT restore zoom!
        self.assertFalse(self.is_zoomed(wid))

        # Verify atomic batched kill order: non-origin (p1, p3) killed BEFORE origin (p2) in ONE tmux call,
        # and close-pick state was already torn down before that batch executed!
        lines = [line.strip() for line in kill_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        killed_order = re.findall(r"kill-pane -t (%\d+)", lines[0])
        self.assertEqual(killed_order, [p1, p3, p2])
        self.assertIn("|draft=|", lines[0])
        self.assertTrue(lines[0].endswith("|env="))

    def test_reverification_aborts_on_exit_classification_change_sid_change_and_confirm_escalation(self) -> None:
        sid, wid, p1 = self.start_server(self.node_sleep_cmd())
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, self.node_sleep_cmd()).stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        p4 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p3, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        self.write_dsh_session(p1, "dsh-11111111-1111-4111-8111")
        # p2 starts as plain node -e (no dsh session file yet -> classified "none").
        self.tmux("select-pane", "-t", p4)
        self.tmux("resize-pane", "-Z", "-t", wid)
        cpid, cname, _ = self.attach_client()

        # 1) Selected pane changes classification (none -> agent) before submit -> aborts without killing!
        self.run_pick("enter", wid, cpid, cname, sid)
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "node")
        self.run_pick("pick-pane", p2, wid, cpid, cname)
        self.write_dsh_session(p2, "dsh-22222222-2222-4222-8222")
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.list_panes(wid), [p1, p2, p3, p4])
        self.assertIn("Close aborted:", self.last_messages())

        # 2) Selected AI pane changes session_id before submit -> aborts without killing!
        self.run_pick("enter", wid, cpid, cname, sid)
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.write_dsh_session(p1, "dsh-99999999-9999-4999-8999")
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.list_panes(wid), [p1, p2, p3, p4])
        self.assertIn("session changed", self.last_messages())

        # 3) Selected AI pane escalates from idle -> busy AFTER entering confirm -> confirm aborts!
        self.run_pick("enter", wid, cpid, cname, sid)
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        p1_cmd = self.tmux("display-message", "-p", "-t", p1, "#{pane_current_command}").stdout.strip()
        self.tmux("set-option", "-p", "-t", p1, "@tmux-window-wrap-activity", p1_cmd)
        self.run_pick("confirm", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.list_panes(wid), [p1, p2, p3, p4])
        self.assertIn("became busy", self.last_messages())
        self.tmux("set-option", "-p", "-u", "-t", p1, "@tmux-window-wrap-activity")

        # 4) Selected pane exits before submit -> aborts cleanly without killing other selected panes!
        self.run_pick("enter", wid, cpid, cname, sid)
        self.run_pick("pick-pane", p3, wid, cpid, cname)
        self.run_pick("pick-pane", p4, wid, cpid, cname)
        self.tmux("kill-pane", "-t", p3)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p1, p2, p4])
        self.assertIn("exited", self.last_messages())

        # 5) Unselected pane exits AFTER entering confirm, turning subset into full-window -> confirm aborts!
        self.run_pick("enter", wid, cpid, cname, sid)
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.run_pick("pick-pane", p2, wid, cpid, cname)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertFalse(self.window_opt(wid, "@aipane-close-summary").startswith("WINDOW"))
        # Unselected p4 exits -> {p1, p2} now equals the ENTIRE window!
        self.tmux("kill-pane", "-t", p4)
        self.run_pick("confirm", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.assertIn("selection now covers entire window", self.last_messages())

    def test_check_layout_cancel_window_prune_clients_single_owner_and_hooks(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        cpid1, cname1, _ = self.attach_client()
        cpid2, cname2, _ = self.attach_client()

        # Single-owner per window: client 1 enters & picks p1; client 2 is rejected without disturbing client 1.
        self.run_pick("enter", wid, cpid1, cname1, sid)
        self.run_pick("pick-pane", p1, wid, cpid1, cname1)
        self.run_pick("enter", wid, cpid2, cname2, sid)
        self.assertEqual(self.client_key_table(cname1), "close-pick")
        self.assertEqual(self.client_key_table(cname2), "root")
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1])
        self.assertIn("Close pick already active in this window", self.last_messages())

        # check-layout tolerates pure terminal/status height reflow (identical pane IDs + zoom).
        for status in ("off", "2", "on"):
            self.tmux("set-option", "-t", "close", "status", status)
            self.run_pick("check-layout", wid)
            self.assertEqual(self.client_key_table(cname1), "close-pick", status)
            self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1], status)

        # check-layout cancels (without restoring zoom) when layout is rearranged at same size.
        self.tmux("select-layout", "-t", wid, "even-horizontal")
        self.run_pick("check-layout", wid)
        self.assertEqual(self.client_key_table(cname1), "root")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "")

        # cancel-window clears all state and releases autohide.
        before_calls = len(self._read_autohide_calls())
        self.run_pick("enter", wid, cpid1, cname1, sid)
        self.run_pick("pick-pane", p2, wid, cpid1, cname1)
        self.run_pick("cancel-window", "--quiet", "--no-restore-zoom", wid)
        self.assertEqual(self.client_key_table(cname1), "root")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid1}"), "")
        self.assertEqual(
            self._read_autohide_calls()[before_calls:],
            [f"hold pick {sid}", f"release pick {sid}"],
        )

        # prune-clients cleans up orphaned pick after owner client detaches, restoring zoom & releasing autohide.
        self.tmux("select-pane", "-t", p1)
        self.tmux("resize-pane", "-Z", "-t", wid)
        self.run_pick("enter", wid, cpid2, cname2, sid)
        self.assertFalse(self.is_zoomed(wid))
        self.detach_client_index(1)
        self.assertTrue(self.wait_until(lambda: cpid2 not in self.list_clients()))
        before_prune = len(self._read_autohide_calls())
        self.run_pick("prune-clients")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid2}"), "")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "")
        self.assertTrue(self.is_zoomed(wid))
        self.assertFalse(self.store_path().exists())
        self.assertEqual(self._read_autohide_calls()[before_prune:], [f"release pick {sid}"])

        # Real tmux [7396] hooks non-reentry: zoomed enter + submit close must not self-cancel or re-enter.
        self.tmux(
            "set-hook", "-g", "after-resize-pane[7396]",
            'if-shell -F "#{m/r:^.+$,#{E:##{AIPANE_CLOSE_PICK_#{client_pid}#}}}" '
            '{ run-shell -b -c / \'"$HOME/.local/bin/tmux-close-pick" cancel --quiet --no-restore-zoom "#{client_pid}" #{q:client_name}\' }',
        )
        self.tmux(
            "set-hook", "-g", "after-kill-pane[7396]",
            'if-shell -F "#{m/r:^ ,#{@aipane-close-draft}}" '
            '{ run-shell -b -c / \'"$HOME/.local/bin/tmux-close-pick" cancel-window --quiet --no-restore-zoom "#{window_id}"\' }',
        )
        self.tmux(
            "set-hook", "-g", "window-layout-changed[7396]",
            'if-shell -F "#{m/r:^ ,#{@aipane-close-draft}}" '
            '{ run-shell -b -c / \'"$HOME/.local/bin/tmux-close-pick" check-layout "#{window_id}"\' }',
        )
        self.assertTrue(self.is_zoomed(wid))
        self.run_pick("enter", wid, cpid1, cname1, sid)
        time.sleep(0.2)
        self.assertEqual(self.client_key_table(cname1), "close-pick")
        self.assertFalse(self.is_zoomed(wid))
        self.run_pick("pick-pane", p3, wid, cpid1, cname1)
        self.run_pick("submit", wid, cpid1, cname1)
        time.sleep(0.2)
        self.assertEqual(self.client_key_table(cname1), "root")
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.assertTrue(self.is_zoomed(wid))
        self.assertEqual(self.active_pane(wid), p1)

    def test_real_status_autohide_hold_and_release_integration(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat")
        self.tmux("set-option", "-g", "@aipane-status-auto-hide", "on")
        self.tmux("set-option", "-g", "@aipane-status-auto-hide-ms", "200")
        cpid, cname, _ = self.attach_client()

        real_env = dict(self.env)
        real_env["AIPANE_STATUS_AUTOHIDE_BIN"] = str(AUTOHIDE_BIN)
        real_env["TMUX"] = f"{self.socket_path},0,0"

        # Initialize autohide in hidden mode -> status off.
        init_res = subprocess.run(
            [str(AUTOHIDE_BIN), "init", sid],
            check=False,
            capture_output=True,
            text=True,
            env=real_env,
        )
        self.assertEqual(init_res.returncode, 0)
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", sid, "#{status}").stdout.strip(),
            "off",
        )

        # Enter close-pick -> wakes hidden statusline and holds pick.
        res = self.run_pick(
            "enter", wid, cpid, cname, sid,
            env_overrides={"AIPANE_STATUS_AUTOHIDE_BIN": str(AUTOHIDE_BIN)},
        )
        self.assertEqual(res.returncode, 0)
        self.assertNotEqual(
            self.tmux("display-message", "-p", "-t", sid, "#{status}").stdout.strip(),
            "off",
        )
        snum = sid.lstrip("$")
        self.assertIn("|pick", self.global_env(f"AIPANE_STATUS_AUTOHIDE_{snum}"))

        # Cancel close-pick -> releases pick hold -> transitions to peeking -> hides again after timeout.
        res = self.run_pick(
            "cancel", "--quiet", cpid, cname,
            env_overrides={"AIPANE_STATUS_AUTOHIDE_BIN": str(AUTOHIDE_BIN)},
        )
        self.assertEqual(res.returncode, 0)
        self.assertTrue(
            self.wait_until(
                lambda: self.tmux("display-message", "-p", "-t", sid, "#{status}").stdout.strip() == "off",
                timeout=3.0,
            )
        )

    def test_workstation_conf_end_to_end_keystrokes_red_chrome_and_cmd_w_cancel(self) -> None:
        p1 = self.tmux(
            "-f", "/dev/null", "new-session", "-d", "-P", "-F", "#{pane_id}",
            "-s", "ws", "-x", "140", "-y", "40", self.node_sleep_cmd(),
        ).stdout.strip()
        self.tmux("source-file", str(TMUX_WS))
        for k in ("HOME", "AIPANE_TMUX", "AIPANE_STATE_DIR", "AIPANE_STATUS_AUTOHIDE_BIN", "AIPANE_STATUS_STATE_FILE"):
            self.tmux("set-environment", "-g", k, self.env[k])
        self.socket_path = self.tmux("display-message", "-p", "#{socket_path}").stdout.strip()
        wid = self.tmux("display-message", "-p", "-t", p1, "#{window_id}").stdout.strip()
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        self.write_dsh_session(p1, "dsh-11111111-1111-4111-8111")
        self.tmux("select-pane", "-t", p2)
        _cpid, cname, fd = self.attach_client("ws")

        # Enter via Cmd+Opt+W (\x00X) -> red border chrome + CLOSE status pill + pane tags.
        os.write(fd, b"\x00X")
        self.assertTrue(
            self.wait_until(
                lambda: self.client_key_table(cname) == "close-pick"
                and self.window_opt(wid, "@aipane-close-phase") == "draft"
            )
        )
        self.assertEqual(self.tmux("display-message", "-p", "-t", p2, "#{E:pane-border-style}").stdout.strip(), "fg=red")
        self.assertIn("CLOSE 0/3", self.tmux("display-message", "-p", "-t", p2, "#{E:@aipane-close-status}").stdout)
        self.assertIn("[1 dsh]", self.tmux("display-message", "-p", "-t", p1, "#{E:pane-border-format}").stdout)
        self.assertIn("▸ ● [2 cat]", self.tmux("display-message", "-p", "-t", p2, "#{E:pane-border-format}").stdout)

        # Cmd+W (\x00x) while in close-pick cancels close-pick without killing any pane!
        os.write(fd, b"\x00x")
        self.assertTrue(
            self.wait_until(
                lambda: self.client_key_table(cname) == "root"
                and self.window_opt_raw(wid, "@aipane-close-draft") == ""
            )
        )
        self.assertEqual(self.list_panes(wid), [p1, p2, p3])

        # Re-enter, pick AI pane #1, Enter -> confirm pill + banner, 'n' -> back, Enter -> 'y' closes #1.
        os.write(fd, b"\x00X")
        self.assertTrue(self.wait_until(lambda: self.client_key_table(cname) == "close-pick" and self.window_opt(wid, "@aipane-close-phase") == "draft"))
        os.write(fd, b"1")
        self.assertTrue(self.wait_until(lambda: self.window_opt(wid, "@aipane-close-draft-count") == "1"))
        os.write(fd, b"\r")
        self.assertTrue(self.wait_until(lambda: self.window_opt(wid, "@aipane-close-phase") == "confirm"))
        self.assertIn("CONFIRM 1 pane (1 AI)", self.tmux("display-message", "-p", "-t", p2, "#{E:@aipane-close-status}").stdout)
        self.assertIn("y=CLOSE n=BACK", self.tmux("display-message", "-p", "-t", p2, "#{E:pane-border-format}").stdout)
        os.write(fd, b"n")
        self.assertTrue(self.wait_until(lambda: self.window_opt(wid, "@aipane-close-phase") == "draft"))
        os.write(fd, b"\r")
        self.assertTrue(self.wait_until(lambda: self.window_opt(wid, "@aipane-close-phase") == "confirm"))
        os.write(fd, b"y")
        self.assertTrue(
            self.wait_until(
                lambda: self.client_key_table(cname) == "root"
                and self.list_panes(wid) == [p2, p3]
            )
        )

    def test_pane_agent_status_fallback_agent_nonzero_fail_safe_and_cross_window_reentry(self) -> None:
        sid, wid1, p1 = self.start_server("cat")
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        p3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid1, "tiled")
        self.tmux("select-pane", "-t", p1)
        self.tmux("resize-pane", "-Z", "-t", wid1)

        wid2 = self.tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "close", "cat").stdout.strip()
        w2_p1 = self.list_panes(wid2)[0]
        w2_p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", w2_p1, "cat").stdout.strip()

        # Custom stub: p1 -> "agent" (no live_sessions entry), p2 -> exits non-zero (must fail-safe to unknown),
        # p3 / wid2 panes -> "none".
        wrap_stub = self._write_script(
            "stub-wrap-fallback",
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == 'pane-agent-status':\n"
            "    pane = sys.argv[sys.argv.index('--pane') + 1] if '--pane' in sys.argv else ''\n"
            f"    if pane == {p1!r}:\n"
            "        print('agent')\n"
            "        sys.exit(0)\n"
            f"    if pane == {p2!r}:\n"
            "        print('none')\n"
            "        sys.exit(1)\n"
            "    print('none')\n"
            "    sys.exit(0)\n"
            "sys.exit(0)\n",
        )
        env_stub = {"AIPANE_WINDOW_WRAP_BIN": str(wrap_stub)}
        cpid, cname, _ = self.attach_client()

        self.run_pick("enter", wid1, cpid, cname, sid, env_overrides=env_stub)
        self.assertFalse(self.is_zoomed(wid1))
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "cat")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "unknown")
        self.assertEqual(self.pane_opt(p3, "@aipane-close-tag"), "cat")

        # pick-shells selects ONLY p3 (verified none), skipping p1 (agent via pane-agent-status) and p2 (non-zero -> unknown).
        self.run_pick("pick-shells", wid1, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid1, "@aipane-close-draft").split(), [p3])

        # Selecting p1 (agent without session_id) must require confirm!
        self.run_pick("pick-clear", wid1, cpid, cname, env_overrides=env_stub)
        self.run_pick("pick-pane", p1, wid1, cpid, cname, env_overrides=env_stub)
        self.run_pick("submit", wid1, cpid, cname, env_overrides=env_stub)
        self.assertEqual(self.window_opt(wid1, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid1, "@aipane-close-summary"), "1 pane (1 AI)")

        # Same client entering close-pick in wid2 cleanly tears down wid1 (restoring wid1 zoom & clearing tags) first!
        self.run_pick("enter", wid2, cpid, cname, sid, env_overrides=env_stub)
        self.assertTrue(self.is_zoomed(wid1))
        self.assertEqual(self.window_opt_raw(wid1, "@aipane-close-draft"), "")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "")
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt_raw(wid2, "@aipane-close-draft"), " ")
        self.assertEqual(self.pane_opt(w2_p2, "@aipane-close-tag"), "cat")
        self.run_pick("cancel", "--quiet", cpid, cname, env_overrides=env_stub)

    def test_atomic_full_window_kill_preserves_late_added_pane_and_partial_guard_prevents_window_destruction(self) -> None:
        sid, wid1, p1 = self.start_server("cat")
        # Second window keeps the session alive across full-window tests.
        wid2 = self.tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "close", "cat").stdout.strip()
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid1, "tiled")
        cpid, cname, _ = self.attach_client()
        real_tmux = shutil.which("tmux") or "tmux"

        # 1) Full-window TOCTOU: confirm passes for {p1, p2}, then a brand-new unselected pane arrives
        # right before the kill batch runs. Target-locked kill MUST kill only {p1, p2} and keep the new pane!
        self.run_pick("enter", wid1, cpid, cname, sid)
        self.run_pick("pick-all", wid1, cpid, cname)
        self.run_pick("submit", wid1, cpid, cname)
        self.assertEqual(self.window_opt(wid1, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid1, "@aipane-close-summary"), "WINDOW 2/2")

        new_pane_file = self.home / "late-added-pane.txt"
        cmd_log = self.home / "full-window-cmds.log"
        race_add_tmux = self._write_script(
            "spy-tmux-race-add",
            "#!/bin/sh\n"
            'args="$*"\n'
            f'printf "%s\\n" "$args" >> {shlex.quote(str(cmd_log))}\n'
            'case "$args" in\n'
            f'  *"set-environment -gu AIPANE_CLOSE_PICK_{cpid}"*)\n'
            f'    if [ ! -f {shlex.quote(str(new_pane_file))} ]; then\n'
            f'      {shlex.quote(real_tmux)} -L {shlex.quote(self.socket)} split-window -d -P -F "#{{pane_id}}" -t {shlex.quote(wid1)} cat > {shlex.quote(str(new_pane_file))}\n'
            "    fi\n"
            "    ;;\n"
            "esac\n"
            f'exec {shlex.quote(real_tmux)} "$@"\n',
        )
        res = self.run_pick(
            "confirm", wid1, cpid, cname,
            env_overrides={"AIPANE_TMUX": f"{race_add_tmux} -L {self.socket}"},
        )
        self.assertEqual(res.returncode, 0)
        late_pane = new_pane_file.read_text(encoding="utf-8").strip()
        self.assertTrue(late_pane.startswith("%"))
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertIn(wid1, self.list_windows())
        self.assertEqual(self.list_panes(wid1), [late_pane])
        self.assertNotIn("kill-window", cmd_log.read_text(encoding="utf-8"))
        self.assertIn("window kept", self.last_messages())

        # 2) Partial-subset TOCTOU: select {s1, s2} leaving {s3} as surviving sibling; right before kill,
        # sibling s3 vanishes. Guarded tmux batch MUST refuse to destroy the window when window_panes hits 1!
        s1 = late_pane
        s2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", s1, "cat").stdout.strip()
        s3 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", s2, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid1, "tiled")
        self.tmux("select-pane", "-t", s3)

        self.run_pick("enter", wid1, cpid, cname, sid)
        self.run_pick("pick-pane", s1, wid1, cpid, cname)
        self.run_pick("pick-pane", s2, wid1, cpid, cname)

        sibling_killed_marker = self.home / "sibling-killed.marker"
        race_vanish_tmux = self._write_script(
            "spy-tmux-race-vanish",
            "#!/bin/sh\n"
            'args="$*"\n'
            'case "$args" in\n'
            f'  *"set-environment -gu AIPANE_CLOSE_PICK_{cpid}"*)\n'
            f'    if [ ! -f {shlex.quote(str(sibling_killed_marker))} ]; then\n'
            f'      : > {shlex.quote(str(sibling_killed_marker))}\n'
            f'      {shlex.quote(real_tmux)} -L {shlex.quote(self.socket)} kill-pane -t {shlex.quote(s3)}\n'
            "    fi\n"
            "    ;;\n"
            "esac\n"
            f'exec {shlex.quote(real_tmux)} "$@"\n',
        )
        res = self.run_pick(
            "submit", wid1, cpid, cname,
            env_overrides={"AIPANE_TMUX": f"{race_vanish_tmux} -L {self.socket}"},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertIn(wid1, self.list_windows())
        self.assertIn(wid2, self.list_windows())
        # s1 was killed while 2 panes existed; s2 survived because killing it would destroy the window without y!
        self.assertEqual(self.list_panes(wid1), [s2])
        self.assertIn("kept last pane to avoid closing window", self.last_messages())

    def test_custom_agent_status_command_option_is_honored_without_unsafe_fallback(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        cpid, cname, _ = self.attach_client()

        # 1) Custom detector script returning "agent" classifies plain cat panes as AI.
        custom_agent = self._write_script(
            "custom-agent-detector",
            "#!/bin/sh\nprintf 'agent\\n'\nexit 0\n",
        )
        self.tmux("set-option", "-g", "@aipane-agent-status-command", str(custom_agent))
        self.run_pick("enter", wid, cpid, cname, sid)
        self.run_pick("pick-shells", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "0")
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "1 pane (1 AI)")
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.run_pick("cancel", "--quiet", cpid, cname)

        # 2) Failing detector (/usr/bin/false) fail-safes to "unknown" (never "none").
        self.tmux("set-option", "-g", "@aipane-agent-status-command", "/usr/bin/false")
        self.run_pick("enter", wid, cpid, cname, sid)
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "unknown")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "unknown")
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "1 pane (1 unknown)")
        self.run_pick("cancel", "--quiet", cpid, cname)

        # 3) Missing custom detector path MUST NOT fall back to ROOT/bin/tmux-window-wrap.
        self.tmux(
            "set-option", "-g", "@aipane-agent-status-command",
            str(self.home / "missing-custom-detector"),
        )
        self.run_pick("enter", wid, cpid, cname, sid)
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "unknown")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "unknown")
        self.run_pick("cancel", "--quiet", cpid, cname)

        # 4) Default option value ("tmux-window-wrap") resolves real tmux-window-wrap and classifies cat as none.
        self.tmux("set-option", "-g", "@aipane-agent-status-command", "tmux-window-wrap")
        self.run_pick("enter", wid, cpid, cname, sid)
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "cat")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "cat")
        self.run_pick("cancel", "--quiet", cpid, cname)

    def test_pick_shells_clears_armed_ai_selection_in_ai_only_window(self) -> None:
        sid, wid, p1 = self.start_server(self.node_sleep_cmd())
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, self.node_sleep_cmd()).stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        self.write_dsh_session(p1, "dsh-11111111-1111-4111-8111")
        self.write_dsh_session(p2, "dsh-22222222-2222-4222-8222")
        cpid, cname, _ = self.attach_client()

        self.run_pick("enter", wid, cpid, cname, sid)
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "dsh")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "dsh")

        # Select AI pane p1, then invoke pick-shells (s): draft MUST be cleared to 0 panes!
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1])
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "1")

        self.run_pick("pick-shells", wid, cpid, cname)
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), " ")
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "0")
        self.assertIn("No plain shell panes to select", self.last_messages())

        # Submitting after pick-shells cancels cleanly instead of arming or closing p1.
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.assertIn("Close pick cancelled (no panes selected)", self.last_messages())

    def test_expected_cancel_guard_and_env_set_with_sid_before_autohide_hold(self) -> None:
        sid, wid1, p1 = self.start_server("cat")
        self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat")
        wid2 = self.tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "close", "cat").stdout.strip()
        w2_p1 = self.list_panes(wid2)[0]
        self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", w2_p1, "cat")
        # Define session-pick key table to prove stale cancel --expected does not hijack another picker.
        self.tmux("bind-key", "-T", "session-pick", "Escape", "switch-client", "-T", "root")
        cpid, cname, _ = self.attach_client()

        # Spy autohide that snapshots AIPANE_CLOSE_PICK_<cpid> at the exact moment `hold pick <sid>` runs.
        real_tmux = shutil.which("tmux") or "tmux"
        hold_env_log = self.home / "autohide-env-order.log"
        ordering_spy = self._write_script(
            "spy-autohide-order",
            "#!/bin/sh\n"
            f'env_line=$({shlex.quote(real_tmux)} -L {shlex.quote(self.socket)} show-environment -gh AIPANE_CLOSE_PICK_{cpid} 2>/dev/null || true)\n'
            f'printf "%s|%s\\n" "$*" "$env_line" >> {shlex.quote(str(hold_env_log))}\n'
            "exit 0\n",
        )
        spy_env = {"AIPANE_STATUS_AUTOHIDE_BIN": str(ordering_spy)}

        # 1) AIPANE_CLOSE_PICK_<pid> includes |<session_id> AND is set BEFORE `autohide hold pick <sid>` runs.
        self.run_pick("enter", wid1, cpid, cname, sid, env_overrides=spy_env)
        env1 = self.global_env(f"AIPANE_CLOSE_PICK_{cpid}")
        parts1 = env1.split("|")
        self.assertEqual(len(parts1), 3)
        self.assertEqual(parts1[0], wid1)
        self.assertTrue(parts1[1])
        self.assertEqual(parts1[2], sid)

        order_lines = [line.strip() for line in hold_env_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(order_lines[0], f"hold pick {sid}|AIPANE_CLOSE_PICK_{cpid}={env1}")

        # 2) Move close-pick to wid2 (new token env2); stale cancel --expected <env1> MUST be a total no-op!
        self.run_pick("enter", wid2, cpid, cname, sid, env_overrides=spy_env)
        env2 = self.global_env(f"AIPANE_CLOSE_PICK_{cpid}")
        self.assertNotEqual(env2, env1)
        self.assertTrue(env2.startswith(f"{wid2}|") and env2.endswith(f"|{sid}"))
        self.run_pick("pick-pane", w2_p1, wid2, cpid, cname, env_overrides=spy_env)

        res = self.run_pick("cancel", "--quiet", "--expected", env1, cpid, cname, env_overrides=spy_env)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid2, "@aipane-close-draft").split(), [w2_p1])
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}"), env2)

        # 3) Matching 2-field prefix (<wid2>|<token2>) DOES cancel wid2 cleanly.
        prefix2 = "|".join(env2.split("|")[:2])
        res = self.run_pick("cancel", "--quiet", "--expected", prefix2, cpid, cname, env_overrides=spy_env)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.window_opt_raw(wid2, "@aipane-close-draft"), "")
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}"), "")

        # 4) When NO close-pick exists and client is in session-pick, stale cancel --expected MUST NOT switch to root!
        self.tmux("switch-client", "-c", cname, "-T", "session-pick")
        self.assertEqual(self.client_key_table(cname), "session-pick")
        res = self.run_pick("cancel", "--quiet", "--expected", env2, cpid, cname, env_overrides=spy_env)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "session-pick")

        # If an orphaned env var still matches expected (with no store entry), unset ONLY that env without touching table.
        self.tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{cpid}", env2)
        res = self.run_pick("cancel", "--quiet", "--expected", env2, cpid, cname, env_overrides=spy_env)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}"), "")
        self.assertEqual(self.client_key_table(cname), "session-pick")

        # If an orphaned env var has a DIFFERENT value, do NOT unset it and do NOT touch client table.
        self.tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{cpid}", env1)
        res = self.run_pick("cancel", "--quiet", "--expected", env2, cpid, cname, env_overrides=spy_env)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}"), env1)
        self.assertEqual(self.client_key_table(cname), "session-pick")
        self.tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{cpid}")

    def test_cancel_window_expected_token_guard_and_defensive_cleanup(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat")
        cpid, cname, _ = self.attach_client()

        # Enter -> captures @aipane-close-token (token1), cancel -> unsets it.
        self.run_pick("enter", wid, cpid, cname, sid)
        token1 = self.window_opt(wid, "@aipane-close-token")
        self.assertTrue(token1)
        self.assertEqual(self.global_env(f"AIPANE_CLOSE_PICK_{cpid}").split("|")[1], token1)
        self.run_pick("cancel", "--quiet", cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-token"), "")

        # Re-enter same window -> fresh token2; stale --expected token1 MUST be a no-op!
        self.run_pick("enter", wid, cpid, cname, sid)
        token2 = self.window_opt(wid, "@aipane-close-token")
        self.assertTrue(token2)
        self.assertNotEqual(token2, token1)
        self.run_pick("pick-pane", p1, wid, cpid, cname)

        before_stale = len(self._read_autohide_calls())
        res = self.run_pick("cancel-window", "--quiet", "--no-restore-zoom", "--expected", token1, wid)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.window_opt(wid, "@aipane-close-token"), token2)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft").split(), [p1])
        self.assertEqual(self._read_autohide_calls()[before_stale:], [])

        # Matching --expected token2 DOES cancel the active pick and release autohide.
        res = self.run_pick("cancel-window", "--quiet", "--no-restore-zoom", "--expected", token2, wid)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.client_key_table(cname), "root")
        self.assertEqual(self.window_opt(wid, "@aipane-close-token"), "")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self._read_autohide_calls()[before_stale:], [f"release pick {sid}"])

        # Defensive cleanup without a store entry: mismatched token must NOT clear options or release autohide.
        self.tmux("set-option", "-w", "-t", wid, "@aipane-close-draft", " ")
        self.tmux("set-option", "-w", "-t", wid, "@aipane-close-token", "other123")
        before_def = len(self._read_autohide_calls())
        res = self.run_pick("cancel-window", "--quiet", "--expected", token1, wid)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.window_opt(wid, "@aipane-close-token"), "other123")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), " ")
        self.assertEqual(self._read_autohide_calls()[before_def:], [])

        # Matching token without a store entry cleans up options and releases autohide.
        res = self.run_pick("cancel-window", "--quiet", "--expected=other123", wid)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.window_opt(wid, "@aipane-close-token"), "")
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self._read_autohide_calls()[before_def:], [f"release pick {sid}"])

        # Orphaned draft with empty @aipane-close-token and no store entry is still cleaned up.
        self.tmux("set-option", "-w", "-t", wid, "@aipane-close-draft", " ")
        before_orphan = len(self._read_autohide_calls())
        res = self.run_pick("cancel-window", "--quiet", "--expected", token1, wid)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(self.window_opt_raw(wid, "@aipane-close-draft"), "")
        self.assertEqual(self._read_autohide_calls()[before_orphan:], [f"release pick {sid}"])

    def test_session_scoped_autohide_release_guard_across_two_windows(self) -> None:
        sid, wid1, p1 = self.start_server("cat")
        self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat")
        wid2 = self.tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-t", "close", "cat").stdout.strip()
        w2_p1 = self.list_panes(wid2)[0]
        self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", w2_p1, "cat")

        cpid1, cname1, _ = self.attach_client()
        cpid2, cname2, _ = self.attach_client()

        # Both windows enter close-pick concurrently in the same session.
        self.assertEqual(self.run_pick("enter", wid1, cpid1, cname1, sid).returncode, 0)
        self.assertEqual(self.run_pick("enter", wid2, cpid2, cname2, sid).returncode, 0)
        self.assertEqual(self._read_autohide_calls(), [f"hold pick {sid}", f"hold pick {sid}"])

        # Cancelling window A MUST NOT release session autohide while window B still holds close-pick.
        before_cancel_a = len(self._read_autohide_calls())
        self.assertEqual(self.run_pick("cancel", "--quiet", cpid1, cname1).returncode, 0)
        self.assertEqual(self.client_key_table(cname1), "root")
        self.assertEqual(self.client_key_table(cname2), "close-pick")
        self.assertEqual(self.window_opt_raw(wid1, "@aipane-close-draft"), "")
        self.assertEqual(self.window_opt_raw(wid2, "@aipane-close-draft"), " ")
        self.assertEqual(self._read_autohide_calls()[before_cancel_a:], [])

        # Cancelling window B (the last active close-pick in this session) DOES release autohide.
        self.assertEqual(self.run_pick("cancel", "--quiet", cpid2, cname2).returncode, 0)
        self.assertEqual(self.client_key_table(cname2), "root")
        self.assertEqual(self.window_opt_raw(wid2, "@aipane-close-draft"), "")
        self.assertFalse(self.store_path().exists())
        self.assertEqual(self._read_autohide_calls()[before_cancel_a:], [f"release pick {sid}"])

    def test_non_utf8_agent_status_output_falls_back_to_unknown(self) -> None:
        sid, wid, p1 = self.start_server("cat")
        p2 = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", p1, "cat").stdout.strip()
        self.tmux("select-layout", "-t", wid, "tiled")
        cpid, cname, _ = self.attach_client()

        raw_bytes_detector = self._write_script(
            "custom-non-utf8-detector",
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stdout.buffer.write(b'\\xff\\xfe\\n')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.exit(0)\n",
        )
        self.tmux("set-option", "-g", "@aipane-agent-status-command", str(raw_bytes_detector))

        res = self.run_pick("enter", wid, cpid, cname, sid)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.client_key_table(cname), "close-pick")
        self.assertEqual(self.pane_opt(p1, "@aipane-close-tag"), "unknown")
        self.assertEqual(self.pane_opt(p2, "@aipane-close-tag"), "unknown")

        # Must be treated as fail-safe unknown: pick-shells skips it and submit arms confirm.
        self.run_pick("pick-shells", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-draft-count"), "0")
        self.run_pick("pick-pane", p1, wid, cpid, cname)
        self.run_pick("submit", wid, cpid, cname)
        self.assertEqual(self.window_opt(wid, "@aipane-close-phase"), "confirm")
        self.assertEqual(self.window_opt(wid, "@aipane-close-summary"), "1 pane (1 unknown)")
        self.assertEqual(self.list_panes(wid), [p1, p2])
        self.run_pick("cancel", "--quiet", cpid, cname)


if __name__ == "__main__":
    unittest.main()

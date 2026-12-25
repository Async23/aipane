"""Structural tests for public Ghostty/tmux workstation fragments.

Drives the shipped conf files under conf/ (not re-implemented copies).
"""

from __future__ import annotations

import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
README_CN = ROOT / "README_CN.md"
GHOSTTY_CONF = ROOT / "conf" / "ghostty-tmux.conf"
TMUX_WS = ROOT / "conf" / "tmux-workstation.conf"
TMUX_WRAP = ROOT / "conf" / "tmux-window-wrap.conf"
WRAP_BIN = ROOT / "bin" / "tmux-window-wrap"
DOCTOR_BIN = ROOT / "bin" / "aipane-doctor"
WINDOW_JUMP_BIN = ROOT / "bin" / "tmux-window-jump"
LAYOUT_CYCLE_BIN = ROOT / "bin" / "tmux-layout-cycle"
PANE_SYNC_BIN = ROOT / "bin" / "tmux-pane-sync"
RENAME_BIN = ROOT / "bin" / "tmux-rename-window-popup"
PICKER_BIN = ROOT / "bin" / "tmux-session-picker"
SESSION_PICK_BIN = ROOT / "bin" / "tmux-session-pick"
CLOSE_POPUP_BIN = ROOT / "bin" / "tmux-close-window-popup"
COLOUR_PALETTE_BIN = ROOT / "bin" / "tmux-colour-palette"
CHEATSHEET = ROOT / "docs" / "cheatsheet.md"
WS_DOC = ROOT / "docs" / "ghostty-tmux-workstation.md"


class GhosttyFragmentTests(unittest.TestCase):
    def test_ghostty_fragment_defines_one_shot_cmd_bridge_and_shift_enter(self):
        text = GHOSTTY_CONF.read_text(encoding="utf-8")
        self.assertIn("keybind = cmd+s=text:\\x00", text)
        self.assertNotIn("keybind = cmd+s=unbind", text)
        self.assertIn("keybind = cmd+alt+left_bracket=text:\\x00(", text)
        self.assertIn("keybind = cmd+alt+right_bracket=text:\\x00)", text)
        self.assertIn("keybind = super+alt+p=text:\\x00Q", text)
        self.assertIn("keybind = super+alt+y=text:\\x00y", text)
        self.assertIn("keybind = super+alt+shift+y=text:\\x00Y", text)
        self.assertIn("keybind = super+alt+o=text:\\x00O", text)
        self.assertIn("keybind = super+alt+shift+o=text:\\x00R", text)
        self.assertIn("keybind = super+alt+k=text:\\x00K", text)
        self.assertIn("keybind = super+alt+w=unbind", text)
        self.assertIn("keybind = super+alt+w=text:\\x00X", text)
        self.assertIn("keybind = cmd+t=text:\\x00c", text)
        self.assertIn("keybind = cmd+d=text:\\x00|", text)
        self.assertIn("keybind = cmd+b=text:\\x00T", text)
        self.assertIn("keybind = super+alt+i=text:\\x00B", text)
        self.assertNotIn("super+alt+shift+i", text)
        self.assertIn("keybind = shift+enter=text:\\x0a", text)
        self.assertIn("macos-option-as-alt = true", text)
        for digit in range(10):
            self.assertIn(
                f"keybind = cmd+digit_{digit}=text:\\x00{digit}", text
            )
        # public fragment must not pin personal fonts
        self.assertNotIn("font-family", text)


class TmuxWorkstationFragmentTests(unittest.TestCase):
    def test_copy_mode_goto_matches_absolute_line_numbers(self):
        socket = f"ws-copy-goto-{os.getpid()}-{id(self)}"
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"
        child_pid = master_fd = None
        terminal_output = bytearray()

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args], check=check,
                capture_output=True, text=True, env=environment,
            )

        def state(expression: str) -> str:
            return tmux("display-message", "-p", "-t", pane, expression).stdout.strip()

        def wait_until(predicate) -> bool:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if master_fd is not None:
                    while True:
                        try:
                            chunk = os.read(master_fd, 65536)
                            if not chunk:
                                break
                            terminal_output.extend(chunk)
                        except BlockingIOError:
                            break
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        def enter_line(line) -> None:
            terminal_output.clear()
            os.write(master_fd, b":")
            self.assertTrue(wait_until(lambda: b"(goto line)" in terminal_output))
            os.write(master_fd, f"{line}\r".encode())

        def jump(line: int, expected: int | None = None) -> None:
            enter_line(line)
            expected = line if expected is None else expected
            self.assertTrue(
                wait_until(lambda: state("#{e|+:#{copy_position},#{copy_cursor_y}}") == str(expected)),
                f":{line} left cursor on {state('#{copy_cursor_line}')}; "
                f"viewport starts at {state('#{copy_position}')}; "
                f"terminal output: {bytes(terminal_output[-1000:])!r}",
            )

        try:
            pane = tmux(
                "-f", "/dev/null", "new-session", "-d", "-P", "-F", "#{pane_id}",
                "-s", "copy-goto", "-x", "80", "-y", "24", "seq 1 200; sleep 120",
            ).stdout.strip()
            tmux("source-file", str(TMUX_WS))
            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (24, 80))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", "copy-goto"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            self.assertTrue(wait_until(lambda: bool(tmux("list-clients").stdout)))
            self.assertTrue(wait_until(
                lambda: "200" in tmux("capture-pane", "-p", "-t", pane).stdout.splitlines()
            ))
            # Drive the physical bridge's NUL + v, then the actual : prompt.
            os.write(master_fd, b"\x00v")
            self.assertTrue(wait_until(lambda: state("#{pane_in_mode}") == "1"))
            for line in (120, 1, 200, 125, 120):
                jump(line)
                self.assertEqual(state("#{copy_cursor_line}"), str(line))
            # The trailing blank line is also part of the buffer. Clamp large
            # requests there without trying to repeat billions of movements.
            jump(4294967296, expected=int(state("#{copy_position_limit}")))
            jump(0, expected=1)
            jump(120)

            # Keep the selection anchor while jumping in either direction.
            os.write(master_fd, b"V")
            self.assertTrue(wait_until(lambda: state("#{selection_present}") == "1"))
            jump(125)
            tmux("send-keys", "-t", pane, "-X", "copy-selection-and-cancel")
            self.assertEqual(
                tmux("show-buffer").stdout.strip(),
                "\n".join(str(line) for line in range(120, 126)),
            )
            os.write(master_fd, b"\x00v")
            self.assertTrue(wait_until(lambda: state("#{pane_in_mode}") == "1"))
            jump(125)
            os.write(master_fd, b"V")
            self.assertTrue(wait_until(lambda: state("#{selection_present}") == "1"))
            jump(120)
            tmux("send-keys", "-t", pane, "-X", "copy-selection-and-cancel")
            self.assertEqual(
                tmux("show-buffer").stdout.strip(),
                "\n".join(str(line) for line in range(120, 126)),
            )
            # With legacy numbering, retain tmux's native offset semantics.
            os.write(master_fd, b"\x00v")
            self.assertTrue(wait_until(lambda: state("#{pane_in_mode}") == "1"))
            tmux("set-option", "-w", "-t", pane, "copy-mode-line-numbers", "off")
            cursor_y = state("#{copy_cursor_y}")
            enter_line(120)
            self.assertTrue(wait_until(lambda: state("#{scroll_position}") == "120"))
            self.assertEqual(state("#{copy_cursor_y}"), cursor_y)
        finally:
            tmux("kill-server", check=False)
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                os.waitpid(child_pid, 0)

    def test_status_menu_kill_guards_every_pane_in_the_clicked_window(self):
        socket = f"ws-window-menu-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        terminal_output = bytearray()
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"
        environment["PATH"] = f"{ROOT / 'bin'}{os.pathsep}{environment['PATH']}"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def drain_terminal() -> bytes:
            output = b""
            if master_fd is not None:
                while True:
                    try:
                        chunk = os.read(master_fd, 65536)
                        if not chunk:
                            break
                        output += chunk
                        terminal_output.extend(chunk)
                    except BlockingIOError:
                        break
            return output

        def wait_until(predicate, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                drain_terminal()
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        def window_ids() -> set[str]:
            return set(
                tmux("list-windows", "-t", "window-menu", "-F", "#{window_id}")
                .stdout.splitlines()
            )

        def menu_count(centered: bool = False) -> int:
            return sum(
                (": display-popup" if centered else ": display-menu") in line
                and (not centered or "-x C -y C" in line)
                for line in tmux("show-messages", "-t", client).stdout.splitlines()
            )

        def new_target(command: str = "sleep 120") -> str:
            return tmux(
                "new-window", "-d", "-P", "-F", "#{window_id}",
                "-t", "window-menu:1", "-n", "target", command,
            ).stdout.strip()

        def invoke_menu_kill(*, option: bool = False) -> int:
            # Separate clicks so tmux does not interpret them as DoubleClick3.
            time.sleep(0.35)
            terminal_output.clear()
            menus = menu_count()
            prompts = menu_count(centered=True)
            # SGR mouse events hit the inactive window's actual status range.
            button = 10 if option else 2
            os.write(
                master_fd,
                f"\x1b[<{button};9;30M\x1b[<{button};9;30m".encode(),
            )
            self.assertTrue(
                wait_until(lambda: menu_count() > menus),
                "right-click did not open the window status menu:\n"
                + tmux("show-messages", "-t", client).stdout,
            )
            tmux("send-keys", "-K", "-c", client, "X")
            return prompts

        def assert_guarded(target: str, *, option: bool = False) -> None:
            prompts = invoke_menu_kill(option=option)
            self.assertTrue(
                wait_until(
                    lambda: menu_count(centered=True) > prompts
                    or target not in window_ids()
                ),
                "the window menu Kill action did not resolve",
            )
            self.assertIn(
                target, window_ids(),
                "window menu Kill destroyed an Agent/unknown window without "
                "confirmation",
            )
            self.assertGreater(menu_count(centered=True), prompts)
            self.assertTrue(
                wait_until(lambda: b"\x1b[?1003h" in terminal_output),
                "close popup did not enable input",
            )
            self.assertEqual(
                tmux("display-message", "-p", "-t", "window-menu", "#{window_id}")
                .stdout.strip(),
                active_window,
                "right-clicking an inactive tab changed the active window",
            )

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "window-menu",
                "-x", "100", "-y", "30", "sleep 120",
            )
            tmux("source-file", str(TMUX_WS))
            tmux("set-option", "-g", "@aipane-agent-status-command", str(WRAP_BIN))
            tmux("set-option", "-g", "renumber-windows", "off")
            tmux("set-option", "-g", "status-position", "bottom")
            tmux(
                "set-option", "-g", "status-format[0]",
                "#[range=window|0]ACTIVE#[norange] "
                "#[range=window|1]TARGET#[norange]",
            )
            active_window = tmux(
                "display-message", "-p", "-t", "window-menu:0", "#{window_id}",
            ).stdout.strip()
            target = new_target()
            tmux("split-window", "-d", "-t", target, "sleep 120")

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (30, 100))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", "window-menu"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            client = ""
            for _ in range(100):
                client = tmux("list-clients", "-F", "#{client_name}").stdout.strip()
                if client:
                    break
                time.sleep(0.02)
            self.assertTrue(client, "tmux client did not attach")
            initial_output = b""
            for _ in range(100):
                initial_output += drain_terminal()
                if b"TARGET" in initial_output:
                    break
                time.sleep(0.02)
            self.assertIn(b"TARGET", initial_output)

            # A plain window closes immediately, without touching the active tab.
            prompts = invoke_menu_kill()
            self.assertTrue(wait_until(lambda: target not in window_ids()))
            self.assertEqual(menu_count(centered=True), prompts)
            self.assertIn(active_window, window_ids())

            with tempfile.TemporaryDirectory() as raw_tmp:
                fake_agent = Path(raw_tmp) / "codex"
                fake_agent.symlink_to("/bin/sleep")
                # The original reported case: one last pane running an Agent.
                target = new_target(f"{fake_agent} 120")
                assert_guarded(target)
                tmux("send-keys", "-K", "-c", client, "y")
                self.assertTrue(wait_until(lambda: target not in window_ids()))
                self.assertIn(active_window, window_ids())

                target = new_target()
                agent_pane = tmux(
                    "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", target,
                    f"{fake_agent} 120",
                ).stdout.strip()
                # The selected pane is ordinary; the Agent runs in another pane.
                self.assertNotEqual(
                    tmux("display-message", "-p", "-t", target, "#{pane_id}")
                    .stdout.strip(), agent_pane,
                )
                detected = subprocess.run(
                    [str(WRAP_BIN), "pane-agent-status", "--socket-name", socket,
                     "--pane", agent_pane],
                    check=True, capture_output=True, text=True, env=environment,
                ).stdout.strip()
                self.assertEqual(detected, "agent")

                assert_guarded(target)
                tmux("send-keys", "-K", "-c", client, "n")
                self.assertIn(target, window_ids())
                assert_guarded(target, option=True)
                tmux("send-keys", "-K", "-c", client, "Escape")
                self.assertIn(target, window_ids())
                assert_guarded(target)
                # A tab can move while its prompt is open. Keep the original ID.
                tmux("move-window", "-s", target, "-t", "window-menu:2")
                replacement = new_target()
                tmux("send-keys", "-K", "-c", client, "y")
                self.assertTrue(wait_until(lambda: target not in window_ids()))
                self.assertIn(active_window, window_ids())
                self.assertIn(replacement, window_ids())
                tmux("kill-window", "-t", replacement)

                # Even a reassuring stdout value is unknown if detection failed.
                detector = Path(raw_tmp) / "detector's command"
                detector.write_text("#!/bin/sh\nprintf 'none\\n'\nexit 1\n")
                detector.chmod(0o755)
                tmux("set-option", "-g", "@aipane-agent-status-command", str(detector))
                target = new_target()
                assert_guarded(target)
                tmux("send-keys", "-K", "-c", client, "y")
                self.assertTrue(wait_until(lambda: target not in window_ids()))

            # Failure to classify also needs a confirmation, including Option-click.
            tmux(
                "set-option", "-g", "@aipane-agent-status-command",
                str(ROOT / "bin" / "missing-agent-detector"),
            )
            target = new_target()
            assert_guarded(target, option=True)
            tmux("send-keys", "-K", "-c", client, "n")
            self.assertIn(target, window_ids())
            self.assertIn(active_window, window_ids())
        finally:
            tmux("kill-server", check=False)
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                for _ in range(50):
                    if os.waitpid(child_pid, os.WNOHANG)[0]:
                        break
                    time.sleep(0.02)
                else:
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)

    def test_last_agent_close_popup_uses_click_coordinates(self):
        socket = f"ws-last-agent-mouse-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        terminal_output = bytearray()
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"
        environment["PATH"] = f"{ROOT / 'bin'}{os.pathsep}{environment['PATH']}"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check, capture_output=True, text=True, env=environment,
            )

        def window_ids() -> set[str]:
            return set(
                tmux(
                    "list-windows", "-t", "last-agent-mouse", "-F", "#{window_id}",
                ).stdout.splitlines()
            )

        def wait_until(predicate, timeout: float = 2.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if master_fd is not None:
                    try:
                        while chunk := os.read(master_fd, 65536):
                            terminal_output.extend(chunk)
                    except BlockingIOError:
                        pass
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        try:
            with tempfile.TemporaryDirectory() as raw_tmp:
                fake_agent = Path(raw_tmp) / "codex"
                fake_agent.symlink_to("/bin/sleep")
                tmux(
                    "-f", "/dev/null", "new-session", "-d", "-s",
                    "last-agent-mouse", "-x", "100", "-y", "30", "sleep 120",
                )
                tmux("source-file", str(TMUX_WS))
                tmux("set-option", "-g", "@aipane-agent-status-command", str(WRAP_BIN))
                agent_window = tmux(
                    "new-window", "-P", "-F", "#{window_id}",
                    "-t", "last-agent-mouse:", f"{fake_agent} 120",
                ).stdout.strip()
                agent_pane = tmux(
                    "display-message", "-p", "-t", agent_window, "#{pane_id}",
                ).stdout.strip()
                detected = subprocess.run(
                    [str(WRAP_BIN), "pane-agent-status", "--socket-name", socket,
                     "--pane", agent_pane],
                    check=True, capture_output=True, text=True, env=environment,
                ).stdout.strip()
                self.assertEqual(detected, "agent")

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    termios.tcsetwinsize(0, (30, 100))
                    os.execvpe(
                        "tmux", ["tmux", "-L", socket, "attach-session", "-t", "last-agent-mouse"],
                        environment,
                    )
                os.set_blocking(master_fd, False)
                client = ""
                for _ in range(100):
                    client = tmux("list-clients", "-F", "#{client_name}").stdout.strip()
                    if client:
                        break
                    time.sleep(0.02)
                self.assertTrue(client, "tmux client did not attach")

                def open_popup() -> None:
                    terminal_output.clear()
                    tmux("switch-client", "-c", client, "-T", "prefix")
                    tmux("send-keys", "-K", "-c", client, "x")
                    self.assertTrue(
                        wait_until(lambda: b"\x1b[?1003h" in terminal_output),
                        "last Agent pane did not open the confirmation popup",
                    )
                    self.assertIn(agent_window, window_ids())

                def hover_from_outside(row: int) -> None:
                    terminal_output.clear()
                    # SGR 35 is buttonless motion. Moving outside and then
                    # inside must redraw the popup, without choosing an item.
                    os.write(
                        master_fd,
                        f"\x1b[<35;10;25M\x1b[<35;50;{row}M".encode(),
                    )
                    self.assertTrue(
                        wait_until(lambda: any(
                            label in terminal_output for label in (b"Cancel", b"Close window")
                        )),
                        "mouse motion dismissed the confirmation popup",
                    )
                    self.assertIn(
                        agent_window, window_ids(),
                        "hovering Close window confirmed without a click",
                    )

                # A 100x30 client centers Cancel at (50, 14) and Close window
                # at (50, 15). Cancellation must consume the popup, so a later
                # y goes to the pane and cannot close the Agent window.
                open_popup()
                hover_from_outside(14)
                terminal_output.clear()
                # Leave the pointer over Cancel while the keyboard selects
                # Close window. The click must use its own coordinates.
                os.write(master_fd, b"\x1b[B")
                self.assertTrue(
                    wait_until(lambda: b"Close window" in terminal_output),
                    "the Down key did not redraw the popup selection",
                )
                terminal_output.clear()
                os.write(master_fd, b"\x1b[<0;50;14M\x1b[<0;50;14m")
                self.assertTrue(
                    wait_until(lambda: b"\x1b[?1003l" in terminal_output),
                    "clicking Cancel did not dismiss the popup",
                )
                self.assertIn(
                    agent_window, window_ids(),
                    "clicking Cancel executed the keyboard-selected Close window",
                )
                tmux("send-keys", "-K", "-c", client, "y")
                self.assertIn(agent_window, window_ids())

                for key in ("n", "Escape", "Enter"):
                    open_popup()
                    terminal_output.clear()
                    tmux("send-keys", "-K", "-c", client, key)
                    self.assertTrue(
                        wait_until(lambda: b"\x1b[?1003l" in terminal_output),
                        f"{key} did not cancel the initial popup",
                    )
                    tmux("send-keys", "-K", "-c", client, "y")
                    self.assertIn(agent_window, window_ids())

                open_popup()
                hover_from_outside(15)
                # A click outside a native popup is ignored. The explicit
                # cancellation actions remain n, Escape, or the Cancel row.
                os.write(master_fd, b"\x1b[<0;10;25M\x1b[<0;10;25m")
                tmux("send-keys", "-K", "-c", client, "Up")
                terminal_output.clear()
                # The pointer is still over Close window, but the keyboard
                # now selects Cancel. Click must still choose Close window.
                os.write(master_fd, b"\x1b[<0;50;15M\x1b[<0;50;15m")
                self.assertTrue(
                    wait_until(lambda: agent_window not in window_ids()),
                    "clicking Close window used the keyboard-selected Cancel",
                )

                # No motion event is required before the first click, and
                # Enter still follows keyboard selection.
                for decision in (b"\x1b[<0;50;15M\x1b[<0;50;15m", b"\x1b[B\x1b[B\r"):
                    agent_window = tmux(
                        "new-window", "-P", "-F", "#{window_id}",
                        "-t", "last-agent-mouse:", f"{fake_agent} 120",
                    ).stdout.strip()
                    open_popup()
                    os.write(master_fd, decision)
                    self.assertTrue(
                        wait_until(lambda: agent_window not in window_ids()),
                        "an explicit click or keyboard confirmation did not close the window",
                    )
        finally:
            tmux("kill-server", check=False)
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                for _ in range(50):
                    if os.waitpid(child_pid, os.WNOHANG)[0]:
                        break
                    time.sleep(0.02)
                else:
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)

    def test_kill_pane_only_confirms_for_a_last_agent_pane(self):
        socket = f"ws-kill-pane-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        terminal_output = bytearray()
        client_environment = os.environ.copy()
        client_environment.pop("TMUX", None)
        client_environment.pop("TMUX_PANE", None)
        client_environment["TERM"] = "xterm-256color"
        client_environment["PATH"] = f"{ROOT / 'bin'}{os.pathsep}{client_environment['PATH']}"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=client_environment,
            )

        def window_ids() -> set[str]:
            return set(
                tmux(
                    "list-windows",
                    "-t",
                    "kill-pane",
                    "-F",
                    "#{window_id}",
                ).stdout.splitlines()
            )

        def wait_until(predicate, timeout: float = 2.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if master_fd is not None:
                    try:
                        while chunk := os.read(master_fd, 65536):
                            terminal_output.extend(chunk)
                    except BlockingIOError:
                        pass
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        try:
            tmux(
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "kill-pane",
                "sleep 30",
            )
            tmux(
                "set-option",
                "-g",
                "@aipane-agent-status-command",
                str(WRAP_BIN),
            )
            tmux("source-file", str(TMUX_WS))
            guarded_window = tmux(
                "display-message",
                "-p",
                "-t",
                "kill-pane",
                "#{window_id}",
            ).stdout.strip()
            tmux("new-window", "-d", "-t", "kill-pane:", "sleep 30")
            tmux("select-window", "-t", guarded_window)
            tmux("split-window", "-d", "-t", guarded_window, "sleep 30")

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (30, 100))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", "kill-pane"],
                    client_environment,
                )
            os.set_blocking(master_fd, False)

            client = ""
            for _ in range(50):
                client = tmux(
                    "list-clients", "-F", "#{client_name}"
                ).stdout.strip()
                if client:
                    break
                time.sleep(0.02)
            self.assertTrue(client, "tmux client did not attach")

            def invoke_kill_pane_binding() -> None:
                terminal_output.clear()
                tmux("switch-client", "-c", client, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client, "x")

            def centered_prompt_count() -> int:
                return tmux("show-messages", "-t", client).stdout.count(
                    "command: display-popup"
                )

            def popup_key(key: str) -> None:
                self.assertTrue(
                    wait_until(lambda: b"\x1b[?1003h" in terminal_output),
                    "close popup did not enable input",
                )
                terminal_output.clear()
                tmux("send-keys", "-K", "-c", client, key)
                self.assertTrue(
                    wait_until(lambda: b"\x1b[?1003l" in terminal_output),
                    "close popup did not finish after a decision",
                )

            # Multiple panes use the immediate cleanup path.
            invoke_kill_pane_binding()
            panes = tmux(
                "display-message",
                "-p",
                "-t",
                guarded_window,
                "#{window_panes}",
            ).stdout.strip()
            self.assertEqual(
                panes, "1", "prefix+x did not immediately close a split pane"
            )

            # A non-Agent last pane closes without entering a confirmation prompt.
            invoke_kill_pane_binding()
            self.assertTrue(
                wait_until(lambda: guarded_window not in window_ids()),
                "prefix+x prompted before closing a non-Agent window",
            )

            with tempfile.TemporaryDirectory() as raw_tmp:
                fake_agent = Path(raw_tmp) / "codex"
                fake_agent.symlink_to("/bin/sleep")
                agent_window = tmux(
                    "new-window",
                    "-d",
                    "-P",
                    "-F",
                    "#{window_id}",
                    "-t",
                    "kill-pane:",
                    f"{fake_agent} 30",
                ).stdout.strip()
                tmux("switch-client", "-c", client, "-t", agent_window)

                prompts = centered_prompt_count()
                invoke_kill_pane_binding()
                wait_until(
                    lambda: centered_prompt_count() > prompts
                    or agent_window not in window_ids()
                )
                self.assertIn(
                    agent_window,
                    window_ids(),
                    "prefix+x closed an Agent window without confirmation",
                )
                self.assertGreater(centered_prompt_count(), prompts)

                popup_key("n")
                self.assertIn(agent_window, window_ids())

                prompts = centered_prompt_count()
                invoke_kill_pane_binding()
                self.assertTrue(
                    wait_until(lambda: centered_prompt_count() > prompts),
                    "prefix+x did not show the centered popup again after cancel",
                )
                popup_key("y")
                self.assertTrue(
                    wait_until(lambda: agent_window not in window_ids()),
                    "confirming the centered prompt did not close the Agent "
                    f"window:\n{tmux('show-messages', '-t', client).stdout}",
                )

            tmux(
                "set-option",
                "-g",
                "@aipane-agent-status-command",
                str(ROOT / "bin" / "missing-agent-detector"),
            )
            unknown_window = tmux(
                "new-window",
                "-d",
                "-P",
                "-F",
                "#{window_id}",
                "-t",
                "kill-pane:",
                "sleep 30",
            ).stdout.strip()
            tmux("switch-client", "-c", client, "-t", unknown_window)

            prompts = centered_prompt_count()
            invoke_kill_pane_binding()
            wait_until(
                lambda: centered_prompt_count() > prompts
                or unknown_window not in window_ids()
            )
            self.assertIn(
                unknown_window,
                window_ids(),
                "an unavailable Agent detector allowed the window to close",
            )
            self.assertGreater(centered_prompt_count(), prompts)
            popup_key("n")
            tmux("set-option", "-g", "@aipane-close-window-popup-command", "/missing/close-popup")
            prompts = centered_prompt_count()
            invoke_kill_pane_binding()
            self.assertTrue(
                wait_until(lambda: b"Close cancelled" in terminal_output),
                "a missing confirmation program was not reported",
            )
            self.assertEqual(centered_prompt_count(), prompts)
            self.assertIn(unknown_window, window_ids())
        finally:
            tmux("kill-server", check=False)
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                for _ in range(50):
                    if os.waitpid(child_pid, os.WNOHANG)[0]:
                        break
                    time.sleep(0.02)
                else:
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)

    def test_workstation_sets_c_space_prefix_and_broadcast(self):
        text = TMUX_WS.read_text(encoding="utf-8")
        self.assertIn("set -g prefix C-Space", text)
        self.assertIn("synchronize-panes", text)
        self.assertIn("window_zoomed_flag", text)
        self.assertIn("bind v copy-mode", text)
        self.assertIn("bind P display-popup", text)
        self.assertIn("bind Q {", text)
        self.assertIn('if-shell \'test -x "$HOME/.local/bin/tmux-session-picker"\'', text)
        self.assertIn("tmux-session-picker", text)
        self.assertIn("AIPANE_PICKER_ORIGIN_PANE=#{pane_id}", text)
        self.assertIn("set -goq @aipane-markdown-app ''", text)
        self.assertIn("bind y run-shell", text)
        self.assertIn("bind O run-shell", text)
        self.assertIn("bind R run-shell", text)
        self.assertIn("bind -n DoubleClick1Status", text)
        self.assertIn("unbind -n MouseDown1Border", text)
        self.assertIn("bind -n DoubleClick1Border resize-pane -Z -t =", text)
        self.assertIn("bind -n MouseDown3Border display-menu", text)
        self.assertIn("bind -n M-MouseDown3Border display-menu", text)
        self.assertIn("unbind A", text)
        self.assertNotIn("unbind O", text)
        self.assertNotIn("Typora", text)
        self.assertNotIn("bind A display-popup", text)
        self.assertIn("bind , {", text)
        self.assertIn("run-shell -C 'display-popup", text)
        self.assertIn("AIPANE_RENAME_WINDOW_TARGET=#{window_id}", text)
        self.assertIn("-w 52 -h 5", text)
        self.assertIn('-T "#[align=centre] Rename window #I "', text)
        self.assertIn("tmux-rename-window-popup", text)
        self.assertIn("tmux-colour-palette", text)
        self.assertIn("tmux-shot-capture", text)
        self.assertIn("set -goq @aipane-pane-border-idle 'colour7'", text)
        self.assertIn("set -goq @aipane-pane-border-active-idle 'blue'", text)
        self.assertIn("set -g @aipane-close-picking", text)
        self.assertIn("set -g @aipane-close-status", text)
        self.assertIn("set -g @aipane-status-pills", text)
        self.assertIn('set -g status-right "#{E:@aipane-status-pills}', text)
        self.assertIn("tmux-close-pick", text)
        self.assertIn("AIPANE_CLOSE_PICK_", text)
        self.assertIn("display-menu", text)
        self.assertIn("-x C -y C", text)
        self.assertNotIn('confirm-before -p "Close last pane', text)
        # Shell-executed bindings must quote session IDs via #{q:session_id};
        # only tmux's upstream run-shell -C session menu passes #{session_id}.
        self.assertNotIn(
            "#{session_id}",
            text.replace("{switch-client -t=#{session_id}#}", ""),
        )
        self.assertTrue(WINDOW_JUMP_BIN.is_file())
        self.assertTrue(os.access(WINDOW_JUMP_BIN, os.X_OK))
        self.assertTrue(PANE_SYNC_BIN.is_file())
        self.assertTrue(os.access(PANE_SYNC_BIN, os.X_OK))
        self.assertTrue(RENAME_BIN.is_file())
        self.assertTrue(os.access(RENAME_BIN, os.X_OK))
        self.assertTrue(PICKER_BIN.is_file())
        self.assertTrue(os.access(PICKER_BIN, os.X_OK))
        self.assertTrue(SESSION_PICK_BIN.is_file())
        self.assertTrue(os.access(SESSION_PICK_BIN, os.X_OK))
        self.assertTrue(COLOUR_PALETTE_BIN.is_file())
        # stay a fragment: no TPM / no personal home paths
        self.assertNotIn("@plugin", text)
        self.assertNotIn("/Users/", text)

    def test_window_wrap_fragment_and_binary_exist(self):
        self.assertTrue(TMUX_WRAP.is_file())
        self.assertTrue(WRAP_BIN.is_file())
        wrap = TMUX_WRAP.read_text(encoding="utf-8")
        self.assertIn("tmux-window-wrap render", wrap)
        self.assertIn("status-format[0]", wrap)

    def test_workstation_sources_cleanly_in_tmux(self):
        socket = f"ws-frag-{Path(__file__).stat().st_mtime_ns}"
        try:
            subprocess.run(
                [
                    "tmux",
                    "-L",
                    socket,
                    "-f",
                    "/dev/null",
                    "new-session",
                    "-d",
                    "-s",
                    "t",
                    "sleep 5",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["tmux", "-L", socket, "source-file", str(TMUX_WS)],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["tmux", "-L", socket, "source-file", str(TMUX_WRAP)],
                check=True,
                capture_output=True,
                text=True,
            )
            prefix = subprocess.run(
                ["tmux", "-L", socket, "display-message", "-p", "#{prefix}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(prefix, "C-Space")
            base_index = subprocess.run(
                ["tmux", "-L", socket, "show-options", "-gqv", "base-index"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(base_index, "1")
            first_window = subprocess.run(
                [
                    "tmux", "-L", socket, "new-session", "-d", "-P",
                    "-F", "#{window_index}", "-s", "from-one", "sleep 5",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(first_window, "1")
            jump_timeout = subprocess.run(
                [
                    "tmux",
                    "-L",
                    socket,
                    "show-options",
                    "-g",
                    "-v",
                    "@tmux-window-jump-timeout-ms",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(jump_timeout, "700")
            keys = subprocess.run(
                ["tmux", "-L", socket, "list-keys", "-T", "prefix"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertRegex(keys, re.compile(r"prefix\s+B\s+.*AIPANE_CLOSE_PICK_.*tmux-pane-sync.*synchronize-panes"))
            self.assertRegex(keys, re.compile(r"prefix\s+e\s+.*AIPANE_CLOSE_PICK_.*tmux-pane-sync.*edit"))
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+x\s+.*@aipane-close-draft.*#\{window_id\}\|\*.*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel"
                ),
            )
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+y\s+.*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel --quiet --expected.*aipane-sessions.*yank"
                ),
            )
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+O\s+.*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel --quiet --expected"
                    r".*AIPANE_SESSION_PICK_.*tmux-session-pick.*cancel --quiet"
                    r".*AIPANE_SYNC_PICK_.*tmux-pane-sync.*cancel --quiet"
                    r".*aipane-sessions.*open --mode last --app=.* -- "
                ),
            )
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+R\s+.*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel --quiet --expected"
                    r".*AIPANE_SESSION_PICK_.*tmux-session-pick.*cancel --quiet"
                    r".*AIPANE_SYNC_PICK_.*tmux-pane-sync.*cancel --quiet"
                    r".*aipane-sessions.*open --mode session --app=.* -- "
                ),
            )
            markdown_app = subprocess.run(
                ["tmux", "-L", socket, "show-options", "-gqv", "@aipane-markdown-app"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(markdown_app, "")
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+X\s+.*@aipane-close-draft.*#\{window_id\}\|\*.*AIPANE_CLOSE_PICK_"
                    r".*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel --quiet --expected"
                    r".*AIPANE_SESSION_PICK_.*tmux-session-pick.*cancel --quiet"
                    r".*@aipane-close-window-command.*AIPANE_SYNC_PICK_.*AIPANE_SESSION_PICK_.*tmux-close-pick.*enter"
                ),
            )
            sync_pick_keys = subprocess.run(
                ["tmux", "-L", socket, "list-keys", "-T", "sync-pick"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+Enter\s+.*commit"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+q\s+.*cancel"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+Escape\s+.*cancel"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+MouseDown1Border\s+.*pick-pane"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+DoubleClick1Border\s+.*switch-client -T sync-pick"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+MouseDown3Border\s+.*switch-client -T sync-pick"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+M-MouseDown3Border\s+.*switch-client -T sync-pick"))
            self.assertRegex(sync_pick_keys, re.compile(r"sync-pick\s+Any\s+.*switch-client -T sync-pick"))
            self.assertRegex(keys, re.compile(r"prefix\s+Y\s+.*AIPANE_CLOSE_PICK_.*tmux-session-pick.*enter"))
            session_pick_keys = subprocess.run(
                ["tmux", "-L", socket, "list-keys", "-T", "session-pick"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+Enter\s+.*commit"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+Space\s+.*pick-current"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+o\s+.*pick-others"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+a\s+.*pick-all"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+c\s+.*pick-clear"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+f\s+.*toggle-format"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+q\s+.*cancel"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+Escape\s+.*cancel"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+MouseDown1Pane\s+.*pick-pane"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+MouseDown1Border\s+.*pick-pane"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+DoubleClick1Border\s+.*switch-client -T session-pick"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+MouseDown3Border\s+.*switch-client -T session-pick"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+M-MouseDown3Border\s+.*switch-client -T session-pick"))
            self.assertRegex(session_pick_keys, re.compile(r"session-pick\s+Any\s+.*switch-client -T session-pick"))
            close_pick_keys = subprocess.run(
                ["tmux", "-L", socket, "list-keys", "-T", "close-pick"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            for digit in range(1, 10):
                self.assertRegex(
                    close_pick_keys,
                    re.compile(rf"close-pick\s+{digit}\s+.*switch-client -T close-pick.*pick-index {digit}"),
                )
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+Space\s+.*switch-client -T close-pick.*pick-cursor"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+Tab\s+.*switch-client -T close-pick.*cursor-next"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+BTab\s+.*switch-client -T close-pick.*cursor-prev"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+o\s+.*switch-client -T close-pick.*pick-others"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+s\s+.*switch-client -T close-pick.*pick-shells"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+a\s+.*switch-client -T close-pick.*pick-all"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+i\s+.*switch-client -T close-pick.*pick-invert"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+c\s+.*switch-client -T close-pick.*pick-clear"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+MouseDown1Pane\s+.*switch-client -T close-pick.*pick-pane"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+MouseDown1Border\s+.*switch-client -T close-pick.*pick-pane"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+DoubleClick1Border\s+.*switch-client -T close-pick"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+MouseDown3Border\s+.*switch-client -T close-pick"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+M-MouseDown3Border\s+.*switch-client -T close-pick"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+WheelUpPane\s+.*switch-client -T close-pick"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+WheelDownPane\s+.*switch-client -T close-pick"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+MouseDown1Status\s+.*cancel --quiet.*switch-client -t ="))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+Enter\s+.*submit"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+y\s+.*confirm"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+n\s+.*back"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+Escape\s+.*cancel"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+q\s+.*cancel"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+C-c\s+.*cancel"))
            self.assertRegex(close_pick_keys, re.compile(r"close-pick\s+Any\s+.*switch-client -T close-pick"))

            idle_border = subprocess.run(
                ["tmux", "-L", socket, "show-options", "-gqv", "@aipane-pane-border-idle"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            active_idle_border = subprocess.run(
                ["tmux", "-L", socket, "show-options", "-gqv", "@aipane-pane-border-active-idle"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(idle_border, "colour7")
            self.assertEqual(active_idle_border, "blue")
            status_pills = subprocess.run(
                ["tmux", "-L", socket, "show-options", "-gqv", "@aipane-status-pills"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(
                status_pills,
                "#{E:@aipane-close-status}#{E:@aipane-session-status}#{E:@aipane-sync-status}",
            )
            self.assertEqual(
                subprocess.run(
                    ["tmux", "-L", socket, "display-message", "-p", "#{E:pane-border-style}"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip(),
                "fg=colour7",
            )
            self.assertEqual(
                subprocess.run(
                    ["tmux", "-L", socket, "display-message", "-p", "#{E:pane-active-border-style}"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip(),
                "fg=blue",
            )
            subprocess.run(
                ["tmux", "-L", socket, "set-option", "-g", "@aipane-pane-border-idle", "colour240"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["tmux", "-L", socket, "set-option", "-g", "@aipane-pane-border-active-idle", "colour39"],
                check=True, capture_output=True, text=True,
            )
            self.assertEqual(
                subprocess.run(
                    ["tmux", "-L", socket, "display-message", "-p", "#{E:pane-border-style}"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip(),
                "fg=colour240",
            )
            self.assertEqual(
                subprocess.run(
                    ["tmux", "-L", socket, "display-message", "-p", "#{E:pane-active-border-style}"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip(),
                "fg=colour39",
            )
            hooks = (
                subprocess.run(
                    ["tmux", "-L", socket, "show-hooks", "-g"],
                    check=True, capture_output=True, text=True,
                ).stdout
                + "\n"
                + subprocess.run(
                    ["tmux", "-L", socket, "show-hooks", "-gw"],
                    check=True, capture_output=True, text=True,
                ).stdout
            )
            for hook_name in (
                "after-select-window[7396]",
                "after-new-window[7396]",
                "after-select-pane[7396]",
                "after-split-window[7396]",
                "after-resize-pane[7396]",
                "window-layout-changed[7396]",
                "pane-exited[7396]",
                "after-kill-pane[7396]",
                "client-session-changed[7396]",
                "client-detached[7396]",
            ):
                self.assertIn(hook_name, hooks)
            for hook_name in (
                "after-select-window[7396]",
                "after-new-window[7396]",
                "after-select-pane[7396]",
                "after-split-window[7396]",
                "after-resize-pane[7396]",
                "pane-exited[7396]",
                "after-kill-pane[7396]",
                "client-session-changed[7396]",
            ):
                matching_lines = [
                    line for line in hooks.splitlines() if line.startswith(hook_name)
                ]
                self.assertTrue(matching_lines, f"missing hook line for {hook_name}")
                self.assertIn("--expected", matching_lines[0], f"{hook_name} must pass --expected")
            for hook_name in ("pane-exited[7396]", "after-kill-pane[7396]"):
                matching_lines = [
                    line for line in hooks.splitlines() if line.startswith(hook_name)
                ]
                self.assertIn(
                    "@aipane-close-token",
                    matching_lines[0],
                    f"{hook_name} must capture @aipane-close-token",
                )
            self.assertRegex(
                keys,
                re.compile(r"prefix\s+T\s+.*status.*run-shell -b -c /.*set-option status off"),
            )
            self.assertRegex(keys, re.compile(r"prefix\s+v\s+.*copy-mode"))
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+P\s+.*display-popup.*tmux-colour-palette"
                ),
            )
            switch_usage = subprocess.check_output(
                ["tmux", "-L", socket, "list-commands", "switch-client"], text=True
            )
            cycle_order = " -O name" if "-O " in switch_usage else ""
            self.assertRegex(keys, rf"(?m)prefix\s+\(\s+switch-client -p{cycle_order}$")
            self.assertRegex(keys, rf"(?m)prefix\s+\)\s+switch-client -n{cycle_order}$")
            self.assertRegex(keys, r"(?m)prefix\s+s\s+choose-tree -Zs -O name$")
            self.assertRegex(keys, r"(?m)prefix\s+m\s+choose-tree -s -O name .*move-window -t .*%%")
            self.assertRegex(keys, re.compile(r"prefix\s+Q\s+.*display-popup"))
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+Q\s+.*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel --quiet --expected"
                    r".*display-popup.*tmux-session-picker"
                ),
            )
            for digit in range(10):
                self.assertRegex(
                    keys,
                    re.compile(
                        rf"prefix\s+{digit}\s+.*run-shell"
                        rf".*tmux-window-jump.*select {digit}"
                        rf".*select-window.*:={digit}"
                    ),
                )
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+,\s+.*run-shell -C.*display-popup"
                    r".*align=centre"
                    r".*AIPANE_RENAME_WINDOW_TARGET=#\{window_id\}"
                    r".*tmux-rename-window-popup"
                ),
            )
            self.assertRegex(
                keys,
                re.compile(
                    r"prefix\s+,\s+.*AIPANE_CLOSE_PICK_.*tmux-close-pick.*cancel --quiet --expected"
                    r".*run-shell -C.*display-popup.*tmux-rename-window-popup"
                ),
            )
            root_keys = subprocess.run(
                ["tmux", "-L", socket, "list-keys", "-T", "root"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            for key_name, cmd_pattern in (
                (r"M-<", r"if-shell -F .*window_start_flag.*move-window -a -t.*swap-window -d -t :-1"),
                (r"M->", r"if-shell -F .*window_end_flag.*move-window -b -t :\^.*swap-window -d -t :\+1"),
                (r"M-S-<", r"if-shell -F .*window_start_flag.*move-window -a -t.*swap-window -d -t :-1"),
                (r"M-S->", r"if-shell -F .*window_end_flag.*move-window -b -t :\^.*swap-window -d -t :\+1"),
                (r"M-H", r"resize-pane -L 2"),
                (r"M-J", r"resize-pane -D 2"),
                (r"M-K", r"resize-pane -U 2"),
                (r"M-L", r"resize-pane -R 2"),
                (r"M-S-H", r"resize-pane -L 2"),
                (r"M-S-J", r"resize-pane -D 2"),
                (r"M-S-K", r"resize-pane -U 2"),
                (r"M-S-L", r"resize-pane -R 2"),
                (r"DoubleClick1Border", r"resize-pane -Z -t ="),
                (r"DoubleClick1Status", r".*resize-pane -Z -t =.*"),
                (r"MouseDown3Border", r"display-menu.*Copy Session Ref.*Copy Raw Session ID.*Open Last Reply.*Open Full Session.*Pin Last Reply.*Clean Reader Windows"),
                (r"M-MouseDown3Border", r"display-menu.*Copy Session Ref.*Copy Raw Session ID.*Open Last Reply.*Open Full Session.*Pin Last Reply.*Clean Reader Windows"),
            ):
                self.assertRegex(
                    root_keys,
                    re.compile(rf"root\s+{key_name}\s+{cmd_pattern}"),
                )
            self.assertNotRegex(root_keys, re.compile(r"root\s+MouseDown1Border\b"))
            fmt0 = subprocess.run(
                [
                    "tmux",
                    "-L",
                    socket,
                    "show-options",
                    "-g",
                    "-v",
                    "status-format[0]",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertIn("tmux-window-wrap", fmt0)
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                capture_output=True,
            )

    def test_close_pick_hooks_and_bindings_wiring_live(self):
        socket = f"ws-close-wiring-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None

        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            fake_home = tmp / "home"
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            log_file = tmp / "calls.jsonl"

            def install_logger(name: str, extra: str = "") -> Path:
                script = bin_dir / name
                script.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    f"{extra}"
                    f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
                    f"    fh.write(json.dumps({{'bin': {name!r}, 'argv': sys.argv[1:]}}) + '\\n')\n",
                    encoding="utf-8",
                )
                script.chmod(0o755)
                return script

            install_logger("tmux-close-pick", extra="import time; time.sleep(0.03)\n")
            install_logger("tmux-session-pick", extra="import time; time.sleep(0.05)\n")
            install_logger("aipane-sessions")
            install_logger("tmux-rename-window-popup")
            install_logger("tmux-session-picker")

            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            environment["TERM"] = "xterm-256color"
            environment["HOME"] = str(fake_home)

            def tmux(*args: str, check: bool = True):
                return subprocess.run(
                    ["tmux", "-L", socket, *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=environment,
                )

            def drain_pty() -> None:
                if master_fd is None:
                    return
                while True:
                    try:
                        if not os.read(master_fd, 65536):
                            break
                    except BlockingIOError:
                        break

            def read_calls() -> list[dict]:
                if not log_file.exists():
                    return []
                lines = [
                    line for line in log_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                return [json.loads(line) for line in lines]

            def clear_calls() -> None:
                if log_file.exists():
                    log_file.unlink()

            def wait_until(predicate, timeout: float = 3.0) -> bool:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    drain_pty()
                    if predicate():
                        return True
                    time.sleep(0.02)
                return predicate()

            try:
                tmux(
                    "-f", "/dev/null", "new-session", "-d", "-s", "s1",
                    "-x", "100", "-y", "30", "sleep 120",
                )
                tmux("new-session", "-d", "-s", "s2", "sleep 120")
                tmux("source-file", str(TMUX_WS))

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    termios.tcsetwinsize(0, (30, 100))
                    os.execvpe(
                        "tmux",
                        ["tmux", "-L", socket, "attach-session", "-t", "s1"],
                        environment,
                    )
                os.set_blocking(master_fd, False)

                client_info = ""
                for _ in range(100):
                    client_info = tmux(
                        "list-clients", "-F", "#{client_pid} #{client_name}"
                    ).stdout.strip()
                    if client_info:
                        break
                    time.sleep(0.02)
                self.assertTrue(client_info, "tmux client did not attach")
                client_pid, client_name = client_info.splitlines()[0].split(" ", 1)

                w1 = tmux(
                    "display-message", "-p", "-t", "s1", "#{window_id}"
                ).stdout.strip()
                s1_id = tmux(
                    "display-message", "-p", "-t", "s1", "#{session_id}"
                ).stdout.strip()
                expected_val = f"{w1}|tok9876|{s1_id}"
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_val)

                # 1. All 6 async [7396] hooks expand --expected to the literal env value
                #    (preserving '|' and '$0' without shell expansion).
                # 1a. after-new-window[7396] (via Cmd+T -> prefix+c)
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "c")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel", "--quiet", "--expected", expected_val,
                                client_pid, client_name,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"after-new-window[7396] did not pass expanded --expected: {read_calls()}",
                )

                w2 = tmux(
                    "display-message", "-p", "-t", "s1", "#{window_id}"
                ).stdout.strip()
                self.assertNotEqual(w2, w1)

                # 1b. after-select-window[7396]
                clear_calls()
                tmux("select-window", "-t", w1)
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel", "--quiet", "--expected", expected_val,
                                client_pid, client_name,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"after-select-window[7396] did not pass expanded --expected: {read_calls()}",
                )

                # 1c. after-split-window[7396]
                clear_calls()
                tmux("split-window", "-h", "-t", w1, "sleep 120")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel", "--quiet", "--no-restore-zoom",
                                "--expected", expected_val, client_pid, client_name,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"after-split-window[7396] did not pass expanded --expected: {read_calls()}",
                )

                # 1d. after-select-pane[7396]
                clear_calls()
                tmux("select-pane", "-t", f"{w1}.1")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel", "--quiet", "--no-restore-zoom",
                                "--expected", expected_val, client_pid, client_name,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"after-select-pane[7396] did not pass expanded --expected: {read_calls()}",
                )

                # 1e. after-resize-pane[7396]
                clear_calls()
                tmux("resize-pane", "-t", f"{w1}.1", "-R", "2")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel", "--quiet", "--no-restore-zoom",
                                "--expected", expected_val, client_pid, client_name,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"after-resize-pane[7396] did not pass expanded --expected: {read_calls()}",
                )

                # 1f. client-session-changed[7396]
                clear_calls()
                tmux("switch-client", "-c", client_name, "-t", "s2")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel", "--quiet", "--expected", expected_val,
                                client_pid, client_name,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"client-session-changed[7396] did not pass expanded --expected: {read_calls()}",
                )
                # Clear env before navigating back to s1/w1 so async navigation hooks
                # do not fire and race with the bind y assertions below.
                tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")
                tmux("switch-client", "-c", client_name, "-t", "s1")
                tmux("select-window", "-t", w1)
                time.sleep(0.1)

                # 1g. pane-exited[7396] expands @aipane-close-token into --expected
                #     (and omits --expected when @aipane-close-token is unset).
                win_tok = "tok|win$0"
                exit_pane = tmux(
                    "split-window", "-h", "-P", "-F", "#{pane_id}",
                    "-t", w1, "sh -c 'read _'",
                ).stdout.strip()
                tmux("set-option", "-w", "-t", w1, "@aipane-close-draft", " ")
                tmux("set-option", "-w", "-t", w1, "@aipane-close-token", win_tok)
                clear_calls()
                tmux("send-keys", "-t", exit_pane, "Enter")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel-window", "--quiet", "--no-restore-zoom",
                                "--expected", win_tok, w1,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"pane-exited[7396] did not pass expanded --expected token: {read_calls()}",
                )

                exit_pane_no_tok = tmux(
                    "split-window", "-h", "-P", "-F", "#{pane_id}",
                    "-t", w1, "sh -c 'read _'",
                ).stdout.strip()
                tmux("set-option", "-wu", "-t", w1, "@aipane-close-token")
                clear_calls()
                tmux("send-keys", "-t", exit_pane_no_tok, "Enter")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel-window", "--quiet", "--no-restore-zoom", w1,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"pane-exited[7396] fallback without token failed: {read_calls()}",
                )

                # 1h. after-kill-pane[7396] expands @aipane-close-token into --expected
                kill_tok = "tok|kill$0"
                kill_pane = tmux(
                    "split-window", "-h", "-P", "-F", "#{pane_id}",
                    "-t", w1, "sleep 120",
                ).stdout.strip()
                tmux("set-option", "-w", "-t", w1, "@aipane-close-draft", " ")
                tmux("set-option", "-w", "-t", w1, "@aipane-close-token", kill_tok)
                clear_calls()
                tmux("kill-pane", "-t", kill_pane)
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == [
                                "cancel-window", "--quiet", "--no-restore-zoom",
                                "--expected", kill_tok, w1,
                            ]
                            for c in read_calls()
                        )
                    ),
                    f"after-kill-pane[7396] did not pass expanded --expected token: {read_calls()}",
                )
                tmux("set-option", "-wu", "-t", w1, "@aipane-close-draft")
                tmux("set-option", "-wu", "-t", w1, "@aipane-close-token")

                # 2. bind y cancels active close-pick (with --expected) before yanking;
                #    when close-pick is inactive it only runs aipane-sessions yank.
                active_pane = tmux(
                    "display-message", "-p", "-t", w1, "#{pane_id}"
                ).stdout.strip()
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_val)
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "y")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 2),
                    f"bind y with active close-pick did not log cancel + yank: {read_calls()}",
                )
                calls = read_calls()
                self.assertEqual(
                    calls,
                    [
                        {
                            "bin": "tmux-close-pick",
                            "argv": [
                                "cancel", "--quiet", "--expected", expected_val,
                                client_pid, client_name,
                            ],
                        },
                        {"bin": "aipane-sessions", "argv": ["yank", active_pane]},
                    ],
                )

                tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "y")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 1),
                    f"bind y without close-pick did not log yank: {read_calls()}",
                )
                time.sleep(0.1)
                self.assertEqual(
                    read_calls(),
                    [{"bin": "aipane-sessions", "argv": ["yank", active_pane]}],
                )

                # 3. bind x only cancels close-pick when AIPANE_CLOSE_PICK_<pid> belongs
                #    to the CURRENT window AND @aipane-close-draft is active on it.
                tmux("select-window", "-t", w2)
                tmux("split-window", "-h", "-t", w2, "sleep 120")
                self.assertEqual(
                    tmux("display-message", "-p", "-t", w2, "#{window_panes}").stdout.strip(),
                    "2",
                )
                # Stale env points at w1 (and even if another client has draft on w2),
                # prefix+x on w2 must NOT cancel close-pick; it must kill a pane immediately.
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_val)
                tmux("set-option", "-w", "-t", w2, "@aipane-close-draft", " %99 ")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "x")
                self.assertTrue(
                    wait_until(
                        lambda: tmux(
                            "display-message", "-p", "-t", w2, "#{window_panes}"
                        ).stdout.strip() == "1"
                    ),
                    "bind x on another window was hijacked by stale AIPANE_CLOSE_PICK env",
                )
                self.assertEqual(
                    [
                        c for c in read_calls()
                        if c["bin"] == "tmux-close-pick" and c["argv"][:1] == ["cancel"]
                    ],
                    [],
                )
                tmux("set-option", "-wu", "-t", w2, "@aipane-close-draft")

                # On w1 where env matches w1 AND @aipane-close-draft is active,
                # prefix+x must cancel close-pick without killing a pane.
                tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")
                tmux("select-window", "-t", w1)
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_val)
                tmux("set-option", "-w", "-t", w1, "@aipane-close-draft", " ")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "x")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == ["cancel", client_pid, client_name]
                            for c in read_calls()
                        )
                    ),
                    f"bind x on active close-pick window did not cancel draft: {read_calls()}",
                )
                self.assertEqual(
                    tmux("display-message", "-p", "-t", w1, "#{window_panes}").stdout.strip(),
                    "2",
                )
                tmux("set-option", "-wu", "-t", w1, "@aipane-close-draft")
                tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")

                # 4. bind X on a 1-pane window cancels active AIPANE_SESSION_PICK_<pid>
                #    synchronously before running @aipane-close-window-command.
                tmux("select-window", "-t", w2)
                self.assertEqual(
                    tmux("display-message", "-p", "-t", w2, "#{window_panes}").stdout.strip(),
                    "1",
                )
                close_cmd_script = install_logger("close-window-hook")
                tmux("set-option", "-g", "@aipane-close-window-command", str(close_cmd_script))
                tmux("set-environment", "-gh", f"AIPANE_SESSION_PICK_{client_pid}", f"{w2}|stok")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "X")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 2),
                    f"1-pane bind X did not cancel session-pick and run close command: {read_calls()}",
                )
                calls = read_calls()
                self.assertEqual(
                    calls[0],
                    {
                        "bin": "tmux-session-pick",
                        "argv": ["cancel", "--quiet", client_pid, client_name],
                    },
                )
                self.assertEqual(calls[1]["bin"], "close-window-hook")
                tmux("set-environment", "-gu", f"AIPANE_SESSION_PICK_{client_pid}")

                # 4b. bind X on a 1-pane window with a stale other-window AIPANE_CLOSE_PICK_<pid>
                #     cancels the stale pick synchronously and falls through to
                #     @aipane-close-window-command (even if another client holds @aipane-close-draft).
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_val)
                tmux("set-option", "-w", "-t", w2, "@aipane-close-draft", " %99 ")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "X")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 2),
                    f"1-pane bind X with stale other-window close-pick failed: {read_calls()}",
                )
                calls = read_calls()
                self.assertEqual(
                    calls[0],
                    {
                        "bin": "tmux-close-pick",
                        "argv": [
                            "cancel", "--quiet", "--expected", expected_val,
                            client_pid, client_name,
                        ],
                    },
                )
                self.assertEqual(calls[1]["bin"], "close-window-hook")
                self.assertNotEqual(
                    tmux("display-message", "-p", "-c", client_name, "#{client_key_table}").stdout.strip(),
                    "close-pick",
                )

                # When AIPANE_CLOSE_PICK_<pid> matches the CURRENT 1-pane window AND
                # @aipane-close-draft is active on it, bind X enters close-pick toggle path
                # rather than running @aipane-close-window-command.
                w2_pick_val = f"{w2}|tokw2|{s1_id}"
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", w2_pick_val)
                tmux("set-option", "-w", "-t", w2, "@aipane-close-draft", " ")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "X")
                self.assertTrue(
                    wait_until(
                        lambda: any(
                            c["bin"] == "tmux-close-pick"
                            and c["argv"] == ["enter", w2, client_pid, client_name, s1_id]
                            for c in read_calls()
                        )
                    ),
                    f"1-pane bind X with active current-window close-pick did not call enter: {read_calls()}",
                )
                self.assertEqual(
                    [c for c in read_calls() if c["bin"] == "close-window-hook"],
                    [],
                )
                tmux("switch-client", "-c", client_name, "-T", "root")
                tmux("set-option", "-wu", "-t", w2, "@aipane-close-draft")
                tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")

                # 5. bind , (Cmd+I rename popup) and bind Q (Cmd+Opt+P session picker)
                #    cancel active close-pick synchronously before opening their popups.
                tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_val)
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, ",")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 2),
                    f"bind , with active close-pick did not log cancel + popup: {read_calls()}",
                )
                self.assertEqual(
                    read_calls()[:2],
                    [
                        {
                            "bin": "tmux-close-pick",
                            "argv": [
                                "cancel", "--quiet", "--expected", expected_val,
                                client_pid, client_name,
                            ],
                        },
                        {"bin": "tmux-rename-window-popup", "argv": []},
                    ],
                )

                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "Q")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 2),
                    f"bind Q with active close-pick did not log cancel + popup: {read_calls()}",
                )
                self.assertEqual(
                    read_calls()[:2],
                    [
                        {
                            "bin": "tmux-close-pick",
                            "argv": [
                                "cancel", "--quiet", "--expected", expected_val,
                                client_pid, client_name,
                            ],
                        },
                        {"bin": "tmux-session-picker", "argv": []},
                    ],
                )

                # Without active close-pick, bind , and bind Q only open their popups.
                tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")
                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, ",")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 1),
                    f"bind , without close-pick did not open popup: {read_calls()}",
                )
                time.sleep(0.1)
                self.assertEqual(
                    read_calls(),
                    [{"bin": "tmux-rename-window-popup", "argv": []}],
                )

                clear_calls()
                tmux("switch-client", "-c", client_name, "-T", "prefix")
                tmux("send-keys", "-K", "-c", client_name, "Q")
                self.assertTrue(
                    wait_until(lambda: len(read_calls()) >= 1),
                    f"bind Q without close-pick did not open popup: {read_calls()}",
                )
                time.sleep(0.1)
                self.assertEqual(
                    read_calls(),
                    [{"bin": "tmux-session-picker", "argv": []}],
                )
            finally:
                tmux("kill-server", check=False)
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    for _ in range(50):
                        if os.waitpid(child_pid, os.WNOHANG)[0]:
                            break
                        time.sleep(0.02)
                    else:
                        os.kill(child_pid, signal.SIGKILL)
                        os.waitpid(child_pid, 0)

    def test_aipane_sessions_nonzero_exit_never_opens_view_mode_live(self):
        # Static guard: every run-shell invocation of aipane-sessions in
        # tmux-workstation.conf must absorb non-zero exits so tmux never
        # hijacks the pane into view-mode ("'...' returned 1") after the
        # CLI already displayed its status-line notice.
        text = TMUX_WS.read_text(encoding="utf-8")
        session_lines = [
            line.strip()
            for line in text.splitlines()
            if "aipane-sessions" in line and not line.lstrip().startswith("#")
        ]
        self.assertEqual(len(session_lines), 16, session_lines)
        for line in session_lines:
            self.assertIn(
                ">/dev/null 2>&1 || true'",
                line,
                f"aipane-sessions run-shell binding missing '|| true': {line}",
            )

        socket = f"ws-yank-nonzero-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None

        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            fake_home = tmp / "home"
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            log_file = tmp / "calls.jsonl"

            stub = bin_dir / "aipane-sessions"
            stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'argv': sys.argv[1:]}) + '\\n')\n"
                "sys.stdout.write('{\"ok\": false}\\n')\n"
                "sys.stderr.write('simulated failure\\n')\n"
                "raise SystemExit(1)\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            environment["TERM"] = "xterm-256color"
            environment["HOME"] = str(fake_home)

            def tmux(*args: str, check: bool = True):
                return subprocess.run(
                    ["tmux", "-L", socket, *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=environment,
                )

            def drain_pty() -> None:
                if master_fd is None:
                    return
                while True:
                    try:
                        if not os.read(master_fd, 65536):
                            break
                    except BlockingIOError:
                        break

            def read_calls() -> list[dict]:
                if not log_file.exists():
                    return []
                return [
                    json.loads(line)
                    for line in log_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]

            def clear_calls() -> None:
                if log_file.exists():
                    log_file.unlink()

            def wait_until(predicate, timeout: float = 3.0) -> bool:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    drain_pty()
                    if predicate():
                        return True
                    time.sleep(0.02)
                return predicate()

            try:
                tmux(
                    "-f", "/dev/null", "new-session", "-d", "-s", "s1",
                    "-x", "100", "-y", "30", "sleep 120",
                )
                tmux("source-file", str(TMUX_WS))

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    termios.tcsetwinsize(0, (30, 100))
                    os.execvpe(
                        "tmux",
                        ["tmux", "-L", socket, "attach-session", "-t", "s1"],
                        environment,
                    )
                os.set_blocking(master_fd, False)
                self.assertTrue(
                    wait_until(lambda: bool(tmux("list-clients").stdout.strip())),
                    "attached client did not appear",
                )
                client_name = tmux(
                    "list-clients", "-F", "#{client_name}"
                ).stdout.strip().splitlines()[0]
                active_pane = tmux(
                    "display-message", "-p", "-t", "s1", "#{pane_id}"
                ).stdout.strip()

                for key_name, expected_head in (
                    ("y", ["yank", active_pane]),
                    ("O", ["open", "--mode", "last"]),
                    ("R", ["open", "--mode", "session"]),
                    ("K", ["open", "--mode", "last", "--pin"]),
                ):
                    clear_calls()
                    tmux("switch-client", "-c", client_name, "-T", "prefix")
                    tmux("send-keys", "-K", "-c", client_name, key_name)
                    self.assertTrue(
                        wait_until(lambda: len(read_calls()) >= 1),
                        f"prefix+{key_name} did not invoke aipane-sessions",
                    )
                    time.sleep(0.15)
                    drain_pty()
                    self.assertEqual(read_calls()[0]["argv"][: len(expected_head)], expected_head)
                    self.assertEqual(
                        tmux(
                            "display-message", "-p", "-t", active_pane,
                            "#{pane_in_mode}|#{pane_mode}",
                        ).stdout.strip(),
                        "0|",
                        f"prefix+{key_name} opened view-mode on non-zero aipane-sessions exit",
                    )

                # Right-click pane top border → Copy Session Ref ('y') & Open Last Reply ('o')
                for menu_key, expected_head in (
                    (b"y", ["yank", "--format", "ref", active_pane]),
                    (b"o", ["open", "--mode", "last"]),
                ):
                    clear_calls()
                    os.write(master_fd, b"\x1b[<2;10;1M\x1b[<2;10;1m")
                    time.sleep(0.15)
                    os.write(master_fd, menu_key)
                    self.assertTrue(
                        wait_until(lambda: len(read_calls()) >= 1),
                        f"MouseDown3Border -> {menu_key!r} did not invoke aipane-sessions",
                    )
                    time.sleep(0.15)
                    drain_pty()
                    self.assertEqual(read_calls()[0]["argv"][: len(expected_head)], expected_head)
                    self.assertEqual(
                        tmux(
                            "display-message", "-p", "-t", active_pane,
                            "#{pane_in_mode}|#{pane_mode}",
                        ).stdout.strip(),
                        "0|",
                        f"MouseDown3Border -> {menu_key!r} opened view-mode on non-zero exit",
                    )
            finally:
                tmux("kill-server", check=False)
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    for _ in range(50):
                        if os.waitpid(child_pid, os.WNOHANG)[0]:
                            break
                        time.sleep(0.02)
                    else:
                        os.kill(child_pid, signal.SIGKILL)
                        os.waitpid(child_pid, 0)

    def test_pane_border_marks_input_off_independently_of_broadcast(self):
        socket = f"ws-input-off-{os.getpid()}-{id(self)}"

        def tmux(*args: str):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=True,
                capture_output=True,
                text=True,
            )

        def border(target: str) -> str:
            return tmux(
                "display-message",
                "-p",
                "-t",
                target,
                "#{E:pane-border-format}",
            ).stdout.strip()

        off_badge = "#[bg=red]#[fg=colour231]#[bold] OFF #[default]"
        try:
            tmux(
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "input-off",
                "sleep 30",
            )
            tmux("source-file", str(TMUX_WS))
            first = tmux(
                "display-message",
                "-p",
                "-t",
                "input-off:0.0",
                "#{pane_id}",
            ).stdout.strip()
            second = tmux(
                "split-window",
                "-d",
                "-P",
                "-F",
                "#{pane_id}",
                "-t",
                "input-off:0",
                "sleep 30",
            ).stdout.strip()

            plain = border(first)
            self.assertNotIn(off_badge, plain)
            self.assertNotIn("▶ ▶ ▶", plain)

            tmux("set-option", "-w", "-t", first, "synchronize-panes", "on")
            synchronized = border(first)
            self.assertNotIn(off_badge, synchronized)
            self.assertIn("#[fg=red] ▶ ▶ ▶#[default]", synchronized)

            tmux("select-pane", "-d", "-t", first)
            active_off = border(first)
            self.assertIn(off_badge, active_off)
            self.assertNotIn("▶ ▶ ▶", active_off)

            tmux("select-pane", "-t", second)
            inactive_off = border(first)
            self.assertIn(off_badge, inactive_off)
            self.assertNotIn("▶ ▶ ▶", inactive_off)

            tmux("set-option", "-w", "-t", first, "synchronize-panes", "off")
            broadcast_off = border(first)
            self.assertIn(off_badge, broadcast_off)
            self.assertNotIn("▶ ▶ ▶", broadcast_off)

            tmux("select-pane", "-e", "-t", first)
            restored = border(first)
            self.assertNotIn(off_badge, restored)
            self.assertNotIn("▶ ▶ ▶", restored)
        finally:
            subprocess.run(
                ["tmux", "-L", socket, "kill-server"],
                check=False,
                capture_output=True,
            )

    def test_workstation_tone_anchors_match_agent_tones_source_of_truth(self):
        if str(ROOT / "lib") not in sys.path:
            sys.path.insert(0, str(ROOT / "lib"))
        from agent_tones import DEFAULT_TONE_ANCHORS

        text = TMUX_WS.read_text(encoding="utf-8")
        self.assertIn("set -goq @tmux-window-wrap-activity-color-mode 'brand'", text)
        self.assertIn("set -goq @aipane-pane-ident-color 'auto'", text)

        found: dict[str, dict[str, str]] = {}
        for match in re.finditer(
            r"^set -goq @aipane-tone-(light|dark)-([a-z]) '([0-9A-Fa-f]{6})'$",
            text,
            re.MULTILINE,
        ):
            scheme, code, hex_color = match.groups()
            found.setdefault(code, {})[scheme] = hex_color

        self.assertEqual(set(found.keys()), set(DEFAULT_TONE_ANCHORS.keys()))
        for code, (expected_light, expected_dark) in DEFAULT_TONE_ANCHORS.items():
            self.assertEqual(
                (found[code].get("light"), found[code].get("dark")),
                (expected_light, expected_dark),
                f"anchor mismatch for tone {code!r}",
            )

    def test_pane_border_identity_tone_coloring_fallbacks_overrides_and_zero_bleed(self):
        if str(ROOT / "lib") not in sys.path:
            sys.path.insert(0, str(ROOT / "lib"))
        from agent_tones import DEFAULT_TONE_ANCHORS

        socket = f"ws-ident-tone-{os.getpid()}-{id(self)}"
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"
        child_pid = None
        master_fd = None
        terminal_output = bytearray()

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def expand(target: str, fmt: str, client: str | None = None) -> str:
            cmd = ["display-message", "-p"]
            if client:
                cmd.extend(["-c", client])
            cmd.extend(["-t", target, fmt])
            return tmux(*cmd).stdout.rstrip("\n")

        def wait_until(predicate, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if master_fd is not None:
                    while True:
                        try:
                            chunk = os.read(master_fd, 65536)
                            if not chunk:
                                break
                            terminal_output.extend(chunk)
                        except BlockingIOError:
                            break
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "tones",
                "-x", "140", "-y", "16", "sleep 120",
            )
            # Pre-source user overrides must survive set -goq.
            tmux("set-option", "-g", "@aipane-tone-dark-q", "12AB34")
            tmux("source-file", str(TMUX_WS))

            self.assertEqual(
                tmux("show-option", "-gqv", "@aipane-tone-dark-q").stdout.strip(),
                "12AB34",
            )
            self.assertEqual(
                tmux("show-option", "-gqv", "@tmux-window-wrap-activity-color-mode").stdout.strip(),
                "brand",
            )
            self.assertEqual(
                tmux("show-option", "-gqv", "@aipane-pane-ident-color").stdout.strip(),
                "auto",
            )

            p1 = tmux("display-message", "-p", "-t", "tones:0.0", "#{pane_id}").stdout.strip()
            p2 = tmux("split-window", "-h", "-d", "-P", "-F", "#{pane_id}", "-t", "tones:0", "sleep 120").stdout.strip()
            p3 = tmux("split-window", "-v", "-d", "-P", "-F", "#{pane_id}", "-t", p2, "sleep 120").stdout.strip()
            tmux("select-pane", "-t", p1, "-T", "TITLE_ACTIVE")
            tmux("select-pane", "-t", p2, "-T", "TITLE_IDLE")
            tmux("select-pane", "-t", p3, "-T", "TITLE_BUSY")

            for pane_id, chip, tone in ((p1, "c/qwen4", "q"), (p2, "c/k3", "k"), (p3, "c/m4", "m")):
                tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-owner", "sleep")
                tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-chip", chip)
                tmux("set-option", "-p", "-t", pane_id, "@aipane-ident-tone", tone)
            tmux("set-option", "-p", "-t", p3, "@tmux-window-wrap-activity", "sleep")

            # Raw @aipane-pane-ident stays plain text without style tags.
            self.assertEqual(expand(p1, "#{E:@aipane-pane-ident}"), " c/qwen4")
            self.assertEqual(expand(p2, "#{E:@aipane-pane-ident}"), " c/k3")
            self.assertEqual(expand(p3, "#{E:@aipane-pane-ident}"), " c/m4")

            # User override takes effect immediately in dark scheme.
            tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")
            self.assertEqual(
                expand(p1, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#12AB34]#[bold] c/qwen4#[default]#[pop-default]",
            )
            # Restore default dark-q anchor for full matrix checks.
            tmux("set-option", "-g", "@aipane-tone-dark-q", DEFAULT_TONE_ANCHORS["q"][1])

            # Light default when @tmux-window-wrap-color-scheme is unset.
            tmux("set-option", "-gu", "@tmux-window-wrap-color-scheme")
            self.assertEqual(
                expand(p1, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#7450A8]#[bold] c/qwen4#[default]#[pop-default]",
            )
            self.assertEqual(
                expand(p2, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#0E777A]#[nobold] c/k3#[default]#[pop-default]",
            )
            self.assertEqual(
                expand(p3, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#99488C]#[bold] c/m4#[default]#[pop-default]",
            )

            # Dark scheme: verify active bold, inactive idle nobold, inactive busy bold, and waiting bold.
            tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")
            self.assertEqual(
                expand(p1, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#B995F0]#[bold] c/qwen4#[default]#[pop-default]",
            )
            self.assertEqual(
                expand(p2, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#59CCC8]#[nobold] c/k3#[default]#[pop-default]",
            )
            self.assertEqual(
                expand(p3, "#{E:@aipane-pane-ident-styled}"),
                "#[push-default]#[fg=#DE8BCE]#[bold] c/m4#[default]#[pop-default]",
            )
            b1 = expand(p1, "#{E:pane-border-format}")
            b2 = expand(p2, "#{E:pane-border-format}")
            b3 = expand(p3, "#{E:pane-border-format}")
            self.assertIn("#[push-default]#[fg=#B995F0]#[bold] c/qwen4#[default]#[pop-default] TITLE_ACTIVE", b1)
            self.assertIn("#[fg=colour8] 2#[push-default]#[fg=#59CCC8]#[nobold] c/k3#[default]#[pop-default] TITLE_IDLE", b2)
            self.assertIn(" * ", b3)
            self.assertIn("#[fg=default]#[push-default]#[fg=#DE8BCE]#[bold] c/m4#[default]#[pop-default] TITLE_BUSY", b3)

            # Inactive waiting pane keeps ? badge untouched and bolds the brand chip.
            tmux("set-option", "-p", "-t", p3, "@tmux-window-wrap-waiting", "sleep")
            b3_wait = expand(p3, "#{E:pane-border-format}")
            self.assertIn(" ? ", b3_wait)
            self.assertIn("#[fg=default]#[push-default]#[fg=#DE8BCE]#[bold] c/m4#[default]#[pop-default] TITLE_BUSY", b3_wait)
            tmux("set-option", "-p", "-u", "-t", p3, "@tmux-window-wrap-waiting")

            # Verify all 8 brand codes resolve to their exact light & dark anchors.
            for scheme, idx in (("light", 0), ("dark", 1)):
                tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", scheme)
                for code, pair in DEFAULT_TONE_ANCHORS.items():
                    tmux("set-option", "-p", "-t", p1, "@aipane-ident-tone", code)
                    self.assertEqual(
                        expand(p1, "#{E:@aipane-pane-ident-styled}"),
                        f"#[push-default]#[fg=#{pair[idx]}]#[bold] c/qwen4#[default]#[pop-default]",
                    )
            tmux("set-option", "-p", "-t", p1, "@aipane-ident-tone", "q")
            tmux("set-option", "-g", "@tmux-window-wrap-color-scheme", "dark")

            # Neutral, empty, invalid tones, and malformed override hexes fall back to plain bold.
            for bad_tone in ("n", "", "z", "Q", "q2", "a,b", "}"):
                tmux("set-option", "-p", "-t", p1, "@aipane-ident-tone", bad_tone)
                self.assertEqual(
                    expand(p1, "#{E:@aipane-pane-ident-styled}"),
                    "#[bold] c/qwen4#[nobold]",
                    f"bad tone {bad_tone!r} should fall back to plain bold",
                )
            tmux("set-option", "-p", "-t", p1, "@aipane-ident-tone", "q")

            for bad_hex in ("ZZZZZZ", "#B995F0", "B995F", "B995F01", "", "B995F0,foo", "B995F0}", "#{pane_id}"):
                tmux("set-option", "-g", "@aipane-tone-dark-q", bad_hex)
                self.assertEqual(
                    expand(p1, "#{E:@aipane-pane-ident-styled}"),
                    "#[bold] c/qwen4#[nobold]",
                    f"malformed hex {bad_hex!r} should fall back to plain bold",
                )
            tmux("set-option", "-g", "@aipane-tone-dark-q", DEFAULT_TONE_ANCHORS["q"][1])

            # @aipane-pane-ident-color x @tmux-window-wrap-activity-color-mode matrix.
            for ident_color, color_mode, expect_colored in (
                ("off", "brand", False),
                ("off", "mono", False),
                ("auto", "mono", False),
                ("on", "mono", True),
                ("auto", "brand", True),
                ("on", "brand", True),
            ):
                tmux("set-option", "-g", "@aipane-pane-ident-color", ident_color)
                tmux("set-option", "-g", "@tmux-window-wrap-activity-color-mode", color_mode)
                rendered = expand(p1, "#{E:@aipane-pane-ident-styled}")
                if expect_colored:
                    self.assertIn("#[fg=#B995F0]", rendered, (ident_color, color_mode))
                else:
                    self.assertEqual(rendered, "#[bold] c/qwen4#[nobold]", (ident_color, color_mode))
            tmux("set-option", "-g", "@aipane-pane-ident-color", "auto")
            tmux("set-option", "-g", "@tmux-window-wrap-activity-color-mode", "brand")

            # Owner mismatch hides the chip completely.
            tmux("set-option", "-p", "-t", p1, "@aipane-ident-owner", "codex")
            self.assertEqual(expand(p1, "#{E:@aipane-pane-ident}"), "")
            self.assertEqual(expand(p1, "#{E:@aipane-pane-ident-styled}"), "")
            self.assertNotIn("c/qwen4", expand(p1, "#{E:pane-border-format}"))
            tmux("set-option", "-p", "-t", p1, "@aipane-ident-owner", "sleep")

            # Attach a real PTY client to verify zero color bleed in rendered ANSI,
            # native client_theme DSR 997 switching, and unaffected pick-mode branches.
            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (16, 140))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", "tones"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            client = ""
            self.assertTrue(wait_until(lambda: bool(tmux("list-clients", "-F", "#{client_name}").stdout.strip())))
            client = tmux("list-clients", "-F", "#{client_name}").stdout.strip()
            self.assertTrue(
                wait_until(
                    lambda: (
                        b"c/qwen4" in terminal_output
                        and b"TITLE_IDLE" in terminal_output
                        and b"TITLE_BUSY" in terminal_output
                    )
                ),
                "initial pane borders did not render to PTY",
            )
            rendered_ansi = terminal_output.decode("utf-8", errors="replace")
            # Active pane: chip gets #B995F0 (185;149;240), title restores blue (\x1b[34m).
            self.assertIn("\x1b[38;2;185;149;240m c/qwen4\x1b(B\x1b[m\x1b[34m TITLE_ACTIVE", rendered_ansi)
            # Inactive idle pane: chip gets #59CCC8 (89;204;200) nobold, title restores colour8 (\x1b[90m).
            self.assertIn("\x1b[38;2;89;204;200m c/k3\x1b[90m TITLE_IDLE", rendered_ansi)
            # Inactive busy pane: chip gets #DE8BCE (222;139;206) bold, title restores border default (\x1b[37m).
            self.assertIn("\x1b[38;2;222;139;206m c/m4\x1b(B\x1b[m\x1b[37m TITLE_BUSY", rendered_ansi)

            # Native DSR 997 light report overrides stale @tmux-window-wrap-color-scheme=dark.
            terminal_output.clear()
            os.write(master_fd, b"\x1b[?997;2n")
            self.assertTrue(
                wait_until(lambda: expand(p1, "#{client_theme}", client=client) == "light"),
                "tmux did not adopt DSR 997 light client_theme",
            )
            self.assertEqual(
                expand(p1, "#{E:@aipane-pane-ident-styled}", client=client),
                "#[push-default]#[fg=#7450A8]#[bold] c/qwen4#[default]#[pop-default]",
            )
            os.write(master_fd, b"\x1b[?997;1n")
            self.assertTrue(
                wait_until(lambda: expand(p1, "#{client_theme}", client=client) == "dark"),
                "tmux did not adopt DSR 997 dark client_theme",
            )
            self.assertEqual(
                expand(p1, "#{E:@aipane-pane-ident-styled}", client=client),
                "#[push-default]#[fg=#B995F0]#[bold] c/qwen4#[default]#[pop-default]",
            )

            # close-pick / sync-pick / session-pick branches remain completely unaffected.
            for table, opts, expected_label in (
                (
                    "close-pick",
                    {"@aipane-close-draft": f" {p1} "},
                    "CLOSE",
                ),
                (
                    "sync-pick",
                    {"@aipane-sync-draft": f" {p1} "},
                    "SELECTED",
                ),
                (
                    "session-pick",
                    {"@aipane-session-draft": f" {p1} ", "@aipane-session-tag": "codex"},
                    "COPY",
                ),
            ):
                for opt_name, opt_val in opts.items():
                    tmux("set-option", "-w", "-t", p1, opt_name, opt_val)
                tmux("switch-client", "-c", client, "-T", table)
                pick_border = expand(p1, "#{E:pane-border-format}", client=client)
                self.assertIn(expected_label, pick_border, table)
                self.assertNotIn("c/qwen4", pick_border, table)
                self.assertNotIn("#[fg=#B995F0]", pick_border, table)
                tmux("switch-client", "-c", client, "-T", "root")
                for opt_name in opts:
                    tmux("set-option", "-w", "-u", "-t", p1, opt_name)
        finally:
            tmux("kill-server", check=False)
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                for _ in range(50):
                    if os.waitpid(child_pid, os.WNOHANG)[0]:
                        break
                    time.sleep(0.02)
                else:
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)

    def test_circular_window_reorder_rotates_endpoints_without_swapping_extremes(self):
        socket = f"ws-rotate-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_home:
            tmux_environment = os.environ.copy()
            tmux_environment.pop("TMUX", None)
            tmux_environment.pop("TMUX_PANE", None)
            tmux_environment["HOME"] = temp_home
            tmux_environment["TERM"] = "xterm-256color"

            def tmux(*args: str, check: bool = True):
                return subprocess.run(
                    ["tmux", "-L", socket, *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=tmux_environment,
                )

            def windows(session_name: str) -> list[str]:
                return [
                    line.strip()
                    for line in tmux(
                        "list-windows",
                        "-t",
                        session_name,
                        "-F",
                        "#{window_index}:#{window_name}#{?window_active,*,}",
                    ).stdout.splitlines()
                    if line.strip()
                ]

            def wait_windows(session_name: str, expected: list[str]) -> list[str]:
                deadline = time.monotonic() + 3
                actual = windows(session_name)
                while actual != expected and time.monotonic() < deadline:
                    if master_fd is not None:
                        while True:
                            try:
                                if not os.read(master_fd, 65536):
                                    break
                            except BlockingIOError:
                                break
                    time.sleep(0.02)
                    actual = windows(session_name)
                return actual

            try:
                tmux(
                    "-f",
                    "/dev/null",
                    "new-session",
                    "-d",
                    "-s",
                    "w",
                    "-n",
                    "A",
                    "sleep 30",
                )
                tmux("source-file", str(TMUX_WS))
                tmux("move-window", "-r", "-t", "w")
                for name in ("B", "C", "D"):
                    tmux("new-window", "-d", "-t", "w:", "-n", name, "sleep 30")
                tmux("select-window", "-t", "w:1")
                tmux("new-session", "-d", "-s", "solo", "-n", "Solo", "sleep 30")

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    os.execvpe(
                        "tmux",
                        ["tmux", "-L", socket, "attach-session", "-t", "w"],
                        tmux_environment,
                    )
                os.set_blocking(master_fd, False)

                client_line = ""
                for _ in range(50):
                    client_line = tmux("list-clients", "-F", "#{client_name}").stdout.strip()
                    if client_line:
                        break
                    time.sleep(0.02)
                self.assertTrue(client_line, "tmux client did not attach")

                os.write(master_fd, b"\x1b<")
                self.assertEqual(
                    wait_windows("w", ["1:B", "2:C", "3:D", "4:A*"]),
                    ["1:B", "2:C", "3:D", "4:A*"],
                )

                os.write(master_fd, b"\x1b>")
                self.assertEqual(
                    wait_windows("w", ["1:A*", "2:B", "3:C", "4:D"]),
                    ["1:A*", "2:B", "3:C", "4:D"],
                )

                tmux("switch-client", "-t", "solo")
                os.write(master_fd, b"\x1b<")
                os.write(master_fd, b"\x1b>")
                self.assertEqual(wait_windows("solo", ["1:Solo*"]), ["1:Solo*"])
            finally:
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    os.waitpid(child_pid, 0)
                subprocess.run(
                    ["tmux", "-L", socket, "kill-server"],
                    check=False,
                    capture_output=True,
                )

    def test_move_and_switch_use_the_same_name_sorted_session_shortcuts(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        command = ["tmux", "-S", str(Path(home) / "tmux.sock")]
        env = dict(os.environ, HOME=home, TERM="xterm-256color", SHELL="/bin/sh")
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)

        def tmux(*args: str) -> str:
            return subprocess.check_output([*command, *args], env=env, text=True).strip()

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        termios.tcsetwinsize(slave, (24, 100))

        def wait_for(expected: str, *args: str) -> None:
            deadline = time.monotonic() + 3
            while (actual := tmux(*args)) != expected and time.monotonic() < deadline:
                if select.select([master], [], [], 0.02)[0]:
                    os.read(master, 65536)
            self.assertEqual(actual, expected, args)

        # Session 1 is last by creation order but second by name.
        tmux("-f", "/dev/null", "new-session", "-ds", "0", "sleep 30")
        self.addCleanup(subprocess.run, [*command, "kill-server"], env=env, capture_output=True)
        tmux("source-file", str(TMUX_WS))
        for name in ("2", "work", "1"):
            tmux("new-session", "-ds", name, "sleep 30")
        window = tmux("new-window", "-t", "2:", "-P", "-F", "#{window_id}", "sleep 30")
        client = subprocess.Popen(
            [*command, "attach-session", "-t", "2"], env=env,
            stdin=slave, stdout=slave, stderr=slave,
        )
        self.addCleanup(client.wait, timeout=3)
        self.addCleanup(client.terminate)

        session = ("list-clients", "-F", "#{client_session}")
        wait_for("2", *session)
        os.write(master, b"\x00m1")
        wait_for("1", "display-message", "-p", "-t", window, "#{session_name}")
        self.assertEqual(tmux(*session), "2")
        for keys, target in ((b"\x00s1", "1"), (b"\x00)", "2"), (b"\x00(", "1")):
            os.write(master, keys)
            wait_for(target, *session)

    def test_digit_binding_passes_literal_session_id_to_window_jump(self):
        socket = f"ws-jump-binding-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_home:
            tmux_environment = os.environ.copy()
            tmux_environment.pop("TMUX", None)
            tmux_environment.pop("TMUX_PANE", None)
            tmux_environment["HOME"] = temp_home
            tmux_environment["TERM"] = "xterm-256color"

            def tmux(*args: str, check: bool = True):
                return subprocess.run(
                    ["tmux", "-L", socket, *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=tmux_environment,
                )

            helper_dir = Path(temp_home) / ".local" / "bin"
            helper_dir.mkdir(parents=True)
            (helper_dir / "tmux-window-jump").symlink_to(WINDOW_JUMP_BIN)
            try:
                tmux(
                    "-f",
                    "/dev/null",
                    "new-session",
                    "-d",
                    "-s",
                    "jump-binding",
                    "sleep 30",
                )
                tmux("source-file", str(TMUX_WS))
                for index in range(1, 21):
                    tmux(
                        "new-window",
                        "-d",
                        "-t",
                        f"jump-binding:{index}",
                        "sleep 30",
                    )
                tmux("select-window", "-t", "jump-binding:2")

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    os.execvpe(
                        "tmux",
                        [
                            "tmux",
                            "-L",
                            socket,
                            "attach-session",
                            "-t",
                            "jump-binding",
                        ],
                        tmux_environment,
                    )
                os.set_blocking(master_fd, False)

                client_line = ""
                for _ in range(50):
                    client_line = tmux(
                        "list-clients",
                        "-F",
                        "#{client_pid}\t#{client_name}",
                    ).stdout.strip()
                    if client_line:
                        break
                    time.sleep(0.02)
                self.assertTrue(client_line, "tmux client did not attach")
                client_pid, _, client_target = client_line.partition("\t")
                self.assertTrue(client_pid)
                self.assertTrue(client_target)

                zero_present = True
                cases = (
                    (0, True, True, 0),
                    (1, True, True, 1),
                    (0, False, True, 0),
                    (1, False, True, 1),
                    (0, False, False, 10),
                    (1, False, False, 1),
                    (0, True, False, 10),
                    (0, True, False, 20),
                )
                for digit, helper_installed, has_zero, target in cases:
                    with self.subTest(
                        digit=digit, helper=helper_installed, zero=has_zero,
                        target=target,
                    ):
                        helper = helper_dir / "tmux-window-jump"
                        if helper_installed and not helper.exists():
                            helper.symlink_to(WINDOW_JUMP_BIN)
                        elif not helper_installed and helper.exists():
                            helper.unlink()
                        if zero_present and not has_zero:
                            tmux("kill-window", "-t", "jump-binding:0")
                            zero_present = False
                        # Replay the bytes Ghostty sends for Cmd + digit.
                        os.write(master_fd, b"\x00" + str(digit).encode())
                        current_window = ""
                        for _ in range(50):
                            while True:
                                try:
                                    if not os.read(master_fd, 65536):
                                        break
                                except BlockingIOError:
                                    break
                            current_window = tmux(
                                "display-message",
                                "-p",
                                "-t",
                                "jump-binding",
                                "#{window_index}",
                            ).stdout.strip()
                            if current_window == str(target):
                                break
                            time.sleep(0.02)
                        self.assertEqual(current_window, str(target))
            finally:
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    os.waitpid(child_pid, 0)
                tmux("kill-server", check=False)

    def test_prefix_space_cycles_curated_layouts(self):
        socket = f"ws-space-layout-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        temp_home = Path(temp_dir.name)
        local_bin = temp_home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        (local_bin / "tmux-layout-cycle").symlink_to(LAYOUT_CYCLE_BIN)

        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["HOME"] = str(temp_home)
        environment["TERM"] = "xterm-256color"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()

        def press_prefix_space(previous_layout: str) -> str:
            os.write(master_fd, b"\x00 ")
            for _ in range(100):
                while True:
                    try:
                        if not os.read(master_fd, 65536):
                            break
                    except BlockingIOError:
                        break
                current = tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")
                if current != previous_layout:
                    return current
                time.sleep(0.02)
            return tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "layout",
                "-x", "158", "-y", "39", "sleep 60",
            )
            tmux("source-file", str(TMUX_WS))
            self.assertEqual(tmux("show-window-options", "-gv", "main-pane-width"), "50%")
            self.assertEqual(tmux("show-window-options", "-gv", "main-pane-height"), "50%")

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (39, 158))
                os.execvpe(
                    "tmux",
                    ["tmux", "-L", socket, "attach-session", "-t", "layout"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            for _ in range(50):
                if tmux("list-clients"):
                    break
                time.sleep(0.02)

            def layout_kind(layout: str) -> str:
                if layout.startswith("{"):
                    root = json.loads(layout)["L"]
                    if root["t"] == "v":
                        return "tiled"
                    if root["t"] == "h":
                        children = root.get("c", [])
                        if all(child.get("t") == "p" for child in children):
                            return "even-horizontal"
                        if (
                            len(children) == 2
                            and children[0].get("t") == "p"
                            and children[1].get("t") == "v"
                        ):
                            return "main-vertical"
                        if children and children[0].get("t") == "v":
                            return "column-tiled"
                    return f"unknown:{layout}"
                if re.match(r"^[0-9a-f]+,\d+x\d+,0,0\[", layout):
                    return "tiled"
                if re.match(r"^[0-9a-f]+,\d+x\d+,0,0\{\d+x\d+,\d+,\d+,\d+,\d+x\d+,\d+,\d+\[", layout):
                    return "main-vertical"
                if re.match(r"^[0-9a-f]+,\d+x\d+,0,0\{\d+x\d+,\d+,\d+\[", layout):
                    return "column-tiled"
                if re.match(r"^[0-9a-f]+,\d+x\d+,0,0\{", layout):
                    return "even-horizontal"
                return f"unknown:{layout}"

            # 2 panes: toggle cleanly between even-horizontal and tiled.
            tmux("split-window", "-t", "layout:0", "sleep 60")
            tmux("select-layout", "-t", "layout:0", "even-horizontal")
            start_2 = tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")
            self.assertEqual(layout_kind(start_2), "even-horizontal")
            step1_2 = press_prefix_space(start_2)
            self.assertEqual(layout_kind(step1_2), "tiled")
            step2_2 = press_prefix_space(step1_2)
            self.assertEqual(step2_2, start_2)

            # 3 panes: cycle main-vertical → tiled (2 top, 1 bottom) → even-horizontal.
            tmux("split-window", "-t", "layout:0", "sleep 60")
            tmux("select-layout", "-t", "layout:0", "even-horizontal")
            even_h_3 = tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")
            self.assertEqual(layout_kind(even_h_3), "even-horizontal")
            main_v_3 = press_prefix_space(even_h_3)
            self.assertEqual(layout_kind(main_v_3), "main-vertical")
            tiled_3 = press_prefix_space(main_v_3)
            self.assertEqual(layout_kind(tiled_3), "tiled")
            back_even_h_3 = press_prefix_space(tiled_3)
            self.assertEqual(back_even_h_3, even_h_3)

            # 4 and 5 panes: cycle main-vertical → column-tiled → even-horizontal.
            for pane_count in (4, 5):
                while int(tmux("display-message", "-p", "-t", "layout:0", "#{window_panes}")) < pane_count:
                    tmux("split-window", "-t", "layout:0", "sleep 60")
                tmux("select-layout", "-t", "layout:0", "even-horizontal")
                even_h = tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")
                self.assertEqual(layout_kind(even_h), "even-horizontal")
                main_v = press_prefix_space(even_h)
                self.assertEqual(layout_kind(main_v), "main-vertical")
                col_grid = press_prefix_space(main_v)
                self.assertEqual(layout_kind(col_grid), "column-tiled")
                back_even_h = press_prefix_space(col_grid)
                self.assertEqual(back_even_h, even_h)
        finally:
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                os.waitpid(child_pid, 0)
            tmux("kill-server", check=False)
            temp_dir.cleanup()

    def test_prefix_space_falls_back_without_layout_cycle_helper(self):
        socket = f"ws-space-fallback-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["HOME"] = temp_dir.name
        environment["TERM"] = "xterm-256color"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()

        def press_prefix_space(previous_layout: str) -> str:
            os.write(master_fd, b"\x00 ")
            for _ in range(100):
                while True:
                    try:
                        if not os.read(master_fd, 65536):
                            break
                    except BlockingIOError:
                        break
                current = tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")
                if current != previous_layout:
                    return current
                time.sleep(0.02)
            return tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "layout",
                "-x", "158", "-y", "39", "sleep 60",
            )
            tmux("source-file", str(TMUX_WS))

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (39, 158))
                os.execvpe(
                    "tmux",
                    ["tmux", "-L", socket, "attach-session", "-t", "layout"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            for _ in range(50):
                if tmux("list-clients"):
                    break
                time.sleep(0.02)

            for _ in range(3):
                tmux("split-window", "-t", "layout:0", "sleep 60")
            tmux("select-layout", "-t", "layout:0", "even-horizontal")
            even_h = tmux("display-message", "-p", "-t", "layout:0", "#{window_layout}")
            main_v = press_prefix_space(even_h)
            tiled = press_prefix_space(main_v)
            back_even_h = press_prefix_space(tiled)
            self.assertNotEqual(main_v, even_h)
            self.assertNotEqual(tiled, main_v)
            self.assertEqual(back_even_h, even_h)
        finally:
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                os.waitpid(child_pid, 0)
            tmux("kill-server", check=False)
            temp_dir.cleanup()

    def test_root_meta_shift_bindings_handle_extended_keys(self):
        socket = f"ws-extkeys-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            ).stdout.strip()

        def drain() -> None:
            while True:
                try:
                    if not os.read(master_fd, 65536):
                        break
                except BlockingIOError:
                    break

        def wait_for(reader, expected) -> object:
            last = None
            for _ in range(50):
                drain()
                last = reader()
                if last == expected:
                    return last
                time.sleep(0.02)
            return last

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "ext",
                "-n", "alpha", "-x", "120", "-y", "30", "sleep 60",
            )
            tmux("source-file", str(TMUX_WS))
            tmux("new-window", "-t", "ext:", "-n", "beta", "sleep 60")
            tmux("split-window", "-h", "-t", "ext:beta", "sleep 60")

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (30, 120))
                os.execvpe(
                    "tmux",
                    ["tmux", "-L", socket, "attach-session", "-t", "ext"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            for _ in range(50):
                if tmux("list-clients"):
                    break
                time.sleep(0.02)

            def window_order() -> list[str]:
                return tmux("list-windows", "-t", "ext", "-F", "#{window_index}:#{window_name}").splitlines()

            self.assertEqual(window_order(), ["0:alpha", "1:beta"])

            # Ghostty under tmux 3.8 extkeys sends Alt+Shift+,/. as CSI 27;4;60~ / 62~.
            os.write(master_fd, b"\x1b[27;4;60~")
            self.assertEqual(wait_for(window_order, ["0:beta", "1:alpha"]), ["0:beta", "1:alpha"])
            os.write(master_fd, b"\x1b[27;4;62~")
            self.assertEqual(wait_for(window_order, ["0:alpha", "1:beta"]), ["0:alpha", "1:beta"])

            # Ghostty under tmux 3.8 extkeys sends Alt+Shift+H/L as CSI 27;4;72~ / 76~.
            def active_width() -> int:
                return int(tmux("display-message", "-p", "-t", "ext:beta", "#{pane_width}"))

            initial_width = active_width()
            os.write(master_fd, b"\x1b[27;4;72~")
            self.assertEqual(wait_for(active_width, initial_width + 2), initial_width + 2)
            os.write(master_fd, b"\x1b[27;4;76~")
            self.assertEqual(wait_for(active_width, initial_width), initial_width)
        finally:
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                os.waitpid(child_pid, 0)
            tmux("kill-server", check=False)

    def test_prefix_T_toggles_statusline_and_restores_wrapped_height(self):
        socket = f"ws-status-toggle-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_home:
            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            environment["HOME"] = temp_home
            environment["TERM"] = "xterm-256color"

            helper_dir = Path(temp_home) / ".local" / "bin"
            helper_dir.mkdir(parents=True)
            (helper_dir / "tmux-window-wrap").symlink_to(WRAP_BIN)

            def tmux(*args: str, check: bool = True):
                return subprocess.run(
                    ["tmux", "-L", socket, *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=environment,
                ).stdout.strip()

            def drain() -> None:
                if master_fd is None:
                    return
                while True:
                    try:
                        if not os.read(master_fd, 65536):
                            break
                    except BlockingIOError:
                        break

            def wait_until(predicate, timeout: float = 5.0) -> bool:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    drain()
                    if predicate():
                        return True
                    time.sleep(0.05)
                drain()
                return bool(predicate())

            def status_of(target: str) -> str:
                return tmux("show-options", "-t", target, "-v", "status")

            def all_rows(target: str) -> str:
                return "\n".join(
                    tmux("show-options", "-t", target, "-qv", f"@tmux-window-wrap-row-{i}")
                    for i in range(3)
                )

            try:
                tmux(
                    "-f", "/dev/null", "new-session", "-d", "-s", "wrapped",
                    "-x", "80", "-y", "24", "sleep 60",
                )
                tmux("source-file", str(TMUX_WS))
                tmux("set-option", "-g", "status-right", "")
                tmux("source-file", str(TMUX_WRAP))
                for index in range(25):
                    tmux("new-window", "-d", "-t", "wrapped", "-n", f"win{index:02d}", "sleep 60")
                tmux("select-window", "-t", "wrapped:1")
                tmux("new-session", "-d", "-s", "single", "-n", "solo", "sleep 60")

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    termios.tcsetwinsize(0, (24, 80))
                    os.execvpe(
                        "tmux",
                        ["tmux", "-L", socket, "attach-session", "-t", "wrapped"],
                        environment,
                    )
                os.set_blocking(master_fd, False)

                self.assertTrue(wait_until(lambda: bool(tmux("list-clients"))))
                self.assertTrue(wait_until(lambda: status_of("wrapped") == "3"))
                self.assertTrue(wait_until(lambda: "win00" in all_rows("wrapped"), timeout=5.0))
                drain()

                # Replay Ghostty Cmd+B (\x00T) to hide the 3-row statusline.
                os.write(master_fd, b"\x00T")
                self.assertTrue(wait_until(lambda: status_of("wrapped") == "off", timeout=4.0))

                # Renaming while hidden must keep the statusline hidden.
                tmux("rename-window", "-t", "wrapped:1", "hidden_renamed")
                time.sleep(0.3)
                drain()
                self.assertEqual(status_of("wrapped"), "off")

                # Toggle back on: restore 3 rows and refresh cached rows.
                os.write(master_fd, b"\x00T")
                self.assertTrue(wait_until(lambda: status_of("wrapped") == "3", timeout=4.0))
                self.assertTrue(
                    wait_until(lambda: "hidden_renamed" in all_rows("wrapped"), timeout=5.0)
                )

                # Hide, remove overflow windows, then restore and reconcile down to 1 row.
                os.write(master_fd, b"\x00T")
                self.assertTrue(wait_until(lambda: status_of("wrapped") == "off", timeout=4.0))
                for window_id in tmux("list-windows", "-t", "wrapped", "-F", "#{window_id}").splitlines()[1:]:
                    tmux("kill-window", "-t", window_id)
                time.sleep(0.3)
                drain()
                self.assertEqual(status_of("wrapped"), "off")
                os.write(master_fd, b"\x00T")
                self.assertTrue(wait_until(lambda: status_of("wrapped") == "on", timeout=4.0))

                # Single-row session toggles cleanly on → off → on.
                tmux("switch-client", "-t", "single")
                self.assertTrue(
                    wait_until(
                        lambda: tmux("list-clients", "-F", "#{session_name}") == "single"
                        and status_of("single") == "on",
                        timeout=4.0,
                    )
                )
                drain()
                os.write(master_fd, b"\x00T")
                self.assertTrue(wait_until(lambda: status_of("single") == "off", timeout=4.0))
                os.write(master_fd, b"\x00T")
                self.assertTrue(wait_until(lambda: status_of("single") == "on", timeout=4.0))
            finally:
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    os.waitpid(child_pid, 0)
                tmux("kill-server", check=False)

    def test_status_tab_drag_reorders_windows_like_browser_tabs(self):
        socket = f"ws-status-drag-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def drain() -> None:
            if master_fd is not None:
                while True:
                    try:
                        chunk = os.read(master_fd, 65536)
                        if not chunk:
                            break
                    except BlockingIOError:
                        break

        def wait_until(predicate, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                drain()
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        def window_order(session: str = "drag") -> list[tuple[int, str]]:
            lines = tmux(
                "list-windows", "-t", session,
                "-F", "#{window_index}\t#{window_name}",
            ).stdout.splitlines()
            return [(int(idx), name) for idx, name in (line.split("\t", 1) for line in lines)]

        def active_name(session: str = "drag") -> str:
            return tmux(
                "display-message", "-p", "-t", session, "#{window_name}"
            ).stdout.strip()

        def global_env(name: str) -> str | None:
            out = tmux("show-environment", "-gh").stdout.splitlines()
            prefix = f"{name}="
            for line in out:
                if line.startswith(prefix):
                    return line[len(prefix):]
            return None

        def send_press(x: int, y: int, button: int = 0) -> None:
            os.write(master_fd, f"\x1b[<{button};{x};{y}M".encode())

        def send_move(x: int, y: int, button: int = 32) -> None:
            os.write(master_fd, f"\x1b[<{button};{x};{y}M".encode())

        def send_release(x: int, y: int, button: int = 0) -> None:
            os.write(master_fd, f"\x1b[<{button};{x};{y}m".encode())

        def send_drag(
            x1: int, y1: int, x2: int, y2: int,
            *, mid=None, pause: float = 0.35, release_button: int = 0,
        ) -> None:
            if pause > 0:
                time.sleep(pause)
            send_press(x1, y1)
            if mid is not None:
                send_move(mid[0], mid[1])
            send_move(x2, y2)
            send_release(x2, y2, button=release_button)

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "drag",
                "-n", "AAA", "-x", "100", "-y", "30", "sleep 120",
            )
            tmux("source-file", str(TMUX_WS))
            tmux("move-window", "-r", "-t", "drag")
            for name in ("BBB", "CCC", "DDD"):
                tmux("new-window", "-d", "-t", "drag", "-n", name, "sleep 120")
            tmux("select-window", "-t", "drag:1")
            tmux("set-option", "-g", "status-position", "bottom")
            tmux(
                "set-option", "-g", "status-format[0]",
                "#{W:#[range=window|#{window_index}]#{window_index}:#{window_name}#[norange] }",
            )

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (30, 100))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", "drag"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            self.assertTrue(
                wait_until(
                    lambda: bool(tmux("list-clients", "-t", "drag").stdout.strip()),
                    timeout=3.0,
                ),
                "client did not attach",
            )
            client_pid = tmux(
                "list-clients", "-t", "drag", "-F", "#{client_pid}",
            ).stdout.strip().splitlines()[0]
            drag_var = f"AIPANE_STATUS_DRAG_{client_pid}"
            dbl_var = f"AIPANE_STATUS_DBLCLICK_{client_pid}"
            time.sleep(0.15)
            drain()

            # Columns for "1:AAA 2:BBB 3:CCC 4:DDD ":
            # slot1=1..5(x=3), slot2=7..11(x=9), slot3=13..17(x=15), slot4=19..23(x=21), blank=x=40
            # 1. Drag right: 1:AAA → 3:CCC ⇒ [1:BBB, 2:CCC, 3:AAA, 4:DDD], AAA active.
            send_drag(3, 30, 15, 30, mid=(9, 30))
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "BBB"), (2, "CCC"), (3, "AAA"), (4, "DDD")],
                    timeout=2.0,
                ),
                f"drag right failed, got {window_order()}",
            )
            self.assertEqual(active_name(), "AAA")
            self.assertTrue(wait_until(lambda: global_env(drag_var) is None, timeout=1.0))

            # 2. Drag left: 3:AAA → 1:BBB ⇒ [1:AAA, 2:BBB, 3:CCC, 4:DDD], AAA active.
            send_drag(15, 30, 3, 30, mid=(9, 30))
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")],
                    timeout=2.0,
                ),
                f"drag left failed, got {window_order()}",
            )
            self.assertEqual(active_name(), "AAA")
            self.assertTrue(wait_until(lambda: global_env(drag_var) is None, timeout=1.0))

            # 3. Split press / release checks so cancel assertions cannot pass on dropped input.
            for label, drop_x, drop_y, rel_btn, with_motion in (
                ("self", 4, 30, 0, True),
                ("blank", 40, 30, 0, True),
                ("pane", 10, 10, 0, True),
                ("ctrl-release-on-tab", 15, 30, 16, True),
                ("coalesced-blank-up", 40, 30, 0, False),
            ):
                time.sleep(0.35)
                send_press(3, 30)
                self.assertTrue(
                    wait_until(lambda: global_env(drag_var) is not None, timeout=1.5),
                    f"{label}: press did not record {drag_var}",
                )
                if with_motion:
                    send_move(drop_x, drop_y)
                send_release(drop_x, drop_y, button=rel_btn)
                self.assertTrue(
                    wait_until(lambda: global_env(drag_var) is None, timeout=1.5),
                    f"{label}: release did not clear {drag_var}",
                )
                self.assertEqual(
                    window_order(),
                    [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")],
                    f"{label}: unexpectedly changed window order",
                )
                # Follow-up drag starting on blank status space onto tab 3 must never reorder.
                send_drag(40, 30, 15, 30)
                time.sleep(0.1)
                drain()
                self.assertEqual(
                    window_order(),
                    [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")],
                    f"{label}: follow-up blank→tab drag reordered windows",
                )

            # 4. Drag starting inside a pane and released on a status tab does NOT reorder.
            send_drag(10, 10, 15, 30, mid=(10, 20))
            time.sleep(0.15)
            drain()
            self.assertEqual(window_order(), [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")])
            self.assertIsNone(global_env(drag_var))

            # 5. Dragging from a status tab into a copy-mode-vi pane with an active selection
            # must NOT copy the selection, must keep copy-mode open, and must clear drag state.
            tmux("select-window", "-t", "drag:1")
            pane1 = tmux("display-message", "-p", "-t", "drag:1", "#{pane_id}").stdout.strip()
            tmux("delete-buffer", check=False)
            tmux("copy-mode", "-t", pane1)
            tmux("send-keys", "-t", pane1, "-X", "begin-selection")
            tmux("send-keys", "-t", pane1, "-X", "cursor-right")
            time.sleep(0.35)
            send_press(3, 30)
            self.assertTrue(wait_until(lambda: global_env(drag_var) is not None, timeout=1.5))
            send_move(10, 10)
            send_release(10, 10)
            self.assertTrue(wait_until(lambda: global_env(drag_var) is None, timeout=1.5))
            self.assertEqual(
                tmux("display-message", "-p", "-t", pane1, "#{pane_in_mode}").stdout.strip(),
                "1",
                "dragging status tab into copy-mode exited copy-mode",
            )
            self.assertEqual(
                tmux("list-buffers", check=False).stdout.strip(),
                "",
                "dragging status tab into copy-mode copied selection into paste buffer",
            )
            # Follow-up blank→tab drag still does nothing.
            send_drag(40, 30, 15, 30)
            time.sleep(0.1)
            drain()
            self.assertEqual(window_order(), [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")])
            tmux("send-keys", "-t", pane1, "-X", "cancel")

            # 6. Click A then 40ms later drag B→D must NOT zoom C via delayed DoubleClick1Status,
            # while a real same-tab double-click zooms and double-clicking again unzooms.
            for idx in (1, 2, 3, 4):
                tmux("split-window", "-d", "-t", f"drag:{idx}", "sleep 120")
            time.sleep(0.35)
            send_press(3, 30)
            send_release(3, 30)
            time.sleep(0.04)
            send_press(9, 30)
            send_move(21, 30)
            send_release(21, 30)
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "AAA"), (2, "CCC"), (3, "DDD"), (4, "BBB")],
                    timeout=2.0,
                ),
                f"quick click-then-drag failed, got {window_order()}",
            )
            # Wait past tmux's 300ms click timeout; NO window should be zoomed.
            time.sleep(0.45)
            drain()
            zoomed = [
                line for line in tmux(
                    "list-windows", "-t", "drag", "-F", "#{window_name}:#{window_zoomed_flag}"
                ).stdout.splitlines()
                if line.endswith(":1")
            ]
            self.assertEqual(zoomed, [], f"click-then-drag triggered stray zoom: {zoomed}")
            self.assertIsNone(global_env(dbl_var))

            # Restore order AAA BBB CCC DDD, then test real same-tab double-click zoom & unzoom.
            send_drag(21, 30, 9, 30)
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")],
                    timeout=2.0,
                ),
            )
            time.sleep(0.35)
            send_press(3, 30)
            send_release(3, 30)
            send_press(3, 30)
            send_release(3, 30)
            self.assertTrue(
                wait_until(
                    lambda: tmux(
                        "display-message", "-p", "-t", "drag:1", "#{window_zoomed_flag}"
                    ).stdout.strip() == "1",
                    timeout=2.0,
                ),
                "double-click on same status tab did not zoom pane",
            )
            time.sleep(0.35)
            send_press(3, 30)
            send_release(3, 30)
            send_press(3, 30)
            send_release(3, 30)
            self.assertTrue(
                wait_until(
                    lambda: tmux(
                        "display-message", "-p", "-t", "drag:1", "#{window_zoomed_flag}"
                    ).stdout.strip() == "0",
                    timeout=2.0,
                ),
                "second double-click on same status tab did not unzoom pane",
            )

            # 7. Rapid 3 consecutive drags at ~45ms intervals (hits SecondClick + TripleClick).
            time.sleep(0.35)
            for expected in (
                [(1, "BBB"), (2, "CCC"), (3, "DDD"), (4, "AAA")],
                [(1, "CCC"), (2, "DDD"), (3, "AAA"), (4, "BBB")],
                [(1, "DDD"), (2, "AAA"), (3, "BBB"), (4, "CCC")],
            ):
                send_drag(3, 30, 21, 30, pause=0.045)
                self.assertTrue(
                    wait_until(lambda exp=expected: window_order() == exp, timeout=2.0),
                    f"rapid consecutive drag failed: expected {expected}, got {window_order()}",
                )
            # Restore AAA BBB CCC DDD
            send_drag(3, 30, 21, 30)
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")],
                    timeout=2.0,
                ),
            )

            # 8. Same window linked twice in the same session (slots 2 and 5):
            # dragging slot 2 → slot 3 must move slot 2 without miscomputing direction.
            tmux("set-option", "-g", "renumber-windows", "off")
            tmux("link-window", "-s", "drag:=2", "-t", "drag:=5")
            time.sleep(0.1)
            drain()
            # Columns now: 1:AAA(3) 2:BBB(9) 3:CCC(15) 4:DDD(21) 5:BBB(27)
            send_drag(9, 30, 15, 30)
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "AAA"), (2, "CCC"), (3, "BBB"), (4, "DDD"), (5, "BBB")],
                    timeout=2.0,
                ),
                f"duplicate linked window drag failed, got {window_order()}",
            )
            tmux("unlink-window", "-t", "drag:=5")
            # Restore AAA BBB CCC DDD
            send_drag(15, 30, 9, 30)
            self.assertTrue(
                wait_until(
                    lambda: window_order() == [(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD")],
                    timeout=2.0,
                ),
            )

            # 9. Non-contiguous indexes with renumber-windows off + grouped session sync.
            tmux("move-window", "-s", "drag:=4", "-t", "drag:=12")
            tmux("move-window", "-s", "drag:=3", "-t", "drag:=8")
            tmux("move-window", "-s", "drag:=2", "-t", "drag:=5")
            tmux("new-session", "-d", "-t", "drag", "-s", "grouped")
            time.sleep(0.1)
            drain()
            # Columns for "1:AAA 5:BBB 8:CCC 12:DDD ":
            # 1:AAA=1..5(3), 5:BBB=7..11(9), 8:CCC=13..17(15), 12:DDD=19..24(21)
            send_drag(3, 30, 15, 30)
            expected_gapped = [(1, "BBB"), (5, "CCC"), (8, "AAA"), (12, "DDD")]
            self.assertTrue(
                wait_until(lambda: window_order("drag") == expected_gapped, timeout=2.0),
                f"gapped drag right failed, got {window_order('drag')}",
            )
            self.assertEqual(
                window_order("grouped"), expected_gapped,
                "grouped session drifted out of sync after drag",
            )
            send_drag(15, 30, 3, 30)
            expected_restored = [(1, "AAA"), (5, "BBB"), (8, "CCC"), (12, "DDD")]
            self.assertTrue(
                wait_until(lambda: window_order("drag") == expected_restored, timeout=2.0),
                f"gapped drag left failed, got {window_order('drag')}",
            )
            self.assertEqual(window_order("grouped"), expected_restored)
        finally:
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                os.waitpid(child_pid, 0)
            tmux("kill-server", check=False)

    def test_status_tab_drag_isolates_sessions_clients_and_stale_wrap_rows(self):
        socket = f"ws-status-drag-iso-{os.getpid()}-{id(self)}"
        procs: list[tuple[int, int]] = []
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"
        environment["PATH"] = f"{ROOT / 'bin'}{os.pathsep}{environment['PATH']}"

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def drain_all() -> None:
            for _, fd in procs:
                while True:
                    try:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                    except BlockingIOError:
                        break

        def wait_until(predicate, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                drain_all()
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        def attach(session: str, cols: int = 100, rows: int = 30) -> tuple[int, int]:
            pid, fd = pty.fork()
            if pid == 0:
                termios.tcsetwinsize(0, (rows, cols))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", session],
                    environment,
                )
            os.set_blocking(fd, False)
            procs.append((pid, fd))
            return pid, fd

        def window_order(session: str) -> list[tuple[int, str]]:
            lines = tmux(
                "list-windows", "-t", session,
                "-F", "#{window_index}\t#{window_name}",
            ).stdout.splitlines()
            return [(int(idx), name) for idx, name in (line.split("\t", 1) for line in lines)]

        def global_env(name: str) -> str | None:
            prefix = f"{name}="
            for line in tmux("show-environment", "-gh").stdout.splitlines():
                if line.startswith(prefix):
                    return line[len(prefix):]
            return None

        try:
            # --- Part A: Cross-session linked window isolation + dual-client isolation ---
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "drag",
                "-n", "AAA", "-x", "100", "-y", "30", "sleep 120",
            )
            tmux("source-file", str(TMUX_WS))
            tmux("move-window", "-r", "-t", "drag")
            for name in ("BBB", "CCC", "DDD"):
                tmux("new-window", "-d", "-t", "drag", "-n", name, "sleep 120")
            tmux("select-window", "-t", "drag:1")
            tmux("set-option", "-g", "status-position", "bottom")
            tmux(
                "set-option", "-g", "status-format[0]",
                "#{W:#[range=window|#{window_index}]#{window_index}:#{window_name}#[norange] }",
            )
            # Second session `other` shares window CCC via link-window.
            tmux("new-session", "-d", "-s", "other", "-n", "OOO", "sleep 120")
            tmux("link-window", "-s", "drag:=3", "-t", "other:")

            _, fd_a = attach("drag")
            _, fd_b = attach("drag")
            _, fd_other = attach("other")
            self.assertTrue(
                wait_until(lambda: len(tmux("list-clients").stdout.splitlines()) == 3, timeout=3.0),
                "all three clients did not attach",
            )
            drag_pids = tmux("list-clients", "-t", "drag", "-F", "#{client_pid}").stdout.splitlines()
            self.assertEqual(len(drag_pids), 2)
            time.sleep(0.15)
            drain_all()

            # Client A presses tab 1 (AAA); Client B clicks a pane in the SAME session;
            # meanwhile the client in `other` sends keystrokes right before Client A drops on CCC.
            os.write(fd_a, b"\x1b[<0;3;30M\x1b[<32;9;30M")
            self.assertTrue(
                wait_until(
                    lambda: any(global_env(f"AIPANE_STATUS_DRAG_{p}") is not None for p in drag_pids),
                    timeout=1.5,
                ),
                "Client A press did not record drag state",
            )
            pid_a = next(p for p in drag_pids if global_env(f"AIPANE_STATUS_DRAG_{p}") is not None)
            os.write(fd_b, b"\x1b[<0;10;10M\x1b[<0;10;10m")
            os.write(fd_other, b"q")
            time.sleep(0.1)
            drain_all()
            self.assertIsNotNone(
                global_env(f"AIPANE_STATUS_DRAG_{pid_a}"),
                "Client B clicking a pane cleared Client A's active drag",
            )
            os.write(fd_a, b"\x1b[<32;15;30M\x1b[<0;15;30m")
            self.assertTrue(
                wait_until(
                    lambda: window_order("drag") == [(1, "BBB"), (2, "CCC"), (3, "AAA"), (4, "DDD")],
                    timeout=2.0,
                ),
                f"concurrent client/session drag failed: drag={window_order('drag')} other={window_order('other')}",
            )
            self.assertEqual(
                window_order("other"), [(1, "OOO"), (2, "CCC")],
                "window leaked across sessions into `other`",
            )
            self.assertTrue(
                wait_until(lambda: global_env(f"AIPANE_STATUS_DRAG_{pid_a}") is None, timeout=1.0),
            )

            # Switching sessions mid-drag cleans up that client's env vars, and detaching does too.
            pid_b = next(p for p in drag_pids if p != pid_a)
            client_b_name = tmux(
                "list-clients", "-t", "drag",
                "-F", "#{?#{==:#{client_pid}," + pid_b + "},#{client_name},}",
            ).stdout.strip()
            os.write(fd_b, b"\x1b[<0;3;30M")
            self.assertTrue(
                wait_until(lambda: global_env(f"AIPANE_STATUS_DRAG_{pid_b}") is not None, timeout=1.5),
            )
            tmux("switch-client", "-c", client_b_name, "-t", "other")
            self.assertTrue(
                wait_until(lambda: global_env(f"AIPANE_STATUS_DRAG_{pid_b}") is None, timeout=2.0),
                "switching client session did not clean up its drag env var",
            )
            tmux("switch-client", "-c", client_b_name, "-t", "drag")
            time.sleep(0.15)
            drain_all()
            os.write(fd_b, b"\x1b[<0;3;30M")
            self.assertTrue(
                wait_until(lambda: global_env(f"AIPANE_STATUS_DRAG_{pid_b}") is not None, timeout=1.5),
            )
            tmux("detach-client", "-t", client_b_name)
            self.assertTrue(
                wait_until(lambda: global_env(f"AIPANE_STATUS_DRAG_{pid_b}") is None, timeout=2.0),
                "detaching client did not clean up its drag env var",
            )

            # --- Part B: Real 3-row tmux-window-wrap stale-screen guard + live cross-row drag ---
            fake_home = tempfile.mkdtemp(prefix="aipane-wrap-drag-")
            w_pid = None
            w_fd = None
            wt = None
            try:
                bin_dir = Path(fake_home) / ".local" / "bin"
                bin_dir.mkdir(parents=True)
                os.symlink(WRAP_BIN, bin_dir / "tmux-window-wrap")
                wrap_env = environment.copy()
                wrap_env["HOME"] = fake_home
                wrap_env["PATH"] = f"{bin_dir}{os.pathsep}{wrap_env['PATH']}"

                def wt(*args: str, check: bool = True):
                    return subprocess.run(
                        ["tmux", "-L", f"{socket}-wrap", *args],
                        check=check,
                        capture_output=True,
                        text=True,
                        env=wrap_env,
                    )

                wt(
                    "-f", "/dev/null", "new-session", "-d", "-s", "w",
                    "-n", "alpha", "-x", "28", "-y", "20", "sleep 120",
                )
                wt("source-file", str(TMUX_WS))
                wt("source-file", str(TMUX_WRAP))
                wt("set-option", "-g", "status-right", "")
                wt("move-window", "-r", "-t", "w")
                for name in ("bravo", "charlie", "delta", "echo", "foxtrot"):
                    wt("new-window", "-d", "-t", "w", "-n", name, "sleep 120")
                wt("select-window", "-t", "w:1")

                w_pid, w_fd = pty.fork()
                if w_pid == 0:
                    termios.tcsetwinsize(0, (20, 28))
                    os.execvpe(
                        "tmux", ["tmux", "-L", f"{socket}-wrap", "attach-session", "-t", "w"],
                        wrap_env,
                    )
                os.set_blocking(w_fd, False)

                def drain_w():
                    while True:
                        try:
                            if not os.read(w_fd, 65536):
                                break
                        except BlockingIOError:
                            break

                def wait_w(pred, timeout=4.0):
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        drain_w()
                        if pred():
                            return True
                        time.sleep(0.03)
                    return pred()

                def w_order():
                    lines = wt("list-windows", "-t", "w", "-F", "#{window_index}\t#{window_name}").stdout.splitlines()
                    return [(int(i), n) for i, n in (ln.split("\t", 1) for ln in lines)]

                def w_row(n: int) -> str:
                    return wt("show-option", "-t", "w", "-qv", f"@tmux-window-wrap-row-{n}").stdout.strip()

                def label_coords(rows_text: list[str], prefix_width: int = 3) -> dict[int, tuple[int, int]]:
                    coords: dict[int, tuple[int, int]] = {}
                    for r_idx in range(3):
                        expanded = wt(
                            "display-message", "-p", "-t", "w",
                            f"#{{E:@tmux-window-wrap-row-{r_idx}}}",
                        ).stdout.rstrip("\n")
                        col = (prefix_width + 1) if r_idx == 0 else 1
                        pos = 0
                        cur_slot = None
                        while pos < len(expanded):
                            if expanded.startswith("#[", pos):
                                end = expanded.find("]", pos)
                                if end == -1:
                                    break
                                tag = expanded[pos + 2:end]
                                if tag.startswith("range=window|"):
                                    cur_slot = int(tag.split("|", 1)[1])
                                elif tag == "norange":
                                    cur_slot = None
                                pos = end + 1
                                continue
                            if cur_slot is not None and cur_slot not in coords and expanded[pos] != " ":
                                coords[cur_slot] = (col, 18 + r_idx)
                            col += 1
                            pos += 1
                    return coords

                self.assertTrue(
                    wait_w(
                        lambda: wt("show-option", "-t", "w", "-qv", "status").stdout.strip() == "3"
                        and all(f"range=window|{i}]" in (w_row(0) + w_row(1) + w_row(2)) for i in range(1, 7)),
                        timeout=5.0,
                    ),
                    f"tmux-window-wrap did not render all 6 slots across 3 rows: status={wt('show-option', '-t', 'w', '-qv', 'status').stdout!r} rows={[w_row(i) for i in range(3)]!r}",
                )
                # Snapshot the pre-swap rendered rows so we can deterministically exercise
                # the stale-screen window where tmux order changed before wrap repaints.
                stale_rows = [w_row(0), w_row(1), w_row(2)]
                stale_coords = label_coords(stale_rows)
                self.assertIn(2, stale_coords)
                self.assertIn(4, stale_coords)
                self.assertIn(6, stale_coords)

                # Reorder alpha → echo in tmux, then pin the stale rows briefly (and point
                # render key to layout key so the background renderer stays paused for this check).
                wt("swap-window", "-d", "-s", "w:=1", "-t", "w:=2", ";",
                   "swap-window", "-d", "-s", "w:=2", "-t", "w:=3", ";",
                   "swap-window", "-d", "-s", "w:=3", "-t", "w:=4", ";",
                   "swap-window", "-d", "-s", "w:=4", "-t", "w:=5")
                for r_idx, text in enumerate(stale_rows):
                    wt("set-option", "-t", "w", f"@tmux-window-wrap-row-{r_idx}", text)
                cur_key = wt("display-message", "-p", "-t", "w", "#{E:@tmux-window-wrap-layout-key}").stdout.strip()
                wt("set-environment", "-h", "-t", "w", "TMUX_WINDOW_WRAP_RENDER_KEY", cur_key)
                wt("refresh-client", "-S")
                time.sleep(0.1)
                drain_w()
                order_before_stale = w_order()
                active_before_stale = wt("display-message", "-p", "-t", "w", "#{window_name}").stdout.strip()
                self.assertEqual(active_before_stale, "alpha")
                # Slot 2 now holds `charlie`, while the stale row still displays `2:bravo`.
                # Attempting to drag slot 2 → slot 4 must be ignored (neither move nor switch).
                x2, y2 = stale_coords[2]
                x4, y4 = stale_coords[4]
                os.write(
                    w_fd,
                    f"\x1b[<0;{x2};{y2}M\x1b[<32;{x4};{y4}M\x1b[<0;{x4};{y4}m".encode(),
                )
                time.sleep(0.2)
                drain_w()
                self.assertEqual(w_order(), order_before_stale, "stale wrap screen allowed wrong-window drag")
                self.assertEqual(
                    wt("display-message", "-p", "-t", "w", "#{window_name}").stdout.strip(),
                    "alpha",
                    "stale wrap screen switched active window to wrong slot",
                )

                # Now allow wrap to refresh to the real layout and verify live cross-row drag works!
                wt("set-environment", "-h", "-t", "w", "TMUX_WINDOW_WRAP_RENDER_KEY", "stale-trigger")
                wt("refresh-client", "-S")
                self.assertTrue(
                    wait_w(
                        lambda: "#{==:#{window_id}," + wt("display-message", "-p", "-t", "w:=6", "#{window_id}").stdout.strip() + "},#[range=window|6]" in (w_row(0) + w_row(1) + w_row(2))
                        and "#{==:#{window_id}," + wt("display-message", "-p", "-t", "w:=1", "#{window_id}").stdout.strip() + "},#[range=window|1]" in (w_row(0) + w_row(1) + w_row(2)),
                        timeout=4.0,
                    ),
                    "tmux-window-wrap did not refresh after reorder",
                )
                fresh_coords = label_coords([w_row(0), w_row(1), w_row(2)])
                x1, y1 = fresh_coords[1]
                x6, y6 = fresh_coords[6]
                self.assertNotEqual(y1, y6, f"expected slot 1 and slot 6 on different rows: {fresh_coords}")
                time.sleep(0.35)
                os.write(
                    w_fd,
                    f"\x1b[<0;{x6};{y6}M\x1b[<32;{x1};{y1}M\x1b[<0;{x1};{y1}m".encode(),
                )
                self.assertTrue(
                    wait_w(
                        lambda: w_order() == [
                            (1, "foxtrot"), (2, "bravo"), (3, "charlie"),
                            (4, "delta"), (5, "echo"), (6, "alpha"),
                        ],
                        timeout=3.0,
                    ),
                    f"real 3-row wrap cross-row drag failed, got {w_order()}",
                )
            finally:
                if w_fd is not None:
                    os.close(w_fd)
                if w_pid is not None:
                    try:
                        os.kill(w_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    os.waitpid(w_pid, 0)
                if wt is not None:
                    wt("kill-server", check=False)
                # Detached run-shell tmux-window-wrap children can still flush state
                # files into fake_home/.local/state/aipane briefly after kill-server.
                cleanup_deadline = time.monotonic() + 2.0
                while Path(fake_home).exists():
                    try:
                        shutil.rmtree(fake_home)
                        break
                    except FileNotFoundError:
                        break
                    except OSError:
                        if time.monotonic() >= cleanup_deadline:
                            shutil.rmtree(fake_home, ignore_errors=True)
                            break
                        time.sleep(0.05)
        finally:
            for pid, fd in procs:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    os.kill(pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            tmux("kill-server", check=False)

    def test_markdown_reader_shortcuts_and_border_menu_wiring_live(self):
        socket = f"ws-md-open-{os.getpid()}-{id(self)}"
        child_pid = None
        master_fd = None

        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            fake_home = tmp / "home"
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            log_file = tmp / "calls.jsonl"

            def install_logger(name: str, extra: str = "") -> Path:
                script = bin_dir / name
                script.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    f"{extra}"
                    f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
                    f"    fh.write(json.dumps({{'bin': {name!r}, 'argv': sys.argv[1:]}}) + '\\n')\n",
                    encoding="utf-8",
                )
                script.chmod(0o755)
                return script

            install_logger("tmux-close-pick", extra="import time; time.sleep(0.03)\n")
            install_logger("tmux-session-pick", extra="import time; time.sleep(0.02)\n")
            install_logger("tmux-pane-sync", extra="import time; time.sleep(0.02)\n")
            install_logger("aipane-sessions")

            environment = os.environ.copy()
            environment.pop("TMUX", None)
            environment.pop("TMUX_PANE", None)
            environment["TERM"] = "xterm-256color"
            environment["HOME"] = str(fake_home)

            def tmux(*args: str, check: bool = True):
                return subprocess.run(
                    ["tmux", "-L", socket, *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=environment,
                )

            def drain_pty() -> None:
                if master_fd is None:
                    return
                while True:
                    try:
                        if not os.read(master_fd, 65536):
                            break
                    except BlockingIOError:
                        break

            def read_calls() -> list[dict]:
                if not log_file.exists():
                    return []
                return [
                    json.loads(line)
                    for line in log_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]

            def clear_calls() -> None:
                if log_file.exists():
                    log_file.unlink()

            def wait_until(predicate, timeout: float = 3.0) -> bool:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    drain_pty()
                    if predicate():
                        return True
                    time.sleep(0.02)
                return predicate()

            try:
                tmux(
                    "-f", "/dev/null", "new-session", "-d", "-s", "md",
                    "-x", "100", "-y", "30", "sleep 120",
                )
                # Pre-existing @aipane-markdown-app must be preserved by `set -goq`.
                tmux("set-option", "-g", "@aipane-markdown-app", "PreConfigured")
                tmux("source-file", str(TMUX_WS))
                self.assertEqual(
                    tmux("show-options", "-gqv", "@aipane-markdown-app").stdout.strip(),
                    "PreConfigured",
                )

                w1 = tmux("display-message", "-p", "-t", "md", "#{window_id}").stdout.strip()
                s1_id = tmux("display-message", "-p", "-t", "md", "#{session_id}").stdout.strip()
                p1 = tmux("display-message", "-p", "-t", w1, "#{pane_id}").stdout.strip()
                p2 = tmux(
                    "split-window", "-h", "-P", "-F", "#{pane_id}",
                    "-t", p1, "sleep 120",
                ).stdout.strip()
                tmux("select-pane", "-t", p1)
                p2_left = int(tmux("display-message", "-p", "-t", p2, "#{pane_left}").stdout.strip())
                x_p2 = p2_left + 4

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    termios.tcsetwinsize(0, (30, 100))
                    os.execvpe(
                        "tmux",
                        ["tmux", "-L", socket, "attach-session", "-t", "md"],
                        environment,
                    )
                os.set_blocking(master_fd, False)

                client_info = ""
                for _ in range(100):
                    client_info = tmux(
                        "list-clients", "-F", "#{client_pid} #{client_name}"
                    ).stdout.strip()
                    if client_info:
                        break
                    time.sleep(0.02)
                self.assertTrue(client_info, "tmux client did not attach")
                client_pid, client_name = client_info.splitlines()[0].split(" ", 1)
                time.sleep(0.1)
                drain_pty()

                expected_close = f"{w1}|tok4242|{s1_id}"
                app_cases = [
                    "",
                    "Typora",
                    "Visual Studio Code",
                    "-DashApp",
                    "App's \"Name\" $HOME",
                ]

                # 1. prefix O (Cmd+Opt+O -> \x00O), prefix R (Cmd+Opt+Shift+O -> \x00R),
                #    and prefix K (Cmd+Opt+K -> \x00K) cancel active overlays and pass exact
                #    --mode / --pin / --app=<val> -- <pane_id> tokens.
                for key_bytes, expected_args in (
                    (b"\x00O", ["open", "--mode", "last"]),
                    (b"\x00R", ["open", "--mode", "session"]),
                    (b"\x00K", ["open", "--mode", "last", "--pin"]),
                ):
                    for app_val in app_cases:
                        tmux("set-option", "-g", "@aipane-markdown-app", app_val)
                        tmux("set-environment", "-gh", f"AIPANE_CLOSE_PICK_{client_pid}", expected_close)
                        clear_calls()
                        os.write(master_fd, key_bytes)
                        self.assertTrue(
                            wait_until(lambda: len(read_calls()) >= 2),
                            f"binding {key_bytes!r} (app={app_val!r}) with close-pick failed: {read_calls()}",
                        )
                        self.assertEqual(
                            read_calls(),
                            [
                                {
                                    "bin": "tmux-close-pick",
                                    "argv": [
                                        "cancel", "--quiet", "--expected", expected_close,
                                        client_pid, client_name,
                                    ],
                                },
                                {
                                    "bin": "aipane-sessions",
                                    "argv": [*expected_args, f"--app={app_val}", "--", p1],
                                },
                            ],
                        )

                        tmux("set-environment", "-gu", f"AIPANE_CLOSE_PICK_{client_pid}")
                        clear_calls()
                        os.write(master_fd, key_bytes)
                        self.assertTrue(
                            wait_until(lambda: len(read_calls()) >= 1),
                            f"binding {key_bytes!r} (app={app_val!r}) without close-pick failed: {read_calls()}",
                        )
                        time.sleep(0.08)
                        self.assertEqual(
                            read_calls(),
                            [
                                {
                                    "bin": "aipane-sessions",
                                    "argv": [*expected_args, f"--app={app_val}", "--", p1],
                                }
                            ],
                        )

                    # Active session-pick and sync-pick overlays are also cancelled quietly.
                    tmux("set-option", "-g", "@aipane-markdown-app", "Typora")
                    for env_name, helper_bin in (
                        (f"AIPANE_SESSION_PICK_{client_pid}", "tmux-session-pick"),
                        (f"AIPANE_SYNC_PICK_{client_pid}", "tmux-pane-sync"),
                    ):
                        tmux("set-environment", "-gh", env_name, w1)
                        clear_calls()
                        os.write(master_fd, key_bytes)
                        self.assertTrue(
                            wait_until(lambda: len(read_calls()) >= 2),
                            f"binding {key_bytes!r} with {env_name} failed: {read_calls()}",
                        )
                        self.assertEqual(
                            read_calls(),
                            [
                                {
                                    "bin": helper_bin,
                                    "argv": ["cancel", "--quiet", client_pid, client_name],
                                },
                                {
                                    "bin": "aipane-sessions",
                                    "argv": [*expected_args, "--app=Typora", "--", p1],
                                },
                            ],
                        )
                        tmux("set-environment", "-gu", env_name)

                # 2. MouseDown3Border (button 2) and M-MouseDown3Border (button 10)
                #    on inactive p2 open last reply ('o'), full session ('O'), pin last reply ('p'),
                #    and clean reader windows ('C') without stealing focus from p1.
                menu_cases = [
                    (2, b"o", ["open", "--mode", "last"], "", True),
                    (2, b"O", ["open", "--mode", "session"], "Typora", True),
                    (2, b"p", ["open", "--mode", "last", "--pin"], "Typora", True),
                    (2, b"C", ["open", "--clean"], "Typora", False),
                    (2, b"o", ["open", "--mode", "last"], "-DashApp", True),
                    (10, b"o", ["open", "--mode", "last"], "Visual Studio Code", True),
                    (10, b"O", ["open", "--mode", "session"], "App's \"Name\" $HOME", True),
                    (10, b"p", ["open", "--mode", "last", "--pin"], "App's \"Name\" $HOME", True),
                    (10, b"C", ["open", "--clean"], "App's \"Name\" $HOME", False),
                ]
                for button, menu_key, prefix_args, app_val, has_pane_target in menu_cases:
                    tmux("set-option", "-g", "@aipane-markdown-app", app_val)
                    clear_calls()
                    # Separate right-clicks so tmux does not treat them as DoubleClick3.
                    time.sleep(0.35)
                    os.write(
                        master_fd,
                        f"\x1b[<{button};{x_p2};1M\x1b[<{button};{x_p2};1m".encode(),
                    )
                    time.sleep(0.15)
                    os.write(master_fd, menu_key)
                    self.assertTrue(
                        wait_until(lambda: len(read_calls()) >= 1),
                        f"border menu button={button} key={menu_key!r} app={app_val!r} did not invoke aipane-sessions: {read_calls()}",
                    )
                    expected_argv = (
                        [*prefix_args, f"--app={app_val}", "--", p2]
                        if has_pane_target
                        else [*prefix_args, f"--app={app_val}"]
                    )
                    self.assertEqual(
                        read_calls(),
                        [
                            {
                                "bin": "aipane-sessions",
                                "argv": expected_argv,
                            }
                        ],
                    )
                    self.assertEqual(
                        tmux("display-message", "-p", "-t", w1, "#{pane_id}").stdout.strip(),
                        p1,
                        "border right-click Markdown open stole focus from active pane",
                    )
            finally:
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    for _ in range(50):
                        if os.waitpid(child_pid, os.WNOHANG)[0]:
                            break
                        time.sleep(0.02)
                    else:
                        os.kill(child_pid, signal.SIGKILL)
                        os.waitpid(child_pid, 0)
                tmux("kill-server", check=False)

    def test_right_click_menu_bindings_scope_and_upstream_parity(self):
        text = TMUX_WS.read_text(encoding="utf-8")
        self.assertNotIn(
            "delivers the release to a new menu even when both events arrive together",
            text,
        )
        self.assertIn("bind -n MouseDown3StatusLeft {", text)
        self.assertIn("bind -n M-MouseDown3StatusLeft {", text)
        self.assertNotRegex(
            text,
            re.compile(r"^\s*bind(?:-key)?\b.*\b(?:M-)?MouseDown3(?:Pane|Empty)\b", re.MULTILINE),
        )

        socket = f"ws-menu-parity-{os.getpid()}-{id(self)}"
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def root_binding(lines: list[str], key: str) -> str:
            pattern = re.compile(rf"^bind-key\s+-T\s+root\s+{re.escape(key)}\s+(.*)$")
            for line in lines:
                match = pattern.match(line)
                if match:
                    return match.group(1)
            self.fail(f"missing root binding for {key}")

        try:
            tmux("-f", "/dev/null", "new-session", "-d", "-s", "parity", "sleep 30")
            native_lines = tmux("list-keys", "-T", "root").stdout.splitlines()
            native_map = {
                key: root_binding(native_lines, key)
                for key in (
                    "MouseDown3StatusLeft",
                    "M-MouseDown3StatusLeft",
                    "MouseDown3Pane",
                    "M-MouseDown3Pane",
                    "MouseDown3Empty",
                    "M-MouseDown3Empty",
                )
            }

            tmux("source-file", str(TMUX_WS))
            loaded_lines = tmux("list-keys", "-T", "root").stdout.splitlines()

            for key in ("MouseDown3StatusLeft", "M-MouseDown3StatusLeft"):
                loaded = root_binding(loaded_lines, key)
                self.assertIn("display-menu -O ", loaded)
                self.assertNotIn("tmux-status-autohide", loaded)
                self.assertEqual(
                    loaded.replace("display-menu -O ", "display-menu ", 1),
                    native_map[key],
                    f"{key} drifted from tmux's native DEFAULT_SESSION_MENU binding",
                )

            for key in ("MouseDown3Status", "M-MouseDown3Status"):
                loaded = root_binding(loaded_lines, key)
                self.assertIn("display-menu -O ", loaded)
                self.assertIn("run-shell -b -c /", loaded)

            for key in ("MouseDown3Border", "M-MouseDown3Border"):
                loaded = root_binding(loaded_lines, key)
                self.assertIn("display-menu -O ", loaded)

            for key in (
                "MouseDown3Pane",
                "M-MouseDown3Pane",
                "MouseDown3Empty",
                "M-MouseDown3Empty",
            ):
                self.assertEqual(
                    root_binding(loaded_lines, key),
                    native_map[key],
                    f"{key} must remain on tmux's upstream default binding",
                )
        finally:
            tmux("kill-server", check=False)

    def test_right_click_menus_stay_open_after_separated_release(self):
        socket = f"ws-menu-release-{os.getpid()}-{id(self)}"
        environment = os.environ.copy()
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        environment["TERM"] = "xterm-256color"
        master_fd = None
        child_pid = None
        terminal_output = bytearray()

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def drain() -> None:
            if master_fd is None:
                return
            while True:
                try:
                    chunk = os.read(master_fd, 65536)
                    if not chunk:
                        break
                    terminal_output.extend(chunk)
                except BlockingIOError:
                    break

        def wait_until(predicate, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                drain()
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        def menu_count(client: str) -> int:
            return sum(
                ": display-menu" in line
                for line in tmux("show-messages", "-t", client).stdout.splitlines()
            )

        def window_count() -> int:
            return int(
                tmux("display-message", "-p", "-t", "s0", "#{session_windows}").stdout.strip()
            )

        def pane_count() -> int:
            return int(
                tmux("display-message", "-p", "-t", "s0:1", "#{window_panes}").stdout.strip()
            )

        try:
            tmux(
                "-f", "/dev/null", "new-session", "-d", "-s", "s0",
                "-x", "100", "-y", "30", "sleep 120",
            )
            tmux("new-session", "-d", "-s", "s1", "-x", "100", "-y", "30", "sleep 120")
            tmux("source-file", str(TMUX_WS))
            tmux("move-window", "-r", "-t", "s0")
            tmux("set-option", "-g", "status", "on")
            tmux("set-option", "-g", "status-position", "bottom")
            tmux(
                "set-option", "-g", "status-format[0]",
                "#[range=left] #S #[norange] #[range=window|1]WIN1#[norange]",
            )

            child_pid, master_fd = pty.fork()
            if child_pid == 0:
                termios.tcsetwinsize(0, (30, 100))
                os.execvpe(
                    "tmux", ["tmux", "-L", socket, "attach-session", "-t", "s0"],
                    environment,
                )
            os.set_blocking(master_fd, False)
            client = ""
            for _ in range(100):
                client = tmux("list-clients", "-t", "s0", "-F", "#{client_name}").stdout.strip()
                if client:
                    break
                time.sleep(0.02)
            self.assertTrue(client, "tmux client did not attach")
            self.assertTrue(
                wait_until(lambda: b"WIN1" in terminal_output),
                "initial statusline did not render",
            )

            def assert_stays_open_and_executes(
                label: str,
                button: int,
                x: int,
                y: int,
                rendered_markers: tuple[bytes, ...],
                shortcut: bytes,
                counter,
            ) -> None:
                # Stay outside tmux's 300ms SecondClick3* detection window.
                time.sleep(0.36)
                drain()
                terminal_output.clear()
                before_menus = menu_count(client)
                before_count = counter()

                # Phase 1: send ONLY SGR button press, then poll until the menu
                # actually renders on screen before releasing the button.
                os.write(master_fd, f"\x1b[<{button};{x};{y}M".encode())
                self.assertTrue(
                    wait_until(
                        lambda: menu_count(client) > before_menus
                        and all(marker in terminal_output for marker in rendered_markers)
                    ),
                    f"{label}: menu did not render after press ({rendered_markers!r} missing)",
                )

                # Phase 2: send SGR button release while w->menu is live, let
                # tmux process it, then verify the menu stayed open by invoking
                # a shortcut that causes an observable server-side state change.
                os.write(master_fd, f"\x1b[<{button};{x};{y}m".encode())
                time.sleep(0.06)
                drain()
                os.write(master_fd, shortcut)
                self.assertTrue(
                    wait_until(lambda: counter() == before_count + 1),
                    f"{label}: shortcut {shortcut!r} had no effect after separated release "
                    f"(count stayed {counter()}, expected {before_count + 1})",
                )

            # StatusLeft (normal + Option) -> 'w' (New Window) increments session_windows.
            assert_stays_open_and_executes(
                "MouseDown3StatusLeft", 2, 2, 30, (b"Switch To", b"s1", b"New Window"), b"w", window_count,
            )
            assert_stays_open_and_executes(
                "M-MouseDown3StatusLeft", 10, 2, 30, (b"Switch To", b"s1", b"New Window"), b"w", window_count,
            )

            # Status window tab (normal + Option) -> 'w' (New After) increments session_windows.
            assert_stays_open_and_executes(
                "MouseDown3Status", 2, 7, 30, (b"New After",), b"w", window_count,
            )
            assert_stays_open_and_executes(
                "M-MouseDown3Status", 10, 7, 30, (b"New After",), b"w", window_count,
            )

            # Top pane border (normal + Option) -> 'h' (Split Right) increments window_panes.
            tmux("select-window", "-t", "s0:1")
            assert_stays_open_and_executes(
                "MouseDown3Border", 2, 10, 1, (b"Split Right",), b"h", pane_count,
            )
            assert_stays_open_and_executes(
                "M-MouseDown3Border", 10, 10, 1, (b"Split Right",), b"h", pane_count,
            )
        finally:
            tmux("kill-server", check=False)
            if master_fd is not None:
                os.close(master_fd)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                for _ in range(50):
                    if os.waitpid(child_pid, os.WNOHANG)[0]:
                        break
                    time.sleep(0.02)
                else:
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)


class RenameWindowPopupTests(unittest.TestCase):
    def setUp(self):
        self.socket = f"rename-popup-{os.getpid()}-{id(self)}"
        subprocess.run(
            [
                "tmux",
                "-L",
                self.socket,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "rename",
                "-n",
                "original",
                "sleep 30",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.window_id = self.tmux(
            "display-message", "-p", "-t", "rename:0", "#{window_id}"
        ).stdout.strip()
        socket_path = self.tmux(
            "display-message", "-p", "#{socket_path}"
        ).stdout.strip()
        server_pid = self.tmux(
            "display-message", "-p", "#{pid}"
        ).stdout.strip()
        pane_id = self.tmux(
            "display-message", "-p", "-t", "rename:0", "#{pane_id}"
        ).stdout.strip()
        self.tmux_environment = f"{socket_path},{server_pid},{pane_id.lstrip('%')}"
        self.pane_id = pane_id

    def tearDown(self):
        subprocess.run(
            ["tmux", "-L", self.socket, "kill-server"],
            check=False,
            capture_output=True,
        )

    def tmux(self, *args):
        return subprocess.run(
            ["tmux", "-L", self.socket, *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def run_helper(self, fake_fzf_body, new_name=None, target=None):
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_fzf = Path(temp_dir) / "fzf"
            fake_fzf.write_text(
                "#!/bin/sh\n" + fake_fzf_body,
                encoding="utf-8",
            )
            fake_fzf.chmod(0o755)

            environment = os.environ.copy()
            environment.update(
                {
                    "TMUX": self.tmux_environment,
                    "TMUX_PANE": self.pane_id,
                    "AIPANE_FZF_BIN": str(fake_fzf),
                }
            )
            environment["AIPANE_RENAME_WINDOW_TARGET"] = (
                self.window_id if target is None else target
            )
            if new_name is not None:
                environment["AIPANE_TEST_NEW_NAME"] = new_name

            return subprocess.run(
                [str(RENAME_BIN)],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

    def test_helper_renames_stable_window_id_with_literal_name(self):
        new_name = "  -release $HOME; 'quoted' 中文  "
        result = self.run_helper(
            "printf '%s\\n' \"$AIPANE_TEST_NEW_NAME\"\n",
            new_name=new_name,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        actual_name = self.tmux(
            "display-message", "-p", "-t", self.window_id, "#{window_name}"
        ).stdout.rstrip("\n")
        self.assertEqual(actual_name, new_name)

    def test_helper_uses_query_only_fzf_mode_without_blank_candidate(self):
        new_name = "query-only"
        result = self.run_helper(
            """
byte_count=$(wc -c | tr -d ' ')
[ "$byte_count" = 0 ] || exit 90
case "$*" in
  *enter:accept-or-print-query*) ;;
  *) exit 91 ;;
esac
printf '%s\\n' "$AIPANE_TEST_NEW_NAME"
""",
            new_name=new_name,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        actual_name = self.tmux(
            "display-message", "-p", "-t", self.window_id, "#{window_name}"
        ).stdout.rstrip("\n")
        self.assertEqual(actual_name, new_name)

    def test_helper_layout_uses_short_prompt_and_english_right_aligned_footer(self):
        text = RENAME_BIN.read_text(encoding="utf-8")

        self.assertIn("--prompt='› '", text)
        self.assertIn('--footer="$footer_text"', text)
        self.assertIn("--footer-border=none", text)
        self.assertIn("footer_hint='Enter Save · Esc Cancel'", text)
        self.assertIn("footer_hint_width=23", text)
        self.assertNotIn("--header=", text)
        self.assertNotIn("新名称", text)
        self.assertNotIn("保存", text)
        self.assertNotIn("取消", text)

    def test_helper_rejects_unexpanded_window_id(self):
        result = self.run_helper(
            "exit 99\n",
            target="#{window_id}",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid window target", result.stderr)

    def test_helper_cancel_keeps_window_name(self):
        result = self.run_helper("exit 130\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        actual_name = self.tmux(
            "display-message", "-p", "-t", self.window_id, "#{window_name}"
        ).stdout.rstrip("\n")
        self.assertEqual(actual_name, "original")


class ColourPalettePopupTests(unittest.TestCase):
    def test_print_mode_groups_ansi_rgb_cube_and_grayscale_colours(self):
        result = subprocess.run(
            [str(COLOUR_PALETTE_BIN), "--print"],
            check=True,
            capture_output=True,
            text=True,
        )

        colour_lines = [
            line
            for line in result.stdout.splitlines()
            if "\x1b[48;5;" in line
        ]
        colour_rows = [
            [int(value) for value in re.findall(r"\x1b\[48;5;(\d+)m", line)]
            for line in colour_lines
        ]

        self.assertIn("ANSI colours (0-15)", result.stdout)
        self.assertIn(
            "RGB cube (16-231): R blocks, G rows, B columns",
            result.stdout,
        )
        self.assertIn("Grayscale (232-255)", result.stdout)
        self.assertEqual(colour_rows[:2], [list(range(8)), list(range(8, 16))])

        expected_cube_rows = []
        for left_red in (0, 2, 4):
            right_red = left_red + 1
            for green in range(6):
                expected_cube_rows.append(
                    [
                        16 + 36 * left_red + 6 * green + blue
                        for blue in range(6)
                    ]
                    + [
                        16 + 36 * right_red + 6 * green + blue
                        for blue in range(6)
                    ]
                )
        self.assertEqual(colour_rows[2:20], expected_cube_rows)
        self.assertEqual(
            colour_rows[20:],
            [list(range(232, 244)), list(range(244, 256))],
        )

        all_colours = [colour for row in colour_rows for colour in row]
        self.assertEqual(len(all_colours), 256)
        self.assertEqual(sorted(all_colours), list(range(256)))

    def test_interactive_mode_starts_at_top_scrolls_and_quits(self):
        for exit_key in ("q", "Escape"):
            socket = f"palette-popup-{os.getpid()}-{id(self)}-{exit_key}"
            session = "palette"
            subprocess.run(
                [
                    "tmux",
                    "-L",
                    socket,
                    "-f",
                    "/dev/null",
                    "new-session",
                    "-d",
                    "-x",
                    "86",
                    "-y",
                    "20",
                    "-s",
                    session,
                    str(COLOUR_PALETTE_BIN),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            try:
                deadline = time.monotonic() + 3
                while True:
                    first_screen = subprocess.run(
                        ["tmux", "-L", socket, "capture-pane", "-p", "-t", session],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                    if "tmux 256-colour palette" in first_screen or time.monotonic() >= deadline:
                        break
                    time.sleep(0.02)
                self.assertEqual(
                    first_screen.splitlines()[0],
                    "tmux 256-colour palette",
                )

                subprocess.run(
                    ["tmux", "-L", socket, "send-keys", "-t", session, "Down"],
                    check=True,
                    capture_output=True,
                )
                time.sleep(0.1)
                self.assertEqual(
                    subprocess.run(
                        ["tmux", "-L", socket, "has-session", "-t", session],
                        check=False,
                        capture_output=True,
                    ).returncode,
                    0,
                    "Down must scroll rather than trigger the Esc binding",
                )

                subprocess.run(
                    ["tmux", "-L", socket, "send-keys", "-t", session, exit_key],
                    check=True,
                    capture_output=True,
                )
                time.sleep(0.2)
                self.assertNotEqual(
                    subprocess.run(
                        ["tmux", "-L", socket, "has-session", "-t", session],
                        check=False,
                        capture_output=True,
                    ).returncode,
                    0,
                )
            finally:
                subprocess.run(
                    ["tmux", "-L", socket, "kill-server"],
                    check=False,
                    capture_output=True,
                )

    def test_pane_border_double_click_zoom_and_right_click_menu(self):
        socket = f"ws-border-mouse-{os.getpid()}-{id(self)}"
        environment = {**os.environ, "TERM": "xterm-256color"}
        master_fd = None
        child_pid = None

        def tmux(*args: str, check: bool = True):
            return subprocess.run(
                ["tmux", "-L", socket, *args],
                check=check,
                capture_output=True,
                text=True,
                env=environment,
            )

        def drain() -> None:
            assert master_fd is not None
            while True:
                ready, _, _ = select.select([master_fd], [], [], 0.01)
                if not ready:
                    break
                try:
                    if not os.read(master_fd, 4096):
                        break
                except BlockingIOError:
                    break

        def wait_until(predicate, timeout: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                drain()
                if predicate():
                    return True
                time.sleep(0.02)
            return predicate()

        def pane_ids() -> list[str]:
            return tmux("list-panes", "-t", "bm:1", "-F", "#{pane_id}").stdout.splitlines()

        def active_pane() -> str:
            return tmux("display-message", "-p", "-t", "bm:1", "#{pane_id}").stdout.strip()

        def is_zoomed() -> bool:
            return tmux("display-message", "-p", "-t", "bm:1", "#{window_zoomed_flag}").stdout.strip() == "1"

        def popup_count(client: str) -> int:
            return sum(
                (": display-popup" in line and "-x C -y C" in line)
                for line in tmux("show-messages", "-t", client).stdout.splitlines()
            )

        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            d2_real = os.path.realpath(d2)
            try:
                tmux(
                    "-f", "/dev/null", "new-session", "-d", "-s", "bm",
                    "-c", d1, "-x", "100", "-y", "30", "sleep 120",
                )
                tmux("source-file", str(TMUX_WS))
                tmux("move-window", "-r", "-t", "bm")
                # Force detector to treat panes as agents so last-pane Close opens confirmation popup.
                fake_agent = Path(d1) / "fake-agent-detector"
                fake_agent.write_text("#!/bin/sh\necho active\n", encoding="utf-8")
                fake_agent.chmod(0o755)
                tmux("set-option", "-g", "@aipane-agent-status-command", str(fake_agent))
                tmux("set-option", "-g", "@aipane-close-window-popup-command", str(CLOSE_POPUP_BIN))

                p1 = active_pane()
                p2 = tmux(
                    "split-window", "-h", "-P", "-F", "#{pane_id}",
                    "-t", p1, "-c", d2, "sleep 120",
                ).stdout.strip()
                tmux("select-pane", "-t", p1)
                p2_left = int(tmux("display-message", "-p", "-t", p2, "#{pane_left}").stdout.strip())
                x_p2 = p2_left + 4

                child_pid, master_fd = pty.fork()
                if child_pid == 0:
                    termios.tcsetwinsize(0, (30, 100))
                    os.execvpe(
                        "tmux", ["tmux", "-L", socket, "attach-session", "-t", "bm"],
                        environment,
                    )
                os.set_blocking(master_fd, False)
                self.assertTrue(
                    wait_until(lambda: bool(tmux("list-clients", "-t", "bm").stdout.strip())),
                    "client did not attach",
                )
                client = tmux("list-clients", "-t", "bm", "-F", "#{client_name}").stdout.strip().splitlines()[0]
                time.sleep(0.15)
                drain()

                # 1. Single-click inactive p2 top bar must NOT steal focus.
                os.write(master_fd, f"\x1b[<0;{x_p2};1M\x1b[<0;{x_p2};1m".encode())
                time.sleep(0.35)
                drain()
                self.assertEqual(active_pane(), p1)
                self.assertFalse(is_zoomed())

                # 2. Double-click inactive p2 top bar activates and zooms p2; double-click again unzooms.
                for _ in range(2):
                    os.write(master_fd, f"\x1b[<0;{x_p2};1M\x1b[<0;{x_p2};1m".encode())
                    time.sleep(0.05)
                self.assertTrue(
                    wait_until(lambda: active_pane() == p2 and is_zoomed()),
                    "double-clicking inactive pane top bar did not activate and zoom it",
                )
                time.sleep(0.35)
                for _ in range(2):
                    os.write(master_fd, b"\x1b[<0;10;1M\x1b[<0;10;1m")
                    time.sleep(0.05)
                self.assertTrue(
                    wait_until(lambda: not is_zoomed()),
                    "double-clicking zoomed pane top bar did not unzoom",
                )

                # 3. Right-click inactive p2 top bar -> 'h' splits p2 in p2's cwd.
                tmux("select-pane", "-t", p1)
                time.sleep(0.35)
                os.write(master_fd, f"\x1b[<2;{x_p2};1M\x1b[<2;{x_p2};1m".encode())
                time.sleep(0.15)
                os.write(master_fd, b"h")
                self.assertTrue(
                    wait_until(lambda: len(pane_ids()) == 3),
                    "border right-click Split Right did not create a third pane",
                )
                p3 = [pid for pid in pane_ids() if pid not in (p1, p2)][0]
                p3_cwd = os.path.realpath(
                    tmux("display-message", "-p", "-t", p3, "#{pane_current_path}").stdout.strip()
                )
                self.assertEqual(p3_cwd, d2_real)

                # 4. Right-click inactive p2 top bar -> 'X' kills p2 immediately (keeps p1 and p3).
                tmux("select-pane", "-t", p1)
                p2_left_now = int(tmux("display-message", "-p", "-t", p2, "#{pane_left}").stdout.strip())
                time.sleep(0.35)
                os.write(master_fd, f"\x1b[<2;{p2_left_now + 4};1M\x1b[<2;{p2_left_now + 4};1m".encode())
                time.sleep(0.15)
                os.write(master_fd, b"X")
                self.assertTrue(
                    wait_until(lambda: p2 not in pane_ids() and p1 in pane_ids()),
                    f"border right-click Close did not kill inactive pane {p2}: {pane_ids()}",
                )

                # 5. Last pane Close via border right-click opens AI-guarded centered close popup.
                tmux("kill-pane", "-t", p3)
                self.assertEqual(pane_ids(), [p1])
                before_popups = popup_count(client)
                time.sleep(0.35)
                os.write(master_fd, b"\x1b[<2;10;1M\x1b[<2;10;1m")
                time.sleep(0.15)
                os.write(master_fd, b"X")
                self.assertTrue(
                    wait_until(lambda: popup_count(client) > before_popups),
                    "last-pane border right-click Close did not open guarded confirmation popup",
                )
                self.assertEqual(pane_ids(), [p1], "guarded last pane was killed without confirmation")
            finally:
                if master_fd is not None:
                    os.close(master_fd)
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                    os.waitpid(child_pid, 0)
                subprocess.run(
                    ["tmux", "-L", socket, "kill-server"],
                    check=False,
                    capture_output=True,
                )


class DocsPointerTests(unittest.TestCase):
    def test_docs_exist_and_name_public_confs(self):
        self.assertTrue(CHEATSHEET.is_file())
        self.assertTrue(WS_DOC.is_file())
        self.assertTrue(DOCTOR_BIN.is_file())
        self.assertTrue(os.access(DOCTOR_BIN, os.X_OK))
        doc = WS_DOC.read_text(encoding="utf-8")
        self.assertIn("conf/ghostty-tmux.conf", doc)
        self.assertIn("conf/tmux-workstation.conf", doc)
        self.assertIn("conf/tmux-window-wrap.conf", doc)
        self.assertIn("bin/tmux-rename-window-popup", doc)
        self.assertIn("bin/tmux-close-pick", doc)
        self.assertIn("bin/tmux-colour-palette", doc)
        self.assertIn("bin/aipane-doctor", doc)
        self.assertIn("aipane-doctor", README.read_text(encoding="utf-8"))
        self.assertIn("aipane-doctor", README_CN.read_text(encoding="utf-8"))
        self.assertIn("tmux-close-pick", README.read_text(encoding="utf-8"))
        self.assertIn("tmux-close-pick", README_CN.read_text(encoding="utf-8"))
        self.assertIn("`Cmd+Opt+P`", doc)
        self.assertIn("`Cmd+Opt+W`", doc)
        self.assertIn("`Cmd+Opt+O`", doc)
        self.assertIn("`Cmd+Opt+Shift+O`", doc)
        self.assertIn("@aipane-markdown-app", doc)
        self.assertIn("Cmd+Opt+O", README.read_text(encoding="utf-8"))
        self.assertIn("Cmd+Opt+Shift+O", README.read_text(encoding="utf-8"))
        self.assertIn("Cmd+Opt+O", README_CN.read_text(encoding="utf-8"))
        self.assertIn("Cmd+Opt+Shift+O", README_CN.read_text(encoding="utf-8"))

        cheatsheet = CHEATSHEET.read_text(encoding="utf-8")
        self.assertIn("| `Cmd+S` | prefix only |", cheatsheet)
        self.assertIn("| `Cmd+Opt+[` / `]` | prev / next session in name order |", cheatsheet)
        self.assertIn("| `Cmd+Opt+P` | interactive session & pane picker popup", cheatsheet)
        self.assertIn("| `Cmd+Opt+Y` | copy current pane's AI session ref (`<agent>:<id>`) to clipboard |", cheatsheet)
        self.assertIn("| `Cmd+Opt+Shift+Y` | in-place spatial multi-pane AI session copy pick", cheatsheet)
        self.assertIn("| `Cmd+Opt+O` | open current pane's last AI reply in a Markdown viewer", cheatsheet)
        self.assertIn("| `Cmd+Opt+Shift+O` | open current pane's full AI session in a Markdown viewer", cheatsheet)
        self.assertIn("| `Cmd+Opt+K` | pin current pane's last AI reply to a separate writable snapshot", cheatsheet)
        self.assertIn("| `prefix O` / `Cmd+Opt+O` | open current pane's last AI reply in a Markdown viewer |", cheatsheet)
        self.assertIn("| `prefix R` / `Cmd+Opt+Shift+O` | open current pane's full AI session in a Markdown viewer |", cheatsheet)
        self.assertIn("| `prefix K` / `Cmd+Opt+K` | pin current pane's last AI reply to a separate writable snapshot |", cheatsheet)
        self.assertIn("@aipane-markdown-app", cheatsheet)
        self.assertIn("| `Cmd+Opt+W` | in-place spatial multi-pane close pick", cheatsheet)
        self.assertIn("| `Cmd+I` | centered popup rename window |", cheatsheet)
        self.assertIn("| `Cmd+B` | toggle tmux statusline |", cheatsheet)
        self.assertIn(
            "| `prefix T` / `Cmd+B` | toggle tmux statusline across all sessions (persisted across restarts) |",
            cheatsheet,
        )
        self.assertIn("| double-click pane top bar | zoom / unzoom that pane |", cheatsheet)
        self.assertIn("| double-click status window label | zoom / unzoom that window's pane |", cheatsheet)
        self.assertIn("| right-click pane top bar | pane menu", cheatsheet)
        self.assertIn("red-background `OFF` badge", cheatsheet)
        self.assertIn(
            "| `prefix P` | indexed colour palette "
            "(`0–255`; `q`/`Esc` closes) |",
            cheatsheet,
        )

    def test_window_jump_install_option_and_repeat_behavior_are_documented(self):
        readme = README.read_text(encoding="utf-8")
        readme_cn = README_CN.read_text(encoding="utf-8")
        workstation = WS_DOC.read_text(encoding="utf-8")
        cheatsheet = CHEATSHEET.read_text(encoding="utf-8")

        for text in (readme, readme_cn, workstation, cheatsheet):
            self.assertIn("tmux-window-jump", text)
            self.assertIn("tmux-layout-cycle", text)
        self.assertIn("@tmux-window-jump-timeout-ms", workstation)
        self.assertIn("0 → 10 → 20", cheatsheet)
        self.assertIn("1 → 11 → 21", cheatsheet)
        self.assertIn("9 → 19 → 29", cheatsheet)


if __name__ == "__main__":
    unittest.main()

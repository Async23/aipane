"""Own recovery side effects, verification, retry, and durable intent.

The zsh ai-restore command owns snapshot parsing and tool-specific resume command
construction; ai-restart can additionally provide a sealed exact restart plan.
This module is the single stateful recovery interface: it persists intent,
replaces panes when explicitly authorized, launches cleanly, verifies readiness,
retries transient failures, and only then publishes the new pane binding.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


LIB_DIR = Path(__file__).resolve().parents[1] / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from agent_activity import (  # noqa: E402
    ActivityError,
    AgentActivity,
    TmuxActivityAdapter,
)
from live_sessions import selected_claude_session
from agy_sessions import AGY_RECOVERY_FIELDS
from recovery_plan import (GUARD_FIELDS, TOOL_TAGS, RecoveryPlanError, load_sealed_plan,
                           normalize_plan, ensure_unique_sessions, session_identity)
from recovery_state import PendingStore, pane_key, pending_agy_intent, recovery_id
from codex_sessions import session_loaded as codex_session_loaded, session_writers
from dsh_sessions import current_session as dsh_current_session, matches_session as dsh_matches_session, is_dsh_command_line


SHELL_COMMANDS = {
    "zsh",
    "-zsh",
    "bash",
    "-bash",
    "sh",
    "-sh",
    "fish",
    "-fish",
    "",
}

FIELD_SEPARATOR = "\x1f"
AUTO_RESUME_PREFIX = "AIPANE_AUTO_RESUME=1 "
AGY_INPUT_OWNER = "@aipane-recovery-input-owner"
AGY_INPUT_STATE = ("#{pid}/#{pane_id}/#{pane_pid}/#{pane_current_command}/#{pane_in_mode}/"
                   "#{pane_synchronized}/#{pane_input_off}/#{" + AGY_INPUT_OWNER + "}")
UNIQUE_SESSION_TOOLS = frozenset({"codex", "agy", "mcode"})
_SGR_RE = re.compile(r"\x1b\[[0-9;:]*m")
_SGR_PARAM_RE = re.compile(r"\x1b\[([0-9;:]*)m")
_TRAILING_RESET_SGR_RE = re.compile(r"(?:\x1b\[(?:0|39)m)+$")
_SWARM_BAR_PREFIX_RE = re.compile(
    r"^(?:\x1b\[[0-9;:]*m)*  \x1b\[([0-9;:]+)m●\x1b\[[0-9;:]*m Swarm\("
)
_SWARM_BAR_MARKER_RE = re.compile(
    r"(?:\b\d+\s+posts?\b|\balt\+s\b|\bboard\b|\bdismiss\b|…$)"
)


def _is_color_sgr(params: str) -> bool:
    return bool(params) and params not in {"0", "39", "49"}


def _normalize_border_ansi(row: str) -> str:
    return _TRAILING_RESET_SGR_RE.sub("", row)


def _is_native_swarm_bar(raw_row: str) -> bool:
    """Verify a native single-row agy Swarm footer (never plain pasted draft text)."""
    match = _SWARM_BAR_PREFIX_RE.match(raw_row)
    if not match or not _is_color_sgr(match.group(1)):
        return False
    plain = _SGR_RE.sub("", raw_row)
    if not plain.startswith("  ● Swarm("):
        return False
    tail_raw = raw_row[match.end():]
    tail_plain = plain[len("  ● Swarm("):]
    if ")  " in tail_plain:
        _, _, after_title = tail_plain.partition(")  ")
        if not _SWARM_BAR_MARKER_RE.search(after_title):
            return False
        return any(_is_color_sgr(item.group(1)) for item in _SGR_PARAM_RE.finditer(tail_raw))
    return tail_plain.endswith("…") or tail_plain.endswith("…)")


class RestoreExecutionError(RuntimeError):
    pass


def positive_float(environment: dict[str, str], name: str, default: float) -> float:
    try:
        value = float(environment.get(name, str(default)))
    except ValueError as error:
        raise RestoreExecutionError(f"{name} must be a number") from error
    if value <= 0:
        raise RestoreExecutionError(f"{name} must be greater than zero")
    return value


def nonnegative_float(
    environment: Mapping[str, str], name: str, default: float
) -> float:
    try:
        value = float(environment.get(name, str(default)))
    except ValueError as error:
        raise RestoreExecutionError(f"{name} must be a number") from error
    if value < 0:
        raise RestoreExecutionError(f"{name} must not be negative")
    return value


def configured_pending_store(environment: Mapping[str, str], state_dir: Path,
                             server: tuple[str, str] | None = None) -> PendingStore:
    path = Path(environment.get("AIPANE_RESTORE_PENDING", str(state_dir / "restore-pending.json")))
    max_age = nonnegative_float(environment, "AI_RESTORE_PENDING_MAX_AGE", 0)
    return PendingStore(path, max_age, server)


def positive_int(environment: dict[str, str], name: str, default: int) -> int:
    try:
        value = int(environment.get(name, str(default)))
    except ValueError as error:
        raise RestoreExecutionError(f"{name} must be an integer") from error
    if value <= 0:
        raise RestoreExecutionError(f"{name} must be greater than zero")
    return value



def read_plan(path: Path) -> list[dict[str, Any]]:
    raw_items: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise RestoreExecutionError(f"cannot read recovery plan {path}: {error}") from error
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as error:
            raise RestoreExecutionError(
                f"invalid recovery plan JSON on line {number}: {error}"
            ) from error
        if not isinstance(raw, dict):
            raise RestoreExecutionError(
                f"recovery plan line {number} must be a JSON object"
            )
        raw_items.append(raw)
    return normalize_plan(raw_items, source="recovery plan")


def is_mcode_command_line(command: str) -> bool:
    """Recognize mcode in the executable/script position, never a later argument."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    script = argv[0]
    if Path(script).name.lower() == "node":
        script = argv[1] if len(argv) > 1 else ""
        if not script or script.startswith("-"):
            return False
    name = Path(script).name.lower()
    normalized = script.lower().replace("\\", "/")
    return (
        name in {"mcode", "minimax-code"}
        or "/@minimax-ai/code/" in normalized
        or normalized.endswith("/@minimax-ai/code")
    )


def command_matches(
    tool: str,
    current_command: str,
    *,
    allow_ambiguous_node: bool = True,
) -> bool:
    command = current_command.lower()
    if tool == "agy":
        return command == "agy"
    if tool == "pi":
        return (
            (allow_ambiguous_node and command == "node")
            or command == "pi"
            or command.startswith("pi-")
        )
    if tool == "grok":
        return command == "grok" or command.startswith("grok-")
    if tool == "claude":
        return command in {"claude", "claude-guard"}
    if tool == "codex":
        return command in {"codex", "codexx"} or command.startswith("codex-")
    if tool == "kimi":
        return command == "kimi" or command.startswith("kimi-")
    if tool == "dsh":
        return command in {"dsh", "dsh-tui", "dst"} or (
            allow_ambiguous_node and command == "node"
        )
    if tool == "mcode":
        return command in {"mcode", "minimax-code"} or (
            allow_ambiguous_node and command == "node"
        )
    return False


class Tmux:
    def __init__(self, environment: dict[str, str]) -> None:
        self.environment = environment
        self.command = shlex.split(environment.get("AIPANE_TMUX", "tmux"))
        if not self.command:
            raise RestoreExecutionError("AIPANE_TMUX resolved to an empty command")
        self.activity = AgentActivity(
            adapter=TmuxActivityAdapter(
                command=self.command,
                environment=environment,
            )
        )

    def run(
        self,
        *arguments: str,
        check: bool = False,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command, *arguments],
            check=check,
            capture_output=capture_output,
            text=True,
        )

    def current_command(self, target: str) -> str | None:
        completed = self.run(
            "display-message",
            "-p",
            "-t",
            target,
            "#{pane_current_command}",
        )
        if completed.returncode != 0:
            return None
        return completed.stdout.strip()

    def send(self, *arguments: str) -> bool:
        return self.run("send-keys", *arguments).returncode == 0

    def server_identity(self) -> tuple[str, str] | None:
        completed = self.run("display-message", "-p", "#{socket_path}\t#{pid}")
        if completed.returncode != 0:
            return None
        fields = completed.stdout.rstrip("\n").split("\t")
        if len(fields) != 2 or not all(fields):
            return None
        return fields[0], fields[1]

    def pane_identity(self, target: str) -> tuple[str, str, str] | None:
        completed = self.run(
            "display-message",
            "-p",
            "-t",
            target,
            "#{pane_id}\t#{socket_path}\t#{pid}",
        )
        if completed.returncode != 0:
            return None
        fields = completed.stdout.rstrip("\n").split("\t")
        if len(fields) != 3 or not all(fields):
            return None
        return fields[0], fields[1], fields[2]

    def recovery_guard(self, target: str) -> dict[str, str] | None:
        inspection = self.activity.inspect(target)
        if not inspection.available or inspection.guard is None:
            return None
        guard = inspection.guard.as_dict()
        if any(not guard[field_name] for field_name in GUARD_FIELDS[:5]):
            return None
        return guard

    def guard_matches(self, target: str, expected: dict[str, Any]) -> bool:
        return self.recovery_guard(target) == {
            field_name: str(expected.get(field_name, ""))
            for field_name in GUARD_FIELDS
        }

    def foreground_command(self, target: str) -> str:
        process = self.foreground_process(target)
        return process[1] if process else ""

    def foreground_process(self, target: str) -> tuple[int, str] | None:
        processes = self.foreground_processes(target)
        return processes[0] if processes else None

    def foreground_processes(self, target: str) -> list[tuple[int, str]]:
        completed = self.run(
            "display-message",
            "-p",
            "-t",
            target,
            "#{pane_tty}",
        )
        if completed.returncode != 0:
            return []
        tty = completed.stdout.strip().removeprefix("/dev/")
        if not tty:
            return []
        try:
            processes = subprocess.run(
                [
                    "ps",
                    "-ww",
                    "-t",
                    tty,
                    "-o",
                    "pid=",
                    "-o",
                    "pgid=",
                    "-o",
                    "stat=",
                    "-o",
                    "command=",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            return []
        if processes.returncode != 0:
            return []
        leaders: list[tuple[int, str]] = []
        others: list[tuple[int, str]] = []
        for line in processes.stdout.splitlines():
            fields = line.strip().split(maxsplit=3)
            if (
                len(fields) == 4
                and fields[0].isdigit()
                and fields[1].isdigit()
                and "+" in fields[2]
            ):
                entry = (int(fields[0]), fields[3])
                if fields[0] == fields[1]:
                    leaders.append(entry)
                else:
                    others.append(entry)
        return [*leaders, *others]

    def capture_failure(self, target: str) -> str:
        completed = self.run("capture-pane", "-pJ", "-t", target, "-S", "-40")
        if completed.returncode != 0:
            return "pane disappeared"
        candidates = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        for line in reversed(candidates):
            lowered = line.lower()
            if any(
                marker in lowered
                for marker in ("error", "failed", "not found", "unable", "invalid", "timed out")
            ):
                return line
        return "pane returned to its shell"

    def capture_visible(self, target: str) -> str:
        completed = self.run("capture-pane", "-p", "-t", target)
        return completed.stdout if completed.returncode == 0 else ""

    def agy_prompt_check(self, target: str, *, input_off: bool = False) -> tuple[str, str]:
        """Return (enclosing shell PID, "") only at the native editor's empty prompt."""
        # One tmux command queue reads the cursor and screen. History can quote
        # an entire prompt, so only the active, single-line editor counts.
        default_error = "could not confirm an empty Antigravity input prompt"
        fmt = ("#{pane_current_command} #{pane_in_mode} #{cursor_flag} #{cursor_x} "
               "#{cursor_y} #{pane_width} #{pane_pid} #{pane_synchronized} #{pane_input_off}")
        result = self.run("display-message", "-p", "-t", target, fmt, ";",
                          "capture-pane", "-e", "-p", "-t", target)
        rows = result.stdout.splitlines()
        fields = rows.pop(0).split() if rows else []
        if (result.returncode or len(fields) != 9
                or fields[0] != "agy" or fields[1] != "0"
                or fields[7:] != ["0", str(int(input_off))]
                or not all(field.isdigit() for field in fields[2:7])):
            return "", default_error
        cursor_flag, cursor_x, y, width = (int(fields[2]), int(fields[3]), int(fields[4]), int(fields[5]))
        border = "─" * width
        if cursor_flag == 0 and (len(rows) < 3 or not any(_SGR_RE.sub("", row) == border for row in rows)):
            return "", (
                f"Antigravity input prompt is not visible (pane is {width}x{len(rows)} "
                "or covered by a banner/overlay; resize/zoom the pane or dismiss the banner and retry)"
            )
        if cursor_flag != 1 or cursor_x != 2 or not 0 < y < len(rows) - 1:
            return "", default_error
        if any(_SGR_RE.sub("", rows[i]) != border for i in (y - 1, y + 1)):
            return "", default_error
        top_border = _normalize_border_ansi(rows[y - 1])
        if _normalize_border_ansi(rows[y + 1]) != top_border:
            return "", default_error
        after_start = y + 2
        if (y + 3 < len(rows)
                and _SGR_RE.sub("", rows[y + 3]) == border
                and _normalize_border_ansi(rows[y + 3]) == top_border
                and _is_native_swarm_bar(rows[y + 2])):
            after_start = y + 4
        if any(_SGR_RE.sub("", row) == border for row in rows[after_start:]):
            return "", default_error
        prompt = _SGR_RE.sub("", rows[y])
        if prompt == ">":
            return fields[6], ""
        # A copied mode hint in an editable draft has the input's color.
        # Native hint text has its own color, beginning after the prompt space.
        hint = prompt.removeprefix("> ")
        if hint == prompt or not re.search(r" \x1b\[[0-9;:]+m", rows[y]):
            return "", default_error
        for known in ("Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
                      "Plan mode: research & plan only (shift+tab to cycle)",
                      "Accept-edits mode: file edits auto-approved (shift+tab to cycle)",
                      "Best-of-N mode: parallel arms, /model to pick models (shift+tab to cycle)"):
            if hint == known or (hint.endswith("...") and "mode: " in hint and known.startswith(hint[:-3])):
                return fields[6], ""
        return "", default_error

    def agy_prompt_shell_pid(self, target: str, *, input_off: bool = False) -> str:
        """Return the enclosing shell PID only at the native editor's empty prompt."""
        shell_pid, _ = self.agy_prompt_check(target, input_off=input_off)
        return shell_pid

    @contextmanager
    def hold_agy_input(self, item: dict, shell_pid: str):
        target = item["pane_id"]
        owner = uuid.uuid4().hex
        expected = f"{item['server_pid']}/{target}/{shell_pid}/agy/0/0/0/"
        acquire = [*self.command, "if-shell", "-F", "-t", target, f"#{{==:{AGY_INPUT_STATE},{expected}}}",
                   f"set-option -p -t {target} {AGY_INPUT_OWNER} {owner} ; select-pane -d -t {target} ; display-message -p held"]
        release = [*self.command, "if-shell", "-F", "-t", target, f"#{{==:#{{{AGY_INPUT_OWNER}}},{owner}}}",
                   f"select-pane -e -t {target} ; set-option -pu -t {target} {AGY_INPUT_OWNER}"]
        # The guardian owns both tmux operations. EOF from the executor also
        # releases the pane after SIGKILL. A pre-existing input lock is never adopted.
        script = (f'if [ "$({shlex.join(acquire)})" != held ]; then exit 1; fi\n'
                  "trap '' PIPE\nprintf 'held\\n'\nIFS= read -r done\n"
                  f"exec {shlex.join(release)}")
        with subprocess.Popen(["/bin/sh", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, start_new_session=True) as guardian:
            try:
                yield owner if guardian.stdout.readline().strip() == "held" else ""
            finally:
                guardian.stdin.close()

    def _agy_input_lock_state(
        self,
        item: dict,
        shell_pid: str,
        owner: str,
    ) -> tuple[bool, str]:
        """Return (lock_intact, pane_current_command) for an isolated agy retry pane."""
        target = item["pane_id"]
        fmt = FIELD_SEPARATOR.join((
            "#{pid}",
            "#{pane_id}",
            "#{pane_pid}",
            "#{pane_in_mode}",
            "#{pane_synchronized}",
            "#{pane_input_off}",
            f"#{{{AGY_INPUT_OWNER}}}",
            "#{pane_current_command}",
        ))
        completed = self.run("display-message", "-p", "-t", target, fmt)
        if completed.returncode != 0:
            return False, ""
        parts = completed.stdout.rstrip("\r\n").split(FIELD_SEPARATOR)
        if len(parts) != 8:
            return False, ""
        expected_lock = [
            str(item["server_pid"]),
            target,
            str(shell_pid),
            "0",
            "0",
            "1",
            owner,
        ]
        if parts[:7] != expected_lock:
            return False, ""
        return True, parts[7]

    def submit_after_agy_exit(
        self,
        item: dict,
        shell_pid: str,
        owner: str,
        command: str,
        *,
        timeout: float = 0.0,
        poll_interval: float = 0.05,
    ) -> bool:
        target = item["pane_id"]
        deadline = time.monotonic() + max(0.0, timeout)
        step = poll_interval if poll_interval > 0 else 0.01

        def _wait_shell_command(*, after_changed: bool = False) -> str:
            while True:
                intact, current = self._agy_input_lock_state(item, shell_pid, owner)
                if not intact:
                    return ""
                if current and current.lower() in SHELL_COMMANDS and not after_changed:
                    return current
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ""
                after_changed = False
                time.sleep(min(step, remaining))

        enable = f"select-pane -e -t {target}"
        # Input stayed disabled while the editor exited. Clear any residual
        # terminal bytes on the original shell before submitting a command.
        clear = f"{enable} ; send-keys -t {target} C-c ; select-pane -d -t {target}"
        send = shlex.join(["send-keys", "-t", target, "-l", "--", command])
        finished = f"{enable} ; {send} ; send-keys -t {target} Enter ; set-option -pu -t {target} {AGY_INPUT_OWNER}"

        shell = _wait_shell_command()
        if not shell:
            return False
        while True:
            expected = f"{item['server_pid']}/{target}/{shell_pid}/{shell}/0/0/1/{owner}"
            condition = f"#{{==:{AGY_INPUT_STATE},{expected}}}"
            cleared = self.run("if-shell", "-F", "-t", target, condition, clear, "display-message -p changed")
            if cleared.returncode:
                return False
            if not cleared.stdout.strip():
                break
            shell = _wait_shell_command(after_changed=True)
            if not shell:
                return False

        while True:
            expected = f"{item['server_pid']}/{target}/{shell_pid}/{shell}/0/0/1/{owner}"
            condition = f"#{{==:{AGY_INPUT_STATE},{expected}}}"
            result = self.run("if-shell", "-F", "-t", target, condition, finished, "display-message -p changed")
            if result.returncode:
                return False
            if not result.stdout.strip():
                return True
            shell = _wait_shell_command(after_changed=True)
            if not shell:
                return False

    def default_shell(self) -> str:
        completed = self.run("show-option", "-gv", "default-shell")
        configured = completed.stdout.strip() if completed.returncode == 0 else ""
        return configured or self.environment.get("SHELL", "/bin/zsh")

    def _window_pane_sync_states(self, window_id: str) -> list[tuple[str, str]]:
        completed = self.run(
            "list-panes",
            "-t",
            window_id,
            "-F",
            f"#{{pane_id}}{FIELD_SEPARATOR}#{{pane_synchronized}}",
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return []
        states: list[tuple[str, str]] = []
        for line in completed.stdout.splitlines():
            fields = line.split(FIELD_SEPARATOR, 1)
            if len(fields) == 2 and fields[0]:
                states.append((fields[0], fields[1]))
        return states

    def synchronized_windows(
        self, items: list[dict[str, Any]]
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        pane_format = f"#{{window_id}}{FIELD_SEPARATOR}#{{synchronize-panes}}"
        for item in items:
            target = item["target"]
            completed = self.run("display-message", "-p", "-t", target, pane_format)
            if completed.returncode != 0:
                reason = completed.stderr.strip() or "pane disappeared"
                raise RestoreExecutionError(
                    f"could not inspect synchronized input for {target}: {reason}"
                )
            fields = completed.stdout.rstrip("\n").split(FIELD_SEPARATOR, 1)
            if len(fields) != 2 or not fields[0]:
                raise RestoreExecutionError(
                    f"could not resolve the window containing {target}"
                )
            window_id, state = fields
            pane_states = self._window_pane_sync_states(window_id)
            if pane_states and any(s in {"1", "on"} for _, s in pane_states):
                state = "1"
            result[window_id] = state
        return result

    def disable_synchronized_windows(self, items: list[dict[str, Any]]) -> list[str]:
        states = self.synchronized_windows(items)
        disabled = [
            window_id
            for window_id, synchronized in states.items()
            if synchronized in {"1", "on"}
        ]
        for window_id in states:
            completed = self.run(
                "set-window-option",
                "-t",
                window_id,
                "synchronize-panes",
                "off",
            )
            if completed.returncode != 0:
                reason = completed.stderr.strip() or "tmux rejected the option change"
                raise RestoreExecutionError(
                    f"could not disable synchronized input for {window_id}: {reason}"
                )
            pane_states = self._window_pane_sync_states(window_id)
            for pane_id, _ in pane_states:
                cleared = self.run(
                    "set-option",
                    "-p",
                    "-u",
                    "-t",
                    pane_id,
                    "synchronize-panes",
                )
                if cleared.returncode != 0:
                    reason = cleared.stderr.strip() or "tmux rejected pane option clear"
                    raise RestoreExecutionError(
                        f"could not clear pane synchronized input for {pane_id}: {reason}"
                    )
            if pane_states:
                self.run(
                    "set-option",
                    "-wu",
                    "-t",
                    window_id,
                    "@aipane-sync-managed",
                )
            verification = self.run(
                "display-message",
                "-p",
                "-t",
                window_id,
                "#{synchronize-panes}",
            )
            if verification.returncode != 0 or verification.stdout.strip() not in {
                "0",
                "off",
            }:
                raise RestoreExecutionError(
                    f"synchronized input is still enabled for {window_id}"
                )
            if pane_states:
                remaining = self._window_pane_sync_states(window_id)
                if any(s not in {"0", "off"} for _, s in remaining):
                    raise RestoreExecutionError(
                        f"pane-level synchronized input is still enabled in {window_id}"
                    )
        return disabled

    def respawn(self, target: str, cwd: str, shell: str) -> str:
        completed = self.run(
            "respawn-pane",
            "-k",
            "-t",
            target,
            "-c",
            cwd,
            shell,
        )
        if completed.returncode == 0:
            return ""
        return completed.stderr.strip() or "tmux rejected respawn-pane"

    def clear_activity(self, target: str) -> str:
        try:
            self.activity.clear(target)
        except ActivityError as error:
            return str(error)
        return ""

    def notify(self, message: str) -> None:
        self.run("display-message", message)




@dataclass
class Attempt:
    item: dict[str, Any]
    verify_timeout: float
    grok_offset: int | None
    existing_process: bool
    sent: bool
    seen_running: bool = False
    running_since: float | None = None
    ready_since: float | None = None


@dataclass
class ExecutionReport:
    verified: int
    pending: int
    skipped: int
    deferred: int
    blocked: int = 0
    invalid: int = 0
    disabled_windows: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    retained_pending: int = 0
    codex_background: dict[str, str] = field(default_factory=dict)

    def render(self) -> str:
        return (
            f"ai-restore: verified={self.verified} pending={self.pending} "
            f"skipped={self.skipped} deferred={self.deferred} "
            f"blocked={self.blocked} invalid={self.invalid}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "pending": self.pending,
            "skipped": self.skipped,
            "deferred": self.deferred,
            "blocked": self.blocked,
            "invalid": self.invalid,
            "disabled_windows": self.disabled_windows,
            "errors": self.errors,
            "retained_pending": self.retained_pending,
            "codex_background": self.codex_background,
        }


class RestoreExecutor:
    def __init__(self, environment: dict[str, str]) -> None:
        self.environment = environment
        self.state_dir = Path(
            environment.get("AIPANE_STATE_DIR")
            or Path(environment.get("XDG_DATA_HOME", Path.home() / ".local/share"))
            / "aipane"
        )
        self.tmux = Tmux(environment)
        self.store = configured_pending_store(environment, self.state_dir)
        self.lock_path = self.store.lock_path
        self.log_path = Path(
            environment.get("AIPANE_RESTORE_LOG", str(self.state_dir / "ai-restore.log"))
        )
        self.registry_path = Path(
            environment.get(
                "AIPANE_REGISTRY",
                str(self.state_dir / "registry.jsonl"),
            )
        )
        self.bind_command = shlex.split(
            environment.get("AIPANE_BIND_COMMAND", str(Path(__file__).resolve().parents[1] / "bin/aipane-bind"))
        )
        self.grok_log = Path(
            environment.get("AIPANE_GROK_LOG", str(Path.home() / ".grok/logs/unified.jsonl"))
        )
        self.max_attempts = positive_int(environment, "AI_RESTORE_MAX_ATTEMPTS", 2)
        self.verify_timeout = positive_float(
            environment, "AI_RESTORE_VERIFY_TIMEOUT", 10
        )
        self.batch_size = positive_int(environment, "AI_RESTORE_BATCH_SIZE", 6)
        self.background_results: dict[str, str] = {}
        self.agy_verify_timeout = positive_float(
            environment, "AI_RESTORE_AGY_VERIFY_TIMEOUT",
            self.verify_timeout if "AI_RESTORE_VERIFY_TIMEOUT" in environment else 65,
        )
        self.codex_verify_timeout = positive_float(
            environment, "AI_RESTORE_CODEX_VERIFY_TIMEOUT", 60
        )
        self.codex_home = Path(
            environment.get("CODEX_HOME") or Path.home() / ".codex"
        ).expanduser()
        self.grok_verify_timeout = positive_float(
            environment, "AI_RESTORE_GROK_VERIFY_TIMEOUT", 60
        )
        self.verify_stability = positive_float(
            environment, "AI_RESTORE_VERIFY_STABILITY", 1
        )
        self.grok_fallback_stability = positive_float(
            environment, "AI_RESTORE_GROK_FALLBACK_STABILITY", 50
        )
        self.retry_delay = nonnegative_float(
            environment, "AI_RESTORE_RETRY_DELAY", 5
        )
        self.launch_delay = nonnegative_float(
            environment, "AI_RESTORE_LAUNCH_DELAY", 0.4
        )
        self.interrupt_timeout = positive_float(
            environment, "AI_RESTORE_INTERRUPT_TIMEOUT", 15
        )
        self.poll_interval = min(
            positive_float(environment, "AI_RESTORE_POLL_INTERVAL", 0.1),
            self.verify_stability,
        )

    def scope_pending(self) -> None:
        self.store.server = self.tmux.server_identity()
        foreign = self.store.foreign_records()
        foreign_count = len(foreign)
        if self.store.server is None and foreign_count:
            raise RestoreExecutionError("cannot identify the current tmux server; pending recovery retained")
        if foreign_count:
            ids = ", ".join(item["recovery_id"] for item in foreign)
            print(
                f"aipane-restore-executor: retained {foreign_count} recovery record(s) "
                "outside the current tmux server; not retried "
                f"(ID: {ids}; use ai-restart --discard-pending ID to archive) "
                f"({self.store.path})",
                file=sys.stderr,
            )

    def identify_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        for raw in items:
            item = dict(raw)
            guard = item.get("guard")
            identity = tuple(guard[key] for key in ("pane_id", "socket_path", "server_pid")) if guard else self.tmux.pane_identity(item["target"])
            if identity is not None:
                item["pane_id"], item["socket_path"], item["server_pid"] = identity
            result.append(item)
        return result

    def _refresh_local_target(self, item: dict[str, Any]) -> dict[str, Any]:
        identity = tuple(item.get(key, "") for key in ("pane_id", "socket_path", "server_pid"))
        if all(identity) and self.tmux.pane_identity(identity[0]) == identity:
            coordinate = self.tmux.run("display-message", "-p", "-t", identity[0],
                                       "#{session_name}:#{window_index}.#{pane_index}")
            if coordinate.returncode == 0 and coordinate.stdout.strip():
                item["target"] = coordinate.stdout.strip()
        return item

    def pending_items(self) -> list[dict[str, Any]]:
        pending = self.store.load(time.time())
        for item in pending:
            self._refresh_local_target(item)
        return pending

    def log(self, message: str) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as log:
            log.write(f"{datetime.now().astimezone():%F %T} {message}\n")

    def grok_offset(self) -> int | None:
        try:
            return self.grok_log.stat().st_size
        except OSError:
            return None

    def grok_ready(self, sid: str, offset: int) -> bool:
        try:
            with self.grok_log.open("rb") as log:
                size = log.seek(0, os.SEEK_END)
                log.seek(offset if offset <= size else 0)
                for raw_line in log:
                    try:
                        event = json.loads(raw_line)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if event.get("msg") == "session loaded" and event.get("sid") == sid:
                        return True
        except OSError:
            return False
        return False

    def wait_for_shell(self, target: str) -> bool:
        deadline = time.monotonic() + self.interrupt_timeout
        while time.monotonic() < deadline:
            command = self.tmux.current_command(target)
            if command is not None and command.lower() in SHELL_COMMANDS:
                return True
            time.sleep(self.poll_interval)
        return False

    def mcode_foreground_running(self, target: str) -> bool:
        return any(
            is_mcode_command_line(command)
            for _, command in self.tmux.foreground_processes(target)
        )

    def tool_running(self, item: dict[str, Any], current_command: str) -> bool:
        if item["tool"] == "mcode":
            if command_matches("mcode", current_command, allow_ambiguous_node=False):
                return True
            if current_command.lower() == "node":
                return self.mcode_foreground_running(item["target"])
            return False
        if command_matches(item["tool"], current_command):
            return True
        if item["tool"] != "claude":
            return False
        # Native Claude can expose a version as tmux's short process name.
        # An MCP child may precede it in the foreground process listing.
        for _, command in self.tmux.foreground_processes(item["target"]):
            try:
                arguments = shlex.split(command)
            except ValueError:
                continue
            if arguments and Path(arguments[0]).name in {"claude", "claude-guard"}:
                return True
        return False

    def claude_resume_matches(self, item: dict[str, Any]) -> bool:
        """Verify the native process carries the exact intended resume ID."""
        sid = item.get("sid", "")
        if not sid:
            return False
        for _, command in self.tmux.foreground_processes(item["target"]):
            try:
                args = shlex.split(command)
            except ValueError:
                continue
            if not args or Path(args[0]).name not in {"claude", "claude-guard"}:
                continue
            if any(
                (arg in {"--resume", "-r"} and index + 1 < len(args) and args[index + 1] == sid)
                or arg == f"--resume={sid}"
                for index, arg in enumerate(args)
            ):
                return True
        return False

    def native_claude_matches(self, item: dict[str, Any]) -> bool | None:
        """Return None when a legacy plan can still use argv or its registry binding."""
        identity = item.get("guard") or item
        fmt = "#{pane_id}\t#{socket_path}\t#{pid}\t#{pane_current_command}\t#{pane_tty}\t#{pane_current_path}"
        result = self.tmux.run("display-message", "-p", "-t", item["target"], fmt)
        fields = result.stdout.rstrip("\n").split("\t")
        if result.returncode == 0 and len(fields) == 6:
            pane, socket, server, command, tty, cwd = fields
            if identity.get("pane_id") and (pane, socket, server) != (
                identity["pane_id"], identity.get("socket_path"), identity.get("server_pid")
            ):
                return False
            selected = selected_claude_session(pane, command, tty, cwd, self.environment,
                                               allow_foreground_child=command.lower() not in SHELL_COMMANDS)
            if selected is not None:
                return (selected["session_id"] == item.get("sid")
                        and Path(selected["cwd"]).resolve() == Path(item["cwd"]).resolve())
        return False if item.get("binding") == "native" else None

    def existing_tool_matches(
        self,
        item: dict[str, Any],
        current_command: str,
    ) -> bool:
        if not self.tool_running(item, current_command):
            return False
        if item["tool"] == "dsh":
            return self.dsh_ready(item)
        if item["tool"] == "claude" and self.claude_resume_matches(item):
            return True
        sid = item.get("sid", "")
        if sid and any(sid in command for _, command in self.tmux.foreground_processes(item["target"])):
            return True
        identity = self.tmux.pane_identity(item["target"])
        if not sid or identity is None or not self.registry_path.is_file():
            return False
        pane_id, socket_path, server_pid = identity
        latest: dict[str, Any] | None = None
        try:
            with self.registry_path.open(encoding="utf-8") as registry:
                for line in registry:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        record.get("pane") == pane_id
                        and record.get("sock") == socket_path
                        and str(record.get("srv", "")) == server_pid
                    ):
                        latest = record
        except OSError:
            return False
        tag = TOOL_TAGS.get(item["tool"])
        if latest and latest.get("sid") == sid and latest.get("tool") in {
            tag,
            item["tool"],
        }:
            return True
        return False

    def dsh_ready(self, item: dict[str, Any]) -> bool:
        identity = self.tmux.pane_identity(item["target"])
        if identity is None:
            return False
        pane_id, socket_path, server_pid = identity
        tty = self.tmux.run("display-message", "-p", "-t", item["target"], "#{pane_tty}").stdout.strip()
        record = dsh_current_session(
            pane_id=pane_id, socket_path=socket_path, server_pid=server_pid,
            pane_tty=tty, environment={**self.environment,
                                      **({"DSH_HOME": item["dsh_home"]} if item.get("dsh_home") else {})},
        )
        return dsh_matches_session(
            record, session_id=item.get("sid") or (record or {}).get("session_id", ""),
            cwd=item["cwd"], dsh_home=item.get("dsh_home", ""), session_root=item.get("session_root", ""),
        )

    def agy_session(self, item: dict[str, Any]) -> dict | None:
        from agy_sessions import current_session
        target = item.get("pane_id") or item["target"]
        identity = self.tmux.pane_identity(target)
        if not identity or (item.get("pane_id") and identity !=
                            (item["pane_id"], item.get("socket_path"), item.get("server_pid"))):
            return None
        tty = self.tmux.run("display-message", "-p", "-t", target, "#{pane_tty}")
        if tty.returncode:
            return None
        current = current_session(pane_id=identity[0], socket_path=identity[1], server_pid=identity[2],
                                  pane_tty=tty.stdout.strip(), environment=self.environment)
        if (not current or current["session_id"] != item.get("sid")
                or Path(current["cwd"]).resolve() != Path(item["cwd"]).resolve()
                or not current.get("agy_home")
                or str(Path(current["agy_home"]).resolve()) != session_identity(item, self.environment).store):
            return None
        return current

    @staticmethod
    def _agy_expected_agent(item: dict[str, Any]) -> str | None:
        agent = item.get("agy_agent")
        if not agent and "--agent" in item.get("command", ""):
            # Some legacy records retained the command but not its agent metadata.
            try:
                args = shlex.split(item["command"])
            except ValueError:
                args = []
            for index, arg in enumerate(args):
                if arg == "--":
                    break
                if arg == "--agent" and index + 1 < len(args):
                    agent = args[index + 1]
                elif arg.startswith("--agent="):
                    agent = arg.removeprefix("--agent=")
        return agent

    def agy_config_matches(self, item: dict[str, Any], current: dict) -> bool:
        from agy_catalog import agy_models_equivalent
        from agy_sessions import recovery_metadata
        metadata = recovery_metadata(current)
        agent = RestoreExecutor._agy_expected_agent(item)
        if agent is not None and current.get("agent_name") != agent:
            return False
        expected_model = item.get("agy_model", "")
        if expected_model and not agy_models_equivalent(
            expected_model,
            metadata.get("agy_model", ""),
            expected_effort=item.get("agy_effort", ""),
            observed_effort=metadata.get("agy_effort", ""),
            route=item.get("agy_route", "") or metadata.get("agy_route", ""),
            environment=self.environment,
        ):
            return False
        return all(not item.get(key) or metadata.get(key) == item[key]
                   for key in AGY_RECOVERY_FIELDS if key not in {"agy_home", "agy_agent", "agy_model"})

    @staticmethod
    def _item_pane_key(item: dict[str, Any]) -> tuple[str, str, str]:
        guard = item.get("guard")
        if isinstance(guard, dict) and all(guard.get(key) for key in ("socket_path", "server_pid", "pane_id")):
            return str(guard["socket_path"]), str(guard["server_pid"]), str(guard["pane_id"])
        return pane_key(item)

    def _agy_matches_pending_intent(self, item: dict[str, Any], prior: dict[str, Any]) -> bool:
        from agy_catalog import agy_models_equivalent
        if (("agy_agent" in item) != ("agy_agent" in prior)
                or RestoreExecutor._agy_expected_agent(item) != RestoreExecutor._agy_expected_agent(prior)):
            return False
        if not agy_models_equivalent(
            item.get("agy_model", ""),
            prior.get("agy_model", ""),
            expected_effort=item.get("agy_effort", ""),
            observed_effort=prior.get("agy_effort", ""),
            route=item.get("agy_route", "") or prior.get("agy_route", ""),
            environment=self.environment,
        ):
            return False
        return all(item.get(key, "") == prior.get(key, "")
                   for key in AGY_RECOVERY_FIELDS if key not in {"agy_home", "agy_model"})

    def agy_ready(self, item: dict[str, Any]) -> bool:
        current = self.agy_session(item)
        return bool(current and self.agy_config_matches(item, current))

    def agy_guard_matches(
        self,
        item: dict[str, Any],
        prior_pending: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    ) -> bool:
        current = self.agy_session(item)
        if not current:
            return False
        if self.agy_config_matches(item, current):
            return True
        if not prior_pending:
            return False
        prior = pending_agy_intent(prior_pending, self._item_pane_key(item), item)
        return prior is not None and self._agy_matches_pending_intent(item, prior)

    @staticmethod
    def agy_idle_for_retry(current: dict) -> bool:
        return (current["state"] == "idle" and not current.get("has_background_tasks")
                and not current.get("approval") and not current.get("waiting_questions")
                and not (current.get("stop") or {}).get("continuationActive"))

    def wait_for_original_shell(
        self,
        shell_pid: int,
        shell: dict[str, Any],
    ) -> bool:
        """Wait for the exact original shell to regain foreground TTY control.

        After SIGTERM stops Antigravity, tmux can report the pane's shell name
        slightly before zsh finishes tcsetpgrp() or brief precmd hooks. Poll
        only while the exact original shell identity stays intact with
        foreground=False; fail fast on exit or identity drift.
        """
        from agy_sessions import process_info

        deadline = time.monotonic() + self.interrupt_timeout
        while True:
            returned = process_info(shell_pid)
            if (
                not returned
                or returned["started_at"] != shell["started_at"]
                or returned["tty"] != shell["tty"]
                or returned["executable"] != shell["executable"]
            ):
                return False
            if returned["foreground"]:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(self.poll_interval, remaining))

    def recover_running_agy(self, item: dict[str, Any], *, retry: bool) -> tuple[Attempt | None, str]:
        """Verify the running session, or relaunch an idle one with mismatched settings."""
        from agy_sessions import process_info, session_writers
        verify = Attempt(item, self.agy_verify_timeout, None, existing_process=True, sent=False)
        if not retry:
            return verify, ""
        current = self.agy_session(item)
        if not current or not item.get("sid") or self.agy_config_matches(item, current):
            return verify, ""
        # A slow catalog can show a fallback model for tens of seconds
        # before the original session publishes its real selection.
        screen = " ".join(self.tmux.capture_visible(item["pane_id"]).split())
        if "is not recognized as a known model" in screen and "Ignoring the flag." in screen:
            return verify, ""
        if not self.agy_idle_for_retry(current):
            return None, "Antigravity is busy or waiting for input"
        target = item["pane_id"]
        if session_writers(item["sid"], current["agy_home"], self.environment) - {current["pid"]}:
            return None, "Antigravity conversation is also open in another process"
        shell_pid, prompt_error = self.tmux.agy_prompt_check(target)
        if not shell_pid:
            return None, prompt_error
        shell = process_info(int(shell_pid))
        if (not shell or not shell["executable"] or shell["executable"].lower() not in SHELL_COMMANDS
                or shell["tty"] != current.get("tty") or shell["foreground"]):
            return None, "Antigravity has no enclosing interactive shell for retry"
        with self.tmux.hold_agy_input(item, shell_pid) as owner:
            if not owner:
                return None, "could not isolate input to the original Antigravity pane"
            if self.tmux.agy_prompt_shell_pid(target, input_off=True) != shell_pid:
                return None, "Antigravity input changed before retry"
            latest = self.agy_session(item)
            if not latest or any(latest.get(key) != current.get(key) for key in ("pid", "started_at", "generation")):
                return None, "Antigravity foreground session changed"
            if self.agy_config_matches(item, latest):
                return verify, ""
            if not self.agy_idle_for_retry(latest):
                return None, "Antigravity is busy or waiting for input"
            try:
                os.kill(latest["pid"], signal.SIGTERM)
            except OSError as error:
                return None, f"could not stop the recorded Antigravity process: {error}"
            if not self.wait_for_shell(target):
                return None, "Antigravity did not return to its shell for retry"
            if not self.wait_for_original_shell(int(shell_pid), shell):
                return None, "original shell did not regain control of the pane"
            if session_writers(item["sid"], latest["agy_home"], self.environment):
                return None, "Antigravity conversation is already open in another process"
            command = f"cd -- {shlex.quote(item['cwd'])} && {item['command']}"
            if not self.tmux.submit_after_agy_exit(
                item,
                shell_pid,
                owner,
                command,
                timeout=self.interrupt_timeout,
                poll_interval=self.poll_interval,
            ):
                return None, "original shell changed or could not accept the Antigravity retry"
            return Attempt(item, self.agy_verify_timeout, None, existing_process=False, sent=True), ""

    def codex_foreground_loaded(self, target: str, sid: str, codex_home: Path) -> bool:
        if not sid:
            return False
        matching: list[int] = []
        fallback: list[int] = []
        for pid, command in self.tmux.foreground_processes(target):
            try:
                args = shlex.split(command)
            except ValueError:
                args = command.split()
            executable = Path(args[0]).name if args else ""
            if command_matches("codex", executable):
                matching.append(pid)
            else:
                fallback.append(pid)
        return any(
            codex_session_loaded(pid, sid, codex_home)
            for pid in (matching or fallback)
        )

    def pane_guard_matches(self, item: dict[str, Any]) -> bool:
        expected = (
            item.get("pane_id"),
            item.get("socket_path"),
            item.get("server_pid"),
        )
        if not all(expected):
            return False
        return self.tmux.pane_identity(item["target"]) == expected

    def launch(self, item: dict[str, Any], *, interrupt_running: bool,
               retry_pending: bool = False) -> tuple[Attempt | None, str]:
        target = item["target"]
        if not all(item.get(key) for key in ("pane_id", "socket_path", "server_pid")):
            return None, "saved recovery has no stable pane identity; archive it and confirm a new restart plan"
        if not self.pane_guard_matches(item):
            return None, "pane identity changed since recovery was planned"
        if item["tool"] == "agy":
            target = item["pane_id"]
        current = self.tmux.current_command(target)
        if current is None:
            return None, "pane disappeared"
        native_claude = (self.native_claude_matches(item)
                         if item["tool"] == "claude" and current.lower() not in SHELL_COMMANDS else None)
        if native_claude is False:
            return None, "Claude no longer confirms the requested session; left running"
        if native_claude:
            return Attempt(item, self.verify_timeout, None, existing_process=True, sent=False), ""
        if item["tool"] == "agy" and command_matches("agy", current):
            return self.recover_running_agy(item, retry=retry_pending or bool(item.get("attempts")))
        matches_existing = self.existing_tool_matches(item, current)
        if interrupt_running and self.tool_running(item, current):
            if item["tool"] == "dsh" and current == "node":
                # A retry may see another Node program occupying this pane.
                # Missing readiness is not authority to interrupt arbitrary node.
                matches_existing = matches_existing or any(
                    is_dsh_command_line(command)
                    for _, command in self.tmux.foreground_processes(target)
                )
            else:
                matches_existing = True
        if matches_existing:
            if not interrupt_running:
                return (
                    Attempt(
                        item=item,
                        verify_timeout=(
                            self.codex_verify_timeout if item["tool"] == "codex"
                            else self.verify_timeout
                        ),
                        grok_offset=None,
                        existing_process=True,
                        sent=False,
                    ),
                    "",
                )
            if not self.tmux.send("-t", target, "C-c") or not self.wait_for_shell(target):
                return None, "running Agent did not stop for retry"
            current = self.tmux.current_command(target) or ""
        if current.lower() not in SHELL_COMMANDS:
            return None, f"pane is running {current}"

        # C-c clears typed text and stale SGR mouse reports. -R resets tmux's
        # terminal state before the literal command is queued.
        if not self.tmux.send("-t", target, "C-c"):
            return None, "could not clear pane input"
        if not self.tmux.send("-R", "-t", target):
            return None, "could not reset pane terminal state"
        offset = self.grok_offset() if item["tool"] == "grok" else None
        # The shell may have changed directories while recovery was pending.
        # Fail at cd if the saved workspace vanished; never resume elsewhere.
        launch_command = item["command"]
        if item["tool"] == "codex":
            launch_command = f"CODEX_HOME={shlex.quote(str(item.get('codex_home') or self.codex_home))} {launch_command}"
        command = f"cd -- {shlex.quote(item['cwd'])} && {launch_command}"
        if not self.tmux.send("-l", "-t", target, command):
            return None, "could not send recovery command"
        if not self.tmux.send("-t", target, "Enter"):
            return None, "could not submit recovery command"

        timeout = self.grok_verify_timeout if item["tool"] == "grok" else self.verify_timeout
        if item["tool"] == "codex":
            timeout = self.codex_verify_timeout
        elif item["tool"] == "agy":
            timeout = self.agy_verify_timeout
        return (
            Attempt(
                item=item,
                verify_timeout=timeout,
                grok_offset=offset,
                existing_process=False,
                sent=True,
            ),
            "",
        )

    def verify_round(
        self, attempts: list[Attempt]
    ) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
        for attempt in attempts:
            attempt.item.setdefault("recovery_id", recovery_id(attempt.item))
        active = {attempt.item["recovery_id"]: attempt for attempt in attempts}
        # Launching the rest of a batch can exceed an earlier pane's timeout.
        # Start each verification budget when polling begins, so healthy panes
        # get their stability window before a timeout can trigger interruption.
        verification_started = time.monotonic()
        deadlines = {
            target: verification_started + attempt.verify_timeout
            for target, attempt in active.items()
        }
        verified: list[dict[str, Any]] = []
        failures: dict[str, str] = {}
        blocked: dict[str, str] = {}

        while active:
            now = time.monotonic()
            for identifier, attempt in tuple(active.items()):
                item = attempt.item
                target = item.get("pane_id", item["target"]) if item["tool"] == "agy" else item["target"]
                current = self.tmux.current_command(target)
                if current is None:
                    failures[identifier] = "pane disappeared"
                    active.pop(identifier)
                    continue
                auto_launcher = (
                    attempt.sent
                    and item["command"].startswith(AUTO_RESUME_PREFIX)
                )
                auto_claude = auto_launcher and item["tool"] == "claude"
                native_claude = (self.native_claude_matches(item)
                                 if item["tool"] == "claude" and current.lower() not in SHELL_COMMANDS else None)
                matched_claude = (native_claude if native_claude is not None else
                                  auto_claude and self.claude_resume_matches(item))
                if native_claude is not None or matched_claude or self.tool_running(item, current):
                    if (auto_claude or native_claude is not None) and not matched_claude:
                        attempt.seen_running = True
                        attempt.running_since = None
                        if now >= deadlines[identifier]:
                            failures[identifier] = "Claude did not start the requested session"
                            active.pop(identifier)
                        continue
                    if item["tool"] == "codex":
                        visible = " ".join(self.tmux.capture_visible(target).split()).lower()
                        codex_loaded = self.codex_foreground_loaded(
                            target,
                            item.get("sid", ""),
                            Path(item.get("codex_home") or self.codex_home),
                        )
                        # Recheck runtime evidence after capturing the screen:
                        # loading may finish while that subprocess is running.
                        # Loaded history can also quote an old startup dialog.
                        if (
                            not codex_loaded
                            and "update available!" in visible
                            and "skip until next version" in visible
                        ):
                            blocked[identifier] = (
                                "Codex startup is blocked at its update prompt"
                            )
                            active.pop(identifier)
                            continue
                        if (
                            not codex_loaded
                            and "this conversation is open in another app" in visible
                            and "close it there and press r to continue" in visible
                            and "r retry" in visible
                        ):
                            blocked[identifier] = (
                                "Codex conversation is open in another app; close the other "
                                f"instance, then press R in pane {target} to resume. "
                                "ai-restart --retry only verifies the waiting process; "
                                "it cannot release the other instance's conversation lock"
                            )
                            active.pop(identifier)
                            continue
                    attempt.seen_running = True
                    if attempt.running_since is None:
                        attempt.running_since = now
                    stable_for = now - attempt.running_since
                    ready = False
                    if item["tool"] == "dsh":
                        ready = stable_for >= self.verify_stability and self.dsh_ready(item)
                    elif item["tool"] == "agy":
                        ready = stable_for >= self.verify_stability and self.agy_ready(item)
                    elif item["tool"] == "codex":
                        if not codex_loaded:
                            attempt.ready_since = None
                        elif attempt.ready_since is None:
                            attempt.ready_since = time.monotonic()
                        ready = (
                            attempt.ready_since is not None
                            and time.monotonic() - attempt.ready_since >= self.verify_stability
                        )
                    elif attempt.existing_process:
                        ready = stable_for >= self.verify_stability
                    elif item["tool"] == "grok" and item.get("sid") and attempt.grok_offset is not None:
                        ready = stable_for >= self.verify_stability and (
                            self.grok_ready(item["sid"], attempt.grok_offset)
                            or stable_for >= self.grok_fallback_stability
                        )
                    elif item["tool"] == "grok":
                        ready = stable_for >= self.grok_fallback_stability
                    else:
                        ready = stable_for >= self.verify_stability
                    if ready:
                        verified.append(item)
                        active.pop(identifier)
                        continue
                elif current.lower() in SHELL_COMMANDS:
                    if attempt.seen_running:
                        failures[identifier] = self.tmux.capture_failure(target)
                        active.pop(identifier)
                        continue
                elif auto_launcher or (
                    attempt.sent
                    and item["tool"] == "mcode"
                    and current.lower() == "node"
                ):
                    # A managed recovery launcher (Claude, Antigravity, ...) or
                    # mcode's Node wrapper may briefly expose an outer runtime
                    # before the real tool is observable. Never verify plain node.
                    pass
                else:
                    failures[identifier] = f"pane switched to unexpected process {current}"
                    active.pop(identifier)
                    continue

                if now >= deadlines[identifier]:
                    if item["tool"] == "codex" and attempt.seen_running:
                        blocked[identifier] = (
                            "Codex has not opened the requested conversation for writing; "
                            "left running, recovery pending"
                        )
                        active.pop(identifier)
                        continue
                    elif item["tool"] == "agy" and attempt.seen_running:
                        failures[identifier] = "Antigravity did not confirm the requested conversation and settings"
                    elif item["tool"] == "dsh" and attempt.seen_running:
                        failures[identifier] = "dsh TUI did not select the requested session before timeout"
                    elif item["tool"] == "grok" and attempt.seen_running:
                        failures[identifier] = "Grok did not report session loaded before timeout"
                    elif current.lower() in SHELL_COMMANDS:
                        failures[identifier] = self.tmux.capture_failure(target)
                    else:
                        failures[identifier] = "Agent process did not become ready before timeout"
                    active.pop(identifier)
            if active:
                time.sleep(self.poll_interval)
        return verified, failures, blocked

    def bind(self, item: dict[str, Any]) -> bool:
        sid = item.get("sid", "")
        if not sid:
            return True
        tag = TOOL_TAGS.get(item["tool"])
        target = item["pane_id"] if item["tool"] == "agy" else item["target"]
        identity = self.tmux.pane_identity(target)
        if item["tool"] == "agy" and identity != (item["pane_id"], item["socket_path"], item["server_pid"]):
            return False
        if not tag or identity is None or not self.bind_command:
            return False
        if item["tool"] == "claude":
            if item.get("pane_id") and identity != (item["pane_id"], item.get("socket_path"), item.get("server_pid")):
                return False
            if self.native_claude_matches(item) is False:
                return False
        pane_id, socket_path, server_pid = identity
        environment = self.environment.copy()
        environment["TMUX"] = f"{socket_path},{server_pid},0"
        try:
            completed = subprocess.run(
                [
                    *self.bind_command,
                    "--tool",
                    tag,
                    "--sid",
                    sid,
                    "--pane",
                    pane_id,
                    "--cmd",
                    item["command"],
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                cwd=item["cwd"],
            )
        except OSError:
            return False
        return completed.returncode == 0

    @contextmanager
    def codex_palette(self, pane: str, theme: str):
        # Detached sessions have no client to answer OSC 10/11. Supply only
        # opt-in defaults during startup, then return to terminal inheritance.
        run = self.tmux.run
        options = ("window-style", "window-active-style")
        style = (run("show", "-gqv", "@aipane-codex-" + theme).stdout.strip()
                 if theme in ("light", "dark") else "")
        applied = []
        try:
            if (re.fullmatch(r"fg=#[0-9a-fA-F]{6},bg=#[0-9a-fA-F]{6}", style)
                    and run("display-message", "-p", "-t", pane,
                            "#{pane_fg} #{pane_bg}").stdout.strip() == "default default"
                    and not any(run("show", "-pqv", "-t", pane, opt).stdout.strip()
                                for opt in options)):
                for opt in options:
                    if run("set", "-p", "-t", pane, opt, style).returncode == 0:
                        applied.append(opt)
            yield
        finally:
            for opt in applied:
                if run("show", "-pqv", "-t", pane, opt).stdout.strip() == style:
                    run("set", "-pu", "-t", pane, opt)

    def read_codex_background(self, pane: str) -> str:
        lines = self.tmux.run("capture-pane", "-ep", "-t", pane).stdout.splitlines()
        for index in reversed(range(len(lines))):
            plain = re.sub(r"\x1b\[[0-9;]*m", "", lines[index]).strip()
            if not plain.startswith("›"):
                continue
            for line in (lines[index], lines[index-1] if index else ""):
                match = re.search(r"48;2;(\d+);(\d+);(\d+)", line)
                if match:
                    r, g, b = map(int, match.groups())
                    return "light" if 299*r + 587*g + 114*b >= 128000 else "dark"
            return "unprobed"
        return "unknown"

    def execute_candidates(self, pending_by_id, candidates, *, retry_pending=False):
        # Keep concurrent account discovery and model loading bounded.
        size = self.batch_size
        verified = deferred = blocked = 0
        errors = []
        for start in range(0, len(candidates), size):
            batch = candidates[start:start+size]
            with ExitStack() as styles:
                codex = [item for item in batch if item["tool"] == "codex"]
                if codex:
                    theme = self.tmux.run("display-message", "-p", "#{client_theme}").stdout.strip()
                    for item in codex:
                        if self.pane_guard_matches(item):
                            styles.enter_context(self.codex_palette(item["pane_id"], theme))
                v, d, b, messages = self._execute_batch(
                    pending_by_id, batch, retry_pending=retry_pending)
            for item in codex:
                if item["recovery_id"] not in pending_by_id:
                    self.background_results[item["target"]] = self.read_codex_background(item["pane_id"])
            verified += v
            deferred += d
            blocked += b
            errors.extend(messages)
        return verified, deferred, blocked, errors

    def _execute_batch(
        self,
        pending_by_id: dict[str, dict[str, Any]],
        candidates: list[dict[str, Any]],
        *, retry_pending: bool = False,
    ) -> tuple[int, int, int, list[str]]:
        verified_count = 0
        deferred = 0
        blocked_count = 0
        final_errors: dict[str, str] = {}

        for round_index in range(self.max_attempts):
            if not candidates:
                break
            attempts: list[Attempt] = []
            immediate_failures: dict[str, str] = {}
            for item in candidates:
                attempt, error = self.launch(
                    item,
                    interrupt_running=round_index > 0,
                    retry_pending=retry_pending,
                )
                if attempt is None:
                    immediate_failures[item["recovery_id"]] = error
                    continue
                if attempt.sent:
                    item["attempts"] = int(item.get("attempts", 0)) + 1
                    item["updated_at"] = time.time()
                    self.log(
                        f"attempt {round_index + 1} sent {item['target']} "
                        f"({item['tool']}/{item['kind']}): {item['command']}"
                    )
                attempts.append(attempt)
                if self.launch_delay and item is not candidates[-1]:
                    time.sleep(self.launch_delay)

            self.store.save(list(pending_by_id.values()))
            ready, failures, blocked = self.verify_round(attempts)
            failures.update(immediate_failures)
            retry: list[dict[str, Any]] = []

            for item in ready:
                target = item["target"]
                if self.bind(item):
                    pending_by_id.pop(item["recovery_id"], None)
                    verified_count += 1
                    self.log(
                        f"verified {target} ({item['tool']}/{item['kind']}): {item['command']}"
                    )
                else:
                    item["last_error"] = "session resumed but pane binding failed"
                    item["updated_at"] = time.time()
                    final_errors[target] = item["last_error"]
                    self.log(f"pending {target}: {item['last_error']}")

            for identifier, error in blocked.items():
                item = pending_by_id[identifier]
                target = item["target"]
                item["last_error"] = error
                item["updated_at"] = time.time()
                blocked_count += 1
                final_errors[target] = error
                self.log(f"blocked {target} ({item['tool']}): {error}")

            for item in candidates:
                target = item["target"]
                identifier = item["recovery_id"]
                if identifier in blocked:
                    continue
                error = failures.get(identifier)
                if not error:
                    continue
                item["last_error"] = error
                item["updated_at"] = time.time()
                self.log(f"attempt {round_index + 1} failed {target} ({item['tool']}): {error}")
                current_command = self.tmux.current_command(target)
                existing = any(
                    attempt.item["target"] == target and attempt.existing_process
                    for attempt in attempts
                )
                retry_agy = (existing and item["tool"] == "agy" and (retry_pending or item.get("attempts"))
                             and self.agy_session(item) is not None)
                retryable = (
                    (not existing or retry_agy)
                    and identifier not in immediate_failures and current_command is not None
                    and (current_command.lower() in SHELL_COMMANDS
                         or self.tool_running(item, current_command))
                )
                if round_index + 1 < self.max_attempts and retryable:
                    retry.append(item)
                else:
                    final_errors[target] = error
                    if not retryable:
                        deferred += 1

            self.store.save(list(pending_by_id.values()))
            candidates = retry
            if candidates and self.retry_delay:
                delay = self.retry_delay * (round_index + 1)
                self.log(f"retrying {len(candidates)} pane(s) after {delay:g}s")
                time.sleep(delay)

        return (
            verified_count,
            deferred,
            blocked_count,
            [f"{target}: {error}" for target, error in sorted(final_errors.items())],
        )

    def finish_report(self, report: ExecutionReport) -> ExecutionReport:
        report.codex_background = dict(self.background_results)
        if report.codex_background:
            self.log("Codex background: " + json.dumps(report.codex_background))
        self.log(report.render() + f" retained_pending={report.retained_pending}")
        self.tmux.notify(report.render())
        return report

    def execute(self, current: list[dict[str, Any]], dump: str, *,
                retry_pending: bool = False) -> ExecutionReport:
        current = self.identify_items(current)
        ensure_unique_sessions(current)
        now = time.time()
        pending = self.store.merge(current, dump=dump, now=now)
        pending_by_id = {item["recovery_id"]: item for item in pending}
        ensure_unique_sessions(pending)
        self.store.save(list(pending_by_id.values()))
        skipped = sum(item["restorable"] is not True for item in current)
        invalid = [item for item in current if item["kind"] == "invalid"]
        invalid_errors = [
            f"{item['target']} ({item['tool']}): saved session identity is unavailable "
            "or its durable session is invalid; not restored"
            for item in invalid
        ]
        for error in invalid_errors:
            self.log(error)
        verified, deferred, blocked, errors = self.execute_candidates(
            pending_by_id,
            list(pending_by_id.values()),
            retry_pending=retry_pending,
        )

        remaining = list(pending_by_id.values())
        self.store.save(remaining)
        report = ExecutionReport(
            verified=verified,
            pending=len(remaining),
            skipped=skipped,
            deferred=deferred,
            blocked=blocked,
            invalid=len(invalid),
            errors=[*errors, *invalid_errors],
        )
        return self.finish_report(report)

    def execute_pending(self) -> ExecutionReport:
        """Retry saved intent without a new snapshot or replacing any pane."""
        pending = self.pending_items()
        ensure_unique_sessions(pending)
        self.store.save(pending)
        self.tmux.disable_synchronized_windows([
            item for item in pending if self.pane_guard_matches(item)
        ])
        return self.execute([], "pending recovery", retry_pending=True)

    def assert_exact_guards(
        self,
        items: list[dict[str, Any]],
        prior_pending: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.validate_session_ownership(items)
        for item in items:
            if not self.tmux.guard_matches(item["target"], item["guard"]):
                raise RestoreExecutionError(
                    f"pane guard changed for {item['target']} after confirmation"
                )
            if item["tool"] == "dsh" and not self.dsh_ready(item):
                raise RestoreExecutionError(
                    f"dsh selected session changed for {item['target']}; refresh the restart plan"
                )
            if item["tool"] == "claude" and self.native_claude_matches(item) is False:
                raise RestoreExecutionError(f"Claude selected session changed in {item['target']}; refresh the restart plan")
            if item["tool"] == "agy" and not self.agy_guard_matches(item, prior_pending):
                raise RestoreExecutionError(f"Antigravity selected session changed in {item['target']}; refresh the restart plan")

    def validate_session_ownership(self, items: list[dict[str, Any]]) -> None:
        ensure_unique_sessions(items)
        from agy_sessions import session_writers as agy_writers
        for item in items:
            if item["tool"] != "agy" or not item.get("sid"):
                continue
            identity = session_identity(item, self.environment)
            foreground_pids = {pid for pid, _ in self.tmux.foreground_processes(item["target"])}
            foreign = agy_writers(identity.sid, identity.store, self.environment) - foreground_pids
            if foreign:
                raise RestoreExecutionError(f"session conflict: Antigravity conversation {identity.sid} is already open in another foreground process")
        codex = [item for item in items if item["tool"] == "codex" and item.get("sid")]
        owners: dict[str, dict[int, list[dict]]] = {}
        for item in codex:
            identity = session_identity(item, self.environment)
            if identity.store not in owners:
                owners[identity.store] = session_writers(Path(identity.store))
            writers = owners[identity.store]
            foreground_pids = {pid for pid, _ in self.tmux.foreground_processes(item["target"])}
            observed = {
                record["sid"]
                for pid in foreground_pids
                for record in writers.get(pid, [])
            }
            if observed and identity.sid not in observed:
                raise RestoreExecutionError(f"Codex selected session changed in {item['target']}; refresh the restart plan")
            foreign = [owner for owner, records in writers.items() if owner not in foreground_pids
                       and any(record["sid"] == identity.sid for record in records)]
            if foreign:
                raise RestoreExecutionError(
                    f"session conflict: Codex conversation {identity.sid} for {item['target']} "
                    f"is already open for writing in process(es) {', '.join(map(str, foreign))}; "
                    "resolve the duplicate instance before restarting"
                )

    def execute_restart(
        self,
        exact_items: list[dict[str, Any]],
        dump: str,
    ) -> ExecutionReport:
        # The executor lock is already held by main. Validate the complete set
        # before persisting intent or touching any tmux process.
        prior_pending = {
            pane_key(item): item
            for item in self.store.load(time.time())
            if item["tool"] == "agy"
        }
        self.assert_exact_guards(exact_items, prior_pending=prior_pending)
        exact_items = self.identify_items(exact_items)
        now = time.time()
        pending = self.store.merge(
            exact_items,
            dump=dump,
            now=now,
            preserve_identity=False,
        )
        pending_by_id = {item["recovery_id"]: item for item in pending}
        exact_keys = {pane_key(item) for item in exact_items}
        exact_sessions = {
            session_identity(item, self.environment)
            for item in exact_items
            if item.get("restorable") is True and item["tool"] in UNIQUE_SESSION_TOOLS and item.get("sid")
        }
        superseded_resolutions: dict[str, tuple[str, str]] = {}
        for item in list(pending_by_id.values()):
            if (
                pane_key(item) in exact_keys
                or item["tool"] not in UNIQUE_SESSION_TOOLS
                or not item.get("sid")
                or session_identity(item, self.environment) not in exact_sessions
            ):
                continue
            expected_identity = (item.get("pane_id"), item.get("socket_path"), item.get("server_pid"))
            is_live = bool(
                all(expected_identity)
                and self.tmux.pane_identity(item["pane_id"]) == expected_identity
            )
            if not is_live:
                pending_by_id.pop(item["recovery_id"], None)
                superseded_resolutions[item["recovery_id"]] = (
                    "superseded",
                    "replaced by a newly confirmed restart of the same session in a newer pane",
                )
        selected = {item["target"]: item for item in pending_by_id.values() if pane_key(item) in exact_keys}
        exact_ids = {item["recovery_id"] for item in selected.values()}
        for planned in exact_items:
            item = selected[planned["target"]]
            guard = planned["guard"]
            item["pane_id"] = guard["pane_id"]
            item["socket_path"] = guard["socket_path"]
            item["server_pid"] = guard["server_pid"]

        # Durable intent must exist before the first destructive tmux operation.
        self.store.save(
            list(pending_by_id.values()),
            resolutions=superseded_resolutions or None,
        )
        disabled_windows = self.tmux.disable_synchronized_windows(exact_items)
        self.assert_exact_guards(exact_items, prior_pending=prior_pending)

        shell = self.tmux.default_shell()
        ready: list[dict[str, Any]] = []
        prelaunch_errors: list[str] = []
        for planned in exact_items:
            target = planned["target"]
            item = selected[target]
            pane = planned["guard"]["pane_id"] if planned.get("binding") == "native" else target
            if not self.tmux.guard_matches(target, planned["guard"]):
                error = "pane guard changed immediately before respawn"
            elif planned["tool"] == "claude" and self.native_claude_matches(planned) is False:
                error = "Claude selected session changed immediately before respawn; refresh the restart plan"
            elif planned["tool"] == "dsh" and not self.dsh_ready(planned):
                error = "dsh selected session changed immediately before respawn; refresh the restart plan"
            elif planned["tool"] == "agy" and not self.agy_guard_matches(planned, prior_pending):
                error = "Antigravity selected session changed immediately before respawn; refresh the restart plan"
            else:
                error = self.tmux.respawn(pane, item["cwd"], shell)
                if error:
                    error = f"failed to respawn pane: {error}"
                elif not self.wait_for_shell(pane):
                    error = "respawned shell did not become ready"
                else:
                    error = self.tmux.clear_activity(pane)
                    if error:
                        error = f"failed to clear replaced Agent Activity: {error}"
            if error:
                item["last_error"] = error
                item["updated_at"] = time.time()
                prelaunch_errors.append(f"{target}: {error}")
                self.log(f"pending {target}: {error}")
                self.store.save(list(pending_by_id.values()))
                continue
            identity = self.tmux.pane_identity(pane)
            if identity is None:
                error = "pane disappeared after respawn"
                item["last_error"] = error
                item["updated_at"] = time.time()
                prelaunch_errors.append(f"{target}: {error}")
                self.store.save(list(pending_by_id.values()))
                continue
            item["pane_id"], item["socket_path"], item["server_pid"] = identity
            ready.append(item)

        self.store.save(list(pending_by_id.values()))
        verified, deferred, blocked, launch_errors = self.execute_candidates(
            pending_by_id,
            ready,
        )
        remaining = list(pending_by_id.values())
        self.store.save(remaining)
        report = ExecutionReport(
            verified=verified,
            pending=sum(identifier in pending_by_id for identifier in exact_ids),
            retained_pending=sum(identifier not in exact_ids for identifier in pending_by_id),
            skipped=0,
            deferred=deferred,
            blocked=blocked,
            disabled_windows=disabled_windows,
            errors=[*prelaunch_errors, *launch_errors],
        )
        return self.finish_report(report)


def print_plan(items: list[dict[str, Any]], dump: str) -> None:
    print(f"ai-restore dry-run  (dump: {dump})")
    for item in items:
        if item["restorable"] is True:
            label = item["kind"]
        elif item["kind"] == "fresh":
            label = "skip"
        else:
            label = item["kind"]
        if item.get("pending"):
            label = f"pending/{label}"
        print(
            f"  {item['target']:<22} {item['tool']:<6} {label:<14} {item['command']}"
        )
    print(f"\nsummary: ai_panes={len(items)} (dry-run, nothing sent)")


def main() -> int:
    parser = argparse.ArgumentParser(prog="aipane-restore-executor")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--plan", type=Path)
    source.add_argument("--sealed-plan", type=Path)
    source.add_argument("--retry-pending", action="store_true")
    source.add_argument("--discard-pending", metavar="ID")
    parser.add_argument("--dump")
    parser.add_argument("--report-json", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan-json", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args()

    if arguments.sealed_plan and (arguments.dump or arguments.plan_json or arguments.dry_run):
        parser.error("--sealed-plan cannot be combined with --dump or preview modes")
    if arguments.plan and not arguments.dump:
        parser.error("--dump is required with --plan")
    if arguments.retry_pending and arguments.dump:
        parser.error("--retry-pending cannot be combined with --dump")

    environment = os.environ.copy()
    executor = RestoreExecutor(environment)
    if arguments.sealed_plan:
        sealed = load_sealed_plan(arguments.sealed_plan)
        current = normalize_plan(
            sealed["items"],
            source="sealed recovery plan",
            require_guard=True,
        )
        dump = sealed["dump"]
    elif arguments.retry_pending or arguments.discard_pending:
        current = []
        dump = "pending recovery"
    else:
        current = read_plan(arguments.plan)
        dump = arguments.dump

    if arguments.plan_json:
        executor.scope_pending()
        if arguments.discard_pending:
            found = executor.store.find(arguments.discard_pending, include_foreign=True)
            if found is None:
                raise RestoreExecutionError(f"no pending recovery with ID {arguments.discard_pending}")
            item, is_foreign = found
            if not is_foreign:
                item = executor._refresh_local_target(dict(item))
            print(json.dumps(
                {**item, "pending": True, **({"foreign": True} if is_foreign else {})},
                ensure_ascii=False,
                separators=(",", ":"),
            ))
            return 0
        # Machine planning has an explicit source. Pending intent must never
        # replace or extend a freshly captured restart plan by coordinate.
        display_items = ([{**item, "pending": True} for item in executor.pending_items()]
                         if arguments.retry_pending else current)
        for item in display_items:
            print(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        return 0
    if arguments.dry_run:
        executor.scope_pending()
        display_items = (executor.pending_items() if not current else
                         executor.store.display_plan(executor.identify_items(current), now=time.time()))
        print_plan(display_items, dump)
        return 0

    executor.state_dir.mkdir(parents=True, exist_ok=True)
    executor.lock_path.parent.mkdir(parents=True, exist_ok=True)
    with executor.lock_path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                "aipane-restore-executor: a recovery or snapshot is already running",
                file=sys.stderr,
            )
            return 3
        executor.scope_pending()
        if arguments.discard_pending:
            discarded = executor.store.discard(arguments.discard_pending)
            executor.log(f"discarded {discarded['recovery_id']} ({discarded['target']}) by explicit request")
            print(f"ai-restore: discarded recovery {discarded['recovery_id']} ({discarded['target']}); no pane changed")
            return 0
        if arguments.sealed_plan:
            report = executor.execute_restart(current, dump)
        elif arguments.retry_pending:
            report = executor.execute_pending()
        else:
            report = executor.execute(current, dump)
    if arguments.report_json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, separators=(",", ":")))
    else:
        print(report.render())
        for error in report.errors:
            print(f"ai-restore: {error}", file=sys.stderr)
    return 0 if report.pending == 0 and report.invalid == 0 else 1

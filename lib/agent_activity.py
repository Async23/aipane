"""Resolve pane-local Agent Activity from reports and AI Tool evidence.

The tmux marker is a fast projection.  This module owns the safety decision:
callers receive ``busy``, ``idle``, or ``unknown`` and only explicit repair
callers may materialize a newer projection.
"""

from __future__ import annotations

import ctypes
import inspect
import json
import os
import re
import shlex
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Callable, Iterable, Mapping, Protocol

import fcntl

from agent_activity_contract import (
    ACTIVITY_FIELD_SEPARATOR,
    ACTIVITY_MARKER_OPTION,
    ACTIVITY_OPTIONS,
    ACTIVITY_RECORD_OPTION,
    ACTIVITY_REPORTER_OPTION,
    ACTIVITY_UPDATED_AT_OPTION,
    ACTIVITY_WAITING_OPTION,
    PANE_AGENT_OPTION,
    ActivityError,
)
import claude_bg
from dsh_activity import read_runtime as read_dsh_activity_runtime
from mcode_hook import mcode_data_dir, parse_mcode_pane_title


__all__ = (
    "ActivityError",
    "ActivityInspection",
    "ActivityReadError",
    "ActivityReconcileResult",
    "ActivityReportResult",
    "ActivitySession",
    "ActivityWriteError",
    "AgentActivity",
    "InMemoryActivityAdapter",
    "ProcessEntry",
    "ProcessSnapshot",
    "TmuxActivityAdapter",
    "capture_process_snapshot",
    "codex_goal_state",
    "codex_thread_identity",
    "is_mcode_command",
)


TERMINAL_CODEX_STATUSES = frozenset({"completed", "failed", "interrupted"})
TERMINAL_KIMI_REASONS = frozenset(
    {"completed", "cancelled", "failed", "blocked"}
)


class ActivityReadError(ActivityError):
    """The pane projection could not be read safely."""


class ActivityWriteError(ActivityError):
    """The pane projection could not be changed safely."""


@contextmanager
def pane_activity_lock(
    socket_name: str | None,
    pane_id: str,
    environment: Mapping[str, str] | None = None,
):
    """Serialize all aipane writers for one tmux pane.

    ``flock`` is released by the kernel if a hook process exits unexpectedly,
    unlike a tmux ``wait-for -L`` lock that can be stranded by a crash.
    """

    if environment is None:
        environment = os.environ
    runtime_root = Path(
        environment.get("XDG_RUNTIME_DIR")
        or environment.get("TMPDIR")
        or tempfile.gettempdir()
    )
    try:
        lock_dir = runtime_root / f"aipane-activity-locks-{os.getuid()}"
        lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmux_identity = socket_name
        if not tmux_identity:
            # TMUX is "socket_path,server_pid,client_id". Writers inherited
            # from different clients must still contend on the same pane lock.
            tmux_identity = environment.get("TMUX", "").split(",", 1)[0]
        identity = f"{tmux_identity}\0{pane_id}"
        lock_path = lock_dir / f"{sha256(identity.encode()).hexdigest()}.lock"
        with lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as error:
        raise ActivityWriteError(
            f"could not lock Agent Activity for pane {pane_id}: {error}"
        ) from error


@dataclass(frozen=True)
class PaneActivity:
    pane_id: str
    current_command: str
    target: str = ""
    pane_tty: str = ""
    socket_path: str = ""
    server_pid: str = ""
    pane_pid: str = ""
    marker: str = ""
    reporter: str = ""
    marker_updated_at: str = ""
    record: str = ""
    waiting_marker: str = ""
    pane_title: str = ""


@dataclass(frozen=True)
class ActivityView:
    state: str
    reported: bool
    reason: str
    revision: str = ""
    evidence_turn_id: str = ""
    repair_record: str = ""
    waiting: bool = False

    @property
    def repairable(self) -> bool:
        return bool(self.repair_record)


@dataclass(frozen=True)
class ActivityReport:
    state: str
    record: str
    accepted: bool
    wake: bool
    waiting: bool | None = None


@dataclass(frozen=True)
class CodexThreadIdentity:
    root_session_id: str
    scope: str


@dataclass(frozen=True)
class ActivitySession:
    """A session binding validated against the current pane projection."""

    session_id: str
    tool_key: str
    dsh_home: str = ""
    session_root: str = ""
    cwd: str = ""
    agy_metadata: Mapping[str, str] | None = None


@dataclass(frozen=True)
class ActivityGuard:
    """Opaque exact pane state used to seal a destructive recovery plan."""

    pane_id: str
    socket_path: str
    server_pid: str
    pane_pid: str
    current_command: str
    marker: str
    reporter: str
    updated_at: str
    record: str

    def as_dict(self) -> dict[str, str]:
        return {
            "pane_id": self.pane_id,
            "socket_path": self.socket_path,
            "server_pid": self.server_pid,
            "pane_pid": self.pane_pid,
            "current_command": self.current_command,
            "activity_marker": self.marker,
            "activity_reporter": self.reporter,
            "activity_updated_at": self.updated_at,
            "activity_record": self.record,
        }


@dataclass(frozen=True)
class ActivityInspection:
    """Stable, read-only result returned to Agent Activity consumers."""

    state: str
    reported: bool
    reason: str
    available: bool = True
    repairable: bool = False
    evidence: str = ""
    pane_id: str = ""
    current_command: str = ""
    session: ActivitySession | None = None
    guard: ActivityGuard | None = None
    waiting: bool = False


@dataclass(frozen=True)
class ActivityReportResult:
    state: str
    accepted: bool
    changed: bool


@dataclass(frozen=True)
class ActivityReconcileResult:
    owner: str | None
    busy: bool
    changed: bool
    available: bool = True
    errors: tuple[str, ...] = ()
    panes: tuple[ListedPaneActivity, ...] = ()
    process_snapshot: ProcessSnapshot | None = None
    client_animation_ready: bool | None = None
    clients_need_os_theme: bool | None = None


_CLIENT_META_PREFIX = "\x1eCLIENT_META\x1f"
_CLIENT_ANIMATION_FILTER = (
    "#{&&:#{!=:#{status},off},"
    "#{&&:#{m:*focused*,#{client_flags}},"
    "#{!:#{||:#{client_control_mode},#{m:*suspended*,#{client_flags}}}}}}"
)
IDLE_RESOLVE_RECHECK_INTERVAL = 15.0


@dataclass(frozen=True)
class ListedPaneActivity:
    attached: bool
    pane: PaneActivity
    agent_marker: str | None = None


class ActivityProjectionAdapter(Protocol):
    """Primitive projection I/O; AgentActivity owns all protocol rules."""

    socket_name: str | None
    lock_identity: str | None
    environment: Mapping[str, str]

    def read(self, target: str) -> PaneActivity: ...

    def list_panes(self) -> tuple[str | None, list[ListedPaneActivity]]: ...

    def set_option(self, target: str, option: str, value: str) -> None: ...

    def unset_option(self, target: str, option: str) -> None: ...

    def wake(self) -> None: ...


class TmuxActivityAdapter:
    """Read and write the Agent Activity projection in tmux."""

    def __init__(
        self,
        *,
        socket_name: str | None = None,
        environment: Mapping[str, str] | None = None,
        command: Iterable[str] | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        wake: Callable[[str | None], None] | None = None,
    ) -> None:
        self.socket_name = socket_name
        self.environment = dict(
            os.environ if environment is None else environment
        )
        configured = list(command) if command is not None else shlex.split(
            self.environment.get("AIPANE_TMUX", "tmux")
        )
        if not configured:
            raise ActivityReadError("AIPANE_TMUX resolved to an empty command")
        self.command = configured
        inherited_socket = self.environment.get("TMUX", "").split(",", 1)[0]
        self.lock_identity = (
            socket_name or inherited_socket or shlex.join(configured)
        )
        self.runner = runner
        self.wake_callback = wake
        self.last_client_animation_ready: bool | None = None
        self.last_clients_need_os_theme: bool | None = None

    @staticmethod
    def pane_format() -> str:
        return ACTIVITY_FIELD_SEPARATOR.join(
            (
                "#{pane_id}",
                "#{pane_current_command}",
                "#{session_name}:#{window_id}.#{pane_id}",
                "#{pane_tty}",
                "#{socket_path}",
                "#{pid}",
                "#{pane_pid}",
                f"#{{{ACTIVITY_MARKER_OPTION}}}",
                f"#{{{ACTIVITY_REPORTER_OPTION}}}",
                f"#{{{ACTIVITY_UPDATED_AT_OPTION}}}",
                f"#{{{ACTIVITY_RECORD_OPTION}}}",
            )
        )

    def _run(
        self,
        *arguments: str,
        write: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        try:
            if self.runner is not None:
                completed = self.runner(self.socket_name, *arguments)
            else:
                command = list(self.command)
                if self.socket_name:
                    command.extend(("-L", self.socket_name))
                completed = subprocess.run(
                    [*command, *arguments],
                    check=False,
                    capture_output=True,
                    text=True,
                    env=self.environment,
                )
        except (OSError, subprocess.SubprocessError) as error:
            error_type = ActivityWriteError if write else ActivityReadError
            raise error_type(str(error)) from error
        if completed.returncode != 0:
            message = completed.stderr.strip() or "tmux rejected the operation"
            error_type = ActivityWriteError if write else ActivityReadError
            raise error_type(message)
        return completed

    @staticmethod
    def _pane(fields: list[str]) -> PaneActivity:
        if len(fields) != 11:
            raise ActivityReadError("tmux returned an invalid activity projection")
        return PaneActivity(
            pane_id=fields[0],
            current_command=fields[1],
            target=fields[2],
            pane_tty=fields[3],
            socket_path=fields[4],
            server_pid=fields[5],
            pane_pid=fields[6],
            marker=fields[7],
            reporter=fields[8],
            marker_updated_at=fields[9],
            record=fields[10],
        )

    def read(self, target: str) -> PaneActivity:
        completed = self._run(
            "display-message",
            "-p",
            "-t",
            target,
            self.pane_format() + ACTIVITY_FIELD_SEPARATOR + f"#{{{ACTIVITY_WAITING_OPTION}}}",
        )
        fields = completed.stdout.rstrip("\n").split(ACTIVITY_FIELD_SEPARATOR)
        pane = self._pane(fields[:11])
        if len(fields) == 12:
            pane = replace(pane, waiting_marker=fields[11])
        elif len(fields) != 11:
            raise ActivityReadError("tmux returned an invalid activity projection")
        if not pane.pane_id or not pane.current_command:
            raise ActivityReadError(f"pane {target} has no live identity")
        return pane

    def list_panes(self) -> tuple[str | None, list[ListedPaneActivity]]:
        pane_format = ACTIVITY_FIELD_SEPARATOR.join(
            (
                "#{TMUX_WINDOW_WRAP_ANIMATOR_OWNER}",
                "#{session_attached}",
                self.pane_format(),
                f"#{{{PANE_AGENT_OPTION}}}",
                f"#{{{ACTIVITY_WAITING_OPTION}}}",
            )
        )
        client_format = (
            _CLIENT_META_PREFIX
            + _CLIENT_ANIMATION_FILTER
            + ACTIVITY_FIELD_SEPARATOR
            + "#{?client_theme,1,0}"
        )
        completed = self._run(
            "list-panes", "-a", "-F", pane_format,
            ";",
            "list-clients", "-F", client_format,
        )
        owner = None
        panes: list[ListedPaneActivity] = []
        client_rows: list[tuple[bool, bool]] = []
        invalid_projection = False
        raw_stdout = completed.stdout
        lines = raw_stdout.removesuffix("\n").split("\n") if raw_stdout else []
        for line in lines:
            if line.startswith(_CLIENT_META_PREFIX):
                meta = line[len(_CLIENT_META_PREFIX):].split(
                    ACTIVITY_FIELD_SEPARATOR, 1
                )
                if len(meta) == 2:
                    client_rows.append((meta[0] == "1", meta[1] == "1"))
                continue
            fields = line.split(ACTIVITY_FIELD_SEPARATOR)
            if len(fields) not in {13, 14, 15}:
                invalid_projection = True
                continue
            if owner is None:
                owner = fields[0]
            try:
                pane = self._pane(fields[2:13])
                if len(fields) == 15:
                    pane = replace(pane, waiting_marker=fields[14])
            except ActivityReadError:
                invalid_projection = True
                continue
            if not pane.pane_id or not pane.current_command:
                invalid_projection = True
                continue
            panes.append(
                ListedPaneActivity(
                    attached=fields[1] != "0",
                    pane=pane,
                    agent_marker=fields[13] if len(fields) >= 14 else None,
                )
            )
        if invalid_projection:
            raise ActivityReadError(
                "tmux returned an invalid activity projection list"
            )
        if client_rows:
            self.last_client_animation_ready = any(
                animatable for animatable, _has_theme in client_rows
            )
            self.last_clients_need_os_theme = any(
                not has_theme for _animatable, has_theme in client_rows
            )
        elif panes and not any(item.attached for item in panes):
            self.last_client_animation_ready = False
            self.last_clients_need_os_theme = False
        else:
            self.last_client_animation_ready = None
            self.last_clients_need_os_theme = None
        return owner, panes

    def read_pane_title(self, target: str) -> str:
        try:
            completed = self._run(
                "display-message",
                "-p",
                "-t",
                target,
                "#{pane_title}",
            )
        except ActivityReadError:
            return ""
        return completed.stdout.rstrip("\n")

    def capture_pane(self, target: str) -> str:
        try:
            completed = self._run(
                "capture-pane",
                "-p",
                "-t",
                target,
            )
        except ActivityReadError:
            return ""
        return completed.stdout

    def set_option(self, target: str, option: str, value: str) -> None:
        self._run(
            "set-option",
            "-p",
            "-t",
            target,
            option,
            value,
            write=True,
        )

    def unset_option(self, target: str, option: str) -> None:
        self._run(
            "set-option",
            "-p",
            "-u",
            "-t",
            target,
            option,
            write=True,
        )

    def wake(self) -> None:
        if self.wake_callback is not None:
            try:
                self.wake_callback(self.socket_name)
            except (OSError, subprocess.SubprocessError) as error:
                raise ActivityWriteError(str(error)) from error
            return
        self._run(
            "set-environment",
            "-g",
            "TMUX_WINDOW_WRAP_GENERATION",
            uuid.uuid4().hex,
            write=True,
        )
        clients = self._run("list-clients", "-F", "#{client_name}")
        for client in clients.stdout.splitlines():
            if client:
                self._run(
                    "refresh-client",
                    "-S",
                    "-t",
                    client,
                    write=True,
                )


class InMemoryActivityAdapter:
    """Deterministic projection adapter for interface-level tests."""

    _OPTION_FIELDS = {
        ACTIVITY_WAITING_OPTION: "waiting_marker",
        ACTIVITY_MARKER_OPTION: "marker",
        ACTIVITY_REPORTER_OPTION: "reporter",
        ACTIVITY_UPDATED_AT_OPTION: "marker_updated_at",
        ACTIVITY_RECORD_OPTION: "record",
    }

    def __init__(
        self,
        panes: Iterable[PaneActivity] = (),
        *,
        socket_name: str | None = "memory",
        environment: Mapping[str, str] | None = None,
        owner: str | None = "owner",
        attached: bool = True,
    ) -> None:
        self.socket_name = socket_name
        self.lock_identity = socket_name
        self.environment = dict(environment or {})
        self.owner = owner
        self.default_attached = attached
        self.panes = {pane.pane_id: pane for pane in panes}
        self.attached = {
            pane.pane_id: attached for pane in panes
        }
        self.captured_panes: dict[str, str] = {}
        self.writes: list[tuple[str, str, str | None]] = []
        self.wake_count = 0

    def add(self, pane: PaneActivity, *, attached: bool | None = None) -> None:
        self.panes[pane.pane_id] = pane
        self.attached[pane.pane_id] = (
            self.default_attached if attached is None else attached
        )

    def _pane_id(self, target: str) -> str:
        if target in self.panes:
            return target
        for pane_id, pane in self.panes.items():
            if pane.target == target:
                return pane_id
        raise ActivityReadError(f"pane {target} is unavailable")

    def read(self, target: str) -> PaneActivity:
        return self.panes[self._pane_id(target)]

    def list_panes(self) -> tuple[str | None, list[ListedPaneActivity]]:
        return self.owner, [
            ListedPaneActivity(self.attached.get(pane_id, False), pane)
            for pane_id, pane in self.panes.items()
        ]

    def read_pane_title(self, target: str) -> str:
        try:
            return self.panes[self._pane_id(target)].pane_title
        except ActivityReadError:
            return ""

    def capture_pane(self, target: str) -> str:
        if target in self.captured_panes:
            return self.captured_panes[target]
        try:
            pane_id = self._pane_id(target)
        except ActivityReadError:
            return ""
        return self.captured_panes.get(pane_id, "")

    def set_option(self, target: str, option: str, value: str) -> None:
        pane_id = self._pane_id(target)
        field = self._OPTION_FIELDS.get(option)
        if field is None:
            raise ActivityWriteError(f"unsupported activity option: {option}")
        self.panes[pane_id] = replace(self.panes[pane_id], **{field: value})
        self.writes.append((pane_id, option, value))

    def unset_option(self, target: str, option: str) -> None:
        pane_id = self._pane_id(target)
        field = self._OPTION_FIELDS.get(option)
        if field is None:
            raise ActivityWriteError(f"unsupported activity option: {option}")
        self.panes[pane_id] = replace(self.panes[pane_id], **{field: ""})
        self.writes.append((pane_id, option, None))

    def wake(self) -> None:
        self.wake_count += 1


_PS_SNAPSHOT_LINE = re.compile(
    r"^\s*(\d+)\s+(\d+)\s+"
    r"([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+"
    r"(\S+)\s+(\S+)(?:\s+(.*))?$"
)


def _parse_tdev_pair(value: str) -> tuple[int, int] | None:
    if "/" in value:
        major_raw, _, minor_raw = value.partition("/")
        try:
            return (int(major_raw), int(minor_raw))
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class ProcessEntry:
    pid: int
    ppid: int
    lstart: str
    tdev: str
    tdev_pair: tuple[int, int] | None
    stat: str
    command: str


class ProcessSnapshot:
    """Single-cycle process table captured with numeric tdev to avoid devname() lookups."""

    def __init__(
        self,
        entries: Mapping[int, ProcessEntry],
        *,
        stat_fn: Callable[[str], os.stat_result] = os.stat,
        command_resolver: Callable[[int], str | None] | None = None,
    ) -> None:
        self.entries: dict[int, ProcessEntry] = dict(entries)
        self._stat_fn = stat_fn
        self._command_resolver = command_resolver
        self._resolved_commands: dict[int, str] = {}
        self._tty_devices: dict[str, tuple[int, int] | None] = {}
        self._presence_table: dict[int, tuple[int, str]] | None = None

    def _full_command(self, pid: int, fallback: str) -> str:
        if self._command_resolver is None:
            return fallback
        if pid in self._resolved_commands:
            return self._resolved_commands[pid]
        resolved = self._command_resolver(pid)
        command = resolved if resolved else fallback
        self._resolved_commands[pid] = command
        return command

    def tty_device(self, pane_tty: str) -> tuple[int, int] | None:
        if not pane_tty:
            return None
        if pane_tty in self._tty_devices:
            return self._tty_devices[pane_tty]
        dev_path = pane_tty if pane_tty.startswith("/") else f"/dev/{pane_tty}"
        try:
            info = self._stat_fn(dev_path)
            device = (
                (os.major(info.st_rdev), os.minor(info.st_rdev))
                if stat.S_ISCHR(info.st_mode)
                else None
            )
        except OSError:
            device = None
        self._tty_devices[pane_tty] = device
        return device

    def is_running(self, pid: int) -> bool:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        entry = self.entries.get(pid)
        return entry is not None and not entry.stat.startswith("Z")

    def matches_process(
        self,
        process: Mapping[str, object],
        pane: PaneActivity,
    ) -> bool:
        pid = process.get("pid")
        started_at = process.get("started_at")
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or pid <= 0
            or not isinstance(started_at, str)
            or not started_at
        ):
            return False
        entry = self.entries.get(pid)
        if entry is None or entry.lstart != started_at:
            return False
        pane_tty = pane.pane_tty.removeprefix("/dev/")
        if not pane_tty:
            return True
        pane_dev = self.tty_device(pane.pane_tty)
        if pane_dev is not None and entry.tdev_pair is not None:
            return entry.tdev_pair == pane_dev
        return entry.tdev.removeprefix("/dev/") == pane_tty

    def agy_process_info(self, pid: int, pane_tty: str = "") -> dict[str, object] | None:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None
        entry = self.entries.get(pid)
        if entry is None or not entry.command:
            return None
        try:
            args = shlex.split(entry.command)
            started_at = datetime.strptime(
                entry.lstart,
                "%a %b %d %H:%M:%S %Y",
            ).timestamp()
        except ValueError:
            return None
        pane_name = pane_tty.removeprefix("/dev/")
        if (
            pane_name
            and entry.tdev_pair is not None
            and entry.tdev_pair == self.tty_device(pane_tty)
        ):
            tty = pane_name
        else:
            tty = entry.tdev.removeprefix("/dev/")
        return {
            "pid": entry.pid,
            "ppid": entry.ppid,
            "started_at": started_at,
            "tty": tty,
            "foreground": "+" in entry.stat,
            "executable": Path(args[0]).name if args else "",
        }

    def tty_for_pid(self, pid: int, pane_tty: str = "") -> str:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return ""
        entry = self.entries.get(pid)
        if entry is None or entry.tdev in {"", "?", "??", "-"}:
            return ""
        pane_name = pane_tty.removeprefix("/dev/")
        if (
            pane_name
            and entry.tdev_pair is not None
            and entry.tdev_pair == self.tty_device(pane_tty)
        ):
            return pane_name
        return entry.tdev.removeprefix("/dev/")

    def process_started_at(self, pane: PaneActivity) -> int | None:
        tty = pane.pane_tty.removeprefix("/dev/")
        if not tty or not pane.current_command:
            return None
        pane_dev = self.tty_device(pane.pane_tty)
        exact: list[int] = []
        compatible: list[int] = []
        for entry in self.entries.values():
            if not entry.command:
                continue
            if pane_dev is not None and entry.tdev_pair is not None:
                if entry.tdev_pair != pane_dev:
                    continue
            elif entry.tdev.removeprefix("/dev/") != tty:
                continue
            raw_command = self._full_command(entry.pid, entry.command)
            try:
                args = shlex.split(raw_command)
            except ValueError:
                args = raw_command.split()
            if not args:
                continue
            command = Path(args[0]).name
            try:
                started_at = int(
                    datetime.strptime(
                        entry.lstart,
                        "%a %b %d %H:%M:%S %Y",
                    ).timestamp()
                    * 1000
                )
            except ValueError:
                continue
            if command == pane.current_command:
                exact.append(started_at)
            elif _agent_commands_compatible(command, pane.current_command):
                compatible.append(started_at)
        candidates = exact or compatible
        return min(candidates) if candidates else None

    def presence_table(
        self,
        *,
        root_pids: Iterable[int] | None = None,
    ) -> dict[int, tuple[int, str]]:
        if self._command_resolver is None:
            if self._presence_table is None:
                self._presence_table = {
                    pid: (entry.ppid, entry.command)
                    for pid, entry in self.entries.items()
                    if entry.command and not entry.stat.startswith("Z")
                }
            return self._presence_table

        if root_pids is not None:
            roots = set(root_pids)
            if not roots:
                return {}
            selected: set[int] = set()
            for pid, entry in self.entries.items():
                if entry.stat.startswith("Z"):
                    continue
                chain: list[int] = []
                cur = pid
                seen: set[int] = set()
                while cur in self.entries and cur not in seen:
                    if cur in roots or cur in selected:
                        selected.update(chain)
                        selected.add(cur)
                        break
                    seen.add(cur)
                    chain.append(cur)
                    cur = self.entries[cur].ppid
            table: dict[int, tuple[int, str]] = {}
            for pid in selected:
                entry = self.entries.get(pid)
                if entry is None or entry.stat.startswith("Z"):
                    continue
                cmd = self._full_command(pid, entry.command)
                if cmd:
                    table[pid] = (entry.ppid, cmd)
            return table

        if self._presence_table is None:
            table = {}
            for pid, entry in self.entries.items():
                if entry.stat.startswith("Z"):
                    continue
                cmd = self._full_command(pid, entry.command)
                if cmd:
                    table[pid] = (entry.ppid, cmd)
            self._presence_table = table
        return self._presence_table


_C_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_C_MONTHS = (
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_PROC_PIDTBSDINFO = 3
_SZOMB = 5
_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROCARGS2 = 49


class _DarwinProcBSDInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


class _DarwinLibproc:
    """Cached ctypes handles for zero-fork macOS process snapshots."""

    def __init__(self) -> None:
        self.libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        self.libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.libproc.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.libproc.proc_listallpids.restype = ctypes.c_int
        self.libproc.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        self.libproc.proc_pidinfo.restype = ctypes.c_int
        argmax_val = ctypes.c_int(0)
        argmax_sz = ctypes.c_size_t(ctypes.sizeof(argmax_val))
        mib = (ctypes.c_int * 2)(_CTL_KERN, _KERN_ARGMAX)
        if self.libc.sysctl(
            mib, 2, ctypes.byref(argmax_val), ctypes.byref(argmax_sz), None, 0
        ) == 0 and argmax_val.value > 0:
            self.argmax = min(max(argmax_val.value, 65536), 1024 * 1024)
        else:
            self.argmax = 262144
        self._arg_buf = ctypes.create_string_buffer(self.argmax)

    @staticmethod
    def format_lstart(tvsec: int) -> str:
        local = time.localtime(tvsec)
        return (
            f"{_C_WEEKDAYS[local.tm_wday]} {_C_MONTHS[local.tm_mon]} "
            f"{local.tm_mday:2d} {local.tm_hour:02d}:{local.tm_min:02d}:"
            f"{local.tm_sec:02d} {local.tm_year:04d}"
        )

    def read_command(self, pid: int) -> str | None:
        mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
        size = ctypes.c_size_t(self.argmax)
        if self.libc.sysctl(
            mib, 3, self._arg_buf, ctypes.byref(size), None, 0
        ) != 0 or size.value < 4:
            return None
        raw = self._arg_buf.raw[:size.value]
        argc = struct.unpack_from("<i", raw, 0)[0]
        if argc <= 0:
            return None
        nul = raw.find(b"\x00", 4)
        if nul < 0:
            return None
        pos = nul
        while pos < len(raw) and raw[pos] == 0:
            pos += 1
        args: list[str] = []
        for _ in range(argc):
            if pos >= len(raw):
                break
            end = raw.find(b"\x00", pos)
            if end < 0:
                args.append(raw[pos:].decode("utf-8", "replace"))
                break
            args.append(raw[pos:end].decode("utf-8", "replace"))
            pos = end + 1
        return " ".join(args).strip() if args else None

    def capture(self) -> ProcessSnapshot | None:
        count = self.libproc.proc_listallpids(None, 0)
        if count <= 0:
            return None
        capacity = count + 128
        pids = (ctypes.c_int * capacity)()
        actual = self.libproc.proc_listallpids(pids, ctypes.sizeof(pids))
        if actual <= 0:
            return None
        entries: dict[int, ProcessEntry] = {}
        info = _DarwinProcBSDInfo()
        info_size = ctypes.sizeof(info)
        for index in range(min(actual, capacity)):
            pid = int(pids[index])
            if pid <= 0:
                continue
            if self.libproc.proc_pidinfo(
                pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), info_size
            ) != info_size:
                continue
            raw_tdev = int(info.e_tdev)
            if raw_tdev in (0, 0xFFFFFFFF):
                tdev = "??"
                tdev_pair = None
            else:
                major = (raw_tdev >> 24) & 0xFF
                minor = raw_tdev & 0xFFFFFF
                tdev = f"{major}/{minor}"
                tdev_pair = (major, minor)
            if info.pbi_status == _SZOMB:
                proc_stat = "Z"
            elif info.pbi_pgid != 0 and info.pbi_pgid == info.e_tpgid:
                proc_stat = "S+"
            else:
                proc_stat = "S"
            raw_name = info.pbi_name or info.pbi_comm
            command = raw_name.decode("utf-8", "replace").strip()
            entries[pid] = ProcessEntry(
                pid=pid,
                ppid=int(info.pbi_ppid),
                lstart=self.format_lstart(int(info.pbi_start_tvsec)),
                tdev=tdev,
                tdev_pair=tdev_pair,
                stat=proc_stat,
                command=command,
            )
        if not entries:
            return None
        return ProcessSnapshot(entries, command_resolver=self.read_command)


_DARWIN_LIBPROC: _DarwinLibproc | None = None
_DARWIN_LIBPROC_FAILED = False


def _capture_process_snapshot_darwin() -> ProcessSnapshot | None:
    global _DARWIN_LIBPROC, _DARWIN_LIBPROC_FAILED
    if _DARWIN_LIBPROC_FAILED:
        return None
    if _DARWIN_LIBPROC is None:
        try:
            _DARWIN_LIBPROC = _DarwinLibproc()
        except OSError:
            _DARWIN_LIBPROC_FAILED = True
            return None
    try:
        return _DARWIN_LIBPROC.capture()
    except OSError:
        return None


def parse_process_snapshot(
    output: str,
    *,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
) -> ProcessSnapshot:
    entries: dict[int, ProcessEntry] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        match = _PS_SNAPSHOT_LINE.match(line)
        if not match:
            continue
        pid = int(match.group(1))
        ppid = int(match.group(2))
        lstart = match.group(3)
        tdev = match.group(4)
        proc_stat = match.group(5)
        command = (match.group(6) or "").strip()
        entries[pid] = ProcessEntry(
            pid=pid,
            ppid=ppid,
            lstart=lstart,
            tdev=tdev,
            tdev_pair=_parse_tdev_pair(tdev),
            stat=proc_stat,
            command=command,
        )
    return ProcessSnapshot(entries, stat_fn=stat_fn)


def capture_process_snapshot(
    environment: Mapping[str, str] | None = None,
) -> ProcessSnapshot | None:
    env = dict(os.environ if environment is None else environment)
    if (
        sys.platform == "darwin"
        and env.get("AIPANE_DISABLE_LIBPROC") != "1"
    ):
        darwin_snapshot = _capture_process_snapshot_darwin()
        if darwin_snapshot is not None:
            return darwin_snapshot
    env["LC_ALL"] = "C"
    try:
        completed = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid=,lstart=,tdev=,stat=,command="],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return parse_process_snapshot(completed.stdout)


def _default_process_matches(
    process: Mapping[str, object],
    pane: PaneActivity,
) -> bool:
    pid = process.get("pid")
    started_at = process.get("started_at")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(started_at, str)
        or not started_at
    ):
        return False
    try:
        os.kill(pid, 0)
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart=,tty="],
            check=False,
            capture_output=True,
            text=True,
        )
    except (OSError, PermissionError, ProcessLookupError):
        return False
    line = completed.stdout.strip()
    if completed.returncode != 0 or len(line) < 24:
        return False
    if line[:24] != started_at:
        return False
    process_tty = line[24:].strip().removeprefix("/dev/")
    pane_tty = pane.pane_tty.removeprefix("/dev/")
    return not pane_tty or process_tty == pane_tty


def _default_process_started_at(pane: PaneActivity) -> int | None:
    tty = pane.pane_tty.removeprefix("/dev/")
    if not tty or not pane.current_command:
        return None
    try:
        completed = subprocess.run(
            ["ps", "-t", tty, "-o", "lstart=,comm="],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None

    exact: list[int] = []
    compatible: list[int] = []
    for line in completed.stdout.splitlines():
        if len(line) < 26:
            continue
        started_raw = line[:24]
        command = Path(line[24:].strip()).name
        try:
            started_at = int(
                datetime.strptime(
                    started_raw,
                    "%a %b %d %H:%M:%S %Y",
                ).timestamp()
                * 1000
            )
        except ValueError:
            continue
        if command == pane.current_command:
            exact.append(started_at)
        elif _agent_commands_compatible(command, pane.current_command):
            compatible.append(started_at)
    candidates = exact or compatible
    return min(candidates) if candidates else None


def process_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_tty(pid: int) -> str:
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "tty="],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return ""
    tty = completed.stdout.strip()
    if completed.returncode != 0 or tty in {"", "?", "??", "-"}:
        return ""
    return tty.removeprefix("/dev/")


def _process_lstart(pid: int) -> str:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return ""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    line = completed.stdout.strip()
    return line[:24] if len(line) >= 24 else ""


def load_claude_session_states(
    targets=None,
    environment=None,
    process_exists=None,
    process_tty_lookup=None,
):
    if environment is None:
        environment = os.environ
    if process_exists is None:
        process_exists = process_is_running
    if process_tty_lookup is None:
        process_tty_lookup = process_tty
    config_dir = environment.get("CLAUDE_CONFIG_DIR")
    if not config_dir:
        home = environment.get("HOME") or os.path.expanduser("~")
        config_dir = os.path.join(home, ".claude")
    sessions_dir = os.path.join(config_dir, "sessions")
    try:
        entries = os.scandir(sessions_dir)
    except OSError:
        return {}

    states = {}
    with entries:
        for entry in entries:
            try:
                if not entry.name.endswith(".json") or not entry.is_file():
                    continue
                with open(entry.path, encoding="utf-8") as handle:
                    record = json.load(handle)
                pid = record.get("pid")
                target = record.get("tmux")
                status = record.get("status")
                updated_at = record.get("statusUpdatedAt")
                version = record.get("version")
                if (
                    not isinstance(pid, int)
                    or isinstance(pid, bool)
                    or pid <= 0
                    or not isinstance(target, str)
                    or not target
                    or not isinstance(status, str)
                    or not isinstance(updated_at, (int, float))
                    or isinstance(updated_at, bool)
                    or not isinstance(version, str)
                    or (targets is not None and target not in targets)
                    or not process_exists(pid)
                ):
                    continue
                tty = process_tty_lookup(pid)
                if not tty:
                    continue
            except (AttributeError, OSError, TypeError, ValueError):
                continue
            state = {
                "pid": pid,
                "status": status,
                "updated_at": int(updated_at),
                "version": version,
                "tty": tty,
            }
            previous = states.get(target)
            if previous is None or state["updated_at"] > previous["updated_at"]:
                states[target] = state
    return states


def claude_idle_supersedes_marker(
    state,
    current_command,
    pane_tty,
    marker_updated_at,
):
    if not state or state["status"] != "idle":
        return False
    if current_command != state["version"] and current_command != "claude":
        return False
    if pane_tty.removeprefix("/dev/") != state["tty"]:
        return False
    try:
        marker_timestamp = int(marker_updated_at)
    except (TypeError, ValueError):
        marker_timestamp = 0
    return state["updated_at"] >= marker_timestamp


def reverse_json_records(path, max_bytes=1_048_576, block_size=8192):
    try:
        handle = open(path, "rb")
    except OSError:
        return
    with handle:
        try:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
        except OSError:
            return
        pending = b""
        consumed = 0
        while position > 0 and consumed < max_bytes:
            size = min(block_size, position, max_bytes - consumed)
            position -= size
            try:
                handle.seek(position)
                chunk = handle.read(size)
            except OSError:
                return
            if not chunk:
                return
            consumed += len(chunk)
            lines = (chunk + pending).split(b"\n")
            pending = lines[0]
            for line in reversed(lines[1:]):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(record, dict):
                    yield record
        if position == 0 and pending.strip():
            try:
                record = json.loads(pending)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return
            if isinstance(record, dict):
                yield record


def grok_record_timestamp_ms(record):
    metadata = record.get("_meta")
    if not isinstance(metadata, dict):
        params = record.get("params")
        metadata = params.get("_meta") if isinstance(params, dict) else None
    value = metadata.get("agentTimestampMs") if isinstance(metadata, dict) else None
    if value is None:
        value = record.get("timestamp")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    timestamp = int(value)
    if timestamp <= 0:
        return None
    return timestamp * 1000 if timestamp < 100_000_000_000 else timestamp


def latest_grok_turn_completion(updates_path):
    for record in reverse_json_records(updates_path):
        params = record.get("params")
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            continue
        if update.get("sessionUpdate") != "turn_completed":
            continue
        updated_at = grok_record_timestamp_ms(record)
        if updated_at is None:
            return None
        return {
            "status": "idle",
            "updated_at": updated_at,
            "stop_reason": update.get("stop_reason"),
        }
    return None


def _load_grok_active_sessions(
    ttys=None,
    environment=None,
    process_exists=None,
    process_tty_lookup=None,
):
    if environment is None:
        environment = os.environ
    if process_exists is None:
        process_exists = process_is_running
    if process_tty_lookup is None:
        process_tty_lookup = process_tty
    grok_home = environment.get("GROK_HOME")
    if not grok_home:
        home = environment.get("HOME") or os.path.expanduser("~")
        grok_home = os.path.join(home, ".grok")
    grok_home = os.path.abspath(os.path.expanduser(grok_home))
    try:
        with open(
            os.path.join(grok_home, "active_sessions.json"),
            encoding="utf-8",
        ) as handle:
            records = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(records, list):
        return {}

    sessions = {}
    for record in records:
        try:
            if not isinstance(record, dict):
                continue
            pid = record.get("pid")
            session_id = record.get("session_id")
            cwd = record.get("cwd")
            if (
                not isinstance(pid, int)
                or isinstance(pid, bool)
                or pid <= 0
                or not isinstance(session_id, str)
                or not session_id
                or not isinstance(cwd, str)
                or not os.path.isabs(cwd)
                or not process_exists(pid)
            ):
                continue
            uuid.UUID(session_id)
            tty = process_tty_lookup(pid).removeprefix("/dev/")
            if not tty or (ttys is not None and tty not in ttys):
                continue
        except (AttributeError, OSError, TypeError, ValueError):
            continue
        sessions.setdefault(tty, []).append({
            "pid": pid,
            "session_id": session_id,
            "tty": tty,
            "updates_path": os.path.join(
                grok_home, "sessions", urllib.parse.quote(cwd, safe=""),
                session_id, "updates.jsonl",
            ),
        })
    return sessions


def load_grok_session_states(
    ttys=None,
    environment=None,
    process_exists=None,
    process_tty_lookup=None,
):
    sessions = _load_grok_active_sessions(
        ttys, environment, process_exists, process_tty_lookup,
    )
    states = {}
    for tty, candidates in sessions.items():
        for session in candidates:
            completion = latest_grok_turn_completion(session["updates_path"])
            if completion is None:
                continue
            state = {
                **completion,
                "pid": session["pid"],
                "session_id": session["session_id"],
                "tty": tty,
            }
            previous = states.get(tty)
            if previous is None or state["updated_at"] > previous["updated_at"]:
                states[tty] = state
    return states


def is_grok_command(current_command):
    return current_command == "grok" or current_command.startswith("grok-")


def is_kimi_command(current_command):
    return current_command == "kimi" or current_command.startswith("kimi-")


_MCODE_PACKAGE_RE = re.compile(r"(?:^|/)@minimax-ai/code(?:@[^/\s]+)?(?:/|$)")
_NODE_EVAL_FLAGS = frozenset({"-e", "--eval", "-p", "--print"})
_NODE_VALUE_FLAGS = frozenset(
    {
        "-r",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "-C",
        "--conditions",
        "--env-file",
        "--env-file-if-exists",
        "--inspect",
        "--inspect-brk",
        "--inspect-port",
        "--max-old-space-size",
        "--title",
        "--redirect-warnings",
        "--diagnostic-dir",
        "--heapsnapshot-signal",
        "--cpu-prof-dir",
        "--cpu-prof-name",
        "--heap-prof-dir",
        "--heap-prof-name",
    }
)


def _is_mcode_name(name: str) -> bool:
    low = name.lower()
    return low in {"mcode", "minimax-code"} or low.startswith(
        ("mcode-", "minimax-code-")
    )


def _is_mcode_script_token(token: str) -> bool:
    if not token:
        return False
    if _is_mcode_name(Path(token).name):
        return True
    return bool(_MCODE_PACKAGE_RE.search(token))


def is_mcode_command(current_command: str) -> bool:
    if not isinstance(current_command, str):
        return False
    cmd = current_command.strip()
    if not cmd:
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return False

    idx = 0
    while idx < len(tokens) and Path(tokens[idx]).name == "env":
        idx += 1
        while idx < len(tokens) and (
            tokens[idx].startswith("-") or "=" in tokens[idx]
        ):
            idx += 1
    if idx >= len(tokens):
        return False

    exe_token = tokens[idx]
    exe_base = Path(exe_token).name.lower()
    if _is_mcode_name(exe_base) or _MCODE_PACKAGE_RE.search(exe_token):
        return True

    if exe_base in {"node", "nodejs"}:
        pos = idx + 1
        while pos < len(tokens):
            tok = tokens[pos]
            if tok == "--":
                pos += 1
                break
            if tok in _NODE_EVAL_FLAGS or any(
                tok.startswith(flag + "=") for flag in ("--eval", "--print")
            ):
                return False
            if tok in _NODE_VALUE_FLAGS:
                pos += 2
                continue
            if tok.startswith("-"):
                pos += 1
                continue
            return _is_mcode_script_token(tok)
        if pos < len(tokens):
            return _is_mcode_script_token(tokens[pos])
        return False

    return False


def _is_mcode_record(raw_record: str) -> bool:
    record = _record_object(raw_record)
    return record is not None and (
        record.get("agent") == "mcode"
        or isinstance(record.get("mcode"), Mapping)
    )


def grok_idle_supersedes_marker(
    state,
    current_command,
    pane_tty,
    marker_updated_at,
):
    if not state or state["status"] != "idle":
        return False
    if not is_grok_command(current_command):
        return False
    if pane_tty.removeprefix("/dev/") != state["tty"]:
        return False
    try:
        marker_timestamp = int(marker_updated_at)
    except (TypeError, ValueError):
        return False
    return state["updated_at"] >= marker_timestamp


def _default_process_identity(pane: PaneActivity) -> dict[str, object]:
    pid = os.getppid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            completed = subprocess.run(
                ["ps", "-p", str(pid), "-o", "ppid=,lstart=,comm="],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            break
        line = completed.stdout.strip()
        if completed.returncode != 0 or len(line) < 28:
            break
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            break
        try:
            parent_pid = int(fields[0])
        except ValueError:
            break
        identity = fields[1]
        if len(identity) >= 26:
            started_at = identity[:24]
            command = Path(identity[24:].strip()).name
            if _agent_commands_compatible(command, pane.current_command):
                return {
                    "pid": pid,
                    "started_at": started_at,
                }
        pid = parent_pid
    return {}


def _milliseconds(value: object) -> int | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    timestamp = int(value)
    if timestamp <= 0:
        return None
    return timestamp * 1000 if timestamp < 100_000_000_000 else timestamp


def _record_object(raw: str) -> dict[str, object] | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("version") != 1:
        return None
    return value


def _path_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def latest_kimi_turn_completion(
    session: Mapping[str, object],
    reported_at_ms: object,
) -> dict[str, object] | None:
    """Return a corroborated terminal event for one exact Kimi session.

    Kimi's external hook process can fail to spawn when the session's startup
    cwd is renamed.  Its session store is independent of that cwd, so use the
    append-only index to locate the session and require both state.json and the
    main agent's wire tail to agree before treating a missed Stop hook as idle.
    """

    session_id = session.get("id")
    home_value = session.get("kimi_home")
    if (
        not isinstance(session_id, str)
        or not session_id
        or Path(session_id).name != session_id
        or session_id in {".", ".."}
        or not isinstance(home_value, str)
        or not home_value
    ):
        return None

    if (
        not isinstance(reported_at_ms, int)
        or isinstance(reported_at_ms, bool)
        or reported_at_ms <= 0
    ):
        return None
    kimi_home = Path(home_value).expanduser()
    sessions_root = kimi_home / "sessions"
    session_dir = None
    for entry in reverse_json_records(
        kimi_home / "session_index.jsonl",
        max_bytes=4_194_304,
    ):
        if entry.get("sessionId") != session_id:
            continue
        if entry.get("deleted") is True:
            return None
        path_value = entry.get("sessionDir")
        if not isinstance(path_value, str) or not path_value:
            continue
        candidate = Path(path_value).expanduser()
        if (
            not candidate.is_absolute()
            or candidate.name != session_id
            or not _path_within(candidate, sessions_root)
        ):
            continue
        session_dir = candidate
        break
    if session_dir is None:
        return None

    try:
        with (session_dir / "state.json").open(encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or state.get("id") != session_id:
        return None
    state_reason = state.get("lastTurnReason")
    state_updated_at = _milliseconds(state.get("updatedAt"))
    if (
        state_reason not in {"completed", "cancelled", "failed"}
        or state_updated_at is None
    ):
        return None

    terminal = None
    wire_path = session_dir / "agents" / "main" / "wire.jsonl"
    for event in reverse_json_records(wire_path):
        event_type = event.get("type")
        if event_type in {"prompt.accepted", "turn.prompt", "turn.started"}:
            # A newer turn has begun after any older terminal in the tail.
            return None
        if event_type != "turn.ended":
            continue
        agent_id = event.get("agentId")
        turn_id = event.get("turnId")
        reason = event.get("reason")
        ended_at = _milliseconds(event.get("time"))
        if (
            agent_id not in {None, "main"}
            or not isinstance(turn_id, int)
            or isinstance(turn_id, bool)
            or turn_id < 0
            or reason not in TERMINAL_KIMI_REASONS
            or ended_at is None
        ):
            return None
        terminal = {
            "status": "idle",
            "session_id": session_id,
            "turn_id": str(turn_id),
            "reason": reason,
            "updated_at": ended_at,
        }
        break
    if terminal is None:
        return None

    expected_state_reason = (
        "failed" if terminal["reason"] == "blocked" else terminal["reason"]
    )
    if (
        state_reason != expected_state_reason
        or state_updated_at < terminal["updated_at"]
        or terminal["updated_at"] < reported_at_ms
    ):
        return None
    return terminal


def codex_thread_identity(
    codex_home: str | os.PathLike[str],
    session_id: str,
) -> CodexThreadIdentity:
    """Resolve a legacy notify thread to its root using shared rollout metadata."""

    if not session_id:
        return CodexThreadIdentity("", "unknown")
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    root = Path(codex_home).expanduser()
    current = session_id
    seen: set[str] = set()
    is_subagent = False
    identity_known = False
    while current and current not in seen:
        seen.add(current)
        committed = codex_sessions.resolve_committed_head(
            current, root, verify_header=True
        )
        matches = codex_sessions.find_session_rollouts(current, root, verify_header=True)
        ordered_paths: list[Path] = []
        if committed is not None:
            ordered_paths.append(committed)
        for p in reversed(matches):
            if p not in ordered_paths:
                ordered_paths.append(p)
        meta = None
        for path in ordered_paths:
            candidate = codex_sessions.read_rollout_meta(path, max_lines=1)
            if candidate and candidate.get("sid") == current:
                meta = candidate
                identity_known = True
                break
        if meta is None:
            break
        parent = meta.get("subagent_parent_id")
        if not isinstance(parent, str) or not parent:
            break
        is_subagent = True
        current = parent
    if not identity_known:
        return CodexThreadIdentity(session_id, "unknown")
    return CodexThreadIdentity(
        current,
        "subagent" if is_subagent else "main",
    )


def codex_goal_state(
    codex_home: str | os.PathLike[str],
    session_id: str,
) -> str:
    root = Path(codex_home).expanduser()
    candidates = (
        root / "goals_1.sqlite",
        root / "sqlite" / "goals_1.sqlite",
    )
    goal_path = next((path for path in candidates if path.is_file()), None)
    if goal_path is None:
        return "inactive"
    try:
        uri = f"file:{goal_path.resolve()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=0.1)
        try:
            row = connection.execute(
                "SELECT status FROM thread_goals WHERE thread_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return "unknown"
    if row is None:
        return "inactive"
    status = row[0]
    if status == "active":
        return "active"
    if status in {
        "paused",
        "blocked",
        "usage_limited",
        "budget_limited",
        "complete",
    }:
        return "inactive"
    return "unknown"


class AgentActivity:
    """Own Agent Activity reporting, inspection, and projection repair."""

    def __init__(
        self,
        *,
        adapter: ActivityProjectionAdapter,
        environment: Mapping[str, str] | None = None,
        process_matches: Callable[
            [Mapping[str, object], PaneActivity], bool
        ] | None = None,
        process_started_at: Callable[[PaneActivity], int | None] | None = None,
        process_identity: Callable[
            [PaneActivity], Mapping[str, object]
        ] | None = None,
        process_exists: Callable[[int], bool] | None = None,
        process_tty: Callable[[int], str] | None = None,
        claude_bg_cli_fallback: Callable[[str], object] | None = None,
    ) -> None:
        self.adapter = adapter
        source_environment = (
            adapter.environment
            if environment is None
            else environment
        )
        self.environment = dict(source_environment)
        self.process_matches = process_matches or _default_process_matches
        self.process_started_at = (
            process_started_at or _default_process_started_at
        )
        self.process_identity = process_identity or _default_process_identity
        self.process_exists = process_exists or process_is_running
        self.process_tty = process_tty or globals()["process_tty"]
        self.claude_bg_cli_fallback = (
            claude_bg_cli_fallback
            if claude_bg_cli_fallback is not None
            else self._default_claude_bg_cli_fallback
        )
        self._repair_candidates: dict[str, tuple[str, ...]] = {}
        self._idle_resolve_cache: dict[
            str, tuple[tuple[object, ...], float, ActivityView, int | None]
        ] = {}

    def report(
        self,
        target: str,
        state: str,
        payload: Mapping[str, object] | None = None,
        *,
        owner: str = "",
        hook_event_name: str = "",
        hook_source: str = "",
        now_ms: int | None = None,
    ) -> ActivityReportResult:
        """Accept a lifecycle report and project it to one live pane."""

        adapter = self.adapter
        if state not in {"busy", "idle"}:
            raise ValueError(f"unsupported Agent Activity state: {state}")
        normalized = dict(payload) if isinstance(payload, Mapping) else {}
        if hook_event_name and not normalized.get("hook_event_name"):
            normalized["hook_event_name"] = hook_event_name
        if hook_source and not normalized.get("source"):
            normalized["source"] = hook_source
        event_name = normalized.get("hook_event_name", "")
        source = normalized.get("source", "")

        try:
            initial = adapter.read(target)
        except ActivityReadError:
            return ActivityReportResult(
                state="unknown",
                accepted=False,
                changed=False,
            )
        with pane_activity_lock(
            initial.socket_path or adapter.lock_identity,
            initial.pane_id,
            self.environment,
        ):
            try:
                pane = adapter.read(initial.pane_id)
            except ActivityReadError:
                return ActivityReportResult(
                    state="unknown",
                    accepted=False,
                    changed=False,
                )
            if not self._same_live_identity(initial, pane):
                return ActivityReportResult(
                    state="unknown",
                    accepted=False,
                    changed=False,
                )
            if owner and not _agent_commands_compatible(owner, pane.current_command):
                # Nested CLIs inherit TMUX_PANE from the Agent running the tool.
                # Their hooks describe the child, not the pane's foreground Agent.
                return ActivityReportResult(
                    state=self._resolve(pane).state,
                    accepted=False,
                    changed=False,
                )
            if owner == "agy":
                # Stop and status callbacks can reach tmux in reverse order.
                # Project the current foreground runtime while holding the pane lock.
                state = self._resolve(pane).state
                if state == "unknown":
                    return ActivityReportResult(state=state, accepted=False, changed=False)
            if self._ignore_early_codex_idle(
                state,
                str(event_name) if isinstance(event_name, str) else "",
                str(source) if isinstance(source, str) else "",
                pane.current_command,
            ):
                current = self._resolve(pane)
                return ActivityReportResult(
                    state=current.state,
                    accepted=False,
                    changed=False,
                )

            timestamp = int(
                now_ms if now_ms is not None else time.time_ns() // 1_000_000
            )
            decision = self._prepare_report(
                pane,
                state,
                normalized,
                now_ms=timestamp,
                owner=owner,
            )
            if not decision.accepted:
                return ActivityReportResult(
                    state=decision.state,
                    accepted=False,
                    changed=False,
                )

            desired_marker = (
                pane.current_command if decision.state == "busy" else ""
            )
            desired_waiting = (
                pane.current_command
                if (decision.state == "busy" and decision.waiting is True)
                else ""
            )
            changes: list[tuple[str, str | None]] = []
            if decision.record != pane.record:
                # The record is safety truth; compatibility/display fields are
                # projected only after this write succeeds.
                changes.append((ACTIVITY_RECORD_OPTION, decision.record))
            preserve_updated_at = (
                decision.state == "busy"
                and decision.record == pane.record
                and pane.marker == desired_marker
                and bool(pane.marker_updated_at)
            )
            changes.append(
                (
                    ACTIVITY_UPDATED_AT_OPTION,
                    (
                        pane.marker_updated_at
                        if preserve_updated_at
                        else str(timestamp)
                    )
                    if decision.state == "busy"
                    else None,
                )
            )
            changes.append((ACTIVITY_REPORTER_OPTION, pane.current_command))
            if decision.waiting is not None:
                changes.append((ACTIVITY_WAITING_OPTION, desired_waiting or None))
            elif decision.state == "idle" or pane.marker != desired_marker:
                changes.append((ACTIVITY_WAITING_OPTION, None))
            changes.append(
                (ACTIVITY_MARKER_OPTION, desired_marker or None)
            )
            changed = self._apply_changes(pane, changes)

            # Periodic status-line polls and PreToolUse fallbacks fire many
            # times within a single busy turn; skip cache invalidation when the
            # busy marker is already active so they do not storm rerenders.
            repeated_busy = (
                decision.state == "busy"
                and pane.marker == desired_marker
                and pane.reporter == pane.current_command
                and event_name not in {"PreToolUse", "PostToolUse", "StatusLine"}
            )
            marker_changed = pane.marker != desired_marker
            waiting_changed = (
                decision.waiting is not None
                and pane.waiting_marker != desired_waiting
            )
            should_wake = marker_changed or waiting_changed or repeated_busy
            result = ActivityReportResult(
                state=decision.state,
                accepted=True,
                changed=changed,
            )
        if result.accepted and isinstance(adapter, TmuxActivityAdapter):
            try:
                self._sync_identity_from_report(
                    pane,
                    normalized,
                    owner=owner,
                    event_name=str(event_name) if isinstance(event_name, str) else "",
                    refresh=not should_wake,
                    lock_timeout=0.35,
                )
            except Exception:
                pass
        if should_wake:
            self._wake_best_effort()
        return result

    def _sync_identity_from_report(
        self,
        pane: PaneActivity,
        payload: Mapping[str, object],
        *,
        owner: str = "",
        event_name: str = "",
        refresh: bool = True,
        lock_timeout: float | None = None,
    ) -> None:
        """Best-effort push of harness/model/effort on accepted lifecycle hooks."""
        if event_name == "SessionEnd":
            rec = _record_object(pane.record)
            bg_meta = (
                rec.get("claude_bg")
                if isinstance(rec, Mapping)
                and isinstance(rec.get("claude_bg"), Mapping)
                else None
            )
            if bg_meta is not None:
                bound_sid = str(bg_meta.get("session_id") or "").strip()
                incoming_sid = str(
                    payload.get("session_id") or payload.get("sessionId") or ""
                ).strip()
                fg_pid = bg_meta.get("fg_pid")
                fg_alive = (
                    isinstance(fg_pid, int)
                    and not isinstance(fg_pid, bool)
                    and fg_pid > 0
                    and self.process_exists(fg_pid)
                )
                if fg_alive or (bound_sid and incoming_sid != bound_sid):
                    return
            try:
                import agent_identity

                agent_identity.clear_pane_identity(
                    pane.pane_id,
                    environment=self.environment,
                    socket_name=getattr(self.adapter, "socket_name", None),
                    refresh=refresh,
                )
            except Exception:
                return
            return
        try:
            import agent_identity

            cmd = pane.current_command
            harness = agent_identity.canonical_harness(owner) if owner else ""
            if not harness:
                if cmd == "agy":
                    harness = "antigravity"
                elif _is_codex_command(cmd):
                    harness = "codex"
                elif _agent_commands_compatible("claude", cmd):
                    harness = "claude"
                elif is_grok_command(cmd):
                    harness = "grok"
                elif is_kimi_command(cmd):
                    harness = "kimi"
                elif "dsh_runtime" in payload or cmd in {"dsh", "dsh-tui"}:
                    harness = "dsh"
                elif is_mcode_command(cmd) or _is_mcode_record(pane.record):
                    harness = "mcode"
            if not harness:
                return

            home = Path(self.environment.get("HOME", str(Path.home()))).expanduser()
            mid = disp = eff = src = ""
            sid = str(payload.get("session_id") or payload.get("sessionId") or "").strip()

            if harness == "antigravity":
                rt_obj = payload.get("agy_runtime")
                if not isinstance(rt_obj, Mapping):
                    return
                mid, disp, eff, src = agent_identity.extract_agy_identity(rt_obj)
            elif harness == "claude":
                tpath = str(payload.get("transcript_path") or "").strip()
                mid, disp, eff, src = agent_identity.extract_claude_identity(
                    payload=payload,
                    transcript_path=tpath,
                    home=home,
                )
            elif harness == "codex":
                tpath = str(payload.get("transcript_path") or "").strip()
                chome = self.environment.get("CODEX_HOME") or str(home / ".codex")
                mid, disp, eff, src = agent_identity.extract_codex_identity(
                    payload=payload,
                    rollout_path=tpath,
                    codex_home=chome,
                )
            elif harness == "grok":
                cwd = str(payload.get("cwd") or "").strip()
                spath = ""
                if sid and cwd:
                    import urllib.parse

                    ghome = Path(self.environment.get("GROK_HOME") or (home / ".grok")).expanduser()
                    cand = ghome / "sessions" / urllib.parse.quote(cwd, safe="") / sid / "summary.json"
                    if cand.is_file():
                        spath = str(cand)
                mid, disp, eff, src = agent_identity.extract_grok_identity(summary_path=spath)
            elif harness == "kimi":
                mid, disp, eff, src = agent_identity.extract_kimi_identity(payload=payload)
            elif harness == "dsh":
                ref = payload.get("dsh_runtime")
                rt_obj = None
                if isinstance(ref, Mapping) and isinstance(ref.get("path"), str):
                    try:
                        rt_obj = json.loads(Path(ref["path"]).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        rt_obj = None
                mid, disp, eff, src = agent_identity.extract_dsh_identity(
                    runtime_record=rt_obj,
                    session_id=sid,
                )
            elif harness == "mcode":
                data_dir = Path(
                    self.environment.get("MINIMAX_DATA_DIR")
                    or self.environment.get("MAVIS_DATA_DIR")
                    or (home / ".minimax")
                ).expanduser()
                db_path = data_dir / "v2" / "sqlite" / "runtime-state.sqlite"
                mid, disp, eff, src = agent_identity.extract_mcode_identity(
                    db_path=db_path,
                    session_id=sid,
                )

            agent_identity.publish_pane_identity(
                pane.pane_id,
                harness=harness,
                model_id=mid,
                display_name=disp,
                effort=eff,
                source=src,
                session_id=sid,
                environment=self.environment,
                socket_name=getattr(self.adapter, "socket_name", None),
                refresh=refresh,
                lock_timeout=lock_timeout,
            )
        except Exception:
            pass

    def inspect(self, target: str) -> ActivityInspection:
        """Read effective state without repairing or otherwise mutating tmux."""

        try:
            pane = self.adapter.read(target)
        except ActivityReadError:
            return ActivityInspection(
                state="unknown",
                reported=False,
                reason="activity_projection_unavailable",
                available=False,
            )
        return self._inspection(pane)

    @staticmethod
    def _stat_token(path: Path) -> tuple[int, int, int, int] | None:
        try:
            info = path.lstat()
        except OSError:
            return None
        return (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)

    def _idle_cache_fingerprint(
        self,
        pane: PaneActivity,
        process_snapshot: ProcessSnapshot | None,
        *,
        cached_pid: int | None = None,
        claude_bg_snapshot: claude_bg.ClaudeBgSnapshot | None = None,
    ) -> tuple[object, ...] | None:
        if process_snapshot is None:
            return None
        if pane.current_command == "agy":
            from agy_sessions import runtime_path

            rt_path = runtime_path(
                pane.pane_id,
                pane.socket_path,
                pane.server_pid,
                self.environment,
            )
            rt_tok = self._stat_token(rt_path)
            if rt_tok is None:
                return ("agy", pane, None, None)
            if cached_pid is None:
                return None
            entry = process_snapshot.entries.get(cached_pid)
            proc_sig = (
                (entry.ppid, entry.lstart, entry.tdev_pair, entry.stat, entry.command)
                if entry is not None
                else None
            )
            return ("agy", pane, rt_tok, cached_pid, proc_sig)

        if _agent_commands_compatible("claude", pane.current_command):
            if claude_bg_snapshot is None:
                return None
            record = _record_object(pane.record)
            fg, attach = self._claude_bg_find_attach(
                pane,
                claude_bg_snapshot,
                process_snapshot=process_snapshot,
            )
            if attach is not None and (
                record is None or not isinstance(record.get("claude_bg"), Mapping)
            ):
                # Attached pane without a confirmed binding yet: recheck next tick.
                return None
            proc_sig: object = None
            if record is not None:
                process = record.get("process")
                if isinstance(process, Mapping):
                    pid = process.get("pid")
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        if self.process_matches is _default_process_matches:
                            entry = process_snapshot.entries.get(pid)
                            proc_sig = (
                                (entry.ppid, entry.lstart, entry.tdev_pair, entry.stat)
                                if entry is not None
                                else None
                            )
                        else:
                            proc_sig = (pid, process.get("started_at"))
            fg_sig = (
                (fg.pid, fg.proc_start)
                if fg is not None
                else ((attach.pid, attach.proc_start) if attach is not None else None)
            )
            attach_sig: object = (
                (attach.pid, attach.gesture_id, attach.started_at_ms)
                if attach is not None
                else ""
            )
            workers_sig = (
                (
                    tuple(
                        sorted(
                            (w.job_id, w.pid, w.status, w.status_updated_at)
                            for w in claude_bg_snapshot.workers_by_job.values()
                        )
                    ),
                    tuple(sorted(claude_bg_snapshot.live_roster_worker_pids.items())),
                )
                if attach is not None
                else ()
            )
            return (
                "claude",
                pane,
                proc_sig,
                fg_sig,
                attach_sig,
                workers_sig,
            )

        if _is_codex_command(pane.current_command):
            record = _record_object(pane.record)
            if record is None or record.get("reported") != "idle":
                return None
            process = record.get("process")
            root = record.get("root")
            if not isinstance(process, dict) or not isinstance(root, dict):
                return None
            pid = process.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return None
            transcript_value = root.get("transcript_path")
            home_value = root.get("codex_home")
            if not isinstance(transcript_value, str) or not transcript_value:
                return None
            if not isinstance(home_value, str) or not home_value:
                return None
            entry = process_snapshot.entries.get(pid)
            proc_sig = (
                (entry.ppid, entry.lstart, entry.tdev_pair, entry.stat)
                if entry is not None
                else None
            )
            codex_home = Path(home_value).expanduser()
            transcript = Path(transcript_value).expanduser()
            watched = (
                transcript,
                codex_home,
                codex_home / "thread_history_1.sqlite",
                codex_home / "thread_history_1.sqlite-wal",
                codex_home / "goals_1.sqlite",
                codex_home / "goals_1.sqlite-wal",
                codex_home / "sqlite" / "goals_1.sqlite",
                codex_home / "sqlite" / "goals_1.sqlite-wal",
                codex_home / "state_5.sqlite",
                codex_home / "state_5.sqlite-wal",
            )
            return (
                "codex",
                pane,
                proc_sig,
                tuple(self._stat_token(path) for path in watched),
            )
        return None

    def _agy_runtime_pid(self, pane: PaneActivity) -> int | None:
        from agy_sessions import _read, runtime_path

        rt_path = runtime_path(
            pane.pane_id,
            pane.socket_path,
            pane.server_pid,
            self.environment,
        )
        record = _read(rt_path)
        if not record:
            return None
        pid = record.get("pid")
        return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None

    def reconcile(
        self,
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> ActivityReconcileResult:
        """Probe all panes and repair only stable, revalidated evidence."""

        adapter = self.adapter
        try:
            owner, listed_panes = adapter.list_panes()
        except ActivityReadError as error:
            return ActivityReconcileResult(
                owner=None,
                busy=False,
                changed=False,
                available=False,
                errors=(str(error),),
            )

        live_ids = {listed.pane.pane_id for listed in listed_panes}
        for pane_id in tuple(self._repair_candidates):
            if pane_id not in live_ids:
                self._repair_candidates.pop(pane_id, None)
        for pane_id in tuple(self._idle_resolve_cache):
            if pane_id not in live_ids:
                self._idle_resolve_cache.pop(pane_id, None)

        has_claude_panes = any(
            _agent_commands_compatible("claude", listed.pane.current_command)
            for listed in listed_panes
        )
        claude_bg_snapshot = (
            self._load_claude_bg_snapshot(process_snapshot=process_snapshot)
            if has_claude_panes
            else None
        )
        tty_cache: dict[int, str] = {}

        def _pre_snap_attached(pane: PaneActivity) -> bool:
            if not _agent_commands_compatible("claude", pane.current_command):
                return False
            if claude_bg_snapshot is None or not claude_bg_snapshot.attaches_by_pid:
                return False
            if (
                process_snapshot is not None
                and self.process_tty is globals()["process_tty"]
            ):
                lookup: Callable[[int], str] = lambda pid: process_snapshot.tty_for_pid(
                    pid, pane.pane_tty
                )
            else:
                def lookup(pid: int) -> str:
                    if pid not in tty_cache:
                        tty_cache[pid] = self.process_tty(pid)
                    return tty_cache[pid]
            _fg, attach = claude_bg.find_pane_bg_attach(
                claude_bg_snapshot,
                pane_id=pane.pane_id,
                tmux_target=pane.target,
                pane_tty=pane.pane_tty,
                process_tty_lookup=lookup,
            )
            return attach is not None

        candidate_panes = [
            listed
            for listed in listed_panes
            if (listed.attached or listed.pane.waiting_marker
                or listed.pane.marker == listed.pane.current_command)
            and (
                listed.pane.marker
                or listed.pane.reporter
                or listed.pane.record
                or _pre_snap_attached(listed.pane)
            )
        ]
        if process_snapshot is None and len(candidate_panes) >= 2 and (
            self.process_matches is _default_process_matches
            or self.process_started_at is _default_process_started_at
            or any(listed.pane.current_command == "agy" for listed in candidate_panes)
        ):
            process_snapshot = capture_process_snapshot(self.environment)

        now = time.monotonic()
        attached_pane_ids = {
            listed.pane.pane_id for listed in listed_panes if listed.attached
        }
        busy = False
        changed = False
        errors: list[str] = []
        for listed in listed_panes:
            pane = listed.pane
            marked_busy = bool(pane.marker) and pane.marker == pane.current_command
            if not listed.attached:
                self._repair_candidates.pop(pane.pane_id, None)
                self._idle_resolve_cache.pop(pane.pane_id, None)
                if pane.waiting_marker or (marked_busy and self._can_wait(pane)):
                    try:
                        if (
                            self._sync_waiting(
                                pane,
                                self._resolve(
                                    pane,
                                    process_snapshot=process_snapshot,
                                    claude_bg_snapshot=claude_bg_snapshot,
                                ),
                            )
                            and pane.pane_id in attached_pane_ids
                        ):
                            changed = True
                    except ActivityError as error:
                        errors.append(f"{pane.pane_id}: {error}")
                continue
            claude_bg_attached = (
                _agent_commands_compatible("claude", pane.current_command)
                and self._claude_bg_find_attach(
                    pane,
                    claude_bg_snapshot,
                    process_snapshot=process_snapshot,
                )[1]
                is not None
            )
            if not (pane.marker or pane.reporter or pane.record or claude_bg_attached):
                self._repair_candidates.pop(pane.pane_id, None)
                self._idle_resolve_cache.pop(pane.pane_id, None)
                continue

            view = None
            if not marked_busy and process_snapshot is not None:
                cached = self._idle_resolve_cache.get(pane.pane_id)
                if cached is not None:
                    cached_fp, cached_at, cached_view, cached_pid = cached
                    if now - cached_at < IDLE_RESOLVE_RECHECK_INTERVAL:
                        current_fp = self._idle_cache_fingerprint(
                            pane,
                            process_snapshot,
                            cached_pid=cached_pid,
                            claude_bg_snapshot=claude_bg_snapshot,
                        )
                        if current_fp is not None and current_fp == cached_fp:
                            view = cached_view
            if view is None:
                view = self._resolve(
                    pane,
                    process_snapshot=process_snapshot,
                    claude_bg_snapshot=claude_bg_snapshot,
                )
                if (
                    not marked_busy
                    and view.state == "idle"
                    and not view.repairable
                    and process_snapshot is not None
                ):
                    agy_pid = (
                        self._agy_runtime_pid(pane)
                        if pane.current_command == "agy"
                        else None
                    )
                    fp = self._idle_cache_fingerprint(
                        pane,
                        process_snapshot,
                        cached_pid=agy_pid,
                        claude_bg_snapshot=claude_bg_snapshot,
                    )
                    if fp is not None:
                        self._idle_resolve_cache[pane.pane_id] = (
                            fp,
                            now,
                            view,
                            agy_pid,
                        )
                    else:
                        self._idle_resolve_cache.pop(pane.pane_id, None)
                else:
                    self._idle_resolve_cache.pop(pane.pane_id, None)
            if view.repairable and view.reason.startswith("claude_bg_"):
                self._repair_candidates.pop(pane.pane_id, None)
                self._idle_resolve_cache.pop(pane.pane_id, None)
                old_rec = _record_object(pane.record)
                old_bg = (
                    old_rec.get("claude_bg")
                    if isinstance(old_rec, Mapping)
                    and isinstance(old_rec.get("claude_bg"), Mapping)
                    else None
                )
                old_prior = (
                    old_rec.get("claude_bg_prior")
                    if isinstance(old_rec, Mapping)
                    and isinstance(old_rec.get("claude_bg_prior"), Mapping)
                    else None
                )
                old_obs = (
                    old_rec.get("observed")
                    if isinstance(old_rec, Mapping)
                    and isinstance(old_rec.get("observed"), Mapping)
                    else None
                )
                old_was_unconfirmed = (
                    old_obs is not None
                    and old_obs.get("reason") == "claude_bg_unconfirmed"
                )
                old_bg_id = (
                    (old_bg.get("job_id"), old_bg.get("session_id"))
                    if old_bg is not None
                    else None
                )
                try:
                    repaired = self._repair(pane, view)
                except ActivityError as error:
                    repaired = False
                    errors.append(f"{pane.pane_id}: {error}")
                if repaired:
                    changed = True
                    new_rec = _record_object(view.repair_record)
                    new_bg = (
                        new_rec.get("claude_bg")
                        if isinstance(new_rec, Mapping)
                        and isinstance(new_rec.get("claude_bg"), Mapping)
                        else None
                    )
                    new_bg_id = (
                        (new_bg.get("job_id"), new_bg.get("session_id"))
                        if new_bg is not None
                        else None
                    )
                    should_sync_identity = (
                        (new_bg is not None and new_bg_id != old_bg_id)
                        or view.reason == "claude_bg_unconfirmed"
                        or (
                            view.reason == "claude_bg_detached"
                            and (
                                old_bg is not None
                                or old_prior is not None
                                or old_was_unconfirmed
                            )
                        )
                    )
                    if should_sync_identity and isinstance(
                        adapter, TmuxActivityAdapter
                    ):
                        self._sync_claude_bg_identity(
                            pane,
                            new_bg=new_bg,
                            reason=view.reason,
                            claude_bg_snapshot=claude_bg_snapshot,
                            process_snapshot=process_snapshot,
                        )
                    if view.state == "busy":
                        busy = True
                    continue
                if view.state == "busy" or marked_busy:
                    busy = True
                continue
            try:
                if self._sync_waiting(pane, view):
                    changed = True
            except ActivityError as error:
                errors.append(f"{pane.pane_id}: {error}")
            stable_repair = (
                bool((_record_object(pane.record) or {}).get("dsh_runtime"))
                or
                (
                    _is_codex_command(pane.current_command)
                    and (marked_busy or pane.record or pane.reporter == pane.current_command)
                )
                or (
                    (
                        is_kimi_command(pane.current_command)
                        or is_grok_command(pane.current_command)
                    )
                    and marked_busy
                    and bool(pane.record)
                )
                or (
                    (
                        is_mcode_command(pane.current_command)
                        or _is_mcode_record(pane.record)
                    )
                    and bool(pane.record)
                )
            )
            if stable_repair and view.repairable:
                candidate = (
                    view.state,
                    pane.record,
                    pane.marker_updated_at,
                    view.evidence_turn_id,
                    view.reason,
                )
                if self._repair_candidates.get(pane.pane_id) == candidate:
                    try:
                        repaired = self._repair(pane, view)
                    except ActivityError as error:
                        repaired = False
                        errors.append(f"{pane.pane_id}: {error}")
                    if repaired:
                        self._repair_candidates.pop(pane.pane_id, None)
                        changed = True
                        if view.state == "busy":
                            busy = True
                        continue
                else:
                    self._repair_candidates[pane.pane_id] = candidate
                if view.state == "busy" or marked_busy:
                    busy = True
                continue

            self._repair_candidates.pop(pane.pane_id, None)
            legacy_idle = (
                marked_busy
                and view.state == "idle"
                and view.reason in {"claude_registry_idle", "grok_update_idle"}
            )
            if legacy_idle:
                try:
                    repaired = self._repair_legacy_marker(pane, view)
                except ActivityError as error:
                    repaired = False
                    errors.append(f"{pane.pane_id}: {error}")
                if repaired:
                    changed = True
                    continue
                busy = True
                continue
            if view.state == "busy" or (
                view.state == "unknown" and marked_busy
            ):
                busy = True

        if changed:
            try:
                adapter.wake()
            except ActivityError as error:
                errors.append(str(error))
        return ActivityReconcileResult(
            owner=owner,
            busy=busy,
            changed=changed,
            errors=tuple(errors),
            panes=tuple(listed_panes),
            process_snapshot=process_snapshot,
            client_animation_ready=getattr(
                adapter, "last_client_animation_ready", None
            ),
            clients_need_os_theme=getattr(
                adapter, "last_clients_need_os_theme", None
            ),
        )

    def clear(self, target: str) -> bool:
        """Explicitly remove all Agent Activity projection fields."""

        adapter = self.adapter
        initial = adapter.read(target)
        cleared = False
        had_display_marker = False
        with pane_activity_lock(
            initial.socket_path or adapter.lock_identity,
            initial.pane_id,
            self.environment,
        ):
            pane = adapter.read(initial.pane_id)
            if not self._same_live_identity(initial, pane):
                return False
            had_display_marker = bool(pane.marker) and pane.marker == pane.current_command
            cleared = self._apply_changes(
                pane,
                [(option, None) for option in ACTIVITY_OPTIONS],
            )
        if isinstance(adapter, TmuxActivityAdapter):
            try:
                import agent_identity

                agent_identity.clear_pane_identity(
                    initial.pane_id,
                    environment=self.environment,
                    socket_name=getattr(adapter, "socket_name", None),
                    refresh=not (cleared and had_display_marker),
                )
            except Exception:
                pass
        if cleared and had_display_marker:
            self._wake_best_effort()
        return cleared

    @staticmethod
    def _can_wait(pane: PaneActivity) -> bool:
        return (pane.current_command == "agy" or _is_codex_command(pane.current_command)
                or _agent_commands_compatible("claude", pane.current_command)
                or '"dsh_runtime"' in pane.record
                or is_mcode_command(pane.current_command)
                or _is_mcode_record(pane.record))

    def _sync_waiting(self, pane: PaneActivity, view: ActivityView) -> bool:
        """Publish only transitions, rechecking live evidence under the pane lock."""
        def marker(current: PaneActivity, evidence: ActivityView) -> str:
            if evidence.waiting and evidence.state == "busy" and current.marker == current.current_command:
                return current.current_command
            return ""

        if marker(pane, view) == pane.waiting_marker:
            return False
        with pane_activity_lock(
            pane.socket_path or self.adapter.lock_identity,
            pane.pane_id,
            self.environment,
        ):
            fresh = self.adapter.read(pane.pane_id)
            if not self._same_live_identity(fresh, pane):
                return False
            return self._apply_changes(
                fresh,
                [(ACTIVITY_WAITING_OPTION, marker(fresh, self._resolve(fresh)))],
            )

    def _inspection(self, pane: PaneActivity) -> ActivityInspection:
        view = self._resolve(pane)
        return ActivityInspection(
            state=view.state,
            waiting=view.waiting and view.state == "busy",
            reported=view.reported,
            reason=view.reason,
            repairable=view.repairable,
            evidence=view.evidence_turn_id,
            pane_id=pane.pane_id,
            current_command=pane.current_command,
            session=self._validated_session(pane),
            guard=ActivityGuard(
                pane_id=pane.pane_id,
                socket_path=pane.socket_path,
                server_pid=pane.server_pid,
                pane_pid=pane.pane_pid,
                current_command=pane.current_command,
                marker=pane.marker,
                reporter=pane.reporter,
                updated_at=pane.marker_updated_at,
                record=pane.record,
            ),
        )

    def _validated_session(self, pane: PaneActivity) -> ActivitySession | None:
        if pane.current_command == "agy":
            from agy_sessions import current_session, recovery_metadata
            session = current_session(pane_id=pane.pane_id, socket_path=pane.socket_path,
                                      server_pid=pane.server_pid, pane_tty=pane.pane_tty,
                                      environment=self.environment)
            if session and session.get("session_id"):
                return ActivitySession(session_id=session["session_id"], tool_key="a",
                                       cwd=session["cwd"], agy_metadata=recovery_metadata(session))
            return None
        if pane.current_command in {"node", "dsh", "dsh-tui"}:
            from dsh_sessions import current_session

            environment = self.environment
            record = _record_object(pane.record)
            if record and "dsh_runtime" in record:
                runtime = self._dsh_runtime(pane, record, record["dsh_runtime"])
                if runtime:
                    path = Path(str(record["dsh_runtime"].get("path", "")))
                    if path.parent.name == "activity" and path.parent.parent.name == "aipane":
                        environment = {**environment, "DSH_HOME": str(path.parents[2])}
            session = current_session(
                pane_id=pane.pane_id, socket_path=pane.socket_path,
                server_pid=pane.server_pid, pane_tty=pane.pane_tty,
                environment=environment,
            )
            if session:
                return ActivitySession(
                    session_id=session["session_id"], tool_key="d",
                    dsh_home=str(session.get("dsh_home", "")),
                    session_root=str(session.get("session_root", "")),
                    cwd=str(session.get("cwd", "")),
                )
        if is_grok_command(pane.current_command):
            # Grok's /new and /resume replace the active session without changing
            # argv or aipane's launch binding. Its native registry identifies the
            # current session even before a completed turn or a hook report exists.
            tty = pane.pane_tty.removeprefix("/dev/")
            if not tty:
                return None
            sessions = _load_grok_active_sessions(
                {tty}, self.environment, self.process_exists, self.process_tty,
            ).get(tty, [])
            if len(sessions) != 1:
                return None
            return ActivitySession(session_id=sessions[0]["session_id"], tool_key="g")
        record = _record_object(pane.record)
        if record is None or record.get("version") != 1:
            return None
        owner = record.get("owner")
        identity = record.get("pane")
        mcode_data = record.get("mcode")
        if (
            record.get("agent") == "mcode"
            and isinstance(mcode_data, dict)
            and isinstance(owner, str)
            and owner == pane.current_command
            and (is_mcode_command(owner) or owner == "node")
            and isinstance(identity, dict)
            and identity.get("id") == pane.pane_id
            and (not identity.get("tty") or identity.get("tty") == pane.pane_tty)
            and (not identity.get("socket") or identity.get("socket") == pane.socket_path)
            and (
                not identity.get("server_pid")
                or str(identity.get("server_pid", "")) == pane.server_pid
            )
        ):
            process = record.get("process")
            if isinstance(process, dict) and process and not self._same_process(process, pane):
                return None
            session_id = mcode_data.get("session_id")
            if isinstance(session_id, str) and session_id:
                cwd = mcode_data.get("cwd")
                return ActivitySession(
                    session_id=session_id,
                    tool_key="m",
                    cwd=cwd if isinstance(cwd, str) else "",
                )
            return None
        root = record.get("root")
        session_id = root.get("session_id") if isinstance(root, dict) else None
        if (
            not isinstance(owner, str)
            or not _is_codex_command(owner)
            or owner != pane.current_command
            or not isinstance(identity, dict)
            or identity.get("id") != pane.pane_id
            or identity.get("socket") != pane.socket_path
            or str(identity.get("server_pid", "")) != pane.server_pid
            or not isinstance(session_id, str)
            or not session_id
        ):
            return None
        return ActivitySession(session_id=session_id, tool_key="x")

    def _apply_changes(
        self,
        pane: PaneActivity,
        changes: Iterable[tuple[str, str | None]],
    ) -> bool:
        adapter = self.adapter
        current = {
            ACTIVITY_WAITING_OPTION: pane.waiting_marker,
            ACTIVITY_MARKER_OPTION: pane.marker,
            ACTIVITY_REPORTER_OPTION: pane.reporter,
            ACTIVITY_UPDATED_AT_OPTION: pane.marker_updated_at,
            ACTIVITY_RECORD_OPTION: pane.record,
        }
        applied: list[tuple[str, str]] = []
        try:
            for option, desired in changes:
                desired_value = desired or ""
                if current[option] == desired_value:
                    continue
                previous = current[option]
                if desired_value:
                    adapter.set_option(pane.pane_id, option, desired_value)
                else:
                    adapter.unset_option(pane.pane_id, option)
                current[option] = desired_value
                applied.append((option, previous))
        except ActivityError as error:
            rollback_errors = []
            for option, previous in reversed(applied):
                try:
                    if previous:
                        adapter.set_option(pane.pane_id, option, previous)
                    else:
                        adapter.unset_option(pane.pane_id, option)
                except ActivityError as rollback_error:
                    rollback_errors.append(str(rollback_error))
            detail = f"activity projection write failed: {error}"
            if rollback_errors:
                detail += "; rollback failed: " + "; ".join(rollback_errors)
            raise ActivityWriteError(detail) from error
        return bool(applied)

    def _repair(self, pane: PaneActivity, view: ActivityView) -> bool:
        adapter = self.adapter
        with pane_activity_lock(
            pane.socket_path or adapter.lock_identity,
            pane.pane_id,
            self.environment,
        ):
            fresh = adapter.read(pane.pane_id)
            if not self._same_projection(fresh, pane):
                return False
            fresh_view = self._resolve(fresh)
            if (
                fresh_view.state != view.state
                or fresh_view.reason != view.reason
                or fresh_view.evidence_turn_id != view.evidence_turn_id
                or fresh_view.waiting != view.waiting
                or not fresh_view.repairable
            ):
                return False
            changes: list[tuple[str, str | None]] = [
                (ACTIVITY_RECORD_OPTION, fresh_view.repair_record)
            ]
            if fresh_view.reason.startswith("claude_bg_"):
                changes.append((ACTIVITY_REPORTER_OPTION, fresh.current_command))
            if fresh_view.state != "busy":
                changes.extend(
                    (
                        (ACTIVITY_WAITING_OPTION, None),
                        (ACTIVITY_MARKER_OPTION, None),
                        (ACTIVITY_UPDATED_AT_OPTION, None),
                    )
                )
            else:
                changes.extend(
                    (
                        (
                            ACTIVITY_UPDATED_AT_OPTION,
                            str(time.time_ns() // 1_000_000),
                        ),
                        (
                            ACTIVITY_WAITING_OPTION,
                            fresh.current_command if fresh_view.waiting else None,
                        ),
                        (ACTIVITY_MARKER_OPTION, fresh.current_command),
                    )
                )
            return self._apply_changes(fresh, changes)

    def _repair_legacy_marker(
        self,
        pane: PaneActivity,
        view: ActivityView,
    ) -> bool:
        adapter = self.adapter
        with pane_activity_lock(
            pane.socket_path or adapter.lock_identity,
            pane.pane_id,
            self.environment,
        ):
            fresh = adapter.read(pane.pane_id)
            if not self._same_projection(fresh, pane):
                return False
            fresh_view = self._resolve(fresh)
            if (
                fresh_view.state != "idle"
                or fresh_view.reason != view.reason
            ):
                return False
            return self._apply_changes(
                fresh,
                (
                    (ACTIVITY_WAITING_OPTION, None),
                    (ACTIVITY_MARKER_OPTION, None),
                    (ACTIVITY_UPDATED_AT_OPTION, None),
                ),
            )

    @staticmethod
    def _same_projection(left: PaneActivity, right: PaneActivity) -> bool:
        # A pane id and a canonical coordinate may both address the same pane;
        # target is routing metadata, not part of the safety identity.
        return replace(left, target="") == replace(right, target="")

    @staticmethod
    def _same_live_identity(left: PaneActivity, right: PaneActivity) -> bool:
        return (
            left.pane_id,
            left.current_command,
            left.pane_tty,
            left.socket_path,
            left.server_pid,
            left.pane_pid,
        ) == (
            right.pane_id,
            right.current_command,
            right.pane_tty,
            right.socket_path,
            right.server_pid,
            right.pane_pid,
        )

    def _wake_best_effort(self) -> None:
        try:
            self.adapter.wake()
        except ActivityError:
            # Projection truth is already durable. The animator's next probe
            # will observe it even if an eager status refresh was unavailable.
            pass

    def _ignore_early_codex_idle(
        self,
        state: str,
        hook_event_name: str,
        hook_source: str,
        owner: str,
    ) -> bool:
        is_early_event = hook_event_name == "Stop" or (
            hook_event_name == "SessionStart" and hook_source == "compact"
        )
        return (
            state == "idle"
            and self.environment.get(
                "TMUX_WINDOW_WRAP_ALLOW_CODEX_STOP_IDLE"
            )
            != "1"
            and is_early_event
            and _is_codex_command(owner)
        )

    def _record_matches_pane(
        self,
        record: Mapping[str, object],
        pane: PaneActivity,
        state: str,
    ) -> bool:
        revision = record.get("revision")
        pane_identity = record.get("pane")
        process = record.get("process")
        return (
            record.get("version") == 1
            and isinstance(revision, str)
            and bool(revision)
            and record.get("owner") == pane.current_command
            and record.get("reported") == state
            and isinstance(pane_identity, dict)
            and pane_identity.get("id") == pane.pane_id
            and pane_identity.get("tty", "") == pane.pane_tty
            and pane_identity.get("socket", "") == pane.socket_path
            and str(pane_identity.get("server_pid", "")) == pane.server_pid
            and isinstance(process, dict)
            and self._same_process(process, pane)
        )

    def _prepare_report(
        self,
        pane: PaneActivity,
        state: str,
        payload: Mapping[str, object] | None = None,
        *,
        now_ms: int | None = None,
        owner: str = "",
    ) -> ActivityReport:
        if state not in {"busy", "idle"}:
            raise ValueError(f"unsupported Agent Activity state: {state}")
        payload = payload if isinstance(payload, Mapping) else {}
        now_ms = int(now_ms if now_ms is not None else time.time_ns() // 1_000_000)
        existing = _record_object(pane.record)
        event_name = payload.get("hook_event_name") or payload.get("type") or ""
        session_id = payload.get("session_id") or payload.get("thread-id")
        turn_id = payload.get("turn_id") or payload.get("turn-id")
        is_mcode = (
            is_mcode_command(owner)
            or is_mcode_command(pane.current_command)
            or payload.get("_agent") == "mcode"
        )

        if (existing is not None and "dsh_runtime" in existing
                and "dsh_runtime" not in payload):
            # A tool-launched CLI (for example `pi -p`) inherits TMUX_PANE.
            # Its startup/settled hooks must not replace the live host's
            # aggregate state or erase the runtime reference used for repair.
            current = self._resolve(pane)
            if current.reason == "dsh_runtime":
                return ActivityReport(
                    state=current.state,
                    record=pane.record,
                    accepted=False,
                    wake=False,
                )

        if is_mcode:
            return self._prepare_mcode_report(
                pane,
                state,
                payload,
                existing=existing,
                event_name=str(event_name) if isinstance(event_name, str) else "",
                now_ms=now_ms,
            )

        if (
            existing is None
            and _is_codex_command(pane.current_command)
            and event_name == "agent-turn-complete"
        ):
            busy = bool(pane.marker) and pane.marker == pane.current_command
            return ActivityReport(
                state="busy" if busy else "unknown",
                record=pane.record,
                accepted=False,
                wake=False,
            )

        if (
            existing is not None
            and _agent_commands_compatible("claude", pane.current_command)
            and event_name == "SessionEnd"
            and isinstance(existing.get("claude_bg"), Mapping)
            and self._is_valid_record_for_pane(existing, pane)
        ):
            existing_bg = existing["claude_bg"]
            bound_sid = str(existing_bg.get("session_id") or "").strip()
            bound_job = str(existing_bg.get("job_id") or "").strip()
            raw_incoming_sid = session_id if isinstance(session_id, str) else payload.get("sessionId")
            incoming_sid = raw_incoming_sid.strip() if isinstance(raw_incoming_sid, str) else ""
            sid_mismatch = bool(bound_sid) and incoming_sid != bound_sid
            job_mismatch = False
            if not bound_sid and bound_job and incoming_sid:
                hook_job = claude_bg.job_id_from_hook(payload, environment=self.environment)
                if hook_job and hook_job.lower() != bound_job.lower():
                    job_mismatch = True
                elif not incoming_sid.lower().startswith(bound_job.lower()):
                    job_mismatch = True
            if sid_mismatch or job_mismatch:
                existing_state = existing.get("reported")
                return ActivityReport(
                    state=(
                        str(existing_state)
                        if existing_state in {"busy", "idle"}
                        else "unknown"
                    ),
                    record=pane.record,
                    accepted=False,
                    wake=False,
                )

        if (
            existing is not None
            and _is_codex_command(pane.current_command)
            and event_name == "SessionEnd"
        ):
            root = existing.get("root")
            if (
                not isinstance(root, dict)
                or not isinstance(session_id, str)
                or not session_id
                or root.get("session_id") != session_id
            ):
                existing_state = existing.get("reported")
                return ActivityReport(
                    state=(
                        str(existing_state)
                        if existing_state in {"busy", "idle"}
                        else "unknown"
                    ),
                    record=pane.record,
                    accepted=False,
                    wake=False,
                )
            ended = dict(existing)
            ended["revision"] = uuid.uuid4().hex
            ended["reported"] = "idle"
            ended["terminal_event"] = {
                "type": "SessionEnd",
                "session_id": session_id,
                "reported_at": now_ms,
            }
            return ActivityReport(
                state="idle",
                record=json.dumps(ended, separators=(",", ":")),
                accepted=True,
                wake=existing.get("reported") != "idle",
            )

        if (
            existing is not None
            and _is_codex_command(pane.current_command)
            and state == "busy"
            and (
                bool(payload.get("agent_id"))
                or bool(payload.get("agent_type"))
            )
        ):
            existing_state = existing.get("reported")
            if existing_state == "busy":
                return ActivityReport(
                    state="busy",
                    record=pane.record,
                    accepted=True,
                    wake=False,
                )
            promoted = dict(existing)
            promoted["revision"] = uuid.uuid4().hex
            promoted["reported"] = "busy"
            promoted["updated_at"] = now_ms
            return ActivityReport(
                state="busy",
                record=json.dumps(promoted, separators=(",", ":")),
                accepted=True,
                wake=True,
            )

        if (
            existing is not None
            and _is_codex_command(pane.current_command)
            and state == "busy"
            and existing.get("reported") == "busy"
            and event_name == "PreToolUse"
        ):
            root = existing.get("root")
            exact_reference = (
                isinstance(session_id, str)
                and bool(session_id)
                and isinstance(turn_id, str)
                and bool(turn_id)
            )
            same_turn = (
                isinstance(root, dict)
                and root.get("session_id") == session_id
                and root.get("turn_id") == turn_id
            )
            if not exact_reference or same_turn:
                return ActivityReport(
                    state="busy",
                    record=pane.record,
                    accepted=True,
                    wake=False,
                )

        if (
            existing is not None
            and _is_codex_command(pane.current_command)
            and event_name == "agent-turn-complete"
        ):
            root = existing.get("root")
            matches = (
                isinstance(root, dict)
                and isinstance(session_id, str)
                and session_id
                and isinstance(turn_id, str)
                and turn_id
                and root.get("session_id") == session_id
                and root.get("turn_id") == turn_id
            )
            if not matches:
                existing_state = existing.get("reported")
                return ActivityReport(
                    state=(
                        str(existing_state)
                        if existing_state in {"busy", "idle"}
                        else "busy"
                    ),
                    record=pane.record,
                    accepted=False,
                    wake=False,
                )
            if state == existing.get("reported"):
                return ActivityReport(
                    state=state,
                    record=pane.record,
                    accepted=True,
                    wake=False,
                )
            completed = dict(existing)
            completed["revision"] = uuid.uuid4().hex
            completed["reported"] = state
            completed["terminal_event"] = {
                "type": "agent-turn-complete",
                "turn_id": turn_id,
                "reported_at": now_ms,
            }
            return ActivityReport(
                state=state,
                record=json.dumps(completed, separators=(",", ":")),
                accepted=True,
                wake=True,
            )

        if (
            existing is not None
            and (
                event_name == "StatusLine"
                or (
                    pane.current_command == "agy"
                    and event_name == "PreToolUse"
                )
            )
            and self._record_matches_pane(existing, pane, state)
        ):
            # In tmux, writing any @user-option forces a full client redraw and
            # aborts active Mode 2026 synchronized updates. Keep unchanged
            # StatusLine polls and agy PreToolUse callbacks completely read-only.
            return ActivityReport(
                state=state,
                record=pane.record,
                accepted=True,
                wake=False,
            )

        record: dict[str, object] = {
            "version": 1,
            "revision": uuid.uuid4().hex,
            "generation": uuid.uuid4().hex,
            "owner": pane.current_command,
            "reported": state,
            "updated_at": now_ms,
            "pane": {
                "id": pane.pane_id,
                "tty": pane.pane_tty,
                "socket": pane.socket_path,
                "server_pid": pane.server_pid,
            },
            "process": dict(self.process_identity(pane)),
        }
        if _is_codex_command(pane.current_command):
            transcript_path = payload.get("transcript_path")
            raw_codex_home = self.environment.get("CODEX_HOME") or str(
                Path(self.environment.get("HOME", str(Path.home()))) / ".codex"
            )
            resolved_codex_home = ""
            raw_ch_path = Path(raw_codex_home).expanduser()
            t_path = (
                Path(transcript_path).expanduser()
                if isinstance(transcript_path, str) and transcript_path.strip()
                else None
            )
            if raw_ch_path.is_absolute():
                resolved_codex_home = str(raw_ch_path)
            else:
                lib_dir = str(Path(__file__).resolve().parent)
                if lib_dir not in sys.path:
                    sys.path.insert(0, lib_dir)
                import codex_sessions

                if pane.pane_pid.isdigit():
                    proc_cwd = codex_sessions.process_cwd(int(pane.pane_pid))
                    if proc_cwd:
                        cand = (Path(proc_cwd) / raw_ch_path).resolve()
                        if t_path is None or not t_path.is_absolute() or _path_within(t_path, cand):
                            resolved_codex_home = str(cand)
                if not resolved_codex_home and t_path is not None and t_path.is_absolute():
                    inferred = codex_sessions.infer_codex_home(t_path)
                    if inferred:
                        resolved_codex_home = inferred
                if not resolved_codex_home:
                    fallback_abs = raw_ch_path.absolute()
                    if t_path is None or not t_path.is_absolute() or _path_within(t_path, fallback_abs):
                        resolved_codex_home = str(fallback_abs)
            record["root"] = {
                "session_id": session_id if isinstance(session_id, str) else "",
                "turn_id": turn_id if isinstance(turn_id, str) else "",
                "transcript_path": (
                    transcript_path if isinstance(transcript_path, str) else ""
                ),
                "codex_home": resolved_codex_home,
            }
        elif is_kimi_command(pane.current_command):
            kimi_home = self.environment.get("KIMI_CODE_HOME") or str(
                Path(self.environment.get("HOME", str(Path.home())))
                / ".kimi-code"
            )
            record["session"] = {
                "id": session_id if isinstance(session_id, str) else "",
                "kimi_home": str(Path(kimi_home).expanduser().absolute()),
            }
        if "dsh_runtime" in payload:
            runtime = self._dsh_runtime(pane, record, payload["dsh_runtime"])
            if runtime is None:
                return ActivityReport(state="unknown", record=pane.record,
                                      accepted=False, wake=False)
            # A queued report may describe an older turn. The native host's
            # independently written state is already current at delivery time.
            state = str(runtime["state"])
            record["reported"] = state
            record["dsh_runtime"] = {
                **payload["dsh_runtime"], "sequence": runtime["sequence"],
            }
        return ActivityReport(
            state=state,
            record=json.dumps(record, separators=(",", ":")),
            accepted=True,
            wake=True,
        )

    def _prepare_mcode_report(
        self,
        pane: PaneActivity,
        state: str,
        payload: Mapping[str, object],
        *,
        existing: Mapping[str, object] | None,
        event_name: str,
        now_ms: int,
    ) -> ActivityReport:
        if payload.get("agent_id") or event_name in {"SubagentStart", "SubagentStop"}:
            existing_state = (
                existing.get("reported") if isinstance(existing, Mapping) else None
            )
            return ActivityReport(
                state=(
                    str(existing_state)
                    if existing_state in {"busy", "idle"}
                    else "unknown"
                ),
                record=pane.record,
                accepted=False,
                wake=False,
            )

        tool_name = payload.get("tool_name")
        tool_name_str = tool_name.strip() if isinstance(tool_name, str) else ""
        waiting = False
        waiting_kind = ""
        effective_state = state
        if event_name == "SessionStart":
            effective_state = "idle"
        elif event_name == "UserPromptSubmit":
            effective_state = "busy"
        elif event_name == "PermissionRequest":
            effective_state = "busy"
            waiting = True
            waiting_kind = "approval"
        elif event_name == "PreToolUse":
            effective_state = "busy"
            if tool_name_str == "ask_user":
                waiting = True
                waiting_kind = "question"
        elif event_name == "PostToolUse":
            effective_state = "busy"
        elif event_name in {"Stop", "SessionEnd"}:
            effective_state = "idle"
        else:
            waiting = effective_state == "busy" and bool(payload.get("waiting"))
            waiting_kind = (
                str(payload.get("waiting_kind") or "") if waiting else ""
            )

        existing_mcode = (
            existing.get("mcode")
            if (
                isinstance(existing, Mapping)
                and existing.get("agent") == "mcode"
                and isinstance(existing.get("mcode"), Mapping)
                and self._record_matches_pane(
                    existing, pane, str(existing.get("reported") or "")
                )
            )
            else None
        )
        raw_sid = payload.get("session_id")
        mcode_sid = (
            raw_sid.strip()
            if isinstance(raw_sid, str) and raw_sid.strip()
            else str((existing_mcode or {}).get("session_id") or "")
        )
        raw_cwd = payload.get("cwd")
        mcode_cwd = (
            raw_cwd.strip()
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else str((existing_mcode or {}).get("cwd") or "")
        )
        raw_turn = payload.get("turn_id")
        mcode_turn_id = (
            raw_turn.strip()
            if isinstance(raw_turn, str) and raw_turn.strip()
            else str((existing_mcode or {}).get("turn_id") or "")
        )
        data_dir = str(mcode_data_dir(self.environment))

        if (
            existing is not None
            and existing_mcode is not None
            and event_name in {"PreToolUse", "PostToolUse"}
            and effective_state == "busy"
            and existing.get("reported") == "busy"
            and bool(existing_mcode.get("waiting")) == waiting
            and str(existing_mcode.get("waiting_kind") or "") == waiting_kind
            and str(existing_mcode.get("session_id") or "") == mcode_sid
            and str(existing_mcode.get("cwd") or "") == mcode_cwd
            and str(existing_mcode.get("turn_id") or "") == mcode_turn_id
            and (pane.waiting_marker == pane.current_command) == waiting
        ):
            return ActivityReport(
                state="busy",
                record=pane.record,
                accepted=True,
                wake=False,
                waiting=waiting,
            )

        record: dict[str, object] = {
            "version": 1,
            "revision": uuid.uuid4().hex,
            "generation": uuid.uuid4().hex,
            "owner": pane.current_command,
            "agent": "mcode",
            "reported": effective_state,
            "updated_at": now_ms,
            "pane": {
                "id": pane.pane_id,
                "tty": pane.pane_tty,
                "socket": pane.socket_path,
                "server_pid": pane.server_pid,
            },
            "process": dict(self.process_identity(pane)),
            "mcode": {
                "session_id": mcode_sid,
                "cwd": mcode_cwd,
                "data_dir": data_dir,
                "turn_id": mcode_turn_id,
                "waiting": waiting,
                "waiting_kind": waiting_kind,
                "event": event_name,
            },
        }
        return ActivityReport(
            state=effective_state,
            record=json.dumps(record, separators=(",", ":")),
            accepted=True,
            wake=True,
            waiting=waiting,
        )

    def _node_pane_has_mcode(
        self,
        pane: PaneActivity,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> bool:
        tty = pane.pane_tty.removeprefix("/dev/")
        if not tty:
            return False
        if process_snapshot is not None:
            pane_dev = process_snapshot.tty_device(pane.pane_tty)
            for entry in process_snapshot.entries.values():
                if not entry.command or entry.stat.startswith("Z"):
                    continue
                if pane_dev is not None and entry.tdev_pair is not None:
                    if entry.tdev_pair != pane_dev:
                        continue
                elif entry.tdev.removeprefix("/dev/") != tty:
                    continue
                full_cmd = process_snapshot._full_command(entry.pid, entry.command)
                if is_mcode_command(entry.command) or is_mcode_command(full_cmd):
                    return True
            return False
        try:
            completed = subprocess.run(
                ["ps", "-t", tty, "-o", "command="],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if completed.returncode != 0:
            return False
        for line in completed.stdout.splitlines():
            stripped = line.strip()
            if stripped and is_mcode_command(stripped):
                return True
        return False

    def _mcode_pane_title(
        self,
        pane: PaneActivity,
        *,
        allow_node_probe: bool = False,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> str:
        if pane.pane_title:
            return pane.pane_title
        reader = getattr(self.adapter, "read_pane_title", None)
        if not callable(reader):
            return ""
        if is_mcode_command(pane.current_command) or _is_mcode_record(pane.record):
            return str(reader(pane.pane_id) or "")
        if (
            allow_node_probe
            and pane.current_command == "node"
            and self._node_pane_has_mcode(pane, process_snapshot=process_snapshot)
        ):
            return str(reader(pane.pane_id) or "")
        return ""

    def _resolve_mcode(
        self,
        pane: PaneActivity,
        record: Mapping[str, object],
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> ActivityView:
        revision = str(record.get("revision", ""))
        reported_state = str(record.get("reported", ""))
        mcode_meta = record.get("mcode") if isinstance(record.get("mcode"), Mapping) else {}
        hook_waiting = reported_state == "busy" and bool(mcode_meta.get("waiting"))

        title = self._mcode_pane_title(pane, process_snapshot=process_snapshot)
        parsed = parse_mcode_pane_title(title)
        if parsed is None:
            return ActivityView(
                state=reported_state,
                reported=True,
                reason="mcode_hook_waiting" if hook_waiting else "reported_activity",
                revision=revision,
                waiting=hook_waiting,
            )

        title_state = str(parsed["state"])
        title_reason = str(parsed["reason"])
        title_waiting = bool(parsed["waiting"])
        title_status = str(parsed["status"])
        waiting_kind_map = {
            "Needs approval": "approval",
            "Needs input": "question",
            "Needs login": "auth",
        }
        if title_state != reported_state:
            repaired = dict(record)
            repaired["revision"] = uuid.uuid4().hex
            repaired["reported"] = title_state
            repaired_mcode = dict(mcode_meta)
            repaired_mcode["waiting"] = title_waiting
            repaired_mcode["waiting_kind"] = waiting_kind_map.get(title_status, "")
            repaired["mcode"] = repaired_mcode
            repaired["observed"] = {
                "state": title_state,
                "reason": title_reason,
                "evidence": title_status,
            }
            return ActivityView(
                state=title_state,
                reported=True,
                reason=title_reason,
                revision=revision,
                evidence_turn_id=title_status,
                repair_record=json.dumps(repaired, separators=(",", ":")),
                waiting=title_waiting,
            )
        if title_state == "busy":
            return ActivityView(
                state="busy",
                reported=True,
                reason=title_reason if title_waiting else "reported_activity",
                revision=revision,
                evidence_turn_id=title_status,
                waiting=title_waiting,
            )
        return ActivityView(
            state="idle",
            reported=True,
            reason="reported_activity",
            revision=revision,
            waiting=False,
        )

    def _default_claude_bg_cli_fallback(self, _job_id: str) -> object:
        claude_bin = self.environment.get("AIPANE_CLAUDE_BIN") or "claude"
        try:
            completed = subprocess.run(
                [claude_bin, "agents", "--json", "--all"],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.5,
                env=self.environment,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0 or not completed.stdout.strip():
            return None
        return completed.stdout

    def _load_claude_bg_snapshot(
        self,
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> claude_bg.ClaudeBgSnapshot:
        process_exists = (
            process_snapshot.is_running
            if process_snapshot is not None
            and self.process_exists is process_is_running
            else self.process_exists
        )
        return claude_bg.load_claude_bg_snapshot(
            self.environment,
            process_exists=process_exists,
            process_tty_lookup=None,
        )

    def _claude_tty_lookup(
        self,
        pane: PaneActivity,
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> Callable[[int], str]:
        if (
            process_snapshot is not None
            and self.process_tty is globals()["process_tty"]
        ):
            return lambda pid: process_snapshot.tty_for_pid(pid, pane.pane_tty)
        return self.process_tty

    def _claude_bg_find_attach(
        self,
        pane: PaneActivity,
        bg_snapshot: claude_bg.ClaudeBgSnapshot | None,
        *,
        process_snapshot: ProcessSnapshot | None = None,
        tty_lookup: Callable[[int], str] | None = None,
    ) -> tuple[
        claude_bg.ClaudeInteractiveSession | None,
        claude_bg.ClaudeAttachEntry | None,
    ]:
        if bg_snapshot is None or not bg_snapshot.attaches_by_pid:
            return (None, None)
        lookup = (
            tty_lookup
            if tty_lookup is not None
            else self._claude_tty_lookup(pane, process_snapshot=process_snapshot)
        )
        return claude_bg.find_pane_bg_attach(
            bg_snapshot,
            pane_id=pane.pane_id,
            tmux_target=pane.target,
            pane_tty=pane.pane_tty,
            process_tty_lookup=lookup,
        )

    @staticmethod
    def _claude_bg_fg_session(
        pane: PaneActivity,
        bg_snapshot: claude_bg.ClaudeBgSnapshot | None,
        *,
        tty_lookup: Callable[[int], str] | None = None,
    ) -> claude_bg.ClaudeInteractiveSession | None:
        if bg_snapshot is None:
            return None
        expected_tty = pane.pane_tty.removeprefix("/dev/") if pane.pane_tty else ""

        def _match_candidates(
            candidates: tuple[claude_bg.ClaudeInteractiveSession, ...],
            *,
            require_tty: bool,
        ) -> claude_bg.ClaudeInteractiveSession | None:
            if not expected_tty:
                return None if require_tty else (candidates[0] if candidates else None)
            for candidate in candidates:
                fg_tty = candidate.tty.removeprefix("/dev/") if candidate.tty else ""
                if not fg_tty and tty_lookup is not None:
                    try:
                        fg_tty = (tty_lookup(candidate.pid) or "").removeprefix("/dev/")
                    except (OSError, subprocess.SubprocessError):
                        fg_tty = ""
                if fg_tty and fg_tty == expected_tty:
                    return candidate
            return None

        if pane.target:
            by_target = bg_snapshot.interactive_candidates_by_target.get(pane.target)
            if by_target is None:
                single = bg_snapshot.interactive_by_target.get(pane.target)
                by_target = (single,) if single is not None else ()
            target_candidates = tuple(
                c
                for c in by_target
                if not pane.pane_id or not c.pane_id or c.pane_id == pane.pane_id
            )
            matched = _match_candidates(target_candidates, require_tty=False)
            if matched is not None:
                return matched

        if pane.pane_id:
            by_pane = bg_snapshot.interactive_candidates_by_pane.get(pane.pane_id)
            if by_pane is None:
                single = bg_snapshot.interactive_by_pane.get(pane.pane_id)
                by_pane = (single,) if single is not None else ()
            matched = _match_candidates(by_pane, require_tty=bool(pane.target))
            if matched is not None:
                return matched

        return None

    def _claude_pane_title(self, pane: PaneActivity) -> str:
        if pane.pane_title:
            return pane.pane_title
        reader = getattr(self.adapter, "read_pane_title", None)
        if callable(reader):
            try:
                return str(reader(pane.pane_id) or "")
            except ActivityReadError:
                return ""
        return ""

    def _is_valid_record_for_pane(
        self,
        record: Mapping[str, object] | None,
        pane: PaneActivity,
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> bool:
        if record is None:
            return False
        revision = record.get("revision")
        owner = record.get("owner")
        reported_state = record.get("reported")
        pane_identity = record.get("pane")
        process = record.get("process")
        return (
            isinstance(revision, str)
            and bool(revision)
            and owner == pane.current_command
            and reported_state in {"busy", "idle"}
            and isinstance(pane_identity, dict)
            and pane_identity.get("id") == pane.pane_id
            and (
                not pane_identity.get("tty")
                or pane_identity.get("tty") == pane.pane_tty
            )
            and (
                not pane_identity.get("socket")
                or pane_identity.get("socket") == pane.socket_path
            )
            and (
                not pane_identity.get("server_pid")
                or str(pane_identity.get("server_pid")) == pane.server_pid
            )
            and isinstance(process, dict)
            and self._same_process(
                process,
                pane,
                process_snapshot=process_snapshot,
            )
        )

    def _claude_bg_pid_process(
        self,
        pane: PaneActivity,
        fg_pid: int,
        fg_proc_start: str,
        *,
        valid_record: Mapping[str, object] | None = None,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> dict[str, object]:
        started_at = ""
        if (
            process_snapshot is not None
            and self.process_matches is _default_process_matches
        ):
            entry = process_snapshot.entries.get(fg_pid)
            if entry is not None and entry.lstart:
                started_at = entry.lstart
        if not started_at and valid_record is not None:
            prev_proc = valid_record.get("process")
            if (
                isinstance(prev_proc, Mapping)
                and prev_proc.get("pid") == fg_pid
                and isinstance(prev_proc.get("started_at"), str)
                and prev_proc.get("started_at")
            ):
                started_at = str(prev_proc["started_at"])
        if not started_at and self.process_matches is _default_process_matches:
            started_at = _process_lstart(fg_pid)
        if not started_at and self.process_identity is not _default_process_identity:
            ident = self.process_identity(pane)
            if (
                isinstance(ident, Mapping)
                and ident.get("pid") == fg_pid
                and isinstance(ident.get("started_at"), str)
                and ident.get("started_at")
            ):
                started_at = str(ident["started_at"])
        if not started_at:
            started_at = fg_proc_start
        return {
            "pid": fg_pid,
            "started_at": started_at,
        }

    def _claude_bg_fg_process(
        self,
        pane: PaneActivity,
        binding: claude_bg.ClaudeBgBinding,
        *,
        valid_record: Mapping[str, object] | None = None,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> dict[str, object]:
        return self._claude_bg_pid_process(
            pane,
            binding.fg_pid,
            binding.fg_proc_start,
            valid_record=valid_record,
            process_snapshot=process_snapshot,
        )

    def _sync_claude_bg_identity(
        self,
        pane: PaneActivity,
        *,
        new_bg: Mapping[str, object] | None,
        reason: str = "",
        claude_bg_snapshot: claude_bg.ClaudeBgSnapshot | None,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> None:
        if new_bg is not None:
            self._sync_identity_from_report(
                pane,
                {
                    "session_id": str(new_bg.get("session_id") or ""),
                    "transcript_path": str(new_bg.get("transcript_path") or ""),
                    "cwd": str(new_bg.get("cwd") or ""),
                },
                owner="claude",
            )
            return
        if reason == "claude_bg_unconfirmed":
            try:
                import agent_identity

                socket_name = getattr(self.adapter, "socket_name", None)
                # Clear first so publish_pane_identity does not preserve the prior
                # bg job's model_id/effort/session_id when publishing empty fields.
                agent_identity.clear_pane_identity(
                    pane.pane_id,
                    environment=self.environment,
                    socket_name=socket_name,
                )
                agent_identity.publish_pane_identity(
                    pane.pane_id,
                    harness="claude",
                    model_id="",
                    display_name="",
                    effort="",
                    source="claude_bg_unconfirmed",
                    session_id="",
                    environment=self.environment,
                    socket_name=socket_name,
                )
            except Exception:
                pass
            return
        if claude_bg_snapshot is None:
            return
        fg = self._claude_bg_fg_session(
            pane,
            claude_bg_snapshot,
            tty_lookup=self._claude_tty_lookup(pane, process_snapshot=process_snapshot),
        )
        if fg is None or not fg.session_id or not fg.cwd:
            return
        encoded = re.sub(r"[^A-Za-z0-9]", "-", fg.cwd)
        transcript = (
            claude_bg_snapshot.config_dir
            / "projects"
            / encoded
            / f"{fg.session_id}.jsonl"
        )
        if transcript.is_file():
            self._sync_identity_from_report(
                pane,
                {
                    "session_id": fg.session_id,
                    "transcript_path": str(transcript),
                    "cwd": fg.cwd,
                },
                owner="claude",
            )

    def _resolve_claude_bg(
        self,
        pane: PaneActivity,
        record: Mapping[str, object] | None,
        *,
        process_snapshot: ProcessSnapshot | None = None,
        claude_bg_snapshot: claude_bg.ClaudeBgSnapshot | None = None,
    ) -> ActivityView | None:
        bg_snapshot = (
            claude_bg_snapshot
            if claude_bg_snapshot is not None
            else self._load_claude_bg_snapshot(process_snapshot=process_snapshot)
        )
        rec_observed = (
            record.get("observed") if isinstance(record, Mapping) else None
        )
        has_prev_bg = isinstance(record, Mapping) and (
            isinstance(record.get("claude_bg"), Mapping)
            or isinstance(record.get("claude_bg_prior"), Mapping)
            or (
                isinstance(rec_observed, Mapping)
                and rec_observed.get("reason") == "claude_bg_unconfirmed"
            )
        )
        base_tty_lookup = self._claude_tty_lookup(
            pane, process_snapshot=process_snapshot
        )
        seen_ttys: dict[int, str] = {}

        def memoized_tty_lookup(pid: int) -> str:
            if pid not in seen_ttys:
                seen_ttys[pid] = base_tty_lookup(pid)
            return seen_ttys[pid]

        fg, attach = self._claude_bg_find_attach(
            pane,
            bg_snapshot,
            process_snapshot=process_snapshot,
            tty_lookup=memoized_tty_lookup,
        )
        if attach is None and not has_prev_bg:
            return None

        valid_record = (
            record
            if self._is_valid_record_for_pane(
                record, pane, process_snapshot=process_snapshot
            )
            else None
        )
        previous_binding = (
            valid_record.get("claude_bg")
            if valid_record is not None
            and isinstance(valid_record.get("claude_bg"), Mapping)
            else None
        )
        previous_prior = (
            valid_record.get("claude_bg_prior")
            if valid_record is not None
            and isinstance(valid_record.get("claude_bg_prior"), Mapping)
            else None
        )

        binding: claude_bg.ClaudeBgBinding | None = None
        if attach is not None:
            capture_fn = getattr(self.adapter, "capture_pane", None)
            binding = claude_bg.resolve_pane_bg_binding(
                bg_snapshot,
                pane_id=pane.pane_id,
                tmux_target=pane.target,
                pane_tty=pane.pane_tty,
                pane_title=self._claude_pane_title(pane),
                capture_pane=capture_fn if callable(capture_fn) else None,
                previous_binding=previous_binding or previous_prior,
                process_tty_lookup=memoized_tty_lookup,
            )

        existing_revision = (
            str(valid_record.get("revision", ""))
            if valid_record is not None
            else ""
        )
        if binding is not None:
            prev_worker_pid: int | None = None
            if (
                previous_binding is not None
                and str(previous_binding.get("job_id") or "").lower()
                == binding.job_id.lower()
            ):
                raw_wpid = previous_binding.get("worker_pid")
                if (
                    isinstance(raw_wpid, int)
                    and not isinstance(raw_wpid, bool)
                    and raw_wpid > 0
                ):
                    prev_worker_pid = raw_wpid
            is_alive = (
                process_snapshot.is_running
                if process_snapshot is not None
                and self.process_exists is process_is_running
                else self.process_exists
            )
            bg_state = claude_bg.resolve_bg_job_state(
                bg_snapshot,
                binding.job_id,
                cli_fallback=self.claude_bg_cli_fallback,
                expected_worker_pid=prev_worker_pid,
                process_exists=is_alive,
            )
            if bg_state.state not in {"busy", "idle"}:
                return ActivityView(
                    state="unknown",
                    reported=True,
                    reason=bg_state.reason,
                    revision=existing_revision,
                    evidence_turn_id=bg_state.evidence,
                    waiting=False,
                )

            fg_process = self._claude_bg_fg_process(
                pane,
                binding,
                valid_record=valid_record,
                process_snapshot=process_snapshot,
            )
            worker_pid = (
                binding.worker.pid
                if binding.worker is not None
                else bg_state.worker_pid
            )
            claude_bg_meta: dict[str, object] = {
                "job_id": binding.job_id,
                "gesture_id": binding.gesture_id,
                "fg_pid": binding.fg_pid,
                "fg_proc_start": binding.fg_proc_start,
                "session_id": binding.session_id,
                "worker_pid": worker_pid,
                "match_source": binding.match_source,
                "transcript_path": binding.transcript_path,
                "name": binding.name,
                "cwd": binding.cwd,
            }
            prev_key = (
                (
                    previous_binding.get("job_id"),
                    previous_binding.get("gesture_id"),
                    previous_binding.get("session_id"),
                    previous_binding.get("worker_pid"),
                )
                if previous_binding is not None
                else None
            )
            new_key = (
                claude_bg_meta["job_id"],
                claude_bg_meta["gesture_id"],
                claude_bg_meta["session_id"],
                claude_bg_meta["worker_pid"],
            )
            desired_busy = bg_state.state == "busy"
            desired_waiting = desired_busy and bg_state.waiting
            needs_repair = (
                valid_record is None
                or valid_record.get("reported") != bg_state.state
                or (pane.marker == pane.current_command) != desired_busy
                or (pane.waiting_marker == pane.current_command) != desired_waiting
                or prev_key != new_key
                or previous_prior is not None
            )
            repair_record = ""
            if needs_repair:
                now_ms = int(time.time_ns() // 1_000_000)
                repaired: dict[str, object] = {
                    "version": 1,
                    "revision": uuid.uuid4().hex,
                    "generation": uuid.uuid4().hex,
                    "owner": pane.current_command,
                    "reported": bg_state.state,
                    "updated_at": bg_state.updated_at or now_ms,
                    "pane": {
                        "id": pane.pane_id,
                        "tty": pane.pane_tty,
                        "socket": pane.socket_path,
                        "server_pid": pane.server_pid,
                    },
                    "process": fg_process,
                    "claude_bg": claude_bg_meta,
                    "observed": {
                        "state": bg_state.state,
                        "reason": bg_state.reason,
                        "evidence": bg_state.evidence,
                    },
                }
                repair_record = json.dumps(repaired, separators=(",", ":"))
            return ActivityView(
                state=bg_state.state,
                reported=True,
                reason=bg_state.reason,
                revision=existing_revision,
                evidence_turn_id=bg_state.evidence,
                repair_record=repair_record,
                waiting=desired_waiting,
            )

        if attach is not None:
            # Pane is actively attached to a bg job, but the target job is not yet
            # confirmed (e.g. duplicate-named workers or modal hiding divider on a
            # new gesture). Never report "idle" (which would bypass busy protection);
            # record the unconfirmed gesture once so reconcile neutralizes stale
            # markers/identity and preserves `claude_bg_prior` across ticks.
            stale_marker = (
                pane.marker == pane.current_command
                or pane.waiting_marker == pane.current_command
            )
            valid_observed = (
                valid_record.get("observed")
                if valid_record is not None
                and isinstance(valid_record.get("observed"), Mapping)
                else None
            )
            already_recorded_unconfirmed = (
                valid_record is not None
                and previous_binding is None
                and not stale_marker
                and isinstance(valid_observed, Mapping)
                and valid_observed.get("reason") == "claude_bg_unconfirmed"
                and valid_observed.get("evidence") == attach.gesture_id
            )
            repair_record = ""
            if not already_recorded_unconfirmed:
                now_ms = int(time.time_ns() // 1_000_000)
                prior_source = previous_binding or previous_prior
                prior_meta: dict[str, object] | None = (
                    {
                        "job_id": str(prior_source.get("job_id") or ""),
                        "name": str(prior_source.get("name") or ""),
                        "gesture_id": str(prior_source.get("gesture_id") or ""),
                    }
                    if prior_source is not None
                    else None
                )
                if valid_record is not None:
                    repaired_unconfirmed: dict[str, object] = dict(valid_record)
                    repaired_unconfirmed.pop("claude_bg", None)
                else:
                    fg_pid = fg.pid if fg is not None else attach.pid
                    fg_start = (
                        fg.proc_start
                        if fg is not None and fg.proc_start
                        else attach.proc_start
                    )
                    repaired_unconfirmed = {
                        "version": 1,
                        "owner": pane.current_command,
                        "pane": {
                            "id": pane.pane_id,
                            "tty": pane.pane_tty,
                            "socket": pane.socket_path,
                            "server_pid": pane.server_pid,
                        },
                        "process": self._claude_bg_pid_process(
                            pane,
                            fg_pid,
                            fg_start,
                            valid_record=None,
                            process_snapshot=process_snapshot,
                        ),
                    }
                if prior_meta is not None:
                    repaired_unconfirmed["claude_bg_prior"] = prior_meta
                else:
                    repaired_unconfirmed.pop("claude_bg_prior", None)
                repaired_unconfirmed["revision"] = uuid.uuid4().hex
                repaired_unconfirmed["generation"] = uuid.uuid4().hex
                repaired_unconfirmed["reported"] = "idle"
                repaired_unconfirmed["updated_at"] = now_ms
                repaired_unconfirmed["observed"] = {
                    "state": "unknown",
                    "reason": "claude_bg_unconfirmed",
                    "evidence": attach.gesture_id,
                }
                repair_record = json.dumps(
                    repaired_unconfirmed, separators=(",", ":")
                )
            return ActivityView(
                state="unknown",
                reported=True,
                reason="claude_bg_unconfirmed",
                revision=existing_revision,
                evidence_turn_id=attach.gesture_id,
                repair_record=repair_record,
                waiting=False,
            )

        valid_observed = (
            valid_record.get("observed")
            if valid_record is not None
            and isinstance(valid_record.get("observed"), Mapping)
            else None
        )
        was_unconfirmed = (
            isinstance(valid_observed, Mapping)
            and valid_observed.get("reason") == "claude_bg_unconfirmed"
        )
        if previous_binding is not None or previous_prior is not None or was_unconfirmed:
            assert valid_record is not None
            prior_ref = previous_binding or previous_prior
            prev_job_id = str(prior_ref.get("job_id") or "") if prior_ref is not None else ""
            now_ms = int(time.time_ns() // 1_000_000)
            repaired_detached = dict(valid_record)
            repaired_detached.pop("claude_bg", None)
            repaired_detached.pop("claude_bg_prior", None)
            repaired_detached["revision"] = uuid.uuid4().hex
            repaired_detached["generation"] = uuid.uuid4().hex
            repaired_detached["reported"] = "idle"
            repaired_detached["updated_at"] = now_ms
            repaired_detached["observed"] = {
                "state": "idle",
                "reason": "claude_bg_detached",
                "evidence": prev_job_id,
            }
            return ActivityView(
                state="idle",
                reported=True,
                reason="claude_bg_detached",
                revision=existing_revision,
                evidence_turn_id=prev_job_id,
                repair_record=json.dumps(repaired_detached, separators=(",", ":")),
                waiting=False,
            )

        return None

    def _resolve(
        self,
        pane: PaneActivity,
        *,
        process_snapshot: ProcessSnapshot | None = None,
        claude_bg_snapshot: claude_bg.ClaudeBgSnapshot | None = None,
    ) -> ActivityView:
        if pane.current_command == "agy":
            from agy_sessions import current_session
            kwargs: dict[str, object] = {
                "pane_id": pane.pane_id,
                "socket_path": pane.socket_path,
                "server_pid": pane.server_pid,
                "pane_tty": pane.pane_tty,
                "environment": self.environment,
            }
            if process_snapshot is not None and inspect.isfunction(current_session):
                kwargs["reader"] = lambda pid: process_snapshot.agy_process_info(
                    pid,
                    pane.pane_tty,
                )
            session = current_session(**kwargs)
            return ActivityView(state=session["state"] if session else "unknown",
                                reported=session is not None,
                                waiting=bool(session and session["state"] == "busy" and
                                             (session.get("approval") or session.get("waiting_questions"))),
                                reason="agy_runtime" if session else "agy_runtime_unavailable")
        record = _record_object(pane.record)
        if _agent_commands_compatible("claude", pane.current_command):
            bg_view = self._resolve_claude_bg(
                pane,
                record,
                process_snapshot=process_snapshot,
                claude_bg_snapshot=claude_bg_snapshot,
            )
            if bg_view is not None:
                return bg_view
        if record is None:
            busy = bool(pane.marker) and pane.marker == pane.current_command
            reported = busy or pane.reporter == pane.current_command
            if _is_codex_command(pane.current_command) and reported:
                return self._resolve_legacy_codex(
                    pane,
                    process_snapshot=process_snapshot,
                )
            if is_mcode_command(pane.current_command) or pane.current_command == "node":
                mcode_title = self._mcode_pane_title(
                    pane,
                    allow_node_probe=True,
                    process_snapshot=process_snapshot,
                )
                parsed = parse_mcode_pane_title(mcode_title)
                if parsed is not None:
                    return ActivityView(
                        state=str(parsed["state"]),
                        reported=True,
                        reason=str(parsed["reason"]),
                        evidence_turn_id=str(parsed["status"]),
                        waiting=bool(parsed["waiting"]),
                    )
            if busy:
                external = self._external_idle_view(
                    pane,
                    process_snapshot=process_snapshot,
                )
                if external is not None:
                    return external
            return ActivityView(
                state="busy" if busy else ("idle" if reported else "unknown"),
                reported=reported,
                reason="legacy_marker",
            )

        revision = record.get("revision")
        owner = record.get("owner")
        reported_state = record.get("reported")
        pane_identity = record.get("pane")
        process = record.get("process")
        if (
            not isinstance(revision, str)
            or not revision
            or owner != pane.current_command
            or reported_state not in {"busy", "idle"}
            or not isinstance(pane_identity, dict)
            or pane_identity.get("id") != pane.pane_id
            or (
                pane_identity.get("tty")
                and pane_identity.get("tty") != pane.pane_tty
            )
            or (
                pane_identity.get("socket")
                and pane_identity.get("socket") != pane.socket_path
            )
            or (
                pane_identity.get("server_pid")
                and str(pane_identity.get("server_pid")) != pane.server_pid
            )
            or not isinstance(process, dict)
            or not self._same_process(
                process,
                pane,
                process_snapshot=process_snapshot,
            )
        ):
            return ActivityView(
                state="unknown",
                reported=True,
                reason="activity_identity_mismatch",
                revision=revision if isinstance(revision, str) else "",
            )

        if "dsh_runtime" in record:
            return self._resolve_dsh(pane, record)

        if record.get("agent") == "mcode" or isinstance(record.get("mcode"), Mapping):
            return self._resolve_mcode(pane, record, process_snapshot=process_snapshot)

        if not _is_codex_command(pane.current_command):
            if reported_state == "busy":
                external = self._external_idle_view(
                    pane,
                    revision=revision,
                    record=record,
                    process_snapshot=process_snapshot,
                )
                if external is not None:
                    return external
            return ActivityView(
                state=str(reported_state),
                reported=True,
                reason="reported_activity",
                revision=revision,
            )

        root = record.get("root")
        if not isinstance(root, dict):
            return ActivityView(
                state="unknown",
                reported=True,
                reason="codex_root_missing",
                revision=revision,
            )
        authority = self._resolve_codex(root, record.get("updated_at"))
        if authority[0] == "unknown":
            return ActivityView(
                state="unknown",
                reported=True,
                reason=authority[1],
                revision=revision,
            )

        effective, reason, turn_id = authority
        repair_record = ""
        if effective != reported_state:
            repaired = dict(record)
            repaired["revision"] = uuid.uuid4().hex
            repaired["reported"] = effective
            repaired["observed"] = {
                "state": effective,
                "reason": reason,
                "turn_id": turn_id,
            }
            repair_record = json.dumps(repaired, separators=(",", ":"))
        return ActivityView(
            state=effective,
            reported=True,
            reason=reason,
            revision=revision,
            evidence_turn_id=turn_id,
            repair_record=repair_record,
            waiting=self._codex_waiting(root, reason, turn_id),
        )

    @staticmethod
    def _codex_waiting(root, reason: str, turn_id: str) -> bool:
        if not turn_id or reason not in {"codex_turn_in_progress", "codex_rollout_turn_in_progress"}:
            return False
        import codex_sessions
        return codex_sessions.waiting_for_plan_input(Path(root["transcript_path"]), turn_id)

    def _dsh_runtime(self, pane, record, reference):
        process = record.get("process")
        if not isinstance(process, Mapping):
            return None
        return read_dsh_activity_runtime(
            reference, pane_id=pane.pane_id, socket_path=pane.socket_path,
            server_pid=pane.server_pid, process_id=process.get("pid"),
        )

    def _resolve_dsh(self, pane: PaneActivity, record: Mapping[str, object]) -> ActivityView:
        runtime = self._dsh_runtime(pane, record, record.get("dsh_runtime"))
        revision = str(record.get("revision", ""))
        if runtime is None:
            return ActivityView(state="unknown", reported=True,
                                reason="dsh_runtime_unavailable", revision=revision)
        state = str(runtime["state"])
        evidence = f"{runtime['instance']}:{runtime['sequence']}"
        repair = ""
        if state != record.get("reported"):
            repaired = dict(record)
            repaired["revision"] = uuid.uuid4().hex
            repaired["reported"] = state
            repaired["dsh_runtime"] = {
                **record["dsh_runtime"], "sequence": runtime["sequence"],
            }
            repaired["observed"] = {
                "state": state, "reason": "dsh_runtime", "evidence": evidence,
            }
            repair = json.dumps(repaired, separators=(",", ":"))
        return ActivityView(state=state, reported=True, reason="dsh_runtime",
                            revision=revision, evidence_turn_id=evidence,
                            waiting=state == "busy" and runtime.get("waiting") is True,
                            repair_record=repair)

    def _external_idle_view(
        self,
        pane: PaneActivity,
        *,
        revision: str = "",
        record: Mapping[str, object] | None = None,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> ActivityView | None:
        reason = ""
        evidence = ""
        tty_lookup = (
            (lambda pid: process_snapshot.tty_for_pid(pid, pane.pane_tty))
            if process_snapshot is not None
            and self.process_tty is globals()["process_tty"]
            else self.process_tty
        )
        if (
            is_mcode_command(pane.current_command)
            or (isinstance(record, Mapping) and record.get("agent") == "mcode")
        ):
            mcode_title = self._mcode_pane_title(pane, process_snapshot=process_snapshot)
            parsed = parse_mcode_pane_title(mcode_title)
            if parsed is not None and parsed["state"] == "idle":
                reason = str(parsed["reason"])
                evidence = str(parsed["status"])
        elif is_kimi_command(pane.current_command) and record is not None:
            session = record.get("session")
            reported_at = _milliseconds(record.get("updated_at"))
            try:
                marker_value = int(pane.marker_updated_at)
            except (TypeError, ValueError):
                marker_value = None
            marker_at = _milliseconds(marker_value)
            boundary = (
                max(reported_at, marker_at)
                if reported_at is not None and marker_at is not None
                else None
            )
            state = (
                latest_kimi_turn_completion(session, boundary)
                if isinstance(session, dict) and boundary is not None
                else None
            )
            if state is not None:
                reason = "kimi_turn_ended"
                evidence = str(state["turn_id"])
        elif is_grok_command(pane.current_command):
            tty = pane.pane_tty.removeprefix("/dev/")
            states = load_grok_session_states(
                {tty},
                self.environment,
                self.process_exists,
                tty_lookup,
            )
            state = states.get(tty)
            if grok_idle_supersedes_marker(
                state,
                pane.current_command,
                pane.pane_tty,
                pane.marker_updated_at,
            ):
                reason = "grok_update_idle"
                evidence = str(state.get("session_id", ""))
        elif pane.target:
            states = load_claude_session_states(
                {pane.target},
                self.environment,
                self.process_exists,
                tty_lookup,
            )
            state = states.get(pane.target)
            process = (record or {}).get("process") or {}
            if (state and state["status"] == "waiting"
                    and pane.current_command in {"claude", state["version"]}
                    and pane.pane_tty.removeprefix("/dev/") == state["tty"]
                    and (process.get("pid") == state["pid"] or (
                        not process.get("pid") and pane.marker_updated_at.isdigit()
                        and state["updated_at"] >= int(pane.marker_updated_at)))):
                return ActivityView(state="busy", reported=True, reason="claude_registry_waiting",
                                    revision=revision, waiting=True)
            if claude_idle_supersedes_marker(
                state,
                pane.current_command,
                pane.pane_tty,
                pane.marker_updated_at,
            ):
                reason = "claude_registry_idle"
                evidence = str(state.get("pid", ""))
        if not reason:
            return None

        repair_record = ""
        if record is not None:
            repaired = dict(record)
            repaired["revision"] = uuid.uuid4().hex
            repaired["reported"] = "idle"
            repaired["observed"] = {
                "state": "idle",
                "reason": reason,
                "evidence": evidence,
            }
            repair_record = json.dumps(repaired, separators=(",", ":"))
        return ActivityView(
            state="idle",
            reported=True,
            reason=reason,
            revision=revision,
            evidence_turn_id=evidence,
            repair_record=repair_record,
        )

    def _same_process(
        self,
        process: Mapping[str, object],
        pane: PaneActivity,
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> bool:
        if "pid" in process:
            if (
                process_snapshot is not None
                and self.process_matches is _default_process_matches
            ):
                return process_snapshot.matches_process(process, pane)
            return self.process_matches(process, pane)
        recorded_start = _milliseconds(process.get("started_at_ms"))
        if (
            process_snapshot is not None
            and self.process_started_at is _default_process_started_at
        ):
            current_start = process_snapshot.process_started_at(pane)
        else:
            current_start = self.process_started_at(pane)
        return (
            recorded_start is not None
            and current_start is not None
            and recorded_start == current_start
        )

    def _resolve_legacy_codex(
        self,
        pane: PaneActivity,
        *,
        process_snapshot: ProcessSnapshot | None = None,
    ) -> ActivityView:
        try:
            marker_at = int(pane.marker_updated_at)
        except (TypeError, ValueError):
            return ActivityView(
                state="unknown",
                reported=True,
                reason="legacy_codex_marker_time_missing",
            )
        if (
            process_snapshot is not None
            and self.process_started_at is _default_process_started_at
        ):
            process_started_at = process_snapshot.process_started_at(pane)
        else:
            process_started_at = self.process_started_at(pane)
        if process_started_at is None or process_started_at > marker_at:
            return ActivityView(
                state="unknown",
                reported=True,
                reason="legacy_codex_process_mismatch",
            )

        binding = self._legacy_binding(pane)
        if binding is None or int(binding["ts"]) * 1000 < process_started_at:
            return ActivityView(
                state="unknown",
                reported=True,
                reason="legacy_codex_binding_missing",
            )
        session_id = str(binding["sid"])
        lib_dir = str(Path(__file__).resolve().parent)
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        import codex_sessions

        pane_codex_home: Path | None = None
        if pane.pane_tty:
            live_cur = codex_sessions.current_session(
                pane.pane_tty, preferred_sid=session_id
            )
            if live_cur and live_cur.get("codex_home"):
                pane_codex_home = Path(str(live_cur["codex_home"])).expanduser()
        if pane_codex_home is None and pane.pane_pid.isdigit():
            pid_int = int(pane.pane_pid)
            if pid_int != os.getpid() and codex_sessions.process_is_codex(pid_int):
                proc_home = codex_sessions.process_codex_home(pid_int)
                if proc_home:
                    pane_codex_home = Path(proc_home).expanduser()
        if pane_codex_home is None:
            reg_home = binding.get("codex_home")
            if isinstance(reg_home, str) and reg_home.strip():
                reg_path = Path(reg_home.strip()).expanduser()
                if reg_path.is_absolute():
                    pane_codex_home = reg_path
                elif pane.pane_pid.isdigit():
                    proc_cwd = codex_sessions.process_cwd(int(pane.pane_pid))
                    if proc_cwd:
                        pane_codex_home = (Path(proc_cwd) / reg_path).resolve()
        codex_home = pane_codex_home or Path(
            self.environment.get("CODEX_HOME")
            or Path(self.environment.get("HOME", str(Path.home()))) / ".codex"
        ).expanduser()

        transcript, sqlite_conflict = codex_sessions.resolve_committed_head_detailed(
            session_id, codex_home, verify_header=False
        )
        if sqlite_conflict:
            return ActivityView(
                state="unknown",
                reported=True,
                reason="legacy_codex_sqlite_conflict",
            )
        if transcript is None:
            return ActivityView(
                state="unknown",
                reported=True,
                reason="legacy_codex_transcript_missing",
            )
        root = {
            "session_id": session_id,
            "turn_id": "",
            "transcript_path": str(transcript),
            "codex_home": str(codex_home),
        }
        state, reason, evidence_turn_id = self._resolve_codex(root, marker_at)
        if state == "unknown":
            return ActivityView(
                state="unknown",
                reported=True,
                reason=reason,
                evidence_turn_id=evidence_turn_id,
            )

        repair_record = ""
        if state != ("busy" if pane.marker else "idle"):
            revision = uuid.uuid4().hex
            migrated = {
                "version": 1,
                "revision": revision,
                "generation": uuid.uuid4().hex,
                "owner": pane.current_command,
                "reported": state,
                # Keep the original report boundary for terminal ordering.
                # A repair timestamp here would make the already-observed
                # terminal look older than the report on the next resolve.
                "updated_at": marker_at,
                "repaired_at": int(time.time_ns() // 1_000_000),
                "pane": {
                    "id": pane.pane_id,
                    "tty": pane.pane_tty,
                    "socket": pane.socket_path,
                    "server_pid": pane.server_pid,
                },
                "process": {"started_at_ms": process_started_at},
                "root": {**root, "turn_id": evidence_turn_id},
                "observed": {
                    "state": state,
                    "reason": reason,
                    "turn_id": evidence_turn_id,
                },
            }
            repair_record = json.dumps(migrated, separators=(",", ":"))
        return ActivityView(
            state=state,
            reported=True,
            reason=reason,
            evidence_turn_id=evidence_turn_id,
            repair_record=repair_record,
            waiting=self._codex_waiting(root, reason, evidence_turn_id),
        )

    def _legacy_binding(
        self,
        pane: PaneActivity,
    ) -> dict[str, object] | None:
        data_home = Path(
            self.environment.get("XDG_DATA_HOME")
            or Path(self.environment.get("HOME", str(Path.home())))
            / ".local"
            / "share"
        )
        registry = Path(
            self.environment.get("AIPANE_REGISTRY")
            or data_home / "aipane" / "registry.jsonl"
        )
        latest = None
        try:
            lines = registry.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(record, dict)
                and record.get("sock") == pane.socket_path
                and str(record.get("srv", "")) == pane.server_pid
                and record.get("pane") == pane.pane_id
                and record.get("tool") == "x"
                and isinstance(record.get("sid"), str)
                and record.get("sid")
                and isinstance(record.get("ts"), int)
            ):
                latest = record
        return latest

    def _resolve_codex(
        self,
        root: Mapping[str, object],
        reported_at: object,
    ) -> tuple[str, str, str]:
        session_id = root.get("session_id")
        turn_id = root.get("turn_id")
        transcript_value = root.get("transcript_path")
        home_value = root.get("codex_home")
        if not all(
            isinstance(value, str) and value
            for value in (session_id, transcript_value, home_value)
        ) or not isinstance(turn_id, str):
            return "unknown", "codex_turn_reference_missing", ""

        codex_home = Path(str(home_value)).expanduser()
        transcript = Path(str(transcript_value)).expanduser()
        lib_dir = str(Path(__file__).resolve().parent)
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        import codex_sessions

        if not transcript.is_file():
            alt = codex_sessions.resolve_alternate_rollout_path(
                transcript, codex_home, expected_sid=str(session_id)
            )
            if alt is not None:
                transcript = alt
        if not _path_within(transcript, codex_home) or not transcript.is_file():
            return "unknown", "codex_transcript_mismatch", str(turn_id)
        history_path = codex_home / "thread_history_1.sqlite"
        try:
            transcript_size = transcript.stat().st_size
        except OSError:
            return "unknown", "codex_transcript_unavailable", str(turn_id)

        exact = None
        latest = None
        projection = None
        is_compressed = codex_sessions.is_compressed_rollout(transcript)
        if history_path.is_file() and not is_compressed:
            try:
                uri = f"file:{history_path.resolve()}?mode=ro"
                connection = sqlite3.connect(uri, uri=True, timeout=0.1)
                try:
                    connection.execute("BEGIN")
                    exact = (
                        connection.execute(
                            """
                            SELECT rollout_ordinal, status, completed_at
                            FROM thread_turns
                            WHERE thread_id = ? AND turn_id = ?
                            """,
                            (session_id, turn_id),
                        ).fetchone()
                        if turn_id
                        else None
                    )
                    latest = connection.execute(
                        """
                        SELECT turn_id, rollout_ordinal, status, completed_at
                        FROM thread_turns
                        WHERE thread_id = ?
                        ORDER BY rollout_ordinal DESC
                        LIMIT 1
                        """,
                        (session_id,),
                    ).fetchone()
                    projection = connection.execute(
                        """
                        SELECT next_rollout_byte_offset
                        FROM thread_history_projection_state
                        WHERE thread_id = ?
                        """,
                        (session_id,),
                    ).fetchone()
                finally:
                    connection.close()
            except (OSError, sqlite3.Error):
                exact = latest = projection = None

        def _guard_idle(
            state: str, reason: str, evidence_turn_id: str
        ) -> tuple[str, str, str]:
            if state != "idle":
                return state, reason, evidence_turn_id
            committed, sqlite_conflict = codex_sessions.resolve_committed_head_detailed(
                str(session_id), codex_home, verify_header=True, sqlite_only=True
            )
            if sqlite_conflict:
                return "unknown", "codex_sqlite_conflict", evidence_turn_id
            if (
                committed is not None
                and codex_sessions.path_identity_key(committed)
                != codex_sessions.path_identity_key(transcript)
            ):
                c_state, c_reason, c_turn = self._resolve_codex_rollout(
                    codex_home,
                    committed,
                    str(session_id),
                    "",
                    reported_at,
                )
                if c_state == "busy":
                    return c_state, c_reason, c_turn
                return "unknown", "codex_transcript_mismatch", evidence_turn_id
            return state, reason, evidence_turn_id

        if is_compressed or not projection or projection[0] != transcript_size:
            return _guard_idle(
                *self._resolve_codex_rollout(
                    codex_home,
                    transcript,
                    str(session_id),
                    str(turn_id),
                    reported_at,
                )
            )
        if latest is None and not turn_id:
            goal = self._goal_state(codex_home, str(session_id))
            if goal == "active":
                return "busy", "codex_goal_active", ""
            if goal == "unknown":
                return "unknown", "codex_goal_unknown", ""
            return _guard_idle("idle", "codex_session_idle", "")
        if (turn_id and exact is None) or latest is None:
            return _guard_idle(
                *self._resolve_codex_rollout(
                    codex_home,
                    transcript,
                    str(session_id),
                    str(turn_id),
                    reported_at,
                )
            )

        latest_turn_id, _ordinal, status, completed_at = latest
        if status == "inProgress":
            return "busy", "codex_turn_in_progress", str(latest_turn_id)
        if status not in TERMINAL_CODEX_STATUSES:
            return "unknown", "codex_turn_status_unknown", str(latest_turn_id)
        completed_at_ms = _milliseconds(completed_at)
        reported_at_ms = _milliseconds(reported_at)
        if (
            completed_at_ms is None
            or reported_at_ms is None
            or completed_at_ms < reported_at_ms
        ):
            return "unknown", "codex_terminal_precedes_report", str(latest_turn_id)

        goal = self._goal_state(codex_home, str(session_id))
        if goal == "active":
            return "busy", "codex_goal_active", str(latest_turn_id)
        if goal == "unknown":
            return "unknown", "codex_goal_unknown", str(latest_turn_id)
        return _guard_idle("idle", f"codex_turn_{status}", str(latest_turn_id))

    def _resolve_codex_rollout(
        self,
        codex_home: Path,
        transcript: Path,
        session_id: str,
        expected_turn_id: str,
        reported_at: object,
        *,
        max_bytes: int = 2_097_152,
    ) -> tuple[str, str, str]:
        lib_dir = str(Path(__file__).resolve().parent)
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        import codex_sessions

        latest: tuple[str, str, int | None] | None = None
        saw_expected = not expected_turn_id

        def _consume_record(record: object) -> None:
            nonlocal latest, saw_expected
            if not isinstance(record, dict) or record.get("type") != "event_msg":
                return
            payload = record.get("payload")
            if not isinstance(payload, dict):
                return
            event = payload.get("type")
            turn_id = payload.get("turn_id")
            if not isinstance(turn_id, str) or not turn_id:
                return
            if turn_id == expected_turn_id:
                saw_expected = True
            if event == "task_started":
                latest = (turn_id, "inProgress", None)
            elif event == "turn_aborted":
                latest = (
                    turn_id,
                    "interrupted",
                    _milliseconds(payload.get("completed_at")),
                )
            elif event == "task_complete":
                latest = (
                    turn_id,
                    "failed" if payload.get("error") else "completed",
                    _milliseconds(payload.get("completed_at")),
                )

        if codex_sessions.is_compressed_rollout(transcript):
            start = 0
            try:
                for text_line in codex_sessions.iter_rollout_lines(transcript, strict=True):
                    stripped = text_line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except ValueError:
                        return "unknown", "codex_rollout_truncated", expected_turn_id
                    _consume_record(record)
            except OSError:
                return "unknown", "codex_rollout_unavailable", expected_turn_id
        else:
            try:
                with transcript.open("rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    start = max(0, size - max_bytes)
                    handle.seek(start)
                    data = handle.read()
            except OSError:
                return "unknown", "codex_rollout_unavailable", expected_turn_id
            if start:
                separator = data.find(b"\n")
                if separator < 0:
                    return "unknown", "codex_rollout_window_incomplete", expected_turn_id
                data = data[separator + 1 :]

            lines = data.split(b"\n")
            if lines and not lines[-1]:
                lines.pop()
            for raw_line in lines:
                if not raw_line.strip():
                    continue
                try:
                    record = json.loads(raw_line)
                except (UnicodeDecodeError, ValueError):
                    return "unknown", "codex_rollout_truncated", expected_turn_id
                _consume_record(record)

        if latest is None and not expected_turn_id and start == 0:
            goal = self._goal_state(codex_home, session_id)
            if goal == "active":
                return "busy", "codex_goal_active", ""
            if goal == "unknown":
                return "unknown", "codex_goal_unknown", ""
            return "idle", "codex_session_idle", ""
        if latest is None:
            return "unknown", "codex_rollout_lifecycle_missing", expected_turn_id
        latest_turn_id, status, completed_at_ms = latest
        if expected_turn_id and not saw_expected:
            return "unknown", "codex_rollout_expected_turn_missing", latest_turn_id
        if status == "inProgress":
            return "busy", "codex_rollout_turn_in_progress", latest_turn_id
        reported_at_ms = _milliseconds(reported_at)
        if (
            completed_at_ms is None
            or reported_at_ms is None
            or completed_at_ms < reported_at_ms
        ):
            return "unknown", "codex_rollout_terminal_precedes_report", latest_turn_id
        goal = self._goal_state(codex_home, session_id)
        if goal == "active":
            return "busy", "codex_goal_active", latest_turn_id
        if goal == "unknown":
            return "unknown", "codex_goal_unknown", latest_turn_id
        return "idle", f"codex_rollout_turn_{status}", latest_turn_id

    @staticmethod
    def _goal_state(codex_home: Path, session_id: str) -> str:
        return codex_goal_state(codex_home, session_id)


def _is_codex_command(command: str) -> bool:
    return command == "codex" or command.startswith("codex-")


def _agent_commands_compatible(left: str, right: str) -> bool:
    # Native Claude may appear as "claude" in ps but its version in tmux.
    # Require the named process on one side; different versions stay distinct.
    if left == "claude" or right == "claude":
        other = right if left == "claude" else left
        return (
            other == "claude"
            or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", other) is not None
        )
    # mcode sets process.title="minimax-code" while tmux reports "node".
    # Require an explicit mcode command on one side so plain node is never misclassified.
    if is_mcode_command(left) or is_mcode_command(right):
        other = right if is_mcode_command(left) else left
        return is_mcode_command(other) or other == "node"
    return (
        left == right
        or (_is_codex_command(left) and _is_codex_command(right))
        or (is_kimi_command(left) and is_kimi_command(right))
        or (is_grok_command(left) and is_grok_command(right))
    )

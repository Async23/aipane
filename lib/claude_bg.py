"""Shared Claude Code background-session (bg/fleet) resolution.

Resolves tmux panes attached to daemon-hosted Claude Code background workers
without shelling out on hot paths.

Design invariants verified against Claude Code 2.1.341:
- `~/.claude/sessions/<fg_pid>.json` `parkedJobId` is sticky across
  `Task A -> Fleet list -> Task B` switches and is NEVER used as a binding
  source.
- `~/.claude/daemon/attach-journal/*.json` exists only while a foreground
  interactive PID is actively attached to a background job; switching jobs
  rotates `gestureId` and detaching removes the file. Direct `claude attach`
  creates an attach-journal entry without necessarily writing a foreground
  `sessions/<fg_pid>.json` file.
- Spare workers (`roster.json` `dispatch.source == "spare"` or session
  `spare: true`) are excluded from every user-job candidate set.
- Live worker `status` (`busy`, `waiting`, `idle`) is the primary state truth.
  `jobs/<jobId>/state.json` `state == "blocked"` occurs on newly created idle
  jobs before the first prompt and NEVER maps to `waiting=True`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
from typing import Any, Callable, Iterable, Mapping

__all__ = [
    "ClaudeAttachEntry",
    "ClaudeBgBinding",
    "ClaudeBgSnapshot",
    "ClaudeBgState",
    "ClaudeBgWorker",
    "ClaudeInteractiveSession",
    "claude_bg_watch_paths",
    "claude_config_dir",
    "default_process_tty",
    "extract_divider_title",
    "extract_footer_job_id",
    "find_attached_panes_for_job",
    "find_pane_bg_attach",
    "is_fleet_or_generic_title",
    "job_id_from_hook",
    "load_claude_bg_snapshot",
    "resolve_bg_job_state",
    "resolve_pane_bg_binding",
    "strip_claude_title_prefix",
]

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])"
)
_FOOTER_JOB_ID_RE = re.compile(r"\bbg#([0-9a-fA-F]{6,16})\b", re.ASCII)
_DIVIDER_TITLE_RE = re.compile(r"^\s*([─━]+)\s+(.+?)\s+([─━]+)\s*$")
_PURE_RULE_RE = re.compile(r"^\s*[─━\s]+\s*$")
_BOX_ONLY_RE = re.compile(r"^[─━┬┴┼┌┐└┘╭╮╰╯│┃\s]+$")
_PROMPT_LINE_RE = re.compile(r"^\s*❯(?:\s|$)")
_CLAUDE_TITLE_PREFIX_RE = re.compile(
    r"^(?:[\u2800-\u28ff✳]+\s*|[✽✶✻✢✦]+(?:\s+|$))+"
)
_CLAUDE_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_FLEET_TITLE_RE = re.compile(
    r"(?:^|[·|•\-–—]\s*)claude\s+(?:agents|fleet)\b", re.IGNORECASE
)
_GENERIC_CLAUDE_TITLES = frozenset(
    {
        "",
        "claude",
        "claude code",
        "claude-code",
        "claude-guard",
    }
)
_CLAUDE_GENERIC_VERSION_RE = re.compile(
    r"^claude(?:\s+code)?\s+\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$",
    re.IGNORECASE,
)
_HEX8_PREFIX_RE = re.compile(r"^([0-9a-fA-F]{8})(?:-|$)")
_SESSION_JSON_MAX_BYTES = 262_144
_JOURNAL_JSON_MAX_BYTES = 65_536
_ROSTER_JSON_MAX_BYTES = 2_097_152
_JOB_STATE_JSON_MAX_BYTES = 524_288


@dataclass(frozen=True)
class ClaudeInteractiveSession:
    pid: int
    proc_start: str
    session_id: str
    tmux_target: str
    pane_id: str
    version: str
    status: str
    status_updated_at: int
    name: str
    cwd: str
    parked_job_id: str
    tty: str = ""


@dataclass(frozen=True)
class ClaudeBgWorker:
    job_id: str
    pid: int
    proc_start: str
    session_id: str
    version: str
    status: str
    status_updated_at: int
    name: str
    cwd: str
    started_at: int
    transcript_path: str = ""
    job_state: str = ""


@dataclass(frozen=True)
class ClaudeAttachEntry:
    pid: int
    proc_start: str
    gesture_id: str
    started_at_ms: int
    surface: str
    path: Path


@dataclass(frozen=True)
class ClaudeBgBinding:
    pane_id: str
    fg_pid: int
    fg_proc_start: str
    gesture_id: str
    job_id: str
    match_source: str
    worker: ClaudeBgWorker | None
    session_id: str
    transcript_path: str
    name: str
    cwd: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "pane_id": self.pane_id,
            "fg_pid": self.fg_pid,
            "fg_proc_start": self.fg_proc_start,
            "gesture_id": self.gesture_id,
            "job_id": self.job_id,
            "match_source": self.match_source,
            "session_id": self.session_id,
            "transcript_path": self.transcript_path,
            "name": self.name,
            "cwd": self.cwd,
        }


@dataclass(frozen=True)
class ClaudeBgState:
    state: str
    waiting: bool
    reason: str
    evidence: str
    worker_pid: int | None
    updated_at: int


@dataclass(frozen=True)
class ClaudeBgSnapshot:
    config_dir: Path
    interactive_by_target: dict[str, ClaudeInteractiveSession]
    interactive_by_pane: dict[str, ClaudeInteractiveSession]
    interactive_by_pid: dict[int, ClaudeInteractiveSession]
    workers_by_job: dict[str, ClaudeBgWorker]
    workers_by_session: dict[str, ClaudeBgWorker]
    attaches_by_pid: dict[int, ClaudeAttachEntry]
    spare_job_ids: frozenset[str]
    roster_jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    live_roster_worker_pids: dict[str, int] = field(default_factory=dict)
    interactive_candidates_by_target: dict[str, tuple[ClaudeInteractiveSession, ...]] = field(
        default_factory=dict
    )
    interactive_candidates_by_pane: dict[str, tuple[ClaudeInteractiveSession, ...]] = field(
        default_factory=dict
    )


def claude_config_dir(
    environment: Mapping[str, str] | None = None,
    home: str | Path | None = None,
) -> Path:
    """Resolve Claude Code's config directory (`CLAUDE_CONFIG_DIR` or `~/.claude`)."""
    env = os.environ if environment is None else environment
    raw = env.get("CLAUDE_CONFIG_DIR")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    if home is not None:
        base_home = Path(home).expanduser()
    else:
        env_home = env.get("HOME")
        base_home = (
            Path(env_home).expanduser()
            if isinstance(env_home, str) and env_home.strip()
            else Path.home()
        )
    return base_home / ".claude"


def claude_bg_watch_paths(
    environment: Mapping[str, str] | None = None,
    home: str | Path | None = None,
) -> tuple[Path, Path]:
    """Return `(sessions_dir, attach_journal_dir)` for filesystem watchers."""
    config_dir = claude_config_dir(environment, home=home)
    return (
        config_dir / "sessions",
        config_dir / "daemon" / "attach-journal",
    )


def _default_process_exists(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _clean_str(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return default


def _normalize_tty(tty: str) -> str:
    cleaned = _clean_str(tty)
    if not cleaned or cleaned in {"?", "??", "-"}:
        return ""
    return cleaned.removeprefix("/dev/")


def default_process_tty(pid: int) -> str:
    """Look up a live process's controlling TTY via `ps` (normalized without `/dev/`)."""
    if type(pid) is not int or pid <= 0:
        return ""
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "tty="],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    return _normalize_tty(completed.stdout)


def _extract_pane_id(tmux_target: str) -> str:
    target = _clean_str(tmux_target)
    if not target:
        return ""
    if "." in target:
        tail = target.rsplit(".", 1)[1]
        return tail if tail.startswith("%") and len(tail) > 1 else ""
    return target if target.startswith("%") and len(target) > 1 else ""


def _is_safe_job_id(job_id: str) -> bool:
    return bool(
        job_id
        and job_id not in {".", ".."}
        and "/" not in job_id
        and "\\" not in job_id
        and "\x00" not in job_id
    )


def _read_safe_json(path: Path, max_bytes: int = _SESSION_JSON_MAX_BYTES) -> dict[str, Any] | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _parse_proc_start_epochs(raw: str) -> set[int]:
    """Return plausible UTC epoch seconds for a `procStart` timestamp string.

    Claude Code records `procStart` from `ps -o lstart=` in C locale UTC
    (e.g. `Thu Dec 10 05:06:32 2026`), while callers/environments might format
    the same instant in local time or ISO-8601.
    """
    text = " ".join(raw.split())
    if not text:
        return set()

    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        dt = None
    if dt is not None:
        if dt.tzinfo is not None:
            return {int(dt.timestamp())}
        return {
            int(dt.replace(tzinfo=timezone.utc).timestamp()),
            int(dt.astimezone().timestamp()),
        }

    try:
        naive = datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return set()
    return {
        int(naive.replace(tzinfo=timezone.utc).timestamp()),
        int(naive.astimezone().timestamp()),
    }


def _proc_starts_match(first: str, second: str) -> bool:
    norm_a = " ".join(_clean_str(first).split())
    norm_b = " ".join(_clean_str(second).split())
    if not norm_a or not norm_b:
        return True
    if norm_a == norm_b:
        return True
    epochs_a = _parse_proc_start_epochs(norm_a)
    epochs_b = _parse_proc_start_epochs(norm_b)
    if not epochs_a or not epochs_b:
        return False
    for ts_a in epochs_a:
        for ts_b in epochs_b:
            if abs(ts_a - ts_b) <= 2:
                return True
    return False


def _read_roster(config_dir: Path) -> tuple[set[str], dict[str, dict[str, Any]]]:
    roster_path = config_dir / "daemon" / "roster.json"
    doc = _read_safe_json(roster_path, max_bytes=_ROSTER_JSON_MAX_BYTES)
    spare_ids: set[str] = set()
    roster_jobs: dict[str, dict[str, Any]] = {}
    if not doc:
        return spare_ids, roster_jobs
    workers = doc.get("workers")
    if not isinstance(workers, dict):
        return spare_ids, roster_jobs

    for short_key, entry in workers.items():
        if not isinstance(short_key, str) or not short_key.strip() or not isinstance(entry, dict):
            continue
        job_id = short_key.strip()
        dispatch = entry.get("dispatch")
        dispatch_dict = dispatch if isinstance(dispatch, dict) else {}
        source = _clean_str(dispatch_dict.get("source")).lower()
        dispatch_short = _clean_str(dispatch_dict.get("short"))
        if source == "spare":
            spare_ids.add(job_id)
            if dispatch_short:
                spare_ids.add(dispatch_short)
            continue

        seed = dispatch_dict.get("seed")
        seed_name = _clean_str(seed.get("name")) if isinstance(seed, dict) else ""
        session_id = _clean_str(entry.get("sessionId")) or _clean_str(dispatch_dict.get("sessionId"))
        cwd = _clean_str(entry.get("cwd")) or _clean_str(dispatch_dict.get("cwd"))
        transcript_path = (
            _clean_str(entry.get("transcriptPath"))
            or _clean_str(entry.get("linkScanPath"))
            or _clean_str(dispatch_dict.get("transcriptPath"))
        )
        raw_repl_pid = entry.get("replPid")
        if "replPid" in entry:
            repl_pid = raw_repl_pid if type(raw_repl_pid) is int and raw_repl_pid > 0 else None
        else:
            raw_pid = entry.get("pid")
            repl_pid = raw_pid if type(raw_pid) is int and raw_pid > 0 else None
        roster_jobs[job_id] = {
            "session_id": session_id,
            "cwd": cwd,
            "transcript_path": transcript_path,
            "name": seed_name,
            "repl_pid": repl_pid,
        }
    return spare_ids, roster_jobs


def _read_job_state_doc(config_dir: Path, job_id: str) -> dict[str, Any] | None:
    if not _is_safe_job_id(job_id):
        return None
    return _read_safe_json(
        config_dir / "jobs" / job_id / "state.json",
        max_bytes=_JOB_STATE_JSON_MAX_BYTES,
    )


def _is_spare_job(job_id: str, spare_job_ids: Iterable[str]) -> bool:
    if not job_id:
        return False
    low = job_id.lower()
    for spare in spare_job_ids:
        if spare == job_id or spare.lower() == low:
            return True
    return False


def _lookup_worker_by_job(snapshot: ClaudeBgSnapshot, job_id: str) -> ClaudeBgWorker | None:
    if not job_id:
        return None
    worker = snapshot.workers_by_job.get(job_id)
    if worker is not None:
        return worker
    low = job_id.lower()
    worker = snapshot.workers_by_job.get(low)
    if worker is not None:
        return worker
    for key, candidate in snapshot.workers_by_job.items():
        if key.lower() == low:
            return candidate
    return None


def _lookup_roster_job(snapshot: ClaudeBgSnapshot, job_id: str) -> dict[str, Any]:
    if not job_id:
        return {}
    meta = snapshot.roster_jobs.get(job_id)
    if meta is not None:
        return meta
    low = job_id.lower()
    meta = snapshot.roster_jobs.get(low)
    if meta is not None:
        return meta
    for key, candidate in snapshot.roster_jobs.items():
        if key.lower() == low:
            return candidate
    return {}


def _lookup_live_roster_pid(snapshot: ClaudeBgSnapshot, job_id: str) -> int | None:
    if not job_id:
        return None
    pid = snapshot.live_roster_worker_pids.get(job_id)
    if type(pid) is int and pid > 0:
        return pid
    low = job_id.lower()
    pid = snapshot.live_roster_worker_pids.get(low)
    if type(pid) is int and pid > 0:
        return pid
    for key, candidate in snapshot.live_roster_worker_pids.items():
        if key.lower() == low and type(candidate) is int and candidate > 0:
            return candidate
    return None


def load_claude_bg_snapshot(
    environment: Mapping[str, str] | None = None,
    *,
    home: str | Path | None = None,
    process_exists: Callable[[int], bool] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
    target_filter: Iterable[str] | None = None,
) -> ClaudeBgSnapshot:
    """Load live Claude interactive sessions, bg workers, and active attach-journal entries.

    Pure filesystem + `os.kill(pid, 0)` by default (no subprocess spawning).
    Preserves all live foreground interactive candidates colliding on the same
    `tmux_target` or `pane_id` across multiple tmux servers.
    """
    config_dir = claude_config_dir(environment, home=home)
    is_alive = _default_process_exists if process_exists is None else process_exists
    allowed_targets = set(target_filter) if target_filter is not None else None

    spare_ids, roster_jobs = _read_roster(config_dir)

    interactive_by_pid: dict[int, ClaudeInteractiveSession] = {}
    workers_by_job: dict[str, ClaudeBgWorker] = {}

    sessions_dir = config_dir / "sessions"
    if sessions_dir.is_dir():
        try:
            session_entries = list(os.scandir(sessions_dir))
        except OSError:
            session_entries = []

        for entry in session_entries:
            if not entry.name.endswith(".json"):
                continue
            rec = _read_safe_json(Path(entry.path), max_bytes=_SESSION_JSON_MAX_BYTES)
            if not rec:
                continue
            pid = rec.get("pid")
            if type(pid) is not int or pid <= 0 or not is_alive(pid):
                continue

            kind = _clean_str(rec.get("kind")).lower()
            if kind == "bg":
                job_id = _clean_str(rec.get("jobId"))
                if not job_id:
                    continue
                if rec.get("spare") is True or _is_spare_job(job_id, spare_ids):
                    spare_ids.add(job_id)
                    continue

                roster_meta = roster_jobs.get(job_id) or roster_jobs.get(job_id.lower()) or {}
                job_doc = _read_job_state_doc(config_dir, job_id) or {}

                status_updated_at = _coerce_int(
                    rec.get("statusUpdatedAt"),
                    _coerce_int(rec.get("updatedAt"), _coerce_int(rec.get("startedAt"), 0)),
                )
                started_at = _coerce_int(rec.get("startedAt"), 0)
                transcript_path = (
                    _clean_str(job_doc.get("linkScanPath"))
                    or _clean_str(job_doc.get("transcriptPath"))
                    or _clean_str(roster_meta.get("transcript_path"))
                )
                job_state = _clean_str(job_doc.get("state"))
                session_id = (
                    _clean_str(rec.get("sessionId"))
                    or _clean_str(job_doc.get("sessionId"))
                    or _clean_str(roster_meta.get("session_id"))
                )
                name = (
                    _clean_str(rec.get("name"))
                    or _clean_str(job_doc.get("name"))
                    or _clean_str(roster_meta.get("name"))
                )
                cwd = (
                    _clean_str(rec.get("cwd"))
                    or _clean_str(job_doc.get("cwd"))
                    or _clean_str(roster_meta.get("cwd"))
                )

                worker = ClaudeBgWorker(
                    job_id=job_id,
                    pid=pid,
                    proc_start=_clean_str(rec.get("procStart")),
                    session_id=session_id,
                    version=_clean_str(rec.get("version")),
                    status=_clean_str(rec.get("status")),
                    status_updated_at=status_updated_at,
                    name=name,
                    cwd=cwd,
                    started_at=started_at,
                    transcript_path=transcript_path,
                    job_state=job_state,
                )
                prev_worker = workers_by_job.get(job_id)
                if prev_worker is None or (
                    worker.status_updated_at,
                    worker.started_at,
                    worker.pid,
                ) >= (
                    prev_worker.status_updated_at,
                    prev_worker.started_at,
                    prev_worker.pid,
                ):
                    workers_by_job[job_id] = worker
                continue

            tmux_target = _clean_str(rec.get("tmux"))
            if not tmux_target:
                continue
            pane_id = _extract_pane_id(tmux_target)
            if allowed_targets is not None and tmux_target not in allowed_targets and (
                not pane_id or pane_id not in allowed_targets
            ):
                continue

            status_updated_at = _coerce_int(
                rec.get("statusUpdatedAt"),
                _coerce_int(rec.get("updatedAt"), _coerce_int(rec.get("startedAt"), 0)),
            )
            tty = ""
            if process_tty_lookup is not None:
                try:
                    tty = _normalize_tty(process_tty_lookup(pid))
                except (OSError, subprocess.SubprocessError):
                    tty = ""

            session = ClaudeInteractiveSession(
                pid=pid,
                proc_start=_clean_str(rec.get("procStart")),
                session_id=_clean_str(rec.get("sessionId")),
                tmux_target=tmux_target,
                pane_id=pane_id,
                version=_clean_str(rec.get("version")),
                status=_clean_str(rec.get("status")),
                status_updated_at=status_updated_at,
                name=_clean_str(rec.get("name")),
                cwd=_clean_str(rec.get("cwd")),
                parked_job_id=_clean_str(rec.get("parkedJobId")),
                tty=tty,
            )

            prev_pid = interactive_by_pid.get(pid)
            if prev_pid is None or session.status_updated_at >= prev_pid.status_updated_at:
                interactive_by_pid[pid] = session

    # Group interactive sessions newest-first without overwriting collisions across tmux servers.
    target_buckets: dict[str, list[ClaudeInteractiveSession]] = {}
    pane_buckets: dict[str, list[ClaudeInteractiveSession]] = {}
    for session in interactive_by_pid.values():
        target_buckets.setdefault(session.tmux_target, []).append(session)
        if session.pane_id:
            pane_buckets.setdefault(session.pane_id, []).append(session)

    interactive_candidates_by_target: dict[str, tuple[ClaudeInteractiveSession, ...]] = {}
    interactive_by_target: dict[str, ClaudeInteractiveSession] = {}
    for tmux_target, bucket in target_buckets.items():
        ordered = tuple(sorted(bucket, key=lambda s: (s.status_updated_at, s.pid), reverse=True))
        interactive_candidates_by_target[tmux_target] = ordered
        interactive_by_target[tmux_target] = ordered[0]

    interactive_candidates_by_pane: dict[str, tuple[ClaudeInteractiveSession, ...]] = {}
    interactive_by_pane: dict[str, ClaudeInteractiveSession] = {}
    for pane_id, bucket in pane_buckets.items():
        ordered = tuple(sorted(bucket, key=lambda s: (s.status_updated_at, s.pid), reverse=True))
        interactive_candidates_by_pane[pane_id] = ordered
        interactive_by_pane[pane_id] = ordered[0]

    # Remove any workers that turned out to be marked spare by a duplicate session file.
    if spare_ids:
        for job_id in list(workers_by_job.keys()):
            if _is_spare_job(job_id, spare_ids):
                del workers_by_job[job_id]

    live_roster_worker_pids: dict[str, int] = {}
    for job_id, meta in roster_jobs.items():
        if _is_spare_job(job_id, spare_ids):
            continue
        repl_pid = meta.get("repl_pid")
        if type(repl_pid) is int and repl_pid > 0 and is_alive(repl_pid):
            live_roster_worker_pids[job_id] = repl_pid

    workers_by_session: dict[str, ClaudeBgWorker] = {}
    for worker in workers_by_job.values():
        if not worker.session_id:
            continue
        prev_sess = workers_by_session.get(worker.session_id)
        if prev_sess is None or (worker.status_updated_at, worker.started_at, worker.pid) >= (
            prev_sess.status_updated_at,
            prev_sess.started_at,
            prev_sess.pid,
        ):
            workers_by_session[worker.session_id] = worker

    attaches_by_pid: dict[int, ClaudeAttachEntry] = {}
    journal_dir = config_dir / "daemon" / "attach-journal"
    if journal_dir.is_dir():
        try:
            journal_entries = list(os.scandir(journal_dir))
        except OSError:
            journal_entries = []

        for entry in journal_entries:
            if not entry.name.endswith(".json"):
                continue
            entry_path = Path(entry.path)
            rec = _read_safe_json(entry_path, max_bytes=_JOURNAL_JSON_MAX_BYTES)
            if not rec:
                continue
            pid = rec.get("pid")
            gesture_id = _clean_str(rec.get("gestureId"))
            if type(pid) is not int or pid <= 0 or not gesture_id or not is_alive(pid):
                continue
            proc_start = _clean_str(rec.get("procStart"))
            fg = interactive_by_pid.get(pid)
            if fg is not None and fg.proc_start and proc_start:
                if not _proc_starts_match(fg.proc_start, proc_start):
                    continue
            started_at_ms = _coerce_int(rec.get("startedAtEpochMs"), 0)
            surface = _clean_str(rec.get("surface"))
            attach = ClaudeAttachEntry(
                pid=pid,
                proc_start=proc_start,
                gesture_id=gesture_id,
                started_at_ms=started_at_ms,
                surface=surface,
                path=entry_path,
            )
            prev_attach = attaches_by_pid.get(pid)
            if prev_attach is None or (attach.started_at_ms, attach.gesture_id) >= (
                prev_attach.started_at_ms,
                prev_attach.gesture_id,
            ):
                attaches_by_pid[pid] = attach

    return ClaudeBgSnapshot(
        config_dir=config_dir,
        interactive_by_target=interactive_by_target,
        interactive_by_pane=interactive_by_pane,
        interactive_by_pid=interactive_by_pid,
        workers_by_job=workers_by_job,
        workers_by_session=workers_by_session,
        attaches_by_pid=attaches_by_pid,
        spare_job_ids=frozenset(spare_ids),
        roster_jobs=roster_jobs,
        live_roster_worker_pids=live_roster_worker_pids,
        interactive_candidates_by_target=interactive_candidates_by_target,
        interactive_candidates_by_pane=interactive_candidates_by_pane,
    )


def _strip_ansi(text: str) -> str:
    if "\x1b" not in text:
        return text
    return _ANSI_ESCAPE_RE.sub("", text)


def _is_pure_horizontal_rule(line: str) -> bool:
    stripped = line.strip()
    if not stripped or not _PURE_RULE_RE.fullmatch(stripped):
        return False
    rule_chars = stripped.count("─") + stripped.count("━")
    return rule_chars >= 3


def extract_footer_job_id(pane_text: str) -> str:
    """Extract lowercase `bg#<jobId>` strictly below the `❯` closing horizontal rule.

    Never scans the `❯` prompt input lines or chat scrollback above it; returns
    `""` when no `❯` prompt + closing horizontal rule footer region exists.
    """
    if not pane_text:
        return ""
    cleaned = _strip_ansi(pane_text)
    lines = cleaned.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""

    # Locate the bottom-most `❯` prompt line near the bottom of the pane.
    prompt_idx: int | None = None
    scan_floor = max(-1, len(lines) - 26)
    for idx in range(len(lines) - 1, scan_floor, -1):
        if _PROMPT_LINE_RE.match(lines[idx]):
            prompt_idx = idx
            break
    if prompt_idx is None:
        return ""

    # Locate the closing horizontal rule below the `❯` prompt (using the last
    # pure horizontal rule below `❯` so pasted rules inside draft input cannot
    # prematurely terminate the input box).
    closing_rule_idx: int | None = None
    for idx in range(len(lines) - 1, prompt_idx, -1):
        if _is_pure_horizontal_rule(lines[idx]):
            closing_rule_idx = idx
            break
    if closing_rule_idx is None:
        return ""

    footer_non_empty = [line for line in lines[closing_rule_idx + 1 :] if line.strip()]
    for line in reversed(footer_non_empty[-8:]):
        matches = _FOOTER_JOB_ID_RE.findall(line)
        if matches:
            return matches[-1].lower()
    return ""


def _parse_divider_line(line: str) -> str:
    match = _DIVIDER_TITLE_RE.match(line)
    if not match:
        return ""
    left_rule, middle, right_rule = match.groups()
    if len(left_rule) + len(right_rule) < 3:
        return ""
    title = middle.strip()
    if not title or _BOX_ONLY_RE.fullmatch(title):
        return ""
    return title


def extract_divider_title(pane_text: str) -> str:
    """Extract the embedded job title from Claude Code's input divider line above `❯`.

    Scans from bottom up after trimming trailing blank lines:
    1. Prefers the titled divider immediately/closest above the bottom-most `❯`
       prompt line within the bottom 15 lines. Stops if an untitled pure rule is
       encountered directly above `❯` so scrollback rules cannot leak through.
    2. Falls back to the last titled divider in the bottom 15 lines when no
       active `❯` input box border is present.
    """
    if not pane_text:
        return ""
    cleaned = _strip_ansi(pane_text)
    lines = cleaned.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""

    tail = lines[-20:]
    tail_len = len(tail)

    prompt_idx: int | None = None
    for idx in range(tail_len - 1, max(-1, tail_len - 16), -1):
        if _PROMPT_LINE_RE.match(tail[idx]):
            prompt_idx = idx
            break

    if prompt_idx is not None:
        non_empty_checked = 0
        for idx in range(prompt_idx - 1, -1, -1):
            line = tail[idx]
            if not line.strip():
                continue
            title = _parse_divider_line(line)
            if title:
                return title
            if _is_pure_horizontal_rule(line):
                return ""
            if _PROMPT_LINE_RE.match(line):
                break
            non_empty_checked += 1
            if non_empty_checked >= 5:
                break

    for line in reversed(lines[-15:]):
        title = _parse_divider_line(line)
        if title:
            return title
    return ""


def strip_claude_title_prefix(title: str) -> str:
    """Strip leading Claude spinner/star glyphs (e.g. `✳ `, braille spinners)."""
    text = " ".join((title or "").split()).strip()
    if not text:
        return ""
    return _CLAUDE_TITLE_PREFIX_RE.sub("", text).strip()


def is_fleet_or_generic_title(title: str) -> bool:
    """Return True for empty, Fleet list, hostname, or generic Claude/version titles."""
    cleaned = strip_claude_title_prefix(title)
    if not cleaned:
        return True
    low = cleaned.lower()
    if low in _GENERIC_CLAUDE_TITLES:
        return True
    if _CLAUDE_VERSION_RE.fullmatch(cleaned) or _CLAUDE_GENERIC_VERSION_RE.fullmatch(cleaned):
        return True
    if _FLEET_TITLE_RE.search(cleaned):
        return True
    if " " not in low and low.endswith(".local"):
        return True
    try:
        hostname = socket.gethostname().strip().lower()
    except OSError:
        hostname = ""
    if hostname:
        short_host = hostname.split(".", 1)[0]
        if low == hostname or (short_host and low == short_host):
            return True
    return False


def _match_job_ids_by_title(
    snapshot: ClaudeBgSnapshot,
    title: str,
    *,
    allow_ellipsis_prefix: bool = False,
) -> list[str]:
    """Match live non-spare bg jobs by title, including live-roster unreadable workers.

    Including live non-spare jobs present in `live_roster_worker_pids` (even when
    their `sessions/<pid>.json` is transiently unreadable) prevents a duplicate-named
    readable worker from becoming a fake unique match during an in-place JSON rewrite.
    """
    target = title.strip()
    if not target:
        return []

    candidates: list[tuple[str, tuple[str, ...]]] = []
    seen_lower: set[str] = set()

    for worker in snapshot.workers_by_job.values():
        seen_lower.add(worker.job_id.lower())
        w_name = worker.name.strip()
        if w_name:
            candidates.append((worker.job_id, (w_name,)))

    for roster_jid in snapshot.live_roster_worker_pids:
        low = roster_jid.lower()
        if low in seen_lower or _is_spare_job(roster_jid, snapshot.spare_job_ids):
            continue
        seen_lower.add(low)
        names: list[str] = []
        roster_meta = _lookup_roster_job(snapshot, roster_jid)
        roster_name = _clean_str(roster_meta.get("name"))
        if roster_name:
            names.append(roster_name)
        job_doc = _read_job_state_doc(snapshot.config_dir, roster_jid)
        if job_doc is not None:
            state_name = _clean_str(job_doc.get("name"))
            if state_name and state_name not in names:
                names.append(state_name)
        if names:
            candidates.append((roster_jid, tuple(names)))

    exact = [jid for jid, names in candidates if target in names]
    if exact:
        return exact
    if allow_ellipsis_prefix and target.endswith("…"):
        prefix = target[:-1].strip()
        if len(prefix) >= 4:
            return [
                jid
                for jid, names in candidates
                if any(len(n) > len(prefix) and n.startswith(prefix) for n in names)
            ]
    return []


def _extract_previous_binding_fields(
    previous_binding: ClaudeBgBinding | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if previous_binding is None:
        return None
    if isinstance(previous_binding, ClaudeBgBinding):
        return {
            "pane_id": previous_binding.pane_id,
            "fg_pid": previous_binding.fg_pid,
            "fg_proc_start": previous_binding.fg_proc_start,
            "gesture_id": previous_binding.gesture_id,
            "job_id": previous_binding.job_id,
            "session_id": previous_binding.session_id,
            "transcript_path": previous_binding.transcript_path,
            "name": previous_binding.name,
            "cwd": previous_binding.cwd,
        }
    if isinstance(previous_binding, Mapping):
        fg_pid = previous_binding.get("fg_pid")
        return {
            "pane_id": _clean_str(previous_binding.get("pane_id")),
            "fg_pid": fg_pid if type(fg_pid) is int else 0,
            "fg_proc_start": _clean_str(previous_binding.get("fg_proc_start")),
            "gesture_id": _clean_str(previous_binding.get("gesture_id")),
            "job_id": _clean_str(previous_binding.get("job_id")),
            "session_id": _clean_str(previous_binding.get("session_id")),
            "transcript_path": _clean_str(previous_binding.get("transcript_path")),
            "name": _clean_str(previous_binding.get("name")),
            "cwd": _clean_str(previous_binding.get("cwd")),
        }
    return None


def _lookup_tty(
    pid: int,
    process_tty_lookup: Callable[[int], str] | None,
) -> str:
    lookup = default_process_tty if process_tty_lookup is None else process_tty_lookup
    try:
        return _normalize_tty(lookup(pid))
    except (OSError, subprocess.SubprocessError):
        return ""


def _target_interactive_candidates(
    snapshot: ClaudeBgSnapshot,
    *,
    pane_id: str,
    tmux_target: str,
) -> tuple[ClaudeInteractiveSession, ...]:
    candidates = snapshot.interactive_candidates_by_target.get(tmux_target)
    if candidates is None:
        single = snapshot.interactive_by_target.get(tmux_target)
        candidates = (single,) if single is not None else ()
    if pane_id:
        return tuple(c for c in candidates if not c.pane_id or c.pane_id == pane_id)
    return candidates


def _pane_interactive_candidates(
    snapshot: ClaudeBgSnapshot,
    *,
    pane_id: str,
) -> tuple[ClaudeInteractiveSession, ...]:
    candidates = snapshot.interactive_candidates_by_pane.get(pane_id)
    if candidates is None:
        single = snapshot.interactive_by_pane.get(pane_id)
        candidates = (single,) if single is not None else ()
    return candidates


def _match_interactive_candidates(
    snapshot: ClaudeBgSnapshot,
    candidates: Iterable[ClaudeInteractiveSession],
    *,
    expected_tty: str,
    process_tty_lookup: Callable[[int], str] | None,
    checked_pids: set[int],
) -> tuple[ClaudeInteractiveSession | None, ClaudeAttachEntry | None]:
    for fg in candidates:
        if fg.pid in checked_pids:
            continue
        checked_pids.add(fg.pid)
        attach = snapshot.attaches_by_pid.get(fg.pid)
        if attach is None:
            continue
        if attach.proc_start and fg.proc_start and not _proc_starts_match(attach.proc_start, fg.proc_start):
            continue
        if expected_tty:
            fg_tty = _normalize_tty(fg.tty)
            if not fg_tty:
                fg_tty = _lookup_tty(fg.pid, process_tty_lookup)
            if not fg_tty or fg_tty != expected_tty:
                continue
        return (fg, attach)
    return (None, None)


def find_pane_bg_attach(
    snapshot: ClaudeBgSnapshot,
    *,
    pane_id: str,
    tmux_target: str = "",
    pane_tty: str = "",
    process_tty_lookup: Callable[[int], str] | None = None,
) -> tuple[ClaudeInteractiveSession | None, ClaudeAttachEntry | None]:
    """Locate an active bg attach entry for a tmux pane.

    Resolution steps:
    1. Match interactive sessions by `tmux_target` (or by `pane_id` when
       `tmux_target` is empty), enforcing strict TTY match when `pane_tty` is given.
    2. If `tmux_target` missed (e.g. pane moved via `join-pane`/`break-pane` or
       session renamed via `rename-session`) and both `pane_id` and `pane_tty`
       are provided, check `interactive_candidates_by_pane[pane_id]` requiring
       exact normalized `fg_tty == expected_tty` (kernel-unique across tmux servers).
    3. Direct `claude attach <job>` fallback: scan live attach-journal entries
       not already bound to a different `pane_id`, requiring exact TTY match.

    Never shells out for unattached panes.
    """
    expected_tty = _normalize_tty(pane_tty)
    checked_pids: set[int] = set()

    # Step 1: exact `tmux_target` (or `pane_id` when no `tmux_target` was given).
    if tmux_target:
        step1_candidates = _target_interactive_candidates(
            snapshot,
            pane_id=pane_id,
            tmux_target=tmux_target,
        )
    elif pane_id:
        step1_candidates = _pane_interactive_candidates(snapshot, pane_id=pane_id)
    else:
        step1_candidates = ()

    fg, attach = _match_interactive_candidates(
        snapshot,
        step1_candidates,
        expected_tty=expected_tty,
        process_tty_lookup=process_tty_lookup,
        checked_pids=checked_pids,
    )
    if attach is not None:
        return (fg, attach)

    # Step 2: moved-window / renamed-session fallback by immutable `pane_id`,
    # gated strictly on non-empty kernel-unique `pane_tty` match.
    if tmux_target and pane_id and expected_tty:
        step2_candidates = _pane_interactive_candidates(snapshot, pane_id=pane_id)
        fg, attach = _match_interactive_candidates(
            snapshot,
            step2_candidates,
            expected_tty=expected_tty,
            process_tty_lookup=process_tty_lookup,
            checked_pids=checked_pids,
        )
        if attach is not None:
            return (fg, attach)

    # Step 3: direct `claude attach <job>` (or interactive session without pane_id)
    # matched strictly by normalized TTY.
    if expected_tty and snapshot.attaches_by_pid:
        ordered_attaches = sorted(
            snapshot.attaches_by_pid.values(),
            key=lambda a: (a.started_at_ms, a.gesture_id),
            reverse=True,
        )
        for candidate_attach in ordered_attaches:
            if candidate_attach.pid in checked_pids:
                continue
            known_fg = snapshot.interactive_by_pid.get(candidate_attach.pid)
            if known_fg is not None:
                if known_fg.pane_id and pane_id and known_fg.pane_id != pane_id:
                    continue
                if (
                    candidate_attach.proc_start
                    and known_fg.proc_start
                    and not _proc_starts_match(candidate_attach.proc_start, known_fg.proc_start)
                ):
                    continue
                attach_tty = _normalize_tty(known_fg.tty) or _lookup_tty(
                    candidate_attach.pid, process_tty_lookup
                )
                if attach_tty and attach_tty == expected_tty:
                    return (known_fg, candidate_attach)
                continue
            attach_tty = _lookup_tty(candidate_attach.pid, process_tty_lookup)
            if attach_tty and attach_tty == expected_tty:
                return (None, candidate_attach)

    return (None, None)


def _build_binding(
    snapshot: ClaudeBgSnapshot,
    *,
    pane_id: str,
    fg: ClaudeInteractiveSession | None,
    attach: ClaudeAttachEntry,
    job_id: str,
    match_source: str,
    prev_fields: Mapping[str, Any] | None = None,
) -> ClaudeBgBinding:
    worker = _lookup_worker_by_job(snapshot, job_id)
    canonical_job_id = worker.job_id if worker is not None else job_id
    roster_meta = _lookup_roster_job(snapshot, canonical_job_id)

    session_id = worker.session_id if worker is not None else ""
    transcript_path = worker.transcript_path if worker is not None else ""
    name = worker.name if worker is not None else ""
    cwd = worker.cwd if worker is not None else ""

    if not (session_id and transcript_path and name and cwd):
        job_doc = _read_job_state_doc(snapshot.config_dir, canonical_job_id) or {}
        if not session_id:
            session_id = _clean_str(job_doc.get("sessionId")) or _clean_str(
                roster_meta.get("session_id")
            )
        if not transcript_path:
            transcript_path = (
                _clean_str(job_doc.get("linkScanPath"))
                or _clean_str(job_doc.get("transcriptPath"))
                or _clean_str(roster_meta.get("transcript_path"))
            )
        if not name:
            name = _clean_str(job_doc.get("name")) or _clean_str(roster_meta.get("name"))
        if not cwd:
            cwd = _clean_str(job_doc.get("cwd")) or _clean_str(roster_meta.get("cwd"))

    if prev_fields is not None:
        if not session_id:
            session_id = _clean_str(prev_fields.get("session_id"))
        if not transcript_path:
            transcript_path = _clean_str(prev_fields.get("transcript_path"))
        if not name:
            name = _clean_str(prev_fields.get("name"))
        if not cwd:
            cwd = _clean_str(prev_fields.get("cwd"))

    fg_pid = fg.pid if fg is not None else attach.pid
    fg_proc_start = (fg.proc_start if fg is not None and fg.proc_start else attach.proc_start)
    resolved_pane_id = pane_id or (fg.pane_id if fg is not None else "")

    return ClaudeBgBinding(
        pane_id=resolved_pane_id,
        fg_pid=fg_pid,
        fg_proc_start=fg_proc_start,
        gesture_id=attach.gesture_id,
        job_id=canonical_job_id,
        match_source=match_source,
        worker=worker,
        session_id=session_id,
        transcript_path=transcript_path,
        name=name,
        cwd=cwd,
    )


def resolve_pane_bg_binding(
    snapshot: ClaudeBgSnapshot,
    *,
    pane_id: str,
    tmux_target: str = "",
    pane_tty: str = "",
    pane_title: str = "",
    capture_pane: Callable[[str], str] | None = None,
    previous_binding: ClaudeBgBinding | Mapping[str, Any] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
) -> ClaudeBgBinding | None:
    """Resolve which background job a tmux pane is actively attached to, if any.

    Priority order:
    1. `footer_marker`: exact `bg#<jobId>` strictly below the `❯` closing rule.
    2. `same_gesture`: continuity on the same `(gesture_id, fg_pid)` (within a
       single gesture the bound job cannot change without an explicit footer
       marker, preventing duplicate-named peers from hijacking if B exits or
       has transiently unreadable JSON, or if a modal hides the divider).
    3. `divider_title`: input divider title above `❯` matching a unique live worker.
    4. `pane_title`: non-generic `pane_title` matching a unique live worker (only
       when divider did not match multiple live workers and not matching a prior
       gesture's stale job/name).

    Never calls `capture_pane` for unattached panes and never uses `parkedJobId`
    or single-worker guessing as a fallback.
    """
    fg, attach = find_pane_bg_attach(
        snapshot,
        pane_id=pane_id,
        tmux_target=tmux_target,
        pane_tty=pane_tty,
        process_tty_lookup=process_tty_lookup,
    )
    if attach is None:
        return None

    fg_pid = fg.pid if fg is not None else attach.pid
    fg_proc_start = (fg.proc_start if fg is not None and fg.proc_start else attach.proc_start)
    resolved_pane_id = pane_id or (fg.pane_id if fg is not None else "")

    # Lazy pane capture: only invoked once active attachment is verified.
    pane_text = ""
    if capture_pane is not None:
        try:
            captured = capture_pane(resolved_pane_id)
            pane_text = captured if isinstance(captured, str) else ""
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pane_text = ""

    # Priority 1: Exact footer marker `bg#<jobId>` strictly below `❯` closing rule.
    footer_id = extract_footer_job_id(pane_text)
    if footer_id and not _is_spare_job(footer_id, snapshot.spare_job_ids):
        worker = _lookup_worker_by_job(snapshot, footer_id)
        if worker is not None or _read_job_state_doc(snapshot.config_dir, footer_id) is not None:
            return _build_binding(
                snapshot,
                pane_id=resolved_pane_id,
                fg=fg,
                attach=attach,
                job_id=worker.job_id if worker is not None else footer_id,
                match_source="footer_marker",
            )

    # Priority 2: Same-gesture continuity (within the same `gesture_id` + `fg_pid`,
    # the attached job cannot change without a new gesture or explicit footer marker).
    prev_fields = _extract_previous_binding_fields(previous_binding)
    if prev_fields is not None:
        prev_gesture = prev_fields["gesture_id"]
        prev_job_id = prev_fields["job_id"]
        prev_fg_pid = prev_fields["fg_pid"]
        prev_proc_start = prev_fields["fg_proc_start"]
        prev_pane_id = prev_fields["pane_id"]
        if (
            prev_gesture
            and prev_gesture == attach.gesture_id
            and prev_job_id
            and not _is_spare_job(prev_job_id, snapshot.spare_job_ids)
            and prev_fg_pid == fg_pid
            and (not prev_pane_id or not resolved_pane_id or prev_pane_id == resolved_pane_id)
            and (
                not prev_proc_start
                or not fg_proc_start
                or _proc_starts_match(prev_proc_start, fg_proc_start)
            )
        ):
            return _build_binding(
                snapshot,
                pane_id=resolved_pane_id,
                fg=fg,
                attach=attach,
                job_id=prev_job_id,
                match_source="same_gesture",
                prev_fields=prev_fields,
            )

    # Priority 3: Input divider title above `❯` matching a unique live worker
    # (including live-roster unreadable workers so duplicate names stay ambiguous).
    divider_title = extract_divider_title(pane_text)
    divider_matches: list[str] = []
    if divider_title:
        divider_matches = _match_job_ids_by_title(
            snapshot,
            divider_title,
            allow_ellipsis_prefix=True,
        )
        if len(divider_matches) == 1:
            return _build_binding(
                snapshot,
                pane_id=resolved_pane_id,
                fg=fg,
                attach=attach,
                job_id=divider_matches[0],
                match_source="divider_title",
            )

    # Priority 4: Non-generic tmux `pane_title` corroboration (only when divider
    # did not match multiple live workers, no same-gesture binding applied, and
    # a new gesture is not being rebound to the previous gesture's stale job).
    if len(divider_matches) <= 1 and not is_fleet_or_generic_title(pane_title):
        cleaned_title = strip_claude_title_prefix(pane_title)
        title_matches = _match_job_ids_by_title(snapshot, cleaned_title)
        if len(title_matches) == 1:
            matched_job_id = title_matches[0]
            gesture_changed = bool(
                prev_fields is not None
                and prev_fields["gesture_id"]
                and prev_fields["gesture_id"] != attach.gesture_id
            )
            if gesture_changed and prev_fields is not None:
                prev_job_id = prev_fields["job_id"]
                prev_name = prev_fields["name"]
                if (prev_job_id and matched_job_id.lower() == prev_job_id.lower()) or (
                    prev_name and cleaned_title == prev_name.strip()
                ):
                    return None
            return _build_binding(
                snapshot,
                pane_id=resolved_pane_id,
                fg=fg,
                attach=attach,
                job_id=matched_job_id,
                match_source="pane_title",
            )

    return None


def _invoke_cli_fallback(cli_fallback: Callable[..., Any], job_id: str) -> Any:
    try:
        sig = inspect.signature(cli_fallback)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (TypeError, ValueError):
        return cli_fallback(job_id)
    if has_varargs or params:
        return cli_fallback(job_id)
    return cli_fallback()


def _state_from_cli_fallback(
    raw: Any,
    job_id: str,
    *,
    live_worker_pid: int | None = None,
) -> ClaudeBgState | None:
    if isinstance(raw, ClaudeBgState):
        if raw.worker_pid is None and raw.state == "idle" and live_worker_pid is not None:
            return ClaudeBgState(
                "unknown", False, "claude_bg_worker_unreadable", job_id, live_worker_pid, 0
            )
        return raw
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None

    entries: list[Mapping[str, Any]] = []
    if isinstance(raw, list):
        entries = [item for item in raw if isinstance(item, Mapping)]
    elif isinstance(raw, Mapping):
        for list_key in ("agents", "jobs", "workers"):
            nested = raw.get(list_key)
            if isinstance(nested, list):
                entries = [item for item in nested if isinstance(item, Mapping)]
                break
        if not entries:
            entries = [raw]

    target_low = job_id.lower()
    matched: Mapping[str, Any] | None = None
    for item in entries:
        item_id = _clean_str(item.get("id") or item.get("jobId") or item.get("job_id"))
        if item_id and item_id.lower() != target_low:
            continue
        item_kind = _clean_str(item.get("kind")).lower()
        if item_kind and item_kind not in {"background", "bg"}:
            continue
        if item_id or len(entries) == 1:
            matched = item
            break

    if matched is None:
        return None

    pid = matched.get("pid")
    live_pid = pid if type(pid) is int and pid > 0 else None
    status = _clean_str(matched.get("status")).lower()
    updated_at = _coerce_int(
        matched.get("statusUpdatedAt"),
        _coerce_int(matched.get("updatedAt"), 0),
    )

    if live_pid is not None and status:
        if status == "busy":
            return ClaudeBgState("busy", False, "claude_bg_busy", job_id, live_pid, updated_at)
        if status == "waiting":
            return ClaudeBgState("busy", True, "claude_bg_waiting", job_id, live_pid, updated_at)
        if status == "idle":
            return ClaudeBgState("idle", False, "claude_bg_idle", job_id, live_pid, updated_at)
        return ClaudeBgState("unknown", False, "claude_bg_unknown_status", job_id, live_pid, updated_at)

    # CRITICAL: If a worker PID is still alive (via CLI, roster.json, or caller's
    # expected_worker_pid), never allow a pid-less CLI fallback entry (e.g.
    # `state="done"` when sessions/<pid>.json was transiently unreadable) to
    # override the live worker to `idle / claude_bg_worker_exited`.
    effective_live_pid = live_pid if live_pid is not None else live_worker_pid
    if effective_live_pid is not None:
        return ClaudeBgState(
            "unknown",
            False,
            "claude_bg_worker_unreadable",
            job_id,
            effective_live_pid,
            0,
        )

    # Dead/exited; NEVER map `state == "blocked"` to waiting.
    return ClaudeBgState("idle", False, "claude_bg_worker_exited", job_id, None, 0)


def resolve_bg_job_state(
    snapshot: ClaudeBgSnapshot,
    job_id: str,
    *,
    cli_fallback: Callable[..., Any] | None = None,
    expected_worker_pid: int | None = None,
    process_exists: Callable[[int], bool] | None = None,
) -> ClaudeBgState:
    """Resolve authoritative activity/waiting state for a Claude background job.

    Live worker `status` is the primary truth (`busy`, `waiting`, `idle`).
    If the worker JSON is transiently unreadable while the worker PID is still
    alive (via `roster.json` `replPid` or `expected_worker_pid`), returns
    `state="unknown"` (`claude_bg_worker_unreadable`) rather than `"idle"`.
    `jobs/<job_id>/state.json` `state == "blocked"` is never mapped to `waiting=True`.
    """
    cleaned_job_id = _clean_str(job_id)
    if not cleaned_job_id:
        return ClaudeBgState("unknown", False, "claude_bg_missing_job", "", None, 0)
    if _is_spare_job(cleaned_job_id, snapshot.spare_job_ids):
        return ClaudeBgState("unknown", False, "claude_bg_spare_job", cleaned_job_id, None, 0)

    roster_live_pid = _lookup_live_roster_pid(snapshot, cleaned_job_id)
    worker = _lookup_worker_by_job(snapshot, cleaned_job_id)
    if worker is not None:
        if roster_live_pid is not None and roster_live_pid != worker.pid:
            return ClaudeBgState(
                "unknown",
                False,
                "claude_bg_worker_unreadable",
                worker.job_id,
                roster_live_pid,
                0,
            )
        status = worker.status.strip().lower()
        if status == "busy":
            return ClaudeBgState(
                "busy", False, "claude_bg_busy", worker.job_id, worker.pid, worker.status_updated_at
            )
        if status == "waiting":
            return ClaudeBgState(
                "busy", True, "claude_bg_waiting", worker.job_id, worker.pid, worker.status_updated_at
            )
        if status == "idle":
            return ClaudeBgState(
                "idle", False, "claude_bg_idle", worker.job_id, worker.pid, worker.status_updated_at
            )
        return ClaudeBgState(
            "unknown",
            False,
            "claude_bg_unknown_status",
            worker.job_id,
            worker.pid,
            worker.status_updated_at,
        )

    live_pid = roster_live_pid
    if live_pid is None and type(expected_worker_pid) is int and expected_worker_pid > 0:
        is_alive = _default_process_exists if process_exists is None else process_exists
        if is_alive(expected_worker_pid):
            live_pid = expected_worker_pid

    if cli_fallback is not None:
        try:
            fallback_result = _invoke_cli_fallback(cli_fallback, cleaned_job_id)
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            fallback_result = None
        resolved = _state_from_cli_fallback(
            fallback_result,
            cleaned_job_id,
            live_worker_pid=live_pid,
        )
        if resolved is not None:
            return resolved

    if live_pid is not None:
        return ClaudeBgState(
            "unknown", False, "claude_bg_worker_unreadable", cleaned_job_id, live_pid, 0
        )

    # No live worker PID in sessions/, roster.json, or expected_worker_pid.
    _ = _read_job_state_doc(snapshot.config_dir, cleaned_job_id)
    return ClaudeBgState("idle", False, "claude_bg_worker_exited", cleaned_job_id, None, 0)


def job_id_from_hook(
    payload: Mapping[str, Any] | None,
    environment: Mapping[str, str] | None = None,
    snapshot: ClaudeBgSnapshot | None = None,
) -> str:
    """Resolve a non-spare background job id from a Claude hook payload + environment."""
    env = os.environ if environment is None else environment
    config_dir = snapshot.config_dir if snapshot is not None else claude_config_dir(env)

    spare_ids: set[str] | frozenset[str]
    roster_jobs: dict[str, dict[str, Any]]
    if snapshot is not None:
        spare_ids = snapshot.spare_job_ids
        roster_jobs = snapshot.roster_jobs
    else:
        spare_ids, roster_jobs = _read_roster(config_dir)

    raw_job_dir = _clean_str(env.get("CLAUDE_JOB_DIR"))
    if raw_job_dir:
        candidate = Path(raw_job_dir.rstrip("/\\")).name
        if _is_safe_job_id(candidate):
            if _is_spare_job(candidate, spare_ids):
                return ""
            return candidate

    if not isinstance(payload, Mapping):
        return ""
    session_id = _clean_str(payload.get("session_id")) or _clean_str(payload.get("sessionId"))
    if not session_id:
        return ""

    if snapshot is not None:
        worker = snapshot.workers_by_session.get(session_id)
        if worker is not None and not _is_spare_job(worker.job_id, spare_ids):
            return worker.job_id

    for job_id, meta in roster_jobs.items():
        if meta.get("session_id") == session_id and not _is_spare_job(job_id, spare_ids):
            return job_id

    prefix_match = _HEX8_PREFIX_RE.match(session_id)
    if prefix_match:
        short = prefix_match.group(1).lower()
        if not _is_spare_job(short, spare_ids):
            job_dir = config_dir / "jobs" / short
            try:
                if job_dir.is_dir():
                    return short
            except OSError:
                pass

    return ""


def _extract_pane_fields(pane: Any) -> tuple[str, str, str, str]:
    if not isinstance(pane, Mapping) and hasattr(pane, "pane"):
        pane = pane.pane
    if isinstance(pane, Mapping):
        pane_id = _clean_str(pane.get("pane_id") or pane.get("id"))
        tmux_target = _clean_str(
            pane.get("tmux_target") or pane.get("claude_target") or pane.get("target")
        )
        pane_tty = _clean_str(pane.get("pane_tty") or pane.get("tty"))
        pane_title = _clean_str(pane.get("pane_title") or pane.get("title"))
        return pane_id, tmux_target, pane_tty, pane_title
    pane_id = _clean_str(getattr(pane, "pane_id", ""))
    tmux_target = _clean_str(
        getattr(pane, "tmux_target", "")
        or getattr(pane, "claude_target", "")
        or getattr(pane, "target", "")
    )
    pane_tty = _clean_str(getattr(pane, "pane_tty", "") or getattr(pane, "tty", ""))
    pane_title = _clean_str(getattr(pane, "pane_title", "") or getattr(pane, "title", ""))
    return pane_id, tmux_target, pane_tty, pane_title


def find_attached_panes_for_job(
    snapshot: ClaudeBgSnapshot,
    job_id: str,
    panes: Iterable[Any],
    *,
    capture_pane: Callable[[str], str] | None = None,
    previous_bindings: Mapping[str, ClaudeBgBinding | Mapping[str, Any]] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
) -> list[ClaudeBgBinding]:
    """Return all live candidate panes currently attached to `job_id` (1-to-many)."""
    target_job_id = _clean_str(job_id)
    if not target_job_id or _is_spare_job(target_job_id, snapshot.spare_job_ids):
        return []
    target_low = target_job_id.lower()

    results: list[ClaudeBgBinding] = []
    seen_panes: set[str] = set()
    for pane in panes:
        pane_id, tmux_target, pane_tty, pane_title = _extract_pane_fields(pane)
        if not pane_id and not tmux_target:
            continue
        prev: ClaudeBgBinding | Mapping[str, Any] | None = None
        if previous_bindings is not None:
            if pane_id and pane_id in previous_bindings:
                prev = previous_bindings[pane_id]
            elif tmux_target and tmux_target in previous_bindings:
                prev = previous_bindings[tmux_target]
        binding = resolve_pane_bg_binding(
            snapshot,
            pane_id=pane_id,
            tmux_target=tmux_target,
            pane_tty=pane_tty,
            pane_title=pane_title,
            capture_pane=capture_pane,
            previous_binding=prev,
            process_tty_lookup=process_tty_lookup,
        )
        if binding is None:
            continue
        if binding.job_id == target_job_id or binding.job_id.lower() == target_low:
            if binding.pane_id not in seen_panes:
                seen_panes.add(binding.pane_id)
                results.append(binding)
    return results

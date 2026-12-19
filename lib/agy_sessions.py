"""Antigravity's pane-local runtime, lifecycle and exact recovery identity.

The CLI's statusLine callback is the authoritative selected-session interface.
Hooks enrich that state; a model invocation or a Stop alone is not completion.
Only the foreground CLI process may publish status, and hooks must match its
selected conversation. Readers verify PID lifetime, TTY and tmux incarnation.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sqlite3
import subprocess
import sys
import time
import uuid
from urllib.parse import unquote, urlparse

from agy_catalog import (
    FIXED_VARIANT_SUFFIX,
    load_cached_catalog_memoized,
    model_encodes_effort,
)

SID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MODES = {"auto", "plan", "accept-edits"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
ROUTES = {"plan", "gcp"}
AGY_RECOVERY_FIELDS = ("agy_home", "agy_model", "agy_effort", "agy_mode", "agy_agent", "agy_route")


def state_dir(environment=None) -> Path:
    env = os.environ if environment is None else environment
    data = Path(env.get("XDG_DATA_HOME") or Path(env.get("HOME", str(Path.home()))) / ".local/share")
    return Path(env.get("AIPANE_STATE_DIR") or data / "aipane") / "agy"


def cli_home(environment=None) -> Path:
    env = os.environ if environment is None else environment
    return Path(env.get("HOME", str(Path.home()))) / ".gemini/antigravity-cli"


def process_info(pid: int) -> dict | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid=", "-o", "ppid=", "-o", "lstart=",
             "-o", "tty=", "-o", "stat=", "-o", "command="],
            capture_output=True, text=True, timeout=2, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
        fields = result.stdout.strip().split(None, 9)
        if result.returncode or len(fields) != 10:
            return None
        args = shlex.split(fields[9])
        return {"pid": int(fields[0]), "ppid": int(fields[1]),
                "started_at": datetime.strptime(" ".join(fields[2:7]), "%a %b %d %H:%M:%S %Y").timestamp(),
                "tty": fields[7].removeprefix("/dev/"), "foreground": "+" in fields[8],
                "executable": Path(args[0]).name if args else ""}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def producer_process(reader=process_info) -> dict | None:
    pid = os.getppid()
    for _ in range(12):
        current = reader(pid)
        if not current:
            return None
        if current["executable"] == "agy":
            return current
        pid = current["ppid"]
        if pid <= 1:
            break
    return None


def runtime_path(pane: str, socket: str, server: str, environment=None) -> Path:
    key = hashlib.sha256(f"{socket}\0{server}\0{pane}".encode()).hexdigest()
    return state_dir(environment) / "runtime" / f"{key}.json"


def _read(path: Path) -> dict | None:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > 65536):
            return None
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _write(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    try:
        with temporary.open("x") as stream:
            temporary.chmod(0o600)
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def runtime_lock(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as stream:
        os.chmod(stream.name, 0o600)
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def status_phase(payload: dict) -> str:
    tasks = payload.get("task_count", 0)
    agents = payload.get("subagents", [])
    if (type(tasks) is not int or tasks < 0 or not isinstance(agents, list)
            or any(not isinstance(item, dict) for item in agents)):
        return "unknown"
    if any(item.get("status") == "running" for item in agents):
        return "busy"
    phase = payload.get("agent_state")
    if phase in {"working", "tool_use"} or payload.get("tool_confirmation_pending") is True:
        return "busy"
    if phase == "reviewing":
        queued = payload.get("pending_input_count", 0)
        if type(queued) is not int or queued < 0:
            return "unknown"
        return "busy" if queued else "reviewing"
    return "idle" if phase in {"idle", "error"} else "unknown"


def turn_activity(phase: str, stop: dict, *, active: bool) -> str:
    if phase == "reviewing":
        # Opening a conversation can display its artifacts without starting a turn.
        if stop:
            phase = "idle" if stop.get("fullyIdle") is True else "busy"
        else:
            phase = "busy" if active else "idle"
    if phase == "idle" and stop.get("continuationActive"):
        return "busy"
    return phase


def final_reply_predates_process(transcript: Path, started_at: float) -> bool:
    """Corroborate a passive review when upgrading an ambiguous old busy record."""
    try:
        with transcript.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            limit = 65536
            stream.seek(max(0, size - limit))
            if size > limit:
                stream.readline(limit)  # Discard an incomplete first line.
            lines = stream.read(limit).splitlines()
            if not lines or os.fstat(stream.fileno()).st_mtime >= started_at:
                return False
        step = json.loads(lines[-1])
    except (OSError, ValueError):
        return False
    return (isinstance(step, dict) and step.get("source") == "MODEL"
            and step.get("type") == "PLANNER_RESPONSE" and step.get("status") == "DONE"
            and isinstance(step.get("content"), str) and bool(step["content"].strip())
            and not step.get("tool_calls") and not step.get("truncated_fields"))


def question_key(payload: dict) -> str:
    tool = payload.get("toolCall")
    if not isinstance(tool, dict) or tool.get("name") != "ask_question":
        return ""
    key = tool.get("id") or payload.get("stepId")
    if not key and type(payload.get("stepIdx")) is int:
        key = str(payload["stepIdx"])
    return key if isinstance(key, str) else ""


def update_question_wait(record: dict, event: str, key: str) -> None:
    if not key:
        return
    pending = set(record.get("waiting_questions", ()))
    if event == "PreToolUse":
        pending.add(key)
    elif event == "PostToolUse":
        pending.discard(key)
    if pending:
        record["waiting_questions"] = sorted(pending)
    else:
        record.pop("waiting_questions", None)


def completion_ready(record: dict) -> bool:
    stop = record.get("stop")
    return (record.get("state") == "idle" and not record.get("has_background_tasks")
            and bool(stop) and not stop.get("continuationActive"))


def current_session(*, pane_id: str, socket_path: str, server_pid: str,
                    pane_tty: str, environment=None, reader=process_info) -> dict | None:
    record = _read(runtime_path(pane_id, socket_path, server_pid, environment))
    if not record or record.get("version") != 1:
        return None
    process = reader(record.get("pid", 0))
    if (not process or process.get("executable") != "agy" or not process.get("foreground")
            or process.get("pid") != record.get("pid")
            or process.get("started_at") != record.get("started_at")
            or process.get("tty") != pane_tty.removeprefix("/dev/")
            or record.get("pane") != pane_id or record.get("socket") != socket_path
            or record.get("server") != server_pid
            or record.get("state") not in {"busy", "idle", "unknown"}
            or not isinstance(record.get("cwd"), str) or not os.path.isabs(record["cwd"])
            or not isinstance(record.get("session_id"), str)
            or (record["session_id"] and not SID.fullmatch(record["session_id"]))):
        return None
    return record


def presence_lock_held(sid: str, home: Path) -> bool | None:
    """Probe Antigravity's native OS flock on presence/<sid>.lock without mutating it.

    Returns False if unlocked or absent, True if held by a live process,
    or None if the lock state cannot be safely determined.
    """
    if not SID.fullmatch(sid):
        return None
    lock_path = home / "presence" / f"{sid}.lock"
    if not lock_path.exists():
        return False
    try:
        with lock_path.open("rb") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            try:
                return False
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _wal_has_bytes(database: Path) -> bool:
    wal = database.with_name(database.name + "-wal")
    try:
        return wal.is_file() and wal.stat().st_size > 0
    except OSError:
        return True


def _query_sqlite_state(uri: str, sid: str) -> str:
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as connection:
        has_steps = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='steps' LIMIT 1"
        ).fetchone()
        if has_steps is None:
            return "incomplete_shell"
        if connection.execute("SELECT 1 FROM steps LIMIT 1").fetchone() is None:
            return "empty_shell"
        has_meta = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trajectory_meta' LIMIT 1"
        ).fetchone()
        if (has_meta is None
                or connection.execute("SELECT 1 FROM trajectory_meta WHERE cascade_id=? LIMIT 1", (sid,)).fetchone() is None):
            return "mismatched_meta"
        return "valid"


def _inspect_sqlite_db(database: Path, sid: str) -> str:
    """Inspect a trajectory SQLite file with WAL consistency and zero side-files on clean DBs."""
    try:
        if not database.is_file():
            return "missing"
        db_size = database.stat().st_size
    except OSError:
        return "busy_or_unreadable"

    wal_nonempty = _wal_has_bytes(database)
    if db_size == 0 and not wal_nonempty:
        return "empty_shell"

    try:
        if wal_nonempty:
            return _query_sqlite_state(database.as_uri() + "?mode=ro", sid)
        # Cleanly closed WAL DBs have no non-empty -wal; immutable=1 prevents
        # SQLite from creating -shm/-wal side-files or acquiring reader locks.
        state = _query_sqlite_state(database.as_uri() + "?mode=ro&immutable=1", sid)
        if _wal_has_bytes(database):
            return _query_sqlite_state(database.as_uri() + "?mode=ro", sid)
        return state
    except (sqlite3.Error, OSError):
        return "busy_or_unreadable"


def inspect_conversation_storage(sid: str, home: Path) -> dict:
    """Classify local storage for an Antigravity CLI conversation ID."""
    conversations = home / "conversations"
    database = conversations / f"{sid}.db"
    proto = conversations / f"{sid}.pb"
    try:
        pb_size = proto.stat().st_size if proto.is_file() else 0
    except OSError:
        pb_size = 0
    db_state = _inspect_sqlite_db(database, sid)
    if db_state == "valid":
        kind = "sqlite"
    elif db_state == "missing" and pb_size > 0:
        kind = "proto"
    elif db_state in {"empty_shell", "incomplete_shell"} and pb_size > 0:
        kind = "shadowed_proto"
    elif db_state in {"empty_shell", "incomplete_shell"}:
        kind = "empty_db_only"
    elif db_state == "busy_or_unreadable":
        kind = "unreadable"
    else:
        kind = "none"
    return {
        "sid": sid,
        "kind": kind,
        "db_state": db_state,
        "db_path": database,
        "pb_path": proto,
        "pb_size": pb_size,
    }


def quarantine_shadowed_db(sid: str, home: Path, environment=None) -> dict | None:
    """Move an empty/incomplete .db shell into backups when it shadows a non-empty .pb.

    Strictly conservative: requires unlocked native presence flock, zero active
    aipane session writers, WAL-consistent empty/incomplete DB confirmation, and
    a non-empty sibling .pb. Moves the main .db first via rename and never deletes.
    """
    if not SID.fullmatch(sid):
        return None
    storage = inspect_conversation_storage(sid, home)
    if storage["kind"] != "shadowed_proto":
        return None
    if presence_lock_held(sid, home) is not False:
        return None
    homes = {str(home)}
    try:
        homes.add(str(home.resolve()))
    except OSError:
        pass
    for candidate_home in homes:
        if session_writers(sid, candidate_home, environment):
            return None
    # Re-verify storage state immediately before rename to narrow TOCTOU.
    storage = inspect_conversation_storage(sid, home)
    if storage["kind"] != "shadowed_proto":
        return None

    db_path: Path = storage["db_path"]
    backups_root = home / "backups" / "orphaned-db"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = backups_root / f"{stamp}-{sid}"
    if backup_dir.exists():
        backup_dir = backups_root / f"{stamp}-{sid}-{uuid.uuid4().hex[:6]}"
    backups_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    moved: list[str] = []
    try:
        # Move main .db first: it is the sole file that makes agy pick Store 1 over .pb.
        db_path.replace(backup_dir / db_path.name)
        moved.append(db_path.name)
    except FileNotFoundError:
        try:
            backup_dir.rmdir()
        except OSError:
            pass
        return None

    for suffix in ("-wal", "-shm"):
        companion = db_path.with_name(db_path.name + suffix)
        try:
            if companion.exists():
                companion.replace(backup_dir / companion.name)
                moved.append(companion.name)
        except OSError:
            pass

    transcript = home / "brain" / sid / ".system_generated/logs/transcript.jsonl"
    try:
        has_transcript = transcript.is_file() and transcript.stat().st_size > 0
    except OSError:
        has_transcript = False
    return {
        "sid": sid,
        "backup_dir": str(backup_dir),
        "moved": moved,
        "db_state": storage["db_state"],
        "pb_size": storage["pb_size"],
        "has_transcript": has_transcript,
    }


def uses_agy_launcher(args: list[str]) -> bool:
    if not args:
        return False
    executable = args[0]
    if Path(executable).name == "aipane-agy-launch":
        return True
    candidate = Path(executable).expanduser()
    if not candidate.is_absolute():
        found = shutil.which(executable)
        if not found:
            return False
        candidate = Path(found)
    try:
        if candidate.resolve().name == "aipane-agy-launch":
            return True
        if candidate.is_file() and candidate.stat().st_size <= 4096:
            text = candidate.read_text(encoding="utf-8", errors="ignore")
            if "aipane-agy-launch" in text:
                return True
    except OSError:
        pass
    return False


def conversation_index(home: Path) -> dict:
    """Read the native picker cache once when checking several local trajectories."""
    try:
        data = json.loads((home / "cache/conversation_metadata.json").read_text())
        entries = data.get("conversations") if isinstance(data, dict) else None
        return entries if isinstance(entries, dict) else {}
    except (OSError, ValueError):
        return {}


def session_exists(sid: str, cwd: str, home: Path, *, allow_shadowed: bool = False,
                   conversations: dict | None = None) -> bool:
    if not SID.fullmatch(sid) or not os.path.isabs(cwd):
        return False
    try:
        # The picker merges desktop, cloud and CLI entries. Require local CLI
        # trajectory storage (.db or fallback .pb) plus workspace ownership.
        # Fresh conversations do not appear in the CLI's picker cache until a
        # later cache refresh. Keep the process-verified workspace binding too.
        binding = _read(session_path(sid, home))
        if binding and binding.get("version") == 1 and binding.get("home") == str(home.resolve()):
            bound_cwd = binding.get("cwd")
            if not bound_cwd or Path(bound_cwd).resolve() != Path(cwd).resolve():
                return False
        else:
            if conversations is None:
                conversations = conversation_index(home)
            item = conversations[sid]
            summary = item["summary"]
            if (not isinstance(summary, dict) or item.get("is_internal") is True
                    or summary.get("Internal") is True or summary.get("AppDataDir") != "antigravity-cli"):
                return False
            paths = summary.get("WorkspaceURIs") or summary.get("workspaces") or summary.get("workspacePaths") or []
            if not isinstance(paths, list):
                return False
            paths = [p.get("workspaceFolderAbsoluteUri") or p.get("workspacePath") or p.get("path")
                     if isinstance(p, dict) else p for p in paths]
            normalized = {Path(unquote(urlparse(p).path) if p.startswith("file://") else p).resolve()
                          for p in paths if isinstance(p, str) and p}
            if Path(cwd).resolve() not in normalized:
                return False
        storage = inspect_conversation_storage(sid, home)
        allowed = {"sqlite", "proto", "shadowed_proto"} if allow_shadowed else {"sqlite", "proto"}
        return storage["kind"] in allowed
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return False


def _cached_catalog_for_resume(home: Path, route: str, raw_model: str):
    """Consult the local route catalog only when agy_home matches the active CLI home."""
    try:
        if home.resolve() != cli_home().resolve():
            return None, None
    except OSError:
        return None, None
    routes = [route] if route in ROUTES else ["plan", "gcp"]
    first_catalog = None
    for candidate in routes:
        catalog = load_cached_catalog_memoized(candidate)
        if catalog is None:
            continue
        if first_catalog is None:
            first_catalog = catalog
        variant = catalog.resolve_identifier(raw_model)
        if variant is not None:
            return catalog, variant
    return first_catalog, None


def resume_command(sid: str, cwd: str, metadata: dict, base="agy") -> str:
    home = Path(metadata.get("agy_home") or cli_home())
    args = shlex.split(base)
    if not session_exists(sid, cwd, home, allow_shadowed=uses_agy_launcher(args)):
        raise ValueError("Antigravity session is missing, internal, or belongs to another workspace")
    raw_model = metadata.get("agy_model")
    if raw_model:
        if not isinstance(raw_model, str) or len(raw_model) > 256 or any(ord(c) < 32 for c in raw_model):
            raise ValueError("invalid Antigravity agy_model")
    catalog, variant = (
        _cached_catalog_for_resume(home, str(metadata.get("agy_route") or ""), raw_model)
        if raw_model
        else (None, None)
    )
    resolved_model = variant.slug if variant is not None else raw_model
    for flag, key, allowed in [("--effort", "agy_effort", EFFORTS), ("--mode", "agy_mode", MODES)]:
        value = metadata.get(key)
        if value:
            if value not in allowed:
                raise ValueError(f"invalid Antigravity {key}")
            if key == "agy_effort" and model_encodes_effort(resolved_model, catalog=catalog):
                # Model variants whose selector ID already encodes effort reject --effort.
                continue
            args.extend([flag, value])
    if resolved_model:
        args.extend(["--model", resolved_model])
    agent_value = metadata.get("agy_agent")
    if agent_value:
        if not isinstance(agent_value, str) or len(agent_value) > 256 or any(ord(c) < 32 for c in agent_value):
            raise ValueError("invalid Antigravity agy_agent")
        args.extend(["--agent", agent_value])
    return shlex.join([*args, "--conversation", sid])


def audit_agy_conversations(
    home: Path,
    *,
    log_days: int = 7,
    orphan_min_age_seconds: int = 600,
    now: float | None = None,
    environment=None,
) -> dict:
    """Read-only health audit of Antigravity CLI conversation storage and recent lock logs."""
    current_time = time.time() if now is None else now
    conversations = home / "conversations"
    sids: set[str] = set()
    if conversations.is_dir():
        for suffix in ("*.db", "*.pb"):
            for path in conversations.glob(suffix):
                if SID.fullmatch(path.stem):
                    sids.add(path.stem)

    counts = {
        "sqlite": 0,
        "proto": 0,
        "shadowed": 0,
        "suspected_orphans": 0,
        "unreadable": 0,
        "total": len(sids),
    }
    shadowed: list[dict] = []
    suspected_orphans: list[dict] = []
    homes = {str(home)}
    try:
        homes.add(str(home.resolve()))
    except OSError:
        pass

    for sid in sorted(sids):
        storage = inspect_conversation_storage(sid, home)
        kind = storage["kind"]
        if kind == "sqlite":
            counts["sqlite"] += 1
        elif kind == "proto":
            counts["proto"] += 1
        elif kind == "shadowed_proto":
            counts["shadowed"] += 1
            try:
                db_size = storage["db_path"].stat().st_size
            except OSError:
                db_size = 0
            shadowed.append({
                "sid": sid,
                "db_state": storage["db_state"],
                "db_size": db_size,
                "pb_size": storage["pb_size"],
                "db_path": str(storage["db_path"]),
                "pb_path": str(storage["pb_path"]),
            })
        elif kind == "empty_db_only":
            transcript = home / "brain" / sid / ".system_generated/logs/transcript.jsonl"
            try:
                has_transcript = transcript.is_file() and transcript.stat().st_size > 0
                st = storage["db_path"].stat()
                age = max(0.0, current_time - st.st_mtime)
                db_size = st.st_size
            except OSError:
                continue
            if has_transcript or age < orphan_min_age_seconds:
                continue
            if presence_lock_held(sid, home) is not False:
                continue
            if any(session_writers(sid, candidate_home, environment) for candidate_home in homes):
                continue
            counts["suspected_orphans"] += 1
            suspected_orphans.append({
                "sid": sid,
                "db_state": storage["db_state"],
                "db_size": db_size,
                "age_seconds": int(age),
                "db_path": str(storage["db_path"]),
            })
        elif kind == "unreadable":
            counts["unreadable"] += 1

    log_dir = home / "log"
    cutoff = current_time - max(1, log_days) * 86400
    lock_events = {
        "days": max(1, log_days),
        "scanned_logs": 0,
        "database_locked": 0,
        "another_opener": 0,
        "new_conversations": 0,
    }
    if log_dir.is_dir():
        for log_file in sorted(log_dir.glob("cli-*.log")):
            try:
                if log_file.stat().st_mtime < cutoff:
                    continue
                lock_events["scanned_logs"] += 1
                with log_file.open("r", encoding="utf-8", errors="ignore") as stream:
                    for line in stream:
                        if "Creating new cascade trajectory" in line:
                            lock_events["new_conversations"] += 1
                        elif "failed to create persistent trajectory in store" in line and "database is locked" in line:
                            lock_events["database_locked"] += 1
                        elif "failed to create conversation:" in line and "its database was initialized by another opener" in line:
                            lock_events["another_opener"] += 1
            except OSError:
                continue

    return {
        "counts": counts,
        "shadowed": shadowed,
        "suspected_orphans": suspected_orphans,
        "lock_events": lock_events,
    }


def recovery_metadata(record: dict) -> dict:
    model = record.get("model") or {}
    return {"agy_home": record["agy_home"], "agy_model": model.get("id", ""),
            "agy_effort": model.get("effort", ""), "agy_mode": record.get("cycle_mode", ""),
            **({"agy_agent": record["agent_name"]} if "agent_name" in record else {}),
            "agy_route": record.get("route", "")}


def _same_process(record: dict, process: dict | None) -> bool:
    return bool(process and process.get("pid") == record.get("pid")
                and process.get("started_at") == record.get("started_at")
                and process.get("tty") == record.get("tty"))


def _live_writer(record: dict, reader, *, skip_dead: bool = False) -> bool:
    pid = record.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    if skip_dead:
        # Most entries on disk are historical. Avoid spawning ps for each dead PID.
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            return False
        except PermissionError:
            pass
    process = reader(pid)
    return bool(process and process.get("executable") == "agy" and process.get("foreground")
                and _same_process(record, process))


def _writer_records(sids: set[str], homes: set[str], environment=None):
    """Verify runtime records once per batch, including processes outside tmux."""
    for path in (state_dir(environment) / "runtime").glob("*.json"):
        record = _read(path)
        if (not record or not isinstance(record.get("session_id"), str)
                or record["session_id"] not in sids or not isinstance(record.get("agy_home"), str)
                or record["agy_home"] not in homes):
            continue
        if _live_writer(record, process_info, skip_dead=len(sids) > 1):
            yield record


def session_writers(sid: str, home: str, environment=None) -> set[int]:
    return {r["pid"] for r in _writer_records({sid}, {home}, environment)}


def resume_conflicts(sids: set[str], home: Path, environment=None) -> dict[str, str]:
    """Combine native presence locks with verified foreground sessions, even when idle."""
    sids = {sid for sid in sids if SID.fullmatch(sid)}
    if not sids:
        return {}
    records = list(_writer_records(sids, {str(home), str(home.resolve())}, environment))
    coords = {}
    if records:
        from live_sessions import list_raw_panes
        coords = {(p.socket_path, p.server_pid, p.pane_id, p.short_tty): p.coord
                  for p in list_raw_panes(environment=environment)
                  if p.current_command == "agy" and p.coord.isprintable()}
    locations: dict[str, list[str]] = {}
    for record in sorted(records, key=lambda r: r["started_at"]):
        key = tuple(record.get(field) for field in ("socket", "server", "pane", "tty"))
        coord = coords.get(key) if all(isinstance(v, str) for v in key) else None
        locations.setdefault(record["session_id"], []).append(coord or f"PID {record['pid']}")
    conflicts = {sid: "已打开 · " + "、".join(places) for sid, places in locations.items()}
    for sid in sids - conflicts.keys():
        held = presence_lock_held(sid, home)
        if held is True:
            conflicts[sid] = "已打开"
        elif held is None:
            conflicts[sid] = "无法确认占用状态"
        else:
            opening = _read(session_path(sid, home, environment).with_suffix(".opening"))
            if (opening and type(opening.get("pid")) is int and opening["pid"] > 0
                    and _same_process(opening, process_info(opening["pid"]))):
                conflicts[sid] = f"正在打开 · PID {opening['pid']}"
    return conflicts


def check_manual_resume(sid: str, home: Path, environment=None) -> None:
    conflict = resume_conflicts({sid}, home, environment).get(sid)
    if conflict:
        raise ValueError(f"Antigravity 会话 {sid} {conflict}，已取消本次启动")


def begin_manual_resume(sid: str, home: Path, environment=None) -> None:
    """Bridge execve to the first status callback without taking agy's own lock."""
    if not SID.fullmatch(sid):
        return
    binding = session_path(sid, home, environment)
    with runtime_lock(binding):
        check_manual_resume(sid, home, environment)
        process = process_info(os.getpid())
        if process:
            _write(binding.with_suffix(".opening"), {k: process[k] for k in ("pid", "started_at", "tty")})


def session_path(sid: str, home: Path, environment=None) -> Path:
    key = hashlib.sha256(f"{home.resolve()}\0{sid}".encode()).hexdigest()
    return state_dir(environment) / "sessions" / f"{key}.json"


class AgyIntegration:
    def __init__(self, environment=None, *, reader=process_info, producer=None, pane_matches=None):
        self.environment = dict(os.environ if environment is None else environment)
        self.reader = reader
        self.producer = producer or (lambda: producer_process(reader))
        tmux = self.environment.get("TMUX", "").rsplit(",", 2)
        self.socket, self.server = tmux[:2] if len(tmux) == 3 else ("", "")
        self.pane = self.environment.get("TMUX_PANE", "")
        self.pane_matches = pane_matches or self._owns_pane

    def _owns_pane(self, process):
        if not self.pane:
            return True
        command = shlex.split(self.environment.get("AIPANE_TMUX", "")) or ["tmux", "-S", self.socket]
        try:
            probe = subprocess.run([*command, "display-message", "-p", "-t", self.pane,
                                    "#{pane_tty}\x1f#{pane_current_command}\x1f#{socket_path}\x1f#{pid}"],
                                   env=self.environment, capture_output=True, text=True, timeout=2)
            fields = probe.stdout.strip().split("\x1f")
            return probe.returncode == 0 and fields == ["/dev/" + process["tty"], "agy", self.socket, self.server]
        except (OSError, subprocess.SubprocessError):
            return False

    def _candidate(self, record, event, token, **extra):
        return {"event": event, "session_id": record["session_id"],
                "generation": record["generation"], "token": token,
                "cwd": record["cwd"], "title": record.get("title", ""),
                "transcript_path": record.get("transcript_path", ""),
                "runtime_path": str(self.path), "pane": self.pane,
                **extra}

    def _complete(self, record):
        if not record.get("active") or not completion_ready(record):
            return []
        stop = record["stop"]
        reason = str(stop.get("terminationReason", "")).lower()
        event = "failed" if stop.get("error") or reason in {"error", "max_steps_exceeded", "max_steps"} else (
            "interrupted" if any(word in reason for word in ("cancel", "interrupt", "user_stop")) else "completed")
        token = f"turn:{record['generation']}"
        return [self._candidate(record, event, token, error=str(stop.get("error") or "")[:1000])]

    def _bind_session(self, record: dict) -> None:
        sid = record["session_id"]
        home = cli_home(self.environment)
        binding = session_path(sid, home, self.environment)
        with runtime_lock(binding):
            opening = binding.with_suffix(".opening")
            if _same_process(_read(opening) or {}, record):
                opening.unlink(missing_ok=True)
            # Keep both pane records current, but let only the existing live owner
            # change the model for future resumes. A pane can switch sessions in place.
            previous = _read(binding) or {}
            owner = previous.get("runtime")
            if owner != self.path.stem and isinstance(owner, str) and re.fullmatch(r"[0-9a-f]{64}", owner):
                other = _read(self.path.with_name(f"{owner}.json"))
                if (other and other.get("session_id") == sid and other.get("agy_home") == str(home)
                        and _live_writer(other, self.reader)):
                    return
            model = record["model"]
            saved = {
                "version": 1, "session_id": sid, "home": str(home.resolve()), "cwd": record["cwd"],
                "runtime": self.path.stem,
                **({"model": model["id"]} if model.get("id") else {}),
                **({"effort": model["effort"]} if model.get("effort") else {}),
                **({"route": record["route"]} if record["route"] else {}),
            }
            if previous != saved:
                _write(binding, saved)

    def status(self, payload: dict) -> tuple[dict | None, list[dict]]:
        process = self.producer()
        if not process or process.get("executable") != "agy" or not process.get("foreground") or not self.pane_matches(process):
            return None, []
        sid = payload.get("conversation_id") or payload.get("session_id") or ""
        cwd = payload.get("cwd")
        if not isinstance(sid, str) or (sid and not SID.fullmatch(sid)) or not isinstance(cwd, str) or not os.path.isabs(cwd):
            return None, []
        key = self.pane or f"process:{process['pid']}:{process['started_at']}"
        self.path = runtime_path(key, self.socket, self.server, self.environment)
        with runtime_lock(self.path):
            prior = _read(self.path) or {}
            if prior.get("pid") and prior["pid"] != process["pid"]:
                owner = self.reader(prior["pid"])
                if (owner and owner.get("started_at") == prior.get("started_at")
                        and owner.get("foreground") and owner.get("tty") == process.get("tty")):
                    return None, []
            same_process = prior.get("pid") == process["pid"] and prior.get("started_at") == process["started_at"]
            same = same_process and (prior.get("session_id") == sid or (
                not prior.get("session_id") and sid and (prior.get("active") or sid in prior.get("pending", {}))))
            record = dict(prior) if same else {"generation": uuid.uuid4().hex, "active": False}
            # Keep provisional hooks until the status line identifies their conversation.
            pending = record.pop("pending", {}).get(sid, {}) if sid else {}
            if pending.get("started"):
                record["active"] = True
            if pending.get("stop"):
                record["stop"] = pending["stop"]
            if pending.get("waiting_questions"):
                record["waiting_questions"] = pending["waiting_questions"]
            before_state = record.get("state")
            # v1.5.9 can report the desktop brain path. Use the selected CLI conversation.
            transcript = (cli_home(self.environment) / "brain" / sid / ".system_generated/logs/transcript.jsonl"
                          if sid else None)
            phase = status_phase(payload)
            if phase == "reviewing" and not sid and not record.get("active"):
                phase = "unknown"
            if (record.get("activity_version", 1) == 1 and record.get("active")
                    and record.get("status_phase") == "reviewing" and phase == "reviewing"
                    and not record.get("stop") and transcript
                    and final_reply_predates_process(transcript, process["started_at"])):
                record["active"] = False
            record["status_phase"] = phase
            state = turn_activity(phase, record.get("stop") or {}, active=record.get("active", False))
            if state == "idle":
                record.pop("waiting_questions", None)
            if state == "busy" and (not record.get("active") or before_state == "idle"):
                record.update(active=True, generation=uuid.uuid4().hex)
                # A Stop just matched to this ID belongs to this turn, even if the UI still says busy.
                if not pending.get("stop"):
                    record.pop("stop", None)
            model = payload.get("model")
            model = {k: v for k,v in model.items() if k in {"id", "effort", "display_name"} and isinstance(v, str)} if isinstance(model, dict) else {}
            env_route = str(self.environment.get("AIPANE_AGY_ROUTE") or "").strip().lower()
            if env_route in ROUTES:
                route = env_route
            elif str(self.environment.get("AGY_ADC_AUTH") or "").strip().lower() == "true":
                route = "gcp"
            else:
                route = ""
            record.update(version=1, activity_version=2, pid=process["pid"], started_at=process["started_at"],
                          tty=process["tty"], pane=self.pane, socket=self.socket, server=self.server,
                          session_id=sid, cwd=cwd, agy_home=str(cli_home(self.environment)),
                          state=state, agent_state=payload.get("agent_state"),
                          has_background_tasks=bool(payload.get("task_count")),
                          title=str(payload.get("conversation_title") or "")[:500],
                          transcript_path=str(transcript) if transcript else "",
                          model=model, route=route, cycle_mode=payload.get("cycle_mode", ""),
                          agent_name=(payload.get("agent") or {}).get("name", "") if isinstance(payload.get("agent", {}), dict) else "",
                          updated_at=time.time(), sequence=int(record.get("sequence", 0)) + 1)
            events = []
            approval = payload.get("tool_confirmation_pending") is True
            if approval and not record.get("approval"):
                events.append(self._candidate(record, "approval", "approval:" + uuid.uuid4().hex))
            record["approval"] = approval
            if payload.get("agent_state") == "error" and before_state == "busy" and not record.get("stop"):
                record["stop"] = {"terminationReason": "error"}
            events.extend(self._complete(record))
            _write(self.path, record)
            if sid:
                self._bind_session(record)
            if isinstance(payload.get("quota"), dict) and payload["quota"]:
                try:
                    from agy_catalog import atomic_write_json, normalize_quota_payload, quota_snapshot_path
                    snapshot = normalize_quota_payload(payload)
                    if snapshot is not None:
                        atomic_write_json(quota_snapshot_path(self.environment), snapshot)
                except Exception:
                    pass
            return record, events

    def hook(self, event: str, payload: dict, *, paired_questions: bool = True) -> tuple[dict | None, list[dict]]:
        if not self.pane:
            process = self.producer()
            if not process:
                return None, []
            key = f"process:{process['pid']}:{process['started_at']}"
        else:
            key = self.pane
        self.path = runtime_path(key, self.socket, self.server, self.environment)
        with runtime_lock(self.path):
            record = _read(self.path)
            if not record:
                return None, []
            process = self.reader(record.get("pid", 0))
            if (not process or process.get("started_at") != record.get("started_at")
                    or process.get("executable") != "agy" or process.get("tty") != record.get("tty")
                    or not process.get("foreground")):
                return None, []
            sid = payload.get("conversationId")
            transcript = payload.get("transcriptPath")
            expected = cli_home(self.environment) / "brain" / str(sid)
            if not isinstance(transcript, str) or not Path(transcript).expanduser().resolve().is_relative_to(expected.resolve()):
                return None, []
            if sid != record.get("session_id"):
                # First-turn hooks may finish before statusLine publishes the
                # newly allocated ID. Do not bind a hook's ID to the pane: hold
                # only lifecycle metadata until statusLine selects that exact ID.
                paths = payload.get("workspacePaths", [])
                if (record.get("session_id") or not isinstance(sid, str) or not SID.fullmatch(sid)
                        or not isinstance(paths, list) or record.get("cwd") not in paths):
                    return None, []
                pending = record.setdefault("pending", {})
                if len(pending) >= 8 and sid not in pending:
                    return None, []
                waiting = pending.setdefault(sid, {})
                if event == "PreInvocation":
                    waiting["started"] = True
                    waiting.pop("stop", None)
                    record.update(active=True, state="busy")
                elif event == "Stop":
                    waiting["stop"] = {k: payload[k] for k in ("terminationReason", "error", "fullyIdle", "executionNum", "continuationActive") if k in payload}
                    waiting.pop("waiting_questions", None)
                elif paired_questions and event in {"PreToolUse", "PostToolUse"}:
                    update_question_wait(waiting, event, question_key(payload))
                _write(self.path, record)
                return record, []
            events = []
            if event == "PreInvocation":
                if not record.get("active") or record.get("state") == "idle":
                    record.update(active=True, generation=uuid.uuid4().hex)
                    record.pop("waiting_questions", None)
                record["state"] = "busy"
                record.pop("stop", None)
                record.pop("status_phase", None)
            elif event == "Stop":
                record.pop("waiting_questions", None)
                record["stop"] = {k: payload[k] for k in ("terminationReason", "error", "fullyIdle", "executionNum", "continuationActive") if k in payload}
                if "status_phase" in record:
                    record["state"] = turn_activity(record["status_phase"], record["stop"], active=record.get("active", False))
                events.extend(self._complete(record))
            elif event in {"PreToolUse", "PostToolUse"}:
                step = question_key(payload)
                if paired_questions:
                    update_question_wait(record, event, step)
                tool = payload.get("toolCall") or {}
                if event == "PreToolUse" and isinstance(tool, dict) and tool.get("name") == "ask_question":
                    arguments = tool.get("args") or {}
                    questions = arguments.get("questions", []) if isinstance(arguments, dict) else []
                    questions = questions if isinstance(questions, list) else []
                    question = questions[0].get("question", "") if questions and isinstance(questions[0], dict) else ""
                    events.append(self._candidate(record, "question", "question:" + str(step or uuid.uuid4().hex), question=question))
            record.update(updated_at=time.time(), sequence=int(record.get("sequence", 0)) + 1)
            _write(self.path, record)
            return record, events


def notification_current(payload: dict, environment=None) -> bool:
    path = Path(payload.get("runtime_path", ""))
    if path.parent != state_dir(environment) / "runtime":
        return False
    record = _read(path)
    if not record or record.get("session_id") != payload.get("session_id") or record.get("generation") != payload.get("generation"):
        return False
    process = process_info(record.get("pid", 0))
    if not process or process.get("started_at") != record.get("started_at") or not process.get("foreground"):
        return False
    if payload.get("event") in {"completed", "failed", "interrupted"}:
        return completion_ready(record)
    return True


if __name__ == "__main__":
    try:
        if sys.argv[1] == "resume":
            print(resume_command(sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), sys.argv[5]))
        else:
            raise ValueError("unknown operation")
    except (ValueError, IndexError) as error:
        print(f"agy session: {error}", file=sys.stderr)
        raise SystemExit(1)

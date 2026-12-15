"""Single-file session projection for append-only local transcripts.

Phase 1 implements Antigravity (agy) rewind projection by combining a
monotonic-stack replay of ``transcript_full.jsonl`` with a conservative,
WAL-aware read-only upper-bound check against the sibling SQLite database
``conversations/<raw_sid>.db``.

Design invariants:
- Zero external dependencies (Python 3.9+ stdlib only).
- Never writes to or mutates session storage; never creates ``-wal`` or
  ``-shm`` sidecar files on cleanly closed SQLite databases.
- Never calls ``quarantine_shadowed_db`` or decodes private Protobuf blobs.
- Root-isolated: derives ``conversations/`` strictly from ``transcript_path``
  and never mixes CLI and IDE roots.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Callable, Iterable

__all__ = [
    "AgyDbBoundary",
    "LineProjection",
    "coalesce_line_ranges",
    "query_agy_db_boundary",
    "project_agy_transcript",
    "project_source_file",
]

_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_IDE_ROOT_NAMES = frozenset({"antigravity", "antigravity-ide"})
_AGY_AGENT_NAMES = frozenset({"antigravity", "agy", "antigravity-cli", "antigravity-ide"})

_DB_STEP_TYPE_TO_TRANSCRIPT_TYPE: dict[int, str] = {
    14: "USER_INPUT",
    15: "PLANNER_RESPONSE",
    101: "SYSTEM_MESSAGE",
    132: "GENERIC",
}
_TRANSCRIPT_TYPE_TO_DB_STEP_TYPE: dict[str, int] = {
    v: k for k, v in _DB_STEP_TYPE_TO_TRANSCRIPT_TYPE.items()
}

_RETRY_SLEEP_S = 0.02
_ACTIVE_TAIL_MTIME_WINDOW_S = 3.0
_CLOCK_SKEW_TOLERANCE_S = 1.0

_UNVERIFIED_NOTICES: dict[str, str] = {
    "busy_or_unreadable": (
        "Unverified rewind tail (db unavailable; reconstructed from transcript only)"
    ),
    "mismatched_meta": (
        "Unverified rewind tail (db metadata mismatch; reconstructed from transcript only)"
    ),
    "incomplete_shell": (
        "Unverified rewind tail (db incomplete; reconstructed from transcript only)"
    ),
    "empty_shell": (
        "Unverified rewind tail (db empty; reconstructed from transcript only)"
    ),
    "invalid_sid": (
        "Unverified rewind tail (invalid session id; reconstructed from transcript only)"
    ),
}


@dataclass(frozen=True)
class AgyDbBoundary:
    status: str
    max_idx: int | None = None
    min_idx: int | None = None
    row_count: int = 0
    max_step_type: int | None = None
    max_step_status: int | None = None
    error: str = ""


@dataclass(frozen=True)
class LineProjection:
    effective_lines: frozenset[int] | None
    superseded_lines: frozenset[int]
    unknown_lines: frozenset[int]
    effective_line_ranges: list[list[int]]
    superseded_records: int
    unknown_records: int
    verification: str
    warnings: list[str]
    degraded_notice: str | None
    max_effective_step: int | None = None
    db_status: str | None = None


def coalesce_line_ranges(lines: Iterable[int]) -> list[list[int]]:
    """Coalesce 1-based physical line numbers into ascending half-open [start, end) ranges."""
    ordered = sorted({n for n in lines if type(n) is int and n > 0})
    if not ordered:
        return []
    ranges: list[list[int]] = []
    start = prev = ordered[0]
    for n in ordered[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append([start, prev + 1])
            start = prev = n
    ranges.append([start, prev + 1])
    return ranges


def _resolve_agy_root(transcript_path: Path) -> tuple[Path | None, bool]:
    """Derive the owning Antigravity root directory from ``transcript_path`` alone."""
    p = Path(os.path.abspath(str(transcript_path)))
    parents = p.parents
    # Standard layout: <root>/brain/<sid>/.system_generated/logs/<file>
    if (
        len(parents) >= 5
        and parents[0].name == "logs"
        and parents[1].name == ".system_generated"
        and parents[3].name == "brain"
    ):
        root = parents[4]
        return root, root.name in _IDE_ROOT_NAMES
    # Fallback layout: <root>/brain/<sid>/.../<file>
    for idx, parent in enumerate(parents):
        if parent.name == "brain" and idx >= 1 and idx + 1 < len(parents):
            root = parents[idx + 1]
            return root, root.name in _IDE_ROOT_NAMES
    return None, False


def _extract_raw_sid(session_id: str, *, is_ide_root: bool) -> str | None:
    """Validate and normalize session_id, stripping ``ide/`` only under an IDE root."""
    if not isinstance(session_id, str) or not session_id:
        return None
    raw = session_id
    if raw.startswith("ide/"):
        if not is_ide_root:
            return None
        raw = raw[4:]
    if not raw or ".." in raw or not _SAFE_SID_RE.fullmatch(raw):
        return None
    return raw


def _wal_has_bytes(database: Path) -> bool:
    wal = database.with_name(database.name + "-wal")
    try:
        st = wal.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _pb_has_bytes(proto: Path) -> bool:
    try:
        st = proto.stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _query_agy_sqlite(
    uri: str,
    raw_sid: str,
    *,
    pb_nonempty: bool,
    timeout_s: float,
) -> AgyDbBoundary:
    """Run one short read-only SQLite transaction and close the connection immediately."""
    with closing(
        sqlite3.connect(uri, uri=True, timeout=timeout_s, isolation_level=None)
    ) as conn:
        conn.execute("BEGIN")
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name IN ('steps', 'trajectory_meta')"
                ).fetchall()
            }
            if "steps" not in tables:
                return AgyDbBoundary(
                    status="shadowed_proto" if pb_nonempty else "incomplete_shell",
                    max_idx=None,
                    min_idx=None,
                    row_count=0,
                    max_step_type=None,
                    max_step_status=None,
                )

            stats_row = conn.execute(
                "SELECT COUNT(*), MIN(idx), MAX(idx) FROM steps"
            ).fetchone()
            row_count = stats_row[0] if stats_row else 0
            min_idx = stats_row[1] if stats_row else None
            max_idx = stats_row[2] if stats_row else None

            if not row_count or max_idx is None or min_idx is None:
                return AgyDbBoundary(
                    status="shadowed_proto" if pb_nonempty else "empty_shell",
                    max_idx=None,
                    min_idx=None,
                    row_count=0,
                    max_step_type=None,
                    max_step_status=None,
                )

            if "trajectory_meta" not in tables:
                return AgyDbBoundary(
                    status="mismatched_meta",
                    max_idx=None,
                    min_idx=None,
                    row_count=row_count if type(row_count) is int else 0,
                    max_step_type=None,
                    max_step_status=None,
                )

            cascade_ids = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT cascade_id FROM trajectory_meta"
                ).fetchall()
            }
            if cascade_ids != {raw_sid}:
                return AgyDbBoundary(
                    status="mismatched_meta",
                    max_idx=None,
                    min_idx=None,
                    row_count=row_count if type(row_count) is int else 0,
                    max_step_type=None,
                    max_step_status=None,
                )

            if (
                type(row_count) is not int
                or type(min_idx) is not int
                or type(max_idx) is not int
                or min_idx != 0
                or row_count != max_idx + 1
            ):
                return AgyDbBoundary(
                    status="incomplete_shell",
                    max_idx=max_idx if type(max_idx) is int else None,
                    min_idx=min_idx if type(min_idx) is int else None,
                    row_count=row_count if type(row_count) is int else 0,
                    max_step_type=None,
                    max_step_status=None,
                )

            max_row = conn.execute(
                "SELECT step_type, status FROM steps WHERE idx = ?",
                (max_idx,),
            ).fetchone()
            max_step_type = (
                max_row[0] if max_row and type(max_row[0]) is int else None
            )
            max_step_status = (
                max_row[1] if max_row and type(max_row[1]) is int else None
            )
            return AgyDbBoundary(
                status="valid",
                max_idx=max_idx,
                min_idx=min_idx,
                row_count=row_count,
                max_step_type=max_step_type,
                max_step_status=max_step_status,
            )
        finally:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass


def query_agy_db_boundary(
    transcript_path: Path,
    session_id: str,
    *,
    timeout_s: float = 0.05,
) -> AgyDbBoundary:
    """Query the sibling Antigravity SQLite ``steps`` upper bound safely and read-only."""
    tpath = Path(transcript_path)
    root_dir, is_ide_root = _resolve_agy_root(tpath)
    raw_sid = _extract_raw_sid(session_id, is_ide_root=is_ide_root)
    if raw_sid is None:
        return AgyDbBoundary(
            status="invalid_sid",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
            error="invalid or cross-root session_id",
        )

    if root_dir is None:
        return AgyDbBoundary(
            status="missing",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
        )

    conversations_dir = root_dir / "conversations"
    db_path = (conversations_dir / f"{raw_sid}.db").absolute()
    pb_path = (conversations_dir / f"{raw_sid}.pb").absolute()
    if db_path.parent != conversations_dir.absolute():
        return AgyDbBoundary(
            status="invalid_sid",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
            error="session_id escapes conversations directory",
        )

    pb_nonempty = _pb_has_bytes(pb_path)

    try:
        db_stat = db_path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return AgyDbBoundary(
            status="proto_only" if pb_nonempty else "missing",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
        )
    except OSError as exc:
        return AgyDbBoundary(
            status="busy_or_unreadable",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
            error=str(exc),
        )

    if not stat.S_ISREG(db_stat.st_mode):
        return AgyDbBoundary(
            status="busy_or_unreadable",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
            error="database path is not a regular file",
        )

    wal_nonempty = _wal_has_bytes(db_path)
    if db_stat.st_size == 0 and not wal_nonempty:
        return AgyDbBoundary(
            status="shadowed_proto" if pb_nonempty else "empty_shell",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
        )

    effective_timeout = max(0.0, float(timeout_s))
    base_uri = db_path.as_uri()

    try:
        if wal_nonempty:
            return _query_agy_sqlite(
                base_uri + "?mode=ro",
                raw_sid,
                pb_nonempty=pb_nonempty,
                timeout_s=effective_timeout,
            )

        try:
            boundary = _query_agy_sqlite(
                base_uri + "?mode=ro&immutable=1",
                raw_sid,
                pb_nonempty=pb_nonempty,
                timeout_s=effective_timeout,
            )
        except sqlite3.Error:
            if _wal_has_bytes(db_path):
                return _query_agy_sqlite(
                    base_uri + "?mode=ro",
                    raw_sid,
                    pb_nonempty=pb_nonempty,
                    timeout_s=effective_timeout,
                )
            raise

        if _wal_has_bytes(db_path):
            return _query_agy_sqlite(
                base_uri + "?mode=ro",
                raw_sid,
                pb_nonempty=pb_nonempty,
                timeout_s=effective_timeout,
            )
        return boundary
    except (sqlite3.Error, OSError) as exc:
        return AgyDbBoundary(
            status="busy_or_unreadable",
            max_idx=None,
            min_idx=None,
            row_count=0,
            max_step_type=None,
            max_step_status=None,
            error=str(exc),
        )


def _stat_sig(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


@dataclass
class _TranscriptReplay:
    stack: list[tuple[int, int, str | None, str | None]]
    superseded: set[int]
    non_step_lines: set[int]
    saw_valid_step_index: bool
    last_rewind_line: int
    stat_changed: bool
    file_mtime_s: float | None


def _replay_agy_transcript(path: Path) -> _TranscriptReplay:
    stat_before = _stat_sig(path)
    stack: list[tuple[int, int, str | None, str | None]] = []
    superseded: set[int] = set()
    non_step_lines: set[int] = set()
    saw_valid_step_index = False
    last_rewind_line = 0

    with path.open("rb") as fh:
        for line_no, raw in enumerate(fh, 1):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(rec, dict):
                non_step_lines.add(line_no)
                continue
            si = rec.get("step_index")
            if type(si) is int and si >= 0:
                saw_valid_step_index = True
                popped = False
                while stack and stack[-1][0] >= si:
                    superseded.add(stack.pop()[1])
                    popped = True
                if popped:
                    last_rewind_line = line_no
                rec_type = rec.get("type")
                created_at = rec.get("created_at")
                stack.append(
                    (
                        si,
                        line_no,
                        rec_type if isinstance(rec_type, str) else None,
                        created_at if isinstance(created_at, str) else None,
                    )
                )
            else:
                non_step_lines.add(line_no)

    stat_after = _stat_sig(path)
    stat_changed = stat_before != stat_after
    ref_stat = stat_after if stat_after is not None else stat_before
    file_mtime_s = (ref_stat[3] / 1_000_000_000.0) if ref_stat is not None else None
    return _TranscriptReplay(
        stack=stack,
        superseded=superseded,
        non_step_lines=non_step_lines,
        saw_valid_step_index=saw_valid_step_index,
        last_rewind_line=last_rewind_line,
        stat_changed=stat_changed,
        file_mtime_s=file_mtime_s,
    )


def _call_boundary_fn(
    fn: Callable[..., AgyDbBoundary] | None,
    path: Path,
    session_id: str,
    timeout_s: float,
) -> AgyDbBoundary:
    if fn is None:
        return query_agy_db_boundary(path, session_id, timeout_s=timeout_s)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(path, session_id, timeout_s=timeout_s)
    params = sig.parameters
    if "timeout_s" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return fn(path, session_id, timeout_s=timeout_s)
    return fn(path, session_id)


def _boundary_types_compatible(
    max_step_type: int | None,
    transcript_type: str | None,
) -> bool:
    if max_step_type is None or transcript_type is None:
        return True
    if transcript_type == "CHECKPOINT":
        return True
    expected_transcript_type = _DB_STEP_TYPE_TO_TRANSCRIPT_TYPE.get(max_step_type)
    if expected_transcript_type is None:
        return True
    if transcript_type not in _TRANSCRIPT_TYPE_TO_DB_STEP_TYPE:
        return True
    return expected_transcript_type == transcript_type


def _build_projection(
    *,
    effective_lines: frozenset[int] | None,
    superseded_lines: frozenset[int],
    unknown_lines: frozenset[int],
    verification: str,
    warnings: list[str],
    degraded_notice: str | None,
    max_effective_step: int | None,
    db_status: str | None,
) -> LineProjection:
    ranges = (
        coalesce_line_ranges(effective_lines)
        if effective_lines is not None
        else []
    )
    return LineProjection(
        effective_lines=effective_lines,
        superseded_lines=superseded_lines,
        unknown_lines=unknown_lines,
        effective_line_ranges=ranges,
        superseded_records=len(superseded_lines),
        unknown_records=len(unknown_lines),
        verification=verification,
        warnings=list(warnings),
        degraded_notice=degraded_notice,
        max_effective_step=max_effective_step,
        db_status=db_status,
    )


def project_agy_transcript(
    path: Path,
    session_id: str,
    *,
    is_live_active: bool = False,
    timeout_s: float = 0.05,
    now: float | None = None,
    db_boundary_fn: Callable[..., AgyDbBoundary] | None = None,
) -> LineProjection:
    """Compute the effective 1-based line projection for an Antigravity transcript."""
    tpath = Path(path)

    for attempt in range(2):
        try:
            replay = _replay_agy_transcript(tpath)
        except OSError as exc:
            return _build_projection(
                effective_lines=None,
                superseded_lines=frozenset(),
                unknown_lines=frozenset(),
                verification="unverified",
                warnings=[f"agy_transcript_unreadable:{type(exc).__name__}"],
                degraded_notice="Unverified transcript (file unreadable)",
                max_effective_step=None,
                db_status=None,
            )

        if not replay.saw_valid_step_index or not replay.stack:
            return _build_projection(
                effective_lines=None,
                superseded_lines=frozenset(),
                unknown_lines=frozenset(),
                verification="inferred",
                warnings=[],
                degraded_notice=None,
                max_effective_step=None,
                db_status=None,
            )

        boundary = _call_boundary_fn(db_boundary_fn, tpath, session_id, timeout_s)
        stack_lines = {entry[1] for entry in replay.stack}
        full_effective = frozenset(stack_lines | replay.non_step_lines)
        base_superseded = frozenset(replay.superseded)
        last_step = replay.stack[-1][0]

        if boundary.status in ("missing", "proto_only", "shadowed_proto"):
            return _build_projection(
                effective_lines=full_effective,
                superseded_lines=base_superseded,
                unknown_lines=frozenset(),
                verification="inferred",
                warnings=[],
                degraded_notice=None,
                max_effective_step=last_step,
                db_status=boundary.status,
            )

        if boundary.status != "valid" or boundary.max_idx is None:
            notice = _UNVERIFIED_NOTICES.get(
                boundary.status,
                "Unverified rewind tail (db unavailable; reconstructed from transcript only)",
            )
            return _build_projection(
                effective_lines=full_effective,
                superseded_lines=base_superseded,
                unknown_lines=frozenset(),
                verification="unverified",
                warnings=[f"agy_db_unverified:{boundary.status}"],
                degraded_notice=notice,
                max_effective_step=last_step,
                db_status=boundary.status,
            )

        db_max = boundary.max_idx
        if db_max >= last_step:
            return _build_projection(
                effective_lines=full_effective,
                superseded_lines=base_superseded,
                unknown_lines=frozenset(),
                verification="verified",
                warnings=[],
                degraded_notice=None,
                max_effective_step=last_step,
                db_status="valid",
            )

        # db_max < last_step: allow at most one bounded retry when file changed or live active.
        if attempt == 0 and (replay.stat_changed or is_live_active):
            time.sleep(_RETRY_SLEEP_S)
            continue

        # Check common boundary compatibility if step == db_max exists in the stack.
        boundary_entry = next(
            (entry for entry in replay.stack if entry[0] == db_max),
            None,
        )
        if boundary_entry is not None and not _boundary_types_compatible(
            boundary.max_step_type,
            boundary_entry[2],
        ):
            return _build_projection(
                effective_lines=full_effective,
                superseded_lines=base_superseded,
                unknown_lines=frozenset(),
                verification="partial",
                warnings=["agy_db_boundary_mismatch"],
                degraded_notice=(
                    "Partial verification (db boundary type mismatch; keeping transcript tail)"
                ),
                max_effective_step=last_step,
                db_status="valid",
            )

        kept_entries = [entry for entry in replay.stack if entry[0] <= db_max]
        tail_entries = [entry for entry in replay.stack if entry[0] > db_max]
        kept_lines = {entry[1] for entry in kept_entries}
        tail_lines = {entry[1] for entry in tail_entries}
        trimmed_effective = frozenset(kept_lines | replay.non_step_lines)
        kept_max_step = kept_entries[-1][0] if kept_entries else None

        current_time = time.time() if now is None else float(now)
        recently_modified = (
            replay.file_mtime_s is not None
            and -_CLOCK_SKEW_TOLERANCE_S
            <= (current_time - replay.file_mtime_s)
            < _ACTIVE_TAIL_MTIME_WINDOW_S
        )
        tail_after_rewind = bool(tail_lines) and all(
            ln >= replay.last_rewind_line for ln in tail_lines
        )

        if is_live_active and tail_after_rewind and recently_modified:
            return _build_projection(
                effective_lines=trimmed_effective,
                superseded_lines=base_superseded,
                unknown_lines=frozenset(tail_lines),
                verification="partial",
                warnings=["agy_db_active_tail_unverified"],
                degraded_notice=(
                    "Active session tail not yet committed to db (showing verified prefix)"
                ),
                max_effective_step=kept_max_step,
                db_status="valid",
            )

        return _build_projection(
            effective_lines=trimmed_effective,
            superseded_lines=frozenset(base_superseded | tail_lines),
            unknown_lines=frozenset(),
            verification="verified",
            warnings=[],
            degraded_notice=None,
            max_effective_step=kept_max_step,
            db_status="valid",
        )

    # Unreachable because attempt == 1 always returns, kept for static type checkers.
    return _build_projection(
        effective_lines=None,
        superseded_lines=frozenset(),
        unknown_lines=frozenset(),
        verification="unverified",
        warnings=["agy_projection_internal_fallback"],
        degraded_notice="Unverified transcript projection",
        max_effective_step=None,
        db_status=None,
    )


def project_source_file(
    agent: str,
    path: Path,
    session_id: str,
    *,
    is_live_active: bool = False,
    timeout_s: float = 0.05,
) -> LineProjection:
    """Unified Phase 1 dispatch entry point for single-file session projection."""
    norm = agent.strip().lower() if isinstance(agent, str) else ""
    if norm in _AGY_AGENT_NAMES:
        return project_agy_transcript(
            path,
            session_id,
            is_live_active=is_live_active,
            timeout_s=timeout_s,
        )
    return LineProjection(
        effective_lines=None,
        superseded_lines=frozenset(),
        unknown_lines=frozenset(),
        effective_line_ranges=[],
        superseded_records=0,
        unknown_records=0,
        verification="verified",
        warnings=[],
        degraded_notice=None,
        max_effective_step=None,
        db_status=None,
    )

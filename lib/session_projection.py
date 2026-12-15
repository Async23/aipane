"""Single-file session projection for append-only local transcripts.

Implements read-only effective-timeline projection for single-file append-only
agents that record rewind/undo/branch history inside one JSONL stream:
- Antigravity (``antigravity``): monotonic-stack replay of
  ``transcript_full.jsonl`` combined with a WAL-aware read-only upper-bound
  check against ``conversations/<raw_sid>.db``.
- Grok (``grok``): turn-stack replay of ``updates.jsonl`` honoring
  ``rewind_marker``, ``_meta.promptIndex``, ``_meta.hostTurn``, and
  ``compaction_checkpoint``.
- Kimi Code (``kimi``): two-layer replay of ``wire.jsonl`` combining the newer
  ``agent.switched`` branch tree (with orphaned ``turn.prompt`` cleanup and
  paired ``legacyUndoLine`` deduplication) and legacy ``context.undo(count)``.
- Pi (``pi``): parent-chain reconstruction of v2/v3 session JSONL from the
  trailing ``id`` leaf back through ``parentId``.
- Claude Code (``claude``): parent-chain reconstruction from the trailing main
  leaf through ``parentUuid`` / ``logicalParentUuid`` (bridging
  ``compact_boundary``) with fixed-point preservation of parallel ``tool_use``
  / ``tool_result`` siblings and safe broken-chain degradation.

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
from typing import Any, Callable, Iterable

__all__ = [
    "INTRA_FILE_PROJECTION_AGENTS",
    "AgyDbBoundary",
    "LineProjection",
    "coalesce_line_ranges",
    "query_agy_db_boundary",
    "project_agy_transcript",
    "project_grok_updates",
    "project_kimi_wire",
    "project_pi_session",
    "project_claude_session",
    "project_source_file",
]

INTRA_FILE_PROJECTION_AGENTS: frozenset[str] = frozenset(
    {"antigravity", "grok", "kimi", "pi", "claude"}
)

_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_IDE_ROOT_NAMES = frozenset({"antigravity", "antigravity-ide"})
_AGY_AGENT_NAMES = frozenset({"antigravity", "agy", "antigravity-cli", "antigravity-ide"})
_GROK_AGENT_NAMES = frozenset({"grok"})
_KIMI_AGENT_NAMES = frozenset({"kimi", "kimi-code"})
_PI_AGENT_NAMES = frozenset({"pi", "pi-agent", "pi_agent"})
_CLAUDE_AGENT_NAMES = frozenset({"claude", "claude-code", "claude_code"})
_CLAUDE_MAIN_RECORD_TYPES = frozenset({"user", "assistant", "system", "attachment"})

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


def _passthrough_projection(
    *,
    verification: str = "verified",
    warnings: list[str] | None = None,
    degraded_notice: str | None = None,
) -> LineProjection:
    return _build_projection(
        effective_lines=None,
        superseded_lines=frozenset(),
        unknown_lines=frozenset(),
        verification=verification,
        warnings=warnings or [],
        degraded_notice=degraded_notice,
        max_effective_step=None,
        db_status=None,
    )


def _is_nonneg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: Any) -> bool:
    return type(value) is int and value > 0


def project_grok_updates(path: Path) -> LineProjection:
    """Compute the effective 1-based line projection for a Grok ``updates.jsonl``."""
    tpath = Path(path)
    raw_lines: list[tuple[int, bytes]] = []
    has_rewind_hint = False
    try:
        with tpath.open("rb") as fh:
            for line_no, raw in enumerate(fh, 1):
                if not has_rewind_hint and b"rewind_marker" in raw:
                    has_rewind_hint = True
                raw_lines.append((line_no, raw))
    except OSError as exc:
        return _passthrough_projection(
            verification="unverified",
            warnings=[f"grok_updates_unreadable:{type(exc).__name__}"],
            degraded_notice="Unverified Grok updates (file unreadable)",
        )

    if not has_rewind_hint:
        return _passthrough_projection()

    parsed: list[tuple[int, dict[str, Any] | None]] = []
    has_real_rewind = False
    for line_no, raw in raw_lines:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            parsed.append((line_no, None))
            continue
        if isinstance(rec, dict):
            params = rec.get("params")
            upd = params.get("update") if isinstance(params, dict) else None
            if isinstance(upd, dict) and upd.get("sessionUpdate") == "rewind_marker":
                has_real_rewind = True
            parsed.append((line_no, rec))
        else:
            parsed.append((line_no, None))

    if not has_real_rewind:
        return _passthrough_projection()

    # Each turn is [prompt_index: int, lines: list[int]].
    preamble: list[int] = []
    turns: list[tuple[int, list[int]]] = []
    superseded: set[int] = set()
    control_lines: set[int] = set()
    seen_prompt_index = False
    in_unmarked_user_run = False
    next_unmarked_idx = 0

    for line_no, rec in parsed:
        if rec is None:
            in_unmarked_user_run = False
            if turns:
                turns[-1][1].append(line_no)
            else:
                preamble.append(line_no)
            continue

        method = rec.get("method")
        is_xai = method == "_x.ai/session/update"
        params = rec.get("params")
        upd = params.get("update") if isinstance(params, dict) else None
        if not isinstance(upd, dict):
            in_unmarked_user_run = False
            if turns:
                turns[-1][1].append(line_no)
            else:
                preamble.append(line_no)
            continue

        su = upd.get("sessionUpdate")
        if su == "rewind_marker":
            control_lines.add(line_no)
            in_unmarked_user_run = False
            target = upd.get("target_prompt_index")
            if target is None:
                target = upd.get("targetPromptIndex")
            if _is_nonneg_int(target):
                while turns and turns[-1][0] >= target:
                    _, popped_lines = turns.pop()
                    superseded.update(popped_lines)
                if not seen_prompt_index:
                    next_unmarked_idx = min(next_unmarked_idx, target)
            continue

        if su == "compaction_checkpoint":
            in_unmarked_user_run = False
            cp_idx = upd.get("prompt_index_at_compaction")
            if cp_idx is None:
                cp_idx = upd.get("promptIndexAtCompaction")
            if _is_nonneg_int(cp_idx) and not seen_prompt_index:
                next_unmarked_idx = max(next_unmarked_idx, cp_idx)
            if turns:
                turns[-1][1].append(line_no)
            else:
                preamble.append(line_no)
            continue

        meta = upd.get("_meta")
        meta_dict = meta if isinstance(meta, dict) else {}
        is_host_turn = meta_dict.get("hostTurn") is True

        if not is_xai and not is_host_turn and su == "user_message_chunk":
            pi = meta_dict.get("promptIndex")
            if _is_nonneg_int(pi):
                seen_prompt_index = True
                in_unmarked_user_run = False
                if turns and turns[-1][0] == pi:
                    # Multi-chunk prompt with same promptIndex (e.g. text +
                    # image_compressed + image, or quick double send).
                    turns[-1][1].append(line_no)
                else:
                    turns.append((pi, [line_no]))
            elif not seen_prompt_index:
                if not in_unmarked_user_run:
                    turns.append((next_unmarked_idx, [line_no]))
                    next_unmarked_idx += 1
                    in_unmarked_user_run = True
                else:
                    turns[-1][1].append(line_no)
            else:
                # Mid-turn unmarked phantom after promptIndex markers: attach
                # to the active turn without opening a new counted turn.
                if turns:
                    turns[-1][1].append(line_no)
                else:
                    preamble.append(line_no)
            continue

        in_unmarked_user_run = False
        if turns:
            turns[-1][1].append(line_no)
        else:
            preamble.append(line_no)

    superseded.difference_update(control_lines)
    if not superseded:
        return _passthrough_projection()

    effective: set[int] = set(preamble) | control_lines
    for _, tlines in turns:
        effective.update(tlines)
    effective.difference_update(superseded)

    return _build_projection(
        effective_lines=frozenset(effective),
        superseded_lines=frozenset(superseded),
        unknown_lines=frozenset(),
        verification="verified",
        warnings=[],
        degraded_notice=None,
        max_effective_step=None,
        db_status=None,
    )


def _kimi_extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif (
                isinstance(item, dict)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                parts.append(item["text"])
        return "\n".join(parts).strip()
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"].strip()
    return ""


def _kimi_is_undo_anchor(msg: dict[str, Any]) -> bool:
    """Match Kimi ``conversationTime.ts:isUndoAnchor``."""
    if msg.get("role") != "user":
        return False
    origin = msg.get("origin")
    if origin is None:
        return True
    if not isinstance(origin, dict):
        return False
    kind = origin.get("kind")
    if kind is None or kind == "user":
        return True
    if (
        kind in ("skill_activation", "plugin_command")
        and origin.get("trigger") == "user-slash"
    ):
        return True
    return False


def _kimi_is_branch_switch(rec: dict[str, Any]) -> bool:
    if rec.get("type") != "agent.switched":
        return False
    if rec.get("reason") == "undo":
        return True
    base = rec.get("base")
    return isinstance(base, dict) and _is_nonneg_int(base.get("line"))


@dataclass
class _KimiBranchSeg:
    branch: str
    seg_start: int
    seg_end: int
    base_branch: str | None
    base_line: int | None
    switch_line: int | None


@dataclass
class _KimiTranscriptEntry:
    lines: list[int]
    prompt_lines: list[int]
    is_anchor: bool = False
    is_injection: bool = False
    owner_prompt_id: str | None = None
    is_compaction: bool = False
    msg_id: str | None = None


def project_kimi_wire(path: Path) -> LineProjection:
    """Compute the effective 1-based line projection for a Kimi Code ``wire.jsonl``."""
    tpath = Path(path)
    raw_lines: list[tuple[int, bytes]] = []
    has_hint = False
    try:
        with tpath.open("rb") as fh:
            for line_no, raw in enumerate(fh, 1):
                if not has_hint and (b"agent.switched" in raw or b"context.undo" in raw):
                    has_hint = True
                raw_lines.append((line_no, raw))
    except OSError as exc:
        return _passthrough_projection(
            verification="unverified",
            warnings=[f"kimi_wire_unreadable:{type(exc).__name__}"],
            degraded_notice="Unverified Kimi wire log (file unreadable)",
        )

    if not has_hint:
        return _passthrough_projection()

    records: list[tuple[int, dict[str, Any] | None]] = []
    has_switch = False
    has_undo = False
    for line_no, raw in raw_lines:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            records.append((line_no, None))
            continue
        if isinstance(rec, dict):
            rtype = rec.get("type")
            if _kimi_is_branch_switch(rec):
                has_switch = True
            elif rtype == "context.undo":
                has_undo = True
            records.append((line_no, rec))
        else:
            records.append((line_no, None))

    if not has_switch and not has_undo:
        return _passthrough_projection()

    all_nonempty = {ln for ln, _ in records}
    max_line_no = raw_lines[-1][0] if raw_lines else 0
    control_lines: set[int] = set()
    paired_legacy_undo_lines: set[int] = set()

    # Layer 1: branch tree driven by ``agent.switched``.
    segments: list[_KimiBranchSeg] = [
        _KimiBranchSeg(
            branch="main",
            seg_start=1,
            seg_end=max_line_no,
            base_branch=None,
            base_line=None,
            switch_line=None,
        )
    ]
    for line_no, rec in records:
        if rec is None:
            continue
        rtype = rec.get("type")
        if rtype in ("agent.switched", "context.undo", "context.undone"):
            control_lines.add(line_no)
        if _kimi_is_branch_switch(rec):
            segments[-1].seg_end = line_no - 1
            branch_val = rec.get("branch")
            branch_name = (
                branch_val
                if isinstance(branch_val, str) and branch_val
                else f"__anon_{line_no}"
            )
            base = rec.get("base")
            base_branch: str | None = None
            base_line: int | None = None
            if isinstance(base, dict):
                raw_bb = base.get("branch")
                if isinstance(raw_bb, str) and raw_bb:
                    base_branch = raw_bb
                raw_bl = base.get("line")
                if _is_nonneg_int(raw_bl):
                    base_line = raw_bl
            legacy_line = rec.get("legacyUndoLine")
            if _is_pos_int(legacy_line):
                paired_legacy_undo_lines.add(legacy_line)
            segments.append(
                _KimiBranchSeg(
                    branch=branch_name,
                    seg_start=line_no + 1,
                    seg_end=max_line_no,
                    base_branch=base_branch,
                    base_line=base_line,
                    switch_line=line_no,
                )
            )
    segments[-1].seg_end = max_line_no

    active_branch_lines: set[int] = set()
    branch_excluded_lines: set[int] = set()
    kept_ranges: list[tuple[int, int]] = []

    if has_switch:
        by_branch: dict[str, list[int]] = {}
        for idx, seg in enumerate(segments):
            by_branch.setdefault(seg.branch, []).append(idx)

        visited_segs: set[int] = set()
        cur_idx = len(segments) - 1
        cur_limit = segments[cur_idx].seg_end
        broken_branch = False

        while True:
            if cur_idx in visited_segs:
                broken_branch = True
                break
            visited_segs.add(cur_idx)
            seg = segments[cur_idx]
            hi = min(seg.seg_end, cur_limit)
            if hi >= seg.seg_start:
                kept_ranges.append((seg.seg_start, hi))
            if seg.base_branch is None:
                if seg.switch_line is not None:
                    # A switched branch without a valid base reference is incomplete.
                    broken_branch = True
                break
            if seg.base_line is None or seg.base_branch not in by_branch:
                broken_branch = True
                break
            candidates = by_branch[seg.base_branch]
            chosen: int | None = None
            for cand_idx in reversed(candidates):
                cand = segments[cand_idx]
                if cand.seg_start <= seg.base_line <= cand.seg_end:
                    chosen = cand_idx
                    break
            if chosen is None:
                if seg.base_line < segments[candidates[0]].seg_start:
                    chosen = candidates[0]
                else:
                    broken_branch = True
                    break
            cur_idx = chosen
            cur_limit = seg.base_line

        if broken_branch:
            return _passthrough_projection(
                verification="partial",
                warnings=["kimi_broken_branch_chain"],
                degraded_notice=(
                    "Partial verification (Kimi branch chain broken; keeping all lines)"
                ),
            )

        def _in_kept(ln: int) -> bool:
            for lo, hi in kept_ranges:
                if lo <= ln <= hi:
                    return True
            return False

        for ln in all_nonempty:
            if ln in control_lines:
                continue
            if _in_kept(ln):
                active_branch_lines.add(ln)
            else:
                branch_excluded_lines.add(ln)

        # Clear orphaned ``turn.prompt`` rows left inside ``[seg_start .. base.line]``
        # whose matching ``context.append_message`` fell outside the active chain.
        excluded_msg_ids: set[str] = set()
        active_msg_ids: set[str] = set()
        for ln, rec in records:
            if rec is None or rec.get("type") != "context.append_message":
                continue
            msg = rec.get("message")
            mid = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(mid, str) and mid:
                if ln in branch_excluded_lines:
                    excluded_msg_ids.add(mid)
                elif ln in active_branch_lines:
                    active_msg_ids.add(mid)

        for ln, rec in records:
            if rec is None or ln not in active_branch_lines:
                continue
            if rec.get("type") == "turn.prompt":
                pid = rec.get("promptId")
                if (
                    isinstance(pid, str)
                    and pid
                    and pid in excluded_msg_ids
                    and pid not in active_msg_ids
                ):
                    active_branch_lines.remove(ln)
                    branch_excluded_lines.add(ln)
    else:
        active_branch_lines = all_nonempty - control_lines

        def _in_kept(ln: int) -> bool:
            return True

    # Layer 2: sequential replay of unpaired ``context.undo(count)`` on the active chain.
    transcript: list[_KimiTranscriptEntry] = []
    clear_floor = 0
    open_steps: dict[str, _KimiTranscriptEntry] = {}
    pending_tool_results: set[str] = set()
    deferred: list[_KimiTranscriptEntry] = []
    last_open_step_uuid: str | None = None
    pending_turn_prompt: tuple[int, str | None, str] | None = None
    undo_superseded: set[int] = set()

    def _reset_open_state() -> None:
        nonlocal last_open_step_uuid, pending_turn_prompt
        open_steps.clear()
        pending_tool_results.clear()
        deferred.clear()
        last_open_step_uuid = None
        pending_turn_prompt = None

    def _flush_deferred() -> None:
        if not pending_tool_results and deferred:
            transcript.extend(deferred)
            deferred.clear()

    for ln, rec in records:
        if rec is None or ln in branch_excluded_lines:
            continue
        rtype = rec.get("type")
        if rtype == "turn.prompt":
            raw_pid = rec.get("promptId")
            pid = raw_pid if isinstance(raw_pid, str) and raw_pid else None
            pending_turn_prompt = (ln, pid, _kimi_extract_text(rec.get("input")))
            continue

        if rtype == "context.append_message":
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            origin = msg.get("origin")
            okind = origin.get("kind") if isinstance(origin, dict) else None
            is_inj = okind == "injection"
            raw_owner = origin.get("ownerPromptId") if is_inj and isinstance(origin, dict) else None
            owner_pid = raw_owner if isinstance(raw_owner, str) and raw_owner else None
            is_comp = okind == "compaction_summary"
            anchor = _kimi_is_undo_anchor(msg)
            raw_mid = msg.get("id")
            mid = raw_mid if isinstance(raw_mid, str) and raw_mid else None

            prompt_lines: list[int] = []
            if anchor and pending_turn_prompt is not None:
                pln, ppid, ptxt = pending_turn_prompt
                if ppid is not None and mid is not None:
                    matched = ppid == mid
                elif ppid is None:
                    matched = ptxt == _kimi_extract_text(msg.get("content")) or (
                        okind in ("skill_activation", "plugin_command")
                        and isinstance(origin, dict)
                        and origin.get("trigger") == "user-slash"
                    )
                else:
                    matched = False
                if matched:
                    prompt_lines.append(pln)
                pending_turn_prompt = None
            elif not is_inj:
                pending_turn_prompt = None

            entry = _KimiTranscriptEntry(
                lines=[ln],
                prompt_lines=prompt_lines,
                is_anchor=anchor,
                is_injection=is_inj,
                owner_prompt_id=owner_pid,
                is_compaction=is_comp,
                msg_id=mid,
            )
            if pending_tool_results:
                deferred.append(entry)
            else:
                transcript.append(entry)
            continue

        if rtype == "context.append_loop_event":
            ev = rec.get("event")
            if not isinstance(ev, dict):
                continue
            et = ev.get("type")
            if et == "step.begin":
                pending_turn_prompt = None
                if pending_tool_results:
                    pending_tool_results.clear()
                    _flush_deferred()
                raw_uid = ev.get("uuid")
                uid = raw_uid if isinstance(raw_uid, str) and raw_uid else None
                entry = _KimiTranscriptEntry(lines=[ln], prompt_lines=[])
                transcript.append(entry)
                if uid is not None:
                    open_steps[uid] = entry
                    last_open_step_uuid = uid
            elif et == "step.end":
                raw_uid = ev.get("uuid")
                uid = raw_uid if isinstance(raw_uid, str) and raw_uid else None
                if uid is not None and uid in open_steps:
                    open_steps[uid].lines.append(ln)
                    del open_steps[uid]
                if last_open_step_uuid == uid:
                    last_open_step_uuid = None
                _flush_deferred()
            elif et in ("content.part", "tool.call"):
                raw_suid = ev.get("stepUuid")
                suid = raw_suid if isinstance(raw_suid, str) and raw_suid else None
                target = open_steps.get(suid) if suid is not None else None
                if target is None and last_open_step_uuid is not None:
                    target = open_steps.get(last_open_step_uuid)
                if target is not None:
                    target.lines.append(ln)
                else:
                    transcript.append(_KimiTranscriptEntry(lines=[ln], prompt_lines=[]))
                if et == "tool.call":
                    tcid = ev.get("toolCallId")
                    if isinstance(tcid, str) and tcid:
                        pending_tool_results.add(tcid)
            elif et == "tool.result":
                transcript.append(_KimiTranscriptEntry(lines=[ln], prompt_lines=[]))
                tcid = ev.get("toolCallId")
                if isinstance(tcid, str) and tcid:
                    pending_tool_results.discard(tcid)
                _flush_deferred()
            else:
                raw_suid = ev.get("stepUuid")
                suid = raw_suid if isinstance(raw_suid, str) and raw_suid else None
                target = open_steps.get(suid) if suid is not None else (
                    open_steps.get(last_open_step_uuid)
                    if last_open_step_uuid is not None
                    else None
                )
                if target is not None:
                    target.lines.append(ln)
            continue

        if rtype == "context.apply_compaction":
            transcript.append(
                _KimiTranscriptEntry(lines=[ln], prompt_lines=[], is_compaction=True)
            )
            _reset_open_state()
            continue

        if rtype == "context.clear":
            clear_floor = len(transcript)
            _reset_open_state()
            continue

        if rtype == "context.undo":
            if ln in paired_legacy_undo_lines:
                continue
            if has_switch and not _in_kept(ln):
                continue
            count = rec.get("count")
            if not _is_pos_int(count):
                continue
            removed_anchors = 0
            idx = len(transcript) - 1
            while idx >= clear_floor:
                ent = transcript[idx]
                if ent.is_injection:
                    idx -= 1
                    continue
                if ent.is_compaction:
                    break
                transcript.pop(idx)
                undo_superseded.update(ent.lines)
                undo_superseded.update(ent.prompt_lines)
                if ent.is_anchor:
                    while (
                        idx > clear_floor
                        and transcript[idx - 1].is_injection
                        and transcript[idx - 1].owner_prompt_id is not None
                        and ent.msg_id is not None
                        and transcript[idx - 1].owner_prompt_id == ent.msg_id
                    ):
                        inj = transcript.pop(idx - 1)
                        undo_superseded.update(inj.lines)
                        idx -= 1
                    removed_anchors += 1
                    if removed_anchors >= count:
                        break
                idx -= 1
            _reset_open_state()

    superseded = (branch_excluded_lines | undo_superseded) - control_lines
    if not superseded:
        return _passthrough_projection()

    effective = all_nonempty - superseded
    return _build_projection(
        effective_lines=frozenset(effective),
        superseded_lines=frozenset(superseded),
        unknown_lines=frozenset(),
        verification="verified",
        warnings=[],
        degraded_notice=None,
        max_effective_step=None,
        db_status=None,
    )


def project_pi_session(path: Path) -> LineProjection:
    """Compute the effective 1-based line projection for a Pi session ``.jsonl``."""
    tpath = Path(path)
    header_lines: set[int] = set()
    non_id_lines: set[int] = set()
    by_id: dict[str, tuple[int, str | None, bool]] = {}
    id_entries: list[tuple[int, str]] = []

    try:
        with tpath.open("rb") as fh:
            for line_no, raw in enumerate(fh, 1):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    non_id_lines.add(line_no)
                    continue
                if not isinstance(rec, dict):
                    non_id_lines.add(line_no)
                    continue
                if rec.get("type") == "session":
                    header_lines.add(line_no)
                    continue
                eid = rec.get("id")
                if isinstance(eid, str) and eid:
                    raw_parent = rec.get("parentId")
                    if raw_parent is None or raw_parent == "":
                        parent_id: str | None = None
                        invalid_parent = False
                    elif isinstance(raw_parent, str):
                        parent_id = raw_parent
                        invalid_parent = False
                    else:
                        parent_id = None
                        invalid_parent = True
                    by_id[eid] = (line_no, parent_id, invalid_parent)
                    id_entries.append((line_no, eid))
                else:
                    non_id_lines.add(line_no)
    except OSError as exc:
        return _passthrough_projection(
            verification="unverified",
            warnings=[f"pi_session_unreadable:{type(exc).__name__}"],
            degraded_notice="Unverified Pi session (file unreadable)",
        )

    # Legacy v1 format without entry ids: passthrough.
    if not id_entries:
        return _passthrough_projection()

    leaf_id = id_entries[-1][1]
    active_ids: set[str] = set()
    active_id_lines: set[int] = set()
    cur: str | None = leaf_id

    while cur is not None:
        if cur in active_ids or cur not in by_id:
            return _passthrough_projection(
                verification="partial",
                warnings=["pi_broken_parent_chain"],
                degraded_notice=(
                    "Partial verification (Pi parentId chain broken; keeping all lines)"
                ),
            )
        ln, parent_id, invalid_parent = by_id[cur]
        if invalid_parent:
            return _passthrough_projection(
                verification="partial",
                warnings=["pi_broken_parent_chain"],
                degraded_notice=(
                    "Partial verification (Pi parentId invalid; keeping all lines)"
                ),
            )
        active_ids.add(cur)
        active_id_lines.add(ln)
        cur = parent_id

    all_id_lines = {ln for ln, _ in id_entries}
    superseded = all_id_lines - active_id_lines
    if not superseded:
        return _passthrough_projection()

    effective = header_lines | non_id_lines | active_id_lines
    return _build_projection(
        effective_lines=frozenset(effective),
        superseded_lines=frozenset(superseded),
        unknown_lines=frozenset(),
        verification="verified",
        warnings=[],
        degraded_notice=None,
        max_effective_step=None,
        db_status=None,
    )


def _claude_parent_uuid(rec: dict[str, Any]) -> str | None:
    parent = rec.get("parentUuid")
    if isinstance(parent, str) and parent:
        return parent
    logical = rec.get("logicalParentUuid")
    if isinstance(logical, str) and logical:
        return logical
    return None


def project_claude_session(path: Path) -> LineProjection:
    """Compute the effective 1-based line projection for a Claude Code ``.jsonl``."""
    tpath = Path(path)
    all_nonempty: set[int] = set()
    by_uuid: dict[str, tuple[int, dict[str, Any]]] = {}
    uuid_lines: dict[str, list[int]] = {}
    non_side_entries: list[tuple[int, str, str | None]] = []
    mid_to_uuids: dict[str, list[str]] = {}
    tool_result_to_uuids: dict[str, list[str]] = {}
    children_by_parent: dict[str, list[str]] = {}

    try:
        with tpath.open("rb") as fh:
            for line_no, raw in enumerate(fh, 1):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                all_nonempty.add(line_no)
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                uid = rec.get("uuid")
                if not isinstance(uid, str) or not uid:
                    continue
                if rec.get("isSidechain") is True:
                    continue
                by_uuid[uid] = (line_no, rec)
                uuid_lines.setdefault(uid, []).append(line_no)
                rtype_raw = rec.get("type")
                rtype = rtype_raw if isinstance(rtype_raw, str) else None
                non_side_entries.append((line_no, uid, rtype))

                puid = rec.get("parentUuid")
                if isinstance(puid, str) and puid:
                    children_by_parent.setdefault(puid, []).append(uid)

                if rtype == "assistant":
                    msg = rec.get("message")
                    if isinstance(msg, dict):
                        mid = msg.get("id")
                        if isinstance(mid, str) and mid:
                            mid_to_uuids.setdefault(mid, []).append(uid)
                elif rtype == "user":
                    msg = rec.get("message")
                    if isinstance(msg, dict):
                        content = msg.get("content")
                        if isinstance(content, list):
                            for block in content:
                                if (
                                    isinstance(block, dict)
                                    and block.get("type") == "tool_result"
                                ):
                                    tuid = block.get("tool_use_id")
                                    if isinstance(tuid, str) and tuid:
                                        tool_result_to_uuids.setdefault(tuid, []).append(uid)
    except OSError as exc:
        return _passthrough_projection(
            verification="unverified",
            warnings=[f"claude_session_unreadable:{type(exc).__name__}"],
            degraded_notice="Unverified Claude session (file unreadable)",
        )

    if not non_side_entries:
        return _passthrough_projection()

    leaf_uid: str | None = None
    for _, uid, rtype in reversed(non_side_entries):
        if rtype in _CLAUDE_MAIN_RECORD_TYPES:
            leaf_uid = uid
            break
    if leaf_uid is None:
        return _passthrough_projection()

    active_uuids: set[str] = set()
    active_tool_result_branch: set[str] = set()
    broken_links: list[tuple[int, str]] = []
    has_cycle = False

    def _walk_from(start_uid: str) -> None:
        nonlocal has_cycle
        cur: str | None = start_uid
        path_seen: set[str] = set()
        while cur is not None:
            if cur in path_seen:
                has_cycle = True
                break
            if cur in active_uuids:
                break
            if cur not in by_uuid:
                break
            path_seen.add(cur)
            active_uuids.add(cur)
            cur_ln, rec = by_uuid[cur]
            parent = _claude_parent_uuid(rec)
            if parent is not None and parent not in by_uuid:
                broken_links.append((cur_ln, parent))
                break
            cur = parent

    _walk_from(leaf_uid)

    # Expand parallel assistant message siblings, matching tool_result rows, and
    # metadata/attachment child chains hanging off active assistant/tool_result nodes.
    changed = True
    while changed:
        changed = False
        active_mids: set[str] = set()
        active_tool_use_ids: set[str] = set()
        active_assistant_uuids: list[str] = []

        for uid in list(active_uuids):
            _, rec = by_uuid[uid]
            if rec.get("type") == "assistant":
                active_assistant_uuids.append(uid)
                msg = rec.get("message")
                if isinstance(msg, dict):
                    mid = msg.get("id")
                    if isinstance(mid, str) and mid:
                        active_mids.add(mid)
                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if (
                                isinstance(block, dict)
                                and block.get("type") == "tool_use"
                            ):
                                tid = block.get("id")
                                if isinstance(tid, str) and tid:
                                    active_tool_use_ids.add(tid)

        for mid in active_mids:
            for sib_uid in mid_to_uuids.get(mid, ()):
                if sib_uid not in active_uuids:
                    _walk_from(sib_uid)
                    changed = True

        for tid in active_tool_use_ids:
            for tr_uid in tool_result_to_uuids.get(tid, ()):
                if tr_uid not in active_tool_result_branch:
                    active_tool_result_branch.add(tr_uid)
                if tr_uid not in active_uuids:
                    _walk_from(tr_uid)
                    changed = True

        for a_uid in active_assistant_uuids:
            for child_uid in children_by_parent.get(a_uid, ()):
                if child_uid in active_uuids:
                    continue
                _, crec = by_uuid[child_uid]
                if crec.get("type") == "attachment":
                    active_uuids.add(child_uid)
                    changed = True

        stack = list(active_tool_result_branch)
        while stack:
            node = stack.pop()
            for child_uid in children_by_parent.get(node, ()):
                if child_uid in active_uuids:
                    continue
                _, crec = by_uuid[child_uid]
                ctype = crec.get("type")
                if ctype == "attachment" or (
                    ctype == "user" and crec.get("isMeta") is True
                ):
                    active_uuids.add(child_uid)
                    active_tool_result_branch.add(child_uid)
                    stack.append(child_uid)
                    changed = True

    excluded_candidates: list[tuple[int, str]] = [
        (ln, uid)
        for ln, uid, rtype in non_side_entries
        if rtype in _CLAUDE_MAIN_RECORD_TYPES and uid not in active_uuids
    ]

    if has_cycle:
        return _passthrough_projection(
            verification="partial",
            warnings=["claude_broken_parent_chain"],
            degraded_notice=(
                "Partial verification (Claude parent cycle detected; keeping all lines)"
            ),
        )

    if not excluded_candidates:
        return _passthrough_projection()

    if broken_links:
        # Never discard records when a broken parent link could explain why they
        # are unreachable from the active leaf.
        min_broken_line = min(ln for ln, _ in broken_links)

        def _attaches_to_active(uid: str) -> bool:
            seen: set[str] = set()
            cur: str | None = uid
            while cur is not None:
                if cur in active_uuids:
                    return True
                if cur in seen or cur not in by_uuid:
                    return False
                seen.add(cur)
                cur = _claude_parent_uuid(by_uuid[cur][1])
            return False

        for ln, uid in excluded_candidates:
            if ln < min_broken_line or not _attaches_to_active(uid):
                return _passthrough_projection(
                    verification="partial",
                    warnings=["claude_broken_parent_chain"],
                    degraded_notice=(
                        "Partial verification (Claude parent chain broken; keeping all lines)"
                    ),
                )

    superseded: set[int] = set()
    for ln, uid in excluded_candidates:
        superseded.add(ln)
    # If a duplicate active uuid appeared earlier and was overwritten, keep all
    # lines of active uuids effective and only mark lines of non-active uuids.
    for uid in active_uuids:
        for ln in uuid_lines.get(uid, ()):
            superseded.discard(ln)

    if not superseded:
        return _passthrough_projection()

    effective = all_nonempty - superseded
    return _build_projection(
        effective_lines=frozenset(effective),
        superseded_lines=frozenset(superseded),
        unknown_lines=frozenset(),
        verification="verified",
        warnings=[],
        degraded_notice=None,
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
    """Unified dispatch entry point for single-file session projection."""
    norm = agent.strip().lower() if isinstance(agent, str) else ""
    if norm in _AGY_AGENT_NAMES:
        return project_agy_transcript(
            path,
            session_id,
            is_live_active=is_live_active,
            timeout_s=timeout_s,
        )
    if norm in _GROK_AGENT_NAMES:
        return project_grok_updates(path)
    if norm in _KIMI_AGENT_NAMES:
        return project_kimi_wire(path)
    if norm in _PI_AGENT_NAMES:
        return project_pi_session(path)
    if norm in _CLAUDE_AGENT_NAMES:
        return project_claude_session(path)
    return _passthrough_projection()

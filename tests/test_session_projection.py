"""Unit tests for Phase 1 single-file session projection (lib/session_projection.py)."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import session_projection as sp  # noqa: E402

SID_A = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
SID_B = "11111111-2222-4333-8444-555555555555"


def _write_lines(path: Path, lines: list[str | dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered: list[str] = []
    for item in lines:
        if isinstance(item, dict):
            rendered.append(json.dumps(item, ensure_ascii=False))
        else:
            rendered.append(item)
    path.write_text("\n".join(rendered) + ("\n" if rendered else ""), encoding="utf-8")
    return path


def _make_agy_layout(
    base: Path,
    sid: str,
    *,
    is_ide: bool = False,
) -> tuple[Path, Path, Path]:
    root_name = "antigravity" if is_ide else "antigravity-cli"
    root = base / ".gemini" / root_name
    transcript = root / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
    db_path = root / "conversations" / f"{sid}.db"
    pb_path = root / "conversations" / f"{sid}.pb"
    return transcript, db_path, pb_path


def _create_agy_db(
    db_path: Path,
    *,
    cascade_ids: list[str] | None = None,
    steps: list[tuple[int, int, int]] | None = None,
    wal_mode: bool = True,
    create_steps: bool = True,
    create_meta: bool = True,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
        if create_meta:
            conn.execute(
                "CREATE TABLE trajectory_meta ("
                "trajectory_id TEXT PRIMARY KEY, "
                "cascade_id TEXT, "
                "trajectory_type INTEGER, "
                "source INTEGER)"
            )
            for idx, cid in enumerate(cascade_ids or []):
                conn.execute(
                    "INSERT INTO trajectory_meta VALUES (?, ?, 1, 1)",
                    (f"traj-{idx}", cid),
                )
        if create_steps:
            conn.execute(
                "CREATE TABLE steps ("
                "idx INTEGER PRIMARY KEY, "
                "step_type INTEGER NOT NULL DEFAULT 0, "
                "status INTEGER NOT NULL DEFAULT 0)"
            )
            for row in steps or []:
                conn.execute("INSERT INTO steps VALUES (?, ?, ?)", row)
        conn.commit()
        if wal_mode:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if wal_mode:
        # Apple system SQLite persists 0-byte -wal/-shm files on close; clean
        # them after TRUNCATE checkpoint to simulate a cleanly closed WAL DB.
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
    return db_path


class CoalesceLineRangesTests(unittest.TestCase):
    def test_coalesce_basic_and_edge_cases(self) -> None:
        self.assertEqual(sp.coalesce_line_ranges([]), [])
        self.assertEqual(sp.coalesce_line_ranges([7]), [[7, 8]])
        self.assertEqual(sp.coalesce_line_ranges({1, 2, 3, 5, 6}), [[1, 4], [5, 7]])
        self.assertEqual(
            sp.coalesce_line_ranges([10, 2, 1, 2, 3, 9, 0, -4, True]),
            [[1, 4], [9, 11]],
        )


class QueryAgyDbBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_clean_wal_db_creates_zero_sidecar_files(self) -> None:
        transcript, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(transcript, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3), (2, 132, 3)],
            wal_mode=True,
        )
        conv_dir = db_path.parent
        self.assertEqual(sorted(p.name for p in conv_dir.iterdir()), [f"{SID_A}.db"])
        mtime_before = db_path.stat().st_mtime_ns

        boundary = sp.query_agy_db_boundary(transcript, SID_A)
        self.assertEqual(boundary.status, "valid")
        self.assertEqual(boundary.min_idx, 0)
        self.assertEqual(boundary.max_idx, 2)
        self.assertEqual(boundary.row_count, 3)
        self.assertEqual(boundary.max_step_type, 132)
        self.assertEqual(boundary.max_step_status, 3)
        self.assertEqual(boundary.error, "")

        # Strictly zero -wal / -shm sidecars and DB untouched.
        self.assertEqual(sorted(p.name for p in conv_dir.iterdir()), [f"{SID_A}.db"])
        self.assertEqual(db_path.stat().st_mtime_ns, mtime_before)

    def test_uncheckpointed_wal_write_visible_via_ro_mode(self) -> None:
        transcript, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(transcript, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
            wal_mode=True,
        )

        writer = sqlite3.connect(db_path, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO steps VALUES (2, 14, 3)")
        writer.execute("INSERT INTO steps VALUES (3, 15, 3)")
        writer.execute("COMMIT")

        wal_file = db_path.with_name(db_path.name + "-wal")
        self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)

        boundary = sp.query_agy_db_boundary(transcript, SID_A)
        self.assertEqual(boundary.status, "valid")
        self.assertEqual(boundary.min_idx, 0)
        self.assertEqual(boundary.max_idx, 3)
        self.assertEqual(boundary.row_count, 4)
        self.assertEqual(boundary.max_step_type, 15)
        self.assertEqual(boundary.max_step_status, 3)

    def test_post_immutable_wal_recheck_reads_new_wal_commit(self) -> None:
        transcript, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(transcript, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3)],
            wal_mode=True,
        )

        real_query = sp._query_agy_sqlite
        seen_uris: list[str] = []
        writer_holder: list[sqlite3.Connection] = []

        def _fake_query(uri: str, raw_sid: str, *, pb_nonempty: bool, timeout_s: float):
            seen_uris.append(uri)
            result = real_query(uri, raw_sid, pb_nonempty=pb_nonempty, timeout_s=timeout_s)
            if "immutable=1" in uri:
                w = sqlite3.connect(db_path, isolation_level=None)
                writer_holder.append(w)
                w.execute("PRAGMA wal_autocheckpoint=0")
                w.execute("BEGIN IMMEDIATE")
                w.execute("INSERT INTO steps VALUES (1, 15, 3)")
                w.execute("COMMIT")
            return result

        try:
            with patch.object(sp, "_query_agy_sqlite", side_effect=_fake_query):
                boundary = sp.query_agy_db_boundary(transcript, SID_A)
        finally:
            for w in writer_holder:
                w.close()

        self.assertEqual(len(seen_uris), 2)
        self.assertIn("immutable=1", seen_uris[0])
        self.assertNotIn("immutable=1", seen_uris[1])
        self.assertEqual(boundary.status, "valid")
        self.assertEqual(boundary.max_idx, 1)
        self.assertEqual(boundary.row_count, 2)

    def test_two_row_trajectory_meta_same_cascade_id_is_valid(self) -> None:
        transcript, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(transcript, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A, SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
        )
        boundary = sp.query_agy_db_boundary(transcript, SID_A)
        self.assertEqual(boundary.status, "valid")
        self.assertEqual(boundary.max_idx, 1)
        self.assertEqual(boundary.row_count, 2)

    def test_mismatched_trajectory_meta_variants(self) -> None:
        # Wrong single cascade_id
        t1, db1, _ = _make_agy_layout(self.root / "c1", SID_A)
        _write_lines(t1, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db1, cascade_ids=[SID_B], steps=[(0, 14, 3)])
        self.assertEqual(sp.query_agy_db_boundary(t1, SID_A).status, "mismatched_meta")

        # Mixed cascade_ids (SID_A + SID_B)
        t2, db2, _ = _make_agy_layout(self.root / "c2", SID_A)
        _write_lines(t2, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db2, cascade_ids=[SID_A, SID_B], steps=[(0, 14, 3)])
        self.assertEqual(sp.query_agy_db_boundary(t2, SID_A).status, "mismatched_meta")

        # Empty trajectory_meta table
        t3, db3, _ = _make_agy_layout(self.root / "c3", SID_A)
        _write_lines(t3, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db3, cascade_ids=[], steps=[(0, 14, 3)])
        self.assertEqual(sp.query_agy_db_boundary(t3, SID_A).status, "mismatched_meta")

        # Missing trajectory_meta table
        t4, db4, _ = _make_agy_layout(self.root / "c4", SID_A)
        _write_lines(t4, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db4, steps=[(0, 14, 3)], create_meta=False)
        self.assertEqual(sp.query_agy_db_boundary(t4, SID_A).status, "mismatched_meta")

    def test_missing_and_proto_only(self) -> None:
        t1, _, pb1 = _make_agy_layout(self.root / "m1", SID_A)
        _write_lines(t1, [{"step_index": 0, "type": "USER_INPUT"}])
        self.assertEqual(sp.query_agy_db_boundary(t1, SID_A).status, "missing")

        # 0-byte .pb still counts as missing
        pb1.parent.mkdir(parents=True, exist_ok=True)
        pb1.write_bytes(b"")
        self.assertEqual(sp.query_agy_db_boundary(t1, SID_A).status, "missing")

        # Non-empty .pb without .db is proto_only
        pb1.write_bytes(b"proto-bytes")
        self.assertEqual(sp.query_agy_db_boundary(t1, SID_A).status, "proto_only")

    def test_empty_shell_and_shadowed_proto_never_open_zero_byte_db(self) -> None:
        t1, db1, pb1 = _make_agy_layout(self.root / "s1", SID_A)
        _write_lines(t1, [{"step_index": 0, "type": "USER_INPUT"}])
        db1.parent.mkdir(parents=True, exist_ok=True)
        db1.write_bytes(b"")

        with patch.object(sp, "_query_agy_sqlite", side_effect=AssertionError("must not open 0B db")):
            b_empty = sp.query_agy_db_boundary(t1, SID_A)
            self.assertEqual(b_empty.status, "empty_shell")
            self.assertIsNone(b_empty.max_idx)

            pb1.write_bytes(b"nonempty-pb")
            b_shadow = sp.query_agy_db_boundary(t1, SID_A)
            self.assertEqual(b_shadow.status, "shadowed_proto")
            self.assertIsNone(b_shadow.max_idx)

        self.assertEqual(sorted(p.name for p in db1.parent.iterdir()), [f"{SID_A}.db", f"{SID_A}.pb"])

    def test_empty_steps_table_returns_empty_shell_or_shadowed_proto(self) -> None:
        t1, db1, pb1 = _make_agy_layout(self.root / "es1", SID_A)
        _write_lines(t1, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db1, cascade_ids=[SID_A], steps=[])

        b1 = sp.query_agy_db_boundary(t1, SID_A)
        self.assertEqual(b1.status, "empty_shell")
        self.assertIsNone(b1.max_idx)
        self.assertEqual(b1.row_count, 0)

        pb1.write_bytes(b"proto-payload")
        b2 = sp.query_agy_db_boundary(t1, SID_A)
        self.assertEqual(b2.status, "shadowed_proto")
        self.assertIsNone(b2.max_idx)

    def test_incomplete_shell_for_non_contiguous_steps_and_missing_table(self) -> None:
        # min_idx != 0
        t1, db1, _ = _make_agy_layout(self.root / "ic1", SID_A)
        _write_lines(t1, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db1, cascade_ids=[SID_A], steps=[(1, 14, 3), (2, 15, 3)])
        self.assertEqual(sp.query_agy_db_boundary(t1, SID_A).status, "incomplete_shell")

        # Gap in step indices (count != max_idx + 1)
        t2, db2, _ = _make_agy_layout(self.root / "ic2", SID_A)
        _write_lines(t2, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db2, cascade_ids=[SID_A], steps=[(0, 14, 3), (2, 15, 3)])
        self.assertEqual(sp.query_agy_db_boundary(t2, SID_A).status, "incomplete_shell")

        # Missing steps table without .pb -> incomplete_shell; with .pb -> shadowed_proto
        t3, db3, pb3 = _make_agy_layout(self.root / "ic3", SID_A)
        _write_lines(t3, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db3, cascade_ids=[SID_A], create_steps=False)
        self.assertEqual(sp.query_agy_db_boundary(t3, SID_A).status, "incomplete_shell")
        pb3.write_bytes(b"proto")
        self.assertEqual(sp.query_agy_db_boundary(t3, SID_A).status, "shadowed_proto")

    def test_lock_timeout_and_corrupt_db_degrade_to_busy_or_unreadable(self) -> None:
        # 1. Real WAL-mode exclusive lock timeout
        t1, db1, _ = _make_agy_layout(self.root / "lk1", SID_A)
        _write_lines(t1, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(db1, cascade_ids=[SID_A], steps=[(0, 14, 3)], wal_mode=True)

        locker = sqlite3.connect(db1, isolation_level=None)
        try:
            locker.execute("PRAGMA wal_autocheckpoint=0")
            locker.execute("BEGIN IMMEDIATE")
            locker.execute("INSERT INTO steps VALUES (1, 15, 3)")
            locker.execute("COMMIT")
            locker.execute("PRAGMA locking_mode=EXCLUSIVE")
            locker.execute("BEGIN EXCLUSIVE")
            locker.execute("INSERT INTO steps VALUES (2, 14, 3)")

            boundary = sp.query_agy_db_boundary(t1, SID_A, timeout_s=0.03)
            self.assertEqual(boundary.status, "busy_or_unreadable")
            self.assertTrue(boundary.error)
        finally:
            try:
                locker.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            locker.close()

        # 2. Corrupt non-SQLite bytes -> busy_or_unreadable, zero sidecars
        t2, db2, _ = _make_agy_layout(self.root / "lk2", SID_A)
        _write_lines(t2, [{"step_index": 0, "type": "USER_INPUT"}])
        db2.parent.mkdir(parents=True, exist_ok=True)
        db2.write_bytes(b"not a valid sqlite database payload")
        b2 = sp.query_agy_db_boundary(t2, SID_A)
        self.assertEqual(b2.status, "busy_or_unreadable")
        self.assertTrue(b2.error)
        self.assertEqual(sorted(p.name for p in db2.parent.iterdir()), [f"{SID_A}.db"])

    def test_ide_root_isolation_and_path_traversal_rejection(self) -> None:
        cli_t, cli_db, _ = _make_agy_layout(self.root, SID_A, is_ide=False)
        ide_t, ide_db, _ = _make_agy_layout(self.root, SID_A, is_ide=True)
        _write_lines(cli_t, [{"step_index": 0, "type": "USER_INPUT"}])
        _write_lines(ide_t, [{"step_index": 0, "type": "USER_INPUT"}])
        _create_agy_db(
            cli_db,
            cascade_ids=[SID_A],
            steps=[(i, 14 if i % 2 == 0 else 15, 3) for i in range(6)],
        )
        _create_agy_db(
            ide_db,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
        )

        # CLI reads CLI DB (max=5)
        b_cli = sp.query_agy_db_boundary(cli_t, SID_A)
        self.assertEqual(b_cli.status, "valid")
        self.assertEqual(b_cli.max_idx, 5)

        # IDE with ide/ prefix reads IDE DB only (max=1)
        b_ide = sp.query_agy_db_boundary(ide_t, f"ide/{SID_A}")
        self.assertEqual(b_ide.status, "valid")
        self.assertEqual(b_ide.max_idx, 1)

        # IDE with missing DB must NEVER fall back to CLI DB
        ide_db.unlink()
        b_ide_missing = sp.query_agy_db_boundary(ide_t, f"ide/{SID_A}")
        self.assertEqual(b_ide_missing.status, "missing")

        # ide/ prefix against CLI transcript must NOT strip ide/ or read CLI DB
        b_cross = sp.query_agy_db_boundary(cli_t, f"ide/{SID_A}")
        self.assertEqual(b_cross.status, "invalid_sid")

        # Path traversal and invalid SIDs rejected
        for bad_sid in (
            "",
            ".",
            "..",
            "../evil",
            "a/b",
            "a\\b",
            f"ide/../{SID_A}",
            f"ide/{SID_A}/extra",
            ".hidden",
            "bad\x00sid",
            "has space",
        ):
            res = sp.query_agy_db_boundary(ide_t, bad_sid)
            self.assertEqual(res.status, "invalid_sid", msg=f"bad_sid={bad_sid!r}")

        # Standalone non-brain path does not crash and returns missing
        standalone = self.root / "standalone_transcript.jsonl"
        _write_lines(standalone, [{"step_index": 0, "type": "USER_INPUT"}])
        self.assertEqual(sp.query_agy_db_boundary(standalone, SID_A).status, "missing")


class ProjectAgyTranscriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_no_step_index_synthetic_fixture_passthrough(self) -> None:
        t, _, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"type": "USER_INPUT", "content": "hello"},
                {"type": "PLANNER_RESPONSE", "content": "world"},
            ],
        )
        proj = sp.project_agy_transcript(t, SID_A)
        self.assertIsNone(proj.effective_lines)
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.unknown_lines, frozenset())
        self.assertEqual(proj.effective_line_ranges, [])
        self.assertEqual(proj.superseded_records, 0)
        self.assertEqual(proj.unknown_records, 0)
        self.assertEqual(proj.verification, "inferred")
        self.assertEqual(proj.warnings, [])
        self.assertIsNone(proj.degraded_notice)

    def test_monotonic_stack_does_not_resurrect_rewound_steps(self) -> None:
        """Sequence 0,1,2,3,1,4 must supersede lines for 1,2,3 and never resurrect 2,3."""
        t, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "u0"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "p1"}, # L2 (popped)
                {"step_index": 2, "type": "USER_INPUT", "content": "u2"},       # L3 (popped)
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "p3"}, # L4 (popped)
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "p1b"},# L5
                {"step_index": 4, "type": "PLANNER_RESPONSE", "content": "p4"}, # L6
            ],
        )
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3), (2, 132, 3), (3, 132, 3), (4, 15, 3)],
        )

        proj = sp.project_agy_transcript(t, SID_A)
        self.assertEqual(proj.effective_lines, frozenset({1, 5, 6}))
        self.assertEqual(proj.superseded_lines, frozenset({2, 3, 4}))
        self.assertEqual(proj.unknown_lines, frozenset())
        self.assertEqual(proj.effective_line_ranges, [[1, 2], [5, 7]])
        self.assertEqual(proj.superseded_records, 3)
        self.assertEqual(proj.unknown_records, 0)
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])
        self.assertIsNone(proj.degraded_notice)
        self.assertEqual(proj.max_effective_step, 4)
        self.assertEqual(proj.db_status, "valid")

    def test_same_step_index_replacement_uses_ge_pop(self) -> None:
        t, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},        # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"},  # L2 replaced by L3
                {"step_index": 1, "type": "PLANNER_RESPONSE"},  # L3
                {"step_index": 2, "type": "USER_INPUT"},        # L4 replaced by L5
                {"step_index": 2, "type": "USER_INPUT"},        # L5
            ],
        )
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3), (2, 14, 3)],
        )

        proj = sp.project_agy_transcript(t, SID_A)
        self.assertEqual(proj.effective_lines, frozenset({1, 3, 5}))
        self.assertEqual(proj.superseded_lines, frozenset({2, 4}))
        self.assertEqual(proj.effective_line_ranges, [[1, 2], [3, 4], [5, 6]])
        self.assertEqual(proj.superseded_records, 2)
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])
        self.assertIsNone(proj.degraded_notice)

    def test_checkpoint_across_compaction_rewind_and_tail_boundary(self) -> None:
        # 1. Rewind across CHECKPOINT supersedes the CHECKPOINT and following steps
        t1, db1, _ = _make_agy_layout(self.root / "cp1", SID_A)
        _write_lines(
            t1,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L2
                {"step_index": 2, "type": "USER_INPUT"},       # L3 (popped)
                {"step_index": 3, "type": "CHECKPOINT"},       # L4 (popped)
                {"step_index": 4, "type": "PLANNER_RESPONSE"}, # L5 (popped)
                {"step_index": 2, "type": "USER_INPUT"},       # L6
                {"step_index": 3, "type": "PLANNER_RESPONSE"}, # L7
            ],
        )
        _create_agy_db(
            db1,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3), (2, 14, 3), (3, 15, 3)],
        )
        p1 = sp.project_agy_transcript(t1, SID_A)
        self.assertEqual(p1.effective_lines, frozenset({1, 2, 6, 7}))
        self.assertEqual(p1.superseded_lines, frozenset({3, 4, 5}))
        self.assertEqual(p1.effective_line_ranges, [[1, 3], [6, 8]])
        self.assertEqual(p1.verification, "verified")
        self.assertEqual(p1.warnings, [])
        self.assertIsNone(p1.degraded_notice)

        # 2. Tail rewind stopping right on a CHECKPOINT step passes boundary check
        t2, db2, _ = _make_agy_layout(self.root / "cp2", SID_A)
        _write_lines(
            t2,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "CHECKPOINT"},       # L2 (D=1)
                {"step_index": 2, "type": "USER_INPUT"},       # L3 (trimmed)
                {"step_index": 3, "type": "PLANNER_RESPONSE"}, # L4 (trimmed)
            ],
        )
        _create_agy_db(
            db2,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
        )
        p2 = sp.project_agy_transcript(t2, SID_A)
        self.assertEqual(p2.effective_lines, frozenset({1, 2}))
        self.assertEqual(p2.superseded_lines, frozenset({3, 4}))
        self.assertEqual(p2.verification, "verified")
        self.assertEqual(p2.warnings, [])
        self.assertIsNone(p2.degraded_notice)

    def test_d_greater_than_l_zero_false_trim_and_no_warning(self) -> None:
        t, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},  # L1
            ],
        )
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 17, 3)],
        )
        proj = sp.project_agy_transcript(t, SID_A)
        self.assertEqual(proj.effective_lines, frozenset({1}))
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.unknown_lines, frozenset())
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])
        self.assertIsNone(proj.degraded_notice)
        self.assertEqual(proj.max_effective_step, 0)

    def test_d_less_than_l_stable_rewind_tail_trims_cleanly(self) -> None:
        t, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L2 (D=1)
                {"step_index": 2, "type": "USER_INPUT"},       # L3 (rewound tail)
                {"step_index": 3, "type": "PLANNER_RESPONSE"}, # L4 (rewound tail)
            ],
        )
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
        )
        os.utime(t, (1000.0, 1000.0))

        # Inactive session -> immediate verified trim
        p_idle = sp.project_agy_transcript(t, SID_A, is_live_active=False, now=1001.0)
        self.assertEqual(p_idle.effective_lines, frozenset({1, 2}))
        self.assertEqual(p_idle.superseded_lines, frozenset({3, 4}))
        self.assertEqual(p_idle.unknown_lines, frozenset())
        self.assertEqual(p_idle.effective_line_ranges, [[1, 3]])
        self.assertEqual(p_idle.superseded_records, 2)
        self.assertEqual(p_idle.verification, "verified")
        self.assertEqual(p_idle.warnings, [])
        self.assertIsNone(p_idle.degraded_notice)
        self.assertEqual(p_idle.max_effective_step, 1)

        # Live active session, but mtime >= 3s old -> still trims cleanly as verified
        p_stale_live = sp.project_agy_transcript(t, SID_A, is_live_active=True, now=1010.0)
        self.assertEqual(p_stale_live.effective_lines, frozenset({1, 2}))
        self.assertEqual(p_stale_live.superseded_lines, frozenset({3, 4}))
        self.assertEqual(p_stale_live.unknown_lines, frozenset())
        self.assertEqual(p_stale_live.verification, "verified")
        self.assertEqual(p_stale_live.warnings, [])
        self.assertIsNone(p_stale_live.degraded_notice)

    def test_d_less_than_l_active_streaming_tail_marks_unknown_not_superseded(self) -> None:
        t, _, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L2 (D=1)
                {"step_index": 2, "type": "USER_INPUT"},       # L3 (streaming)
                {"step_index": 3, "type": "PLANNER_RESPONSE"}, # L4 (streaming)
            ],
        )
        os.utime(t, (2000.0, 2000.0))

        calls = 0

        def _lagging_db(_p: Path, _sid: str) -> sp.AgyDbBoundary:
            nonlocal calls
            calls += 1
            return sp.AgyDbBoundary(
                status="valid",
                max_idx=1,
                min_idx=0,
                row_count=2,
                max_step_type=15,
                max_step_status=3,
            )

        proj = sp.project_agy_transcript(
            t,
            SID_A,
            is_live_active=True,
            now=2001.5,
            db_boundary_fn=_lagging_db,
        )
        self.assertEqual(calls, 2)  # initial + exactly 1 bounded retry
        self.assertEqual(proj.effective_lines, frozenset({1, 2}))
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.unknown_lines, frozenset({3, 4}))
        self.assertEqual(proj.superseded_records, 0)
        self.assertEqual(proj.unknown_records, 2)
        self.assertEqual(proj.verification, "partial")
        self.assertEqual(proj.warnings, ["agy_db_active_tail_unverified"])
        self.assertIsNotNone(proj.degraded_notice)
        self.assertEqual(proj.max_effective_step, 1)

    def test_d_less_than_l_retry_catches_up_when_live_or_stat_changed(self) -> None:
        t, _, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},
                {"step_index": 1, "type": "PLANNER_RESPONSE"},
                {"step_index": 2, "type": "USER_INPUT"},
            ],
        )

        # 1. is_live_active triggers 1 retry; DB catches up on 2nd call
        responses = iter(
            [
                sp.AgyDbBoundary("valid", 1, 0, 2, 15, 3),
                sp.AgyDbBoundary("valid", 2, 0, 3, 14, 3),
            ]
        )
        calls = 0

        def _catching_up(_p: Path, _sid: str, *, timeout_s: float = 0.05) -> sp.AgyDbBoundary:
            nonlocal calls
            calls += 1
            return next(responses)

        proj = sp.project_agy_transcript(
            t,
            SID_A,
            is_live_active=True,
            db_boundary_fn=_catching_up,
        )
        self.assertEqual(calls, 2)
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 3}))
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.unknown_lines, frozenset())
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])
        self.assertIsNone(proj.degraded_notice)

        # 2. stat_changed with is_live_active=False also triggers 1 retry
        responses2 = iter(
            [
                sp.AgyDbBoundary("valid", 1, 0, 2, 15, 3),
                sp.AgyDbBoundary("valid", 2, 0, 3, 14, 3),
            ]
        )
        stat_calls = 0
        real_stat_sig = sp._stat_sig

        def _mutating_stat_sig(p: Path):
            nonlocal stat_calls
            stat_calls += 1
            sig = real_stat_sig(p)
            assert sig is not None
            # Simulate mtime/size shift between stat_before (#1) and stat_after (#2)
            if stat_calls == 2:
                return (sig[0], sig[1], sig[2] + 10, sig[3] + 1000)
            return sig

        calls2 = 0

        def _catching_up2(_p: Path, _sid: str) -> sp.AgyDbBoundary:
            nonlocal calls2
            calls2 += 1
            return next(responses2)

        with patch.object(sp, "_stat_sig", side_effect=_mutating_stat_sig):
            proj2 = sp.project_agy_transcript(
                t,
                SID_A,
                is_live_active=False,
                db_boundary_fn=_catching_up2,
            )
        self.assertEqual(calls2, 2)
        self.assertEqual(proj2.verification, "verified")
        self.assertEqual(proj2.effective_lines, frozenset({1, 2, 3}))

    def test_d_less_than_l_before_last_rewind_point_still_supersedes_even_when_fresh(self) -> None:
        t, _, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L2 (D=1)
                {"step_index": 2, "type": "USER_INPUT"},       # L3 (< last_rewind_line=5)
                {"step_index": 3, "type": "PLANNER_RESPONSE"}, # L4 (popped by L5)
                {"step_index": 3, "type": "PLANNER_RESPONSE"}, # L5 (last_rewind_line)
            ],
        )
        os.utime(t, (3000.0, 3000.0))
        proj = sp.project_agy_transcript(
            t,
            SID_A,
            is_live_active=True,
            now=3000.5,
            db_boundary_fn=lambda _p, _sid: sp.AgyDbBoundary("valid", 1, 0, 2, 15, 3),
        )
        # Tail contains L3 which precedes last_rewind_line (L5) -> rewound tail, not active stream
        self.assertEqual(proj.effective_lines, frozenset({1, 2}))
        self.assertEqual(proj.superseded_lines, frozenset({3, 4, 5}))
        self.assertEqual(proj.unknown_lines, frozenset())
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])

    def test_d_less_than_l_boundary_type_contradiction_does_not_hard_trim(self) -> None:
        t, _, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L2 (transcript says PLANNER_RESPONSE)
                {"step_index": 2, "type": "USER_INPUT"},       # L3
            ],
        )
        # DB says step 1 is type 14 (USER_INPUT) -> explicit contradiction!
        proj = sp.project_agy_transcript(
            t,
            SID_A,
            db_boundary_fn=lambda _p, _sid: sp.AgyDbBoundary("valid", 1, 0, 2, 14, 3),
        )
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 3}))
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.unknown_lines, frozenset())
        self.assertEqual(proj.verification, "partial")
        self.assertEqual(proj.warnings, ["agy_db_boundary_mismatch"])
        self.assertIsNotNone(proj.degraded_notice)

        # Unknown DB step_type (e.g. 99) must NOT be treated as contradiction
        proj_unknown = sp.project_agy_transcript(
            t,
            SID_A,
            db_boundary_fn=lambda _p, _sid: sp.AgyDbBoundary("valid", 1, 0, 2, 99, 3),
        )
        self.assertEqual(proj_unknown.effective_lines, frozenset({1, 2}))
        self.assertEqual(proj_unknown.superseded_lines, frozenset({3}))
        self.assertEqual(proj_unknown.verification, "verified")
        self.assertEqual(proj_unknown.warnings, [])

    def test_inferred_and_unverified_db_status_handling(self) -> None:
        t, _, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},       # L1
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L2 (popped)
                {"step_index": 1, "type": "PLANNER_RESPONSE"}, # L3
            ],
        )

        # missing / proto_only / shadowed_proto -> inferred, no warnings, no degraded_notice
        for status in ("missing", "proto_only", "shadowed_proto"):
            proj = sp.project_agy_transcript(
                t,
                SID_A,
                db_boundary_fn=lambda _p, _sid, s=status: sp.AgyDbBoundary(status=s),
            )
            self.assertEqual(proj.effective_lines, frozenset({1, 3}))
            self.assertEqual(proj.superseded_lines, frozenset({2}))
            self.assertEqual(proj.verification, "inferred")
            self.assertEqual(proj.warnings, [])
            self.assertIsNone(proj.degraded_notice)
            self.assertEqual(proj.db_status, status)

        # busy_or_unreadable / mismatched_meta / incomplete_shell / empty_shell / invalid_sid -> unverified
        for status in (
            "busy_or_unreadable",
            "mismatched_meta",
            "incomplete_shell",
            "empty_shell",
            "invalid_sid",
        ):
            proj = sp.project_agy_transcript(
                t,
                SID_A,
                db_boundary_fn=lambda _p, _sid, s=status: sp.AgyDbBoundary(status=s),
            )
            self.assertEqual(proj.effective_lines, frozenset({1, 3}))
            self.assertEqual(proj.superseded_lines, frozenset({2}))
            self.assertEqual(proj.verification, "unverified")
            self.assertEqual(proj.warnings, [f"agy_db_unverified:{status}"])
            self.assertIsNotNone(proj.degraded_notice)
            self.assertEqual(proj.db_status, status)

    def test_bad_json_bool_negative_and_non_step_lines_preserved(self) -> None:
        t, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},                # L1 (stack)
                "{corrupted json line",                                 # L2 (skipped, no pop)
                {"step_index": False, "type": "USER_INPUT"},            # L3 (bool, no pop, kept)
                {"step_index": True, "type": "PLANNER_RESPONSE"},       # L4 (bool, no pop, kept)
                {"step_index": -1, "type": "USER_INPUT"},               # L5 (neg, no pop, kept)
                {"type": "SYSTEM_MESSAGE", "content": "no step index"}, # L6 (no si, kept)
                {"step_index": 1, "type": "PLANNER_RESPONSE"},          # L7 (popped by L8)
                {"step_index": 1, "type": "PLANNER_RESPONSE"},          # L8 (stack)
            ],
        )
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
        )

        proj = sp.project_agy_transcript(t, SID_A)
        # L1 and L8 from stack; L3, L4, L5, L6 preserved as non-step lines; L2 bad JSON skipped; L7 superseded
        self.assertEqual(proj.effective_lines, frozenset({1, 3, 4, 5, 6, 8}))
        self.assertEqual(proj.superseded_lines, frozenset({7}))
        self.assertEqual(proj.effective_line_ranges, [[1, 2], [3, 7], [8, 9]])
        self.assertEqual(proj.superseded_records, 1)
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])

        # File with ONLY invalid step_index values behaves as no-step-index fixture
        t2, _, _ = _make_agy_layout(self.root / "only_invalid", SID_A)
        _write_lines(
            t2,
            [
                "{broken",
                {"step_index": False, "type": "USER_INPUT"},
                {"step_index": -5, "type": "PLANNER_RESPONSE"},
                {"step_index": "0", "type": "USER_INPUT"},
            ],
        )
        p2 = sp.project_agy_transcript(t2, SID_A)
        self.assertIsNone(p2.effective_lines)
        self.assertEqual(p2.verification, "inferred")
        self.assertEqual(p2.warnings, [])
        self.assertIsNone(p2.degraded_notice)


class ProjectSourceFileDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_dispatches_antigravity_and_passes_through_other_agents(self) -> None:
        t, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t,
            [
                {"step_index": 0, "type": "USER_INPUT"},
                {"step_index": 1, "type": "PLANNER_RESPONSE"},
                {"step_index": 1, "type": "PLANNER_RESPONSE"},
            ],
        )
        _create_agy_db(
            db_path,
            cascade_ids=[SID_A],
            steps=[(0, 14, 3), (1, 15, 3)],
        )

        p_agy = sp.project_source_file("antigravity", t, SID_A)
        self.assertEqual(p_agy.effective_lines, frozenset({1, 3}))
        self.assertEqual(p_agy.superseded_lines, frozenset({2}))
        self.assertEqual(p_agy.verification, "verified")

        for other_agent in ("codex", "claude", "dsh", "grok", "pi", "kimi", "mcode"):
            p_other = sp.project_source_file(other_agent, t, SID_A)
            self.assertIsNone(p_other.effective_lines)
            self.assertEqual(p_other.superseded_lines, frozenset())
            self.assertEqual(p_other.unknown_lines, frozenset())
            self.assertEqual(p_other.effective_line_ranges, [])
            self.assertEqual(p_other.superseded_records, 0)
            self.assertEqual(p_other.unknown_records, 0)
            self.assertEqual(p_other.verification, "verified")
            self.assertEqual(p_other.warnings, [])
            self.assertIsNone(p_other.degraded_notice)


if __name__ == "__main__":
    unittest.main()

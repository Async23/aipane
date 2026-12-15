"""Unit tests for single-file session projection (lib/session_projection.py)."""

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


def _grok_user(
    text: str,
    *,
    prompt_index: int | None = None,
    host_turn: bool = False,
    content_type: str = "text",
    method: str = "session/update",
) -> dict:
    meta: dict = {}
    if prompt_index is not None:
        meta["promptIndex"] = prompt_index
    if host_turn:
        meta["hostTurn"] = True
    content = {"type": content_type, "text": text} if content_type == "text" else {"type": content_type}
    upd: dict = {"sessionUpdate": "user_message_chunk", "content": content}
    if meta:
        upd["_meta"] = meta
    return {"method": method, "params": {"update": upd}}


def _grok_agent(text: str, *, host_turn: bool = False) -> dict:
    upd: dict = {
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": text},
    }
    if host_turn:
        upd["_meta"] = {"hostTurn": True}
    return {"method": "session/update", "params": {"update": upd}}


def _grok_tool(name: str) -> dict:
    return {
        "method": "session/update",
        "params": {"update": {"sessionUpdate": "tool_call", "title": name}},
    }


def _grok_rewind(target: int, *, camel: bool = False) -> dict:
    key = "targetPromptIndex" if camel else "target_prompt_index"
    return {
        "method": "_x.ai/session/update",
        "params": {"update": {"sessionUpdate": "rewind_marker", key: target}},
    }


def _grok_checkpoint(prompt_index_at_compaction: int) -> dict:
    return {
        "method": "_x.ai/session/update",
        "params": {
            "update": {
                "sessionUpdate": "compaction_checkpoint",
                "prompt_index_at_compaction": prompt_index_at_compaction,
            }
        },
    }


class ProjectGrokUpdatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_no_rewind_marker_passthrough_including_text_mention(self) -> None:
        p = _write_lines(
            self.root / "updates.jsonl",
            [
                _grok_user("discuss rewind_marker semantics", prompt_index=0),
                _grok_agent("sure, rewind_marker is an xAI update"),
            ],
        )
        proj = sp.project_grok_updates(p)
        self.assertIsNone(proj.effective_lines)
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.superseded_records, 0)
        self.assertEqual(proj.verification, "verified")
        self.assertEqual(proj.warnings, [])
        self.assertIsNone(proj.degraded_notice)

    def test_marked_rewind_preserves_multi_chunk_prompt_and_excludes_control_line(self) -> None:
        p = _write_lines(
            self.root / "updates.jsonl",
            [
                {"method": "_x.ai/session/update", "params": {"update": {"sessionUpdate": "hook_execution"}}},  # L1 preamble
                _grok_user("[Image #1] q0", prompt_index=0),                                                    # L2 turn 0
                {"method": "_x.ai/session/update", "params": {"update": {"sessionUpdate": "image_compressed"}}},  # L3 turn 0
                _grok_user("", prompt_index=0, content_type="image"),                                           # L4 turn 0 (same pi=0)
                _grok_agent("a0"),                                                                              # L5 turn 0
                _grok_user("q1 kept", prompt_index=1),                                                          # L6 turn 1
                _grok_agent("a1 kept"),                                                                         # L7 turn 1
                _grok_user("q2 abandoned", prompt_index=2),                                                     # L8 turn 2 (sup)
                _grok_tool("read_file"),                                                                        # L9 turn 2 (sup)
                _grok_agent("a2 abandoned"),                                                                    # L10 turn 2 (sup)
                _grok_rewind(2),                                                                                # L11 control
                _grok_user("q2 retry", prompt_index=2),                                                         # L12 turn 2 new
                _grok_agent("a2 retry"),                                                                        # L13 turn 2 new
            ],
        )
        proj = sp.project_grok_updates(p)
        self.assertEqual(proj.superseded_lines, frozenset({8, 9, 10}))
        self.assertEqual(proj.superseded_records, 3)
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 3, 4, 5, 6, 7, 11, 12, 13}))
        self.assertEqual(proj.effective_line_ranges, [[1, 8], [11, 14]])
        self.assertEqual(proj.verification, "verified")

    def test_repeated_rewind_idempotent_noop_and_in_progress_discard(self) -> None:
        p = _write_lines(
            self.root / "updates.jsonl",
            [
                _grok_user("q0", prompt_index=0),      # L1
                _grok_agent("a0"),                     # L2
                _grok_user("q1 try1", prompt_index=1), # L3 (sup)
                _grok_rewind(1),                       # L4 control (discards unclosed L3)
                _grok_rewind(1),                       # L5 control (idempotent no-op)
                _grok_user("q1 try2", prompt_index=1), # L6 (sup)
                _grok_agent("a1 try2"),                # L7 (sup)
                _grok_rewind(1, camel=True),           # L8 control (camelCase targetPromptIndex)
                _grok_rewind(99),                      # L9 control (out-of-range no-op)
                _grok_user("q1 final", prompt_index=1),# L10
                _grok_agent("a1 final"),               # L11
            ],
        )
        proj = sp.project_grok_updates(p)
        self.assertEqual(proj.superseded_lines, frozenset({3, 6, 7}))
        self.assertEqual(proj.superseded_records, 3)
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 4, 5, 8, 9, 10, 11}))
        self.assertEqual(proj.verification, "verified")

        # Pure no-op rewind file passes through with 0 superseded records
        p_noop = _write_lines(
            self.root / "noop.jsonl",
            [
                _grok_user("q0", prompt_index=0),
                _grok_agent("a0"),
                _grok_rewind(5),
            ],
        )
        proj_noop = sp.project_grok_updates(p_noop)
        self.assertIsNone(proj_noop.effective_lines)
        self.assertEqual(proj_noop.superseded_records, 0)
        self.assertEqual(proj_noop.verification, "verified")

    def test_rewind_to_zero_host_turn_phantom_and_unmarked_compaction(self) -> None:
        # 1. target == 0 clears all turns, keeps preamble & control line
        p0 = _write_lines(
            self.root / "zero.jsonl",
            [
                {"method": "_x.ai/session/update", "params": {"update": {"sessionUpdate": "hook_execution"}}},  # L1
                _grok_user("q0", prompt_index=0),                                                               # L2 (sup)
                _grok_agent("a0"),                                                                              # L3 (sup)
                _grok_rewind(0),                                                                                # L4 control
            ],
        )
        proj0 = sp.project_grok_updates(p0)
        self.assertEqual(proj0.superseded_lines, frozenset({2, 3}))
        self.assertEqual(proj0.effective_lines, frozenset({1, 4}))
        self.assertEqual(proj0.superseded_records, 2)

        # 2. hostTurn and mid-turn unmarked phantom after markers do not advance turn index
        p_host = _write_lines(
            self.root / "host.jsonl",
            [
                _grok_user("q0", prompt_index=0),             # L1 turn 0
                _grok_user("host injected", host_turn=True),  # L2 turn 0 (hostTurn ignored)
                _grok_user("mid-turn phantom"),               # L3 turn 0 (unmarked after marker)
                _grok_agent("a0"),                            # L4 turn 0
                _grok_user("q1", prompt_index=1),             # L5 turn 1 (sup)
                _grok_agent("a1"),                            # L6 turn 1 (sup)
                _grok_rewind(1),                              # L7 control
                _grok_user("q1 new", prompt_index=1),         # L8 turn 1 new
            ],
        )
        proj_host = sp.project_grok_updates(p_host)
        self.assertEqual(proj_host.superseded_lines, frozenset({5, 6}))
        self.assertEqual(proj_host.effective_lines, frozenset({1, 2, 3, 4, 7, 8}))

        # 3. Unmarked legacy session across compaction_checkpoint
        p_cp = _write_lines(
            self.root / "cp.jsonl",
            [
                _grok_user("u0-part1"),        # L1 turn 0
                _grok_user("u0-part2"),        # L2 turn 0 (contiguous run)
                _grok_agent("a0"),             # L3 turn 0
                _grok_checkpoint(5),           # L4 attached to turn 0; bumps next_unmarked_idx -> 5
                _grok_user("u5"),              # L5 turn 5 (sup)
                _grok_agent("a5"),             # L6 turn 5 (sup)
                _grok_rewind(5),               # L7 control (keeps turn 0 + checkpoint, drops turn 5)
                _grok_user("u5 retry"),        # L8 turn 5 new
            ],
        )
        proj_cp = sp.project_grok_updates(p_cp)
        self.assertEqual(proj_cp.superseded_lines, frozenset({5, 6}))
        self.assertEqual(proj_cp.effective_lines, frozenset({1, 2, 3, 4, 7, 8}))

        # 4. Missing file degrades cleanly to unverified
        proj_missing = sp.project_grok_updates(self.root / "does_not_exist.jsonl")
        self.assertIsNone(proj_missing.effective_lines)
        self.assertEqual(proj_missing.verification, "unverified")
        self.assertTrue(proj_missing.warnings)


def _kimi_prompt(text: str, *, prompt_id: str | None = None) -> dict:
    rec: dict = {
        "type": "turn.prompt",
        "origin": {"kind": "user"},
        "input": [{"type": "text", "text": text}],
    }
    if prompt_id is not None:
        rec["promptId"] = prompt_id
    return rec


def _kimi_msg(
    role: str,
    text: str,
    *,
    msg_id: str | None = None,
    origin: dict | None = None,
) -> dict:
    msg: dict = {"role": role, "content": [{"type": "text", "text": text}]}
    if msg_id is not None:
        msg["id"] = msg_id
    if origin is not None:
        msg["origin"] = origin
    return {"type": "context.append_message", "message": msg}


def _kimi_step_begin(step_uuid: str) -> dict:
    return {"type": "context.append_loop_event", "event": {"type": "step.begin", "uuid": step_uuid}}


def _kimi_part(step_uuid: str, text: str) -> dict:
    return {
        "type": "context.append_loop_event",
        "event": {"type": "content.part", "stepUuid": step_uuid, "part": {"type": "text", "text": text}},
    }


def _kimi_step_end(step_uuid: str) -> dict:
    return {"type": "context.append_loop_event", "event": {"type": "step.end", "uuid": step_uuid}}


class ProjectKimiWireTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_no_switch_or_undo_passthrough(self) -> None:
        p = _write_lines(
            self.root / "wire.jsonl",
            [
                _kimi_prompt("explain context.undo and agent.switched", prompt_id="m1"),
                _kimi_msg("user", "explain context.undo and agent.switched", msg_id="m1", origin={"kind": "user"}),
                _kimi_step_begin("s1"),
                _kimi_part("s1", "ok"),
                _kimi_step_end("s1"),
            ],
        )
        proj = sp.project_kimi_wire(p)
        self.assertIsNone(proj.effective_lines)
        self.assertEqual(proj.superseded_lines, frozenset())
        self.assertEqual(proj.verification, "verified")

    def test_branch_tree_dedups_legacy_undo_and_clears_orphaned_turn_prompt(self) -> None:
        # Simulates the real 23/25 orphaned turn.prompt case (base.line lands on turn.prompt
        # while its matching context.append_message is at base.line + 1) PLUS skipped branch b2
        # PLUS paired legacyUndoLine (must NOT double-undo turn 1!).
        p = _write_lines(
            self.root / "wire.jsonl",
            [
                _kimi_prompt("turn 1 kept", prompt_id="m1"),                                    # L1 (kept)
                _kimi_msg("user", "turn 1 kept", msg_id="m1", origin={"kind": "user"}),         # L2 (kept)
                _kimi_step_begin("s1"),                                                         # L3 (kept)
                _kimi_part("s1", "reply 1"),                                                    # L4 (kept)
                _kimi_step_end("s1"),                                                           # L5 (kept)
                _kimi_prompt("turn 2 orphaned", prompt_id="m2"),                                # L6 (base.line=6, ORPHANED -> sup!)
                _kimi_msg("user", "turn 2 orphaned", msg_id="m2", origin={"kind": "user"}),     # L7 (excluded -> sup)
                _kimi_step_begin("s2"),                                                         # L8 (excluded -> sup)
                _kimi_part("s2", "reply 2"),                                                    # L9 (excluded -> sup)
                _kimi_step_end("s2"),                                                           # L10 (excluded -> sup)
                {"type": "agent.switched", "branch": "b1", "reason": "undo", "base": {"branch": "main", "line": 6}, "turns": 1, "legacyUndoLine": 12},  # L11 ctrl
                {"type": "context.undo", "count": 1},                                           # L12 ctrl (paired! skipped in layer 2)
                {"type": "context.undone", "turns": 1},                                         # L13 ctrl
                _kimi_prompt("b1 turn", prompt_id="m3"),                                        # L14 (abandoned -> sup)
                _kimi_msg("user", "b1 turn", msg_id="m3", origin={"kind": "user"}),             # L15 (abandoned -> sup)
                {"type": "agent.switched", "branch": "b2", "reason": "undo", "base": {"branch": "b1", "line": 14}, "turns": 1, "legacyUndoLine": 17},  # L16 ctrl
                {"type": "context.undo", "count": 1},                                           # L17 ctrl (abandoned branch)
                {"type": "context.undone", "turns": 1},                                         # L18 ctrl
                _kimi_prompt("b2 turn", prompt_id="m4"),                                        # L19 (abandoned -> sup)
                _kimi_msg("user", "b2 turn", msg_id="m4", origin={"kind": "user"}),             # L20 (abandoned -> sup)
                {"type": "agent.switched", "branch": "b3", "reason": "undo", "base": {"branch": "main", "line": 5}, "turns": 1, "legacyUndoLine": 22},  # L21 ctrl
                {"type": "context.undo", "count": 1},                                           # L22 ctrl (paired!)
                {"type": "context.undone", "turns": 1},                                         # L23 ctrl
                _kimi_prompt("b3 final", prompt_id="m5"),                                       # L24 (kept)
                _kimi_msg("user", "b3 final", msg_id="m5", origin={"kind": "user"}),            # L25 (kept)
                _kimi_step_begin("s5"),                                                         # L26 (kept)
                _kimi_part("s5", "reply final"),                                                # L27 (kept)
                _kimi_step_end("s5"),                                                           # L28 (kept)
            ],
        )
        # Note: b3 branched directly off main line 5 (keeping L1..L5 intact, NOT base.line-1!)
        proj = sp.project_kimi_wire(p)
        self.assertEqual(proj.superseded_lines, frozenset({6, 7, 8, 9, 10, 14, 15, 19, 20}))
        self.assertEqual(proj.superseded_records, 9)
        for ctrl in (11, 12, 13, 16, 17, 18, 21, 22, 23):
            self.assertNotIn(ctrl, proj.superseded_lines)
            self.assertIn(ctrl, proj.effective_lines)
        for kept in (1, 2, 3, 4, 5, 24, 25, 26, 27, 28):
            self.assertIn(kept, proj.effective_lines)

        # Verify single switch where base.line IS turn.prompt (L6) still clears L6 as orphaned
        p2 = _write_lines(
            self.root / "orphan_only.jsonl",
            [
                _kimi_prompt("t1", prompt_id="m1"),                                             # L1
                _kimi_msg("user", "t1", msg_id="m1", origin={"kind": "user"}),                  # L2
                _kimi_prompt("t2 orphan", prompt_id="m2"),                                      # L3 (base.line=3!)
                _kimi_msg("user", "t2 orphan", msg_id="m2", origin={"kind": "user"}),           # L4 (excluded)
                {"type": "agent.switched", "branch": "b1", "reason": "undo", "base": {"branch": "main", "line": 3}, "turns": 1, "legacyUndoLine": 6},  # L5
                {"type": "context.undo", "count": 1},                                           # L6
                {"type": "context.undone", "turns": 1},                                         # L7
                _kimi_prompt("t2 fixed", prompt_id="m3"),                                       # L8
                _kimi_msg("user", "t2 fixed", msg_id="m3", origin={"kind": "user"}),            # L9
            ],
        )
        proj2 = sp.project_kimi_wire(p2)
        self.assertEqual(proj2.superseded_lines, frozenset({3, 4}))
        self.assertEqual(proj2.effective_lines, frozenset({1, 2, 5, 6, 7, 8, 9}))

    def test_legacy_unpaired_undo_respects_clear_compaction_injections_and_anchors(self) -> None:
        p = _write_lines(
            self.root / "legacy.jsonl",
            [
                _kimi_prompt("before clear"),                                                   # L1 kept
                _kimi_msg("user", "before clear", msg_id="m0", origin={"kind": "user"}),        # L2 kept
                {"type": "context.clear"},                                                      # L3 clearFloor
                _kimi_prompt("after clear kept"),                                               # L4 kept
                _kimi_msg("user", "after clear kept", msg_id="m1", origin={"kind": "user"}),    # L5 kept
                {"type": "context.apply_compaction", "summary": "summary"},                     # L6 compaction boundary
                _kimi_msg("user", "global inj", origin={"kind": "injection", "variant": "date_change"}),  # L7 kept (non-owned)
                _kimi_msg("user", "owned inj", origin={"kind": "injection", "ownerPromptId": "m2"}),      # L8 popped with m2!
                _kimi_prompt("turn to undo"),                                                   # L9 popped (matched by text)
                _kimi_msg("user", "turn to undo", msg_id="m2", origin={"kind": "user"}),        # L10 popped (anchor #1)
                _kimi_msg("user", "continue msg", origin={"kind": "continue"}),                 # L11 popped (not an anchor)
                _kimi_msg("user", "skill tool", origin={"kind": "skill_activation", "trigger": "model-tool"}),  # L12 popped (not an anchor)
                _kimi_step_begin("s2"),                                                         # L13 popped
                _kimi_part("s2", "bad answer"),                                                 # L14 popped
                _kimi_step_end("s2"),                                                           # L15 popped
                _kimi_msg("user", "trailing inj", origin={"kind": "injection", "variant": "interruption"}),  # L16 kept (skipped injection)
                {"type": "context.undo", "count": 5},                                           # L17 ctrl (stops at L6 compaction!)
                _kimi_prompt("new turn"),                                                       # L18 kept
                _kimi_msg("user", "new turn", msg_id="m3", origin={"kind": "user"}),            # L19 kept
            ],
        )
        proj = sp.project_kimi_wire(p)
        # Undo count=5 pops L15..L8 (skipping L16 non-owned injection) and stops at L6 compaction!
        self.assertEqual(proj.superseded_lines, frozenset({8, 9, 10, 11, 12, 13, 14, 15}))
        self.assertEqual(proj.superseded_records, 8)
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 3, 4, 5, 6, 7, 16, 17, 18, 19}))
        self.assertEqual(proj.verification, "verified")

    def test_kimi_unicode_line_separator_and_broken_branch_degradation(self) -> None:
        # Embedded U+2028 in a JSON string must NOT shift 1-based physical \n line numbers!
        p_u2028 = self.root / "u2028.jsonl"
        raw_lines = [
            json.dumps(_kimi_msg("user", "line1\u2028still_line1", msg_id="m1", origin={"kind": "user"}), ensure_ascii=False),
            json.dumps(_kimi_msg("user", "line2_drop", msg_id="m2", origin={"kind": "user"}), ensure_ascii=False),
            json.dumps({"type": "agent.switched", "branch": "b1", "reason": "undo", "base": {"branch": "main", "line": 1}, "legacyUndoLine": 4}),
            json.dumps({"type": "context.undo", "count": 1}),
            json.dumps(_kimi_msg("user", "line5_keep", msg_id="m3", origin={"kind": "user"}), ensure_ascii=False),
        ]
        p_u2028.write_bytes(("\n".join(raw_lines) + "\n").encode("utf-8"))
        proj_u = sp.project_kimi_wire(p_u2028)
        self.assertEqual(proj_u.superseded_lines, frozenset({2}))
        self.assertEqual(proj_u.effective_lines, frozenset({1, 3, 4, 5}))
        self.assertEqual(proj_u.verification, "verified")

        # Broken parent branch reference degrades safely to partial passthrough
        p_broken = _write_lines(
            self.root / "broken.jsonl",
            [
                _kimi_msg("user", "t1", msg_id="m1", origin={"kind": "user"}),
                {"type": "agent.switched", "branch": "b1", "reason": "undo", "base": {"branch": "nonexistent", "line": 1}},
                _kimi_msg("user", "t2", msg_id="m2", origin={"kind": "user"}),
            ],
        )
        proj_b = sp.project_kimi_wire(p_broken)
        self.assertIsNone(proj_b.effective_lines)
        self.assertEqual(proj_b.verification, "partial")
        self.assertEqual(proj_b.warnings, ["kimi_broken_branch_chain"])
        self.assertIsNotNone(proj_b.degraded_notice)


class ProjectPiSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_v1_and_linear_v3_passthrough(self) -> None:
        # v1 without entry ids
        p_v1 = _write_lines(
            self.root / "v1.jsonl",
            [
                {"type": "session", "version": 1, "id": SID_A},
                {"type": "message", "message": {"role": "user", "content": "hi"}},
                {"type": "message", "message": {"role": "assistant", "content": "hello"}},
            ],
        )
        proj_v1 = sp.project_pi_session(p_v1)
        self.assertIsNone(proj_v1.effective_lines)
        self.assertEqual(proj_v1.verification, "verified")

        # Linear v3 with non-message linking entries
        p_lin = _write_lines(
            self.root / "linear.jsonl",
            [
                {"type": "session", "version": 3, "id": SID_A},
                {"type": "model_change", "id": "e1", "parentId": None},
                {"type": "message", "id": "e2", "parentId": "e1", "message": {"role": "user", "content": "hi"}},
                {"type": "custom", "id": "e3", "parentId": "e2"},
                {"type": "message", "id": "e4", "parentId": "e3", "message": {"role": "assistant", "content": "hello"}},
            ],
        )
        proj_lin = sp.project_pi_session(p_lin)
        self.assertIsNone(proj_lin.effective_lines)
        self.assertEqual(proj_lin.verification, "verified")

    def test_branched_v3_keeps_header_and_active_chain_through_linking_nodes(self) -> None:
        p = _write_lines(
            self.root / "branched.jsonl",
            [
                {"type": "session", "version": 3, "id": SID_A},                                                        # L1 header
                {"type": "model_change", "id": "m0", "parentId": None},                                                 # L2 trunk
                {"type": "message", "id": "u1", "parentId": "m0", "message": {"role": "user", "content": "u1"}},        # L3 trunk
                {"type": "compaction", "id": "c1", "parentId": "u1", "summary": "s"},                                   # L4 trunk
                {"type": "message", "id": "u2a", "parentId": "c1", "message": {"role": "user", "content": "old"}},      # L5 sup
                {"type": "message", "id": "a2a", "parentId": "u2a", "message": {"role": "assistant", "content": "old"}},# L6 sup
                {"type": "branch_summary", "id": "bs1", "parentId": "c1", "summary": "fork"},                           # L7 active
                {"type": "message", "id": "u2b", "parentId": "bs1", "message": {"role": "user", "content": "new"}},     # L8 active
                {"type": "message", "id": "a2b", "parentId": "u2b", "message": {"role": "assistant", "content": "new"}},# L9 active leaf
            ],
        )
        proj = sp.project_pi_session(p)
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 3, 4, 7, 8, 9}))
        self.assertEqual(proj.superseded_lines, frozenset({5, 6}))
        self.assertEqual(proj.effective_line_ranges, [[1, 5], [7, 10]])
        self.assertEqual(proj.superseded_records, 2)
        self.assertEqual(proj.verification, "verified")

    def test_broken_parent_and_cycle_degrade_safely_to_partial(self) -> None:
        # Missing parentId
        p_missing = _write_lines(
            self.root / "broken.jsonl",
            [
                {"type": "session", "version": 3, "id": SID_A},
                {"type": "message", "id": "e1", "parentId": None, "message": {"role": "user", "content": "ok"}},
                {"type": "message", "id": "e2", "parentId": "ghost", "message": {"role": "user", "content": "broken"}},
            ],
        )
        proj_m = sp.project_pi_session(p_missing)
        self.assertIsNone(proj_m.effective_lines)
        self.assertEqual(proj_m.superseded_lines, frozenset())
        self.assertEqual(proj_m.verification, "partial")
        self.assertEqual(proj_m.warnings, ["pi_broken_parent_chain"])
        self.assertIsNotNone(proj_m.degraded_notice)

        # Cycle in parentId
        p_cyc = _write_lines(
            self.root / "cycle.jsonl",
            [
                {"type": "session", "version": 3, "id": SID_A},
                {"type": "message", "id": "e1", "parentId": "e2", "message": {"role": "user", "content": "a"}},
                {"type": "message", "id": "e2", "parentId": "e1", "message": {"role": "assistant", "content": "b"}},
            ],
        )
        proj_c = sp.project_pi_session(p_cyc)
        self.assertIsNone(proj_c.effective_lines)
        self.assertEqual(proj_c.verification, "partial")
        self.assertEqual(proj_c.warnings, ["pi_broken_parent_chain"])


class ProjectClaudeSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_no_uuid_sidechain_only_and_linear_with_peripheral_records_passthrough(self) -> None:
        # Legacy synthetic fixture without uuid
        p_nouuid = _write_lines(
            self.root / "nouuid.jsonl",
            [
                {"type": "user", "message": {"role": "user", "content": "hi"}},
                {"type": "assistant", "message": {"role": "assistant", "content": "yo"}},
            ],
        )
        self.assertIsNone(sp.project_claude_session(p_nouuid).effective_lines)

        # Subagent file with only isSidechain=True records
        p_sub = _write_lines(
            self.root / "sub.jsonl",
            [
                {"type": "user", "uuid": "s1", "parentUuid": None, "isSidechain": True, "message": {"content": "sub"}},
                {"type": "assistant", "uuid": "s2", "parentUuid": "s1", "isSidechain": True, "message": {"content": "ok"}},
            ],
        )
        self.assertIsNone(sp.project_claude_session(p_sub).effective_lines)

        # Linear session with trailing progress, snapshot, and zero leafUuid
        p_lin = _write_lines(
            self.root / "linear.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"content": "hi"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"id": "m1", "content": [{"type": "text", "text": "ok"}]}},
                {"type": "progress", "uuid": "p1", "parentUuid": "a1"},
                {"type": "file-history-snapshot", "leafUuid": "00000000-0000-0000-0000-000000000000"},
                {"type": "last-prompt", "lastPrompt": "hi"},
            ],
        )
        proj_lin = sp.project_claude_session(p_lin)
        self.assertIsNone(proj_lin.effective_lines)
        self.assertEqual(proj_lin.verification, "verified")

    def test_compact_boundary_logical_parent_bridge_and_branch_rewind(self) -> None:
        # Mirrors 8bab32f6: rewind detour before compact_boundary + bridge across parentUuid=None
        p = _write_lines(
            self.root / "compact.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"content": "trunk 1"}},                  # L1 eff
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"id": "m1", "content": "ans 1"}},   # L2 eff
                {"type": "user", "uuid": "u_bad", "parentUuid": "a1", "message": {"content": "CRUD?"}},                 # L3 sup
                {"type": "assistant", "uuid": "a_bad", "parentUuid": "u_bad", "message": {"id": "m2", "content": "CRUD = ..."}},  # L4 sup
                {"type": "system", "subtype": "turn_duration", "uuid": "sys_bad", "parentUuid": "a_bad"},               # L5 sup
                {"type": "file-history-snapshot"},                                                                       # L6 eff (no uuid)
                {"type": "user", "uuid": "sc1", "parentUuid": "a1", "isSidechain": True, "message": {"content": "sc"}}, # L7 eff (sidechain untouched)
                {"type": "user", "uuid": "u2", "parentUuid": "a1", "message": {"content": "trunk 2"}},                  # L8 eff
                {"type": "assistant", "uuid": "a2", "parentUuid": "u2", "message": {"id": "m3", "content": "ans 2"}},   # L9 eff
                {"type": "system", "subtype": "compact_boundary", "uuid": "cb1", "parentUuid": None, "logicalParentUuid": "a2"},  # L10 eff bridge!
                {"type": "user", "uuid": "u3", "parentUuid": "cb1", "message": {"content": "post compact"}},            # L11 eff
                {"type": "assistant", "uuid": "a3", "parentUuid": "u3", "message": {"id": "m4", "content": "final"}},   # L12 eff leaf
            ],
        )
        proj = sp.project_claude_session(p)
        self.assertEqual(proj.superseded_lines, frozenset({3, 4, 5}))
        self.assertEqual(proj.superseded_records, 3)
        self.assertEqual(proj.effective_lines, frozenset({1, 2, 6, 7, 8, 9, 10, 11, 12}))
        self.assertEqual(proj.effective_line_ranges, [[1, 3], [6, 13]])
        self.assertEqual(proj.verification, "verified")

    def test_parallel_tool_use_and_tool_result_with_meta_children_preserved(self) -> None:
        # Mirrors 3b6058fb L72-78 + 376533a1 isMeta image hints + L91 later typo rewind
        p = _write_lines(
            self.root / "parallel_tools.jsonl",
            [
                {"type": "user", "uuid": "u0", "parentUuid": None, "message": {"content": "read 3 files"}},                       # L1 eff
                {"type": "assistant", "uuid": "a_th", "parentUuid": "u0", "message": {"id": "m_par", "content": [{"type": "thinking", "thinking": "..."}]}},  # L2 eff
                {"type": "assistant", "uuid": "a_t1", "parentUuid": "a_th", "message": {"id": "m_par", "content": [{"type": "tool_use", "id": "call_1", "name": "Read"}]}},  # L3 eff
                {"type": "assistant", "uuid": "a_t2", "parentUuid": "a_t1", "message": {"id": "m_par", "content": [{"type": "tool_use", "id": "call_2", "name": "Read"}]}},  # L4 eff
                {"type": "assistant", "uuid": "a_t3", "parentUuid": "a_t2", "message": {"id": "m_par", "content": [{"type": "tool_use", "id": "call_3", "name": "Read"}]}},  # L5 eff
                {"type": "attachment", "uuid": "att_a", "parentUuid": "a_t3"},                                                     # L6 eff (assistant attachment)
                {"type": "user", "uuid": "r1", "parentUuid": "a_t1", "message": {"content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "c1"}]}},  # L7 eff!
                {"type": "user", "uuid": "r1_meta", "parentUuid": "r1", "isMeta": True, "message": {"content": "[Image: ...]"}},  # L8 eff!
                {"type": "attachment", "uuid": "r1_att", "parentUuid": "r1_meta"},                                                 # L9 eff!
                {"type": "user", "uuid": "r2", "parentUuid": "a_t2", "message": {"content": [{"type": "tool_result", "tool_use_id": "call_2", "content": "c2"}]}},  # L10 eff!
                {"type": "user", "uuid": "r3", "parentUuid": "a_t3", "message": {"content": [{"type": "tool_result", "tool_use_id": "call_3", "content": "c3"}]}},  # L11 eff!
                {"type": "assistant", "uuid": "a_done", "parentUuid": "r3", "message": {"id": "m_done", "content": [{"type": "text", "text": "all 3 read"}]}},  # L12 eff
                {"type": "user", "uuid": "u_typo", "parentUuid": "a_done", "message": {"content": "typo prompt"}},                 # L13 sup
                {"type": "user", "uuid": "u_fix", "parentUuid": "a_done", "message": {"content": "fixed prompt"}},                 # L14 eff leaf
            ],
        )
        proj = sp.project_claude_session(p)
        self.assertEqual(proj.superseded_lines, frozenset({13}))
        self.assertEqual(proj.superseded_records, 1)
        for ln in range(1, 13):
            self.assertIn(ln, proj.effective_lines)
        self.assertIn(14, proj.effective_lines)
        self.assertEqual(proj.verification, "verified")

        # Without the typo rewind, the parallel tool call file must pass through as linear!
        p_lin = _write_lines(
            self.root / "parallel_linear.jsonl",
            [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()[:12]],
        )
        proj_lin = sp.project_claude_session(p_lin)
        self.assertIsNone(proj_lin.effective_lines)
        self.assertEqual(proj_lin.verification, "verified")

    def test_broken_parent_and_logical_parent_degrade_safely_without_dropping_history(self) -> None:
        # 1. Mid-file missing parentUuid -> must NOT drop L1-L2
        p_mid = _write_lines(
            self.root / "broken_mid.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"content": "earlier user"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"content": "earlier ans"}},
                {"type": "user", "uuid": "u2", "parentUuid": "missing-node", "message": {"content": "later user"}},
                {"type": "assistant", "uuid": "a2", "parentUuid": "u2", "message": {"content": "later ans"}},
            ],
        )
        proj_mid = sp.project_claude_session(p_mid)
        self.assertIsNone(proj_mid.effective_lines)
        self.assertEqual(proj_mid.superseded_lines, frozenset())
        self.assertEqual(proj_mid.verification, "partial")
        self.assertEqual(proj_mid.warnings, ["claude_broken_parent_chain"])
        self.assertIsNotNone(proj_mid.degraded_notice)

        # 2. Broken logicalParentUuid on compact_boundary -> safe partial degradation
        p_cb = _write_lines(
            self.root / "broken_cb.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"content": "pre compact"}},
                {"type": "system", "subtype": "compact_boundary", "uuid": "cb1", "parentUuid": None, "logicalParentUuid": "missing-pre"},
                {"type": "user", "uuid": "u2", "parentUuid": "cb1", "message": {"content": "post compact"}},
            ],
        )
        proj_cb = sp.project_claude_session(p_cb)
        self.assertIsNone(proj_cb.effective_lines)
        self.assertEqual(proj_cb.verification, "partial")
        self.assertEqual(proj_cb.warnings, ["claude_broken_parent_chain"])

        # 3. Cycle -> safe partial degradation
        p_cyc = _write_lines(
            self.root / "cycle.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": "a1", "message": {"content": "loop"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"content": "loop"}},
            ],
        )
        proj_cyc = sp.project_claude_session(p_cyc)
        self.assertIsNone(proj_cyc.effective_lines)
        self.assertEqual(proj_cyc.verification, "partial")
        self.assertEqual(proj_cyc.warnings, ["claude_broken_parent_chain"])

        # 4. Clean truncated-prefix file (L1 references external parent, 0 excluded nodes) -> verified passthrough
        p_trunc = _write_lines(
            self.root / "trunc_clean.jsonl",
            [
                {"type": "user", "uuid": "u10", "parentUuid": "external-prev", "message": {"content": "resumed"}},
                {"type": "assistant", "uuid": "a10", "parentUuid": "u10", "message": {"content": "reply"}},
            ],
        )
        proj_trunc = sp.project_claude_session(p_trunc)
        self.assertIsNone(proj_trunc.effective_lines)
        self.assertEqual(proj_trunc.verification, "verified")
        self.assertEqual(proj_trunc.warnings, [])


class ProjectSourceFileDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_exports_and_dispatches_all_five_intra_file_agents(self) -> None:
        self.assertEqual(
            sp.INTRA_FILE_PROJECTION_AGENTS,
            frozenset({"antigravity", "grok", "kimi", "pi", "claude"}),
        )

        # 1. Antigravity
        t_agy, db_path, _ = _make_agy_layout(self.root, SID_A)
        _write_lines(
            t_agy,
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
        p_agy = sp.project_source_file("antigravity", t_agy, SID_A)
        self.assertEqual(p_agy.effective_lines, frozenset({1, 3}))
        self.assertEqual(p_agy.superseded_lines, frozenset({2}))

        # 2. Grok
        t_grok = _write_lines(
            self.root / "grok.jsonl",
            [_grok_user("q0", prompt_index=0), _grok_rewind(0), _grok_user("q0b", prompt_index=0)],
        )
        p_grok = sp.project_source_file("grok", t_grok, "g1")
        self.assertEqual(p_grok.superseded_lines, frozenset({1}))
        self.assertEqual(p_grok.effective_lines, frozenset({2, 3}))

        # 3. Kimi (and alias kimi-code)
        t_kimi = _write_lines(
            self.root / "kimi.jsonl",
            [
                _kimi_msg("user", "u1", msg_id="m1", origin={"kind": "user"}),
                {"type": "context.undo", "count": 1},
                _kimi_msg("user", "u2", msg_id="m2", origin={"kind": "user"}),
            ],
        )
        for alias in ("kimi", "kimi-code"):
            p_kimi = sp.project_source_file(alias, t_kimi, "k1")
            self.assertEqual(p_kimi.superseded_lines, frozenset({1}))
            self.assertEqual(p_kimi.effective_lines, frozenset({2, 3}))

        # 4. Pi (and alias pi-agent)
        t_pi = _write_lines(
            self.root / "pi.jsonl",
            [
                {"type": "session", "version": 3, "id": "p1"},
                {"type": "message", "id": "e1", "parentId": None},
                {"type": "message", "id": "e2", "parentId": "e1"},
                {"type": "message", "id": "e3", "parentId": "e1"},
            ],
        )
        for alias in ("pi", "pi-agent"):
            p_pi = sp.project_source_file(alias, t_pi, "p1")
            self.assertEqual(p_pi.superseded_lines, frozenset({3}))
            self.assertEqual(p_pi.effective_lines, frozenset({1, 2, 4}))

        # 5. Claude (and alias claude-code)
        t_claude = _write_lines(
            self.root / "claude.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"content": "a"}},
                {"type": "user", "uuid": "u2", "parentUuid": "u1", "message": {"content": "old"}},
                {"type": "user", "uuid": "u3", "parentUuid": "u1", "message": {"content": "new"}},
            ],
        )
        for alias in ("claude", "claude-code"):
            p_claude = sp.project_source_file(alias, t_claude, "c1")
            self.assertEqual(p_claude.superseded_lines, frozenset({2}))
            self.assertEqual(p_claude.effective_lines, frozenset({1, 3}))

        # 6. Non-intra-file agents pass through unchanged
        for other_agent in ("codex", "dsh", "mcode"):
            p_other = sp.project_source_file(other_agent, t_claude, SID_A)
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

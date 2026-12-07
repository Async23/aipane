"""Tests for immutable, digest-protected restart plans."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from recovery_plan import (
    BINDING_TOOLS,
    RecoveryPlanError,
    TOOL_TAGS,
    ensure_unique_sessions,
    load_sealed_plan,
    normalize_plan,
    seal_plan,
    session_identity,
)


class RecoveryPlanTests(unittest.TestCase):
    def test_codex_namespace_is_pinned_and_conflicting_launch_override_is_rejected(self):
        item = {"target": "0:1.0", "tool": "codex", "kind": "resume", "restorable": True,
                "cwd": "/tmp", "command": "codex resume thread-1", "sid": "thread-1"}
        with patch.dict("os.environ", {"CODEX_HOME": "/tmp/first-codex"}):
            pinned = normalize_plan([item], source="snapshot")[0]
        with patch.dict("os.environ", {"CODEX_HOME": "/tmp/second-codex"}):
            self.assertEqual(normalize_plan([pinned], source="retry")[0], pinned)
            with self.assertRaisesRegex(RecoveryPlanError, "namespace"):
                normalize_plan([{**pinned, "command": "CODEX_HOME=/tmp/other-codex codex resume thread-1"}], source="snapshot")

    def test_plan_pins_resolved_dump_and_round_trips_exact_items(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dump = root / "dump.txt"
            dump.write_text("snapshot\n", encoding="utf-8")
            latest = root / "last"
            latest.symlink_to(dump.name)
            plan_path = root / "restart-plan.json"
            items = [
                {
                    "target": "0:1.0",
                    "tool": "codex",
                    "codex_home": str((root / "codex").resolve()),
                    "kind": "resume",
                    "restorable": True,
                    "cwd": str(root),
                    "command": "codex resume thread-1",
                    "sid": "thread-1",
                    "guard": {
                        "pane_id": "%4",
                        "socket_path": "/tmp/tmux-test",
                        "server_pid": "42",
                        "pane_pid": "84",
                        "current_command": "codex",
                        "activity_marker": "codex",
                        "activity_reporter": "codex",
                        "activity_updated_at": "123",
                        "activity_record": '{"version":1}',
                    },
                }
            ]

            sealed = seal_plan(plan_path, latest, items, plan_id="fixed-plan")
            loaded = load_sealed_plan(plan_path, expected_dump=dump)

            self.assertEqual(sealed, loaded)
            self.assertEqual(loaded["dump"], str(dump.resolve()))
            self.assertEqual(loaded["items"], items)
            self.assertEqual(loaded["plan_id"], "fixed-plan")

            dump.write_text("snapshot changed after confirmation\n", encoding="utf-8")
            with self.assertRaisesRegex(RecoveryPlanError, "dump changed"):
                load_sealed_plan(plan_path)

    def test_plan_digest_rejects_post_confirmation_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dump = root / "dump.txt"
            dump.touch()
            plan_path = root / "restart-plan.json"
            seal_plan(
                plan_path,
                dump,
                [
                    {
                        "target": "0:1.0",
                        "tool": "claude",
                        "kind": "resume",
                        "restorable": True,
                        "cwd": str(root),
                        "command": "claude --resume original",
                        "sid": "original",
                        "guard": {
                            "pane_id": "%4",
                            "socket_path": "/tmp/tmux-test",
                            "server_pid": "42",
                            "pane_pid": "84",
                            "current_command": "claude",
                            "activity_marker": "",
                            "activity_reporter": "",
                            "activity_updated_at": "",
                            "activity_record": "",
                        },
                    }
                ],
            )
            payload = json.loads(plan_path.read_text(encoding="utf-8"))
            payload["items"][0]["command"] = "claude --resume replacement"
            plan_path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(RecoveryPlanError, "digest"):
                load_sealed_plan(plan_path)

    def test_mcode_identity_uses_data_dir_and_rejects_duplicate_session_in_plan(self):
        self.assertEqual(TOOL_TAGS["mcode"], "m")
        self.assertIn("mcode", BINDING_TOOLS)
        self.assertIn("m", BINDING_TOOLS)
        sid = "mvs_0123456789abcdef0123456789abcdef"
        item = {
            "target": "0:1.0",
            "tool": "mcode",
            "kind": "resume",
            "restorable": True,
            "cwd": "/tmp",
            "command": f"mcode --session {sid}",
            "sid": sid,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            minimax_dir = root / "minimax-data"
            mavis_dir = root / "mavis-data"
            home_dir = root / "home"
            self.assertEqual(
                session_identity(item, {"HOME": str(home_dir), "MINIMAX_DATA_DIR": str(minimax_dir), "MAVIS_DATA_DIR": str(mavis_dir)}).store,
                str(minimax_dir),
            )
            self.assertEqual(
                session_identity(item, {"HOME": str(home_dir), "MAVIS_DATA_DIR": str(mavis_dir)}).store,
                str(mavis_dir),
            )
            self.assertEqual(
                session_identity(item, {"HOME": str(home_dir)}).store,
                str(home_dir / ".minimax"),
            )
            with patch.dict("os.environ", {"MINIMAX_DATA_DIR": str(minimax_dir)}):
                ensure_unique_sessions([item])
                duplicate = {**item, "target": "0:1.1"}
                with self.assertRaisesRegex(RecoveryPlanError, "MiniMax Code conversation"):
                    ensure_unique_sessions([item, duplicate])


if __name__ == "__main__":
    unittest.main()

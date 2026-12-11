"""State transitions preserve intent across pane moves, retries and migration."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from recovery_state import PendingStore, RecoveryStateError


class RecoveryStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / "pending.json"
        self.store = PendingStore(self.file, 0, ("/tmp/server", "123"))
        self.item = dict(target="0:1.1", tool="codex", sid="conversation", kind="resume",
                         restorable=True, cwd=str(self.root), command="codex resume conversation",
                         codex_home=str(self.root / "codex"), pane_id="%1",
                         socket_path="/tmp/server", server_pid="123")

    def save_intent(self, item=None, **options):
        merged = self.store.merge([item or self.item], dump="dump", now=time.time(), **options)
        self.store.save(merged)
        return self.store.load(time.time())

    def test_move_preserves_record_identity_and_attempt_history(self):
        first = self.save_intent()[0]
        first["attempts"] = 4
        self.store.save([first])
        moved = self.save_intent({**self.item, "target": "0:9.3"})[0]
        self.assertEqual(moved["recovery_id"], first["recovery_id"])
        self.assertEqual((moved["target"], moved["attempts"]), ("0:9.3", 4))
        self.assertEqual(json.loads(self.file.read_text())["history"], [])

    def test_coordinate_reuse_cannot_take_over_pending_intent(self):
        first = self.save_intent()[0]
        remaining = self.save_intent({**self.item, "pane_id": "%99"})
        self.assertEqual(remaining[0]["recovery_id"], first["recovery_id"])
        self.assertEqual([item["pane_id"] for item in remaining], ["%1"])

    def test_confirmed_replacement_archives_previous_session(self):
        first = self.save_intent()[0]
        new = self.save_intent({**self.item, "sid": "new", "command": "codex resume new"}, preserve_identity=False)[0]
        self.assertNotEqual(first["recovery_id"], new["recovery_id"])
        history = json.loads(self.file.read_text())["history"]
        self.assertEqual([(item["sid"], item["resolution"]) for item in history], [("conversation", "superseded")])

    def test_invalid_new_snapshot_does_not_erase_pending_intent(self):
        first = self.save_intent()[0]
        remaining = self.save_intent({**self.item, "sid": "", "kind": "invalid", "restorable": False})
        self.assertEqual(remaining, [first])

    def test_retired_tool_in_old_state_cannot_run_or_block_other_recoveries(self):
        local = {**self.item, "created_at": time.time()}
        retired = [
            {**local, "tool": tool, "target": f"0:{i}.1", "pane_id": f"%{i}"}
            for i, tool in enumerate(("opencode", "cursor", "qwen"), start=2)
        ]
        foreign = {**retired[0], "server_pid": "456"}
        self.file.write_text(json.dumps({"version": 1, "items": [*retired, local, foreign]}))
        before = self.file.read_bytes()
        pending = self.store.load(time.time())
        self.assertEqual([item["tool"] for item in pending], ["codex"])
        self.assertEqual(self.file.read_bytes(), before)
        self.store.save(pending)
        payload = json.loads(self.file.read_text())
        self.assertEqual(payload["items"], [foreign, *pending])
        self.assertEqual([(item["tool"], item["resolution"]) for item in payload["history"]],
                         [(item["tool"], "discarded") for item in retired])

    def test_unknown_pending_tool_still_blocks_overwriting_the_file(self):
        unknown = {**self.item, "tool": "misspelled", "created_at": time.time()}
        self.file.write_text(json.dumps({"version": 1, "items": [unknown]}))
        before = self.file.read_bytes()
        with self.assertRaisesRegex(RecoveryStateError, "invalid pending recovery"):
            self.store.save([])
        self.assertEqual(self.file.read_bytes(), before)

    def test_migration_and_discard_preserve_foreign_intent_and_audit(self):
        local = {**self.item, "created_at": time.time()}
        foreign = {**local, "server_pid": "456"}
        self.file.write_text(json.dumps({"version": 1, "items": [local, foreign]}))
        before = self.file.read_bytes()
        identifier = self.store.load(time.time())[0]["recovery_id"]
        self.assertEqual(self.file.read_bytes(), before)
        self.store.discard(identifier)
        payload = json.loads(self.file.read_text())
        self.assertEqual(payload["items"], [foreign])
        self.assertEqual(payload["identity_version"], 2)
        self.assertEqual(payload["history"][0]["resolution"], "discarded")
        self.assertEqual(payload["history"][0]["sid"], "conversation")

    def test_discard_can_archive_foreign_record_without_modifying_local_or_other_foreign(self):
        local = {**self.item, "created_at": time.time()}
        foreign_a = {**local, "server_pid": "456", "sid": "foreign-a", "command": "codex resume foreign-a"}
        foreign_b = {**local, "server_pid": "789", "sid": "foreign-b", "command": "codex resume foreign-b"}
        self.file.write_text(json.dumps({"version": 1, "items": [local, foreign_a, foreign_b]}))
        foreign_records = self.store.foreign_records()
        target_id = next(r["recovery_id"] for r in foreign_records if r["sid"] == "foreign-a")

        self.assertIsNone(self.store.find(target_id, include_foreign=False))
        found = self.store.find(target_id, include_foreign=True)
        self.assertIsNotNone(found)
        self.assertEqual((found[0]["sid"], found[1]), ("foreign-a", True))

        discarded = self.store.discard(target_id)
        self.assertEqual(discarded["sid"], "foreign-a")
        payload = json.loads(self.file.read_text())
        self.assertEqual([item["sid"] for item in payload["items"]], ["conversation", "foreign-b"])
        self.assertEqual([(h["sid"], h["resolution"]) for h in payload["history"]], [("foreign-a", "discarded")])

        with self.assertRaisesRegex(RecoveryStateError, "no pending recovery with ID"):
            self.store.discard("deadbeef00000000")


if __name__ == "__main__":
    unittest.main()

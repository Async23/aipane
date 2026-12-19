"""Capture Antigravity while a recovery is pending, then plan from the saved dump."""

from datetime import datetime
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import agy_sessions
from agy_sessions import AgyIntegration, cli_home
from recovery import RestoreExecutionError, RestoreExecutor
from recovery_snapshot import snapshot_bindings
from recovery_state import PendingStore, pane_key


SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
SERVER = ("/tmp/agy-snapshot", "111")
CONFIRMED = {"agy_model": "Gemini 4 Neon (XHigh)", "agy_effort": "", "agy_mode": "auto",
             "agy_agent": "", "agy_route": "plan"}
OBSERVED = {"agy_model": "Gemini 4 Hydrogen", "agy_effort": "medium", "agy_mode": "",
            "agy_agent": "live agent", "agy_route": "gcp"}


class AntigravitySnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.pending = self.root / "shared/pending.json"
        self.store = PendingStore(self.pending, 0, SERVER)
        tmux = self.root / "tmux"
        tmux.write_text(r'''#!/bin/sh
case "$1" in
  list-panes)
    if [ -n "$DISCARD_DURING_SNAPSHOT" ]; then
      "$AIPANE_RESTORE_EXECUTOR" --discard-pending "$DISCARD_DURING_SNAPSHOT" >/dev/null || exit 1
    fi
    printf '%%1\ts:2.1\t%s\n' "$HOME" ;;
  display-message)
    case "$*" in
      *pane_current_command*pane_tty*) printf '%%1\037agy\037s:@2.%%1\037/dev/ttys999\037/tmp/agy-snapshot\037111\037999\037\037\037\037\n' ;;
      *pane_tty*) printf '/dev/ttys999\n' ;;
      *pane_current_command*) printf 'zsh\n' ;;
      *pane_id*socket_path*) printf '%%1\t/tmp/agy-snapshot\t111\n' ;;
      *) printf '/tmp/agy-snapshot\t111\n' ;;
    esac ;;
  send-keys) if [ "$2" = -l ]; then printf '%s\n' "$5" >>"$HOME/sent-commands"; fi ;;
  *) exit 1 ;;
esac
''')
        tmux.chmod(0o755)
        ps = self.root / "ps"
        ps.write_text("#!/bin/sh\necho '999 1 Thu Jan 02 03:04:05 2020 ttys999 S+ agy'\n")
        ps.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.root), "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                    "AIPANE_STATE_DIR": str(self.state), "AIPANE_REGISTRY": str(self.state / "registry"),
                    "AIPANE_TMUX": str(tmux), "TMUX": f"{SERVER[0]},{SERVER[1]},0", "TMUX_PANE": "%1",
                    "AIPANE_RESTORE_PENDING": str(self.pending), "AI_RESTORE_PENDING_MAX_AGE": "0",
                    "AIPANE_RESTORE_EXECUTOR": str(ROOT / "bin/aipane-restore-executor"),
                    "AIPANE_AGY_LAUNCH_CMD": "agy", "AIPANE_AGY_ROUTE": "gcp"}
        process = {"pid": 999, "started_at": datetime(2020, 1, 2, 3, 4, 5).timestamp(),
                   "foreground": True, "tty": "ttys999", "executable": "agy"}
        integration = AgyIntegration(self.env, producer=lambda: process, pane_matches=lambda _: True)
        integration.status({"conversation_id": SID, "cwd": str(self.cwd), "agent_state": "idle",
                            "model": {"id": OBSERVED["agy_model"], "effort": OBSERVED["agy_effort"]},
                            "agent": {"name": OBSERVED["agy_agent"]}})
        home = cli_home(self.env)
        (home / "conversations").mkdir(parents=True)
        (home / "conversations" / f"{SID}.pb").write_bytes(b"trajectory")
        self.intent = {"target": "s:1.1", "tool": "agy", "sid": SID, "kind": "resume", "restorable": True,
                       "pane_id": "%1", "socket_path": SERVER[0], "server_pid": SERVER[1],
                       "cwd": str(self.cwd), "agy_home": str(home), "source_dump": "original-layout",
                       "command": ("AIPANE_AUTO_RESUME=1 AIPANE_AGY_ROUTE=plan agy --mode auto "
                                   f"--model 'Gemini 4 Neon (XHigh)' --conversation {SID}"),
                       "created_at": time.time(), **CONFIRMED}
        self.dump = self.root / "layout"
        self.layout = f"pane\ts\t2\t0\t1\t1\tagy\t:{self.cwd}\t1\tagy\t:agy\n".encode()

    def snapshot(self):
        self.dump.write_bytes(self.layout)
        return subprocess.run([sys.executable, str(ROOT / "bin/aipane-snapshot"), str(self.dump)],
                              env=self.env, capture_output=True, text=True, timeout=10)

    def saved_settings(self):
        result = self.snapshot()
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = snapshot_bindings(self.dump)["s:2.1"]
        self.assertEqual(binding, json.loads((self.state / "coords-last.json").read_text())["s:2.1"])
        return {key: binding.get(key, "") for key in CONFIRMED}

    def test_moved_pane_snapshot_and_plan_keep_exact_pending_settings(self):
        self.store.save([self.intent])
        self.assertEqual(self.saved_settings(), CONFIRMED)
        self.store.save([])
        result = subprocess.run(["zsh", str(ROOT / "bin/ai-restore"), "--plan-json", "--dump", str(self.dump)],
                                env=self.env, capture_output=True, text=True, check=True)
        plan = json.loads(result.stdout)
        self.assertEqual((plan["target"], plan["sid"], plan["restorable"]), ("s:2.1", SID, True))
        self.assertEqual({key: plan[key] for key in CONFIRMED}, CONFIRMED)
        self.assertEqual(shlex.split(plan["command"]), ["AIPANE_AUTO_RESUME=1", "AIPANE_AGY_ROUTE=plan",
                         "agy", "--mode", "auto", "--model", CONFIRMED["agy_model"], "--conversation", SID])
        self.assertEqual(self.saved_settings(), OBSERVED)

    def test_an_old_dump_cannot_replace_the_command_of_the_same_pending_recovery(self):
        self.assertEqual(self.saved_settings(), OBSERVED)
        original_dump = self.dump.read_bytes()
        self.store.save([self.intent])
        self.env.update(AI_RESTORE_MAX_ATTEMPTS="1", AI_RESTORE_VERIFY_TIMEOUT="0.03",
                        AI_RESTORE_POLL_INTERVAL="0.005", AI_RESTORE_VERIFY_STABILITY="0.005")
        restore = ["zsh", str(ROOT / "bin/ai-restore"), "--dump", str(self.dump)]
        machine = subprocess.run([*restore, "--plan-json"], env=self.env, check=True,
                                 capture_output=True, text=True)
        self.assertEqual(json.loads(machine.stdout)["agy_model"], OBSERVED["agy_model"])
        preview = subprocess.run([*restore, "--dry-run"], env=self.env, check=True,
                                 capture_output=True, text=True)
        result = subprocess.run(restore, env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        remaining, = self.store.load(time.time())
        self.assertEqual((remaining["command"], remaining["target"], remaining["source_dump"]),
                         (self.intent["command"], "s:2.1", "original-layout"))
        self.assertEqual({key: remaining[key] for key in CONFIRMED}, CONFIRMED)
        self.assertIn(self.intent["command"], (self.root / "sent-commands").read_text())
        self.assertIn(self.intent["command"], preview.stdout)
        self.assertEqual(self.dump.read_bytes(), original_dump)

    def test_matching_live_model_still_retains_missing_mode_and_confirmed_effort(self):
        self.env["AI_RESTORE_PENDING_MAX_AGE"] = "inf"
        expected = {**CONFIRMED, "agy_model": OBSERVED["agy_model"], "agy_effort": "high",
                    "agy_agent": "selected", "agy_route": ""}
        self.store.save([{**self.intent, **expected}])
        self.assertEqual(self.saved_settings(), expected)

    def test_snapshot_distinguishes_an_explicit_default_agent_from_an_older_unknown_agent(self):
        for agent_known in (True, False):
            with self.subTest(agent_known=agent_known):
                item = self.intent.copy()
                if not agent_known:
                    del item["agy_agent"]
                self.pending.parent.mkdir(exist_ok=True)
                self.pending.write_text(json.dumps({"version": 1, "items": [item]}))
                self.saved_settings()
                binding = snapshot_bindings(self.dump)["s:2.1"]
                self.assertEqual("agy_agent" in binding, agent_known)
                self.assertEqual(binding.get("agy_agent", ""), "")
                self.assertEqual("agy_agent" in self.store.load(time.time())[0], agent_known)

    def test_newly_confirmed_restart_can_change_the_same_conversations_settings(self):
        self.store.save([self.intent])
        selected = {**self.intent, **OBSERVED, "command": f"agy --model 'Gemini 4 Hydrogen' --conversation {SID}"}
        replacement, = self.store.merge([selected], dump="newly-confirmed", now=time.time(), preserve_identity=False)
        self.assertEqual((replacement["command"], replacement["source_dump"]), (selected["command"], "newly-confirmed"))
        self.assertEqual({key: replacement[key] for key in OBSERVED}, OBSERVED)

    def test_another_owner_or_expired_intent_leaves_the_live_settings_in_the_snapshot(self):
        for change in ({"sid": "11111111-2222-4333-8444-555555555555"}, {"cwd": str(self.root)},
                       {"agy_home": str(self.root / "other-store")}, {"agy_home": ""},
                       {"target": "s:2.1", "pane_id": "%2"}, {"pane_id": ""},
                       {"server_pid": "222"}, {"socket_path": "/tmp/other"},
                       {"tool": "claude"}, {"created_at": 1}):
            with self.subTest(change=change):
                self.env["AI_RESTORE_PENDING_MAX_AGE"] = "3600"
                self.pending.parent.mkdir(exist_ok=True)
                self.pending.write_text(json.dumps({"version": 1, "items": [{**self.intent, **change}]}))
                self.assertEqual(self.saved_settings(), OBSERVED)

    def test_invalid_or_locked_pending_store_keeps_both_outputs(self):
        self.store.save([self.intent])
        projection = self.state / "coords-last.json"
        projection.write_bytes(b'{"previous":{}}')
        initial = self.pending.read_bytes()
        lock_path = self.pending.parent / "restore-executor.lock"
        with lock_path.open("a") as lock:
            for failure in ("malformed", "wrong-field-type", "busy"):
                with self.subTest(failure=failure):
                    if failure == "malformed":
                        self.pending.write_text("{")
                    elif failure == "wrong-field-type":
                        self.pending.write_text(json.dumps({"version": 1, "items": [{**self.intent, "agy_mode": 1}]}))
                    else:
                        self.pending.write_bytes(initial)
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    result = self.snapshot()
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("aipane-snapshot:", result.stderr)
                    self.assertEqual(self.dump.read_bytes(), self.layout)
                    self.assertEqual(projection.read_bytes(), b'{"previous":{}}')

    def test_recovery_can_finish_during_inspection_and_the_mixed_snapshot_is_rejected(self):
        self.store.save([self.intent])
        self.env["DISCARD_DURING_SNAPSHOT"] = self.store.load(time.time())[0]["recovery_id"]
        result = self.snapshot()
        self.assertEqual(json.loads(self.pending.read_text())["history"][0]["resolution"], "discarded")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.dump.read_bytes(), self.layout)
        self.assertFalse((self.state / "coords-last.json").exists())

    def test_restart_guards_allow_pending_agy_fallback_but_reject_unrelated_drift(self):
        self.store.save([self.intent])
        self.assertEqual(self.saved_settings(), CONFIRMED)
        plan_out = subprocess.check_output(
            ["zsh", str(ROOT / "bin/ai-restore"), "--plan-json", "--dump", str(self.dump)],
            env=self.env, text=True,
        )
        planned = {
            **json.loads(plan_out),
            "guard": {
                "pane_id": "%1", "socket_path": SERVER[0], "server_pid": SERVER[1],
                "pane_pid": "999", "current_command": "agy",
                "activity_marker": "", "activity_reporter": "",
                "activity_updated_at": "", "activity_record": "",
            },
        }
        executor = RestoreExecutor(self.env)
        executor.store.server = SERVER
        prior_pending = {pane_key(item): item for item in executor.store.load(time.time()) if item["tool"] == "agy"}

        process = {"pid": 999, "started_at": datetime(2020, 1, 2, 3, 4, 5).timestamp(),
                   "foreground": True, "tty": "ttys999", "executable": "agy"}
        reader = partial(agy_sessions.current_session, reader=lambda _pid: process)
        with patch.object(agy_sessions, "current_session", wraps=reader), \
             patch.object(executor.tmux, "guard_matches", return_value=True), \
             patch.object(executor.tmux, "foreground_processes", return_value=[(999, "agy")]), \
             patch.object(agy_sessions, "session_writers", return_value={999}):
            # Live process runs OBSERVED fallback while plan carries CONFIRMED pending intent.
            executor.assert_exact_guards([planned], prior_pending=prior_pending)

            # Without a matching prior pending intent, the same config drift must fail closed.
            with self.assertRaisesRegex(RestoreExecutionError, "Antigravity selected session changed"):
                executor.assert_exact_guards([planned], prior_pending={})

            # Switching to a different conversation must still fail even with prior pending intent.
            other_plan = {**planned, "sid": "11111111-2222-4333-8444-555555555555"}
            with self.assertRaisesRegex(RestoreExecutionError, "Antigravity selected session changed"):
                executor.assert_exact_guards([other_plan], prior_pending=prior_pending)

            # A legacy pending command with `--agent=reviewer` (no `agy_agent` key) must not be
            # silently dropped when the plan omits `--agent=reviewer`.
            legacy_prior = {
                k: {**{fk: fv for fk, fv in v.items() if fk != "agy_agent"},
                    "command": v["command"] + " --agent=reviewer"}
                for k, v in prior_pending.items()
            }
            legacy_plan = {k: v for k, v in planned.items() if k != "agy_agent"}
            with self.assertRaisesRegex(RestoreExecutionError, "Antigravity selected session changed"):
                executor.assert_exact_guards([legacy_plan], prior_pending=legacy_prior)

            # Full execute_restart proceeds to respawn with the confirmed pending command.
            respawned = []
            with patch.object(executor.tmux, "disable_synchronized_windows", return_value=[]), \
                 patch.object(executor.tmux, "respawn", side_effect=lambda pane, cwd, shell: respawned.append((pane, cwd)) or ""), \
                 patch.object(executor, "wait_for_shell", return_value=True), \
                 patch.object(executor.tmux, "clear_activity", return_value=""), \
                 patch.object(executor, "execute_candidates", return_value=(1, 0, 0, [])):
                report = executor.execute_restart([planned], str(self.dump))
            self.assertEqual((report.verified, report.errors), (1, []))
            self.assertEqual(respawned, [("s:2.1", str(self.cwd))])

            # A non-pending pane whose model drifts after store.save() must still be blocked before respawn.
            self.store.save([])
            drifted_after_save = {"changed": False}

            def config_matches_then_drift(item, current):
                if drifted_after_save["changed"]:
                    return False
                return True

            def mark_drift(items):
                drifted_after_save["changed"] = True
                return []

            with patch.object(executor, "agy_config_matches", side_effect=config_matches_then_drift), \
                 patch.object(executor.tmux, "disable_synchronized_windows", side_effect=mark_drift):
                with self.assertRaisesRegex(RestoreExecutionError, "Antigravity selected session changed"):
                    executor.execute_restart([planned], str(self.dump))

    def test_execute_restart_supersedes_dead_duplicate_sid_pending_without_dropping_live_pane(self):
        from recovery_plan import ensure_unique_sessions

        dead_old = {
            **self.intent,
            "target": "hotline:1.1",
            "pane_id": "%805",
            "last_error": "pane identity changed since recovery was planned",
        }
        other_sid = "22222222-3333-4444-8555-666666666666"
        live_other_pane = {
            **self.intent,
            "target": "other:1.1",
            "pane_id": "%77",
            "sid": other_sid,
            "command": f"AIPANE_AUTO_RESUME=1 agy --conversation {other_sid}",
        }
        claude_sid = "33333333-4444-4555-8666-777777777777"
        dead_claude_same_sid = {
            "target": "work:1.1",
            "pane_id": "%806",
            "socket_path": SERVER[0],
            "server_pid": SERVER[1],
            "tool": "claude",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.cwd),
            "sid": claude_sid,
            "command": f"claude --resume {claude_sid}",
            "created_at": self.intent["created_at"],
            "updated_at": self.intent["created_at"],
            "attempts": 1,
            "last_error": "pane disappeared",
            "source_dump": str(self.dump),
        }
        self.store.save([dead_old, live_other_pane, dead_claude_same_sid])
        # Inject a foreign-server dead record sharing the exact same agy SID.
        foreign_same_sid = {
            **dead_old,
            "pane_id": "%905",
            "socket_path": "/tmp/foreign-tmux",
            "server_pid": "99999",
            "recovery_id": "foreign-same-sid",
        }
        seeded = json.loads(self.pending.read_text())
        seeded["items"].append(foreign_same_sid)
        self.pending.write_text(json.dumps(seeded))

        planned_new = {
            **self.intent,
            "target": "hotline:1.1",
            "pane_id": "%1",
            "guard": {
                "pane_id": "%1", "socket_path": SERVER[0], "server_pid": SERVER[1],
                "pane_pid": "999", "current_command": "agy",
                "activity_marker": "", "activity_reporter": "",
                "activity_updated_at": "", "activity_record": "",
            },
        }
        planned_claude = {
            "target": "work:2.1",
            "pane_id": "%2",
            "socket_path": SERVER[0],
            "server_pid": SERVER[1],
            "tool": "claude",
            "kind": "resume",
            "restorable": True,
            "cwd": str(self.cwd),
            "sid": claude_sid,
            "command": f"claude --resume {claude_sid}",
            "guard": {
                "pane_id": "%2", "socket_path": SERVER[0], "server_pid": SERVER[1],
                "pane_pid": "998", "current_command": "claude",
                "activity_marker": "", "activity_reporter": "",
                "activity_updated_at": "", "activity_record": "",
            },
        }
        executor = RestoreExecutor(self.env)
        executor.store.server = SERVER
        process = {"pid": 999, "started_at": datetime(2020, 1, 2, 3, 4, 5).timestamp(),
                   "foreground": True, "tty": "ttys999", "executable": "agy"}
        reader = partial(agy_sessions.current_session, reader=lambda _pid: process)

        def fake_pane_identity(target):
            if target in {"%1", "hotline:1.1"}:
                return ("%1", SERVER[0], SERVER[1])
            if target in {"%2", "work:2.1"}:
                return ("%2", SERVER[0], SERVER[1])
            if target == "%77":
                return ("%77", SERVER[0], SERVER[1])
            return None  # %805, %806, %905 are dead

        with patch.object(agy_sessions, "current_session", wraps=reader), \
             patch.object(executor, "agy_config_matches", return_value=True), \
             patch.object(executor, "native_claude_matches", return_value=True), \
             patch.object(executor.tmux, "guard_matches", return_value=True), \
             patch.object(executor.tmux, "pane_identity", side_effect=fake_pane_identity), \
             patch.object(executor.tmux, "foreground_processes", return_value=[(999, "agy")]), \
             patch.object(agy_sessions, "session_writers", return_value={999}), \
             patch.object(executor.tmux, "disable_synchronized_windows", return_value=[]), \
             patch.object(executor.tmux, "respawn", return_value=""), \
             patch.object(executor, "wait_for_shell", return_value=True), \
             patch.object(executor.tmux, "clear_activity", return_value=""), \
             patch.object(executor, "execute_candidates", return_value=(0, 2, 0, ["hotline:1.1: pane disappeared"])):
            report = executor.execute_restart([planned_new, planned_claude], str(self.dump))

        self.assertEqual((report.pending, report.retained_pending), (2, 2))
        payload = json.loads(self.pending.read_text())
        # Dead owned agy duplicate %805 is superseded; live %77, dead multi-writer claude %806,
        # and foreign-server agy %905 are ALL preserved untouched.
        self.assertEqual(sorted(item["pane_id"] for item in payload["items"]), ["%1", "%2", "%77", "%806", "%905"])
        superseded = [entry for entry in payload["history"] if entry["pane_id"] == "%805"]
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["resolution"], "superseded")
        # Pending retry validation (`ensure_unique_sessions`) succeeds cleanly on owned pending items!
        ensure_unique_sessions(executor.store.load(time.time()))

        # Negative guard: if a DIFFERENT pane with the same SID is STILL LIVE, do NOT silently supersede it.
        live_same_sid = {**dead_old, "pane_id": "%77", "target": "other:1.1"}
        self.store.save([live_same_sid])
        with patch.object(agy_sessions, "current_session", wraps=reader), \
             patch.object(executor, "agy_config_matches", return_value=True), \
             patch.object(executor.tmux, "guard_matches", return_value=True), \
             patch.object(executor.tmux, "pane_identity", side_effect=fake_pane_identity), \
             patch.object(executor.tmux, "foreground_processes", return_value=[(999, "agy")]), \
             patch.object(agy_sessions, "session_writers", return_value={999}), \
             patch.object(executor.tmux, "disable_synchronized_windows", return_value=[]), \
             patch.object(executor.tmux, "respawn", return_value=""), \
             patch.object(executor, "wait_for_shell", return_value=True), \
             patch.object(executor.tmux, "clear_activity", return_value=""), \
             patch.object(executor, "execute_candidates", return_value=(0, 1, 0, [])):
            executor.execute_restart([planned_new], str(self.dump))
        payload_live = json.loads(self.pending.read_text())
        self.assertEqual(sorted(item["pane_id"] for item in payload_live["items"]), ["%1", "%77", "%905"])


if __name__ == "__main__":
    unittest.main()

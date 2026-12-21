"""Antigravity lifecycle, session isolation and conservative recovery contracts."""

import fcntl
import json
from contextlib import closing
from functools import partial
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import agy_sessions as agy
from agent_activity import AgentActivity, InMemoryActivityAdapter, PaneActivity
from agent_notifications import AgentNotifications, InMemoryNotificationAdapter
from recovery_plan import normalize_plan, session_identity, ensure_unique_sessions, RecoveryPlanError
from recovery_snapshot import capture_snapshot

SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER = "11111111-2222-4333-8444-555555555555"


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cwd = self.root / "a project"
        self.cwd.mkdir()
        self.env = {**os.environ, "HOME": str(self.root), "AIPANE_STATE_DIR": str(self.root / "state"),
                    "TMUX": "/tmp/agy-test,111,0", "TMUX_PANE": "%1"}
        self.process = {"pid": 999, "ppid": 1, "started_at": 100.0, "foreground": True,
                        "tty": "ttys999", "executable": "agy"}
        self.integration = agy.AgyIntegration(self.env, reader=lambda pid: self.process,
                                               producer=lambda: self.process, pane_matches=lambda process: True)
        self.payload = {"cwd": str(self.cwd), "conversation_id": SID, "agent_state": "idle",
                        "model": {"id": "Gemini 4 Hydrogen", "effort": "high"}, "cycle_mode": "auto"}

    def status(self, **changes):
        return self.integration.status({**self.payload, **changes})

    def hook(self, event, **changes):
        return self.integration.hook(event, {"conversationId": SID,
                                            "transcriptPath": str(agy.cli_home(self.env) / "brain" / SID / "logs/transcript.jsonl"),
                                            **changes})

    def current(self, **changes):
        return agy.current_session(pane_id="%1", socket_path="/tmp/agy-test", server_pid="111",
                                   pane_tty="/dev/ttys999", environment=self.env,
                                   reader=lambda pid: {**self.process, **changes})

    def durable_session(self, sid=SID, **summary_changes):
        home = agy.cli_home(self.env)
        (home / "cache").mkdir(parents=True, exist_ok=True)
        summary = {"WorkspaceURIs": [self.cwd.as_uri()], "AppDataDir": "antigravity-cli", **summary_changes}
        (home / "cache/conversation_metadata.json").write_text(json.dumps({"conversations": {
            sid: {"summary": summary, "is_internal": False}}}))
        database = home / "conversations" / f"{sid}.db"
        database.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS steps(idx INTEGER PRIMARY KEY)")
            connection.execute("INSERT OR IGNORE INTO steps VALUES(1)")
            connection.execute("CREATE TABLE IF NOT EXISTS trajectory_meta(cascade_id TEXT)")
            connection.execute("INSERT INTO trajectory_meta VALUES(?)", (sid,))
            connection.commit()
        return home

    def test_initial_idle_and_resumed_history_do_not_notify(self):
        record, events = self.status()
        self.assertEqual(record["state"], "idle")
        self.assertEqual(events, [])
        self.assertEqual(self.hook("Stop", fullyIdle=True)[1], [])

    def test_reopening_a_finished_artifact_keeps_the_window_marker_off(self):
        pane = PaneActivity("%1", "agy", pane_tty="/dev/ttys999", socket_path="/tmp/agy-test", server_pid="111")
        adapter = InMemoryActivityAdapter([pane], environment=self.env)
        activity = AgentActivity(adapter=adapter)
        reader = partial(agy.current_session, reader=self.integration.reader)
        with patch.object(agy, "current_session", wraps=reader):
            self.status(agent_state="working")
            self.hook("Stop", fullyIdle=True)
            finished, _ = self.status(agent_state="reviewing", artifact_count=1)
            self.assertEqual(finished["state"], "idle")

            self.process = {**self.process, "pid": 1001, "started_at": 200.0}
            unbound, _ = self.status(conversation_id="", agent_state="reviewing")
            self.assertEqual(unbound["state"], "unknown")
            for _ in range(2):
                reopened, events = self.status(agent_state="reviewing", artifact_count=1)
                activity.report("%1", reopened["state"], owner="agy")
                self.assertEqual((reopened["state"], events, adapter.read("%1").marker), ("idle", [], ""))

            self.hook("PreInvocation")
            running, events = self.status(agent_state="reviewing", artifact_count=1)
            activity.report("%1", running["state"], owner="agy")
            self.assertEqual((running["state"], events, adapter.read("%1").marker), ("busy", [], "agy"))

    def test_cold_artifact_with_foreground_work_stays_busy(self):
        for signal in ({"tool_confirmation_pending": True}, {"subagents": [{"status": "running"}]},
                       {"pending_input_count": 1}):
            with self.subTest(signal=signal):
                self.process = {**self.process, "started_at": self.process["started_at"] + 1}
                record, _ = self.status(agent_state="reviewing", artifact_count=1, **signal)
                self.assertEqual(record["state"], "busy")
                self.assertEqual(self.status(agent_state="reviewing", artifact_count=1)[0]["state"], "busy")

    def test_upgrade_of_an_already_lit_review_requires_a_final_reply_before_launch(self):
        final = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Finished"}
        for step, modified, expected in (
            (final, 50, "idle"),
            (final, 110, "busy"),
            ({**final, "tool_calls": [{"name": "run_command"}]}, 50, "busy"),
            ({"type": "USER_INPUT", "status": "DONE"}, 50, "busy"),
        ):
            with self.subTest(step=step, modified=modified):
                old, _ = self.status(agent_state="reviewing")
                old.pop("activity_version", None)
                old.update(active=True, state="busy")
                agy._write(self.integration.path, old)
                transcript = Path(old["transcript_path"])
                transcript.parent.mkdir(parents=True, exist_ok=True)
                transcript.write_text(json.dumps(step) + "\n")
                os.utime(transcript, (modified, modified))
                corrected, events = self.status(agent_state="reviewing", artifact_count=1)
                self.assertEqual((corrected["state"], events), (expected, []))

    def test_artifact_review_after_terminal_stop_clears_activity(self):
        self.status(agent_state="working")
        self.hook("Stop", fullyIdle=True, continuationActive=False)
        record, events = self.status(agent_state="reviewing", task_count=1)
        self.assertEqual(record["state"], "idle")
        self.assertEqual(events, [])
        first = self.status(agent_state="reviewing")[1][0]
        self.assertEqual(first["event"], "completed")
        self.assertEqual(self.status(agent_state="reviewing")[1][0]["token"], first["token"])

        self.hook("PreInvocation")
        record, events = self.hook("Stop", fullyIdle=True)
        self.assertEqual((record["state"], events), ("busy", []))
        second = self.status(agent_state="reviewing")[1][0]
        self.assertNotEqual(second["token"], first["token"])

    def test_terminal_stop_clears_artifact_review_without_another_status(self):
        self.status(agent_state="working")
        record, events = self.status(agent_state="reviewing")
        self.assertEqual((record["state"], events), ("busy", []))
        for stop in ({"fullyIdle": False}, {"fullyIdle": True, "continuationActive": True}):
            record, events = self.hook("Stop", **stop)
            self.assertEqual((record["state"], events), ("busy", []))
        record, events = self.hook("Stop", fullyIdle=True, continuationActive=False)
        self.assertEqual(self.current()["state"], "idle")
        self.assertEqual(events[0]["event"], "completed")

    def test_approval_or_running_subagent_keeps_artifact_review_busy(self):
        self.status(agent_state="working")
        for activity in ({"tool_confirmation_pending": True}, {"subagents": [{"status": "running"}]}):
            with self.subTest(activity=activity):
                self.hook("PreInvocation")
                self.status(agent_state="reviewing", **activity)
                record, events = self.hook("Stop", fullyIdle=True)
                self.assertEqual((record["state"], events), ("busy", []))
                record, events = self.status(agent_state="reviewing", **activity)
                self.assertEqual((record["state"], events), ("busy", []))
                record, events = self.status(agent_state="reviewing")
                self.assertEqual(record["state"], "idle")
                self.assertEqual(events[0]["event"], "completed")

    def test_delayed_review_report_cannot_overwrite_current_tmux_marker(self):
        pane = PaneActivity("%1", "agy", pane_tty="/dev/ttys999", socket_path="/tmp/agy-test", server_pid="111")
        adapter = InMemoryActivityAdapter([pane], environment=self.env)
        activity = AgentActivity(adapter=adapter)
        reader = partial(agy.current_session, reader=self.integration.reader)
        with patch.object(agy, "current_session", wraps=reader):
            self.status(agent_state="working")
            review, _ = self.status(agent_state="reviewing")
            self.assertEqual(review["state"], "busy")
            done, _ = self.hook("Stop", fullyIdle=True)
            activity.report("%1", done["state"], owner="agy")
            activity.report("%1", review["state"], owner="agy")
            self.assertEqual(adapter.read("%1").marker, "")

            next_turn, _ = self.hook("PreInvocation")
            activity.report("%1", next_turn["state"], owner="agy")
            activity.report("%1", done["state"], owner="agy")
            self.assertEqual(adapter.read("%1").marker, "agy")

    def test_background_command_outlives_turn_but_still_defers_notification(self):
        self.status(agent_state="working")
        self.assertEqual(self.hook("Stop", fullyIdle=True, continuationActive=False)[1], [])
        record, events = self.status(agent_state="idle", task_count=1)
        self.assertEqual(record["state"], "idle")
        self.assertEqual(self.current()["state"], "idle")
        self.assertEqual(events, [])
        record, events = self.status()
        self.assertEqual(events[0]["event"], "completed")

    def test_stop_after_idle_with_background_command_waits_to_notify(self):
        self.status(agent_state="working", task_count=1)
        record, events = self.status(task_count=1)
        self.assertEqual(record["state"], "idle")
        self.assertEqual(events, [])
        self.assertEqual(self.hook("Stop", fullyIdle=True, terminationReason="error", error="broken")[1], [])
        self.assertEqual(self.status()[1][0]["event"], "failed")

    def test_background_command_starting_before_delivery_defers_queued_completion(self):
        self.status(agent_state="working")
        self.hook("Stop", fullyIdle=True)
        event = self.status()[1][0]
        record, events = self.status(task_count=1)
        self.assertEqual(record["state"], "idle")
        self.assertEqual(events, [])
        with patch.object(agy, "process_info", return_value=self.process):
            self.assertFalse(agy.notification_current(event, self.env))
            retry = self.status()[1][0]
            self.assertEqual(retry["token"], event["token"])
            self.assertTrue(agy.notification_current(retry, self.env))

    def test_next_turn_has_a_distinct_notification_identity(self):
        self.status(agent_state="working")
        self.hook("Stop", fullyIdle=True)
        first = self.status()[1][0]
        self.hook("PreInvocation")
        self.hook("Stop", fullyIdle=True)
        second = self.status()[1][0]
        self.assertNotEqual(first["token"], second["token"])

    def test_first_turn_hooks_can_precede_the_first_status_with_a_session_id(self):
        self.status(conversation_id="")
        self.hook("PreInvocation", workspacePaths=[str(self.cwd)])
        self.hook("Stop", workspacePaths=[str(self.cwd)], terminationReason="NO_TOOL_CALL", fullyIdle=True)
        record, events = self.status()
        self.assertEqual(record["session_id"], SID)
        self.assertEqual(events[0]["event"], "completed")

    def test_first_turn_completion_survives_unbound_status_refreshes(self):
        self.status(conversation_id="")
        workspace = {"workspacePaths": [str(self.cwd)]}
        self.hook("PreInvocation", **workspace)
        self.hook("Stop", **workspace, fullyIdle=True)
        self.hook("Stop", **workspace, conversationId=OTHER, error="other conversation",
                  transcriptPath=str(agy.cli_home(self.env) / "brain" / OTHER / "logs/transcript.jsonl"))
        for phase in ("working", "idle"):
            record, events = self.status(conversation_id="", agent_state=phase)
            self.assertEqual((record["session_id"], events), ("", []))

        # The ID can appear before the status line has settled on idle.
        self.assertEqual(self.status(agent_state="working")[1], [])
        _, events = self.status()
        self.assertEqual([(e["event"], e["session_id"]) for e in events], [("completed", SID)])

    def test_new_invocation_supersedes_a_stop_while_the_id_is_pending(self):
        self.status(conversation_id="")
        workspace = {"workspacePaths": [str(self.cwd)]}
        self.hook("PreInvocation", **workspace)
        self.hook("Stop", **workspace, fullyIdle=True)
        self.hook("PreInvocation", **workspace)
        self.assertEqual(self.status()[1], [])
        _, events = self.hook("Stop", fullyIdle=True)
        self.assertEqual([(e["event"], e["session_id"]) for e in events], [("completed", SID)])

    def test_live_binding_and_database_work_before_picker_cache_is_refreshed(self):
        home = self.durable_session()
        self.status()
        (home / "cache/conversation_metadata.json").unlink()
        with patch.dict(os.environ, self.env):
            self.assertTrue(agy.session_exists(SID, str(self.cwd), home))
            self.assertFalse(agy.session_exists(SID, str(self.root), home))

    def test_running_subagent_prevents_completion(self):
        self.status(agent_state="working")
        self.hook("Stop", fullyIdle=True)
        state, events = self.status(subagents=[{"status": "running"}])
        self.assertEqual(state["state"], "busy")
        self.assertEqual(events, [])

    def test_goal_continuation_is_busy_and_does_not_notify_a_false_completion(self):
        self.status(agent_state="working")
        self.hook("Stop", fullyIdle=True, continuationActive=True)
        record, events = self.status()
        self.assertEqual(record["state"], "busy")
        self.assertEqual(events, [])
        self.hook("PreInvocation")
        self.hook("Stop", fullyIdle=True, continuationActive=False)
        self.assertEqual(self.status()[1][0]["event"], "completed")

    def test_subagent_or_stale_session_hook_cannot_replace_root(self):
        self.status(agent_state="working")
        self.assertEqual(self.hook("Stop", conversationId=OTHER, fullyIdle=True), (None, []))
        self.assertEqual(self.current()["state"], "busy")

    def test_same_directory_panes_and_in_process_switch_are_independent(self):
        self.status()
        second_env = {**self.env, "TMUX_PANE": "%2"}
        second = agy.AgyIntegration(second_env, reader=lambda pid: self.process, producer=lambda: self.process, pane_matches=lambda process: True)
        second.status({**self.payload, "conversation_id": OTHER})
        self.assertEqual(self.current()["session_id"], SID)
        self.status(conversation_id=OTHER)
        self.assertEqual(self.current()["session_id"], OTHER)
        self.assertEqual(self.hook("Stop", fullyIdle=True), (None, []))

    def test_pid_reuse_wrong_tty_and_background_process_fail_closed(self):
        self.status()
        for changes in ({"started_at": 101}, {"tty": "ttys123"}, {"foreground": False}, {"executable": "zsh"}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.current(**changes))

    def test_approval_notifies_once_per_dialog_and_questions_use_step_ids(self):
        self.status()
        self.assertEqual(self.status(tool_confirmation_pending=True)[1][0]["event"], "approval")
        self.assertEqual(self.status(tool_confirmation_pending=True)[1], [])
        self.status()
        self.assertEqual(self.status(tool_confirmation_pending=True)[1][0]["event"], "approval")
        event = self.hook("PreToolUse", stepId="step1", toolCall={"name": "ask_question", "args": {
            "questions": [{"question": "Which one?"}]}})[1][0]
        self.assertEqual(event["question"], "Which one?")
        self.assertEqual(event["token"], "question:step1")

    def test_parallel_questions_close_individually_and_stop_clears_the_turn(self):
        self.status(agent_state="working")
        def question(event, key, **extra):
            return self.hook(event, toolCall={"name": "ask_question", "id": key}, **extra)[0]
        question("PreToolUse", "a")
        question("PreToolUse", "b")
        self.assertEqual(question("PostToolUse", "b", error="cancelled")["waiting_questions"], ["a"])
        record, _ = self.status(agent_state="tool_use", tool_confirmation_pending=True)
        self.assertTrue(record["approval"])
        self.assertNotIn("waiting_questions", question("PostToolUse", "a"))
        self.assertTrue(self.current()["approval"])
        question("PreToolUse", "c")
        self.assertNotIn("waiting_questions", self.hook("Stop", fullyIdle=True)[0])
        self.assertFalse(self.status()[0]["approval"])

    def test_runtime_rejects_untrusted_file_permissions(self):
        self.status()
        self.integration.path.chmod(0o666)
        self.assertIsNone(self.current())

    def test_nested_cli_on_another_tty_cannot_publish_to_parent_pane(self):
        self.integration.pane_matches = lambda process: False
        self.assertEqual(self.status(agent_state="working"), (None, []))

    def test_desktop_hook_cannot_finish_the_cli_even_if_conversation_id_matches(self):
        self.status(agent_state="working")
        self.assertEqual(self.hook("Stop", transcriptPath=str(self.root / ".gemini/antigravity/brain" / SID / "transcript.jsonl")), (None, []))

    def test_two_panes_cannot_automatically_restore_the_same_conversation(self):
        item = dict(target="s:1.1", tool="agy", kind="resume", restorable=True,
                    sid=SID, cwd=str(self.cwd), command="agy --conversation " + SID)
        with self.assertRaises(RecoveryPlanError):
            ensure_unique_sessions([item, {**item, "target": "s:1.2"}])

    def test_new_turn_invalidates_queued_completion(self):
        self.status(agent_state="working")
        self.hook("Stop", fullyIdle=True)
        event = self.status()[1][0]
        with patch.object(agy, "process_info", return_value=self.process):
            self.assertTrue(agy.notification_current(event, self.env))
            self.hook("PreInvocation")
            self.assertFalse(agy.notification_current(event, self.env))

    def test_legacy_model_variant_restores_effort_without_an_unsupported_flag(self):
        home = self.durable_session()
        for model, effort in (
            ("Gemini 3.1 Pro (Low)", "low"),
            ("Gemini 4 Neon (XHigh)", "xhigh"),
            ("Claude Opus 5.5 (Max)", "max"),
        ):
            with self.subTest(model=model):
                command = agy.resume_command(SID, str(self.cwd), {"agy_home": str(home),
                                              "agy_model": model, "agy_effort": effort})
                self.assertNotIn("--effort", shlex.split(command))

    def test_status_persists_quota_snapshot_and_session_model_route(self):
        env = {**self.env, "AIPANE_AGY_ROUTE": "gcp"}
        integration = agy.AgyIntegration(env, reader=lambda pid: self.process,
                                         producer=lambda: self.process, pane_matches=lambda process: True)
        record, _ = integration.status({
            **self.payload,
            "model": {"id": "Claude Opus 5.5 (Max)", "effort": "max"},
            "quota": {"3p-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 1800}},
        })
        self.assertEqual(record["route"], "gcp")
        self.assertEqual(agy.recovery_metadata(record)["agy_route"], "gcp")
        binding = agy._read(agy.session_path(SID, agy.cli_home(env), env))
        self.assertEqual(binding["model"], "Claude Opus 5.5 (Max)")
        self.assertEqual(binding["route"], "gcp")
        quota_file = agy.state_dir(env) / "quota-snapshot.json"
        self.assertTrue(quota_file.is_file())
        quota = json.loads(quota_file.read_text())
        self.assertEqual(quota["buckets"]["3p-5h"]["remaining_fraction"], 0.9)

    def test_manual_resume_uses_live_coordinates_and_rejects_stale_pid_or_tty(self):
        self.status()
        home = agy.cli_home(self.env)
        pane = SimpleNamespace(socket_path="/tmp/agy-test", server_pid="111", pane_id="%1",
                               short_tty="ttys999", current_command="agy", coord="work:2.7")
        with patch("live_sessions.list_raw_panes", return_value=[pane]), \
                patch.object(agy, "process_info", return_value=self.process) as reader:
            with self.assertRaisesRegex(ValueError, r"已打开.*work:2\.7"):
                agy.check_manual_resume(SID, home, self.env)
            pane.server_pid = "222"
            self.assertEqual(agy.resume_conflicts({SID}, home, self.env), {SID: "已打开 · PID 999"})
            for changes in ({"started_at": 101.0}, {"tty": "ttys998"}, {"foreground": False}):
                reader.return_value = {**self.process, **changes}
                self.assertFalse(agy.resume_conflicts({SID}, home, self.env))

    def test_duplicate_status_cannot_replace_model_until_original_switches_conversations(self):
        self.status()
        other = {**self.process, "pid": 1000, "tty": "ttys998", "started_at": 200.0}
        peer = agy.AgyIntegration({**self.env, "TMUX_PANE": "%2"},
                                  reader=lambda pid: self.process if pid == 999 else other,
                                  producer=lambda: other, pane_matches=lambda _: True)
        path = agy.session_path(SID, agy.cli_home(self.env), self.env)
        before = path.read_bytes()
        payload = {**self.payload, "model": {"id": "Gemini 4 Neon (XHigh)", "effort": "xhigh"}}
        record, _ = peer.status(payload)
        self.assertEqual(record["model"]["id"], "Gemini 4 Neon (XHigh)")
        self.assertEqual(path.read_bytes(), before)
        self.status(conversation_id=OTHER)
        peer.status(payload)
        self.assertEqual(agy._read(path)["model"], "Gemini 4 Neon (XHigh)")

    def test_first_status_hands_off_startup_claim_and_switch_releases_the_session(self):
        home = agy.cli_home(self.env)
        with patch.object(agy, "process_info", return_value=self.process):
            agy.begin_manual_resume(SID, home, self.env)
            with self.assertRaisesRegex(ValueError, "正在打开"):
                agy.check_manual_resume(SID, home, self.env)
            self.status()
            with patch("live_sessions.list_raw_panes", return_value=[]), self.assertRaisesRegex(ValueError, "已打开"):
                agy.check_manual_resume(SID, home, self.env)
            self.status(conversation_id=OTHER)
            agy.check_manual_resume(SID, home, self.env)

    def test_notification_uses_final_response_and_unwraps_user_request(self):
        transcript = self.root / "transcript.jsonl"
        transcript.write_text("\n".join(json.dumps(row) for row in [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nFix it\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "content": "Working on it"},
            {"type": "PLANNER_RESPONSE", "content": "Done"},
        ]))
        notifications = AgentNotifications(adapter=InMemoryNotificationAdapter(), environment=self.env)
        notice = notifications.handle("agy", {"event": "completed", "session_id": SID,
                    "token": "turn:1", "transcript_path": str(transcript)}, preview=True).notification
        self.assertEqual(notice.body, "Done")
        self.assertEqual(notice.subtitle, "Fix it")

    def test_empty_or_malformed_state_is_unknown(self):
        self.assertEqual(self.status(agent_state="authenticating")[0]["state"], "unknown")
        self.assertEqual(self.status(task_count="zero")[0]["state"], "unknown")

    def test_recovery_requires_local_cli_database_and_exact_workspace(self):
        home = self.durable_session()
        self.assertTrue(agy.session_exists(SID, str(self.cwd), home))
        self.assertFalse(agy.session_exists(SID, str(self.root), home))
        self.durable_session(AppDataDir="antigravity")
        self.assertFalse(agy.session_exists(SID, str(self.cwd), home))
        self.durable_session(Internal=True)
        self.assertFalse(agy.session_exists(SID, str(self.cwd), home))
        self.durable_session()
        (home / "conversations" / f"{SID}.db").unlink()
        self.assertFalse(agy.session_exists(SID, str(self.cwd), home))

    def test_resume_preserves_settings_and_quotes_arguments(self):
        home = self.durable_session()
        metadata = {"agy_home": str(home), "agy_model": "Gemini 4 Hydrogen", "agy_effort": "high", "agy_mode": "plan"}
        command = agy.resume_command(SID, str(self.cwd), metadata)
        self.assertEqual(shlex.split(command), ["agy", "--effort", "high", "--mode", "plan", "--model",
                                               "Gemini 4 Hydrogen", "--conversation", SID])
        with self.assertRaises(ValueError):
            agy.resume_command(SID, str(self.cwd), {**metadata, "agy_mode": "unknown"})
        plan = normalize_plan([dict(target="s:1.1", tool="agy", kind="resume", restorable=True,
                                    cwd=str(self.cwd), sid=SID, command=command, **metadata)], source="test")[0]
        self.assertEqual(plan["agy_model"], metadata["agy_model"])
        self.assertEqual(session_identity(plan).store, str(home))

    def test_snapshot_plan_resumes_exact_id_without_global_recent_cache(self):
        home = self.durable_session()
        dump = self.root / "dump"
        dump.write_text(f"pane\ts\t1\t0\t1\t1\tname\t:{self.cwd}\t1\tagy\t:agy\n")
        capture_snapshot(dump, {"s:1.1": {"sid": SID, "tool": "a", "cwd": str(self.cwd),
                                           "agy_home": str(home), "agy_model": "Gemini 4 Hydrogen"}}, ("/tmp/old", "100"))
        result = subprocess.run(["zsh", str(ROOT / "bin/ai-restore"), "--plan-json", "--dump", str(dump)],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan["sid"], SID)
        self.assertIn("--conversation", plan["command"])
        self.assertNotIn("--continue", plan["command"])
        self.assertTrue(plan["command"].startswith("AIPANE_AUTO_RESUME=1 "))

    def test_sealed_restart_plan_retains_agy_verification_fields(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("ai_restart_mod", str(ROOT / "bin/ai-restart"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        guard = {field: "v" for field in (
            "pane_id", "socket_path", "server_pid", "pane_pid", "current_command",
            "activity_marker", "activity_reporter", "activity_updated_at", "activity_record",
        )}
        raw = [{
            "target": "s:1.1", "tool": "agy", "kind": "resume", "restorable": True,
            "cwd": str(self.cwd), "command": "AIPANE_AUTO_RESUME=1 agy --conversation " + SID,
            "sid": SID, "agy_home": str(agy.cli_home(self.env)),
            "agy_model": "Gemini 4 Neon (XHigh)", "agy_effort": "xhigh",
            "agy_mode": "auto", "agy_agent": "", "agy_route": "plan", "guard": guard,
        }]
        exact = module.exact_plan_items(raw)
        self.assertEqual(exact[0]["agy_model"], "Gemini 4 Neon (XHigh)")
        self.assertEqual(exact[0]["agy_effort"], "xhigh")
        self.assertEqual(exact[0]["agy_route"], "plan")

    def test_recovery_executor_allows_auto_resume_python_wrapper_and_checks_model(self):
        import recovery

        class FakeTmux:
            def __init__(self):
                self.commands = ["python3", "agy", "agy", "agy"]
                self.index = 0
                self.activity = type("A", (), {"inspect": lambda _s, _t: None})()

            def current_command(self, _target):
                value = self.commands[min(self.index, len(self.commands) - 1)]
                self.index += 1
                return value

            def pane_identity(self, _target):
                return ("%1", "/tmp/agy-test", "111")

            def run(self, *args, **_kw):
                return subprocess.CompletedProcess(args, 0, "/dev/ttys999\n", "")

            def capture_failure(self, _target):
                return "failed"

        self.status(model={"id": "Gemini 4 Neon (XHigh)", "effort": "xhigh"})
        executor = recovery.RestoreExecutor(
            {
                **self.env,
                "AI_RESTORE_VERIFY_TIMEOUT": "0.5",
                "AI_RESTORE_VERIFY_STABILITY": "0.01",
                "AI_RESTORE_POLL_INTERVAL": "0.01",
            },
        )
        executor.tmux = FakeTmux()
        base_item = {
            "target": "s:1.1", "tool": "agy", "kind": "resume", "restorable": True,
            "cwd": str(self.cwd), "sid": SID,
            "command": f"AIPANE_AUTO_RESUME=1 aipane-agy-launch --conversation {SID}",
            "agy_home": str(agy.cli_home(self.env)),
            "agy_model": "Gemini 4 Neon (XHigh)",
            "agy_effort": "xhigh",
            "agy_mode": "auto",
            "agy_agent": "",
            "agy_route": "",
        }
        reader = partial(agy.current_session, reader=lambda _pid: self.process)
        with patch.object(agy, "current_session", wraps=reader):
            attempt = recovery.Attempt(
                item=dict(base_item), grok_offset=None, existing_process=False,
                verify_timeout=0.5, sent=True,
            )
            verified, failures, blocked = executor.verify_round([attempt])
            self.assertEqual((len(verified), failures, blocked), (1, {}, {}))

            # Mismatched expected model must NOT verify as ready.
            wrong_item = {**base_item, "agy_model": "Gemini 4 Carbon (High)", "agy_effort": "high"}
            executor.tmux = FakeTmux()
            bad_attempt = recovery.Attempt(
                item=wrong_item, grok_offset=None, existing_process=False,
                verify_timeout=0.08, sent=True,
            )
            verified, failures, _ = executor.verify_round([bad_attempt])
            self.assertEqual(len(verified), 0)
            self.assertEqual(len(failures), 1)

    def test_notification_preview_does_not_claim_or_deliver_and_duplicate_is_suppressed(self):
        adapter = InMemoryNotificationAdapter()
        notifications = AgentNotifications(adapter=adapter, environment=self.env)
        payload = {"event": "question", "session_id": SID, "token": "question:1", "question": "Pick a model"}
        self.assertEqual(notifications.handle("agy", payload, preview=True).outcome, "previewed")
        self.assertEqual(adapter.deliveries, [])
        self.assertFalse((agy.state_dir(self.env) / "notifications").exists())
        self.assertEqual(notifications.handle("agy", payload).outcome, "delivered")
        self.assertEqual(notifications.handle("agy", payload).outcome, "deduplicated")
        self.assertEqual(len(adapter.deliveries), 1)
        self.assertEqual(notifications.handle("agy", {**payload, "token": "question:2"}).outcome, "delivered")

    def launch_args(self, cwd, *args):
        script = """
            source "$1"
            shift
            capture_agy() { print -rN -- "$@"; }
            ai a -- "$@"
        """
        result = subprocess.run(["zsh", "-fc", script, "launcher-test", str(ROOT / "init.zsh"), *args],
                                cwd=cwd, env={**self.env, "AIPANE_AGY_LAUNCH_CMD": "capture_agy --sandbox"},
                                capture_output=True, check=True)
        return os.fsdecode(result.stdout).split("\0")[:-1]

    def test_launcher_passes_model_arguments_without_preallocating_a_session(self):
        args = ["--model", "Gemini 4 Hydrogen", "--effort", "high"]
        self.assertEqual(self.launch_args(self.cwd, *args), ["--sandbox", *args])

    def test_launcher_inherits_skill_parents_across_git_roots(self):
        project = self.cwd / "repos" / "service"
        for parent in (self.root, self.cwd, project):
            (parent / ".agents/skills").mkdir(parents=True)
        (project / ".git").mkdir()
        inherited = ["--add-dir", str(self.cwd), "--add-dir", str(self.root)]
        self.assertEqual(self.launch_args(project), ["--sandbox", *inherited])
        self.assertEqual(self.launch_args(project, "-p", "models"), ["--sandbox", *inherited, "-p", "models"])
        for explicit in (["--add-dir", "../.."], ["--add-dir=../.."]):
            with self.subTest(explicit=explicit):
                self.assertEqual(self.launch_args(project, *explicit),
                                 ["--sandbox", "--add-dir", str(self.root), *explicit])

    def test_launcher_skips_subcommands_and_stops_at_home(self):
        (self.root / ".agents/skills").mkdir(parents=True)
        for args in (["help", "models"], ["--model", "Gemini 4 Hydrogen", "models"], ["--help"], ["--version"]):
            with self.subTest(args=args):
                self.assertEqual(self.launch_args(self.cwd, *args), ["--sandbox", *args])
        self.assertEqual(self.launch_args(self.root), ["--sandbox"])
        self.assertEqual(self.launch_args(self.root.parent), ["--sandbox"])

    def test_question_observer_never_denies_tools_even_with_bad_input(self):
        for raw in ("{}", "{", "[]"):
            result = subprocess.run([str(ROOT / "bin/aipane-agy"), "PreToolUse"], input=raw,
                                    env={**self.env, "TMUX": "", "TMUX_PANE": ""},
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"decision": "allow"})

    def test_native_tool_call_id_deduplicates_question_callbacks(self):
        self.status(agent_state="working")
        payload = {"toolCall": {"id": "tool-uuid", "name": "ask_question", "args": {
            "questions": [{"question": "Which one?"}]}}, "stepIdx": 0}
        first = self.hook("PreToolUse", **payload)[1][0]
        second = self.hook("PreToolUse", **payload)[1][0]
        self.assertEqual(first["token"], second["token"])

    def _seed_empty_db(self, db_path: Path, sid: str = SID, *, mode: str = "empty_shell") -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if mode == "zero_bytes":
            db_path.write_bytes(b"")
            return
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            if mode == "incomplete_shell":
                conn.execute("CREATE TABLE IF NOT EXISTS trajectory_meta(cascade_id TEXT)")
                conn.execute("INSERT INTO trajectory_meta VALUES(?)", (sid,))
            else:
                conn.execute("CREATE TABLE IF NOT EXISTS steps(idx INTEGER PRIMARY KEY)")
                conn.execute("CREATE TABLE IF NOT EXISTS trajectory_meta(cascade_id TEXT)")
                conn.execute("INSERT INTO trajectory_meta VALUES(?)", (sid,))
            conn.commit()

    def test_proto_only_session_is_restorable_with_workspace_checks(self):
        home = self.durable_session()
        (home / "conversations" / f"{SID}.db").unlink()
        pb = home / "conversations" / f"{SID}.pb"
        pb.write_bytes(b"\x01\x02proto-data")

        self.assertEqual(agy.inspect_conversation_storage(SID, home)["kind"], "proto")
        self.assertTrue(agy.session_exists(SID, str(self.cwd), home))
        self.assertFalse(agy.session_exists(SID, str(self.root), home))
        cmd = agy.resume_command(SID, str(self.cwd), {"agy_home": str(home)})
        self.assertEqual(shlex.split(cmd), ["agy", "--conversation", SID])

        # Live binding also works without conversation_metadata.json cache.
        self.status()
        (home / "cache/conversation_metadata.json").unlink()
        with patch.dict(os.environ, self.env):
            self.assertTrue(agy.session_exists(SID, str(self.cwd), home))

        # 0-byte .pb must be rejected.
        pb.write_bytes(b"")
        with patch.dict(os.environ, self.env):
            self.assertFalse(agy.session_exists(SID, str(self.cwd), home))

    def test_shadowed_proto_requires_launcher_base_and_quarantines_safely(self):
        home = self.durable_session()
        db_path = home / "conversations" / f"{SID}.db"
        pb_path = home / "conversations" / f"{SID}.pb"
        pb_path.write_bytes(b"real-proto-payload" * 16)

        for mode in ("empty_shell", "zero_bytes", "incomplete_shell"):
            with self.subTest(mode=mode):
                if db_path.exists():
                    db_path.unlink()
                self._seed_empty_db(db_path, mode=mode)
                self.assertEqual(agy.inspect_conversation_storage(SID, home)["kind"], "shadowed_proto")
                # Bare native agy cannot self-heal shadowed DBs -> reject.
                self.assertFalse(agy.session_exists(SID, str(self.cwd), home))
                with self.assertRaises(ValueError):
                    agy.resume_command(SID, str(self.cwd), {"agy_home": str(home)}, base="agy")
                # Launcher base (and shim wrappers exec'ing it) can self-heal -> allow.
                self.assertTrue(agy.session_exists(SID, str(self.cwd), home, allow_shadowed=True))
                cmd = agy.resume_command(
                    SID,
                    str(self.cwd),
                    {"agy_home": str(home)},
                    base="/usr/local/bin/aipane-agy-launch --dangerously-skip-permissions",
                )
                self.assertIn("--conversation", shlex.split(cmd))

                shim = self.root / "agy-themed"
                shim.write_text('#!/bin/sh\nexec "$HOME/.local/bin/aipane-agy-launch" "$@"\n')
                shim.chmod(0o755)
                shim_cmd = agy.resume_command(SID, str(self.cwd), {"agy_home": str(home)}, base=str(shim))
                self.assertIn(str(shim), shim_cmd)

                # Quarantine moves .db* to backup and leaves .pb intact.
                res = agy.quarantine_shadowed_db(SID, home, environment=self.env)
                self.assertIsNotNone(res)
                self.assertFalse(db_path.exists())
                self.assertTrue(pb_path.exists())
                backup_dir = Path(res["backup_dir"])
                self.assertTrue((backup_dir / f"{SID}.db").is_file())
                self.assertEqual(agy.inspect_conversation_storage(SID, home)["kind"], "proto")

    def test_wal_uncheckpointed_steps_are_not_misclassified_as_empty_shell(self):
        home = agy.cli_home(self.env)
        conv = home / "conversations"
        conv.mkdir(parents=True, exist_ok=True)
        db_path = conv / f"{SID}.db"
        pb_path = conv / f"{SID}.pb"
        pb_path.write_bytes(b"stale-proto")

        # Create clean WAL DB with 0 steps in main file, then insert a step only in -wal.
        self._seed_empty_db(db_path, mode="empty_shell")
        before_sidefiles = sorted(p.name for p in conv.iterdir())
        # Clean WAL inspection must not create -shm/-wal side-files.
        self.assertEqual(agy.inspect_conversation_storage(SID, home)["kind"], "shadowed_proto")
        self.assertEqual(sorted(p.name for p in conv.iterdir()), before_sidefiles)

        writer = sqlite3.connect(db_path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO steps VALUES (1)")
        writer.commit()
        self.assertGreater((conv / f"{SID}.db-wal").stat().st_size, 0)

        # Must see the committed WAL step and refuse quarantine!
        self.assertEqual(agy.inspect_conversation_storage(SID, home)["kind"], "sqlite")
        self.assertIsNone(agy.quarantine_shadowed_db(SID, home, environment=self.env))
        self.assertTrue(db_path.is_file())

    def test_quarantine_skips_when_presence_flock_or_corrupt_db_or_active_writer(self):
        home = agy.cli_home(self.env)
        conv = home / "conversations"
        conv.mkdir(parents=True, exist_ok=True)
        db_path = conv / f"{SID}.db"
        pb_path = conv / f"{SID}.pb"
        pb_path.write_bytes(b"real-proto")
        self._seed_empty_db(db_path, mode="empty_shell")

        # 1. Native presence flock held -> must skip.
        lock_path = home / "presence" / f"{SID}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_bytes(b"")
        with lock_path.open("rb") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                self.assertTrue(agy.presence_lock_held(SID, home))
                self.assertIsNone(agy.quarantine_shadowed_db(SID, home, environment=self.env))
                self.assertTrue(db_path.is_file())
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        self.assertFalse(agy.presence_lock_held(SID, home))

        # 2. Active aipane session writer -> must skip.
        with patch.object(agy, "session_writers", return_value={12345}):
            self.assertIsNone(agy.quarantine_shadowed_db(SID, home, environment=self.env))
            self.assertTrue(db_path.is_file())

        # 3. Non-empty corrupt bytes -> fail-safe unreadable, must skip.
        db_path.write_bytes(b"not-a-valid-sqlite-database-header")
        self.assertEqual(agy.inspect_conversation_storage(SID, home)["kind"], "unreadable")
        self.assertIsNone(agy.quarantine_shadowed_db(SID, home, environment=self.env))
        self.assertTrue(db_path.is_file())

    def test_launcher_zsh_recognizes_resume_aliases(self):
        (self.root / ".agents/skills").mkdir(parents=True)
        for flag in (["-r", SID], ["--resume", SID], [f"--resume={SID}"]):
            with self.subTest(flag=flag):
                self.assertEqual(
                    self.launch_args(self.cwd, *flag),
                    ["--sandbox", "--add-dir", str(self.root), *flag],
                )

    def test_resume_command_omits_effort_for_variant_slugs_and_resolves_local_catalog(self):
        import agy_catalog
        home = self.durable_session()
        for model, effort in (
            ("gemini-4-neon-xhigh", "xhigh"),
            ("gemini-3.1-pro-low-thinking", "low"),
        ):
            with self.subTest(model=model):
                cmd = agy.resume_command(SID, str(self.cwd), {
                    "agy_home": str(home), "agy_model": model, "agy_effort": effort,
                })
                self.assertNotIn("--effort", shlex.split(cmd))
                self.assertIn(model, shlex.split(cmd))

        # When local cached catalog exists for active CLI home, display names resolve to stable slugs
        # and fixed-effort unsuffixed slugs like gemini-3.5-flash also suppress --effort.
        with patch.dict(os.environ, self.env):
            agy_catalog.save_cached_catalog(
                agy_catalog.build_catalog(
                    [
                        ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
                        ("gemini-3.5-flash", "Gemini 3.5 Flash (High)"),
                    ],
                    route="plan",
                    fetched_at=100.0,
                ),
                environment=self.env,
            )
            cmd = agy.resume_command(SID, str(self.cwd), {
                "agy_home": str(home), "agy_model": "Gemini 4 Neon (XHigh)",
                "agy_effort": "xhigh", "agy_route": "plan",
            })
            tokens = shlex.split(cmd)
            self.assertEqual(tokens[tokens.index("--model") + 1], "gemini-4-neon-xhigh")
            self.assertNotIn("--effort", tokens)

            flash_cmd = agy.resume_command(SID, str(self.cwd), {
                "agy_home": str(home), "agy_model": "gemini-3.5-flash",
                "agy_effort": "high", "agy_route": "plan",
            })
            self.assertNotIn("--effort", shlex.split(flash_cmd))

    def test_recovery_executor_verifies_renamed_gemini4_and_rejects_helium_fallback(self):
        import agy_catalog
        import recovery

        # Simulate the route exported by the recovery launcher.
        self.integration.environment["AIPANE_AGY_ROUTE"] = "plan"

        class FakeTmux:
            def __init__(self):
                self.commands = ["python3", "agy", "agy", "agy"]
                self.index = 0
                self.activity = type("A", (), {"inspect": lambda _s, _t: None})()

            def current_command(self, _target):
                value = self.commands[min(self.index, len(self.commands) - 1)]
                self.index += 1
                return value

            def pane_identity(self, _target):
                return ("%1", "/tmp/agy-test", "111")

            def run(self, *args, **_kw):
                return subprocess.CompletedProcess(args, 0, "/dev/ttys999\n", "")

            def capture_failure(self, _target):
                return "failed"

        base_item = {
            "target": "s:1.1", "tool": "agy", "kind": "resume", "restorable": True,
            "cwd": str(self.cwd), "sid": SID,
            "command": f"AIPANE_AUTO_RESUME=1 aipane-agy-launch --conversation {SID}",
            "agy_home": str(agy.cli_home(self.env)),
            "agy_model": "Gemini 4 Neon (XHigh)",
            "agy_effort": "xhigh",
            "agy_mode": "auto",
            "agy_agent": "",
            "agy_route": "plan",
        }
        executor = recovery.RestoreExecutor({
            **self.env,
            "AI_RESTORE_VERIFY_TIMEOUT": "0.5",
            "AI_RESTORE_VERIFY_STABILITY": "0.01",
            "AI_RESTORE_POLL_INTERVAL": "0.01",
        })
        reader = partial(agy.current_session, reader=lambda _pid: self.process)
        with patch.object(agy, "current_session", wraps=reader):
            # 1. Renamed 1.6.1 label verifies offline (without catalog).
            self.status(model={"id": "Gemini Neon (XHigh)", "display_name": "Gemini Neon (XHigh)", "effort": "xhigh"})
            executor.tmux = FakeTmux()
            verified, failures, blocked = executor.verify_round([
                recovery.Attempt(item=dict(base_item), grok_offset=None, existing_process=False, verify_timeout=0.5, sent=True)
            ])
            self.assertEqual((len(verified), failures, blocked), (1, {}, {}))

            # 2. Renamed 1.6.1 label also verifies with 1.6.1 cached catalog.
            agy_catalog.save_cached_catalog(
                agy_catalog.build_catalog(
                    [("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"), ("gemini-helium-xhigh", "Gemini Helium (XHigh)")],
                    route="plan", fetched_at=100.0,
                ),
                environment=self.env,
            )
            executor.tmux = FakeTmux()
            verified, failures, blocked = executor.verify_round([
                recovery.Attempt(item=dict(base_item), grok_offset=None, existing_process=False, verify_timeout=0.5, sent=True)
            ])
            self.assertEqual((len(verified), failures, blocked), (1, {}, {}))

            # 3. Silent fallback to Gemini Helium (XHigh) MUST NOT verify.
            self.status(model={"id": "Gemini Helium (XHigh)", "display_name": "Gemini Helium (XHigh)", "effort": "xhigh"})
            executor.tmux = FakeTmux()
            verified, failures, _ = executor.verify_round([
                recovery.Attempt(item=dict(base_item), grok_offset=None, existing_process=False, verify_timeout=0.08, sent=True)
            ])
            self.assertEqual(len(verified), 0)
            self.assertEqual(len(failures), 1)

            # 4. Same display label with conflicting observed effort must NOT match even when expected effort is "".
            self.status(model={"id": "Gemini Neon (XHigh)", "display_name": "Gemini Neon (XHigh)", "effort": "high"})
            current = executor.agy_session(base_item)
            self.assertIsNotNone(current)
            self.assertFalse(executor.agy_config_matches(
                {**base_item, "agy_model": "Gemini Neon (XHigh)", "agy_effort": ""},
                current,
            ))
            # Non-effort-encoding Orchestrator with unspecified expected effort still accepts observed effort.
            self.status(model={"id": "Orchestrator (Neon)", "display_name": "Orchestrator (Neon)", "effort": "high"})
            orch_current = executor.agy_session(base_item)
            self.assertIsNotNone(orch_current)
            self.assertTrue(executor.agy_config_matches(
                {**base_item, "agy_model": "Orchestrator (Neon)", "agy_effort": ""},
                orch_current,
            ))


if __name__ == "__main__":
    unittest.main()

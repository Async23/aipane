"""Behavior tests for the pane-local Agent Activity resolver."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from dataclasses import replace
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from agent_activity import (  # noqa: E402
    ACTIVITY_REPORTER_OPTION,
    ACTIVITY_WAITING_OPTION,
    ActivityReadError,
    ActivitySession,
    ActivityWriteError,
    AgentActivity,
    InMemoryActivityAdapter,
    ListedPaneActivity,
    PaneActivity,
    _agent_commands_compatible,
    codex_goal_state,
    is_mcode_command,
)


def make_codex_history(
    codex_home: Path,
    *,
    session_id: str,
    lifecycles: list[tuple[str, str, int, int | None]],
) -> Path:
    transcript = (
        codex_home
        / "sessions"
        / "2026"
        / "08"
        / "14"
        / f"rollout-2026-08-14T19-00-41-{session_id}.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    records = []
    for turn_id, status, started_at, completed_at in lifecycles:
        records.append(
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_started",
                    "turn_id": turn_id,
                    "started_at": started_at,
                },
            }
        )
        if status != "inProgress":
            records.append(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": (
                            "turn_aborted"
                            if status == "interrupted"
                            else "task_complete"
                        ),
                        "turn_id": turn_id,
                        "completed_at": completed_at,
                        **(
                            {"error": {"message": "turn failed"}}
                            if status == "failed"
                            else {}
                        ),
                    },
                }
            )
    transcript.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )

    history = sqlite3.connect(codex_home / "thread_history_1.sqlite")
    try:
        history.executescript(
            """
            CREATE TABLE thread_turns (
                thread_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                rollout_ordinal INTEGER NOT NULL,
                status TEXT NOT NULL,
                started_at INTEGER,
                completed_at INTEGER,
                rollout_end_byte_offset INTEGER,
                PRIMARY KEY (thread_id, turn_id)
            );
            CREATE TABLE thread_history_projection_state (
                thread_id TEXT PRIMARY KEY,
                next_rollout_byte_offset INTEGER NOT NULL,
                next_rollout_ordinal INTEGER NOT NULL
            );
            """
        )
        for ordinal, (turn_id, status, started_at, completed_at) in enumerate(
            lifecycles, start=1
        ):
            history.execute(
                "INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    turn_id,
                    ordinal,
                    status,
                    started_at,
                    completed_at,
                    transcript.stat().st_size if status != "inProgress" else None,
                ),
            )
        history.execute(
            "INSERT INTO thread_history_projection_state VALUES (?, ?, ?)",
            (session_id, transcript.stat().st_size, len(lifecycles) + 1),
        )
        history.commit()
    finally:
        history.close()
    return transcript


def make_kimi_session(
    kimi_home: Path,
    *,
    session_id: str,
    wire_records: list[dict[str, object]],
    last_turn_reason: str,
    updated_at: int,
) -> Path:
    session_dir = kimi_home / "sessions" / "wd_removed_1234" / session_id
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_text(
        "".join(json.dumps(record) + "\n" for record in wire_records),
        encoding="utf-8",
    )
    (session_dir / "state.json").write_text(
        json.dumps(
            {
                "id": session_id,
                "updatedAt": updated_at,
                "lastTurnReason": last_turn_reason,
            }
        ),
        encoding="utf-8",
    )
    (kimi_home / "session_index.jsonl").write_text(
        json.dumps(
            {
                "sessionId": session_id,
                "sessionDir": str(session_dir),
                # The regression: Kimi's original cwd was renamed mid-turn.
                "workDir": str(kimi_home.parent / "removed-workspace"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return session_dir


def make_kimi_busy_pane(
    kimi_home: Path,
    session_id: str,
    *,
    reported_at: int = 1_788_328_946_526,
) -> PaneActivity:
    return PaneActivity(
        pane_id="%7",
        current_command="kimi",
        pane_tty="/dev/ttys023",
        socket_path="/private/tmp/tmux/default",
        server_pid="30402",
        marker="kimi",
        reporter="kimi",
        marker_updated_at=str(reported_at),
        record=json.dumps(
            {
                "version": 1,
                "revision": "revision-kimi",
                "generation": "generation-kimi",
                "owner": "kimi",
                "reported": "busy",
                "updated_at": reported_at,
                "pane": {
                    "id": "%7",
                    "tty": "/dev/ttys023",
                    "socket": "/private/tmp/tmux/default",
                    "server_pid": "30402",
                },
                "process": {"pid": 123, "started_at": "process-1"},
                "session": {
                    "id": session_id,
                    "kimi_home": str(kimi_home),
                },
            }
        ),
    )


class AgentActivityTests(unittest.TestCase):
    def activity_for(self, pane: PaneActivity, **kwargs):
        environment = kwargs.get("environment")
        adapter = InMemoryActivityAdapter(
            [pane],
            environment=environment,
        )
        return AgentActivity(adapter=adapter, **kwargs), adapter

    def test_projection_read_failure_is_reported_as_unknown(self):
        class UnavailableAdapter(InMemoryActivityAdapter):
            def read(self, target):
                raise ActivityReadError(f"{target} disappeared")

            def list_panes(self):
                raise ActivityReadError("tmux unavailable")

        activity = AgentActivity(adapter=UnavailableAdapter())
        result = activity.inspect("%9")

        self.assertFalse(result.available)
        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.reason, "activity_projection_unavailable")
        report = activity.report("%9", "busy")
        self.assertEqual(report.state, "unknown")
        self.assertFalse(report.accepted)
        reconcile = activity.reconcile()
        self.assertFalse(reconcile.available)
        self.assertTrue(reconcile.errors)

    def test_waiting_registry_projects_in_detached_session_and_never_changes_busy(self):
        pane = PaneActivity("%7", "2.1.336", target="work:@1.%7", pane_tty="/dev/ttys007",
                            marker="2.1.336", reporter="2.1.336", marker_updated_at="100")
        activity, adapter = self.activity_for(pane)
        adapter.attached[pane.pane_id] = False
        native = {"pid": 41, "status": "waiting", "version": "2.1.336", "tty": "ttys007", "updated_at": 101}
        with mock.patch("agent_activity.load_claude_session_states", return_value={pane.target: native}):
            activity.reconcile()
            self.assertEqual(adapter.read(pane.pane_id).waiting_marker, pane.current_command)
            self.assertTrue(activity.inspect(pane.pane_id).waiting)
            writes = list(adapter.writes)
            activity.reconcile()
            self.assertEqual(adapter.writes, writes)
            native["status"] = "busy"
            activity.reconcile()
            self.assertFalse(adapter.read(pane.pane_id).waiting_marker)
            self.assertEqual(adapter.read(pane.pane_id).marker, pane.current_command)

    def test_attached_waiting_reconcile_wakes_on_enter_leave_and_skips_steady_state(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            env = {"CLAUDE_CONFIG_DIR": raw_tmp}
            pane = PaneActivity(
                "%7",
                "2.1.336",
                target="work:@1.%7",
                pane_tty="/dev/ttys007",
                marker="2.1.336",
                reporter="2.1.336",
                marker_updated_at="100",
            )
            activity, adapter = self.activity_for(pane, environment=env)
            native = {
                "pid": 41,
                "status": "waiting",
                "version": "2.1.336",
                "tty": "ttys007",
                "updated_at": 101,
            }
            with mock.patch(
                "agent_activity.load_claude_session_states",
                return_value={pane.target: native},
            ):
                # 1. Entering waiting on an attached pane marks changed and wakes once.
                entered = activity.reconcile()
                self.assertTrue(entered.changed)
                self.assertTrue(entered.busy)
                self.assertEqual(adapter.wake_count, 1)
                self.assertEqual(adapter.read("%7").waiting_marker, "2.1.336")
                self.assertEqual(
                    adapter.writes,
                    [("%7", ACTIVITY_WAITING_OPTION, "2.1.336")],
                )

                # 2. Steady-state subsequent reconcile while still waiting does not write or wake.
                adapter.writes.clear()
                steady_waiting = activity.reconcile()
                self.assertFalse(steady_waiting.changed)
                self.assertTrue(steady_waiting.busy)
                self.assertEqual(adapter.wake_count, 1)
                self.assertEqual(adapter.writes, [])

                # 3. Leaving waiting (while still busy) marks changed and wakes once.
                native["status"] = "busy"
                left = activity.reconcile()
                self.assertTrue(left.changed)
                self.assertTrue(left.busy)
                self.assertEqual(adapter.wake_count, 2)
                self.assertEqual(adapter.read("%7").waiting_marker, "")
                self.assertEqual(adapter.read("%7").marker, "2.1.336")
                self.assertEqual(
                    adapter.writes,
                    [("%7", ACTIVITY_WAITING_OPTION, None)],
                )

                # 4. Steady-state busy reconcile after leaving waiting does not write or wake.
                adapter.writes.clear()
                steady_busy = activity.reconcile()
                self.assertFalse(steady_busy.changed)
                self.assertTrue(steady_busy.busy)
                self.assertEqual(adapter.wake_count, 2)
                self.assertEqual(adapter.writes, [])

    def test_two_attached_panes_waiting_transitions_coalesce_to_single_wake(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            env = {"CLAUDE_CONFIG_DIR": raw_tmp}
            pane_a = PaneActivity(
                "%7",
                "2.1.336",
                target="work:@1.%7",
                pane_tty="/dev/ttys007",
                marker="2.1.336",
                reporter="2.1.336",
                marker_updated_at="100",
            )
            pane_b = PaneActivity(
                "%8",
                "2.1.336",
                target="work:@2.%8",
                pane_tty="/dev/ttys008",
                marker="2.1.336",
                reporter="2.1.336",
                marker_updated_at="100",
                waiting_marker="2.1.336",
            )
            adapter = InMemoryActivityAdapter([pane_a, pane_b], environment=env)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_matches=lambda *_args: False,
                process_started_at=lambda *_args: "",
            )
            states = {
                pane_a.target: {
                    "pid": 41,
                    "status": "waiting",
                    "version": "2.1.336",
                    "tty": "ttys007",
                    "updated_at": 101,
                },
                pane_b.target: {
                    "pid": 42,
                    "status": "busy",
                    "version": "2.1.336",
                    "tty": "ttys008",
                    "updated_at": 101,
                },
            }
            with mock.patch(
                "agent_activity.load_claude_session_states",
                side_effect=lambda targets, *_a, **_kw: {
                    t: states[t] for t in targets if t in states
                },
            ):
                first = activity.reconcile()
                self.assertTrue(first.changed)
                self.assertTrue(first.busy)
                self.assertEqual(adapter.read("%7").waiting_marker, "2.1.336")
                self.assertEqual(adapter.read("%8").waiting_marker, "")
                self.assertEqual(
                    adapter.writes,
                    [
                        ("%7", ACTIVITY_WAITING_OPTION, "2.1.336"),
                        ("%8", ACTIVITY_WAITING_OPTION, None),
                    ],
                )
                self.assertEqual(adapter.wake_count, 1)

                adapter.writes.clear()
                states[pane_a.target]["status"] = "busy"
                states[pane_b.target]["status"] = "waiting"
                second = activity.reconcile()
                self.assertTrue(second.changed)
                self.assertTrue(second.busy)
                self.assertEqual(adapter.read("%7").waiting_marker, "")
                self.assertEqual(adapter.read("%8").waiting_marker, "2.1.336")
                self.assertEqual(
                    adapter.writes,
                    [
                        ("%7", ACTIVITY_WAITING_OPTION, None),
                        ("%8", ACTIVITY_WAITING_OPTION, "2.1.336"),
                    ],
                )
                self.assertEqual(adapter.wake_count, 2)

    def test_detached_waiting_transition_writes_option_without_busy_changed_or_wake(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            env = {"CLAUDE_CONFIG_DIR": raw_tmp}
            pane = PaneActivity(
                "%7",
                "2.1.336",
                target="work:@1.%7",
                pane_tty="/dev/ttys007",
                marker="2.1.336",
                reporter="2.1.336",
                marker_updated_at="100",
            )
            activity, adapter = self.activity_for(pane, environment=env)
            adapter.attached[pane.pane_id] = False
            native = {
                "pid": 41,
                "status": "waiting",
                "version": "2.1.336",
                "tty": "ttys007",
                "updated_at": 101,
            }
            with mock.patch(
                "agent_activity.load_claude_session_states",
                return_value={pane.target: native},
            ):
                entered = activity.reconcile()
                self.assertEqual(adapter.read("%7").waiting_marker, "2.1.336")
                self.assertEqual(
                    adapter.writes,
                    [("%7", ACTIVITY_WAITING_OPTION, "2.1.336")],
                )
                self.assertFalse(entered.busy)
                self.assertFalse(entered.changed)
                self.assertEqual(adapter.wake_count, 0)

                adapter.writes.clear()
                native["status"] = "busy"
                left = activity.reconcile()
                self.assertEqual(adapter.read("%7").waiting_marker, "")
                self.assertEqual(adapter.writes, [("%7", ACTIVITY_WAITING_OPTION, None)])
                self.assertFalse(left.busy)
                self.assertFalse(left.changed)
                self.assertEqual(adapter.wake_count, 0)

    def test_shared_window_waiting_transition_wakes_regardless_of_enumeration_order(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            env = {"CLAUDE_CONFIG_DIR": raw_tmp}
            for order in ((False, True), (True, False)):
                with self.subTest(order=order):
                    pane = PaneActivity(
                        "%7",
                        "2.1.336",
                        target="attached:@1.%7",
                        pane_tty="/dev/ttys007",
                        marker="2.1.336",
                        reporter="2.1.336",
                        marker_updated_at="100",
                    )

                    class SharedWindowAdapter(InMemoryActivityAdapter):
                        def __init__(self, panes, attach_order):
                            super().__init__(panes, environment=env)
                            self.attach_order = attach_order

                        def list_panes(self):
                            current = self.panes["%7"]
                            rows = []
                            for is_attached in self.attach_order:
                                session_name = "attached" if is_attached else "detached"
                                rows.append(
                                    ListedPaneActivity(
                                        is_attached,
                                        replace(current, target=f"{session_name}:@1.%7"),
                                    )
                                )
                            return self.owner, rows

                    adapter = SharedWindowAdapter([pane], order)
                    activity = AgentActivity(
                        adapter=adapter,
                        environment=env,
                        process_matches=lambda *_args: False,
                        process_started_at=lambda *_args: "",
                    )
                    native = {
                        "pid": 41,
                        "status": "waiting",
                        "version": "2.1.336",
                        "tty": "ttys007",
                        "updated_at": 101,
                    }
                    states = {
                        "detached:@1.%7": native,
                        "attached:@1.%7": native,
                    }
                    with mock.patch(
                        "agent_activity.load_claude_session_states",
                        side_effect=lambda targets, *_a, **_kw: {
                            t: states[t] for t in targets if t in states
                        },
                    ):
                        # Enter waiting: writes once, reports changed=True, wakes once.
                        entered = activity.reconcile()
                        self.assertTrue(entered.changed)
                        self.assertTrue(entered.busy)
                        self.assertEqual(adapter.read("%7").waiting_marker, "2.1.336")
                        self.assertEqual(
                            adapter.writes,
                            [("%7", ACTIVITY_WAITING_OPTION, "2.1.336")],
                        )
                        self.assertEqual(adapter.wake_count, 1)

                        # Steady-state waiting: no writes, changed=False, no extra wake.
                        adapter.writes.clear()
                        steady = activity.reconcile()
                        self.assertFalse(steady.changed)
                        self.assertTrue(steady.busy)
                        self.assertEqual(adapter.writes, [])
                        self.assertEqual(adapter.wake_count, 1)

                        # Leave waiting: writes once, reports changed=True, wakes once.
                        native["status"] = "busy"
                        left = activity.reconcile()
                        self.assertTrue(left.changed)
                        self.assertTrue(left.busy)
                        self.assertEqual(adapter.read("%7").waiting_marker, "")
                        self.assertEqual(
                            adapter.writes,
                            [("%7", ACTIVITY_WAITING_OPTION, None)],
                        )
                        self.assertEqual(adapter.wake_count, 2)

    def test_sync_waiting_identity_mismatch_and_lock_noop_return_false_without_wake(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            env = {"CLAUDE_CONFIG_DIR": raw_tmp}
            base_pane = PaneActivity(
                "%7",
                "2.1.336",
                target="work:@1.%7",
                pane_tty="/dev/ttys007",
                pane_pid="1001",
                marker="2.1.336",
                reporter="2.1.336",
                marker_updated_at="100",
            )
            native = {
                "pid": 41,
                "status": "waiting",
                "version": "2.1.336",
                "tty": "ttys007",
                "updated_at": 101,
            }

            # 1. Live identity mismatch under lock returns False without writes or wake.
            class IdentityShiftAdapter(InMemoryActivityAdapter):
                def read(self, target: str) -> PaneActivity:
                    return replace(super().read(target), pane_pid="2002")

            adapter = IdentityShiftAdapter([base_pane], environment=env)
            activity = AgentActivity(adapter=adapter, environment=env)
            with mock.patch(
                "agent_activity.load_claude_session_states",
                return_value={base_pane.target: native},
            ):
                view = activity._resolve(base_pane)
                self.assertFalse(activity._sync_waiting(base_pane, view))
                result = activity.reconcile()
                self.assertFalse(result.changed)
                self.assertEqual(adapter.wake_count, 0)
                self.assertEqual(adapter.writes, [])
                self.assertEqual(adapter.panes["%7"].waiting_marker, "")

            # 2. Concurrent writer already synced waiting marker before locked read -> no-op.
            class ConcurrentWriterAdapter(InMemoryActivityAdapter):
                def read(self, target: str) -> PaneActivity:
                    return replace(super().read(target), waiting_marker="2.1.336")

            concurrent_adapter = ConcurrentWriterAdapter([base_pane], environment=env)
            concurrent_activity = AgentActivity(adapter=concurrent_adapter, environment=env)
            with mock.patch(
                "agent_activity.load_claude_session_states",
                return_value={base_pane.target: native},
            ):
                view = concurrent_activity._resolve(base_pane)
                self.assertFalse(concurrent_activity._sync_waiting(base_pane, view))
                result = concurrent_activity.reconcile()
                self.assertFalse(result.changed)
                self.assertEqual(concurrent_adapter.wake_count, 0)
                self.assertEqual(concurrent_adapter.writes, [])

            # 3. Live evidence stops waiting before locked re-resolve -> no-op inside lock.
            transient_activity, transient_adapter = self.activity_for(
                base_pane,
                environment=env,
            )
            call_count = 0

            def flip_before_lock(*_args, **_kwargs):
                nonlocal call_count
                call_count += 1
                status = "waiting" if call_count == 1 else "busy"
                return {base_pane.target: {**native, "status": status}}

            with mock.patch(
                "agent_activity.load_claude_session_states",
                side_effect=flip_before_lock,
            ):
                result = transient_activity.reconcile()
                self.assertEqual(call_count, 2)
                self.assertFalse(result.changed)
                self.assertEqual(transient_adapter.wake_count, 0)
                self.assertEqual(transient_adapter.writes, [])
                self.assertEqual(transient_adapter.read("%7").waiting_marker, "")

    def test_clear_wakes_only_when_clearing_effective_display_markers(self):
        # 1. Clearing effective busy + waiting markers clears options and wakes once.
        busy_waiting = PaneActivity(
            "%7",
            "claude",
            pane_pid="1001",
            marker="claude",
            waiting_marker="claude",
            reporter="claude",
            marker_updated_at="100",
            record='{"version":1}',
        )
        activity, adapter = self.activity_for(busy_waiting)
        self.assertTrue(activity.clear("%7"))
        self.assertEqual(adapter.wake_count, 1)
        self.assertEqual(adapter.read("%7").marker, "")
        self.assertEqual(adapter.read("%7").waiting_marker, "")
        self.assertEqual(adapter.read("%7").reporter, "")
        self.assertEqual(adapter.read("%7").record, "")

        # Repeated clear on an already-empty pane is a no-op and does not wake.
        self.assertFalse(activity.clear("%7"))
        self.assertEqual(adapter.wake_count, 1)

        # 2. Clearing an effective busy-only marker wakes once.
        busy_only = PaneActivity(
            "%7b",
            "claude",
            marker="claude",
            reporter="claude",
            marker_updated_at="100",
        )
        busy_activity, busy_adapter = self.activity_for(busy_only)
        self.assertTrue(busy_activity.clear("%7b"))
        self.assertEqual(busy_adapter.wake_count, 1)
        self.assertEqual(busy_adapter.read("%7b").marker, "")

        # 3. Clearing an orphan waiting marker unsets it without waking.
        orphan_waiting = PaneActivity("%8", "claude", waiting_marker="claude")
        waiting_activity, waiting_adapter = self.activity_for(orphan_waiting)
        self.assertTrue(waiting_activity.clear("%8"))
        self.assertEqual(waiting_adapter.wake_count, 0)
        self.assertEqual(waiting_adapter.read("%8").waiting_marker, "")

        # 4. Clearing stale mismatched-command markers unsets them without waking.
        stale_mismatch = PaneActivity(
            "%8b",
            "zsh",
            marker="claude",
            waiting_marker="claude",
            reporter="claude",
            marker_updated_at="100",
            record='{"version":1}',
        )
        stale_activity, stale_adapter = self.activity_for(stale_mismatch)
        self.assertTrue(stale_activity.clear("%8b"))
        self.assertEqual(stale_adapter.wake_count, 0)
        self.assertEqual(stale_adapter.read("%8b").marker, "")
        self.assertEqual(stale_adapter.read("%8b").waiting_marker, "")
        self.assertEqual(stale_adapter.read("%8b").record, "")

        # 5. Clearing metadata-only idle options clears them without waking.
        idle_only = PaneActivity(
            "%9",
            "claude",
            reporter="claude",
            record='{"version":1}',
        )
        idle_activity, idle_adapter = self.activity_for(idle_only)
        self.assertTrue(idle_activity.clear("%9"))
        self.assertEqual(idle_adapter.wake_count, 0)
        self.assertEqual(idle_adapter.read("%9").reporter, "")
        self.assertEqual(idle_adapter.read("%9").record, "")

        # 6. Identity mismatch under lock returns False without clearing or waking.
        class ShiftOnSecondReadAdapter(InMemoryActivityAdapter):
            def __init__(self, panes):
                super().__init__(panes)
                self.reads = 0

            def read(self, target: str) -> PaneActivity:
                self.reads += 1
                pane = super().read(target)
                return replace(pane, pane_pid="2002") if self.reads >= 2 else pane

        shift_adapter = ShiftOnSecondReadAdapter([busy_waiting])
        shift_activity = AgentActivity(adapter=shift_adapter)
        self.assertFalse(shift_activity.clear("%7"))
        self.assertEqual(shift_adapter.wake_count, 0)
        self.assertEqual(shift_adapter.writes, [])

    def test_plan_input_pairs_calls_across_appends_cancellation_and_reopen(self):
        from codex_sessions import waiting_for_plan_input
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "rollout.jsonl"
            def append(kind, **payload):
                with log.open("a") as f:
                    f.write(json.dumps({"type": kind, "payload": payload}) + "\n")
            def ask(key, name="request_user_input"):
                append("response_item", type="function_call", name=name, call_id=key)
            append("event_msg", type="task_started", turn_id="t", collaboration_mode_kind="plan")
            ask("background", "request_user_input_async")
            self.assertFalse(waiting_for_plan_input(log, "t"))
            ask("one")
            ask("two")
            append("response_item", type="function_call_output", call_id="other")
            self.assertTrue(waiting_for_plan_input(log, "t"))
            append("response_item", type="function_call_output", call_id="two")
            self.assertTrue(waiting_for_plan_input(log, "t"))
            append("response_item", type="function_call_output", call_id="one")
            self.assertFalse(waiting_for_plan_input(log, "t"))
            ask("cancelled")
            append("event_msg", type="turn_aborted", turn_id="t")
            self.assertFalse(waiting_for_plan_input(log, "t"))
            log.unlink()
            append("event_msg", type="task_started", turn_id="fresh", collaboration_mode_kind="default")
            ask("normal")
            self.assertFalse(waiting_for_plan_input(log, "fresh"))

    def test_failed_projection_change_rolls_back_prior_writes(self):
        pane = PaneActivity(
            pane_id="%7",
            current_command="codex",
            marker="codex",
            reporter="codex",
            marker_updated_at="1000",
            record='{"version":1}',
        )

        class FailingAdapter(InMemoryActivityAdapter):
            def unset_option(self, target, option):
                if option == ACTIVITY_REPORTER_OPTION:
                    raise ActivityWriteError("synthetic failure")
                super().unset_option(target, option)

        adapter = FailingAdapter([pane])
        activity = AgentActivity(adapter=adapter)

        with self.assertRaisesRegex(ActivityWriteError, "synthetic failure"):
            activity.clear(pane.pane_id)

        self.assertEqual(adapter.read(pane.pane_id), pane)

    def test_unrecognized_codex_goal_status_fails_closed(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp)
            connection = sqlite3.connect(codex_home / "goals_1.sqlite")
            try:
                connection.execute(
                    "CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY, status TEXT)"
                )
                connection.execute(
                    "INSERT INTO thread_goals VALUES (?, ?)",
                    ("thread-unknown-goal", "future_status"),
                )
                connection.commit()
            finally:
                connection.close()

            self.assertEqual(
                codex_goal_state(codex_home, "thread-unknown-goal"),
                "unknown",
            )

    def legacy_resolver_and_pane(
        self,
        home: Path,
        session_id: str,
    ) -> tuple[AgentActivity, PaneActivity]:
        registry = home / "registry.jsonl"
        registry.write_text(
            json.dumps(
                {
                    "ts": 1_786_705_287,
                    "sock": "/private/tmp/tmux/default",
                    "srv": "30402",
                    "pane": "%12",
                    "tool": "x",
                    "sid": session_id,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/aipane-test-legacy",  # Never resolve a real foreground Codex.
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
            marker="codex",
            reporter="codex",
            marker_updated_at="1786706587976",
        )
        resolver, _adapter = self.activity_for(
            pane,
            environment={
                "HOME": str(home),
                "CODEX_HOME": str(home / ".codex"),
                "AIPANE_REGISTRY": str(registry),
            },
            process_started_at=lambda _pane: 1_786_705_241_000,
        )
        return resolver, pane

    def test_failed_codex_turn_supersedes_its_stale_busy_report(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp) / ".codex"
            transcript = (
                codex_home
                / "sessions"
                / "2026"
                / "08"
                / "14"
                / "rollout-2026-08-14T19-00-41-thread-1.jsonl"
            )
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                "\n".join(
                    (
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "task_started",
                                    "turn_id": "turn-1",
                                    "started_at": 1_786_705_339,
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "task_complete",
                                    "turn_id": "turn-1",
                                    "error": {"message": "remote compact failed"},
                                    "completed_at": 1_786_707_036,
                                },
                            }
                        ),
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            history = sqlite3.connect(codex_home / "thread_history_1.sqlite")
            try:
                history.executescript(
                    """
                    CREATE TABLE thread_turns (
                        thread_id TEXT NOT NULL,
                        turn_id TEXT NOT NULL,
                        rollout_ordinal INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        started_at INTEGER,
                        completed_at INTEGER,
                        rollout_end_byte_offset INTEGER,
                        PRIMARY KEY (thread_id, turn_id)
                    );
                    CREATE TABLE thread_history_projection_state (
                        thread_id TEXT PRIMARY KEY,
                        next_rollout_byte_offset INTEGER NOT NULL,
                        next_rollout_ordinal INTEGER NOT NULL
                    );
                    """
                )
                history.execute(
                    """
                    INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "thread-1",
                        "turn-1",
                        1,
                        "failed",
                        1_786_705_339,
                        1_786_707_036,
                        transcript.stat().st_size,
                    ),
                )
                history.execute(
                    "INSERT INTO thread_history_projection_state VALUES (?, ?, ?)",
                    ("thread-1", transcript.stat().st_size, 2),
                )
                history.commit()
            finally:
                history.close()

            record = json.dumps(
                {
                    "version": 1,
                    "revision": "revision-1",
                    "generation": "generation-1",
                    "owner": "codex",
                    "reported": "busy",
                    "updated_at": 1_786_706_587_976,
                    "pane": {
                        "id": "%12",
                        "tty": "/dev/ttys031",
                        "socket": "/private/tmp/tmux/default",
                        "server_pid": "30402",
                    },
                    "process": {"pid": 6322, "started_at": "process-1"},
                    "root": {
                        "session_id": "thread-1",
                        "turn_id": "turn-1",
                        "transcript_path": str(transcript),
                        "codex_home": str(codex_home),
                    },
                },
                separators=(",", ":"),
            )
            pane = PaneActivity(
                pane_id="%12",
                current_command="codex",
                pane_tty="/dev/ttys031",
                socket_path="/private/tmp/tmux/default",
                server_pid="30402",
                marker="codex",
                reporter="codex",
                marker_updated_at="1786706587976",
                record=record,
            )

            resolver, adapter = self.activity_for(
                pane,
                process_matches=lambda _process, _pane: True,
            )
            view = resolver.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertTrue(view.repairable)
            self.assertEqual(view.evidence, "turn-1")

            self.assertTrue(resolver.reconcile().busy)
            stale = adapter.read(pane.pane_id)
            adapter.list_panes = lambda: (
                "owner",
                [ListedPaneActivity(True, stale)],
            )
            adapter.add(
                PaneActivity(
                    **{**stale.__dict__, "pane_tty": "/dev/ttys099"}
                )
            )
            write_count = len(adapter.writes)
            raced = resolver.reconcile()
            self.assertFalse(raced.changed)
            self.assertTrue(raced.busy)
            self.assertEqual(len(adapter.writes), write_count)

    def test_codex_early_idle_report_is_ignored_unless_compatibility_is_enabled(self):
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            marker="codex",
            reporter="codex",
        )
        activity, adapter = self.activity_for(pane)

        ignored = activity.report(
            pane.pane_id,
            "idle",
            {"hook_event_name": "Stop"},
            now_ms=2_000,
        )

        self.assertFalse(ignored.accepted)
        self.assertEqual(adapter.read(pane.pane_id).marker, "codex")

        compatible, compatible_adapter = self.activity_for(
            pane,
            environment={"TMUX_WINDOW_WRAP_ALLOW_CODEX_STOP_IDLE": "1"},
        )
        accepted = compatible.report(
            pane.pane_id,
            "idle",
            {"hook_event_name": "Stop"},
            now_ms=2_000,
        )
        self.assertTrue(accepted.accepted)
        self.assertEqual(compatible_adapter.read(pane.pane_id).marker, "")

    def test_legacy_codex_marker_uses_matching_registry_binding(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            codex_home = home / ".codex"
            make_codex_history(
                codex_home,
                session_id="thread-legacy",
                lifecycles=[
                    ("turn-failed", "failed", 1_786_705_339, 1_786_707_036)
                ],
            )
            registry = home / "registry.jsonl"
            registry.write_text(
                json.dumps(
                    {
                        "ts": 1_786_705_287,
                        "sock": "/private/tmp/tmux/default",
                        "srv": "30402",
                        "pane": "%12",
                        "tool": "x",
                        "sid": "thread-legacy",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            pane = PaneActivity(
                pane_id="%12",
                current_command="codex",
                pane_tty="/dev/aipane-test-legacy",  # Never resolve a real foreground Codex.
                socket_path="/private/tmp/tmux/default",
                server_pid="30402",
                marker="codex",
                reporter="codex",
                marker_updated_at="1786706587976",
            )

            resolver, adapter = self.activity_for(
                pane,
                environment={
                    "HOME": str(home),
                    "CODEX_HOME": str(codex_home),
                    "AIPANE_REGISTRY": str(registry),
                },
                process_started_at=lambda _pane: 1_786_705_241_000,
            )
            view = resolver.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertTrue(view.repairable)
            self.assertEqual(view.evidence, "turn-failed")

            self.assertTrue(resolver.reconcile().busy)
            self.assertTrue(resolver.reconcile().changed)
            repaired = resolver.inspect(pane.pane_id)
            self.assertEqual(repaired.state, "idle")
            self.assertEqual(repaired.reason, "codex_turn_failed")
            self.assertTrue(adapter.read(pane.pane_id).record)

    def test_later_codex_turn_prevents_old_terminal_from_clearing_busy(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            make_codex_history(
                home / ".codex",
                session_id="thread-continuing",
                lifecycles=[
                    ("turn-old", "failed", 1_786_705_339, 1_786_705_500),
                    ("turn-new", "inProgress", 1_786_706_700, None),
                ],
            )
            resolver, pane = self.legacy_resolver_and_pane(
                home,
                "thread-continuing",
            )

            view = resolver.inspect(pane.pane_id)

            self.assertEqual(view.state, "busy")
            self.assertFalse(view.repairable)
            self.assertEqual(view.evidence, "turn-new")

    def test_stale_codex_projection_falls_back_to_canonical_rollout(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            codex_home = home / ".codex"
            make_codex_history(
                codex_home,
                session_id="thread-rollout",
                lifecycles=[
                    ("turn-rollout", "failed", 1_786_705_339, 1_786_707_036)
                ],
            )
            history = sqlite3.connect(codex_home / "thread_history_1.sqlite")
            try:
                history.execute(
                    """
                    UPDATE thread_history_projection_state
                    SET next_rollout_byte_offset = 0
                    WHERE thread_id = ?
                    """,
                    ("thread-rollout",),
                )
                history.commit()
            finally:
                history.close()
            resolver, pane = self.legacy_resolver_and_pane(
                home,
                "thread-rollout",
            )

            view = resolver.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertEqual(view.reason, "codex_rollout_turn_failed")

    def test_new_codex_session_with_no_turn_remains_reported_idle(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp) / ".codex"
            transcript = make_codex_history(
                codex_home,
                session_id="thread-new-session",
                lifecycles=[],
            )
            record = json.dumps(
                {
                    "version": 1,
                    "revision": "revision-session",
                    "generation": "generation-session",
                    "owner": "codex",
                    "reported": "idle",
                    "updated_at": 1_786_706_587_976,
                    "pane": {
                        "id": "%12",
                        "tty": "/dev/ttys031",
                        "socket": "/private/tmp/tmux/default",
                        "server_pid": "30402",
                    },
                    "process": {"pid": 6322, "started_at": "process-1"},
                    "root": {
                        "session_id": "thread-new-session",
                        "turn_id": "",
                        "transcript_path": str(transcript),
                        "codex_home": str(codex_home),
                    },
                },
                separators=(",", ":"),
            )
            pane = PaneActivity(
                pane_id="%12",
                current_command="codex",
                pane_tty="/dev/ttys031",
                socket_path="/private/tmp/tmux/default",
                server_pid="30402",
                reporter="codex",
                record=record,
            )

            resolver, _adapter = self.activity_for(
                pane,
                process_matches=lambda _process, _pane: True,
            )
            view = resolver.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertEqual(view.reason, "codex_session_idle")

    def test_codex_prompt_report_captures_exact_turn_reference(self):
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/ttys031",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "thread-prompt",
            "turn_id": "turn-prompt",
            "transcript_path": "/tmp/codex/sessions/prompt.jsonl",
        }

        activity, adapter = self.activity_for(
            pane,
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: {
                "pid": 6322,
                "started_at": "Fri Aug 14 19:00:41 2026",
            },
        )
        report = activity.report(
            pane.pane_id,
            "busy",
            payload,
            now_ms=1_786_706_587_976,
        )

        record = json.loads(adapter.read(pane.pane_id).record)
        self.assertEqual(report.state, "busy")
        self.assertEqual(
            record["root"],
            {
                "session_id": "thread-prompt",
                "turn_id": "turn-prompt",
                "transcript_path": "/tmp/codex/sessions/prompt.jsonl",
                "codex_home": "/tmp/codex",
            },
        )
        self.assertEqual(record["pane"]["id"], "%12")
        self.assertEqual(record["process"]["pid"], 6322)

    def test_old_codex_completion_cannot_clear_a_newer_turn(self):
        process = {
            "pid": 6322,
            "started_at": "Fri Aug 14 19:00:41 2026",
        }
        activity, adapter = self.activity_for(
            PaneActivity(
                pane_id="%12",
                current_command="codex",
                pane_tty="/dev/ttys031",
                socket_path="/private/tmp/tmux/default",
                server_pid="30402",
            ),
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: process,
        )
        pane = adapter.read("%12")
        busy = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "thread-race",
                "turn_id": "turn-new",
                "transcript_path": "/tmp/codex/sessions/race.jsonl",
            },
            now_ms=2_000,
        )
        busy_record = adapter.read(pane.pane_id).record

        late = activity.report(
            pane.pane_id,
            "idle",
            {
                "type": "agent-turn-complete",
                "thread-id": "thread-race",
                "turn-id": "turn-old",
            },
            now_ms=2_001,
        )

        self.assertFalse(late.accepted)
        self.assertEqual(late.state, "busy")
        self.assertEqual(adapter.read(pane.pane_id).record, busy_record)

    def test_matching_completion_preserves_turn_start_for_later_resolution(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp) / ".codex"
            transcript = make_codex_history(
                codex_home,
                session_id="thread-complete",
                lifecycles=[
                    (
                        "turn-complete",
                        "completed",
                        1_786_705_339,
                        1_786_707_036,
                    )
                ],
            )
            process = {"pid": 6322, "started_at": "process-1"}
            pane = PaneActivity(
                pane_id="%12",
                current_command="codex",
                pane_tty="/dev/ttys031",
                socket_path="/private/tmp/tmux/default",
                server_pid="30402",
            )
            activity, adapter = self.activity_for(
                pane,
                environment={"CODEX_HOME": str(codex_home)},
                process_identity=lambda _pane: process,
                process_matches=lambda _process, _pane: True,
            )
            busy = activity.report(
                pane.pane_id,
                "busy",
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "thread-complete",
                    "turn_id": "turn-complete",
                    "transcript_path": str(transcript),
                },
                now_ms=1_786_706_587_976,
            )
            busy_record = adapter.read(pane.pane_id).record

            completed = activity.report(
                pane.pane_id,
                "idle",
                {
                    "type": "agent-turn-complete",
                    "thread-id": "thread-complete",
                    "turn-id": "turn-complete",
                },
                now_ms=1_786_707_037_000,
            )
            completed_record = json.loads(adapter.read(pane.pane_id).record)
            resolved = activity.inspect(pane.pane_id)

            self.assertEqual(
                completed_record["updated_at"],
                1_786_706_587_976,
            )
            self.assertEqual(resolved.state, "idle")
            self.assertEqual(resolved.reason, "codex_turn_completed")

    def test_codex_completion_without_exact_record_cannot_clear_legacy_busy(self):
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            marker="codex",
            reporter="codex",
            marker_updated_at="2000",
        )

        activity, adapter = self.activity_for(pane)
        completion = activity.report(
            pane.pane_id,
            "idle",
            {
                "type": "agent-turn-complete",
                "thread-id": "thread-legacy",
                "turn-id": "turn-legacy",
            },
            now_ms=2_001,
        )

        self.assertFalse(completion.accepted)
        self.assertEqual(completion.state, "busy")
        self.assertEqual(adapter.read(pane.pane_id).record, "")

    def test_codex_subagent_progress_does_not_replace_root_turn(self):
        process = {"pid": 6322, "started_at": "process-1"}
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/ttys031",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        activity, adapter = self.activity_for(
            pane,
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: process,
        )
        root = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "thread-root",
                "turn_id": "turn-root",
                "transcript_path": "/tmp/codex/sessions/root.jsonl",
            },
            now_ms=2_000,
        )
        root_record = adapter.read(pane.pane_id).record
        wake_count = adapter.wake_count

        progress = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "PreToolUse",
                "session_id": "thread-child",
                "turn_id": "turn-child",
                "transcript_path": "/tmp/codex/sessions/child.jsonl",
                "agent_id": "researcher",
            },
            now_ms=2_100,
        )

        self.assertTrue(progress.accepted)
        self.assertEqual(adapter.wake_count, wake_count)
        self.assertEqual(adapter.read(pane.pane_id).record, root_record)

    def test_root_pre_tool_use_rebinds_when_a_new_turn_was_missed(self):
        process = {"pid": 6322, "started_at": "process-1"}
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/ttys031",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        activity, adapter = self.activity_for(
            pane,
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: process,
        )
        old_turn = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "thread-root",
                "turn_id": "turn-old",
                "transcript_path": "/tmp/codex/sessions/root.jsonl",
            },
            now_ms=2_000,
        )
        old_record = adapter.read(pane.pane_id).record

        new_turn = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "PreToolUse",
                "session_id": "thread-root",
                "turn_id": "turn-new",
                "transcript_path": "/tmp/codex/sessions/root.jsonl",
            },
            now_ms=2_100,
        )

        before = json.loads(old_record)
        after = json.loads(adapter.read(pane.pane_id).record)
        self.assertEqual(after["root"]["turn_id"], "turn-new")
        self.assertNotEqual(after["generation"], before["generation"])

    def test_reused_process_id_does_not_validate_a_stale_record(self):
        pane = PaneActivity(
            pane_id="%7",
            current_command="python3",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
            marker="python3",
            reporter="python3",
            record=json.dumps(
                {
                    "version": 1,
                    "revision": "revision-stale-pid",
                    "generation": "generation-stale-pid",
                    "owner": "python3",
                    "reported": "busy",
                    "updated_at": 2_000,
                    "pane": {
                        "id": "%7",
                        "tty": "",
                        "socket": "/private/tmp/tmux/default",
                        "server_pid": "30402",
                    },
                    "process": {
                        "pid": os.getpid(),
                        "started_at": "Mon Jan 01 00:00:00 2001",
                    },
                }
            ),
        )

        activity, _adapter = self.activity_for(pane)
        view = activity.inspect(pane.pane_id)

        self.assertEqual(view.state, "unknown")
        self.assertEqual(view.reason, "activity_identity_mismatch")

    def test_old_codex_session_end_cannot_clear_new_session(self):
        process = {"pid": 6322, "started_at": "process-1"}
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/ttys031",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        activity, adapter = self.activity_for(
            pane,
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: process,
        )
        busy = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "thread-new",
                "turn_id": "turn-new",
                "transcript_path": "/tmp/codex/sessions/new.jsonl",
            },
            now_ms=2_000,
        )
        busy_record = adapter.read(pane.pane_id).record

        ended = activity.report(
            pane.pane_id,
            "idle",
            {
                "hook_event_name": "SessionEnd",
                "session_id": "thread-old",
            },
            now_ms=2_100,
        )

        self.assertFalse(ended.accepted)
        self.assertEqual(ended.state, "busy")
        self.assertEqual(adapter.read(pane.pane_id).record, busy_record)

    def test_report_owner_accepts_claude_native_names_and_rejects_foreign_panes(self):
        for command in ("claude", "2.1.317", "codex", "dsh-tui", "node", "kimi"):
            for state in ("busy", "idle"):
                with self.subTest(command=command, state=state):
                    activity, adapter = self.activity_for(
                        PaneActivity(pane_id="%7", current_command=command),
                        process_identity=lambda _pane: {"pid": 6322, "started_at": "process-1"},
                        process_matches=lambda _process, _pane: True,
                    )
                    activity.report("%7", "idle" if state == "busy" else "busy")
                    original = adapter.read("%7")
                    writes = len(adapter.writes)
                    report = activity.report(
                        "%7", state, {"hook_event_name": "UserPromptSubmit"},
                        owner="claude",
                    )
                    if command in {"claude", "2.1.317"}:
                        self.assertTrue(report.accepted)
                        self.assertEqual(report.state, state)
                        self.assertEqual(
                            adapter.read("%7").marker, command if state == "busy" else "",
                        )
                    else:
                        self.assertFalse(report.accepted)
                        self.assertEqual(adapter.read("%7"), original)
                        self.assertEqual(len(adapter.writes), writes)

    def test_claude_native_name_binds_reports_to_the_live_process(self):
        started_at = "Fri Oct 16 09:15:30 2026"
        for pane_command, process_command, matches in (
            ("2.1.301", "claude", True),
            ("claude", "2.1.301", True),
            ("2.1.301", "node", False),
            ("2.1.301", "2.1.300", False),
            ("codex", "claude", False),
            ("2.1", "claude", False),
        ):
            with self.subTest(pane=pane_command, process=process_command):
                pane = PaneActivity(
                    pane_id="%7",
                    current_command=pane_command,
                    pane_tty="/dev/ttys003",
                    socket_path="/private/tmp/tmux/default",
                    server_pid="30402",
                )

                def ps_result(arguments, **_kwargs):
                    columns = arguments[-1]
                    if columns == "ppid=,lstart=,comm=":
                        output = f"1 {started_at} /opt/bin/{process_command}\n"
                    elif columns == "lstart=,tty=":
                        output = f"{started_at} ttys003\n"
                    else:
                        output = ""
                    return subprocess.CompletedProcess(
                        arguments, 0, stdout=output, stderr="",
                    )

                with (
                    mock.patch("agent_activity.os.getppid", return_value=6322),
                    mock.patch("agent_activity.os.kill"),
                    mock.patch("agent_activity.subprocess.run", side_effect=ps_result),
                ):
                    activity, adapter = self.activity_for(pane)
                    activity.report(
                        pane.pane_id, "busy",
                        {"hook_event_name": "UserPromptSubmit"}, now_ms=1_000,
                    )
                    record = json.loads(adapter.read(pane.pane_id).record)
                    self.assertEqual(
                        record["process"],
                        {"pid": 6322, "started_at": started_at} if matches else {},
                    )
                    self.assertEqual(
                        activity.inspect(pane.pane_id).state,
                        "busy" if matches else "unknown",
                    )
                    if matches:
                        activity.report(
                            pane.pane_id, "idle",
                            {"hook_event_name": "Stop"}, now_ms=2_000,
                        )
                        self.assertEqual(activity.inspect(pane.pane_id).state, "idle")
                        self.assertEqual(adapter.read(pane.pane_id).marker, "")

    def test_claude_idle_registry_resolves_stale_busy_through_same_interface(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            config = Path(raw_tmp) / ".claude"
            sessions = config / "sessions"
            sessions.mkdir(parents=True)
            (sessions / "123.json").write_text(
                json.dumps(
                    {
                        "pid": 123,
                        "status": "idle",
                        "statusUpdatedAt": 2_000,
                        "tmux": "work:@8.%7",
                        "version": "2.1.229",
                    }
                ),
                encoding="utf-8",
            )
            pane = PaneActivity(
                pane_id="%7",
                target="work:@8.%7",
                current_command="2.1.229",
                pane_tty="/dev/ttys007",
                socket_path="/private/tmp/tmux/default",
                server_pid="30402",
                marker="2.1.229",
                reporter="2.1.229",
                marker_updated_at="1000",
                record=json.dumps(
                    {
                        "version": 1,
                        "revision": "revision-claude",
                        "generation": "generation-claude",
                        "owner": "2.1.229",
                        "reported": "busy",
                        "updated_at": 1_000,
                        "pane": {
                            "id": "%7",
                            "tty": "/dev/ttys007",
                            "socket": "/private/tmp/tmux/default",
                            "server_pid": "30402",
                        },
                        "process": {"pid": 123, "started_at": "process-1"},
                    }
                ),
            )

            activity, adapter = self.activity_for(
                pane,
                environment={"CLAUDE_CONFIG_DIR": str(config)},
                process_matches=lambda _process, _pane: True,
                process_exists=lambda _pid: True,
                process_tty=lambda _pid: "ttys007",
            )
            view = activity.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertEqual(view.reason, "claude_registry_idle")

            adapter.add(
                PaneActivity(
                    **{**pane.__dict__, "marker_updated_at": "2001"}
                )
            )
            newer = activity.inspect(pane.pane_id)
            self.assertEqual(newer.state, "busy")

    def test_grok_current_session_is_available_before_any_completed_turn(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            grok_home = Path(raw_tmp)
            session_id = "e841e6b4-e97e-4ef1-b0b8-a321c7e9f7ce"
            active = grok_home / "active_sessions.json"
            active.write_text(json.dumps([{
                "session_id": session_id, "pid": 123, "cwd": raw_tmp,
            }]), encoding="utf-8")
            pane = PaneActivity(
                pane_id="%7", current_command="grok-1.0.13-mac",
                pane_tty="/dev/ttys023",
            )
            activity, adapter = self.activity_for(
                pane, environment={"GROK_HOME": str(grok_home)},
                process_exists=lambda pid: pid == 123,
                process_tty=lambda _pid: "ttys023",
            )
            view = activity.inspect(pane.pane_id)
            self.assertIsNotNone(view.session)
            self.assertEqual(view.session.session_id, session_id)
            self.assertEqual(view.session.tool_key, "g")
            self.assertEqual(view.state, "unknown")
            self.assertEqual(adapter.writes, [])

    def test_grok_current_session_rejects_dead_foreign_and_ambiguous_records(self):
        sid = "e841e6b4-e97e-4ef1-b0b8-a321c7e9f7ce"
        for scenario in ("dead", "foreign_tty", "ambiguous", "invalid", "shell"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as raw_tmp:
                grok_home = Path(raw_tmp)
                records = [{"session_id": sid, "pid": 123, "cwd": raw_tmp}]
                if scenario == "ambiguous":
                    records.append({
                        "session_id": "11111111-2222-4333-8444-555555555555",
                        "pid": 124, "cwd": raw_tmp,
                    })
                if scenario == "invalid":
                    records[0]["session_id"] = "not-a-session-id"
                (grok_home / "active_sessions.json").write_text(
                    json.dumps(records), encoding="utf-8",
                )
                pane = PaneActivity(
                    pane_id="%7", current_command="zsh" if scenario == "shell" else "grok",
                    pane_tty="/dev/ttys023",
                )
                activity, _adapter = self.activity_for(
                    pane, environment={"GROK_HOME": str(grok_home)},
                    process_exists=lambda _pid: scenario != "dead",
                    process_tty=lambda _pid: "ttys099" if scenario == "foreign_tty" else "ttys023",
                )
                self.assertIsNone(activity.inspect(pane.pane_id).session)

    def test_grok_completion_resolves_stale_busy_through_same_interface(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            grok_home = Path(raw_tmp) / ".grok"
            workspace = Path(raw_tmp) / "workspace"
            session_id = "e841e6b4-e97e-4ef1-b0b8-a321c7e9f7ce"
            session_dir = (
                grok_home
                / "sessions"
                / urllib.parse.quote(str(workspace), safe="")
                / session_id
            )
            session_dir.mkdir(parents=True)
            (grok_home / "active_sessions.json").write_text(
                json.dumps(
                    [
                        {
                            "session_id": session_id,
                            "pid": 123,
                            "cwd": str(workspace),
                        }
                    ]
                ),
                encoding="utf-8",
            )
            (session_dir / "updates.jsonl").write_text(
                json.dumps(
                    {
                        "params": {
                            "update": {"sessionUpdate": "turn_completed"},
                            "_meta": {"agentTimestampMs": 2_000},
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            pane = PaneActivity(
                pane_id="%7",
                current_command="grok-1.0.3-maco",
                pane_tty="/dev/ttys023",
                marker="grok-1.0.3-maco",
                reporter="grok-1.0.3-maco",
                marker_updated_at="1000",
            )

            activity, adapter = self.activity_for(
                pane,
                environment={"GROK_HOME": str(grok_home)},
                process_exists=lambda _pid: True,
                process_tty=lambda _pid: "ttys023",
            )
            view = activity.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertEqual(view.reason, "grok_update_idle")

            adapter.add(
                PaneActivity(
                    **{**pane.__dict__, "marker_updated_at": "2000001"}
                )
            )
            newer = activity.inspect(pane.pane_id)
            self.assertEqual(newer.state, "busy")

    def test_grok_hook_report_reconciles_ctrl_c_and_preserves_next_turn(self):
        # tmux reports the versioned executable while ps reports the launch
        # symlink. Exercise the actual identity reader, not an injected identity.
        for command in ("grok", "grok-1.0.30-mac"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as raw_tmp:
                grok_home = Path(raw_tmp)
                session_id = "e841e6b4-e97e-4ef1-b0b8-a321c7e9f7ce"
                session_dir = (
                    grok_home / "sessions"
                    / urllib.parse.quote(raw_tmp, safe="") / session_id
                )
                session_dir.mkdir(parents=True)
                (grok_home / "active_sessions.json").write_text(
                    json.dumps([{
                        "session_id": session_id, "pid": 123, "cwd": raw_tmp,
                    }]), encoding="utf-8",
                )
                pane = PaneActivity(
                    pane_id="%7", current_command=command,
                    pane_tty="/dev/ttys018",
                )
                activity, adapter = self.activity_for(
                    pane, environment={"GROK_HOME": raw_tmp},
                    process_exists=lambda pid: pid == 123,
                    process_tty=lambda _pid: "ttys018",
                )
                started_at = "Mon Sep 14 11:02:30 2026"
                live_start, live_tty = started_at, "ttys018"

                def fake_ps(arguments, **_kwargs):
                    self.assertEqual(arguments[0], "ps")
                    output = {
                        "ppid=,lstart=,comm=": f"1 {started_at} grok\n",
                        "lstart=,tty=": f"{live_start} {live_tty}\n",
                        "lstart=,comm=": f"{started_at} grok\n",
                    }[arguments[-1]]
                    return subprocess.CompletedProcess(arguments, 0, output, "")

                with (
                    mock.patch("agent_activity.os.getppid", return_value=123),
                    mock.patch("agent_activity.os.kill"),
                    mock.patch("agent_activity.subprocess.run", side_effect=fake_ps),
                ):
                    activity.report(
                        pane.pane_id, "busy",
                        {"hook_event_name": "UserPromptSubmit"},
                        now_ms=1_789_354_965_249,
                    )
                    self.assertEqual(activity.inspect(pane.pane_id).state, "busy")
                    (session_dir / "updates.jsonl").write_text(
                        json.dumps({
                            "timestamp": 1_789_355_332,
                            "method": "_x.ai/session/update",
                            "params": {
                                "sessionId": session_id,
                                "update": {
                                    "sessionUpdate": "turn_completed",
                                    "stop_reason": "cancelled",
                                },
                                "_meta": {
                                    "agentTimestampMs": 1_789_355_332_237,
                                    "cancelTrigger": "ctrl_c",
                                    "cancellationCategory": "MidTurnAbort",
                                },
                            },
                        }) + "\n", encoding="utf-8",
                    )
                    # Completion evidence must not bypass process identity.
                    for live_start, live_tty in (
                        ("Mon Sep 14 11:10:00 2026", "ttys018"),
                        (started_at, "ttys099"),
                    ):
                        self.assertEqual(activity.inspect(pane.pane_id).state, "unknown")
                        for _ in range(2):
                            self.assertFalse(activity.reconcile().changed)
                        self.assertEqual(adapter.read(pane.pane_id).marker, command)
                    live_start, live_tty = started_at, "ttys018"
                    view = activity.inspect(pane.pane_id)
                    self.assertEqual(view.state, "idle")
                    self.assertEqual(view.reason, "grok_update_idle")
                    self.assertTrue(view.repairable)

                    first = activity.reconcile()
                    self.assertTrue(first.busy)
                    self.assertFalse(first.changed)
                    second = activity.reconcile()
                    self.assertFalse(second.busy)
                    self.assertTrue(second.changed)
                    repaired = adapter.read(pane.pane_id)
                    self.assertEqual(repaired.marker, "")
                    self.assertEqual(json.loads(repaired.record)["reported"], "idle")
                    self.assertEqual(activity.inspect(pane.pane_id).state, "idle")
                    self.assertFalse(activity.reconcile().busy)

                    # A new report between the two observations invalidates
                    # the pending repair even when it is the same session.
                    activity.report(pane.pane_id, "busy", now_ms=1_789_354_965_249)
                    self.assertFalse(activity.reconcile().changed)
                    activity.report(
                        pane.pane_id, "busy",
                        {"hook_event_name": "UserPromptSubmit"},
                        now_ms=1_789_355_333_000,
                    )
                    self.assertEqual(activity.inspect(pane.pane_id).state, "busy")
                    for _ in range(2):
                        result = activity.reconcile()
                        self.assertTrue(result.busy)
                        self.assertFalse(result.changed)
                    self.assertEqual(adapter.read(pane.pane_id).marker, command)

    def test_kimi_turn_end_resolves_busy_when_original_cwd_was_renamed(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            kimi_home = Path(raw_tmp) / ".kimi-code"
            session_id = "session_22d9202e-989b-459f-8ba3-2fafab56df19"
            make_kimi_session(
                kimi_home,
                session_id=session_id,
                wire_records=[
                    {
                        "type": "turn.prompt",
                        "agentId": "main",
                        "time": 1_788_328_946_527,
                    },
                    {
                        "type": "turn.ended",
                        "agentId": "main",
                        "time": 1_788_329_146_727,
                        "turnId": 0,
                        "reason": "completed",
                    },
                ],
                last_turn_reason="completed",
                updated_at=1_788_329_146_728,
            )
            pane = make_kimi_busy_pane(kimi_home, session_id)

            activity, _adapter = self.activity_for(
                pane,
                environment={"KIMI_CODE_HOME": str(kimi_home)},
                process_matches=lambda _process, _pane: True,
            )
            view = activity.inspect(pane.pane_id)

            self.assertEqual(view.state, "idle")
            self.assertEqual(view.reason, "kimi_turn_ended")
            self.assertEqual(view.evidence, "0")
            self.assertTrue(view.repairable)

    def test_newer_kimi_prompt_prevents_previous_end_from_clearing_busy(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            kimi_home = Path(raw_tmp) / ".kimi-code"
            session_id = "session_22d9202e-989b-459f-8ba3-2fafab56df19"
            make_kimi_session(
                kimi_home,
                session_id=session_id,
                wire_records=[
                    {
                        "type": "turn.prompt",
                        "agentId": "main",
                        "time": 1_788_328_900_000,
                    },
                    {
                        "type": "turn.ended",
                        "agentId": "main",
                        "turnId": 0,
                        "reason": "completed",
                        "time": 1_788_328_910_000,
                    },
                    {
                        "type": "turn.prompt",
                        "agentId": "main",
                        "time": 1_788_328_946_527,
                    },
                ],
                # Simulate reading while state.json still lags the wire append.
                last_turn_reason="completed",
                updated_at=1_788_328_910_001,
            )
            pane = make_kimi_busy_pane(kimi_home, session_id)

            activity, _adapter = self.activity_for(
                pane,
                process_matches=lambda _process, _pane: True,
            )
            view = activity.inspect(pane.pane_id)

            self.assertEqual(view.state, "busy")
            self.assertEqual(view.reason, "reported_activity")
            self.assertFalse(view.repairable)

    def test_kimi_end_older_than_busy_report_cannot_clear_new_turn(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            kimi_home = Path(raw_tmp) / ".kimi-code"
            session_id = "session_22d9202e-989b-459f-8ba3-2fafab56df19"
            make_kimi_session(
                kimi_home,
                session_id=session_id,
                wire_records=[
                    {
                        "type": "turn.prompt",
                        "agentId": "main",
                        "time": 1_788_328_900_000,
                    },
                    {
                        "type": "turn.ended",
                        "agentId": "main",
                        "turnId": 0,
                        "reason": "completed",
                        "time": 1_788_328_910_000,
                    },
                ],
                last_turn_reason="completed",
                updated_at=1_788_328_910_001,
            )
            pane = make_kimi_busy_pane(kimi_home, session_id)

            activity, _adapter = self.activity_for(
                pane,
                process_matches=lambda _process, _pane: True,
            )
            view = activity.inspect(pane.pane_id)

            self.assertEqual(view.state, "busy")
            self.assertFalse(view.repairable)

    def test_kimi_busy_report_records_session_and_kimi_code_process(self):
        pane = PaneActivity(
            pane_id="%7",
            current_command="kimi",
            pane_tty="/dev/ttys023",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        started_at = "Tue Sep  2 14:00:00 2026"
        process_line = f"1234 {started_at} /opt/kimi-code\n"
        with (
            mock.patch("agent_activity.os.getppid", return_value=6322),
            mock.patch(
                "agent_activity.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["ps"],
                    0,
                    stdout=process_line,
                    stderr="",
                ),
            ),
        ):
            activity, adapter = self.activity_for(
                pane,
                environment={"KIMI_CODE_HOME": "/tmp/kimi-home"},
            )
            report = activity.report(
                pane.pane_id,
                "busy",
                {
                    "hook_event_name": "TurnStarted",
                    "session_id": (
                        "session_22d9202e-989b-459f-8ba3-2fafab56df19"
                    ),
                },
                now_ms=1_788_328_946_526,
            )

        record = json.loads(adapter.read(pane.pane_id).record)
        self.assertEqual(
            record["session"],
            {
                "id": "session_22d9202e-989b-459f-8ba3-2fafab56df19",
                "kimi_home": "/tmp/kimi-home",
            },
        )
        self.assertEqual(
            record["process"],
            {"pid": 6322, "started_at": started_at},
        )

    def test_subagent_can_promote_idle_without_replacing_root_binding(self):
        process = {"pid": 6322, "started_at": "process-1"}
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/ttys031",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        activity, adapter = self.activity_for(
            pane,
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: process,
        )
        session = activity.report(
            pane.pane_id,
            "idle",
            {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "session_id": "thread-root",
                "transcript_path": "/tmp/codex/sessions/root.jsonl",
            },
            now_ms=2_000,
        )
        session_record = adapter.read(pane.pane_id).record

        progress = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "PreToolUse",
                "session_id": "thread-child",
                "turn_id": "turn-child",
                "transcript_path": "/tmp/codex/sessions/child.jsonl",
                "agent_id": "researcher",
            },
            now_ms=2_100,
        )

        before = json.loads(session_record)
        after = json.loads(adapter.read(pane.pane_id).record)
        self.assertEqual(progress.state, "busy")
        self.assertEqual(after["root"], before["root"])
        self.assertEqual(after["generation"], before["generation"])

    def test_repeated_agy_status_line_and_pre_tool_use_skip_tmux_option_writes(self):
        process = {"pid": 7711, "started_at": "Mon Nov 23 09:53:36 2026"}
        runtime_state = "busy"
        pane = PaneActivity(
            pane_id="%6",
            current_command="agy",
            pane_tty="/dev/ttys016",
            socket_path="/private/tmp/tmux/default",
            server_pid="37160",
        )
        process_alive = True
        activity, adapter = self.activity_for(
            pane,
            process_identity=lambda _pane: process,
            process_matches=lambda recorded, _pane: process_alive and recorded == process,
        )

        with mock.patch(
            "agy_sessions.current_session",
            side_effect=lambda **_kw: {"state": runtime_state},
        ):
            first_busy = activity.report(
                pane.pane_id,
                "busy",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="StatusLine",
                now_ms=10_000,
            )
            self.assertTrue(first_busy.accepted)
            self.assertTrue(first_busy.changed)
            self.assertEqual(adapter.wake_count, 1)
            busy_snapshot = adapter.read(pane.pane_id)
            self.assertEqual(busy_snapshot.marker, "agy")
            self.assertEqual(busy_snapshot.marker_updated_at, "10000")

            adapter.writes.clear()
            repeated_busy = activity.report(
                pane.pane_id,
                "busy",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="StatusLine",
                now_ms=10_500,
            )
            self.assertTrue(repeated_busy.accepted)
            self.assertFalse(repeated_busy.changed)
            self.assertEqual(adapter.writes, [])
            self.assertEqual(adapter.wake_count, 1)
            self.assertEqual(adapter.read(pane.pane_id), busy_snapshot)

            pre_tool = activity.report(
                pane.pane_id,
                "busy",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="PreToolUse",
                now_ms=10_700,
            )
            self.assertTrue(pre_tool.accepted)
            self.assertFalse(pre_tool.changed)
            self.assertEqual(adapter.writes, [])
            self.assertEqual(adapter.wake_count, 1)

            # PreInvocation must still refresh and wake on an already-busy pane.
            pre_inv = activity.report(
                pane.pane_id,
                "busy",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="PreInvocation",
                now_ms=10_900,
            )
            self.assertTrue(pre_inv.accepted)
            self.assertTrue(pre_inv.changed)
            self.assertTrue(adapter.writes)
            self.assertEqual(adapter.wake_count, 2)

            # Transition busy -> idle via StatusLine must still write and wake.
            runtime_state = "idle"
            adapter.writes.clear()
            to_idle = activity.report(
                pane.pane_id,
                "idle",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="StatusLine",
                now_ms=11_000,
            )
            self.assertTrue(to_idle.accepted)
            self.assertTrue(to_idle.changed)
            self.assertEqual(adapter.wake_count, 3)
            idle_snapshot = adapter.read(pane.pane_id)
            self.assertEqual(idle_snapshot.marker, "")
            self.assertEqual(idle_snapshot.marker_updated_at, "")

            # Repeated idle StatusLine polls must perform zero option writes.
            adapter.writes.clear()
            repeated_idle = activity.report(
                pane.pane_id,
                "idle",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="StatusLine",
                now_ms=11_500,
            )
            self.assertTrue(repeated_idle.accepted)
            self.assertFalse(repeated_idle.changed)
            self.assertEqual(adapter.writes, [])
            self.assertEqual(adapter.wake_count, 3)
            self.assertEqual(adapter.read(pane.pane_id), idle_snapshot)

            # If the agy process restarted in the same pane, StatusLine must refresh.
            process = {"pid": 8822, "started_at": "Mon Nov 23 10:00:00 2026"}
            adapter.writes.clear()
            restarted = activity.report(
                pane.pane_id,
                "idle",
                {"session_id": "sid-1"},
                owner="agy",
                hook_event_name="StatusLine",
                now_ms=12_000,
            )
            self.assertTrue(restarted.accepted)
            self.assertTrue(restarted.changed)
            self.assertTrue(adapter.writes)
            self.assertEqual(
                json.loads(adapter.read(pane.pane_id).record)["process"],
                process,
            )

    def test_codex_same_turn_and_subagent_pre_tool_use_skip_option_writes(self):
        process = {"pid": 6322, "started_at": "process-1"}
        pane = PaneActivity(
            pane_id="%12",
            current_command="codex",
            pane_tty="/dev/ttys031",
            socket_path="/private/tmp/tmux/default",
            server_pid="30402",
        )
        activity, adapter = self.activity_for(
            pane,
            environment={"CODEX_HOME": "/tmp/codex"},
            process_identity=lambda _pane: process,
        )
        activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "thread-root",
                "turn_id": "turn-root",
                "transcript_path": "/tmp/codex/sessions/root.jsonl",
            },
            now_ms=2_000,
        )
        snapshot = adapter.read(pane.pane_id)
        wake_count = adapter.wake_count
        adapter.writes.clear()

        same_turn = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "PreToolUse",
                "session_id": "thread-root",
                "turn_id": "turn-root",
                "transcript_path": "/tmp/codex/sessions/root.jsonl",
            },
            now_ms=2_100,
        )
        subagent = activity.report(
            pane.pane_id,
            "busy",
            {
                "hook_event_name": "PreToolUse",
                "session_id": "thread-child",
                "turn_id": "turn-child",
                "transcript_path": "/tmp/codex/sessions/child.jsonl",
                "agent_id": "researcher",
            },
            now_ms=2_200,
        )

        self.assertTrue(same_turn.accepted)
        self.assertFalse(same_turn.changed)
        self.assertTrue(subagent.accepted)
        self.assertFalse(subagent.changed)
        self.assertEqual(adapter.writes, [])
        self.assertEqual(adapter.wake_count, wake_count)
        self.assertEqual(adapter.read(pane.pane_id), snapshot)

    def test_codex_thread_identity_handles_suffixed_archived_and_zst_rollouts(self):
        import shutil
        from agent_activity import CodexThreadIdentity, codex_thread_identity
        import codex_sessions

        with tempfile.TemporaryDirectory() as raw_tmp:
            codex_home = Path(raw_tmp) / ".codex"
            root_sid = "11111111-1111-7111-8111-111111111111"
            root_rid = "22222222-2222-7222-8222-222222222222"
            child_sid = "33333333-3333-7333-8333-333333333333"
            child_rid = "44444444-4444-7444-8444-444444444444"
            zst_sid = "55555555-5555-7555-8555-555555555555"

            # Root session exists only as a suffixed rollout
            root_path = codex_home / "sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{root_sid}_{root_rid}.jsonl"
            root_path.parent.mkdir(parents=True, exist_ok=True)
            root_path.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": root_sid, "source": "cli"}}) + "\n",
                encoding="utf-8",
            )
            # Subagent session exists only as an archived suffixed rollout
            child_path = codex_home / "archived_sessions" / f"rollout-2026-11-23T10-05-00-{child_sid}_{child_rid}.jsonl"
            child_path.parent.mkdir(parents=True, exist_ok=True)
            child_path.write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": child_sid,
                            "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_sid}}},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(codex_thread_identity(codex_home, root_sid), CodexThreadIdentity(root_sid, "main"))
            self.assertEqual(codex_thread_identity(codex_home, child_sid), CodexThreadIdentity(root_sid, "subagent"))

            if shutil.which("zstd"):
                zst_path = codex_home / "archived_sessions" / f"rollout-2026-11-23T10-06-00-{zst_sid}.jsonl.zst"
                raw = (
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {
                                "id": zst_sid,
                                "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_sid}}},
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
                subprocess.run(
                    [codex_sessions.zstd_binary(), "-q", "-o", str(zst_path)],
                    input=raw,
                    check=True,
                )
                self.assertEqual(codex_thread_identity(codex_home, zst_sid), CodexThreadIdentity(root_sid, "subagent"))

            # SQLite-only rollout in future_threads/ is also resolved by codex_thread_identity
            from contextlib import closing
            sqlite_sid = "66666666-6666-7666-8666-666666666666"
            future_p = codex_home / "future_threads" / f"rollout-2026-11-23T10-07-00-{sqlite_sid}.jsonl"
            future_p.parent.mkdir(parents=True, exist_ok=True)
            future_p.write_text(json.dumps({"type": "session_meta", "payload": {"id": sqlite_sid, "source": "cli"}}) + "\n", encoding="utf-8")
            with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sqlite_sid, str(future_p), 1_795_400_000))
            self.assertEqual(codex_thread_identity(codex_home, sqlite_sid), CodexThreadIdentity(sqlite_sid, "main"))

    def test_r3_p1_legacy_codex_activity_respects_committed_sqlite_head_and_zstd(self) -> None:
        from contextlib import closing
        import shutil
        import sqlite3
        import codex_sessions

        sid = "88888888-8888-7888-8888-888888888888"
        rid = "99999999-9999-7999-8999-999999999999"
        with tempfile.TemporaryDirectory() as raw_tmp:
            home = Path(raw_tmp)
            codex_home = home / ".codex"
            sdir = codex_home / "sessions/2026/11/23"
            sdir.mkdir(parents=True, exist_ok=True)
            committed = sdir / f"rollout-2026-11-23T00-00-01-{sid}.jsonl"
            committed.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-busy-1"}}) + "\n",
                encoding="utf-8",
            )
            with closing(sqlite3.connect(codex_home / "state_8.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(committed), 1_795_400_000))

            # Uncommitted header-only rollback segment must NOT flip committed busy pane to idle.
            uncommitted = sdir / f"rollout-2026-11-23T00-00-02-{sid}_{rid}.jsonl"
            uncommitted.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n",
                encoding="utf-8",
            )
            resolver, pane = self.legacy_resolver_and_pane(home, sid)
            view = resolver.inspect(pane.pane_id)
            self.assertEqual(view.state, "busy")
            self.assertEqual(view.evidence, "turn-busy-1")

            # Compressing & archiving the committed rollout must still resolve as busy, not unknown.
            if shutil.which("zstd"):
                arch = codex_home / "archived_sessions"
                arch.mkdir(parents=True, exist_ok=True)
                zst = arch / f"{committed.name}.zst"
                subprocess.run(
                    [codex_sessions.zstd_binary(), "-q", "-o", str(zst)],
                    input=committed.read_bytes(),
                    check=True,
                )
                committed.unlink()
                uncommitted.unlink()
                view_zst = resolver.inspect(pane.pane_id)
                self.assertEqual(view_zst.state, "busy")
                self.assertEqual(view_zst.evidence, "turn-busy-1")

    def test_r4_p1_modern_and_legacy_codex_activity_guard_committed_head_multi_db_and_pane_root(self) -> None:
        from contextlib import closing
        import shutil
        import sqlite3
        import codex_sessions

        sid = "89898989-1111-7898-8898-898989898989"
        foreign_sid = "90909090-2222-7909-8909-909090909090"
        rid_old = "aaaaaaaa-3333-7aaa-8aaa-aaaaaaaaaaaa"
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp).resolve()
            home = root / "home"
            codex_home = home / ".codex"
            sdir = codex_home / "sessions/2026/11/23"
            sdir.mkdir(parents=True, exist_ok=True)

            # Active committed rollout running a new turn
            committed = sdir / f"rollout-2026-11-23T00-00-01-{sid}.jsonl"
            committed.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "active-new-turn"}}) + "\n",
                encoding="utf-8",
            )
            with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(committed), 1_795_400_000))

            # 1. Structured hook pointed to an older rollout whose turn finished & was archived to .zst,
            #    while SQLite committed head is running `active-new-turn`. Must stay BUSY (never IDLE).
            past = sdir / f"rollout-2026-11-22T22-00-00-{sid}_{rid_old}.jsonl"
            past.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "previous-turn"}}) + "\n"
                + json.dumps({"ordinal": 2, "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "previous-turn", "completed_at": 1_795_400_100_000}}) + "\n",
                encoding="utf-8",
            )
            if shutil.which("zstd"):
                zpast = Path(f"{past}.zst")
                subprocess.run([codex_sessions.zstd_binary(), "-q", "-o", str(zpast)], input=past.read_bytes(), check=True)
                past.unlink()
            pane_mod = PaneActivity(
                pane_id="%9",
                current_command="codex",
                pane_tty="/dev/ttys099",
                socket_path="/private/tmp/tmux-test",
                server_pid="999",
                pane_pid="9999",
            )
            mod_activity, _ = self.activity_for(
                pane_mod,
                environment={"HOME": str(home), "CODEX_HOME": str(codex_home)},
            )
            state, reason, ev_turn = mod_activity._resolve_codex(
                {
                    "session_id": sid,
                    "turn_id": "previous-turn",
                    "transcript_path": str(past),
                    "codex_home": str(codex_home),
                },
                1_795_400_000_000,
            )
            self.assertEqual(state, "busy")
            self.assertEqual(reason, "codex_rollout_turn_in_progress")
            self.assertEqual(ev_turn, "active-new-turn")

            # 2. Legacy multi-DB: higher state_10.sqlite points to foreign SID, missing file, or corrupt DB;
            #    must still recover valid busy head from state_5.sqlite instead of flipping idle.
            resolver, pane = self.legacy_resolver_and_pane(home, sid)
            foreign_file = codex_home / "future/opaque.jsonl"
            foreign_file.parent.mkdir(parents=True, exist_ok=True)
            foreign_file.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": foreign_sid}}) + "\n",
                encoding="utf-8",
            )
            db10 = codex_home / "state_10.sqlite"
            for bad_target in (foreign_file, foreign_file.parent / "absent.jsonl"):
                db10.unlink(missing_ok=True)
                with closing(sqlite3.connect(db10)) as conn, conn:
                    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                    conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(bad_target), 1_795_400_500))
                view = resolver.inspect(pane.pane_id)
                self.assertEqual(view.state, "busy", bad_target)
                self.assertEqual(view.evidence, "active-new-turn")
            db10.write_bytes(b"not a sqlite database")
            self.assertEqual(resolver.inspect(pane.pane_id).state, "busy")
            db10.unlink()

            # 3. Caller's CODEX_HOME has an idle copy of `sid`, while pane binding points to busy `codex_home`.
            caller_home = root / "reader profile"
            caller_idle = caller_home / "sessions/2026/11/23" / f"rollout-2026-11-23T00-00-01-{sid}.jsonl"
            caller_idle.parent.mkdir(parents=True, exist_ok=True)
            caller_idle.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n",
                encoding="utf-8",
            )
            with closing(sqlite3.connect(caller_home / "state_5.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(caller_idle), 1_795_400_000))
            reg_path = Path(resolver.environment["AIPANE_REGISTRY"])
            reg_rec = json.loads(reg_path.read_text(encoding="utf-8").strip())
            reg_rec["codex_home"] = str(codex_home)
            reg_path.write_text(json.dumps(reg_rec) + "\n", encoding="utf-8")
            resolver.environment["CODEX_HOME"] = str(caller_home)
            self.assertEqual(resolver.inspect(pane.pane_id).state, "busy")

    def test_r5_p1_higher_db_missing_header_and_no_db_active_idle_guard(self) -> None:
        from contextlib import closing
        import sqlite3

        sid = "89898989-4444-7898-8898-898989898989"
        foreign_sid = "90909090-5555-7909-8909-909090909090"
        rid_extra = "bbbbbbbb-6666-7bbb-8bbb-bbbbbbbbbbbb"
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp).resolve()
            home = root / "home"
            codex_home = home / ".codex"
            sdir = codex_home / "sessions/2026/11/23"
            sdir.mkdir(parents=True, exist_ok=True)

            # 1. Higher state_10.sqlite points to same-SID filename whose line 1 is token_count
            #    (missing_meta, line 2 foreign SID); lower state_5.sqlite points to busy head -> BUSY.
            busy_p = sdir / f"rollout-2026-11-23T00-00-01-{sid}.jsonl"
            busy_p.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-live"}}) + "\n",
                encoding="utf-8",
            )
            bad_p = sdir / f"rollout-2026-11-23T01-00-00-{sid}_{rid_extra}.jsonl"
            bad_p.write_text(
                json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}) + "\n"
                + json.dumps({"type": "session_meta", "payload": {"id": foreign_sid}}) + "\n",
                encoding="utf-8",
            )
            with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(busy_p), 1_795_400_000))
            with closing(sqlite3.connect(codex_home / "state_10.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(bad_p), 1_795_400_500))
            resolver, pane = self.legacy_resolver_and_pane(home, sid)
            view = resolver.inspect(pane.pane_id)
            self.assertEqual(view.state, "busy")
            self.assertEqual(view.evidence, "turn-live")

            # 2. Structured hook completed on active transcript with NO SQLite DB; unrelated newer
            #    sibling carrying open task_started must NOT override verified idle state.
            (codex_home / "state_5.sqlite").unlink()
            (codex_home / "state_10.sqlite").unlink()
            done_p = busy_p
            done_p.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-done"}}) + "\n"
                + json.dumps({"ordinal": 2, "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-done", "completed_at": 1_795_400_200_000}}) + "\n",
                encoding="utf-8",
            )
            bad_p.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "stale-uncommitted"}}) + "\n",
                encoding="utf-8",
            )
            mod_activity, _ = self.activity_for(
                PaneActivity(pane_id="%9", current_command="codex", pane_tty="/dev/ttys099", socket_path="/private/tmp/tmux-test", server_pid="999", pane_pid="9999"),
                environment={"HOME": str(home), "CODEX_HOME": str(codex_home)},
            )
            st, reason, _ = mod_activity._resolve_codex(
                {"session_id": sid, "turn_id": "turn-done", "transcript_path": str(done_p), "codex_home": str(codex_home)},
                1_795_400_000_000,
            )
            self.assertEqual(st, "idle")
            self.assertEqual(reason, "codex_rollout_turn_completed")

    def test_r6_p1_locked_sqlite_foreign_zst_plain_twin_and_relative_hook_root(self) -> None:
        from contextlib import closing
        import shutil
        import sqlite3
        import subprocess
        from unittest import mock

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp).resolve()
            home = root / "home"
            codex_home = home / ".codex"
            day = codex_home / "sessions/2026/11/23"
            day.mkdir(parents=True, exist_ok=True)
            sid = "71717171-7171-4717-8717-717171717171"
            foreign_sid = "82828282-8282-4828-8828-828282828282"
            rid2 = "93939393-9393-4939-8939-939393939393"

            done_p = day / f"rollout-2026-11-23T00-00-01-{sid}.jsonl"
            done_p.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-done"}}) + "\n"
                + json.dumps({"ordinal": 2, "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-done", "completed_at": 1_795_400_200_000}}) + "\n",
                encoding="utf-8",
            )
            busy_q = day / f"rollout-2026-11-23T00-00-02-{sid}_{rid2}.jsonl"
            busy_q.write_text(
                json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid, "cwd": str(home), "source": "cli"}}) + "\n"
                + json.dumps({"ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-busy"}}) + "\n",
                encoding="utf-8",
            )
            db8 = codex_home / "state_8.sqlite"
            with closing(sqlite3.connect(db8)) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(busy_q), 1_795_400_100))

            mod_activity, _ = self.activity_for(
                PaneActivity(pane_id="%9", current_command="codex", pane_tty="/dev/ttys099", socket_path="/private/tmp/tmux-test", server_pid="999", pane_pid="9999"),
                environment={"HOME": str(home), "CODEX_HOME": str(codex_home)},
            )

            # 1. Exclusive SQLite lock must fail closed (`unknown`), never silently allow `idle`.
            locker = sqlite3.connect(db8)
            try:
                locker.execute("BEGIN EXCLUSIVE")
                st_lock, reason_lock, _ = mod_activity._resolve_codex(
                    {"session_id": sid, "turn_id": "t-done", "transcript_path": str(done_p), "codex_home": str(codex_home)},
                    1_795_400_000_000,
                )
                self.assertEqual(st_lock, "unknown")
                self.assertEqual(reason_lock, "codex_sqlite_conflict")
            finally:
                locker.rollback()
                locker.close()

            # 2. Higher DB pointing to foreign-SID .jsonl.zst with completed same-SID plain twin
            #    must NOT bypass compressed target verification; falls back to lower busy DB.
            if shutil.which("zstd"):
                foreign_zst = done_p.with_name(done_p.name + ".zst")
                foreign_bytes = done_p.read_bytes().replace(sid.encode(), foreign_sid.encode())
                foreign_zst.write_bytes(subprocess.check_output(["zstd", "-cq"], input=foreign_bytes))
                db10 = codex_home / "state_10.sqlite"
                with closing(sqlite3.connect(db10)) as conn, conn:
                    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                    conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(foreign_zst), 1_795_400_200))
                st_twin, reason_twin, _ = mod_activity._resolve_codex(
                    {"session_id": sid, "turn_id": "t-done", "transcript_path": str(done_p), "codex_home": str(codex_home)},
                    1_795_400_000_000,
                )
                self.assertEqual(st_twin, "busy")
                self.assertEqual(reason_twin, "codex_rollout_turn_in_progress")

            # 3. Relative CODEX_HOME reported by a hook running in another cwd resolves via target process cwd / transcript.
            ws = root / "workspace"
            target_profile = ws / "profile"
            target_log = target_profile / "sessions/2026/11/23" / f"rollout-2026-11-23T00-00-00-{sid}.jsonl"
            target_log.parent.mkdir(parents=True, exist_ok=True)
            target_log.write_text(done_p.read_text(encoding="utf-8"), encoding="utf-8")
            pane_rel = PaneActivity(
                pane_id="%12",
                current_command="codex",
                pane_tty="/dev/ttys012",
                socket_path="/private/tmp/tmux-test",
                server_pid="999",
                pane_pid="42424",
            )
            act_rel, adapter_rel = self.activity_for(
                pane_rel,
                environment={"HOME": str(home), "CODEX_HOME": "profile"},
            )
            prev_cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch("codex_sessions.process_cwd", return_value=str(ws)):
                    rep = act_rel.report(
                        pane_rel.pane_id,
                        "busy",
                        owner="codex",
                        payload={"session_id": sid, "turn_id": "t-1", "transcript_path": str(target_log)},
                    )
            finally:
                os.chdir(prev_cwd)
            self.assertTrue(rep.accepted)
            saved_rec = json.loads(adapter_rel.read(pane_rel.pane_id).record)
            self.assertEqual(saved_rec["root"]["codex_home"], str(target_profile.resolve()))

    def test_process_snapshot_parses_numeric_tdev_and_single_digit_day_lstart(self):
        import stat as stat_mod
        from agent_activity import parse_process_snapshot

        output = "\n".join(
            (
                "  100     1 Fri Aug  4 19:00:41 2026    16/75 S+   /usr/local/bin/agy --mode auto",
                "  200     1 Tue Nov 24 01:03:36 2026    16/76 S    codex --yolo",
                "  300     1 Tue Nov 24 01:03:36 2026       ?? Ss   /sbin/launchd",
                "  400   200 Tue Nov 24 01:04:00 2026    16/76 Z    (defunct)",
            )
        )
        fake_stats = {
            "/dev/ttys075": mock.Mock(
                st_mode=stat_mod.S_IFCHR | 0o620,
                st_rdev=os.makedev(16, 75),
            ),
            "/dev/ttys076": mock.Mock(
                st_mode=stat_mod.S_IFCHR | 0o620,
                st_rdev=os.makedev(16, 76),
            ),
            "/dev/notatty": mock.Mock(
                st_mode=stat_mod.S_IFREG | 0o644,
                st_rdev=os.makedev(16, 75),
            ),
        }

        def fake_stat(path):
            if path not in fake_stats:
                raise FileNotFoundError(path)
            return fake_stats[path]

        snap = parse_process_snapshot(output, stat_fn=fake_stat)
        pane_75 = PaneActivity(pane_id="%1", current_command="agy", pane_tty="/dev/ttys075")
        pane_76 = PaneActivity(pane_id="%2", current_command="codex", pane_tty="/dev/ttys076")
        pane_bad = PaneActivity(pane_id="%3", current_command="agy", pane_tty="/dev/notatty")

        # Double-space single-digit day preserved verbatim for exact 24-char match.
        self.assertTrue(
            snap.matches_process(
                {"pid": 100, "started_at": "Fri Aug  4 19:00:41 2026"},
                pane_75,
            )
        )
        self.assertFalse(
            snap.matches_process(
                {"pid": 100, "started_at": "Fri Aug 4 19:00:41 2026"},
                pane_75,
            )
        )
        self.assertFalse(
            snap.matches_process(
                {"pid": 100, "started_at": "Fri Aug  4 19:00:41 2026"},
                pane_76,
            )
        )
        self.assertFalse(
            snap.matches_process(
                {"pid": 100, "started_at": "Fri Aug  4 19:00:41 2026"},
                pane_bad,
            )
        )

        agy_info = snap.agy_process_info(100, "/dev/ttys075")
        self.assertIsNotNone(agy_info)
        self.assertEqual(agy_info["executable"], "agy")
        self.assertEqual(agy_info["tty"], "ttys075")
        self.assertTrue(agy_info["foreground"])

        # Mismatched tty must not match pane_tty.
        agy_wrong_tty = snap.agy_process_info(100, "/dev/ttys076")
        self.assertIsNotNone(agy_wrong_tty)
        self.assertNotEqual(agy_wrong_tty["tty"], "ttys076")

        # No-tty process maps to empty tty_for_pid; zombies excluded from presence_table.
        self.assertEqual(snap.tty_for_pid(300, "/dev/ttys075"), "")
        self.assertEqual(snap.tty_for_pid(200, "/dev/ttys076"), "ttys076")
        presence = snap.presence_table()
        self.assertIn(100, presence)
        self.assertIn(200, presence)
        self.assertNotIn(400, presence)

    def test_reconcile_shares_single_snapshot_and_revalidates_live_before_repair(self):
        import stat as stat_mod
        from datetime import datetime
        from agent_activity import parse_process_snapshot

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            codex_home = root / ".codex"
            agy_state = root / "aipane-state"
            sid = "019d0000-0000-7000-8000-000000000001"
            rollout = make_codex_history(
                codex_home,
                session_id=sid,
                lifecycles=[("turn-1", "completed", 1_795_400_000, 1_795_400_005)],
            )

            started_at = "Tue Nov 24 01:03:36 2026"
            started_ts = datetime.strptime(started_at, "%a %b %d %H:%M:%S %Y").timestamp()
            codex_record = json.dumps(
                {
                    "version": 1,
                    "revision": "rev-1",
                    "owner": "codex",
                    "reported": "busy",
                    "updated_at": 1_795_400_000_000,
                    "pane": {
                        "id": "%1",
                        "tty": "/dev/ttys075",
                        "socket": "/tmp/tmux-test",
                        "server_pid": "999",
                    },
                    "process": {"pid": 100, "started_at": started_at},
                    "root": {
                        "session_id": sid,
                        "turn_id": "turn-1",
                        "transcript_path": str(rollout),
                        "codex_home": str(codex_home),
                    },
                }
            )
            pane_codex = PaneActivity(
                pane_id="%1",
                current_command="codex",
                pane_tty="/dev/ttys075",
                socket_path="/tmp/tmux-test",
                server_pid="999",
                pane_pid="100",
                marker="codex",
                reporter="codex",
                marker_updated_at="1795400000000",
                record=codex_record,
            )
            pane_agy = PaneActivity(
                pane_id="%2",
                current_command="agy",
                pane_tty="/dev/ttys076",
                socket_path="/tmp/tmux-test",
                server_pid="999",
                pane_pid="200",
                reporter="agy",
                record="{}",
            )
            env = {
                "CODEX_HOME": str(codex_home),
                "AIPANE_STATE_DIR": str(agy_state),
                "HOME": str(root),
            }
            import agy_sessions
            rt_path = agy_sessions.runtime_path("%2", "/tmp/tmux-test", "999", env)
            rt_path.parent.mkdir(parents=True, exist_ok=True)
            rt_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "pid": 200,
                        "started_at": started_ts,
                        "tty": "ttys076",
                        "pane": "%2",
                        "socket": "/tmp/tmux-test",
                        "server": "999",
                        "state": "idle",
                        "cwd": str(root),
                        "session_id": sid,
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(rt_path, 0o600)

            ps_output = "\n".join(
                (
                    f"  100     1 {started_at}    16/75 S+   codex --yolo",
                    f"  200     1 {started_at}    16/76 S+   agy --mode auto",
                )
            )
            fake_stats = {
                "/dev/ttys075": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 75),
                ),
                "/dev/ttys076": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 76),
                ),
            }
            snapshot = parse_process_snapshot(ps_output, stat_fn=fake_stats.__getitem__)
            adapter = InMemoryActivityAdapter([pane_codex, pane_agy], environment=env)
            activity = AgentActivity(adapter=adapter, environment=env)

            live_checks = []
            live_matches_result = [False]

            def fake_live_ps(arguments, **_kwargs):
                live_checks.append(arguments)
                lstart = started_at if live_matches_result[0] else "Tue Nov 24 02:00:00 2026"
                return subprocess.CompletedProcess(
                    arguments, 0, f"{lstart} ttys075\n", "",
                )

            with (
                mock.patch("agent_activity.capture_process_snapshot", return_value=snapshot) as cap_mock,
                mock.patch("agent_activity.os.kill"),
                mock.patch("agent_activity.subprocess.run", side_effect=fake_live_ps),
                mock.patch("agy_sessions.process_info", side_effect=AssertionError("must use shared snapshot for agy scan")),
            ):
                # Round 1: read-only scan uses shared snapshot once; zero live ps calls.
                first = activity.reconcile()
                self.assertEqual(cap_mock.call_count, 1)
                self.assertEqual(live_checks, [])
                self.assertTrue(first.busy)
                self.assertFalse(first.changed)

                # Round 2: triggers _repair(), which MUST run live identity check under lock.
                # Because live_matches_result is False (PID reused), repair aborts safely.
                second = activity.reconcile()
                self.assertEqual(cap_mock.call_count, 2)
                self.assertEqual(len(live_checks), 1)
                self.assertFalse(second.changed)
                self.assertEqual(adapter.read("%1").marker, "codex")

                # Round 3: live process now matches -> _repair() succeeds and clears marker.
                live_matches_result[0] = True
                third = activity.reconcile()
                self.assertEqual(len(live_checks), 2)
                self.assertTrue(third.changed)
                self.assertFalse(third.busy)
                self.assertEqual(adapter.read("%1").marker, "")

    @unittest.skipUnless(sys.platform == "darwin", "macOS libproc only")
    def test_darwin_libproc_snapshot_runs_without_ps_fork_and_scopes_presence(self):
        from agent_activity import capture_process_snapshot

        with mock.patch(
            "agent_activity.subprocess.run",
            side_effect=AssertionError("macOS capture_process_snapshot must not fork ps"),
        ):
            snap = capture_process_snapshot()

        self.assertIsNotNone(snap)
        me = snap.entries.get(os.getpid())
        self.assertIsNotNone(me)
        self.assertEqual(me.ppid, os.getppid())
        self.assertEqual(len(me.lstart), 24)
        self.assertTrue(me.command)

        resolved_pids = []
        orig_resolver = snap._command_resolver

        def spy_resolver(pid):
            resolved_pids.append(pid)
            return orig_resolver(pid)

        snap._command_resolver = spy_resolver
        scoped = snap.presence_table(root_pids=[os.getpid()])
        self.assertIn(os.getpid(), scoped)
        # Only this process (and any direct descendants) should be resolved via sysctl.
        self.assertLessEqual(len(resolved_pids), 10)
        self.assertLess(len(scoped), len(snap.entries))

    def test_reconcile_caches_unchanged_idle_codex_and_agy_panes_by_stat(self):
        import stat as stat_mod
        from datetime import datetime
        from agent_activity import parse_process_snapshot

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            codex_home = root / ".codex"
            agy_state = root / "aipane-state"
            sid = "019d0000-0000-7000-8000-000000000002"
            rollout = make_codex_history(
                codex_home,
                session_id=sid,
                lifecycles=[("turn-1", "completed", 1_795_400_000, 1_795_400_005)],
            )
            started_at = "Tue Nov 24 01:03:36 2026"
            started_ts = datetime.strptime(started_at, "%a %b %d %H:%M:%S %Y").timestamp()
            codex_record = json.dumps(
                {
                    "version": 1,
                    "revision": "rev-idle",
                    "owner": "codex",
                    "reported": "idle",
                    "updated_at": 1_795_400_000_000,
                    "pane": {
                        "id": "%1",
                        "tty": "/dev/ttys075",
                        "socket": "/tmp/tmux-test",
                        "server_pid": "999",
                    },
                    "process": {"pid": 100, "started_at": started_at},
                    "root": {
                        "session_id": sid,
                        "turn_id": "turn-1",
                        "transcript_path": str(rollout),
                        "codex_home": str(codex_home),
                    },
                }
            )
            pane_codex = PaneActivity(
                pane_id="%1",
                current_command="codex",
                pane_tty="/dev/ttys075",
                socket_path="/tmp/tmux-test",
                server_pid="999",
                pane_pid="100",
                marker="",
                reporter="codex",
                record=codex_record,
            )
            pane_agy = PaneActivity(
                pane_id="%2",
                current_command="agy",
                pane_tty="/dev/ttys076",
                socket_path="/tmp/tmux-test",
                server_pid="999",
                pane_pid="200",
                reporter="agy",
                record="{}",
            )
            env = {
                "CODEX_HOME": str(codex_home),
                "AIPANE_STATE_DIR": str(agy_state),
                "HOME": str(root),
            }
            import agy_sessions
            rt_path = agy_sessions.runtime_path("%2", "/tmp/tmux-test", "999", env)
            rt_path.parent.mkdir(parents=True, exist_ok=True)
            rt_payload = {
                "version": 1,
                "pid": 200,
                "started_at": started_ts,
                "tty": "ttys076",
                "pane": "%2",
                "socket": "/tmp/tmux-test",
                "server": "999",
                "state": "idle",
                "cwd": str(root),
                "session_id": sid,
            }
            rt_path.write_text(json.dumps(rt_payload), encoding="utf-8")
            os.chmod(rt_path, 0o600)

            ps_output = "\n".join(
                (
                    f"  100     1 {started_at}    16/75 S+   codex --yolo",
                    f"  200     1 {started_at}    16/76 S+   agy --mode auto",
                )
            )
            fake_stats = {
                "/dev/ttys075": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 75),
                ),
                "/dev/ttys076": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 76),
                ),
            }
            snapshot = parse_process_snapshot(ps_output, stat_fn=fake_stats.__getitem__)
            adapter = InMemoryActivityAdapter([pane_codex, pane_agy], environment=env)
            activity = AgentActivity(adapter=adapter, environment=env)

            with (
                mock.patch("agent_activity.capture_process_snapshot", return_value=snapshot),
                mock.patch.object(activity, "_resolve", wraps=activity._resolve) as resolve_spy,
            ):
                r1 = activity.reconcile()
                self.assertFalse(r1.busy)
                self.assertEqual(resolve_spy.call_count, 2)

                # Round 2: unchanged stat fingerprints -> both idle panes hit cache (0 _resolve calls).
                r2 = activity.reconcile()
                self.assertFalse(r2.busy)
                self.assertEqual(resolve_spy.call_count, 2)

                # Mutate agy runtime file to busy -> immediate cache miss and busy=True!
                rt_payload["state"] = "busy"
                rt_path.write_text(json.dumps(rt_payload), encoding="utf-8")
                r3 = activity.reconcile()
                self.assertTrue(r3.busy)
                self.assertEqual(resolve_spy.call_count, 3)

    def test_mcode_command_classification_and_compatibility(self) -> None:
        for cmd in (
            "mcode",
            "minimax-code",
            "minimax-code-beta",
            "/Users/alfheim/.local/bin/mcode --session mvs_123",
            "/usr/local/lib/node_modules/@minimax-ai/code/cli.js",
            "node /usr/local/lib/node_modules/@minimax-ai/code/cli.js",
            "node --no-warnings /opt/node_modules/@minimax-ai/code@0.8.4/cli.js",
            "env NODE_ENV=production node /opt/node_modules/@minimax-ai/code/cli.js",
        ):
            self.assertTrue(is_mcode_command(cmd), cmd)
        for cmd in (
            "",
            "node",
            "zsh",
            "claude",
            "codex",
            "kimi",
            "pi",
            "dsh",
            "node /usr/local/lib/node_modules/@minimax-ai/code-tools/cli.js",
            'node -e \'console.log("@minimax-ai/code")\'',
            'node --eval=\'console.log("@minimax-ai/code")\'',
            'node -p "\'@minimax-ai/code\'"',
            "node server.js --ref @minimax-ai/code",
            "grep @minimax-ai/code README.md",
        ):
            self.assertFalse(is_mcode_command(cmd), cmd)

        # Bare '"mcode"' text inside a non-mcode record (e.g. a path containing "mcode") must not trigger _can_wait.
        foreign_record = json.dumps({"version": 1, "owner": "node", "reported": "busy", "cwd": "/tmp/mcode"})
        self.assertFalse(
            AgentActivity._can_wait(
                PaneActivity(pane_id="%9", current_command="node", record=foreign_record)
            )
        )

        self.assertTrue(_agent_commands_compatible("mcode", "node"))
        self.assertTrue(_agent_commands_compatible("minimax-code", "node"))
        self.assertTrue(_agent_commands_compatible("node", "mcode"))
        self.assertTrue(_agent_commands_compatible("mcode", "minimax-code"))
        self.assertFalse(_agent_commands_compatible("mcode", "zsh"))
        self.assertFalse(_agent_commands_compatible("mcode", "codex"))
        self.assertFalse(_agent_commands_compatible("mcode", "claude"))
        self.assertFalse(_agent_commands_compatible("claude", "node"))

    def test_mcode_hook_lifecycle_waiting_subagent_and_validated_session(self) -> None:
        sid = "mvs_0123456789abcdef0123456789abcdef"
        pane = PaneActivity(
            pane_id="%528",
            current_command="node",
            target="work:@2.%528",
            pane_tty="/dev/ttys043",
            socket_path="/private/tmp/tmux-501/default",
            server_pid="999",
            pane_pid="80000",
        )
        process_alive = {"value": True}
        adapter = InMemoryActivityAdapter([pane])
        activity = AgentActivity(
            adapter=adapter,
            environment={"HOME": "/tmp/mcode-test-home"},
            process_identity=lambda _p: {"pid": 80377, "started_at": "Mon Dec  7 11:00:00 2026"},
            process_matches=lambda proc, _p: process_alive["value"] and proc.get("pid") == 80377,
        )

        # SessionStart -> idle + validated session binding.
        res = activity.report(
            "%528",
            "idle",
            {"hook_event_name": "SessionStart", "session_id": sid, "cwd": "/tmp/repo"},
            owner="mcode",
            now_ms=1000,
        )
        self.assertTrue(res.accepted)
        self.assertEqual(res.state, "idle")
        view = activity.inspect("%528")
        self.assertEqual(view.state, "idle")
        self.assertFalse(view.waiting)
        self.assertEqual(
            view.session,
            ActivitySession(session_id=sid, tool_key="m", cwd="/tmp/repo"),
        )

        # UserPromptSubmit -> busy, not waiting.
        res = activity.report(
            "%528",
            "busy",
            {"hook_event_name": "UserPromptSubmit", "session_id": sid, "turn_id": "t1", "cwd": "/tmp/repo"},
            owner="mcode",
            now_ms=2000,
        )
        self.assertTrue(res.accepted)
        self.assertEqual(res.state, "busy")
        self.assertEqual(adapter.read("%528").marker, "node")
        self.assertEqual(adapter.read("%528").waiting_marker, "")

        # Repeated non-waiting PreToolUse avoids redundant writes/wakes.
        activity.report(
            "%528",
            "busy",
            {"hook_event_name": "PreToolUse", "tool_name": "bash", "session_id": sid, "turn_id": "t1", "cwd": "/tmp/repo"},
            owner="mcode",
            now_ms=2100,
        )
        writes_before = len(adapter.writes)
        wakes_before = adapter.wake_count
        repeat = activity.report(
            "%528",
            "busy",
            {"hook_event_name": "PostToolUse", "tool_name": "bash", "session_id": sid, "turn_id": "t1", "cwd": "/tmp/repo"},
            owner="mcode",
            now_ms=2200,
        )
        self.assertTrue(repeat.accepted)
        self.assertEqual(len(adapter.writes), writes_before)
        self.assertEqual(adapter.wake_count, wakes_before)

        # PreToolUse(ask_user) -> busy + waiting immediately + wakes tmux.
        wakes_before = adapter.wake_count
        res = activity.report(
            "%528",
            "busy",
            {"hook_event_name": "PreToolUse", "tool_name": "ask_user", "session_id": sid, "turn_id": "t1"},
            owner="mcode",
            now_ms=3000,
        )
        self.assertTrue(res.accepted)
        self.assertEqual(adapter.read("%528").waiting_marker, "node")
        self.assertGreater(adapter.wake_count, wakes_before)
        view = activity.inspect("%528")
        self.assertEqual(view.state, "busy")
        self.assertTrue(view.waiting)
        self.assertEqual(view.reason, "mcode_hook_waiting")
        self.assertTrue(AgentActivity._can_wait(adapter.read("%528")))

        # Subagent events must never corrupt main state, waiting flag, or session.
        sub = activity.report(
            "%528",
            "idle",
            {"hook_event_name": "Stop", "session_id": "mvs_sub", "agent_id": "sub-1"},
            owner="mcode",
            now_ms=3100,
        )
        self.assertFalse(sub.accepted)
        view = activity.inspect("%528")
        self.assertEqual(view.state, "busy")
        self.assertTrue(view.waiting)
        self.assertEqual(view.session.session_id, sid)

        # PostToolUse clears waiting immediately while keeping busy.
        wakes_before = adapter.wake_count
        activity.report(
            "%528",
            "busy",
            {"hook_event_name": "PostToolUse", "tool_name": "ask_user", "session_id": sid, "turn_id": "t1"},
            owner="mcode",
            now_ms=3500,
        )
        self.assertEqual(adapter.read("%528").waiting_marker, "")
        self.assertGreater(adapter.wake_count, wakes_before)
        view = activity.inspect("%528")
        self.assertEqual(view.state, "busy")
        self.assertFalse(view.waiting)

        # PermissionRequest -> busy + waiting.
        activity.report(
            "%528",
            "busy",
            {"hook_event_name": "PermissionRequest", "tool_name": "bash", "session_id": sid, "turn_id": "t1"},
            owner="mcode",
            now_ms=3800,
        )
        self.assertEqual(adapter.read("%528").waiting_marker, "node")
        self.assertTrue(activity.inspect("%528").waiting)

        # Stop -> idle, clears marker and waiting.
        activity.report(
            "%528",
            "idle",
            {"hook_event_name": "Stop", "session_id": sid, "turn_id": "t1"},
            owner="mcode",
            now_ms=4000,
        )
        self.assertEqual(adapter.read("%528").marker, "")
        self.assertEqual(adapter.read("%528").waiting_marker, "")
        view = activity.inspect("%528")
        self.assertEqual(view.state, "idle")
        self.assertFalse(view.waiting)

        # If mcode exits and another plain node takes over, session & state do not validate.
        process_alive["value"] = False
        stale_view = activity.inspect("%528")
        self.assertEqual(stale_view.state, "unknown")
        self.assertIsNone(stale_view.session)

    def test_mcode_pane_title_fallback_and_reconcile_repair(self) -> None:
        # 1. Pre-hook fallback via native MCode pane_title statuses.
        cases = [
            ("Working | Refactor hooks | MCode", "busy", False, "mcode_title_working"),
            ("Needs approval | Refactor hooks | MCode", "busy", True, "mcode_title_needs_approval"),
            ("Needs input | Refactor hooks | MCode", "busy", True, "mcode_title_needs_input"),
            ("Needs login | Refactor hooks | MCode", "busy", True, "mcode_title_needs_login"),
            ("Ready | Refactor hooks | MCode", "idle", False, "mcode_title_ready"),
            ("Done | Refactor hooks | MCode", "idle", False, "mcode_title_done"),
            ("Failed | Refactor hooks | MCode", "idle", False, "mcode_title_failed"),
            ("Stopped | Refactor hooks | MCode", "idle", False, "mcode_title_stopped"),
            ("Error | Refactor hooks | MCode", "idle", False, "mcode_title_error"),
        ]
        for title, exp_state, exp_waiting, exp_reason in cases:
            with self.subTest(title=title):
                pane = PaneActivity(pane_id="%10", current_command="node", pane_title=title)
                activity = AgentActivity(adapter=InMemoryActivityAdapter([pane]))
                view = activity.inspect("%10")
                self.assertEqual(view.state, exp_state)
                self.assertEqual(view.waiting, exp_waiting)
                self.assertTrue(view.reported)
                self.assertEqual(view.reason, exp_reason)

        # Plain node and non-node shell titles must never be misclassified as mcode.
        plain_node = PaneActivity(pane_id="%11", current_command="node", pane_title="node server.js")
        self.assertEqual(
            AgentActivity(adapter=InMemoryActivityAdapter([plain_node])).inspect("%11").state,
            "unknown",
        )
        shell_pane = PaneActivity(pane_id="%12", current_command="zsh", pane_title="Done | Old | MCode")
        self.assertEqual(
            AgentActivity(adapter=InMemoryActivityAdapter([shell_pane])).inspect("%12").state,
            "unknown",
        )

        # 2. Stale busy mcode record repaired to idle across two reconcile probes when title says Stopped.
        sid = "mvs_abcdef0123456789abcdef0123456789"
        pane = PaneActivity(
            pane_id="%20",
            current_command="node",
            pane_tty="/dev/ttys020",
            socket_path="/tmp/sock",
            server_pid="42",
            pane_title="Working | Build feature | MCode",
        )
        adapter = InMemoryActivityAdapter([pane])
        activity = AgentActivity(
            adapter=adapter,
            process_identity=lambda _p: {"pid": 555, "started_at": "Mon Dec  7 11:00:00 2026"},
            process_matches=lambda proc, _p: proc.get("pid") == 555,
        )
        activity.report(
            "%20",
            "busy",
            {"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": "/tmp/app"},
            owner="mcode",
            now_ms=1000,
        )
        self.assertEqual(adapter.read("%20").marker, "node")

        # User hits Ctrl-C -> Stop hook missed, title becomes Stopped.
        adapter.panes["%20"] = PaneActivity(
            **{**adapter.read("%20").__dict__, "pane_title": "Stopped | Build feature | MCode"}
        )
        first = activity.reconcile()
        self.assertFalse(first.changed)
        second = activity.reconcile()
        self.assertTrue(second.changed)
        self.assertFalse(second.busy)
        self.assertEqual(adapter.read("%20").marker, "")
        self.assertEqual(adapter.read("%20").waiting_marker, "")

        # Now mcode resumes working & asks for input without hooks firing -> repaired to busy+waiting.
        adapter.panes["%20"] = PaneActivity(
            **{**adapter.read("%20").__dict__, "pane_title": "Needs input | Build feature | MCode"}
        )
        activity.reconcile()
        repaired_busy = activity.reconcile()
        self.assertTrue(repaired_busy.changed)
        self.assertTrue(repaired_busy.busy)
        self.assertEqual(adapter.read("%20").marker, "node")
        self.assertEqual(adapter.read("%20").waiting_marker, "node")

    @staticmethod
    def _write_claude_bg_fixture(
        config_dir: Path,
        *,
        interactive_sessions: list[dict[str, object]] = (),
        bg_workers: list[dict[str, object]] = (),
        attaches: list[tuple[str, dict[str, object]]] = (),
        jobs: dict[str, dict[str, object]] | None = None,
        roster: dict[str, object] | None = None,
    ) -> None:
        sessions_dir = config_dir / "sessions"
        journal_dir = config_dir / "daemon" / "attach-journal"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        journal_dir.mkdir(parents=True, exist_ok=True)
        for rec in interactive_sessions:
            (sessions_dir / f"{rec['pid']}.json").write_text(
                json.dumps(rec), encoding="utf-8"
            )
        for rec in bg_workers:
            (sessions_dir / f"{rec['pid']}.json").write_text(
                json.dumps(rec), encoding="utf-8"
            )
        for filename, rec in attaches:
            (journal_dir / filename).write_text(json.dumps(rec), encoding="utf-8")
        if jobs:
            for job_id, doc in jobs.items():
                job_dir = config_dir / "jobs" / job_id
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "state.json").write_text(json.dumps(doc), encoding="utf-8")
        if roster is not None:
            (config_dir / "daemon" / "roster.json").write_text(
                json.dumps(roster), encoding="utf-8"
            )

    def test_claude_bg_never_reported_pane_transitions_busy_waiting_idle_and_dead_worker(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            worker_pid = 26906
            job_id = "5058f58b"
            sid = "5058f58b-1111-2222-3333-444444444444"
            fg_start = "Thu Dec 10 05:06:32 2026"
            alive_pids = {fg_pid, worker_pid}

            def write_worker(status: str, updated_at: int) -> None:
                self._write_claude_bg_fixture(
                    config_dir,
                    bg_workers=[
                        {
                            "pid": worker_pid,
                            "procStart": fg_start,
                            "kind": "bg",
                            "jobId": job_id,
                            "sessionId": sid,
                            "version": "2.1.341",
                            "status": status,
                            "statusUpdatedAt": updated_at,
                            "startedAt": 1_700_000_000_000,
                            "name": "Fix auth bug",
                            "cwd": "/tmp/repo",
                        }
                    ],
                )

            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": "fg-session-0001",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                        "name": "Interactive",
                        "cwd": "/tmp/repo",
                    }
                ],
                attaches=[
                    (
                        "attach-1.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "gesture-1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
                jobs={
                    job_id: {
                        "state": "working",
                        "sessionId": sid,
                        "name": "Fix auth bug",
                        "cwd": "/tmp/repo",
                        "linkScanPath": str(config_dir / "projects" / "repo" / f"{sid}.jsonl"),
                    }
                },
            )
            write_worker("busy", 1_700_000_002_000)

            # Never-reported fresh pane (`claude attach B`) with hostname pane_title.
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
                pane_pid="20001",
                pane_title="Alfheim.local",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = (
                "────────────────────────── Fix auth bug ──\n"
                "❯ \n"
            )
            cli_fallback = mock.Mock(return_value=None)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
                claude_bg_cli_fallback=cli_fallback,
            )

            # 1-tick repair on busy worker.
            r1 = activity.reconcile()
            self.assertTrue(r1.changed)
            self.assertTrue(r1.busy)
            self.assertEqual(adapter.wake_count, 1)
            cli_fallback.assert_not_called()
            p1 = adapter.read("%197")
            self.assertEqual(p1.marker, "2.1.341")
            self.assertEqual(p1.waiting_marker, "")
            self.assertEqual(p1.reporter, "2.1.341")
            rec1 = json.loads(p1.record)
            self.assertEqual(rec1["reported"], "busy")
            self.assertEqual(rec1["process"]["pid"], fg_pid)
            self.assertEqual(rec1["claude_bg"]["job_id"], job_id)
            self.assertEqual(rec1["claude_bg"]["worker_pid"], worker_pid)
            self.assertEqual(rec1["claude_bg"]["session_id"], sid)

            # Steady busy -> no extra writes.
            r1_steady = activity.reconcile()
            self.assertFalse(r1_steady.changed)
            self.assertTrue(r1_steady.busy)

            # busy -> waiting in 1 tick.
            write_worker("waiting", 1_700_000_003_000)
            r2 = activity.reconcile()
            self.assertTrue(r2.changed)
            self.assertTrue(r2.busy)
            p2 = adapter.read("%197")
            self.assertEqual(p2.marker, "2.1.341")
            self.assertEqual(p2.waiting_marker, "2.1.341")
            insp = activity.inspect("%197")
            self.assertEqual(insp.state, "busy")
            self.assertTrue(insp.waiting)
            self.assertEqual(insp.reason, "claude_bg_waiting")
            cli_fallback.assert_not_called()

            # waiting -> busy clears waiting marker in 1 tick.
            write_worker("busy", 1_700_000_004_000)
            r3 = activity.reconcile()
            self.assertTrue(r3.changed)
            self.assertTrue(r3.busy)
            self.assertEqual(adapter.read("%197").marker, "2.1.341")
            self.assertEqual(adapter.read("%197").waiting_marker, "")

            # busy -> idle clears both markers in 1 tick and retains claude_bg binding.
            write_worker("idle", 1_700_000_005_000)
            r4 = activity.reconcile()
            self.assertTrue(r4.changed)
            self.assertFalse(r4.busy)
            p4 = adapter.read("%197")
            self.assertEqual(p4.marker, "")
            self.assertEqual(p4.waiting_marker, "")
            self.assertEqual(json.loads(p4.record)["claude_bg"]["job_id"], job_id)
            self.assertEqual(json.loads(p4.record)["reported"], "idle")

            # Worker goes busy again, then dies with state="blocked" -> clears without waiting=True.
            write_worker("busy", 1_700_000_006_000)
            self.assertTrue(activity.reconcile().busy)
            alive_pids.discard(worker_pid)
            (config_dir / "jobs" / job_id / "state.json").write_text(
                json.dumps({"state": "blocked", "sessionId": sid, "name": "Fix auth bug"}),
                encoding="utf-8",
            )
            r5 = activity.reconcile()
            self.assertTrue(r5.changed)
            self.assertFalse(r5.busy)
            self.assertGreaterEqual(cli_fallback.call_count, 1)
            self.assertEqual(adapter.read("%197").marker, "")
            self.assertEqual(adapter.read("%197").waiting_marker, "")
            insp_dead = activity.inspect("%197")
            self.assertEqual(insp_dead.state, "idle")
            self.assertFalse(insp_dead.waiting)
            self.assertEqual(insp_dead.reason, "claude_bg_worker_exited")

    def test_claude_bg_switch_A_to_fleet_to_B_ignores_stale_parked_job_id(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            fg_start = "Thu Dec 10 05:06:32 2026"
            alive_pids = {fg_pid, 26001, 26002}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": "fg-session-0001",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                        "parkedJobId": "aaaa1111",
                        "cwd": "/tmp/repo",
                    }
                ],
                bg_workers=[
                    {
                        "pid": 26001,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "aaaa1111",
                        "sessionId": "aaaa1111-0000-0000-0000-000000000001",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Task Alpha",
                        "cwd": "/tmp/repo",
                    },
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "waiting",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Task Beta",
                        "cwd": "/tmp/repo",
                    },
                ],
                attaches=[
                    (
                        "attach-a.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "gesture-A",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
            )
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = "──────── Task Alpha ────────\n❯ \n"
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            # Attached to A -> busy.
            r_a = activity.reconcile()
            self.assertTrue(r_a.changed)
            self.assertTrue(r_a.busy)
            self.assertEqual(json.loads(adapter.read("%197").record)["claude_bg"]["job_id"], "aaaa1111")
            self.assertEqual(adapter.read("%197").marker, "2.1.341")
            self.assertEqual(adapter.read("%197").waiting_marker, "")

            # Detach back to Fleet (parkedJobId stays "aaaa1111").
            (config_dir / "daemon" / "attach-journal" / "attach-a.json").unlink()
            adapter.panes["%197"] = PaneActivity(
                **{**adapter.read("%197").__dict__, "pane_title": "1 awaiting input · claude agents"}
            )
            adapter.captured_panes["%197"] = "Fleet list\n"
            r_fleet = activity.reconcile()
            self.assertTrue(r_fleet.changed)
            self.assertFalse(r_fleet.busy)
            p_fleet = adapter.read("%197")
            self.assertEqual(p_fleet.marker, "")
            self.assertEqual(p_fleet.waiting_marker, "")
            rec_fleet = json.loads(p_fleet.record)
            self.assertNotIn("claude_bg", rec_fleet)
            self.assertEqual(rec_fleet["process"]["pid"], fg_pid)
            self.assertEqual(rec_fleet["observed"]["reason"], "claude_bg_detached")

            # Attach to B (new gesture; parkedJobId STILL "aaaa1111"!).
            (config_dir / "daemon" / "attach-journal" / "attach-b.json").write_text(
                json.dumps(
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "gestureId": "gesture-B",
                        "startedAtEpochMs": 1_700_000_005_000,
                        "surface": "fleet",
                    }
                ),
                encoding="utf-8",
            )
            adapter.captured_panes["%197"] = "──────── Task Beta ────────\n❯ \n"
            r_b = activity.reconcile()
            self.assertTrue(r_b.changed)
            self.assertTrue(r_b.busy)
            p_b = adapter.read("%197")
            self.assertEqual(p_b.marker, "2.1.341")
            self.assertEqual(p_b.waiting_marker, "2.1.341")
            self.assertEqual(json.loads(p_b.record)["claude_bg"]["job_id"], "bbbb2222")

    def test_claude_bg_two_panes_same_job_detach_one_keeps_other(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_start = "Thu Dec 10 05:06:32 2026"
            alive_pids = {22001, 22002, 26002}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": 22001,
                        "procStart": fg_start,
                        "sessionId": "fg-1",
                        "tmux": "0:@1.%1",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    },
                    {
                        "pid": 22002,
                        "procStart": fg_start,
                        "sessionId": "fg-2",
                        "tmux": "0:@1.%2",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    },
                ],
                bg_workers=[
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Shared Task",
                        "cwd": "/tmp/repo",
                    }
                ],
                attaches=[
                    (
                        "attach-1.json",
                        {
                            "pid": 22001,
                            "procStart": fg_start,
                            "gestureId": "g-pane-1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    ),
                    (
                        "attach-2.json",
                        {
                            "pid": 22002,
                            "procStart": fg_start,
                            "gestureId": "g-pane-2",
                            "startedAtEpochMs": 1_700_000_002_000,
                            "surface": "fleet",
                        },
                    ),
                ],
            )
            p1 = PaneActivity("%1", "2.1.341", target="0:@1.%1", pane_tty="/dev/ttys101", socket_path="/tmp/sock", server_pid="9")
            p2 = PaneActivity("%2", "2.1.341", target="0:@1.%2", pane_tty="/dev/ttys102", socket_path="/tmp/sock", server_pid="9")
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([p1, p2], environment=env)
            adapter.captured_panes["%1"] = "──────── Shared Task ────────\n❯ \n"
            adapter.captured_panes["%2"] = "──────── Shared Task ────────\n❯ \n"
            ttys = {22001: "ttys101", 22002: "ttys102", 26002: "ttys132"}
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: ttys.get(pid, ""),
                process_matches=lambda proc, pane: (
                    (pane.pane_id == "%1" and proc.get("pid") == 22001)
                    or (pane.pane_id == "%2" and proc.get("pid") == 22002)
                ),
            )

            both = activity.reconcile()
            self.assertTrue(both.changed)
            self.assertTrue(both.busy)
            self.assertEqual(adapter.read("%1").marker, "2.1.341")
            self.assertEqual(adapter.read("%2").marker, "2.1.341")

            # Detach only pane %1.
            (config_dir / "daemon" / "attach-journal" / "attach-1.json").unlink()
            one_detached = activity.reconcile()
            self.assertTrue(one_detached.changed)
            self.assertTrue(one_detached.busy)
            self.assertEqual(adapter.read("%1").marker, "")
            self.assertNotIn("claude_bg", json.loads(adapter.read("%1").record))
            self.assertEqual(adapter.read("%2").marker, "2.1.341")
            self.assertEqual(json.loads(adapter.read("%2").record)["claude_bg"]["job_id"], "bbbb2222")

    def test_claude_bg_record_uses_foreground_pid_and_matches_default_process_checks(self) -> None:
        import stat as stat_mod
        from agent_activity import parse_process_snapshot

        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            worker_pid = 26906
            fg_lstart_local = "Thu Dec 10 13:06:32 2026"
            fg_lstart_utc = "Thu Dec 10 05:06:32 2026"
            worker_lstart = "Thu Dec 10 13:07:00 2026"
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_lstart_utc,
                        "sessionId": "fg-1",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    }
                ],
                bg_workers=[
                    {
                        "pid": worker_pid,
                        "procStart": fg_lstart_utc,
                        "kind": "bg",
                        "jobId": "5058f58b",
                        "sessionId": "5058f58b-1111-2222-3333-444444444444",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Fix auth bug",
                        "cwd": "/tmp/repo",
                    }
                ],
                attaches=[
                    (
                        "attach-1.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_lstart_utc,
                            "gestureId": "g-1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
            )
            ps_output = "\n".join(
                (
                    f"  {fg_pid}     1 {fg_lstart_local}    16/128 S+   2.1.341",
                    f"  {worker_pid}     1 {worker_lstart}    16/132 S    2.1.341",
                )
            )
            fake_stats = {
                "/dev/ttys128": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 128),
                ),
            }
            snapshot = parse_process_snapshot(ps_output, stat_fn=fake_stats.__getitem__)
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = "──────── Fix auth bug ────────\n❯ \n"
            activity = AgentActivity(adapter=adapter, environment=env)

            def fake_run(args, **_kwargs):
                if args[:3] == ["ps", "-p", str(fg_pid)]:
                    fmt = args[4]
                    if fmt == "lstart=":
                        return subprocess.CompletedProcess(args, 0, f"{fg_lstart_local}\n", "")
                    if fmt == "lstart=,tty=":
                        return subprocess.CompletedProcess(args, 0, f"{fg_lstart_local} ttys128\n", "")
                    if fmt == "tty=":
                        return subprocess.CompletedProcess(args, 0, "ttys128\n", "")
                if args[:3] == ["ps", "-p", str(worker_pid)]:
                    return subprocess.CompletedProcess(args, 0, f"{worker_lstart} ttys132\n", "")
                return subprocess.CompletedProcess(args, 1, "", "")

            def fake_kill(pid, _sig):
                if pid not in {fg_pid, worker_pid}:
                    raise ProcessLookupError(pid)

            with (
                mock.patch("agent_activity.os.kill", side_effect=fake_kill),
                mock.patch("claude_bg.os.kill", side_effect=fake_kill),
                mock.patch("agent_activity.subprocess.run", side_effect=fake_run),
            ):
                res = activity.reconcile(process_snapshot=snapshot)
                self.assertTrue(res.changed)
                self.assertTrue(res.busy)

                stored = adapter.read("%197")
                rec = json.loads(stored.record)
                self.assertEqual(rec["process"], {"pid": fg_pid, "started_at": fg_lstart_local})
                self.assertTrue(snapshot.matches_process(rec["process"], stored))

                # Subsequent inspect() and reconcile() pass _same_process without mismatch.
                insp = activity.inspect("%197")
                self.assertEqual(insp.state, "busy")
                self.assertEqual(insp.reason, "claude_bg_busy")
                self.assertFalse(insp.repairable)

                res2 = activity.reconcile(process_snapshot=snapshot)
                self.assertFalse(res2.changed)
                self.assertTrue(res2.busy)

    def test_claude_bg_idle_resolve_cache_invalidates_on_worker_attach_and_detach(self) -> None:
        import stat as stat_mod
        from agent_activity import parse_process_snapshot

        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            worker_pid = 26906
            fg_lstart = "Thu Dec 10 13:06:32 2026"
            job_id = "5058f58b"
            sid = "5058f58b-1111-2222-3333-444444444444"
            alive_pids = {fg_pid, worker_pid}

            def write_worker(status: str, updated_at: int) -> None:
                self._write_claude_bg_fixture(
                    config_dir,
                    bg_workers=[
                        {
                            "pid": worker_pid,
                            "procStart": fg_lstart,
                            "kind": "bg",
                            "jobId": job_id,
                            "sessionId": sid,
                            "version": "2.1.341",
                            "status": status,
                            "statusUpdatedAt": updated_at,
                            "startedAt": 1_700_000_000_000,
                            "name": "Cache Task",
                            "cwd": "/tmp/repo",
                        }
                    ],
                )

            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_lstart,
                        "sessionId": "fg-1",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    }
                ],
                attaches=[
                    (
                        "attach-1.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_lstart,
                            "gestureId": "g-1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
            )
            write_worker("idle", 1_700_000_002_000)

            ps_output = f"  {fg_pid}     1 {fg_lstart}    16/128 S+   2.1.341\n"
            fake_stats = {
                "/dev/ttys128": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 128),
                ),
            }
            snapshot = parse_process_snapshot(ps_output, stat_fn=fake_stats.__getitem__)
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/tmp/sock",
                server_pid="9",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = "──────── Cache Task ────────\n❯ \n"
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            # Reconcile 1 binds idle job B; Reconcile 2 populates _idle_resolve_cache.
            self.assertTrue(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertFalse(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertIn("%197", activity._idle_resolve_cache)

            # Reconcile 3 (within 15s, no change) hits idle cache without calling capture_pane.
            with mock.patch.object(adapter, "capture_pane", wraps=adapter.capture_pane) as cap_spy:
                r_hit = activity.reconcile(process_snapshot=snapshot)
                self.assertFalse(r_hit.changed)
                self.assertFalse(r_hit.busy)
                cap_spy.assert_not_called()

            # Worker turns busy -> immediately busts 15s idle cache!
            write_worker("busy", 1_700_000_003_000)
            r_busy = activity.reconcile(process_snapshot=snapshot)
            self.assertTrue(r_busy.changed)
            self.assertTrue(r_busy.busy)
            self.assertEqual(adapter.read("%197").marker, "2.1.341")

            # Back to idle and re-cached; then detach immediately busts 15s idle cache!
            write_worker("idle", 1_700_000_004_000)
            self.assertTrue(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertFalse(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertIn("%197", activity._idle_resolve_cache)

            (config_dir / "daemon" / "attach-journal" / "attach-1.json").unlink()
            r_detach = activity.reconcile(process_snapshot=snapshot)
            self.assertTrue(r_detach.changed)
            self.assertNotIn("claude_bg", json.loads(adapter.read("%197").record))

            # Interactive idle cached; re-attaching immediately busts 15s idle cache!
            self.assertFalse(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertIn("%197", activity._idle_resolve_cache)
            write_worker("waiting", 1_700_000_005_000)
            (config_dir / "daemon" / "attach-journal" / "attach-2.json").write_text(
                json.dumps(
                    {
                        "pid": fg_pid,
                        "procStart": fg_lstart,
                        "gestureId": "g-2",
                        "startedAtEpochMs": 1_700_000_005_000,
                        "surface": "fleet",
                    }
                ),
                encoding="utf-8",
            )
            r_reattach = activity.reconcile(process_snapshot=snapshot)
            self.assertTrue(r_reattach.changed)
            self.assertTrue(r_reattach.busy)
            self.assertEqual(adapter.read("%197").waiting_marker, "2.1.341")

    def test_claude_bg_stale_session_end_rejected_and_identity_preserved(self) -> None:
        fg_pid = 22636
        fg_start = "Thu Dec 10 13:06:32 2026"
        bound_record = json.dumps(
            {
                "version": 1,
                "revision": "rev-b",
                "generation": "gen-b",
                "owner": "2.1.341",
                "reported": "busy",
                "updated_at": 1_700_000_003_000,
                "pane": {
                    "id": "%197",
                    "tty": "/dev/ttys128",
                    "socket": "/private/tmp/tmux-501/default",
                    "server_pid": "1001",
                },
                "process": {"pid": fg_pid, "started_at": fg_start},
                "claude_bg": {
                    "job_id": "bbbb2222",
                    "gesture_id": "gesture-B",
                    "fg_pid": fg_pid,
                    "fg_proc_start": fg_start,
                    "session_id": "bbbb2222-0000-0000-0000-000000000002",
                    "worker_pid": 26002,
                    "match_source": "divider_title",
                    "transcript_path": "/tmp/b.jsonl",
                    "name": "Task Beta",
                    "cwd": "/tmp/repo",
                },
            },
            separators=(",", ":"),
        )
        pane = PaneActivity(
            pane_id="%197",
            current_command="2.1.341",
            target="0:@51.%197",
            pane_tty="/dev/ttys128",
            socket_path="/private/tmp/tmux-501/default",
            server_pid="1001",
            marker="2.1.341",
            reporter="2.1.341",
            marker_updated_at="1700000003000",
            record=bound_record,
        )
        fg_alive = {"value": True}
        adapter = InMemoryActivityAdapter([pane])
        activity = AgentActivity(
            adapter=adapter,
            process_exists=lambda pid: pid == fg_pid and fg_alive["value"],
            process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
        )

        # Stale SessionEnd from old job A is rejected and leaves job B intact.
        res = activity.report(
            "%197",
            "idle",
            {
                "hook_event_name": "SessionEnd",
                "session_id": "aaaa1111-0000-0000-0000-000000000001",
            },
            owner="claude",
            now_ms=1_700_000_004_000,
        )
        self.assertFalse(res.accepted)
        self.assertFalse(res.changed)
        self.assertEqual(res.state, "busy")
        self.assertEqual(adapter.read("%197").marker, "2.1.341")
        self.assertEqual(
            json.loads(adapter.read("%197").record)["claude_bg"]["job_id"],
            "bbbb2222",
        )

        # _sync_identity_from_report must not clear foreground pane identity while
        # fg_pid is alive OR when session_id does not match the bound bg session.
        with mock.patch("agent_identity.clear_pane_identity") as clear_mock:
            activity._sync_identity_from_report(
                pane,
                {"session_id": "bbbb2222-0000-0000-0000-000000000002"},
                owner="claude",
                event_name="SessionEnd",
            )
            clear_mock.assert_not_called()

            fg_alive["value"] = False
            activity._sync_identity_from_report(
                pane,
                {"session_id": "aaaa1111-0000-0000-0000-000000000001"},
                owner="claude",
                event_name="SessionEnd",
            )
            clear_mock.assert_not_called()

    def test_shared_lock_uses_socket_path_and_tmux_adapter_capture_and_identity_sync(self) -> None:
        from agent_activity import TmuxActivityAdapter

        pane = PaneActivity(
            pane_id="%7",
            current_command="claude",
            target="0:@1.%7",
            pane_tty="/dev/ttys007",
            socket_path="/private/tmp/tmux-501/default",
            server_pid="1001",
        )
        adapter = InMemoryActivityAdapter([pane], socket_name="different-alias")
        activity = AgentActivity(
            adapter=adapter,
            process_identity=lambda _p: {"pid": 123, "started_at": "Thu Dec 10 13:00:00 2026"},
            process_matches=lambda proc, _p: proc.get("pid") == 123,
        )

        lock_sockets: list[str | None] = []

        from contextlib import contextmanager

        @contextmanager
        def spy_lock(socket_name, pane_id, environment=None):
            lock_sockets.append(socket_name)
            yield

        with mock.patch("agent_activity.pane_activity_lock", side_effect=spy_lock):
            activity.report("%7", "busy", {"hook_event_name": "UserPromptSubmit"}, owner="claude")
            activity.clear("%7")
        self.assertEqual(
            lock_sockets,
            ["/private/tmp/tmux-501/default", "/private/tmp/tmux-501/default"],
        )

        # TmuxActivityAdapter.capture_pane runs capture-pane and swallows ActivityReadError.
        calls: list[tuple[object, ...]] = []

        def fake_runner(socket_name, *args):
            calls.append((socket_name, *args))
            if args[:3] == ("capture-pane", "-p", "-t"):
                if args[3] == "%7":
                    return subprocess.CompletedProcess(args, 0, "──── Task X ────\n❯ \n", "")
                return subprocess.CompletedProcess(args, 1, "", "can't find pane")
            return subprocess.CompletedProcess(args, 0, "", "")

        tmux_adapter = TmuxActivityAdapter(socket_name="s", runner=fake_runner, environment={})
        self.assertEqual(tmux_adapter.capture_pane("%7"), "──── Task X ────\n❯ \n")
        self.assertEqual(tmux_adapter.capture_pane("%999"), "")
        self.assertIn(("s", "capture-pane", "-p", "-t", "%7"), calls)

    def test_claude_bg_lazy_pane_title_and_identity_sync_on_tmux_adapter(self) -> None:
        from agent_activity import ACTIVITY_FIELD_SEPARATOR, TmuxActivityAdapter

        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            worker_pid = 26906
            fg_start = "Thu Dec 10 13:06:32 2026"
            job_id = "5058f58b"
            sid = "5058f58b-1111-2222-3333-444444444444"
            tpath = str(config_dir / "projects" / "repo" / f"{sid}.jsonl")
            alive_pids = {fg_pid, worker_pid}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": "fg-1",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    }
                ],
                bg_workers=[
                    {
                        "pid": worker_pid,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": job_id,
                        "sessionId": sid,
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Title Matched Task",
                        "cwd": "/tmp/repo",
                    }
                ],
                jobs={
                    job_id: {
                        "state": "working",
                        "sessionId": sid,
                        "name": "Title Matched Task",
                        "cwd": "/tmp/repo",
                        "linkScanPath": tpath,
                    }
                },
            )

            options: dict[str, str] = {}
            title_calls: list[str] = []
            capture_calls: list[str] = []

            def pane_row() -> str:
                return ACTIVITY_FIELD_SEPARATOR.join(
                    (
                        "%197",
                        "2.1.341",
                        "0:@51.%197",
                        "/dev/ttys128",
                        "/private/tmp/tmux-501/default",
                        "1001",
                        "20001",
                        options.get("@tmux-window-wrap-activity", ""),
                        options.get("@tmux-window-wrap-activity-reporter", ""),
                        options.get("@tmux-window-wrap-activity-updated-at", ""),
                        options.get("@tmux-window-wrap-activity-record", ""),
                    )
                )

            def fake_runner(_sock, *args):
                if args and args[0] == "list-panes":
                    line = ACTIVITY_FIELD_SEPARATOR.join(
                        ("owner", "1", pane_row(), "claude", options.get("@tmux-window-wrap-activity-waiting", ""))
                    )
                    return subprocess.CompletedProcess(args, 0, line + "\n", "")
                if args[:3] == ("display-message", "-p", "-t") and len(args) == 5:
                    if args[4] == "#{pane_title}":
                        title_calls.append(args[3])
                        return subprocess.CompletedProcess(args, 0, "✳ Title Matched Task\n", "")
                    row = pane_row() + ACTIVITY_FIELD_SEPARATOR + options.get("@tmux-window-wrap-activity-waiting", "")
                    return subprocess.CompletedProcess(args, 0, row + "\n", "")
                if args[:3] == ("capture-pane", "-p", "-t"):
                    capture_calls.append(args[3])
                    # No divider/footer -> relies on lazy read_pane_title!
                    return subprocess.CompletedProcess(args, 0, "blank modal\n", "")
                if args[:2] == ("set-option", "-p"):
                    if args[2] == "-u":
                        options.pop(args[5], None)
                    else:
                        options[args[4]] = args[5]
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args and args[0] in {"set-environment", "list-clients", "refresh-client"}:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 1, "", f"unexpected: {args}")

            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = TmuxActivityAdapter(socket_name="alias", runner=fake_runner, environment=env)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            # Unattached: neither read_pane_title nor capture_pane is called.
            with mock.patch.object(activity, "_sync_identity_from_report") as sync_mock:
                res_unattached = activity.reconcile()
                self.assertFalse(res_unattached.changed)
                self.assertEqual(title_calls, [])
                self.assertEqual(capture_calls, [])
                sync_mock.assert_not_called()

            # Attach -> lazy read_pane_title resolves binding, repairs in 1 tick, and syncs identity!
            (config_dir / "daemon" / "attach-journal" / "attach-1.json").write_text(
                json.dumps(
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "gestureId": "g-1",
                        "startedAtEpochMs": 1_700_000_001_000,
                        "surface": "fleet",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(activity, "_sync_identity_from_report") as sync_mock:
                res_attached = activity.reconcile()
                self.assertTrue(res_attached.changed)
                self.assertTrue(res_attached.busy)
                self.assertGreaterEqual(len(title_calls), 1)
                self.assertEqual(options.get("@tmux-window-wrap-activity"), "2.1.341")
                sync_mock.assert_called_once()
                _pane_arg, payload_arg = sync_mock.call_args.args
                self.assertEqual(payload_arg["session_id"], sid)
                self.assertEqual(payload_arg["transcript_path"], tpath)
                self.assertEqual(sync_mock.call_args.kwargs.get("owner"), "claude")

            # Next tick with same job -> does NOT re-sync identity.
            with mock.patch.object(activity, "_sync_identity_from_report") as sync_mock:
                res_steady = activity.reconcile()
                self.assertFalse(res_steady.changed)
                sync_mock.assert_not_called()

    def test_claude_bg_direct_attach_without_foreground_session_json(self) -> None:
        import stat as stat_mod
        from agent_activity import parse_process_snapshot

        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            attach_pid = 33101
            worker_pid = 26906
            attach_lstart_local = "Thu Dec 10 13:15:00 2026"
            attach_lstart_utc = "Thu Dec 10 05:15:00 2026"
            job_id = "5058f58b"
            sid = "5058f58b-1111-2222-3333-444444444444"
            alive_pids = {attach_pid, worker_pid}

            # Intentionally NO foreground interactive sessions/<attach_pid>.json!
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[],
                bg_workers=[
                    {
                        "pid": worker_pid,
                        "procStart": attach_lstart_utc,
                        "kind": "bg",
                        "jobId": job_id,
                        "sessionId": sid,
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Direct Attach Task",
                        "cwd": "/tmp/repo",
                    }
                ],
                attaches=[
                    (
                        "attach-direct.json",
                        {
                            "pid": attach_pid,
                            "procStart": attach_lstart_utc,
                            "gestureId": "g-direct-1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "attach",
                        },
                    )
                ],
            )
            self.assertFalse((config_dir / "sessions" / f"{attach_pid}.json").exists())

            ps_output = "\n".join(
                (
                    f"  {attach_pid}     1 {attach_lstart_local}    16/140 S+   2.1.341",
                    f"  {worker_pid}     1 {attach_lstart_local}    16/141 S    2.1.341",
                )
            )
            fake_stats = {
                "/dev/ttys140": mock.Mock(
                    st_mode=stat_mod.S_IFCHR | 0o620,
                    st_rdev=os.makedev(16, 140),
                ),
            }
            snapshot = parse_process_snapshot(ps_output, stat_fn=fake_stats.__getitem__)

            pane = PaneActivity(
                pane_id="%210",
                current_command="2.1.341",
                target="0:@60.%210",
                pane_tty="/dev/ttys140",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
                pane_title="Alfheim.local",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%210"] = "──────── Direct Attach Task ────────\n❯ \n"
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys140" if pid == attach_pid else "ttys141",
                process_matches=lambda proc, p: (
                    proc.get("pid") == attach_pid and p.pane_tty == "/dev/ttys140"
                ),
            )

            res = activity.reconcile(process_snapshot=snapshot)
            self.assertTrue(res.changed)
            self.assertTrue(res.busy)
            stored = adapter.read("%210")
            self.assertEqual(stored.marker, "2.1.341")
            self.assertEqual(stored.waiting_marker, "")
            rec = json.loads(stored.record)
            self.assertEqual(rec["process"]["pid"], attach_pid)
            self.assertEqual(rec["claude_bg"]["job_id"], job_id)
            self.assertEqual(rec["claude_bg"]["fg_pid"], attach_pid)

            # Worker transitions idle -> cached; detaching direct attach busts cache and clears.
            self._write_claude_bg_fixture(
                config_dir,
                bg_workers=[
                    {
                        "pid": worker_pid,
                        "procStart": attach_lstart_utc,
                        "kind": "bg",
                        "jobId": job_id,
                        "sessionId": sid,
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Direct Attach Task",
                        "cwd": "/tmp/repo",
                    }
                ],
            )
            self.assertTrue(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertFalse(activity.reconcile(process_snapshot=snapshot).changed)
            self.assertIn("%210", activity._idle_resolve_cache)

            (config_dir / "daemon" / "attach-journal" / "attach-direct.json").unlink()
            detached = activity.reconcile(process_snapshot=snapshot)
            self.assertTrue(detached.changed)
            self.assertFalse(detached.busy)
            self.assertNotIn("claude_bg", json.loads(adapter.read("%210").record))

    def test_claude_bg_switch_to_ambiguous_duplicate_name_clears_badge_and_reports_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            fg_start = "Thu Dec 10 05:06:32 2026"
            alive_pids = {fg_pid, 26001, 26002, 26003}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": "fg-session-0001",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    }
                ],
                bg_workers=[
                    {
                        "pid": 26001,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "aaaa1111",
                        "sessionId": "aaaa1111-0000-0000-0000-000000000001",
                        "version": "2.1.341",
                        "status": "waiting",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Unique Job A",
                        "cwd": "/tmp/repo",
                    },
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Duplicate Task",
                        "cwd": "/tmp/repo",
                    },
                    {
                        "pid": 26003,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "cccc3333",
                        "sessionId": "cccc3333-0000-0000-0000-000000000003",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Duplicate Task",
                        "cwd": "/tmp/repo",
                    },
                ],
                attaches=[
                    (
                        "attach-a.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "gesture-A",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
            )
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = "──────── Unique Job A ────────\n❯ \n"
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            # Bind Job A (busy + waiting).
            r_a = activity.reconcile()
            self.assertTrue(r_a.changed)
            self.assertTrue(r_a.busy)
            self.assertEqual(adapter.read("%197").marker, "2.1.341")
            self.assertEqual(adapter.read("%197").waiting_marker, "2.1.341")

            # Switch to new gestureId pointing at duplicate-named worker (still attached!).
            (config_dir / "daemon" / "attach-journal" / "attach-a.json").unlink()
            (config_dir / "daemon" / "attach-journal" / "attach-dup.json").write_text(
                json.dumps(
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "gestureId": "gesture-dup",
                        "startedAtEpochMs": 1_700_000_005_000,
                        "surface": "fleet",
                    }
                ),
                encoding="utf-8",
            )
            adapter.captured_panes["%197"] = "──────── Duplicate Task ────────\n❯ \n"

            # Reconcile clears stale A badge and strips stale claude_bg without spinning,
            # while inspect() reports state="unknown" ("claude_bg_unconfirmed"), NEVER "idle".
            r_dup = activity.reconcile()
            self.assertTrue(r_dup.changed)
            self.assertFalse(r_dup.busy)
            p_dup = adapter.read("%197")
            self.assertEqual(p_dup.marker, "")
            self.assertEqual(p_dup.waiting_marker, "")
            rec_dup = json.loads(p_dup.record)
            self.assertNotIn("claude_bg", rec_dup)
            self.assertEqual(rec_dup["observed"]["reason"], "claude_bg_unconfirmed")

            insp = activity.inspect("%197")
            self.assertEqual(insp.state, "unknown")
            self.assertFalse(insp.waiting)
            self.assertEqual(insp.reason, "claude_bg_unconfirmed")
            self.assertEqual(insp.evidence, "gesture-dup")
            self.assertFalse(insp.repairable)

            # Steady reconcile does not rewrite or spin.
            r_dup_steady = activity.reconcile()
            self.assertFalse(r_dup_steady.changed)
            self.assertFalse(r_dup_steady.busy)

            # Once genuinely detached (attach-journal removed), inspect returns idle.
            (config_dir / "daemon" / "attach-journal" / "attach-dup.json").unlink()
            insp_detached = activity.inspect("%197")
            self.assertEqual(insp_detached.state, "idle")

    def test_claude_bg_live_worker_unreadable_json_returns_unknown_not_idle(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            worker_pid = 26906
            fg_start = "Thu Dec 10 05:06:32 2026"
            job_id = "5058f58b"
            sid = "5058f58b-1111-2222-3333-444444444444"
            alive_pids = {fg_pid, worker_pid}

            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": "fg-1",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    }
                ],
                bg_workers=[
                    {
                        "pid": worker_pid,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": job_id,
                        "sessionId": sid,
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Live Unreadable Task",
                        "cwd": "/tmp/repo",
                    }
                ],
                attaches=[
                    (
                        "attach-1.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "g-live-1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
                jobs={
                    job_id: {
                        "state": "working",
                        "sessionId": sid,
                        "name": "Live Unreadable Task",
                        "cwd": "/tmp/repo",
                    }
                },
            )
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = "──────── Live Unreadable Task ────────\n❯ \n"
            cli_fallback = mock.Mock(return_value=None)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
                claude_bg_cli_fallback=cli_fallback,
            )

            # Bind while worker JSON is readable -> busy.
            r1 = activity.reconcile()
            self.assertTrue(r1.changed)
            self.assertTrue(r1.busy)
            self.assertEqual(adapter.read("%197").marker, "2.1.341")

            # Truncate sessions/<worker_pid>.json mid-write while worker_pid is STILL ALIVE.
            (config_dir / "sessions" / f"{worker_pid}.json").write_text(
                "{partial", encoding="utf-8"
            )
            insp = activity.inspect("%197")
            self.assertEqual(insp.state, "unknown")
            self.assertFalse(insp.waiting)
            self.assertEqual(insp.reason, "claude_bg_worker_unreadable")
            self.assertFalse(insp.repairable)

            # Reconcile must NOT repair to idle or clear the busy marker!
            r_unreadable = activity.reconcile()
            self.assertFalse(r_unreadable.changed)
            self.assertTrue(r_unreadable.busy)
            self.assertEqual(adapter.read("%197").marker, "2.1.341")

    def test_claude_bg_multi_server_target_collision_isolated_by_tty(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_start = "Thu Dec 10 05:06:32 2026"
            alive_pids = {31001, 32002, 26001, 26002}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": 31001,
                        "procStart": fg_start,
                        "sessionId": "fg-srv1",
                        "tmux": "0:@0.%0",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    },
                    {
                        "pid": 32002,
                        "procStart": fg_start,
                        "sessionId": "fg-srv2",
                        "tmux": "0:@0.%0",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_001_000,
                    },
                ],
                bg_workers=[
                    {
                        "pid": 26001,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "aaaa1111",
                        "sessionId": "aaaa1111-0000-0000-0000-000000000001",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Server One Task",
                        "cwd": "/tmp/repo1",
                    },
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "waiting",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Server Two Task",
                        "cwd": "/tmp/repo2",
                    },
                ],
                attaches=[
                    (
                        "attach-srv1.json",
                        {
                            "pid": 31001,
                            "procStart": fg_start,
                            "gestureId": "g-srv1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    ),
                    (
                        "attach-srv2.json",
                        {
                            "pid": 32002,
                            "procStart": fg_start,
                            "gestureId": "g-srv2",
                            "startedAtEpochMs": 1_700_000_002_000,
                            "surface": "fleet",
                        },
                    ),
                ],
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            ttys = {31001: "ttys001", 32002: "ttys002", 26001: "ttys131", 26002: "ttys132"}

            pane_srv1 = PaneActivity(
                pane_id="%0",
                current_command="2.1.341",
                target="0:@0.%0",
                pane_tty="/dev/ttys001",
                socket_path="/tmp/tmux-srv1",
                server_pid="101",
            )
            pane_srv2 = PaneActivity(
                pane_id="%0",
                current_command="2.1.341",
                target="0:@0.%0",
                pane_tty="/dev/ttys002",
                socket_path="/tmp/tmux-srv2",
                server_pid="202",
            )
            pane_srv3 = PaneActivity(
                pane_id="%0",
                current_command="2.1.341",
                target="0:@0.%0",
                pane_tty="/dev/ttys003",
                socket_path="/tmp/tmux-srv3",
                server_pid="303",
            )

            adapter1 = InMemoryActivityAdapter([pane_srv1], socket_name="srv1", environment=env)
            adapter1.captured_panes["%0"] = "──────── Server One Task ────────\n❯ \n"
            activity1 = AgentActivity(
                adapter=adapter1,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: ttys.get(pid, ""),
                process_matches=lambda proc, p: proc.get("pid") == 31001 and p.pane_tty == "/dev/ttys001",
            )

            adapter2 = InMemoryActivityAdapter([pane_srv2], socket_name="srv2", environment=env)
            adapter2.captured_panes["%0"] = "──────── Server Two Task ────────\n❯ \n"
            activity2 = AgentActivity(
                adapter=adapter2,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: ttys.get(pid, ""),
                process_matches=lambda proc, p: proc.get("pid") == 32002 and p.pane_tty == "/dev/ttys002",
            )

            adapter3 = InMemoryActivityAdapter([pane_srv3], socket_name="srv3", environment=env)
            adapter3.captured_panes["%0"] = "──────── Server One Task ────────\n❯ \n"
            activity3 = AgentActivity(
                adapter=adapter3,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: ttys.get(pid, ""),
                process_matches=lambda _proc, _p: False,
            )

            r1 = activity1.reconcile()
            r2 = activity2.reconcile()
            r3 = activity3.reconcile()

            self.assertTrue(r1.changed)
            self.assertEqual(adapter1.read("%0").marker, "2.1.341")
            self.assertEqual(adapter1.read("%0").waiting_marker, "")
            rec1 = json.loads(adapter1.read("%0").record)
            self.assertEqual(rec1["process"]["pid"], 31001)
            self.assertEqual(rec1["claude_bg"]["job_id"], "aaaa1111")

            self.assertTrue(r2.changed)
            self.assertEqual(adapter2.read("%0").marker, "2.1.341")
            self.assertEqual(adapter2.read("%0").waiting_marker, "2.1.341")
            rec2 = json.loads(adapter2.read("%0").record)
            self.assertEqual(rec2["process"]["pid"], 32002)
            self.assertEqual(rec2["claude_bg"]["job_id"], "bbbb2222")

            # Unattached pane on a third server sharing 0:@0.%0 must not bind either attach.
            self.assertFalse(r3.changed)
            self.assertFalse(r3.busy)
            self.assertEqual(adapter3.read("%0").marker, "")
            self.assertEqual(adapter3.read("%0").record, "")

    def test_claude_bg_unconfirmed_switch_immediately_neutralizes_stale_model_chip(self) -> None:
        import shlex
        from agent_activity import ACTIVITY_FIELD_SEPARATOR, TmuxActivityAdapter

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            config_dir = root / ".claude"
            fg_pid = 22636
            fg_start = "Thu Dec 10 13:06:32 2026"
            fg_sid = "fg-session-0001"
            job_a = "aaaa1111"
            sid_a = "aaaa1111-0000-0000-0000-000000000001"
            cwd = str(root / "repo")
            encoded_cwd = "".join(ch if ch.isalnum() else "-" for ch in cwd)
            proj_dir = config_dir / "projects" / encoded_cwd
            proj_dir.mkdir(parents=True, exist_ok=True)
            # Job A uses kimi-k3 (chip "c/k3"); parked foreground uses claude-sonnet-4-5.
            tpath_a = proj_dir / f"{sid_a}.jsonl"
            tpath_a.write_text(
                json.dumps({"type": "assistant", "message": {"model": "kimi-k3"}}) + "\n",
                encoding="utf-8",
            )
            tpath_fg = proj_dir / f"{fg_sid}.jsonl"
            tpath_fg.write_text(
                json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-4-5"}}) + "\n",
                encoding="utf-8",
            )

            alive_pids = {fg_pid, 26001, 26002, 26003}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": fg_sid,
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                        "cwd": cwd,
                    }
                ],
                bg_workers=[
                    {
                        "pid": 26001,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": job_a,
                        "sessionId": sid_a,
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Unique Job A",
                        "cwd": cwd,
                    },
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Duplicate Task",
                        "cwd": cwd,
                    },
                    {
                        "pid": 26003,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "cccc3333",
                        "sessionId": "cccc3333-0000-0000-0000-000000000003",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Duplicate Task",
                        "cwd": cwd,
                    },
                ],
                attaches=[
                    (
                        "attach-a.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "gesture-A",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
                jobs={
                    job_a: {
                        "state": "working",
                        "sessionId": sid_a,
                        "name": "Unique Job A",
                        "cwd": cwd,
                        "linkScanPath": str(tpath_a),
                    }
                },
            )

            options: dict[str, str] = {}
            captured_text = {"%197": "──────── Unique Job A ────────\n❯ \n"}

            def pane_row() -> str:
                return ACTIVITY_FIELD_SEPARATOR.join(
                    (
                        "%197",
                        "2.1.341",
                        "0:@51.%197",
                        "/dev/ttys128",
                        "/private/tmp/tmux-501/default",
                        "1001",
                        "20001",
                        options.get("@tmux-window-wrap-activity", ""),
                        options.get("@tmux-window-wrap-activity-reporter", ""),
                        options.get("@tmux-window-wrap-activity-updated-at", ""),
                        options.get("@tmux-window-wrap-activity-record", ""),
                    )
                )

            def fake_tmux_runner(_sock, *args):
                if args and args[0] == "list-panes":
                    line = ACTIVITY_FIELD_SEPARATOR.join(
                        ("owner", "1", pane_row(), "claude", options.get("@tmux-window-wrap-activity-waiting", ""))
                    )
                    return subprocess.CompletedProcess(args, 0, line + "\n", "")
                if args[:3] == ("display-message", "-p", "-t") and len(args) == 5:
                    if args[4] == "#{pane_title}":
                        return subprocess.CompletedProcess(args, 0, "Alfheim.local\n", "")
                    row = pane_row() + ACTIVITY_FIELD_SEPARATOR + options.get("@tmux-window-wrap-activity-waiting", "")
                    return subprocess.CompletedProcess(args, 0, row + "\n", "")
                if args[:3] == ("capture-pane", "-p", "-t"):
                    return subprocess.CompletedProcess(args, 0, captured_text.get(args[3], ""), "")
                if args[:2] == ("set-option", "-p"):
                    if args[2] == "-u":
                        options.pop(args[5], None)
                    else:
                        options[args[4]] = args[5]
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args and args[0] in {"set-environment", "list-clients", "refresh-client"}:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 1, "", f"unexpected: {args}")

            def fake_identity_subprocess(cmd, **kwargs):
                if cmd and cmd[0] == "ps":
                    return subprocess.CompletedProcess(
                        cmd, 0, f"  {fg_pid} S+ {fg_start}\n", ""
                    )
                if "display-message" in cmd:
                    ident_row = ACTIVITY_FIELD_SEPARATOR.join(
                        (
                            "%197",
                            "2.1.341",
                            "/dev/ttys128",
                            "/private/tmp/tmux-501/default",
                            "1001",
                            "20001",
                            "0",
                            options.get("@aipane-ident-owner", ""),
                            options.get("@aipane-ident-chip", ""),
                            options.get("@aipane-ident-record", ""),
                        )
                    )
                    return subprocess.CompletedProcess(cmd, 0, ident_row + "\n", "")
                if "source-file" in cmd:
                    for raw_line in (kwargs.get("input") or "").splitlines():
                        parts = shlex.split(raw_line)
                        if not parts or parts[0] != "set-option":
                            continue
                        if "-u" in parts:
                            options.pop(parts[-1], None)
                        else:
                            options[parts[-2]] = parts[-1]
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 1, "", f"unexpected: {cmd}")

            env = {
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "XDG_RUNTIME_DIR": str(root),
            }
            adapter = TmuxActivityAdapter(socket_name="alias", runner=fake_tmux_runner, environment=env)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            with mock.patch("agent_identity.subprocess.run", side_effect=fake_identity_subprocess):
                # 1. Bind Job A -> publishes Job A's model chip "c/k3".
                r_a = activity.reconcile()
                self.assertTrue(r_a.changed)
                self.assertEqual(options.get("@tmux-window-wrap-activity"), "2.1.341")
                self.assertEqual(options.get("@aipane-ident-chip"), "c/k3")
                ident_a = json.loads(options["@aipane-ident-record"])
                self.assertEqual(ident_a["session_id"], sid_a)
                self.assertEqual(ident_a["model_id"], "kimi-k3")

                # 2. Switch from A to ambiguous duplicate-named B/C (new gestureId).
                (config_dir / "daemon" / "attach-journal" / "attach-a.json").unlink()
                (config_dir / "daemon" / "attach-journal" / "attach-dup.json").write_text(
                    json.dumps(
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "gesture-dup",
                            "startedAtEpochMs": 1_700_000_005_000,
                            "surface": "fleet",
                        }
                    ),
                    encoding="utf-8",
                )
                captured_text["%197"] = "──────── Duplicate Task ────────\n❯ \n"

                r_dup = activity.reconcile()
                self.assertTrue(r_dup.changed)
                self.assertFalse(r_dup.busy)
                self.assertEqual(options.get("@tmux-window-wrap-activity", ""), "")
                self.assertEqual(options.get("@tmux-window-wrap-activity-waiting", ""), "")
                # Same reconcile() pass immediately drops A's "c/k3" chip to neutral "c"
                # and does NOT revert to parked foreground session's claude-sonnet-4-5!
                self.assertEqual(options.get("@aipane-ident-chip"), "c")
                self.assertEqual(options.get("@aipane-ident-owner"), "2.1.341")
                ident_dup = json.loads(options["@aipane-ident-record"])
                self.assertEqual(ident_dup["model_id"], "")
                self.assertEqual(ident_dup["effort"], "")
                self.assertEqual(ident_dup["session_id"], "")
                self.assertEqual(ident_dup["source"], "claude_bg_unconfirmed")

    def test_claude_bg_prior_persists_across_consecutive_reconciles_rejecting_stale_pane_title(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            config_dir = Path(raw_tmp) / ".claude"
            fg_pid = 22636
            fg_start = "Thu Dec 10 05:06:32 2026"
            alive_pids = {fg_pid, 26001, 26002}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": "fg-session-0001",
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                    }
                ],
                bg_workers=[
                    {
                        "pid": 26001,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "aaaa1111",
                        "sessionId": "aaaa1111-0000-0000-0000-000000000001",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Unique Job A",
                        "cwd": "/tmp/repo",
                    },
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "waiting",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Unique Job B",
                        "cwd": "/tmp/repo",
                    },
                ],
                attaches=[
                    (
                        "attach-a.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "g1",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
            )
            pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="0:@51.%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
                pane_title="✳ Unique Job A",
            )
            env = {"CLAUDE_CONFIG_DIR": str(config_dir)}
            adapter = InMemoryActivityAdapter([pane], environment=env)
            adapter.captured_panes["%197"] = "──────── Unique Job A ────────\n❯ \n"
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            # Bind A on g1.
            self.assertTrue(activity.reconcile().changed)
            self.assertEqual(adapter.read("%197").marker, "2.1.341")
            self.assertEqual(json.loads(adapter.read("%197").record)["claude_bg"]["job_id"], "aaaa1111")

            # Switch to B (g2), modal hides divider/footer while pane_title stays "✳ Unique Job A".
            (config_dir / "daemon" / "attach-journal" / "attach-a.json").unlink()
            (config_dir / "daemon" / "attach-journal" / "attach-b.json").write_text(
                json.dumps(
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "gestureId": "g2",
                        "startedAtEpochMs": 1_700_000_005_000,
                        "surface": "fleet",
                    }
                ),
                encoding="utf-8",
            )
            adapter.captured_panes["%197"] = "Allow tool execution? [y/n]\n"

            # Tick 1: clears stale A, records claude_bg_prior, stays unknown/claude_bg_unconfirmed.
            t1 = activity.reconcile()
            self.assertTrue(t1.changed)
            self.assertFalse(t1.busy)
            self.assertEqual(adapter.read("%197").marker, "")
            rec1 = json.loads(adapter.read("%197").record)
            self.assertNotIn("claude_bg", rec1)
            self.assertEqual(
                rec1["claude_bg_prior"],
                {"job_id": "aaaa1111", "name": "Unique Job A", "gesture_id": "g1"},
            )
            insp1 = activity.inspect("%197")
            self.assertEqual(insp1.state, "unknown")
            self.assertEqual(insp1.reason, "claude_bg_unconfirmed")

            # Tick 2 & Tick 3: MUST still stay unknown/claude_bg_unconfirmed (NOT rebind A!).
            t2 = activity.reconcile()
            self.assertFalse(t2.changed)
            self.assertFalse(t2.busy)
            self.assertEqual(adapter.read("%197").marker, "")
            insp2 = activity.inspect("%197")
            self.assertEqual(insp2.state, "unknown")
            self.assertEqual(insp2.reason, "claude_bg_unconfirmed")
            self.assertNotIn("claude_bg", json.loads(adapter.read("%197").record))

            # Once modal closes and Job B divider renders, binds B and clears claude_bg_prior.
            adapter.captured_panes["%197"] = "──────── Unique Job B ────────\n❯ \n"
            t_b = activity.reconcile()
            self.assertTrue(t_b.changed)
            self.assertTrue(t_b.busy)
            rec_b = json.loads(adapter.read("%197").record)
            self.assertEqual(rec_b["claude_bg"]["job_id"], "bbbb2222")
            self.assertNotIn("claude_bg_prior", rec_b)
            self.assertEqual(adapter.read("%197").waiting_marker, "2.1.341")

    def test_claude_bg_first_time_attach_from_fleet_to_ambiguous_neutralizes_foreground_chip(self) -> None:
        import shlex
        from agent_activity import ACTIVITY_FIELD_SEPARATOR, TmuxActivityAdapter

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            config_dir = root / ".claude"
            fg_pid = 22636
            fg_start = "Thu Dec 10 13:06:32 2026"
            fg_sid = "fg-session-0001"
            cwd = str(root / "repo")
            encoded_cwd = "".join(ch if ch.isalnum() else "-" for ch in cwd)
            proj_dir = config_dir / "projects" / encoded_cwd
            proj_dir.mkdir(parents=True, exist_ok=True)
            tpath_fg = proj_dir / f"{fg_sid}.jsonl"
            tpath_fg.write_text(
                json.dumps({"type": "assistant", "message": {"model": "qwen-4"}}) + "\n",
                encoding="utf-8",
            )

            alive_pids = {fg_pid, 26002, 26003}
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": fg_sid,
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                        "cwd": cwd,
                    }
                ],
                bg_workers=[
                    {
                        "pid": 26002,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "bbbb2222",
                        "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Duplicate Task",
                        "cwd": cwd,
                    },
                    {
                        "pid": 26003,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": "cccc3333",
                        "sessionId": "cccc3333-0000-0000-0000-000000000003",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_003_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Duplicate Task",
                        "cwd": cwd,
                    },
                ],
                attaches=[
                    (
                        "attach-dup.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "g-dup-first",
                            "startedAtEpochMs": 1_700_000_005_000,
                            "surface": "fleet",
                        },
                    )
                ],
            )

            import agent_identity

            fg_ident = agent_identity.build_pane_identity(
                harness="claude",
                owner="2.1.341",
                model_id="qwen-4",
                source="claude_transcript",
                session_id=fg_sid,
                pane_id="%197",
                pane_tty="/dev/ttys128",
                socket_path="/private/tmp/tmux-501/default",
                server_pid="1001",
                process_pid=fg_pid,
                process_started_at=fg_start,
            )
            assert fg_ident is not None
            options: dict[str, str] = {
                "@aipane-ident-owner": "2.1.341",
                "@aipane-ident-chip": fg_ident.chip,
                "@aipane-ident-record": fg_ident.to_record_json(),
            }
            self.assertEqual(options["@aipane-ident-chip"], "c/qwen4")

            def pane_row() -> str:
                return ACTIVITY_FIELD_SEPARATOR.join(
                    (
                        "%197",
                        "2.1.341",
                        "0:@51.%197",
                        "/dev/ttys128",
                        "/private/tmp/tmux-501/default",
                        "1001",
                        "20001",
                        options.get("@tmux-window-wrap-activity", ""),
                        options.get("@tmux-window-wrap-activity-reporter", ""),
                        options.get("@tmux-window-wrap-activity-updated-at", ""),
                        options.get("@tmux-window-wrap-activity-record", ""),
                    )
                )

            def fake_tmux_runner(_sock, *args):
                if args and args[0] == "list-panes":
                    line = ACTIVITY_FIELD_SEPARATOR.join(
                        ("owner", "1", pane_row(), "claude", options.get("@tmux-window-wrap-activity-waiting", ""))
                    )
                    return subprocess.CompletedProcess(args, 0, line + "\n", "")
                if args[:3] == ("display-message", "-p", "-t") and len(args) == 5:
                    if args[4] == "#{pane_title}":
                        return subprocess.CompletedProcess(args, 0, "Alfheim.local\n", "")
                    row = pane_row() + ACTIVITY_FIELD_SEPARATOR + options.get("@tmux-window-wrap-activity-waiting", "")
                    return subprocess.CompletedProcess(args, 0, row + "\n", "")
                if args[:3] == ("capture-pane", "-p", "-t"):
                    return subprocess.CompletedProcess(args, 0, "──────── Duplicate Task ────────\n❯ \n", "")
                if args[:2] == ("set-option", "-p"):
                    if args[2] == "-u":
                        options.pop(args[5], None)
                    else:
                        options[args[4]] = args[5]
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args and args[0] in {"set-environment", "list-clients", "refresh-client"}:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 1, "", f"unexpected: {args}")

            def fake_identity_subprocess(cmd, **kwargs):
                if cmd and cmd[0] == "ps":
                    return subprocess.CompletedProcess(cmd, 0, f"  {fg_pid} S+ {fg_start}\n", "")
                if "display-message" in cmd:
                    ident_row = ACTIVITY_FIELD_SEPARATOR.join(
                        (
                            "%197",
                            "2.1.341",
                            "/dev/ttys128",
                            "/private/tmp/tmux-501/default",
                            "1001",
                            "20001",
                            "0",
                            options.get("@aipane-ident-owner", ""),
                            options.get("@aipane-ident-chip", ""),
                            options.get("@aipane-ident-record", ""),
                        )
                    )
                    return subprocess.CompletedProcess(cmd, 0, ident_row + "\n", "")
                if "source-file" in cmd:
                    for raw_line in (kwargs.get("input") or "").splitlines():
                        parts = shlex.split(raw_line)
                        if not parts or parts[0] != "set-option":
                            continue
                        if "-u" in parts:
                            options.pop(parts[-1], None)
                        else:
                            options[parts[-2]] = parts[-1]
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 1, "", f"unexpected: {cmd}")

            env = {
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "XDG_RUNTIME_DIR": str(root),
            }
            adapter = TmuxActivityAdapter(socket_name="alias", runner=fake_tmux_runner, environment=env)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            with mock.patch("agent_identity.subprocess.run", side_effect=fake_identity_subprocess):
                # First reconcile immediately neutralizes stale foreground chip "c/qwen4" -> "c".
                r1 = activity.reconcile()
                self.assertTrue(r1.changed)
                self.assertFalse(r1.busy)
                self.assertEqual(options.get("@aipane-ident-chip"), "c")
                ident1 = json.loads(options["@aipane-ident-record"])
                self.assertEqual(ident1["model_id"], "")
                self.assertEqual(ident1["source"], "claude_bg_unconfirmed")

                # Second reconcile is quiet (no write storm) and inspect stays unknown.
                r2 = activity.reconcile()
                self.assertFalse(r2.changed)
                self.assertFalse(r2.busy)
                insp = activity.inspect("%197")
                self.assertEqual(insp.state, "unknown")
                self.assertEqual(insp.reason, "claude_bg_unconfirmed")

                # Detaching back to Fleet restores foreground identity "c/qwen4".
                (config_dir / "daemon" / "attach-journal" / "attach-dup.json").unlink()
                r3 = activity.reconcile()
                self.assertTrue(r3.changed)
                self.assertEqual(options.get("@aipane-ident-chip"), "c/qwen4")

    def test_claude_bg_moved_pane_detach_restores_foreground_identity(self) -> None:
        import shlex
        from agent_activity import ACTIVITY_FIELD_SEPARATOR, TmuxActivityAdapter

        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(raw_tmp)
            config_dir = root / ".claude"
            fg_pid = 22636
            fg_start = "Thu Dec 10 13:06:32 2026"
            fg_sid = "fg-session-0001"
            job_a = "aaaa1111"
            sid_a = "aaaa1111-0000-0000-0000-000000000001"
            cwd = str(root / "repo")
            encoded_cwd = "".join(ch if ch.isalnum() else "-" for ch in cwd)
            proj_dir = config_dir / "projects" / encoded_cwd
            proj_dir.mkdir(parents=True, exist_ok=True)
            tpath_a = proj_dir / f"{sid_a}.jsonl"
            tpath_a.write_text(
                json.dumps({"type": "assistant", "message": {"model": "kimi-k3"}}) + "\n",
                encoding="utf-8",
            )
            tpath_fg = proj_dir / f"{fg_sid}.jsonl"
            tpath_fg.write_text(
                json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-4-5"}}) + "\n",
                encoding="utf-8",
            )

            alive_pids = {fg_pid, 26001}
            # Foreground session recorded original tmux target 0:@51.%197 before window move.
            self._write_claude_bg_fixture(
                config_dir,
                interactive_sessions=[
                    {
                        "pid": fg_pid,
                        "procStart": fg_start,
                        "sessionId": fg_sid,
                        "tmux": "0:@51.%197",
                        "version": "2.1.341",
                        "status": "idle",
                        "statusUpdatedAt": 1_700_000_000_000,
                        "cwd": cwd,
                    }
                ],
                bg_workers=[
                    {
                        "pid": 26001,
                        "procStart": fg_start,
                        "kind": "bg",
                        "jobId": job_a,
                        "sessionId": sid_a,
                        "version": "2.1.341",
                        "status": "busy",
                        "statusUpdatedAt": 1_700_000_002_000,
                        "startedAt": 1_700_000_000_000,
                        "name": "Moved Pane Task",
                        "cwd": cwd,
                    }
                ],
                attaches=[
                    (
                        "attach-a.json",
                        {
                            "pid": fg_pid,
                            "procStart": fg_start,
                            "gestureId": "g-moved",
                            "startedAtEpochMs": 1_700_000_001_000,
                            "surface": "fleet",
                        },
                    )
                ],
                jobs={
                    job_a: {
                        "state": "working",
                        "sessionId": sid_a,
                        "name": "Moved Pane Task",
                        "cwd": cwd,
                        "linkScanPath": str(tpath_a),
                    }
                },
            )

            options: dict[str, str] = {}
            # Pane moved to window @66 -> tmux now reports 0:@66.%197 (same pane_id & tty).
            moved_target = "0:@66.%197"

            def pane_row() -> str:
                return ACTIVITY_FIELD_SEPARATOR.join(
                    (
                        "%197",
                        "2.1.341",
                        moved_target,
                        "/dev/ttys128",
                        "/private/tmp/tmux-501/default",
                        "1001",
                        "20001",
                        options.get("@tmux-window-wrap-activity", ""),
                        options.get("@tmux-window-wrap-activity-reporter", ""),
                        options.get("@tmux-window-wrap-activity-updated-at", ""),
                        options.get("@tmux-window-wrap-activity-record", ""),
                    )
                )

            def fake_tmux_runner(_sock, *args):
                if args and args[0] == "list-panes":
                    line = ACTIVITY_FIELD_SEPARATOR.join(
                        ("owner", "1", pane_row(), "claude", options.get("@tmux-window-wrap-activity-waiting", ""))
                    )
                    return subprocess.CompletedProcess(args, 0, line + "\n", "")
                if args[:3] == ("display-message", "-p", "-t") and len(args) == 5:
                    if args[4] == "#{pane_title}":
                        return subprocess.CompletedProcess(args, 0, "Alfheim.local\n", "")
                    row = pane_row() + ACTIVITY_FIELD_SEPARATOR + options.get("@tmux-window-wrap-activity-waiting", "")
                    return subprocess.CompletedProcess(args, 0, row + "\n", "")
                if args[:3] == ("capture-pane", "-p", "-t"):
                    return subprocess.CompletedProcess(args, 0, "──────── Moved Pane Task ────────\n❯ \n", "")
                if args[:2] == ("set-option", "-p"):
                    if args[2] == "-u":
                        options.pop(args[5], None)
                    else:
                        options[args[4]] = args[5]
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args and args[0] in {"set-environment", "list-clients", "refresh-client"}:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 1, "", f"unexpected: {args}")

            def fake_identity_subprocess(cmd, **kwargs):
                if cmd and cmd[0] == "ps":
                    return subprocess.CompletedProcess(cmd, 0, f"  {fg_pid} S+ {fg_start}\n", "")
                if "display-message" in cmd:
                    ident_row = ACTIVITY_FIELD_SEPARATOR.join(
                        (
                            "%197",
                            "2.1.341",
                            "/dev/ttys128",
                            "/private/tmp/tmux-501/default",
                            "1001",
                            "20001",
                            "0",
                            options.get("@aipane-ident-owner", ""),
                            options.get("@aipane-ident-chip", ""),
                            options.get("@aipane-ident-record", ""),
                        )
                    )
                    return subprocess.CompletedProcess(cmd, 0, ident_row + "\n", "")
                if "source-file" in cmd:
                    for raw_line in (kwargs.get("input") or "").splitlines():
                        parts = shlex.split(raw_line)
                        if not parts or parts[0] != "set-option":
                            continue
                        if "-u" in parts:
                            options.pop(parts[-1], None)
                        else:
                            options[parts[-2]] = parts[-1]
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 1, "", f"unexpected: {cmd}")

            env = {
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "XDG_RUNTIME_DIR": str(root),
            }
            adapter = TmuxActivityAdapter(socket_name="alias", runner=fake_tmux_runner, environment=env)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_exists=lambda pid: pid in alive_pids,
                process_tty=lambda pid: "ttys128" if pid == fg_pid else "ttys132",
                process_matches=lambda proc, _p: proc.get("pid") == fg_pid,
            )

            with mock.patch("agent_identity.subprocess.run", side_effect=fake_identity_subprocess):
                # 1. Attached on moved pane 0:@66.%197 -> binds Job A and publishes c/k3.
                r1 = activity.reconcile()
                self.assertTrue(r1.changed)
                self.assertEqual(options.get("@aipane-ident-chip"), "c/k3")

                # 2. Detach back to Fleet while still at 0:@66.%197 -> immediately restores
                # foreground session identity (claude-sonnet-4-5), not stale bg c/k3.
                (config_dir / "daemon" / "attach-journal" / "attach-a.json").unlink()
                r2 = activity.reconcile()
                self.assertTrue(r2.changed)
                self.assertFalse(r2.busy)
                ident_fg = json.loads(options["@aipane-ident-record"])
                self.assertEqual(ident_fg["session_id"], fg_sid)
                self.assertEqual(ident_fg["model_id"], "claude-sonnet-4-5")
                self.assertNotEqual(options.get("@aipane-ident-chip"), "c/k3")

            # Cross-server %197 on a different TTY must still be rejected by _claude_bg_fg_session.
            bg_snap = activity._load_claude_bg_snapshot()
            other_server_pane = PaneActivity(
                pane_id="%197",
                current_command="2.1.341",
                target="other:@66.%197",
                pane_tty="/dev/ttys999",
            )
            self.assertIsNone(
                activity._claude_bg_fg_session(
                    other_server_pane,
                    bg_snap,
                    tty_lookup=lambda pid: "ttys128" if pid == fg_pid else "",
                )
            )

    def test_report_syncs_identity_before_wake_coalesces_refresh_and_swallows_errors(self) -> None:
        import agent_identity
        from agent_activity import ACTIVITY_FIELD_SEPARATOR, TmuxActivityAdapter

        options: dict[str, str] = {}

        def pane_row() -> str:
            return ACTIVITY_FIELD_SEPARATOR.join(
                (
                    "%7",
                    "claude",
                    "work:@1.%7",
                    "/dev/ttys007",
                    "/private/tmp/tmux-501/default",
                    "1001",
                    "20001",
                    options.get("@tmux-window-wrap-activity", ""),
                    options.get("@tmux-window-wrap-activity-reporter", ""),
                    options.get("@tmux-window-wrap-activity-updated-at", ""),
                    options.get("@tmux-window-wrap-activity-record", ""),
                    options.get("@tmux-window-wrap-waiting", ""),
                )
            )

        def fake_runner(_sock, *args):
            if args[:3] == ("display-message", "-p", "-t"):
                return subprocess.CompletedProcess(args, 0, pane_row() + "\n", "")
            if args[:2] == ("set-option", "-p"):
                if args[2] == "-u":
                    options.pop(args[5], None)
                else:
                    options[args[4]] = args[5]
                return subprocess.CompletedProcess(args, 0, "", "")
            if args and args[0] in {"set-environment", "list-clients", "refresh-client"}:
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 1, "", f"unexpected: {args}")

        adapter = TmuxActivityAdapter(socket_name="order-test", runner=fake_runner, environment={})
        activity = AgentActivity(
            adapter=adapter,
            environment={},
            process_identity=lambda _p: {"pid": 123, "started_at": "Thu Dec 10 13:00:00 2026"},
            process_matches=lambda proc, _p: proc.get("pid") == 123,
        )

        # 1. Busy transition (should_wake=True): busy marker persisted first, then
        #    publish_pane_identity runs before _wake_best_effort with refresh=False
        #    and bounded lock_timeout so wake broadcasts a single unified refresh.
        events: list[tuple[object, ...]] = []

        def fake_publish(pane_id, **kwargs):
            self.assertEqual(options.get("@tmux-window-wrap-activity"), "claude")
            events.append(("publish", pane_id, kwargs.get("refresh"), kwargs.get("lock_timeout")))
            return True

        def fake_wake():
            events.append(("wake",))

        with mock.patch.object(agent_identity, "publish_pane_identity", side_effect=fake_publish), \
             mock.patch.object(activity, "_wake_best_effort", side_effect=fake_wake):
            result = activity.report(
                "%7",
                "busy",
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "sid-1",
                    "model": {"id": "qwen4-max", "display_name": "Qwen 4 Max"},
                },
                owner="claude",
                now_ms=1_700_000_000_000,
            )
        self.assertTrue(result.accepted)
        self.assertTrue(result.changed)
        self.assertEqual(result.state, "busy")
        self.assertEqual(
            events,
            [("publish", "%7", False, 0.35), ("wake",)],
        )

        # 2. Unchanged busy StatusLine poll (should_wake=False): no wake, so
        #    publish_pane_identity receives refresh=True to refresh the top bar itself.
        events.clear()
        with mock.patch.object(agent_identity, "publish_pane_identity", side_effect=fake_publish), \
             mock.patch.object(activity, "_wake_best_effort", side_effect=fake_wake):
            poll_result = activity.report(
                "%7",
                "busy",
                {
                    "hook_event_name": "StatusLine",
                    "session_id": "sid-1",
                    "model": {"id": "kimi-k3", "display_name": "Kimi K3"},
                },
                owner="claude",
                now_ms=1_700_000_000_500,
            )
        self.assertTrue(poll_result.accepted)
        self.assertFalse(poll_result.changed)
        self.assertEqual(
            events,
            [("publish", "%7", True, 0.35)],
        )

        # 3. If _sync_identity_from_report raises, report() swallows the error and still wakes.
        wake_calls: list[str] = []
        with mock.patch.object(
            activity,
            "_sync_identity_from_report",
            side_effect=RuntimeError("synthetic identity failure"),
        ), mock.patch.object(
            activity,
            "_wake_best_effort",
            side_effect=lambda: wake_calls.append("wake"),
        ):
            idle_result = activity.report(
                "%7",
                "idle",
                {"hook_event_name": "Stop", "session_id": "sid-1"},
                owner="claude",
                now_ms=1_700_000_001_000,
            )
        self.assertTrue(idle_result.accepted)
        self.assertTrue(idle_result.changed)
        self.assertEqual(idle_result.state, "idle")
        self.assertEqual(wake_calls, ["wake"])

    def test_report_and_aipane_agy_persist_activity_under_contended_identity_lock(self) -> None:
        import importlib.machinery
        import importlib.util
        import io
        import time as time_mod
        import agent_identity
        from agent_activity import ACTIVITY_FIELD_SEPARATOR, TmuxActivityAdapter

        agy_path = ROOT / "bin" / "aipane-agy"
        loader = importlib.machinery.SourceFileLoader("aipane_agy_mod", str(agy_path))
        spec = importlib.util.spec_from_loader("aipane_agy_mod", loader)
        assert spec is not None
        agy_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(agy_mod)

        with tempfile.TemporaryDirectory() as raw_tmp:
            env = {
                "HOME": raw_tmp,
                "XDG_STATE_HOME": raw_tmp,
                "XDG_RUNTIME_DIR": raw_tmp,
                "AGY_NOTIFY_DRY_RUN": "1",
            }
            lock_key = "/private/tmp/tmux-501/default:1001"

            def make_tmux_harness(command: str, initial_options: dict[str, str]):
                options = dict(initial_options)
                wake_events: list[str] = []

                def pane_row() -> str:
                    return ACTIVITY_FIELD_SEPARATOR.join(
                        (
                            "%7",
                            command,
                            "work:@1.%7",
                            "/dev/ttys007",
                            "/private/tmp/tmux-501/default",
                            "1001",
                            "20001",
                            options.get("@tmux-window-wrap-activity", ""),
                            options.get("@tmux-window-wrap-activity-reporter", ""),
                            options.get("@tmux-window-wrap-activity-updated-at", ""),
                            options.get("@tmux-window-wrap-activity-record", ""),
                            options.get("@tmux-window-wrap-waiting", ""),
                        )
                    )

                def fake_runner(_sock, *args):
                    if args[:3] == ("display-message", "-p", "-t"):
                        return subprocess.CompletedProcess(args, 0, pane_row() + "\n", "")
                    if args[:2] == ("set-option", "-p"):
                        if args[2] == "-u":
                            options.pop(args[5], None)
                        else:
                            options[args[4]] = args[5]
                        return subprocess.CompletedProcess(args, 0, "", "")
                    if args and args[0] == "set-environment":
                        wake_events.append("wake")
                        return subprocess.CompletedProcess(args, 0, "", "")
                    if args and args[0] in {"list-clients", "refresh-client"}:
                        return subprocess.CompletedProcess(args, 0, "", "")
                    return subprocess.CompletedProcess(args, 1, "", f"unexpected: {args}")

                def fake_identity_subprocess(cmd, **_kwargs):
                    if "display-message" in cmd:
                        ident_row = ACTIVITY_FIELD_SEPARATOR.join(
                            (
                                "%7",
                                command,
                                "/dev/ttys007",
                                "/private/tmp/tmux-501/default",
                                "1001",
                                "20001",
                                "0",
                                options.get("@aipane-ident-owner", ""),
                                options.get("@aipane-ident-chip", ""),
                                options.get("@aipane-ident-tone", ""),
                                options.get("@aipane-ident-record", ""),
                            )
                        )
                        return subprocess.CompletedProcess(cmd, 0, ident_row + "\n", "")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                return options, wake_events, fake_runner, fake_identity_subprocess

            # 1. AgentActivity.report() under a permanently held identity lock skips
            #    the lock within its short timeout and still persists busy + wakes.
            options, wake_events, fake_runner, fake_ident_run = make_tmux_harness("claude", {})
            adapter = TmuxActivityAdapter(socket_name="lock-claude", runner=fake_runner, environment=env)
            activity = AgentActivity(
                adapter=adapter,
                environment=env,
                process_identity=lambda _p: {"pid": 123, "started_at": "Thu Dec 10 13:00:00 2026"},
                process_matches=lambda proc, _p: proc.get("pid") == 123,
            )
            with agent_identity._pane_identity_lock(lock_key, "%7", env) as held:
                self.assertTrue(held)
                with mock.patch.object(agent_identity.subprocess, "run", side_effect=fake_ident_run):
                    started = time_mod.monotonic()
                    res = activity.report(
                        "%7",
                        "busy",
                        {
                            "hook_event_name": "UserPromptSubmit",
                            "session_id": "sid-lock",
                            "model": {"id": "qwen4-max", "display_name": "Qwen 4 Max"},
                        },
                        owner="claude",
                        now_ms=1_700_000_000_000,
                    )
                    elapsed = time_mod.monotonic() - started
            self.assertTrue(res.accepted)
            self.assertTrue(res.changed)
            self.assertEqual(options.get("@tmux-window-wrap-activity"), "claude")
            self.assertEqual(wake_events, ["wake"])
            self.assertLess(elapsed, 1.5, f"contended identity lock blocked report for {elapsed:.2f}s")

            # 2. bin/aipane-agy Stop under a permanently held identity lock persists
            #    idle immediately (clearing busy marker) and completes well inside 5s.
            agy_options, agy_wakes, agy_runner, agy_ident_run = make_tmux_harness(
                "agy",
                {
                    "@tmux-window-wrap-activity": "agy",
                    "@tmux-window-wrap-activity-reporter": "agy",
                    "@tmux-window-wrap-activity-updated-at": "1700000000000",
                },
            )
            stop_record = {
                "pane": "%7",
                "state": "idle",
                "session_id": "conv-123",
                "title": "Stop Title",
                "model": {"id": "gemini-4-neon", "display_name": "Gemini 4 Neon", "effort": "high"},
            }

            class FakeStopIntegration:
                def __init__(self, _env):
                    pass

                def hook(self, _mode, _payload, *, paired_questions=True):
                    return stop_record, []

            def build_agy_adapter(*, environment=None, **_kwargs):
                return TmuxActivityAdapter(socket_name="lock-agy", runner=agy_runner, environment=environment)

            with agent_identity._pane_identity_lock(lock_key, "%7", env) as held:
                self.assertTrue(held)
                with mock.patch.object(agy_mod, "AgyIntegration", FakeStopIntegration), \
                     mock.patch.object(agy_mod, "TmuxActivityAdapter", side_effect=build_agy_adapter), \
                     mock.patch("agy_sessions.current_session", return_value=stop_record), \
                     mock.patch.object(agent_identity.subprocess, "run", side_effect=agy_ident_run), \
                     mock.patch.object(sys, "argv", ["aipane-agy", "Stop"]), \
                     mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                     mock.patch.object(sys, "stdout", io.StringIO()), \
                     mock.patch.dict(os.environ, env):
                    started = time_mod.monotonic()
                    rc = agy_mod.main()
                    elapsed = time_mod.monotonic() - started
            self.assertEqual(rc, 0)
            self.assertEqual(agy_options.get("@tmux-window-wrap-activity", ""), "")
            self.assertEqual(agy_wakes, ["wake"])
            self.assertLess(elapsed, 1.5, f"contended identity lock blocked bin/aipane-agy for {elapsed:.2f}s")

            # 3. bin/aipane-agy uncontended new turn (should_wake=True) persists busy first,
            #    publishes identity with refresh=False + lock_timeout=0.35 before wake;
            #    unchanged StatusLine poll (should_wake=False) publishes with refresh=True;
            #    and publish failure does not block activity persistence or wake.
            live_options, live_wakes, live_runner, _ = make_tmux_harness("agy", {})
            turn_events: list[tuple[object, ...]] = []
            current_record = {
                "pane": "%7",
                "state": "busy",
                "session_id": "conv-123",
                "title": "Turn Title",
                "model": {"id": "gemini-4-neon", "display_name": "Gemini 4 Neon", "effort": "high"},
            }

            class FakeTurnIntegration:
                def __init__(self, _env):
                    pass

                def status(self, _payload):
                    return current_record, []

                def hook(self, _mode, _payload, *, paired_questions=True):
                    return current_record, []

            def build_live_adapter(*, environment=None, **_kwargs):
                return TmuxActivityAdapter(socket_name="live-agy", runner=live_runner, environment=environment)

            def record_publish(pane_id, **kwargs):
                self.assertEqual(live_options.get("@tmux-window-wrap-activity"), "agy")
                turn_events.append((
                    "publish",
                    pane_id,
                    kwargs.get("harness"),
                    kwargs.get("model_id"),
                    kwargs.get("refresh"),
                    kwargs.get("lock_timeout"),
                ))
                return True

            orig_wake = AgentActivity._wake_best_effort

            def record_wake(self_act):
                turn_events.append(("wake",))
                orig_wake(self_act)

            with mock.patch.object(agy_mod, "AgyIntegration", FakeTurnIntegration), \
                 mock.patch.object(agy_mod, "TmuxActivityAdapter", side_effect=build_live_adapter), \
                 mock.patch("agy_sessions.current_session", side_effect=lambda **_kw: current_record), \
                 mock.patch.object(agent_identity, "publish_pane_identity", side_effect=record_publish), \
                 mock.patch.object(AgentActivity, "_wake_best_effort", record_wake), \
                 mock.patch.dict(os.environ, env):
                with mock.patch.object(sys, "argv", ["aipane-agy", "PreInvocation"]), \
                     mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                     mock.patch.object(sys, "stdout", io.StringIO()):
                    self.assertEqual(agy_mod.main(), 0)
                self.assertEqual(
                    turn_events,
                    [("publish", "%7", "antigravity", "gemini-4-neon", False, 0.35), ("wake",)],
                )

                turn_events.clear()
                current_record = {
                    **current_record,
                    "model": {"id": "gemini-4-carbon", "display_name": "Gemini 4 Carbon", "effort": "max"},
                }
                with mock.patch.object(sys, "argv", ["aipane-agy", "status"]), \
                     mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                     mock.patch.object(sys, "stdout", io.StringIO()):
                    self.assertEqual(agy_mod.main(), 0)
                self.assertEqual(
                    turn_events,
                    [("publish", "%7", "antigravity", "gemini-4-carbon", True, 0.35)],
                )

            # Publish failure during Stop must still clear busy marker and wake.
            live_wakes.clear()
            current_record = {**current_record, "state": "idle"}
            with mock.patch.object(agy_mod, "AgyIntegration", FakeTurnIntegration), \
                 mock.patch.object(agy_mod, "TmuxActivityAdapter", side_effect=build_live_adapter), \
                 mock.patch("agy_sessions.current_session", side_effect=lambda **_kw: current_record), \
                 mock.patch.object(
                     agent_identity,
                     "publish_pane_identity",
                     side_effect=RuntimeError("identity boom"),
                 ), \
                 mock.patch.object(sys, "argv", ["aipane-agy", "Stop"]), \
                 mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                 mock.patch.object(sys, "stdout", io.StringIO()), \
                 mock.patch.dict(os.environ, env):
                self.assertEqual(agy_mod.main(), 0)
            self.assertEqual(live_options.get("@tmux-window-wrap-activity", ""), "")
            self.assertEqual(live_wakes, ["wake"])


if __name__ == "__main__":
    unittest.main()

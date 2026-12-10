#!/usr/bin/env python3
"""Deterministic unit tests for shared Claude Code bg/fleet resolution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import claude_bg  # noqa: E402
from claude_bg import (  # noqa: E402
    ClaudeAttachEntry,
    ClaudeBgBinding,
    ClaudeBgSnapshot,
    ClaudeBgState,
    ClaudeBgWorker,
    ClaudeInteractiveSession,
    claude_bg_watch_paths,
    claude_config_dir,
    default_process_tty,
    extract_divider_title,
    extract_footer_job_id,
    find_attached_panes_for_job,
    find_pane_bg_attach,
    is_fleet_or_generic_title,
    job_id_from_hook,
    load_claude_bg_snapshot,
    resolve_bg_job_state,
    resolve_pane_bg_binding,
    strip_claude_title_prefix,
)


def _write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class _ClaudeFixture:
    """Helper to construct realistic ~/.claude runtime fixtures in a tempdir."""

    def __init__(self, root: Path) -> None:
        self.config_dir = root / ".claude"
        self.sessions_dir = self.config_dir / "sessions"
        self.daemon_dir = self.config_dir / "daemon"
        self.journal_dir = self.daemon_dir / "attach-journal"
        self.jobs_dir = self.config_dir / "jobs"
        self.env = {"CLAUDE_CONFIG_DIR": str(self.config_dir)}
        self.alive_pids: set[int] = set()
        self.pid_ttys: dict[int, str] = {}

    def process_exists(self, pid: int) -> bool:
        return pid in self.alive_pids

    def process_tty(self, pid: int) -> str:
        return self.pid_ttys.get(pid, "")

    def add_interactive(
        self,
        *,
        pid: int,
        tmux: str,
        session_id: str = "c71025a4-07a4-4ccf-b039-0c5031cbe800",
        proc_start: str = "Thu Dec 10 05:06:32 2026",
        version: str = "2.1.341",
        status: str = "idle",
        status_updated_at: int = 1796879275364,
        name: str = "Interactive Task",
        cwd: str = "/Users/alfheim",
        parked_job_id: str | None = None,
        tty: str = "",
        alive: bool = True,
        filename: str | None = None,
    ) -> Path:
        record: dict[str, object] = {
            "pid": pid,
            "sessionId": session_id,
            "cwd": cwd,
            "startedAt": status_updated_at - 1000,
            "procStart": proc_start,
            "version": version,
            "kind": "interactive",
            "tmux": tmux,
            "name": name,
            "status": status,
            "statusUpdatedAt": status_updated_at,
        }
        if parked_job_id is not None:
            record["parkedJobId"] = parked_job_id
        if alive:
            self.alive_pids.add(pid)
        if tty:
            self.pid_ttys[pid] = tty
        return _write_json(self.sessions_dir / (filename or f"{pid}.json"), record)

    def add_bg_worker(
        self,
        *,
        pid: int,
        job_id: str,
        session_id: str | None = None,
        proc_start: str = "Thu Dec 10 05:08:56 2026",
        version: str = "2.1.341",
        status: str = "idle",
        status_updated_at: int = 1796879497917,
        started_at: int = 1796879336546,
        name: str = "Codex 开局提 PR 原因",
        cwd: str = "/Users/alfheim",
        spare: bool = False,
        alive: bool = True,
        filename: str | None = None,
    ) -> Path:
        sid = session_id or f"{job_id}-8abe-40ed-8cf7-f192f278d275"
        record: dict[str, object] = {
            "pid": pid,
            "sessionId": sid,
            "cwd": cwd,
            "startedAt": started_at,
            "procStart": proc_start,
            "version": version,
            "kind": "bg",
            "name": name,
            "jobId": job_id,
            "status": status,
            "statusUpdatedAt": status_updated_at,
        }
        if spare:
            record["spare"] = True
        if alive:
            self.alive_pids.add(pid)
        return _write_json(self.sessions_dir / (filename or f"{pid}.json"), record)

    def add_attach(
        self,
        *,
        pid: int,
        gesture_id: str,
        started_at_ms: int = 1796879345090,
        proc_start: str = "Thu Dec 10 05:06:32 2026",
        surface: str = "fleet",
        tty: str = "",
        alive: bool = False,
        filename: str | None = None,
    ) -> Path:
        record = {
            "gestureId": gesture_id,
            "surface": surface,
            "startedAtEpochMs": started_at_ms,
            "pid": pid,
            "procStart": proc_start,
        }
        if alive:
            self.alive_pids.add(pid)
        if tty:
            self.pid_ttys[pid] = tty
        return _write_json(self.journal_dir / (filename or f"{gesture_id}.json"), record)

    def add_job_state(
        self,
        job_id: str,
        *,
        state: str = "done",
        session_id: str | None = None,
        name: str = "Codex 开局提 PR 原因",
        cwd: str = "/Users/alfheim",
        link_scan_path: str = "",
    ) -> Path:
        sid = session_id or f"{job_id}-8abe-40ed-8cf7-f192f278d275"
        record = {
            "state": state,
            "sessionId": sid,
            "name": name,
            "cwd": cwd,
            "linkScanPath": link_scan_path,
        }
        return _write_json(self.jobs_dir / job_id / "state.json", record)

    def write_roster(self, workers: dict[str, dict[str, object]]) -> Path:
        return _write_json(
            self.daemon_dir / "roster.json",
            {"proto": 1, "supervisorPid": 99999, "workers": workers},
        )


class ConfigAndWatchPathsTests(unittest.TestCase):
    def test_claude_config_dir_precedence(self) -> None:
        self.assertEqual(
            claude_config_dir({"CLAUDE_CONFIG_DIR": "/tmp/custom-claude", "HOME": "/tmp/h"}),
            Path("/tmp/custom-claude"),
        )
        self.assertEqual(
            claude_config_dir({"CLAUDE_CONFIG_DIR": "   ", "HOME": "/tmp/h"}),
            Path("/tmp/h/.claude"),
        )
        self.assertEqual(
            claude_config_dir({}, home="/tmp/explicit-home"),
            Path("/tmp/explicit-home/.claude"),
        )

    def test_watch_paths(self) -> None:
        sessions_dir, journal_dir = claude_bg_watch_paths({"CLAUDE_CONFIG_DIR": "/tmp/cc"})
        self.assertEqual(sessions_dir, Path("/tmp/cc/sessions"))
        self.assertEqual(journal_dir, Path("/tmp/cc/daemon/attach-journal"))

    def test_default_process_tty_normalization_and_errors(self) -> None:
        self.assertEqual(default_process_tty(0), "")
        self.assertEqual(default_process_tty(-5), "")
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["ps"], 0, stdout="  /dev/ttys128\n", stderr=""),
        ):
            self.assertEqual(default_process_tty(22636), "ttys128")
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["ps"], 0, stdout="??\n", stderr=""),
        ):
            self.assertEqual(default_process_tty(22636), "")
        with mock.patch("subprocess.run", side_effect=OSError("boom")):
            self.assertEqual(default_process_tty(22636), "")


class LoadSnapshotTests(unittest.TestCase):
    def test_loads_live_sessions_workers_attaches_and_excludes_spares(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.write_roster(
                {
                    "ae6bd05f": {
                        "pid": 26807,
                        "replPid": 26817,
                        "sessionId": "ae6bd05f-be83-4e13-a47b-184f2564a91d",
                        "cwd": "/Users/alfheim",
                        "dispatch": {"short": "ae6bd05f", "source": "spare"},
                    },
                    "5058f58b": {
                        "pid": 26811,
                        "replPid": 26906,
                        "sessionId": "5058f58b-8abe-40ed-8cf7-f192f278d275",
                        "cwd": "/Users/alfheim",
                        "dispatch": {
                            "short": "5058f58b",
                            "source": "park",
                            "seed": {"name": "Codex 开局提 PR 原因"},
                        },
                    },
                }
            )
            fx.add_interactive(
                pid=22636,
                tmux="0:@51.%197",
                parked_job_id="5058f58b",
                tty="/dev/ttys128",
            )
            # Dead interactive session should be ignored.
            fx.add_interactive(pid=22637, tmux="0:@51.%198", alive=False)
            # Live spare worker marked both in roster and session file.
            fx.add_bg_worker(pid=26817, job_id="ae6bd05f", name="ae6bd05f", spare=True)
            # Another spare worker marked only via session `spare: true`.
            fx.add_bg_worker(pid=26818, job_id="deadbeef", name="deadbeef", spare=True)
            # Live user worker + older duplicate for same jobId.
            fx.add_bg_worker(
                pid=26905,
                job_id="5058f58b",
                status="busy",
                status_updated_at=1796879400000,
                name="Old Snapshot",
            )
            fx.add_bg_worker(
                pid=26906,
                job_id="5058f58b",
                status="waiting",
                status_updated_at=1796879497917,
                name="Codex 开局提 PR 原因",
            )
            fx.add_job_state(
                "5058f58b",
                state="working",
                link_scan_path="/Users/alfheim/.claude/projects/-Users-alfheim/5058f58b-8abe-40ed-8cf7-f192f278d275.jsonl",
            )
            # Two attach entries for same PID -> keep newest startedAtEpochMs.
            fx.add_attach(pid=22636, gesture_id="g-old", started_at_ms=1796879300000)
            fx.add_attach(pid=22636, gesture_id="g-new", started_at_ms=1796879345090)
            # Dead PID attach entry -> ignored.
            fx.add_attach(pid=99998, gesture_id="g-dead", started_at_ms=1796879345099)
            # Corrupt JSON files -> ignored cleanly.
            (fx.sessions_dir / "broken.json").write_text("{not-json", encoding="utf-8")
            (fx.journal_dir / "broken.json").write_text("[]", encoding="utf-8")

            snap = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )

            self.assertEqual(snap.config_dir, fx.config_dir)
            self.assertEqual(set(snap.interactive_by_pid.keys()), {22636})
            self.assertEqual(snap.interactive_by_target["0:@51.%197"].pane_id, "%197")
            self.assertEqual(snap.interactive_by_pane["%197"].tty, "ttys128")
            self.assertEqual(snap.interactive_by_pane["%197"].parked_job_id, "5058f58b")
            self.assertEqual(snap.live_roster_worker_pids, {"5058f58b": 26906})

            # Spare workers excluded.
            self.assertIn("ae6bd05f", snap.spare_job_ids)
            self.assertIn("deadbeef", snap.spare_job_ids)
            self.assertEqual(set(snap.workers_by_job.keys()), {"5058f58b"})

            # Highest statusUpdatedAt wins and transcript_path enriched from state.json.
            w = snap.workers_by_job["5058f58b"]
            self.assertEqual(w.pid, 26906)
            self.assertEqual(w.status, "waiting")
            self.assertEqual(w.job_state, "working")
            self.assertTrue(w.transcript_path.endswith("5058f58b-8abe-40ed-8cf7-f192f278d275.jsonl"))
            self.assertEqual(snap.workers_by_session[w.session_id].pid, 26906)

            # Newest attach-journal wins; dead PID excluded.
            self.assertEqual(set(snap.attaches_by_pid.keys()), {22636})
            self.assertEqual(snap.attaches_by_pid[22636].gesture_id, "g-new")

    def test_proc_start_mismatch_rejects_reused_pid_attach_while_allowing_spacing_and_iso(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-proc-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(
                pid=1001,
                tmux="0:@1.%1",
                proc_start="Thu Dec  3 05:06:32 2026",
            )
            # Mismatched procStart (1 hour later -> recycled PID).
            fx.add_attach(
                pid=1001,
                gesture_id="g-stale",
                proc_start="Thu Dec  3 06:06:32 2026",
                started_at_ms=100,
            )
            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertNotIn(1001, snap.attaches_by_pid)

            # Matching procStart with normalized single space and UTC ISO-8601.
            fx.add_attach(
                pid=1001,
                gesture_id="g-match-space",
                proc_start="Thu Dec 3 05:06:32 2026",
                started_at_ms=200,
            )
            snap2 = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertEqual(snap2.attaches_by_pid[1001].gesture_id, "g-match-space")

            fx.add_attach(
                pid=1001,
                gesture_id="g-match-iso",
                proc_start="2026-12-03T05:06:32Z",
                started_at_ms=300,
            )
            snap3 = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertEqual(snap3.attaches_by_pid[1001].gesture_id, "g-match-iso")

            # UTC vs local ctime formatting of the same instant is tolerated.
            utc_dt = datetime(2026, 12, 3, 5, 6, 32, tzinfo=timezone.utc)
            local_ctime = utc_dt.astimezone().strftime("%a %b %d %H:%M:%S %Y")
            fx.add_attach(
                pid=1001,
                gesture_id="g-match-local",
                proc_start=local_ctime,
                started_at_ms=400,
            )
            snap4 = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertEqual(snap4.attaches_by_pid[1001].gesture_id, "g-match-local")

    def test_target_filter_scopes_interactive_only_and_keeps_workers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-filter-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=1001, tmux="0:@1.%1")
            fx.add_interactive(pid=1002, tmux="0:@1.%2")
            fx.add_bg_worker(pid=2001, job_id="5058f58b", name="Job B")

            snap = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                target_filter={"%1"},
            )
            self.assertEqual(set(snap.interactive_by_pane.keys()), {"%1"})
            self.assertEqual(set(snap.workers_by_job.keys()), {"5058f58b"})


class ExtractorsAndTitlesTests(unittest.TestCase):
    def test_extract_footer_job_id_strictly_below_prompt_closing_rule(self) -> None:
        pane = "\n".join(
            [
                "earlier output mentioning bg#11111111",
                *[f"body line {i}" for i in range(10)],
                "───────────────────────────── Task B ─",
                "❯ 请对比 bg#51f4254a",
                "──────────────────────────────────────",
                "  Kimi K3 [max] │ bg#5058F58B │ 4% ",
                "",
                "",
            ]
        )
        self.assertEqual(extract_footer_job_id(pane), "5058f58b")

        # Prompt input containing bg#<jobId> with NO marker in footer -> MUST return "".
        prompt_only = "\n".join(
            [
                "───────────────────────────── Codex 开局提 PR 原因 ─",
                "❯ 请对比 bg#51f4254a",
                "  继续分析 bg#deadbeef",
                "────────────────────────────────────────────────────",
                "  Kimi K3 [max] │ 41.2K/1M 4% │ ❄98% cold · 12m07s",
                "  aipane master │ 5h 97% 7d 79%",
            ]
        )
        self.assertEqual(extract_footer_job_id(prompt_only), "")

        # Arbitrary text or modal without `❯` + closing horizontal rule -> MUST return "".
        self.assertEqual(extract_footer_job_id("Allow command bg#5058f58b?\n[1] Yes"), "")
        self.assertEqual(extract_footer_job_id("❯ 请对比 bg#51f4254a\nno closing rule"), "")

        # ANSI escape sequences, CJK adjacency, and length/boundary validation in real footer region.
        def _footer(line: str) -> str:
            return f"❯ \n────────────────────────────────────\n{line}"

        self.assertEqual(extract_footer_job_id(_footer("\x1b[36m任务bg#abcdef12\x1b[0m")), "abcdef12")
        self.assertEqual(extract_footer_job_id(_footer("footer [bg#123456]")), "123456")
        self.assertEqual(extract_footer_job_id(_footer("footer bg#1234567890abcdef")), "1234567890abcdef")
        self.assertEqual(extract_footer_job_id(_footer("bg#12345")), "")
        self.assertEqual(extract_footer_job_id(_footer("bg#1234567890abcdef1")), "")
        self.assertEqual(extract_footer_job_id(_footer("mybg#5058f58b")), "")
        self.assertEqual(extract_footer_job_id(_footer("bg#5058f58bxyz")), "")

    def test_extract_divider_title_real_tui_and_edge_cases(self) -> None:
        real_capture = "\n".join(
            [
                "❯ 那你觉得，当前 aipane 项目，接下来要干啥？",
                "⏺ 看完了现状，我的判断是……",
                "",
                "───────────────────────────── Codex 开局提 PR 原因 ─",
                "❯\xa0",
                "────────────────────────────────────────────────────",
                "  Kimi K3 [max] │ 41.2K/1M 4% │ ❄98% cold · 12m07s",
                "  aipane master │ 5h 97% 7d 79%",
                "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
                "",
                "",
                "",
            ]
        )
        self.assertEqual(extract_divider_title(real_capture), "Codex 开局提 PR 原因")

        # Heavy box drawing, left-aligned, centered, ANSI colors.
        self.assertEqual(
            extract_divider_title("━━━━━━━━━━━━ Heavy Title ━━\n❯ \n━━━━━━━━━━━━"),
            "Heavy Title",
        )
        self.assertEqual(
            extract_divider_title("─ Left Title ──────────────────\n❯ "),
            "Left Title",
        )
        self.assertEqual(
            extract_divider_title("\x1b[2m────── \x1b[1mANSI Title\x1b[0m\x1b[2m ──────\x1b[0m\n❯ "),
            "ANSI Title",
        )

        # Untitled pure rule above `❯` MUST block stale scrollback divider from leaking.
        untitled_with_scrollback = "\n".join(
            [
                "────── Old Markdown Heading ──────",
                "some assistant response",
                "──────────────────────────────────",
                "❯ ",
                "──────────────────────────────────",
                "  footer",
            ]
        )
        self.assertEqual(extract_divider_title(untitled_with_scrollback), "")

        # Pure rule with internal whitespace or box chars ignored.
        self.assertEqual(extract_divider_title("──────────   ──────────\n❯ "), "")
        self.assertEqual(extract_divider_title("──── ┼ ────\n❯ "), "")

        # Fallback without `❯` picks last titled divider in bottom 15 lines.
        no_prompt = "\n".join(
            [
                "────── Stale Earlier ──────",
                *[f"line {i}" for i in range(16)],
                "────── Current Title ─",
                "  status footer",
            ]
        )
        self.assertEqual(extract_divider_title(no_prompt), "Current Title")

        # Titled divider > 15 lines up with no prompt -> ignored.
        too_old = "\n".join(["────── Way Too Old ─", *[f"line {i}" for i in range(18)]])
        self.assertEqual(extract_divider_title(too_old), "")

    def test_is_fleet_or_generic_title_and_prefix_stripping(self) -> None:
        self.assertEqual(strip_claude_title_prefix("✳ Codex 开局提 PR 原因"), "Codex 开局提 PR 原因")
        self.assertEqual(strip_claude_title_prefix("⠐ Fix auth bug"), "Fix auth bug")
        self.assertEqual(strip_claude_title_prefix("⠋Task B"), "Task B")

        for generic in (
            "",
            "   ",
            "✳",
            "⠋ ",
            "claude",
            "Claude Code",
            "✳ Claude Code",
            "2.1.341",
            "✳ 2.1.341",
            "claude 2.1.341",
            "claude agents",
            "2 awaiting input · claude agents",
            "✳ 0 running · claude agents",
            "Alfheim.local",
            "devbox.local",
            socket.gethostname(),
        ):
            self.assertTrue(is_fleet_or_generic_title(generic), f"Expected generic/fleet: {generic!r}")

        for real in (
            "Codex 开局提 PR 原因",
            "✳ Codex 开局提 PR 原因",
            "⠐ Investigate tmux stall",
            "Fix auth bug",
        ):
            self.assertFalse(is_fleet_or_generic_title(real), f"Expected real title: {real!r}")


class ResolvePaneBindingTests(unittest.TestCase):
    def test_a_to_fleet_to_b_ignores_stale_parked_job_id(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-switch-") as td:
            fx = _ClaudeFixture(Path(td))
            # Foreground pane started Task A (`aaaa1111`), so parkedJobId stays `aaaa1111`.
            fx.add_interactive(
                pid=22636,
                tmux="0:@51.%197",
                parked_job_id="aaaa1111",
                name="Task A",
                tty="/dev/ttys128",
            )
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Task A", status="idle")
            fx.add_bg_worker(pid=26902, job_id="bbbb2222", name="Task B", status="busy")

            # Step 1: Back in Fleet list -> NO attach-journal file.
            snap_fleet = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )

            def fail_capture(_pane_id: str) -> str:
                raise AssertionError("capture_pane MUST NOT be called when unattached")

            binding_fleet = resolve_pane_bg_binding(
                snap_fleet,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="2 awaiting input · claude agents",
                capture_pane=fail_capture,
            )
            self.assertIsNone(binding_fleet)

            # Step 2: Attach to Task B (`bbbb2222`) while parkedJobId STILL says `aaaa1111`.
            fx.add_attach(pid=22636, gesture_id="gesture-b", started_at_ms=1796879500000)
            snap_b = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            calls: list[str] = []

            def capture_b(pid_str: str) -> str:
                calls.append(pid_str)
                return "───────────────────── Task B ─\n❯\xa0\n──────────────────────────────"

            binding_b = resolve_pane_bg_binding(
                snap_b,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="2 awaiting input · claude agents",
                capture_pane=capture_b,
            )
            assert binding_b is not None
            self.assertEqual(calls, ["%197"])
            self.assertEqual(binding_b.job_id, "bbbb2222")
            self.assertEqual(binding_b.match_source, "divider_title")
            self.assertEqual(binding_b.gesture_id, "gesture-b")
            self.assertEqual(binding_b.fg_pid, 22636)
            assert binding_b.worker is not None
            self.assertEqual(binding_b.worker.pid, 26902)

    def test_direct_claude_attach_without_foreground_session_json(self) -> None:
        """Bug #1 regression: direct `claude attach` writes attach-journal without sessions/<fg_pid>.json."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-direct-") as td:
            fx = _ClaudeFixture(Path(td))
            # Deliberately NO fx.add_interactive(pid=30001, ...) — only bg worker + attach-journal!
            fx.add_bg_worker(pid=26906, job_id="5058f58b", name="Codex 开局提 PR 原因", status="idle")
            fx.add_attach(
                pid=30001,
                gesture_id="gesture-direct",
                proc_start="Thu Dec 10 05:10:00 2026",
                surface="cli",
                tty="/dev/ttys135",
                alive=True,
            )

            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertEqual(snap.interactive_by_pid, {})
            self.assertIn(30001, snap.attaches_by_pid)

            # find_pane_bg_attach finds (None, attach) via strict normalized TTY match.
            fg, attach = find_pane_bg_attach(
                snap,
                pane_id="%200",
                tmux_target="0:@51.%200",
                pane_tty="/dev/ttys135",
                process_tty_lookup=fx.process_tty,
            )
            self.assertIsNone(fg)
            assert attach is not None
            self.assertEqual(attach.pid, 30001)
            self.assertEqual(attach.gesture_id, "gesture-direct")

            # Mismatched TTY does not match direct attach.
            self.assertEqual(
                find_pane_bg_attach(
                    snap,
                    pane_id="%200",
                    tmux_target="0:@51.%200",
                    pane_tty="/dev/ttys999",
                    process_tty_lookup=fx.process_tty,
                ),
                (None, None),
            )

            # Full resolve_pane_bg_binding binds via divider_title with hostname pane_title.
            binding = resolve_pane_bg_binding(
                snap,
                pane_id="%200",
                tmux_target="0:@51.%200",
                pane_tty="/dev/ttys135",
                pane_title="Alfheim.local",
                capture_pane=lambda _: "───────────────────────────── Codex 开局提 PR 原因 ─\n❯\xa0\n──────────────",
                process_tty_lookup=fx.process_tty,
            )
            assert binding is not None
            self.assertEqual(binding.pane_id, "%200")
            self.assertEqual(binding.fg_pid, 30001)
            self.assertEqual(binding.fg_proc_start, "Thu Dec 10 05:10:00 2026")
            self.assertEqual(binding.gesture_id, "gesture-direct")
            self.assertEqual(binding.job_id, "5058f58b")
            self.assertEqual(binding.match_source, "divider_title")

            # Same-gesture modal continuity also works for direct attach without sessions/<fg_pid>.json!
            preserved = resolve_pane_bg_binding(
                snap,
                pane_id="%200",
                tmux_target="0:@51.%200",
                pane_tty="/dev/ttys135",
                pane_title="Alfheim.local",
                capture_pane=lambda _: "Allow Bash command?\n[1] Yes",
                previous_binding=binding,
                process_tty_lookup=fx.process_tty,
            )
            assert preserved is not None
            self.assertEqual(preserved.job_id, "5058f58b")
            self.assertEqual(preserved.match_source, "same_gesture")

    def test_prompt_input_bg_marker_does_not_hijack_binding(self) -> None:
        """Bug #2 regression: `❯ 请对比 bg#51f4254a` inside prompt input must NOT hijack 5058f58b."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-hijack-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", tty="/dev/ttys128")
            fx.add_attach(pid=22636, gesture_id="g-197")
            fx.add_bg_worker(pid=26906, job_id="5058f58b", name="Codex 开局提 PR 原因", status="idle")
            fx.add_bg_worker(pid=26907, job_id="51f4254a", name="其他任务", status="busy")
            fx.add_job_state("51f4254a", state="working", name="其他任务")

            snap = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            capture_with_prompt_marker = "\n".join(
                [
                    "───────────────────────────── Codex 开局提 PR 原因 ─",
                    "❯ 请对比 bg#51f4254a",
                    "────────────────────────────────────────────────────",
                    "  Kimi K3 [max] │ 41.2K/1M 4% │ ❄98% cold · 12m07s",
                    "  aipane master │ 5h 97% 7d 79%",
                ]
            )
            binding = resolve_pane_bg_binding(
                snap,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="Codex 开局提 PR 原因",
                capture_pane=lambda _: capture_with_prompt_marker,
            )
            assert binding is not None
            self.assertEqual(binding.job_id, "5058f58b")
            self.assertEqual(binding.match_source, "divider_title")

    def test_same_gesture_continuity_beats_stale_pane_title_during_modal(self) -> None:
        """Bug #3 regression: confirmed B stays bound when modal hides divider while pane_title is still A."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-modal-stale-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", tty="/dev/ttys128", parked_job_id="aaaa1111")
            fx.add_attach(pid=22636, gesture_id="gesture-b")
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Task A", status="idle")
            fx.add_bg_worker(pid=26902, job_id="bbbb2222", name="Task B", status="waiting")

            snap = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )

            # Tick 1: confirm B via divider even while pane_title still says Task A.
            confirmed_b = resolve_pane_bg_binding(
                snap,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="✳ Task A",
                capture_pane=lambda _: "───────────────────── Task B ─\n❯ \n──────────────────",
            )
            assert confirmed_b is not None
            self.assertEqual(confirmed_b.job_id, "bbbb2222")
            self.assertEqual(confirmed_b.match_source, "divider_title")

            # Tick 2: permission modal hides divider while pane_title is STILL stale "✳ Task A"
            # and gestureId is STILL "gesture-b" -> MUST stay bound to B, NOT flip to A!
            during_modal = resolve_pane_bg_binding(
                snap,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="✳ Task A",
                capture_pane=lambda _: "Allow running `git status`?\n  1. Yes\n  2. No",
                previous_binding=confirmed_b,
            )
            assert during_modal is not None
            self.assertEqual(during_modal.job_id, "bbbb2222")
            self.assertEqual(during_modal.match_source, "same_gesture")

    def test_multi_tmux_server_collision_and_cross_server_pane_isolation(self) -> None:
        """Bugs #5 & #6 regression: two tmux servers sharing 0:@0.%0 and cross-server %197."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-multi-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Server One Job", status="busy")
            fx.add_bg_worker(pid=26902, job_id="bbbb2222", name="Server Two Job", status="waiting")

            # (a) Two tmux servers BOTH have `0:@0.%0` on different TTYs (`ttys001` vs `ttys002`).
            fx.add_interactive(
                pid=1001,
                tmux="0:@0.%0",
                status_updated_at=1000,
                tty="/dev/ttys001",
            )
            fx.add_interactive(
                pid=1002,
                tmux="0:@0.%0",
                status_updated_at=2000,
                tty="/dev/ttys002",
            )
            fx.add_attach(pid=1001, gesture_id="g-s1", started_at_ms=1000)
            fx.add_attach(pid=1002, gesture_id="g-s2", started_at_ms=2000)

            # (b) Another server has `other:@9.%197` on `ttys009` (attached).
            fx.add_interactive(
                pid=1009,
                tmux="other:@9.%197",
                status_updated_at=3000,
                tty="/dev/ttys009",
            )
            fx.add_attach(pid=1009, gesture_id="g-other", started_at_ms=3000)

            # Load without pre-populating TTY to verify lazy process_tty_lookup + candidate preservation.
            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertEqual(len(snap.interactive_candidates_by_target["0:@0.%0"]), 2)

            b1 = resolve_pane_bg_binding(
                snap,
                pane_id="%0",
                tmux_target="0:@0.%0",
                pane_tty="/dev/ttys001",
                capture_pane=lambda _: "────────── Server One Job ─\n❯ \n──────────",
                process_tty_lookup=fx.process_tty,
            )
            b2 = resolve_pane_bg_binding(
                snap,
                pane_id="%0",
                tmux_target="0:@0.%0",
                pane_tty="/dev/ttys002",
                capture_pane=lambda _: "────────── Server Two Job ─\n❯ \n──────────",
                process_tty_lookup=fx.process_tty,
            )
            assert b1 is not None and b2 is not None
            self.assertEqual((b1.fg_pid, b1.gesture_id, b1.job_id), (1001, "g-s1", "aaaa1111"))
            self.assertEqual((b2.fg_pid, b2.gesture_id, b2.job_id), (1002, "g-s2", "bbbb2222"))

            # Empty TTY returned by lookup when pane_tty is provided MUST strictly reject.
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap,
                    pane_id="%0",
                    tmux_target="0:@0.%0",
                    pane_tty="/dev/ttys001",
                    capture_pane=lambda _: (_ for _ in ()).throw(AssertionError("no capture on empty tty")),
                    process_tty_lookup=lambda _pid: "",
                )
            )

            # Server A's `0:@51.%197` MUST NOT cross-match Server B's `other:@9.%197`
            # (neither with pane_tty nor without pane_tty!).
            for test_tty in ("/dev/ttys051", ""):
                self.assertIsNone(
                    resolve_pane_bg_binding(
                        snap,
                        pane_id="%197",
                        tmux_target="0:@51.%197",
                        pane_tty=test_tty,
                        pane_title="Server Two Job",
                        capture_pane=lambda _: (_ for _ in ()).throw(AssertionError("no cross-server capture")),
                        process_tty_lookup=fx.process_tty,
                    )
                )

    def test_moved_pane_window_and_renamed_session_preserve_bg_attachment_with_strict_tty(self) -> None:
        """R2-#4 regression: join-pane/break-pane/rename-session keeps bg attach via pane_id + strict TTY."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-move-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", tty="/dev/ttys128")
            fx.add_attach(pid=22636, gesture_id="g-move")
            fx.add_bg_worker(pid=26906, job_id="5058f58b", name="Codex 开局提 PR 原因", status="busy")

            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            capture_b = lambda _: "───────────────────────────── Codex 开局提 PR 原因 ─\n❯ \n──────────────"

            # Moved to another window (`0:@66.%197`) and renamed session (`work:@66.%197`), same TTY.
            for moved_target in ("0:@66.%197", "work:@66.%197"):
                fg, attach = find_pane_bg_attach(
                    snap,
                    pane_id="%197",
                    tmux_target=moved_target,
                    pane_tty="/dev/ttys128",
                    process_tty_lookup=fx.process_tty,
                )
                assert fg is not None and attach is not None
                self.assertEqual(fg.pid, 22636)
                self.assertEqual(attach.gesture_id, "g-move")

                binding = resolve_pane_bg_binding(
                    snap,
                    pane_id="%197",
                    tmux_target=moved_target,
                    pane_tty="/dev/ttys128",
                    pane_title="Alfheim.local",
                    capture_pane=capture_b,
                    process_tty_lookup=fx.process_tty,
                )
                assert binding is not None
                self.assertEqual(binding.job_id, "5058f58b")
                self.assertEqual(binding.match_source, "divider_title")

            # Another tmux server's `%197` on a different TTY (`/dev/ttys999`) is STILL rejected.
            self.assertEqual(
                find_pane_bg_attach(
                    snap,
                    pane_id="%197",
                    tmux_target="0:@66.%197",
                    pane_tty="/dev/ttys999",
                    process_tty_lookup=fx.process_tty,
                ),
                (None, None),
            )
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap,
                    pane_id="%197",
                    tmux_target="0:@66.%197",
                    pane_tty="/dev/ttys999",
                    capture_pane=lambda _: (_ for _ in ()).throw(AssertionError("no cross-server capture")),
                    process_tty_lookup=fx.process_tty,
                )
            )

    def test_duplicate_named_workers_unreadable_b_does_not_make_a_fake_unique_match(self) -> None:
        """R2-#2 regression: transient unreadable JSON for B keeps duplicate-title ambiguity -> preserves B."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-dup-unreadable-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", tty="/dev/ttys128")
            fx.add_attach(pid=22636, gesture_id="g-b")

            # Worker A (idle, readable) and Worker B (live replPid in roster, JSON transiently unreadable)
            # BOTH share the same name `"Shared Task"`.
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Shared Task", status="idle")
            fx.alive_pids.add(26902)
            fx.write_roster(
                {
                    "aaaa1111": {
                        "pid": 26801,
                        "replPid": 26901,
                        "sessionId": "aaaa1111-8abe-40ed-8cf7-f192f278d275",
                        "cwd": "/Users/alfheim",
                        "dispatch": {"short": "aaaa1111", "source": "park", "seed": {"name": "Shared Task"}},
                    },
                    "bbbb2222": {
                        "pid": 26802,
                        "replPid": 26902,
                        "sessionId": "bbbb2222-8abe-40ed-8cf7-f192f278d275",
                        "cwd": "/Users/alfheim",
                        "dispatch": {"short": "bbbb2222", "source": "park", "seed": {"name": ""}},
                    },
                }
            )
            # B's name lives in state.json (simulating auto-naming after spawn), while sessions/26902.json is mid-write.
            fx.add_job_state("bbbb2222", state="working", name="Shared Task")
            (fx.sessions_dir / "26902.json").write_text("", encoding="utf-8")

            snap = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            self.assertEqual(set(snap.workers_by_job.keys()), {"aaaa1111"})
            self.assertEqual(snap.live_roster_worker_pids.get("bbbb2222"), 26902)

            prev_b = ClaudeBgBinding(
                pane_id="%197",
                fg_pid=22636,
                fg_proc_start="Thu Dec 10 05:06:32 2026",
                gesture_id="g-b",
                job_id="bbbb2222",
                match_source="footer_marker",
                worker=None,
                session_id="bbbb2222-8abe-40ed-8cf7-f192f278d275",
                transcript_path="",
                name="Shared Task",
                cwd="/Users/alfheim",
            )
            binding = resolve_pane_bg_binding(
                snap,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="✳ Shared Task",
                capture_pane=lambda _: "───────────────────── Shared Task ─\n❯ \n──────────────",
                previous_binding=prev_b,
            )
            assert binding is not None
            self.assertEqual(binding.job_id, "bbbb2222")
            self.assertEqual(binding.match_source, "same_gesture")

            # On a NEW gesture without same_gesture, ambiguity must return None (never falsely bind A).
            fx.add_attach(pid=22636, gesture_id="g-new", started_at_ms=1796879999999)
            snap_new = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap_new,
                    pane_id="%197",
                    tmux_target="0:@51.%197",
                    pane_tty="/dev/ttys128",
                    pane_title="✳ Shared Task",
                    capture_pane=lambda _: "───────────────────── Shared Task ─\n❯ \n──────────────",
                    previous_binding=prev_b,
                )
            )

    def test_new_gesture_modal_does_not_rebind_to_previous_job_via_stale_pane_title(self) -> None:
        """R2-#3 regression: switching g1(A) -> g2(B) while modal hides divider and pane_title is still A."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-stale-title-newg-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", tty="/dev/ttys128")
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Task A", status="idle")
            fx.add_bg_worker(pid=26902, job_id="bbbb2222", name="Task B", status="waiting")
            fx.add_attach(pid=22636, gesture_id="g1", started_at_ms=1000)

            snap1 = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            prev_a = resolve_pane_bg_binding(
                snap1,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="✳ Task A",
                capture_pane=lambda _: "───────────────────── Task A ─\n❯ \n──────────────",
            )
            assert prev_a is not None
            self.assertEqual(prev_a.job_id, "aaaa1111")

            # Switch to B (`g2`): modal covers divider/footer while pane_title is STILL stale `"✳ Task A"`.
            fx.add_attach(pid=22636, gesture_id="g2", started_at_ms=2000)
            snap2 = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap2,
                    pane_id="%197",
                    tmux_target="0:@51.%197",
                    pane_tty="/dev/ttys128",
                    pane_title="✳ Task A",
                    capture_pane=lambda _: "Allow Bash tool?\n  [1] Yes\n  [2] No",
                    previous_binding=prev_a,
                )
            )

            # Once pane_title actually updates to `"✳ Task B"` (different from previous job A), P4 can bind B.
            bound_b = resolve_pane_bg_binding(
                snap2,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="✳ Task B",
                capture_pane=lambda _: "Allow Bash tool?\n  [1] Yes\n  [2] No",
                previous_binding=prev_a,
            )
            assert bound_b is not None
            self.assertEqual(bound_b.job_id, "bbbb2222")
            self.assertEqual(bound_b.match_source, "pane_title")

            # R3-#1 support: a minimal `claude_bg_prior` dict (WITHOUT `fg_pid`) persisted
            # across consecutive reconcile ticks still rejects stale `pane_title == A` on Tick 2+,
            # and never triggers `same_gesture` (since `fg_pid` is absent/0).
            prior_dict = {"job_id": "aaaa1111", "name": "Task A", "gesture_id": "g1"}
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap2,
                    pane_id="%197",
                    tmux_target="0:@51.%197",
                    pane_tty="/dev/ttys128",
                    pane_title="✳ Task A",
                    capture_pane=lambda _: "Allow Bash tool?\n  [1] Yes\n  [2] No",
                    previous_binding=prior_dict,
                )
            )
            # Even if gesture_id matched, a prior dict lacking `fg_pid` must NOT trigger `same_gesture`.
            prior_same_g_no_pid = {"job_id": "aaaa1111", "name": "Task A", "gesture_id": "g2"}
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap2,
                    pane_id="%197",
                    tmux_target="0:@51.%197",
                    pane_tty="/dev/ttys128",
                    pane_title="Alfheim.local",
                    capture_pane=lambda _: "Allow Bash tool?\n  [1] Yes\n  [2] No",
                    previous_binding=prior_same_g_no_pid,
                )
            )

    def test_same_gesture_beats_divider_title_when_duplicate_named_b_exits(self) -> None:
        """R3-#2 regression: confirmed B on g1 stays bound via same_gesture after B exits, even if peer A shares name."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-r3-sameg-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", tty="/dev/ttys128")
            fx.add_attach(pid=22636, gesture_id="g1")
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Shared Task", status="busy")
            fx.add_bg_worker(pid=26902, job_id="bbbb2222", name="Shared Task", status="busy")
            fx.add_job_state("bbbb2222", state="done", name="Shared Task", cwd="/tmp/job-b")

            snap1 = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            confirmed_b = resolve_pane_bg_binding(
                snap1,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                capture_pane=lambda _: (
                    "───────────────────── Shared Task ─\n"
                    "❯ \n"
                    "───────────────────────────────────\n"
                    "  status │ bg#bbbb2222"
                ),
            )
            assert confirmed_b is not None
            self.assertEqual(confirmed_b.job_id, "bbbb2222")
            self.assertEqual(confirmed_b.match_source, "footer_marker")

            # B exits (`26902` dies) while A (`26901`) is still alive with the same name
            # and divider still renders `"Shared Task"` without a footer marker.
            fx.alive_pids.discard(26902)
            snap2 = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )
            self.assertEqual(set(snap2.workers_by_job.keys()), {"aaaa1111"})

            stayed_b = resolve_pane_bg_binding(
                snap2,
                pane_id="%197",
                tmux_target="0:@51.%197",
                pane_tty="/dev/ttys128",
                pane_title="✳ Shared Task",
                capture_pane=lambda _: "───────────────────── Shared Task ─\n❯ \n──────────────",
                previous_binding=confirmed_b,
            )
            assert stayed_b is not None
            self.assertEqual(stayed_b.job_id, "bbbb2222")
            self.assertEqual(stayed_b.match_source, "same_gesture")
            self.assertIsNone(stayed_b.worker)

    def test_tty_mismatch_and_proc_start_mismatch_skip_capture(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-guards-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=30001, tmux="0:@1.%1", tty="/dev/ttys100")
            fx.add_bg_worker(pid=26906, job_id="5058f58b", name="Task B")
            fx.add_attach(pid=30001, gesture_id="g1")
            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            def fail_capture(_pane_id: str) -> str:
                raise AssertionError("capture_pane should not run on TTY mismatch")

            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap,
                    pane_id="%1",
                    tmux_target="0:@1.%1",
                    pane_tty="/dev/ttys999",
                    capture_pane=fail_capture,
                    process_tty_lookup=fx.process_tty,
                )
            )

            # Construct snapshot manually with mismatched proc_start between fg and attach.
            bad_attach = ClaudeAttachEntry(
                pid=30001,
                proc_start="Thu Dec 10 09:00:00 2026",
                gesture_id="g1",
                started_at_ms=1,
                surface="fleet",
                path=Path("/tmp/g1.json"),
            )
            bad_snap = ClaudeBgSnapshot(
                config_dir=snap.config_dir,
                interactive_by_target=snap.interactive_by_target,
                interactive_by_pane=snap.interactive_by_pane,
                interactive_by_pid=snap.interactive_by_pid,
                workers_by_job=snap.workers_by_job,
                workers_by_session=snap.workers_by_session,
                attaches_by_pid={30001: bad_attach},
                spare_job_ids=snap.spare_job_ids,
            )
            self.assertIsNone(
                resolve_pane_bg_binding(
                    bad_snap,
                    pane_id="%1",
                    tmux_target="0:@1.%1",
                    capture_pane=fail_capture,
                )
            )

    def test_priority_1_footer_marker_disambiguates_duplicate_titles_and_supports_exited_job(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-p1-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=1001, tmux="0:@1.%1")
            fx.add_attach(pid=1001, gesture_id="g1")
            # Two workers with IDENTICAL titles + one spare + one exited job with state.json.
            fx.add_bg_worker(pid=2001, job_id="aaaa1111", name="Duplicate Title")
            fx.add_bg_worker(pid=2002, job_id="bbbb2222", name="Duplicate Title")
            fx.add_bg_worker(pid=2003, job_id="ae6bd05f", name="Spare", spare=True)
            fx.add_job_state(
                "cccc3333",
                state="done",
                name="Finished Job",
                cwd="/Users/alfheim/proj",
                link_scan_path="/tmp/cccc3333.jsonl",
            )
            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            # Footer marker below `❯` closing rule picks bbbb2222 unambiguously despite duplicate titles.
            binding = resolve_pane_bg_binding(
                snap,
                pane_id="%1",
                tmux_target="0:@1.%1",
                capture_pane=lambda _: (
                    "──── Duplicate Title ─\n"
                    "❯ \n"
                    "──────────────────────\n"
                    "  model │ bg#BBBB2222"
                ),
            )
            assert binding is not None
            self.assertEqual(binding.job_id, "bbbb2222")
            self.assertEqual(binding.match_source, "footer_marker")

            # Footer marker for exited job with state.json binds with worker=None.
            binding_exited = resolve_pane_bg_binding(
                snap,
                pane_id="%1",
                tmux_target="0:@1.%1",
                capture_pane=lambda _: "❯ \n──────────────────────\n  model │ bg#cccc3333",
            )
            assert binding_exited is not None
            self.assertEqual(binding_exited.job_id, "cccc3333")
            self.assertEqual(binding_exited.match_source, "footer_marker")
            self.assertIsNone(binding_exited.worker)
            self.assertEqual(binding_exited.name, "Finished Job")
            self.assertEqual(binding_exited.transcript_path, "/tmp/cccc3333.jsonl")

            # Footer marker pointing to spare worker is rejected.
            binding_spare = resolve_pane_bg_binding(
                snap,
                pane_id="%1",
                tmux_target="0:@1.%1",
                capture_pane=lambda _: "❯ \n──────────────────────\n  model │ bg#ae6bd05f",
            )
            self.assertIsNone(binding_spare)

    def test_priority_4_pane_title_and_truncated_divider(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-p4title-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=1001, tmux="0:@1.%1")
            fx.add_attach(pid=1001, gesture_id="g1")
            fx.add_bg_worker(pid=2001, job_id="5058f58b", name="Codex 开局提 PR 原因")
            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            # No capture_pane and no previous_binding -> Priority 4 strips spinner/star prefix and matches.
            b_star = resolve_pane_bg_binding(
                snap,
                pane_id="%1",
                tmux_target="0:@1.%1",
                pane_title="✳ Codex 开局提 PR 原因",
            )
            assert b_star is not None
            self.assertEqual(b_star.job_id, "5058f58b")
            self.assertEqual(b_star.match_source, "pane_title")

            b_braille = resolve_pane_bg_binding(
                snap,
                pane_id="%1",
                tmux_target="0:@1.%1",
                pane_title="⠐ Codex 开局提 PR 原因",
            )
            assert b_braille is not None
            self.assertEqual(b_braille.match_source, "pane_title")

            # Narrow pane ellipsis truncation in divider still matches uniquely via Priority 2.
            b_trunc = resolve_pane_bg_binding(
                snap,
                pane_id="%1",
                tmux_target="0:@1.%1",
                pane_title="Alfheim.local",
                capture_pane=lambda _: "───── Codex 开局提 PR 原… ─\n❯ ",
            )
            assert b_trunc is not None
            self.assertEqual(b_trunc.job_id, "5058f58b")
            self.assertEqual(b_trunc.match_source, "divider_title")

    def test_same_gesture_modal_and_new_gesture_ambiguity_clearing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-p3-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=1001, tmux="0:@1.%1", parked_job_id="aaaa1111")
            fx.add_bg_worker(pid=2001, job_id="aaaa1111", name="Shared Name")
            fx.add_bg_worker(pid=2002, job_id="bbbb2222", name="Shared Name")
            fx.add_attach(pid=1001, gesture_id="gesture-1", started_at_ms=1000)
            snap1 = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            # Initial binding established via footer marker on gesture-1.
            initial = resolve_pane_bg_binding(
                snap1,
                pane_id="%1",
                tmux_target="0:@1.%1",
                capture_pane=lambda _: "❯ \n──────────────────\n  status │ bg#bbbb2222",
            )
            assert initial is not None
            self.assertEqual(initial.job_id, "bbbb2222")

            # Modal dialog hides footer & divider while gesture-1 is still active -> preserved!
            modal_capture = lambda _: "Allow Bash command?\n  [1] Yes\n  [2] No"
            preserved_obj = resolve_pane_bg_binding(
                snap1,
                pane_id="%1",
                tmux_target="0:@1.%1",
                pane_title="Alfheim.local",
                capture_pane=modal_capture,
                previous_binding=initial,
            )
            assert preserved_obj is not None
            self.assertEqual(preserved_obj.job_id, "bbbb2222")
            self.assertEqual(preserved_obj.match_source, "same_gesture")

            # Also works when previous_binding is passed as a serialized dict.
            preserved_dict = resolve_pane_bg_binding(
                snap1,
                pane_id="%1",
                tmux_target="0:@1.%1",
                pane_title="Alfheim.local",
                capture_pane=modal_capture,
                previous_binding=initial.as_dict(),
            )
            assert preserved_dict is not None
            self.assertEqual(preserved_dict.job_id, "bbbb2222")
            self.assertEqual(preserved_dict.match_source, "same_gesture")

            # Switch to NEW gesture-2 with ambiguous divider title -> MUST clear (return None)!
            fx.add_attach(pid=1001, gesture_id="gesture-2", started_at_ms=2000)
            snap2 = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            cleared = resolve_pane_bg_binding(
                snap2,
                pane_id="%1",
                tmux_target="0:@1.%1",
                pane_title="Shared Name",
                capture_pane=lambda _: "────── Shared Name ─\n❯ ",
                previous_binding=initial,
            )
            self.assertIsNone(cleared)

    def test_no_single_worker_guessing_and_no_stale_pane_title_on_ambiguous_divider(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-noguess-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=1001, tmux="0:@1.%1", parked_job_id="5058f58b")
            fx.add_bg_worker(pid=2001, job_id="5058f58b", name="Only Worker")
            fx.add_attach(pid=1001, gesture_id="gesture-only")
            snap_one = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            # Even with ONLY 1 worker and parkedJobId matching it, insufficient evidence -> None!
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap_one,
                    pane_id="%1",
                    tmux_target="0:@1.%1",
                    pane_title="Alfheim.local",
                    capture_pane=lambda _: "──────────────────────────────\n❯ ",
                )
            )

            # Ambiguous divider for 2 workers must NOT let stale pane_title pick the 3rd worker.
            fx.add_bg_worker(pid=2002, job_id="dup11111", name="Ambiguous")
            fx.add_bg_worker(pid=2003, job_id="dup22222", name="Ambiguous")
            snap_three = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertIsNone(
                resolve_pane_bg_binding(
                    snap_three,
                    pane_id="%1",
                    tmux_target="0:@1.%1",
                    pane_title="Only Worker",
                    capture_pane=lambda _: "────────── Ambiguous ─\n❯ ",
                )
            )


class ResolveBgJobStateTests(unittest.TestCase):
    def test_live_worker_statuses_and_blocked_state_never_waiting(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-state-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_bg_worker(pid=2001, job_id="busy1111", status="busy", status_updated_at=101)
            fx.add_bg_worker(pid=2002, job_id="wait2222", status="waiting", status_updated_at=202)
            # Brand-new job before first prompt: state.json has `blocked`, worker has `idle`.
            fx.add_bg_worker(pid=2003, job_id="idle3333", status="idle", status_updated_at=303)
            fx.add_job_state("idle3333", state="blocked")
            fx.add_bg_worker(pid=2004, job_id="weird444", status="paused", status_updated_at=404)
            fx.add_bg_worker(pid=2005, job_id="ae6bd05f", status="busy", spare=True)

            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            def fail_cli(_job_id: str) -> object:
                raise AssertionError("cli_fallback MUST NOT run for live workers")

            self.assertEqual(
                resolve_bg_job_state(snap, "busy1111", cli_fallback=fail_cli),
                ClaudeBgState("busy", False, "claude_bg_busy", "busy1111", 2001, 101),
            )
            self.assertEqual(
                resolve_bg_job_state(snap, "wait2222", cli_fallback=fail_cli),
                ClaudeBgState("busy", True, "claude_bg_waiting", "wait2222", 2002, 202),
            )
            # CRITICAL: `state == "blocked"` + `status == "idle"` MUST NOT be waiting!
            self.assertEqual(snap.workers_by_job["idle3333"].job_state, "blocked")
            self.assertEqual(
                resolve_bg_job_state(snap, "idle3333", cli_fallback=fail_cli),
                ClaudeBgState("idle", False, "claude_bg_idle", "idle3333", 2003, 303),
            )
            self.assertEqual(
                resolve_bg_job_state(snap, "weird444", cli_fallback=fail_cli),
                ClaudeBgState("unknown", False, "claude_bg_unknown_status", "weird444", 2004, 404),
            )
            self.assertEqual(
                resolve_bg_job_state(snap, "ae6bd05f", cli_fallback=fail_cli),
                ClaudeBgState("unknown", False, "claude_bg_spare_job", "ae6bd05f", None, 0),
            )

    def test_transient_unreadable_worker_json_with_live_pid_returns_unknown_not_idle(self) -> None:
        """Bug #4 regression: live worker with transiently corrupt sessions/<pid>.json must NOT return idle."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-unreadable-") as td:
            fx = _ClaudeFixture(Path(td))
            # (a1) Live replPid in roster.json, sessions/26906.json transiently truncated/corrupt.
            fx.alive_pids.add(26906)
            fx.write_roster(
                {
                    "5058f58b": {
                        "pid": 26811,
                        "replPid": 26906,
                        "sessionId": "5058f58b-8abe-40ed-8cf7-f192f278d275",
                        "cwd": "/Users/alfheim",
                        "dispatch": {"short": "5058f58b", "source": "park"},
                    }
                }
            )
            fx.sessions_dir.mkdir(parents=True, exist_ok=True)
            (fx.sessions_dir / "26906.json").write_text('{"pid": 26906, "status":', encoding="utf-8")
            fx.add_job_state("5058f58b", state="working")

            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertNotIn("5058f58b", snap.workers_by_job)
            self.assertEqual(snap.live_roster_worker_pids.get("5058f58b"), 26906)
            self.assertEqual(
                resolve_bg_job_state(snap, "5058f58b"),
                ClaudeBgState("unknown", False, "claude_bg_worker_unreadable", "5058f58b", 26906, 0),
            )

            # R2-#1 regression: cli_fallback returning `state="done"` WITHOUT `pid`/`status`
            # while `live_pid` IS alive MUST NOT override to `idle / claude_bg_worker_exited`!
            self.assertEqual(
                resolve_bg_job_state(
                    snap,
                    "5058f58b",
                    cli_fallback=lambda _jid: json.dumps(
                        [{"id": "5058f58b", "kind": "background", "state": "done"}]
                    ),
                ),
                ClaudeBgState("unknown", False, "claude_bg_worker_unreadable", "5058f58b", 26906, 0),
            )

            # If cli_fallback DOES report a live pid + concrete status, accept it.
            self.assertEqual(
                resolve_bg_job_state(
                    snap,
                    "5058f58b",
                    cli_fallback=lambda _jid: [
                        {
                            "id": "5058f58b",
                            "kind": "background",
                            "pid": 26906,
                            "status": "busy",
                            "statusUpdatedAt": 1796879900000,
                        }
                    ],
                ),
                ClaudeBgState("busy", False, "claude_bg_busy", "5058f58b", 26906, 1796879900000),
            )

            # (a2) Even without roster.json, expected_worker_pid still alive -> unknown (not idle).
            fx.alive_pids.add(26999)
            fx.add_job_state("7777aaaa", state="working")
            self.assertEqual(
                resolve_bg_job_state(
                    snap,
                    "7777aaaa",
                    expected_worker_pid=26999,
                    process_exists=fx.process_exists,
                ),
                ClaudeBgState("unknown", False, "claude_bg_worker_unreadable", "7777aaaa", 26999, 0),
            )

            # (b) Worker PID dead + stale state.json "working" -> idle (claude_bg_worker_exited).
            fx.add_job_state("51f4254a", state="working")
            self.assertEqual(
                resolve_bg_job_state(
                    snap,
                    "51f4254a",
                    expected_worker_pid=99999,
                    process_exists=fx.process_exists,
                ),
                ClaudeBgState("idle", False, "claude_bg_worker_exited", "51f4254a", None, 0),
            )

    def test_roster_live_repl_pid_beats_stale_older_alive_worker_json(self) -> None:
        """R3-#3 regression: roster replPid (unreadable JSON) overrides stale older alive worker PID."""
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-r3-rosterpid-") as td:
            fx = _ClaudeFixture(Path(td))
            # Older leftover alive worker PID 26905 still has readable "idle" JSON.
            fx.add_bg_worker(pid=26905, job_id="5058f58b", status="idle", status_updated_at=1000)
            # Roster already points to newer alive replPid 26906 whose JSON is transiently unreadable.
            fx.alive_pids.add(26906)
            fx.write_roster(
                {
                    "5058f58b": {
                        "pid": 26811,
                        "replPid": 26906,
                        "sessionId": "5058f58b-8abe-40ed-8cf7-f192f278d275",
                        "cwd": "/Users/alfheim",
                        "dispatch": {"short": "5058f58b", "source": "park"},
                    }
                }
            )
            (fx.sessions_dir / "26906.json").write_text("{truncated", encoding="utf-8")

            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            self.assertEqual(snap.workers_by_job["5058f58b"].pid, 26905)
            self.assertEqual(snap.live_roster_worker_pids["5058f58b"], 26906)
            self.assertEqual(
                resolve_bg_job_state(snap, "5058f58b"),
                ClaudeBgState("unknown", False, "claude_bg_worker_unreadable", "5058f58b", 26906, 0),
            )

    def test_dead_worker_terminal_states_and_cli_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-dead-") as td:
            fx = _ClaudeFixture(Path(td))
            for idx, st in enumerate(("done", "failed", "stopped", "cancelled", "blocked", "working")):
                jid = f"dead000{idx}"
                fx.add_bg_worker(pid=3000 + idx, job_id=jid, status="busy", alive=False)
                fx.add_job_state(jid, state=st)

            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
            for idx in range(6):
                jid = f"dead000{idx}"
                res = resolve_bg_job_state(snap, jid)
                self.assertEqual(
                    res,
                    ClaudeBgState("idle", False, "claude_bg_worker_exited", jid, None, 0),
                )

            # Injectable cli_fallback returning JSON array like `claude agents --json --all`.
            cli_calls: list[str] = []

            def cli_returns_terminal(job_id: str) -> str:
                cli_calls.append(job_id)
                return json.dumps(
                    [
                        {"id": "dead0000", "kind": "background", "state": "failed"},
                        {"id": "dead0004", "kind": "background", "state": "blocked"},
                    ]
                )

            self.assertEqual(
                resolve_bg_job_state(snap, "dead0000", cli_fallback=cli_returns_terminal),
                ClaudeBgState("idle", False, "claude_bg_worker_exited", "dead0000", None, 0),
            )
            # Even from cli_fallback, `state == "blocked"` without live pid never becomes waiting.
            self.assertEqual(
                resolve_bg_job_state(snap, "dead0004", cli_fallback=cli_returns_terminal),
                ClaudeBgState("idle", False, "claude_bg_worker_exited", "dead0004", None, 0),
            )
            self.assertEqual(cli_calls, ["dead0000", "dead0004"])

            # Injectable cli_fallback reporting a live pid + waiting status.
            live_res = resolve_bg_job_state(
                snap,
                "dead0005",
                cli_fallback=lambda: [
                    {
                        "id": "dead0005",
                        "kind": "background",
                        "pid": 45678,
                        "status": "waiting",
                        "statusUpdatedAt": 999999,
                    }
                ],
            )
            self.assertEqual(
                live_res,
                ClaudeBgState("busy", True, "claude_bg_waiting", "dead0005", 45678, 999999),
            )

            # cli_fallback raising subprocess error falls back safely to exited state.
            def broken_cli(_job_id: str) -> str:
                raise subprocess.TimeoutExpired(cmd=["claude"], timeout=2)

            self.assertEqual(
                resolve_bg_job_state(snap, "dead0000", cli_fallback=broken_cli),
                ClaudeBgState("idle", False, "claude_bg_worker_exited", "dead0000", None, 0),
            )


class JobIdFromHookTests(unittest.TestCase):
    def test_job_dir_session_id_hex_prefix_and_spare_exclusion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-hook-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.write_roster(
                {
                    "ae6bd05f": {
                        "sessionId": "ae6bd05f-be83-4e13-a47b-184f2564a91d",
                        "dispatch": {"short": "ae6bd05f", "source": "spare"},
                    }
                }
            )
            fx.add_bg_worker(
                pid=26906,
                job_id="5058f58b",
                session_id="5058f58b-8abe-40ed-8cf7-f192f278d275",
            )
            fx.add_bg_worker(
                pid=26817,
                job_id="ae6bd05f",
                session_id="ae6bd05f-be83-4e13-a47b-184f2564a91d",
                spare=True,
            )
            # Create job dir for an exited job and for a spare job.
            fx.add_job_state("51f4254a", state="done")
            (fx.jobs_dir / "ae6bd05f" / "tmp").mkdir(parents=True, exist_ok=True)
            snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)

            # 1. CLAUDE_JOB_DIR basename wins (including trailing slash).
            self.assertEqual(
                job_id_from_hook(
                    {"session_id": "unrelated"},
                    environment={**fx.env, "CLAUDE_JOB_DIR": f"{fx.jobs_dir}/5058f58b/"},
                    snapshot=snap,
                ),
                "5058f58b",
            )

            # 2. CLAUDE_JOB_DIR pointing to spare worker -> empty string (never falls through).
            self.assertEqual(
                job_id_from_hook(
                    {"session_id": "5058f58b-8abe-40ed-8cf7-f192f278d275"},
                    environment={**fx.env, "CLAUDE_JOB_DIR": f"{fx.jobs_dir}/ae6bd05f"},
                    snapshot=snap,
                ),
                "",
            )

            # 3. session_id matched against snapshot.workers_by_session.
            self.assertEqual(
                job_id_from_hook(
                    {"session_id": "5058f58b-8abe-40ed-8cf7-f192f278d275"},
                    environment=fx.env,
                    snapshot=snap,
                ),
                "5058f58b",
            )

            # 4. session_id first 8 hex chars with valid jobs/<short> dir (even without snapshot).
            self.assertEqual(
                job_id_from_hook(
                    {"session_id": "51f4254a-6d65-4f2d-9a61-3d3862f2f658"},
                    environment=fx.env,
                    snapshot=None,
                ),
                "51f4254a",
            )

            # 5. Spare worker session_id rejected even though jobs/ae6bd05f/ dir exists.
            self.assertEqual(
                job_id_from_hook(
                    {"session_id": "ae6bd05f-be83-4e13-a47b-184f2564a91d"},
                    environment=fx.env,
                    snapshot=None,
                ),
                "",
            )

            # 6. Normal interactive session -> empty string.
            self.assertEqual(
                job_id_from_hook(
                    {"session_id": "c71025a4-07a4-4ccf-b039-0c5031cbe800"},
                    environment=fx.env,
                    snapshot=snap,
                ),
                "",
            )


class FindAttachedPanesForJobTests(unittest.TestCase):
    def test_two_panes_attached_to_same_job_b_including_direct_attach_without_session_json(self) -> None:
        @dataclass(frozen=True)
        class FakeRawPane:
            pane_id: str
            claude_target: str
            pane_tty: str
            pane_title: str

        @dataclass(frozen=True)
        class FakePaneActivity:
            pane_id: str
            target: str
            pane_tty: str
            pane_title: str

        @dataclass(frozen=True)
        class FakeListedPane:
            pane: FakePaneActivity

        with tempfile.TemporaryDirectory(prefix="aipane-cbg-many-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_bg_worker(pid=26901, job_id="aaaa1111", name="Task A", status="idle")
            fx.add_bg_worker(pid=26902, job_id="bbbb2222", name="Task B", status="waiting")

            # Pane %1: attached to Task B via Fleet (has interactive session JSON).
            fx.add_interactive(pid=1001, tmux="0:@1.%1", tty="/dev/ttys101", parked_job_id="aaaa1111")
            fx.add_attach(pid=1001, gesture_id="g-p1")
            # Pane %2: directly ran `claude attach bbbb2222` (NO sessions/1002.json, hostname pane_title!).
            fx.add_attach(pid=1002, gesture_id="g-p2", surface="cli", tty="/dev/ttys102", alive=True)
            # Pane %3: back in Fleet list (unattached, stale parkedJobId=bbbb2222).
            fx.add_interactive(pid=1003, tmux="0:@3.%3", tty="/dev/ttys103", parked_job_id="bbbb2222")
            # Pane %4: attached to Task A.
            fx.add_interactive(pid=1004, tmux="0:@4.%4", tty="/dev/ttys104")
            fx.add_attach(pid=1004, gesture_id="g-p4")

            snap = load_claude_bg_snapshot(
                fx.env,
                process_exists=fx.process_exists,
                process_tty_lookup=fx.process_tty,
            )

            captured_panes: list[str] = []
            captures = {
                "%1": "───────────────────── Task B ─\n❯\xa0\n──────────────",
                "%2": "───────────────────── Task B ─\n❯\xa0\n──────────────",
                "%4": "───────────────────── Task A ─\n❯\xa0\n──────────────",
            }

            def capture(pane_id: str) -> str:
                if pane_id == "%3":
                    raise AssertionError("Unattached pane %3 MUST NOT be captured")
                captured_panes.append(pane_id)
                return captures.get(pane_id, "")

            panes = [
                FakeRawPane("%1", "0:@1.%1", "/dev/ttys101", "✳ Task B"),
                FakeListedPane(FakePaneActivity("%2", "0:@2.%2", "/dev/ttys102", "Alfheim.local")),
                {
                    "pane_id": "%3",
                    "tmux_target": "0:@3.%3",
                    "pane_tty": "/dev/ttys103",
                    "pane_title": "2 awaiting input · claude agents",
                },
                {
                    "pane_id": "%4",
                    "tmux_target": "0:@4.%4",
                    "pane_tty": "/dev/ttys104",
                    "pane_title": "✳ Task A",
                },
            ]

            matches = find_attached_panes_for_job(
                snap,
                "bbbb2222",
                panes,
                capture_pane=capture,
                process_tty_lookup=fx.process_tty,
            )
            self.assertEqual([b.pane_id for b in matches], ["%1", "%2"])
            self.assertEqual([b.fg_pid for b in matches], [1001, 1002])
            self.assertEqual([b.gesture_id for b in matches], ["g-p1", "g-p2"])
            self.assertEqual([b.match_source for b in matches], ["divider_title", "divider_title"])
            self.assertNotIn("%3", captured_panes)

            # Same-gesture previous_bindings support when modal hides divider on %2.
            prev_map = {"%2": matches[1]}
            matches_modal = find_attached_panes_for_job(
                snap,
                "bbbb2222",
                panes,
                capture_pane=lambda pid: "Allow tool?\n[y/n]" if pid == "%2" else capture(pid),
                previous_bindings=prev_map,
                process_tty_lookup=fx.process_tty,
            )
            self.assertEqual([b.pane_id for b in matches_modal], ["%1", "%2"])
            self.assertEqual(matches_modal[1].match_source, "same_gesture")


class PublicApiExportTests(unittest.TestCase):
    def test_hot_path_never_spawns_subprocesses_for_unattached_or_populated_panes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aipane-cbg-nosub-") as td:
            fx = _ClaudeFixture(Path(td))
            fx.add_interactive(pid=22636, tmux="0:@51.%197", parked_job_id="5058f58b")
            fx.add_interactive(pid=22637, tmux="0:@51.%198")
            fx.add_bg_worker(pid=26906, job_id="5058f58b", name="Task B", status="busy")
            fx.add_attach(pid=22636, gesture_id="g1")
            fx.add_job_state("5058f58b", state="working")

            with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess on hot path")):
                snap = load_claude_bg_snapshot(fx.env, process_exists=fx.process_exists)
                # Unattached pane %198 does ZERO subprocesses even when pane_tty is provided!
                self.assertIsNone(
                    resolve_pane_bg_binding(
                        snap,
                        pane_id="%198",
                        tmux_target="0:@51.%198",
                        pane_tty="/dev/ttys198",
                    )
                )
                # Attached pane without pane_tty or with pane_title does ZERO subprocesses.
                binding = resolve_pane_bg_binding(
                    snap,
                    pane_id="%197",
                    tmux_target="0:@51.%197",
                    pane_title="✳ Task B",
                )
                assert binding is not None
                self.assertEqual(binding.job_id, "5058f58b")
                state = resolve_bg_job_state(snap, binding.job_id)
                self.assertEqual(state.state, "busy")
                self.assertFalse(state.waiting)

    def test_expected_public_symbols_exported(self) -> None:
        expected = {
            "claude_config_dir",
            "ClaudeInteractiveSession",
            "ClaudeBgWorker",
            "ClaudeAttachEntry",
            "ClaudeBgBinding",
            "ClaudeBgState",
            "ClaudeBgSnapshot",
            "default_process_tty",
            "find_pane_bg_attach",
            "load_claude_bg_snapshot",
            "extract_footer_job_id",
            "extract_divider_title",
            "is_fleet_or_generic_title",
            "resolve_pane_bg_binding",
            "resolve_bg_job_state",
            "job_id_from_hook",
            "find_attached_panes_for_job",
            "claude_bg_watch_paths",
        }
        self.assertTrue(expected.issubset(set(claude_bg.__all__)))
        for name in expected:
            self.assertTrue(hasattr(claude_bg, name), f"Missing export: {name}")


if __name__ == "__main__":
    unittest.main()

"""Unit and real-PTY integration tests for bin/tmux-session-picker."""

from __future__ import annotations

import datetime as dt
import fcntl
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PICKER_BIN = ROOT / "bin" / "tmux-session-picker"
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

import agent_sessions  # noqa: E402
import live_sessions  # noqa: E402
import tui_picker  # noqa: E402
from session_fixtures import write_jsonl  # noqa: E402


def _load_picker():
    loader = importlib.machinery.SourceFileLoader("tmux_session_picker_under_test", str(PICKER_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _pane(
    pane_id: str,
    *,
    session: str = "0",
    win_id: str = "@1",
    win_idx: str = "1",
    win_name: str = "main",
    pane_idx: str = "1",
    cmd: str = "agy",
    agent: str = "antigravity",
    alias: str = "agy",
    sid: str = "11111111-1111-4111-8111-111111111111",
    title: str = "Sample task",
    cwd: str = "/tmp/ws",
    activity: str = "",
    pane_top: int = 0,
    pane_left: int = 0,
) -> live_sessions.LivePaneSession:
    return live_sessions.LivePaneSession(
        pane_id=pane_id,
        coord=f"{session}:{win_idx}.{pane_idx}",
        session_name=session,
        window_id=win_id,
        window_index=win_idx,
        window_name=win_name,
        pane_index=pane_idx,
        pane_active=False,
        window_active=False,
        current_command=cmd,
        cwd=cwd,
        pane_tty="/dev/ttys001",
        pane_title=title,
        agent=agent,
        agent_alias=alias,
        session_id=sid,
        title=title,
        authority="agy_runtime" if agent else "",
        pane_top=pane_top,
        pane_left=pane_left,
        activity=activity,
    )


class PickerUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.picker = _load_picker()

    def test_concentric_live_sorting_tiers_and_self_always_last(self) -> None:
        p_self_busy = _pane("%1", session="2", win_id="@20", win_idx="2", pane_idx="1", activity="busy")
        p_wait_other_sess = _pane("%2", session="0", win_id="@1", win_idx="1", pane_idx="1", activity="waiting")
        p_wait_origin_sess = _pane("%3", session="2", win_id="@21", win_idx="3", pane_idx="1", activity="waiting")
        p_wait_origin_win = _pane("%4", session="2", win_id="@20", win_idx="2", pane_idx="2", activity="waiting")
        p_busy_other_sess = _pane("%5", session="cliproxyapi", win_id="@90", win_idx="1", pane_idx="1", activity="busy")
        p_busy_origin_win = _pane("%6", session="2", win_id="@20", win_idx="2", pane_idx="3", activity="busy")
        p_win_idle_p4 = _pane("%7", session="2", win_id="@20", win_idx="2", pane_idx="4")
        p_win_idle_p10 = _pane("%8", session="2", win_id="@20", win_idx="2", pane_idx="10")
        p_sess_idle_w1 = _pane("%9", session="2", win_id="@19", win_idx="1", pane_idx="1")
        p_sess_idle_w10 = _pane("%10", session="2", win_id="@29", win_idx="10", pane_idx="1")
        p_other_s0 = _pane("%11", session="0", win_id="@1", win_idx="1", pane_idx="2")
        p_other_s10 = _pane("%12", session="10", win_id="@50", win_idx="1", pane_idx="1")
        p_other_named = _pane("%13", session="cliproxyapi", win_id="@91", win_idx="1", pane_idx="2")

        unsorted = [
            p_self_busy,
            p_other_named,
            p_other_s10,
            p_other_s0,
            p_sess_idle_w10,
            p_sess_idle_w1,
            p_win_idle_p10,
            p_win_idle_p4,
            p_busy_other_sess,
            p_busy_origin_win,
            p_wait_other_sess,
            p_wait_origin_sess,
            p_wait_origin_win,
        ]
        ordered = self.picker._sort_live_panes(unsorted, origin_pane="%1", origin_window="@20")
        self.assertEqual(
            [p.pane_id for p in ordered],
            [
                "%4",   # Tier 0 waiting in origin window
                "%3",   # Tier 0 waiting in origin session
                "%2",   # Tier 0 waiting in other session
                "%6",   # Tier 1 busy in origin window
                "%5",   # Tier 1 busy in other session
                "%7",   # Tier 2 origin window idle pane 4
                "%8",   # Tier 2 origin window idle pane 10 (numeric!)
                "%9",   # Tier 3 origin session other window 1
                "%10",  # Tier 3 origin session other window 10 (numeric!)
                "%11",  # Tier 4 other session "0" (numeric before 10 & named)
                "%12",  # Tier 4 other session "10" (numeric before named)
                "%13",  # Tier 4 other session "cliproxyapi"
                "%1",   # Tier 5 self ALWAYS LAST even when busy
            ],
        )

    def test_history_sorting_unifies_cli_and_ide_and_demotes_blank_previews(self) -> None:
        now = dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.timezone.utc)
        entries = [
            {"agent": "codex", "session_id": "blank-new", "mtime": (now - dt.timedelta(minutes=1)).isoformat(), "preview": ""},
            {"agent": "antigravity", "session_id": "ide/old-ide", "mtime": (now - dt.timedelta(hours=5)).isoformat(), "preview": "Old IDE chat"},
            {"agent": "codex", "session_id": "fresh-cli", "mtime": (now - dt.timedelta(minutes=5)).isoformat(), "preview": "Fix picker layout"},
            {"agent": "antigravity", "session_id": "ide/mid-ide", "mtime": (now - dt.timedelta(hours=1)).isoformat(), "preview": "Mid IDE chat"},
            {"agent": "kimi", "session_id": "session_blank-old", "mtime": (now - dt.timedelta(days=1)).isoformat(), "preview": "   "},
        ]
        entries.sort(key=self.picker._disk_sort_key)
        self.assertEqual(
            [e["session_id"] for e in entries],
            ["fresh-cli", "ide/mid-ide", "ide/old-ide", "blank-new", "session_blank-old"],
        )

    def test_fixed_column_cell_widths_across_cjk_vs16_emoji_long_sessions_and_kimi(self) -> None:
        now_ts = time.time()
        live_samples = [
            (_pane("%1", session="0", win_idx="4", pane_idx="1", win_name="skills能力中台", activity="waiting", title="Convert Xlsx To Html"), False, False),
            (_pane("%2", session="0", win_idx="4", pane_idx="2", win_name="skills能力中台", activity="busy", title=""), False, False),
            (_pane("%3", session="1", win_idx="4", pane_idx="1", win_name="✈️", alias="codex", agent="codex", cmd="codex", title="比较中日机场往返票价"), True, False),
            (_pane("%4", session="1", win_idx="1", pane_idx="1", win_name="🔋", title="Process Monitoring Alert"), False, False),
            (_pane("%5", session="cliproxyapi", win_idx="1", pane_idx="3", win_name="cli-proxy-api", cmd="lazygit", agent="", alias="", sid="", title="lazygit"), False, False),
            (_pane("%6", session="0", win_idx="7", pane_idx="1", win_name="main", title="", cwd="/Users/alfheim"), True, True),
            (_pane("%7", session="0", win_idx="2", pane_idx="1", win_name="kimi", agent="kimi", alias="kimi", cmd="kimi", sid="session_abcd1234-5678", title="Kimi refactor"), False, False),
        ]
        disk_samples = [
            {"agent": "codex", "session_id": "01a24f83-1111", "mtime": dt.datetime.fromtimestamp(now_ts - 360).isoformat(), "preview": "Review diff"},
            {"agent": "antigravity", "session_id": "ide/99887766-aaaa", "mtime": dt.datetime.fromtimestamp(now_ts - 7200).isoformat(), "preview": "IDE architecture"},
            {"agent": "kimi", "session_id": "session_deadbeef-1234", "mtime": dt.datetime.fromtimestamp(now_ts - 900).isoformat(), "preview": ""},
        ]

        for use_color in (True, False):
            for width, compact in ((68, False), (76, False), (50, True), (42, True)):
                for item, in_win, is_self in live_samples:
                    vis = self.picker.format_live_columns(
                        item,
                        in_origin_window=in_win,
                        is_origin_pane=is_self,
                        list_width=width,
                        compact=compact,
                        color=use_color,
                    )
                    self.assertEqual(
                        tui_picker.cell_width(vis),
                        width,
                        f"live width mismatch ({width}, compact={compact}, color={use_color}): {vis!r}",
                    )
                    if not use_color:
                        self.assertNotIn("\033[", vis)
                    # Trailing short_sid dropped; Kimi never prints literal "session_"!
                    self.assertNotIn("session_", tui_picker.strip_ansi(vis))
                for entry in disk_samples:
                    vis = self.picker.format_disk_columns(
                        entry,
                        now_ts,
                        list_width=width,
                        compact=compact,
                        color=use_color,
                    )
                    self.assertEqual(
                        tui_picker.cell_width(vis),
                        width,
                        f"disk width mismatch ({width}, compact={compact}, color={use_color}): {vis!r}",
                    )
                    if not use_color:
                        self.assertNotIn("\033[", vis)
                    self.assertNotIn("session_", tui_picker.strip_ansi(vis))
                    if entry["session_id"] == "session_deadbeef-1234" and width >= 50:
                        self.assertIn("deadbeef", tui_picker.strip_ansi(vis))

    def test_parse_fzf_output_supports_print_tags_and_legacy_expect(self) -> None:
        row = "live\t%2\tagy\tsid-2\t0:1.2\twide\tcompact"
        hdr = "hdr\t-\t\t\t\tPANE\tPANE"
        self.assertEqual(self.picker._parse_fzf_output(f"enter\n{row}\n")[0], "enter")
        self.assertEqual(self.picker._parse_fzf_output(f"inject\n{row}\n")[0], "inject")
        self.assertEqual(self.picker._parse_fzf_output(f"copy\n{row}\n")[0], "copy")
        self.assertEqual(self.picker._parse_fzf_output(f"jump\n{row}\n")[0], "jump")
        self.assertEqual(self.picker._parse_fzf_output(f"\n{row}\n")[0], "enter")
        self.assertEqual(self.picker._parse_fzf_output(f"ctrl-o\n{row}\n")[0], "inject")
        self.assertEqual(self.picker._parse_fzf_output(f"alt-enter\n{row}\n")[0], "inject")
        self.assertEqual(self.picker._parse_fzf_output(f"ctrl-y\n{row}\n")[0], "copy")
        self.assertEqual(self.picker._parse_fzf_output(f"ctrl-g\n{row}\n")[0], "jump")
        # Header rows are always filtered out
        _, rows = self.picker._parse_fzf_output(f"enter\n{hdr}\n{row}\n")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "%2")

    def test_footer_budgets_never_overflow_list_pane(self) -> None:
        for cols in (50, 80, 100, 128, 150):
            budget = self.picker.compute_footer_budget(cols)
            for kind, sid, sel, raw, has_q in (
                ("live", "sid1", 0, False, False),
                ("live", "sid1", 0, False, True),
                ("live", "sid1", 0, True, False),
                ("live", "sid1", 2, False, False),
                ("live", "sid1", 2, True, True),
                ("disk", "sid2", 0, False, False),
                ("disk", "ide/uuid-1", 0, False, False),
                ("", "", 0, False, True),
            ):
                ft = self.picker.format_footer(
                    kind=kind,
                    sid=sid,
                    select_count=sel,
                    raw_mode=raw,
                    has_query=has_q,
                    columns=cols,
                    color=False,
                )
                self.assertLessEqual(
                    tui_picker.cell_width(ft),
                    budget,
                    f"footer overflow at cols={cols} (budget={budget}): {ft!r}",
                )

    def test_server_state_machine_tabs_async_warm_raw_esc_and_2step_close(self) -> None:
        p_self = _pane("%1", win_id="@1", pane_idx="1", sid="sid-self", title="Self")
        p_other = _pane("%2", win_id="@2", win_idx="2", win_name="work", pane_idx="1", sid="sid-other", activity="busy", title="Active worker")
        p_shell = _pane("%3", win_id="@2", win_idx="2", win_name="work", pane_idx="2", cmd="zsh", agent="", alias="", sid="", title="")

        disk_gate = threading.Event()
        now_dt = dt.datetime.now(dt.timezone.utc)
        disk_payload = {
            "sessions": [
                {"agent": "codex", "session_id": "disk-1", "mtime": now_dt.isoformat(), "preview": "Closed task", "path": ""},
                {"agent": "antigravity", "session_id": "ide/ide-1", "mtime": (now_dt - dt.timedelta(minutes=5)).isoformat(), "preview": "IDE task", "path": ""},
            ]
        }

        def slow_list_sessions(**_kwargs):
            disk_gate.wait(timeout=3.0)
            return disk_payload

        with tempfile.TemporaryDirectory(prefix="ap-unit-") as td:
            tmp = Path(td)
            with mock.patch.object(self.picker.live_sessions, "list_live_panes", return_value=[p_self, p_other, p_shell]), \
                 mock.patch.object(self.picker.agent_sessions, "list_sessions", side_effect=slow_list_sessions):
                srv = self.picker.SessionPickerServer(
                    origin_pane="%1",
                    origin_window="@1",
                    env={"HOME": td, "NO_COLOR": "1"},
                    include_disk=True,
                    columns=128,
                    records_file=tmp / "r",
                    raw_flag=tmp / "raw",
                )
                th = srv.start_background_warm()
                assert th is not None
                # Before warm finishes, tab header omits "…" (clean calm labels)
                hdr_loading = srv.current_header(128)
                self.assertIn("3 History", hdr_loading)
                self.assertIn("4 All", hdr_loading)
                self.assertNotIn("…", hdr_loading)

                # Release background warm-up; next focus/state updates header automatically!
                disk_gate.set()
                th.join(timeout=2.0)
                act = srv.dispatch("state\x1ffocus\x1flive\x1f%2\x1fagy\x1fsid-other\x1f0\x1f128\x1f")
                self.assertIn("change-header", act)
                self.assertIn("3 History 2", act)
                self.assertIn("4 All 5", act)

                # Tab switching: Active -> History -> All -> Live (always prepends deselect-all!)
                act_active = srv.dispatch("tab\x1factive\x1f128\x1f")
                self.assertTrue(act_active.startswith("deselect-all+"))
                self.assertIn("reload-sync", act_active)
                self.assertIn("[2 Active 1]", act_active)
                rec_lines = (tmp / "r").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(rec_lines), 2)  # 1 header + 1 busy pane
                self.assertIn("%2", rec_lines[1])

                act_hist = srv.dispatch("tab\x1fhistory\x1f128\x1f")
                self.assertIn("[3 History 2]", act_hist)
                self.assertIn("Enter Resume", act_hist)
                # 3 History drops redundant "closed · " prefix; 4 All keeps it.
                hist_rec = (tmp / "r").read_text(encoding="utf-8")
                self.assertNotIn("closed · ", hist_rec)
                ide_focus = srv.dispatch("state\x1ffocus\x1fdisk\x1f-\x1fagy\x1fide/ide-1\x1f0\x1f128\x1f")
                self.assertIn("Enter Copy IDE ref", ide_focus)

                act_all = srv.dispatch("tab\x1fall\x1f128\x1f")
                self.assertIn("[4 All 5]", act_all)
                all_rec = (tmp / "r").read_text(encoding="utf-8")
                self.assertIn("closed · ", all_rec)

                srv.dispatch("tab\x1flive\x1f128\x1f")

                # Ctrl+F raw mode toggle
                raw_on = srv.dispatch("toggle-raw\x1flive\x1f%2\x1fagy\x1fsid-other\x1f0\x1f128\x1f")
                self.assertIn("[RAW] › ", raw_on)
                self.assertTrue(srv.raw_mode)
                self.assertTrue((tmp / "raw").is_file())
                raw_off = srv.dispatch("toggle-raw\x1flive\x1f%2\x1fagy\x1fsid-other\x1f0\x1f128\x1f")
                self.assertIn(tui_picker.fzf_action("change-prompt", "› "), raw_off)
                self.assertFalse(srv.raw_mode)
                self.assertFalse((tmp / "raw").is_file())

                # Ctrl+X guards: multi-select, disk, self
                multi_refuse = srv.dispatch("close\x1flive\x1f%2\x1f2\x1f1\x1f128\x1f")
                self.assertIn("Clear selection before closing", multi_refuse)
                disk_refuse = srv.dispatch("close\x1fdisk\x1f-\x1f0\x1f1\x1f128\x1f")
                self.assertIn("Only live tmux panes", disk_refuse)
                self_refuse = srv.dispatch("close\x1flive\x1f%1\x1f0\x1f3\x1f128\x1f")
                self.assertIn("Cmd+W", self_refuse)

                # Ctrl+X 2-step arm -> check last pane warning -> Esc disarms cleanly
                fake_probe = subprocess.CompletedProcess([], 0, stdout="1\n", stderr="")
                with mock.patch.object(self.picker, "_tmux_run", return_value=fake_probe) as m_tmux:
                    arm = srv.dispatch("close\x1flive\x1f%2\x1f0\x1f1\x1f128\x1f")
                    self.assertEqual(srv.armed_kill_pane, "%2")
                    self.assertIn("last pane", arm)
                    self.assertIn("Running", arm)
                    self.assertIn("AI", arm)
                    # Esc #1 disarms instead of clearing query or aborting!
                    esc1 = srv.dispatch("esc\x1flive\x1f%2\x1fagy\x1fsid-other\x1f1\x1f128\x1fmyquery")
                    self.assertEqual(srv.armed_kill_pane, "")
                    self.assertIn("change-footer", esc1)
                    self.assertNotIn("abort", esc1)
                    # Esc #2 clears query
                    self.assertEqual(
                        srv.dispatch("esc\x1flive\x1f%2\x1fagy\x1fsid-other\x1f1\x1f128\x1fmyquery"),
                        "clear-query",
                    )
                    # Esc #3 clears multi-select
                    esc3 = srv.dispatch("esc\x1flive\x1f%2\x1fagy\x1fsid-other\x1f2\x1f128\x1f")
                    self.assertTrue(esc3.startswith("deselect-all"))
                    # Esc #4 aborts
                    self.assertEqual(
                        srv.dispatch("esc\x1flive\x1f%2\x1fagy\x1fsid-other\x1f0\x1f128\x1f"),
                        "abort",
                    )
                    # Arm again, move focus -> auto-disarms
                    srv.dispatch("close\x1flive\x1f%2\x1f0\x1f1\x1f128\x1f")
                    self.assertEqual(srv.armed_kill_pane, "%2")
                    srv.dispatch("state\x1ffocus\x1flive\x1f%3\x1fzsh\x1f\x1f0\x1f128\x1f")
                    self.assertEqual(srv.armed_kill_pane, "")

                    # Arm again, press ^X second time on same pane -> executes kill-pane!
                    srv.dispatch("close\x1flive\x1f%2\x1f0\x1f1\x1f128\x1f")
                    exec_kill = srv.dispatch("close\x1flive\x1f%2\x1f0\x1f1\x1f128\x1f")
                    self.assertIn("reload-sync", exec_kill)
                    kill_calls = [c.args for c in m_tmux.call_args_list if "kill-pane" in c.args]
                    self.assertEqual(len(kill_calls), 1)
                    self.assertIn("%2", kill_calls[0])

    def test_resume_race_guard_jumps_instead_of_launching_duplicate(self) -> None:
        live_match = _pane("%9", session="1", win_id="@9", win_idx="3", pane_idx="1", agent="codex", alias="codex", sid="dup-sid-1")
        with mock.patch.object(self.picker.live_sessions, "list_live_panes", return_value=[live_match]), \
             mock.patch.object(self.picker, "jump_to_pane", return_value=True) as m_jump, \
             mock.patch.object(self.picker, "_tmux_run") as m_tmux, \
             mock.patch.object(self.picker, "_display_message") as m_msg:
            rc = self.picker.resume_disk_session(
                "codex",
                "dup-sid-1",
                origin_pane="%1",
                origin_window="@1",
                origin_cwd="/tmp",
                disk_path=None,
                raw_mode=False,
                env={"HOME": "/tmp"},
            )
        self.assertEqual(rc, 0)
        m_jump.assert_called_once_with("%9", {"HOME": "/tmp"})
        new_win_calls = [c for c in m_tmux.call_args_list if "new-window" in c.args]
        self.assertEqual(new_win_calls, [])
        self.assertTrue(any("already live" in c.args[1] for c in m_msg.call_args_list))

    def test_polish_hardening_footers_layout_preview_ide_guard_and_sanitize(self) -> None:
        # 1. Context-accurate footers for non-AI live, self (AI & non-AI), degraded no-socket, and un-dimmed red armed banner.
        ft_non_ai = self.picker.format_footer(
            kind="live", sid="", select_count=0, raw_mode=False, has_query=False, columns=128, color=False
        )
        self.assertIn("^Y Copy coord", ft_non_ai)
        self.assertNotIn("^O Inject", ft_non_ai)
        self.assertNotIn("^F", ft_non_ai)

        ft_self_ai = self.picker.format_footer(
            kind="live", sid="sid-1", select_count=0, raw_mode=False, has_query=False, columns=128, is_self=True, color=False
        )
        self.assertIn("Enter Close", ft_self_ai)
        self.assertNotIn("Enter Jump", ft_self_ai)
        self.assertNotIn("^X Close", ft_self_ai)

        ft_self_shell = self.picker.format_footer(
            kind="live", sid="", select_count=0, raw_mode=False, has_query=False, columns=128, is_self=True, color=False
        )
        self.assertIn("Enter Close", ft_self_shell)
        self.assertIn("^Y Copy coord", ft_self_shell)
        self.assertNotIn("^O Inject", ft_self_shell)

        ft_degraded = self.picker.format_footer(
            kind="live", sid="sid-1", select_count=0, raw_mode=False, has_query=False, columns=128, degraded=True, color=False
        )
        self.assertNotIn("^X Close", ft_degraded)
        self.assertNotIn("^T Tab", ft_degraded)

        # Armed red banner uses bold red without dim; normal footer wraps in DIM; --color uses footer:-1 (not footer:-1:dim).
        ft_armed = self.picker.format_footer(
            kind="live", sid="sid-1", select_count=0, raw_mode=False, has_query=False, columns=128,
            armed_banner="! Close 0:1.0? ^X confirm", color=True,
        )
        self.assertTrue(ft_armed.startswith("\033[1;31m"))
        self.assertNotIn("\033[2m", ft_armed)
        ft_norm = self.picker.format_footer(
            kind="live", sid="sid-1", select_count=0, raw_mode=False, has_query=False, columns=128, color=True,
        )
        self.assertTrue(ft_norm.startswith("\033[2m"))
        cmd = self.picker._build_fzf_command(
            fzf_bin="fzf", columns=128, use_color=True, initial_header="H", initial_footer="F",
            raw_flag=Path("/tmp/r"), socket_path=None, nc_bin=None,
        )
        color_arg = next(a for a in cmd if a.startswith("--color="))
        self.assertIn("footer:-1,", color_arg)
        self.assertNotIn("footer:-1:dim", color_arg)

        # 2. Layout decoupling: 98 cols & 72 cols keep full window columns; 50 cols switches compact.
        w98, c98, p98 = self.picker.compute_layout(98)
        self.assertEqual((w98, c98, p98), (94, False, "down:40%:wrap:border-top"))
        w72, c72, p72 = self.picker.compute_layout(72)
        self.assertEqual((w72, c72, p72), (68, False, "down:40%:wrap:border-top"))
        w50, c50, p50 = self.picker.compute_layout(50)
        self.assertEqual((w50, c50, p50), (46, True, "down:40%:wrap:border-top"))

        # 3. Wide self in long session name (rem < 6) prefixes (self) onto TITLE.
        p_long_self = _pane("%9", session="cliproxyapi", win_idx="1", pane_idx="3", title="Sync upstream")
        vis_self = self.picker.format_live_columns(p_long_self, in_origin_window=True, is_origin_pane=True, list_width=68, compact=False, color=False)
        self.assertEqual(tui_picker.cell_width(vis_self), 68)
        self.assertIn("(self) Sync upstream", vis_self)

        # 4. _sanitize_field strips \x1f unit separators.
        self.assertNotIn("\x1f", self.picker._sanitize_field("foo\x1fbar\tbaz", keep_ansi=False))

        # 5. _tail_visual_lines wraps long lines from bottom upward to fit exact visual budget.
        long_lines = [f"L{i} " + ("x" * 95) for i in range(10)]  # each wraps into 2 rows at width 50
        picked = self.picker._tail_visual_lines(long_lines, width=50, budget=6)
        self.assertEqual(picked, long_lines[-3:])  # 3 lines * 2 rows = 6 visual rows <= budget

        # 6. resume_disk_session directly rejects ide/... without calling tmux new-window.
        with mock.patch.object(self.picker.live_sessions, "copy_text_to_clipboard", return_value=["tmux"]) as m_copy, \
             mock.patch.object(self.picker, "_tmux_run") as m_tmux, \
             mock.patch.object(self.picker, "_display_message"):
            rc = self.picker.resume_disk_session(
                "agy", "ide/1234-5678",
                origin_pane="%1", origin_window="@1", origin_cwd="/tmp",
                disk_path=None, raw_mode=False, env={"HOME": "/tmp"},
            )
        self.assertEqual(rc, 0)
        m_copy.assert_called_once()
        self.assertEqual([c for c in m_tmux.call_args_list if "new-window" in c.args], [])

        # 7. Resize disarms armed kill, rebuilds records when sel_cnt==0, preserves multi-select when sel_cnt>0.
        p_self = _pane("%1", win_id="@1", pane_idx="1", sid="sid-1")
        p_other = _pane("%2", win_id="@2", win_idx="2", win_name="skills能力中台", pane_idx="1", sid="sid-2", title="Long Title That Should Expand At 98 Cols")
        with tempfile.TemporaryDirectory(prefix="ap-rsz-") as td:
            tmp = Path(td)
            with mock.patch.object(self.picker.live_sessions, "list_live_panes", return_value=[p_self, p_other]):
                srv = self.picker.SessionPickerServer(
                    origin_pane="%1", origin_window="@1", env={"HOME": td, "NO_COLOR": "1"},
                    include_disk=False, columns=142, records_file=tmp / "r", raw_flag=tmp / "raw",
                )
                srv.armed_kill_pane = "%2"
                rsz0 = srv.dispatch("resize\x1flive\x1f%2\x1fagy\x1fsid-2\x1f0\x1f1\x1f98\x1f")
                self.assertEqual(srv.armed_kill_pane, "")
                self.assertIn("reload-sync", rsz0)
                self.assertIn("down:40%:wrap:border-top", rsz0)
                rebuilt = (tmp / "r").read_text(encoding="utf-8")
                self.assertIn("skills能力中台", rebuilt)
                self.assertIn("Long Title That Should Expand At 98 Cols", rebuilt)

                # With sel_cnt > 0, resize MUST NOT reload-sync (preserves Tab marks).
                rsz_sel = srv.dispatch("resize\x1flive\x1f%2\x1fagy\x1fsid-2\x1f2\x1f1\x1f50\x1f")
                self.assertNotIn("reload-sync", rsz_sel)
                self.assertIn("change-with-nth(7)", rsz_sel)

        # 8. Preview header line 1 clip (never collides with 1/23), flush divider, smart (authority) elision.
        p_long_meta = _pane(
            "%5", session="0", win_idx="3", pane_idx="2", win_name="skills能力中台",
            activity="busy", sid="dd11952a-1234-4567-89ab-cdef01234567",
        )
        with tempfile.TemporaryDirectory(prefix="ap-prv-") as td:
            tmp = Path(td)
            with mock.patch.object(self.picker.live_sessions, "list_live_panes", return_value=[p_long_meta]), \
                 mock.patch.object(self.picker, "_tmux_run", return_value=subprocess.CompletedProcess([], 0, stdout="prompt>\n", stderr="")):
                srv = self.picker.SessionPickerServer(
                    origin_pane="%1", origin_window="@1", env={"HOME": td, "NO_COLOR": "1"},
                    include_disk=False, columns=100, records_file=tmp / "r", raw_flag=tmp / "raw",
                )
                prev_txt = srv.render_live_preview("%5", "agy", p_long_meta.session_id, pcols=42, plines=12)
                prev_lines = prev_txt.splitlines()
                self.assertLessEqual(tui_picker.cell_width(prev_lines[0]), 35)  # pcols - 7
                self.assertIn("─" * 42, prev_lines)  # flush divider
                sid_line = next(l for l in prev_lines if l.startswith("SID: "))
                self.assertNotIn("(agy_runtime)", sid_line)  # elided to prevent mid-UUID wrap!


@unittest.skipUnless(shutil.which("tmux") and shutil.which("fzf"), "tmux and fzf are required")
class PickerIntegrationAndPTYTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="ap-it-", dir="/tmp")
        self.addCleanup(self.td.cleanup)
        self.home = Path(self.td.name).resolve()
        self.sock_path = str(self.home / "tmux.sock")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "AIPANE_TMUX": f"tmux -S {shlex.quote(self.sock_path)}",
            "SSH_CONNECTION": "1 2 3 4",  # disable pbcopy so tests never pollute macOS clipboard
            "TERM": "xterm-256color",
        }
        for k in list(self.env):
            if k.startswith("FZF_") or k in ("TMUX", "TMUX_PANE"):
                self.env.pop(k, None)

        p1 = self.tmux("new-session", "-d", "-x", "128", "-y", "28", "-s", "0", "-n", "origin", "-P", "-F", "#{pane_id}", "cat").stdout.strip()
        self.p1 = p1
        self.w1 = self.tmux("display-message", "-p", "-t", p1, "#{window_id}").stdout.strip()
        self.srv_pid = int(self.tmux("display-message", "-p", "#{pid}").stdout.strip())
        self.addCleanup(lambda: self.tmux("kill-server", check=False))

    def tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-S", self.sock_path, "-f", "/dev/null", *args],
            env=self.env,
            capture_output=True,
            text=True,
            check=check,
        )

    def _seed_dsh_pane(self, target_win: str | None = None, *, sid: str, cwd: Path | None = None) -> str:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node required to seed live dsh pane")
        if target_win is None:
            pid_pane = self.tmux(
                "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", self.p1,
                node_bin, "-e", "setTimeout(() => {}, 60000)",
            ).stdout.strip()
        else:
            pid_pane = self.tmux(
                "new-window", "-d", "-P", "-F", "#{pane_id}", "-t", target_win, "-n", "worker",
                node_bin, "-e", "setTimeout(() => {}, 60000)",
            ).stdout.strip()
        proc_pid = int(self.tmux("display-message", "-p", "-t", pid_pane, "#{pane_pid}").stdout.strip())
        rt = self.home / ".dsh/aipane/sessions" / f"{proc_pid}.json"
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt.write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": proc_pid,
                    "pane_id": pid_pane,
                    "socket": self.sock_path,
                    "server_pid": self.srv_pid,
                    "session_id": sid,
                    "cwd": str(cwd or self.home),
                    "updated_at": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )
        return pid_pane

    def _run_picker_pty(
        self,
        *,
        extra_env: dict[str, str] | None = None,
        wait_token: bytes = b"1 Live",
        steps: list[tuple[bytes, bytes | None]] = (),
        cols: int = 128,
        rows: int = 24,
    ) -> tuple[int, bytes]:
        run_env = {
            **self.env,
            "AIPANE_PICKER_ORIGIN_PANE": self.p1,
            "AIPANE_PICKER_ORIGIN_WINDOW": self.w1,
            **(extra_env or {}),
        }
        pid, mfd = pty.fork()
        if pid == 0:
            termios.tcsetwinsize(0, (rows, cols))
            os.execvpe(str(PICKER_BIN), [str(PICKER_BIN)], run_env)

        buf = bytearray()
        rc = -1
        try:
            os.set_blocking(mfd, False)

            def drain_until(needle: bytes | None, timeout: float = 4.0) -> None:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if select.select([mfd], [], [], 0.04)[0]:
                        try:
                            chunk = os.read(mfd, 65536)
                            if chunk:
                                if b"\x1b[6n" in chunk:
                                    os.write(mfd, b"\x1b[1;1R")
                                buf.extend(chunk)
                        except OSError:
                            break
                    if needle is not None and needle in buf:
                        return
                    done_p, _ = os.waitpid(pid, os.WNOHANG)
                    if done_p:
                        return

            drain_until(wait_token, timeout=5.0)
            self.assertIn(wait_token, buf, f"did not see initial {wait_token!r}")
            initial_len = len(buf)

            for send_bytes, expect_after in steps:
                mark = len(buf)
                os.write(mfd, send_bytes)
                if expect_after is not None:
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        if select.select([mfd], [], [], 0.04)[0]:
                            try:
                                chunk = os.read(mfd, 65536)
                                if chunk:
                                    if b"\x1b[6n" in chunk:
                                        os.write(mfd, b"\x1b[1;1R")
                                    buf.extend(chunk)
                            except OSError:
                                break
                        if expect_after in buf[mark:]:
                            break
                    self.assertIn(expect_after, buf[mark:], f"did not observe {expect_after!r} after {send_bytes!r}")
                else:
                    time.sleep(0.12)

            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if select.select([mfd], [], [], 0.04)[0]:
                    try:
                        chunk = os.read(mfd, 65536)
                        if chunk:
                            buf.extend(chunk)
                    except OSError:
                        pass
                done_p, status = os.waitpid(pid, os.WNOHANG)
                if done_p:
                    rc = os.waitstatus_to_exitcode(status)
                    break
            else:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail("picker did not exit within timeout")
        finally:
            try:
                os.close(mfd)
            except OSError:
                pass
        return rc, bytes(buf[:initial_len]), bytes(buf)

    def test_real_pty_enter_jumps_tab_enter_injects_and_ctrl_y_copies_non_ai_coord(self) -> None:
        self.tmux("set-buffer", "KEEP_ME")
        p2 = self._seed_dsh_pane(sid="dsh-11111111-4111-8111")
        p_shell = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "0:", "-n", "my-shell", "cat").stdout.strip()
        self.tmux("select-pane", "-t", self.p1)

        # 1. Enter with 0 marked -> JUMPS focus to p2 (row 1 = sibling in origin window!)
        rc, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1"},
            wait_token=b"dsh",
            steps=[(b"\r", None)],
        )
        self.assertEqual(rc, 0)
        active = self.tmux("display-message", "-p", "#{pane_id}").stdout.strip()
        self.assertEqual(active, p2)
        # Default paste buffer untouched and p1 did NOT get polluted!
        self.assertEqual(self.tmux("show-buffer").stdout, "KEEP_ME")
        self.assertNotIn("dsh-11111111", self.tmux("capture-pane", "-p", "-t", self.p1).stdout)

        # Reset focus back to origin pane p1
        self.tmux("select-pane", "-t", self.p1)

        # 2. Tab + Enter (1 marked) -> INJECTS dsh:<sid> into origin pane p1 without moving focus!
        rc2, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1"},
            wait_token=b"dsh",
            steps=[
                (b"\t", b"1 selected"),
                (b"\r", None),
            ],
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}").stdout.strip(), self.p1)
        deadline = time.monotonic() + 2.0
        cap = ""
        while time.monotonic() < deadline:
            cap = self.tmux("capture-pane", "-p", "-t", self.p1).stdout
            if "dsh:dsh-11111111-4111-8111" in cap:
                break
            time.sleep(0.05)
        self.assertIn("dsh:dsh-11111111-4111-8111", cap)
        self.assertEqual(self.tmux("show-buffer").stdout, "KEEP_ME")

        # 3. Search hidden window name "my-shell" (non-AI pane) + Ctrl+Y -> copies tmux coord!
        shell_coord = self.tmux("display-message", "-p", "-t", p_shell, "#{session_name}:#{window_index}.#{pane_index}").stdout.strip()
        rc3, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1"},
            wait_token=b"dsh",
            steps=[
                (b"my-shell", b"my-shell"),
                (b"\x19", None),  # Ctrl+Y
            ],
        )
        self.assertEqual(rc3, 0)
        self.assertEqual(self.tmux("show-buffer").stdout, shell_coord)

    def test_real_pty_tabs_closed_cli_resume_and_ide_copy(self) -> None:
        ws_resume = self.home / "resume-project"
        ws_resume.mkdir()
        codex_sid = "aa11aa11-1111-4111-8111-111111111111"
        codex_file = self.home / ".codex/sessions/2026/12/07" / f"rollout-2026-12-07T10-00-00-{codex_sid}.jsonl"
        write_jsonl(
            codex_file,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-07T02:00:00Z",
                 "payload": {"id": codex_sid, "cwd": str(ws_resume)}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-07T02:00:01Z",
                 "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ResumeAlphaToken"}]}},
            ],
        )
        ide_uuid = "bb22bb22-2222-4222-8222-222222222222"
        ide_log = self.home / ".gemini/antigravity/brain" / ide_uuid / ".system_generated/logs/transcript_full.jsonl"
        write_jsonl(ide_log, [{"type": "USER_INPUT", "content": "IdeBetaToken"}])

        report = self.home / "resume-report.json"
        probe = (
            "import json, os, sys; from pathlib import Path; "
            "Path(sys.argv[1]).write_text(json.dumps({'fg': os.getpid() == os.tcgetpgrp(0), 'argv': sys.argv[2:], 'cwd': os.getcwd()}))"
        )
        resume_env = {
            "AIPANE_CODEX_LAUNCH_CMD": shlex.join([sys.executable, "-c", probe, str(report)]),
        }

        # 1. Switch to Alt+3 (History), filter ResumeAlphaToken, press Enter -> resumes in new window with ws_resume cwd & fg=True!
        rc, _, _ = self._run_picker_pty(
            extra_env=resume_env,
            wait_token=b"1 Live",
            steps=[
                (b"\x1b3", b"3 History"),
                (b"ResumeAlphaToken", b"ResumeAlphaToken"),
                (b"\r", None),
            ],
        )
        self.assertEqual(rc, 0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not report.is_file():
            time.sleep(0.05)
        self.assertTrue(report.is_file(), "aipane-resume did not launch in new tmux window")
        payload = json.loads(report.read_text(encoding="utf-8"))
        self.assertTrue(payload["fg"])
        self.assertEqual(payload["argv"], ["resume", codex_sid])
        self.assertEqual(Path(payload["cwd"]).resolve(), ws_resume.resolve())

        # 2. Switch to Alt+3 (History), filter IdeBetaToken, press Enter -> copies agy:ide/<uuid> (never resumes CLI!)
        self.tmux("set-buffer", "BEFORE_IDE")
        rc2, _, _ = self._run_picker_pty(
            extra_env=resume_env,
            wait_token=b"1 Live",
            steps=[
                (b"\x1b3", b"3 History"),
                (b"IdeBetaToken", b"Enter Copy IDE"),
                (b"\r", None),
            ],
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(self.tmux("show-buffer").stdout, f"agy:ide/{ide_uuid}")

    def test_real_pty_hidden_search_matches_cwd_and_sid_without_leaking(self) -> None:
        # Seed a sibling pane in origin window first (so it takes row 1 ahead of p_secret).
        self._seed_dsh_pane(sid="dsh-00000000-0000-4000")
        ws_secret = self.home / "zebra-hidden-workspace"
        ws_secret.mkdir()
        sid_secret = "dsh-77778888-9999-4444"
        p_secret = self._seed_dsh_pane(target_win="0:", sid=sid_secret, cwd=ws_secret)
        self.tmux("select-pane", "-t", self.p1)

        # Hidden cwd token matches via off-screen metadata and Enter jumps cleanly!
        rc, initial_frame, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1"},
            wait_token=b"1 Live",
            steps=[
                (b"zebra-hidden-workspace", b"1/3"),
                (b"\r", None),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}").stdout.strip(), p_secret)
        # Before query was typed, hidden search metadata for unfocused row 2 must NOT leak.
        self.assertNotIn(b"zebra-hidden-workspace", initial_frame)
        self.assertNotIn(sid_secret.encode("utf-8"), initial_frame)

    def test_real_pty_ctrl_x_two_step_close_and_no_socket_fallback(self) -> None:
        victim = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "0:", "-n", "doomed-win", "cat").stdout.strip()
        before_panes = set(self.tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.splitlines())
        self.assertIn(victim, before_panes)

        # Filter doomed-win, press Ctrl+X once (arms with last pane warning), press Ctrl+X again -> kills pane in-place, then Ctrl+C exits!
        rc, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1"},
            wait_token=b"doomed-win",
            steps=[
                (b"doomed-win", b"doomed-win"),
                (b"\x18", b"last pane"),   # 1st Ctrl+X arms
                (b"\x18", None),           # 2nd Ctrl+X executes kill-pane & reloads
                (b"\x03", None),           # Ctrl+C quits cleanly
            ],
        )
        self.assertEqual(rc, 0)
        after_panes = set(self.tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.splitlines())
        self.assertNotIn(victim, after_panes)
        self.assertIn(self.p1, after_panes)

        # AIPANE_PICKER_NO_SOCKET=1 fallback works end-to-end (Ctrl+F raw + Alt+Enter / Ctrl+O / Ctrl+Y)
        p_dsh = self._seed_dsh_pane(sid="dsh-nosock-9999")
        self.tmux("select-pane", "-t", self.p1)
        rc_ns, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1", "AIPANE_PICKER_NO_SOCKET": "1"},
            wait_token=b"dsh",
            steps=[
                (b"\x06", b"[RAW]"),  # Ctrl+F toggles raw even without socket
                (b"\x19", None),      # Ctrl+Y copies raw sid
            ],
        )
        self.assertEqual(rc_ns, 0)
        self.assertEqual(self.tmux("show-buffer").stdout, "dsh-nosock-9999")
        # Alt+Enter injects in no-socket mode too
        rc_ae, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1", "AIPANE_PICKER_NO_SOCKET": "1"},
            wait_token=b"dsh",
            steps=[
                (b"\x1b\r", None),    # Alt+Enter -> inject
            ],
        )
        self.assertEqual(rc_ae, 0)
        deadline = time.monotonic() + 2.0
        cap = ""
        while time.monotonic() < deadline:
            cap = self.tmux("capture-pane", "-p", "-t", self.p1).stdout
            if "dsh:dsh-nosock-9999" in cap:
                break
            time.sleep(0.05)
        self.assertIn("dsh:dsh-nosock-9999", cap)
        self.assertTrue(p_dsh.startswith("%"))

        # AIPANE_PICKER_NO_SOCKET=1: 0 matches -> Esc restores Enter Jump footer;
        # Tab + 0 matches -> Esc #1 keeps 1 selected -> Esc #2 clears & restores Enter Jump -> Esc #3 aborts!
        rc_nz, _, _ = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1", "AIPANE_PICKER_NO_SOCKET": "1"},
            wait_token=b"dsh",
            steps=[
                (b"zzzznomatch", b"No matches"),
                (b"\x1b", b"Enter Jump"),      # Esc clears query and restores live footer (not stuck on No matches!)
                (b"\t", b"1 selected"),
                (b"zzzznomatch", b"No matching sessions"),
                (b"\x1bp", b"1 selected"),      # Hide the preview with zero matches.
                (b"\x1bp", b"No matching sessions"),  # Reopen it with the selection intact.
                (b"\x1b", b"2/2 (1)"),         # Esc #1 clears query, preserves 1 selected
                (b"\x1b", b"Enter Jump"),      # Esc #2 deselects and restores Enter Jump footer
                (b"\x1b", None),               # Esc #3 aborts cleanly
            ],
        )
        self.assertEqual(rc_nz, 0)

    def test_real_pty_zero_match_esc_empty_preview_tab_deselect_and_sigterm_cleanup(self) -> None:
        self._seed_dsh_pane(sid="dsh-zero-1111")
        self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "0:", "-n", "extra-win", "cat")
        self.tmux("select-pane", "-t", self.p1)

        # 1. Zero-match query: shows No matches footer + empty preview; ^X does NOT claim Clear selection;
        # Esc clears query without exiting; Tab + Alt+4 clears stale selected footer; Ctrl+C exits cleanly.
        rc, _, full_out = self._run_picker_pty(
            extra_env={"AIPANE_PICKER_SKIP_DISK": "1"},
            wait_token=b"1 Live",
            steps=[
                (b"?", b"No live panes match '?'"),
                (b"\x18", b"Only live tmux panes"),  # ^X on 0 matches (must NOT shift args!)
                (b"\x1b", b"3/3"),                    # Esc clears query, stays open!
                (b"\t", b"1 selected"),
                (b"?", b"No live panes match '?'"),
                (b"\x1bp", b"1 selected"),
                (b"\x1bp", b"No live panes match '?'"),
                (b"\x1b", b"3/3 (1)"),
                (b"\x1b4", b"4 All"),                 # Tab switch resets stale selected footer
                (b"\x03", None),
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn(b"No live panes match", full_out)
        self.assertNotIn(b"Clear selection before closing", full_out)
        after_alt4 = full_out.rsplit(b"4 All", 1)[-1]
        self.assertNotIn(b"1 selected", after_alt4)

        # 2. SIGTERM cleans up ap-* temporary directory and AF_UNIX socket cleanly.
        tmp_probe = self.home / "sigterm-tmp"
        tmp_probe.mkdir()
        run_env = {
            **self.env,
            "TMPDIR": str(tmp_probe),
            "AIPANE_PICKER_ORIGIN_PANE": self.p1,
            "AIPANE_PICKER_ORIGIN_WINDOW": self.w1,
            "AIPANE_PICKER_SKIP_DISK": "1",
        }
        pid, mfd = pty.fork()
        if pid == 0:
            termios.tcsetwinsize(0, (24, 120))
            os.execvpe(str(PICKER_BIN), [str(PICKER_BIN)], run_env)
        try:
            os.set_blocking(mfd, False)
            seen = bytearray()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and b"1 Live" not in seen:
                if select.select([mfd], [], [], 0.05)[0]:
                    chunk = os.read(mfd, 65536)
                    if b"\x1b[6n" in chunk:
                        os.write(mfd, b"\x1b[1;1R")
                    seen.extend(chunk)
            self.assertIn(b"1 Live", seen)
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if select.select([mfd], [], [], 0.05)[0]:
                    try:
                        os.read(mfd, 65536)
                    except OSError:
                        break
                dp, _ = os.waitpid(pid, os.WNOHANG)
                if dp:
                    break
            else:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail("picker did not exit on SIGTERM")
        finally:
            try:
                os.close(mfd)
            except OSError:
                pass
        leaked = list(tmp_probe.glob("ap-*"))
        self.assertEqual(leaked, [], f"leaked temp dirs after SIGTERM: {leaked}")


if __name__ == "__main__":
    unittest.main()

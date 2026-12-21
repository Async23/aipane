"""Tests for live pane resolution, Kimi 2.x sessions, yank, and tmux-session-picker."""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB_DIR = ROOT / "lib"
PICKER_BIN = ROOT / "bin" / "tmux-session-picker"
TMUX_WS = ROOT / "conf" / "tmux-workstation.conf"

if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

import agent_sessions as sessions_mod  # noqa: E402
import live_sessions as live_mod  # noqa: E402


def _load_picker_module():
    loader = importlib.machinery.SourceFileLoader("tmux_session_picker_mod", str(PICKER_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _make_raw_line(
    pane_id: str,
    *,
    session: str = "0",
    window_id: str = "@1",
    window_index: str = "1",
    window_name: str = "work",
    pane_index: str = "1",
    pane_active: str = "0",
    window_active: str = "1",
    cmd: str = "zsh",
    cwd: str = "/tmp/work",
    tty: str = "/dev/ttys001",
    title: str = "",
    sock: str = "/tmp/tmux-test/default",
    srv: str = "9000",
    pane_pid: str = "1001",
    activity: str = "",
    in_mode: str = "0",
) -> str:
    return live_mod.FIELD_SEP.join(
        (
            pane_id,
            session,
            window_id,
            window_index,
            window_name,
            pane_index,
            pane_active,
            window_active,
            cmd,
            tty,
            title,
            sock,
            srv,
            pane_pid,
            activity,
            in_mode,
            cwd,
        )
    )


class LiveSessionsUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="aipane-live-test-")
        self.home = Path(self.tmp.name)
        self.state_dir = self.home / ".local/share/aipane"
        self.sock = "/tmp/tmux-unit/default"
        self.srv = "4242"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pane_format_queries_pane_current_path_last(self) -> None:
        fmt = live_mod._pane_format()
        fields = fmt.split(live_mod.FIELD_SEP)
        self.assertEqual(len(fields), 24)
        self.assertEqual(
            fields[-8:-1],
            [
                "#{pane_top}",
                "#{pane_left}",
                "#{E:@aipane-pane-state}",
                "#{@aipane-ident-owner}",
                "#{@aipane-ident-chip}",
                "#{@aipane-ident-record}",
                "#{@aipane-ident-tone}",
            ],
        )
        self.assertEqual(fields[-1], "#{pane_current_path}")
        # Legacy 17-field lines stay parseable for existing unit mocks.
        raw_legacy = _make_raw_line("%42", cwd="/Users/demo/CloudDrives/BaiduPan/sub dir", in_mode="1")
        parsed_legacy = live_mod._parse_raw_pane(raw_legacy)
        self.assertIsNotNone(parsed_legacy)
        assert parsed_legacy is not None
        self.assertEqual(parsed_legacy.pane_id, "%42")
        self.assertEqual(parsed_legacy.cwd, "/Users/demo/CloudDrives/BaiduPan/sub dir")
        self.assertTrue(parsed_legacy.pane_in_mode)
        self.assertEqual((parsed_legacy.pane_top, parsed_legacy.pane_left), (0, 0))
        self.assertEqual(parsed_legacy.ident_tone, "")
        # The previous 19-field format also preserves coordinates and the trailing cwd.
        parts = raw_legacy.split(live_mod.FIELD_SEP)
        raw_19 = live_mod.FIELD_SEP.join((*parts[:-1], "12", "48", parts[-1]))
        parsed_19 = live_mod._parse_raw_pane(raw_19)
        self.assertIsNotNone(parsed_19)
        assert parsed_19 is not None
        self.assertEqual((parsed_19.pane_top, parsed_19.pane_left), (12, 48))
        self.assertEqual(parsed_19.cwd, "/Users/demo/CloudDrives/BaiduPan/sub dir")
        # Legacy 23-field format (without @aipane-ident-tone) stays parseable.
        raw_23 = live_mod.FIELD_SEP.join((*parts[:-1], "1", "2", "busy", "codex", "x/astra", "{}", parts[-1]))
        parsed_23 = live_mod._parse_raw_pane(raw_23)
        self.assertIsNotNone(parsed_23)
        assert parsed_23 is not None
        self.assertEqual((parsed_23.ident_owner, parsed_23.ident_chip, parsed_23.ident_record, parsed_23.ident_tone), ("codex", "x/astra", "{}", ""))
        self.assertEqual(parsed_23.cwd, "/Users/demo/CloudDrives/BaiduPan/sub dir")
        # Current 24-field format parses ident_tone right before cwd.
        raw_24 = live_mod.FIELD_SEP.join((*parts[:-1], "1", "2", "busy", "codex", "x/astra", "{}", "x", parts[-1]))
        parsed_24 = live_mod._parse_raw_pane(raw_24)
        self.assertIsNotNone(parsed_24)
        assert parsed_24 is not None
        self.assertEqual((parsed_24.ident_owner, parsed_24.ident_chip, parsed_24.ident_record, parsed_24.ident_tone), ("codex", "x/astra", "{}", "x"))
        self.assertEqual(parsed_24.cwd, "/Users/demo/CloudDrives/BaiduPan/sub dir")

    def test_resolves_all_eight_agents_and_rejects_plain_node(self) -> None:
        from contextlib import closing
        import sqlite3

        agy_sid = "11111111-1111-4111-8111-111111111111"
        codex_sid = "22222222-2222-7222-8222-222222222222"
        claude_sid = "33333333-3333-4333-8333-333333333333"
        dsh_sid = "dsh-sess-4444"
        grok_sid = "55555555-5555-7555-8555-555555555555"
        kimi_sid = "session_66666666-6666-4666-8666-666666666666"
        pi_sid = "77777777-7777-7777-8777-777777777777"
        mcode_sid = "mvs_88888888888888888888888888888888"

        # 1. Antigravity runtime file
        agy_key = hashlib.sha256(f"{self.sock}\0{self.srv}\0%1".encode()).hexdigest()
        agy_rt = self.state_dir / "agy/runtime" / f"{agy_key}.json"
        agy_rt.parent.mkdir(parents=True, exist_ok=True)
        agy_rt.write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": 2001,
                    "tty": "ttys001",
                    "pane": "%1",
                    "socket": self.sock,
                    "server": self.srv,
                    "session_id": agy_sid,
                    "title": "AGY Runtime Title",
                    "cwd": "/tmp/agy",
                }
            ),
            encoding="utf-8",
        )

        # 2. Codex writable rollout
        codex_rollout = (
            self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{codex_sid}.jsonl"
        )
        codex_rollout.parent.mkdir(parents=True, exist_ok=True)
        codex_rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": codex_sid, "cwd": "/tmp/codex"}}) + "\n",
            encoding="utf-8",
        )

        # 3. Claude native session file
        claude_sess = self.home / ".claude/sessions/2003.json"
        claude_sess.parent.mkdir(parents=True, exist_ok=True)
        claude_sess.write_text(
            json.dumps(
                {
                    "pid": 2003,
                    "sessionId": claude_sid,
                    "tmux": "0:@1.%3",
                    "cwd": "/tmp/claude",
                    "updatedAt": 1795180632864,
                }
            ),
            encoding="utf-8",
        )

        # 4. dsh-TUI runtime session file
        dsh_sess = self.home / ".dsh/aipane/sessions/2004.json"
        dsh_sess.parent.mkdir(parents=True, exist_ok=True)
        dsh_sess.write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": 2004,
                    "pane_id": "%4",
                    "socket": self.sock,
                    "server_pid": self.srv,
                    "session_id": dsh_sid,
                    "cwd": "/tmp/dsh",
                    "updated_at": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )

        # 5. Grok active_sessions.json
        grok_active = self.home / ".grok/active_sessions.json"
        grok_active.parent.mkdir(parents=True, exist_ok=True)
        grok_active.write_text(
            json.dumps([{"pid": 2005, "session_id": grok_sid, "cwd": "/tmp/grok"}]),
            encoding="utf-8",
        )

        # 6. Kimi activity record + state.json title
        kimi_sdir = self.home / ".kimi-code/sessions/wd_demo_abc" / kimi_sid
        kimi_sdir.mkdir(parents=True, exist_ok=True)
        (kimi_sdir / "state.json").write_text(
            json.dumps({"id": kimi_sid, "title": "Kimi State Title"}),
            encoding="utf-8",
        )
        (self.home / ".kimi-code/session_index.jsonl").write_text(
            json.dumps({"sessionId": kimi_sid, "sessionDir": str(kimi_sdir)}) + "\n",
            encoding="utf-8",
        )
        kimi_act = json.dumps({"version": 1, "session": {"id": kimi_sid}})

        # 7. Pi binding + stale vite node binding (must NOT misclassify vite as Pi or mcode!)
        reg_path = self.state_dir / "registry.jsonl"
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        reg_path.write_text(
            "\n".join(
                [
                    json.dumps({"sock": self.sock, "srv": self.srv, "pane": "%7", "tool": "p", "sid": pi_sid}),
                    json.dumps({"sock": self.sock, "srv": self.srv, "pane": "%8", "tool": "p", "sid": "stale-pi"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # 8. MiniMax Code (mcode): pane_current_command is `node`, process.title is `minimax-code`
        mcode_ws = self.home / "mcode-proj"
        mcode_ws.mkdir(parents=True, exist_ok=True)
        mcode_db = self.home / ".minimax/v2/sqlite/runtime-state.sqlite"
        mcode_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(mcode_db)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE local_runtime_sessions (
                    session_id TEXT PRIMARY KEY,
                    workspace_dir TEXT,
                    project_workspace_dir TEXT,
                    title TEXT,
                    created_at_ms INTEGER,
                    updated_at_ms INTEGER,
                    archived INTEGER,
                    session_kind TEXT,
                    history_relative_dir TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, 0, 'conversation', ?)
                """,
                (
                    mcode_sid,
                    str(mcode_ws),
                    str(mcode_ws),
                    "Configure MiniMax Code effort",
                    1796612649000,
                    1796614411000,
                    "2026/12/07/03-04-09-233-session_mcode",
                ),
            )

        tmux_stdout = "\n".join(
            [
                _make_raw_line("%1", pane_index="1", cmd="agy", tty="/dev/ttys001", title="agy", sock=self.sock, srv=self.srv),
                _make_raw_line("%2", pane_index="2", cmd="codex", tty="/dev/ttys002", title="Codex Chat", sock=self.sock, srv=self.srv),
                _make_raw_line("%3", pane_index="3", cmd="2.1.329", tty="/dev/ttys003", title="✳ Claude Task", sock=self.sock, srv=self.srv),
                _make_raw_line("%4", pane_index="4", cmd="node", tty="/dev/ttys004", title="✦ dsh Chat", sock=self.sock, srv=self.srv),
                _make_raw_line("%5", pane_index="5", cmd="grok", tty="/dev/ttys005", title="Grok Chat", sock=self.sock, srv=self.srv),
                _make_raw_line("%6", pane_index="6", cmd="kimi", tty="/dev/ttys006", title="kimi", sock=self.sock, srv=self.srv, activity=kimi_act),
                _make_raw_line("%7", pane_index="7", cmd="node", tty="/dev/ttys007", title="Pi Chat", sock=self.sock, srv=self.srv),
                _make_raw_line("%8", pane_index="8", cmd="node", tty="/dev/ttys008", title="vite dev", sock=self.sock, srv=self.srv),
                _make_raw_line("%9", pane_index="9", cmd="zsh", tty="/dev/ttys009", title="alfheim@mac", sock=self.sock, srv=self.srv),
                _make_raw_line("%10", pane_index="10", cmd="node", cwd=str(mcode_ws), tty="/dev/ttys010", title="Done | Configure MiniMax Code effort | MCode", sock=self.sock, srv=self.srv),
            ]
        )

        def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout=tmux_stdout + "\n", stderr="")

        def fake_pgrep(args: list[str]) -> list[int]:
            name = args[-1]
            if name == "codex":
                return [2002]
            if name == "node":
                return [2007, 2008]
            if name == "minimax-code":
                return [2010]
            return []

        def fake_lsof(args: list[str]) -> str:
            pid_arg = args[args.index("-p") + 1]
            out: list[str] = []
            if "2002" in pid_arg:
                out.extend(["p2002", "f0", "au", "n/dev/ttys002", "f9", "aw", f"n{codex_rollout}"])
            if "2005" in pid_arg:
                out.extend(["p2005", "f0", "au", "n/dev/ttys005"])
            if "2007" in pid_arg:
                out.extend(["p2007", "f0", "au", "n/dev/ttys007", "f5", "ar", "n/Users/u/node_modules/@earendil-works/pi-coding-agent/index.js"])
            if "2008" in pid_arg:
                out.extend(["p2008", "f0", "au", "n/dev/ttys008", "f5", "ar", "n/tmp/app/node_modules/vite/bin/vite.js"])
            if "2010" in pid_arg:
                out.extend(["p2010", "f0", "au", "n/dev/ttys010", "f11", "ar", f"n{mcode_db}"])
            return "\n".join(out) + "\n"

        env = {
            "HOME": str(self.home),
            "AIPANE_STATE_DIR": str(self.state_dir),
            "TMUX_PANE": "%2",
        }
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=fake_tmux,
            pgrep_runner=fake_pgrep,
            lsof_runner=fake_lsof,
            process_exists=lambda pid: pid in {2001, 2002, 2003, 2004, 2005, 2007, 2008, 2010},
        )
        by_id = {p.pane_id: p for p in panes}

        self.assertEqual((by_id["%1"].agent, by_id["%1"].session_id, by_id["%1"].title, by_id["%1"].authority),
                         ("antigravity", agy_sid, "AGY Runtime Title", "agy_runtime"))
        self.assertEqual((by_id["%2"].agent, by_id["%2"].session_id, by_id["%2"].is_self, by_id["%2"].authority),
                         ("codex", codex_sid, True, "codex_lsof"))
        self.assertEqual(by_id["%2"].active_path, str(codex_rollout))
        self.assertEqual(by_id["%2"].as_dict()["active_path"], str(codex_rollout))
        self.assertEqual((by_id["%3"].agent, by_id["%3"].session_id, by_id["%3"].authority),
                         ("claude", claude_sid, "claude_sessions"))
        self.assertEqual((by_id["%4"].agent, by_id["%4"].session_id, by_id["%4"].authority),
                         ("dsh", dsh_sid, "dsh_channel"))
        self.assertEqual((by_id["%5"].agent, by_id["%5"].session_id, by_id["%5"].authority),
                         ("grok", grok_sid, "grok_active"))
        self.assertEqual((by_id["%6"].agent, by_id["%6"].session_id, by_id["%6"].title, by_id["%6"].authority),
                         ("kimi", kimi_sid, "Kimi State Title", "kimi_activity"))
        self.assertEqual((by_id["%7"].agent, by_id["%7"].session_id, by_id["%7"].authority),
                         ("pi", pi_sid, "registry"))
        self.assertEqual(
            (by_id["%10"].agent, by_id["%10"].agent_alias, by_id["%10"].session_id, by_id["%10"].title, by_id["%10"].authority),
            ("mcode", "mcode", mcode_sid, "Configure MiniMax Code effort", "mcode_sqlite"),
        )
        # Plain node (vite) and zsh must NOT be treated as AI panes.
        self.assertEqual(by_id["%8"].agent, "")
        self.assertEqual(by_id["%8"].session_id, "")
        self.assertEqual(by_id["%9"].agent, "")

        # Picker styling for mcode
        picker = _load_picker_module()
        self.assertIn("mcode", picker.AGENT_COLOURS)
        mcode_row = picker.format_live_row(by_id["%10"], in_origin_window=True, is_origin_pane=False)
        self.assertIn("mcode", mcode_row)
        self.assertIn(mcode_sid, mcode_row)
        self.assertIn(picker.AGENT_COLOURS["mcode"], mcode_row)

        # Relative topology addressing from %2 (0:1.2)
        self.assertEqual(live_mod.resolve_pane_spec(".", panes, current_pane_id="%2").pane_id, "%2")
        self.assertEqual(live_mod.resolve_pane_spec("1", panes, current_pane_id="%2").pane_id, "%1")
        self.assertEqual(live_mod.resolve_pane_spec("1.3", panes, current_pane_id="%2").pane_id, "%3")
        self.assertEqual(live_mod.resolve_pane_spec("0:1.4", panes, current_pane_id="%2").pane_id, "%4")
        self.assertEqual(live_mod.resolve_pane_spec("%6", panes, current_pane_id="%2").pane_id, "%6")
        self.assertEqual(live_mod.resolve_pane_spec("%10", panes, current_pane_id="%2").pane_id, "%10")

    def test_mcode_live_resolution_priorities_ps_detection_and_plain_node_rejection(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock

        ws_a = self.home / "ws-a"
        ws_b = self.home / "ws-b"
        ws_a.mkdir(parents=True, exist_ok=True)
        ws_b.mkdir(parents=True, exist_ok=True)

        sid_act = "mvs_10101010101010101010101010101010"
        sid_reg = "mvs_20202020202020202020202020202020"
        sid_sql_title = "mvs_30303030303030303030303030303030"
        sid_sql_newer = "mvs_40404040404040404040404040404040"
        sid_archived = "mvs_50505050505050505050505050505050"
        sid_task = "mvs_60606060606060606060606060606060"

        # Custom MINIMAX_DATA_DIR for activity-bound pane + transcript for read --pane test
        custom_mcode_dir = self.home / "custom-mcode-data"
        custom_jl = custom_mcode_dir / "v2/sessions/2026/12/07/03-00-00-000-session_act/messages.jsonl"
        custom_jl.parent.mkdir(parents=True, exist_ok=True)
        custom_jl.write_text(
            json.dumps(
                {
                    "message_id": "m1",
                    "turn_id": "t1",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612500000,
                        "content": [{"type": "text", "text": "CUSTOM_DATA_DIR_PROMPT"}],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (custom_jl.parent / "manifest.json").write_text(
            json.dumps({"schemaVersion": 1, "sessionId": sid_act}),
            encoding="utf-8",
        )

        # Default ~/.minimax SQLite with multiple rows in ws_a & ws_b
        default_db = self.home / ".minimax/v2/sqlite/runtime-state.sqlite"
        default_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(default_db)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE local_runtime_sessions (
                    session_id TEXT PRIMARY KEY,
                    workspace_dir TEXT,
                    project_workspace_dir TEXT,
                    title TEXT,
                    created_at_ms INTEGER,
                    updated_at_ms INTEGER,
                    archived INTEGER,
                    session_kind TEXT,
                    history_relative_dir TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (sid_sql_title, str(ws_a), str(ws_a), "Debug hook env stripping", 1000, 2000, 0, "conversation", "2026/12/07/a"),
                    (sid_sql_newer, str(ws_a), str(ws_a), "Newer unrelated session", 1000, 5000, 0, "conversation", "2026/12/07/b"),
                    (sid_archived, str(ws_a), str(ws_a), "Archived latest", 1000, 9000, 1, "conversation", "2026/12/07/c"),
                    (sid_task, str(ws_a), str(ws_a), "Subagent task latest", 1000, 9500, 0, "task", "2026/12/07/d"),
                    (sid_reg, str(ws_b), str(ws_b), "Registry Session Title", 1000, 3000, 0, "conversation", "2026/12/07/e"),
                ],
            )

        act_json = json.dumps(
            {
                "version": 1,
                "agent": "mcode",
                "mcode": {
                    "session_id": sid_act,
                    "cwd": str(ws_a),
                    "data_dir": str(custom_mcode_dir),
                },
            }
        )
        stale_act_json = json.dumps(
            {
                "version": 1,
                "agent": "mcode",
                "mcode": {"session_id": "mvs_deadbeefdeadbeefdeadbeefdeadbeef", "cwd": str(ws_a)},
            }
        )
        reg_path = self.state_dir / "registry.jsonl"
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        reg_path.write_text(
            "\n".join(
                [
                    json.dumps({"sock": self.sock, "srv": self.srv, "pane": "%22", "tool": "m", "sid": sid_reg}),
                    json.dumps({"sock": self.sock, "srv": self.srv, "pane": "%26", "tool": "m", "sid": "mvs_stale"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        tmux_stdout = "\n".join(
            [
                # %21: explicit `minimax-code` cmd with verified hook activity record + custom data_dir
                _make_raw_line("%21", pane_index="1", cmd="minimax-code", cwd=str(ws_a), tty="/dev/ttys021", title="Working | Custom Activity | MCode", sock=self.sock, srv=self.srv, activity=act_json),
                # %22: explicit `mcode` cmd with registry binding (beats SQLite)
                _make_raw_line("%22", pane_index="2", cmd="mcode", cwd=str(ws_a), tty="/dev/ttys022", title="Done | Ignored Pane Title | MCode", sock=self.sock, srv=self.srv),
                # %23: `node` cmd detected via ps_runner (`minimax-code`), SQLite picks title-matching row over newer row!
                _make_raw_line("%23", pane_index="3", cmd="node", cwd=str(ws_a), tty="/dev/ttys023", title="Done | Debug hook env stripping | MCode", sock=self.sock, srv=self.srv),
                # %24: `node` cmd detected via ps_runner (`node .../@minimax-ai/code/cli.js`), Ready | MCode -> picks newest non-archived conversation
                _make_raw_line("%24", pane_index="4", cmd="node", cwd=str(ws_a), tty="/dev/ttys024", title="Ready | MCode", sock=self.sock, srv=self.srv),
                # %25: `node` cmd detected via node lsof (`@minimax-ai/code/cli.js`), no SQLite row in ws_b -> cleans pane title only
                _make_raw_line("%25", pane_index="5", cmd="node", cwd=str(self.home / "empty-ws"), tty="/dev/ttys025", title="Ready | MCode", sock=self.sock, srv=self.srv),
                # %26: plain `node` (vite) with STALE mcode registry + STALE mcode activity record -> MUST NOT match mcode!
                _make_raw_line("%26", pane_index="6", cmd="node", cwd=str(ws_a), tty="/dev/ttys026", title="Done | Fake | MCode", sock=self.sock, srv=self.srv, activity=stale_act_json),
            ]
        )

        def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout=tmux_stdout + "\n", stderr="")

        def fake_pgrep(args: list[str]) -> list[int]:
            if args[-1] == "node":
                return [4025, 4026]
            return []

        def fake_lsof(args: list[str]) -> str:
            pid_arg = args[args.index("-p") + 1]
            out: list[str] = []
            if "4025" in pid_arg:
                out.extend(["p4025", "f0", "au", "n/dev/ttys025", "f5", "ar", "n/Users/u/.local/lib/node_modules/@minimax-ai/code/cli.js"])
            if "4026" in pid_arg:
                out.extend(["p4026", "f0", "au", "n/dev/ttys026", "f5", "ar", "n/tmp/app/node_modules/vite/bin/vite.js"])
            return "\n".join(out) + "\n"

        def fake_ps(args: list[str]) -> str:
            return "\n".join(
                [
                    "ttys023 minimax-code minimax-code",
                    "ttys024 node /Users/u/.local/lib/node_modules/@minimax-ai/code/cli.js",
                    "ttys026 node /tmp/app/node_modules/vite/bin/vite.js",
                    "ttys026 node -e console.log('minimax-code')",
                ]
            ) + "\n"

        env = {"HOME": str(self.home), "AIPANE_STATE_DIR": str(self.state_dir), "TMUX_PANE": "%21"}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=fake_tmux,
            pgrep_runner=fake_pgrep,
            lsof_runner=fake_lsof,
            ps_runner=fake_ps,
            process_exists=lambda pid: True,
        )
        by_id = {p.pane_id: p for p in panes}

        self.assertEqual((by_id["%21"].agent, by_id["%21"].session_id, by_id["%21"].authority, by_id["%21"].title),
                         ("mcode", sid_act, "mcode_activity", "Custom Activity"))
        self.assertEqual(by_id["%21"].storage_root, str(custom_mcode_dir))

        self.assertEqual((by_id["%22"].agent, by_id["%22"].session_id, by_id["%22"].authority, by_id["%22"].title),
                         ("mcode", sid_reg, "registry", "Registry Session Title"))

        self.assertEqual((by_id["%23"].agent, by_id["%23"].session_id, by_id["%23"].authority, by_id["%23"].title),
                         ("mcode", sid_sql_title, "mcode_sqlite", "Debug hook env stripping"))

        self.assertEqual((by_id["%24"].agent, by_id["%24"].session_id, by_id["%24"].authority, by_id["%24"].title),
                         ("mcode", sid_sql_newer, "mcode_sqlite", "Newer unrelated session"))

        # %25 has no matching SQLite session -> title strips "Ready | MCode" cleanly to ""
        self.assertEqual((by_id["%25"].agent, by_id["%25"].session_id, by_id["%25"].title), ("mcode", "", ""))

        # %26 plain node rejected despite stale registry & activity record
        self.assertEqual((by_id["%26"].agent, by_id["%26"].session_id), ("", ""))

        # Verify read_session --pane %21 propagates custom MINIMAX_DATA_DIR via storage_root
        real_list_live_panes = live_mod.list_live_panes

        def patched_list_live_panes(**kwargs):
            kwargs.setdefault("tmux_runner", fake_tmux)
            kwargs.setdefault("pgrep_runner", fake_pgrep)
            kwargs.setdefault("lsof_runner", fake_lsof)
            kwargs.setdefault("ps_runner", fake_ps)
            kwargs.setdefault("process_exists", lambda pid: True)
            return real_list_live_panes(**kwargs)

        with mock.patch.object(live_mod, "list_live_panes", side_effect=patched_list_live_panes):
            res = sessions_mod.read_session(pane="%21", view="timeline", full=True, include_children=False, home=self.home, environment=env)
            self.assertTrue(res["complete"])
            self.assertEqual([ev["text"] for s in res["sources"] for ev in s["events"]], ["CUSTOM_DATA_DIR_PROMPT"])

    def test_mcode_command_ps_and_lsof_matching_rejects_false_positives(self) -> None:
        # Positive cases
        for cmd in (
            "mcode",
            "minimax-code",
            "/Users/u/.local/bin/mcode",
            "node /Users/u/.local/lib/node_modules/@minimax-ai/code/cli.js",
            "node --no-warnings /Users/u/.local/lib/node_modules/@minimax-ai/code@0.8.4/cli.js",
            "node /Users/u/.local/bin/mcode --session mvs_123",
        ):
            self.assertTrue(live_mod._is_mcode_cmd(cmd), f"expected _is_mcode_cmd({cmd!r}) True")

        for ps_entry in (
            "minimax-code minimax-code",
            "node minimax-code",
            "node /Users/u/.local/lib/node_modules/@minimax-ai/code/cli.js",
            "/opt/homebrew/bin/node node /Users/u/.local/lib/node_modules/@minimax-ai/code/cli.js",
            "node node --no-warnings /Users/u/.local/lib/node_modules/@minimax-ai/code/cli.js",
        ):
            self.assertTrue(live_mod._is_mcode_ps_entry(ps_entry), f"expected _is_mcode_ps_entry({ps_entry!r}) True")

        # Negative cases (must NEVER match plain node, sibling packages, eval, or later args)
        for cmd in (
            "",
            "node",
            "node /usr/local/lib/node_modules/@minimax-ai/code-tools/cli.js",
            'node -e \'console.log("@minimax-ai/code")\'',
            'node --eval="console.log(\'@minimax-ai/code\')"',
            "node -p '@minimax-ai/code'",
            "node server.js --ref @minimax-ai/code",
            "node -r @minimax-ai/code server.js",
            "grep @minimax-ai/code README.md",
        ):
            self.assertFalse(live_mod._is_mcode_cmd(cmd), f"expected _is_mcode_cmd({cmd!r}) False")

        for ps_entry in (
            "",
            "node node /opt/node_modules/@minimax-ai/code-tools/cli.js",
            "node node -e console.log('@minimax-ai/code')",
            "node node --print '@minimax-ai/code'",
            "node node server.js --ref @minimax-ai/code",
            "node -r @minimax-ai/code server.js",
            "grep grep @minimax-ai/code README.md",
        ):
            self.assertFalse(live_mod._is_mcode_ps_entry(ps_entry), f"expected _is_mcode_ps_entry({ps_entry!r}) False")

        # lsof path boundary must reject sibling packages like @minimax-ai/code-tools
        lsof_out = "\n".join(
            [
                "p5001",
                "f0",
                "au",
                "n/dev/ttys051",
                "f5",
                "ar",
                "n/opt/node_modules/@minimax-ai/code-tools/cli.js",
                "p5002",
                "f0",
                "au",
                "n/dev/ttys052",
                "f5",
                "ar",
                "n/opt/node_modules/@minimax-ai/code/cli.js",
            ]
        ) + "\n"
        parsed = live_mod._run_lsof_batch([5001, 5002], lsof_runner=lambda _: lsof_out)
        self.assertEqual(parsed[5001]["mcode_paths"], [])
        self.assertEqual(parsed[5002]["mcode_paths"], ["/opt/node_modules/@minimax-ai/code/cli.js"])

    def test_codex_pane_propagates_custom_codex_home_and_detects_future_threads_end_to_end(self) -> None:
        from unittest import mock

        sid = "a4a4a4a4-a4a4-74a4-84a4-a4a4a4a4a4a4"
        r2 = "b5b5b5b5-b5b5-75b5-85b5-b5b5b5b5b5b5"

        # Default CODEX_HOME A has a different conversation using the same SID
        default_home = self.home / ".codex"
        default_seg = default_home / "sessions/2026/11/10" / f"rollout-2026-11-10T10-00-00-{sid}.jsonl"
        default_seg.parent.mkdir(parents=True, exist_ok=True)
        default_seg.write_text(
            "\n".join(
                [
                    json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-10T02:00:00Z", "payload": {"id": sid, "cwd": "/tmp/a"}}),
                    json.dumps({"ordinal": 1, "type": "response_item", "timestamp": "2026-11-10T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "WRONG_HOME_A_OPENING"}]}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Custom CODEX_HOME B holds the real pane's 2 segments
        custom_home = self.home / "custom-codex-b"
        b_seg1 = custom_home / "sessions/2026/11/15" / f"rollout-2026-11-15T10-00-00-{sid}.jsonl"
        b_seg2 = custom_home / "sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}_{r2}.jsonl"
        b_seg1.parent.mkdir(parents=True, exist_ok=True)
        b_seg2.parent.mkdir(parents=True, exist_ok=True)
        b_seg1.write_text(
            "\n".join(
                [
                    json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-15T02:00:00Z", "payload": {"id": sid, "cwd": "/tmp/b"}}),
                    json.dumps({"ordinal": 1, "type": "response_item", "timestamp": "2026-11-15T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CUSTOM_HOME_B_OPENING"}]}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        b_seg2.write_text(
            "\n".join(
                [
                    json.dumps({"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid, "cwd": "/tmp/b", "history_base": {"thread_id": sid, "end_ordinal_exclusive": 2}}}),
                    json.dumps({"ordinal": 3, "type": "response_item", "timestamp": "2026-11-23T02:00:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CUSTOM_HOME_B_TAIL"}]}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Second pane writes to an unrecognized future_threads/ directory under default_home
        future_sid = "c6c6c6c6-c6c6-76c6-86c6-c6c6c6c6c6c6"
        future_file = default_home / "future_threads/2026" / f"rollout-2026-11-23T11-00-00-{future_sid}.jsonl"
        future_file.parent.mkdir(parents=True, exist_ok=True)
        future_file.write_text(
            "\n".join(
                [
                    json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T03:00:00Z", "payload": {"id": future_sid, "cwd": "/tmp/future"}}),
                    json.dumps({"ordinal": 1, "type": "response_item", "timestamp": "2026-11-23T03:00:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "FUTURE_DIR_TURN"}]}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        tmux_stdout = "\n".join(
            [
                _make_raw_line("%10", pane_index="1", cmd="codex", tty="/dev/ttys010", title="Codex B", sock=self.sock, srv=self.srv),
                _make_raw_line("%11", pane_index="2", cmd="codex", tty="/dev/ttys011", title="Codex Future", sock=self.sock, srv=self.srv),
            ]
        )

        def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout=tmux_stdout + "\n", stderr="")

        def fake_pgrep(args: list[str]) -> list[int]:
            return [3010, 3011] if args[-1] == "codex" else []

        def fake_lsof(args: list[str]) -> str:
            pid_arg = args[args.index("-p") + 1]
            out: list[str] = []
            if "3010" in pid_arg:
                out.extend(["p3010", "f0", "au", "n/dev/ttys010", "f9", "aw", f"n{b_seg2}"])
            if "3011" in pid_arg:
                out.extend(["p3011", "f0", "au", "n/dev/ttys011", "f9", "aw", f"n{future_file}"])
            return "\n".join(out) + "\n"

        env = {"HOME": str(self.home), "AIPANE_STATE_DIR": str(self.state_dir), "TMUX_PANE": "%10"}
        real_list_live_panes = live_mod.list_live_panes

        def patched_list_live_panes(**kwargs):
            kwargs.setdefault("tmux_runner", fake_tmux)
            kwargs.setdefault("pgrep_runner", fake_pgrep)
            kwargs.setdefault("lsof_runner", fake_lsof)
            kwargs.setdefault("process_exists", lambda pid: pid in {3010, 3011})
            return real_list_live_panes(**kwargs)

        with mock.patch.object(live_mod, "list_live_panes", side_effect=patched_list_live_panes):
            panes = live_mod.list_live_panes(environment=env, home=self.home)
            by_id = {p.pane_id: p for p in panes}
            self.assertEqual(by_id["%10"].storage_root, str(custom_home.resolve()))
            self.assertEqual(by_id["%11"].session_id, future_sid)
            self.assertEqual(by_id["%11"].active_path, str(future_file))
            self.assertEqual(by_id["%11"].storage_root, str(default_home.resolve()))

            # 1. read --pane %10 must use custom_home B and NEVER mix default_home A
            res_b = sessions_mod.read_session(pane="%10", view="timeline", full=True, include_children=False, home=self.home, environment=env)
            self.assertTrue(res_b["complete"])
            texts_b = [ev["text"] for s in res_b["sources"] for ev in s["events"]]
            self.assertEqual(texts_b, ["CUSTOM_HOME_B_OPENING", "CUSTOM_HOME_B_TAIL"])
            self.assertNotIn("WRONG_HOME_A_OPENING", texts_b)

            # 2. read --pane %11 must recover future_threads/ file and mark complete=False
            res_future = sessions_mod.read_session(pane="%11", view="timeline", full=True, include_children=False, home=self.home, environment=env)
            self.assertFalse(res_future["complete"])
            self.assertTrue(any("active_file_missed_by_discovery" in w for w in res_future["warnings"]))
            self.assertEqual(res_future["sources"][0]["events"][0]["text"], "FUTURE_DIR_TURN")

            # 3. doctor drift audit must check BOTH live panes and flag ONLY %11 as uncovered
            audit = sessions_mod.audit_session_storage_drift(home=self.home, days=14, environment=env, check_live_panes=True)
            self.assertEqual(audit["checked_live_panes"], 2)
            uncovered = [i for i in audit["issues"] if i["code"] == "live_pane_active_path_uncovered"]
            self.assertEqual(len(uncovered), 1)
            self.assertIn(str(future_file), uncovered[0]["message"])

    def test_r2_p1_1_and_p1_2_uncommitted_pane_rollback_and_custom_archived_sqlite_root(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock

        # Part A (P1-1): pane vs SID consistency when uncommitted rollback segment exists
        sid = "77777777-aaaa-4777-8777-777777777777"
        rid = "88888888-aaaa-4888-8888-888888888888"
        chome = self.home / ".codex"
        logs = chome / "sessions/2026/11/23"
        logs.mkdir(parents=True, exist_ok=True)
        p = logs / f"rollout-2026-11-23T07-00-00-{sid}.jsonl"
        q = logs / f"rollout-2026-11-23T08-00-00-{sid}_{rid}.jsonl"
        hdr_p = json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T07:00:00Z", "payload": {"id": sid, "cwd": str(self.home)}}) + "\n"
        p.write_text(
            hdr_p
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "COMMITTED_OPENING"}]}}) + "\n"
            + json.dumps({"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "COMMITTED_TAIL"}]}}) + "\n",
            encoding="utf-8",
        )
        q.write_text(
            json.dumps({"ordinal": 1, "type": "session_meta", "timestamp": "2026-11-23T08:00:00Z", "payload": {"id": sid, "cwd": str(self.home), "history_base": {"thread_id": sid, "end_ordinal_exclusive": 1, "end_byte_offset": len(hdr_p.encode())}}}) + "\n",
            encoding="utf-8",
        )
        with closing(sqlite3.connect(chome / "state_7.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(p), int(time.time())))

        env = {"HOME": str(self.home), "AIPANE_STATE_DIR": str(self.state_dir), "TMUX_PANE": "%20"}
        sid_res = sessions_mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home, environment=env)
        sid_texts = [ev["text"] for s in sid_res["sources"] for ev in s["events"]]
        self.assertEqual(sid_texts, ["COMMITTED_OPENING", "COMMITTED_TAIL"])

        for mode, open_files, expect_complete in (("both", [p, q], True), ("replacement_only", [q], False)):
            tmux_out = _make_raw_line("%20", pane_index="1", cmd="codex", tty="/dev/ttys020", title="Codex", sock=self.sock, srv=self.srv) + "\n"
            real_list = live_mod.list_live_panes

            def fake_lsof(args: list[str], files=open_files) -> str:
                out = ["p4020", "f0", "au", "n/dev/ttys020"]
                for idx, fp in enumerate(files, start=9):
                    out.extend([f"f{idx}", "aw", f"n{fp}"])
                return "\n".join(out) + "\n"

            def patched_list(**kwargs):
                kwargs.setdefault("tmux_runner", lambda a: subprocess.CompletedProcess(a, 0, stdout=tmux_out, stderr=""))
                kwargs.setdefault("pgrep_runner", lambda a: [4020] if a[-1] == "codex" else [])
                kwargs.setdefault("lsof_runner", fake_lsof)
                kwargs.setdefault("process_exists", lambda pid: pid == 4020)
                return real_list(**kwargs)

            with mock.patch.object(live_mod, "list_live_panes", side_effect=patched_list):
                pane_res = sessions_mod.read_session(pane="%20", view="timeline", full=True, include_children=False, home=self.home, environment=env)
            pane_texts = [ev["text"] for s in pane_res["sources"] for ev in s["events"]]
            self.assertEqual(pane_texts, sid_texts, f"pane diverged from SID in mode={mode}")
            self.assertEqual(pane_res["complete"], expect_complete)
            if not expect_complete:
                self.assertTrue(any("uncommitted_active_rollout" in w for w in pane_res["warnings"]))

        # Part B (P1-2): custom CODEX_HOME with only archived_sessions/, sqlite/state_12.sqlite, and future_threads/
        custom_root = self.home / "custom-nested-home"
        (custom_root / "archived_sessions").mkdir(parents=True, exist_ok=True)
        (custom_root / "sqlite").mkdir(parents=True, exist_ok=True)
        custom_future = custom_root / "future_threads" / f"rollout-2026-11-23T09-00-00-{sid}.jsonl"
        custom_future.parent.mkdir(parents=True, exist_ok=True)
        custom_future.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T09:00:00Z", "payload": {"id": sid}}) + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CUSTOM_ONLY_TURN"}]}}) + "\n",
            encoding="utf-8",
        )
        with closing(sqlite3.connect(custom_root / "sqlite/state_12.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(custom_future), int(time.time())))

        tmux_custom = _make_raw_line("%21", pane_index="2", cmd="codex", tty="/dev/ttys021", title="Codex", sock=self.sock, srv=self.srv) + "\n"
        real_list = live_mod.list_live_panes

        def patched_custom(**kwargs):
            kwargs.setdefault("tmux_runner", lambda a: subprocess.CompletedProcess(a, 0, stdout=tmux_custom, stderr=""))
            kwargs.setdefault("pgrep_runner", lambda a: [4021] if a[-1] == "codex" else [])
            kwargs.setdefault("lsof_runner", lambda a: f"p4021\nf0\nau\nn/dev/ttys021\nf9\naw\nn{custom_future}\n")
            kwargs.setdefault("process_exists", lambda pid: pid == 4021)
            return real_list(**kwargs)

        with mock.patch.object(live_mod, "list_live_panes", side_effect=patched_custom):
            custom_res = sessions_mod.read_session(pane="%21", view="timeline", full=True, include_children=False, home=self.home, environment=env)
        custom_texts = [ev["text"] for s in custom_res["sources"] for ev in s["events"]]
        self.assertEqual(custom_texts, ["CUSTOM_ONLY_TURN"])
        self.assertNotIn("COMMITTED_OPENING", custom_texts)

        # Bare unknown root (no markers, no CODEX_HOME env) must NOT mix default ~/.codex
        orphan_file = self.home / "orphan_dir" / f"rollout-2026-11-23T09-30-00-{sid}.jsonl"
        orphan_file.parent.mkdir(parents=True, exist_ok=True)
        orphan_file.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T09:30:00Z", "payload": {"id": sid}}) + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ORPHAN_ONLY_TURN"}]}}) + "\n",
            encoding="utf-8",
        )

        def patched_orphan(**kwargs):
            kwargs.setdefault("tmux_runner", lambda a: subprocess.CompletedProcess(a, 0, stdout=tmux_custom, stderr=""))
            kwargs.setdefault("pgrep_runner", lambda a: [4022] if a[-1] == "codex" else [])
            kwargs.setdefault("lsof_runner", lambda a: f"p4022\nf0\nau\nn/dev/ttys021\nf9\naw\nn{orphan_file}\n")
            kwargs.setdefault("process_exists", lambda pid: pid == 4022)
            return real_list(**kwargs)

        with (
            mock.patch.object(live_mod, "list_live_panes", side_effect=patched_orphan),
            mock.patch.object(live_mod, "_process_env_var", return_value=""),
        ):
            orphan_res = sessions_mod.read_session(pane="%21", view="timeline", full=True, include_children=False, home=self.home, environment=env)
        self.assertFalse(orphan_res["complete"])
        self.assertTrue(any("unknown_pane_storage_root" in w for w in orphan_res["warnings"]))
        orphan_texts = [ev["text"] for s in orphan_res["sources"] for ev in s["events"]]
        self.assertEqual(orphan_texts, ["ORPHAN_ONLY_TURN"])
        self.assertNotIn("COMMITTED_OPENING", orphan_texts)

    def test_r3_p1_codex_home_with_spaces_and_registry_only_root_verification(self) -> None:
        from unittest import mock

        # 1. Kernel envp reader preserves spaces in CODEX_HOME and ignores spoofed argv text
        spaced_probe = self.home / "Profile Work"
        spaced_probe.mkdir(parents=True, exist_ok=True)
        child_env = {**os.environ, "CODEX_HOME": str(spaced_probe), "HOME": str(self.home)}
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import time; time.sleep(15)",
                "look up CODEX_HOME=/foreign-profile in prompt",
            ],
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.assertEqual(
                live_mod._process_env_var(proc.pid, "CODEX_HOME"),
                str(spaced_probe),
            )
            self.assertEqual(
                live_mod._process_codex_home(proc.pid),
                str(spaced_probe.resolve()),
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        # 2. Registry-only Codex pane with unconfirmed storage_root must NOT fall back to default ~/.codex
        sid = "91919191-aaaa-4919-8919-919191919191"
        default_file = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        default_file.parent.mkdir(parents=True, exist_ok=True)
        default_file.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid}}) + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "WRONG_DEFAULT"}]}}) + "\n",
            encoding="utf-8",
        )
        reg_path = self.state_dir / "registry.jsonl"
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        reg_path.write_text(
            json.dumps({"sock": self.sock, "srv": self.srv, "pane": "%31", "tool": "x", "sid": sid, "ts": int(time.time())}) + "\n",
            encoding="utf-8",
        )
        tmux_out = _make_raw_line("%31", pane_index="1", cmd="codex", tty="/dev/ttys031", title="Codex", sock=self.sock, srv=self.srv) + "\n"
        env = {"HOME": str(self.home), "AIPANE_STATE_DIR": str(self.state_dir), "TMUX_PANE": "%31"}
        real_list = live_mod.list_live_panes

        def patched_reg(**kwargs):
            kwargs.setdefault("tmux_runner", lambda a: subprocess.CompletedProcess(a, 0, stdout=tmux_out, stderr=""))
            kwargs.setdefault("pgrep_runner", lambda a: [])
            kwargs.setdefault("lsof_runner", lambda a: "")
            return real_list(**kwargs)

        with mock.patch.object(live_mod, "list_live_panes", side_effect=patched_reg):
            with self.assertRaisesRegex(FileNotFoundError, "unknown_pane_storage_root"):
                sessions_mod.read_session(pane="%31", view="timeline", full=True, include_children=False, home=self.home, environment=env)

        # 3. When live Codex PID exposes CODEX_HOME (with spaces!), registry-only pane resolves custom root
        spaced_root = self.home / "Profile Work"
        spaced_file = spaced_root / "sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        spaced_file.parent.mkdir(parents=True, exist_ok=True)
        spaced_file.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid}}) + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RIGHT_SPACED_CUSTOM"}]}}) + "\n",
            encoding="utf-8",
        )

        def patched_reg_with_pid(**kwargs):
            kwargs.setdefault("tmux_runner", lambda a: subprocess.CompletedProcess(a, 0, stdout=tmux_out, stderr=""))
            kwargs.setdefault("pgrep_runner", lambda a: [4031] if a[-1] == "codex" else [])
            kwargs.setdefault("lsof_runner", lambda a: "p4031\nf0\nau\nn/dev/ttys031\n")
            return real_list(**kwargs)

        with (
            mock.patch.object(live_mod, "list_live_panes", side_effect=patched_reg_with_pid),
            mock.patch.object(live_mod, "_process_codex_home", return_value=str(spaced_root.resolve())),
        ):
            ok_res = sessions_mod.read_session(pane="%31", view="timeline", full=True, include_children=False, home=self.home, environment=env)
        self.assertTrue(ok_res["complete"])
        self.assertEqual([ev["text"] for s in ok_res["sources"] for ev in s["events"]], ["RIGHT_SPACED_CUSTOM"])

        # 4. Live Codex PID env beats stale registry codex_home when they disagree
        stale_root = self.home / "stale-profile"
        stale_file = stale_root / "sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        stale_file.parent.mkdir(parents=True, exist_ok=True)
        stale_file.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid}}) + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "STALE_REGISTRY_ROOT"}]}}) + "\n",
            encoding="utf-8",
        )
        reg_path.write_text(
            json.dumps({"sock": self.sock, "srv": self.srv, "pane": "%31", "tool": "x", "sid": sid, "codex_home": str(stale_root), "ts": int(time.time())}) + "\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(live_mod, "list_live_panes", side_effect=patched_reg_with_pid),
            mock.patch.object(live_mod, "_process_codex_home", return_value=str(spaced_root.resolve())),
        ):
            fresh_res = sessions_mod.read_session(pane="%31", view="timeline", full=True, include_children=False, home=self.home, environment=env)
        self.assertTrue(fresh_res["complete"])
        self.assertEqual([ev["text"] for s in fresh_res["sources"] for ev in s["events"]], ["RIGHT_SPACED_CUSTOM"])

        # 5. Relative CODEX_HOME in live process env resolves against target process cwd, never reader cwd
        workspace = self.home / "workspace"
        target_profile = workspace / "profile"
        reader_shadow = self.home / "profile"
        target_profile.mkdir(parents=True, exist_ok=True)
        reader_shadow.mkdir(parents=True, exist_ok=True)
        rel_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(15)"],
            cwd=workspace,
            env={**os.environ, "CODEX_HOME": "profile", "HOME": str(self.home)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            prev_cwd = os.getcwd()
            os.chdir(self.home)
            try:
                resolved_root = live_mod._process_codex_home(rel_proc.pid)
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(resolved_root, str(target_profile.resolve()))
            self.assertNotEqual(resolved_root, str(reader_shadow.resolve()))
        finally:
            rel_proc.terminate()
            try:
                rel_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                rel_proc.kill()
                rel_proc.wait()

    def test_kimi_2x_discovery_preview_timeline_and_ref_prefix(self) -> None:
        raw_uuid = "aa4313fb-986d-4f74-8f8b-c5e14883633d"
        full_sid = f"session_{raw_uuid}"
        sdir = self.home / ".kimi-code/sessions/wd_demo_1234" / full_sid
        main_wire = sdir / "agents/main/wire.jsonl"
        sub_wire = sdir / "agents/sub1/wire.jsonl"
        main_wire.parent.mkdir(parents=True, exist_ok=True)
        sub_wire.parent.mkdir(parents=True, exist_ok=True)
        (sdir / "state.json").write_text(
            json.dumps({"id": full_sid, "title": "重构 Codex HTML 样式"}),
            encoding="utf-8",
        )
        main_wire.write_text(
            "\n".join(
                [
                    json.dumps({"type": "metadata", "protocol_version": "2"}),
                    json.dumps(
                        {
                            "type": "context.append_message",
                            "time": 1794882605000,
                            "message": {
                                "role": "user",
                                "content": [{"type": "text", "text": "重构下这个 HTML"}],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "context.append_loop_event",
                            "time": 1794882606000,
                            "event": {"type": "tool.call", "name": "ReadFile"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "context.append_loop_event",
                            "time": 1794882607000,
                            "event": {
                                "type": "content.part",
                                "part": {"type": "text", "text": "已经完成样式重构。"},
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        sub_wire.write_text(
            json.dumps(
                {
                    "type": "context.append_message",
                    "time": 1794882606500,
                    "message": {"role": "user", "content": [{"type": "text", "text": "子任务检查"}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Ensure env overrides do not mask home/.kimi-code
        saved = {k: os.environ.pop(k, None) for k in ("KIMI_HOME", "KIMI_CODE_HOME")}
        try:
            listed = sessions_mod.list_sessions(agents=["kimi"], home=self.home)
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["sessions"][0]["session_id"], full_sid)
            self.assertEqual(listed["sessions"][0]["preview"], "重构 Codex HTML 样式")

            # Both session_<uuid>, bare <uuid>, and kimi:<sid> work!
            for ref in (full_sid, raw_uuid, f"kimi:{full_sid}", f"kimi:{raw_uuid}"):
                data = sessions_mod.read_session(ref, view="timeline", home=self.home)
                self.assertEqual(len(data["sources"]), 2)
                kinds = [e["kind"] for e in data["sources"][0]["events"]]
                self.assertEqual(kinds, ["user", "tool_call", "assistant"])
                self.assertEqual(data["sources"][0]["events"][2]["text"], "已经完成样式重构。")
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_parse_session_ref_handles_aliases_and_ide_ids(self) -> None:
        self.assertEqual(sessions_mod.parse_session_ref("agy:1111-2222"), ("1111-2222", "antigravity"))
        self.assertEqual(sessions_mod.parse_session_ref("agy:ide/abcd-ef"), ("ide/abcd-ef", "antigravity"))
        self.assertEqual(sessions_mod.parse_session_ref("codex:01a1-b2"), ("01a1-b2", "codex"))
        self.assertEqual(sessions_mod.parse_session_ref("bare-id-123"), ("bare-id-123", None))
        with self.assertRaises(ValueError):
            sessions_mod.parse_session_ref("codex:123", explicit_agent="claude")

    def test_r6_multi_db_fd_selection_hook_relative_root_and_orphan_infer_codex_home(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock

        sid = "91919191-aaaa-4919-8919-919191919191"
        rid2 = "92929292-bbbb-4929-8929-929292929292"
        chome = self.home / ".codex"
        day = chome / "sessions/2026/11/23"
        day.mkdir(parents=True, exist_ok=True)
        p = day / f"rollout-2026-11-23T07-00-00-{sid}.jsonl"
        q = day / f"rollout-2026-11-23T08-00-00-{sid}_{rid2}.jsonl"
        p.write_text(json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T07:00:00Z", "payload": {"id": sid, "cwd": str(self.home)}}) + "\n", encoding="utf-8")
        q.write_text(json.dumps({"ordinal": 1, "type": "session_meta", "timestamp": "2026-11-23T08:00:00Z", "payload": {"id": sid, "cwd": str(self.home), "history_base": {"thread_id": sid, "end_ordinal_exclusive": 1, "end_byte_offset": p.stat().st_size}}}) + "\n", encoding="utf-8")
        with closing(sqlite3.connect(chome / "state_7.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(p), int(time.time())))
        with closing(sqlite3.connect(chome / "state_9.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(day / "missing.jsonl"), int(time.time())))

        # 1. St-2c: upper DB missing, lower DB valid -> live FD selection picks lower-DB committed head `p`.
        rec_p = {"sid": sid, "rollout": str(p), "codex_home": str(chome)}
        rec_q = {"sid": sid, "rollout": str(q), "codex_home": str(chome)}
        self.assertEqual(live_mod._pick_preferred_rollout_rec(rec_p, rec_q)["rollout"], str(p))
        self.assertEqual(live_mod._pick_preferred_rollout_rec(rec_q, rec_p)["rollout"], str(p))

        # 2. St-3b: unrelated ancestor containing an empty `sessions/` directory must NOT claim an orphan file.
        ancestor = self.home / "common_project"
        (ancestor / "sessions").mkdir(parents=True, exist_ok=True)
        orphan = ancestor / "tmp/orphan_dir" / f"rollout-2026-11-23T09-00-00-{sid}.jsonl"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(sessions_mod.codex_sessions.infer_codex_home(orphan), "")

        # 3. St-3a: legacy relative `codex_home="profile"` and mismatched-cwd absolute `codex_home`
        #    in activity hook records both resolve to target workspace profile, never reader cwd.
        ws = self.home / "ws"
        target_profile = ws / "profile"
        foreign_profile = self.home / "profile"
        target_log = target_profile / "sessions/2026/11/23" / f"rollout-2026-11-23T00-00-00-{sid}.jsonl"
        target_log.parent.mkdir(parents=True, exist_ok=True)
        target_log.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        foreign_profile.mkdir(parents=True, exist_ok=True)

        for stored_home in ("profile", str(foreign_profile)):
            raw_pane = live_mod.RawPane(
                pane_id="%50",
                session_name="s",
                window_id="@1",
                window_index="0",
                window_name="w",
                pane_index="0",
                pane_active=True,
                window_active=True,
                current_command="codex",
                cwd=str(ws),
                pane_tty="/dev/ttys050",
                pane_title="codex",
                socket_path=self.sock,
                server_pid=self.srv,
                pane_pid="5050",
                activity_record=json.dumps(
                    {
                        "root": {
                            "session_id": sid,
                            "turn_id": "t1",
                            "transcript_path": str(target_log),
                            "codex_home": stored_home,
                        }
                    }
                ),
            )
            prev_cwd = os.getcwd()
            os.chdir(self.home)
            try:
                with mock.patch.object(live_mod, "_process_codex_home", return_value=str(target_profile.resolve())):
                    resolved = live_mod._resolve_single_raw_pane(
                        raw_pane,
                        current_pane_id="%50",
                        registry={},
                        codex_tty_map={},
                        codex_tty_pids={"ttys050": [5050]},
                        claude_by_target={},
                        claude_by_pane={},
                        dsh_by_pane={},
                        grok_tty_map={},
                        pi_node_ttys=set(),
                        environment={"HOME": str(self.home)},
                        home=self.home,
                        process_exists=lambda pid: pid == 5050,
                    )
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(resolved.storage_root, str(target_profile.resolve()), stored_home)


class ClaudeBgLiveSessionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="aipane-live-cbg-")
        self.home = Path(self.tmp.name)
        self.config_dir = self.home / ".claude"
        self.sock = "/tmp/tmux-cbg-unit/default"
        self.srv = "5151"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_json(self, rel: str, payload: object) -> Path:
        path = self.config_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _make_23_raw_line(
        self,
        pane_id: str,
        *,
        session: str = "0",
        window_id: str = "@51",
        window_index: str = "1",
        window_name: str = "work",
        pane_index: str = "1",
        pane_active: str = "1",
        window_active: str = "1",
        cmd: str = "2.1.341",
        cwd: str = "/tmp/fg-project",
        tty: str = "/dev/ttys128",
        title: str = "Alfheim.local",
        pane_pid: str = "22636",
        activity_record: str = "",
        in_mode: str = "0",
        pane_top: str = "0",
        pane_left: str = "0",
        pane_state: str = "",
        ident_owner: str = "",
        ident_chip: str = "",
        ident_record: str = "",
    ) -> str:
        return live_mod.FIELD_SEP.join(
            (
                pane_id,
                session,
                window_id,
                window_index,
                window_name,
                pane_index,
                pane_active,
                window_active,
                cmd,
                tty,
                title,
                self.sock,
                self.srv,
                pane_pid,
                activity_record,
                in_mode,
                pane_top,
                pane_left,
                pane_state,
                ident_owner,
                ident_chip,
                ident_record,
                cwd,
            )
        )

    def _write_transcript(self, path: Path, *records: dict[str, object]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records),
            encoding="utf-8",
        )
        return path

    def test_attached_bg_pane_resolves_session_metadata_and_refreshes_identity_on_model_switch(self) -> None:
        import agent_identity

        fg_sid = "c71025a4-07a4-4ccf-b039-0c5031cbe800"
        bg_sid = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        bg_cwd = str(self.home / "bg-workspace")
        bg_transcript = self.home / "bg-transcripts" / f"{bg_sid}.jsonl"
        self._write_transcript(
            bg_transcript,
            {"type": "assistant", "message": {"model": "claude-sonnet-4-6"}},
        )

        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": fg_sid,
                "cwd": "/tmp/fg-project",
                "startedAt": 1796879200000,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "version": "2.1.341",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "name": "Old FG Task",
                "status": "idle",
                "statusUpdatedAt": 1796879275364,
                "parkedJobId": "aaaaaaaa",
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid,
                "cwd": bg_cwd,
                "startedAt": 1796879336546,
                "procStart": "Thu Dec 10 05:08:56 2026",
                "version": "2.1.341",
                "kind": "bg",
                "name": "Codex 开局提 PR 原因",
                "jobId": "5058f58b",
                "status": "busy",
                "statusUpdatedAt": 1796879497917,
            },
        )
        self._write_json(
            "jobs/5058f58b/state.json",
            {
                "state": "working",
                "sessionId": bg_sid,
                "name": "Codex 开局提 PR 原因",
                "cwd": bg_cwd,
                "linkScanPath": str(bg_transcript),
            },
        )
        self._write_json(
            "daemon/attach-journal/gesture-b.json",
            {
                "gestureId": "gesture-b",
                "surface": "fleet",
                "startedAtEpochMs": 1796879345090,
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
            },
        )

        # Seed a stale foreground statusline identity record from old fg_sid (`c/opus4.6`).
        stale_fg_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="claude-opus-4-6",
            effort="max",
            source="claude_statusline",
            session_id=fg_sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
        )
        assert stale_fg_ident is not None

        raw_line = self._make_23_raw_line(
            "%197",
            title="Alfheim.local",
            ident_owner="2.1.341",
            ident_chip=stale_fg_ident.chip,
            ident_record=stale_fg_ident.to_record_json(),
        )

        def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout=raw_line + "\n", stderr="")

        capture_calls: list[str] = []

        def fake_capture(pane_id: str) -> str:
            capture_calls.append(pane_id)
            return "──────────────── Codex 开局提 PR 原因 ────────\n❯ \n"

        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        tty_map = {22636: "/dev/ttys128"}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=fake_tmux,
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906},
            capture_pane=fake_capture,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(capture_calls, ["%197"])
        self.assertEqual(len(panes), 1)
        p = panes[0]
        self.assertEqual(p.agent, "claude")
        self.assertEqual(p.session_id, bg_sid)
        self.assertEqual(p.authority, "claude_bg")
        self.assertEqual(p.cwd, bg_cwd)
        self.assertEqual(p.title, "Codex 开局提 PR 原因")
        self.assertEqual(p.active_path, str(bg_transcript))
        # Stale foreground `c/opus4.6` must be invalidated and replaced with bg transcript's `c/son4.6`.
        self.assertEqual(p.model_id, "claude-sonnet-4-6")
        self.assertEqual(p.identity_chip, "c/son4.6")
        self.assertEqual(p.identity_source, "claude_transcript")

        # Switching models inside the bg session refreshes the chip even if a prior statusline record exists for bg_sid.
        with bg_transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"model": "claude-opus-4-6"}}) + "\n")
        bg_statusline_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="claude-sonnet-4-6",
            effort="high",
            source="claude_statusline",
            session_id=bg_sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
        )
        assert bg_statusline_ident is not None
        raw_line_after_switch = self._make_23_raw_line(
            "%197",
            title="Alfheim.local",
            ident_owner="2.1.341",
            ident_chip=bg_statusline_ident.chip,
            ident_record=bg_statusline_ident.to_record_json(),
        )
        panes2 = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_line_after_switch + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906},
            capture_pane=fake_capture,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(panes2[0].model_id, "claude-opus-4-6")
        self.assertEqual(panes2[0].identity_chip, "c/opus4.6")
        self.assertEqual(panes2[0].identity_source, "claude_transcript")

    def test_attached_bg_pane_falls_back_to_projects_transcript_when_link_scan_path_absent(self) -> None:
        fg_sid = "c71025a4-07a4-4ccf-b039-0c5031cbe800"
        bg_sid = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        bg_cwd = "/Users/demo/project-x"
        slug = re.sub(r"[^A-Za-z0-9]", "-", bg_cwd)
        proj_transcript = self.config_dir / "projects" / slug / f"{bg_sid}.jsonl"
        self._write_transcript(
            proj_transcript,
            {"type": "assistant", "message": {"model": "claude-haiku-4-5"}},
        )

        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": fg_sid,
                "cwd": "/tmp/fg",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid,
                "cwd": bg_cwd,
                "kind": "bg",
                "name": "Projects Fallback Job",
                "jobId": "5058f58b",
                "status": "idle",
            },
        )
        self._write_json(
            "daemon/attach-journal/g1.json",
            {
                "gestureId": "g1",
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "startedAtEpochMs": 1796879345090,
            },
        )
        raw_line = self._make_23_raw_line("%197", title="✳ Projects Fallback Job")
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_line + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906},
            capture_pane=lambda _: "❯ \n",
            process_tty_lookup=lambda pid: "ttys128" if pid == 22636 else "",
        )
        self.assertEqual(panes[0].authority, "claude_bg")
        self.assertEqual(panes[0].session_id, bg_sid)
        self.assertEqual(panes[0].active_path, "")
        self.assertEqual(panes[0].model_id, "claude-haiku-4-5")
        self.assertEqual(panes[0].identity_chip, "c/hai4.5")

    def test_detached_fleet_pane_ignores_stale_parked_job_id_with_zero_captures(self) -> None:
        import agent_identity

        fg_sid = "c71025a4-07a4-4ccf-b039-0c5031cbe800"
        bg_sid = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        fg_cwd = "/Users/demo/fg-repo"
        slug = re.sub(r"[^A-Za-z0-9]", "-", fg_cwd)
        self._write_transcript(
            self.config_dir / "projects" / slug / f"{fg_sid}.jsonl",
            {"type": "assistant", "message": {"model": "claude-opus-4-6"}},
        )

        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": fg_sid,
                "cwd": fg_cwd,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "parkedJobId": "5058f58b",  # Stale parkedJobId while detached in Fleet!
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid,
                "cwd": "/tmp/bg-project",
                "kind": "bg",
                "name": "Codex 开局提 PR 原因",
                "jobId": "5058f58b",
                "status": "busy",
            },
        )
        # No attach-journal file -> detached / in Fleet list.
        stale_bg_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="claude-sonnet-4-6",
            source="claude_transcript",
            session_id=bg_sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
        )
        assert stale_bg_ident is not None
        raw_line = self._make_23_raw_line(
            "%197",
            title="2 awaiting input · claude agents",
            ident_owner="2.1.341",
            ident_chip=stale_bg_ident.chip,
            ident_record=stale_bg_ident.to_record_json(),
        )
        capture_calls: list[str] = []
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_line + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906},
            capture_pane=lambda pane_id: capture_calls.append(pane_id) or "",
            process_tty_lookup=lambda pid: "ttys128" if pid == 22636 else "",
        )
        self.assertEqual(capture_calls, [])
        self.assertEqual(panes[0].session_id, fg_sid)
        self.assertEqual(panes[0].authority, "claude_sessions")
        self.assertEqual(panes[0].cwd, fg_cwd)
        self.assertEqual(panes[0].active_path, "")
        self.assertEqual(panes[0].model_id, "claude-opus-4-6")
        self.assertEqual(panes[0].identity_chip, "c/opus4.6")

    def test_two_panes_attached_to_same_job_b_ignore_stale_parked_job_a_and_support_same_gesture(self) -> None:
        job_a_sid = "aaaaaaaa-1111-4111-8111-111111111111"
        job_b_sid = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        self._write_json(
            "daemon/roster.json",
            {
                "proto": 1,
                "workers": {
                    "ae6bd05f": {"dispatch": {"short": "ae6bd05f", "source": "spare"}},
                    "5058f58b": {"sessionId": job_b_sid, "dispatch": {"short": "5058f58b", "source": "park"}},
                },
            },
        )
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": "c71025a4-07a4-4ccf-b039-0c5031cbe800",
                "cwd": "/tmp/fg1",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "parkedJobId": "aaaaaaaa",  # Stale Job A!
            },
        )
        self._write_json(
            "sessions/22637.json",
            {
                "pid": 22637,
                "sessionId": "d82036b5-07a4-4ccf-b039-0c5031cbe801",
                "cwd": "/tmp/fg2",
                "procStart": "Thu Dec 10 05:07:10 2026",
                "kind": "interactive",
                "tmux": "0:@52.%201",
            },
        )
        self._write_json(
            "sessions/26901.json",
            {
                "pid": 26901,
                "sessionId": job_a_sid,
                "cwd": "/tmp/job-a",
                "kind": "bg",
                "name": "Job A",
                "jobId": "aaaaaaaa",
                "status": "idle",
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": job_b_sid,
                "cwd": "/tmp/job-b",
                "kind": "bg",
                "name": "Job B Shared",
                "jobId": "5058f58b",
                "status": "busy",
            },
        )
        self._write_json(
            "daemon/attach-journal/g1.json",
            {
                "gestureId": "g1",
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "startedAtEpochMs": 1796879345090,
            },
        )
        self._write_json(
            "daemon/attach-journal/g2.json",
            {
                "gestureId": "g2",
                "pid": 22637,
                "procStart": "Thu Dec 10 05:07:10 2026",
                "startedAtEpochMs": 1796879346090,
            },
        )

        # Pane %201 has a modal dialog hiding divider/footer, relying on `previous_binding` in activity_record.
        act_rec_201 = json.dumps(
            {
                "version": 1,
                "claude_bg": {
                    "pane_id": "%201",
                    "fg_pid": 22637,
                    "fg_proc_start": "Thu Dec 10 05:07:10 2026",
                    "gesture_id": "g2",
                    "job_id": "5058f58b",
                    "session_id": job_b_sid,
                },
            }
        )
        tmux_stdout = "\n".join(
            [
                self._make_23_raw_line("%197", window_id="@51", pane_pid="22636", tty="/dev/ttys128", title="Alfheim.local"),
                self._make_23_raw_line(
                    "%201",
                    window_id="@52",
                    window_index="2",
                    pane_pid="22637",
                    tty="/dev/ttys129",
                    title="Alfheim.local",
                    activity_record=act_rec_201,
                ),
            ]
        )

        captures = {
            "%197": "────────── Job B Shared ──────────\n❯ \n",
            "%201": "Approve tool execution? [y/N]\n",
        }
        tmux_calls: list[list[str]] = []

        def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
            tmux_calls.append(args)
            if "capture-pane" in args:
                target = args[args.index("-t") + 1]
                return subprocess.CompletedProcess(args, 0, stdout=captures.get(target, ""), stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=tmux_stdout + "\n", stderr="")

        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        tty_map = {22636: "ttys128", 22637: "ttys129"}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=fake_tmux,
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 22637, 26901, 26906},
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        by_id = {p.pane_id: p for p in panes}
        for pane_id in ("%197", "%201"):
            self.assertEqual(by_id[pane_id].session_id, job_b_sid)
            self.assertEqual(by_id[pane_id].authority, "claude_bg")
            self.assertEqual(by_id[pane_id].title, "Job B Shared")
            self.assertEqual(by_id[pane_id].cwd, "/tmp/job-b")
        # Both attached panes triggered lazy capture-pane through tmux_runner.
        capture_cmds = [c for c in tmux_calls if "capture-pane" in c]
        self.assertEqual(len(capture_cmds), 2)

    def test_sync_live_pane_identities_writes_bg_chip_and_skips_capture_for_unattached_pane(self) -> None:
        from unittest import mock
        import agent_identity

        fg_sid = "c71025a4-07a4-4ccf-b039-0c5031cbe800"
        bg_sid = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        bg_transcript = self.home / "bg.jsonl"
        self._write_transcript(
            bg_transcript,
            {"type": "assistant", "message": {"model": "claude-sonnet-4-6"}},
        )
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": fg_sid,
                "cwd": "/tmp/fg",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
            },
        )
        self._write_json(
            "sessions/22638.json",
            {
                "pid": 22638,
                "sessionId": "e93047c6-07a4-4ccf-b039-0c5031cbe802",
                "cwd": "/tmp/fg-unattached",
                "procStart": "Thu Dec 10 05:06:33 2026",
                "kind": "interactive",
                "tmux": "0:@51.%198",
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid,
                "cwd": "/tmp/bg",
                "kind": "bg",
                "name": "Sync Chip Job",
                "jobId": "5058f58b",
                "status": "busy",
            },
        )
        self._write_json(
            "jobs/5058f58b/state.json",
            {"state": "working", "sessionId": bg_sid, "name": "Sync Chip Job", "cwd": "/tmp/bg", "linkScanPath": str(bg_transcript)},
        )
        self._write_json(
            "daemon/attach-journal/g1.json",
            {"gestureId": "g1", "pid": 22636, "procStart": "Thu Dec 10 05:06:32 2026", "startedAtEpochMs": 1796879345090},
        )

        stale_fg_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="claude-opus-4-6",
            source="claude_statusline",
            session_id=fg_sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
        )
        assert stale_fg_ident is not None
        tmux_stdout = "\n".join(
            [
                self._make_23_raw_line(
                    "%197",
                    pane_pid="22636",
                    tty="/dev/ttys128",
                    ident_owner="2.1.341",
                    ident_chip=stale_fg_ident.chip,
                    ident_record=stale_fg_ident.to_record_json(),
                ),
                self._make_23_raw_line(
                    "%198",
                    pane_index="2",
                    pane_active="0",
                    pane_pid="22638",
                    tty="/dev/ttys129",
                    title="Normal Interactive",
                ),
            ]
        )

        captured_panes: list[str] = []
        written_batches: list[str] = []
        refresh_calls: list[list[str]] = []

        def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
            if "capture-pane" in args:
                target = args[args.index("-t") + 1]
                captured_panes.append(target)
                return subprocess.CompletedProcess(args, 0, stdout="──── Sync Chip Job ────\n❯ \n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=tmux_stdout + "\n", stderr="")

        def fake_subprocess_run(args, *, input=None, **kwargs):
            if "source-file" in args:
                written_batches.append(input or "")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            if "run-shell" in args and "-C" in args:
                refresh_calls.append(list(args))
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="client gone")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")

        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        tty_map = {22636: "ttys128", 22638: "ttys129"}
        with mock.patch.object(live_mod.subprocess, "run", side_effect=fake_subprocess_run):
            changed = live_mod.sync_live_pane_identities(
                environment=env,
                home=self.home,
                tmux_runner=fake_tmux,
                process_exists=lambda pid: pid in {22636, 22638, 26906},
                process_tty_lookup=lambda pid: tty_map.get(pid, ""),
            )
        # Even though best-effort refresh returned rc=1, option writes succeeded -> True!
        self.assertTrue(changed)
        # Only attached pane %197 called capture-pane; unattached %198 paid zero captures.
        self.assertEqual(captured_panes, ["%197"])
        self.assertEqual(len(written_batches), 1)
        self.assertIn("c/son4.6", written_batches[0])
        self.assertIn("@aipane-ident-tone", written_batches[0])
        self.assertIn("if-shell -F -t %197", written_batches[0])
        self.assertNotIn("refresh-client -S", written_batches[0])
        self.assertEqual(len(refresh_calls), 1)
        self.assertIn("refresh-client -S", refresh_calls[0][-1])
        self.assertIn(bg_sid, written_batches[0])

    def test_sync_live_pane_identities_tone_backfill_zero_write_effort_refresh_and_clear(self) -> None:
        from unittest import mock
        import agent_identity
        from agent_activity_contract import (
            PANE_IDENTITY_CHIP_OPTION,
            PANE_IDENTITY_OWNER_OPTION,
            PANE_IDENTITY_RECORD_OPTION,
            PANE_IDENTITY_TONE_OPTION,
        )

        sid = "a1b2c3d4-07a4-4ccf-b039-0c5031cbe800"
        cwd = str(self.home / "tone-sync-ws")
        slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        transcript = self.config_dir / "projects" / slug / f"{sid}.jsonl"
        self._write_transcript(
            transcript,
            {"type": "assistant", "message": {"model": "qwen4-max"}},
        )
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": sid,
                "cwd": cwd,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
            },
        )

        # Build matching identity with existing live process pid/started_at
        existing_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="qwen4-max",
            effort="high",
            source="claude_transcript",
            session_id=sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
            process_pid=22636,
            process_started_at="Thu Dec 10 05:06:32 2026",
        )
        assert existing_ident is not None
        self.assertEqual(existing_ident.tone, "q")

        def make_24_line(
            pane_id: str,
            *,
            cmd: str = "2.1.341",
            ident_owner: str = "",
            ident_chip: str = "",
            ident_record: str = "",
            ident_tone: str = "",
        ) -> str:
            base = self._make_23_raw_line(
                pane_id,
                cmd=cmd,
                cwd=cwd,
                pane_pid="22636",
                tty="/dev/ttys128",
                ident_owner=ident_owner,
                ident_chip=ident_chip,
                ident_record=ident_record,
            )
            parts = base.split(live_mod.FIELD_SEP)
            return live_mod.FIELD_SEP.join((*parts[:-1], ident_tone, parts[-1]))

        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        tty_map = {22636: "ttys128"}

        def run_sync(tmux_lines: list[str], *, refresh: bool = True) -> tuple[bool, list[str], list[list[str]]]:
            batches: list[str] = []
            refreshes: list[list[str]] = []
            stdout = "\n".join(tmux_lines) + "\n"

            def fake_tmux(args: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

            def fake_run(args, *, input=None, **kwargs):
                if "source-file" in args:
                    batches.append(input or "")
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                if "run-shell" in args and "-C" in args:
                    refreshes.append(list(args))
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="")

            with mock.patch.object(live_mod.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(live_mod, "_collect_tty_command_args", return_value={}):
                changed = live_mod.sync_live_pane_identities(
                    environment=env,
                    home=self.home,
                    tmux_runner=fake_tmux,
                    process_exists=lambda pid: pid == 22636,
                    process_tty_lookup=lambda pid: tty_map.get(pid, ""),
                    refresh=refresh,
                )
            return changed, batches, refreshes

        # 1. Existing v1 record with missing @aipane-ident-tone scalar -> backfills ONCE + separate refresh-client -S
        legacy_rec_dict = existing_ident.to_record_dict()
        legacy_rec_dict.pop("tone")
        legacy_rec_dict["effort"] = ""
        changed1, batches1, refreshes1 = run_sync([
            make_24_line(
                "%197",
                ident_owner="2.1.341",
                ident_chip="c/qwen4",
                ident_record=json.dumps(legacy_rec_dict),
                ident_tone="",
            )
        ])
        self.assertTrue(changed1)
        self.assertEqual(len(batches1), 1)
        self.assertIn(f"set-option -pq -t %197 {PANE_IDENTITY_TONE_OPTION} q", batches1[0])
        self.assertNotIn(f"set-option -pq -t %197 {PANE_IDENTITY_OWNER_OPTION}", batches1[0])
        self.assertNotIn(f"set-option -pq -t %197 {PANE_IDENTITY_CHIP_OPTION}", batches1[0])
        self.assertNotIn("refresh-client -S", batches1[0])
        self.assertEqual(len(refreshes1), 1)
        self.assertIn("refresh-client -S", refreshes1[0][-1])
        # Preserved process_started_at AND tone="q" inside record JSON
        self.assertIn('"tone":"q"', batches1[0])
        self.assertIn("Thu Dec 10 05:06:32 2026", batches1[0])

        # 1b. refresh=False skips separate refresh-client -S
        changed1b, batches1b, refreshes1b = run_sync([
            make_24_line(
                "%197",
                ident_owner="2.1.341",
                ident_chip="c/qwen4",
                ident_record=json.dumps(legacy_rec_dict),
                ident_tone="",
            )
        ], refresh=False)
        self.assertTrue(changed1b)
        self.assertEqual(len(batches1b), 1)
        self.assertEqual(refreshes1b, [])

        # 2. Fully synced pane (matching owner, chip, tone, semantic_key) -> STRICT ZERO WRITES!
        synced_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="qwen4-max",
            effort="",
            source="claude_transcript",
            session_id=sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
            process_pid=22636,
            process_started_at="Thu Dec 10 05:06:32 2026",
        )
        assert synced_ident is not None
        changed2, batches2, refreshes2 = run_sync([
            make_24_line(
                "%197",
                ident_owner="2.1.341",
                ident_chip="c/qwen4",
                ident_record=synced_ident.to_record_json(),
                ident_tone="q",
            )
        ])
        self.assertFalse(changed2)
        self.assertEqual(batches2, [])
        self.assertEqual(refreshes2, [])

        # 3. Effort-only change (owner, chip, tone unchanged) -> writes record ONLY, NO refresh-client -S!
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({
                    "type": "user",
                    "message": {"content": "<command-name>/effort</command-name><command-args>max</command-args>"},
                }) + "\n"
            )
        changed3, batches3, refreshes3 = run_sync([
            make_24_line(
                "%197",
                ident_owner="2.1.341",
                ident_chip="c/qwen4",
                ident_record=synced_ident.to_record_json(),
                ident_tone="q",
            )
        ])
        self.assertTrue(changed3)
        self.assertEqual(len(batches3), 1)
        self.assertIn(f"set-option -pq -t %197 {PANE_IDENTITY_RECORD_OPTION}", batches3[0])
        self.assertIn('"effort":"max"', batches3[0])
        self.assertNotIn(f"set-option -pq -t %197 {PANE_IDENTITY_OWNER_OPTION}", batches3[0])
        self.assertNotIn(f"set-option -pq -t %197 {PANE_IDENTITY_CHIP_OPTION}", batches3[0])
        self.assertNotIn(f"set-option -pq -t %197 {PANE_IDENTITY_TONE_OPTION}", batches3[0])
        self.assertEqual(refreshes3, [])

        # 4. Exited back to shell (`zsh`) with stale tone -> CAS-guarded unset + separate refresh-client -S
        changed4, batches4, refreshes4 = run_sync([
            make_24_line(
                "%197",
                cmd="zsh",
                ident_owner="",
                ident_chip="",
                ident_record="",
                ident_tone="q",
            )
        ])
        self.assertTrue(changed4)
        self.assertEqual(len(batches4), 1)
        self.assertIn("if-shell -F -t %197", batches4[0])
        self.assertIn(f"-u -t %197 {PANE_IDENTITY_TONE_OPTION}", batches4[0])
        self.assertEqual(len(refreshes4), 1)

        # 5. Bug #3: Opaque model_id ("deployment-1234") originally classified from long display_name
        #    ("Claude Sonnet 4.5 Extended") retains tone="c" with ZERO writes & ZERO oscillation!
        opaque_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="deployment-1234",
            display_name="Claude Sonnet 4.5 Extended",
            effort="high",
            source="claude_statusline",
            session_id=sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
            process_pid=22636,
            process_started_at="Thu Dec 10 05:06:32 2026",
        )
        assert opaque_ident is not None
        self.assertEqual(opaque_ident.tone, "c")
        self.assertEqual(opaque_ident.model_display, "deployment-1234")
        changed5, batches5, refreshes5 = run_sync([
            make_24_line(
                "%197",
                ident_owner="2.1.341",
                ident_chip=opaque_ident.chip,
                ident_record=opaque_ident.to_record_json(),
                ident_tone="c",
            )
        ])
        self.assertFalse(changed5)
        self.assertEqual(batches5, [])
        self.assertEqual(refreshes5, [])

    def test_sync_live_pane_identities_real_tmux_cas_guards_write_and_cleanup_races(self) -> None:
        if not shutil.which("tmux"):
            self.skipTest("tmux is required")
        from unittest import mock
        import agent_identity
        from agent_activity_contract import (
            PANE_IDENTITY_CHIP_OPTION,
            PANE_IDENTITY_OWNER_OPTION,
            PANE_IDENTITY_RECORD_OPTION,
            PANE_IDENTITY_TONE_OPTION,
        )

        sock = f"aipane-sync-cas-{os.getpid()}-{id(self)}"
        base_env = {k: v for k, v in os.environ.items() if k not in {"TMUX", "TMUX_PANE"}}
        env = {**base_env, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}

        def wt(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["tmux", "-L", sock, *args], capture_output=True, text=True, env=base_env, check=True)

        try:
            wt("new-session", "-d", "-s", "t", "-n", "w", "sleep 120")
            p1 = wt("display-message", "-p", "-t", "t:w.1", "#{pane_id}").stdout.strip()
            p1_tty = wt("display-message", "-p", "-t", p1, "#{pane_tty}").stdout.strip()
            p1_pid = wt("display-message", "-p", "-t", p1, "#{pane_pid}").stdout.strip()
            p1_sock = wt("display-message", "-p", "-t", p1, "#{socket_path}").stdout.strip()
            p1_srv = wt("display-message", "-p", "-t", p1, "#{pid}").stdout.strip()
            p1_cmd = wt("display-message", "-p", "-t", p1, "#{pane_current_command}").stdout.strip()

            # Build old v1 Qwen record (containing braces, commas, quotes, apostrophe, hash, semicolon)
            old_qwen = agent_identity.build_pane_identity(
                harness="claude",
                owner=p1_cmd,
                model_id="qwen4-max",
                display_name="Qwen's {4}, #1; \"Max\"",
                source="claude_statusline",
                session_id="sess-qwen",
                pane_id=p1,
                pane_tty=p1_tty,
                socket_path=p1_sock,
                server_pid=p1_srv,
            )
            new_kimi = agent_identity.build_pane_identity(
                harness="claude",
                owner=p1_cmd,
                model_id="kimi-k3",
                display_name="Kimi K3",
                source="claude_statusline",
                session_id="sess-kimi",
                pane_id=p1,
                pane_tty=p1_tty,
                socket_path=p1_sock,
                server_pid=p1_srv,
            )
            assert old_qwen is not None and new_kimi is not None
            old_qwen_v1 = old_qwen.to_record_dict()
            old_qwen_v1.pop("tone")
            old_qwen_json = json.dumps(old_qwen_v1, ensure_ascii=False, separators=(",", ":"))

            # Seed pane with old v1 Qwen (missing @aipane-ident-tone)
            wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_OWNER_OPTION, p1_cmd)
            wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_CHIP_OPTION, old_qwen.chip)
            wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_RECORD_OPTION, old_qwen_json)

            # Simulate concurrent hook writing Kimi AFTER list_raw_panes snapshot, BEFORE source-file -!
            real_resolve = live_mod._resolve_raw_panes

            def resolve_then_concurrent_kimi(raw_panes, **kwargs):
                # Inject concurrent hook update into live tmux before sync writes!
                wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_CHIP_OPTION, new_kimi.chip)
                wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_TONE_OPTION, new_kimi.tone)
                wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_RECORD_OPTION, new_kimi.to_record_json())
                return [
                    live_mod.LivePaneSession(
                        pane_id=p1,
                        coord="t:0.1",
                        session_name="t",
                        window_id="@0",
                        window_index="0",
                        window_name="w",
                        pane_index="1",
                        pane_active=True,
                        window_active=True,
                        current_command=p1_cmd,
                        cwd=str(self.home),
                        pane_tty=p1_tty,
                        pane_title="",
                        agent="claude",
                        agent_alias="claude",
                        session_id="sess-qwen",
                        title="",
                        authority="claude_sessions",
                        model_id="qwen4-max",
                        model_display="Qwen 4 Max",
                        model_short="qwen4",
                        identity_chip="c/qwen4",
                        identity_source="claude_statusline",
                    )
                ]

            with mock.patch.object(live_mod, "_resolve_raw_panes", side_effect=resolve_then_concurrent_kimi):
                live_mod.sync_live_pane_identities(environment=env, home=self.home, socket_name=sock, refresh=False)

            # Live tmux MUST keep Kimi intact — stale Qwen backfill was skipped by CAS!
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_CHIP_OPTION}}}").stdout.strip(), "c/k3")
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(), "k")
            rec_after = agent_identity.PaneIdentity.from_record_json(
                wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip()
            )
            assert rec_after is not None
            self.assertEqual(rec_after.model_id, "kimi-k3")
            # Temporary CAS hidden env var must be cleaned up
            self.assertNotIn("_AIPANE_IDENT_CAS_", wt("show-environment", "-gh").stdout)

            # Subtest B: Cleanup race — snapshot sees Kimi as non-agent (`desired is None`),
            # concurrent hook switches to Qwen before source-file -> cleanup CAS skips, Qwen survives!
            def resolve_non_agent_then_concurrent_qwen(raw_panes, **kwargs):
                wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_CHIP_OPTION, old_qwen.chip)
                wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_TONE_OPTION, old_qwen.tone)
                wt("set-option", "-pq", "-t", p1, PANE_IDENTITY_RECORD_OPTION, old_qwen.to_record_json())
                return []

            with mock.patch.object(live_mod, "_resolve_raw_panes", side_effect=resolve_non_agent_then_concurrent_qwen):
                live_mod.sync_live_pane_identities(environment=env, home=self.home, socket_name=sock, refresh=False)

            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_CHIP_OPTION}}}").stdout.strip(), "c/qwen4")
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(), "q")

            # Subtest C: No concurrent mutation -> CAS matches and cleanup genuinely clears options!
            with mock.patch.object(live_mod, "_resolve_raw_panes", return_value=[]):
                self.assertTrue(
                    live_mod.sync_live_pane_identities(environment=env, home=self.home, socket_name=sock, refresh=False)
                )
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_CHIP_OPTION}}}").stdout.strip(), "")
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(), "")
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip(), "")

            # Subtest D: No concurrent mutation -> CAS matches and normal write persists tricky JSON verbatim!
            tricky_session = live_mod.LivePaneSession(
                pane_id=p1,
                coord="t:0.1",
                session_name="t",
                window_id="@0",
                window_index="0",
                window_name="w",
                pane_index="1",
                pane_active=True,
                window_active=True,
                current_command=p1_cmd,
                cwd=str(self.home),
                pane_tty=p1_tty,
                pane_title="",
                agent="claude",
                agent_alias="claude",
                session_id="sess's,{\"#1\"};$x",
                title="",
                authority="claude_sessions",
                model_id="qwen4-max",
                model_display="Qwen 4 Max",
                model_short="qwen4",
                identity_chip="c/qwen4",
                identity_source="claude_statusline",
            )
            with mock.patch.object(live_mod, "_resolve_raw_panes", return_value=[tricky_session]):
                self.assertTrue(
                    live_mod.sync_live_pane_identities(environment=env, home=self.home, socket_name=sock, refresh=False)
                )
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_CHIP_OPTION}}}").stdout.strip(), "c/qwen4")
            self.assertEqual(wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_TONE_OPTION}}}").stdout.strip(), "q")
            rec_tricky = agent_identity.PaneIdentity.from_record_json(
                wt("display-message", "-p", "-t", p1, f"#{{{PANE_IDENTITY_RECORD_OPTION}}}").stdout.strip()
            )
            assert rec_tricky is not None
            self.assertEqual(rec_tricky.session_id, "sess's,{\"#1\"};$x")
            self.assertNotIn("_AIPANE_IDENT_CAS_", wt("show-environment", "-gh").stdout)
            _ = (real_resolve, p1_pid)
        finally:
            subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, env=base_env, check=False)

    def test_direct_claude_attach_without_foreground_session_json_resolves_bg_session_and_chip(self) -> None:
        bg_sid = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        bg_cwd = str(self.home / "direct-attach-ws")
        bg_transcript = self.home / "direct-attach.jsonl"
        self._write_transcript(
            bg_transcript,
            {"type": "assistant", "message": {"model": "claude-sonnet-4-6"}},
        )
        # NO foreground sessions/31001.json! Only live bg worker + attach-journal for PID 31001.
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid,
                "cwd": bg_cwd,
                "startedAt": 1796879336546,
                "procStart": "Thu Dec 10 05:08:56 2026",
                "version": "2.1.341",
                "kind": "bg",
                "name": "Direct Attach Job",
                "jobId": "5058f58b",
                "status": "busy",
                "statusUpdatedAt": 1796879497917,
            },
        )
        self._write_json(
            "jobs/5058f58b/state.json",
            {
                "state": "working",
                "sessionId": bg_sid,
                "name": "Direct Attach Job",
                "cwd": bg_cwd,
                "linkScanPath": str(bg_transcript),
            },
        )
        self._write_json(
            "daemon/attach-journal/direct-g1.json",
            {
                "gestureId": "direct-g1",
                "surface": "attach",
                "startedAtEpochMs": 1796879350000,
                "pid": 31001,
                "procStart": "Thu Dec 10 05:10:00 2026",
            },
        )
        raw_line = self._make_23_raw_line(
            "%210",
            pane_pid="31001",
            tty="/dev/ttys210",
            title="Alfheim.local",
        )
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_line + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {31001, 26906},
            capture_pane=lambda _: "──────── Direct Attach Job ────────\n❯ \n",
            process_tty_lookup=lambda pid: "ttys210" if pid == 31001 else "",
        )
        self.assertEqual(len(panes), 1)
        p = panes[0]
        self.assertEqual(p.agent, "claude")
        self.assertEqual(p.session_id, bg_sid)
        self.assertEqual(p.authority, "claude_bg")
        self.assertEqual(p.cwd, bg_cwd)
        self.assertEqual(p.title, "Direct Attach Job")
        self.assertEqual(p.active_path, str(bg_transcript))
        self.assertEqual(p.model_id, "claude-sonnet-4-6")
        self.assertEqual(p.identity_chip, "c/son4.6")

    def test_attached_pane_with_ambiguous_duplicate_workers_never_falls_back_to_stale_foreground(self) -> None:
        import agent_identity

        fg_sid = "c71025a4-07a4-4ccf-b039-0c5031cbe800"
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": fg_sid,
                "cwd": "/tmp/stale-fg",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "parkedJobId": "aaaaaaaa",
            },
        )
        # Two distinct live bg workers sharing the exact same title -> ambiguous divider!
        self._write_json(
            "sessions/26901.json",
            {
                "pid": 26901,
                "sessionId": "aaaaaaaa-1111-4111-8111-111111111111",
                "cwd": "/tmp/dup-a",
                "kind": "bg",
                "name": "Duplicate Task",
                "jobId": "aaaaaaaa",
                "status": "busy",
            },
        )
        self._write_json(
            "sessions/26902.json",
            {
                "pid": 26902,
                "sessionId": "bbbbbbbb-2222-4222-8222-222222222222",
                "cwd": "/tmp/dup-b",
                "kind": "bg",
                "name": "Duplicate Task",
                "jobId": "bbbbbbbb",
                "status": "busy",
            },
        )
        self._write_json(
            "daemon/attach-journal/new-g2.json",
            {
                "gestureId": "new-g2",
                "surface": "fleet",
                "startedAtEpochMs": 1796879400000,
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
            },
        )
        stale_fg_ident = agent_identity.build_pane_identity(
            harness="claude",
            owner="2.1.341",
            model_id="claude-opus-4-6",
            source="claude_statusline",
            session_id=fg_sid,
            pane_id="%197",
            pane_tty="/dev/ttys128",
            socket_path=self.sock,
            server_pid=self.srv,
        )
        assert stale_fg_ident is not None
        raw_line = self._make_23_raw_line(
            "%197",
            title="Duplicate Task",
            ident_owner="2.1.341",
            ident_chip=stale_fg_ident.chip,
            ident_record=stale_fg_ident.to_record_json(),
        )
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_line + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26901, 26902},
            capture_pane=lambda _: "──────── Duplicate Task ────────\n❯ \n",
            process_tty_lookup=lambda pid: "ttys128" if pid == 22636 else "",
        )
        self.assertEqual(len(panes), 1)
        p = panes[0]
        self.assertEqual(p.agent, "claude")
        # Must NOT fall back to old parked foreground session or stale foreground model chip.
        self.assertEqual(p.session_id, "")
        self.assertEqual(p.authority, "")
        self.assertEqual(p.model_id, "")
        self.assertEqual(p.identity_chip, "c")

    def test_cross_server_pane_id_and_target_collision_strictly_isolated_by_target_and_tty(self) -> None:
        bg_sid_a = "5058f58b-8abe-40ed-8cf7-f192f278d275"
        fg_sid_b = "f2f2f2f2-07a4-4ccf-b039-0c5031cbe899"
        # Server A: 0:@51.%197 on ttys128 attached to bg job A.
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": "c71025a4-07a4-4ccf-b039-0c5031cbe800",
                "cwd": "/tmp/srv-a",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "statusUpdatedAt": 1796879275364,
            },
        )
        # Server B: same pane_id %197, different tmux_target other:@9.%197 and different TTY ttys999.
        self._write_json(
            "sessions/33333.json",
            {
                "pid": 33333,
                "sessionId": fg_sid_b,
                "cwd": "/tmp/srv-b",
                "procStart": "Thu Dec 10 05:06:40 2026",
                "kind": "interactive",
                "tmux": "other:@9.%197",
                "statusUpdatedAt": 1796879275365,
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid_a,
                "cwd": "/tmp/job-srv-a",
                "kind": "bg",
                "name": "Server A Bg Job",
                "jobId": "5058f58b",
                "status": "busy",
            },
        )
        self._write_json(
            "daemon/attach-journal/g-srv-a.json",
            {
                "gestureId": "g-srv-a",
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "startedAtEpochMs": 1796879345090,
            },
        )

        # Case 1: Querying Server B's pane %197 (other:@9.%197 on ttys999) must NOT match Server A's bg job.
        raw_srv_b = self._make_23_raw_line(
            "%197",
            session="other",
            window_id="@9",
            pane_pid="33333",
            tty="/dev/ttys999",
            title="Server A Bg Job",
        )
        # Case 2: Even same tmux_target 0:@51.%197 on a DIFFERENT server's TTY ttys888 must be rejected by TTY!
        raw_same_target_diff_tty = self._make_23_raw_line(
            "%197",
            session="0",
            window_id="@51",
            pane_pid="44444",
            tty="/dev/ttys888",
            title="Server A Bg Job",
        )

        tty_map = {22636: "ttys128", 33333: "ttys999", 44444: "ttys888"}
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        captures: list[str] = []

        panes_b = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_srv_b + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 33333, 26906},
            capture_pane=lambda pid: captures.append(pid) or "──── Server A Bg Job ────\n❯ \n",
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(captures, [])
        self.assertEqual(panes_b[0].authority, "claude_sessions")
        self.assertEqual(panes_b[0].session_id, fg_sid_b)

        panes_diff_tty = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_same_target_diff_tty + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 44444, 26906},
            capture_pane=lambda pid: captures.append(pid) or "──── Server A Bg Job ────\n❯ \n",
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(captures, [])
        self.assertEqual(panes_diff_tty[0].authority, "")
        self.assertEqual(panes_diff_tty[0].session_id, "")

    def test_cross_server_foreground_fallback_respects_tty_and_preserves_older_server_b_session(self) -> None:
        from unittest import mock

        fg_sid_a = "aaaaaaaa-07a4-4ccf-b039-0c5031cbe801"
        fg_sid_b = "bbbbbbbb-07a4-4ccf-b039-0c5031cbe802"
        bg_sid_a = "5058f58b-8abe-40ed-8cf7-f192f278d275"

        # Server A: newer foreground session at 0:@51.%197 (ttys128) + active bg attach.
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": fg_sid_a,
                "cwd": "/tmp/server-a-fg",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "updatedAt": 1796879900000,
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": bg_sid_a,
                "cwd": "/tmp/server-a-bg",
                "kind": "bg",
                "name": "Server A Bg",
                "jobId": "5058f58b",
                "status": "busy",
            },
        )
        self._write_json(
            "daemon/attach-journal/g-srv-a.json",
            {
                "gestureId": "g-srv-a",
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
                "startedAtEpochMs": 1796879910000,
            },
        )
        # Server B: OLDER foreground session at the EXACT SAME target 0:@51.%197 (ttys228).
        sess_b_path = self._write_json(
            "sessions/33333.json",
            {
                "pid": 33333,
                "sessionId": fg_sid_b,
                "cwd": "/tmp/server-b-fg",
                "procStart": "Thu Dec 10 05:05:00 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "updatedAt": 1796879100000,
            },
        )

        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        tty_map = {22636: "ttys128", 33333: "ttys228"}
        raw_srv_b = self._make_23_raw_line(
            "%197",
            session="0",
            window_id="@51",
            pane_pid="33333",
            cwd="/tmp/pane-b-default",
            tty="/dev/ttys228",
            title="Server B Interactive",
        )

        # 1. Server B resolves to Server B's OWN older foreground session (never Server A's newer fg or bg).
        panes_b = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_srv_b + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906, 33333},
            capture_pane=lambda _: "──── Server A Bg ────\n❯ \n",
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(len(panes_b), 1)
        self.assertEqual(panes_b[0].authority, "claude_sessions")
        self.assertEqual(panes_b[0].session_id, fg_sid_b)
        self.assertEqual(panes_b[0].cwd, "/tmp/server-b-fg")

        # 2. Same Server B pane moved to another window/session name (work:@66.%197, same ttys228) still resolves fg_sid_b!
        raw_srv_b_moved = self._make_23_raw_line(
            "%197",
            session="work",
            window_id="@66",
            pane_pid="33333",
            cwd="/tmp/pane-b-default",
            tty="/dev/ttys228",
            title="Server B Moved",
        )
        panes_b_moved = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_srv_b_moved + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906, 33333},
            capture_pane=lambda _: "──── Server A Bg ────\n❯ \n",
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(panes_b_moved[0].authority, "claude_sessions")
        self.assertEqual(panes_b_moved[0].session_id, fg_sid_b)
        self.assertEqual(panes_b_moved[0].cwd, "/tmp/server-b-fg")

        # 3. Default runtime batched `ps` path verifies TTY in a single ps call and isolates Server B cleanly.
        ps_calls: list[list[str]] = []

        def fake_subprocess_run(args, **kwargs):
            if args and args[0] == "ps":
                ps_calls.append(list(args))
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout="22636 ttys128\n33333 ttys228\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")

        with mock.patch.object(live_mod, "_default_process_exists", side_effect=lambda pid: pid in {22636, 26906, 33333}), \
             mock.patch.object(live_mod.subprocess, "run", side_effect=fake_subprocess_run):
            panes_batched = live_mod.list_live_panes(
                environment=env,
                home=self.home,
                tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_srv_b + "\n", stderr=""),
                ps_runner=lambda _: "",
                capture_pane=lambda _: "──── Server A Bg ────\n❯ \n",
            )
        self.assertEqual(len(ps_calls), 1)
        self.assertEqual(ps_calls[0][:2], ["ps", "-p"])
        self.assertEqual(panes_batched[0].authority, "claude_sessions")
        self.assertEqual(panes_batched[0].session_id, fg_sid_b)
        self.assertEqual(panes_batched[0].cwd, "/tmp/server-b-fg")

        # 4. If Server B has NO foreground session file of its own, it MUST NOT inherit Server A's foreground session.
        sess_b_path.unlink()
        panes_b_empty = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_srv_b + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26906, 33333},
            capture_pane=lambda _: "──── Server A Bg ────\n❯ \n",
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        self.assertEqual(panes_b_empty[0].authority, "")
        self.assertEqual(panes_b_empty[0].session_id, "")
        self.assertEqual(panes_b_empty[0].cwd, "/tmp/pane-b-default")

    def test_claude_bg_prior_blocks_stale_pane_title_rebind_on_new_gesture_modal(self) -> None:
        job_a = "aaaaaaaa"
        job_b = "5058f58b"
        sid_a = f"{job_a}-1111-4111-8111-111111111111"
        sid_b = f"{job_b}-8abe-40ed-8cf7-f192f278d275"
        self._write_json(
            "sessions/22636.json",
            {
                "pid": 22636,
                "sessionId": "c71025a4-07a4-4ccf-b039-0c5031cbe800",
                "cwd": "/tmp/fg",
                "procStart": "Thu Dec 10 05:06:32 2026",
                "kind": "interactive",
                "tmux": "0:@51.%197",
                "parkedJobId": job_a,
            },
        )
        self._write_json(
            "sessions/26901.json",
            {
                "pid": 26901,
                "sessionId": sid_a,
                "cwd": "/tmp/job-a",
                "kind": "bg",
                "name": "Task A",
                "jobId": job_a,
                "status": "idle",
            },
        )
        self._write_json(
            "sessions/26906.json",
            {
                "pid": 26906,
                "sessionId": sid_b,
                "cwd": "/tmp/job-b",
                "kind": "bg",
                "name": "Task B",
                "jobId": job_b,
                "status": "busy",
            },
        )
        self._write_json(
            "daemon/attach-journal/g2.json",
            {
                "gestureId": "g2",
                "surface": "fleet",
                "startedAtEpochMs": 1796879400000,
                "pid": 22636,
                "procStart": "Thu Dec 10 05:06:32 2026",
            },
        )
        act_rec = json.dumps(
            {
                "version": 1,
                "claude_bg_prior": {
                    "job_id": job_a,
                    "name": "Task A",
                    "gesture_id": "g1",
                },
            }
        )
        raw_line = self._make_23_raw_line(
            "%197",
            pane_pid="22636",
            tty="/dev/ttys128",
            title="✳ Task A",
            activity_record=act_rec,
        )
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}
        panes = live_mod.list_live_panes(
            environment=env,
            home=self.home,
            tmux_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_line + "\n", stderr=""),
            ps_runner=lambda _: "",
            process_exists=lambda pid: pid in {22636, 26901, 26906},
            capture_pane=lambda _: "Approve tool execution? [y/N]\n",
            process_tty_lookup=lambda pid: "ttys128" if pid == 22636 else "",
        )
        # Must stay unconfirmed (not rebind to stale Job A via pane_title, and not fall back to parked foreground).
        self.assertEqual(panes[0].session_id, "")
        self.assertEqual(panes[0].authority, "")
        self.assertEqual(panes[0].identity_chip, "c")


class PickerAndTmuxIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.socket = f"aipane-pick-test-{os.getpid()}-{id(self)}"
        self.tmp = tempfile.TemporaryDirectory(prefix="aipane-pick-e2e-")
        self.home = Path(self.tmp.name)
        self.state_dir = self.home / ".local/share/aipane"
        self.env = os.environ.copy()
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env.update(
            {
                "HOME": str(self.home),
                "AIPANE_STATE_DIR": str(self.state_dir),
                "AIPANE_TMUX": f"tmux -L {self.socket}",
                "SSH_CONNECTION": "1",  # prevent touching host macOS pbcopy during tests
                "TERM": "xterm-256color",
            }
        )
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "work", "-n", "main", "-x", "100", "-y", "30", "cat")
        self.p1 = self.tmux("display-message", "-p", "-t", "work:0", "#{pane_id}").stdout.strip()
        self.w1 = self.tmux("display-message", "-p", "-t", "work:0", "#{window_id}").stdout.strip()
        self.sock_path = self.tmux("display-message", "-p", "#{socket_path}").stdout.strip()
        self.srv_pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()

    def tearDown(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], check=False, capture_output=True)
        self.tmp.cleanup()

    def tmux(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", "-L", self.socket, *args],
            check=check,
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_picker_formatting_and_spatial_order(self) -> None:
        picker = _load_picker_module()
        single = [["live", "%1", "agy", "1111-aaaa", "0:4.1", "display"]]
        multi = [
            ["live", "%1", "agy", "1111-aaaa", "0:4.1", "display1"],
            ["live", "%2", "codex", "2222-bbbb", "0:4.3", "display2"],
            ["disk", "-", "agy", "ide/3333-cccc", "IDE", "display3"],
        ]
        self.assertEqual(picker.format_injection_payload(single), "agy:1111-aaaa")
        multi_out = picker.format_injection_payload(multi)
        self.assertNotIn("\n", multi_out)
        self.assertEqual(
            multi_out,
            "agy:1111-aaaa codex:2222-bbbb agy:ide/3333-cccc",
        )
        self.assertEqual(picker.format_copy_payload(single), "agy:1111-aaaa")
        self.assertEqual(
            picker.format_copy_payload(multi),
            "agy:1111-aaaa\ncodex:2222-bbbb\nagy:ide/3333-cccc",
        )
        # Raw mode outputs verbatim session_id (preserving storage domain prefixes like ide/<uuid>).
        self.assertEqual(picker.format_injection_payload(single, raw=True), "1111-aaaa")
        self.assertEqual(
            picker.format_injection_payload(multi, raw=True),
            "1111-aaaa 2222-bbbb ide/3333-cccc",
        )
        self.assertEqual(picker.format_copy_payload(single, raw=True), "1111-aaaa")
        self.assertEqual(
            picker.format_copy_payload(multi, raw=True),
            "1111-aaaa\n2222-bbbb\nide/3333-cccc",
        )

        # Visual (pane_top, pane_left) ordering keeps self in its true screen position.
        p_br = live_mod.LivePaneSession(
            pane_id="%4", coord="0:1.4", session_name="0", window_id="@1", window_index="1",
            window_name="w", pane_index="4", pane_active=False, window_active=True,
            current_command="agy", cwd="/tmp", pane_tty="/dev/ttys4", pane_title="br",
            agent="antigravity", agent_alias="agy", session_id="sid-4", title="br",
            authority="agy_runtime", pane_top=15, pane_left=60,
        )
        p_tl_self = live_mod.LivePaneSession(
            pane_id="%1", coord="0:1.1", session_name="0", window_id="@1", window_index="1",
            window_name="w", pane_index="1", pane_active=True, window_active=True,
            current_command="agy", cwd="/tmp", pane_tty="/dev/ttys1", pane_title="tl",
            agent="antigravity", agent_alias="agy", session_id="sid-1", title="tl",
            authority="agy_runtime", pane_top=0, pane_left=0,
        )
        p_tr = live_mod.LivePaneSession(
            pane_id="%2", coord="0:1.2", session_name="0", window_id="@1", window_index="1",
            window_name="w", pane_index="2", pane_active=False, window_active=True,
            current_command="codex", cwd="/tmp", pane_tty="/dev/ttys2", pane_title="tr",
            agent="codex", agent_alias="codex", session_id="sid-2", title="tr",
            authority="codex_lsof", pane_top=0, pane_left=60,
        )
        ordered = sorted([p_br, p_tr, p_tl_self], key=picker._spatial_sort_key)
        self.assertEqual([p.pane_id for p in ordered], ["%1", "%2", "%4"])

    def test_global_waits_come_before_local_work_with_matching_border_badges(self) -> None:
        from unittest import mock
        self.env.pop("NO_COLOR", None)  # This case asserts coloured badges.
        picker = _load_picker_module()
        self.tmux("source-file", str(ROOT / "conf/tmux-workstation.conf"))
        other = self.tmux("new-window", "-dP", "-F", "#{pane_id}", "cat").stdout.strip()
        local = self.tmux("split-window", "-dP", "-t", self.p1, "-F", "#{pane_id}", "cat").stdout.strip()
        for pane in (local, other):
            self.tmux("set-option", "-p", "-t", pane, "@tmux-window-wrap-activity", "cat")
        self.tmux("set-option", "-p", "-t", other, "@tmux-window-wrap-waiting", "cat")
        rows = live_mod.list_live_panes(only_agents=False, environment=self.env)
        for item in rows:
            border = self.tmux("display-message", "-p", "-t", item.pane_id, "#{E:pane-border-format}").stdout
            for state, label in (("waiting", " ? "), ("busy", " * ")):
                self.assertEqual(label in border, item.activity == state)
        from dataclasses import replace
        import io
        class Buffer(io.StringIO):
            def close(self): pass
        stream = Buffer()
        with mock.patch.object(picker.live_sessions, "list_live_panes", return_value=[
            replace(item, agent="codex", session_id="session-" + item.pane_id) for item in rows
        ]):
            picker._stream_candidates(stream, origin_pane=self.p1, origin_window=self.w1,
                                      env=self.env, include_disk=False)
        emitted = [line.split("\t") for line in stream.getvalue().splitlines()]
        self.assertEqual([row[1] for row in emitted], [other, local, self.p1])
        self.assertIn(picker.ACTIVITY_BADGES["waiting"], emitted[0][5])
        self.assertIn(picker.ACTIVITY_BADGES["busy"], emitted[1][5])
        for badge in picker.ACTIVITY_BADGES.values():
            self.assertNotIn(badge, emitted[2][5])
        self.tmux("set-option", "-p", "-t", other, "@tmux-window-wrap-activity", "old-owner")
        self.assertEqual(self.tmux("display-message", "-p", "-t", other, "#{E:@aipane-pane-state}").stdout, "\n")

    def test_picker_enter_injects_without_clobbering_default_buffer_and_ctrl_y_copies_ref(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is required for live pane integration test")

        # Pre-seed default tmux paste buffer to verify Inject leaves it untouched.
        self.tmux("set-buffer", "PRESERVED_CLIPBOARD")

        # Seed a second pane running node + a valid dsh runtime session file.
        p2 = self.tmux(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "-t", self.p1,
            node_bin, "-e", "setTimeout(() => {}, 60000)",
        ).stdout.strip()
        p2_pid = int(self.tmux("display-message", "-p", "-t", p2, "#{pane_pid}").stdout.strip())
        dsh_sid = "dsh-aaaaaaaa-4aaa-8aaa"
        rt = self.home / ".dsh/aipane/sessions" / f"{p2_pid}.json"
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt.write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": p2_pid,
                    "pane_id": p2,
                    "socket": self.sock_path,
                    "server_pid": self.srv_pid,
                    "session_id": dsh_sid,
                    "cwd": str(self.home),
                    "updated_at": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )

        # Fake fzf #1: Inject (Ctrl+O / Tab+Enter) selects first data row (line 2 after header row).
        fake_fzf_inject = self.home / "fzf-inject"
        fake_fzf_inject.write_text("#!/bin/sh\nline=$(sed -n '2p')\nprintf 'inject\\n%s\\n' \"$line\"\n", encoding="utf-8")
        fake_fzf_inject.chmod(0o755)

        run_env = {
            **self.env,
            "AIPANE_FZF_BIN": str(fake_fzf_inject),
            "AIPANE_PICKER_ORIGIN_PANE": self.p1,
            "AIPANE_PICKER_ORIGIN_WINDOW": self.w1,
            "AIPANE_PICKER_SKIP_DISK": "1",
        }
        res = subprocess.run([str(PICKER_BIN)], env=run_env, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)

        # Wait briefly for cat in p1 to echo pasted text.
        deadline = time.monotonic() + 2.0
        captured = ""
        while time.monotonic() < deadline:
            captured = self.tmux("capture-pane", "-p", "-t", self.p1).stdout
            if f"dsh:{dsh_sid}" in captured:
                break
            time.sleep(0.05)
        self.assertIn(f"dsh:{dsh_sid}", captured)
        # Default tmux paste buffer must NOT have been overwritten by Inject.
        self.assertEqual(self.tmux("show-buffer").stdout, "PRESERVED_CLIPBOARD")
        # Transient buffer must be cleaned up.
        bufs = self.tmux("list-buffers", "-F", "#{buffer_name}", check=False).stdout
        self.assertNotIn("aipane-pick-", bufs)

        # Fake fzf #2: Ctrl+Y copies '<agent>:<sid>' ref to clipboard + tmux buffer.
        fake_fzf_yank = self.home / "fzf-yank"
        fake_fzf_yank.write_text("#!/bin/sh\nline=$(sed -n '2p')\nprintf 'ctrl-y\\n%s\\n' \"$line\"\n", encoding="utf-8")
        fake_fzf_yank.chmod(0o755)
        run_env["AIPANE_FZF_BIN"] = str(fake_fzf_yank)
        res2 = subprocess.run([str(PICKER_BIN)], env=run_env, capture_output=True, text=True, check=False)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(self.tmux("show-buffer").stdout, f"dsh:{dsh_sid}")

        # Direct yank defaults to '<agent>:<sid>' ref and supports explicit --format raw.
        out_ref, code_ref = sessions_mod.yank_pane_session(p2, display=False, home=self.home, environment=self.env)
        self.assertEqual(code_ref, 0)
        self.assertEqual(out_ref["copied"], f"dsh:{dsh_sid}")
        self.assertEqual(self.tmux("show-buffer").stdout, f"dsh:{dsh_sid}")

        out_raw, code_raw = sessions_mod.yank_pane_session(p2, fmt="raw", display=False, home=self.home, environment=self.env)
        self.assertEqual(code_raw, 0)
        self.assertEqual(out_raw["copied"], dsh_sid)
        self.assertEqual(self.tmux("show-buffer").stdout, dsh_sid)

        # Direct yank on non-AI pane p1 (running cat) fails cleanly and preserves clipboard!
        out_fail, code_fail = sessions_mod.yank_pane_session(self.p1, display=False, home=self.home, environment=self.env)
        self.assertEqual(code_fail, 1)
        self.assertFalse(out_fail["ok"])
        self.assertEqual(self.tmux("show-buffer").stdout, dsh_sid)

        # Real fzf end-to-end test: Ctrl+F toggles [RAW] prompt & copies/injects bare sid (Ctrl+Y / Ctrl+O).
        real_fzf = shutil.which("fzf")
        if real_fzf:
            fzf_env = {
                **run_env,
                "AIPANE_FZF_BIN": real_fzf,
                "TERM": "xterm-256color",
            }
            for mode_key, expect_buf, expect_pane in (
                (b"\x19", dsh_sid, None),        # Ctrl+F then Ctrl+Y -> raw copy
                (b"\x0f", None, dsh_sid),        # Ctrl+F then Ctrl+O -> raw inject
            ):
                if expect_buf is not None:
                    self.tmux("set-buffer", "BEFORE_RAW_FZF")
                if expect_pane is not None:
                    self.tmux("send-keys", "-t", self.p1, "Enter")
                pid, mfd = pty.fork()
                if pid == 0:
                    termios.tcsetwinsize(0, (30, 120))
                    os.execvpe(str(PICKER_BIN), [str(PICKER_BIN)], fzf_env)
                try:
                    os.set_blocking(mfd, False)
                    buf = bytearray()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        try:
                            chunk = os.read(mfd, 65536)
                            if chunk:
                                buf.extend(chunk)
                        except (BlockingIOError, OSError):
                            pass
                        if b"dsh" in buf:
                            break
                        time.sleep(0.02)
                    self.assertIn(b"dsh", buf)
                    # Press Ctrl+F to switch to [RAW] format.
                    os.write(mfd, b"\x06")
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        try:
                            chunk = os.read(mfd, 65536)
                            if chunk:
                                buf.extend(chunk)
                        except (BlockingIOError, OSError):
                            pass
                        if b"[RAW]" in buf:
                            break
                        time.sleep(0.02)
                    self.assertIn(b"[RAW]", buf)
                    os.write(mfd, mode_key)
                    for _ in range(100):
                        try:
                            chunk = os.read(mfd, 65536)
                            if chunk:
                                buf.extend(chunk)
                        except (BlockingIOError, OSError):
                            pass
                        done_pid, _ = os.waitpid(pid, os.WNOHANG)
                        if done_pid:
                            break
                        time.sleep(0.02)
                    else:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                        self.fail("real fzf picker did not exit after Ctrl+F action")
                finally:
                    try:
                        os.close(mfd)
                    except OSError:
                        pass
                if expect_buf is not None:
                    self.assertEqual(self.tmux("show-buffer").stdout, expect_buf)
                if expect_pane is not None:
                    deadline = time.monotonic() + 2.0
                    cap = ""
                    while time.monotonic() < deadline:
                        cap = self.tmux("capture-pane", "-p", "-t", self.p1).stdout
                        if expect_pane in cap:
                            break
                        time.sleep(0.05)
                    self.assertIn(expect_pane, cap)
                    # Verify bare sid was injected on its own line without agent prefix.
                    self.assertTrue(
                        any(line.strip() == expect_pane for line in cap.splitlines()),
                        f"expected raw sid line {expect_pane!r} in pane capture:\n{cap}",
                    )

    def test_border_right_click_menu_copies_inactive_pane_without_changing_focus(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is required for border right-click menu integration test")

        self.tmux("source-file", str(TMUX_WS))
        p2 = self.tmux(
            "split-window", "-h", "-P", "-F", "#{pane_id}", "-t", self.p1,
            node_bin, "-e", "setTimeout(() => {}, 60000)",
        ).stdout.strip()
        self.tmux("select-pane", "-t", self.p1)

        p2_pid = int(self.tmux("display-message", "-p", "-t", p2, "#{pane_pid}").stdout.strip())
        dsh_sid = "dsh-bbbbbbbb-4bbb-8bbb"
        rt = self.home / ".dsh/aipane/sessions" / f"{p2_pid}.json"
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt.write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": p2_pid,
                    "pane_id": p2,
                    "socket": self.sock_path,
                    "server_pid": self.srv_pid,
                    "session_id": dsh_sid,
                    "cwd": str(self.home),
                    "updated_at": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )

        # Point $HOME/.local/bin/aipane-sessions to repo bin for this isolated HOME.
        local_bin = self.home / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        (local_bin / "aipane-sessions").symlink_to(ROOT / "bin/aipane-sessions")

        # Propagate test env into tmux server so run-shell hits isolated HOME/socket.
        for k in ("HOME", "AIPANE_STATE_DIR", "AIPANE_TMUX", "SSH_CONNECTION"):
            self.tmux("set-environment", "-g", k, self.env[k])

        # Locate p2's top border x coordinate (pane_left + 4, row 1 in 1-based SGR coords).
        p2_left = int(self.tmux("display-message", "-p", "-t", p2, "#{pane_left}").stdout.strip())
        click_x = p2_left + 4

        child_pid, master_fd = pty.fork()
        if child_pid == 0:
            termios.tcsetwinsize(0, (30, 100))
            os.execvpe("tmux", ["tmux", "-L", self.socket, "attach-session", "-t", "work"], self.env)
        try:
            os.set_blocking(master_fd, False)
            for _ in range(50):
                if self.tmux("list-clients").stdout.strip():
                    break
                time.sleep(0.02)

            # Right-click inactive p2's top border → 'y' (Copy Session Ref) without changing focus.
            expected_ref = f"dsh:{dsh_sid}"
            os.write(master_fd, f"\x1b[<2;{click_x};1M\x1b[<2;{click_x};1m".encode())
            time.sleep(0.15)
            os.write(master_fd, b"y")
            deadline = time.monotonic() + 3.0
            copied = ""
            while time.monotonic() < deadline:
                copied = self.tmux("show-buffer", check=False).stdout.strip()
                if copied == expected_ref:
                    break
                time.sleep(0.05)
            self.assertEqual(copied, expected_ref)
            # Active pane must stay p1, and neither pane may enter view-mode from run-shell stdout!
            active_now = self.tmux("display-message", "-p", "-t", self.w1, "#{pane_id}").stdout.strip()
            self.assertEqual(active_now, self.p1)
            for pid in (self.p1, p2):
                self.assertEqual(
                    self.tmux("display-message", "-p", "-t", pid, "#{pane_in_mode}").stdout.strip(),
                    "0",
                    f"pane {pid} unexpectedly entered view-mode after yank",
                )

            # Option+right-click inactive p2's top border → 'r' (Copy Raw Session ID) without changing focus.
            time.sleep(0.35)
            os.write(master_fd, f"\x1b[<10;{click_x};1M\x1b[<10;{click_x};1m".encode())
            time.sleep(0.15)
            os.write(master_fd, b"r")
            deadline = time.monotonic() + 3.0
            copied_raw = ""
            while time.monotonic() < deadline:
                copied_raw = self.tmux("show-buffer", check=False).stdout.strip()
                if copied_raw == dsh_sid:
                    break
                time.sleep(0.05)
            self.assertEqual(copied_raw, dsh_sid)
            self.assertEqual(
                self.tmux("display-message", "-p", "-t", self.w1, "#{pane_id}").stdout.strip(),
                self.p1,
            )

            # Also verify prefix+y on the active AI pane p2 copies cleanly without view-mode.
            self.tmux("select-pane", "-t", p2)
            self.tmux("set-buffer", "STALE_VALUE")
            os.write(master_fd, b"\x00y")
            deadline = time.monotonic() + 3.0
            copied_y = ""
            while time.monotonic() < deadline:
                copied_y = self.tmux("show-buffer", check=False).stdout.strip()
                if copied_y == expected_ref:
                    break
                time.sleep(0.05)
            self.assertEqual(copied_y, expected_ref)
            self.assertEqual(
                self.tmux("display-message", "-p", "-t", p2, "#{pane_in_mode}").stdout.strip(),
                "0",
                "prefix+y unexpectedly entered view-mode",
            )
        finally:
            os.close(master_fd)
            try:
                os.kill(child_pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            os.waitpid(child_pid, 0)


if __name__ == "__main__":
    unittest.main()

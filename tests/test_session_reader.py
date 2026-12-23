"""Unit tests for `aipane-sessions open` Markdown reader export in lib/agent_sessions.py."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import agent_sessions as mod  # noqa: E402
import live_sessions  # noqa: E402


def write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def write_zstd_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8")
    proc = subprocess.run(
        [mod.zstd_binary(), "-q", "-o", str(path)],
        input=raw,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace"))


def make_pane(
    *,
    pane_id: str = "%329",
    coord: str = "0:2.1",
    current_command: str = "codex",
    agent: str = "codex",
    agent_alias: str | None = None,
    session_id: str = "11111111-1111-4111-8111-111111111111",
    title: str = "Inspect reader flow",
    active_path: str = "",
    storage_root: str = "",
    activity: str = "idle",
    cwd: str = "/tmp/project",
) -> live_sessions.LivePaneSession:
    alias = (
        agent_alias
        if agent_alias is not None
        else live_sessions.DISPLAY_AGENT.get(agent, agent)
    )
    return live_sessions.LivePaneSession(
        pane_id=pane_id,
        coord=coord,
        session_name="0",
        window_id="@2",
        window_index="2",
        window_name="work",
        pane_index="1",
        pane_active=True,
        window_active=True,
        current_command=current_command,
        cwd=cwd,
        pane_tty="/dev/ttys001",
        pane_title=title,
        agent=agent,
        agent_alias=alias,
        session_id=session_id,
        title=title,
        authority="runtime",
        is_self=True,
        active_path=active_path,
        storage_root=storage_root,
        activity=activity,
    )


class SessionReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="aipane-reader-test-")
        self.home = Path(self.tmp.name)
        self.out_dir = self.home / "reader-out"
        self.now = 1796980000.0
        self._env_patch: dict[str, str | None] = {}
        for k in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "GEMINI_HOME",
            "DSH_HOME",
            "DSH_SESSION_ROOT",
            "DSH_TUI_SESSION_ROOT",
            "GROK_HOME",
            "PI_CODING_AGENT_DIR",
            "PI_CODING_AGENT_SESSION_DIR",
            "KIMI_HOME",
            "KIMI_CODE_HOME",
            "MINIMAX_DATA_DIR",
            "MAVIS_DATA_DIR",
            "AIPANE_MARKDOWN_APP",
            "AIPANE_READER_DIR",
            "XDG_CACHE_HOME",
            "TMUX_PANE",
        ):
            self._env_patch[k] = os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._env_patch.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        self.tmp.cleanup()

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {"HOME": str(self.home), "TMUX_PANE": "%329"}
        if extra:
            env.update(extra)
        return env

    def _run_open(
        self,
        pane: live_sessions.LivePaneSession | None,
        *,
        target: str | None = "%329",
        mode: str = "last",
        app: str | None = None,
        output_dir: str | Path | None = None,
        open_viewer: bool = False,
        display: bool = False,
        pinned: bool = False,
        env_extra: dict[str, str] | None = None,
        now: float | None = None,
    ) -> tuple[dict, int]:
        panes = [pane] if pane is not None else []
        out = self.out_dir if output_dir is None else output_dir
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=panes),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            return mod.open_pane_session(
                target=target,
                mode=mode,
                app=app,
                output_dir=out,
                open_viewer=open_viewer,
                display=display,
                pinned=pinned,
                home=self.home,
                environment=self._base_env(env_extra),
                now=self.now if now is None else now,
            )

    def test_all_eight_agents_last_and_session_modes(self) -> None:
        long_md = (
            "## Summary\n\n"
            + ("Long markdown body with **formatting** and `code`. " * 20)
            + "\n\n```python\ndef answer():\n    return 42\n```"
        )
        self.assertGreater(len(long_md), 600)

        # 1. Antigravity
        agy_sid = "11111111-aaaa-4111-8111-111111111111"
        agy_path = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / agy_sid
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        write_jsonl(
            agy_path,
            [
                {
                    "type": "USER_INPUT",
                    "created_at": "2026-12-11T08:00:00Z",
                    "content": "<USER_REQUEST>\nExplain the parser\n</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T08:00:05Z",
                    "content": "Checking source files first.",
                    "tool_calls": [{"name": "read_file"}, {"name": "grep_search"}],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T08:00:10Z",
                    "content": "",
                    "tool_calls": [{"name": "run_command"}],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T08:00:20Z",
                    "content": long_md,
                },
            ],
        )
        agy_pane = make_pane(
            agent="antigravity",
            current_command="agy",
            session_id=agy_sid,
            title="Parser review",
        )
        res_last, code = self._run_open(agy_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertTrue(res_last["ok"])
        self.assertFalse(res_last["running"])
        last_text = Path(res_last["path"]).read_text(encoding="utf-8")
        long_md_last = long_md.replace("## Summary", "### Summary", 1)
        long_md_sess = long_md.replace("## Summary", "#### Summary", 1)
        self.assertIn("`agy:11111111`", last_text)
        self.assertIn("`0:2.1`", last_text)
        self.assertIn("`Parser review`", last_text)
        self.assertIn("## AGY", last_text)
        self.assertIn(long_md_last, last_text)
        self.assertNotIn("\n## Summary\n", last_text)

        res_sess, code = self._run_open(agy_pane, mode="session")
        self.assertEqual(code, 0)
        self.assertEqual(res_sess["turns"], 1)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("# Parser review", sess_text)
        self.assertIn("### User", sess_text)
        self.assertIn("### AGY", sess_text)
        self.assertIn("Explain the parser", sess_text)
        self.assertIn("Checking source files first.", sess_text)
        self.assertIn("*(3 tool calls)*", sess_text)
        self.assertIn(long_md_sess, sess_text)
        self.assertNotIn("\n## Summary\n", sess_text)

        # 2. Codex
        codex_sid = "22222222-bbbb-4222-8222-222222222222"
        codex_path = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "12"
            / "11"
            / f"rollout-2026-12-11T10-00-00-{codex_sid}.jsonl"
        )
        write_jsonl(
            codex_path,
            [
                {
                    "ordinal": 0,
                    "type": "session_meta",
                    "timestamp": "2026-12-11T08:00:00Z",
                    "payload": {"id": codex_sid},
                },
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md noise"}],
                    },
                },
                {
                    "ordinal": 2,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:02Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Refactor cache pruning"}],
                    },
                },
                {
                    "ordinal": 3,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:03Z",
                    "payload": {"type": "function_call", "name": "exec_command"},
                },
                {
                    "ordinal": 4,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:04Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": long_md}],
                    },
                },
            ],
        )
        codex_pane = make_pane(
            agent="codex",
            current_command="codex",
            session_id=codex_sid,
            active_path=str(codex_path),
            storage_root=str(self.home / ".codex"),
        )
        res_last, code = self._run_open(codex_pane, mode="last")
        self.assertEqual(code, 0)
        codex_last = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("## Codex", codex_last)
        self.assertIn(long_md_last, codex_last)
        self.assertNotIn("\n## Summary\n", codex_last)
        res_sess, code = self._run_open(codex_pane, mode="session")
        self.assertEqual(code, 0)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("### Codex", sess_text)
        self.assertIn("Refactor cache pruning", sess_text)
        self.assertNotIn("# AGENTS.md noise", sess_text)
        self.assertIn(long_md_sess, sess_text)
        self.assertNotIn("\n## Summary\n", sess_text)

        # 3. Claude (multi-line same message.id: thinking + text + text, plus tool_result user skip)
        claude_sid = "33333333-cccc-4333-8333-333333333333"
        claude_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{claude_sid}.jsonl"
        write_jsonl(
            claude_path,
            [
                {
                    "type": "user",
                    "timestamp": "2026-12-11T08:10:00Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Audit auth middleware"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T08:10:01Z",
                    "message": {
                        "id": "msg_step1",
                        "role": "assistant",
                        "content": [{"type": "thinking", "thinking": "SECRET_THINKING_1"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T08:10:02Z",
                    "message": {
                        "id": "msg_step1",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Opening auth.py first."}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T08:10:03Z",
                    "message": {
                        "id": "msg_step1",
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": "Read", "input": {"file": "auth.py"}}],
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-12-11T08:10:04Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_1",
                                "content": "RAW_TOOL_OUTPUT_NOT_USER_PROMPT",
                            }
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T08:10:05Z",
                    "message": {
                        "id": "msg_final",
                        "role": "assistant",
                        "content": [{"type": "thinking", "thinking": "SECRET_THINKING_FINAL"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T08:10:06Z",
                    "message": {
                        "id": "msg_final",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Part 1: root cause found."}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T08:10:07Z",
                    "message": {
                        "id": "msg_final",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Part 2: fix verified."}],
                    },
                },
            ],
        )
        claude_pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=claude_sid,
            active_path=str(claude_path),
        )
        res_last, code = self._run_open(claude_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertFalse(res_last["running"])
        last_text = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("Part 1: root cause found.\n\nPart 2: fix verified.", last_text)
        self.assertNotIn("SECRET_THINKING", last_text)
        self.assertNotIn("Opening auth.py first.", last_text)

        res_sess, code = self._run_open(claude_pane, mode="session")
        self.assertEqual(code, 0)
        self.assertEqual(res_sess["turns"], 1)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("Audit auth middleware", sess_text)
        self.assertNotIn("RAW_TOOL_OUTPUT_NOT_USER_PROMPT", sess_text)
        self.assertNotIn("SECRET_THINKING", sess_text)
        self.assertIn("Opening auth.py first.", sess_text)
        self.assertIn("*(1 tool call)*", sess_text)
        self.assertIn("Part 1: root cause found.\n\nPart 2: fix verified.", sess_text)

        # 4. Pi
        pi_sid = "44444444-dddd-4444-8444-444444444444"
        pi_path = self.home / ".pi" / "agent" / "sessions" / f"2026-12-11_{pi_sid}.jsonl"
        write_jsonl(
            pi_path,
            [
                {"type": "session", "id": pi_sid, "timestamp": "2026-12-11T08:20:00Z"},
                {
                    "type": "message",
                    "timestamp": "2026-12-11T08:20:01Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Check pi logs"}]},
                },
                {
                    "type": "message",
                    "timestamp": "2026-12-11T08:20:02Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "PI_HIDDEN_THOUGHT"},
                            {"type": "toolCall", "name": "bash"},
                        ],
                    },
                },
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "timestamp": 1796977210000,
                        "content": [
                            {"type": "thinking", "thinking": "PI_HIDDEN_THOUGHT_2"},
                            {"type": "text", "text": "Pi final answer."},
                        ],
                    },
                },
            ],
        )
        pi_pane = make_pane(agent="pi", current_command="pi", session_id=pi_sid)
        res_last, code = self._run_open(pi_pane, mode="last")
        self.assertEqual(code, 0)
        last_text = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("Pi final answer.", last_text)
        self.assertNotIn("PI_HIDDEN_THOUGHT", last_text)
        res_sess, code = self._run_open(pi_pane, mode="session")
        self.assertEqual(code, 0)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("Check pi logs", sess_text)
        self.assertIn("Pi final answer.", sess_text)
        self.assertNotIn("PI_HIDDEN_THOUGHT", sess_text)

        # 5. DSH (.zstd)
        if shutil.which("zstd"):
            dsh_sid = "55555555-eeee-4555-8555-555555555555"
            dsh_path = (
                self.home / ".dsh" / "sessions" / "--tmp-proj--" / dsh_sid / "session.v4.jsonl.zstd"
            )
            write_zstd_jsonl(
                dsh_path,
                [
                    {"type": "session", "version": 4, "id": dsh_sid, "createdAt": 1796977000000},
                    {
                        "type": "user/message",
                        "time": 1796977001000,
                        "data": {
                            "source": {"kind": "user"},
                            "content": [{"type": "text", "text": "Compress test question"}],
                        },
                    },
                    {
                        "type": "tool/call",
                        "time": 1796977002000,
                        "data": {"name": "shell"},
                    },
                    {
                        "type": "assistant/message",
                        "time": 1796977003000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": long_md}],
                            }
                        },
                    },
                ],
            )
            dsh_pane = make_pane(
                agent="dsh",
                current_command="dsh-tui",
                session_id=dsh_sid,
                active_path=str(dsh_path),
            )
            res_last, code = self._run_open(dsh_pane, mode="last")
            self.assertEqual(code, 0)
            dsh_last = Path(res_last["path"]).read_text(encoding="utf-8")
            self.assertIn("## DSH", dsh_last)
            self.assertIn(long_md_last, dsh_last)
            self.assertNotIn("\n## Summary\n", dsh_last)
            res_sess, code = self._run_open(dsh_pane, mode="session")
            self.assertEqual(code, 0)
            sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
            self.assertIn("### DSH", sess_text)
            self.assertIn("Compress test question", sess_text)
            self.assertIn(long_md_sess, sess_text)
            self.assertNotIn("\n## Summary\n", sess_text)

        # 6. Kimi (content.part think+text merge, tool.call split, plus legacy append_message & bare role)
        kimi_sid = "session_66666666-ffff-4666-8666-666666666666"
        kimi_path = (
            self.home / ".kimi-code" / "sessions" / "wd_1" / kimi_sid / "agents" / "main" / "wire.jsonl"
        )
        write_jsonl(
            kimi_path,
            [
                {"type": "metadata", "protocol_version": 2},
                {
                    "type": "turn.prompt",
                    "time": 1796977300000,
                    "origin": {"kind": "user"},
                    "input": [{"type": "text", "text": "Analyze Kimi stream"}],
                },
                {
                    "type": "context.append_message",
                    "time": 1796977300100,
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Analyze Kimi stream"}],
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977301000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "think", "think": "KIMI_HIDDEN_THINK_1"},
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977302000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "text", "text": "Before tool call."},
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977303000,
                    "event": {"type": "tool.call", "turnId": "1", "name": "ReadFile"},
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977304000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "think", "think": "KIMI_HIDDEN_THINK_2"},
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977305000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "text", "text": "Kimi part A."},
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977306000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "text", "text": "Kimi part B."},
                    },
                },
            ],
        )
        kimi_pane = make_pane(agent="kimi", current_command="kimi", session_id=kimi_sid)
        res_last, code = self._run_open(kimi_pane, mode="last")
        self.assertEqual(code, 0)
        last_text = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("Kimi part A.\n\nKimi part B.", last_text)
        self.assertNotIn("Before tool call.", last_text)
        self.assertNotIn("KIMI_HIDDEN_THINK", last_text)

        res_sess, code = self._run_open(kimi_pane, mode="session")
        self.assertEqual(code, 0)
        self.assertEqual(res_sess["turns"], 1)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        # turn.prompt + identical context.append_message must not duplicate the user prompt
        self.assertEqual(sess_text.count("### User"), 1)
        self.assertEqual(sess_text.split("### User", 1)[1].count("Analyze Kimi stream"), 1)
        self.assertEqual(sess_text.count("### Kimi"), 1)
        self.assertIn("Before tool call.", sess_text)
        self.assertIn("*(1 tool call)*", sess_text)
        self.assertIn("Kimi part A.\n\nKimi part B.", sess_text)
        self.assertNotIn("KIMI_HIDDEN_THINK", sess_text)

        # Kimi context.append_message assistant & plain role: assistant
        kimi_legacy_sid = "session_66666666-0000-4666-8666-666666666666"
        kimi_legacy_path = self.home / ".kimi-code" / "sessions" / kimi_legacy_sid / "wire.jsonl"
        write_jsonl(
            kimi_legacy_path,
            [
                {
                    "type": "context.append_message",
                    "time": 1796977400000,
                    "message": {"role": "user", "content": "Legacy Q1"},
                },
                {
                    "type": "context.append_message",
                    "time": 1796977401000,
                    "message": {"role": "assistant", "content": "Legacy append_message reply"},
                },
                {"role": "user", "content": "Legacy Q2"},
                {"role": "assistant", "content": "Legacy bare assistant reply"},
            ],
        )
        kimi_legacy_pane = make_pane(
            agent="kimi", current_command="kimi", session_id=kimi_legacy_sid
        )
        res_last, code = self._run_open(kimi_legacy_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertIn(
            "Legacy bare assistant reply", Path(res_last["path"]).read_text(encoding="utf-8")
        )
        res_sess, code = self._run_open(kimi_legacy_pane, mode="session")
        self.assertEqual(code, 0)
        self.assertEqual(res_sess["turns"], 2)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("Legacy append_message reply", sess_text)
        self.assertIn("Legacy bare assistant reply", sess_text)

        # 7. Grok (streaming agent_message_chunk merge)
        grok_sid = "77777777-1111-4777-8777-777777777777"
        grok_path = self.home / ".grok" / "sessions" / "ws" / grok_sid / "updates.jsonl"
        write_jsonl(
            grok_path,
            [
                {
                    "timestamp": "2026-12-11T08:30:00Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "content": {"text": "Summarize "},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-11T08:30:01Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "content": {"text": "the patch"},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-11T08:30:02Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"text": "Chunk 1 " + ("A" * 220)},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-11T08:30:03Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"text": "\nChunk 2 " + ("B" * 220)},
                        }
                    },
                },
            ],
        )
        grok_pane = make_pane(agent="grok", current_command="grok", session_id=grok_sid)
        expected_grok = "Chunk 1 " + ("A" * 220) + "\nChunk 2 " + ("B" * 220)
        res_last, code = self._run_open(grok_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertIn(expected_grok, Path(res_last["path"]).read_text(encoding="utf-8"))
        res_sess, code = self._run_open(grok_pane, mode="session")
        self.assertEqual(code, 0)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("Summarize the patch", sess_text)
        self.assertIn(expected_grok, sess_text)

        # 8. Mcode (with custom storage_root -> MINIMAX_DATA_DIR & UTF-16 slicing)
        mcode_sid = "mvs_88888888888888888888888888888888"
        mcode_root = self.home / "custom-minimax"
        mcode_rel = "2026/12/11/10-00-00-session_mcode"
        mcode_dir = mcode_root / "v2" / "sessions" / mcode_rel
        mcode_path = mcode_dir / "messages.jsonl"
        preamble = "PTC is enabled for this turn. 🚀\n\n"
        mcode_prompt = "Check mcode UTF-16 🎉"
        full_u = preamble + mcode_prompt
        s_off = len(preamble.encode("utf-16-le")) // 2
        e_off = len(full_u.encode("utf-16-le")) // 2
        write_jsonl(
            mcode_path,
            [
                {
                    "message_id": "m1",
                    "message": {
                        "role": "user",
                        "timestamp": 1796977500000,
                        "canonicalTextRange": {"startOffset": s_off, "endOffset": e_off},
                        "content": [{"type": "text", "text": full_u}],
                    },
                },
                {
                    "message_id": "m2",
                    "message": {
                        "role": "assistant",
                        "timestamp": 1796977505000,
                        "content": [
                            {"type": "thinking", "thinking": "MCODE_SECRET_THINK"},
                            {"type": "text", "text": "Mcode final response."},
                        ],
                    },
                },
            ],
        )
        (mcode_dir / "manifest.json").write_text(
            json.dumps({"sessionId": mcode_sid}), encoding="utf-8"
        )
        mcode_pane = make_pane(
            agent="mcode",
            current_command="mcode",
            session_id=mcode_sid,
            storage_root=str(mcode_root),
        )
        res_last, code = self._run_open(mcode_pane, mode="last")
        self.assertEqual(code, 0)
        last_text = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("Mcode final response.", last_text)
        self.assertNotIn("MCODE_SECRET_THINK", last_text)
        res_sess, code = self._run_open(mcode_pane, mode="session")
        self.assertEqual(code, 0)
        sess_text = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn(mcode_prompt, sess_text)
        self.assertNotIn("PTC is enabled", sess_text)
        self.assertIn("Mcode final response.", sess_text)
        self.assertNotIn("MCODE_SECRET_THINK", sess_text)

    def test_codex_active_path_fast_path_and_rollback_rollover_fallbacks(self) -> None:
        sid = "aaaaaaaa-1111-4aaa-8aaa-aaaaaaaaaaaa"
        rid1 = "bbbbbbbb-2222-4bbb-8bbb-bbbbbbbbbbbb"
        rid2 = "cccccccc-3333-4ccc-8ccc-cccccccccccc"
        chome = self.home / ".codex"
        seg1 = chome / "sessions/2026/12/10" / f"rollout-2026-12-10T10-00-00-{sid}_{rid1}.jsonl"
        write_jsonl(
            seg1,
            [
                {
                    "ordinal": 0,
                    "type": "session_meta",
                    "timestamp": "2026-12-10T02:00:00Z",
                    "payload": {"id": sid, "rollout_id": rid1},
                },
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-12-10T02:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Turn 1 prompt"}],
                    },
                },
                {
                    "ordinal": 2,
                    "type": "response_item",
                    "timestamp": "2026-12-10T02:00:02Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Kept assistant reply 1"}],
                    },
                },
                {
                    "ordinal": 3,
                    "type": "response_item",
                    "timestamp": "2026-12-10T02:00:03Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Rolled-back prompt 2"}],
                    },
                },
                {
                    "ordinal": 4,
                    "type": "response_item",
                    "timestamp": "2026-12-10T02:00:04Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "RETRACTED_ASSISTANT_2"}],
                    },
                },
            ],
        )

        # 1. Fast path on active_path must skip discover_agent_files entirely
        pane_seg1 = make_pane(
            agent="codex",
            session_id=sid,
            active_path=str(seg1),
            storage_root=str(chome),
        )
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane_seg1]),
            mock.patch.object(mod, "discover_agent_files") as disc_spy,
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res_fast, code = mod.open_pane_session(
                target="%329",
                mode="last",
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code, 0)
        self.assertEqual(disc_spy.call_count, 0)
        self.assertIn("RETRACTED_ASSISTANT_2", Path(res_fast["path"]).read_text(encoding="utf-8"))

        # 2. Rollback segment (active_path) has only session_meta + new user prompt (no assistant yet)
        #    and truncates seg1 at end_ordinal_exclusive=3 (retracting ordinal 4).
        #    Fallback must skip RETRACTED_ASSISTANT_2, return Kept assistant reply 1, and mark running=True.
        seg2 = chome / "sessions/2026/12/11" / f"rollout-2026-12-11T10-00-00-{sid}_{rid2}.jsonl"
        write_jsonl(
            seg2,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-12-11T02:00:00Z",
                    "payload": {
                        "id": sid,
                        "rollout_id": rid2,
                        "history_base": {
                            "rollout_id": rid1,
                            "end_ordinal_exclusive": 3,
                        },
                    },
                },
                {
                    "ordinal": 4,
                    "type": "response_item",
                    "timestamp": "2026-12-11T02:00:05Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Replacement prompt 2"}],
                    },
                },
            ],
        )
        pane_seg2 = make_pane(
            agent="codex",
            session_id=sid,
            active_path=str(seg2),
            storage_root=str(chome),
        )
        res_fb, code = self._run_open(pane_seg2, mode="last")
        self.assertEqual(code, 0)
        self.assertTrue(res_fb["running"])
        fb_md = Path(res_fb["path"]).read_text(encoding="utf-8")
        self.assertIn("Kept assistant reply 1", fb_md)
        self.assertNotIn("RETRACTED_ASSISTANT_2", fb_md)
        self.assertIn("`running (latest)`", fb_md)

        # 3. Unknown pane CODEX_HOME safety guard: never fall back to ~/.codex when unanchored
        pane_unknown = make_pane(
            agent="codex",
            session_id=sid,
            active_path="",
            storage_root="",
        )
        res_unk, code = self._run_open(pane_unknown, mode="last")
        self.assertEqual(code, 1)
        self.assertFalse(res_unk["ok"])
        self.assertTrue(any("unknown_pane_storage_root" in w for w in res_unk.get("warnings", [])))

    def test_scan_budget_exceeded_falls_back_to_full_parse(self) -> None:
        # Claude moved to the unified forward projection pipeline (INTRA_FILE_PROJECTION_AGENTS);
        # exercise backward EOF scan budget exhaustion + full-parse fallback via Codex.
        sid = "99999999-1111-4999-8999-999999999999"
        codex_path = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "12"
            / "11"
            / f"rollout-2026-12-11T08-00-00-{sid}.jsonl"
        )
        write_jsonl(
            codex_path,
            [
                {
                    "ordinal": 0,
                    "type": "session_meta",
                    "timestamp": "2026-12-11T08:00:00Z",
                    "payload": {"id": sid},
                },
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:00Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Run huge tool"}],
                    },
                },
                {
                    "ordinal": 2,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Earlier reply before huge output"}],
                    },
                },
                {
                    "ordinal": 3,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:02Z",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": "call_big",
                    },
                },
                {
                    "ordinal": 4,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:03Z",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call_big",
                        "output": "X" * 20000,
                    },
                },
            ],
        )
        pane = make_pane(
            agent="codex",
            current_command="codex",
            session_id=sid,
            active_path=str(codex_path),
            storage_root=str(self.home / ".codex"),
        )
        # Simulate >16 MB budget exhaustion by tightening max_scan_bytes to 1024
        orig_scan = mod._scan_last_assistant_backward
        scan_calls: list[tuple[str, Path]] = []

        def tiny_budget_scan(agent, path, **kwargs):
            scan_calls.append((agent, path))
            kwargs["max_scan_bytes"] = 1024
            kwargs["chunk_bytes"] = 512
            return orig_scan(agent, path, **kwargs)

        with (
            mock.patch.object(mod, "_scan_last_assistant_backward", side_effect=tiny_budget_scan),
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res, code = mod.open_pane_session(
                target="%329",
                mode="last",
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(scan_calls), 1)
        self.assertTrue(res["running"])
        self.assertIn(
            "Earlier reply before huge output", Path(res["path"]).read_text(encoding="utf-8")
        )

    def test_running_detection_via_trailing_tool_call_and_busy_activity(self) -> None:
        sid = "abababab-1111-4aba-8aba-abababababab"
        codex_path = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "12"
            / "11"
            / f"rollout-2026-12-11T10-00-00-{sid}.jsonl"
        )
        # Case A: trailing function_call after assistant reply (pane activity=idle)
        write_jsonl(
            codex_path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-11T08:00:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Checking tests now."}],
                    },
                },
                {
                    "ordinal": 2,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:02Z",
                    "payload": {"type": "function_call", "name": "exec_command"},
                },
            ],
        )
        pane_idle = make_pane(
            agent="codex",
            session_id=sid,
            active_path=str(codex_path),
            storage_root=str(self.home / ".codex"),
            activity="idle",
        )
        res_a, code = self._run_open(pane_idle, mode="last")
        self.assertEqual(code, 0)
        self.assertTrue(res_a["running"])
        self.assertIn("running", res_a["banner"])
        self.assertIn("`running (latest)`", Path(res_a["path"]).read_text(encoding="utf-8"))

        # Case B: clean finished log, but live pane activity="busy"
        write_jsonl(
            codex_path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-11T08:00:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-12-11T08:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Previous completed reply."}],
                    },
                },
            ],
        )
        pane_busy = make_pane(
            agent="codex",
            session_id=sid,
            active_path=str(codex_path),
            storage_root=str(self.home / ".codex"),
            activity="busy",
        )
        res_b, code = self._run_open(pane_busy, mode="last")
        self.assertEqual(code, 0)
        self.assertTrue(res_b["running"])
        self.assertIn("running", res_b["banner"])
        self.assertIn("`running (latest)`", Path(res_b["path"]).read_text(encoding="utf-8"))

        res_b_sess, code = self._run_open(pane_busy, mode="session")
        self.assertEqual(code, 0)
        self.assertTrue(res_b_sess["running"])
        sess_md = Path(res_b_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("`running`", sess_md)
        # Assistant-before-user turn handled gracefully (no ### User, Turn 1 has fallback ts)
        self.assertIn("## Turn 1 · Previous completed… `", sess_md)
        self.assertIn("### Codex `", sess_md)
        self.assertNotIn("### User", sess_md)

        # Case C: pane activity="waiting" + empty title fallback in session heading
        pane_waiting = make_pane(
            agent="codex",
            session_id=sid,
            title="",
            active_path=str(codex_path),
            storage_root=str(self.home / ".codex"),
            activity="waiting",
        )
        res_w, code = self._run_open(pane_waiting, mode="session")
        self.assertEqual(code, 0)
        self.assertTrue(res_w["running"])
        w_md = Path(res_w["path"]).read_text(encoding="utf-8")
        self.assertTrue(w_md.startswith("# codex:abababab\n\n"))
        self.assertIn("`running`", w_md)

    def test_metadata_header_and_deterministic_deduplication(self) -> None:
        sid = "dededede-1111-4ded-8ded-dededededede"
        claude_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{sid}.jsonl"
        # No timestamp on record -> must fall back to deterministic file mtime (NOT wall-clock now!)
        write_jsonl(
            claude_path,
            [
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Stable deterministic answer."}],
                    },
                }
            ],
        )
        fixed_mtime = 1796900000.0
        os.utime(claude_path, (fixed_mtime, fixed_mtime))
        pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=sid,
            title="Title with `backticks`",
            active_path=str(claude_path),
        )

        res1, code1 = self._run_open(pane, mode="last", now=self.now)
        res2, code2 = self._run_open(pane, mode="last", now=self.now + 3600)
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertEqual(res1["path"], res2["path"])
        self.assertEqual(len(list(self.out_dir.glob("*.md"))), 1)

        md = Path(res1["path"]).read_text(encoding="utf-8")
        self.assertTrue(md.startswith("# Last Turn · Stable deterministic answer.\n\n> `claude:dededede` · `0:2.1` · `"))
        self.assertIn("`Title with 'backticks'`", md)
        self.assertIn("\n\n---\n\n## Claude\n\nStable deterministic answer.\n", md)
        self.assertNotIn("## User", md)

    def test_output_dir_precedence_and_cache_pruning(self) -> None:
        # Output dir precedence: --output-dir > AIPANE_READER_DIR > XDG_CACHE_HOME > ~/.cache
        self.assertEqual(
            mod._resolve_reader_output_dir("/tmp/explicit", {"AIPANE_READER_DIR": "/tmp/env"}, self.home),
            Path("/tmp/explicit").resolve(),
        )
        self.assertEqual(
            mod._resolve_reader_output_dir(None, {"AIPANE_READER_DIR": "/tmp/env", "XDG_CACHE_HOME": "/tmp/xdg"}, self.home),
            Path("/tmp/env").resolve(),
        )
        self.assertEqual(
            mod._resolve_reader_output_dir(None, {"XDG_CACHE_HOME": "/tmp/xdg"}, self.home),
            (Path("/tmp/xdg") / "aipane" / "reader").resolve(),
        )
        self.assertEqual(
            mod._resolve_reader_output_dir(None, {}, self.home),
            (self.home / ".cache/aipane/reader").resolve(),
        )
        # Relative dash-prefixed --output-dir resolves to absolute path (never starts with '-')
        dash_resolved = mod._resolve_reader_output_dir("-dash-reader-dir", {}, self.home)
        self.assertTrue(dash_resolved.is_absolute())
        self.assertFalse(str(dash_resolved).startswith("-"))

        # Cache pruning: delete managed files >7 days old, keep at most 50 newest,
        # never touch unrelated .md files even if their names contain "-last-" or "-session-"
        cache_dir = self.home / "prune-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        unrelated_files = [
            cache_dir / "my-notes.md",
            cache_dir / "2026-session-notes.md",
            cache_dir / "draft-last-review.md",
        ]
        very_old = self.now - 30 * 86400
        for uf in unrelated_files:
            uf.write_text("do not delete", encoding="utf-8")
            os.utime(uf, (very_old, very_old))

        old_managed = cache_dir / "codex-11111111-last-00000001.md"
        old_managed.write_text("stale", encoding="utf-8")
        os.utime(old_managed, (self.now - 8 * 86400, self.now - 8 * 86400))

        # Create 55 recent managed files with increasing mtimes
        recent_paths: list[Path] = []
        for i in range(55):
            kind = "last" if i % 2 == 0 else "session"
            p = cache_dir / f"codex-aaaa{i:04d}-{kind}-{i:08x}.md"
            p.write_text(f"body {i}", encoding="utf-8")
            ts = self.now - (1000 - i)
            os.utime(p, (ts, ts))
            recent_paths.append(p)

        # Write one new file -> total 56 recent managed files before pruning
        newest = mod._write_reader_markdown(
            cache_dir,
            agent_tag="codex",
            session_id="ffffffff-1111-4fff-8fff-ffffffffffff",
            mode="last",
            markdown_text="> `codex:ffffffff`\n\nfresh\n",
            now=self.now,
        )
        self.assertTrue(newest.is_file())
        for uf in unrelated_files:
            self.assertTrue(uf.is_file(), f"unrelated file deleted: {uf.name}")
        self.assertFalse(old_managed.is_file())

        unrelated_names = {uf.name for uf in unrelated_files}
        remaining_managed = [
            p
            for p in cache_dir.iterdir()
            if p.name not in unrelated_names
        ]
        self.assertEqual(len(remaining_managed), 50)
        self.assertIn(newest, remaining_managed)
        # Oldest 6 of the 55 recent files should have been evicted
        for evicted in recent_paths[:6]:
            self.assertFalse(evicted.exists())
        for kept in recent_paths[6:]:
            self.assertTrue(kept.exists())

    def test_opener_command_construction_no_open_and_failure_handling(self) -> None:
        md_file = self.out_dir / "sample.md"
        # macOS command construction
        self.assertEqual(
            mod._build_opener_command(md_file, "Typora", platform="darwin"),
            ["open", "-a", "Typora", str(md_file)],
        )
        self.assertEqual(
            mod._build_opener_command(md_file, "Visual Studio Code", platform="darwin"),
            ["open", "-a", "Visual Studio Code", str(md_file)],
        )
        self.assertEqual(
            mod._build_opener_command(md_file, "", platform="darwin"),
            ["open", str(md_file)],
        )
        # Linux command construction
        self.assertEqual(
            mod._build_opener_command(md_file, "typora", platform="linux"),
            ["typora", str(md_file)],
        )
        self.assertEqual(
            mod._build_opener_command(md_file, "", platform="linux"),
            ["xdg-open", str(md_file)],
        )

        # App fallback precedence: explicit --app > AIPANE_MARKDOWN_APP > ""
        self.assertEqual(mod._resolve_markdown_app("Typora", {"AIPANE_MARKDOWN_APP": "Obsidian"}), "Typora")
        self.assertEqual(mod._resolve_markdown_app("", {"AIPANE_MARKDOWN_APP": "Marked 2"}), "Marked 2")
        self.assertEqual(mod._resolve_markdown_app("   ", {"AIPANE_MARKDOWN_APP": "  "}), "")

        # End-to-end open_pane_session opener invocation cases
        sid = "12121212-1111-4121-8121-121212121212"
        claude_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{sid}.jsonl"
        write_jsonl(
            claude_path,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T09:00:00Z",
                    "message": {"id": "m1", "role": "assistant", "content": "Hello opener."},
                }
            ],
        )
        pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=sid,
            active_path=str(claude_path),
        )

        # 1. Empty --app "" falls back to AIPANE_MARKDOWN_APP="Visual Studio Code"
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod.sys, "platform", "darwin"),
            mock.patch.object(
                mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            ) as run_spy,
            mock.patch.object(mod, "_tmux_display_message") as toast_spy,
        ):
            res, code = mod.open_pane_session(
                target="%329",
                mode="last",
                app="",
                output_dir=self.out_dir,
                open_viewer=True,
                display=True,
                home=self.home,
                environment=self._base_env({"AIPANE_MARKDOWN_APP": "Visual Studio Code"}),
                now=self.now,
            )
        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["opened"])
        self.assertEqual(res["app"], "Visual Studio Code")
        run_spy.assert_called_once()
        self.assertEqual(
            run_spy.call_args.args[0],
            ["open", "-a", "Visual Studio Code", res["path"]],
        )
        toast_spy.assert_called_once()
        self.assertIn("Visual Studio Code", toast_spy.call_args.args[0])

        # 2. --no-open skips subprocess.run
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod.subprocess, "run") as run_spy,
            mock.patch.object(mod, "_tmux_display_message") as toast_spy,
        ):
            res_no, code = mod.open_pane_session(
                target="%329",
                mode="last",
                app="Typora",
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code, 0)
        self.assertFalse(res_no["opened"])
        run_spy.assert_not_called()
        toast_spy.assert_not_called()

        # 3. Non-zero opener exit returns ok=False, code=1, concise error banner
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod.sys, "platform", "darwin"),
            mock.patch.object(
                mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 1, stdout="", stderr="Unable to find application named 'NoSuchApp'\n"
                ),
            ),
            mock.patch.object(mod, "_tmux_display_message") as toast_spy,
        ):
            res_err, code = mod.open_pane_session(
                target="%329",
                mode="last",
                app="NoSuchApp",
                output_dir=self.out_dir,
                open_viewer=True,
                display=True,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code, 1)
        self.assertFalse(res_err["ok"])
        self.assertFalse(res_err["opened"])
        self.assertIn("NoSuchApp", res_err["banner"])
        toast_spy.assert_called_once()

        # 4. OSError from opener returns ok=False, code=1
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod.subprocess, "run", side_effect=FileNotFoundError("xdg-open not found")),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res_os, code = mod.open_pane_session(
                target="%329",
                mode="last",
                app="",
                output_dir=self.out_dir,
                open_viewer=True,
                display=True,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code, 1)
        self.assertFalse(res_os["ok"])
        self.assertIn("xdg-open not found", res_os["error"])

    def test_error_banners_single_pane_fast_lookup_and_cli_main(self) -> None:
        # 1. No live pane found
        res, code = self._run_open(None, target="%999")
        self.assertEqual(code, 1)
        self.assertFalse(res["ok"])
        self.assertIn("No live tmux pane found for %999", res["banner"])

        # 2. Non-AI pane
        shell_pane = make_pane(agent="", agent_alias="", current_command="zsh", session_id="")
        res, code = self._run_open(shell_pane)
        self.assertEqual(code, 1)
        self.assertEqual(res["banner"], "No AI agent in 0:2.1 (zsh)")

        # 3. AI pane with no active session yet
        no_sid_pane = make_pane(agent="codex", current_command="codex", session_id="")
        res, code = self._run_open(no_sid_pane)
        self.assertEqual(code, 1)
        self.assertEqual(res["banner"], "codex in 0:2.1 has no active session yet")

        # 4. Session with only a user prompt -> last fails, session succeeds with running=True
        only_user_sid = "13131313-1111-4131-8131-131313131313"
        only_user_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{only_user_sid}.jsonl"
        write_jsonl(
            only_user_path,
            [{"type": "user", "message": {"role": "user", "content": "Hello without reply yet"}}],
        )
        only_user_pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=only_user_sid,
            active_path=str(only_user_path),
        )
        res_last, code = self._run_open(only_user_pane, mode="last")
        self.assertEqual(code, 1)
        self.assertEqual(res_last["banner"], "claude in 0:2.1 has no assistant reply yet")

        res_sess, code = self._run_open(only_user_pane, mode="session")
        self.assertEqual(code, 0)
        self.assertTrue(res_sess["running"])
        self.assertEqual(res_sess["turns"], 1)
        # Missing timestamp -> no empty backticks or trailing spaces in Turn/User headings
        sess_md = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("## Turn 1 · Hello without reply yet\n\n### User\n\nHello without reply yet", sess_md)
        self.assertNotIn("### Claude", sess_md)

        # 5. Completely empty session -> session mode returns "has no messages yet"
        empty_sid = "14141414-1111-4141-8141-141414141414"
        empty_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{empty_sid}.jsonl"
        write_jsonl(empty_path, [{"type": "system", "subtype": "init"}])
        empty_pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=empty_sid,
            active_path=str(empty_path),
        )
        res_empty, code = self._run_open(empty_pane, mode="session")
        self.assertEqual(code, 1)
        self.assertEqual(res_empty["banner"], "claude in 0:2.1 has no messages yet")

        # 6. Single-pane fast lookup passes target="%329" to list_live_panes for "." with TMUX_PANE
        #    and accepts tmux-bridge argv order: `open --mode <m> --app "$app" "#{pane_id}"`
        ok_sid = "15151515-1111-4151-8151-151515151515"
        ok_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{ok_sid}.jsonl"
        write_jsonl(
            ok_path,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T09:10:00Z",
                    "message": {"id": "m1", "role": "assistant", "content": "CLI reply text"},
                }
            ],
        )
        ok_pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=ok_sid,
            active_path=str(ok_path),
        )
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[ok_pane]) as lp_spy,
            mock.patch.object(mod, "_tmux_display_message"),
            mock.patch.dict(os.environ, {"HOME": str(self.home), "TMUX_PANE": "%329"}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.main(
                    [
                        "open",
                        ".",
                        "--mode",
                        "last",
                        "--app",
                        "",
                        "--output-dir",
                        str(self.out_dir),
                        "--no-open",
                        "--no-display",
                    ]
                )
        self.assertEqual(rc, 0)
        lp_spy.assert_called_once()
        self.assertEqual(lp_spy.call_args.kwargs.get("target"), "%329")
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["command"], "open")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["mode"], "last")
        self.assertFalse(parsed["opened"])
        self.assertEqual(parsed["turns"], 1)
        self.assertGreater(parsed["chars"], 0)
        self.assertTrue(Path(parsed["path"]).is_file())

        # Verify exact tmux-bridge flag order: `open --mode session --app "" %329`
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[ok_pane]) as lp_spy2,
            mock.patch.object(mod, "_tmux_display_message"),
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
        ):
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = mod.main(
                    [
                        "open",
                        "--mode",
                        "session",
                        "--app",
                        "",
                        "%329",
                        "--output-dir",
                        str(self.out_dir),
                        "--no-open",
                        "--no-display",
                    ]
                )
        self.assertEqual(rc2, 0)
        lp_spy2.assert_called_once()
        self.assertEqual(lp_spy2.call_args.kwargs.get("target"), "%329")
        parsed2 = json.loads(buf2.getvalue())
        self.assertEqual(parsed2["command"], "open")
        self.assertTrue(parsed2["ok"])
        self.assertEqual(parsed2["mode"], "session")

    def test_qa_regressions_dsh_reasoning_kimi_origin_claude_tool_split_null_and_write_oserror(
        self,
    ) -> None:
        # 1. DSH reasoning & tool-call blocks must not leak and trailing tool-call sets running=True
        if shutil.which("zstd"):
            dsh_sid = "d5000001-1111-4d50-8d50-d50000000001"
            dsh_path = (
                self.home / ".dsh" / "sessions" / "--tmp-proj--" / dsh_sid / "session.v4.jsonl.zstd"
            )
            write_zstd_jsonl(
                dsh_path,
                [
                    {"type": "session", "version": 4, "id": dsh_sid, "createdAt": 1796977000000},
                    {
                        "type": "user/message",
                        "time": 1796977001000,
                        "data": {
                            "source": {"kind": "user"},
                            "content": [{"type": "text", "text": "Diagnose DSH reasoning leak"}],
                        },
                    },
                    {
                        "type": "assistant/message",
                        "time": 1796977002000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "reasoning", "text": "SECRET_DSH_COT_STEP1"},
                                    {"type": "text", "text": "Visible DSH step 1."},
                                    {"type": "tool-call", "toolName": "read_file"},
                                ],
                            }
                        },
                    },
                    {
                        "type": "assistant/message",
                        "time": 1796977003000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "reasoning", "text": "SECRET_DSH_COT_STEP2"},
                                    {"type": "tool-call", "toolName": "shell"},
                                    {"type": "tool-result", "text": "SECRET_DSH_TOOL_RESULT"},
                                ],
                            }
                        },
                    },
                ],
            )
            dsh_pane = make_pane(
                agent="dsh",
                current_command="dsh-tui",
                session_id=dsh_sid,
                active_path=str(dsh_path),
            )
            res_dsh_last, code = self._run_open(dsh_pane, mode="last")
            self.assertEqual(code, 0)
            self.assertTrue(res_dsh_last["running"])
            dsh_last_md = Path(res_dsh_last["path"]).read_text(encoding="utf-8")
            self.assertIn("Visible DSH step 1.", dsh_last_md)
            self.assertNotIn("SECRET_DSH_COT", dsh_last_md)
            self.assertNotIn("SECRET_DSH_TOOL_RESULT", dsh_last_md)

            res_dsh_sess, code = self._run_open(dsh_pane, mode="session")
            self.assertEqual(code, 0)
            self.assertTrue(res_dsh_sess["running"])
            dsh_sess_md = Path(res_dsh_sess["path"]).read_text(encoding="utf-8")
            self.assertIn("Visible DSH step 1.", dsh_sess_md)
            self.assertNotIn("SECRET_DSH_COT", dsh_sess_md)
            self.assertNotIn("SECRET_DSH_TOOL_RESULT", dsh_sess_md)

            # 1b. DSH embedded tool-call (id="c1") + top-level tool/call (callId="c1") deduplicates to 1
            dsh_dedup_sid = "d5000002-1111-4d50-8d50-d50000000002"
            dsh_dedup_path = (
                self.home
                / ".dsh"
                / "sessions"
                / "--tmp-proj--"
                / dsh_dedup_sid
                / "session.v4.jsonl.zstd"
            )
            write_zstd_jsonl(
                dsh_dedup_path,
                [
                    {"type": "session", "version": 4, "id": dsh_dedup_sid, "createdAt": 1796977100000},
                    {
                        "type": "user/message",
                        "time": 1796977101000,
                        "data": {
                            "source": {"kind": "user"},
                            "content": [{"type": "text", "text": "Count tool calls once"}],
                        },
                    },
                    {
                        "type": "assistant/message",
                        "time": 1796977102000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": "Checking file."},
                                    {"type": "tool-call", "id": "c1", "toolName": "read_file"},
                                ],
                            }
                        },
                    },
                    {
                        "type": "tool/call",
                        "time": 1796977103000,
                        "data": {"callId": "c1", "name": "read_file"},
                    },
                    {
                        "type": "assistant/message",
                        "time": 1796977104000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "Done checking file."}],
                            }
                        },
                    },
                ],
            )
            dsh_dedup_pane = make_pane(
                agent="dsh",
                current_command="dsh-tui",
                session_id=dsh_dedup_sid,
                active_path=str(dsh_dedup_path),
            )
            res_dd, code = self._run_open(dsh_dedup_pane, mode="session")
            self.assertEqual(code, 0)
            self.assertFalse(res_dd["running"])
            dd_md = Path(res_dd["path"]).read_text(encoding="utf-8")
            self.assertIn("*(1 tool call)*", dd_md)
            self.assertNotIn("*(2 tool calls)*", dd_md)

        # 2. Kimi context.append_message with non-user origin (skill_activation) must not leak
        #    as a fake user turn in session mode or falsely set running=True in last mode.
        kimi_sid = "session_f1000001-1111-4f10-8f10-f10000000001"
        kimi_path = (
            self.home / ".kimi-code" / "sessions" / "wd_1" / kimi_sid / "agents" / "main" / "wire.jsonl"
        )
        write_jsonl(
            kimi_path,
            [
                {
                    "type": "context.append_message",
                    "time": 1796978000000,
                    "message": {
                        "role": "user",
                        "origin": {"kind": "user"},
                        "content": [{"type": "text", "text": "Genuine Kimi user prompt"}],
                    },
                },
                {
                    "type": "context.append_message",
                    "time": 1796978001000,
                    "message": {
                        "role": "user",
                        "origin": {"kind": "skill_activation", "skill": "demo"},
                        "content": [{"type": "text", "text": "Skill tool loaded instructions..."}],
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796978002000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "text", "text": "Clean Kimi reply."},
                    },
                },
                {
                    "type": "context.append_message",
                    "time": 1796978003000,
                    "message": {
                        "role": "user",
                        "origin": {"kind": "skill_activation", "skill": "post"},
                        "content": [{"type": "text", "text": "Skill tool loaded trailing instructions..."}],
                    },
                },
            ],
        )
        kimi_pane = make_pane(
            agent="kimi",
            current_command="kimi",
            session_id=kimi_sid,
            active_path=str(kimi_path),
        )
        res_k_last, code = self._run_open(kimi_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertFalse(res_k_last["running"])
        self.assertIn("Clean Kimi reply.", Path(res_k_last["path"]).read_text(encoding="utf-8"))

        res_k_sess, code = self._run_open(kimi_pane, mode="session")
        self.assertEqual(code, 0)
        self.assertFalse(res_k_sess["running"])
        self.assertEqual(res_k_sess["turns"], 1)
        k_sess_md = Path(res_k_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("Genuine Kimi user prompt", k_sess_md)
        self.assertIn("Clean Kimi reply.", k_sess_md)
        self.assertNotIn("Skill tool loaded", k_sess_md)

        # 3. Claude same-message.id text(A) -> tool_use -> text(B): fast path matches full parse
        claude_sid = "c1000001-1111-4c10-8c10-c10000000001"
        claude_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{claude_sid}.jsonl"
        write_jsonl(
            claude_path,
            [
                {
                    "type": "user",
                    "timestamp": "2026-12-11T09:20:00Z",
                    "message": {"role": "user", "content": "Split test"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T09:20:01Z",
                    "message": {
                        "id": "msg_same_mid",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Before tool A"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T09:20:02Z",
                    "message": {
                        "id": "msg_same_mid",
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": "Read"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-11T09:20:03Z",
                    "message": {
                        "id": "msg_same_mid",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "After tool B"}],
                    },
                },
            ],
        )
        claude_pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=claude_sid,
            active_path=str(claude_path),
        )
        res_cl_fast, code = self._run_open(claude_pane, mode="last")
        self.assertEqual(code, 0)
        cl_fast_md = Path(res_cl_fast["path"]).read_text(encoding="utf-8")
        self.assertIn("After tool B", cl_fast_md)
        self.assertNotIn("Before tool A", cl_fast_md)

        # Force fallback path and confirm identical markdown & filename hash
        with (
            mock.patch.object(mod, "_scan_last_assistant_backward", return_value=None),
            mock.patch.object(live_sessions, "list_live_panes", return_value=[claude_pane]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res_cl_fb, code_fb = mod.open_pane_session(
                target="%329",
                mode="last",
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code_fb, 0)
        self.assertEqual(res_cl_fb["path"], res_cl_fast["path"])

        # 4. Antigravity JSON null content must never serialize as "None"
        agy_sid = "a1000001-1111-4a10-8a10-a10000000001"
        agy_path = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / agy_sid
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        write_jsonl(
            agy_path,
            [
                {"type": "USER_INPUT", "created_at": "2026-12-11T09:30:00Z", "content": None},
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T09:30:01Z",
                    "content": "Actual reply before null tool step.",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T09:30:02Z",
                    "content": None,
                    "tool_calls": [{"name": "read_file"}],
                },
            ],
        )
        agy_pane = make_pane(
            agent="antigravity",
            current_command="agy",
            session_id=agy_sid,
            active_path=str(agy_path),
        )
        res_agy, code = self._run_open(agy_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertTrue(res_agy["running"])
        agy_md = Path(res_agy["path"]).read_text(encoding="utf-8")
        self.assertIn("Actual reply before null tool step.", agy_md)
        self.assertNotIn("\nNone", agy_md)

        # 5. Unwritable output_dir returns ok=False, code=1, and displays error toast
        blocker = self.home / "file-blocking-dir"
        blocker.write_text("not a directory", encoding="utf-8")
        blocked_out = blocker / "nested"
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[claude_pane]),
            mock.patch.object(mod, "_tmux_display_message") as toast_spy,
        ):
            res_werr, code_werr = mod.open_pane_session(
                target="%329",
                mode="last",
                output_dir=blocked_out,
                open_viewer=False,
                display=True,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code_werr, 1)
        self.assertFalse(res_werr["ok"])
        self.assertFalse(res_werr["opened"])
        self.assertIn("Failed to write Markdown", res_werr["banner"])
        toast_spy.assert_called_once()
        self.assertIn("Failed to write Markdown", toast_spy.call_args.args[0])

    def test_live_slot_reuse_writable_and_pin_isolation(self) -> None:
        sid_a = "aaaa1111-1111-4aaa-8aaa-aaaaaaaa1111"
        path_a = self.home / ".claude" / "projects" / "-tmp-proj" / f"{sid_a}.jsonl"
        write_jsonl(
            path_a,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-14T01:00:00Z",
                    "message": {"id": "m1", "role": "assistant", "content": "First reply A."},
                }
            ],
        )
        pane_a = make_pane(
            agent="claude",
            current_command="claude",
            session_id=sid_a,
            active_path=str(path_a),
        )

        # 1. Default open writes fixed writable live slot aipane-last.md (0o644)
        res_a1, code = self._run_open(pane_a, mode="last")
        self.assertEqual(code, 0)
        self.assertFalse(res_a1["pinned"])
        slot_last = Path(res_a1["path"])
        self.assertEqual(slot_last, self.out_dir.resolve() / "aipane-last.md")
        self.assertNotEqual(slot_last.stat().st_mode & 0o200, 0)
        self.assertIn("First reply A.", slot_last.read_text(encoding="utf-8"))

        # Auto-heals a leftover 0o444 live slot back to writable even if content is identical
        os.chmod(slot_last, 0o444)
        res_a1_again, code = self._run_open(pane_a, mode="last")
        self.assertEqual(code, 0)
        self.assertEqual(Path(res_a1_again["path"]), slot_last)
        self.assertNotEqual(slot_last.stat().st_mode & 0o200, 0)

        # 2. Same session new turn + completely different session reuse exact same aipane-last.md
        write_jsonl(
            path_a,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-14T01:00:00Z",
                    "message": {"id": "m1", "role": "assistant", "content": "First reply A."},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-14T01:01:00Z",
                    "message": {"id": "m2", "role": "assistant", "content": "Second reply A."},
                },
            ],
        )
        res_a2, code = self._run_open(pane_a, mode="last")
        self.assertEqual(code, 0)
        self.assertEqual(Path(res_a2["path"]), slot_last)
        self.assertNotEqual(slot_last.stat().st_mode & 0o200, 0)
        self.assertIn("Second reply A.", slot_last.read_text(encoding="utf-8"))

        sid_b = "bbbb2222-2222-4bbb-8bbb-bbbbbbbb2222"
        path_b = self.home / ".claude" / "projects" / "-tmp-proj" / f"{sid_b}.jsonl"
        write_jsonl(
            path_b,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-14T01:02:00Z",
                    "message": {"id": "m1", "role": "assistant", "content": "Reply from session B."},
                }
            ],
        )
        pane_b = make_pane(
            agent="claude",
            current_command="claude",
            session_id=sid_b,
            active_path=str(path_b),
        )
        res_b, code = self._run_open(pane_b, mode="last")
        self.assertEqual(code, 0)
        self.assertEqual(Path(res_b["path"]), slot_last)
        self.assertIn("Reply from session B.", slot_last.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in self.out_dir.glob("*.md")], ["aipane-last.md"])

        # 3. Full session uses separate fixed writable live slot aipane-session.md
        res_sess, code = self._run_open(pane_b, mode="session")
        self.assertEqual(code, 0)
        slot_sess = Path(res_sess["path"])
        self.assertEqual(slot_sess, self.out_dir.resolve() / "aipane-session.md")
        self.assertNotEqual(slot_sess.stat().st_mode & 0o200, 0)

        # 4. --pin writes a writable (0o644) hashed snapshot under pins/ with dedup & prune immunity
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane_b]),
            mock.patch.object(mod, "_tmux_display_message"),
            mock.patch.dict(os.environ, {"HOME": str(self.home), "TMUX_PANE": "%329"}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.main(
                    [
                        "open",
                        "--mode",
                        "last",
                        "--pin",
                        "--output-dir",
                        str(self.out_dir),
                        "--no-open",
                        "--no-display",
                        "--",
                        "%329",
                    ]
                )
        self.assertEqual(rc, 0)
        pin_res = json.loads(buf.getvalue())
        self.assertTrue(pin_res["ok"])
        self.assertTrue(pin_res["pinned"])
        self.assertTrue(pin_res["banner"].startswith("Saved pinned "))
        pin_path = Path(pin_res["path"])
        self.assertEqual(pin_path.parent, self.out_dir.resolve() / "pins")
        self.assertRegex(pin_path.name, mod._READER_MANAGED_FILE_RE)
        self.assertNotEqual(pin_path.stat().st_mode & 0o200, 0)

        # Pinning identical content reuses same pinned path
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane_b]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            pin_res2, code2 = mod.open_pane_session(
                target="%329",
                mode="last",
                pinned=True,
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now + 30 * 86400,
            )
        self.assertEqual(code2, 0)
        self.assertEqual(Path(pin_res2["path"]), pin_path)

        # Pruning even 30 days later never deletes live slots or pins/
        old_ts = self.now - 30 * 86400
        os.utime(slot_last, (old_ts, old_ts))
        os.utime(slot_sess, (old_ts, old_ts))
        os.utime(pin_path, (old_ts, old_ts))
        mod._prune_reader_cache(self.out_dir, now=self.now)
        self.assertTrue(slot_last.is_file())
        self.assertTrue(slot_sess.is_file())
        self.assertTrue(pin_path.is_file())

    def test_clean_reader_windows_safety_boundaries_and_cli(self) -> None:
        out_dir = self.out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        pins_dir = out_dir / "pins"
        pins_dir.mkdir(parents=True, exist_ok=True)

        # Build test files inside and outside out_dir
        live_last = out_dir / "aipane-last.md"
        live_last.write_text("live", encoding="utf-8")

        legacy_clean = out_dir / "agy-11111111-last-aaaaaaaa.md"
        legacy_clean.write_text("legacy clean", encoding="utf-8")
        legacy_edited = out_dir / "agy-22222222-last-bbbbbbbb.md"
        legacy_edited.write_text("legacy edited", encoding="utf-8")
        legacy_unverified = out_dir / "agy-33333333-last-cccccccc.md"
        legacy_unverified.write_text("legacy unverified", encoding="utf-8")
        legacy_orphan = out_dir / "codex-44444444-last-dddddddd.md"
        legacy_orphan.write_text("legacy orphan", encoding="utf-8")

        pin_file = pins_dir / "claude-55555555-last-eeeeeeee.md"
        pin_file.write_text("pinned", encoding="utf-8")

        unrelated_in_dir = out_dir / "my-notes.md"
        unrelated_in_dir.write_text("keep me", encoding="utf-8")
        outside_file = self.home / "AGENTS.md"
        outside_file.write_text("personal", encoding="utf-8")
        symlink_escape = out_dir / "agy-99999999-last-ffffffff.md"
        symlink_escape.symlink_to(outside_file)

        # Classification unit checks
        self.assertEqual(mod._classify_reader_path(live_last, out_dir), "live")
        self.assertEqual(mod._classify_reader_path(legacy_clean, out_dir), "legacy")
        self.assertEqual(mod._classify_reader_path(pin_file, out_dir), "pin")
        self.assertIsNone(mod._classify_reader_path(unrelated_in_dir, out_dir))
        self.assertIsNone(mod._classify_reader_path(outside_file, out_dir))
        self.assertIsNone(mod._classify_reader_path(symlink_escape, out_dir))
        self.assertIsNone(mod._parse_file_uri_to_path(""))
        self.assertIsNone(mod._parse_file_uri_to_path("https://example.com/a.md"))
        self.assertEqual(mod._parse_file_uri_to_path(legacy_clean.as_uri()), legacy_clean)

        mock_windows = [
            {"subrole": "AXStandardWindow", "doc_uri": live_last.as_uri(), "title": "aipane-last.md", "edited": False, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": legacy_clean.as_uri(), "title": legacy_clean.name, "edited": False, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": legacy_edited.as_uri(), "title": legacy_edited.name, "edited": True, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": legacy_unverified.as_uri(), "title": legacy_unverified.name, "edited": None, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": pin_file.as_uri(), "title": pin_file.name, "edited": False, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": "", "title": "未命名7", "edited": False, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": outside_file.as_uri(), "title": "AGENTS.md", "edited": False, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": unrelated_in_dir.as_uri(), "title": "my-notes.md", "edited": False, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": symlink_escape.as_uri(), "title": symlink_escape.name, "edited": False, "has_close": True},
            {"subrole": "AXFloatingWindow", "doc_uri": legacy_clean.as_uri(), "title": "aux", "edited": False, "has_close": True},
        ]

        # 1. Dry-run reports exact window + disk counts without closing or deleting anything
        with (
            mock.patch.object(mod, "_list_macos_app_windows", return_value=(True, mock_windows)),
            mock.patch.object(mod, "_close_macos_app_windows") as close_spy,
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            dry_res, code = mod.clean_reader_windows(
                app="Typora",
                output_dir=out_dir,
                dry_run=True,
                display=False,
                home=self.home,
                environment=self._base_env(),
                platform="darwin",
            )
        self.assertEqual(code, 0)
        self.assertTrue(dry_res["ok"])
        self.assertEqual(dry_res["windows_matched"], 2)  # live_last + legacy_clean
        self.assertEqual(dry_res["windows_closed"], 0)
        self.assertEqual(dry_res["skipped_edited"], 1)
        self.assertEqual(dry_res["skipped_unverified"], 1)
        self.assertEqual(dry_res["skipped_pins"], 1)
        self.assertEqual(dry_res["files_matched"], 2)  # legacy_clean + legacy_orphan
        self.assertEqual(dry_res["files_removed"], 0)
        close_spy.assert_not_called()
        self.assertTrue(legacy_clean.is_file())
        self.assertTrue(legacy_orphan.is_file())

        # 2. AX failure fails safely and deletes ZERO disk files (never orphans open windows)
        with (
            mock.patch.object(mod, "_list_macos_app_windows", side_effect=RuntimeError("TCC denied")),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            err_res, err_code = mod.clean_reader_windows(
                app="Typora",
                output_dir=out_dir,
                display=False,
                home=self.home,
                environment=self._base_env(),
                platform="darwin",
            )
        self.assertEqual(err_code, 1)
        self.assertFalse(err_res["ok"])
        self.assertTrue(legacy_clean.is_file())
        self.assertTrue(legacy_orphan.is_file())

        # 3. Missing --app on macOS fails cleanly
        with mock.patch.object(mod, "_tmux_display_message"):
            no_app_res, no_app_code = mod.clean_reader_windows(
                app="",
                output_dir=out_dir,
                display=False,
                home=self.home,
                environment=self._base_env(),
                platform="darwin",
            )
        self.assertEqual(no_app_code, 1)
        self.assertFalse(no_app_res["ok"])

        # 4. Real clean (default include_pins=False): closes ONLY live_last & legacy_clean,
        #    deletes ONLY legacy_clean & legacy_orphan; protects edited, unverified, pin, user docs
        expected_targets = [live_last.as_uri(), legacy_clean.as_uri()]
        with (
            mock.patch.object(mod, "_list_macos_app_windows", return_value=(True, mock_windows)),
            mock.patch.object(mod, "_close_macos_app_windows", return_value=(expected_targets, [])) as close_spy,
            mock.patch.object(mod, "_tmux_display_message") as toast_spy,
        ):
            res, code = mod.clean_reader_windows(
                app="Typora",
                output_dir=out_dir,
                display=True,
                home=self.home,
                environment=self._base_env(),
                platform="darwin",
            )
        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        close_spy.assert_called_once()
        self.assertEqual(close_spy.call_args.args[1], expected_targets)
        self.assertEqual(res["windows_closed"], 2)
        self.assertEqual(res["files_removed"], 2)
        self.assertFalse(legacy_clean.exists())
        self.assertFalse(legacy_orphan.exists())
        self.assertTrue(live_last.is_file())
        self.assertTrue(legacy_edited.is_file())
        self.assertTrue(legacy_unverified.is_file())
        self.assertTrue(pin_file.is_file())
        self.assertTrue(unrelated_in_dir.is_file())
        self.assertTrue(outside_file.is_file())
        self.assertTrue(symlink_escape.is_symlink())
        toast_spy.assert_called_once()
        self.assertIn("Cleaned 2 reader windows in Typora", toast_spy.call_args.args[0])

        # 5. include_pins=True also closes & removes clean pinned snapshot while still protecting edited/unverified
        pin_plus_guarded_windows = [
            {"subrole": "AXStandardWindow", "doc_uri": legacy_edited.as_uri(), "title": legacy_edited.name, "edited": True, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": legacy_unverified.as_uri(), "title": legacy_unverified.name, "edited": None, "has_close": True},
            {"subrole": "AXStandardWindow", "doc_uri": pin_file.as_uri(), "title": pin_file.name, "edited": False, "has_close": True},
        ]
        with (
            mock.patch.object(mod, "_list_macos_app_windows", return_value=(True, pin_plus_guarded_windows)),
            mock.patch.object(mod, "_close_macos_app_windows", return_value=([pin_file.as_uri()], [])),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            pin_clean_res, pin_clean_code = mod.clean_reader_windows(
                app="Typora",
                output_dir=out_dir,
                include_pins=True,
                display=False,
                home=self.home,
                environment=self._base_env(),
                platform="darwin",
            )
        self.assertEqual(pin_clean_code, 0)
        self.assertEqual(pin_clean_res["windows_closed"], 1)
        self.assertEqual(pin_clean_res["files_removed"], 1)
        self.assertFalse(pin_file.exists())
        self.assertTrue(legacy_edited.is_file())
        self.assertTrue(legacy_unverified.is_file())

        # 6. Linux platform cleans legacy files without calling macOS Accessibility
        linux_legacy = out_dir / "codex-77777777-last-12345678.md"
        linux_legacy.write_text("linux legacy", encoding="utf-8")
        with (
            mock.patch.object(mod, "_list_macos_app_windows") as list_spy,
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            lin_res, lin_code = mod.clean_reader_windows(
                app="",
                output_dir=out_dir,
                display=False,
                home=self.home,
                environment=self._base_env(),
                platform="linux",
            )
        self.assertEqual(lin_code, 0)
        list_spy.assert_not_called()
        self.assertFalse(linux_legacy.exists())

        # 7. CLI flag validation for --clean / --pin / --dry-run / --include-pins / --include-superseded
        for bad_argv in (
            ["open", "--clean", "--pin"],
            ["open", "--clean", "--include-superseded"],
            ["open", "--clean", "%329"],
            ["open", "--dry-run"],
            ["open", "--include-pins"],
            ["open", "--mode", "last", "--include-superseded", "%329"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.main(bad_argv)
            self.assertEqual(rc, 1, f"expected error for {bad_argv}")
            self.assertIn("error", json.loads(buf.getvalue()))

    def _seed_agy_db(
        self,
        sid: str,
        steps: list[tuple[int, int, int]],
        *,
        is_ide: bool = False,
        extra_meta_rows: int = 1,
    ) -> Path:
        import sqlite3
        from contextlib import closing

        root_name = "antigravity" if is_ide else "antigravity-cli"
        db_path = self.home / ".gemini" / root_name / "conversations" / f"{sid}.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        for p in (db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")):
            if p.exists():
                p.unlink()
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                conn.execute("CREATE TABLE trajectory_meta (id INTEGER PRIMARY KEY, cascade_id TEXT)")
                conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER)")
                for _ in range(extra_meta_rows):
                    conn.execute("INSERT INTO trajectory_meta (cascade_id) VALUES (?)", (sid,))
                conn.executemany("INSERT INTO steps (idx, step_type, status) VALUES (?, ?, ?)", steps)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        return db_path

    def _agy_transcript_path(self, sid: str, *, is_ide: bool = False) -> Path:
        root_name = "antigravity" if is_ide else "antigravity-cli"
        return (
            self.home
            / ".gemini"
            / root_name
            / "brain"
            / sid
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )

    def test_agy_rewind_checkpoint_in_progress_last_and_include_superseded(self) -> None:
        """Replicate 03e2d29d: CHECKPOINT + 2 rewinds, L391-L393 in-progress last, L394 final, clean vs --include-superseded."""
        sid = "03e2d29d-1111-403e-803e-03e2d29d0001"
        tpath = self._agy_transcript_path(sid)

        base_records = [
            # Effective Turn 1 (step 0..1)
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T08:00:00Z", "content": "<USER_REQUEST>Turn 1 question</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:00:05Z", "content": "Turn 1 answer"},
            # Compaction checkpoint + first small same-step rewind (step 2 replaced)
            {"step_index": 2, "type": "CHECKPOINT", "created_at": "2026-12-14T08:01:00Z", "content": "old checkpoint"},
            {"step_index": 2, "type": "CHECKPOINT", "created_at": "2026-12-14T08:01:05Z", "content": "kept checkpoint"},
            # Effective Turn 2 (step 3..4) — L289 equivalent
            {"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-14T08:02:00Z", "content": "<USER_REQUEST>Turn 2 kept question</USER_REQUEST>"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:02:10Z", "content": "KEPT_REPLY_L289"},
            # Superseded branch (steps 5..7) — L290..L390 equivalent (will be rewound!)
            {"step_index": 5, "type": "USER_INPUT", "created_at": "2026-12-14T08:03:00Z", "content": "<USER_REQUEST>commit</USER_REQUEST>"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:03:05Z", "content": "Running checks", "tool_calls": [{"name": "run_command"}]},
            {"step_index": 7, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:03:15Z", "content": "SUPERSEDED_REPLY_L390"},
            # Rewind back to step 5 — L391..L393 in-progress (new user prompt + tool call, no reply text yet)
            {"step_index": 5, "type": "USER_INPUT", "created_at": "2026-12-14T08:05:00Z", "content": "<USER_REQUEST>/ketchup</USER_REQUEST>"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:05:05Z", "content": "", "tool_calls": [{"name": "read_file"}]},
        ]
        write_jsonl(tpath, base_records)
        self._seed_agy_db(
            sid,
            [(0, 14, 3), (1, 15, 3), (2, 20, 3), (3, 14, 3), (4, 15, 3), (5, 14, 3), (6, 15, 2)],
        )
        pane = make_pane(
            agent="antigravity",
            current_command="agy",
            session_id=sid,
            title="Rewind review",
            active_path=str(tpath),
            activity="idle",
        )

        # 1. At L391-L393 in-progress cut: `open --mode last` MUST return KEPT_REPLY_L289 (NOT SUPERSEDED_REPLY_L390) with running=True
        res_mid, code_mid = self._run_open(pane, mode="last")
        self.assertEqual(code_mid, 0)
        self.assertTrue(res_mid["running"])
        self.assertNotIn("warnings", res_mid)
        mid_md = Path(res_mid["path"]).read_text(encoding="utf-8")
        self.assertIn("KEPT_REPLY_L289", mid_md)
        self.assertNotIn("SUPERSEDED_REPLY_L390", mid_md)
        self.assertNotIn("> Note:", mid_md)
        self.assertNotIn("rewound", res_mid["banner"].lower())

        # 2. Now L394 final assistant reply lands -> `open --mode last` picks L394 with running=False
        final_records = [
            *base_records,
            {"step_index": 7, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:05:20Z", "content": "FINAL_REPLY_L394"},
        ]
        write_jsonl(tpath, final_records)
        self._seed_agy_db(
            sid,
            [(0, 14, 3), (1, 15, 3), (2, 20, 3), (3, 14, 3), (4, 15, 3), (5, 14, 3), (6, 15, 3), (7, 15, 3)],
        )

        res_last, code_last = self._run_open(pane, mode="last")
        self.assertEqual(code_last, 0)
        self.assertFalse(res_last["running"])
        last_md = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("FINAL_REPLY_L394", last_md)
        self.assertNotIn("SUPERSEDED_REPLY_L390", last_md)
        self.assertNotIn("> Note:", last_md)

        # 3. Default `open --mode session`: clean zero-trace output, Turn 1..3 strictly consecutive
        res_sess, code_sess = self._run_open(pane, mode="session")
        self.assertEqual(code_sess, 0)
        self.assertEqual(res_sess["turns"], 3)
        self.assertFalse(res_sess["running"])
        self.assertNotIn("warnings", res_sess)
        sess_md = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("## Turn 1 · Turn 1 question", sess_md)
        self.assertIn("## Turn 2 · Turn 2 kept question", sess_md)
        self.assertIn("## Turn 3 · /ketchup", sess_md)
        self.assertEqual(sess_md.count("### User"), 3)
        self.assertEqual(sess_md.count("### AGY"), 3)
        self.assertNotIn("## Turn 4", sess_md)
        self.assertIn("/ketchup", sess_md)
        self.assertIn("FINAL_REPLY_L394", sess_md)
        self.assertNotIn("SUPERSEDED_REPLY_L390", sess_md)
        self.assertNotIn("\ncommit\n", sess_md)
        self.assertNotIn("<details>", sess_md)
        self.assertNotIn("> Note:", sess_md)
        self.assertNotIn("superseded", sess_md.lower())

        # 4. Explicit `open --mode session --include-superseded`: folds rewound turns in <details> without incrementing Turn 1..3
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod, "_tmux_display_message"),
            mock.patch.dict(os.environ, {"HOME": str(self.home), "TMUX_PANE": "%329"}),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_sup = mod.main(
                    [
                        "open",
                        "%329",
                        "--mode",
                        "session",
                        "--include-superseded",
                        "--output-dir",
                        str(self.out_dir),
                        "--no-open",
                        "--no-display",
                    ]
                )
        self.assertEqual(rc_sup, 0)
        res_sup = json.loads(buf.getvalue())
        self.assertEqual(res_sup["turns"], 3)
        self.assertFalse(res_sup["running"])
        sup_md = Path(res_sup["path"]).read_text(encoding="utf-8")
        self.assertIn("<details>\n<summary>Superseded (rewound)</summary>", sup_md)
        self.assertIn("SUPERSEDED_REPLY_L390", sup_md)
        self.assertIn("commit", sup_md)
        self.assertIn("## Turn 3 · /ketchup", sup_md)
        self.assertNotIn("## Turn 4", sup_md)

    def test_agy_tail_rewind_d_less_than_l_empty_slot_guard_and_db_degradation(self) -> None:
        """Replicate bc1e5efe / be195fcf (D < L), first-turn rewind no-overwrite guard, and corrupt DB notice."""
        # 1. Stable D < L tail rewind: retracted assistant reply + trailing tool call must NOT leak or set running=True
        sid1 = "bc1e5efe-1111-4bc1-8bc1-bc1e5efe0001"
        tpath1 = self._agy_transcript_path(sid1)
        write_jsonl(
            tpath1,
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T09:00:00Z", "content": "<USER_REQUEST>Valid turn 1</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T09:00:05Z", "content": "VALID_STEP_1_REPLY"},
                {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-14T09:01:00Z", "content": "<USER_REQUEST>Rewound tail prompt</USER_REQUEST>"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T09:01:05Z", "content": "RETRACTED_STEP_66_REPLY", "tool_calls": [{"name": "bash"}]},
            ],
        )
        old_ts = self.now - 120
        os.utime(tpath1, (old_ts, old_ts))
        self._seed_agy_db(sid1, [(0, 14, 3), (1, 15, 3)])
        pane1 = make_pane(
            agent="antigravity",
            current_command="agy",
            session_id=sid1,
            active_path=str(tpath1),
            activity="idle",
        )
        res1, code1 = self._run_open(pane1, mode="last")
        self.assertEqual(code1, 0)
        self.assertFalse(res1["running"])
        self.assertNotIn("warnings", res1)
        md1 = Path(res1["path"]).read_text(encoding="utf-8")
        self.assertIn("VALID_STEP_1_REPLY", md1)
        self.assertNotIn("RETRACTED_STEP_66_REPLY", md1)
        self.assertNotIn("> Note:", md1)

        # 2. First-turn rewind leaves NO effective assistant reply -> fails with exit 1 and preserves existing live slot
        sid_empty = "be195fcf-1111-4be1-8be1-be195fcf0002"
        tpath_empty = self._agy_transcript_path(sid_empty)
        write_jsonl(
            tpath_empty,
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T09:10:00Z", "content": "<USER_REQUEST>First prompt</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T09:10:05Z", "content": "RETRACTED_FIRST_REPLY"},
            ],
        )
        os.utime(tpath_empty, (old_ts, old_ts))
        self._seed_agy_db(sid_empty, [(0, 14, 3)])
        live_last_slot = self.out_dir / "aipane-last.md"
        before_slot_content = live_last_slot.read_text(encoding="utf-8")
        pane_empty = make_pane(
            agent="antigravity",
            current_command="agy",
            session_id=sid_empty,
            active_path=str(tpath_empty),
            activity="idle",
        )
        res_empty, code_empty = self._run_open(pane_empty, mode="last")
        self.assertEqual(code_empty, 1)
        self.assertFalse(res_empty["ok"])
        self.assertIn("has no assistant reply yet", res_empty["banner"])
        self.assertEqual(live_last_slot.read_text(encoding="utf-8"), before_slot_content)

        # 3. Degraded DB (corrupt / unreadable) -> visible notice in banner AND Markdown top bar + warnings
        sid_bad = "deadbeef-1111-4dea-8dea-deadbeef0003"
        tpath_bad = self._agy_transcript_path(sid_bad)
        write_jsonl(
            tpath_bad,
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T09:20:00Z", "content": "<USER_REQUEST>Ask under bad db</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T09:20:05Z", "content": "Reply from transcript only"},
            ],
        )
        bad_db = self.home / ".gemini" / "antigravity-cli" / "conversations" / f"{sid_bad}.db"
        bad_db.parent.mkdir(parents=True, exist_ok=True)
        bad_db.write_bytes(b"corrupt-not-sqlite-data")
        pane_bad = make_pane(
            agent="antigravity",
            current_command="agy",
            session_id=sid_bad,
            active_path=str(tpath_bad),
            activity="idle",
        )
        for m in ("last", "session"):
            res_bad, code_bad = self._run_open(pane_bad, mode=m)
            self.assertEqual(code_bad, 0)
            self.assertTrue(any("agy_db_unverified:busy_or_unreadable" in w for w in res_bad.get("warnings", [])))
            self.assertIn("Unverified rewind tail", res_bad["banner"])
            md_bad = Path(res_bad["path"]).read_text(encoding="utf-8")
            self.assertIn("> Note: Unverified rewind tail", md_bad)
            self.assertIn("Reply from transcript only", md_bad)

    def test_codex_stale_active_path_and_valid_history_base_thread_id(self) -> None:
        """Stale pane active_path must defer to SQLite head; uncommitted/locked DBs bypass fast scan; committed head keeps 0 discovery calls."""
        import sqlite3
        from contextlib import closing

        sid = "55555555-1111-4555-8555-555555555555"
        rid1 = "66666666-2222-4666-8666-666666666666"
        rid2 = "77777777-3333-4777-8777-777777777777"
        chome = self.home / ".codex"
        seg1 = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-00-00-{sid}_{rid1}.jsonl"
        seg2 = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-05-00-{sid}_{rid2}.jsonl"

        write_jsonl(
            seg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-14T02:00:00Z", "payload": {"id": sid, "rollout_id": rid1}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-14T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Prompt 1"}]}},
                {"ordinal": 2, "type": "response_item", "timestamp": "2026-12-14T02:00:02Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "KEPT_SEG1_REPLY_1"}]}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-12-14T02:00:03Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Retracted prompt 2"}]}},
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T02:00:04Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "RETRACTED_SEG1_REPLY_2"}]}},
            ],
        )
        # Valid history_base using `thread_id` (real Codex schema)
        write_jsonl(
            seg2,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-12-14T02:05:00Z",
                    "payload": {
                        "id": sid,
                        "rollout_id": rid2,
                        "history_base": {
                            "thread_id": rid1,
                            "end_ordinal_exclusive": 3,
                        },
                    },
                },
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T02:05:05Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Replacement prompt 2"}]}},
            ],
        )

        db_path = chome / "state_5.sqlite"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(seg2), int(self.now)))

        # 1. Stale pane active_path (points to old seg1 while SQLite committed seg2):
        #    `open --mode last` MUST NOT return RETRACTED_SEG1_REPLY_2; agrees with `open --mode session`
        stale_pane = make_pane(
            agent="codex",
            session_id=sid,
            active_path=str(seg1),
            storage_root=str(chome),
        )
        res_last, code_last = self._run_open(stale_pane, mode="last")
        self.assertEqual(code_last, 0)
        self.assertTrue(res_last["running"])
        last_md = Path(res_last["path"]).read_text(encoding="utf-8")
        self.assertIn("KEPT_SEG1_REPLY_1", last_md)
        self.assertNotIn("RETRACTED_SEG1_REPLY_2", last_md)

        res_sess, code_sess = self._run_open(stale_pane, mode="session")
        self.assertEqual(code_sess, 0)
        self.assertEqual(res_sess["turns"], 2)
        sess_md = Path(res_sess["path"]).read_text(encoding="utf-8")
        self.assertIn("KEPT_SEG1_REPLY_1", sess_md)
        self.assertIn("Replacement prompt 2", sess_md)
        self.assertNotIn("RETRACTED_SEG1_REPLY_2", sess_md)

        # Codex `open --mode session --include-superseded` folds rolled-back ordinal 3-4 without incrementing Turn 1..2
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[stale_pane]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res_sup, code_sup = mod.open_pane_session(
                target="%329",
                mode="session",
                include_superseded=True,
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code_sup, 0)
        self.assertEqual(res_sup["turns"], 2)
        sup_md = Path(res_sup["path"]).read_text(encoding="utf-8")
        self.assertIn("<details>\n<summary>Superseded (rewound)</summary>", sup_md)
        self.assertIn("RETRACTED_SEG1_REPLY_2", sup_md)
        self.assertNotIn("## Turn 3", sup_md)

        # 2. When seg2 has a new committed reply and active_path == seg2 == SQLite head:
        #    fast path preserves disc_spy.call_count == 0
        write_jsonl(
            seg2,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-12-14T02:05:00Z",
                    "payload": {
                        "id": sid,
                        "rollout_id": rid2,
                        "history_base": {
                            "thread_id": rid1,
                            "end_ordinal_exclusive": 3,
                        },
                    },
                },
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T02:05:05Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Replacement prompt 2"}]}},
                {"ordinal": 5, "type": "response_item", "timestamp": "2026-12-14T02:05:10Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "COMMITTED_SEG2_REPLY_2"}]}},
            ],
        )
        head_pane = make_pane(
            agent="codex",
            session_id=sid,
            active_path=str(seg2),
            storage_root=str(chome),
        )
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[head_pane]),
            mock.patch.object(mod, "discover_agent_files") as disc_spy,
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res_head, code_head = mod.open_pane_session(
                target="%329",
                mode="last",
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code_head, 0)
        self.assertEqual(disc_spy.call_count, 0)
        self.assertIn("COMMITTED_SEG2_REPLY_2", Path(res_head["path"]).read_text(encoding="utf-8"))

        # 3. Uncommitted active_path (SQLite still points to seg1 while pane points to seg2):
        #    MUST refuse fast-scan, return seg1 committed reply, and warn uncommitted_active_rollout
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("UPDATE threads SET rollout_path = ? WHERE id = ?", (str(seg1), sid))
        res_uncomm, code_uncomm = self._run_open(head_pane, mode="last")
        self.assertEqual(code_uncomm, 0)
        self.assertIn("RETRACTED_SEG1_REPLY_2", Path(res_uncomm["path"]).read_text(encoding="utf-8"))
        self.assertTrue(
            any("uncommitted_active_rollout" in w for w in res_uncomm.get("warnings", [])),
            res_uncomm.get("warnings"),
        )

        # 4. Higher-version unreadable/locked state_6.sqlite MUST disable fast-scan and emit codex_sqlite_query_failed
        bad_db6 = chome / "state_6.sqlite"
        bad_db6.write_bytes(b"corrupt-higher-version-db")
        res_errdb, code_errdb = self._run_open(stale_pane, mode="last")
        self.assertEqual(code_errdb, 0)
        self.assertTrue(
            any("codex_sqlite_query_failed" in w for w in res_errdb.get("warnings", [])),
            res_errdb.get("warnings"),
        )

    def test_phase2_intra_file_projection_reader_modes_and_cross_branch_merge_guards(self) -> None:
        """Grok, Kimi, Pi, Claude never backward-scan, drop rewound/branched turns, and never merge across branches."""
        # 1. Grok: two consecutive rewound branches separated by rewind_marker + final effective branch
        grok_sid = "a0d35e86-1111-4a0d-8a0d-a0d35e860001"
        grok_path = self.home / ".grok" / "sessions" / "ws" / grok_sid / "updates.jsonl"
        write_jsonl(
            grok_path,
            [
                {
                    "timestamp": "2026-12-15T01:00:00Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 0},
                            "content": {"type": "text", "text": "Keep Q0"},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-15T01:00:01Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Keep A0"},
                        }
                    },
                },
                # Rewound branch #1 (promptIndex=1)
                {
                    "timestamp": "2026-12-15T01:01:00Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 1},
                            "content": {"type": "text", "text": "GROK_REWOUND_Q1A"},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-15T01:01:01Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "GROK_REWOUND_A1A_PART1 "},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-15T01:01:02Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "PART2"},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-15T01:01:05Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "rewind_marker",
                            "target_prompt_index": 1,
                        }
                    },
                },
                # Rewound branch #2 (promptIndex=1 again, immediately following rewind_marker with same role!)
                {
                    "timestamp": "2026-12-15T01:02:00Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 1},
                            "content": {"type": "text", "text": "GROK_REWOUND_Q1B"},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-15T01:02:05Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "rewind_marker",
                            "target_prompt_index": 1,
                        }
                    },
                },
                # Final effective promptIndex=1
                {
                    "timestamp": "2026-12-15T01:03:00Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 1},
                            "content": {"type": "text", "text": "GROK_EFF_Q1"},
                        }
                    },
                },
                {
                    "timestamp": "2026-12-15T01:03:01Z",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "GROK_EFF_A1"},
                        }
                    },
                },
            ],
        )
        grok_pane = make_pane(
            agent="grok",
            current_command="grok",
            session_id=grok_sid,
            active_path=str(grok_path),
        )

        # 2. Kimi: branch switch with paired legacyUndoLine + orphaned turn.prompt + retried identical prompt & turnId
        kimi_sid = "session_3c66e2fd-2222-43c6-83c6-3c66e2fd0002"
        kimi_path = (
            self.home
            / ".kimi-code"
            / "sessions"
            / "ws_hash"
            / kimi_sid
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        write_jsonl(
            kimi_path,
            [
                {"type": "metadata", "protocol_version": 2},
                {
                    "type": "turn.prompt",
                    "time": 1796977300000,
                    "promptId": "p_keep",
                    "origin": {"kind": "user"},
                    "input": [{"type": "text", "text": "Kimi keep Q1"}],
                },
                {
                    "type": "context.append_message",
                    "time": 1796977301000,
                    "message": {
                        "id": "p_keep",
                        "role": "user",
                        "origin": {"kind": "user"},
                        "content": [{"type": "text", "text": "Kimi keep Q1"}],
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977302000,
                    "event": {
                        "type": "content.part",
                        "turnId": "1",
                        "part": {"type": "text", "text": "Kimi keep A1"},
                    },
                },
                # Line 5: orphaned turn.prompt inside base.line=5 whose message lands at line 6!
                {
                    "type": "turn.prompt",
                    "time": 1796977310000,
                    "promptId": "p_undo",
                    "origin": {"kind": "user"},
                    "input": [{"type": "text", "text": "Kimi retried prompt"}],
                },
                {
                    "type": "context.append_message",
                    "time": 1796977311000,
                    "message": {
                        "id": "p_undo",
                        "role": "user",
                        "origin": {"kind": "user"},
                        "content": [{"type": "text", "text": "Kimi retried prompt"}],
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977312000,
                    "event": {
                        "type": "content.part",
                        "turnId": "2",
                        "part": {"type": "text", "text": "KIMI_UNDONE_A2"},
                    },
                },
                {"type": "context.undo", "time": 1796977315000, "count": 1},
                {
                    "type": "agent.switched",
                    "time": 1796977316000,
                    "reason": "undo",
                    "branch": "b1",
                    "base": {"branch": "main", "line": 5},
                    "legacyUndoLine": 8,
                },
                # Retried prompt with identical text + same turnId="2" in new branch
                {
                    "type": "context.append_message",
                    "time": 1796977320000,
                    "message": {
                        "id": "p_retry",
                        "role": "user",
                        "origin": {"kind": "user"},
                        "content": [{"type": "text", "text": "Kimi retried prompt"}],
                    },
                },
                {
                    "type": "context.append_loop_event",
                    "time": 1796977321000,
                    "event": {
                        "type": "content.part",
                        "turnId": "2",
                        "part": {"type": "text", "text": "KIMI_EFF_A2"},
                    },
                },
            ],
        )
        kimi_pane = make_pane(
            agent="kimi",
            current_command="kimi",
            session_id=kimi_sid,
            active_path=str(kimi_path),
        )

        # 3. Pi: branched v3 session + broken-chain degraded_notice check
        pi_sid = "e116c3eb-3333-4e11-8e11-e116c3eb0003"
        pi_path = self.home / ".pi" / "agent" / "sessions" / "--tmp--" / f"2026-12-15_{pi_sid}.jsonl"
        write_jsonl(
            pi_path,
            [
                {"type": "session", "version": 3, "id": pi_sid, "timestamp": "2026-12-15T02:00:00Z"},
                {
                    "type": "message",
                    "id": "n1",
                    "parentId": None,
                    "timestamp": "2026-12-15T02:00:01Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Pi keep Q1"}]},
                },
                {
                    "type": "message",
                    "id": "n2",
                    "parentId": "n1",
                    "timestamp": "2026-12-15T02:00:02Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "Pi keep A1"}]},
                },
                # Abandoned branch
                {
                    "type": "message",
                    "id": "n3_old",
                    "parentId": "n2",
                    "timestamp": "2026-12-15T02:01:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "PI_ABANDONED_Q2"}]},
                },
                {
                    "type": "message",
                    "id": "n4_old",
                    "parentId": "n3_old",
                    "timestamp": "2026-12-15T02:01:05Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "PI_ABANDONED_A2"}]},
                },
                # Active branch rooted at n2
                {
                    "type": "message",
                    "id": "n3_new",
                    "parentId": "n2",
                    "timestamp": "2026-12-15T02:02:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "PI_EFF_Q2"}]},
                },
                {
                    "type": "message",
                    "id": "n4_new",
                    "parentId": "n3_new",
                    "timestamp": "2026-12-15T02:02:05Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "PI_EFF_A2"}]},
                },
            ],
        )
        pi_pane = make_pane(
            agent="pi",
            current_command="pi",
            session_id=pi_sid,
            active_path=str(pi_path),
        )

        # 4. Claude: compact_boundary logicalParentUuid + parallel tool_use/tool_result + abandoned branch with colliding msg.id
        claude_sid = "8bab32f6-4444-48ba-88ba-8bab32f60004"
        claude_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{claude_sid}.jsonl"
        write_jsonl(
            claude_path,
            [
                {
                    "type": "user",
                    "uuid": "cu1",
                    "parentUuid": None,
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:00:00Z",
                    "message": {"role": "user", "content": "Claude pre-compact Q1"},
                },
                {
                    "type": "assistant",
                    "uuid": "ca1",
                    "parentUuid": "cu1",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:00:05Z",
                    "message": {
                        "id": "mid_parallel",
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Claude pre-compact A1"},
                            {"type": "tool_use", "id": "tu_1", "name": "Read"},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "ca2",
                    "parentUuid": "ca1",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:00:06Z",
                    "message": {
                        "id": "mid_parallel",
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": "tu_2", "name": "Grep"}],
                    },
                },
                {
                    "type": "user",
                    "uuid": "ctr1",
                    "parentUuid": "ca1",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:00:07Z",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "r1"}]},
                },
                {
                    "type": "user",
                    "uuid": "ctr2",
                    "parentUuid": "ca2",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:00:08Z",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_2", "content": "r2"}]},
                },
                # Abandoned branch off ctr2
                {
                    "type": "assistant",
                    "uuid": "ca_bad",
                    "parentUuid": "ctr2",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:01:00Z",
                    "message": {
                        "id": "mid_abandoned",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "CLAUDE_ABANDONED_CRUD"}],
                    },
                },
                # compact_boundary bridges logicalParentUuid -> ctr2
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "uuid": "cs_cb",
                    "parentUuid": None,
                    "logicalParentUuid": "ctr2",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:02:00Z",
                },
                {
                    "type": "assistant",
                    "uuid": "ca_eff",
                    "parentUuid": "cs_cb",
                    "isSidechain": False,
                    "timestamp": "2026-12-15T03:02:05Z",
                    "message": {
                        "id": "mid_eff",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "CLAUDE_EFF_FINAL"}],
                    },
                },
            ],
        )
        claude_pane = make_pane(
            agent="claude",
            current_command="claude",
            session_id=claude_sid,
            active_path=str(claude_path),
        )

        # Ban _scan_last_assistant_backward across all 4 newly projected agents
        with mock.patch.object(
            mod,
            "_scan_last_assistant_backward",
            side_effect=AssertionError("projected agents must not backward-scan"),
        ):
            # Grok last / session / include-superseded
            g_last, code = self._run_open(grok_pane, mode="last")
            self.assertEqual(code, 0)
            g_last_md = Path(g_last["path"]).read_text(encoding="utf-8")
            self.assertIn("GROK_EFF_A1", g_last_md)
            self.assertNotIn("GROK_REWOUND", g_last_md)

            g_sess, code = self._run_open(grok_pane, mode="session")
            self.assertEqual(code, 0)
            self.assertEqual(g_sess["turns"], 2)
            g_sess_md = Path(g_sess["path"]).read_text(encoding="utf-8")
            self.assertIn("GROK_EFF_Q1", g_sess_md)
            self.assertIn("GROK_EFF_A1", g_sess_md)
            self.assertNotIn("GROK_REWOUND", g_sess_md)

            with (
                mock.patch.object(live_sessions, "list_live_panes", return_value=[grok_pane]),
                mock.patch.object(mod, "_tmux_display_message"),
            ):
                g_sup, code = mod.open_pane_session(
                    target="%329",
                    mode="session",
                    include_superseded=True,
                    output_dir=self.out_dir,
                    open_viewer=False,
                    display=False,
                    home=self.home,
                    environment=self._base_env(),
                    now=self.now,
                )
            self.assertEqual(code, 0)
            self.assertEqual(g_sup["turns"], 2)
            g_sup_md = Path(g_sup["path"]).read_text(encoding="utf-8")
            self.assertIn("<details>\n<summary>Superseded (rewound)</summary>", g_sup_md)
            self.assertIn("GROK_REWOUND_Q1A", g_sup_md)
            self.assertIn("GROK_REWOUND_A1A_PART1 PART2", g_sup_md)
            self.assertIn("GROK_REWOUND_Q1B", g_sup_md)
            # Rewind marker prevented gluing Q1B onto Q1A or onto effective Q1
            self.assertNotIn("GROK_REWOUND_Q1AGROK_REWOUND_Q1B", g_sup_md)
            self.assertNotIn("GROK_REWOUND_Q1BGROK_EFF_Q1", g_sup_md)
            self.assertIn("## Turn 2 · GROK_EFF_Q1", g_sup_md)
            self.assertIn("**Grok**", g_sup_md)

            # Kimi last / session / include-superseded
            k_last, code = self._run_open(kimi_pane, mode="last")
            self.assertEqual(code, 0)
            k_last_md = Path(k_last["path"]).read_text(encoding="utf-8")
            self.assertIn("KIMI_EFF_A2", k_last_md)
            self.assertNotIn("KIMI_UNDONE_A2", k_last_md)

            k_sess, code = self._run_open(kimi_pane, mode="session")
            self.assertEqual(code, 0)
            self.assertEqual(k_sess["turns"], 2)
            k_sess_md = Path(k_sess["path"]).read_text(encoding="utf-8")
            self.assertIn("Kimi keep Q1", k_sess_md)
            self.assertIn("Kimi keep A1", k_sess_md)
            self.assertEqual(k_sess_md.count("### User"), 2)
            self.assertEqual(
                k_sess_md.split("## Turn 2", 1)[1].split("### User", 1)[1].count("Kimi retried prompt"),
                1,
            )
            self.assertIn("KIMI_EFF_A2", k_sess_md)
            self.assertNotIn("KIMI_UNDONE_A2", k_sess_md)

            with (
                mock.patch.object(live_sessions, "list_live_panes", return_value=[kimi_pane]),
                mock.patch.object(mod, "_tmux_display_message"),
            ):
                k_sup, code = mod.open_pane_session(
                    target="%329",
                    mode="session",
                    include_superseded=True,
                    output_dir=self.out_dir,
                    open_viewer=False,
                    display=False,
                    home=self.home,
                    environment=self._base_env(),
                    now=self.now,
                )
            self.assertEqual(code, 0)
            self.assertEqual(k_sup["turns"], 2)
            k_sup_md = Path(k_sup["path"]).read_text(encoding="utf-8")
            self.assertIn("KIMI_UNDONE_A2", k_sup_md)
            self.assertIn("KIMI_EFF_A2", k_sup_md)
            self.assertNotIn("KIMI_UNDONE_A2KIMI_EFF_A2", k_sup_md)
            self.assertIn("## Turn 2 · Kimi retried prompt", k_sup_md)

            # Pi last / session / include-superseded
            p_last, code = self._run_open(pi_pane, mode="last")
            self.assertEqual(code, 0)
            p_last_md = Path(p_last["path"]).read_text(encoding="utf-8")
            self.assertIn("PI_EFF_A2", p_last_md)
            self.assertNotIn("PI_ABANDONED_A2", p_last_md)

            p_sess, code = self._run_open(pi_pane, mode="session")
            self.assertEqual(code, 0)
            self.assertEqual(p_sess["turns"], 2)
            p_sess_md = Path(p_sess["path"]).read_text(encoding="utf-8")
            self.assertIn("PI_EFF_Q2", p_sess_md)
            self.assertNotIn("PI_ABANDONED", p_sess_md)

            with (
                mock.patch.object(live_sessions, "list_live_panes", return_value=[pi_pane]),
                mock.patch.object(mod, "_tmux_display_message"),
            ):
                p_sup, code = mod.open_pane_session(
                    target="%329",
                    mode="session",
                    include_superseded=True,
                    output_dir=self.out_dir,
                    open_viewer=False,
                    display=False,
                    home=self.home,
                    environment=self._base_env(),
                    now=self.now,
                )
            self.assertEqual(code, 0)
            self.assertEqual(p_sup["turns"], 2)
            p_sup_md = Path(p_sup["path"]).read_text(encoding="utf-8")
            self.assertIn("<details>\n<summary>Superseded (rewound)</summary>", p_sup_md)
            self.assertIn("PI_ABANDONED_A2", p_sup_md)

            # Claude last / session / include-superseded
            c_last, code = self._run_open(claude_pane, mode="last")
            self.assertEqual(code, 0)
            c_last_md = Path(c_last["path"]).read_text(encoding="utf-8")
            self.assertIn("CLAUDE_EFF_FINAL", c_last_md)
            self.assertNotIn("CLAUDE_ABANDONED_CRUD", c_last_md)

            c_sess, code = self._run_open(claude_pane, mode="session")
            self.assertEqual(code, 0)
            c_sess_md = Path(c_sess["path"]).read_text(encoding="utf-8")
            self.assertIn("Claude pre-compact Q1", c_sess_md)
            self.assertIn("Claude pre-compact A1", c_sess_md)
            self.assertIn("*(2 tool calls)*", c_sess_md)
            self.assertIn("CLAUDE_EFF_FINAL", c_sess_md)
            self.assertNotIn("CLAUDE_ABANDONED_CRUD", c_sess_md)

            with (
                mock.patch.object(live_sessions, "list_live_panes", return_value=[claude_pane]),
                mock.patch.object(mod, "_tmux_display_message"),
            ):
                c_sup, code = mod.open_pane_session(
                    target="%329",
                    mode="session",
                    include_superseded=True,
                    output_dir=self.out_dir,
                    open_viewer=False,
                    display=False,
                    home=self.home,
                    environment=self._base_env(),
                    now=self.now,
                )
            self.assertEqual(code, 0)
            c_sup_md = Path(c_sup["path"]).read_text(encoding="utf-8")
            self.assertIn("<details>\n<summary>Superseded (rewound)</summary>", c_sup_md)
            self.assertIn("CLAUDE_ABANDONED_CRUD", c_sup_md)
            self.assertIn("CLAUDE_EFF_FINAL", c_sup_md)
            # Adjacent superseded and effective replies must stay distinct
            self.assertNotIn("CLAUDE_ABANDONED_CRUD\n\nCLAUDE_EFF_FINAL", c_sup_md)

        # Direct guard test: even if two Claude assistant chunks share the same message.id
        # across an effective/superseded projection boundary, they MUST NOT merge.
        collide_path = self.home / ".claude" / "projects" / "-tmp-proj" / "collide-mid.jsonl"
        write_jsonl(
            collide_path,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-15T03:10:00Z",
                    "message": {
                        "id": "mid_same",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "EFF_PART"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-15T03:10:01Z",
                    "message": {
                        "id": "mid_same",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "SUP_PART"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-15T03:10:02Z",
                    "message": {
                        "id": "mid_same",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "EFF_AFTER_SUP"}],
                    },
                },
            ],
        )
        synth_proj = mod.session_projection.LineProjection(
            effective_lines=frozenset({1, 3}),
            superseded_lines=frozenset({2}),
            unknown_lines=frozenset(),
            effective_line_ranges=[[1, 2], [3, 4]],
            superseded_records=1,
            unknown_records=0,
            verification="verified",
            warnings=[],
            degraded_notice=None,
        )
        c_evs_sup, _, _, _, _ = mod._parse_timeline_events_with_stats(
            "claude",
            collide_path,
            full=True,
            for_reader=True,
            projection=synth_proj,
            include_superseded=True,
        )
        self.assertEqual(
            [(e["text"], bool(e.get("superseded"))) for e in c_evs_sup],
            [("EFF_PART", False), ("SUP_PART", True), ("EFF_AFTER_SUP", False)],
        )
        c_evs_eff, _, _, _, _ = mod._parse_timeline_events_with_stats(
            "claude",
            collide_path,
            full=True,
            for_reader=True,
            projection=synth_proj,
            include_superseded=False,
        )
        self.assertEqual([e["text"] for e in c_evs_eff], ["EFF_PART", "EFF_AFTER_SUP"])

        # 5. Broken Pi parent chain degrades gracefully and surfaces degraded_notice in banner & Markdown
        pi_bad_sid = "e116c3eb-5555-4e11-8e11-e116c3eb0005"
        pi_bad_path = self.home / ".pi" / "agent" / "sessions" / "--tmp--" / f"2026-12-15_{pi_bad_sid}.jsonl"
        write_jsonl(
            pi_bad_path,
            [
                {"type": "session", "version": 3, "id": pi_bad_sid, "timestamp": "2026-12-15T02:10:00Z"},
                {
                    "type": "message",
                    "id": "b1",
                    "parentId": "missing_parent_id",
                    "timestamp": "2026-12-15T02:10:01Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "BROKEN_CHAIN_REPLY"}]},
                },
            ],
        )
        pi_bad_pane = make_pane(
            agent="pi",
            current_command="pi",
            session_id=pi_bad_sid,
            active_path=str(pi_bad_path),
        )
        res_bad, code = self._run_open(pi_bad_pane, mode="last")
        self.assertEqual(code, 0)
        self.assertIn("Partial verification", res_bad["banner"])
        bad_md = Path(res_bad["path"]).read_text(encoding="utf-8")
        self.assertIn("> Note: Partial verification", bad_md)
        self.assertIn("BROKEN_CHAIN_REPLY", bad_md)

    def test_last_mode_paired_prompt_layout_timestamps_and_pin_stability(self) -> None:
        import datetime as dt

        local_tz = dt.datetime.now().astimezone().tzinfo
        p1_dt = dt.datetime(2026, 12, 11, 16, 40, tzinfo=local_tz)
        r1_dt = dt.datetime(2026, 12, 11, 16, 42, tzinfo=local_tz)
        p2_dt = dt.datetime(2026, 12, 11, 16, 45, tzinfo=local_tz)

        sid = "12121212-1111-4121-8121-121212121212"
        chome = self.home / ".codex"
        path = chome / "sessions/2026/12/11" / f"rollout-2026-12-11T16-40-00-{sid}.jsonl"

        def _msg(ordinal: int, role: str, text: str, ts: str | None = None) -> dict:
            btype = "input_text" if role == "user" else "output_text"
            rec: dict = {
                "ordinal": ordinal,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [{"type": btype, "text": text}],
                },
            }
            if ts is not None:
                rec["timestamp"] = ts
            return rec

        # 1. Normal P1 -> A1 -> tool_call -> A2 (short prompt expanded, running=False, turns=1)
        reply_body = "## Reply Heading\n\nFinal answer stays verbatim."
        write_jsonl(
            path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": p1_dt.isoformat(), "payload": {"id": sid}},
                _msg(1, "user", "Explain paired prompt layout", p1_dt.isoformat()),
                _msg(2, "assistant", "Intermediate commentary A1", p1_dt.isoformat()),
                {"ordinal": 3, "type": "response_item", "timestamp": p1_dt.isoformat(), "payload": {"type": "function_call", "name": "exec_command"}},
                _msg(4, "assistant", reply_body, r1_dt.isoformat()),
            ],
        )
        pane = make_pane(
            agent="codex",
            session_id=sid,
            title="Layout check",
            active_path=str(path),
            storage_root=str(chome),
            activity="idle",
        )
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane]),
            mock.patch.object(mod, "discover_agent_files") as disc_spy,
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res, code = mod.open_pane_session(
                target="%329",
                mode="last",
                output_dir=self.out_dir,
                open_viewer=False,
                display=False,
                home=self.home,
                environment=self._base_env(),
                now=self.now,
            )
        self.assertEqual(code, 0)
        self.assertEqual(disc_spy.call_count, 0)
        self.assertFalse(res["running"])
        self.assertEqual(res["turns"], 1)
        md = Path(res["path"]).read_text(encoding="utf-8")
        expected_md = (
            "# Last Turn · Explain paired prompt layout\n\n"
            f"> `codex:12121212` · `0:2.1` · `{r1_dt.strftime('%Y-%m-%d %H:%M')}` · `Layout check`\n\n"
            "---\n\n"
            "## User `16:40`\n\n"
            "Explain paired prompt layout\n\n"
            "## Codex `16:42`\n\n"
            "### Reply Heading\n\n"
            "Final answer stays verbatim.\n"
        )
        self.assertEqual(md, expected_md)
        self.assertNotIn("<details", md)
        self.assertNotIn("</details>", md)
        self.assertNotIn("Intermediate commentary A1", md)

        # 2. Long prompts render cleanly under ## User without <details> wrappers (no Typora </details> leak)
        p_13 = "\n".join(f"line {i}" for i in range(1, 14))
        p_801 = "a" * 801
        for label, prompt in (("13L", p_13), ("801c", p_801)):
            write_jsonl(
                path,
                [
                    {"ordinal": 0, "type": "session_meta", "timestamp": p1_dt.isoformat(), "payload": {"id": sid}},
                    _msg(1, "user", prompt, p1_dt.isoformat()),
                    _msg(2, "assistant", "Done.", r1_dt.isoformat()),
                ],
            )
            r_b, c_b = self._run_open(pane, mode="last")
            self.assertEqual(c_b, 0, label)
            b_md = Path(r_b["path"]).read_text(encoding="utf-8")
            self.assertNotIn("<details", b_md, label)
            self.assertNotIn("</details>", b_md, label)
            self.assertIn(f"## User `16:40`\n\n{prompt}\n\n## Codex `16:42`\n\nDone.\n", b_md, label)

        # 3. Cross-day timestamp uses YYYY-MM-DD HH:MM; missing prompt timestamp omits timestamp
        prev_day = dt.datetime(2026, 12, 10, 23, 55, tzinfo=local_tz)
        write_jsonl(
            path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": prev_day.isoformat(), "payload": {"id": sid}},
                _msg(1, "user", "Yesterday question", prev_day.isoformat()),
                _msg(2, "assistant", "Today answer", r1_dt.isoformat()),
            ],
        )
        r_xd, c_xd = self._run_open(pane, mode="last")
        self.assertEqual(c_xd, 0)
        self.assertIn("## User `2026-12-10 23:55`\n\nYesterday question\n\n## Codex `16:42`", Path(r_xd["path"]).read_text(encoding="utf-8"))

        write_jsonl(
            path,
            [
                {"ordinal": 0, "type": "session_meta", "payload": {"id": sid}},
                _msg(1, "user", "Untimestamped question", None),
                _msg(2, "assistant", "Untimestamped answer", None),
            ],
        )
        r_nt, c_nt = self._run_open(pane, mode="last")
        self.assertEqual(c_nt, 0)
        nt_md = Path(r_nt["path"]).read_text(encoding="utf-8")
        self.assertIn("## User\n\nUntimestamped question\n\n## Codex\n\nUntimestamped answer\n", nt_md)
        self.assertNotIn("``", nt_md)

        # 4. In-progress turn P1 -> R1 -> P2: keeps P1 paired with R1, running=True, and stable --pin hash
        pane_busy = make_pane(
            agent="codex",
            session_id=sid,
            title="Layout check",
            active_path=str(path),
            storage_root=str(chome),
            activity="busy",
        )
        base_rows = [
            {"ordinal": 0, "type": "session_meta", "timestamp": p1_dt.isoformat(), "payload": {"id": sid}},
            _msg(1, "user", "PROMPT_ONE", p1_dt.isoformat()),
            _msg(2, "assistant", "REPLY_ONE", r1_dt.isoformat()),
        ]
        write_jsonl(path, base_rows)
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane_busy]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            pin1, cp1 = mod.open_pane_session(
                target="%329", mode="last", pinned=True, output_dir=self.out_dir,
                open_viewer=False, display=False, home=self.home, environment=self._base_env(), now=self.now,
            )
        write_jsonl(path, [*base_rows, _msg(3, "user", "PROMPT_TWO_PENDING", p2_dt.isoformat())])
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane_busy]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            pin2, cp2 = mod.open_pane_session(
                target="%329", mode="last", pinned=True, output_dir=self.out_dir,
                open_viewer=False, display=False, home=self.home, environment=self._base_env(), now=self.now,
            )
        self.assertEqual((cp1, cp2), (0, 0))
        self.assertEqual(pin1["path"], pin2["path"])
        pin_md = Path(pin2["path"]).read_text(encoding="utf-8")
        self.assertIn("PROMPT_ONE", pin_md)
        self.assertIn("REPLY_ONE", pin_md)
        self.assertNotIn("PROMPT_TWO_PENDING", pin_md)
        self.assertTrue(pin2["running"])
        # Even with idle pane activity, trailing P2 sets running=True while still pairing P1 with R1
        r_idle, c_idle = self._run_open(pane, mode="last")
        self.assertEqual(c_idle, 0)
        self.assertTrue(r_idle["running"])
        idle_md = Path(r_idle["path"]).read_text(encoding="utf-8")
        self.assertIn("PROMPT_ONE", idle_md)
        self.assertNotIn("PROMPT_TWO_PENDING", idle_md)

        # 5. Consecutive user messages P1a -> P1b -> R1: only P1b is shown
        write_jsonl(
            path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": p1_dt.isoformat(), "payload": {"id": sid}},
                _msg(1, "user", "FIRST_UNANSWERED", p1_dt.isoformat()),
                _msg(2, "user", "SECOND_LATEST", p2_dt.isoformat()),
                _msg(3, "assistant", "REPLY_TO_SECOND", r1_dt.isoformat()),
            ],
        )
        r_con, c_con = self._run_open(pane, mode="last")
        self.assertEqual(c_con, 0)
        con_md = Path(r_con["path"]).read_text(encoding="utf-8")
        self.assertIn("SECOND_LATEST", con_md)
        self.assertNotIn("FIRST_UNANSWERED", con_md)

        # 6. Assistant-only session omits ## User (keeps # Last Turn + meta + --- + ## Codex)
        write_jsonl(
            path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": r1_dt.isoformat(), "payload": {"id": sid}},
                _msg(1, "assistant", "ONLY_ASSISTANT_BODY", r1_dt.isoformat()),
            ],
        )
        r_ao, c_ao = self._run_open(pane, mode="last")
        self.assertEqual(c_ao, 0)
        ao_md = Path(r_ao["path"]).read_text(encoding="utf-8")
        self.assertNotIn("<details", ao_md)
        self.assertNotIn("## User", ao_md)
        self.assertTrue(ao_md.startswith("# Last Turn · ONLY_ASSISTANT_BODY\n\n> "))
        self.assertTrue(ao_md.endswith("\n\n---\n\n## Codex `16:42`\n\nONLY_ASSISTANT_BODY\n"))

    def test_last_mode_codex_cross_segment_budget_and_fast_path_parity(self) -> None:
        sid = "34343434-1111-4343-8343-343434343434"
        rid1 = "34343434-2222-4343-8343-343434343431"
        rid2 = "34343434-3333-4343-8343-343434343432"
        chome = self.home / ".codex"
        seg1 = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-00-00-{sid}_{rid1}.jsonl"
        seg2 = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-05-00-{sid}_{rid2}.jsonl"

        # 1. Cross-segment rollover: P1 in seg1, R1 in seg2 -> fallback finds P1 from seg1
        write_jsonl(
            seg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-14T02:00:00Z", "payload": {"id": sid, "rollout_id": rid1}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-14T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SEG1_PAIRED_PROMPT"}]}},
            ],
        )
        write_jsonl(
            seg2,
            [
                {
                    "ordinal": 2,
                    "type": "session_meta",
                    "timestamp": "2026-12-14T02:05:00Z",
                    "payload": {
                        "id": sid,
                        "rollout_id": rid2,
                        "history_base": {"rollout_id": rid1, "end_ordinal_exclusive": 2},
                    },
                },
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-12-14T02:05:02Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "SEG2_REPLY"}]}},
            ],
        )
        pane = make_pane(agent="codex", session_id=sid, active_path=str(seg2), storage_root=str(chome))
        res_x, code_x = self._run_open(pane, mode="last")
        self.assertEqual(code_x, 0)
        self.assertFalse(res_x["running"])
        x_md = Path(res_x["path"]).read_text(encoding="utf-8")
        self.assertIn("SEG1_PAIRED_PROMPT", x_md)
        self.assertIn("SEG2_REPLY", x_md)

        # 2. Fast-path budget exceeded between R1 (fits) and P1 (beyond budget) -> falls back & finds P1
        sid_b = "35353535-1111-4353-8353-353535353535"
        bpath = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T11-00-00-{sid_b}.jsonl"
        write_jsonl(
            bpath,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-14T03:00:00Z", "payload": {"id": sid_b}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-14T03:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "DISTANT_PROMPT_P1"}]}},
                {"ordinal": 2, "type": "response_item", "timestamp": "2026-12-14T03:00:02Z", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1"}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-12-14T03:00:03Z", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Z" * 10000}},
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T03:00:04Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "FINAL_REPLY_R1"}]}},
            ],
        )
        pane_b = make_pane(agent="codex", session_id=sid_b, active_path=str(bpath), storage_root=str(chome))
        orig_scan = mod._scan_last_assistant_backward
        seen_returns: list[object] = []

        def _tiny_scan(agent, path, **kwargs):
            kwargs["max_scan_bytes"] = 512
            kwargs["chunk_bytes"] = 256
            out = orig_scan(agent, path, **kwargs)
            seen_returns.append(out)
            return out

        with (
            mock.patch.object(mod, "_scan_last_assistant_backward", side_effect=_tiny_scan),
            mock.patch.object(live_sessions, "list_live_panes", return_value=[pane_b]),
            mock.patch.object(mod, "_tmux_display_message"),
        ):
            res_b, code_b = mod.open_pane_session(
                target="%329", mode="last", output_dir=self.out_dir,
                open_viewer=False, display=False, home=self.home, environment=self._base_env(), now=self.now,
            )
        self.assertEqual(code_b, 0)
        self.assertEqual(seen_returns, [None])
        self.assertFalse(res_b["running"])
        b_md = Path(res_b["path"]).read_text(encoding="utf-8")
        self.assertIn("DISTANT_PROMPT_P1", b_md)
        self.assertIn("FINAL_REPLY_R1", b_md)

        # 3. Byte-identical parity between fast path and full-parse fallback for Codex & MCode
        #    (and trailing filtered noise after R1 must NOT flip running=True)
        sid_p = "36363636-1111-4363-8363-363636363636"
        ppath = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T12-00-00-{sid_p}.jsonl"
        write_jsonl(
            ppath,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-14T04:00:00Z", "payload": {"id": sid_p}},
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-12-14T04:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": '<image name=[Image #1] path="/tmp/x.png">\n'},
                            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
                            {"type": "input_text", "text": "</image>"},
                            {"type": "input_text", "text": "[Image #1] Check this"},
                        ],
                    },
                },
                {"ordinal": 2, "type": "response_item", "timestamp": "2026-12-14T04:00:02Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<skill>\n<name>demo</name>\n</skill>"}]}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-12-14T04:00:03Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "PARITY_REPLY"}]}},
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T04:00:04Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": '<hook_prompt hook_run_id="stop:1">noop</hook_prompt>'}]}},
            ],
        )
        pane_p = make_pane(agent="codex", session_id=sid_p, active_path=str(ppath), storage_root=str(chome))
        r_fast, cf = self._run_open(pane_p, mode="last")
        fast_bytes = Path(r_fast["path"]).read_bytes()
        with mock.patch.object(mod, "_scan_last_assistant_backward", return_value=None):
            r_slow, cs = self._run_open(pane_p, mode="last")
        slow_bytes = Path(r_slow["path"]).read_bytes()
        self.assertEqual((cf, cs), (0, 0))
        self.assertFalse(r_fast["running"])
        self.assertFalse(r_slow["running"])
        self.assertEqual(fast_bytes, slow_bytes)
        self.assertIn("[Image #1] Check this", fast_bytes.decode("utf-8"))
        self.assertNotIn("/tmp/x.png", fast_bytes.decode("utf-8"))
        self.assertNotIn("<skill>", fast_bytes.decode("utf-8"))

        # 4. Cross-segment Codex rewind where seg2 truncates seg1 and holds replacement prompt P2
        #    -> still pairs P1 with KEPT_R1 (not retracted prompt, not pending P2)
        seg1_r = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T13-00-00-{sid}_{rid1}.jsonl"
        seg2_r = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T13-05-00-{sid}_{rid2}.jsonl"
        seg1.unlink()
        seg2.unlink()
        write_jsonl(
            seg1_r,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-14T05:00:00Z", "payload": {"id": sid, "rollout_id": rid1}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-14T05:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "KEPT_P1"}]}},
                {"ordinal": 2, "type": "response_item", "timestamp": "2026-12-14T05:00:02Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "KEPT_R1"}]}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-12-14T05:00:03Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RETRACTED_P2"}]}},
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T05:00:04Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "RETRACTED_R2"}]}},
            ],
        )
        write_jsonl(
            seg2_r,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-12-14T05:05:00Z",
                    "payload": {
                        "id": sid,
                        "rollout_id": rid2,
                        "history_base": {"rollout_id": rid1, "end_ordinal_exclusive": 3},
                    },
                },
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T05:05:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "PENDING_P3"}]}},
            ],
        )
        pane_rw = make_pane(agent="codex", session_id=sid, active_path=str(seg2_r), storage_root=str(chome))
        r_rw, c_rw = self._run_open(pane_rw, mode="last")
        self.assertEqual(c_rw, 0)
        self.assertTrue(r_rw["running"])
        rw_md = Path(r_rw["path"]).read_text(encoding="utf-8")
        self.assertIn("KEPT_P1", rw_md)
        self.assertIn("KEPT_R1", rw_md)
        self.assertNotIn("RETRACTED_P2", rw_md)
        self.assertNotIn("RETRACTED_R2", rw_md)
        self.assertNotIn("PENDING_P3", rw_md)

    def test_codex_question_reply_in_markdown_reader(self) -> None:
        sid = "42424242-1111-4424-8424-424242424243"
        chome = self.home / ".codex"
        path = chome / "sessions/2026/12/15" / f"rollout-2026-12-15T01-00-00-{sid}.jsonl"
        pane = make_pane(session_id=sid, active_path=str(path), storage_root=str(chome))
        pairs = [
            {
                "answer": "只填第一张。",
                "question": "填写哪些表？",
                "questionItemId": '["request_user_input_async","call_test",0]',
            },
            {
                "answer": "保留\n原格式",
                "question": "格式怎么处理？\n可以重排吗？",
                "questionItemId": '["request_user_input_async","call_test",1]',
            },
        ]
        raw = (
            "<send_user_message_question_reply>\n"
            + json.dumps(pairs, ensure_ascii=False)
            + "\n</send_user_message_question_reply>"
        )
        write_jsonl(path, [
            {"ordinal": 0, "type": "session_meta", "payload": {"id": sid}},
            {"ordinal": 1, "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": raw}],
            }},
            {"ordinal": 2, "type": "response_item", "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已完成。"}],
            }},
        ])
        body = "> 填写哪些表？\n\n只填第一张。\n\n> 格式怎么处理？\n> 可以重排吗？\n\n保留\n原格式"
        for mode, pinned in (("last", False), ("last", True), ("session", False)):
            with self.subTest(mode=mode, pinned=pinned):
                res, code = self._run_open(pane, mode=mode, pinned=pinned)
                self.assertEqual(code, 0)
                md = Path(res["path"]).read_text(encoding="utf-8")
                prefix = "# Last Turn" if mode == "last" else "## Turn 1"
                role = "##" if mode == "last" else "###"
                self.assertIn(f"{prefix} · 填写哪些表？\n", md)
                self.assertIn(f"{role} User\n\n{body}\n\n{role} Codex\n\n已完成。", md)
                for marker in ("send_user_message_question_reply", "questionItemId", "call_test"):
                    self.assertNotIn(marker, md)

        # The non-reader timeline retains the original message.
        events, _ = mod.parse_timeline_events("codex", path, full=True)
        self.assertEqual(events[0]["text"], raw)

    def test_codex_question_reply_preserves_literal_and_unknown_messages(self) -> None:
        tag = "send_user_message_question_reply"
        pair = '{"question":"Continue?", "answer":"Yes"}'
        wrapped = f"<{tag}>[{pair}]</{tag}>"
        for text in (
            f"Example: {wrapped}",
            f"{wrapped}\nWhat does this mean?",
            f"<{tag}>[{pair}]",
            f"<{tag}>[broken]</{tag}>",
            f"<{tag}>[{pair}, {{\"other\":\"keep me\"}}]</{tag}>",
        ):
            with self.subTest(text=text):
                rec = {"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": text,
                }}
                self.assertEqual(mod._extract_reader_user_info("codex", rec), (text, False))

    def test_last_mode_reader_prompt_filtering_cleaning_and_media_boundaries(self) -> None:
        # 1. Claude: skip noise/sidechain/compact/non-human; normalize <command-message>; empty human boundary
        cl_sid = "41414141-1111-4414-8414-414141414141"
        cl_path = self.home / ".claude/projects/-tmp-proj" / f"{cl_sid}.jsonl"
        write_jsonl(
            cl_path,
            [
                {"type": "user", "uuid": "u0", "parentUuid": None, "timestamp": "2026-12-15T01:00:00Z", "origin": {"kind": "human"}, "message": {"role": "user", "content": "OLD_TURN_PROMPT"}},
                {"type": "assistant", "uuid": "a0", "parentUuid": "u0", "timestamp": "2026-12-15T01:00:01Z", "message": {"id": "m0", "role": "assistant", "content": [{"type": "text", "text": "OLD_REPLY"}]}},
                {"type": "user", "uuid": "u1", "parentUuid": "a0", "timestamp": "2026-12-15T01:01:00Z", "origin": {"kind": "human"}, "message": {"role": "user", "content": "<command-message>review</command-message>\n<command-name>/review</command-name>\n<command-args>PR 42</command-args>"}},
                {"type": "user", "uuid": "u2", "parentUuid": "u1", "timestamp": "2026-12-15T01:01:01Z", "origin": {"kind": "task-notification"}, "message": {"role": "user", "content": "<task-notification><summary>bg done</summary></task-notification>"}},
                {"type": "user", "uuid": "u3", "parentUuid": "u2", "timestamp": "2026-12-15T01:01:02Z", "message": {"role": "user", "content": "<command-name>/effort</command-name>"}},
                {"type": "user", "uuid": "u4", "parentUuid": "u3", "timestamp": "2026-12-15T01:01:03Z", "message": {"role": "user", "content": "<local-command-stdout>Set effort</local-command-stdout>"}},
                {"type": "user", "uuid": "u5", "parentUuid": "u4", "timestamp": "2026-12-15T01:01:04Z", "message": {"role": "user", "content": "<local-command-caveat>caveat</local-command-caveat>"}},
                {"type": "user", "uuid": "u6", "parentUuid": "u5", "timestamp": "2026-12-15T01:01:05Z", "message": {"role": "user", "content": [{"type": "text", "text": "  [Request interrupted by user]  "}]}},
                {"type": "user", "uuid": "u6b", "parentUuid": "u6", "timestamp": "2026-12-15T01:01:05Z", "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user for tool use]"}]}},
                {"type": "user", "uuid": "u7", "parentUuid": "u6b", "isSidechain": True, "timestamp": "2026-12-15T01:01:06Z", "origin": {"kind": "human"}, "message": {"role": "user", "content": "SIDECHAIN_NOISE"}},
                {"type": "user", "uuid": "u8", "parentUuid": "u7", "isCompactSummary": True, "timestamp": "2026-12-15T01:01:07Z", "origin": {"kind": "human"}, "message": {"role": "user", "content": "COMPACT_SUMMARY_NOISE"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u8", "timestamp": "2026-12-15T01:01:10Z", "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "CLAUDE_CMD_REPLY"}]}},
            ],
        )
        cl_pane = make_pane(agent="claude", current_command="claude", session_id=cl_sid, active_path=str(cl_path))
        r_cl, c_cl = self._run_open(cl_pane, mode="last")
        self.assertEqual(c_cl, 0)
        cl_md = Path(r_cl["path"]).read_text(encoding="utf-8")
        self.assertIn("\n\n/review PR 42\n\n## Claude", cl_md)
        for bad in ("task-notification", "bg done", "/effort", "Set effort", "caveat", "Request interrupted", "SIDECHAIN_NOISE", "COMPACT_SUMMARY_NOISE", "OLD_TURN_PROMPT"):
            self.assertNotIn(bad, cl_md)

        # Claude <command-message> without <command-args> normalizes to /cmd; empty <command-name> stays raw
        write_jsonl(
            cl_path,
            [
                {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": "<command-message>pstack:bro</command-message>\n<command-name>/pstack:bro</command-name>"}},
                {"type": "assistant", "message": {"id": "m1", "role": "assistant", "content": "NO_ARGS_OK"}},
            ],
        )
        self.assertIn("\n\n/pstack:bro\n\n## Claude", Path(self._run_open(cl_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))

        raw_cmd = "<command-message>foo</command-message><command-name></command-name><command-args>bar</command-args>"
        write_jsonl(
            cl_path,
            [
                {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": raw_cmd}},
                {"type": "assistant", "message": {"id": "m1", "role": "assistant", "content": "RAW_OK"}},
            ],
        )
        r_raw, _ = self._run_open(cl_pane, mode="last")
        self.assertIn(raw_cmd, Path(r_raw["path"]).read_text(encoding="utf-8"))

        # Claude genuine empty human turn blocks leaking earlier P1 into R2 and splits cleanly into assistant-only Turn 2 in --mode session
        write_jsonl(
            cl_path,
            [
                {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": "EARLIER_TURN_P1"}},
                {"type": "assistant", "message": {"id": "m1", "role": "assistant", "content": "R1"}},
                {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": ""}},
                {"type": "assistant", "message": {"id": "m2", "role": "assistant", "content": "R2_AFTER_EMPTY"}},
            ],
        )
        r_emp, _ = self._run_open(cl_pane, mode="last")
        emp_md = Path(r_emp["path"]).read_text(encoding="utf-8")
        self.assertNotIn("EARLIER_TURN_P1", emp_md)
        self.assertNotIn("<details", emp_md)
        self.assertNotIn("## User", emp_md)
        self.assertNotIn("None", emp_md)
        self.assertTrue(emp_md.endswith("\n\n## Claude\n\nR2_AFTER_EMPTY\n"))
        r_emp_s, _ = self._run_open(cl_pane, mode="session")
        self.assertEqual(r_emp_s["turns"], 2)
        emp_s_md = Path(r_emp_s["path"]).read_text(encoding="utf-8")
        self.assertIn("## Turn 1 · EARLIER_TURN_P1\n\n### User\n\nEARLIER_TURN_P1\n\n### Claude\n\nR1", emp_s_md)
        self.assertIn("## Turn 2 · R2_AFTER_EMPTY\n\n### Claude\n\nR2_AFTER_EMPTY\n", emp_s_md)
        self.assertEqual(emp_s_md.count("### User"), 1)
        self.assertNotIn("user_boundary", emp_s_md)
        self.assertNotIn("None", emp_s_md)

        # Claude image-only & document attachment-only placeholders
        write_jsonl(
            cl_path,
            [
                {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": [{"type": "image", "source": {"type": "base64"}}]}},
                {"type": "assistant", "message": {"id": "m1", "role": "assistant", "content": "SAW_IMG"}},
            ],
        )
        self.assertIn("\n\n*(image)*\n\n## Claude", Path(self._run_open(cl_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))
        write_jsonl(
            cl_path,
            [
                {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": [{"type": "image"}, {"type": "document"}]}},
                {"type": "assistant", "message": {"id": "m1", "role": "assistant", "content": "SAW_DOC"}},
            ],
        )
        self.assertIn("\n\n*(attachment)*\n\n## Claude", Path(self._run_open(cl_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))

        # 2. Codex: skip <skill>/<codex_internal_context>/<hook_prompt>; preserve non-JSON examples;
        #    strip <image> wrapper only when media block present; emit *(image)* when media-only
        cx_sid = "42424242-1111-4424-8424-424242424242"
        chome = self.home / ".codex"
        cx_path = chome / "sessions/2026/12/15" / f"rollout-2026-12-15T01-00-00-{cx_sid}.jsonl"
        q_reply = "<send_user_message_question_reply>\nYes, proceed.\n</send_user_message_question_reply>"
        write_jsonl(
            cx_path,
            [
                {"ordinal": 0, "type": "session_meta", "payload": {"id": cx_sid}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": q_reply}]}},
                {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<skill>\n<name>s</name>\n</skill>"}]}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": '<codex_internal_context source="goal">g</codex_internal_context>'}]}},
                {"ordinal": 4, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": '<hook_prompt hook_run_id="stop:1">h</hook_prompt>'}]}},
                {"ordinal": 5, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CX_OK"}]}},
            ],
        )
        cx_pane = make_pane(agent="codex", session_id=cx_sid, active_path=str(cx_path), storage_root=str(chome))
        cx_md = Path(self._run_open(cx_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertIn(q_reply, cx_md)
        self.assertNotIn("<skill>", cx_md)
        self.assertNotIn("codex_internal_context", cx_md)
        self.assertNotIn("hook_prompt", cx_md)

        # Codex plain prose containing <image> without input_image is preserved
        write_jsonl(
            cx_path,
            [
                {"ordinal": 0, "type": "session_meta", "payload": {"id": cx_sid}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<image>"}, {"type": "input_text", "text": "literal tag"}]}},
                {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CX_PROSE"}]}},
            ],
        )
        self.assertIn("<image>\nliteral tag", Path(self._run_open(cx_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))

        # Codex image-only after stripping wrapper emits *(image)*
        write_jsonl(
            cx_path,
            [
                {"ordinal": 0, "type": "session_meta", "payload": {"id": cx_sid}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": '<image name=[Image #1] path="/tmp/a.png">\n'},
                    {"type": "input_image", "image_url": "data:image/png;base64,AA"},
                    {"type": "input_text", "text": "</image>"},
                ]}},
                {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CX_IMG"}]}},
            ],
        )
        self.assertIn("\n\n*(image)*\n\n## Codex", Path(self._run_open(cx_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))

        # 3. Kimi: strip inline <system>...</system> without dropping user text; image-only emits *(image)* & dedups
        km_sid = "session_43434343-1111-4434-8434-434343434343"
        km_path = self.home / ".kimi-code/sessions/wd" / km_sid / "agents/main/wire.jsonl"
        write_jsonl(
            km_path,
            [
                {"type": "turn.prompt", "origin": {"kind": "user"}, "input": [
                    {"type": "text", "text": "before"},
                    {"type": "text", "text": "<system>Image compressed to fit model limits</system>"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
                    {"type": "text", "text": "after"},
                ]},
                {"type": "context.append_message", "message": {"role": "user", "origin": {"kind": "user"}, "content": [
                    {"type": "text", "text": "<system>Image compressed</system>"},
                    {"type": "text", "text": "before\nafter"},
                ]}},
                {"type": "context.append_message", "message": {"role": "assistant", "content": "KM_OK"}},
            ],
        )
        km_pane = make_pane(agent="kimi", current_command="kimi", session_id=km_sid, active_path=str(km_path))
        km_md = Path(self._run_open(km_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertIn("before\nafter", km_md)
        self.assertNotIn("Image compressed", km_md)
        self.assertEqual(self._run_open(km_pane, mode="session")[0]["turns"], 1)

        write_jsonl(
            km_path,
            [
                {"type": "turn.prompt", "origin": {"kind": "user"}, "input": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]},
                {"type": "context.append_message", "message": {"role": "user", "origin": {"kind": "user"}, "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}},
                {"type": "context.append_message", "message": {"role": "user", "origin": {"kind": "skill_activation"}, "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,BB"}}]}},
                {"type": "context.append_message", "message": {"role": "assistant", "content": "KM_IMG"}},
            ],
        )
        self.assertIn("\n\n*(image)*\n\n## Kimi", Path(self._run_open(km_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))
        km_s, _ = self._run_open(km_pane, mode="session")
        self.assertEqual(km_s["turns"], 1)
        self.assertEqual(Path(km_s["path"]).read_text(encoding="utf-8").count("*(image)*"), 1)

        # 4. Pi: leading <skill name="foo">...</skill> normalized; mid-message <skill> untouched
        pi_sid = "44444444-1111-4444-8444-444444444441"
        pi_path = self.home / ".pi/agent/sessions" / f"2026-12-15_{pi_sid}.jsonl"
        pi_pane = make_pane(agent="pi", current_command="pi", session_id=pi_sid, active_path=str(pi_path))
        for raw_u, expected_u in (
            ('<skill name="foo" location="/p/SKILL.md">\nbody\n</skill>\n\nfix the bug', "/foo\n\nfix the bug"),
            ('<skill data-name="wrong" name=\'real\' location="/p/SKILL.md">\nbody\n</skill>', "/real"),
            ('<skill data-name="only" location="/p/SKILL.md">\nbody\n</skill>\n\nkeep tail', "keep tail"),
            ('<skill name="foo" location="/p/SKILL.md">\nbody\n</skill>', "/foo"),
            ('<skill location="/p/SKILL.md">\nbody\n</skill>\n\nonly trailing', "only trailing"),
            ('Check <skill name="foo">inline</skill> tag', 'Check <skill name="foo">inline</skill> tag'),
        ):
            write_jsonl(
                pi_path,
                [
                    {"type": "session", "version": 3, "id": pi_sid},
                    {"type": "message", "id": "u1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": raw_u}]}},
                    {"type": "message", "id": "a1", "parentId": "u1", "message": {"role": "assistant", "content": [{"type": "text", "text": "PI_OK"}]}},
                ],
            )
            p_md = Path(self._run_open(pi_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
            self.assertIn(f"\n\n{expected_u}\n\n## Pi", p_md, raw_u)

        # 5. Antigravity: reject non-USER_EXPLICIT, accept omitted source, media-only blocks P1 -> R2 leak
        ag_sid = "45454545-1111-4454-8454-454545454545"
        ag_path = self._agy_transcript_path(ag_sid)
        ag_pane = make_pane(agent="antigravity", current_command="agy", session_id=ag_sid, active_path=str(ag_path))
        write_jsonl(
            ag_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>AG_P1</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "AG_R1"},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST></USER_REQUEST>", "media": [{"mime_type": "image/png", "uri": "file:///a.png"}]},
                {"step_index": 3, "type": "USER_INPUT", "source": "SYSTEM", "content": "<USER_REQUEST>SYNTH_AG_NOISE</USER_REQUEST>"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "content": "AG_R2"},
            ],
        )
        ag_md = Path(self._run_open(ag_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertIn("\n\n*(image)*\n\n## AGY", ag_md)
        self.assertNotIn("AG_P1", ag_md)
        self.assertNotIn("SYNTH_AG_NOISE", ag_md)

        write_jsonl(
            ag_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST></USER_REQUEST>", "media": [{"mime_type": "application/pdf", "uri": "file:///a.pdf"}]},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "AG_PDF"},
            ],
        )
        self.assertIn("\n\n*(attachment)*\n\n## AGY", Path(self._run_open(ag_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))

        # 6. Grok: skip _meta.hostTurn; image-only emits *(image)* without duplicating & blocks P1 -> R2 leak
        gr_sid = "46464646-1111-4464-8464-464646464646"
        gr_path = self.home / ".grok/sessions/ws" / gr_sid / "updates.jsonl"
        gr_pane = make_pane(agent="grok", current_command="grok", session_id=gr_sid, active_path=str(gr_path))
        write_jsonl(
            gr_path,
            [
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "GR_P1"}}}},
                {"params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "GR_R1"}}}},
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "image", "mimeType": "image/png", "data": "AA"}}}},
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "image", "mimeType": "image/png", "data": "BB"}}}},
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "_meta": {"hostTurn": True}, "content": {"type": "text", "text": "HOST_INJECTED"}}}},
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "_meta": {"hideFromScrollback": True}, "content": {"type": "text", "text": "<monitor-event>hidden</monitor-event>"}}}},
                {"params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "GR_R2"}}}},
            ],
        )
        gr_md = Path(self._run_open(gr_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertIn("\n\n*(image)*\n\n## Grok", gr_md)
        self.assertNotIn("GR_P1", gr_md)
        self.assertNotIn("HOST_INJECTED", gr_md)
        self.assertNotIn("monitor-event", gr_md)

        # Grok image chunk followed by text chunk keeps text without *(image)* prefix
        write_jsonl(
            gr_path,
            [
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "image", "mimeType": "image/png", "data": "AA"}}}},
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "Describe this"}}}},
                {"params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "GR_R3"}}}},
            ],
        )
        gr_md2 = Path(self._run_open(gr_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertIn("\n\nDescribe this\n\n## Grok", gr_md2)

        # 7. MCode: zero-length text-only canonicalTextRange (PTC preamble) does NOT block P1;
        #    actual non-text media block emits *(image)* / *(attachment)*
        mc_sid = "mvs_47474747474747474747474747474747"
        mc_root = self.home / "mc-root"
        mc_dir = mc_root / "v2/sessions/2026/12/15/10-00-00-session_mc"
        mc_path = mc_dir / "messages.jsonl"
        mc_dir.mkdir(parents=True, exist_ok=True)
        (mc_dir / "manifest.json").write_text(json.dumps({"sessionId": mc_sid}), encoding="utf-8")
        ptc = "PTC is enabled for this turn. Use run_code."
        ptc_len = len(ptc.encode("utf-16-le")) // 2
        write_jsonl(
            mc_path,
            [
                {"message_id": "m1", "message": {"role": "user", "timestamp": 1796977500000, "content": [{"type": "text", "text": "MC_REAL_P1"}]}},
                {"message_id": "m2", "message": {"role": "user", "timestamp": 1796977501000, "canonicalTextRange": {"startOffset": ptc_len, "endOffset": ptc_len}, "content": [{"type": "text", "text": ptc}]}},
                {"message_id": "m3", "message": {"role": "assistant", "timestamp": 1796977502000, "content": [{"type": "text", "text": "MC_R1"}]}},
            ],
        )
        mc_pane = make_pane(agent="mcode", current_command="mcode", session_id=mc_sid, active_path=str(mc_path), storage_root=str(mc_root))
        mc_fast = Path(self._run_open(mc_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        with mock.patch.object(mod, "_scan_last_assistant_backward", return_value=None):
            mc_slow = Path(self._run_open(mc_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertEqual(mc_fast, mc_slow)
        self.assertIn("MC_REAL_P1", mc_fast)
        self.assertNotIn("*(attachment)*", mc_fast)

        write_jsonl(
            mc_path,
            [
                {"message_id": "m1", "message": {"role": "user", "timestamp": 1796977500000, "content": [{"type": "input_image"}]}},
                {"message_id": "m2", "message": {"role": "assistant", "timestamp": 1796977501000, "content": [{"type": "text", "text": "MC_IMG"}]}},
            ],
        )
        self.assertIn("\n\n*(image)*\n\n## MiniMax", Path(self._run_open(mc_pane, mode="last")[0]["path"]).read_text(encoding="utf-8"))

        # 8. DSH (uncompressed): image-only emits *(image)* via fast path and matches fallback
        dsh_sid = "48484848-1111-4484-8484-484848484848"
        dsh_path = self.home / ".dsh/sessions/--tmp--" / dsh_sid / "session.jsonl"
        write_jsonl(
            dsh_path,
            [
                {"type": "session", "id": dsh_sid, "createdAt": 1796977500000},
                {"type": "user/message", "time": 1796977501000, "data": {"source": {"kind": "user"}, "content": [{"type": "image"}]}},
                {"type": "assistant/message", "time": 1796977502000, "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "DSH_IMG"}]}}},
            ],
        )
        dsh_pane = make_pane(agent="dsh", current_command="dsh-tui", session_id=dsh_sid, active_path=str(dsh_path))
        dsh_fast = Path(self._run_open(dsh_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        with mock.patch.object(mod, "_scan_last_assistant_backward", return_value=None):
            dsh_slow = Path(self._run_open(dsh_pane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertEqual(dsh_fast, dsh_slow)
        self.assertIn("\n\n*(image)*\n\n## DSH", dsh_fast)

    def test_last_mode_markdown_sanitization_and_rewind_prompt(self) -> None:
        # 1. Last mode: headings rebased to H3..H6, unclosed fences/comments/<pre> auto-closed before ## Agent,
        #    no outer <details> wrapper; folded --include-superseded still escapes <details> outside fences/comments
        pane = make_pane(agent="codex", title="Sanitize")
        prompt = (
            "## User Heading\n"
            "---\n"
            "<details open>and</DETAILS> and <details\n"
            "open>\n"
            "```inline span</details>```\n"
            "````md\n"
            "```\n"
            "<details></details>\n"
            "unclosed 4-tick"
        )
        md = mod._render_last_reply_markdown(
            pane,
            "SAFE_REPLY",
            ts="2026-12-15T10:00:00Z",
            fallback_mtime=None,
            running=False,
            prompt_text=prompt,
            prompt_ts="2026-12-15T09:59:00Z",
        )
        self.assertIn("### User Heading\n---\n", md)
        self.assertIn("````md\n```\n<details></details>\nunclosed 4-tick\n````\n\n## Codex `", md)
        self.assertTrue(md.endswith("\n\nSAFE_REPLY\n"))

        md3 = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="```python\nx = 1"
        )
        self.assertIn("```python\nx = 1\n```\n\n## Codex\n\nR\n", md3)

        mdt = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="~~~sh\necho hi"
        )
        self.assertIn("~~~sh\necho hi\n~~~\n\n## Codex\n\nR\n", mdt)

        # HTML block type-2 comment & Type-1 <pre> handling in last mode (auto-close even with 0 headings)
        md_c_one = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="<!-- note -->\nkeep"
        )
        self.assertIn("<!-- note -->\nkeep\n\n## Codex", md_c_one)
        self.assertEqual(md_c_one.count("-->"), 1)

        md_c_open = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="intro\n   <!-- open comment\n```py\nx = 1"
        )
        self.assertIn("intro\n   <!-- open comment\n```py\nx = 1\n-->\n\n## Codex\n\nR\n", md_c_open)

        md_c_in_fence = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="```html\n<!-- inside fence\n```"
        )
        self.assertNotIn("-->", md_c_in_fence)

        md_c_inline = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="intro\n`<!--`\n    <!-- 4-space"
        )
        self.assertNotIn("-->", md_c_inline)

        md_pre_open = mod._render_last_reply_markdown(
            pane, "R", ts="", fallback_mtime=None, running=False, prompt_text="<pre>\n## stay raw"
        )
        self.assertIn("<pre>\n## stay raw\n</pre>\n\n## Codex\n\nR\n", md_pre_open)

        # Folded --include-superseded neutralization preserves all <details>-escaping & comment/fence closure guarantees
        folded = mod._render_folded_events_block(
            "Superseded (rewound)",
            [{"kind": "user", "text": prompt, "ts": ""}],
            agent_label="Codex",
        )
        self.assertIsNotNone(folded)
        assert folded is not None
        self.assertIn("**User Heading**\n---\n", folded)
        self.assertIn("&lt;details open>and&lt;/DETAILS> and &lt;details\nopen>", folded)
        self.assertIn("```inline span&lt;/details>```", folded)
        self.assertIn("````md\n```\n<details></details>\nunclosed 4-tick\n````\n\n</details>", folded)

        folded_tail = mod._neutralize_folded_markdown("<!-- ok --></details>")
        self.assertEqual(folded_tail, "<!-- ok -->&lt;/details>")

        # 2. Claude rewind branch: effective prompt paired, abandoned branch prompt excluded
        sid = "49494949-1111-4494-8494-494949494949"
        cpath = self.home / ".claude/projects/-tmp-proj" / f"{sid}.jsonl"
        write_jsonl(
            cpath,
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"role": "user", "content": "ROOT_PROMPT"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"id": "m1", "role": "assistant", "content": "ROOT_REPLY"}},
                {"type": "user", "uuid": "u2_old", "parentUuid": "a1", "message": {"role": "user", "content": "ABANDONED_PROMPT"}},
                {"type": "assistant", "uuid": "a2_old", "parentUuid": "u2_old", "message": {"id": "m2", "role": "assistant", "content": "ABANDONED_REPLY"}},
                {"type": "user", "uuid": "u2_new", "parentUuid": "a1", "message": {"role": "user", "content": "EFFECTIVE_PROMPT"}},
                {"type": "assistant", "uuid": "a2_new", "parentUuid": "u2_new", "message": {"id": "m3", "role": "assistant", "content": "EFFECTIVE_REPLY"}},
            ],
        )
        cpane = make_pane(agent="claude", current_command="claude", session_id=sid, active_path=str(cpath))
        c_md = Path(self._run_open(cpane, mode="last")[0]["path"]).read_text(encoding="utf-8")
        self.assertIn("EFFECTIVE_PROMPT", c_md)
        self.assertIn("EFFECTIVE_REPLY", c_md)
        self.assertNotIn("ABANDONED_PROMPT", c_md)
        self.assertNotIn("ABANDONED_REPLY", c_md)

        # 3. AGY in-progress rewind: pairs KEPT_P1 with KEPT_R1, excludes superseded P2 & pending P3
        ag_sid = "4a4a4a4a-1111-44a4-84a4-4a4a4a4a4a4a"
        ag_path = self._agy_transcript_path(ag_sid)
        write_jsonl(
            ag_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>KEPT_AG_P1</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "KEPT_AG_R1"},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>SUP_AG_P2</USER_REQUEST>"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "SUP_AG_R2"},
                {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>PENDING_AG_P3</USER_REQUEST>"},
            ],
        )
        self._seed_agy_db(ag_sid, [(0, 14, 3), (1, 15, 3), (2, 14, 3)])
        ag_pane = make_pane(agent="antigravity", current_command="agy", session_id=ag_sid, active_path=str(ag_path))
        r_ag, c_ag = self._run_open(ag_pane, mode="last")
        self.assertEqual(c_ag, 0)
        self.assertTrue(r_ag["running"])
        ag_md = Path(r_ag["path"]).read_text(encoding="utf-8")
        self.assertIn("KEPT_AG_P1", ag_md)
        self.assertIn("KEPT_AG_R1", ag_md)
        self.assertNotIn("SUP_AG_P2", ag_md)
        self.assertNotIn("PENDING_AG_P3", ag_md)

    def test_heading_hierarchy_rebasing_setext_guards_and_eof_closure(self) -> None:
        # Row 1 & Row 2 & Row 3: Session & Last Turn -> (User, Agent) siblings + User/Agent heading rebasing
        import datetime as dt

        local_tz = dt.datetime.now().astimezone().tzinfo
        t1_u = dt.datetime(2026, 12, 11, 16, 40, tzinfo=local_tz).isoformat()
        t1_a = dt.datetime(2026, 12, 11, 16, 41, tzinfo=local_tz).isoformat()
        t2_u = dt.datetime(2026, 12, 11, 16, 50, tzinfo=local_tz).isoformat()
        t2_a = dt.datetime(2026, 12, 11, 16, 51, tzinfo=local_tz).isoformat()
        pane = make_pane(agent="codex", title="Hierarchy Check")

        user_with_headings = "# Prompt Spec\n\n## Details\n\nPlease implement."
        reply_with_headings = "## Layer One\n\nIntro\n\n### Sub Item\n\nDone."
        last_md = mod._render_last_reply_markdown(
            pane,
            reply_with_headings,
            ts=t1_a,
            fallback_mtime=None,
            running=False,
            prompt_text=user_with_headings,
            prompt_ts=t1_u,
        )
        self.assertEqual(
            last_md,
            "# Last Turn · Prompt Spec\n\n"
            "> `codex:11111111` · `0:2.1` · `2026-12-11 16:41` · `Hierarchy Check`\n\n"
            "---\n\n"
            "## User `16:40`\n\n"
            "### Prompt Spec\n\n"
            "#### Details\n\n"
            "Please implement.\n\n"
            "## Codex `16:41`\n\n"
            "### Layer One\n\n"
            "Intro\n\n"
            "#### Sub Item\n\n"
            "Done.\n",
        )

        sess_md, turns = mod._render_session_markdown(
            pane,
            [
                {"kind": "user", "text": user_with_headings, "ts": t1_u},
                {"kind": "assistant", "text": reply_with_headings, "ts": t1_a},
                {"kind": "user", "text": "Second question", "ts": t2_u},
                {"kind": "assistant", "text": "## Second Answer\n\n### Detail", "ts": t2_a},
            ],
            fallback_mtime=None,
            running=False,
        )
        self.assertEqual(turns, 2)
        self.assertEqual(
            sess_md,
            "# Hierarchy Check\n\n"
            "> `codex:11111111-1111-4111-8111-111111111111` · `0:2.1` · `2 turns` · `2026-12-11 16:51`\n\n"
            "---\n\n"
            "## Turn 1 · Prompt Spec `16:40`\n\n"
            "### User `16:40`\n\n"
            "#### Prompt Spec\n\n"
            "##### Details\n\n"
            "Please implement.\n\n"
            "### Codex `16:41`\n\n"
            "#### Layer One\n\n"
            "Intro\n\n"
            "##### Sub Item\n\n"
            "Done.\n\n"
            "## Turn 2 · Second question `16:50`\n\n"
            "### User `16:50`\n\n"
            "Second question\n\n"
            "### Codex `16:51`\n\n"
            "#### Second Answer\n\n"
            "##### Detail\n",
        )
        # No stray horizontal rules inserted between turns or roles (only the single --- after meta)
        self.assertEqual(sess_md.count("\n---\n"), 1)

        # Row 5: Sparse gaps (H1 + H3 -> rank-compressed) & deep overflow (H1..H5 -> clamped to H6)
        sparse = "# Top\n\n### Deep"
        self.assertEqual(mod._rebase_markdown_headings(sparse, 4), "#### Top\n\n##### Deep")
        self.assertEqual(mod._rebase_markdown_headings(sparse, 3), "### Top\n\n#### Deep")

        deep = "# L1\n## L2\n### L3\n#### L4\n##### L5"
        self.assertEqual(
            mod._rebase_markdown_headings(deep, 4),
            "#### L1\n##### L2\n###### L3\n###### L4\n###### L5",
        )
        self.assertEqual(
            mod._rebase_markdown_headings(deep, 3),
            "### L1\n#### L2\n##### L3\n###### L4\n###### L5",
        )

        # Row 6 & Requirement 2 & 3: Fences (3/4 backticks, ~~~, nested), <!-- -->, <pre>/<script>/<style>/<textarea>,
        # CRLF handling, and EOF auto-closure even when message has ZERO headings
        protected_src = (
            "## Real\r\n"
            "````md\r\n"
            "```py\r\n"
            "# inside nested fence\r\n"
            "```\r\n"
            "````\r\n"
            "~~~txt\r\n"
            "## inside tilde\r\n"
            "~~~\r\n"
            "<!--\r\n"
            "## inside comment\r\n"
            "-->\r\n"
            "<pre>\r\n"
            "# inside pre\r\n"
            "</pre>\r\n"
            "<SCRIPT>\r\n"
            "## inside script\r\n"
            "</SCRIPT>\r\n"
            "<style>\r\n"
            "## inside style\r\n"
            "</style>\r\n"
            "<textarea>\r\n"
            "## inside textarea\r\n"
            "</textarea>"
        )
        rebased_protected = mod._rebase_markdown_headings(protected_src, 4)
        self.assertNotIn("\r", rebased_protected)
        self.assertTrue(rebased_protected.startswith("#### Real\n"))
        for untouched in (
            "# inside nested fence",
            "## inside tilde",
            "## inside comment",
            "# inside pre",
            "## inside script",
            "## inside style",
            "## inside textarea",
        ):
            self.assertIn(f"\n{untouched}\n", rebased_protected)

        # Zero-heading bodies MUST still run EOF auto-closure for fence, comment, and Type-1 HTML
        self.assertEqual(
            mod._rebase_markdown_headings("```py\r\nx = 1", 4),
            "```py\nx = 1\n```",
        )
        self.assertEqual(
            mod._rebase_markdown_headings("~~~~md\nraw", 3),
            "~~~~md\nraw\n~~~~",
        )
        self.assertEqual(
            mod._rebase_markdown_headings("<!-- open comment\nbody", 4),
            "<!-- open comment\nbody\n-->",
        )
        self.assertEqual(
            mod._rebase_markdown_headings("<pre class=\"a\">\nraw text", 4),
            "<pre class=\"a\">\nraw text\n</pre>",
        )
        self.assertEqual(
            mod._rebase_markdown_headings("<script>\nconst a = 1;", 4),
            "<script>\nconst a = 1;\n</script>",
        )

        # Row 7 & Row 8 & Guardrail 4: Setext vs <hr> vs list continuation vs GFM tables vs blockquote/list/#tag/C#
        setext_and_guards = (
            "Title One\n"
            "===\n\n"
            "Multi\n"
            "Line Title\n"
            "---\n\n"
            "Plain para\n\n"
            "---\n\n"
            "- item a\n"
            "  cont b\n"
            "---\n\n"
            "1. ordered\n"
            "   wrapped\n"
            "---\n\n"
            "| Col A | Col B |\n"
            "| --- | --- |\n"
            "| 1 | 2 |\n"
            "---\n\n"
            "Col X | Col Y\n"
            "--- | ---\n"
            "1 | 2\n"
            "---\n\n"
            "> ## quoted heading\n"
            "> quote line\n"
            "lazy cont\n"
            "---\n\n"
            "- ## list heading\n"
            "    ## indented code\n"
            "#tag_without_space\n"
            "## C#\n"
            "[ref]: https://example.com\n"
            "---\n"
            "<div>html</div>\n"
            "---"
        )
        rebased_sg = mod._rebase_markdown_headings(setext_and_guards, 4)
        # Distinct levels: Setext === (1), Setext --- (2), ATX ## C# (2) -> {1: 4, 2: 5}
        self.assertIn("#### Title One\n\n##### Multi Line Title\n\nPlain para\n\n---\n\n", rebased_sg)
        self.assertIn("- item a\n  cont b\n---\n\n", rebased_sg)
        self.assertIn("1. ordered\n   wrapped\n---\n\n", rebased_sg)
        self.assertIn("| Col A | Col B |\n| --- | --- |\n| 1 | 2 |\n---\n\n", rebased_sg)
        self.assertIn("Col X | Col Y\n--- | ---\n1 | 2\n---\n\n", rebased_sg)
        self.assertIn("> ## quoted heading\n> quote line\nlazy cont\n---\n\n", rebased_sg)
        self.assertIn("- ## list heading\n    ## indented code\n#tag_without_space\n##### C#\n", rebased_sg)
        self.assertIn("[ref]: https://example.com\n---\n<div>html</div>\n---", rebased_sg)

    def test_multi_chunk_merging_chunk_closure_turn_boundaries_and_cross_day_timestamps(self) -> None:
        import datetime as dt

        local_tz = dt.datetime.now().astimezone().tzinfo
        pane = make_pane(agent="codex", title="Multi Chunk")

        # Row 4 & Guardrail 2: Multi-chunk merging with 0 tools & N tools, same-min vs multi-min,
        # per-chunk EOF closure BEFORE join, and shared rank-compression across merged chunks
        t_u = dt.datetime(2026, 12, 11, 16, 50, tzinfo=local_tz).isoformat()
        t_c1 = dt.datetime(2026, 12, 11, 16, 51, 5, tzinfo=local_tz).isoformat()
        t_c2 = dt.datetime(2026, 12, 11, 16, 51, 40, tzinfo=local_tz).isoformat()
        t_c3 = dt.datetime(2026, 12, 11, 16, 54, 10, tzinfo=local_tz).isoformat()

        md_multi, turns_m = mod._render_session_markdown(
            pane,
            [
                {"kind": "user", "text": "Inspect codebase", "ts": t_u},
                # Unclosed fence in chunk 1 MUST close before *(2 tool calls)* and chunk 2!
                {"kind": "assistant", "text": "## Step 1\n```py\nx = 1", "ts": t_c1},
                {"kind": "tool_call", "tool": "read_file", "ts": t_c1},
                {"kind": "tool_call", "tool": "grep", "ts": t_c2},
                {"kind": "assistant", "text": "### Step 2\n<!-- unclosed note", "ts": t_c2},
                # 0 tool calls between chunk 2 and chunk 3
                {"kind": "assistant", "text": "## Step 3\nDone.", "ts": t_c3},
            ],
            fallback_mtime=None,
            running=False,
        )
        self.assertEqual(turns_m, 1)
        self.assertEqual(md_multi.count("### Codex"), 1)
        self.assertIn("### Codex `16:51–16:54`\n\n", md_multi)
        self.assertIn(
            "#### Step 1\n```py\nx = 1\n```\n\n*(2 tool calls)*\n\n##### Step 2\n<!-- unclosed note\n-->\n\n#### Step 3\nDone.\n",
            md_multi,
        )

        # Same-minute multi-chunk deduplicates to single `16:51` (never `16:51–16:51`)
        md_same_min, _ = mod._render_session_markdown(
            pane,
            [
                {"kind": "user", "text": "Quick check", "ts": t_u},
                {"kind": "assistant", "text": "Part A", "ts": t_c1},
                {"kind": "assistant", "text": "Part B", "ts": t_c2},
            ],
            fallback_mtime=None,
            running=False,
        )
        self.assertIn("### Codex `16:51`\n\nPart A\n\nPart B\n", md_same_min)
        self.assertNotIn("16:51–16:51", md_same_min)

        # Row 12 & Requirement 4: Cross-midnight merged agent range (different HH:MM and same HH:MM on next day),
        # plus cross-day (MM-DD HH:MM) and cross-year (YYYY-MM-DD HH:MM) Turn H2 upgrades
        d1_2355 = dt.datetime(2026, 12, 11, 23, 55, tzinfo=local_tz).isoformat()
        d1_2358 = dt.datetime(2026, 12, 11, 23, 58, tzinfo=local_tz).isoformat()
        d2_0002 = dt.datetime(2026, 12, 12, 0, 2, tzinfo=local_tz).isoformat()
        d2_2358 = dt.datetime(2026, 12, 12, 23, 58, tzinfo=local_tz).isoformat()
        md_xday, _ = mod._render_session_markdown(
            pane,
            [
                {"kind": "user", "text": "Late night turn", "ts": d1_2355},
                {"kind": "assistant", "text": "Before midnight", "ts": d1_2358},
                {"kind": "assistant", "text": "After midnight", "ts": d2_0002},
                {"kind": "user", "text": "Next day turn", "ts": d1_2358},
                {"kind": "assistant", "text": "Day 1 chunk", "ts": d1_2358},
                {"kind": "assistant", "text": "Day 2 same HH:MM", "ts": d2_2358},
            ],
            fallback_mtime=None,
            running=False,
        )
        self.assertIn("## Turn 1 · Late night turn `12-11 23:55`", md_xday)
        self.assertIn("### Codex `23:58–12-12 00:02`", md_xday)
        # Cross-day with identical HH:MM (23:58 on 12-11 vs 12-12) MUST NOT deduplicate!
        self.assertIn("### Codex `23:58–12-12 23:58`", md_xday)

        y1 = dt.datetime(2026, 12, 31, 23, 55, tzinfo=local_tz).isoformat()
        y2 = dt.datetime(2027, 1, 1, 0, 5, tzinfo=local_tz).isoformat()
        md_xyear, _ = mod._render_session_markdown(
            pane,
            [
                {"kind": "user", "text": "Year end", "ts": y1},
                {"kind": "assistant", "text": "New year", "ts": y2},
            ],
            fallback_mtime=None,
            running=False,
        )
        self.assertIn("## Turn 1 · Year end `2026-12-31 23:55`", md_xyear)
        self.assertIn("### Codex `2027-01-01 00:05`", md_xyear)

        # Row 9 & Requirement 1 & Guardrail 3: Leading assistant-only turn, user_boundary splits,
        # unanswered user turn, strictly monotonic unique Turn 1..4 with consistent meta count
        t3 = dt.datetime(2026, 12, 11, 17, 0, tzinfo=local_tz).isoformat()
        t4 = dt.datetime(2026, 12, 11, 17, 5, tzinfo=local_tz).isoformat()
        md_bounds, turns_b = mod._render_session_markdown(
            pane,
            [
                {"kind": "assistant", "text": "Leading assistant", "ts": t_c1},
                {"kind": "user", "text": "Normal turn", "ts": t_c3},
                {"kind": "assistant", "text": "Normal reply", "ts": t_c3},
                {"kind": "user_boundary", "text": "", "ts": t3},
                {"kind": "assistant", "text": "Post boundary reply", "ts": t3},
                {"kind": "user_boundary", "text": "", "ts": t4},
                {"kind": "user", "text": "Trailing unanswered", "ts": t4},
                {"kind": "user_boundary", "text": "", "ts": t4},
            ],
            fallback_mtime=None,
            running=True,
        )
        self.assertEqual(turns_b, 4)
        self.assertIn("`4 turns`", md_bounds)
        self.assertIn("## Turn 1 · Leading assistant `16:51`\n\n### Codex `16:51`", md_bounds)
        self.assertIn("## Turn 2 · Normal turn `16:54`\n\n### User `16:54`", md_bounds)
        self.assertIn("## Turn 3 · Post boundary reply `17:00`\n\n### Codex `17:00`", md_bounds)
        self.assertIn("## Turn 4 · Trailing unanswered `17:05`\n\n### User `17:05`\n\nTrailing unanswered\n", md_bounds)
        self.assertEqual(md_bounds.count("## Turn 1"), 1)
        self.assertEqual(md_bounds.count("## Turn 2"), 1)
        self.assertEqual(md_bounds.count("## Turn 3"), 1)
        self.assertEqual(md_bounds.count("## Turn 4"), 1)
        self.assertNotIn("## Turn 5", md_bounds)

    def test_turn_topics_all_eight_agent_labels_and_folded_superseded_neutralization(self) -> None:
        # Row 10: Media-only prompts & [Image #1] prefixes (with/without space, repeated)
        self.assertEqual(
            mod._extract_turn_topic("[Image #1]无空格说明", "", max_cols=24),
            "无空格说明",
        )
        self.assertEqual(
            mod._extract_turn_topic("[Image #1][Image #2]无空格说明", "", max_cols=24),
            "无空格说明",
        )
        self.assertEqual(
            mod._extract_turn_topic("[Attachment #1] Review doc", "", max_cols=24),
            "Review doc",
        )
        self.assertEqual(
            mod._extract_turn_topic("*(image)*", "## 图片结构分析\n\n正文", max_cols=24),
            "图片结构分析",
        )
        self.assertEqual(
            mod._extract_turn_topic("*(image)*", "", max_cols=24),
            "Image",
        )
        self.assertEqual(
            mod._extract_turn_topic("*(attachment)*", "", max_cols=24),
            "Attachment",
        )
        # Code-only user prompt falls through to assistant heading; both code-only omits topic cleanly
        self.assertEqual(
            mod._extract_turn_topic("```py\nx = 1\n```", "<!-- c -->\n\n## Result Title", max_cols=24),
            "Result Title",
        )
        self.assertEqual(
            mod._extract_turn_topic("```py\nx = 1\n```", "```sh\necho 1\n```", max_cols=24),
            "",
        )

        # Row 11 & Guardrail 1: Backticks/links/HTML/CJK width bounds & ASCII sentence boundary guard
        t_ticks = mod._extract_turn_topic(
            "> - [x] ## Fix `very_long_identifier_name` and [docs](https://example.com) <b>now</b>",
            "",
            max_cols=24,
        )
        self.assertNotIn("`", t_ticks)
        self.assertNotIn("<", t_ticks)
        self.assertNotIn(">", t_ticks)
        self.assertNotIn("[", t_ticks)
        self.assertNotIn("https://", t_ticks)
        self.assertLessEqual(mod._text_display_width(t_ticks), 24)

        # CJK width <= 24 (session) / 32 (last) and dangling punctuation trimmed before ellipsis
        cjk_long = "请帮我把这里的标题层级彻底重构一下并且补齐全部边界单元测试"
        cjk_24 = mod._extract_turn_topic(cjk_long, "", max_cols=24)
        cjk_32 = mod._extract_turn_topic(cjk_long, "", max_cols=32)
        self.assertTrue(cjk_24.endswith("…"))
        self.assertTrue(cjk_32.endswith("…"))
        self.assertLessEqual(mod._text_display_width(cjk_24), 24)
        self.assertLessEqual(mod._text_display_width(cjk_32), 32)
        self.assertEqual(
            mod._extract_turn_topic("帮我修一下标题层级。然后跑一下全量测试看看", "", max_cols=24),
            "帮我修一下标题层级。",
        )
        self.assertEqual(
            mod._extract_turn_topic("请帮我看看这问题：为什么标题层级会错乱呢", "", max_cols=20),
            "请帮我看看这问题…",
        )

        # Guardrail 1: ASCII [.?!] requires (?=\s|$) so filenames/versions/coords are NEVER chopped mid-token
        self.assertEqual(
            mod._extract_turn_topic("agent_sessions.py needs heading rebasing across modes", "", max_cols=24),
            "agent_sessions.py needs…",
        )
        self.assertEqual(
            mod._extract_turn_topic("Upgrade v1.2 to v2.0 and test everything carefully", "", max_cols=24),
            "Upgrade v1.2 to v2.0…",
        )
        self.assertEqual(
            mod._extract_turn_topic("Pane 0:2.2 failed to open reader file in viewer", "", max_cols=24),
            "Pane 0:2.2 failed to…",
        )
        self.assertEqual(
            mod._extract_turn_topic("Fix the bug. Then update all docs and tests", "", max_cols=24),
            "Fix the bug.",
        )

        # Requirement 3: Zero trailing whitespace on any heading when topic or ts is omitted
        pane_min = make_pane(agent="codex", title="Minimal")
        md_no_topic_last = mod._render_last_reply_markdown(
            pane_min, "```py\nx = 1\n```", ts="", fallback_mtime=None, running=False
        )
        md_no_topic_sess, _ = mod._render_session_markdown(
            pane_min,
            [{"kind": "assistant", "text": "```py\nx = 1\n```", "ts": ""}],
            fallback_mtime=None,
            running=False,
        )
        for doc in (md_no_topic_last, md_no_topic_sess):
            for line in doc.splitlines():
                if line.startswith("#"):
                    self.assertEqual(line, line.rstrip(), f"trailing whitespace in heading: {line!r}")
        self.assertTrue(md_no_topic_last.startswith("# Last Turn\n\n"))
        self.assertIn("\n## Turn 1\n\n### Codex\n\n", md_no_topic_sess)

        # Row 13 & Guardrail 4: --include-superseded heading neutralization (trailing ATX hashes, bold, Setext,
        # <details> escaping, unclosed fence/comment/<pre>, and **{AgentLabel}**)
        sup_body = (
            "## Rewound Title ##\n"
            "### Already **Bold**\n"
            "Setext Sub\n"
            "---\n"
            "| A | B |\n"
            "---\n"
            "<details>nested</details>\n"
            "```py\n"
            "## stay in fence\n"
            "<details>ok</details>"
        )
        pane_claude = make_pane(agent="claude", current_command="claude", title="Superseded Check")
        sup_md, sup_turns = mod._render_session_markdown(
            pane_claude,
            [
                {"kind": "user", "text": "Keep Q1", "ts": ""},
                {"kind": "assistant", "text": "Keep A1", "ts": ""},
                {"kind": "assistant", "text": sup_body, "ts": "", "superseded": True},
            ],
            fallback_mtime=None,
            running=False,
            include_superseded=True,
        )
        self.assertEqual(sup_turns, 1)
        self.assertIn("<details>\n<summary>Superseded (rewound)</summary>", sup_md)
        self.assertIn("**Claude**\n\n**Rewound Title**\nAlready **Bold**\n**Setext Sub**\n| A | B |\n---\n&lt;details>nested&lt;/details>\n```py\n## stay in fence\n<details>ok</details>\n```\n\n</details>", sup_md)
        # Ensure zero top-level headings leak inside the folded <details> block outside fences
        folded_part = sup_md.split("<details>", 1)[1]
        self.assertNotIn("\n## Rewound Title", folded_part)
        self.assertNotIn("\n### Already", folded_part)

        # Row 15: Exact agent heading labels across all 8 harnesses + fallback
        expected_labels = [
            ("claude", "claude", "Claude"),
            ("codex", "codex", "Codex"),
            ("antigravity", "agy", "AGY"),
            ("dsh", "dsh", "DSH"),
            ("grok", "grok", "Grok"),
            ("kimi", "kimi", "Kimi"),
            ("mcode", "mcode", "MiniMax"),
            ("pi", "pi", "Pi"),
            ("custom", "custom", "Custom"),
            ("", "", "Assistant"),
        ]
        for agent, alias, label in expected_labels:
            p = make_pane(agent=agent, agent_alias=alias, title="Labels")
            self.assertEqual(mod._format_agent_heading_label(p), label)
            l_md = mod._render_last_reply_markdown(
                p, "Reply", ts="", fallback_mtime=None, running=False, prompt_text="Prompt"
            )
            self.assertIn(f"\n## {label}\n\nReply\n", l_md)
            s_md, _ = mod._render_session_markdown(
                p,
                [{"kind": "user", "text": "Prompt", "ts": ""}, {"kind": "assistant", "text": "Reply", "ts": ""}],
                fallback_mtime=None,
                running=False,
            )
            self.assertIn(f"\n### {label}\n\nReply\n", s_md)


if __name__ == "__main__":
    unittest.main()

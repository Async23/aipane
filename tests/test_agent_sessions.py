"""Unit tests for the zero-index local session lookup CLI (lib/agent_sessions.py)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import agent_sessions as mod  # noqa: E402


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


class AgentSessionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="aipane-sessions-test-")
        self.home = Path(self.tmp.name)
        self.now = time.time()
        # Isolate env overrides so host environment variables do not leak into tests
        self._env_patch = {}
        for k in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "GEMINI_HOME",
            "DSH_HOME",
            "GROK_HOME",
            "PI_CODING_AGENT_DIR",
            "KIMI_HOME",
            "KIMI_CODE_HOME",
            "MINIMAX_DATA_DIR",
            "MAVIS_DATA_DIR",
        ):
            self._env_patch[k] = os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._env_patch.items():
            if v is not None:
                os.environ[k] = v
        self.tmp.cleanup()

    def _seed_codex(self, sid: str, text: str, age_days: float = 0.0, parent: str | None = None) -> Path:
        p = self.home / ".codex" / "sessions" / "2026" / "11" / "19" / f"rollout-2026-11-19T10-00-00-{sid}.jsonl"
        meta_payload = {"id": sid}
        if parent:
            meta_payload["parent_thread_id"] = parent
        write_jsonl(
            p,
            [
                {"type": "session_meta", "timestamp": "2026-11-19T02:00:00Z", "payload": meta_payload},
                {
                    "type": "response_item",
                    "timestamp": "2026-11-19T02:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md noise"}],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-19T02:00:02Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-19T02:00:03Z",
                    "payload": {"type": "function_call", "name": "exec_command"},
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-19T02:00:04Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Done inspecting."}],
                    },
                },
            ],
        )
        ts = self.now - age_days * 86400
        os.utime(p, (ts, ts))
        return p

    def _seed_antigravity(self, sid: str, request: str, is_ide: bool = False) -> Path:
        root = "antigravity" if is_ide else "antigravity-cli"
        p = self.home / ".gemini" / root / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
        write_jsonl(
            p,
            [
                {
                    "type": "USER_INPUT",
                    "created_at": "2026-11-19T01:00:00Z",
                    "content": f"<USER_REQUEST>\n{request}\n</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-19T01:00:05Z",
                    "content": "Checking file now.",
                    "tool_calls": [{"name": "read_file"}],
                },
            ],
        )
        return p

    def _seed_claude(self, sid: str, child_id: str | None = None) -> tuple[Path, Path | None]:
        proj = self.home / ".claude" / "projects" / "-tmp-proj"
        main_p = proj / f"{sid}.jsonl"
        write_jsonl(
            main_p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-19T01:00:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Fix login bug"}]},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-19T01:00:02Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Looking at auth.py"},
                            {"type": "tool_use", "name": "Read"},
                        ],
                    },
                },
            ],
        )
        child_p = None
        if child_id:
            child_p = proj / sid / "subagents" / f"{child_id}.jsonl"
            write_jsonl(
                child_p,
                [
                    {
                        "type": "user",
                        "timestamp": "2026-11-19T01:00:03Z",
                        "message": {"role": "user", "content": "Subagent task"},
                    }
                ],
            )
        return main_p, child_p

    def _seed_dsh(self, sid: str, text: str, parent: str | None = None) -> Path:
        p = self.home / ".dsh" / "sessions" / "--tmp-work--" / sid / "session.v4.jsonl.zstd"
        hdr = {"type": "session", "version": 4, "id": sid, "createdAt": 1791446825469}
        if parent:
            hdr["parentSession"] = parent
        write_zstd_jsonl(
            p,
            [
                hdr,
                {
                    "type": "user/message",
                    "time": 1791446826000,
                    "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": text}]},
                },
                {
                    "type": "assistant/message",
                    "time": 1791446827000,
                    "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "DSH reply"}]}},
                },
            ],
        )
        return p

    def test_list_time_pruning_and_preview_filtering(self) -> None:
        hot_id = "11111111-1111-1111-1111-111111111111"
        cold_id = "22222222-2222-2222-2222-222222222222"
        self._seed_codex(hot_id, "Inspect hot session", age_days=1)
        self._seed_codex(cold_id, "Inspect cold session", age_days=30)

        res = mod.list_sessions(days=14, home=self.home, now=self.now)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["sessions"][0]["session_id"], hot_id)
        self.assertEqual(res["sessions"][0]["preview"], "Inspect hot session")
        self.assertEqual(res["scanned_scope"]["skipped_cold_sessions"], 1)

        res_all = mod.list_sessions(scan_all=True, home=self.home, now=self.now)
        self.assertEqual(res_all["count"], 2)
        self.assertEqual(res_all["scanned_scope"]["skipped_cold_sessions"], 0)

    def test_find_plain_zstd_and_long_line_window_truncation(self) -> None:
        if not shutil.which("rg") or not shutil.which("zstd"):
            self.skipTest("rg and zstd are required")

        codex_id = "33333333-3333-3333-3333-333333333333"
        huge_text = ("A" * 2000) + "UNIQUE_NEEDLE_XYZ" + ("B" * 2000)
        self._seed_codex(codex_id, huge_text, age_days=0)

        dsh_id = "44444444-4444-4444-4444-444444444444"
        self._seed_dsh(dsh_id, "Compressed UNIQUE_NEEDLE_XYZ in zstd")

        res = mod.find_sessions("UNIQUE_NEEDLE_XYZ", home=self.home, now=self.now)
        self.assertEqual(res["count"], 2)
        by_agent = {h["agent"]: h for h in res["hits"]}
        self.assertIn("codex", by_agent)
        self.assertIn("dsh", by_agent)
        self.assertIn("UNIQUE_NEEDLE_XYZ", by_agent["codex"]["snippet"])
        self.assertLess(len(by_agent["codex"]["snippet"]), 320)

    def test_read_timeline_and_children_across_agents(self) -> None:
        if not shutil.which("zstd"):
            self.skipTest("zstd is required")

        # Claude parent + subagent
        cid = "55555555-5555-5555-5555-555555555555"
        self._seed_claude(cid, child_id="agent-sub1")
        cl = mod.read_session(cid, agent="claude", view="timeline", home=self.home)
        self.assertEqual(len(cl["sources"]), 2)
        self.assertEqual(cl["sources"][0]["events"][0]["text"], "Fix login bug")
        self.assertEqual(cl["sources"][1]["parent"], cid)

        # DSH parent + child (.zstd)
        dp = "66666666-6666-6666-6666-666666666666"
        dc = "77777777-7777-7777-7777-777777777777"
        self._seed_dsh(dp, "Parent DSH question")
        self._seed_dsh(dc, "Child DSH task", parent=dp)
        dsh_res = mod.read_session(dp, agent="dsh", view="timeline", home=self.home)
        self.assertEqual(len(dsh_res["sources"]), 2)
        self.assertEqual(dsh_res["sources"][0]["events"][1]["text"], "DSH reply")
        self.assertEqual(dsh_res["sources"][1]["session_id"], dc)

        # Antigravity IDE qualification
        aid = "88888888-8888-8888-8888-888888888888"
        self._seed_antigravity(aid, "IDE prompt", is_ide=True)
        agy_res = mod.read_session(f"ide/{aid}", agent="agy", view="timeline", home=self.home)
        self.assertEqual(agy_res["sources"][0]["events"][0]["text"], "IDE prompt")

    def test_read_export_writes_manifest_and_verifies_sha256(self) -> None:
        if not shutil.which("zstd"):
            self.skipTest("zstd is required")

        dsh_id = "99999999-9999-9999-9999-999999999999"
        self._seed_dsh(dsh_id, "Export me losslessly")
        out_dir = self.home / "export-out"

        res = mod.read_session(dsh_id, agent="dsh", view="export", output_dir=str(out_dir), home=self.home)
        manifest_path = Path(res["manifest_path"])
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertTrue(manifest["complete"])
        src = manifest["sources"][0]
        exported_bytes = Path(src["exported"]).read_bytes()
        self.assertEqual(hashlib.sha256(exported_bytes).hexdigest(), src["sha256"])
        self.assertEqual(src["records"], 3)
        self.assertEqual(src["attachments"], [])
        self.assertFalse((out_dir / "attachments").exists())

        # Refuses to overwrite existing directory
        with self.assertRaises(FileExistsError):
            mod.read_session(dsh_id, agent="dsh", view="export", output_dir=str(out_dir), home=self.home)

    def test_read_timeline_full_preserves_long_multiline_and_all_events(self) -> None:
        sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        p = self.home / ".codex" / "sessions" / "2026" / "11" / "20" / f"rollout-2026-11-20T10-00-00-{sid}.jsonl"
        long_reply = "Line one\n" + ("中" * 420) + "\nFinal sentinel tail."
        records = [{"type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid}}]
        for i in range(130):
            records.append(
                {
                    "type": "response_item",
                    "timestamp": f"2026-11-20T02:00:{i:02d}Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": long_reply if i == 129 else f"msg-{i}"}],
                    },
                }
            )
        write_jsonl(p, records)

        # Default timeline truncates at 120 events and 300 chars
        compact = mod.read_session(sid, agent="codex", view="timeline", home=self.home)
        self.assertFalse(compact["full"])
        c_src = compact["sources"][0]
        self.assertTrue(c_src["truncated"])
        self.assertEqual(len(c_src["events"]), 120)

        # --full returns all 130 events and full untruncated multiline text
        full_res = mod.read_session(sid, agent="codex", view="timeline", full=True, home=self.home)
        self.assertTrue(full_res["full"])
        f_src = full_res["sources"][0]
        self.assertFalse(f_src["truncated"])
        self.assertEqual(len(f_src["events"]), 130)
        self.assertEqual(f_src["events"][-1]["text"], long_reply)

        # Grok streaming chunks merge without 300-char cap under full=True
        gid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        gp = self.home / ".grok" / "sessions" / gid / "updates.jsonl"
        write_jsonl(
            gp,
            [
                {
                    "params": {
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "Part1 " + ("X" * 250)}}
                    }
                },
                {
                    "params": {
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "\nPart2 " + ("Y" * 250)}}
                    }
                },
            ],
        )
        grok_full = mod.read_session(gid, agent="grok", view="timeline", full=True, home=self.home)
        self.assertEqual(
            grok_full["sources"][0]["events"][0]["text"],
            "Part1 " + ("X" * 250) + "\nPart2 " + ("Y" * 250),
        )

    def test_read_export_unpacks_embedded_and_linked_images(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
        jpg_bytes = b"\xff\xd8\xff\xe0fake-jpg-payload"
        b64_png = base64.b64encode(png_bytes).decode("ascii")
        b64_jpg = base64.b64encode(jpg_bytes).decode("ascii")

        # 1. Codex data:image/png;base64 + malformed base64 tolerance
        codex_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        cp = self.home / ".codex" / "sessions" / "2026" / "11" / "20" / f"rollout-2026-11-20T10-00-00-{codex_id}.jsonl"
        write_jsonl(
            cp,
            [
                {"type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": codex_id}},
                {
                    "type": "response_item",
                    "timestamp": "2026-11-20T02:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": f"data:image/png;base64,{b64_png}"},
                            {"type": "input_image", "image_url": "data:image/png;base64,!!!not-valid!!!"},
                            {"type": "input_text", "text": "Look at this screenshot"},
                        ],
                    },
                },
            ],
        )
        codex_out = self.home / "export-codex"
        cres = mod.read_session(codex_id, agent="codex", view="export", output_dir=str(codex_out), home=self.home)
        c_src = cres["manifest"]["sources"][0]
        self.assertEqual(len(c_src["attachments"]), 1)
        att = c_src["attachments"][0]
        self.assertEqual(att["line"], 2)
        self.assertEqual(att["mime_type"], "image/png")
        self.assertTrue(att["path"].endswith("001-L2-01.png"))
        self.assertEqual(Path(att["path"]).read_bytes(), png_bytes)
        self.assertEqual(hashlib.sha256(png_bytes).hexdigest(), att["sha256"])

        # 2. Claude Anthropic base64 image block
        claude_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        clp = self.home / ".claude" / "projects" / "-tmp-proj" / f"{claude_id}.jsonl"
        write_jsonl(
            clp,
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-20T02:00:01Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": "image/jpeg", "data": b64_jpg},
                            }
                        ],
                    },
                }
            ],
        )
        claude_out = self.home / "export-claude"
        clres = mod.read_session(claude_id, agent="claude", view="export", output_dir=str(claude_out), home=self.home)
        cl_att = clres["manifest"]["sources"][0]["attachments"][0]
        self.assertEqual(cl_att["mime_type"], "image/jpeg")
        self.assertTrue(cl_att["path"].endswith("001-L1-01.jpg"))
        self.assertEqual(Path(cl_att["path"]).read_bytes(), jpg_bytes)

        # 3. Pi inline base64 image block
        pi_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        pip = self.home / ".pi" / "agent" / "sessions" / f"2026-11-20_{pi_id}.jsonl"
        write_jsonl(
            pip,
            [
                {
                    "type": "message",
                    "message": {
                        "role": "user",
                        "content": [{"type": "image", "data": b64_png, "mimeType": "image/png"}],
                    },
                }
            ],
        )
        pi_out = self.home / "export-pi"
        pires = mod.read_session(pi_id, agent="pi", view="export", output_dir=str(pi_out), home=self.home)
        self.assertEqual(Path(pires["manifest"]["sources"][0]["attachments"][0]["path"]).read_bytes(), png_bytes)

        # 4. Antigravity file:// media URI copied into attachments/
        agy_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
        media_src = self.home / ".gemini" / "antigravity-cli" / "brain" / agy_id / ".system_generated" / "logs" / "media" / "shot.jpg"
        media_src.parent.mkdir(parents=True, exist_ok=True)
        media_src.write_bytes(jpg_bytes)
        agy_log = self.home / ".gemini" / "antigravity-cli" / "brain" / agy_id / ".system_generated" / "logs" / "transcript_full.jsonl"
        write_jsonl(
            agy_log,
            [
                {
                    "type": "USER_INPUT",
                    "created_at": "2026-11-20T02:00:00Z",
                    "content": "<USER_REQUEST>Check image</USER_REQUEST>",
                    "media": [{"mime_type": "image/jpeg", "uri": media_src.as_uri()}],
                }
            ],
        )
        agy_out = self.home / "export-agy"
        ares = mod.read_session(agy_id, agent="agy", view="export", output_dir=str(agy_out), home=self.home)
        a_att = ares["manifest"]["sources"][0]["attachments"][0]
        self.assertEqual(a_att["source_uri"], media_src.as_uri())
        self.assertEqual(Path(a_att["path"]).read_bytes(), jpg_bytes)

    def test_codex_suffixed_segments_archived_cross_day_children_and_large_meta(self) -> None:
        sid = "12121212-1212-7212-8212-121212121212"
        seg2_rollout = "34343434-3434-7434-8434-343434343434"
        seg3_rollout = "56565656-5656-7656-8656-565656565656"
        child_sid = "78787878-7878-7878-8878-787878787878"

        # Segment 1: archived_sessions with >16KB session_meta header (28KB+ real-world size)
        seg1 = self.home / ".codex" / "archived_sessions" / f"rollout-2026-11-10T10-00-00-{sid}.jsonl"
        write_jsonl(
            seg1,
            [
                {
                    "ordinal": 0,
                    "type": "session_meta",
                    "timestamp": "2026-11-10T02:00:00Z",
                    "payload": {"id": sid, "base_instructions": "X" * 28000},
                },
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-11-10T02:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Segment 1 user message"}],
                    },
                },
            ],
        )
        # Segment 2: suffixed rollout in sessions/2026/11/13
        seg2 = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "11"
            / "13"
            / f"rollout-2026-11-13T14-51-42-{sid}_{seg2_rollout}.jsonl"
        )
        write_jsonl(
            seg2,
            [
                {
                    "ordinal": 10,
                    "type": "session_meta",
                    "timestamp": "2026-11-13T06:51:42Z",
                    "payload": {"id": sid},
                },
                {
                    "ordinal": 11,
                    "type": "response_item",
                    "timestamp": "2026-11-13T06:51:43Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Segment 2 reply"}],
                    },
                },
            ],
        )
        # Segment 3: suffixed rollout on a later day
        seg3 = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "11"
            / "23"
            / f"rollout-2026-11-23T09-46-00-{sid}_{seg3_rollout}.jsonl"
        )
        write_jsonl(
            seg3,
            [
                {
                    "ordinal": 20,
                    "type": "session_meta",
                    "timestamp": "2026-11-23T01:46:00Z",
                    "payload": {"id": sid},
                },
                {
                    "ordinal": 21,
                    "type": "response_item",
                    "timestamp": "2026-11-23T01:46:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Segment 3 latest reply"}],
                    },
                },
            ],
        )
        # Cross-day child subagent with nested source.subagent.thread_spawn.parent_thread_id and >16KB header
        child = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "11"
            / "24"
            / f"rollout-2026-11-24T01-00-00-{child_sid}.jsonl"
        )
        write_jsonl(
            child,
            [
                {
                    "ordinal": 0,
                    "type": "session_meta",
                    "timestamp": "2026-11-23T17:00:00Z",
                    "payload": {
                        "id": child_sid,
                        "base_instructions": "Y" * 24000,
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": sid}}},
                    },
                },
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-11-23T17:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Cross-day subagent reply"}],
                    },
                },
            ],
        )

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, home=self.home)
        paths = [Path(s["source_path"]) for s in res["sources"]]
        self.assertEqual(paths, [seg1, seg2, seg3, child])
        self.assertEqual(res["sources"][2]["events"][-1]["text"], "Segment 3 latest reply")
        self.assertEqual(res["sources"][3]["session_id"], child_sid)
        self.assertEqual(res["sources"][3]["parent"], sid)

        # Suffixed rollout ID must NOT resolve as an independent session ID
        with self.assertRaises(FileNotFoundError):
            mod.read_session(f"codex:{seg3_rollout}", view="timeline", home=self.home)

    def test_logical_session_list_find_and_preview_aggregate_codex_segments(self) -> None:
        if not shutil.which("rg"):
            self.skipTest("rg is required")

        sid = "21212121-2121-7121-8121-212121212121"
        r2 = "32323232-3232-7232-8232-323232323232"
        r3 = "43434343-4343-7343-8343-434343434343"

        seg1 = self.home / ".codex/sessions/2026/10/15" / f"rollout-2026-10-15T10-00-00-{sid}.jsonl"
        seg2 = self.home / ".codex/sessions/2026/11/01" / f"rollout-2026-11-01T10-00-00-{sid}_{r2}.jsonl"
        seg3 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T09-46-00-{sid}_{r3}.jsonl"

        # seg1 has an opening screenshot (>256KB base64 payload) so preview must still recover the prompt
        big_img = "data:image/png;base64," + ("A" * 300000)
        write_jsonl(
            seg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-10-15T02:00:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-10-15T02:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": big_img},
                            {"type": "input_text", "text": "Initial prompt with EARLY_NEEDLE_ABC"},
                        ],
                    },
                },
            ],
        )
        write_jsonl(
            seg2,
            [
                {"ordinal": 10, "type": "session_meta", "timestamp": "2026-11-01T02:00:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 11,
                    "type": "response_item",
                    "timestamp": "2026-11-01T02:00:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Middle progress update"}],
                    },
                },
            ],
        )
        write_jsonl(
            seg3,
            [
                {"ordinal": 20, "type": "session_meta", "timestamp": "2026-11-23T01:46:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 21,
                    "type": "response_item",
                    "timestamp": "2026-11-23T01:46:01Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "LATEST_TAIL_REPLY from segment 3"}],
                    },
                },
            ],
        )
        # seg1 is 30 days old, seg2 is 20 days old, seg3 is active today
        os.utime(seg1, (self.now - 30 * 86400, self.now - 30 * 86400))
        os.utime(seg2, (self.now - 20 * 86400, self.now - 20 * 86400))
        os.utime(seg3, (self.now - 60, self.now - 60))

        listed = mod.list_sessions(agents=["codex"], days=14, home=self.home, now=self.now)
        self.assertEqual(listed["count"], 1)
        entry = listed["sessions"][0]
        self.assertEqual(entry["session_id"], sid)
        self.assertEqual(entry["segment_count"], 3)
        self.assertEqual(entry["path"], str(seg3))
        self.assertEqual(entry["paths"], [str(seg1), str(seg2), str(seg3)])
        self.assertEqual(entry["size_bytes"], seg1.stat().st_size + seg2.stat().st_size + seg3.stat().st_size)
        self.assertIn("Initial prompt", entry["preview"])

        # find within 14 days must still search seg1 because the logical session is hot
        found = mod.find_sessions("EARLY_NEEDLE_ABC", agents=["codex"], days=14, home=self.home, now=self.now)
        self.assertEqual(found["count"], 1)
        self.assertEqual(found["hits"][0]["session_id"], sid)
        self.assertEqual(found["hits"][0]["path"], str(seg1))

        # render_preview must show BOTH the opening turn from seg1 and latest reply from seg3
        preview = mod.render_preview(kind="disk", agent="codex", session_id=sid, home=self.home)
        self.assertIn("Initial prompt", preview)
        self.assertIn("LATEST_TAIL_REPLY", preview)

    def test_codex_ordinal_rollback_pruning_and_consecutive_deep_rollback(self) -> None:
        sid = "54545454-5454-7454-8454-545454545454"
        r2 = "65656565-6565-7565-8565-656565656565"
        r3 = "76767676-7676-7676-8676-767676767676"

        seg1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid}.jsonl"
        seg2 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-05-00-{sid}_{r2}.jsonl"
        seg3 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-06-00-{sid}_{r3}.jsonl"

        # Seg1: ord 0..100, where ord 90..100 will be superseded by seg3's deep rollback
        write_jsonl(
            seg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 10,
                    "type": "response_item",
                    "timestamp": "2026-11-20T02:00:01Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Keep me"}]},
                },
                {
                    "ordinal": 90,
                    "type": "response_item",
                    "timestamp": "2026-11-20T02:04:00Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Rolled back 1"}]},
                },
                {
                    "ordinal": 95,
                    "type": "response_item",
                    "timestamp": "2026-11-20T02:04:30Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Rolled back 2"}]},
                },
            ],
        )
        # Seg2: created at 02:05 starting at ord 95 (will be completely superseded by seg3 starting at ord 90)
        write_jsonl(
            seg2,
            [
                {"ordinal": 95, "type": "session_meta", "timestamp": "2026-11-20T02:05:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 96,
                    "type": "response_item",
                    "timestamp": "2026-11-20T02:05:01Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Ghost turn in seg2"}]},
                },
            ],
        )
        # Seg3: created at 02:06 rolling back deeper to ord 90
        write_jsonl(
            seg3,
            [
                {"ordinal": 90, "type": "session_meta", "timestamp": "2026-11-20T02:06:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 91,
                    "type": "response_item",
                    "timestamp": "2026-11-20T02:06:01Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Surviving rewritten turn"}]},
                },
            ],
        )

        # Default timeline prunes rolled-back records
        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, home=self.home)
        self.assertEqual([Path(s["source_path"]) for s in res["sources"]], [seg1, seg2, seg3])
        all_texts = [ev["text"] for s in res["sources"] for ev in s["events"]]
        self.assertEqual(all_texts, ["Keep me", "Surviving rewritten turn"])
        self.assertEqual(res["sources"][0]["superseded_from_ordinal"], 90)
        self.assertEqual(res["sources"][0]["superseded_records"], 2)
        self.assertEqual(res["sources"][1]["superseded_from_ordinal"], 90)
        self.assertEqual(res["sources"][1]["events"], [])

        # Opt-in --include-superseded keeps all historical rolled-back turns
        raw_res = mod.read_session(
            f"codex:{sid}", view="timeline", full=True, include_superseded=True, home=self.home
        )
        raw_texts = [ev["text"] for s in raw_res["sources"] for ev in s["events"]]
        self.assertIn("Ghost turn in seg2", raw_texts)
        self.assertIn("Rolled back 1", raw_texts)

        # Lossless export preserves all bytes and annotates ordinal metadata in manifest
        exp_dir = self.home / "export-rollback"
        exp = mod.read_session(f"codex:{sid}", view="export", output_dir=str(exp_dir), home=self.home)
        msrcs = exp["manifest"]["sources"]
        self.assertEqual(len(msrcs), 3)
        self.assertEqual((msrcs[0]["ordinal_start"], msrcs[0]["ordinal_end"], msrcs[0]["superseded_from_ordinal"]), (0, 95, 90))
        self.assertEqual((msrcs[1]["ordinal_start"], msrcs[1]["ordinal_end"], msrcs[1]["superseded_from_ordinal"]), (95, 96, 90))
        self.assertEqual((msrcs[2]["ordinal_start"], msrcs[2]["ordinal_end"]), (90, 91))
        self.assertNotIn("superseded_from_ordinal", msrcs[2])

    def test_pi_multi_uuid_filename_uses_header_session_id(self) -> None:
        pi_sid = "87878787-8787-7787-8787-878787878787"
        extra_uuid = "98989898-9898-7898-8898-989898989898"
        pip = self.home / ".pi/agent/sessions" / f"2026-11-23_{pi_sid}_{extra_uuid}.jsonl"
        write_jsonl(
            pip,
            [
                {"type": "session", "id": pi_sid, "timestamp": "2026-11-23T01:00:00Z"},
                {"type": "message", "message": {"role": "user", "content": "Pi header identity test"}},
            ],
        )
        res = mod.read_session(f"pi:{pi_sid}", view="timeline", home=self.home)
        self.assertEqual(res["sources"][0]["events"][0]["text"], "Pi header identity test")
        with self.assertRaises(FileNotFoundError):
            mod.read_session(f"pi:{extra_uuid}", view="timeline", home=self.home)

    def test_completeness_flags_sqlite_and_live_pane_missed_files_instead_of_silent_true(self) -> None:
        import sqlite3
        from unittest import mock

        sid = "91919191-9191-7191-8191-919191919191"
        seg1 = self.home / ".codex/sessions/2026/11/10" / f"rollout-2026-11-10T10-00-00-{sid}.jsonl"
        write_jsonl(
            seg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-10T02:00:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 1,
                    "type": "response_item",
                    "timestamp": "2026-11-10T02:00:01Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Old turn"}]},
                },
            ],
        )

        # Simulate upstream CLI writing a new segment into an unrecognized directory
        untracked = self.home / ".codex/future_threads" / f"rollout-2026-11-23T09-46-00-{sid}.jsonl"
        write_jsonl(
            untracked,
            [
                {"ordinal": 10, "type": "session_meta", "timestamp": "2026-11-23T01:46:00Z", "payload": {"id": sid}},
                {
                    "ordinal": 11,
                    "type": "response_item",
                    "timestamp": "2026-11-23T01:46:01Z",
                    "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Latest from untracked dir"}]},
                },
            ],
        )

        # 1. state_5.sqlite pointing to untracked rollout triggers complete=False + warning + recovery read
        from contextlib import closing

        db_path = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(untracked), int(self.now)))

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, home=self.home)
        self.assertFalse(res["complete"])
        self.assertTrue(any("sqlite_rollout_missed_by_discovery" in w for w in res["warnings"]))
        self.assertEqual(res["sources"][-1]["events"][-1]["text"], "Latest from untracked dir")

        # Export manifest also reflects complete=False and warnings
        exp_dir = self.home / "export-warn"
        exp = mod.read_session(f"codex:{sid}", view="export", output_dir=str(exp_dir), home=self.home)
        self.assertFalse(exp["complete"])
        self.assertFalse(exp["manifest"]["complete"])
        self.assertTrue(exp["manifest"]["warnings"])

        # Remove sqlite so we isolate live pane active_path detection next
        db_path.unlink()

        # 2. Live pane active_path outside static discovery triggers active_file_missed_by_discovery
        import live_sessions

        fake_pane = live_sessions.LivePaneSession(
            pane_id="%99",
            coord="0:3.1",
            session_name="0",
            window_id="@2",
            window_index="3",
            window_name="work",
            pane_index="1",
            pane_active=False,
            window_active=True,
            current_command="codex",
            cwd=str(self.home),
            pane_tty="/dev/ttys001",
            pane_title="Codex",
            agent="codex",
            agent_alias="codex",
            session_id=sid,
            title="Codex",
            authority="codex_lsof",
            active_path=str(untracked),
        )
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[fake_pane]),
            mock.patch.object(live_sessions, "resolve_pane_spec", return_value=fake_pane),
        ):
            pane_res = mod.read_session(pane="1", view="timeline", full=True, home=self.home, environment={"HOME": str(self.home)})
        self.assertFalse(pane_res["complete"])
        self.assertTrue(any("active_file_missed_by_discovery" in w for w in pane_res["warnings"]))
        self.assertEqual(pane_res["sources"][-1]["events"][-1]["text"], "Latest from untracked dir")

    def test_audit_session_storage_drift_detects_codex_pi_and_live_mismatches(self) -> None:
        from unittest import mock

        tests_dir = str(Path(__file__).resolve().parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from session_fixtures import seed_codex_multi_segment
        import live_sessions

        sid = "a1a1a1a1-a1a1-71a1-81a1-a1a1a1a1a1a1"
        other = "b2b2b2b2-b2b2-72b2-82b2-b2b2b2b2b2b2"
        seed_codex_multi_segment(self.home, sid, now=self.now, include_sqlite=True)

        # Clean state passes with zero issues
        clean = mod.audit_session_storage_drift(home=self.home, days=14, now=self.now)
        self.assertEqual(clean["issues"], [])
        self.assertEqual(clean["checked_codex_files"], 2)
        self.assertEqual(clean["checked_sqlite_rollouts"], 1)

        # Drift 1: single-UUID Codex file whose header disagrees with filename
        bad_codex = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        write_jsonl(bad_codex, [{"type": "session_meta", "payload": {"id": other}}])
        os.utime(bad_codex, (self.now, self.now))

        # Drift 2: single-UUID Pi file whose header disagrees with filename
        bad_pi = self.home / ".pi/agent/sessions" / f"2026-11-23_{sid}.jsonl"
        write_jsonl(bad_pi, [{"type": "session", "id": other}])
        os.utime(bad_pi, (self.now, self.now))

        # Drift 3: live pane writing to an uncovered file
        uncovered = self.home / ".codex/other_dir/live.jsonl"
        write_jsonl(uncovered, [{"type": "session_meta", "payload": {"id": sid}}])
        fake_pane = live_sessions.LivePaneSession(
            pane_id="%1",
            coord="0:1.1",
            session_name="0",
            window_id="@1",
            window_index="1",
            window_name="w",
            pane_index="1",
            pane_active=True,
            window_active=True,
            current_command="codex",
            cwd=str(self.home),
            pane_tty="/dev/ttys001",
            pane_title="Codex",
            agent="codex",
            agent_alias="codex",
            session_id=sid,
            title="Codex",
            authority="codex_lsof",
            active_path=str(uncovered),
        )
        with mock.patch.object(live_sessions, "list_live_panes", return_value=[fake_pane]):
            dirty = mod.audit_session_storage_drift(
                home=self.home,
                days=14,
                environment={"HOME": str(self.home)},
                check_live_panes=True,
                now=self.now,
            )
        codes = {issue["code"] for issue in dirty["issues"]}
        self.assertIn("codex_sid_drift", codes)
        self.assertIn("pi_sid_drift", codes)
        self.assertIn("live_pane_active_path_uncovered", codes)

    def test_p1_1_anchor_sid_conflict_and_pane_agent_conflict_rejected(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock
        import live_sessions

        sid_a = "11111111-aaaa-7111-8111-111111111111"
        sid_b = "22222222-bbbb-7222-8222-222222222222"
        seg_a = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid_a}.jsonl"
        seg_b = self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{sid_b}.jsonl"
        write_jsonl(
            seg_a,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid_a}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-20T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Message from A"}]}},
            ],
        )
        write_jsonl(
            seg_b,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": sid_b}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-21T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Foreign message from B"}]}},
            ],
        )

        # Corrupt SQLite row for A pointing at B (ordinal 0)
        db = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(seg_b), int(self.now)))

        res = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, home=self.home)
        self.assertFalse(res["complete"])
        self.assertTrue(any("sqlite_rollout_sid_conflict" in w for w in res["warnings"]))
        texts = [ev["text"] for s in res["sources"] for ev in s["events"]]
        self.assertEqual(texts, ["Message from A"])
        self.assertNotIn("Foreign message from B", texts)

        # Export must also refuse to export B under A
        exp_dir = self.home / "export-conflict"
        exp = mod.read_session(f"codex:{sid_a}", view="export", output_dir=str(exp_dir), home=self.home)
        self.assertFalse(exp["complete"])
        self.assertEqual([Path(s["source"]["path"]) for s in exp["manifest"]["sources"]], [seg_a])

        # Conflicting --pane (codex) + --agent pi must raise ValueError instead of exporting Codex as Pi
        fake_pane = live_sessions.LivePaneSession(
            pane_id="%50",
            coord="0:1.1",
            session_name="0",
            window_id="@1",
            window_index="1",
            window_name="w",
            pane_index="1",
            pane_active=True,
            window_active=True,
            current_command="codex",
            cwd=str(self.home),
            pane_tty="/dev/ttys050",
            pane_title="Codex",
            agent="codex",
            agent_alias="codex",
            session_id=sid_a,
            title="Codex",
            authority="codex_lsof",
            active_path=str(seg_a),
        )
        with (
            mock.patch.object(live_sessions, "list_live_panes", return_value=[fake_pane]),
            mock.patch.object(live_sessions, "resolve_pane_spec", return_value=fake_pane),
        ):
            with self.assertRaisesRegex(ValueError, "conflicting agent specifier"):
                mod.read_session(pane="1", agent="pi", view="export", output_dir=str(self.home / "exp-pi"), home=self.home)

    def test_p1_2_uncommitted_rollback_does_not_truncate_and_fork_inherits_history_base(self) -> None:
        from contextlib import closing
        import sqlite3

        # Part A: uncommitted rollback file B written before SQLite switches away from A
        sid = "33333333-aaaa-7333-8333-333333333333"
        rid_b = "44444444-bbbb-7444-8444-444444444444"
        seg_a = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid}.jsonl"
        seg_b = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-05-00-{sid}_{rid_b}.jsonl"
        write_jsonl(
            seg_a,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-20T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Turn 1"}]}},
                {"ordinal": 5, "type": "response_item", "timestamp": "2026-11-20T02:00:05Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Committed tail turn 5"}]}},
            ],
        )
        # Uncommitted rollback B (only header, ordinal 2) sits on disk while SQLite still points to A
        write_jsonl(
            seg_b,
            [
                {
                    "ordinal": 2,
                    "type": "session_meta",
                    "timestamp": "2026-11-20T02:05:00Z",
                    "payload": {"id": sid, "history_base": {"thread_id": sid, "end_ordinal_exclusive": 2}},
                },
            ],
        )
        db = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(seg_a), int(self.now)))

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res["complete"])
        self.assertEqual([Path(s["source_path"]) for s in res["sources"]], [seg_a])
        self.assertEqual([ev["text"] for ev in res["sources"][0]["events"]], ["Turn 1", "Committed tail turn 5"])

        # Opt-in --include-superseded still surfaces the unlinked file
        raw_res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, include_superseded=True, home=self.home)
        self.assertEqual([Path(s["source_path"]) for s in raw_res["sources"]], [seg_a, seg_b])
        self.assertEqual(raw_res["sources"][1]["role"], "superseded")

        # Part B: forked thread inherits parent's bounded prefix via history_base
        parent_sid = "55555555-aaaa-7555-8555-555555555555"
        fork_sid = "66666666-bbbb-7666-8666-666666666666"
        parent_seg = self.home / ".codex/sessions/2026/11/19" / f"rollout-2026-11-19T10-00-00-{parent_sid}.jsonl"
        fork_seg = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T11-00-00-{fork_sid}.jsonl"
        p_lines = [
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-19T02:00:00Z", "payload": {"id": parent_sid}}) + "\n",
            json.dumps({"ordinal": 1, "type": "response_item", "timestamp": "2026-11-19T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Shared parent prefix"}]}}) + "\n",
            json.dumps({"ordinal": 2, "type": "response_item", "timestamp": "2026-11-19T02:00:05Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Parent post-fork turn"}]}}) + "\n",
        ]
        parent_seg.parent.mkdir(parents=True, exist_ok=True)
        parent_seg.write_text("".join(p_lines), encoding="utf-8")
        end_byte = len((p_lines[0] + p_lines[1]).encode("utf-8"))
        write_jsonl(
            fork_seg,
            [
                {
                    "ordinal": 2,
                    "type": "session_meta",
                    "timestamp": "2026-11-20T03:00:00Z",
                    "payload": {
                        "id": fork_sid,
                        "forked_from_id": parent_sid,
                        "history_base": {
                            "thread_id": parent_sid,
                            "end_ordinal_exclusive": 2,
                            "end_byte_offset": end_byte,
                        },
                    },
                },
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-11-20T03:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Forked branch turn"}]}},
            ],
        )

        fork_res = mod.read_session(f"codex:{fork_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(fork_res["complete"])
        self.assertEqual([Path(s["source_path"]) for s in fork_res["sources"]], [parent_seg, fork_seg])
        self.assertEqual(fork_res["sources"][0]["role"], "inherited_prefix")
        self.assertEqual(fork_res["sources"][0]["end_byte_offset"], end_byte)
        self.assertEqual([ev["text"] for s in fork_res["sources"] for ev in s["events"]], ["Shared parent prefix", "Forked branch turn"])

    def test_p1_3_sqlite_only_recovery_missing_rollout_warning_and_child_sqlite_check(self) -> None:
        from contextlib import closing
        import sqlite3

        # Case 1: only log lives in unrecognized directory, SQLite recovers it
        sid1 = "77777777-aaaa-7777-8777-777777777777"
        novel = self.home / ".codex/future_threads" / f"rollout-2026-11-23T09-00-00-{sid1}.jsonl"
        write_jsonl(
            novel,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T01:00:00Z", "payload": {"id": sid1}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-23T01:00:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Recovered sole log"}]}},
            ],
        )

        # Case 2: SQLite points to missing newer rollout while older segment exists
        sid2 = "88888888-aaaa-7888-8888-888888888888"
        old2 = self.home / ".codex/sessions/2026/11/10" / f"rollout-2026-11-10T10-00-00-{sid2}.jsonl"
        write_jsonl(
            old2,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-10T02:00:00Z", "payload": {"id": sid2}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-10T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Old segment 2"}]}},
            ],
        )
        missing_latest = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid2}_99999999-9999-7999-8999-999999999999.jsonl"

        # Case 3: child session's newer segment is only reachable via SQLite when reading parent
        parent_sid = "99999999-aaaa-7999-8999-999999999999"
        child_sid = "aaaaaaaa-bbbb-7aaa-8aaa-aaaaaaaaaaaa"
        child_rid2 = "bbbbbbbb-cccc-7bbb-8bbb-bbbbbbbbbbbb"
        p_seg = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{parent_sid}.jsonl"
        c_seg1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-01-00-{child_sid}.jsonl"
        c_seg2 = self.home / ".codex/future_threads" / f"rollout-2026-11-20T10-05-00-{child_sid}_{child_rid2}.jsonl"
        write_jsonl(p_seg, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": parent_sid}}])
        write_jsonl(
            c_seg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:01:00Z", "payload": {"id": child_sid, "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent_sid}}}}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-20T02:01:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Child old turn"}]}},
            ],
        )
        write_jsonl(
            c_seg2,
            [
                {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-20T02:05:00Z", "payload": {"id": child_sid, "history_base": {"thread_id": child_sid, "end_ordinal_exclusive": 2}}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-11-20T02:05:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Child SQLite-recovered turn"}]}},
            ],
        )

        db = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.executemany(
                "INSERT INTO threads VALUES (?, ?, ?)",
                [
                    (sid1, str(novel), int(self.now)),
                    (sid2, str(missing_latest), int(self.now)),
                    (parent_sid, str(p_seg), int(self.now)),
                    (child_sid, str(c_seg2), int(self.now)),
                ],
            )

        res1 = mod.read_session(f"codex:{sid1}", view="timeline", full=True, home=self.home)
        self.assertFalse(res1["complete"])
        self.assertTrue(any("sqlite_rollout_missed_by_discovery" in w for w in res1["warnings"]))
        self.assertEqual(res1["sources"][0]["events"][0]["text"], "Recovered sole log")

        res2 = mod.read_session(f"codex:{sid2}", view="timeline", full=True, home=self.home)
        self.assertFalse(res2["complete"])
        self.assertTrue(any("sqlite_rollout_missing" in w for w in res2["warnings"]))

        res3 = mod.read_session(f"codex:{parent_sid}", view="timeline", full=True, include_children=True, home=self.home)
        self.assertFalse(res3["complete"])
        self.assertTrue(any("sqlite_rollout_missed_by_discovery" in w for w in res3["warnings"]))
        child_texts = [ev["text"] for s in res3["sources"] if s["session_id"] == child_sid for ev in s["events"]]
        self.assertEqual(child_texts, ["Child old turn", "Child SQLite-recovered turn"])

    def test_p1_5_codex_zst_compressed_prefix_discovered_deduped_and_audited(self) -> None:
        from contextlib import closing
        import sqlite3

        if not shutil.which("zstd"):
            self.skipTest("zstd is required")

        sid = "12121212-aaaa-7212-8212-121212121212"
        rid2 = "34343434-bbbb-7434-8434-343434343434"
        seg1_zst = self.home / ".codex/sessions/2026/11/10" / f"rollout-2026-11-10T10-00-00-{sid}.jsonl.zst"
        seg2 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}_{rid2}.jsonl"
        seg1_records = [
            {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-10T02:00:00Z", "payload": {"id": sid}},
            {"ordinal": 1, "type": "response_item", "timestamp": "2026-11-10T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Compressed prefix turn"}]}},
        ]
        write_zstd_jsonl(seg1_zst, seg1_records)
        write_jsonl(
            seg2,
            [
                {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid, "history_base": {"thread_id": sid, "end_ordinal_exclusive": 2}}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-11-23T02:00:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Uncompressed tail turn"}]}},
            ],
        )
        db = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(seg2), int(self.now)))

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res["complete"])
        self.assertEqual([ev["text"] for s in res["sources"] for ev in s["events"]], ["Compressed prefix turn", "Uncompressed tail turn"])

        # Doctor audit covers .jsonl.zst cleanly
        audit = mod.audit_session_storage_drift(home=self.home, days=14, now=self.now)
        self.assertEqual(audit["issues"], [])
        self.assertEqual(audit["checked_codex_files"], 2)

        # If both plain .jsonl and .jsonl.zst exist for the same rollout, deduplicate preferring plain .jsonl
        seg1_plain = seg1_zst.with_name(f"rollout-2026-11-10T10-00-00-{sid}.jsonl")
        write_jsonl(seg1_plain, seg1_records)
        dedup_res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertEqual([Path(s["source_path"]) for s in dedup_res["sources"]], [seg1_plain, seg2])

    def test_p2_6_missing_timestamp_uses_filename_ts_and_legacy_full_reset_warns(self) -> None:
        # Part A: 0 -> 95 -> 90 where final segment omits session_meta.timestamp
        sid = "56565656-aaaa-7656-8656-565656565656"
        r2 = "67676767-bbbb-7767-8767-676767676767"
        r3 = "78787878-cccc-7878-8878-787878787878"
        s1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid}.jsonl"
        s2 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-05-00-{sid}_{r2}.jsonl"
        s3 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-06-00-{sid}_{r3}.jsonl"
        write_jsonl(s1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid}}, {"ordinal": 10, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Base"}]}}])
        write_jsonl(s2, [{"ordinal": 95, "type": "session_meta", "timestamp": "2026-11-20T02:05:00Z", "payload": {"id": sid}}, {"ordinal": 96, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Superseded 95"}]}}])
        # Final segment omits timestamp completely — filename timestamp 10-06-00 must preserve causal order!
        write_jsonl(s3, [{"ordinal": 90, "type": "session_meta", "payload": {"id": sid}}, {"ordinal": 91, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Surviving 90"}]}}])

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertEqual([Path(s["source_path"]) for s in res["sources"]], [s1, s2, s3])
        self.assertEqual([ev["text"] for s in res["sources"] for ev in s["events"]], ["Base", "Surviving 90"])

        # Part B: legacy ordinal-less segment + later segment restarting at ordinal 0 emits ambiguity warning
        sid_leg = "89898989-aaaa-7989-8989-898989898989"
        r_reset = "90909090-bbbb-7090-8090-909090909090"
        leg1 = self.home / ".codex/sessions/2026/11/10" / f"rollout-2026-11-10T10-00-00-{sid_leg}.jsonl"
        leg2 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid_leg}_{r_reset}.jsonl"
        write_jsonl(leg1, [{"type": "session_meta", "timestamp": "2026-11-10T02:00:00Z", "payload": {"id": sid_leg}}, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Legacy turn"}]}}])
        write_jsonl(leg2, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid_leg}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Reset turn"}]}}])

        leg_res = mod.read_session(f"codex:{sid_leg}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(leg_res["complete"])
        self.assertTrue(any("ambiguous_rollback_boundary" in w for w in leg_res["warnings"]))
        self.assertEqual([ev["text"] for s in leg_res["sources"] for ev in s["events"]], ["Legacy turn", "Reset turn"])

    def test_p2_7_cross_day_child_in_earlier_date_dir_not_pruned(self) -> None:
        parent_sid = "13131313-aaaa-7313-8313-131313131313"
        child_sid = "14141414-bbbb-7414-8414-141414141414"
        parent = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T00-05-00-{parent_sid}.jsonl"
        # Child stored under earlier local date directory 2026/11/22
        child = self.home / ".codex/sessions/2026/11/22" / f"rollout-2026-11-22T23-59-00-{child_sid}.jsonl"
        write_jsonl(parent, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-22T16:05:00Z", "payload": {"id": parent_sid}}])
        write_jsonl(
            child,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-22T16:06:00Z", "payload": {"id": child_sid, "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent_sid}}}}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Child in earlier date dir"}]}},
            ],
        )
        res = mod.read_session(f"codex:{parent_sid}", view="timeline", full=True, include_children=True, home=self.home)
        self.assertEqual([s["session_id"] for s in res["sources"]], [parent_sid, child_sid])

    def test_p2_8_doctor_independent_checks_large_header_malformed_lines_and_cli_json(self) -> None:
        import io
        from contextlib import redirect_stdout
        import codex_sessions

        # 1. Valid 540KB header works across read, session_exists, and doctor
        sid_ok = "15151515-aaaa-7515-8515-151515151515"
        ok_path = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid_ok}.jsonl"
        write_jsonl(
            ok_path,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_ok, "base_instructions": "B" * 540_000}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "After 540KB header"}]}},
            ],
        )
        self.assertTrue(codex_sessions.session_exists(sid_ok, self.home / ".codex"))
        res_ok = mod.read_session(f"codex:{sid_ok}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res_ok["complete"])
        self.assertEqual(res_ok["sources"][0]["events"][0]["text"], "After 540KB header")
        self.assertEqual(mod.audit_session_storage_drift(home=self.home, days=14, now=self.now)["issues"], [])

        # 2. Truncated trailing JSONL line + non-dict response_item.payload
        sid_bad = "16161616-aaaa-7616-8616-161616161616"
        bad_path = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-02-00-{sid_bad}.jsonl"
        bad_path.parent.mkdir(parents=True, exist_ok=True)
        bad_path.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:02:00Z", "payload": {"id": sid_bad}})
            + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": "unexpected-string-payload"})
            + "\n"
            + json.dumps({"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Valid message"}]}})
            + "\n"
            + '{"ordinal": 3, "type": "response_item", "payload": {"truncated": ',
            encoding="utf-8",
        )
        listed = mod.list_sessions(agents=["codex"], days=14, home=self.home, now=self.now)
        self.assertTrue(any(s["session_id"] == sid_bad and s["preview"] == "Valid message" for s in listed["sessions"]))
        res_bad = mod.read_session(f"codex:{sid_bad}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(res_bad["complete"])
        self.assertTrue(any("malformed_record_lines" in w for w in res_bad["warnings"]))
        self.assertEqual(res_bad["sources"][0]["events"][0]["text"], "Valid message")

        # 3. Oversized >4MB header marks read incomplete AND fails doctor
        sid_huge = "17171717-aaaa-7717-8717-171717171717"
        huge_path = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-03-00-{sid_huge}.jsonl"
        huge_path.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "payload": {"id": sid_huge, "blob": "X" * (4 * 1024 * 1024 + 512)}}) + "\n",
            encoding="utf-8",
        )
        res_huge = mod.read_session(f"codex:{sid_huge}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(res_huge["complete"])
        self.assertTrue(any("codex_header_header_too_large" in w for w in res_huge["warnings"]))
        audit = mod.audit_session_storage_drift(home=self.home, days=14, now=self.now)
        self.assertIn("codex_header_header_too_large", {i["code"] for i in audit["issues"]})

        # 4. CLI main() returns valid JSON error payload even on unexpected exceptions
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = mod.main(["read", "codex:00000000-0000-0000-0000-000000000000"])
        self.assertEqual(code, 1)
        err_obj = json.loads(buf.getvalue())
        self.assertIn("error", err_obj)

    def test_p2_10_pi_discovery_excludes_uncompressed_dsh_in_overlapping_dir(self) -> None:
        sid = "18181818-aaaa-7818-8818-181818181818"
        shared = self.home / "shared-agent-root"
        dsh_log = shared / "sessions" / "--tmp--" / sid / "session.v4.jsonl"
        write_jsonl(
            dsh_log,
            [
                {"type": "session", "version": 4, "id": sid, "createdAt": 1791446825469},
                {"type": "user/message", "time": 1791446826000, "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "Uncompressed DSH turn"}]}},
            ],
        )
        env = {"HOME": str(self.home), "DSH_HOME": str(shared), "PI_CODING_AGENT_DIR": str(shared)}
        self.assertEqual(mod.discover_agent_files("pi", home=self.home, environment=env), [])
        res = mod.read_session(sid, view="timeline", home=self.home, environment=env)
        self.assertEqual(res["sources"][0]["agent"], "dsh")
        self.assertEqual(res["sources"][0]["events"][0]["text"], "Uncompressed DSH turn")

    def test_p2_11_symlink_dedup_and_concurrent_unlink_resilience(self) -> None:
        from unittest import mock

        if not shutil.which("rg"):
            self.skipTest("rg is required")

        sid = "19191919-aaaa-7919-8919-191919191919"
        other_sid = "20202020-bbbb-7020-8020-202020202020"
        seg = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        write_jsonl(
            seg,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SYMLINK_DEDUP_TOKEN"}]}},
            ],
        )
        arch_dir = self.home / ".codex/archived_sessions"
        arch_dir.mkdir(parents=True, exist_ok=True)
        (arch_dir / seg.name).symlink_to(seg)

        listed = mod.list_sessions(agents=["codex"], days=14, home=self.home, now=self.now)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["sessions"][0]["segment_count"], 1)
        self.assertEqual(listed["sessions"][0]["size_bytes"], seg.stat().st_size)

        found = mod.find_sessions("SYMLINK_DEDUP_TOKEN", agents=["codex"], days=14, all_matches_per_session=True, home=self.home, now=self.now)
        self.assertEqual(found["count"], 1)

        # Unrelated file vanishing between enumeration and stat() must not fail reading target SID
        vanishing = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T09-00-00-{other_sid}.jsonl"
        write_jsonl(vanishing, [{"type": "session_meta", "payload": {"id": other_sid}}])
        real_stat = Path.stat

        def flaky_stat(path_self: Path, *args, **kwargs):
            if path_self.name == vanishing.name:
                raise FileNotFoundError(str(path_self))
            return real_stat(path_self, *args, **kwargs)

        with mock.patch.object(Path, "stat", flaky_stat):
            res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res["complete"])
        self.assertEqual(res["sources"][0]["events"][0]["text"], "SYMLINK_DEDUP_TOKEN")

    def test_p2_12_export_preserves_crlf_bytes_and_cleans_up_on_failure(self) -> None:
        from unittest import mock

        sid = "21212121-aaaa-7121-8121-212121212121"
        rid2 = "22222222-cccc-7222-8222-222222222222"
        seg1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid}.jsonl"
        seg2 = self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{sid}_{rid2}.jsonl"
        seg1.parent.mkdir(parents=True, exist_ok=True)
        seg2.parent.mkdir(parents=True, exist_ok=True)
        crlf_bytes = (
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid}})
            + "\r\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CRLF line"}]}})
            + "\r\n"
        ).encode("utf-8")
        seg1.write_bytes(crlf_bytes)
        write_jsonl(seg2, [{"ordinal": 10, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": sid}}])

        out_dir = self.home / "export-crlf"
        # Simulate mid-export failure on seg2 -> output_dir must not remain and retry must succeed
        real_iter = mod.iter_raw_bytes_lines

        def fail_on_seg2(p: Path):
            if p == seg2:
                raise OSError("simulated disappear during export")
            return real_iter(p)

        with mock.patch.object(mod, "iter_raw_bytes_lines", side_effect=fail_on_seg2):
            with self.assertRaises(OSError):
                mod.read_session(f"codex:{sid}", view="export", output_dir=str(out_dir), home=self.home)
        self.assertFalse(out_dir.exists())
        self.assertEqual(list(self.home.glob(".tmp-export-crlf-*")), [])

        # Retry with the exact same output_dir succeeds and preserves exact CRLF bytes + sha256
        exp = mod.read_session(f"codex:{sid}", view="export", output_dir=str(out_dir), home=self.home)
        src1 = exp["manifest"]["sources"][0]
        exported_bytes = Path(src1["exported"]).read_bytes()
        self.assertEqual(exported_bytes, crlf_bytes)
        self.assertEqual(src1["bytes"], len(crlf_bytes))
        self.assertEqual(src1["sha256"], hashlib.sha256(crlf_bytes).hexdigest())

    def test_p2_13_cold_header_skip_and_single_read_per_segment(self) -> None:
        from unittest import mock
        import codex_sessions

        # Seed 20 cold double-UUID Codex sessions (each 2 segments) + 1 hot session (2 segments)
        for i in range(20):
            csid = f"300000{i:02d}-aaaa-7000-8000-3000000000{i:02d}"
            crid = f"400000{i:02d}-bbbb-7000-8000-4000000000{i:02d}"
            p1 = self.home / ".codex/sessions/2026/10/01" / f"rollout-2026-10-01T10-00-{i:02d}-{csid}.jsonl"
            p2 = self.home / ".codex/sessions/2026/10/02" / f"rollout-2026-10-02T10-00-{i:02d}-{csid}_{crid}.jsonl"
            write_jsonl(p1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-10-01T02:00:00Z", "payload": {"id": csid}}])
            write_jsonl(p2, [{"ordinal": 5, "type": "session_meta", "timestamp": "2026-10-02T02:00:00Z", "payload": {"id": csid}}])
            cold_ts = self.now - 30 * 86400
            os.utime(p1, (cold_ts, cold_ts))
            os.utime(p2, (cold_ts, cold_ts))

        hot_sid = "50000001-aaaa-7000-8000-500000000001"
        hot_rid = "60000001-bbbb-7000-8000-600000000001"
        h1 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T09-00-00-{hot_sid}.jsonl"
        h2 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{hot_sid}_{hot_rid}.jsonl"
        write_jsonl(h1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T01:00:00Z", "payload": {"id": hot_sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hot prompt"}]}}])
        write_jsonl(h2, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": hot_sid, "history_base": {"thread_id": hot_sid, "end_ordinal_exclusive": 2}}}])

        read_paths: list[Path] = []
        real_read = codex_sessions.read_rollout_meta_detailed

        def spy_read(path: Path, *args, **kwargs):
            read_paths.append(path.resolve())
            return real_read(path, *args, **kwargs)

        with mock.patch.object(codex_sessions, "read_rollout_meta_detailed", side_effect=spy_read):
            listed = mod.list_sessions(agents=["codex"], days=1, limit=1, home=self.home, now=self.now)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["sessions"][0]["session_id"], hot_sid)
        # ZERO cold files may be opened
        self.assertTrue(all(p in {h1.resolve(), h2.resolve()} for p in read_paths), f"opened cold files: {read_paths}")

        # read --no-children reads each segment header at most once
        read_paths.clear()
        with mock.patch.object(codex_sessions, "read_rollout_meta_detailed", side_effect=spy_read):
            res = mod.read_session(f"codex:{hot_sid}", view="timeline", include_children=False, home=self.home)
        self.assertTrue(res["complete"])
        self.assertEqual(read_paths.count(h1.resolve()), 1)
        self.assertEqual(read_paths.count(h2.resolve()), 1)

    def test_p2_14_rollback_preview_metadata_only_tail_large_file_and_find_ranking(self) -> None:
        from unittest import mock

        if not shutil.which("rg"):
            self.skipTest("rg is required")

        # 1. Full rollback updates list.preview to post-rollback prompt
        rb_sid = "71717171-aaaa-7171-8171-717171717171"
        rb_rid = "72727272-bbbb-7272-8272-727272727272"
        rb1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{rb_sid}.jsonl"
        rb2 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-05-00-{rb_sid}_{rb_rid}.jsonl"
        write_jsonl(rb1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": rb_sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RETRACTED_OPENING_PROMPT"}]}}])
        write_jsonl(rb2, [{"ordinal": 1, "type": "session_meta", "timestamp": "2026-11-20T02:05:00Z", "payload": {"id": rb_sid, "history_base": {"thread_id": rb_sid, "end_ordinal_exclusive": 1}}}, {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SURVIVING_OPENING_PROMPT"}]}}])
        listed = mod.list_sessions(agents=["codex"], days=14, home=self.home, now=self.now)
        rb_item = next(s for s in listed["sessions"] if s["session_id"] == rb_sid)
        self.assertEqual(rb_item["preview"], "SURVIVING_OPENING_PROMPT")

        # 2. 3-segment session where trailing 2 segments have only metadata: preview still shows all 6 turns from seg1
        meta_sid = "73737373-aaaa-7373-8373-737373737373"
        m_r2 = "74747474-bbbb-7474-8474-747474747474"
        m_r3 = "75757575-cccc-7575-8575-757575757575"
        m1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{meta_sid}.jsonl"
        m2 = self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{meta_sid}_{m_r2}.jsonl"
        m3 = self.home / ".codex/sessions/2026/11/22" / f"rollout-2026-11-22T10-00-00-{meta_sid}_{m_r3}.jsonl"
        m1_recs = [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": meta_sid}}]
        for i in range(1, 7):
            m1_recs.append({"ordinal": i, "type": "response_item", "payload": {"type": "message", "role": "user" if i % 2 else "assistant", "content": [{"type": "input_text" if i % 2 else "output_text", "text": f"SEG1_TURN_{i}"}]}})
        write_jsonl(m1, m1_recs)
        write_jsonl(m2, [{"ordinal": 7, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": meta_sid, "history_base": {"thread_id": meta_sid, "end_ordinal_exclusive": 7}}}])
        write_jsonl(m3, [{"ordinal": 8, "type": "session_meta", "timestamp": "2026-11-22T02:00:00Z", "payload": {"id": meta_sid, "history_base": {"thread_id": m_r2, "end_ordinal_exclusive": 8}}}])
        prev_meta = mod.render_preview(kind="disk", agent="codex", session_id=meta_sid, home=self.home)
        for i in range(1, 7):
            self.assertIn(f"SEG1_TURN_{i}", prev_meta)

        # 3. Single huge file (12,000 middle tool-call lines) uses bounded head/tail without full timeline parse
        big_sid = "76767676-aaaa-7676-8676-767676767676"
        big_p = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{big_sid}.jsonl"
        big_p.parent.mkdir(parents=True, exist_ok=True)
        with big_p.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": big_sid}}) + "\n")
            for i in range(1, 4):
                fh.write(json.dumps({"ordinal": i, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"BIG_HEAD_{i}"}]}}) + "\n")
            filler = json.dumps({"ordinal": 10, "type": "response_item", "payload": {"type": "function_call", "name": "noop", "arguments": "X" * 80}}) + "\n"
            for _ in range(12_000):
                fh.write(filler)
            for i in range(1, 6):
                fh.write(json.dumps({"ordinal": 20000 + i, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"BIG_TAIL_{i}"}]}}) + "\n")

        with mock.patch.object(mod, "_parse_timeline_events_with_stats", side_effect=AssertionError("must not full-scan large file")):
            prev_big = mod.render_preview(kind="disk", agent="codex", session_id=big_sid, home=self.home)
        self.assertIn("BIG_HEAD_1", prev_big)
        self.assertIn("BIG_TAIL_5", prev_big)

        # 4. find --limit 1 ranks active session A (hit in old seg1) ahead of stale session B
        a_sid = "77777777-cccc-7777-8777-777777777777"
        a_r2 = "78787878-dddd-7878-8878-787878787878"
        b_sid = "79797979-eeee-7979-8979-797979797979"
        a1 = self.home / ".codex/sessions/2026/11/10" / f"rollout-2026-11-10T10-00-00-{a_sid}.jsonl"
        a2 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T11-00-00-{a_sid}_{a_r2}.jsonl"
        b1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{b_sid}.jsonl"
        write_jsonl(a1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-10T02:00:00Z", "payload": {"id": a_sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RANK_NEEDLE_999"}]}}])
        write_jsonl(a2, [{"ordinal": 5, "type": "session_meta", "timestamp": "2026-11-23T03:00:00Z", "payload": {"id": a_sid}}])
        write_jsonl(b1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": b_sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RANK_NEEDLE_999"}]}}])
        os.utime(a1, (self.now - 10 * 86400, self.now - 10 * 86400))
        os.utime(a2, (self.now - 30, self.now - 30))
        os.utime(b1, (self.now - 3 * 86400, self.now - 3 * 86400))

        found_top = mod.find_sessions("RANK_NEEDLE_999", agents=["codex"], days=14, limit=1, home=self.home, now=self.now)
        self.assertEqual(found_top["count"], 1)
        self.assertEqual(found_top["hits"][0]["session_id"], a_sid)
        self.assertEqual(found_top["hits"][0]["path"], str(a1))

    def test_r2_p1_3_os_replace_same_path_caught_before_sqlite_and_during_open_stream(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock
        import codex_sessions

        sid_a = "81818181-aaaa-7181-8181-818181818181"
        sid_b = "82828282-bbbb-7282-8282-828282828282"
        p = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid_a}.jsonl"
        wrong = self.home / "staging" / f"rollout-2026-11-23T10-00-00-{sid_b}.jsonl"
        write_jsonl(p, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Original A"}]}}])
        write_jsonl(wrong, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_b}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "FOREIGN_B_CONTENT"}]}}])
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(p), int(self.now)))

        # 1. Atomic os.replace between static discovery and SQLite verification must NOT return B
        orig_query = codex_sessions.query_sqlite_rollout_paths_detailed

        def swap_before_sqlite(*args, **kwargs):
            if wrong.exists():
                os.replace(wrong, p)
            return orig_query(*args, **kwargs)

        with mock.patch.object(codex_sessions, "query_sqlite_rollout_paths_detailed", side_effect=swap_before_sqlite):
            with self.assertRaisesRegex(FileNotFoundError, "sqlite_rollout_sid_conflict"):
                mod.read_session(f"codex:{sid_a}", view="timeline", include_children=False, home=self.home)

        # 2. Atomic os.replace right before open-stream parse/export must ALSO reject B
        write_jsonl(p, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Original A"}]}}])
        write_jsonl(wrong, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_b}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "FOREIGN_B_CONTENT"}]}}])
        real_iter = mod.iter_raw_bytes_lines

        def swap_before_open(path: Path):
            if path == p and wrong.exists():
                os.replace(wrong, p)
            return real_iter(path)

        with mock.patch.object(mod, "iter_raw_bytes_lines", side_effect=swap_before_open):
            tl = mod.read_session(f"codex:{sid_a}", view="timeline", include_children=False, home=self.home)
        self.assertFalse(tl["complete"])
        self.assertTrue(any("source_sid_changed_during_read" in w for w in tl["warnings"]))
        self.assertEqual(tl["sources"], [])

    def test_r2_p1_4_fork_cutoff_truncation_midline_and_include_superseded_isolation(self) -> None:
        parent_sid = "83838383-aaaa-7383-8383-838383838383"
        fork_sid = "84848484-bbbb-7484-8484-848484848484"
        pp = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{parent_sid}.jsonl"
        fc = self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{fork_sid}.jsonl"
        lines = [
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": parent_sid}}) + "\n",
            json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SHARED_PREFIX"}]}}) + "\n",
            json.dumps({"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "PARENT_AFTER_FORK"}]}}) + "\n",
        ]
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text("".join(lines), encoding="utf-8")
        exact_cutoff = len((lines[0] + lines[1]).encode("utf-8"))
        write_jsonl(
            fc,
            [
                {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": fork_sid, "forked_from_id": parent_sid, "history_base": {"thread_id": parent_sid, "end_ordinal_exclusive": 2, "end_byte_offset": exact_cutoff}}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD_TURN"}]}},
            ],
        )

        # 1. --include-superseded on fork MUST NOT leak PARENT_AFTER_FORK
        sup = mod.read_session(f"codex:{fork_sid}", view="timeline", full=True, include_children=False, include_superseded=True, home=self.home)
        self.assertTrue(sup["complete"])
        self.assertEqual([ev["text"] for s in sup["sources"] for ev in s["events"]], ["SHARED_PREFIX", "CHILD_TURN"])

        # 2. Mid-line byte offset excludes straddling line and marks complete=False
        mid_cutoff = len(lines[0].encode("utf-8")) + 10
        write_jsonl(
            fc,
            [
                {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": fork_sid, "forked_from_id": parent_sid, "history_base": {"thread_id": parent_sid, "end_ordinal_exclusive": 2, "end_byte_offset": mid_cutoff}}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD_TURN"}]}},
            ],
        )
        mid = mod.read_session(f"codex:{fork_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(mid["complete"])
        self.assertTrue(any("history_base_byte_boundary_misaligned" in w for w in mid["warnings"]))
        self.assertEqual([ev["text"] for s in mid["sources"] for ev in s["events"]], ["CHILD_TURN"])

        # 3. Parent truncated at complete JSONL boundary shorter than exact_cutoff marks complete=False in timeline & export
        write_jsonl(
            fc,
            [
                {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": fork_sid, "forked_from_id": parent_sid, "history_base": {"thread_id": parent_sid, "end_ordinal_exclusive": 2, "end_byte_offset": exact_cutoff}}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD_TURN"}]}},
            ],
        )
        pp.write_text(lines[0], encoding="utf-8")
        trunc = mod.read_session(f"codex:{fork_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(trunc["complete"])
        self.assertTrue(any("history_base_parent_truncated" in w for w in trunc["warnings"]))
        exp = mod.read_session(f"codex:{fork_sid}", view="export", include_children=False, output_dir=str(self.home / "exp-trunc"), home=self.home)
        self.assertFalse(exp["complete"])
        self.assertFalse(exp["manifest"]["complete"])

    def test_r2_p1_5_child_continuations_sqlite_parent_children_and_3level_fork_dedup(self) -> None:
        from contextlib import closing
        import sqlite3

        # 1. Parent with child whose seg2 omits parent_thread_id + 3-level fork A -> B -> C dedup
        sid_a = "85858585-aaaa-7585-8585-858585858585"
        sid_b = "86868686-bbbb-7686-8686-868686868686"
        rid_b2 = "87878787-cccc-7787-8787-878787878787"
        sid_c = "88888888-dddd-7888-8888-888888888888"

        pa = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid_a}.jsonl"
        pb1 = self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{sid_b}.jsonl"
        pb2 = self.home / ".codex/sessions/2026/11/22" / f"rollout-2026-11-22T10-00-00-{sid_b}_{rid_b2}.jsonl"
        pc = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid_c}.jsonl"
        write_jsonl(pa, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "A_TURN"}]}}])
        write_jsonl(pb1, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_base": {"thread_id": sid_a, "end_ordinal_exclusive": 2, "end_byte_offset": pa.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "B1_TURN"}]}}])
        write_jsonl(pb2, [{"ordinal": 4, "type": "session_meta", "timestamp": "2026-11-22T02:00:00Z", "payload": {"id": sid_b, "history_base": {"thread_id": sid_b, "end_ordinal_exclusive": 4, "end_byte_offset": pb1.stat().st_size}}}, {"ordinal": 5, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "B2_CONTINUATION"}]}}])
        write_jsonl(pc, [{"ordinal": 6, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_c, "forked_from_id": sid_b, "history_base": {"thread_id": rid_b2, "end_ordinal_exclusive": 6, "end_byte_offset": pb2.stat().st_size}}}, {"ordinal": 7, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "C_GRANDCHILD"}]}}])

        res = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=True, home=self.home)
        self.assertTrue(res["complete"])
        self.assertEqual([ev["text"] for s in res["sources"] for ev in s["events"]], ["A_TURN", "B1_TURN", "B2_CONTINUATION", "C_GRANDCHILD"])
        # No source may declare itself as its own parent, and physical files are not duplicated
        self.assertEqual(len(res["sources"]), 4)
        for s in res["sources"]:
            self.assertNotEqual(s["session_id"], s["parent"])

        exp = mod.read_session(f"codex:{sid_a}", view="export", include_children=True, output_dir=str(self.home / "exp-3level"), home=self.home)
        self.assertEqual(len(exp["manifest"]["sources"]), 4)
        self.assertTrue(exp["manifest"]["sources"][0].get("inherited_ranges"))

        # 2. SQLite-only parent in future_threads/ still discovers child in sessions/
        p_only = "89898989-aaaa-7989-8989-898989898989"
        c_std = "90909090-bbbb-7090-8090-909090909090"
        pf = self.home / ".codex/future_threads" / f"rollout-2026-11-23T10-00-00-{p_only}.jsonl"
        cs = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-05-00-{c_std}.jsonl"
        write_jsonl(pf, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": p_only}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SQLITE_PARENT"}]}}])
        write_jsonl(cs, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:05:00Z", "payload": {"id": c_std, "source": {"subagent": {"thread_spawn": {"parent_thread_id": p_only}}}}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "STD_CHILD"}]}}])
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT OR REPLACE INTO threads VALUES (?, ?, ?)", (p_only, str(pf), int(self.now)))
        res_sq = mod.read_session(f"codex:{p_only}", view="timeline", full=True, include_children=True, home=self.home)
        self.assertEqual([ev["text"] for s in res_sq["sources"] for ev in s["events"]], ["SQLITE_PARENT", "STD_CHILD"])

    def test_r2_p1_6_mixed_local_filename_and_utc_meta_timestamps_order_correctly(self) -> None:
        sid = "91919191-aaaa-7191-8191-919191919191"
        r2 = "92929292-bbbb-7292-8292-929292929292"
        r3 = "93939393-cccc-7393-8393-939393939393"
        # Local UTC+8 filenames 10:00, 10:05, 10:06; UTC headers 02:00Z and 02:06Z; middle omits header timestamp
        s1 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        s2 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-05-00-{sid}_{r2}.jsonl"
        s3 = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-06-00-{sid}_{r3}.jsonl"
        write_jsonl(s1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "base"}]}}])
        write_jsonl(s2, [{"ordinal": 95, "type": "session_meta", "payload": {"id": sid}}, {"ordinal": 96, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "obsolete95"}]}}])
        write_jsonl(s3, [{"ordinal": 90, "type": "session_meta", "timestamp": "2026-11-23T02:06:00Z", "payload": {"id": sid}}, {"ordinal": 91, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "current90"}]}}])

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res["complete"])
        self.assertEqual([ev["text"] for s in res["sources"] for ev in s["events"]], ["base", "current90"])

    def test_r2_p1_7_and_p2_6_plain_over_sqlite_zst_archived_dedup_and_jsonl_symlink_to_zst(self) -> None:
        from contextlib import closing
        import sqlite3

        if not shutil.which("zstd"):
            self.skipTest("zstd is required")

        sid = "94949494-aaaa-7494-8494-949494949494"
        plain = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid}.jsonl"
        zst = Path(str(plain) + ".zst")
        old_recs = [
            {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid}},
            {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "OLD_TURN"}]}},
        ]
        write_zstd_jsonl(zst, old_recs)
        write_jsonl(plain, [*old_recs, {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "PLAIN_NEWER_TURN"}]}}])

        # SQLite points to existing .zst while newer plain .jsonl exists -> plain .jsonl MUST win
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(zst), int(self.now)))

        res = mod.read_session(f"codex:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res["complete"])
        self.assertFalse(res["sources"][0]["source_path"].endswith(".zst"))
        self.assertEqual([ev["text"] for s in res["sources"] for ev in s["events"]], ["OLD_TURN", "PLAIN_NEWER_TURN"])

        # Cross-directory plain (sessions/) vs archived .zst (archived_sessions/) dedupes to 1 segment
        arch_zst = self.home / ".codex/archived_sessions" / zst.name
        write_zstd_jsonl(arch_zst, old_recs)
        zst.unlink()
        listed = mod.list_sessions(agents=["codex"], scan_all=True, home=self.home)
        self.assertEqual(listed["sessions"][0]["segment_count"], 1)

        # Symlink named .jsonl pointing to .jsonl.zst is detected as zstd and readable
        sid_sym = "95959595-bbbb-7595-8595-959595959595"
        real_zst = self.home / ".codex/archived_sessions" / f"rollout-2026-11-23T11-00-00-{sid_sym}.jsonl.zst"
        write_zstd_jsonl(
            real_zst,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T03:00:00Z", "payload": {"id": sid_sym}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SYMLINK_ZST_TURN"}]}},
            ],
        )
        compat_link = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T11-00-00-{sid_sym}.jsonl"
        compat_link.symlink_to(real_zst)
        res_sym = mod.read_session(f"codex:{sid_sym}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res_sym["complete"])
        self.assertEqual([ev["text"] for s in res_sym["sources"] for ev in s["events"]], ["SYMLINK_ZST_TURN"])

        # Also test a standalone .jsonl symlink pointing to an out-of-tree .jsonl.zst (no archived_sessions copy)
        sid_sym2 = "95959595-cccc-7595-8595-959595959595"
        ext_zst = self.home / "external_store" / f"rollout-2026-11-23T11-05-00-{sid_sym2}.jsonl.zst"
        write_zstd_jsonl(
            ext_zst,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T03:05:00Z", "payload": {"id": sid_sym2}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "STANDALONE_SYMLINK_ZST"}]}},
            ],
        )
        solo_link = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T11-05-00-{sid_sym2}.jsonl"
        solo_link.symlink_to(ext_zst)
        res_solo = mod.read_session(f"codex:{sid_sym2}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(res_solo["complete"])
        self.assertEqual([ev["text"] for s in res_solo["sources"] for ev in s["events"]], ["STANDALONE_SYMLINK_ZST"])

    def test_r2_p2_2_to_p2_5_export_malformed_query_consistency_preview_and_scan_cost(self) -> None:
        from collections import Counter
        import io
        from contextlib import redirect_stderr
        from unittest import mock
        import codex_sessions

        # 1. Export flags malformed trailing line consistently with timeline
        sid_m = "96969696-aaaa-7696-8696-969696969696"
        pm = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{sid_m}.jsonl"
        pm.parent.mkdir(parents=True, exist_ok=True)
        pm.write_text(
            json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_m}}) + "\n"
            + json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "GOOD"}]}}) + "\n"
            + '{"unfinished":',
            encoding="utf-8",
        )
        exp_m = mod.read_session(f"codex:{sid_m}", view="export", include_children=False, output_dir=str(self.home / "exp-bad-tail"), home=self.home)
        self.assertFalse(exp_m["complete"])
        self.assertFalse(exp_m["manifest"]["complete"])
        self.assertTrue(any("malformed_record_lines" in w for w in exp_m["manifest"]["warnings"]))

        # 2. Non-standard filename works identically with and without --no-children
        sid_ns = "97979797-aaaa-7797-8797-979797979797"
        pns = self.home / ".codex/sessions/2026/11/23/custom_log_name.jsonl"
        write_jsonl(pns, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_ns}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "NONSTANDARD_TURN"}]}}])
        r_with = mod.read_session(f"codex:{sid_ns}", view="timeline", include_children=True, home=self.home)
        r_no = mod.read_session(f"codex:{sid_ns}", view="timeline", include_children=False, home=self.home)
        self.assertEqual(r_with["sources"][0]["events"][0]["text"], "NONSTANDARD_TURN")
        self.assertEqual(r_no["sources"][0]["events"][0]["text"], "NONSTANDARD_TURN")

        # 3. Rolled-back sole prompt -> list.preview is empty (not retracted prompt)
        sid_rb = "98989898-aaaa-7898-8898-989898989898"
        rb_rid = "99999999-bbbb-7999-8999-999999999999"
        rb1 = self.home / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid_rb}.jsonl"
        rb2 = self.home / ".codex/sessions/2026/11/21" / f"rollout-2026-11-21T10-00-00-{sid_rb}_{rb_rid}.jsonl"
        write_jsonl(rb1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid_rb}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RETRACTED_SOLE"}]}}])
        write_jsonl(rb2, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-21T02:00:00Z", "payload": {"id": sid_rb}}])
        listed_rb = mod.list_sessions(agents=["codex"], scan_all=True, home=self.home)
        self.assertEqual(next(s for s in listed_rb["sessions"] if s["session_id"] == sid_rb)["preview"], "")

        # 4. 5 MiB trailing metadata line -> render_preview still recovers last 5 turns
        sid_big = "a1a1a1a1-cccc-71a1-81a1-a1a1a1a1a1a1"
        pbig = self.home / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T12-00-00-{sid_big}.jsonl"
        with pbig.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T04:00:00Z", "payload": {"id": sid_big}}) + "\n")
            for i in range(1, 21):
                fh.write(json.dumps({"ordinal": i, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"MT_TURN_{i:02d}"}]}}) + "\n")
            fh.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "blob": "x" * (5 * 1024 * 1024)}}) + "\n")
        prev_big = mod.render_preview(kind="disk", agent="codex", session_id=sid_big, home=self.home)
        self.assertIn("MT_TURN_01", prev_big)
        self.assertIn("MT_TURN_20", prev_big)

        # 5. Legacy Kimi bare role record works in render_preview
        kimi_sid = "session_a2a2a2a2-aaaa-42a2-82a2-a2a2a2a2a2a2"
        kp = self.home / ".kimi-code/sessions" / kimi_sid / "wire.jsonl"
        write_jsonl(kp, [{"role": "user", "content": "KIMI_LEGACY_PREVIEW"}])
        prev_k = mod.render_preview(kind="disk", agent="kimi", session_id=kimi_sid, home=self.home)
        self.assertIn("KIMI_LEGACY_PREVIEW", prev_k)

        # 6. 10-stage fork does not trigger per-hop rglob storms, and lazy list --limit 1 opens <=2 headers
        fork_home = self.home / "scan-cost-home"
        ids = [f"b00000{i:02d}-aaaa-7000-8000-b000000000{i:02d}" for i in range(10)]
        prev_p = fork_home / ".codex/sessions/2026/11/01" / f"rollout-2026-11-01T10-00-00-{ids[0]}.jsonl"
        write_jsonl(prev_p, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T02:00:00Z", "payload": {"id": ids[0]}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ROOT"}]}}])
        for j in range(1, len(ids)):
            cur_p = fork_home / f".codex/sessions/2026/11/{j+1:02d}" / f"rollout-2026-11-{j+1:02d}T10-00-00-{ids[j]}.jsonl"
            write_jsonl(cur_p, [{"ordinal": j * 2, "type": "session_meta", "timestamp": f"2026-11-{j+1:02d}T02:00:00Z", "payload": {"id": ids[j], "forked_from_id": ids[j - 1], "history_base": {"thread_id": ids[j - 1], "end_ordinal_exclusive": j * 2, "end_byte_offset": prev_p.stat().st_size}}}, {"ordinal": j * 2 + 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"HOP_{j}"}]}}])
            prev_p = cur_p
        rglob_calls = Counter()
        real_rglob = Path.rglob

        def spy_rglob(path_self: Path, pat: str, *args, **kwargs):
            rglob_calls[str(path_self)] += 1
            return real_rglob(path_self, pat, *args, **kwargs)

        with mock.patch.object(Path, "rglob", spy_rglob):
            fork10 = mod.read_session(f"codex:{ids[-1]}", view="timeline", include_children=False, home=fork_home)
        self.assertTrue(fork10["complete"])
        self.assertEqual(len(fork10["sources"]), 10)
        self.assertLessEqual(rglob_calls[str(fork_home / ".codex/sessions")], 2)

        # 7. Compressed DSH preview uses bounded JSON parsing and produces zero stderr warnings
        if shutil.which("zstd"):
            dsh_sid = "c3c3c3c3-aaaa-43c3-83c3-c3c3c3c3c3c3"
            dz = self.home / ".dsh/sessions" / dsh_sid / "session.v4.jsonl.zstd"
            dsh_rows = [{"type": "session", "id": dsh_sid, "version": 4, "createdAt": 100}]
            dsh_rows.extend({"type": "assistant/message", "data": {"content": f"DSH_T_{i}"}} for i in range(2000))
            write_zstd_jsonl(dz, dsh_rows)
            err_buf = io.StringIO()
            with redirect_stderr(err_buf), mock.patch.object(mod.json, "loads", wraps=mod.json.loads) as jloads:
                prev_dsh = mod.render_preview(kind="disk", agent="dsh", session_id=dsh_sid, home=self.home)
            self.assertIn("DSH_T_1999", prev_dsh)
            self.assertLess(jloads.call_count, 300)
            self.assertNotIn("zstd decode failed", err_buf.getvalue())

    def test_r3_p1_fork_rollback_union_range_inherited_validation_and_missing_bounds(self) -> None:
        from contextlib import closing
        import sqlite3

        sid = "11111111-1111-7111-8111-111111111111"
        child_sid = "22222222-2222-7222-8222-222222222222"
        rid = "33333333-3333-7333-8333-333333333333"
        sdir = self.home / ".codex/sessions/2026/11/01"
        sdir.mkdir(parents=True, exist_ok=True)
        parent = sdir / f"rollout-2026-11-01T10-00-00-{sid}.jsonl"
        rows = [
            {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T02:00:00Z", "payload": {"id": sid}},
            {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SHARED"}]}},
            {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "FORK_OWNS_THIS"}]}},
            {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "AFTER_FORK"}]}},
        ]
        raw_lines = [(json.dumps(r) + "\n").encode("utf-8") for r in rows]
        parent.write_bytes(b"".join(raw_lines))
        b_after_1 = len(raw_lines[0]) + len(raw_lines[1])
        b_after_2 = b_after_1 + len(raw_lines[2])

        child = sdir / f"rollout-2026-11-01T10-05-00-{child_sid}.jsonl"
        write_jsonl(
            child,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-11-01T02:05:00Z",
                    "payload": {
                        "id": child_sid,
                        "forked_from_id": sid,
                        "history_base": {"thread_id": sid, "end_ordinal_exclusive": 3, "end_byte_offset": b_after_2},
                    },
                },
                {"ordinal": 4, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "DEEPER"}]}},
            ],
        )
        head = sdir / f"rollout-2026-11-01T10-10-00-{sid}_{rid}.jsonl"
        write_jsonl(
            head,
            [
                {
                    "ordinal": 2,
                    "type": "session_meta",
                    "timestamp": "2026-11-01T02:10:00Z",
                    "payload": {
                        "id": sid,
                        "history_base": {"thread_id": sid, "end_ordinal_exclusive": 2, "end_byte_offset": b_after_1},
                    },
                },
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "PARENT_POST_REVERT"}]}},
            ],
        )
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid, str(head), int(self.now)))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (child_sid, str(child), int(self.now)))

        # Aggregate parent read must preserve FORK_OWNS_THIS (union) while excluding AFTER_FORK
        agg = mod.read_session(f"codex:{sid}", view="timeline", full=True, home=self.home)
        self.assertTrue(agg["complete"])
        agg_texts = [ev["text"] for s in agg["sources"] for ev in s["events"]]
        self.assertEqual(agg_texts, ["SHARED", "FORK_OWNS_THIS", "PARENT_POST_REVERT", "DEEPER"])

        # Corrupt child inherited end_byte_offset past parent EOF: BOTH aggregate timeline & export must flag truncation
        write_jsonl(
            child,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-11-01T02:05:00Z",
                    "payload": {
                        "id": child_sid,
                        "forked_from_id": sid,
                        "history_base": {"thread_id": sid, "end_ordinal_exclusive": 3, "end_byte_offset": parent.stat().st_size + 1},
                    },
                },
                {"ordinal": 4, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "DEEPER"}]}},
            ],
        )
        agg_trunc = mod.read_session(f"codex:{sid}", view="timeline", full=True, home=self.home)
        self.assertFalse(agg_trunc["complete"])
        self.assertTrue(any("history_base_parent_truncated" in w for w in agg_trunc["warnings"]))
        exp_trunc = mod.read_session(f"codex:{sid}", view="export", output_dir=str(self.home / "exp-agg-trunc"), home=self.home)
        self.assertFalse(exp_trunc["complete"])
        self.assertTrue(any("history_base_parent_truncated" in w for w in exp_trunc["warnings"]))

        # history_base without ordinal or byte bounds must degrade with history_base_missing_bounds
        nb_sid = "44444444-4444-7444-8444-444444444444"
        nb_child = sdir / f"rollout-2026-11-01T10-15-00-{nb_sid}.jsonl"
        write_jsonl(
            nb_child,
            [
                {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-01T02:15:00Z", "payload": {"id": nb_sid, "history_base": {"thread_id": sid}}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "NB_CHILD"}]}},
            ],
        )
        nb_res = mod.read_session(f"codex:{nb_sid}", view="timeline", include_children=False, full=True, home=self.home)
        self.assertFalse(nb_res["complete"])
        self.assertTrue(any("history_base_missing_bounds" in w for w in nb_res["warnings"]))

    def test_r3_p1_open_stream_rejects_empty_and_missing_meta_os_replace(self) -> None:
        from unittest import mock

        sid = "55555555-aaaa-7555-8555-555555555555"
        for view in ("timeline", "export"):
            for variant in ("empty", "missing_meta"):
                h = self.home / f"rot-{view}-{variant}"
                p = h / ".codex/sessions/2026/11/01" / f"rollout-2026-11-01T10-00-00-{sid}.jsonl"
                write_jsonl(
                    p,
                    [
                        {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T02:00:00Z", "payload": {"id": sid}},
                        {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "GOOD"}]}},
                    ],
                )
                real_iter = mod.iter_raw_bytes_lines

                def rotated(path: Path, _p=p, _h=h, _v=variant):
                    lines_b = _p.read_bytes().splitlines(keepends=True)
                    stage = _h / "stage.jsonl"
                    stage.write_bytes(b"" if _v == "empty" else lines_b[1].replace(b"GOOD", b"UNCHECKED_RECORD"))
                    stage.replace(_p)
                    yield from real_iter(path)

                with mock.patch.object(mod, "iter_raw_bytes_lines", side_effect=rotated):
                    if view == "timeline":
                        res = mod.read_session(f"codex:{sid}", view="timeline", include_children=False, full=True, home=h)
                        self.assertFalse(res["complete"], f"{view}/{variant}")
                        self.assertTrue(any("source_sid_changed_during_read" in w for w in res["warnings"]))
                        self.assertEqual([e["text"] for s in res["sources"] for e in s["events"]], [])
                    else:
                        res = mod.read_session(f"codex:{sid}", view="export", include_children=False, output_dir=str(h / "exp"), home=h)
                        self.assertFalse(res["complete"], f"{view}/{variant}")
                        self.assertTrue(any("source_sid_changed_during_read" in w for w in res["warnings"]))
                        self.assertEqual(res["manifest"]["sources"], [])

    def test_r3_p1_opaque_cross_dir_no_children_parity_list_limit_and_dst_ordering(self) -> None:
        from unittest import mock

        # 1. Two distinct opaque session.jsonl files in different date dirs must both survive discovery
        h1 = self.home / "opaque-dirs"
        sid_a = "61616161-aaaa-7616-8616-616161616161"
        sid_b = "62626262-bbbb-7626-8626-626262626262"
        pa = h1 / ".codex/sessions/2026/11/01/session.jsonl"
        pb = h1 / ".codex/sessions/2026/11/02/session.jsonl"
        write_jsonl(pa, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ROW_A"}]}}])
        write_jsonl(pb, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-02T02:00:00Z", "payload": {"id": sid_b}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ROW_B"}]}}])
        listed = mod.list_sessions(["codex"], scan_all=True, home=h1)
        self.assertEqual({s["session_id"] for s in listed["sessions"]}, {sid_a, sid_b})
        if shutil.which("rg"):
            self.assertEqual(mod.find_sessions("ROW_B", ["codex"], scan_all=True, home=h1)["count"], 1)

        # 2. Misnamed double-UUID continuation: read == read --no-children, and list --limit 1 == --limit 20
        h2 = self.home / "alias-parity"
        rid_x = "63636363-cccc-7636-8636-636363636363"
        rid_y = "64646464-dddd-7646-8646-646464646464"
        y = h2 / ".codex/sessions/2026/11/01" / f"rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        x = h2 / ".codex/sessions/2026/11/02" / f"rollout-2026-11-02T10-00-00-{rid_x}_{rid_y}.jsonl"
        write_jsonl(y, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "first"}]}}])
        write_jsonl(x, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-02T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "second"}]}}])
        os.utime(y, (self.now, self.now))
        os.utime(x, (self.now - 5, self.now - 5))
        l1 = mod.list_sessions(["codex"], scan_all=True, limit=1, home=h2)
        l20 = mod.list_sessions(["codex"], scan_all=True, limit=20, home=h2)
        self.assertEqual(l1["scanned_scope"]["matched_sessions_in_window"], 1)
        self.assertEqual(l1["truncated"], False)
        self.assertEqual(l1["sessions"][0]["segment_count"], 2)
        self.assertEqual(l20["sessions"][0]["segment_count"], 2)
        r_all = mod.read_session(f"codex:{sid_a}", include_children=True, full=True, home=h2)
        r_no = mod.read_session(f"codex:{sid_a}", include_children=False, full=True, home=h2)
        self.assertEqual([e["text"] for s in r_all["sources"] for e in s["events"]], ["first", "second"])
        self.assertEqual([e["text"] for s in r_no["sources"] for e in s["events"]], ["first", "second"])

        # 3. DST transition across America/New_York fall-back + repeated fall-back hour ambiguity
        for tz in ("America/New_York", "Asia/Shanghai"):
            h_dst = self.home / f"dst-{tz.replace('/', '_')}"
            sdir = h_dst / ".codex/sessions/2026/11/02"
            write_jsonl(sdir / f"rollout-2026-10-20T10-00-00-{sid_a}.jsonl", [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-10-20T14:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "BASE"}]}}])
            write_jsonl(sdir / f"rollout-2026-10-21T10-00-00-{sid_a}_{rid_x}.jsonl", [{"ordinal": 50, "type": "session_meta", "timestamp": "2026-10-21T14:00:00Z", "payload": {"id": sid_a}}])
            write_jsonl(sdir / f"rollout-2026-11-02T10-05-00-{sid_a}_{rid_y}.jsonl", [{"ordinal": 95, "type": "session_meta", "timestamp": "2026-11-02T15:05:00Z", "payload": {"id": sid_a}}, {"ordinal": 96, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "OBSOLETE_95"}]}}])
            write_jsonl(sdir / f"rollout-2026-11-02T10-06-00-{sid_a}_{sid_b}.jsonl", [{"ordinal": 90, "type": "session_meta", "payload": {"id": sid_a}}, {"ordinal": 91, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CURRENT_90"}]}}])
            with mock.patch.dict(os.environ, {"TZ": tz}):
                res_dst = mod.read_session(f"codex:{sid_a}", include_children=False, full=True, home=h_dst)
            self.assertTrue(res_dst["complete"], tz)
            self.assertEqual([e["text"] for s in res_dst["sources"] for e in s["events"]], ["BASE", "CURRENT_90"])

        h_fold = self.home / "dst-fold"
        fdir = h_fold / ".codex/sessions/2026/11/01"
        write_jsonl(fdir / f"rollout-2026-11-01T01-30-00-{sid_a}.jsonl", [{"ordinal": 95, "type": "session_meta", "payload": {"id": sid_a}}])
        write_jsonl(fdir / f"rollout-2026-11-01T01-40-00-{sid_a}_{rid_x}.jsonl", [{"ordinal": 90, "type": "session_meta", "timestamp": "2026-11-01T05:40:00Z", "payload": {"id": sid_a}}])
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            res_fold = mod.read_session(f"codex:{sid_a}", include_children=False, full=True, home=h_fold)
        self.assertFalse(res_fold["complete"])
        self.assertTrue(any("ambiguous_timestamp_order" in w for w in res_fold["warnings"]))

    def test_r3_p2_compressed_tail_metadata_masked_zst_find_and_cold_fork_budget(self) -> None:
        from unittest import mock
        import codex_sessions

        # 1. Hot fork with known history_base + 40 unrelated cold suffixes must open 0 unrelated cold headers
        hf = self.home / "hot-fork-budget"
        p_sid = "71717171-aaaa-7717-8717-717171717171"
        c_sid = "72727272-bbbb-7727-8727-727272727272"
        cold_ts = self.now - 30 * 86400
        parent_p = hf / ".codex/sessions/2026/10/01" / f"rollout-2026-10-01T10-00-00-{p_sid}.jsonl"
        write_jsonl(parent_p, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-10-01T02:00:00Z", "payload": {"id": p_sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "parent"}]}}])
        os.utime(parent_p, (cold_ts, cold_ts))
        child_p = hf / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{c_sid}.jsonl"
        write_jsonl(child_p, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": c_sid, "forked_from_id": p_sid, "history_base": {"thread_id": p_sid, "end_ordinal_exclusive": 2, "end_byte_offset": parent_p.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hot fork"}]}}])
        for i in range(40):
            op = hf / ".codex/sessions/2026/10/02" / f"rollout-2026-10-02T10-00-{i:02d}-800000{i:02d}-aaaa-7000-8000-8000000000{i:02d}_900000{i:02d}-bbbb-7000-8000-9000000000{i:02d}.jsonl"
            write_jsonl(op, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-10-02T02:00:00Z", "payload": {"id": f"800000{i:02d}-aaaa-7000-8000-8000000000{i:02d}"}}])
            os.utime(op, (cold_ts, cold_ts))
        with mock.patch.object(codex_sessions, "read_rollout_meta_detailed", wraps=codex_sessions.read_rollout_meta_detailed) as spy:
            mod.list_sessions(["codex"], days=1, limit=1, home=hf, now=self.now)
        unrelated_reads = [c.args[0].resolve() for c in spy.call_args_list if c.args[0].resolve() not in {parent_p.resolve(), child_p.resolve()}]
        self.assertEqual(unrelated_reads, [])

        # 2. Compressed picker tail with 300 trailing metadata rows + masked zstd in find
        if shutil.which("zstd") and shutil.which("rg"):
            hz = self.home / "zst-picker-find"
            zsid = "73737373-cccc-7737-8737-737373737373"
            zp_raw = hz / ".codex/sessions/2026/11/23" / f"rollout-2026-11-23T10-00-00-{zsid}.jsonl"
            recs = [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": zsid}}]
            recs.extend({"ordinal": i, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"TURN_{i:02d}"}]}} for i in range(1, 23))
            recs.extend({"type": "event_msg", "payload": {"type": "token_count", "v": i}} for i in range(300))
            zp_zst = zp_raw.with_suffix(".jsonl.zst")
            write_zstd_jsonl(zp_zst, recs)
            prev = mod.render_preview(kind="disk", agent="codex", session_id=zsid, home=hz)
            self.assertIn("TURN_22", prev)

            # External .jsonl symlink to .jsonl.zst -> find returns hit mapped to public symlink path
            ext = hz / "external/moved.jsonl.zst"
            ext.parent.mkdir(parents=True, exist_ok=True)
            zp_zst.rename(ext)
            zp_raw.symlink_to(ext)
            found_sym = mod.find_sessions("TURN_22", ["codex"], scan_all=True, home=hz)
            self.assertEqual(found_sym["count"], 1)
            self.assertEqual(Path(found_sym["hits"][0]["path"]), zp_raw)

            # Plain-named .jsonl containing raw zstd magic bytes -> find still succeeds
            zp_raw.unlink()
            zp_raw.write_bytes(ext.read_bytes())
            found_magic = mod.find_sessions("TURN_22", ["codex"], scan_all=True, home=hz)
            self.assertEqual(found_magic["count"], 1)
            self.assertEqual(Path(found_magic["hits"][0]["path"]), zp_raw)

    def test_r4_spec_known_cold_predecessor_collisions_fork_bounds_and_pi_rotation(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock

        sid_a = "11111111-1111-7111-8111-111111111111"
        sid_b = "22222222-2222-7222-8222-222222222222"
        sid_c = "33333333-3333-7333-8333-333333333333"
        rid_c = "44444444-4444-7444-8444-444444444444"
        rid_d = "55555555-5555-7555-8555-555555555555"

        # 1. Spec P1-1: known cold renamed predecessor referenced via history_base is included in default list & find
        h1 = self.home / "r4-cold-known"
        cold_p = h1 / f".codex/sessions/1/rollout-2026-11-01T10-00-00-{sid_b}_{rid_c}.jsonl"
        write_jsonl(cold_p, [
            {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a}},
            {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "COLD_KNOWN_MARKER"}]}},
        ])
        old_ts = self.now - 90 * 86400
        os.utime(cold_p, (old_ts, old_ts))
        hot_p = h1 / f".codex/sessions/21/rollout-2026-11-21T10-00-00-{sid_a}_{rid_d}.jsonl"
        write_jsonl(hot_p, [
            {"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-21T10:00:00Z", "payload": {"id": sid_a, "history_base": {"thread_id": rid_c, "end_ordinal_exclusive": 2, "end_byte_offset": cold_p.stat().st_size}}},
            {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HOT_ROLLBACK"}]}},
        ])
        with closing(sqlite3.connect(h1 / ".codex/state_5.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(hot_p), int(self.now)))
        listed = mod.list_sessions(["codex"], days=14, home=h1, now=self.now)
        self.assertEqual(listed["sessions"][0]["segment_count"], 2)
        self.assertEqual(listed["sessions"][0]["preview"], "COLD_KNOWN_MARKER")
        if shutil.which("rg"):
            found = mod.find_sessions("COLD_KNOWN_MARKER", ["codex"], days=14, home=h1, now=self.now)
            self.assertEqual(found["count"], 1)
            self.assertEqual(found["hits"][0]["session_id"], sid_a)

        # 2. Spec P1-2: cross-dir canonical collision keeps both verified SIDs & fork rejects foreign parent SID
        h2 = self.home / "r4-crosscanonical"
        pa = h2 / f".codex/sessions/1/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        pb = h2 / f".codex/sessions/2/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        write_jsonl(pa, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "A_ORIG"}]}}])
        write_jsonl(pb, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_b}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "B_MISNAMED"}]}}])
        l2 = mod.list_sessions(["codex"], scan_all=True, home=h2)
        self.assertEqual({s["session_id"] for s in l2["sessions"]}, {sid_a, sid_b})
        if shutil.which("rg"):
            f2 = mod.find_sessions("B_MISNAMED", ["codex"], scan_all=True, home=h2)
            self.assertEqual([h["session_id"] for h in f2["hits"]], [sid_b])
        rb = mod.read_session(f"codex:{sid_b}", include_children=False, full=True, home=h2)
        self.assertTrue(rb["complete"])
        self.assertEqual([e["text"] for s in rb["sources"] for e in s["events"]], ["B_MISNAMED"])

        h2_fork = self.home / "r4-fork-foreign"
        pf = h2_fork / f".codex/sessions/1/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        write_jsonl(pf, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_c}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "UNRELATED_C"}]}}])
        pc = h2_fork / f".codex/sessions/2/rollout-2026-11-02T10-00-00-{sid_b}.jsonl"
        write_jsonl(pc, [{"ordinal": 2, "type": "session_meta", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_base": {"thread_id": sid_a, "end_ordinal_exclusive": 2, "end_byte_offset": pf.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD_ONLY"}]}}])
        rf = mod.read_session(f"codex:{sid_b}", full=True, home=h2_fork)
        self.assertFalse(rf["complete"])
        self.assertTrue(any("history_base_parent_sid_mismatch" in w for w in rf["warnings"]))
        self.assertEqual([e["text"] for s in rf["sources"] for e in s["events"]], ["CHILD_ONLY"])

        # 3. Spec P1-3: contradictory/unreachable history_base ordinal & byte bounds flagged even with --include-superseded
        h3 = self.home / "r4-bounds"
        base_p = h3 / f".codex/sessions/1/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        rows_base = [
            {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a}},
            {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "COMMON"}]}},
            {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD2"}]}},
            {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "OUTSIDE"}]}},
        ]
        write_jsonl(base_p, rows_base)
        lines_b = base_p.read_bytes().splitlines(True)
        eb2 = sum(len(x) for x in lines_b[:2])
        eb3 = sum(len(x) for x in lines_b[:3])
        eb_eof = sum(len(x) for x in lines_b)
        for idx_c, (bad_hb, expected_code) in enumerate(
            [
                ({"thread_id": sid_a, "end_ordinal_exclusive": 99, "end_byte_offset": eb_eof}, "history_base_ordinal_truncated"),
                ({"thread_id": sid_a, "end_ordinal_exclusive": 3, "end_byte_offset": eb2}, "history_base_bounds_mismatch"),
                ({"thread_id": sid_a, "end_ordinal_exclusive": 2, "end_byte_offset": eb3}, "history_base_bounds_mismatch"),
                ({"thread_id": sid_a, "end_ordinal_exclusive": 99}, "history_base_ordinal_truncated"),
                ({"thread_id": sid_a, "end_ordinal_exclusive": 2, "end_byte_offset": 99999}, "history_base_parent_truncated"),
            ]
        ):
            ch_p = h3 / f".codex/sessions/2/rollout-2026-11-02T10-00-00-{sid_b}.jsonl"
            write_jsonl(ch_p, [{"ordinal": 100, "type": "session_meta", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_base": bad_hb}}, {"ordinal": 101, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD"}]}}])
            for inc_sup in (False, True):
                res_b = mod.read_session(f"codex:{sid_b}", full=True, include_superseded=inc_sup, home=h3)
                self.assertFalse(res_b["complete"], (idx_c, inc_sup))
                self.assertTrue(any(expected_code in w for w in res_b["warnings"]), (idx_c, inc_sup, res_b["warnings"]))
            exp_b = mod.read_session(f"codex:{sid_b}", view="export", output_dir=str(h3 / f"exp-{idx_c}"), home=h3)
            self.assertFalse(exp_b["complete"], idx_c)
            self.assertTrue(any(expected_code in w for w in exp_b["warnings"]), (idx_c, exp_b["warnings"]))

        # 4. Spec P1-4: Pi headerless atomic rotation between discovery and planning is rejected in timeline & export
        for view in ("timeline", "export"):
            h4 = self.home / f"r4-pi-race-{view}"
            pi_file = h4 / f".pi/agent/sessions/--old--/{sid_a}_{rid_c}.jsonl"
            write_jsonl(pi_file, [
                {"type": "session", "id": sid_a, "cwd": str(h4), "timestamp": "2026-11-23T00:00:01Z"},
                {"type": "message", "id": "aa00bb11", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": "VERIFIED"}]}},
            ])
            real_rfj = mod.read_first_json
            seen_reads: list[int] = []

            def rotate_after_first(p: Path, *args, **kwargs):
                out = real_rfj(p, *args, **kwargs)
                if p == pi_file:
                    seen_reads.append(1)
                    if len(seen_reads) == 1:
                        stg = h4 / "staging.jsonl"
                        write_jsonl(stg, [{"type": "message", "id": "cc00dd11", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": "INJECTED_HEADERLESS"}]}}])
                        stg.replace(pi_file)
                return out

            with mock.patch.object(mod, "read_first_json", side_effect=rotate_after_first):
                res_pi = mod.read_session(f"pi:{sid_a}", view=view, full=True, include_children=False, home=h4, output_dir=str(h4 / "out"))
            self.assertEqual(len(seen_reads), 1, view)
            self.assertFalse(res_pi["complete"], view)
            self.assertTrue(any("source_sid_changed_during_read" in w for w in res_pi["warnings"]), view)
            if view == "timeline":
                self.assertEqual([e["text"] for s in res_pi["sources"] for e in s["events"]], [])
            else:
                self.assertEqual(res_pi["manifest"]["sources"], [])

    def test_r4_spec_reprune_dst_superseded_export_regex_parity_dsh_escape_and_zero_index_budgets(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock
        import codex_sessions

        sid_a = "11111111-1111-7111-8111-111111111111"
        sid_b = "22222222-2222-7222-8222-222222222222"
        rid_c = "33333333-3333-7333-8333-333333333333"

        # 1. Spec P2-5: split hot rough group re-prunes cold B out of --days 1
        h_split = self.home / "r4-split-prune"
        p_hot = h_split / f".codex/sessions/2026/11/23/rollout-2026-11-23T10-00-00-{sid_a}.jsonl"
        p_cold = h_split / f".codex/sessions/2026/08/25/rollout-2026-08-25T10-00-00-{sid_a}_{rid_c}.jsonl"
        write_jsonl(p_hot, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HOT_A"}]}}])
        write_jsonl(p_cold, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-08-25T02:00:00Z", "payload": {"id": sid_b}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "COLD_SPLIT_B"}]}}])
        old_ts = self.now - 90 * 86400
        os.utime(p_cold, (old_ts, old_ts))
        l1 = mod.list_sessions(["codex"], days=1, limit=1, home=h_split, now=self.now)
        self.assertFalse(l1["truncated"])
        self.assertEqual(l1["scanned_scope"]["matched_sessions_in_window"], 1)
        self.assertEqual(l1["scanned_scope"]["skipped_cold_sessions"], 1)
        if shutil.which("rg"):
            f_split = mod.find_sessions("COLD_SPLIT_B", ["codex"], days=1, home=h_split, now=self.now)
            self.assertEqual(f_split["count"], 0)

        # 2. Spec P2-6: DST fall-back ambiguity detected under Asia/Shanghai and with an undated sibling
        h_dst = self.home / "r4-dst-cross-tz"
        write_jsonl(h_dst / f".codex/sessions/2026/11/01/rollout-2026-11-01T01-30-00-{sid_a}.jsonl", [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T05:30:00Z", "payload": {"id": sid_a}}])
        write_jsonl(h_dst / f".codex/sessions/2026/11/01/rollout-2026-11-01T01-15-00-{sid_a}_{rid_c}.jsonl", [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}])
        write_jsonl(h_dst / ".codex/sessions/2026/11/01/undated_legacy.jsonl", [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}])
        for tz in ("America/New_York", "Asia/Shanghai"):
            with mock.patch.dict(os.environ, {"TZ": tz}):
                res_dst = mod.read_session(f"codex:{sid_a}", include_children=False, home=h_dst)
            self.assertFalse(res_dst["complete"], tz)
            self.assertTrue(any("ambiguous_timestamp_order" in w for w in res_dst["warnings"]), tz)

        # 3. Spec P2-7: superseded parent export marks abandoned half attachments within_effective_range=False
        h_sup = self.home / "r4-sup-attach"
        img = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        ps1 = h_sup / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        write_jsonl(ps1, [
            {"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a}},
            {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "KEEP"}, {"type": "input_image", "image_url": img}]}},
            {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "DROP"}, {"type": "input_image", "image_url": img}]}},
        ])
        eb_keep = sum(len(x) for x in ps1.read_bytes().splitlines(True)[:2])
        ps2 = h_sup / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_a}_{rid_c}.jsonl"
        write_jsonl(ps2, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "REWIND"}]}}])
        pch = h_sup / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-05-00-{sid_b}.jsonl"
        write_jsonl(pch, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-02T10:05:00Z", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_base": {"thread_id": sid_a, "end_ordinal_exclusive": 2, "end_byte_offset": eb_keep}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD"}]}}])
        with closing(sqlite3.connect(h_sup / ".codex/state_5.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(ps2), int(self.now)))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_b, str(pch), int(self.now)))
        exp_a = mod.read_session(f"codex:{sid_a}", view="export", output_dir=str(h_sup / "out_a"), home=h_sup)
        src_ps1 = next(s for s in exp_a["manifest"]["sources"] if s["source"]["path"] == str(ps1))
        self.assertEqual([(a["line"], a.get("within_effective_range")) for a in src_ps1["attachments"]], [(2, True), (3, False)])

        # 4. Spec P2-8, P2-9, P2-10: masked zstd rg regex parity, escaped DSH preview, and zero-index budgets
        if shutil.which("zstd") and shutil.which("rg"):
            h_rx = self.home / "r4-masked-rg"
            p_rx = h_rx / f".codex/sessions/2026/11/23/rollout-2026-11-23T10-00-00-{sid_a}.jsonl"
            write_zstd_jsonl(p_rx, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CARGO-37"}]}}])
            for pat in (r"CARGO-[[:digit:]]+", r"CARGO-\p{Nd}+", r"CARGO-\d+"):
                q = mod.find_sessions(pat, ["codex"], scan_all=True, home=h_rx)
                self.assertEqual(q["count"], 1, pat)

            h_dsh = self.home / "r4-dsh-escape"
            dsh_z = h_dsh / f".dsh/sessions/{sid_a}/session.v4.jsonl.zstd"
            dsh_z.parent.mkdir(parents=True, exist_ok=True)
            dsh_rows = [{"type": "session", "id": sid_a, "version": 4, "createdAt": 100}] + [
                {"type": "assistant/message", "data": {"content": f"REAL_TURN_{i:02d}"}} for i in range(1, 23)
            ]
            dsh_raw = b"".join((json.dumps(r).replace("/", r"\/") + "\n").encode("utf-8") for r in dsh_rows)
            dsh_z.write_bytes(subprocess.check_output([codex_sessions.zstd_binary(), "-cq"], input=dsh_raw))
            prev = mod.render_preview(kind="disk", agent="dsh", session_id=sid_a, home=h_dsh, environment={"HOME": str(h_dsh)})
            self.assertIn("REAL_TURN_22", prev)

            # 12 cold plain/archive mirrors + 1 hot session -> 0 cold header reads & 0 zstd spawns
            h_cold = self.home / "r4-cold-mirrors"
            cold_t = self.now - 30 * 86400
            for i in range(12):
                s = f"555500{i:02d}-5555-7555-8555-5555555500{i:02d}"
                pp = h_cold / f".codex/sessions/2026/10/01/rollout-2026-10-01T10-00-{i:02d}-{s}.jsonl"
                pa_z = h_cold / f".codex/archived_sessions/rollout-2026-10-01T10-00-{i:02d}-{s}.jsonl.zst"
                write_jsonl(pp, [{"ordinal": 0, "type": "session_meta", "payload": {"id": s}}])
                write_zstd_jsonl(pa_z, [{"ordinal": 0, "type": "session_meta", "payload": {"id": s}}])
                os.utime(pp, (cold_t, cold_t))
                os.utime(pa_z, (cold_t, cold_t))
            hp = h_cold / f".codex/sessions/2026/11/23/rollout-2026-11-23T10-00-00-{sid_a}.jsonl"
            write_jsonl(hp, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HOT_ONLY"}]}}])
            with (
                mock.patch.object(codex_sessions, "read_rollout_meta_detailed", wraps=codex_sessions.read_rollout_meta_detailed) as spy_m,
                mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spy_p,
            ):
                lr = mod.list_sessions(["codex"], days=1, limit=5, home=h_cold, now=self.now)
            self.assertEqual(lr["scanned_scope"]["matched_sessions_in_window"], 1)
            self.assertEqual(lr["scanned_scope"]["skipped_cold_sessions"], 12)
            self.assertEqual(spy_m.call_count, 0)
            self.assertEqual([c for c in spy_p.call_args_list if c.args and Path(c.args[0][0]).name == "zstd"], [])

            # Anchored read --no-children with 25 unrelated cold double-UUID .zst files -> 0 zstd spawns
            h_anch = self.home / "r4-anchored-budget"
            p_base = h_anch / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
            write_jsonl(p_base, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "BASE"}]}}])
            p_head = h_anch / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_a}_{rid_c}.jsonl"
            write_jsonl(p_head, [{"ordinal": 2, "type": "session_meta", "payload": {"id": sid_a, "history_base": {"thread_id": sid_a, "end_ordinal_exclusive": 2, "end_byte_offset": p_base.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HEAD"}]}}])
            with closing(sqlite3.connect(h_anch / ".codex/state_5.sqlite")) as conn, conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(p_head), int(self.now)))
            for i in range(25):
                s = f"666600{i:02d}-6666-7666-8666-6666666600{i:02d}"
                r = f"777700{i:02d}-7777-7777-8777-7777777700{i:02d}"
                pz = h_anch / f".codex/sessions/2026/10/02/rollout-2026-10-02T10-00-{i:02d}-{s}_{r}.jsonl.zst"
                write_zstd_jsonl(pz, [{"ordinal": 0, "type": "session_meta", "payload": {"id": s}}])
                os.utime(pz, (cold_t, cold_t))
            with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spy_p:
                ra = mod.read_session(f"codex:{sid_a}", include_children=False, full=True, home=h_anch)
            self.assertTrue(ra["complete"])
            self.assertEqual([e["text"] for s in ra["sources"] for e in s["events"]], ["BASE", "HEAD"])
            self.assertEqual([c for c in spy_p.call_args_list if c.args and Path(c.args[0][0]).name == "zstd"], [])

    def test_r5_spec_grandparent_fork_rid_collision_cold_single_continuity_and_multi_db(self) -> None:
        from contextlib import closing
        import sqlite3

        sid_a = "00000001-aaaa-7bbb-8ccc-000000000001"
        sid_b = "00000002-aaaa-7bbb-8ccc-000000000002"
        sid_c = "00000003-aaaa-7bbb-8ccc-000000000003"
        rid_1 = "00000004-aaaa-7bbb-8ccc-000000000004"
        rid_2 = "00000005-aaaa-7bbb-8ccc-000000000005"
        other = "00000006-aaaa-7bbb-8ccc-000000000006"

        def seg(h: Path, s: str, r: str | None, day: int, start: int, labels: list[tuple[int, str]], *, hb=None, fork=None, fake=None, mode="paginated") -> Path:
            ts = f"2026-11-{day:02d}T12:30:00Z"
            p = h / f".codex/sessions/{day:02d}" / (f"rollout-2026-11-{day:02d}T12-30-00-{fake or s}" + (f"_{r}" if r else "") + ".jsonl")
            meta = {"id": s, "timestamp": ts, "cwd": "/review", "source": "cli"}
            if mode:
                meta["history_mode"] = mode
            if hb is not None:
                meta["history_base"] = hb
            if fork is not None:
                meta["forked_from_id"] = fork
            rows = [{"ordinal": start, "timestamp": ts, "type": "session_meta", "payload": meta}]
            for o, txt in labels:
                rows.append({"ordinal": o, "timestamp": ts, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": txt}]}})
            write_jsonl(p, rows)
            return p

        def mk_hb(p: Path, r: str, end: int) -> dict:
            eb = sum(len(l) for l in p.read_bytes().splitlines(True) if json.loads(l)["ordinal"] < end)
            return {"thread_id": r, "end_ordinal_exclusive": end, "end_byte_offset": eb}

        def set_db(h: Path, s: str, p: Path, ver: int = 5) -> None:
            with closing(sqlite3.connect(h / f".codex/state_{ver}.sqlite")) as con, con:
                con.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                con.execute("INSERT OR REPLACE INTO threads VALUES (?, ?, ?)", (s, str(p), int(self.now)))

        # 1. Valid 3-level (grandparent) fork A -> B -> C where C.forked_from_id == B and C.history_base.thread_id == A
        h_gf = self.home / "r5-grandparent"
        pa = seg(h_gf, sid_a, None, 1, 0, [(1, "INHERITED_A"), (2, "LATER_A")])
        pb = seg(h_gf, sid_b, None, 2, 3, [(4, "B_OWN")], hb=mk_hb(pa, sid_a, 3), fork=sid_a)
        pc = seg(h_gf, sid_c, None, 3, 2, [(3, "C_OWN")], hb=mk_hb(pa, sid_a, 2), fork=sid_b)
        for s, p in ((sid_a, pa), (sid_b, pb), (sid_c, pc)):
            set_db(h_gf, s, p)
        rgf = mod.read_session(f"codex:{sid_c}", include_children=False, full=True, home=h_gf)
        self.assertTrue(rgf["complete"], rgf["warnings"])
        self.assertEqual([e["text"] for s in rgf["sources"] for e in s["events"]], ["INHERITED_A", "C_OWN"])

        # 2. Same physical RID collision across two SIDs -> rollback picks own SID A, never B
        h_rid = self.home / "r5-rid-col"
        seg(h_rid, other, rid_1, 1, 0, [(1, "B_WRONG")])
        good = seg(h_rid, sid_a, rid_1, 2, 0, [(1, "A_RIGHT")])
        head = seg(h_rid, sid_a, rid_2, 3, 2, [(3, "A_LATER")], hb=mk_hb(good, rid_1, 2))
        set_db(h_rid, sid_a, head)
        rrid = mod.read_session(f"codex:{sid_a}", include_children=False, full=True, home=h_rid)
        self.assertTrue(rrid["complete"], rrid["warnings"])
        self.assertEqual([e["text"] for s in rrid["sources"] for e in s["events"]], ["A_RIGHT", "A_LATER"])

        # 3. Known canonical single-UUID cold predecessor (both fake-named cold & fake-named hot) found in default & --all
        for case_name, fake_cold, fake_hot, hb_rid in (
            ("cold-fake", other, None, other),
            ("hot-fake", None, other, sid_a),
        ):
            h_cs = self.home / f"r5-{case_name}"
            cold_p = seg(h_cs, sid_a, None, 1, 0, [(1, "COLD_SINGLE_HIT")], fake=fake_cold)
            old_t = self.now - 90 * 86400
            os.utime(cold_p, (old_t, old_t))
            hot_p = seg(h_cs, sid_a, rid_2, 23, 2, [(3, "HOT_TAIL")], fake=fake_hot, hb=mk_hb(cold_p, hb_rid, 2))
            set_db(h_cs, sid_a, hot_p)
            lc = mod.list_sessions(["codex"], days=1, home=h_cs, now=self.now)
            self.assertEqual(lc["sessions"][0]["segment_count"], 2, case_name)
            self.assertEqual(lc["scanned_scope"]["skipped_cold_sessions"], 0, case_name)
            if shutil.which("rg"):
                for scan_all in (False, True):
                    fc = mod.find_sessions("COLD_SINGLE_HIT", ["codex"], days=1, scan_all=scan_all, home=h_cs, now=self.now)
                    self.assertEqual([h["session_id"] for h in fc["hits"]], [sid_a], (case_name, scan_all))

        # 4. Paginated continuity: child start ordinal mismatch, parent ordinal hole, non-zero root, and valid 0/0
        h_cont = self.home / "r5-cont"
        p_c = seg(h_cont, sid_a, None, 1, 0, [(1, "KEEP"), (2, "OUT")])
        a_c = seg(h_cont, sid_b, None, 2, 9, [(10, "GAP")], hb=mk_hb(p_c, sid_a, 2), fork=sid_a)
        set_db(h_cont, sid_b, a_c)
        rc1 = mod.read_session(f"codex:{sid_b}", include_children=False, home=h_cont)
        self.assertFalse(rc1["complete"])
        self.assertTrue(any("history_base_start_ordinal_mismatch" in w for w in rc1["warnings"]))

        h_hole = self.home / "r5-hole"
        p_h = seg(h_hole, sid_a, None, 1, 0, [(1, "ONE"), (4, "FOUR"), (5, "FIVE")])
        a_h = seg(h_hole, sid_b, None, 2, 3, [(4, "C4")], hb=mk_hb(p_h, sid_a, 3), fork=sid_a)
        set_db(h_hole, sid_b, a_h)
        rc2 = mod.read_session(f"codex:{sid_b}", include_children=False, home=h_hole)
        self.assertFalse(rc2["complete"])
        self.assertTrue(any("history_base_ordinal_truncated" in w for w in rc2["warnings"]))

        h_nz = self.home / "r5-nzroot"
        p_nz = seg(h_nz, sid_a, rid_1, 1, 5, [(6, "MID")])
        a_nz = seg(h_nz, sid_a, rid_2, 2, 7, [(8, "END")], hb=mk_hb(p_nz, rid_1, 7))
        set_db(h_nz, sid_a, a_nz)
        rc3 = mod.read_session(f"codex:{sid_a}", include_children=False, home=h_nz)
        self.assertFalse(rc3["complete"])
        self.assertTrue(any("paginated_root_ordinal_nonzero" in w for w in rc3["warnings"]))

        h_zz = self.home / "r5-zz"
        p_zz = seg(h_zz, sid_a, None, 1, 0, [(1, "A1")])
        a_zz = seg(h_zz, sid_b, None, 2, 0, [(1, "C1")], hb=mk_hb(p_zz, sid_a, 0), fork=sid_a)
        set_db(h_zz, sid_b, a_zz)
        rc4 = mod.read_session(f"codex:{sid_b}", include_children=False, home=h_zz)
        self.assertTrue(rc4["complete"], rc4["warnings"])

        # 5. Upper DB foreign + lower DB valid -> read/export/list all use lower DB committed head + warn
        h_db = self.home / "r5-twodb"
        p_ok = seg(h_db, sid_a, None, 1, 0, [(1, "COMMITTED")])
        seg(h_db, sid_a, rid_1, 2, 0, [(1, "UNCOMMITTED")])
        p_for = seg(h_db, other, None, 3, 0, [(1, "FOREIGN")])
        set_db(h_db, sid_a, p_ok, ver=5)
        set_db(h_db, sid_a, p_for, ver=9)
        for inc in (True, False):
            rdb = mod.read_session(f"codex:{sid_a}", include_children=inc, full=True, home=h_db)
            self.assertFalse(rdb["complete"])
            self.assertTrue(any("sqlite_rollout_sid_conflict" in w for w in rdb["warnings"]))
            self.assertEqual([e["text"] for s in rdb["sources"] for e in s["events"]], ["COMMITTED"])
        ldb = mod.list_sessions(["codex"], scan_all=True, home=h_db)
        self.assertEqual(next(s for s in ldb["sessions"] if s["session_id"] == sid_a)["preview"], "COMMITTED")

        # 6. Ordinal-0 SQLite head + opaque no-ordinal legacy file -> read --no-children keeps legacy file
        h_mix = self.home / "r5-mixed"
        p_op = h_mix / ".codex/sessions/16/opaque.jsonl"
        write_jsonl(p_op, [{"type": "session_meta", "timestamp": "2026-11-16T10:00:00Z", "payload": {"id": sid_a, "timestamp": "2026-11-16T10:00:00Z"}}, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "LEGACY_KEEP"}]}}])
        q_res = seg(h_mix, sid_a, rid_1, 18, 0, [(1, "RESET")])
        set_db(h_mix, sid_a, q_res)
        rmix = mod.read_session(f"codex:{sid_a}", include_children=False, full=True, home=h_mix)
        self.assertFalse(rmix["complete"])
        self.assertEqual([e["text"] for s in rmix["sources"] for e in s["events"]], ["LEGACY_KEEP", "RESET"])

        # 7. Same-dir plain & compressed with different SIDs (and unverifiable plain twin)
        if shutil.which("zstd"):
            h_pair = self.home / "r5-samedir-pair"
            p_plain = h_pair / ".codex/sessions/one/session.jsonl"
            p_zst = h_pair / ".codex/sessions/one/session.jsonl.zst"
            write_jsonl(p_plain, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "PLAIN_A"}]}}])
            write_zstd_jsonl(p_zst, [{"ordinal": 0, "type": "session_meta", "payload": {"id": sid_b}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ZSTD_B"}]}}])
            set_db(h_pair, sid_b, p_zst, ver=8)
            lp = mod.list_sessions(["codex"], scan_all=True, home=h_pair)
            self.assertEqual({s["session_id"] for s in lp["sessions"]}, {sid_a, sid_b})
            p_plain.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}) + "\n", encoding="utf-8")
            rb = mod.read_session(f"codex:{sid_b}", include_children=False, full=True, home=h_pair)
            self.assertTrue(rb["complete"])
            self.assertEqual([e["text"] for s in rb["sources"] for e in s["events"]], ["ZSTD_B"])

    def test_r5_spec_two_fold_dst_iana_budget_ansi_dsh_and_batch_preview_db(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest import mock
        import uuid as _uuid
        import zoneinfo
        import codex_sessions

        sid_a = "11111111-1111-7111-8111-111111111111"
        r1 = "22222222-2222-7222-8222-222222222222"
        r2 = "33333333-3333-7333-8333-333333333333"
        r3 = "44444444-4444-7444-8444-444444444444"

        # 1. Two missing-UTC segments across NY fall-back fold warn under both America/New_York and Asia/Shanghai
        h_f = self.home / "r5-two-fold"
        fdir = h_f / ".codex/sessions/2026/11/01"
        write_jsonl(fdir / f"rollout-2026-11-01T00-00-00-{sid_a}.jsonl", [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T04:00:00Z", "payload": {"id": sid_a}}])
        write_jsonl(fdir / f"rollout-2026-11-01T01-20-00-{sid_a}_{r1}.jsonl", [{"ordinal": 95, "type": "session_meta", "payload": {"id": sid_a}}])
        write_jsonl(fdir / f"rollout-2026-11-01T01-30-00-{sid_a}_{r2}.jsonl", [{"ordinal": 90, "type": "session_meta", "payload": {"id": sid_a}}])
        write_jsonl(fdir / f"rollout-2026-11-01T02-50-00-{sid_a}_{r3}.jsonl", [{"ordinal": 150, "type": "session_meta", "timestamp": "2026-11-01T07:50:00Z", "payload": {"id": sid_a}}])
        for tz in ("America/New_York", "Asia/Shanghai"):
            with mock.patch.dict(os.environ, {"TZ": tz}):
                rf = mod.read_session(f"codex:{sid_a}", include_children=False, home=h_f)
            self.assertFalse(rf["complete"], tz)
            self.assertTrue(any("ambiguous_timestamp_order" in w for w in rf["warnings"]), tz)

        # 2. Reading 20 foreign-TZ sessions across 20 distinct hours enumerates IANA zones at most once per year
        h_tz = self.home / "r5-tz-budget"
        codex_sessions._iana_year_fold_table.cache_clear()
        for n in range(20):
            s = str(_uuid.uuid4())
            r = str(_uuid.uuid4())
            hh1 = f"{n:02d}"
            hh2 = f"{(n + 1) % 24:02d}"
            write_jsonl(h_tz / f".codex/sessions/2026/07/04/rollout-2026-07-04T{hh1}-00-00-{s}.jsonl", [{"ordinal": 0, "type": "session_meta", "timestamp": f"2026-07-04T{hh1}:00:00Z", "payload": {"id": s}}])
            write_jsonl(h_tz / f".codex/sessions/2026/07/04/rollout-2026-07-04T{hh2}-00-00-{s}_{r}.jsonl", [{"ordinal": 2, "type": "session_meta", "payload": {"id": s}}])
        with (
            mock.patch.dict(os.environ, {"TZ": "Asia/Shanghai"}),
            mock.patch.object(zoneinfo, "available_timezones", wraps=zoneinfo.available_timezones) as spy_tz,
        ):
            ltz = mod.list_sessions(["codex"], scan_all=True, limit=20, home=h_tz)
        self.assertEqual(ltz["count"], 20)
        self.assertLessEqual(spy_tz.call_count, 1)

        # 3. 140 ANSI-colored tool/result records (\u001b) do NOT evict real DSH turns in compressed preview
        if shutil.which("zstd"):
            h_ansi = self.home / "r5-ansi-dsh"
            dsh_z = h_ansi / f".dsh/sessions/{sid_a}/session.v4.jsonl.zstd"
            dsh_rows = [{"type": "session", "id": sid_a, "version": 4, "createdAt": 1000}]
            dsh_rows.extend({"type": "assistant/message", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": f"TURN_{i:02d}"}]}}} for i in range(1, 23))
            for i in range(140):
                dsh_rows.append({"type": "tool/result", "data": {"message": {"role": "tool", "content": [{"type": "text", "text": "\x1b[31mfile\x1b[0m"}]}}})
            write_zstd_jsonl(dsh_z, dsh_rows)
            prev = mod.render_preview(kind="disk", agent="dsh", session_id=sid_a, home=h_ansi, environment={"HOME": str(h_ansi)})
            self.assertIn("TURN_22", prev)
            self.assertNotIn("tail preview truncated", prev)

        # 4. Multi-segment list --limit 1 / 8 / 16 opens SQLite only ONCE (batched across cold-pull & preview)
        h_batch = self.home / "r5-batch-db"
        (h_batch / ".codex").mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(h_batch / ".codex/state_5.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            for j in range(16):
                s = str(_uuid.uuid4())
                r = str(_uuid.uuid4())
                p1 = h_batch / f".codex/sessions/2026/11/17/rollout-2026-11-17T10-{j:02d}-00-{s}.jsonl"
                p2 = h_batch / f".codex/sessions/2026/11/18/rollout-2026-11-18T10-{j:02d}-00-{s}_{r}.jsonl"
                write_jsonl(p1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-17T10:00:00Z", "payload": {"id": s}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SAMPLE"}]}}])
                write_jsonl(p2, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-18T10:00:00Z", "payload": {"id": s, "history_base": {"thread_id": s, "end_ordinal_exclusive": 2, "end_byte_offset": p1.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "SAMPLE2"}]}}])
                con.execute("INSERT INTO threads VALUES (?, ?, ?)", (s, str(p2), int(self.now)))
        cold_p = h_batch / f".codex/sessions/2026/08/01/rollout-2026-08-01T10-00-00-{r3}.jsonl"
        write_jsonl(cold_p, [{"ordinal": 0, "type": "session_meta", "payload": {"id": r3}}])
        old_t = self.now - 86 * 86400
        os.utime(cold_p, (old_t, old_t))
        for lim in (1, 8, 16):
            with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as spy_c:
                lb = mod.list_sessions(["codex"], days=14, limit=lim, home=h_batch, now=self.now)
            self.assertEqual(lb["count"], lim)
            self.assertEqual(spy_c.call_count, 1, f"limit={lim} opened SQLite {spy_c.call_count} times")

    def test_r6_whitelist_fork_revert_bounds_collisions_hops_archive_pi_and_linear_cost(self) -> None:
        from contextlib import closing
        import shutil
        import sqlite3
        import subprocess
        from unittest import mock
        import uuid as _uuid

        sid_a = "11111111-aaaa-7bbb-8ccc-000000000001"
        sid_b = "22222222-aaaa-7bbb-8ccc-000000000002"
        sid_c = "33333333-aaaa-7bbb-8ccc-000000000003"
        sid_d = "44444444-aaaa-7bbb-8ccc-000000000004"
        rid1 = "55555555-aaaa-7bbb-8ccc-000000000005"
        rid2 = "66666666-aaaa-7bbb-8ccc-000000000006"
        rid3 = "77777777-aaaa-7bbb-8ccc-000000000007"
        other_sid = "88888888-aaaa-7bbb-8ccc-000000000008"

        # 1. Spec #1: multi-level fork survives parent revert, rejects unreachable sibling RID
        #    and rejects bounds exceeding parent's inherited prefix.
        h_fork = self.home / "r6-fork"
        p_a1 = h_fork / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{sid_a}_{rid1}.jsonl"
        p_a2 = h_fork / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{sid_a}_{rid2}.jsonl"
        write_jsonl(p_a1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "A_T1"}]}}, {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "A_T2"}]}}])
        write_jsonl(p_a2, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "EVIL"}]}}])
        a1_lines = p_a1.read_bytes().splitlines(True)
        eb_a1_2 = len(a1_lines[0] + a1_lines[1])
        eb_a1_3 = len(a1_lines[0] + a1_lines[1] + a1_lines[2])
        p_b1 = h_fork / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_b}.jsonl"
        p_b_rev = h_fork / f".codex/sessions/2026/11/03/rollout-2026-11-03T10-00-00-{sid_b}_{rid3}.jsonl"
        write_jsonl(p_b1, [{"ordinal": 3, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": rid1, "end_ordinal_exclusive": 3, "end_byte_offset": eb_a1_3}}}])
        write_jsonl(p_b_rev, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-03T10:00:00Z", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": rid1, "end_ordinal_exclusive": 2, "end_byte_offset": eb_a1_2}}}])
        p_c_ok = h_fork / f".codex/sessions/2026/11/02/rollout-2026-11-02T11-00-00-{sid_c}.jsonl"
        write_jsonl(p_c_ok, [{"ordinal": 3, "type": "session_meta", "timestamp": "2026-11-02T11:00:00Z", "payload": {"id": sid_c, "forked_from_id": sid_b, "history_mode": "paginated", "history_base": {"thread_id": rid1, "end_ordinal_exclusive": 3, "end_byte_offset": eb_a1_3}}}, {"ordinal": 4, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "C_OWN"}]}}])
        with closing(sqlite3.connect(h_fork / ".codex/state_5.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_b, str(p_b_rev), int(self.now)))
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_c, str(p_c_ok), int(self.now)))
        res_c = mod.read_session(f"codex:{sid_c}", view="timeline", full=True, include_children=False, home=h_fork)
        self.assertTrue(res_c["complete"], res_c["warnings"])
        self.assertEqual([ev["text"] for s in res_c["sources"] for ev in s["events"]], ["A_T1", "A_T2", "C_OWN"])
        # Unreachable sibling RID2 is rejected
        p_c_bad = h_fork / f".codex/sessions/2026/11/02/rollout-2026-11-02T12-00-00-{sid_d}.jsonl"
        write_jsonl(p_c_bad, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-02T12:00:00Z", "payload": {"id": sid_d, "forked_from_id": sid_b, "history_mode": "paginated", "history_base": {"thread_id": rid2, "end_ordinal_exclusive": 2, "end_byte_offset": p_a2.stat().st_size}}}])
        res_bad = mod.read_session(f"codex:{sid_d}", view="timeline", full=True, include_children=False, home=h_fork)
        self.assertFalse(res_bad["complete"])
        self.assertTrue(any("history_base_parent_sid_mismatch" in w for w in res_bad["warnings"]))

        # 2. Spec #2: initial fork RID collision prefers parent over colliding same-SID rollout,
        #    and normal non-fork rollback rejects sole foreign-SID RID candidate.
        h_col = self.home / "r6-col"
        pa = h_col / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{sid_a}_{rid1}.jsonl"
        pw = h_col / f".codex/sessions/2026/11/03/rollout-2026-11-03T10-00-00-{sid_b}_{rid1}.jsonl"
        pb = h_col / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_b}.jsonl"
        write_jsonl(pa, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "TRUE_PARENT"}]}}])
        write_jsonl(pw, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-03T10:00:00Z", "payload": {"id": sid_b, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "WRONG_CHILD"}]}}])
        write_jsonl(pb, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_b, "forked_from_id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": rid1, "end_ordinal_exclusive": 2, "end_byte_offset": pa.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "B_OWN"}]}}])
        with closing(sqlite3.connect(h_col / ".codex/state_5.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_b, str(pb), int(self.now)))
        rb = mod.read_session(f"codex:{sid_b}", view="timeline", full=True, include_children=False, home=h_col)
        self.assertTrue(rb["complete"])
        self.assertEqual([ev["text"] for s in rb["sources"] for ev in s["events"]], ["TRUE_PARENT", "B_OWN"])

        h_nf = self.home / "r6-nonfork"
        pf = h_nf / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{other_sid}_{rid1}.jsonl"
        pc = h_nf / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_a}_{rid2}.jsonl"
        write_jsonl(pf, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": other_sid, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "FOREIGN_DROP"}]}}])
        write_jsonl(pc, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": rid1, "end_ordinal_exclusive": 2, "end_byte_offset": pf.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "OWN_KEEP"}]}}])
        rnf = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=False, home=h_nf)
        self.assertFalse(rnf["complete"])
        self.assertTrue(any("history_base_parent_sid_mismatch" in w for w in rnf["warnings"]))
        self.assertEqual([ev["text"] for s in rnf["sources"] for ev in s["events"]], ["OWN_KEEP"])

        # 3. Spec #3 + #4 + #5: 2-hop misnamed single-UUID predecessors under --all, interior ordinal
        #    hole (0,1,3,4), standalone non-zero paginated root, and double-UUID legacy under --no-children.
        h_hops = self.home / "r6-hops"
        hc1 = h_hops / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{other_sid}.jsonl"
        hc2 = h_hops / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{rid1}.jsonl"
        hc3 = h_hops / f".codex/sessions/2026/11/03/rollout-2026-11-03T10-00-00-{sid_a}_{rid2}.jsonl"
        write_jsonl(hc1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HOP_DEEP"}]}}])
        write_jsonl(hc2, [{"ordinal": 2, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": other_sid, "end_ordinal_exclusive": 2, "end_byte_offset": hc1.stat().st_size}}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HOP_MID"}]}}])
        write_jsonl(hc3, [{"ordinal": 4, "type": "session_meta", "timestamp": "2026-11-03T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": rid1, "end_ordinal_exclusive": 4, "end_byte_offset": hc2.stat().st_size}}}, {"ordinal": 5, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "HOP_HEAD"}]}}])
        l_hops = mod.list_sessions(["codex"], scan_all=True, home=h_hops)
        self.assertEqual([(s["session_id"], s["segment_count"]) for s in l_hops["sessions"]], [(sid_a, 3)])

        h_gap = self.home / "r6-gap"
        pg1 = h_gap / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{sid_a}.jsonl"
        pg2 = h_gap / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_a}_{rid1}.jsonl"
        write_jsonl(pg1, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "O1"}]}}, {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "O3"}]}}, {"ordinal": 4, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "O4"}]}}])
        write_jsonl(pg2, [{"ordinal": 5, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated", "history_base": {"thread_id": sid_a, "end_ordinal_exclusive": 5, "end_byte_offset": pg1.stat().st_size}}}])
        rgap = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=False, home=h_gap)
        self.assertFalse(rgap["complete"])
        self.assertTrue(any("history_base_ordinal_truncated" in w for w in rgap["warnings"]))

        h_nz = self.home / "r6-nz"
        pnz = h_nz / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_a}_{rid1}.jsonl"
        write_jsonl(pnz, [{"ordinal": 17, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}])
        rnz = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=False, home=h_nz)
        self.assertFalse(rnz["complete"])
        self.assertTrue(any("paginated_root_ordinal_nonzero" in w for w in rnz["warnings"]))

        h_leg = self.home / "r6-leg"
        pl1 = h_leg / f".codex/sessions/2026/11/01/rollout-2026-11-01T10-00-00-{other_sid}_{rid1}.jsonl"
        pl2 = h_leg / f".codex/sessions/2026/11/02/rollout-2026-11-02T10-00-00-{sid_a}_{rid2}.jsonl"
        write_jsonl(pl1, [{"type": "session_meta", "timestamp": "2026-11-01T10:00:00Z", "payload": {"id": sid_a}}, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "LEGACY_VERIFIED"}]}}])
        write_jsonl(pl2, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-02T10:00:00Z", "payload": {"id": sid_a, "history_mode": "paginated"}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "RESET"}]}}])
        with closing(sqlite3.connect(h_leg / ".codex/state_5.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(pl2), int(self.now)))
        rleg = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=False, home=h_leg)
        self.assertFalse(rleg["complete"])
        self.assertEqual([ev["text"] for s in rleg["sources"] for ev in s["events"]], ["LEGACY_VERIFIED", "RESET"])

        # 4. St-2b + St-7: single uncommitted visible segment uses lower-DB future_threads preview;
        #    foreign same-dir .zst twin does not mask genuine archived_sessions committed copy.
        h_p1 = self.home / "r6-single-preview"
        p_out = h_p1 / ".codex/future_threads/opaque.jsonl"
        p_un = h_p1 / f".codex/sessions/2026/11/23/rollout-2026-11-23T01-00-00-{sid_a}_{rid1}.jsonl"
        p_for = h_p1 / ".codex/future_threads/foreign.jsonl"
        write_jsonl(p_out, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T00:00:00Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CONTENT_COMMITTED"}]}}])
        write_jsonl(p_un, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T01:00:00Z", "payload": {"id": sid_a, "history_base": {"thread_id": sid_a, "end_ordinal_exclusive": 0, "end_byte_offset": 0}}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CONTENT_UNCOMMITTED"}]}}])
        write_jsonl(p_for, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T00:00:00Z", "payload": {"id": other_sid}}])
        with closing(sqlite3.connect(h_p1 / ".codex/state_8.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(p_out), int(self.now)))
        with closing(sqlite3.connect(h_p1 / ".codex/state_9.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(p_for), int(self.now)))
        l_p1 = mod.list_sessions(["codex"], scan_all=True, home=h_p1)
        self.assertEqual([s["preview"] for s in l_p1["sessions"] if s["session_id"] == sid_a], ["CONTENT_COMMITTED"])

        if shutil.which("zstd"):
            h_arc = self.home / "r6-archive-mask"
            stem = f"rollout-2026-11-23T02-02-02-{sid_a}"
            orig_missing = h_arc / ".codex/sessions/2026/11/23" / f"{stem}.jsonl"
            foreign_twin = h_arc / ".codex/sessions/2026/11/23" / f"{stem}.jsonl.zst"
            good_arc = h_arc / ".codex/archived_sessions" / f"{stem}.jsonl.zst"
            write_zstd_jsonl(good_arc, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:02:02Z", "payload": {"id": sid_a}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ARCHIVED_COMMITTED"}]}}])
            write_zstd_jsonl(foreign_twin, [{"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-23T02:02:02Z", "payload": {"id": other_sid}}, {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "FOREIGN_TWIN"}]}}])
            with closing(sqlite3.connect(h_arc / ".codex/state_9.sqlite")) as con, con:
                con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
                con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(orig_missing), int(self.now)))
            r_arc = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=False, home=h_arc)
            self.assertTrue(r_arc["complete"], r_arc["warnings"])
            self.assertEqual([ev["text"] for s in r_arc["sources"] for ev in s["events"]], ["ARCHIVED_COMMITTED"])

        # 5. St-5: Pi project .pi/settings.json discovery beats dormant global settings.json
        h_pi = self.home / "r6-pi-disc"
        proj = h_pi / "proj"
        rel_store = proj / "relstore"
        glob_store = h_pi / "globstore"
        pi_agent = h_pi / ".pi/agent"
        for d in (proj / ".pi", rel_store, glob_store, pi_agent):
            d.mkdir(parents=True, exist_ok=True)
        pi_fname = f"2026-11-23T09-01-27-117Z_{sid_a}.jsonl"
        write_jsonl(rel_store / pi_fname, [{"type": "session", "version": 3, "id": sid_a, "timestamp": "2026-11-23T09:01:27.117Z", "cwd": str(proj)}, {"type": "message", "id": "m1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": "PROJECT_IN_USE"}]}}])
        write_jsonl(glob_store / pi_fname, [{"type": "session", "version": 3, "id": sid_a, "timestamp": "2026-11-23T09:01:27.117Z", "cwd": str(proj)}, {"type": "message", "id": "m1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": "GLOBAL_DORMANT"}]}}])
        (proj / ".pi/settings.json").write_text(json.dumps({"sessionDir": "relstore"}), encoding="utf-8")
        (pi_agent / "settings.json").write_text(json.dumps({"sessionDir": str(glob_store)}), encoding="utf-8")
        prev_cwd = os.getcwd()
        os.chdir(proj)
        try:
            r_pi = mod.read_session(f"pi:{sid_a}", view="timeline", full=True, home=h_pi, environment={"HOME": str(h_pi), "PI_CODING_AGENT_DIR": str(pi_agent)})
            self.assertTrue(r_pi["complete"])
            self.assertEqual([ev["text"] for s in r_pi["sources"] for ev in s["events"]], ["PROJECT_IN_USE"])
        finally:
            os.chdir(prev_cwd)

        # 6. Extra P2: linear 48-segment chain stays O(N) for rollout_id metadata lookups
        h_lin = self.home / "r6-linear"
        last_rid = None
        last_sz = 0
        for idx in range(48):
            rid_i = str(_uuid.uuid4()) if idx else sid_a
            fp = h_lin / ".codex/sessions/2026/11/04" / (f"rollout-2026-11-04T00-{idx:02d}-00-{sid_a}" + (f"_{rid_i}" if idx else "") + ".jsonl")
            meta_p: dict[str, object] = {"id": sid_a, "history_mode": "paginated", "timestamp": f"2026-11-04T00:{idx:02d}:00Z"}
            if idx:
                meta_p["history_base"] = {"thread_id": last_rid, "end_ordinal_exclusive": 2 * idx, "end_byte_offset": last_sz}
            write_jsonl(fp, [{"ordinal": 2 * idx, "type": "session_meta", "timestamp": f"2026-11-04T00:{idx:02d}:00Z", "payload": meta_p}, {"ordinal": 2 * idx + 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"M_{idx}"}]}}])
            last_rid = rid_i
            last_sz = fp.stat().st_size
        with closing(sqlite3.connect(h_lin / ".codex/state_5.sqlite")) as con, con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", (sid_a, str(fp), int(self.now)))
        rid_gets = [0]
        orig_meta = mod.codex_sessions.read_rollout_meta_detailed

        class _MeteredDict(dict):
            def get(self, k, *a):
                if k == "rollout_id":
                    rid_gets[0] += 1
                return super().get(k, *a)

        def _metered(*a, **kw):
            m, e = orig_meta(*a, **kw)
            return (_MeteredDict(m) if m else m), e

        with mock.patch.object(mod.codex_sessions, "read_rollout_meta_detailed", _metered):
            r_lin = mod.read_session(f"codex:{sid_a}", view="timeline", full=True, include_children=False, home=h_lin)
        self.assertTrue(r_lin["complete"])
        self.assertEqual(len(r_lin["sources"]), 48)
        self.assertLess(rid_gets[0], 300)

    def test_inproc_zstd_parity_and_subprocess_fallback(self) -> None:
        from unittest import mock
        import codex_sessions

        if codex_sessions._stdlib_zstd is None:
            self.skipTest("Python 3.14+ stdlib compression.zstd required")
        cz = codex_sessions._stdlib_zstd

        h = self.home / "zstd-parity"
        sid_p = "88880001-aaaa-7888-8888-888800000001"
        sid_c = "88880002-aaaa-7888-8888-888800000002"
        p_parent = h / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-00-00-{sid_p}.jsonl.zst"
        p_child = h / ".codex/sessions/2026/11/20" / f"rollout-2026-11-20T10-05-00-{sid_c}.jsonl.zst"
        p_parent.parent.mkdir(parents=True, exist_ok=True)

        # Concatenated two-frame zstd parent + single-frame child
        row_p0 = json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:00:00Z", "payload": {"id": sid_p}}).encode() + b"\n"
        row_p1 = json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "PARENT_MULTI"}]}}).encode() + b"\n"
        p_parent.write_bytes(cz.compress(row_p0) + cz.compress(row_p1))
        row_c0 = json.dumps({"ordinal": 0, "type": "session_meta", "timestamp": "2026-11-20T02:05:00Z", "payload": {"id": sid_c, "forked_from_id": sid_p}}).encode() + b"\n"
        row_c1 = json.dumps({"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CHILD_FORK"}]}}).encode() + b"\n"
        p_child.write_bytes(cz.compress(row_c0 + row_c1))

        # 1. Default include_children=True read spawns 0 zstd subprocesses on Python 3.14+
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spy_p:
            res = mod.read_session(f"codex:{sid_p}", view="timeline", full=True, include_children=True, home=h)
        self.assertTrue(res["complete"], res["warnings"])
        self.assertEqual([e["text"] for s in res["sources"] for e in s["events"]], ["PARENT_MULTI", "CHILD_FORK"])
        self.assertEqual([c for c in spy_p.call_args_list if c.args and Path(c.args[0][0]).name == "zstd"], [])

        # 2. Edge-case files: valid empty frame, 0-byte file, corrupt body, trailing junk, oversized header
        p_valid_empty = h / "valid_empty.jsonl.zst"
        p_valid_empty.write_bytes(cz.compress(b""))
        p_zero = h / "zero.jsonl.zst"
        p_zero.write_bytes(b"")
        p_bad = h / "bad.jsonl.zst"
        p_bad.write_bytes(b"not-valid-zstd-stream")
        p_trail = h / "trail.jsonl.zst"
        p_trail.write_bytes(cz.compress(row_p0 + row_p1) + b"junkinvalid")
        p_huge = h / "huge.jsonl.zst"
        p_huge.write_bytes(cz.compress(b'{"type":"session_meta","payload":{"id":"x","pad":"' + b"A" * 200 + b'"}}\n'))

        modes = [("inproc", codex_sessions._stdlib_zstd)]
        if shutil.which("zstd"):
            modes.append(("fallback", None))

        for label, zmod in modes:
            with mock.patch.object(codex_sessions, "_stdlib_zstd", zmod):
                m_p, err_p = codex_sessions.read_rollout_meta_detailed(p_parent)
                self.assertIsNone(err_p, label)
                self.assertEqual(m_p["sid"], sid_p, label)
                self.assertEqual(list(codex_sessions.iter_rollout_bytes_lines(p_parent, strict=True)), [row_p0, row_p1], label)
                self.assertEqual(list(mod.iter_raw_bytes_lines(p_parent)), [row_p0, row_p1], label)
                self.assertEqual(len(list(mod.iter_head_lines(p_parent, max_lines=1))), 1, label)
                rev_all = list(codex_sessions.iter_rollout_records_reverse(p_parent))
                self.assertEqual([r["ordinal"] for r in rev_all], [1, 0], label)
                rev_cut = list(codex_sessions.iter_rollout_records_reverse(p_parent, max_bytes=len(row_p0)))
                self.assertEqual([r["ordinal"] for r in rev_cut], [0], label)

                # Valid empty zstd frame -> missing_meta
                self.assertEqual(codex_sessions.read_rollout_meta_detailed(p_valid_empty), (None, "missing_meta"), label)
                # Oversized header -> header_too_large
                self.assertEqual(codex_sessions.read_rollout_meta_detailed(p_huge, max_bytes=64), (None, "header_too_large"), label)
                # Corrupt / 0-byte / trailing-junk strict reads fail cleanly
                for bad_p in (p_zero, p_bad, p_trail):
                    with self.assertRaises(OSError, msg=f"{label}:{bad_p.name}"):
                        list(codex_sessions.iter_rollout_bytes_lines(bad_p, strict=True))
                    with self.assertRaises(RuntimeError, msg=f"{label}:{bad_p.name}"):
                        list(mod.iter_raw_bytes_lines(bad_p))
                if zmod is not None:
                    self.assertEqual(codex_sessions.read_rollout_meta_detailed(p_bad), (None, "io_error"))
                    self.assertEqual(codex_sessions.read_rollout_meta_detailed(p_zero), (None, "io_error"))

        # 3. zstd_binary cache honors PATH changes
        fake_bin_dir = h / "fake-bin"
        fake_bin_dir.mkdir(parents=True, exist_ok=True)
        fake_zstd = fake_bin_dir / "zstd"
        fake_zstd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_zstd.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(fake_bin_dir)}):
            self.assertEqual(Path(codex_sessions.zstd_binary()).resolve(), fake_zstd.resolve())

    def _seed_mcode_session(
        self,
        data_root: Path,
        sid: str,
        rel_dir: str,
        records: list[dict],
        *,
        workspace_dir: str = "/tmp/mcode-proj",
        project_workspace_dir: str | None = None,
        title: str = "",
        session_kind: str = "conversation",
        parent_session_id: str | None = None,
        archived: int = 0,
        updated_at_ms: int | None = None,
        write_sqlite: bool = True,
        write_manifest: bool = True,
        message_rows: list[tuple[str, str, str]] | None = None,
        age_days: float = 0.0,
    ) -> Path:
        from contextlib import closing
        import sqlite3

        sdir = data_root / "v2" / "sessions" / rel_dir
        jl = sdir / "messages.jsonl"
        write_jsonl(jl, records)
        ts = self.now - age_days * 86400
        os.utime(jl, (ts, ts))
        ms = updated_at_ms if updated_at_ms is not None else int(ts * 1000)

        if write_manifest:
            (sdir / "manifest.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "sessionId": sid,
                        "createdAtMs": ms,
                        "updatedAtMs": ms,
                        "source": "local-runtime",
                        "layout": "v2-final-dated-session",
                    }
                ),
                encoding="utf-8",
            )

        if write_sqlite:
            db = data_root / "v2" / "sqlite" / "runtime-state.sqlite"
            db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS local_runtime_sessions (
                        session_id TEXT PRIMARY KEY,
                        workspace_dir TEXT,
                        project_workspace_dir TEXT,
                        title TEXT,
                        created_at_ms INTEGER,
                        updated_at_ms INTEGER,
                        status TEXT,
                        archived INTEGER DEFAULT 0,
                        visibility TEXT DEFAULT 'visible',
                        session_kind TEXT DEFAULT 'conversation',
                        parent_session_id TEXT,
                        history_relative_dir TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS local_runtime_message_rows (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT,
                        msg_id TEXT,
                        role TEXT,
                        turn_id TEXT,
                        created_at_ms INTEGER,
                        data_json TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO local_runtime_sessions (
                        session_id, workspace_dir, project_workspace_dir, title,
                        created_at_ms, updated_at_ms, status, archived,
                        visibility, session_kind, parent_session_id, history_relative_dir
                    ) VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        workspace_dir,
                        project_workspace_dir or workspace_dir,
                        title,
                        ms,
                        ms,
                        archived,
                        "hidden" if session_kind in ("task", "peek") else "visible",
                        session_kind,
                        parent_session_id,
                        rel_dir,
                    ),
                )
                if message_rows:
                    for mid, role, msg_content in message_rows:
                        conn.execute(
                            """
                            INSERT INTO local_runtime_message_rows (
                                session_id, msg_id, role, turn_id, created_at_ms, data_json
                            ) VALUES (?, ?, ?, 'turn_1', ?, ?)
                            """,
                            (sid, mid, role, ms, json.dumps({"msg_content": msg_content})),
                        )
        return jl

    def test_mcode_discovery_utf16_slicing_subagents_fallbacks_and_env_overrides(self) -> None:
        from unittest import mock

        # 1. Alias normalization & session ref parsing
        self.assertIn("mcode", mod.ALL_AGENTS)
        self.assertEqual(mod.normalize_agents(["mcode", "minimax", "minimax-code", "m"]), ["mcode"])
        sid_main = "mvs_0c1471665c374c6a8bf9966c37b67e4f"
        sid_sub = "mvs_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        sid_peek = "mvs_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        for prefix in ("mcode", "minimax", "minimax-code", "m"):
            self.assertEqual(mod.parse_session_ref(f"{prefix}:{sid_main}"), (sid_main, "mcode"))

        # 2. UTF-16 canonicalTextRange slicing with surrogate pairs (emoji = 2 UTF-16 code units!)
        preamble = (
            "PTC is enabled for this turn. 🚀\n\n"
            "<system-reminder>\nInjected 🧭 context preamble\n</system-reminder>\n\n"
        )
        prompt = "Fix UTF-16 slicing 🎉 in mcode"
        full_user_text = preamble + prompt
        start_u16 = len(preamble.encode("utf-16-le")) // 2
        end_u16 = len(full_user_text.encode("utf-16-le")) // 2
        # Confirm Python char offset differs from UTF-16 code-unit offset
        self.assertNotEqual(start_u16, len(preamble))

        data_root = self.home / ".minimax"
        main_rel = "2026/12/07/03-04-09-233-session_main"
        self._seed_mcode_session(
            data_root,
            sid_main,
            main_rel,
            [
                {
                    "message_id": "msg-1",
                    "turn_id": "turn_1",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612527553,
                        "canonicalTextRange": {"startOffset": start_u16, "endOffset": end_u16},
                        "content": [{"type": "text", "text": full_user_text}],
                    },
                },
                {
                    "message_id": "msg-2",
                    "turn_id": "turn_1",
                    "message": {
                        "role": "custom",
                        "customType": "execution_budget_reminder",
                        "display": False,
                        "timestamp": 1796612528000,
                        "content": "<system-reminder>budget</system-reminder>",
                    },
                },
                {
                    "message_id": "msg-3",
                    "turn_id": "turn_1",
                    "message": {
                        "role": "assistant",
                        "timestamp": 1796612649455,
                        "content": [
                            {"type": "thinking", "thinking": "SECRET_INTERNAL_THINKING"},
                            {"type": "text", "text": "Checking MCODE_NEEDLE_ALPHA now."},
                            {"type": "toolCall", "id": "call_1", "name": "run_code", "arguments": {}},
                        ],
                    },
                },
                {
                    "message_id": "msg-4",
                    "turn_id": "turn_1",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "call_1",
                        "toolName": "run_code",
                        "isError": False,
                        "timestamp": 1796612664186,
                        "content": [{"type": "text", "text": "tool stdout"}],
                    },
                },
            ],
            title="Auto SQLite Title",
        )

        # Subagent (session_kind="task") + nested peek subagent
        self._seed_mcode_session(
            data_root,
            sid_sub,
            "2026/12/07/03-05-00-000-session_sub",
            [
                {
                    "message_id": "sub-1",
                    "turn_id": "turn_sub",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612700000,
                        "content": [{"type": "text", "text": "<system-reminder>noise</system-reminder>\nInspect subagent work"}],
                    },
                },
                {
                    "message_id": "sub-2",
                    "turn_id": "turn_sub",
                    "message": {
                        "role": "assistant",
                        "timestamp": 1796612701000,
                        "content": [{"type": "text", "text": "Subagent complete."}],
                    },
                },
            ],
            session_kind="task",
            parent_session_id=sid_main,
        )
        self._seed_mcode_session(
            data_root,
            sid_peek,
            "2026/12/07/03-06-00-000-session_peek",
            [
                {
                    "message_id": "pk-1",
                    "turn_id": "turn_pk",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612710000,
                        "content": [{"type": "text", "text": "Peek grandchild"}],
                    },
                }
            ],
            session_kind="peek",
            parent_session_id=sid_sub,
        )

        # 3. list_sessions excludes subagents & returns UTF-16 sliced user preview
        listed = mod.list_sessions(agents=["mcode"], home=self.home, now=self.now)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["sessions"][0]["session_id"], sid_main)
        self.assertEqual(listed["sessions"][0]["preview"], prompt)

        # 4. read_session timeline with children vs --no-children
        tl = mod.read_session(sid_main, agent="mcode", view="timeline", include_children=True, home=self.home)
        self.assertTrue(tl["complete"])
        self.assertEqual([s["session_id"] for s in tl["sources"]], [sid_main, sid_sub, sid_peek])
        self.assertEqual(tl["sources"][1]["parent"], sid_main)
        self.assertEqual(tl["sources"][2]["parent"], sid_sub)
        main_evs = tl["sources"][0]["events"]
        self.assertEqual([(e["kind"], e.get("text") or e.get("tool")) for e in main_evs], [
            ("user", prompt),
            ("assistant", "Checking MCODE_NEEDLE_ALPHA now."),
            ("tool_call", "run_code"),
        ])
        self.assertTrue(main_evs[0]["ts"])
        # Ensure thinking / custom / toolResult did not leak
        self.assertNotIn("SECRET_INTERNAL_THINKING", json.dumps(main_evs))
        self.assertNotIn("budget", json.dumps(main_evs))
        self.assertNotIn("tool stdout", json.dumps(main_evs))

        tl_no_child = mod.read_session(sid_main, agent="mcode", view="timeline", include_children=False, home=self.home)
        self.assertEqual([s["session_id"] for s in tl_no_child["sources"]], [sid_main])

        # 5. Export + render_preview
        export_dir = self.home / "mcode-export"
        exp = mod.read_session(f"mcode:{sid_main}", view="export", output_dir=str(export_dir), home=self.home)
        self.assertTrue(exp["complete"])
        self.assertEqual(len(exp["manifest"]["sources"]), 3)
        self.assertTrue((export_dir / "001-mcode.jsonl").is_file())

        prev = mod.render_preview(kind="disk", agent="mcode", session_id=sid_main, home=self.home)
        self.assertIn(prompt, prev)
        self.assertIn("Checking MCODE_NEEDLE_ALPHA now.", prev)
        self.assertNotIn("SECRET_INTERNAL_THINKING", prev)
        self.assertNotIn("<system-reminder>", prev)

        # 6. find_sessions via rg
        if shutil.which("rg"):
            found = mod.find_sessions("MCODE_NEEDLE_ALPHA", agents=["mcode"], home=self.home, now=self.now)
            self.assertEqual(found["count"], 1)
            self.assertEqual(found["hits"][0]["agent"], "mcode")
            self.assertEqual(found["hits"][0]["session_id"], sid_main)

        # 7. Fallbacks: out-of-bounds canonicalTextRange -> strip tags; empty user -> SQLite msg_content -> SQLite title
        sid_oob = "mvs_cccccccccccccccccccccccccccccccc"
        self._seed_mcode_session(
            data_root,
            sid_oob,
            "2026/12/07/03-07-00-000-session_oob",
            [
                {
                    "message_id": "oob-1",
                    "turn_id": "turn_oob",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612720000,
                        "canonicalTextRange": {"startOffset": 9999, "endOffset": 10050},
                        "content": [
                            {
                                "type": "text",
                                "text": "PTC is enabled for this turn.\n\n<system-reminder>skip</system-reminder>\nRecovered after OOB range",
                            }
                        ],
                    },
                }
            ],
        )
        sid_sql_msg = "mvs_dddddddddddddddddddddddddddddddd"
        self._seed_mcode_session(
            data_root,
            sid_sql_msg,
            "2026/12/07/03-08-00-000-session_sqlmsg",
            [
                {
                    "message_id": "sm-1",
                    "turn_id": "turn_sm",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612730000,
                        "content": [{"type": "text", "text": "<system-reminder>only noise</system-reminder>"}],
                    },
                }
            ],
            title="Fallback SQLite Title",
            message_rows=[("sm-1", "user", "Clean SQLite msg_content fallback")],
        )
        sid_sql_title = "mvs_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        self._seed_mcode_session(
            data_root,
            sid_sql_title,
            "2026/12/07/03-09-00-000-session_sqltitle",
            [
                {
                    "message_id": "st-1",
                    "turn_id": "turn_st",
                    "message": {
                        "role": "assistant",
                        "timestamp": 1796612740000,
                        "content": [{"type": "text", "text": "Assistant only"}],
                    },
                }
            ],
            title="Title Only Session",
        )
        listed_all = mod.list_sessions(agents=["mcode"], home=self.home, now=self.now)
        previews = {s["session_id"]: s["preview"] for s in listed_all["sessions"]}
        self.assertEqual(previews[sid_oob], "Recovered after OOB range")
        self.assertEqual(previews[sid_sql_msg], "Clean SQLite msg_content fallback")
        self.assertEqual(previews[sid_sql_title], "Title Only Session")

        # 8. Missing / corrupt SQLite fallback + base64url dir decode + env overrides (MINIMAX_DATA_DIR / MAVIS_DATA_DIR)
        custom_minimax = self.home / "custom-minimax"
        sid_fs = "mvs_1136da870cbc4049bb2474941d2e0fc6"
        b64_sid = base64.urlsafe_b64encode(sid_fs.encode("utf-8")).decode("ascii").rstrip("=")
        # Corrupt SQLite file and omit manifest.json to test both corrupt-DB resilience and base64url fallback!
        bad_db = custom_minimax / "v2" / "sqlite" / "runtime-state.sqlite"
        bad_db.parent.mkdir(parents=True, exist_ok=True)
        bad_db.write_bytes(b"not-a-valid-sqlite-database")
        self._seed_mcode_session(
            custom_minimax,
            sid_fs,
            f"2026/12/07/03-02-07-351-session_{b64_sid}",
            [
                {
                    "message_id": "fs-1",
                    "turn_id": "turn_fs",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612750000,
                        "content": [{"type": "text", "text": "Discovered without SQLite"}],
                    },
                }
            ],
            write_sqlite=False,
            write_manifest=False,
        )
        with mock.patch.dict(os.environ, {"MINIMAX_DATA_DIR": str(custom_minimax)}):
            res_env = mod.list_sessions(agents=["mcode"], home=self.home, now=self.now)
            self.assertEqual(res_env["count"], 1)
            self.assertEqual(res_env["sessions"][0]["session_id"], sid_fs)
            self.assertEqual(res_env["sessions"][0]["preview"], "Discovered without SQLite")

        custom_mavis = self.home / "custom-mavis"
        sid_mavis = "mvs_22222222222222222222222222222222"
        self._seed_mcode_session(
            custom_mavis,
            sid_mavis,
            "2026/12/07/04-00-00-000-session_mavis",
            [
                {
                    "message_id": "mv-1",
                    "turn_id": "turn_mv",
                    "message": {
                        "role": "user",
                        "timestamp": 1796612760000,
                        "content": [{"type": "text", "text": "Discovered via MAVIS_DATA_DIR"}],
                    },
                }
            ],
            write_sqlite=False,
            write_manifest=True,
        )
        with mock.patch.dict(os.environ, {"MAVIS_DATA_DIR": str(custom_mavis)}):
            res_mavis = mod.list_sessions(agents=["mcode"], home=self.home, now=self.now)
            self.assertEqual(res_mavis["count"], 1)
            self.assertEqual(res_mavis["sessions"][0]["session_id"], sid_mavis)
            self.assertEqual(res_mavis["sessions"][0]["preview"], "Discovered via MAVIS_DATA_DIR")

    def test_render_preview_columns_session_path_fast_path_and_resolve_session_cwd(self) -> None:
        from unittest import mock

        ws_codex = self.home / "ws-codex"
        ws_claude = self.home / "ws-claude"
        ws_dsh = self.home / "ws-dsh"
        ws_grok = self.home / "ws-grok"
        ws_pi = self.home / "ws-pi"
        ws_kimi = self.home / "ws-kimi"
        ws_agy = self.home / "ws-agy"
        ws_mcode = self.home / "ws-mcode"
        for ws in (ws_codex, ws_claude, ws_dsh, ws_grok, ws_pi, ws_kimi, ws_agy, ws_mcode):
            ws.mkdir(parents=True, exist_ok=True)

        # 1. Codex session_path fast-path + custom columns + NO_COLOR + cwd resolution
        codex_sid = "12121212-1212-7212-8212-121212121212"
        codex_file = self.home / ".codex/sessions/2026/12/07" / f"rollout-2026-12-07T10-00-00-{codex_sid}.jsonl"
        write_jsonl(
            codex_file,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-07T02:00:00Z",
                 "payload": {"id": codex_sid, "cwd": str(ws_codex)}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-07T02:00:01Z",
                 "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fast path check"}]}},
                {"ordinal": 2, "type": "response_item", "timestamp": "2026-12-07T02:00:02Z",
                 "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fast reply"}]}},
            ],
        )
        with mock.patch.object(mod, "resolve_session_sources", side_effect=AssertionError("must use fast path")):
            prev = mod.render_preview(
                kind="disk",
                agent="codex",
                session_id=codex_sid,
                home=self.home,
                columns=32,
                session_path=codex_file,
                subtitle="Closed · 5m ago",
                environment={"HOME": str(self.home), "NO_COLOR": "1"},
            )
        self.assertNotIn("\033[", prev)
        self.assertIn("─" * 32, prev)
        self.assertNotIn("─" * 33, prev)
        self.assertIn("Closed · 5m ago", prev)
        self.assertIn("SID: " + codex_sid, prev)
        self.assertIn("Fast path check", prev)
        self.assertIn("Fast reply", prev)
        # Backward-compatible default rule width stays 56 when columns is omitted.
        prev_default = mod.render_preview(
            kind="disk",
            agent="codex",
            session_id=codex_sid,
            home=self.home,
            session_path=codex_file,
            environment={"HOME": str(self.home), "NO_COLOR": "1"},
        )
        self.assertIn("─" * 56, prev_default)
        self.assertNotIn("─" * 57, prev_default)
        self.assertEqual(
            mod.resolve_session_cwd("codex", codex_sid, path=codex_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_codex),
        )

        # 2. Claude, dsh, grok, pi, kimi, antigravity, mcode cwd resolution (and IDE rejection)
        claude_sid = "23232323-2323-4323-8323-232323232323"
        claude_file = self.home / ".claude/projects/-ws" / f"{claude_sid}.jsonl"
        write_jsonl(claude_file, [
            {"type": "mode", "sessionId": claude_sid},
            {"type": "user", "sessionId": claude_sid, "cwd": str(ws_claude), "message": {"role": "user", "content": "hi"}},
        ])
        self.assertEqual(
            mod.resolve_session_cwd("claude", claude_sid, path=claude_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_claude),
        )

        dsh_sid = "34343434-3434-4434-8434-343434343434"
        dsh_file = self.home / ".dsh/sessions/ws" / dsh_sid / "session.v4.jsonl"
        write_jsonl(dsh_file, [{"type": "session", "id": dsh_sid, "cwd": str(ws_dsh)}])
        self.assertEqual(
            mod.resolve_session_cwd("dsh", dsh_sid, path=dsh_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_dsh),
        )

        grok_sid = "45454545-4545-4545-8545-454545454545"
        grok_file = self.home / ".grok/sessions/ws" / grok_sid / "updates.jsonl"
        write_jsonl(grok_file, [])
        (grok_file.parent / "summary.json").write_text(json.dumps({"info": {"cwd": str(ws_grok)}}), encoding="utf-8")
        self.assertEqual(
            mod.resolve_session_cwd("grok", grok_sid, path=grok_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_grok),
        )

        pi_sid = "56565656-5656-4656-8656-565656565656"
        pi_file = self.home / ".pi/agent/sessions/ws" / f"2026-12-07_{pi_sid}.jsonl"
        write_jsonl(pi_file, [{"type": "session", "id": pi_sid, "cwd": str(ws_pi)}])
        self.assertEqual(
            mod.resolve_session_cwd("pi", pi_sid, path=pi_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_pi),
        )

        kimi_sid = "session_67676767-6767-4767-8767-676767676767"
        kimi_dir = self.home / ".kimi-code/sessions/wd_1" / kimi_sid
        kimi_file = kimi_dir / "agents/main/wire.jsonl"
        write_jsonl(kimi_file, [])
        (kimi_dir / "state.json").write_text(json.dumps({"id": kimi_sid, "cwd": str(ws_kimi)}), encoding="utf-8")
        self.assertEqual(
            mod.resolve_session_cwd("kimi", kimi_sid, path=kimi_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_kimi),
        )

        agy_sid = "78787878-7878-4878-8878-787878787878"
        agy_cache = self.home / ".gemini/antigravity-cli/cache/conversation_metadata.json"
        agy_cache.parent.mkdir(parents=True, exist_ok=True)
        agy_cache.write_text(
            json.dumps({"conversations": {agy_sid: {"summary": {"WorkspaceURIs": [ws_agy.as_uri()]}}}}),
            encoding="utf-8",
        )
        self.assertEqual(
            mod.resolve_session_cwd("agy", agy_sid, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_agy),
        )
        self.assertIsNone(
            mod.resolve_session_cwd("agy", f"ide/{agy_sid}", home=self.home, environment={"HOME": str(self.home)})
        )

        mcode_sid = "mvs_89898989898989898989898989898989"
        mcode_root = self.home / ".minimax"
        mcode_file = self._seed_mcode_session(
            mcode_root,
            mcode_sid,
            "2026/12/07/05-00-00-000-session_cwdtest",
            [],
            workspace_dir=str(ws_mcode),
            write_sqlite=True,
        )
        self.assertEqual(
            mod.resolve_session_cwd("mcode", mcode_sid, path=mcode_file, home=self.home, environment={"HOME": str(self.home)}),
            str(ws_mcode),
        )

    def _seed_agy_db(self, sid: str, steps: list[tuple[int, int, int]], *, is_ide: bool = False) -> Path:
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
                conn.execute("INSERT INTO trajectory_meta (cascade_id) VALUES (?)", (sid,))
                conn.executemany("INSERT INTO steps (idx, step_type, status) VALUES (?, ?, ?)", steps)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        return db_path

    def test_agy_projection_timeline_export_preview_and_list_integration(self) -> None:
        from unittest import mock
        import live_sessions

        sid = "a903e2d2-1111-4903-8903-a903e2d20001"
        tpath = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        media_dir = tpath.parent / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        img_kept = media_dir / "kept.png"
        img_sup = media_dir / "superseded.png"
        img_kept.write_bytes(b"\x89PNG\r\n\x1a\nkept-image")
        img_sup.write_bytes(b"\x89PNG\r\n\x1a\nsuperseded-image")

        # Line 1: step 0 old prompt (will be replaced at Line 3!)
        # Line 2: step 1 old reply (will be replaced at Line 3!)
        # Line 3: step 0 replacement prompt (kept, with attachment)
        # Line 4: step 1 replacement reply (kept)
        # Line 5: step 2 CHECKPOINT (kept)
        # Line 6: step 3 rewound prompt (superseded by Line 8, with attachment)
        # Line 7: step 4 rewound reply + tool_call (superseded by Line 8)
        # Line 8: step 3 kept prompt (kept)
        # Line 9: step 4 kept reply (kept)
        records = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T08:00:00Z", "content": "<USER_REQUEST>REWOUND_FIRST_PROMPT</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:00:05Z", "content": "REWOUND_FIRST_REPLY"},
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T08:01:00Z", "content": "<USER_REQUEST>EFFECTIVE_FIRST_PROMPT</USER_REQUEST>", "media": [{"mime_type": "image/png", "uri": img_kept.as_uri()}]},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:01:05Z", "content": "EFFECTIVE_FIRST_REPLY"},
            {"step_index": 2, "type": "CHECKPOINT", "created_at": "2026-12-14T08:02:00Z", "content": "checkpoint"},
            {"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-14T08:03:00Z", "content": "<USER_REQUEST>REWOUND_SECOND_PROMPT</USER_REQUEST>", "media": [{"mime_type": "image/png", "uri": img_sup.as_uri()}]},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:03:05Z", "content": "REWOUND_SECOND_REPLY", "tool_calls": [{"name": "run_command"}]},
            {"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-14T08:04:00Z", "content": "<USER_REQUEST>EFFECTIVE_SECOND_PROMPT</USER_REQUEST>"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-14T08:04:10Z", "content": "EFFECTIVE_SECOND_REPLY"},
        ]
        write_jsonl(tpath, records)
        self._seed_agy_db(sid, [(0, 14, 3), (1, 15, 3), (2, 20, 3), (3, 14, 3), (4, 15, 3)])

        # 1. `read --view timeline` default: clean effective trunk, complete=True, superseded_records==4
        tl = mod.read_session(f"agy:{sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(tl["complete"])
        self.assertEqual(tl["warnings"], [])
        src = tl["sources"][0]
        self.assertEqual(src["superseded_records"], 4)
        self.assertEqual(src["projection"]["verification"], "verified")
        self.assertEqual(src["projection"]["effective_line_ranges"], [[3, 6], [8, 10]])
        texts = [e.get("text") for e in src["events"] if "text" in e]
        self.assertEqual(
            texts,
            [
                "EFFECTIVE_FIRST_PROMPT",
                "EFFECTIVE_FIRST_REPLY",
                "EFFECTIVE_SECOND_PROMPT",
                "EFFECTIVE_SECOND_REPLY",
            ],
        )

        # 2. `read --view timeline --include-superseded`: includes superseded records with `"superseded": True`
        tl_sup = mod.read_session(
            f"agy:{sid}",
            view="timeline",
            full=True,
            include_children=False,
            include_superseded=True,
            home=self.home,
        )
        self.assertTrue(tl_sup["complete"])
        sup_events = tl_sup["sources"][0]["events"]
        flagged_texts = [e["text"] for e in sup_events if e.get("superseded") and "text" in e]
        self.assertEqual(
            flagged_texts,
            [
                "REWOUND_FIRST_PROMPT",
                "REWOUND_FIRST_REPLY",
                "REWOUND_SECOND_PROMPT",
                "REWOUND_SECOND_REPLY",
            ],
        )
        # Tool call emitted from superseded PLANNER_RESPONSE is also annotated `"superseded": True`
        sup_tools = [e for e in sup_events if e.get("kind") == "tool_call"]
        self.assertEqual(len(sup_tools), 1)
        self.assertTrue(sup_tools[0].get("superseded"))
        eff_events = [e for e in sup_events if not e.get("superseded")]
        self.assertEqual(
            [e["text"] for e in eff_events],
            [
                "EFFECTIVE_FIRST_PROMPT",
                "EFFECTIVE_FIRST_REPLY",
                "EFFECTIVE_SECOND_PROMPT",
                "EFFECTIVE_SECOND_REPLY",
            ],
        )

        # 3. `read --view export`: raw bytes & SHA-256 unchanged, manifest annotates effective_line_ranges & attachments
        exp_dir = self.home / "export-agy-proj"
        exp = mod.read_session(
            f"agy:{sid}",
            view="export",
            include_children=False,
            output_dir=str(exp_dir),
            home=self.home,
        )
        self.assertTrue(exp["complete"])
        self.assertEqual(exp["warnings"], [])
        msrc = exp["manifest"]["sources"][0]
        raw_bytes = tpath.read_bytes()
        self.assertEqual(Path(msrc["exported"]).read_bytes(), raw_bytes)
        self.assertEqual(msrc["sha256"], hashlib.sha256(raw_bytes).hexdigest())
        self.assertEqual(msrc["effective_line_ranges"], [[3, 6], [8, 10]])
        self.assertEqual(msrc["superseded_records"], 4)
        self.assertEqual(msrc["verification"], "verified")
        att_by_line = {a["line"]: a for a in msrc["attachments"]}
        self.assertEqual(set(att_by_line.keys()), {3, 6})
        self.assertTrue(att_by_line[3]["within_effective_range"])
        self.assertFalse(att_by_line[6]["within_effective_range"])

        # 4. `list_sessions` / `extract_preview`: head-80 monotonic stack picks EFFECTIVE_FIRST_PROMPT
        listed = mod.list_sessions(agents=["agy"], days=14, home=self.home, now=self.now)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["sessions"][0]["preview"], "EFFECTIVE_FIRST_PROMPT")

        # 5. `render_preview` (both direct session_path and resolved): never leaks rewound head or D<L tail turns
        sid_prev = "a903e2d2-2222-4903-8903-a903e2d20002"
        tpath_prev = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid_prev
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        prev_recs: list[dict] = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>STALE_HEAD_PROMPT</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "STALE_HEAD_REPLY"},
        ]
        prev_steps: list[tuple[int, int, int]] = []
        # 6 effective pairs (12 turns > 10 so preview splits into head 3 + gap + tail 5)
        for i in range(6):
            u_idx = i * 2
            a_idx = u_idx + 1
            prev_recs.append({"step_index": u_idx, "type": "USER_INPUT", "content": f"<USER_REQUEST>KEEP_USER_{i}</USER_REQUEST>"})
            prev_recs.append({"step_index": a_idx, "type": "PLANNER_RESPONSE", "content": f"KEEP_ASST_{i}"})
            prev_steps.append((u_idx, 14, 3))
            prev_steps.append((a_idx, 15, 3))
        # Trailing rewound pair (steps 12..13 beyond DB max_idx=11)
        prev_recs.append({"step_index": 12, "type": "USER_INPUT", "content": "<USER_REQUEST>REWOUND_TAIL_PROMPT</USER_REQUEST>"})
        prev_recs.append({"step_index": 13, "type": "PLANNER_RESPONSE", "content": "REWOUND_TAIL_REPLY"})
        write_jsonl(tpath_prev, prev_recs)
        old_ts = self.now - 120
        os.utime(tpath_prev, (old_ts, old_ts))
        self._seed_agy_db(sid_prev, prev_steps)

        for use_direct in (False, True):
            prev_out = mod.render_preview(
                kind="disk",
                agent="agy",
                session_id=sid_prev,
                home=self.home,
                session_path=tpath_prev if use_direct else None,
                environment={"HOME": str(self.home), "NO_COLOR": "1"},
            )
            self.assertIn("KEEP_USER_0", prev_out)
            self.assertIn("KEEP_ASST_5", prev_out)
            self.assertIn("turns omitted", prev_out)
            self.assertNotIn("STALE_HEAD_PROMPT", prev_out)
            self.assertNotIn("STALE_HEAD_REPLY", prev_out)
            self.assertNotIn("REWOUND_TAIL_PROMPT", prev_out)
            self.assertNotIn("REWOUND_TAIL_REPLY", prev_out)

        # 6. Degraded DB (`busy_or_unreadable`) -> `complete=False` + warning in timeline & export
        sid_bad = "a903e2d2-3333-4903-8903-a903e2d20003"
        tpath_bad = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid_bad
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        write_jsonl(
            tpath_bad,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Ask</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Answer"},
            ],
        )
        bad_db = self.home / ".gemini" / "antigravity-cli" / "conversations" / f"{sid_bad}.db"
        bad_db.parent.mkdir(parents=True, exist_ok=True)
        bad_db.write_bytes(b"corrupt-db-bytes")

        tl_bad = mod.read_session(f"agy:{sid_bad}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(tl_bad["complete"])
        self.assertTrue(any("agy_db_unverified:busy_or_unreadable" in w for w in tl_bad["warnings"]))
        self.assertEqual(tl_bad["sources"][0]["projection"]["verification"], "unverified")

        # 7. Active live pane with fresh streaming tail (`D < L` + busy pane): `unknown_lines` marked `"unverified": True` under `--include-superseded`
        sid_live = "a903e2d2-4444-4903-8903-a903e2d20004"
        tpath_live = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid_live
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        write_jsonl(
            tpath_live,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Confirmed Q</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Confirmed A"},
                {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>Fresh streaming Q</USER_REQUEST>"},
            ],
        )
        self._seed_agy_db(sid_live, [(0, 14, 3), (1, 15, 3)])
        live_pane = live_sessions.LivePaneSession(
            pane_id="%77",
            coord="0:1.1",
            session_name="0",
            window_id="@1",
            window_index="1",
            window_name="w",
            pane_index="1",
            pane_active=True,
            window_active=True,
            current_command="agy",
            cwd="/tmp",
            pane_tty="/dev/ttys001",
            pane_title="Live",
            agent="antigravity",
            agent_alias="agy",
            session_id=sid_live,
            title="Live",
            authority="runtime",
            is_self=True,
            active_path=str(tpath_live),
            storage_root="",
            activity="busy",
        )
        with mock.patch.object(live_sessions, "list_live_panes", return_value=[live_pane]):
            live_res = mod.read_session(
                pane="%77",
                view="timeline",
                full=True,
                include_children=False,
                include_superseded=True,
                home=self.home,
                environment={"HOME": str(self.home), "TMUX_PANE": "%77"},
            )
        self.assertFalse(live_res["complete"])
        self.assertIn("agy_db_active_tail_unverified", live_res["warnings"])
        unv = [e for e in live_res["sources"][0]["events"] if e.get("unverified")]
        self.assertEqual([e["text"] for e in unv], ["Fresh streaming Q"])

        # 8. Whitespace-only AGY USER_INPUT does not short-circuit extract_preview before the real first prompt
        sid_ws = "a903e2d2-5555-4903-8903-a903e2d20005"
        tpath_ws = (
            self.home
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid_ws
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        write_jsonl(
            tpath_ws,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>   \n\t  </USER_REQUEST>"},
                {"step_index": 1, "type": "USER_INPUT", "content": "   "},
                {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>REAL_NON_BLANK_PROMPT</USER_REQUEST>"},
            ],
        )
        sf_ws = mod.SessionFile("antigravity", sid_ws, tpath_ws, self.now, tpath_ws.stat().st_size)
        self.assertEqual(mod.extract_preview(sf_ws), "REAL_NON_BLANK_PROMPT")

        # 9. Codex `read --view timeline --include-superseded` annotates `"superseded": True`
        #    on both truncated tail records (past end_ordinal_exclusive) and unlinked `role == "superseded"` segments
        import sqlite3
        from contextlib import closing

        csid = "c0de1234-1111-4c0d-8c0d-c0de12340001"
        crid1 = "c0de1234-2222-4c0d-8c0d-c0de12340002"
        crid2 = "c0de1234-3333-4c0d-8c0d-c0de12340003"
        crid_unlinked = "c0de1234-4444-4c0d-8c0d-c0de12340004"
        chome = self.home / ".codex"
        cseg1 = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-00-00-{csid}_{crid1}.jsonl"
        cseg2 = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-05-00-{csid}_{crid2}.jsonl"
        cseg_unlinked = chome / "sessions/2026/12/14" / f"rollout-2026-12-14T10-03-00-{csid}_{crid_unlinked}.jsonl"
        write_jsonl(
            cseg1,
            [
                {"ordinal": 0, "type": "session_meta", "timestamp": "2026-12-14T02:00:00Z", "payload": {"id": csid, "rollout_id": crid1}},
                {"ordinal": 1, "type": "response_item", "timestamp": "2026-12-14T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CODEX_KEPT_USER"}]}},
                {"ordinal": 2, "type": "response_item", "timestamp": "2026-12-14T02:00:02Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CODEX_KEPT_ASST"}]}},
                {"ordinal": 3, "type": "response_item", "timestamp": "2026-12-14T02:00:03Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CODEX_TRUNCATED_USER"}]}},
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T02:00:04Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CODEX_TRUNCATED_ASST"}]}},
            ],
        )
        write_jsonl(
            cseg2,
            [
                {
                    "ordinal": 3,
                    "type": "session_meta",
                    "timestamp": "2026-12-14T02:05:00Z",
                    "payload": {
                        "id": csid,
                        "rollout_id": crid2,
                        "history_base": {"thread_id": crid1, "end_ordinal_exclusive": 3},
                    },
                },
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T02:05:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "CODEX_NEW_USER"}]}},
                {"ordinal": 5, "type": "response_item", "timestamp": "2026-12-14T02:05:02Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CODEX_NEW_ASST"}]}},
            ],
        )
        write_jsonl(
            cseg_unlinked,
            [
                {"ordinal": 3, "type": "session_meta", "timestamp": "2026-12-14T02:03:00Z", "payload": {"id": csid, "rollout_id": crid_unlinked}},
                {"ordinal": 4, "type": "response_item", "timestamp": "2026-12-14T02:03:01Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CODEX_UNLINKED_ASST"}]}},
            ],
        )
        cdb = chome / "state_5.sqlite"
        with closing(sqlite3.connect(cdb)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (csid, str(cseg2), int(self.now)))

        codex_sup = mod.read_session(
            f"codex:{csid}",
            view="timeline",
            full=True,
            include_children=False,
            include_superseded=True,
            home=self.home,
        )
        self.assertTrue(codex_sup["complete"])
        by_path = {Path(s["source_path"]): s for s in codex_sup["sources"]}
        seg1_evs = by_path[cseg1]["events"]
        self.assertEqual([e["text"] for e in seg1_evs if not e.get("superseded")], ["CODEX_KEPT_USER", "CODEX_KEPT_ASST"])
        self.assertEqual([e["text"] for e in seg1_evs if e.get("superseded")], ["CODEX_TRUNCATED_USER", "CODEX_TRUNCATED_ASST"])
        seg2_evs = by_path[cseg2]["events"]
        self.assertEqual([e["text"] for e in seg2_evs if not e.get("superseded")], ["CODEX_NEW_USER", "CODEX_NEW_ASST"])
        self.assertEqual([e for e in seg2_evs if e.get("superseded")], [])
        unlinked_src = by_path[cseg_unlinked]
        self.assertEqual(unlinked_src["role"], "superseded")
        self.assertEqual([e["text"] for e in unlinked_src["events"] if e.get("superseded")], ["CODEX_UNLINKED_ASST"])

    def test_phase2_grok_kimi_pi_claude_projection_timeline_export_preview_and_list(self) -> None:
        """Phase 2 end-to-end: Grok/Kimi/Pi/Claude timeline, --include-superseded, export, render_preview & extract_preview."""
        from unittest import mock

        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        tiny_png_data = f"data:image/png;base64,{tiny_png_b64}"

        # --- 1. Grok: rewound opening prompt + attachment range + render_preview + O(1) clean list fast path ---
        grok_sid = "60000001-1111-4600-8600-600000000001"
        grok_path = self.home / ".grok" / "sessions" / "ws" / grok_sid / "updates.jsonl"
        write_jsonl(
            grok_path,
            [
                # L1-L3: rewound opening turn (promptIndex=0) with text chunk L1 + image chunk L2 + reply L3
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 0},
                            "content": {"type": "text", "text": "GROK_REWOUND_HEAD"},
                        }
                    }
                },
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 0},
                            "content": {"type": "image", "mimeType": "image/png", "data": tiny_png_b64},
                        }
                    }
                },
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "GROK_REWOUND_REPLY"},
                        }
                    }
                },
                # L4: rewind to 0
                {"params": {"update": {"sessionUpdate": "rewind_marker", "target_prompt_index": 0}}},
                # L5-L7: effective turn 0 (text chunk L5 + image chunk L6 + reply L7)
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 0},
                            "content": {"type": "text", "text": "GROK_EFF_HEAD"},
                        }
                    }
                },
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 0},
                            "content": {"type": "image", "mimeType": "image/png", "data": tiny_png_b64},
                        }
                    }
                },
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "GROK_EFF_REPLY"},
                        }
                    }
                },
            ],
        )

        g_tl = mod.read_session(f"grok:{grok_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(g_tl["complete"])
        self.assertEqual(g_tl["warnings"], [])
        g_src = g_tl["sources"][0]
        self.assertEqual(g_src["superseded_records"], 3)
        self.assertEqual(g_src["projection"]["verification"], "verified")
        self.assertEqual(g_src["projection"]["effective_line_ranges"], [[4, 8]])
        g_texts = [e["text"] for e in g_src["events"]]
        self.assertEqual(g_texts, ["GROK_EFF_HEAD", "GROK_EFF_REPLY"])

        g_sup = mod.read_session(
            f"grok:{grok_sid}", view="timeline", full=True, include_children=False, include_superseded=True, home=self.home
        )
        self.assertTrue(g_sup["complete"])
        g_sup_evs = g_sup["sources"][0]["events"]
        self.assertEqual(len([e for e in g_sup_evs if e.get("superseded")]), 2)
        self.assertEqual(len([e for e in g_sup_evs if not e.get("superseded")]), 2)
        # Rewind marker + state switch prevented gluing rewound & effective user chunks
        self.assertFalse(any("GROK_REWOUND_HEAD" in e["text"] and "GROK_EFF_HEAD" in e["text"] for e in g_sup_evs))

        g_exp = mod.read_session(
            f"grok:{grok_sid}",
            view="export",
            include_children=False,
            output_dir=str(self.home / "exp-grok"),
            home=self.home,
        )
        self.assertTrue(g_exp["complete"])
        g_msrc = g_exp["manifest"]["sources"][0]
        self.assertEqual(Path(g_msrc["exported"]).read_bytes(), grok_path.read_bytes())
        self.assertEqual(g_msrc["sha256"], hashlib.sha256(grok_path.read_bytes()).hexdigest())
        self.assertEqual(g_msrc["effective_line_ranges"], [[4, 8]])
        self.assertEqual(g_msrc["superseded_records"], 3)
        g_att = {a["line"]: a["within_effective_range"] for a in g_msrc["attachments"]}
        self.assertEqual(g_att, {2: False, 6: True})

        g_prev = mod.render_preview(
            kind="disk",
            agent="grok",
            session_id=grok_sid,
            home=self.home,
            session_path=grok_path,
            environment={"HOME": str(self.home), "NO_COLOR": "1"},
        )
        self.assertIn("GROK_EFF_HEAD", g_prev)
        self.assertIn("GROK_EFF_REPLY", g_prev)
        self.assertNotIn("GROK_REWOUND_HEAD", g_prev)
        self.assertNotIn("GROK_REWOUND_REPLY", g_prev)

        g_list = mod.list_sessions(agents=["grok"], days=14, home=self.home, now=self.now)
        self.assertTrue(g_list["sessions"][0]["preview"].startswith("GROK_EFF_HEAD"))

        # Clean Grok file with no rewind_marker keeps O(1) extract_preview without calling project_source_file
        grok_clean_sid = "60000001-2222-4600-8600-600000000002"
        grok_clean_path = self.home / ".grok" / "sessions" / "ws" / grok_clean_sid / "updates.jsonl"
        write_jsonl(
            grok_clean_path,
            [
                {
                    "params": {
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "_meta": {"promptIndex": 0},
                            "content": {"type": "text", "text": "GROK_CLEAN_FAST"},
                        }
                    }
                },
            ],
        )
        sf_gclean = mod.SessionFile("grok", grok_clean_sid, grok_clean_path, self.now, grok_clean_path.stat().st_size)
        with mock.patch.object(
            mod.session_projection,
            "project_source_file",
            side_effect=AssertionError("clean Grok extract_preview must stay O(1)"),
        ):
            self.assertEqual(mod.extract_preview(sf_gclean), "GROK_CLEAN_FAST")

        # --- 2. Kimi: undone opening turn + orphaned turn.prompt + export + preview + O(1) clean fast path ---
        kimi_sid = "session_70000001-1111-4700-8700-700000000001"
        kimi_path = (
            self.home / ".kimi-code" / "sessions" / "wd1" / kimi_sid / "agents" / "main" / "wire.jsonl"
        )
        write_jsonl(
            kimi_path,
            [
                {"type": "metadata", "protocol_version": 2},
                # L2: orphaned turn.prompt inside base.line=2
                {
                    "type": "turn.prompt",
                    "promptId": "kp_old",
                    "origin": {"kind": "user"},
                    "input": [{"type": "text", "text": "KIMI_UNDONE_HEAD"}],
                },
                # L3: undone user message with attachment
                {
                    "type": "context.append_message",
                    "message": {
                        "id": "kp_old",
                        "role": "user",
                        "origin": {"kind": "user"},
                        "content": [
                            {"type": "text", "text": "KIMI_UNDONE_HEAD"},
                            {"type": "image_url", "image_url": tiny_png_data},
                        ],
                    },
                },
                # L4: undone assistant
                {
                    "type": "context.append_loop_event",
                    "event": {"type": "content.part", "turnId": "1", "part": {"type": "text", "text": "KIMI_UNDONE_REPLY"}},
                },
                # L5: paired legacy undo
                {"type": "context.undo", "count": 1},
                # L6: branch switch referencing line 2 and legacyUndoLine 5
                {
                    "type": "agent.switched",
                    "reason": "undo",
                    "branch": "b1",
                    "base": {"branch": "main", "line": 2},
                    "legacyUndoLine": 5,
                },
                # L7: effective opening user message with attachment
                {
                    "type": "context.append_message",
                    "message": {
                        "id": "kp_eff",
                        "role": "user",
                        "origin": {"kind": "user"},
                        "content": [
                            {"type": "text", "text": "KIMI_EFF_HEAD"},
                            {"type": "image_url", "image_url": tiny_png_data},
                        ],
                    },
                },
                # L8: effective assistant
                {
                    "type": "context.append_loop_event",
                    "event": {"type": "content.part", "turnId": "1", "part": {"type": "text", "text": "KIMI_EFF_REPLY"}},
                },
            ],
        )

        k_tl = mod.read_session(f"kimi:{kimi_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(k_tl["complete"])
        k_src = k_tl["sources"][0]
        self.assertEqual(k_src["superseded_records"], 3)
        self.assertEqual(k_src["projection"]["effective_line_ranges"], [[1, 2], [5, 9]])
        self.assertEqual([e["text"].split()[0] for e in k_src["events"]], ["KIMI_EFF_HEAD", "KIMI_EFF_REPLY"])

        k_exp = mod.read_session(
            f"kimi:{kimi_sid}",
            view="export",
            include_children=False,
            output_dir=str(self.home / "exp-kimi"),
            home=self.home,
        )
        k_msrc = k_exp["manifest"]["sources"][0]
        self.assertEqual(k_msrc["effective_line_ranges"], [[1, 2], [5, 9]])
        self.assertEqual(k_msrc["superseded_records"], 3)
        self.assertEqual({a["line"]: a["within_effective_range"] for a in k_msrc["attachments"]}, {3: False, 7: True})

        k_prev = mod.render_preview(
            kind="disk",
            agent="kimi",
            session_id=kimi_sid,
            home=self.home,
            environment={"HOME": str(self.home), "NO_COLOR": "1"},
        )
        self.assertIn("KIMI_EFF_HEAD", k_prev)
        self.assertIn("KIMI_EFF_REPLY", k_prev)
        self.assertNotIn("KIMI_UNDONE_HEAD", k_prev)
        self.assertNotIn("KIMI_UNDONE_REPLY", k_prev)

        sf_kimi = mod.SessionFile("kimi", kimi_sid, kimi_path, self.now, kimi_path.stat().st_size)
        self.assertTrue(mod.extract_preview(sf_kimi).startswith("KIMI_EFF_HEAD"))

        # --- 3. Pi: branched opening turn + export + render_preview + extract_preview + broken-chain warning ---
        pi_sid = "80000001-1111-4800-8800-800000000001"
        pi_path = self.home / ".pi" / "agent" / "sessions" / "--tmp--" / f"2026-12-15_{pi_sid}.jsonl"
        write_jsonl(
            pi_path,
            [
                {"type": "session", "version": 3, "id": pi_sid, "timestamp": "2026-12-15T01:00:00Z"},
                {
                    "type": "message",
                    "id": "p_old_u",
                    "parentId": None,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "PI_OLD_ROOT"},
                            {"type": "image", "mimeType": "image/png", "data": tiny_png_b64},
                        ],
                    },
                },
                {
                    "type": "message",
                    "id": "p_old_a",
                    "parentId": "p_old_u",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "PI_OLD_REPLY"}]},
                },
                {
                    "type": "message",
                    "id": "p_new_u",
                    "parentId": None,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "PI_NEW_ROOT"},
                            {"type": "image", "mimeType": "image/png", "data": tiny_png_b64},
                        ],
                    },
                },
                {
                    "type": "message",
                    "id": "p_new_a",
                    "parentId": "p_new_u",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "PI_NEW_REPLY"}]},
                },
            ],
        )

        p_tl = mod.read_session(f"pi:{pi_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(p_tl["complete"])
        p_src = p_tl["sources"][0]
        self.assertEqual(p_src["superseded_records"], 2)
        self.assertEqual(p_src["projection"]["effective_line_ranges"], [[1, 2], [4, 6]])
        self.assertEqual([e["text"].split()[0] for e in p_src["events"]], ["PI_NEW_ROOT", "PI_NEW_REPLY"])

        p_exp = mod.read_session(
            f"pi:{pi_sid}",
            view="export",
            include_children=False,
            output_dir=str(self.home / "exp-pi"),
            home=self.home,
        )
        p_msrc = p_exp["manifest"]["sources"][0]
        self.assertEqual(p_msrc["effective_line_ranges"], [[1, 2], [4, 6]])
        self.assertEqual(p_msrc["superseded_records"], 2)
        self.assertEqual({a["line"]: a["within_effective_range"] for a in p_msrc["attachments"]}, {2: False, 4: True})

        p_prev = mod.render_preview(
            kind="disk",
            agent="pi",
            session_id=pi_sid,
            home=self.home,
            session_path=pi_path,
            environment={"HOME": str(self.home), "NO_COLOR": "1"},
        )
        self.assertIn("PI_NEW_ROOT", p_prev)
        self.assertIn("PI_NEW_REPLY", p_prev)
        self.assertNotIn("PI_OLD_ROOT", p_prev)

        sf_pi = mod.SessionFile("pi", pi_sid, pi_path, self.now, pi_path.stat().st_size)
        self.assertTrue(mod.extract_preview(sf_pi).startswith("PI_NEW_ROOT"))

        # Broken Pi chain surfaces complete=False + pi_broken_parent_chain without dropping lines
        pi_bad_sid = "80000001-2222-4800-8800-800000000002"
        pi_bad_path = self.home / ".pi" / "agent" / "sessions" / "--tmp--" / f"2026-12-15_{pi_bad_sid}.jsonl"
        write_jsonl(
            pi_bad_path,
            [
                {"type": "session", "version": 3, "id": pi_bad_sid, "timestamp": "2026-12-15T01:05:00Z"},
                {
                    "type": "message",
                    "id": "x1",
                    "parentId": "nonexistent_parent",
                    "message": {"role": "user", "content": [{"type": "text", "text": "PI_BROKEN_KEEP"}]},
                },
            ],
        )
        p_bad = mod.read_session(f"pi:{pi_bad_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertFalse(p_bad["complete"])
        self.assertIn("pi_broken_parent_chain", p_bad["warnings"])
        self.assertEqual([e["text"] for e in p_bad["sources"][0]["events"]], ["PI_BROKEN_KEEP"])

        # --- 4. Claude: forked opening prompt + compact_boundary + parallel tool_use/tool_result + O(1) clean parallel-tool fast path ---
        cl_sid = "90000001-1111-4900-8900-900000000001"
        cl_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{cl_sid}.jsonl"
        write_jsonl(
            cl_path,
            [
                # L1-L2: abandoned opening root branch
                {
                    "type": "user",
                    "uuid": "u_old",
                    "parentUuid": None,
                    "isSidechain": False,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "CLAUDE_OLD_ROOT"},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": tiny_png_b64}},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a_old",
                    "parentUuid": "u_old",
                    "isSidechain": False,
                    "message": {"id": "m_old", "role": "assistant", "content": [{"type": "text", "text": "CLAUDE_OLD_REPLY"}]},
                },
                # L3: effective root branch
                {
                    "type": "user",
                    "uuid": "u_new",
                    "parentUuid": None,
                    "isSidechain": False,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "CLAUDE_NEW_ROOT"},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": tiny_png_b64}},
                        ],
                    },
                },
                # L4-L7: parallel tool_use + tool_result
                {
                    "type": "assistant",
                    "uuid": "a_t1",
                    "parentUuid": "u_new",
                    "isSidechain": False,
                    "message": {"id": "m_par", "role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "Read"}]},
                },
                {
                    "type": "assistant",
                    "uuid": "a_t2",
                    "parentUuid": "a_t1",
                    "isSidechain": False,
                    "message": {"id": "m_par", "role": "assistant", "content": [{"type": "tool_use", "id": "tu2", "name": "Grep"}]},
                },
                {
                    "type": "user",
                    "uuid": "tr1",
                    "parentUuid": "a_t1",
                    "isSidechain": False,
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok1"}]},
                },
                {
                    "type": "user",
                    "uuid": "tr2",
                    "parentUuid": "a_t2",
                    "isSidechain": False,
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu2", "content": "ok2"}]},
                },
                # L8: compact_boundary bridged via logicalParentUuid
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "uuid": "cb1",
                    "parentUuid": None,
                    "logicalParentUuid": "tr2",
                    "isSidechain": False,
                },
                # L9: final assistant
                {
                    "type": "assistant",
                    "uuid": "a_final",
                    "parentUuid": "cb1",
                    "isSidechain": False,
                    "message": {"id": "m_fin", "role": "assistant", "content": [{"type": "text", "text": "CLAUDE_NEW_FINAL"}]},
                },
            ],
        )

        c_tl = mod.read_session(f"claude:{cl_sid}", view="timeline", full=True, include_children=False, home=self.home)
        self.assertTrue(c_tl["complete"])
        c_src = c_tl["sources"][0]
        self.assertEqual(c_src["superseded_records"], 2)
        self.assertEqual(c_src["projection"]["effective_line_ranges"], [[3, 10]])
        c_tools = [e["tool"] for e in c_src["events"] if e["kind"] == "tool_call"]
        self.assertEqual(c_tools, ["Read", "Grep"])
        c_msgs = [e["text"].split()[0] for e in c_src["events"] if "text" in e]
        # Both parallel tool_result records ("ok1", "ok2") are preserved alongside pre- and post-compact turns
        self.assertEqual(c_msgs, ["CLAUDE_NEW_ROOT", "ok1", "ok2", "CLAUDE_NEW_FINAL"])

        c_exp = mod.read_session(
            f"claude:{cl_sid}",
            view="export",
            include_children=False,
            output_dir=str(self.home / "exp-claude"),
            home=self.home,
        )
        c_msrc = c_exp["manifest"]["sources"][0]
        self.assertEqual(c_msrc["effective_line_ranges"], [[3, 10]])
        self.assertEqual(c_msrc["superseded_records"], 2)
        self.assertEqual({a["line"]: a["within_effective_range"] for a in c_msrc["attachments"]}, {1: False, 3: True})

        c_prev = mod.render_preview(
            kind="disk",
            agent="claude",
            session_id=cl_sid,
            home=self.home,
            session_path=cl_path,
            environment={"HOME": str(self.home), "NO_COLOR": "1"},
        )
        self.assertIn("CLAUDE_NEW_ROOT", c_prev)
        self.assertIn("CLAUDE_NEW_FINAL", c_prev)
        self.assertNotIn("CLAUDE_OLD_ROOT", c_prev)

        sf_cl = mod.SessionFile("claude", cl_sid, cl_path, self.now, cl_path.stat().st_size)
        self.assertTrue(mod.extract_preview(sf_cl).startswith("CLAUDE_NEW_ROOT"))

        # Normal Claude session with parallel tool calls (tool_result sharing parentUuid with tool_use)
        # MUST NOT false-trigger head-80 fork projection in extract_preview
        cl_clean_sid = "90000001-2222-4900-8900-900000000002"
        cl_clean_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{cl_clean_sid}.jsonl"
        write_jsonl(
            cl_clean_path,
            [
                {"type": "user", "uuid": "cu0", "parentUuid": None, "isSidechain": False, "message": {"role": "user", "content": "CLAUDE_CLEAN_PARALLEL"}},
                {"type": "assistant", "uuid": "ca0", "parentUuid": "cu0", "isSidechain": False, "message": {"id": "mp0", "role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read"}]}},
                {"type": "assistant", "uuid": "ca1", "parentUuid": "ca0", "isSidechain": False, "message": {"id": "mp0", "role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "Grep"}]}},
                {"type": "user", "uuid": "ctr0", "parentUuid": "ca0", "isSidechain": False, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}},
                {"type": "user", "uuid": "ctr1", "parentUuid": "ca1", "isSidechain": False, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "y"}]}},
            ],
        )
        sf_cl_clean = mod.SessionFile("claude", cl_clean_sid, cl_clean_path, self.now, cl_clean_path.stat().st_size)
        with mock.patch.object(
            mod.session_projection,
            "project_source_file",
            side_effect=AssertionError("clean Claude parallel-tool extract_preview must stay O(1)"),
        ):
            self.assertEqual(mod.extract_preview(sf_cl_clean), "CLAUDE_CLEAN_PARALLEL")

    def test_phase2_dsh_is_seeded_parallel_rewind_fork_filter(self) -> None:
        """DSH parallel rewind-forks (isSeeded=True, delegationDepth=0) are excluded from parent children; delegated children remain."""
        if not shutil.which("zstd"):
            self.skipTest("zstd is required")

        def seed_dsh_custom(sid: str, text: str, header_extra: dict) -> Path:
            p = self.home / ".dsh" / "sessions" / "--tmp-work--" / sid / "session.v4.jsonl.zstd"
            hdr = {"type": "session", "version": 4, "id": sid, "createdAt": 1791446825469, **header_extra}
            write_zstd_jsonl(
                p,
                [
                    hdr,
                    {
                        "type": "user/message",
                        "timestamp": "2026-12-15T01:00:00Z",
                        "data": {"source": {"kind": "user"}, "content": text},
                    },
                ],
            )
            return p

        parent_sid = "aae4d703-4400-453a-a71d-4aa92ac39462"
        fork_sid = "a3806359-77a6-4157-9bb1-a488c0ae21e6"
        deleg_sid = "fd61ec6a-764e-415e-be93-c74f72ff926e"
        legacy_child_sid = "30aee806-8096-4540-946c-b8f16da1d2a4"
        seeded_deleg_sid = "5ccbbcdf-7a74-464b-b50b-0244be2ffe1f"

        seed_dsh_custom(parent_sid, "Parent prompt", {"isSeeded": False, "delegationDepth": 0})
        # Parallel rewind/fork (must NOT be mixed into parent!)
        seed_dsh_custom(fork_sid, "Seeded parallel rewind fork", {"parentSession": parent_sid, "isSeeded": True, "delegationDepth": 0})
        # Genuine delegated subagent (must be kept!)
        seed_dsh_custom(deleg_sid, "Delegated child depth 1", {"parentSession": parent_sid, "isSeeded": False, "delegationDepth": 1})
        # Legacy synthetic fixture without isSeeded/delegationDepth (backward compatible: kept!)
        seed_dsh_custom(legacy_child_sid, "Legacy child without isSeeded", {"parentSession": parent_sid})
        # Seeded delegated child with delegationDepth > 0 (must be kept!)
        seed_dsh_custom(seeded_deleg_sid, "Seeded delegated depth 1", {"parentSession": parent_sid, "isSeeded": True, "delegationDepth": 1})

        res_parent = mod.read_session(f"dsh:{parent_sid}", view="timeline", include_children=True, home=self.home)
        self.assertTrue(res_parent["complete"])
        got_sids = [s["session_id"] for s in res_parent["sources"]]
        self.assertIn(parent_sid, got_sids)
        self.assertNotIn(fork_sid, got_sids)
        self.assertIn(deleg_sid, got_sids)
        self.assertIn(legacy_child_sid, got_sids)
        self.assertIn(seeded_deleg_sid, got_sids)

        # Reading the parallel fork directly still works cleanly on its own
        res_fork = mod.read_session(f"dsh:{fork_sid}", view="timeline", include_children=True, home=self.home)
        self.assertEqual([s["session_id"] for s in res_fork["sources"]], [fork_sid])

    def test_phase2_find_sessions_post_projection_superseded_annotation(self) -> None:
        """find_sessions keeps zero false negatives and annotates superseded=bool accurately across all agents with clean AGY DB zero sidecars."""
        if not shutil.which("rg"):
            self.skipTest("rg is required")

        import sqlite3
        from contextlib import closing
        from unittest import mock

        token = "PHASE2_FIND_NEEDLE_7788"

        # 1. Antigravity (clean SQLite DB): L1 superseded, L3 effective
        agy_sid = "a903e2d2-9999-4903-8903-a903e2d29999"
        agy_path = (
            self.home / ".gemini" / "antigravity-cli" / "brain" / agy_sid / ".system_generated" / "logs" / "transcript_full.jsonl"
        )
        write_jsonl(
            agy_path,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": f"<USER_REQUEST>{token} AGY_SUP</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "AGY_SUP_REPLY"},
                {"step_index": 0, "type": "USER_INPUT", "content": f"<USER_REQUEST>{token} AGY_EFF</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "AGY_EFF_REPLY"},
            ],
        )
        self._seed_agy_db(agy_sid, [(0, 14, 3), (1, 15, 3)])
        agy_conv_dir = self.home / ".gemini" / "antigravity-cli" / "conversations"
        before_sidecars = sorted(p.name for p in agy_conv_dir.iterdir())

        # 2. Grok: L1 superseded, L3 effective
        grok_sid = "60000099-1111-4600-8600-600000000099"
        grok_path = self.home / ".grok" / "sessions" / "ws" / grok_sid / "updates.jsonl"
        write_jsonl(
            grok_path,
            [
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "_meta": {"promptIndex": 0}, "content": {"type": "text", "text": f"{token} GROK_SUP"}}}},
                {"params": {"update": {"sessionUpdate": "rewind_marker", "target_prompt_index": 0}}},
                {"params": {"update": {"sessionUpdate": "user_message_chunk", "_meta": {"promptIndex": 0}, "content": {"type": "text", "text": f"{token} GROK_EFF"}}}},
            ],
        )

        # 3. Kimi: L2 superseded, L5 effective
        kimi_sid = "session_70000099-1111-4700-8700-700000000099"
        kimi_path = self.home / ".kimi-code" / "sessions" / "wd9" / kimi_sid / "agents" / "main" / "wire.jsonl"
        write_jsonl(
            kimi_path,
            [
                {"type": "metadata", "protocol_version": 2},
                {"type": "context.append_message", "message": {"id": "km1", "role": "user", "origin": {"kind": "user"}, "content": [{"type": "text", "text": f"{token} KIMI_SUP"}]}},
                {"type": "context.undo", "count": 1},
                {"type": "context.append_message", "message": {"id": "km2", "role": "user", "origin": {"kind": "user"}, "content": [{"type": "text", "text": f"{token} KIMI_EFF"}]}},
            ],
        )

        # 4. Pi: L2 superseded, L3 effective
        pi_sid = "80000099-1111-4800-8800-800000000099"
        pi_path = self.home / ".pi" / "agent" / "sessions" / "--tmp--" / f"2026-12-15_{pi_sid}.jsonl"
        write_jsonl(
            pi_path,
            [
                {"type": "session", "version": 3, "id": pi_sid, "timestamp": "2026-12-15T01:00:00Z"},
                {"type": "message", "id": "pi_sup", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": f"{token} PI_SUP"}]}},
                {"type": "message", "id": "pi_eff", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": f"{token} PI_EFF"}]}},
            ],
        )

        # 5. Claude: L1 superseded, L2 effective
        cl_sid = "90000099-1111-4900-8900-900000000099"
        cl_path = self.home / ".claude" / "projects" / "-tmp-proj" / f"{cl_sid}.jsonl"
        write_jsonl(
            cl_path,
            [
                {"type": "user", "uuid": "c_sup", "parentUuid": None, "isSidechain": False, "message": {"role": "user", "content": f"{token} CLAUDE_SUP"}},
                {"type": "user", "uuid": "c_eff", "parentUuid": None, "isSidechain": False, "message": {"role": "user", "content": f"{token} CLAUDE_EFF"}},
            ],
        )

        # 6. Codex: seg1 L2 effective, seg1 L3 truncated (superseded), unlinked seg L2 superseded
        csid = "c0de9999-1111-4c0d-8c0d-c0de99990001"
        crid1 = "c0de9999-2222-4c0d-8c0d-c0de99990002"
        crid2 = "c0de9999-3333-4c0d-8c0d-c0de99990003"
        crid_u = "c0de9999-4444-4c0d-8c0d-c0de99990004"
        chome = self.home / ".codex"
        cseg1 = chome / "sessions/2026/12/15" / f"rollout-2026-12-15T10-00-00-{csid}_{crid1}.jsonl"
        cseg2 = chome / "sessions/2026/12/15" / f"rollout-2026-12-15T10-05-00-{csid}_{crid2}.jsonl"
        cseg_u = chome / "sessions/2026/12/15" / f"rollout-2026-12-15T10-03-00-{csid}_{crid_u}.jsonl"
        write_jsonl(
            cseg1,
            [
                {"ordinal": 0, "type": "session_meta", "payload": {"id": csid, "rollout_id": crid1}},
                {"ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"{token} CODEX_EFF"}]}},
                {"ordinal": 2, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"{token} CODEX_TRUNC_SUP"}]}},
            ],
        )
        write_jsonl(
            cseg2,
            [
                {"ordinal": 2, "type": "session_meta", "payload": {"id": csid, "rollout_id": crid2, "history_base": {"thread_id": crid1, "end_ordinal_exclusive": 2}}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"{token} CODEX_HEAD_EFF"}]}},
            ],
        )
        write_jsonl(
            cseg_u,
            [
                {"ordinal": 2, "type": "session_meta", "payload": {"id": csid, "rollout_id": crid_u}},
                {"ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"{token} CODEX_UNLINKED_SUP"}]}},
            ],
        )
        with closing(sqlite3.connect(chome / "state_5.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?)", (csid, str(cseg2), int(self.now)))

        # 7. DSH (non-projected): superseded=False
        dsh_sid = "d5400099-1111-4d54-8d54-d54000990001"
        if shutil.which("zstd"):
            self._seed_dsh(dsh_sid, f"{token} DSH_EFF")

        with mock.patch.object(
            mod.session_projection,
            "project_source_file",
            wraps=mod.session_projection.project_source_file,
        ) as spy_proj:
            res = mod.find_sessions(
                token,
                days=14,
                limit=50,
                all_matches_per_session=True,
                home=self.home,
                now=self.now,
            )

        # Each of the 5 projected files matched twice, yet must be projected AT MOST ONCE (5 calls total)
        self.assertEqual(spy_proj.call_count, 5)
        # Clean AGY DB MUST have zero newly created -wal/-shm sidecars
        self.assertEqual(sorted(p.name for p in agy_conv_dir.iterdir()), before_sidecars)

        by_marker: dict[str, bool] = {}
        for h in res["hits"]:
            self.assertIsInstance(h.get("superseded"), bool)
            snip = h["snippet"]
            for label in (
                "AGY_SUP",
                "AGY_EFF",
                "GROK_SUP",
                "GROK_EFF",
                "KIMI_SUP",
                "KIMI_EFF",
                "PI_SUP",
                "PI_EFF",
                "CLAUDE_SUP",
                "CLAUDE_EFF",
                "CODEX_EFF",
                "CODEX_TRUNC_SUP",
                "CODEX_HEAD_EFF",
                "CODEX_UNLINKED_SUP",
                "DSH_EFF",
            ):
                if label in snip:
                    by_marker[label] = h["superseded"]

        expected = {
            "AGY_SUP": True,
            "AGY_EFF": False,
            "GROK_SUP": True,
            "GROK_EFF": False,
            "KIMI_SUP": True,
            "KIMI_EFF": False,
            "PI_SUP": True,
            "PI_EFF": False,
            "CLAUDE_SUP": True,
            "CLAUDE_EFF": False,
            "CODEX_EFF": False,
            "CODEX_TRUNC_SUP": True,
            "CODEX_HEAD_EFF": False,
            "CODEX_UNLINKED_SUP": True,
        }
        if shutil.which("zstd"):
            expected["DSH_EFF"] = False
        self.assertEqual(by_marker, expected)


if __name__ == "__main__":
    unittest.main()

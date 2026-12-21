#!/usr/bin/env python3
"""Fixture-based unit tests for skills/aip-postmortem/scripts/collect.py.

All fixtures live inside isolated temporary directories with synthetic UUIDs
and env overrides so tests never touch host session logs, live tmux panes,
or real personal paths/identifiers.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import collect  # noqa: E402
import schema  # noqa: E402


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for rec in records:
            handle.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _make_isolated_env(tmp_root: Path, *, include_system_path: bool = True) -> tuple[Path, dict[str, str]]:
    home = tmp_root / "home" / "alice"
    home.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "HOME": str(home),
        "AIPANE_POSTMORTEM_ISOLATED": "1",
        "AIPANE_POSTMORTEM_AGY_HOME": str(home / ".gemini" / "antigravity-cli"),
        "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "GROK_HOME": str(home / ".grok"),
        "KIMI_CODE_HOME": str(home / ".kimi-code"),
        "DSH_HOME": str(home / ".dsh"),
        "PI_HOME": str(home / ".pi" / "agent"),
        "MINIMAX_DATA_DIR": str(home / ".minimax"),
    }
    env["PATH"] = os.environ.get("PATH", "") if include_system_path else ""
    return home, env


def _to_utc_iso(ts_str: str) -> str:
    dt = schema.parse_iso_ts(ts_str)
    assert dt is not None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestAgyEpisodeSwarmAndCacheCliff(unittest.TestCase):
    """Test Antigravity parsing, episode isolation, swarm/subagents, cache cliff, and wait slicing."""

    def test_agy_episode_isolation_swarm_subagent_and_cache_cliff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            home, env = _make_isolated_env(tmp_root, include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            root_sid = "11111111-1111-4111-8111-111111111111"
            swarm1_sid = "22222222-2222-4222-8222-222222222222"
            swarm2_sid = "22222222-2222-4222-8222-222222222223"
            sub1_sid = "33333333-3333-4333-8333-333333333331"
            sub2_sid = "33333333-3333-4333-8333-333333333332"

            root_log = agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl"
            _write_jsonl(
                root_log,
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:00:00Z",
                        "content": "<USER_REQUEST>\nImplement highlight feature\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:00:10Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 25000,
                        "cache_read_tokens": 0,
                        "output_tokens": 500,
                        "tool_calls": [
                            {"name": "ask_question", "args": {"questions": [{"question": "Color?"}]}}
                        ],
                    },
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:00:11Z",
                        "content": "Created At: 2026-06-01T00:00:11Z\nCompleted At: 2026-06-01T00:00:34Z\nAnswer: red",
                    },
                    {
                        "step_index": 50,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:02:00Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 3000,
                        "cache_read_tokens": 24000,
                        "output_tokens": 400,
                        "tool_calls": [
                            {"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "check"}},
                            {"name": "run_command", "args": {"CommandLine": "sleep 5 && echo ok"}},
                        ],
                    },
                    {
                        "step_index": 120,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "status": "ERROR",
                        "error": "invalid argument: placeholder mention",
                        "created_at": "2026-06-01T00:20:00Z",
                        "content": "Encountered error in step execution",
                    },
                    {
                        "step_index": 127,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:25:00Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 227876,
                        "cache_read_tokens": 0,
                        "output_tokens": 900,
                        "tool_calls": [],
                    },
                    {
                        "step_index": 195,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:50:00Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 2000,
                        "cache_read_tokens": 230000,
                        "output_tokens": 600,
                        "content": "All done!",
                    },
                    # Episode 2 (>40 min later, explicit postmortem trigger)
                    {
                        "step_index": 200,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-06-01T01:40:00Z",
                        "content": "请用 /aip-postmortem 复盘这次任务",
                    },
                    {
                        "step_index": 210,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T01:44:00Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 4000,
                        "cache_read_tokens": 10000,
                        "output_tokens": 300,
                        "content": "Running postmortem",
                    },
                ],
            )

            _write_jsonl(
                agy_home / "brain" / swarm1_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "2026-06-01T00:20:05Z", "content": "Swarm brief"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:35:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 5000, "cache_read_tokens": 95000, "output_tokens": 1200},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / swarm2_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "2026-06-01T01:41:00Z", "content": "Swarm 2 brief"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T01:43:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 2000, "output_tokens": 200},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / sub1_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:02:05Z", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 4000, "cache_read_tokens": 12000, "output_tokens": 300},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:03:30Z", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 1000, "cache_read_tokens": 15000, "output_tokens": 200},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / sub2_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T01:41:01Z", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 10000, "cache_read_tokens": 20000, "output_tokens": 500},
                ],
            )

            sub_dir = agy_home / "brain" / root_sid / ".system_generated" / "subagents"
            _write_json(sub_dir / f"{swarm1_sid}.json", {"conversationId": swarm1_sid, "subagentDescriptor": {"typeName": "worker", "role": "Swarm Worker (renderer)"}, "spawnStepIndex": 121, "workspaceUris": [f"file://{home}"]})
            _write_json(sub_dir / f"{swarm2_sid}.json", {"conversationId": swarm2_sid, "subagentDescriptor": {"typeName": "worker", "role": "Swarm Worker (postmortem-worker)"}, "spawnStepIndex": 208, "workspaceUris": [f"file://{home}"]})
            _write_json(sub_dir / f"{sub1_sid}.json", {"conversationId": sub1_sid, "subagentDescriptor": {"typeName": "general", "role": "scout"}, "spawnStepIndex": 50, "workspaceUris": [f"file://{home}"]})
            _write_json(sub_dir / f"{sub2_sid}.json", {"conversationId": sub2_sid, "subagentDescriptor": {"typeName": "general", "role": "image-gen"}, "spawnStepIndex": 207, "workspaceUris": [f"file://{home}"]})

            swarm_dir = agy_home / "brain" / root_sid / ".system_generated" / "swarm"
            _write_json(
                swarm_dir / "members.json",
                {
                    "title": "Overwritten by Swarm 2",
                    "members": {
                        "coordinator": {"conversation_id": root_sid, "role": "coordinator"},
                        "renderer": {"conversation_id": swarm1_sid, "role": "worker", "applied_model": "gemini-4-neon-xhigh"},
                        "postmortem-worker": {"conversation_id": swarm2_sid, "role": "worker", "applied_model": "gemini-4-neon-xhigh"},
                    },
                },
            )
            _write_jsonl(
                swarm_dir / "board.jsonl",
                [
                    {"seq": 1, "agent": "coordinator", "time": "2026-06-01T00:20:05Z", "kind": "brief", "text": "@renderer build it"},
                    {"seq": 2, "agent": "renderer", "time": "2026-06-01T00:35:00Z", "kind": "post", "text": "@coordinator [done]"},
                    {"seq": 3, "agent": "coordinator", "time": "2026-06-01T01:41:00Z", "kind": "brief", "text": "@postmortem-worker analyze"},
                ],
            )

            db_path = agy_home / "conversation_summaries.db"
            con = sqlite3.connect(str(db_path))
            con.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, "
                "agent_name TEXT, parent_conversation_id TEXT, last_modified_time TEXT)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (root_sid, "Highlight feature", json.dumps([f"file://{home}"]), "agy", "", "2026-06-01T01:44:00Z"),
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (sub2_sid, "Image Gen", json.dumps([f"file://{home}"]), "image-gen", root_sid, "2026-06-01T01:43:00Z"),
            )
            con.commit()
            con.close()

            run = collect.collect_run(session=f"agy:{root_sid}", episode="last", env=env)
            ok, errors, _warnings = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")

            self.assertEqual(run["root_session"]["episode_step_range"], [0, 195])
            self.assertEqual(run["root_session"]["model"], "gemini-4-neon")
            self.assertEqual(run["root_session"]["effort"], "xhigh")
            self.assertEqual(run["root_session"]["canonical_key"], "agy:gemini-4-neon@xhigh")
            self.assertEqual(_to_utc_iso(run["timing"]["started_at"]), "2026-06-01T00:00:00Z")
            self.assertEqual(_to_utc_iso(run["timing"]["ended_at"]), "2026-06-01T00:50:00Z")
            self.assertEqual(run["timing"]["human_wait_s"], 23)

            sids = {a["session_id"]: a for a in run["actors"]}
            self.assertIn(root_sid, sids)
            self.assertIn(swarm1_sid, sids)
            self.assertIn(sub1_sid, sids)
            self.assertNotIn(swarm2_sid, sids)
            self.assertNotIn(sub2_sid, sids)

            root_spans = [s for s in run["spans"] if s["actor_id"] == f"agy:{root_sid[:8]}"]
            all_spikes = [sp for s in root_spans for sp in s["telemetry"]["tokens"]["cache_miss_spikes"]]
            self.assertEqual(len(all_spikes), 1)
            self.assertEqual(all_spikes[0]["step_or_turn"], 127)
            self.assertEqual(all_spikes[0]["input_uncached"], 227876)
            self.assertEqual(sum(s["telemetry"]["polling_calls"] for s in root_spans), 2)
            self.assertEqual(sum(s["telemetry"]["tool_errors"] for s in root_spans), 1)
            self.assertEqual(sum(s["telemetry"]["tokens"]["input_uncached"] or 0 for s in root_spans), 257876)
            self.assertEqual(sum(s["telemetry"]["tokens"]["cache_read"] or 0 for s in root_spans), 254000)
            self.assertEqual(sum(s["telemetry"]["tokens"]["prompt_total"] or 0 for s in root_spans), 511876)

            # coverage_gaps use 'impact' field (P1-09)
            self.assertTrue(all("impact" in g for g in run["coverage_gaps"]))
            gap_codes = {g["code"] for g in run["coverage_gaps"]}
            self.assertIn("agy_reasoning_tokens_unavailable", gap_codes)
            self.assertIn("no_aipane_sessions_on_path", gap_codes)

            run_all = collect.collect_run(session=f"agy:{root_sid}", episode="all", env=env)
            sids_all = {a["session_id"] for a in run_all["actors"]}
            self.assertIn(swarm2_sid, sids_all)
            self.assertIn(sub2_sid, sids_all)


class TestMultiCliTier2BacklinkClosureAndGit(unittest.TestCase):
    """End-to-end test: Tier-2 back-linking, BFS closure, Codex/Claude/Grok/Agy, Git, candidates[], redaction."""

    def _init_git_repo(self, repo_dir: Path, commit_iso: str) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        git_env = dict(os.environ)
        git_env.update(
            {
                "GIT_AUTHOR_NAME": "Alice",
                "GIT_AUTHOR_EMAIL": "alice@example.com",
                "GIT_COMMITTER_NAME": "Alice",
                "GIT_COMMITTER_EMAIL": "alice@example.com",
                "GIT_AUTHOR_DATE": commit_iso,
                "GIT_COMMITTER_DATE": commit_iso,
            }
        )
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), env=git_env, check=True, capture_output=True)
        (repo_dir / "app.py").write_text("print('v1')\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), env=git_env, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "feat: add sample highlight"],
            cwd=str(repo_dir),
            env=git_env,
            check=True,
            capture_output=True,
        )
        (repo_dir / "中文笔记.txt").write_text("dirty\n", encoding="utf-8")

    def test_full_multi_cli_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            home, env = _make_isolated_env(tmp_root, include_system_path=True)
            git_bin = shutil.which("git")
            self.assertIsNotNone(git_bin, "git must be installed to run git fixture test")
            fake_bin = tmp_root / "bin"
            fake_bin.mkdir()
            (fake_bin / "git").symlink_to(git_bin)
            env["PATH"] = str(fake_bin)

            repo_dir = home / "code" / "demo-proj"
            self._init_git_repo(repo_dir, "2026-06-01T00:55:00Z")

            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            codex_home = Path(env["CODEX_HOME"])
            claude_home = Path(env["CLAUDE_CONFIG_DIR"])
            grok_home = Path(env["GROK_HOME"])

            root_sid = "10000000-1111-4111-8111-000000000001"
            codex_sid = "20000000-2222-4222-8222-000000000002"
            ptolemy_sid = "20000000-2222-4222-8222-000000000003"
            hooke_sid = "20000000-2222-4222-8222-000000000004"
            claude_sid = "30000000-3333-4333-8333-000000000005"
            grok_sid = "40000000-4444-4444-8444-000000000006"
            ext_agy_sid = "50000000-5555-4555-8555-000000000007"
            later_sid = "60000000-6666-4666-8666-000000000008"
            curious_sid = "70000000-7777-4777-8777-000000000009"
            unlinked_sid = "80000000-8888-4888-8888-000000000010"

            brief_path = agy_home / "brain" / root_sid / "scratch" / "panel_brief.md"
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            brief_path.write_text("# Design Brief\n6 questions\n", encoding="utf-8")

            reply_k3 = agy_home / "brain" / root_sid / "scratch" / "reply_k3.md"
            _write_json(
                agy_home / "brain" / root_sid / "scratch" / "panel_panes.json",
                {
                    "panes": [
                        {"label": "Panel Codex", "pane_id": "%10", "session_id": codex_sid},
                        {"label": "Panel Claude K3", "pane_id": "%11", "reply_path": str(reply_k3)},
                        {"label": "Panel Grok", "pane_id": "%12", "session_id": grok_sid},
                    ]
                },
            )

            # 1. Root Agy
            _write_jsonl(
                agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-06-01T00:00:00Z", "content": "Design and ship highlight"},
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:02:00Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 5000,
                        "cache_read_tokens": 20000,
                        "output_tokens": 800,
                        "tool_calls": [
                            {"name": "write_file", "args": {"Path": str(brief_path), "Content": "brief"}},
                            {"name": "run_command", "args": {"CommandLine": f"git -C {repo_dir} status"}},
                        ],
                    },
                    {
                        "step_index": 20,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-06-01T00:58:00Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 2000,
                        "cache_read_tokens": 50000,
                        "output_tokens": 500,
                        "content": "Shipped commit.",
                    },
                ],
            )

            # 2. Closed Pane: Codex multi-turn reused session + 2 native subagents
            codex_rollout = codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-05-00-{codex_sid}.jsonl"
            _write_jsonl(
                codex_rollout,
                [
                    {"timestamp": "2026-06-01T00:05:00Z", "type": "session_meta", "payload": {"id": codex_sid, "cwd": str(repo_dir)}},
                    {"timestamp": "2026-06-01T00:05:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:05:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "max", "cwd": str(repo_dir)}},
                    {"timestamp": "2026-06-01T00:05:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": f"Read {brief_path} and answer"}},
                    {"timestamp": "2026-06-01T00:10:00Z", "type": "response_item", "payload": {"type": "function_call", "call_id": "fc1", "name": "shell", "arguments": "{\"cmd\":\"ls\"}"}},
                    {
                        "timestamp": "2026-06-01T00:20:00Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 2830000,
                                    "cached_input_tokens": 2702650,
                                    "cache_write_input_tokens": 0,
                                    "output_tokens": 34300,
                                    "reasoning_output_tokens": 19300,
                                }
                            },
                            "rate_limits": {"primary": {"used_percent": 94.0, "window_minutes": 10080}},
                        },
                    },
                    {"timestamp": "2026-06-01T00:20:26Z", "type": "event_msg", "payload": {"type": "task_complete", "duration_ms": 926000}},
                    # Turn 2: Reused for code review inside root window
                    {"timestamp": "2026-06-01T00:35:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:35:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": "Review the implementation"}},
                    {
                        "timestamp": "2026-06-01T00:49:40Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 9190000,
                                    "cached_input_tokens": 9000000,
                                    "cache_write_input_tokens": 0,
                                    "output_tokens": 55200,
                                    "reasoning_output_tokens": 30300,
                                }
                            },
                        },
                    },
                    {"timestamp": "2026-06-01T00:49:45Z", "type": "event_msg", "payload": {"type": "task_complete", "duration_ms": 885000}},
                ],
            )
            ptolemy_rollout = codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-36-00-{ptolemy_sid}.jsonl"
            _write_jsonl(
                ptolemy_rollout,
                [
                    {"timestamp": "2026-06-01T00:36:00Z", "type": "session_meta", "payload": {"id": ptolemy_sid, "cwd": str(repo_dir)}},
                    {"timestamp": "2026-06-01T00:36:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:36:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "max"}},
                    {"timestamp": "2026-06-01T00:41:55Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 2280000, "cached_input_tokens": 2180000, "cache_write_input_tokens": 0, "output_tokens": 11000, "reasoning_output_tokens": 4500}}}},
                    {"timestamp": "2026-06-01T00:42:00Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            hooke_rollout = codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-36-09-{hooke_sid}.jsonl"
            _write_jsonl(
                hooke_rollout,
                [
                    {"timestamp": "2026-06-01T00:36:09Z", "type": "session_meta", "payload": {"id": hooke_sid, "cwd": str(repo_dir), "source": {"subagent": {"thread_spawn": {"parent_thread_id": codex_sid, "agent_nickname": "Hooke", "agent_path": "/root/review_spec"}}}}},
                    {"timestamp": "2026-06-01T00:36:09Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:36:10Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "max"}},
                    {"timestamp": "2026-06-01T00:42:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 3170000, "cached_input_tokens": 3068560, "cache_write_input_tokens": 0, "output_tokens": 12900, "reasoning_output_tokens": 5000}}}},
                    {"timestamp": "2026-06-01T00:42:11Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            cdb = codex_home / "state_5.sqlite"
            cdb.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(cdb))
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, model TEXT, reasoning_effort TEXT, agent_nickname TEXT, agent_role TEXT, agent_path TEXT)")
            con.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (ptolemy_sid, str(ptolemy_rollout), str(repo_dir), "Review invariants", "gpt-6.2-astra", "max", "Ptolemy", "reviewer", "/root/review_invariants"))
            con.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, ?)", (codex_sid, ptolemy_sid, "completed"))
            con.commit()
            con.close()

            # 3. Closed Pane: Claude (streaming dedup + isMeta + customEndpoint + +84m exit-flush + subagent)
            claude_file = claude_home / "projects" / "-home-alice-code-demo-proj" / f"{claude_sid}.jsonl"
            _write_jsonl(
                claude_file,
                [
                    {"type": "api-request-route", "provider": "customEndpoint", "sessionId": claude_sid},
                    {"type": "user", "timestamp": "2026-06-01T00:05:00Z", "cwd": str(repo_dir), "sessionId": claude_sid, "message": {"role": "user", "content": f"Read {brief_path} and write {reply_k3}"}},
                    {"type": "api-request", "timestamp": "2026-06-01T00:05:01Z", "sessionId": claude_sid, "params": {"model": "kimi-k3", "output_config": {"effort": "max"}}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:05:20Z", "message": {"id": "msg_stream_1", "model": "kimi-k3", "content": [{"type": "thinking", "thinking": "hmm"}]}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:05:25Z", "message": {"id": "msg_stream_1", "model": "kimi-k3", "content": [{"type": "tool_use", "id": "tu_write_1", "name": "Write", "input": {"file_path": str(reply_k3)}}], "usage": {"input_tokens": 10000, "cache_read_input_tokens": 90000, "cache_creation_input_tokens": 0, "output_tokens": 45}}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:05:30Z", "message": {"id": "msg_stream_1", "model": "kimi-k3", "content": [{"type": "text", "text": "Done"}], "usage": {"input_tokens": 10000, "cache_read_input_tokens": 90000, "cache_creation_input_tokens": 0, "output_tokens": 120}}},
                    {"type": "user", "isMeta": True, "timestamp": "2026-06-01T00:10:00Z", "cwd": str(repo_dir), "sessionId": claude_sid, "message": {"role": "user", "content": "Output token limit hit. Resume directly."}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 619000, "timestamp": "2026-06-01T00:15:19Z", "cwd": str(repo_dir), "sessionId": claude_sid},
                    {"type": "last-prompt", "timestamp": "2026-06-01T01:40:00Z", "sessionId": claude_sid},
                    {"type": "cost-state", "timestamp": "2026-06-01T01:40:00Z", "sessionId": claude_sid, "totalCostUSD": 4.02},
                ],
            )
            _write_jsonl(
                claude_file.parent / claude_sid / "subagents" / "agent-check1.jsonl",
                [
                    {"type": "user", "timestamp": "2026-06-01T00:06:00Z", "cwd": str(repo_dir), "parentSessionId": claude_sid, "message": {"role": "user", "content": "Check edge case"}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:07:00Z", "parentSessionId": claude_sid, "message": {"id": "sub_msg_1", "model": "kimi-k3", "content": [{"type": "text", "text": "Checked"}], "usage": {"input_tokens": 500, "cache_read_input_tokens": 1500, "output_tokens": 50}}},
                ],
            )

            # 4. Closed Pane: Grok quartet (updated_at drift +80m ignored, costUsdTicks, permission wait)
            grok_dir = grok_home / "sessions" / "%2Fhome%2Falice%2Fcode%2Fdemo-proj" / grok_sid
            _write_json(
                grok_dir / "summary.json",
                {
                    "info": {"session_id": grok_sid, "cwd": str(repo_dir)},
                    "current_model_id": "grok-4.7",
                    "reasoning_effort": "xhigh",
                    "git_root_dir": str(repo_dir),
                    "updated_at": "2026-06-01T01:40:00Z",
                    "last_active_at": "2026-06-01T01:40:00Z",
                },
            )
            _write_json(grok_dir / "signals.json", {"toolCallCount": 84, "errorCount": 0, "toolFailureCount": 0})
            _write_jsonl(
                grok_dir / "events.jsonl",
                [
                    {"ts": "2026-06-01T00:05:00Z", "type": "turn_started", "turn_number": 0, "model_id": "grok-4.7"},
                    {"ts": "2026-06-01T00:06:00Z", "type": "permission_requested", "tool_name": "run_terminal_command"},
                    {"ts": "2026-06-01T00:06:12.500Z", "type": "permission_resolved", "tool_name": "run_terminal_command", "wait_ms": 12500},
                    {"ts": "2026-06-01T00:18:57Z", "type": "turn_ended", "outcome": "completed"},
                ],
            )
            t_grok_end = int(datetime(2026, 6, 1, 0, 18, 57, tzinfo=timezone.utc).timestamp())
            _write_jsonl(
                grok_dir / "updates.jsonl",
                [
                    {"timestamp": t_grok_end - 837, "params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"text": f"Analyze {brief_path}"}}}},
                    {"timestamp": t_grok_end, "params": {"update": {"sessionUpdate": "turn_completed", "elapsed_ms": 837000, "usage": {"inputTokens": 3951778, "cachedReadTokens": 3722624, "cacheCreationTokens": 0, "outputTokens": 57877, "reasoningTokens": 41349, "apiDurationMs": 813307, "costUsdTicks": 9067398800}}}},
                ],
            )

            # 5. External Agy with cross-session artifact redirect
            requested_reply = agy_home / "brain" / root_sid / "scratch" / "reply_agy.md"
            redirected_reply = agy_home / "brain" / ext_agy_sid / "scratch" / "reply_agy.md"
            _write_jsonl(
                agy_home / "brain" / ext_agy_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-06-01T00:05:00Z", "content": f"Read {brief_path} and write reply"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:10:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 4000, "cache_read_tokens": 30000, "output_tokens": 600, "tool_calls": [{"name": "write_file", "args": {"Path": str(requested_reply), "Content": "hi"}}]},
                    {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "ERROR", "error": f"files must be written to the correct artifact directory: {requested_reply}", "created_at": "2026-06-01T00:10:01Z", "content": "artifact directory boundary error"},
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:16:27Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 35000, "output_tokens": 400, "tool_calls": [{"name": "write_file", "args": {"Path": str(redirected_reply), "Content": "hi"}}]},
                ],
            )

            # 6. Later session & curious concurrent reader -> EXCLUDED!
            _write_jsonl(
                agy_home / "brain" / later_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-06-01T04:00:00Z", "content": f"Unrelated later check of {brief_path}"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T04:02:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / curious_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-06-01T00:12:00Z", "content": "Work on unrelated color palette task"},
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:13:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "read_file", "args": {"Path": str(brief_path)}}]},
                ],
            )

            # 7. Unlinked same-repo overlapping session -> candidates[] ONLY!
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-12-00-{unlinked_sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:12:00Z", "type": "session_meta", "payload": {"id": unlinked_sid, "cwd": str(repo_dir)}},
                    {"timestamp": "2026-06-01T00:12:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:12:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "high"}},
                    {"timestamp": "2026-06-01T00:12:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": "Unrelated bugfix"}},
                    {"timestamp": "2026-06-01T00:14:00Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )

            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            ok, errors, _warnings = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")

            actors_by_sid = {a["session_id"]: a for a in run["actors"]}
            for expected_sid in (root_sid, codex_sid, ptolemy_sid, hooke_sid, claude_sid, "agent-check1", grok_sid, ext_agy_sid):
                self.assertIn(expected_sid, actors_by_sid, f"Missing expected actor {expected_sid}")
            self.assertNotIn(later_sid, actors_by_sid)
            self.assertNotIn(curious_sid, actors_by_sid)
            self.assertNotIn(unlinked_sid, actors_by_sid)

            self.assertEqual(len(run["candidates"]), 1)
            self.assertEqual(run["candidates"][0]["session_id"], unlinked_sid)
            self.assertFalse(run["candidates"][0]["included"])

            # Codex 2-turn split + cumulative differencing + 1-hop Ptolemy/Hooke
            codex_aid = actors_by_sid[codex_sid]["actor_id"]
            self.assertEqual(actors_by_sid[codex_sid]["pane_id"], "%10")
            codex_spans = sorted([s for s in run["spans"] if s["actor_id"] == codex_aid], key=lambda s: s["started_at"])
            self.assertEqual(len(codex_spans), 2)
            self.assertEqual(codex_spans[0]["telemetry"]["tokens"]["prompt_total"], 2830000)
            self.assertEqual(codex_spans[0]["telemetry"]["tokens"]["input_uncached"], 127350)
            self.assertEqual(codex_spans[1]["telemetry"]["tokens"]["prompt_total"], 6360000)
            self.assertEqual(codex_spans[1]["telemetry"]["tokens"]["cache_read"], 6297350)
            self.assertEqual(actors_by_sid[ptolemy_sid]["parent_actor_id"], codex_aid)
            self.assertEqual(actors_by_sid[hooke_sid]["parent_actor_id"], codex_aid)

            # Claude dedup + effort + customEndpoint + mtime immunity
            claude_aid = actors_by_sid[claude_sid]["actor_id"]
            self.assertEqual(actors_by_sid[claude_sid]["canonical_key"], "claude:kimi-k3@max")
            self.assertEqual(actors_by_sid[claude_sid]["pane_id"], "%11")
            claude_spans = [s for s in run["spans"] if s["actor_id"] == claude_aid]
            self.assertEqual(len(claude_spans), 1)
            self.assertEqual(_to_utc_iso(claude_spans[0]["ended_at"]), "2026-06-01T00:15:19Z")
            self.assertEqual(claude_spans[0]["telemetry"]["tokens"]["input_uncached"], 10000)
            self.assertEqual(claude_spans[0]["telemetry"]["tokens"]["output_total"], 120)
            self.assertEqual(claude_spans[0]["telemetry"]["cost"]["usd"], 4.02)
            self.assertEqual(claude_spans[0]["telemetry"]["cost"]["provenance"], "client_estimated")

            # Grok quartet
            grok_aid = actors_by_sid[grok_sid]["actor_id"]
            grok_spans = [s for s in run["spans"] if s["actor_id"] == grok_aid]
            self.assertEqual(_to_utc_iso(grok_spans[0]["ended_at"]), "2026-06-01T00:18:57Z")
            self.assertEqual(grok_spans[0]["telemetry"]["wait_s"], 12.5)
            self.assertEqual(grok_spans[0]["telemetry"]["tokens"]["input_uncached"], 229154)
            self.assertAlmostEqual(grok_spans[0]["telemetry"]["cost"]["usd"], 0.90674, places=5)
            self.assertEqual(grok_spans[0]["telemetry"]["cost"]["provenance"], "provider_reported")

            # Git non-ASCII UTF-8 dirty file via -z (P2-09)
            self.assertEqual(len(run["repos"]), 1)
            self.assertEqual(run["repos"][0]["root"], "~/code/demo-proj")
            self.assertEqual(len(run["repos"][0]["commits"]), 1)
            self.assertIn("中文笔记.txt", run["repos"][0]["dirty_files"])

            # Zero raw $HOME leakage anywhere
            self.assertNotIn(str(home), json.dumps(run, ensure_ascii=False))


class TestRemainingFourClis(unittest.TestCase):
    """Test Kimi, DSH, Pi, and Mcode fixtures including P1-24, P2-12, P2-13, P2-14, P2-15."""

    def test_kimi_session_prefix_and_subagent_no_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            kimi_home = Path(env["KIMI_CODE_HOME"])
            sid = "a1111111-1111-4111-8111-111111111111"
            sdir = kimi_home / "sessions" / "wd_hash1" / f"session_{sid}"
            t0_ms = int(datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            _write_jsonl(
                sdir / "agents" / "main" / "wire.jsonl",
                [
                    {"type": "profile.bind", "agentId": "main", "modelAlias": "kimi-code/k3", "thinkingEffort": "max", "environmentDisclosure": {"cwd": str(home)}, "time": t0_ms},
                    {"type": "agent.turn.started", "turnId": 0, "time": t0_ms + 1000},
                    {"type": "turn.prompt", "input": [{"type": "text", "text": "Inspect telemetry"}], "time": t0_ms + 1000},
                    {"type": "usage.record", "model": "kimi-code/k3", "usage": {"inputOther": 4000, "inputCacheRead": 16000, "inputCacheCreation": 1000, "output": 500}, "time": t0_ms + 30000},
                    {"type": "turn.ended", "turnId": 0, "reason": "completed", "durationMs": 40000, "time": t0_ms + 41000},
                ],
            )
            _write_jsonl(
                sdir / "agents" / "agent-coder" / "wire.jsonl",
                [
                    {"type": "profile.bind", "agentId": "agent-coder", "modelAlias": "kimi-code/k3", "thinkingEffort": "high", "time": t0_ms + 5000},
                    {"type": "agent.turn.started", "turnId": 0, "time": t0_ms + 5000},
                    {"type": "usage.record", "model": "kimi-code/k3", "usage": {"inputOther": 1000, "inputCacheRead": 2000, "output": 200}, "time": t0_ms + 15000},
                    {"type": "turn.ended", "turnId": 0, "reason": "completed", "durationMs": 10000, "time": t0_ms + 15000},
                ],
            )
            # P2-13: query WITH session_ prefix works identically to bare UUID!
            run = collect.collect_run(session=f"kimi:session_{sid}", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            self.assertEqual(len(run["actors"]), 2)
            self.assertEqual(run["root_session"]["canonical_key"], "kimi:kimi-code/k3@max")

    def test_dsh_late_wait_result_isolated_to_initiating_turn(self) -> None:
        """P2-14: Interrupted ask_user_question in Turn 0 must NOT spill wait into Turn 1."""
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            dsh_home = Path(env["DSH_HOME"])
            sid = "b1111111-1111-4111-8111-111111111111"
            t0 = int(datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            _write_jsonl(
                dsh_home / "sessions" / "proj" / sid / "session.v4.jsonl",
                [
                    {"type": "session", "id": sid, "cwd": str(home), "createdAt": t0},
                    {"type": "request/header", "time": t0 + 100, "data": {"header": {"config": {"model": "deepseek-flash", "reasoningEffort": "max"}}}},
                    # Turn 0: ask_user_question at 1s, interrupted at 2s
                    {"type": "turn/start", "time": t0, "data": {"turn": 1}},
                    {"type": "tool/call", "time": t0 + 1000, "data": {"callId": "old_q", "name": "ask_user_question", "arguments": "{}"}},
                    {"type": "turn/end", "time": t0 + 2000, "data": {"turn": 1, "reason": {"kind": "interrupted"}}},
                    # Turn 1: starts at 2000s, receives stale tool/result for old_q at 2001s, ends at 2010s
                    {"type": "turn/start", "time": t0 + 2000_000, "data": {"turn": 2}},
                    {"type": "tool/result", "time": t0 + 2001_000, "data": {"callId": "old_q", "message": {"toolCallId": "old_q", "isError": False}}},
                    {"type": "assistant/message", "time": t0 + 2009_000, "data": {"message": {"source": {"model": "deepseek-flash"}}, "usage": {"inputTokens": 3000, "cacheReadTokens": 1000, "outputTokens": 200}}},
                    {"type": "turn/end", "time": t0 + 2010_000, "data": {"turn": 2, "reason": {"kind": "completed"}}},
                ],
            )
            run = collect.collect_run(session=f"dsh:{sid}", episode="last", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            self.assertEqual(run["timing"]["wall_s"], 10)
            self.assertEqual(run["timing"]["human_wait_s"], 0)

    def test_pi_full_path_parent_session_and_error_stop_reason(self) -> None:
        """P2-12 + P2-15: Pi full-path parentSession resolves child; assistant stopReason=error != tool_error."""
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            pi_home = Path(env["PI_HOME"])
            sid = "c1111111-1111-4111-8111-111111111111"
            child_sid = "c2222222-2222-4222-8222-222222222222"
            pdir = pi_home / "sessions" / "proj"
            parent_file = pdir / f"2026-06-01T00-00-00Z_{sid}.jsonl"
            _write_jsonl(
                parent_file,
                [
                    {"type": "session", "id": sid, "timestamp": "2026-06-01T00:00:00Z", "cwd": str(home)},
                    {"type": "model_change", "modelId": "gpt-5.6-luna", "timestamp": "2026-06-01T00:00:01Z"},
                    {"type": "thinking_level_change", "thinkingLevel": "max", "timestamp": "2026-06-01T00:00:01Z"},
                    {"type": "message", "timestamp": "2026-06-01T00:00:10Z", "message": {"role": "user", "content": [{"type": "text", "text": "Run task"}]}},
                    {"type": "message", "timestamp": "2026-06-01T00:01:10Z", "message": {"role": "assistant", "model": "gpt-5.6-luna", "isError": True, "stopReason": "error", "usage": {"input": 10000, "output": 500, "cacheRead": 5000, "cost": {"total": 0.125, "totalFromProvider": True}}}},
                ],
            )
            _write_jsonl(
                pdir / f"2026-06-01T00-00-20Z_{child_sid}.jsonl",
                [
                    # Full file path parentSession (P2-12!)
                    {"type": "session", "id": child_sid, "parentSession": str(parent_file), "timestamp": "2026-06-01T00:00:20Z", "cwd": str(home)},
                    {"type": "message", "timestamp": "2026-06-01T00:00:25Z", "message": {"role": "user", "content": [{"type": "text", "text": "Sub"}]}},
                    {"type": "message", "timestamp": "2026-06-01T00:00:45Z", "message": {"role": "assistant", "model": "gpt-5.6-luna", "usage": {"input": 2000, "output": 100, "cacheRead": 0, "cost": {"total": 0.0, "totalFromProvider": False}}}},
                ],
            )

            run = collect.collect_run(session=f"pi:{sid}", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            self.assertEqual(len(run["actors"]), 2)
            child_actor = [a for a in run["actors"] if a["session_id"] == child_sid][0]
            self.assertEqual(child_actor["provenance"], "native_child")
            self.assertEqual(child_actor["parent_actor_id"], f"pi:{sid[:8]}")
            # P2-15: assistant isError/stopReason=error -> outcome=failed, tool_errors=0!
            self.assertEqual(run["outcome"], "failed")
            root_span = [s for s in run["spans"] if s["actor_id"] == f"pi:{sid[:8]}"][0]
            self.assertEqual(root_span["telemetry"]["tool_errors"], 0)

    def test_mcode_questionnaire_interval_matching_and_token_cost_dedup(self) -> None:
        """P1-24: Questionnaire matched by interval (not dumped on last turn); message vs SQLite dedup by presence."""
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            mcode_home = Path(env["MINIMAX_DATA_DIR"])
            sid = "d1111111-1111-4111-8111-111111111111"
            t0 = int(datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

            pdir = mcode_home / "v2" / "sessions" / "2026" / "06" / "01" / f"ts-session_{sid}"
            _write_json(pdir / "manifest.json", {"sessionId": sid, "workspaceDir": str(home), "title": "Mcode run"})
            _write_jsonl(
                pdir / "messages.jsonl",
                [
                    # Turn 1: 0..50s with cacheRead=80, input=0, output=0 (and no cost in message!)
                    {"turn_id": "turn_1", "message": {"role": "user", "timestamp": t0, "content": [{"type": "text", "text": "Turn 1"}]}},
                    {"turn_id": "turn_1", "message": {"role": "assistant", "timestamp": t0 + 50_000, "model": "MiniMax-M4", "usage": {"input": 0, "cacheRead": 80, "output": 0, "cost": {"total": 0}}}},
                    # Turn 2: 2000..2010s
                    {"turn_id": "turn_2", "message": {"role": "user", "timestamp": t0 + 2000_000, "content": [{"type": "text", "text": "Turn 2"}]}},
                    {"turn_id": "turn_2", "message": {"role": "assistant", "timestamp": t0 + 2010_000, "model": "MiniMax-M4", "usage": {"input": 50, "cacheRead": 0, "output": 10}}},
                ],
            )
            db_path = mcode_home / "v2" / "sqlite" / "runtime-state.sqlite"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(db_path))
            con.execute("CREATE TABLE local_runtime_sessions (session_id TEXT PRIMARY KEY, agent_name TEXT, parent_session_id TEXT, workspace_dir TEXT, project_workspace_dir TEXT, title TEXT, extra_data_json TEXT)")
            con.execute("CREATE TABLE local_runtime_token_usage (id INTEGER PRIMARY KEY, session_id TEXT, turn_id TEXT, model TEXT, ts INTEGER, input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, cost_usd REAL)")
            con.execute("CREATE TABLE questionnaire_requests (request_id TEXT PRIMARY KEY, session_id TEXT, created_at INTEGER, answered_at INTEGER, dismissed_at INTEGER)")
            con.execute("INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?)", (sid, "main", None, str(home), str(home), "Mcode run", "{}"))
            con.execute("INSERT INTO local_runtime_token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (1, sid, "turn_1", "MiniMax-M4", t0 + 50_000, 0, 0, 0, 80, 0, 0.121))
            # Questionnaire occurred in Turn 1 (5..45s), NOT Turn 2!
            con.execute("INSERT INTO questionnaire_requests VALUES (?, ?, ?, ?, ?)", ("q1", sid, t0 + 5000, t0 + 45000, None))
            con.commit()
            con.close()

            # Selecting last (Turn 2) MUST have human_wait_s == 0!
            run_last = collect.collect_run(session=f"mcode:{sid}", episode="last", env=env)
            self.assertEqual(run_last["timing"]["wall_s"], 10)
            self.assertEqual(run_last["timing"]["human_wait_s"], 0)

            # Selecting Turn 1 (0:0): cache_read == 80 (NOT 160!) AND cost == 0.121 from SQLite!
            run_t1 = collect.collect_run(session=f"mcode:{sid}", episode="0:0", env=env)
            self.assertEqual(run_t1["timing"]["human_wait_s"], 40)
            tok = run_t1["spans"][0]["telemetry"]["tokens"]
            self.assertEqual(tok["cache_read"], 80)
            self.assertEqual(run_t1["spans"][0]["telemetry"]["cost"]["usd"], 0.121)


class TestSecurityBoundariesAndRegressions(unittest.TestCase):
    """Dedicated regressions for P1-02, P1-04, P1-06, P1-11..P1-23, P2-05..P2-17."""

    def test_p1_02_secret_sanitization_and_file_uri_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            sid = "e1111111-1111-4111-8111-111111111111"
            fake_bearer = "Bearer " + "A" * 32
            fake_sk = "sk-" + "X" * 40
            fake_proj_sk = "sk-proj-" + "Y" * 24
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "session_meta", "payload": {"id": sid, "cwd": str(home)}},
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": f"Check file://{home}/proj with {fake_proj_sk}"}},
                    {"timestamp": "2026-06-01T00:00:02Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"call_id": "c1", "type": "CommandExecution", "exit_code": 1, "command": f"curl -H 'Authorization: {fake_bearer}' -H '{fake_sk}' https://example.invalid"}}},
                    {"timestamp": "2026-06-01T00:00:05Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            run = collect.collect_run(session=f"codex:{sid}", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            raw = json.dumps(run, ensure_ascii=False)
            self.assertNotIn(fake_bearer, raw)
            self.assertNotIn(fake_sk, raw)
            self.assertNotIn(fake_proj_sk, raw)
            self.assertNotIn(f"file://{home}", raw)
            self.assertIn("file://~/proj", raw)

    def test_p1_04_git_always_disables_optional_locks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=True)
            calls: list[tuple[list[str], dict[str, str]]] = []
            real_run = subprocess.run

            def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
                if cmd and Path(cmd[0]).name == "git":
                    calls.append((list(cmd), dict(kwargs.get("env") or {})))
                return real_run(cmd, *args, **kwargs)

            with mock.patch("collect.subprocess.run", side_effect=_spy_run):
                collect._run_git(home, ["status", "--porcelain", "-z"], env)
            self.assertEqual(len(calls), 1)
            cmd_args, call_env = calls[0]
            self.assertIn("--no-optional-locks", cmd_args)
            self.assertEqual(call_env.get("GIT_OPTIONAL_LOCKS"), "0")

    def test_p1_06_deterministic_collision_free_run_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            sid1 = "abcd1111-1111-4111-8111-000000000001"
            sid2 = "abcd1111-1111-4111-8111-000000000002"
            for sid in (sid1, sid2):
                _write_jsonl(
                    codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid}.jsonl",
                    [
                        {"timestamp": "2026-06-01T00:00:00Z", "type": "session_meta", "payload": {"id": sid, "cwd": str(home)}},
                        {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                        {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                        {"timestamp": "2026-06-01T00:33:20Z", "type": "event_msg", "payload": {"type": "task_started"}},
                        {"timestamp": "2026-06-01T00:33:30Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    ],
                )
            r1_a = collect.collect_run(session=f"codex:{sid1}", episode="0:0", env=env)
            r1_b = collect.collect_run(session=f"codex:{sid1}", episode="0:0", env=env)
            r1_all = collect.collect_run(session=f"codex:{sid1}", episode="all", env=env)
            r2_a = collect.collect_run(session=f"codex:{sid2}", episode="0:0", env=env)
            self.assertEqual(r1_a["run_id"], r1_b["run_id"])
            self.assertNotEqual(r1_a["run_id"], r1_all["run_id"])
            self.assertNotEqual(r1_a["run_id"], r2_a["run_id"])
            self.assertTrue(schema.is_safe_run_id(r1_a["run_id"]))

    def test_p1_11_and_p2_03_empty_unreadable_reversed_and_missing_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            sid = "f1111111-1111-4111-8111-111111111111"
            empty_sid = "f2222222-2222-4222-8222-222222222222"
            zst_sid = "f3333333-3333-4333-8333-333333333333"
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            empty_p = codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{empty_sid}.jsonl"
            empty_p.parent.mkdir(parents=True, exist_ok=True)
            empty_p.write_text("", encoding="utf-8")

            zst_p = codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{zst_sid}.jsonl.zst"
            zst_p.write_bytes(b"fake-zst")

            # Reversed --since > --until -> CollectionError (exit 1)
            with self.assertRaises(collect.CollectionError):
                collect.collect_run(session=f"codex:{sid}", since="2026-06-01T00:02:00Z", until="2026-06-01T00:01:00Z", env=env)
            # Non-overlapping window -> TargetNotFoundError (exit 2)
            with self.assertRaises(collect.TargetNotFoundError):
                collect.collect_run(session=f"codex:{sid}", since="2026-06-01T00:01:40Z", until="2026-06-01T00:01:50Z", env=env)
            # Empty transcript -> TargetNotFoundError (exit 2)
            with self.assertRaises(collect.TargetNotFoundError):
                collect.collect_run(session=f"codex:{empty_sid}", env=env)
            # Missing zstd -> TargetNotFoundError (exit 2)
            with self.assertRaises(collect.TargetNotFoundError):
                collect.collect_run(session=f"codex:{zst_sid}", env=env)
            # Missing session -> TargetNotFoundError (exit 2)
            with self.assertRaises(collect.TargetNotFoundError):
                collect.collect_run(session="agy:99999999-9999-4999-8999-999999999999", env=env)

    def test_p1_12_episode_scoped_model_title_and_cross_model_lane_split(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            sid = "12121212-1111-4111-8111-111111111111"
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "session_meta", "payload": {"id": sid, "cwd": str(home)}},
                    # Turn 0: alpha@low, Title A
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:01Z", "type": "turn_context", "payload": {"model": "alpha", "effort": "low"}},
                    {"timestamp": "2026-06-01T00:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Title A"}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    # Turn 1: beta@high, Title B
                    {"timestamp": "2026-06-01T00:20:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:20:01Z", "type": "turn_context", "payload": {"model": "beta", "effort": "high"}},
                    {"timestamp": "2026-06-01T00:20:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Title B"}},
                    {"timestamp": "2026-06-01T00:20:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    # Turn 2: gamma@max, Title C
                    {"timestamp": "2026-06-01T00:40:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:40:01Z", "type": "turn_context", "payload": {"model": "gamma", "effort": "max"}},
                    {"timestamp": "2026-06-01T00:40:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Title C"}},
                    {"timestamp": "2026-06-01T00:40:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            r0 = collect.collect_run(session=f"codex:{sid}", episode="0:0", env=env)
            self.assertEqual(r0["root_session"]["canonical_key"], "codex:alpha@low")
            self.assertEqual(r0["title"], "Title A")

            rlast = collect.collect_run(session=f"codex:{sid}", episode="last", env=env)
            self.assertEqual(rlast["root_session"]["canonical_key"], "codex:gamma@max")
            self.assertEqual(rlast["title"], "Title C")

            rall = collect.collect_run(session=f"codex:{sid}", episode="all", env=env)
            self.assertEqual(len(rall["actors"]), 3)
            self.assertEqual(len({a["lane_key"] for a in rall["actors"]}), 1)
            self.assertEqual({a["canonical_key"] for a in rall["actors"]}, {"codex:alpha@low", "codex:beta@high", "codex:gamma@max"})

    def test_p1_13_tier2_excludes_unrelated_later_turn_on_reused_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            codex_home = Path(env["CODEX_HOME"])
            root_sid = "13131313-1111-4111-8111-111111111111"
            ext_sid = "13131313-2222-4222-8222-222222222222"
            brief = agy_home / "brain" / root_sid / "scratch" / "panel_brief.md"
            brief.parent.mkdir(parents=True, exist_ok=True)
            brief.write_text("# Brief\n", encoding="utf-8")

            _write_jsonl(
                agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Go"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:00:05Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20, "tool_calls": [{"name": "write_file", "args": {"Path": str(brief), "Content": "b"}}]},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:40Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20},
                ],
            )
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-10-{ext_sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:11Z", "type": "event_msg", "payload": {"type": "user_message", "message": f"Read {brief}"}},
                    {"timestamp": "2026-06-01T00:00:19Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 50}}}},
                    {"timestamp": "2026-06-01T00:00:20Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    # Unrelated Turn 2 starting at 135s (> window_end=100s) with 9999 tokens -> MUST BE EXCLUDED!
                    {"timestamp": "2026-06-01T00:02:15Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:02:16Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Completely unrelated task"}},
                    {"timestamp": "2026-06-01T00:09:55Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 10499, "cached_input_tokens": 0, "output_tokens": 500}}}},
                    {"timestamp": "2026-06-01T00:10:00Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            self.assertEqual(run["timing"]["wall_s"], 100)
            ext_spans = [s for s in run["spans"] if s["actor_id"].startswith(f"codex:{ext_sid[:8]}")]
            self.assertEqual(len(ext_spans), 1)
            self.assertEqual(ext_spans[0]["telemetry"]["tokens"]["prompt_total"], 500)

    def test_p1_14_cross_window_pane_isolation_and_active_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            home, env = _make_isolated_env(tmp_root, include_system_path=False)
            # Note: disable isolation flag so live sibling code path executes under mocked CLI!
            env["AIPANE_POSTMORTEM_ISOLATED"] = "0"
            env["HOME"] = os.environ.get("HOME", str(home))
            env["TMUX_PANE"] = "%1"  # Caller is in window @1!
            sid_root = "14141414-1111-4111-8111-111111111111"
            sid_other_win = "14141414-2222-4222-8222-222222222222"

            # Put root log in an isolated profile directory only discoverable via active_path!
            profile_log = tmp_root / "custom_profile" / "brain" / sid_root / ".system_generated" / "logs" / "transcript_full.jsonl"
            _write_jsonl(
                profile_log,
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Custom profile task"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:00Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100},
                ],
            )
            other_log = tmp_root / "other_profile" / "brain" / sid_other_win / ".system_generated" / "logs" / "transcript_full.jsonl"
            _write_jsonl(
                other_log,
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:10Z", "content": "Other window"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:00:50Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100},
                ],
            )

            mock_bin = tmp_root / "mockbin"
            mock_bin.mkdir()
            mock_cli = mock_bin / "aipane-sessions"
            mock_cli.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "args = sys.argv[1:]\n"
                "if '--pane' in args:\n"
                f"    print(json.dumps({{'panes': [{{'pane_id': '%99', 'window_id': '@99', 'agent': 'antigravity', 'session_id': '{sid_root}', 'active_path': {str(profile_log)!r}}}]}}))\n"
                "elif '--siblings' in args:\n"
                "    # Return a pane from window @1 even if queried for @99 -> collector must reject mismatched window_id!\n"
                f"    print(json.dumps({{'panes': [{{'pane_id': '%2', 'window_id': '@1', 'agent': 'antigravity', 'session_id': '{sid_other_win}', 'active_path': {str(other_log)!r}}}]}}))\n",
                encoding="utf-8",
            )
            mock_cli.chmod(mock_cli.stat().st_mode | stat.S_IEXEC)
            env["PATH"] = str(mock_bin)

            run = collect.collect_run(pane="%99", env=env)
            sids = {a["session_id"] for a in run["actors"]}
            self.assertIn(sid_root, sids)
            self.assertNotIn(sid_other_win, sids)

    def test_p1_15_bfs_root_swarm_child_grandchild_and_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            root_sid = "15151515-1111-4111-8111-111111111111"
            worker_sid = "15151515-2222-4222-8222-222222222222"
            grand_sid = "15151515-3333-4333-8333-333333333333"

            for sid, ts0, ts1 in (
                (root_sid, "2026-06-01T00:00:00Z", "2026-06-01T00:02:00Z"),
                (worker_sid, "2026-06-01T00:00:10Z", "2026-06-01T00:01:30Z"),
                (grand_sid, "2026-06-01T00:00:20Z", "2026-06-01T00:01:00Z"),
            ):
                _write_jsonl(
                    agy_home / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                    [
                        {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": ts0, "content": f"Task {sid[:8]}"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": ts1, "model": "gemini-4-neon-xhigh", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50},
                    ],
                )
            _write_json(
                agy_home / "brain" / root_sid / ".system_generated" / "swarm" / "members.json",
                {"members": {"w1": {"conversation_id": worker_sid, "role": "worker", "applied_model": "gemini-4-neon-xhigh"}}},
            )
            _write_json(
                agy_home / "brain" / worker_sid / ".system_generated" / "subagents" / f"{grand_sid}.json",
                {"conversationId": grand_sid, "subagentDescriptor": {"role": "helper"}, "spawnStepIndex": 1},
            )
            # Introduce a cycle back to root_sid to verify termination!
            _write_json(
                agy_home / "brain" / grand_sid / ".system_generated" / "subagents" / f"{root_sid}.json",
                {"conversationId": root_sid, "subagentDescriptor": {"role": "cycle"}, "spawnStepIndex": 1},
            )

            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            by_sid = {a["session_id"]: a for a in run["actors"]}
            self.assertEqual(set(by_sid.keys()), {root_sid, worker_sid, grand_sid})
            self.assertEqual(by_sid[grand_sid]["parent_actor_id"], by_sid[worker_sid]["actor_id"])

    def test_p1_16_swarm_wait_excluded_and_rework_round_split(self) -> None:
        """P1-16 + Dogfood #1/#4: swarm_wait excluded from active_compute_s & non-overlapping Prep/Swarm/Ship."""
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            root_sid = "16161616-1111-4111-8111-111111111111"
            worker_sid = "16161616-2222-4222-8222-222222222222"

            _write_jsonl(
                agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Dispatch swarm"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:00:01Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "swarm_wait", "args": {"since": 1}}]},
                    {"step_index": 2, "type": "GENERIC", "status": "DONE", "created_at": "2026-06-01T00:00:02Z", "content": "Created At: 2026-06-01T00:00:02Z\nCompleted At: 2026-06-01T00:01:32Z\nWoke up"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:32Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100},
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:40Z", "model": "gemini-4-neon-xhigh", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / worker_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-06-01T00:00:10Z", "content": "Work"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:30Z", "model": "gemini-4-neon-xhigh", "input_tokens": 2000, "cache_read_tokens": 0, "output_tokens": 200},
                ],
            )
            _write_json(
                agy_home / "brain" / root_sid / ".system_generated" / "swarm" / "members.json",
                {"members": {"builder": {"conversation_id": worker_sid, "role": "worker", "applied_model": "gemini-4-neon-xhigh"}}},
            )

            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            self.assertEqual(run["timing"]["wall_s"], 100)
            # Active compute = prep(2s) + swarm(80s) + ship(8s) = 90s (NOT 172s!)
            self.assertEqual(run["timing"]["active_compute_s"], 90)
            self.assertEqual(run["timing"]["human_wait_s"], 0)
            phases = run["topology"]["phases"]
            self.assertEqual([p["category"] for p in phases], ["prep", "build", "ship"])
            self.assertEqual(phases[0]["duration_s"], 2)
            self.assertEqual(phases[1]["duration_s"], 80)
            self.assertEqual(phases[2]["duration_s"], 8)

    def test_p1_17_unlabeled_idle_gap_not_active_or_human_wait_and_concurrent_wait_union(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            sid = "17171717-1111-4111-8111-111111111111"
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    {"timestamp": "2026-06-01T00:33:20Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:33:30Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            run = collect.collect_run(session=f"codex:{sid}", episode="all", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            self.assertEqual(run["timing"]["wall_s"], 2010)
            self.assertEqual(run["timing"]["active_compute_s"], 20)
            self.assertEqual(run["timing"]["human_wait_s"], 0)

    def test_p1_18_and_p1_19_concurrency_width_blocking_critical_and_zero_tie_straggler(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            root_sid = "18181818-1111-4111-8111-111111111111"
            c1_sid = "18181818-2222-4222-8222-222222222221"
            c2_sid = "18181818-2222-4222-8222-222222222222"

            # Case 1: Root direct parallel children A (0..60s) & B (55..90s) -> width=2, blocking critical=B!
            _write_jsonl(
                agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Run 2 children"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:35Z", "model": "gemini-4-neon-xhigh", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / c1_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "A"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / c2_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:55Z", "content": "B"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:30Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )
            sub_dir = agy_home / "brain" / root_sid / ".system_generated" / "subagents"
            _write_json(sub_dir / f"{c1_sid}.json", {"conversationId": c1_sid, "subagentDescriptor": {"role": "child-a"}, "spawnStepIndex": 0})
            _write_json(sub_dir / f"{c2_sid}.json", {"conversationId": c2_sid, "subagentDescriptor": {"role": "child-b"}, "spawnStepIndex": 0})

            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            self.assertEqual(run["topology"]["fanout_width_max"], 2)
            fanout_ph = [p for p in run["topology"]["phases"] if p["topology"] == "fanout"][0]
            crit_spans = [s for s in run["spans"] if s["span_id"] in run["timing"]["critical_path"] and s["phase_id"] == fanout_ph["id"]]
            self.assertEqual(len(crit_spans), 1)
            by_sid = {a["session_id"]: a for a in run["actors"]}
            # B ends at 90s (> A's 60s), so B is the blocking critical span!
            self.assertEqual(crit_spans[0]["actor_id"], by_sid[c2_sid]["actor_id"])

            # Case 2 (P1-19): Tied parallel durations (both 10..70s) -> ZERO stragglers!
            _write_jsonl(
                agy_home / "brain" / c1_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:10Z", "content": "A"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:10Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / c2_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:10Z", "content": "B"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:10Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )
            run_tie = collect.collect_run(session=f"agy:{root_sid}", env=env)
            self.assertEqual(run_tie["timing"]["stragglers"], [])
            self.assertFalse(any(s["is_straggler"] for s in run_tie["spans"]))

            # Case 3 (P1-18): Non-overlapping A (0..10s) and B (50..60s) -> fanout_width_max == 1!
            _write_jsonl(
                agy_home / "brain" / c1_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "A"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:00:10Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / c2_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:50Z", "content": "B"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )
            run_serial = collect.collect_run(session=f"agy:{root_sid}", env=env)
            self.assertEqual(run_serial["topology"]["fanout_width_max"], 1)

    def test_p1_20_and_p1_21_codex_none_tokens_and_mixed_total_last_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            sid_none = "20202020-1111-4111-8111-111111111111"
            sid_mix = "21212121-1111-4111-8111-111111111111"

            # P1-20: No token_count -> None tokens + tokens_unavailable gap
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid_none}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            r_none = collect.collect_run(session=f"codex:{sid_none}", env=env)
            tok = r_none["spans"][0]["telemetry"]["tokens"]
            self.assertIsNone(tok["prompt_total"])
            self.assertIsNone(tok["output_total"])
            self.assertIn("tokens_unavailable", {g["code"] for g in r_none["coverage_gaps"]})

            # P1-21: Turn 1 total=100, Turn 2 last=30, Turn 3 total=150 -> 100, 30, 20!
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid_mix}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10}}}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    {"timestamp": "2026-06-01T00:01:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:01:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 30, "cached_input_tokens": 0, "output_tokens": 5}}}},
                    {"timestamp": "2026-06-01T00:01:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    {"timestamp": "2026-06-01T00:02:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:02:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 150, "cached_input_tokens": 0, "output_tokens": 25}}}},
                    {"timestamp": "2026-06-01T00:02:10Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            r_mix = collect.collect_run(session=f"codex:{sid_mix}", episode="all", env=env)
            prompts = [s["telemetry"]["tokens"]["prompt_total"] for s in r_mix["spans"]]
            self.assertEqual(prompts, [100, 30, 20])

    def test_p1_22_and_p1_23_claude_missing_first_usage_and_no_cost_proration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            claude_home = Path(env["CLAUDE_CONFIG_DIR"])
            sid = "22232223-1111-4111-8111-111111111111"
            _write_jsonl(
                claude_home / "projects" / "proj" / f"{sid}.jsonl",
                [
                    {"type": "user", "timestamp": "2026-06-01T00:00:00Z", "cwd": str(home), "message": {"role": "user", "content": "Turn 1"}},
                    # First chunk has NO usage; final chunk has input=11, output=3 -> must NOT double-count!
                    {"type": "assistant", "timestamp": "2026-06-01T00:00:01Z", "message": {"id": "msg_x", "model": "claude-sonnet", "content": [{"type": "thinking", "thinking": "..."}]}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:00:05Z", "message": {"id": "msg_x", "model": "claude-sonnet", "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 11, "cache_read_input_tokens": 0, "output_tokens": 3}}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 5000, "timestamp": "2026-06-01T00:00:05Z"},
                    # Turn 2 -> session has 2 turns and totalCostUSD=10 without provider -> must NOT prorate!
                    {"type": "user", "timestamp": "2026-06-01T00:01:00Z", "cwd": str(home), "message": {"role": "user", "content": "Turn 2"}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:01:05Z", "message": {"id": "msg_y", "model": "claude-sonnet", "content": [{"type": "text", "text": "ok2"}], "usage": {"input_tokens": 33, "cache_read_input_tokens": 0, "output_tokens": 9}}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 5000, "timestamp": "2026-06-01T00:01:05Z"},
                    {"type": "cost-state", "timestamp": "2026-06-01T00:05:00Z", "totalCostUSD": 10.0},
                ],
            )
            run = collect.collect_run(session=f"claude:{sid}", episode="all", env=env)
            self.assertEqual(run["spans"][0]["telemetry"]["tokens"]["input_uncached"], 11)
            self.assertEqual(run["spans"][0]["telemetry"]["tokens"]["output_total"], 3)
            self.assertIsNone(run["spans"][0]["telemetry"]["cost"]["usd"])
            self.assertEqual(run["spans"][0]["telemetry"]["cost"]["provenance"], "unavailable")
            self.assertIn("claude_session_cost_not_per_turn", {g["code"] for g in run["coverage_gaps"]})

    def test_claude_assistant_prefers_requested_model_over_message_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            claude_home = Path(env["CLAUDE_CONFIG_DIR"])
            sid = "22242224-1111-4111-8111-111111111111"
            _write_jsonl(
                claude_home / "projects" / "proj" / f"{sid}.jsonl",
                [
                    {"type": "user", "timestamp": "2026-06-01T00:00:00Z", "cwd": str(home), "message": {"role": "user", "content": "Turn 1"}},
                    {"type": "api-request", "timestamp": "2026-06-01T00:00:01Z", "params": {"model": "minimax/deepseek-flash", "output_config": {"effort": "high"}}},
                    # requestedModel preserves the gateway alias even when upstream echoes DeepSeek-Flash
                    {"type": "assistant", "timestamp": "2026-06-01T00:00:05Z", "requestedModel": "minimax/deepseek-flash", "message": {"id": "msg_1", "model": "DeepSeek-Flash", "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 20, "cache_read_input_tokens": 0, "output_tokens": 5}}},
                    # Synthetic error/placeholder row must NOT clobber the observed real model
                    {"type": "assistant", "timestamp": "2026-06-01T00:00:06Z", "requestedModel": "<synthetic>", "message": {"id": "msg_syn", "model": "<synthetic>", "content": [{"type": "text", "text": "interrupted"}]}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 6000, "timestamp": "2026-06-01T00:00:06Z"},
                    # Turn 2: blank/unknown requestedModel falls back cleanly to message.model
                    {"type": "user", "timestamp": "2026-06-01T00:01:00Z", "cwd": str(home), "message": {"role": "user", "content": "Turn 2"}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:01:05Z", "requestedModel": "   ", "message": {"id": "msg_2", "model": "deepseek-flash", "content": [{"type": "text", "text": "ok2"}], "usage": {"input_tokens": 10, "cache_read_input_tokens": 0, "output_tokens": 4}}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 5000, "timestamp": "2026-06-01T00:01:05Z"},
                ],
            )
            run = collect.collect_run(session=f"claude:{sid}", episode="all", env=env)
            actors_by_id = {a["actor_id"]: a for a in run["actors"]}
            self.assertEqual(
                actors_by_id[run["spans"][0]["actor_id"]]["canonical_key"],
                "claude:minimax/deepseek-flash@high",
            )
            self.assertEqual(
                actors_by_id[run["spans"][1]["actor_id"]]["canonical_key"],
                "claude:deepseek-flash@high",
            )
            self.assertEqual(run["root_session"]["model"], "deepseek-flash")

            # Single-turn session where upstream echoes DeepSeek-Flash keeps requestedModel on root_session too
            sid2 = "22252225-1111-4111-8111-111111111111"
            _write_jsonl(
                claude_home / "projects" / "proj" / f"{sid2}.jsonl",
                [
                    {"type": "user", "timestamp": "2026-06-01T00:00:00Z", "cwd": str(home), "message": {"role": "user", "content": "Only turn"}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:00:05Z", "requestedModel": "minimax/deepseek-flash", "message": {"id": "msg_a", "model": "DeepSeek-Flash", "content": [{"type": "text", "text": "done"}], "usage": {"input_tokens": 12, "cache_read_input_tokens": 0, "output_tokens": 3}}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 5000, "timestamp": "2026-06-01T00:00:05Z"},
                ],
            )
            run2 = collect.collect_run(session=f"claude:{sid2}", episode="all", env=env)
            actors2 = {a["actor_id"]: a for a in run2["actors"]}
            self.assertEqual(run2["root_session"]["model"], "minimax/deepseek-flash")
            self.assertEqual(run2["root_session"]["canonical_key"], "claude:minimax/deepseek-flash")
            self.assertEqual(
                actors2[run2["spans"][0]["actor_id"]]["canonical_key"],
                "claude:minimax/deepseek-flash",
            )

    def test_p2_05_p2_07_p2_10_p2_11_p2_15_p2_16_p2_17_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            home, env = _make_isolated_env(tmp_root, include_system_path=False)
            codex_home = Path(env["CODEX_HOME"])
            grok_home = Path(env["GROK_HOME"])

            # P2-05 + P2-11 + P2-15: Codex in archived_sessions + AGENTS context skipped + call_id error dedup + turn_aborted
            sid_arch = "25252525-1111-4111-8111-111111111111"
            arch_jsonl = codex_home / "archived_sessions" / f"rollout-2026-06-01T00-00-00-{sid_arch}.jsonl"
            _write_jsonl(
                arch_jsonl,
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "session_meta", "payload": {"id": sid_arch, "cwd": str(home)}},
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": "# AGENTS.md instructions for repo"}},
                    {"timestamp": "2026-06-01T00:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "请审查仓库中的 aipane-postmortem 技能"}},
                    {"timestamp": "2026-06-01T00:00:03Z", "type": "response_item", "payload": {"type": "function_call", "call_id": "call_dup", "name": "shell", "arguments": "{\"cmd\":\"false\"}"}},
                    {"timestamp": "2026-06-01T00:00:04Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"call_id": "call_dup", "exit_code": 1}}},
                    {"timestamp": "2026-06-01T00:00:04Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "call_dup", "output": "Process exited with code 1"}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "turn_aborted"}},
                ],
            )
            # Duplicate .zst twin beside .jsonl -> must NOT double-read!
            (codex_home / "archived_sessions" / f"rollout-2026-06-01T00-00-00-{sid_arch}.jsonl.zst").write_bytes(b"unused")

            r_arch = collect.collect_run(session=f"codex:{sid_arch}", episode="last", env=env)
            self.assertEqual(r_arch["title"], "请审查仓库中的 aipane-postmortem 技能")
            self.assertEqual(r_arch["outcome"], "aborted")
            self.assertEqual(r_arch["timing"]["wall_s"], 10)
            self.assertEqual(r_arch["spans"][0]["telemetry"]["tool_calls"], 1)
            self.assertEqual(r_arch["spans"][0]["telemetry"]["tool_errors"], 1)  # Deduped by call_id!

            # P2-10: Grok failed Turn 0 missing turn_completed must NOT steal Turn 1's bill!
            g_sid = "26262626-1111-4111-8111-111111111111"
            gdir = grok_home / "sessions" / "proj" / g_sid
            _write_json(gdir / "summary.json", {"current_model_id": "grok-4.7", "info": {"cwd": str(home)}})
            _write_jsonl(
                gdir / "events.jsonl",
                [
                    {"ts": "2026-06-01T00:00:00Z", "type": "turn_started", "turn_number": 0},
                    {"ts": "2026-06-01T00:00:05Z", "type": "turn_ended", "outcome": "error"},
                    {"ts": "2026-06-01T00:33:20Z", "type": "turn_started", "turn_number": 1},
                    {"ts": "2026-06-01T00:33:30Z", "type": "turn_ended", "outcome": "completed"},
                ],
            )
            t1_end = int(datetime(2026, 6, 1, 0, 33, 30, tzinfo=timezone.utc).timestamp())
            _write_jsonl(
                gdir / "updates.jsonl",
                [
                    {"timestamp": t1_end, "params": {"update": {"sessionUpdate": "turn_completed", "elapsed_ms": 10000, "usage": {"inputTokens": 100, "cachedReadTokens": 0, "outputTokens": 20, "costUsdTicks": 10000000000}}}},
                ],
            )
            r_grok = collect.collect_run(session=f"grok:{g_sid}", episode="all", env=env)
            self.assertEqual(len(r_grok["spans"]), 2)
            self.assertIsNone(r_grok["spans"][0]["telemetry"]["cost"]["usd"])
            self.assertIsNone(r_grok["spans"][0]["telemetry"]["tokens"]["prompt_total"])
            self.assertEqual(r_grok["spans"][1]["telemetry"]["cost"]["usd"], 1.0)
            self.assertEqual(r_grok["spans"][1]["telemetry"]["tokens"]["prompt_total"], 100)

            # P2-16: Event-date DST conversion (summer 2026-07-01T12:00:00 in America/New_York -> 16:00Z!)
            old_tz = os.environ.get("TZ")
            try:
                os.environ["TZ"] = "America/New_York"
                if hasattr(time, "tzset"):
                    time.tzset()
                dt_res, in_win = collect._parse_board_ts_in_window(
                    "2026-07-01T12:00:00",
                    datetime(2026, 7, 1, 16, 0, 0, tzinfo=timezone.utc),
                    datetime(2026, 7, 1, 16, 1, 0, tzinfo=timezone.utc),
                )
                self.assertTrue(in_win)
                self.assertIsNotNone(dt_res)
                self.assertEqual(dt_res.strftime("%Y-%m-%dT%H:%M:%SZ"), "2026-07-01T16:00:00Z")
            finally:
                if old_tz is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = old_tz
                if hasattr(time, "tzset"):
                    time.tzset()

            # P2-17: Sub-second turn (0.9s..1.1s) keeps consistent duration & wall_s & passes validate_run
            sub_sid = "27272727-1111-4111-8111-111111111111"
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sub_sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:00.900Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:01.100Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            r_sub = collect.collect_run(session=f"codex:{sub_sid}", env=env)
            ok, errors, _ = schema.validate_run(r_sub)
            self.assertTrue(ok, f"sub-second validate_run failed: {errors}")
            self.assertAlmostEqual(r_sub["timing"]["wall_s"], 0.2, places=3)
            self.assertAlmostEqual(r_sub["spans"][0]["duration_s"], 0.2, places=3)
            self.assertEqual(r_sub["timing"]["parallel_speedup"], 1.0)

    def test_p2_07_dispatch_vs_prose_and_p2_08_receipt_id_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            claude_home = Path(env["CLAUDE_CONFIG_DIR"])
            dsh_home = Path(env["DSH_HOME"])
            codex_home = Path(env["CODEX_HOME"])

            target_codex = "28282828-1111-4111-8111-111111111111"
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-05-{target_codex}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:05Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:15Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )

            # Claude Bash tool_use calls aipane-sessions read codex:<id> -> MUST discover target_codex!
            c_sid = "28282828-2222-4222-8222-222222222222"
            _write_jsonl(
                claude_home / "projects" / "p" / f"{c_sid}.jsonl",
                [
                    {"type": "user", "timestamp": "2026-06-01T00:00:00Z", "cwd": str(home), "message": {"role": "user", "content": "Inspect sibling"}},
                    {"type": "assistant", "timestamp": "2026-06-01T00:00:02Z", "message": {"id": "m1", "model": "claude-sonnet", "content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": f"aipane-sessions read codex:{target_codex}"}}]}},
                    {"type": "system", "subtype": "turn_duration", "durationMs": 20000, "timestamp": "2026-06-01T00:00:20Z"},
                ],
            )
            r_claude = collect.collect_run(session=f"claude:{c_sid}", env=env)
            self.assertIn(target_codex, {a["session_id"] for a in r_claude["actors"]})

            # DSH assistant prose mentions codex:<id> as an example -> MUST NOT pull in target_codex!
            d_sid = "28282828-3333-4333-8333-333333333333"
            t0 = int(datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            _write_jsonl(
                dsh_home / "sessions" / "p" / d_sid / "session.v4.jsonl",
                [
                    {"type": "session", "id": d_sid, "cwd": str(home), "createdAt": t0},
                    {"type": "turn/start", "time": t0, "data": {"turn": 1}},
                    {"type": "user/message", "time": t0 + 500, "data": {"message": {"content": "Show an example ref format"}}},
                    {"type": "assistant/message", "time": t0 + 10000, "data": {"message": {"content": [{"type": "text", "text": f"Example: codex:{target_codex}"}]}}},
                    {"type": "turn/end", "time": t0 + 20000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
                ],
            )
            r_dsh = collect.collect_run(session=f"dsh:{d_sid}", env=env)
            self.assertNotIn(target_codex, {a["session_id"] for a in r_dsh["actors"]})

    def test_p2_06_nested_child_attaches_to_max_overlap_parent_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            codex_home = Path(env["CODEX_HOME"])
            root_sid = "29292929-1111-4111-8111-111111111111"
            parent_sid = "29292929-2222-4222-8222-222222222222"
            child_sid = "29292929-3333-4333-8333-333333333333"
            brief = agy_home / "brain" / root_sid / "scratch" / "panel_brief.md"
            brief.parent.mkdir(parents=True, exist_ok=True)
            brief.write_text("# Brief\n", encoding="utf-8")

            _write_jsonl(
                agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Go"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:00:05Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20, "tool_calls": [{"name": "write_file", "args": {"Path": str(brief), "Content": "x"}}]},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:30Z", "model": "gemini-4-neon-xhigh", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20},
                ],
            )
            # Parent Codex: Turn 1 (10..20s), Turn 2 (40..80s)
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-10-{parent_sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:11Z", "type": "event_msg", "payload": {"type": "user_message", "message": f"Read {brief}"}},
                    {"timestamp": "2026-06-01T00:00:20Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                    {"timestamp": "2026-06-01T00:00:40Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:41Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Review round 2"}},
                    {"timestamp": "2026-06-01T00:01:20Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            # Child Codex: 45..60s (strictly inside Turn 2!)
            _write_jsonl(
                codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-45-{child_sid}.jsonl",
                [
                    {"timestamp": "2026-06-01T00:00:45Z", "type": "session_meta", "payload": {"id": child_sid, "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent_sid, "agent_nickname": "SubCheck"}}}}},
                    {"timestamp": "2026-06-01T00:00:45Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:01:00Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )

            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            by_sid = {a["session_id"]: a for a in run["actors"]}
            parent_spans = sorted([s for s in run["spans"] if s["actor_id"] == by_sid[parent_sid]["actor_id"]], key=lambda s: s["started_at"])
            child_spans = [s for s in run["spans"] if s["actor_id"] == by_sid[child_sid]["actor_id"]]
            self.assertEqual(len(parent_spans), 2)
            self.assertEqual(len(child_spans), 1)
            # Child MUST belong to Turn 2's phase, NOT Turn 1's phase!
            self.assertEqual(child_spans[0]["phase_id"], parent_spans[1]["phase_id"])
            self.assertNotEqual(child_spans[0]["phase_id"], parent_spans[0]["phase_id"])


class TestTargetResolutionAndZstd(unittest.TestCase):
    """Test Stage 0 pane resolution, fallback to aipane-identity, AmbiguousTargetError, and zstd."""

    def test_ambiguous_prefix_and_no_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            for sid in ("aaaa0001-1111-4111-8111-000000000001", "aaaa0001-1111-4111-8111-000000000002"):
                _write_jsonl(
                    agy_home / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                    [{"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "hi"}],
                )
            with self.assertRaises(collect.AmbiguousTargetError) as ctx:
                collect.collect_run(env=env)
            self.assertEqual(len(ctx.exception.candidates), 2)

            with self.assertRaises(collect.AmbiguousTargetError) as ctx2:
                collect.collect_run(session="aaaa0001", env=env)
            self.assertEqual(len(ctx2.exception.candidates), 2)

    def test_pane_resolution_via_mock_aipane_identity_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            home, env = _make_isolated_env(tmp_root, include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            sid = "31313131-1111-4111-8111-111111111111"
            _write_jsonl(
                agy_home / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Pane test"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:00Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100},
                ],
            )
            mock_bin = tmp_root / "mockbin"
            mock_bin.mkdir()
            mock_ident = mock_bin / "aipane-identity"
            mock_ident.write_text(
                f"#!{sys.executable}\n"
                "import json\n"
                f"print(json.dumps({{'pane_id': '%99', 'identity': {{'harness': 'antigravity', 'session_id': '{sid}', 'effort': 'high'}}}}))\n",
                encoding="utf-8",
            )
            mock_ident.chmod(mock_ident.stat().st_mode | stat.S_IEXEC)
            env["PATH"] = str(mock_bin)

            run = collect.collect_run(pane="%99", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            self.assertEqual(run["root_session"]["session_id"], sid)
            self.assertEqual(run["root_session"]["pane_id"], "%99")
            self.assertIn("no_aipane_sessions_on_path", {g["code"] for g in run["coverage_gaps"]})

    def test_codex_zstd_rollout_when_zstd_available(self) -> None:
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            self.skipTest("zstd binary not available on test host")
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            home, env = _make_isolated_env(tmp_root, include_system_path=True)
            codex_home = Path(env["CODEX_HOME"])
            sid = "32323232-1111-4111-8111-111111111111"
            raw_jsonl = tmp_root / f"rollout-2026-06-01T00-00-00-{sid}.jsonl"
            _write_jsonl(
                raw_jsonl,
                [
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "session_meta", "payload": {"id": sid, "cwd": str(home)}},
                    {"timestamp": "2026-06-01T00:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
                    {"timestamp": "2026-06-01T00:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "max"}},
                    {"timestamp": "2026-06-01T00:00:10Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5000, "cached_input_tokens": 4000, "output_tokens": 200, "reasoning_output_tokens": 50}}}},
                    {"timestamp": "2026-06-01T00:00:15Z", "type": "event_msg", "payload": {"type": "task_complete"}},
                ],
            )
            zst_out = codex_home / "sessions" / "2026" / "06" / "01" / f"rollout-2026-06-01T00-00-00-{sid}.jsonl.zst"
            zst_out.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([zstd_bin, "-q", "-o", str(zst_out), str(raw_jsonl)], check=True)

            run = collect.collect_run(session=f"codex:{sid}", env=env)
            ok, errors, _ = schema.validate_run(run)
            self.assertTrue(ok, f"validate_run failed: {errors}")
            tok = run["spans"][0]["telemetry"]["tokens"]
            self.assertEqual(tok["prompt_total"], 5000)
            self.assertEqual(tok["input_uncached"], 1000)
            self.assertEqual(tok["reasoning_output"], 50)

    def test_compact_alias_receipt_and_p2_08_id_conflict_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, env = _make_isolated_env(Path(td), include_system_path=False)
            agy_home = Path(env["AIPANE_POSTMORTEM_AGY_HOME"])
            root_sid = "33330000-1111-4111-8111-111111111111"
            swarm_sid = "33330000-2222-4222-8222-222222222222"
            ext_sid = "33330000-3333-4333-8333-333333333333"
            brief = agy_home / "brain" / root_sid / "scratch" / "panel_brief.md"
            brief.parent.mkdir(parents=True, exist_ok=True)
            brief.write_text("# Brief\n", encoding="utf-8")
            _write_json(
                agy_home / "brain" / root_sid / "scratch" / "panel_panes.json",
                {"a:neon@xhigh": "%15"},
            )
            # P2-08: Receipt with explicit session_id != root + shared basename "/other/review.md"
            _write_json(
                agy_home / "brain" / root_sid / "scratch" / "review_receipt.json",
                {"session_id": ext_sid, "label": "Reviewer", "pane_id": "%91", "reply_path": "/other/review.md"},
            )
            _write_jsonl(
                agy_home / "brain" / root_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:00:00Z", "content": "Check /tmp/review.md"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:01:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "write_file", "args": {"Path": str(brief), "Content": "x"}}]},
                    {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:10:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 500, "cache_read_tokens": 1000, "output_tokens": 100},
                ],
            )
            _write_jsonl(
                agy_home / "brain" / swarm_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-06-01T00:05:00Z", "content": "Swarm"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:08:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 100},
                ],
            )
            _write_json(
                agy_home / "brain" / root_sid / ".system_generated" / "swarm" / "members.json",
                {"members": {"worker1": {"conversation_id": swarm_sid, "role": "worker", "applied_model": "gemini-4-neon-xhigh"}}},
            )
            _write_jsonl(
                agy_home / "brain" / ext_sid / ".system_generated" / "logs" / "transcript_full.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-06-01T00:02:00Z", "content": f"Read {brief}"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-06-01T00:04:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 100},
                ],
            )

            run = collect.collect_run(session=f"agy:{root_sid}", env=env)
            by_sid = {a["session_id"]: a for a in run["actors"]}
            self.assertEqual(by_sid[ext_sid]["pane_id"], "%91")
            self.assertEqual(by_sid[ext_sid]["label"], "Reviewer")
            self.assertIsNone(by_sid[swarm_sid]["pane_id"])
            self.assertIsNone(by_sid[root_sid]["pane_id"])

    def test_postmortem_trigger_regexes_match_new_and_legacy(self) -> None:
        for text in (
            "/aip-postmortem",
            "$aip-postmortem",
            "请用 /aip-postmortem 复盘这次任务",
            "/aipane-postmortem",
            "$aipane-postmortem",
            "请用 /aipane-postmortem 复盘这次任务",
        ):
            self.assertIsNotNone(collect._POSTMORTEM_CMD_RE.search(text), text)
        for text in (
            "run aip-postmortem",
            "please run the aipane-postmortem",
            "generate a postmortem",
        ):
            self.assertIsNotNone(collect._POSTMORTEM_DIRECT_EN_RE.search(text), text)
        for text in (
            "请审查仓库中的 aip-postmortem 技能",
            "请审查仓库中的 aipane-postmortem 技能",
        ):
            self.assertIsNone(collect._POSTMORTEM_CMD_RE.search(text), text)
            self.assertIsNone(collect._POSTMORTEM_DIRECT_EN_RE.search(text), text)


if __name__ == "__main__":
    unittest.main()

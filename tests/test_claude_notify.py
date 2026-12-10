"""Claude hook routing, safe previews, and notification delivery contracts."""

from __future__ import annotations

import json
import os
import pty
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from agent_notifications import (  # noqa: E402
    AgentNotifications,
    InMemoryNotificationAdapter,
    focus_claude_bg_job,
)


class ClaudeNotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.environment = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "TMUX_PANE": "",
            "CLAUDE_NOTIFY_SOUND": "Tink",
        }
        self.delivery = InMemoryNotificationAdapter()
        self.notifications = AgentNotifications(
            adapter=self.delivery, environment=self.environment
        )

    def payload(self, event, **fields):
        return {
            "hook_event_name": event,
            "session_id": "session-one",
            "prompt_id": "prompt-one",
            **fields,
        }

    def transcript(self, *records):
        path = self.home / "session-one.jsonl"
        path.write_text("".join(json.dumps({
            "sessionId": "session-one", **record,
        }, ensure_ascii=False) + "\n" for record in records))
        return str(path)

    def test_completion_reads_current_prompt_and_title_without_legacy_cache(self):
        transcript = self.transcript(
            {"type": "ai-title", "aiTitle": "北海道旅行"},
            {"type": "user", "promptId": "prompt-old",
             "message": {"content": "旧问题"}},
            {"type": "user", "promptId": "prompt-one",
             "message": {"content": [
                 {"type": "text", "text": "**这是什么会话？**"},
             ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "content": "这是工具输出，不是问题"},
            ]}},
            {"type": "user", "isSidechain": True,
             "message": {"content": "子代理的问题"}},
            {"type": "user", "isMeta": True,
             "message": {"content": "系统注入的指令"}},
            {"type": "user", "isCompactSummary": True,
             "message": {"content": "压缩后的上下文"}},
            {"type": "user", "sessionId": "another-session",
             "message": {"content": "其他会话的问题"}},
            {"type": "user", "promptId": "next-prompt",
             "message": {"content": "下一轮问题"}},
        )
        result = self.notifications.handle("claude", self.payload(
            "Stop", transcript_path=transcript,
            last_assistant_message="## 这是 **北海道旅行** 会话。\n更多内容。",
        ), preview=True)
        self.assertEqual(result.notification.title, "北海道旅行")
        self.assertEqual(result.notification.subtitle, "这是什么会话？")
        self.assertEqual(result.notification.body, "这是 北海道旅行 会话。")
        self.assertEqual(self.delivery.deliveries, [])
        self.assertFalse((self.home / ".claude").exists())

    def test_custom_title_takes_precedence_over_generated_titles(self):
        transcript = self.transcript(
            {"type": "custom-title", "customTitle": "我的旅行计划"},
            {"type": "ai-title", "aiTitle": "自动生成的标题"},
            {"type": "user", "message": {"content": "安排路线"}},
        )
        result = self.notifications.handle("claude", self.payload(
            "Stop", transcript_path=transcript,
        ), preview=True)
        self.assertEqual(result.notification.title, "我的旅行计划")
        self.assertEqual(result.notification.subtitle, "安排路线")

    def test_transcript_prompt_replaces_stale_record_prompt_cache(self):
        state = self.home / ".claude/hooks/state/session-one.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"prompt": "过期的问题"}))
        transcript = self.transcript(
            {"type": "user", "message": {"content": "最新的问题"}},
        )
        result = self.notifications.handle("claude", self.payload(
            "Stop", transcript_path=transcript,
        ), preview=True)
        self.assertEqual(result.notification.subtitle, "最新的问题")

    def test_noncompletion_events_keep_status_visible_with_prompt_subtitles(self):
        transcript = self.transcript(
            {"type": "ai-title", "aiTitle": "发布应用"},
            {"type": "user", "message": {"content": "部署到测试环境"}},
        )
        cases = [
            ("StopFailure", {"error_details": "连接失败"}, "任务失败", "连接失败"),
            ("PermissionRequest", {"tool_name": "Bash"}, "需要批准",
             "Claude Code 请求执行 Bash"),
            ("PreToolUse", {"tool_name": "AskUserQuestion", "tool_input": {
                "questions": [{"question": "选择 **哪个环境**？"}],
            }}, "等待回答", "选择 哪个环境？"),
            ("Notification", {"notification_type": "agent_needs_input",
                              "message": "请填写版本号"}, "等待输入", "请填写版本号"),
        ]
        for event, fields, label, body in cases:
            with self.subTest(event=event):
                result = self.notifications.handle("claude", self.payload(
                    event, transcript_path=transcript, **fields,
                ), preview=True)
                self.assertEqual(result.notification.title, f"发布应用 · {label}")
                self.assertEqual(result.notification.subtitle, "部署到测试环境")
                self.assertEqual(result.notification.body, body)

    def test_image_only_prompt_does_not_reuse_previous_text_prompt(self):
        transcript = self.transcript(
            {"type": "user", "message": {"content": "之前的问题"}},
            {"type": "user", "message": {"content": [{"type": "image"}]}},
        )
        result = self.notifications.handle("claude", self.payload(
            "Stop", transcript_path=transcript,
        ), preview=True)
        self.assertEqual(result.notification.subtitle, "图片请求")

    def test_missing_or_partial_transcript_still_has_useful_content(self):
        for transcript in (
            str(self.home / "missing.jsonl"),
            self.transcript({"type": "assistant", "message": {"content": []}}),
        ):
            with self.subTest(transcript=transcript):
                result = self.notifications.handle("claude", self.payload(
                    "Stop", cwd=str(self.home / "demo"), transcript_path=transcript,
                    last_assistant_message="已更新 [配置](https://example.com) 和 `脚本`。",
                ), preview=True)
                self.assertEqual(result.notification.title, "demo")
                self.assertEqual(result.notification.subtitle, "任务完成")
                self.assertEqual(result.notification.body, "已更新 配置 和 脚本。")

    def test_completion_failure_approval_and_questions_have_distinct_content(self):
        cases = [
            (self.payload("Stop", last_assistant_message="已修复。\n测试通过。"),
             "任务完成", "已修复。", "claude-code-task-complete-"),
            (self.payload("StopFailure", error="rate_limit", error_details="额度不足"),
             "任务失败", "额度不足", "claude-code-task-failed-"),
            (self.payload("StopFailure", error="server_error"),
             "任务失败", "server_error", "claude-code-task-failed-"),
            (self.payload("PermissionRequest", tool_name="Bash"),
             "需要批准", "Claude Code 请求执行 Bash", "claude-code-waiting-input-"),
            (self.payload("PreToolUse", tool_name="AskUserQuestion",
                          tool_input={"questions": [{"question": "选哪个环境？"}]}),
             "等待回答", "选哪个环境？", "claude-code-waiting-input-"),
        ]
        for payload, subtitle, body, prefix in cases:
            with self.subTest(event=payload["hook_event_name"], body=body):
                result = self.notifications.handle("claude", payload)
                self.assertEqual(result.outcome, "delivered")
                self.assertEqual(result.notification.subtitle, subtitle)
                self.assertEqual(result.notification.body, body)
                self.assertTrue(result.notification.group.startswith(prefix))
                self.assertEqual(result.notification.sound, "Tink")

    def test_input_notifications_use_types_instead_of_english_keywords(self):
        for kind in ("elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"):
            with self.subTest(kind=kind):
                result = self.notifications.handle("claude", self.payload(
                    "Notification", notification_type=kind, message="请填写项目名称"
                ))
                self.assertEqual(result.notification.body, "请填写项目名称")
                self.assertEqual(result.notification.subtitle, "等待输入")

    def test_repeated_native_alerts_and_unrelated_events_do_not_deliver(self):
        ignored = [
            self.payload("Notification", notification_type=kind, message="waiting for input")
            for kind in ("idle_prompt", "permission_prompt", "auth_success", "agent_completed")
        ] + [
            self.payload("PreToolUse", tool_name="Bash"),
            self.payload("PermissionRequest", tool_name="AskUserQuestion"),
            self.payload("SubagentStop"),
            self.payload("SessionEnd"),
            self.payload("Stop", agent_id="subagent-one"),
        ]
        for payload in ignored:
            with self.subTest(payload=payload):
                result = self.notifications.handle("claude", payload)
                self.assertEqual(result.outcome, "ignored")
        self.assertEqual(self.delivery.deliveries, [])
        self.assertFalse((self.home / ".claude").exists())

    def test_desktop_and_imported_hooks_do_not_deliver(self):
        for marker, value in (
            ("CLAUDE_CODE_ENTRYPOINT", "claude-desktop"),
            ("CLAUDE_CODE_ENTRYPOINT", "claude-desktop-3p"),
            ("GROK_HOOK_EVENT", "Stop"),
            ("CURSOR_VERSION", "1.0"),
        ):
            with self.subTest(marker=marker, value=value):
                result = AgentNotifications(
                    adapter=self.delivery,
                    environment={**self.environment, marker: value},
                ).handle("claude", self.payload("Stop"))
                self.assertEqual(result.outcome, "ignored")
        self.assertEqual(self.delivery.deliveries, [])

    def test_sessions_do_not_replace_each_others_notifications(self):
        first = self.notifications.handle("claude", self.payload("Stop"), preview=True)
        second = self.notifications.handle("claude", self.payload(
            "Stop", session_id="session-two"
        ), preview=True)
        again = self.notifications.handle("claude", self.payload("Stop"), preview=True)
        self.assertNotEqual(first.notification.group, second.notification.group)
        self.assertEqual(first.notification.group, again.notification.group)
        self.assertEqual(self.delivery.deliveries, [])
        self.assertFalse((self.home / ".claude").exists())

    def test_log_records_delivery_metadata_without_conversation_content(self):
        self.notifications.handle("claude", self.payload(
            "Stop", last_assistant_message="private answer"
        ))
        log = (self.home / ".claude/hooks/notify.jsonl").read_text()
        record = json.loads(log)
        self.assertEqual(record["session_id"], "session-one")
        self.assertEqual(record["channel"], "memory")
        self.assertEqual(record["event"], "Stop")
        self.assertNotIn("private answer", log)

    def test_empty_or_malformed_questions_have_a_useful_fallback(self):
        for tool_input in (None, [], {}, {"questions": []}, {"questions": [None]}):
            with self.subTest(tool_input=tool_input):
                result = self.notifications.handle("claude", self.payload(
                    "PreToolUse", tool_name="AskUserQuestion", tool_input=tool_input
                ), preview=True)
                self.assertEqual(result.notification.body, "Claude Code 正在等待你选择或输入")

    def test_blank_completion_message_uses_the_fallback(self):
        result = self.notifications.handle("claude", self.payload(
            "Stop", last_assistant_message=" \n\t "
        ), preview=True)
        self.assertEqual(result.notification.body, "任务已完成")

    def test_cli_preview_includes_the_exact_tmux_target_without_sending(self):
        focus = self.home / ".claude/hooks/focus-tmux.sh"
        focus.parent.mkdir(parents=True)
        focus.write_text("#!/bin/sh\nexit 0\n")
        focus.chmod(0o755)
        tmux = self.home / "fake-tmux"
        tmux.write_text(
            "#!/bin/sh\ncase \"$5\" in\n"
            "  *session_id*) printf '$0\\t2\\t1\\n' ;;\n"
            "  *) printf 'work\\t@2\\t%%3\\t2\\n' ;;\nesac\n"
        )
        tmux.chmod(0o755)
        transcript = self.transcript(
            {"type": "ai-title", "aiTitle": "北海道旅行"},
            {"type": "user", "message": {"content": "这是什么会话？"}},
        )
        result = subprocess.run(
            [str(ROOT / "bin/aipane-claude-notify")],
            input=json.dumps(self.payload(
                "Stop", transcript_path=transcript,
                last_assistant_message="简单说，这是 **北海道旅行** 会话。",
            )),
            text=True, capture_output=True, timeout=10,
            env={**self.environment, "CLAUDE_NOTIFY_DRY_RUN": "1",
                 "TMUX_PANE": "%3", "AIPANE_TMUX": str(tmux)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["outcome"], "previewed")
        self.assertEqual(preview["title"], "0:2:1 · 北海道旅行")
        self.assertEqual(preview["subtitle"], "这是什么会话？")
        self.assertEqual(preview["body"], "简单说，这是 北海道旅行 会话。")
        self.assertEqual(shlex.split(preview["action"]), [str(focus), "work", "@2", "%3", "2"])
        self.assertFalse((focus.parent / "notify.jsonl").exists())

    def test_configured_hooks_have_one_canonical_trigger_per_alert(self):
        config = json.loads((ROOT / "integrations/claude/hooks.json").read_text())["hooks"]
        cases = [
            ("Stop", "", 1), ("StopFailure", "rate_limit", 1),
            ("PermissionRequest", "Bash", 1),
            ("PermissionRequest", "AskUserQuestion", 0),
            ("PreToolUse", "AskUserQuestion", 1), ("PreToolUse", "Bash", 0),
            ("Notification", "elicitation_dialog", 1),
            ("Notification", "elicitation_url_dialog", 1),
            ("Notification", "agent_needs_input", 1),
            ("Notification", "permission_prompt", 0),
            ("Notification", "idle_prompt", 0),
            ("SubagentStop", "", 0),
        ]
        for event, value, expected in cases:
            with self.subTest(event=event, value=value):
                hooks = [hook for group in config.get(event, [])
                         if re.search(group.get("matcher", ""), value)
                         for hook in group["hooks"]
                         if "aipane-claude-notify" in hook["command"]]
                self.assertEqual(len(hooks), expected)
                for hook in hooks:
                    self.assertTrue(hook["async"])
                    self.assertGreaterEqual(hook["timeout"], 15)

    def test_registered_command_is_silent_and_uses_the_dedicated_app(self):
        sender = self.home / "Applications/Claude Code Notifier.app/Contents/MacOS/claude-notifier"
        sender.parent.mkdir(parents=True)
        sender.write_text(
            f"#!{sys.executable}\nimport json,os,sys\n"
            "from pathlib import Path\n"
            "Path(os.environ['DELIVERY_LOG']).write_text(json.dumps(sys.argv[1:]))\n"
        )
        sender.chmod(0o755)
        entrypoint = self.home / ".local/bin/aipane-claude-notify"
        entrypoint.parent.mkdir(parents=True)
        entrypoint.symlink_to(ROOT / "bin/aipane-claude-notify")
        config = json.loads((ROOT / "integrations/claude/hooks.json").read_text())
        hook = next(hook for group in config["hooks"]["Stop"] for hook in group["hooks"]
                    if "aipane-claude-notify" in hook["command"])
        output = self.home / "delivery.json"
        result = subprocess.run(
            ["/bin/sh", "-c", hook["command"]],
            input=json.dumps(self.payload("Stop", last_assistant_message="完成")),
            env={**self.environment, "DELIVERY_LOG": str(output)},
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        args = json.loads(output.read_text())
        self.assertNotIn("-appIcon", args)
        self.assertEqual(args[args.index("-message") + 1], "完成")
        self.assertEqual(args[args.index("-subtitle") + 1], "任务完成")
        record = json.loads((self.home / ".claude/hooks/notify.jsonl").read_text())
        self.assertEqual(record["channel"], "custom-app")

    def test_malformed_cli_payload_does_not_turn_into_a_completion(self):
        for raw in ("invalid json", "[]", "null"):
            with self.subTest(raw=raw):
                result = subprocess.run(
                    [str(ROOT / "bin/aipane-claude-notify")], input=raw,
                    env={**self.environment, "CLAUDE_NOTIFY_DRY_RUN": "1"},
                    text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "")
        self.assertFalse((self.home / ".claude").exists())


class ClaudeBgNotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="aipane-cbg-notify-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config_dir = self.home / ".claude"
        self.alive_pids: set[int] = set()
        self.environment = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "TMUX_PANE": "",
            "CLAUDE_NOTIFY_SOUND": "Tink",
        }
        self.delivery = InMemoryNotificationAdapter()

    def _write_json(self, rel: str, payload: object, *, base: Path | None = None) -> Path:
        root = base or self.config_dir
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _add_interactive(
        self,
        *,
        pid: int,
        tmux: str,
        session_id: str,
        proc_start: str = "Thu Dec 10 05:06:32 2026",
        parked_job_id: str = "",
        base: Path | None = None,
    ) -> Path:
        self.alive_pids.add(pid)
        rec: dict[str, object] = {
            "pid": pid,
            "sessionId": session_id,
            "cwd": str(self.home),
            "procStart": proc_start,
            "version": "2.1.341",
            "kind": "interactive",
            "tmux": tmux,
            "status": "idle",
            "statusUpdatedAt": 1796879275364,
        }
        if parked_job_id:
            rec["parkedJobId"] = parked_job_id
        return self._write_json(f"sessions/{pid}.json", rec, base=base)

    def _add_bg_worker(
        self,
        *,
        pid: int,
        job_id: str,
        session_id: str,
        name: str = "Codex 开局提 PR 原因",
        status: str = "idle",
        transcript_path: str = "",
        base: Path | None = None,
    ) -> Path:
        self.alive_pids.add(pid)
        self._write_json(
            f"sessions/{pid}.json",
            {
                "pid": pid,
                "sessionId": session_id,
                "cwd": str(self.home / "repo"),
                "startedAt": 1796879336546,
                "procStart": "Thu Dec 10 05:08:56 2026",
                "version": "2.1.341",
                "kind": "bg",
                "name": name,
                "jobId": job_id,
                "status": status,
                "statusUpdatedAt": 1796879497917,
            },
            base=base,
        )
        return self._write_json(
            f"jobs/{job_id}/state.json",
            {
                "state": "done",
                "sessionId": session_id,
                "name": name,
                "cwd": str(self.home / "repo"),
                "linkScanPath": transcript_path,
            },
            base=base,
        )

    def _add_attach(
        self,
        *,
        pid: int,
        gesture_id: str,
        proc_start: str = "Thu Dec 10 05:06:32 2026",
        base: Path | None = None,
    ) -> Path:
        return self._write_json(
            f"daemon/attach-journal/{gesture_id}.json",
            {
                "gestureId": gesture_id,
                "surface": "fleet",
                "startedAtEpochMs": 1796879345090,
                "pid": pid,
                "procStart": proc_start,
            },
            base=base,
        )

    def _make_pane(
        self,
        pane_id: str,
        *,
        session_id: str = "$0",
        session_name: str = "0",
        window_id: str = "@51",
        window_index: str = "1",
        pane_index: str = "0",
        pane_active: bool = False,
        window_active: bool = False,
        pane_tty: str = "/dev/ttys128",
        pane_title: str = "Alfheim.local",
        activity_record: str = "",
    ) -> dict[str, object]:
        return {
            "pane_id": pane_id,
            "session_id": session_id,
            "session_name": session_name,
            "window_id": window_id,
            "window_index": window_index,
            "pane_index": pane_index,
            "pane_active": pane_active,
            "window_active": window_active,
            "current_command": "2.1.341",
            "pane_tty": pane_tty,
            "pane_title": pane_title,
            "activity_record": activity_record,
            "tmux_target": f"{session_name}:{window_id}.{pane_id}",
        }

    def test_bg_notification_without_tmux_pane_emits_once_picks_active_pane_and_uses_focus_bg_action(self):
        job_id = "5058f58b"
        bg_sid = f"{job_id}-8abe-40ed-8cf7-f192f278d275"
        transcript = self.home / f"{bg_sid}.jsonl"
        transcript.write_text(
            json.dumps({"sessionId": bg_sid, "type": "ai-title", "aiTitle": "后台分析任务"}, ensure_ascii=False) + "\n"
            + json.dumps({"sessionId": bg_sid, "type": "user", "message": {"content": "排查原因"}}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self._add_bg_worker(pid=26906, job_id=job_id, session_id=bg_sid, transcript_path=str(transcript))
        self._add_interactive(pid=22636, tmux="0:@51.%197", session_id="c71025a4-0000-4000-8000-000000000001")
        self._add_interactive(pid=22637, tmux="0:@52.%201", session_id="c71025a4-0000-4000-8000-000000000002")
        self._add_attach(pid=22636, gesture_id="g1")
        self._add_attach(pid=22637, gesture_id="g2")

        # Two panes attached to the same job: %197 is inactive window, %201 is active window + active pane.
        panes = [
            self._make_pane("%197", window_id="@51", window_index="1", pane_index="0", pane_active=True, window_active=False, pane_tty="/dev/ttys128"),
            self._make_pane("%201", window_id="@52", window_index="2", pane_index="1", pane_active=True, window_active=True, pane_tty="/dev/ttys129"),
        ]
        tty_map = {22636: "ttys128", 22637: "ttys129"}
        captures = {
            "%197": "──────── Codex 开局提 PR 原因 ────────\n❯ \n",
            "%201": "──────── Codex 开局提 PR 原因 ────────\n❯ \n",
        }
        env = {
            **self.environment,
            "CLAUDE_CODE_SESSION_KIND": "bg",
            "CLAUDE_JOB_DIR": str(self.config_dir / "jobs" / job_id),
        }
        notifications = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: panes,
            capture_pane=lambda pid: captures.get(pid, ""),
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        )
        result = notifications.handle(
            "claude",
            {
                "hook_event_name": "Stop",
                "session_id": bg_sid,
                "last_assistant_message": "已完成排查。",
            },
        )
        self.assertEqual(result.outcome, "delivered")
        # Emitted ONCE even though 2 panes are attached.
        self.assertEqual(len(self.delivery.deliveries), 1)
        notif = self.delivery.deliveries[0][1]
        self.assertEqual(notif.title, "0:2:1 · 后台分析任务")
        self.assertEqual(notif.subtitle, "排查原因")
        self.assertEqual(notif.body, "已完成排查。")
        self.assertEqual(notif.pane_id, "%201")
        self.assertEqual(
            shlex.split(notif.action),
            [str(ROOT / "bin/aipane-claude-notify"), "--focus-bg", job_id],
        )

    def test_bg_pane_preference_order_and_local_bin_and_config_dir_flag(self):
        custom_cfg = self.home / "custom-claude-cfg"
        job_id = "5058f58b"
        bg_sid = f"{job_id}-8abe-40ed-8cf7-f192f278d275"
        self._add_bg_worker(pid=26906, job_id=job_id, session_id=bg_sid, name="自定义配置任务", base=custom_cfg)
        self._add_interactive(pid=22636, tmux="0:@51.%197", session_id="fg-1", base=custom_cfg)
        self._add_interactive(pid=22637, tmux="0:@52.%201", session_id="fg-2", base=custom_cfg)
        self._add_attach(pid=22636, gesture_id="g1", base=custom_cfg)
        self._add_attach(pid=22637, gesture_id="g2", base=custom_cfg)

        local_notify = self.home / ".local/bin/aipane-claude-notify"
        local_notify.parent.mkdir(parents=True, exist_ok=True)
        local_notify.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        local_notify.chmod(0o755)

        # Case 1: window_active (even if pane_active=False) beats window_active=False + pane_active=True.
        tty_map = {22636: "ttys128", 22637: "ttys129"}
        panes_win_active = [
            self._make_pane("%197", window_id="@51", window_index="1", pane_index="0", pane_active=True, window_active=False, pane_tty="/dev/ttys128"),
            self._make_pane("%201", window_id="@52", window_index="3", pane_index="2", pane_active=False, window_active=True, pane_tty="/dev/ttys129"),
        ]
        # Match purely via session_id (no CLAUDE_JOB_DIR / CLAUDE_CODE_SESSION_KIND set).
        env = {**self.environment, "CLAUDE_CONFIG_DIR": str(custom_cfg)}
        notif1 = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: panes_win_active,
            capture_pane=lambda _: "──── 自定义配置任务 ────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        ).handle("claude", {"hook_event_name": "Stop", "session_id": bg_sid}, preview=True).notification
        self.assertEqual(notif1.title, "0:3:2 · 自定义配置任务")
        self.assertEqual(
            shlex.split(notif1.action),
            [str(local_notify), "--focus-bg", job_id, "--config-dir", str(custom_cfg)],
        )

        # Case 2: Neither window is active -> first attached pane wins.
        panes_none_active = [
            self._make_pane("%197", window_id="@51", window_index="1", pane_index="4", pane_active=False, window_active=False, pane_tty="/dev/ttys128"),
            self._make_pane("%201", window_id="@52", window_index="3", pane_index="2", pane_active=True, window_active=False, pane_tty="/dev/ttys129"),
        ]
        notif2 = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: panes_none_active,
            capture_pane=lambda _: "──── 自定义配置任务 ────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        ).handle("claude", {"hook_event_name": "Stop", "session_id": bg_sid}, preview=True).notification
        self.assertEqual(notif2.title, "0:1:4 · 自定义配置任务")

    def test_bg_unattached_and_spare_worker_notifications(self):
        job_id = "5058f58b"
        bg_sid = f"{job_id}-8abe-40ed-8cf7-f192f278d275"
        self._add_bg_worker(pid=26906, job_id=job_id, session_id=bg_sid, name="后台独立任务")
        self._write_json(
            "daemon/roster.json",
            {
                "proto": 1,
                "workers": {
                    "ae6bd05f": {"dispatch": {"short": "ae6bd05f", "source": "spare"}},
                },
            },
        )
        env = {
            **self.environment,
            "CLAUDE_CODE_SESSION_KIND": "bg",
            "CLAUDE_JOB_DIR": str(self.config_dir / "jobs" / job_id),
        }

        # Unattached without focus-tmux.sh: emits once cleanly without coordinate or action.
        res1 = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: [],
            process_exists=lambda pid: pid in self.alive_pids,
        ).handle("claude", {"hook_event_name": "Stop", "session_id": bg_sid})
        self.assertEqual(res1.outcome, "delivered")
        self.assertEqual(len(self.delivery.deliveries), 1)
        self.assertEqual(res1.notification.title, "后台独立任务")
        self.assertEqual(res1.notification.action, "")

        # With executable focus-tmux.sh: still no misleading coordinate, but --focus-bg action checks live at click time.
        focus = self.home / ".claude/hooks/focus-tmux.sh"
        focus.parent.mkdir(parents=True, exist_ok=True)
        focus.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        focus.chmod(0o755)
        res2 = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: [],
            process_exists=lambda pid: pid in self.alive_pids,
        ).handle("claude", {"hook_event_name": "Stop", "session_id": bg_sid}, preview=True)
        self.assertEqual(res2.notification.title, "后台独立任务")
        self.assertEqual(
            shlex.split(res2.notification.action),
            [str(ROOT / "bin/aipane-claude-notify"), "--focus-bg", job_id],
        )

        # Spare worker must NOT trigger tmux lookup or --focus-bg action.
        loader_called = False

        def fail_if_called(_):
            nonlocal loader_called
            loader_called = True
            return []

        spare_res = AgentNotifications(
            adapter=self.delivery,
            environment={
                **self.environment,
                "CLAUDE_CODE_SESSION_KIND": "bg",
                "CLAUDE_JOB_DIR": str(self.config_dir / "jobs" / "ae6bd05f"),
            },
            tmux_panes_loader=fail_if_called,
            process_exists=lambda pid: pid in self.alive_pids,
        ).handle("claude", {"hook_event_name": "Stop", "session_id": "ae6bd05f-1111-4111-8111-111111111111"}, preview=True)
        self.assertFalse(loader_called)
        self.assertEqual(spare_res.notification.action, "")

    def test_focus_claude_bg_job_jumps_only_when_still_attached_and_refuses_after_detach_or_switch(self):
        job_b = "5058f58b"
        job_c = "6069a69c"
        sid_b = f"{job_b}-8abe-40ed-8cf7-f192f278d275"
        sid_c = f"{job_c}-8abe-40ed-8cf7-f192f278d276"
        self._add_bg_worker(pid=26906, job_id=job_b, session_id=sid_b, name="Job B")
        self._add_bg_worker(pid=26907, job_id=job_c, session_id=sid_c, name="Job C")
        self._add_interactive(pid=22636, tmux="work:@51.%197", session_id="fg-1", parked_job_id=job_b)
        attach_path = self._add_attach(pid=22636, gesture_id="g-b")

        focus = self.home / ".claude/hooks/focus-tmux.sh"
        focus.parent.mkdir(parents=True, exist_ok=True)
        focus.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        focus.chmod(0o755)

        panes = [
            self._make_pane(
                "%197",
                session_id="$0",
                session_name="work",
                window_id="@51",
                window_index="2",
                pane_index="1",
                pane_active=True,
                window_active=True,
            )
        ]
        executed: list[list[str]] = []
        tty_lookup = lambda pid: "ttys128" if pid == 22636 else ""

        # 1. Pane is STILL attached to Job B -> invokes focus-tmux.sh with exact target.
        ok = focus_claude_bg_job(
            job_b,
            environment=self.environment,
            tmux_panes_loader=lambda _: panes,
            capture_pane=lambda _: "──────── Job B ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertTrue(ok)
        self.assertEqual(executed, [[str(focus), "work", "@51", "%197", "2"]])

        # 2. Modal hides divider on same gesture -> activity_record.claude_bg preserves click focus!
        executed.clear()
        modal_panes = [
            self._make_pane(
                "%197",
                session_id="$0",
                session_name="work",
                window_id="@51",
                window_index="2",
                pane_index="1",
                pane_active=True,
                window_active=True,
                activity_record=json.dumps(
                    {
                        "version": 1,
                        "claude_bg": {
                            "pane_id": "%197",
                            "fg_pid": 22636,
                            "fg_proc_start": "Thu Dec 10 05:06:32 2026",
                            "gesture_id": "g-b",
                            "job_id": job_b,
                            "session_id": sid_b,
                        },
                    }
                ),
            )
        ]
        ok_modal = focus_claude_bg_job(
            job_b,
            environment=self.environment,
            tmux_panes_loader=lambda _: modal_panes,
            capture_pane=lambda _: "Allow Bash command? [y/N]\n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertTrue(ok_modal)
        self.assertEqual(executed, [[str(focus), "work", "@51", "%197", "2"]])

        # 3. Pane switched to Job C (new gesture g-c, divider shows Job C, stale parkedJobId still Job B) -> REFUSE to jump!
        executed.clear()
        attach_path.unlink()
        attach_c = self._add_attach(pid=22636, gesture_id="g-c")
        ok_switched = focus_claude_bg_job(
            job_b,
            environment=self.environment,
            tmux_panes_loader=lambda _: panes,
            capture_pane=lambda _: "──────── Job C ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertFalse(ok_switched)
        self.assertEqual(executed, [])

        # 4. Pane detached back to Fleet (no attach-journal) -> REFUSE to jump!
        attach_c.unlink()
        ok_detached = focus_claude_bg_job(
            job_b,
            environment=self.environment,
            tmux_panes_loader=lambda _: panes,
            capture_pane=lambda _: "2 awaiting input · claude agents\n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertFalse(ok_detached)
        self.assertEqual(executed, [])

        # 5. Fallback to tmux switch-client + select-window + select-pane when focus-tmux.sh is absent.
        focus.unlink()
        self._add_attach(pid=22636, gesture_id="g-b2")
        ok_fallback = focus_claude_bg_job(
            job_b,
            environment={**self.environment, "AIPANE_TMUX": "tmux -L unit"},
            tmux_panes_loader=lambda _: panes,
            capture_pane=lambda _: "──────── Job B ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertTrue(ok_fallback)
        self.assertEqual(
            executed,
            [
                ["tmux", "-L", "unit", "switch-client", "-t", "work:2"],
                ["tmux", "-L", "unit", "select-window", "-t", "work:2"],
                ["tmux", "-L", "unit", "select-pane", "-t", "%197"],
            ],
        )

    def test_direct_claude_attach_and_cross_server_isolation_in_notify_and_focus(self):
        job_id = "5058f58b"
        bg_sid = f"{job_id}-8abe-40ed-8cf7-f192f278d275"
        self._add_bg_worker(pid=26906, job_id=job_id, session_id=bg_sid, name="Direct Notify Job")
        # Direct `claude attach`: NO foreground sessions/31001.json, only live PID 31001 in attach-journal!
        self.alive_pids.add(31001)
        self._add_attach(pid=31001, gesture_id="g-direct")

        focus = self.home / ".claude/hooks/focus-tmux.sh"
        focus.parent.mkdir(parents=True, exist_ok=True)
        focus.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        focus.chmod(0o755)

        tty_map = {31001: "ttys210"}
        direct_panes = [
            self._make_pane(
                "%210",
                session_id="$0",
                session_name="work",
                window_id="@60",
                window_index="5",
                pane_index="2",
                pane_active=True,
                window_active=True,
                pane_tty="/dev/ttys210",
            )
        ]
        env = {
            **self.environment,
            "CLAUDE_CODE_SESSION_KIND": "bg",
            "CLAUDE_JOB_DIR": str(self.config_dir / "jobs" / job_id),
        }
        res = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: direct_panes,
            capture_pane=lambda _: "──────── Direct Notify Job ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        ).handle("claude", {"hook_event_name": "Stop", "session_id": bg_sid}, preview=True)
        self.assertEqual(res.notification.title, "0:5:2 · Direct Notify Job")
        self.assertEqual(res.notification.pane_id, "%210")
        self.assertEqual(
            shlex.split(res.notification.action),
            [str(ROOT / "bin/aipane-claude-notify"), "--focus-bg", job_id],
        )

        executed: list[list[str]] = []
        ok_direct = focus_claude_bg_job(
            job_id,
            environment=self.environment,
            tmux_panes_loader=lambda _: direct_panes,
            capture_pane=lambda _: "──────── Direct Notify Job ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertTrue(ok_direct)
        self.assertEqual(executed, [[str(focus), "work", "@60", "%210", "5"]])

        # Cross-server isolation: add interactive session on Server A (0:@51.%197, ttys128) attached to job_id,
        # then query a foreign server's %197 (other:@9.%197, ttys999) and same-target wrong-TTY (0:@51.%197, ttys888).
        self._add_interactive(pid=22636, tmux="0:@51.%197", session_id="fg-srv-a")
        self._add_attach(pid=22636, gesture_id="g-srv-a")
        tty_map[22636] = "ttys128"

        foreign_panes = [
            self._make_pane(
                "%197",
                session_id="$9",
                session_name="other",
                window_id="@9",
                window_index="9",
                pane_index="0",
                pane_active=True,
                window_active=True,
                pane_tty="/dev/ttys999",
            ),
            self._make_pane(
                "%197",
                session_id="$0",
                session_name="0",
                window_id="@51",
                window_index="1",
                pane_index="0",
                pane_active=True,
                window_active=True,
                pane_tty="/dev/ttys888",
            ),
        ]
        foreign_res = AgentNotifications(
            adapter=self.delivery,
            environment=env,
            tmux_panes_loader=lambda _: foreign_panes,
            capture_pane=lambda _: "──────── Direct Notify Job ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
        ).handle("claude", {"hook_event_name": "Stop", "session_id": bg_sid}, preview=True)
        # No misleading coordinate from foreign server panes!
        self.assertEqual(foreign_res.notification.title, "Direct Notify Job")
        self.assertEqual(foreign_res.notification.pane_id, "")

        executed.clear()
        ok_foreign = focus_claude_bg_job(
            job_id,
            environment=self.environment,
            tmux_panes_loader=lambda _: foreign_panes,
            capture_pane=lambda _: "──────── Direct Notify Job ────────\n❯ \n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=lambda pid: tty_map.get(pid, ""),
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertFalse(ok_foreign)
        self.assertEqual(executed, [])

    def test_claude_bg_prior_prevents_stale_pane_title_matching_after_switch_to_modal(self):
        job_a = "aaaaaaaa"
        job_b = "5058f58b"
        sid_a = f"{job_a}-1111-4111-8111-111111111111"
        sid_b = f"{job_b}-8abe-40ed-8cf7-f192f278d275"
        self._add_bg_worker(pid=26901, job_id=job_a, session_id=sid_a, name="Task A")
        self._add_bg_worker(pid=26906, job_id=job_b, session_id=sid_b, name="Task B")
        self._add_interactive(pid=22636, tmux="work:@51.%197", session_id="fg-1", parked_job_id=job_a)
        # Pane switched to B under new gesture g2; modal covers divider while pane_title is still Task A,
        # and activity_record stripped `claude_bg` into `claude_bg_prior` for A on Tick 1.
        self._add_attach(pid=22636, gesture_id="g2")

        focus = self.home / ".claude/hooks/focus-tmux.sh"
        focus.parent.mkdir(parents=True, exist_ok=True)
        focus.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        focus.chmod(0o755)

        prior_panes = [
            self._make_pane(
                "%197",
                session_id="$0",
                session_name="work",
                window_id="@51",
                window_index="2",
                pane_index="1",
                pane_active=True,
                window_active=True,
                pane_tty="/dev/ttys128",
                pane_title="✳ Task A",
                activity_record=json.dumps(
                    {
                        "version": 1,
                        "claude_bg_prior": {
                            "job_id": job_a,
                            "name": "Task A",
                            "gesture_id": "g1",
                        },
                    }
                ),
            )
        ]
        tty_lookup = lambda pid: "ttys128" if pid == 22636 else ""
        env_a = {
            **self.environment,
            "CLAUDE_CODE_SESSION_KIND": "bg",
            "CLAUDE_JOB_DIR": str(self.config_dir / "jobs" / job_a),
        }
        res_a = AgentNotifications(
            adapter=self.delivery,
            environment=env_a,
            tmux_panes_loader=lambda _: prior_panes,
            capture_pane=lambda _: "Approve tool execution? [y/N]\n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
        ).handle("claude", {"hook_event_name": "Stop", "session_id": sid_a}, preview=True)
        # Job A's notification MUST NOT claim B's pane coordinate via stale pane_title!
        self.assertEqual(res_a.notification.title, "Task A")
        self.assertEqual(res_a.notification.pane_id, "")

        executed: list[list[str]] = []
        ok_focus_a = focus_claude_bg_job(
            job_a,
            environment=self.environment,
            tmux_panes_loader=lambda _: prior_panes,
            capture_pane=lambda _: "Approve tool execution? [y/N]\n",
            process_exists=lambda pid: pid in self.alive_pids,
            process_tty_lookup=tty_lookup,
            run_command=lambda cmd, _timeout: executed.append(cmd) or True,
        )
        self.assertFalse(ok_focus_a)
        self.assertEqual(executed, [])

    def test_cli_bg_preview_and_focus_bg_end_to_end_and_positional_fallback_preserved(self):
        # Spawn a tiny child process on a real PTY so real `os.kill(pid, 0)` and real
        # `ps -p <pid> -o tty=` verify strict TTY matching end-to-end across subprocesses.
        master_fd, slave_fd = pty.openpty()
        slave_tty = os.ttyname(slave_fd)
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, os, termios, time; "
                "fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
                "os.write(1, b'R'); "
                "time.sleep(30)",
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
        )
        os.close(slave_fd)
        try:
            self.assertEqual(os.read(master_fd, 1), b"R")
            live_pid = child.pid
            custom_cfg = self.home / "custom-cfg"
            job_id = "5058f58b"
            bg_sid = f"{job_id}-8abe-40ed-8cf7-f192f278d275"
            fg_session_path = self._add_interactive(
                pid=live_pid,
                tmux="work:@51.%197",
                session_id="fg-live-session",
                base=custom_cfg,
            )
            # Put bg worker under a distinct filename while keeping live_pid alive for os.kill(pid, 0).
            self._write_json(
                "sessions/bg-worker.json",
                {
                    "pid": live_pid,
                    "sessionId": bg_sid,
                    "cwd": str(self.home / "repo"),
                    "startedAt": 1796879336546,
                    "procStart": "Thu Dec 10 05:08:56 2026",
                    "version": "2.1.341",
                    "kind": "bg",
                    "name": "CLI 后台任务",
                    "jobId": job_id,
                    "status": "idle",
                    "statusUpdatedAt": 1796879497917,
                },
                base=custom_cfg,
            )
            attach_path = self._add_attach(pid=live_pid, gesture_id="g-cli", base=custom_cfg)

            focus_log = self.home / "focus-called.json"
            focus = self.home / ".claude/hooks/focus-tmux.sh"
            focus.parent.mkdir(parents=True, exist_ok=True)
            focus.write_text(
                f"#!{sys.executable}\nimport json, os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['FOCUS_LOG']).write_text(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            focus.chmod(0o755)

            fake_tmux = self.home / "fake-tmux"
            fake_tmux.write_text(
                f"#!{sys.executable}\nimport os, sys\n"
                "args = sys.argv[1:]\n"
                "if 'list-panes' in args:\n"
                "    sep = '\\x1f'\n"
                "    print(sep.join(['%197','$0','work','@51','4','2','1','1','2.1.341',os.environ['TEST_PANE_TTY'],'Alfheim.local','']))\n"
                "elif 'capture-pane' in args:\n"
                "    print('──────── CLI 后台任务 ────────')\n"
                "    print('❯ ')\n",
                encoding="utf-8",
            )
            fake_tmux.chmod(0o755)

            cli_env = {
                **self.environment,
                "CLAUDE_CONFIG_DIR": str(custom_cfg),
                "CLAUDE_CODE_SESSION_KIND": "bg",
                "CLAUDE_JOB_DIR": str(custom_cfg / "jobs" / job_id),
                "AIPANE_TMUX": str(fake_tmux),
                "TEST_PANE_TTY": slave_tty,
                "FOCUS_LOG": str(focus_log),
            }

            # 1. Dry-run preview returns coordinate from attached pane + dynamic --focus-bg action.
            preview_proc = subprocess.run(
                [str(ROOT / "bin/aipane-claude-notify")],
                input=json.dumps(
                    {
                        "hook_event_name": "Stop",
                        "session_id": bg_sid,
                        "last_assistant_message": "CLI 后台任务完成",
                    }
                ),
                text=True,
                capture_output=True,
                timeout=10,
                env={**cli_env, "CLAUDE_NOTIFY_DRY_RUN": "1"},
            )
            self.assertEqual(preview_proc.returncode, 0, preview_proc.stderr)
            preview = json.loads(preview_proc.stdout)
            self.assertEqual(preview["outcome"], "previewed")
            self.assertEqual(preview["title"], "0:4:2 · CLI 后台任务")
            action_argv = shlex.split(preview["action"])
            self.assertEqual(
                action_argv,
                [str(ROOT / "bin/aipane-claude-notify"), "--focus-bg", job_id, "--config-dir", str(custom_cfg)],
            )

            # 2. Executing the click action (without CLAUDE_CONFIG_DIR in env!) jumps to %197 via focus-tmux.sh.
            click_env = {
                "HOME": str(self.home),
                "PATH": "/usr/bin:/bin",
                "AIPANE_TMUX": str(fake_tmux),
                "TEST_PANE_TTY": slave_tty,
                "FOCUS_LOG": str(focus_log),
            }
            click_proc = subprocess.run(
                action_argv,
                stdin=subprocess.DEVNULL,
                text=True,
                capture_output=True,
                timeout=10,
                env=click_env,
            )
            self.assertEqual(click_proc.returncode, 0, click_proc.stderr)
            self.assertEqual(json.loads(focus_log.read_text(encoding="utf-8")), ["work", "@51", "%197", "4"])

            # 2b. Direct `claude attach` (no foreground sessions/<pid>.json!) also focuses cleanly via real TTY match.
            focus_log.unlink()
            fg_session_path.unlink()
            direct_click_proc = subprocess.run(
                action_argv,
                stdin=subprocess.DEVNULL,
                text=True,
                capture_output=True,
                timeout=10,
                env=click_env,
            )
            self.assertEqual(direct_click_proc.returncode, 0, direct_click_proc.stderr)
            self.assertEqual(json.loads(focus_log.read_text(encoding="utf-8")), ["work", "@51", "%197", "4"])

            # 3. After detach, executing the exact same click action exits 0 and does NOT call focus-tmux.sh!
            focus_log.unlink()
            attach_path.unlink()
            detached_proc = subprocess.run(
                action_argv,
                stdin=subprocess.DEVNULL,
                text=True,
                capture_output=True,
                timeout=10,
                env=click_env,
            )
            self.assertEqual(detached_proc.returncode, 0, detached_proc.stderr)
            self.assertFalse(focus_log.exists())

            # 4. Existing positional fallback-message invocation remains unbroken.
            fallback_proc = subprocess.run(
                [str(ROOT / "bin/aipane-claude-notify"), "自定义回退消息"],
                input=json.dumps({"hook_event_name": "Stop", "session_id": "normal-sess"}),
                text=True,
                capture_output=True,
                timeout=10,
                env={**self.environment, "CLAUDE_NOTIFY_DRY_RUN": "1"},
            )
            self.assertEqual(fallback_proc.returncode, 0, fallback_proc.stderr)
            self.assertEqual(json.loads(fallback_proc.stdout)["body"], "自定义回退消息")
        finally:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
            os.close(master_fd)


if __name__ == "__main__":
    unittest.main()

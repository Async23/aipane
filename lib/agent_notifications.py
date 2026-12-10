"""Normalize and deliver AI Tool notifications through one deep module."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Protocol


__all__ = (
    "AgentNotifications",
    "InMemoryNotificationAdapter",
    "MacOSNotificationAdapter",
    "Notification",
    "NotificationResult",
    "focus_claude_bg_job",
)


_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CLAUDE_TRANSCRIPT_TAIL_BYTES = 8 * 1024 * 1024
_GROK_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
COMPLETION_SOUNDS = ("Glass", "Ping", "Pop", "Purr", "Submarine", "Tink")
_CODEX_TITLE_SPINNER_FRAMES = frozenset(
    ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
)
_CODEX_TITLE_ACTION_PREFIXES = (
    "[ ! ] Action Required",
    "[ . ] Action Required",
)
_FILE_TOKEN_RE = re.compile(
    r"(?<![\w.-])(?:[\w@+.-]+/)*[\w@+.-]+\.[A-Za-z][A-Za-z0-9-]*"
)
_GOAL_CONTEXT_RE = re.compile(
    r"<codex_internal_context\s+source=[\"']goal[\"']"
)
_GOAL_NOTIFICATION_TITLES = {
    "complete": "Goal 完成",
    "blocked": "Goal 需要你处理",
    "paused": "Goal 已暂停",
    "usage_limited": "Goal 用量受限",
    "budget_limited": "Goal 预算已用完",
}
_KIMI_SAFE_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
_KIMI_WIRE_TAIL_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Notification:
    title: str
    subtitle: str
    body: str
    sound: str
    event: str
    group: str
    action: str = ""
    category: str = "main"
    goal_status: str = ""
    pane_id: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "title": self.title,
            "subtitle": self.subtitle,
            "body": self.body,
            "sound": self.sound,
            "event": self.event,
            "group": self.group,
            "action": self.action,
            "category": self.category,
        }


@dataclass(frozen=True)
class NotificationResult:
    outcome: str
    notification: Notification | None = None
    reason: str = ""
    channel: str = ""


class NotificationAdapter(Protocol):
    def deliver(self, agent: str, notification: Notification) -> str: ...


class InMemoryNotificationAdapter:
    """Record notifications without crossing the macOS delivery seam."""

    def __init__(self) -> None:
        self.deliveries: list[tuple[str, Notification]] = []

    def deliver(self, agent: str, notification: Notification) -> str:
        self.deliveries.append((agent, notification))
        return "memory"


class MacOSNotificationAdapter:
    """Deliver normalized notifications through agent-specific macOS apps."""

    def __init__(
        self,
        *,
        environment: Mapping[str, str] | None = None,
        run_command: Callable[[list[str], float], bool] | None = None,
    ) -> None:
        self.environment = dict(environment or os.environ)
        self.home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        self.run_command = run_command

    def deliver(self, agent: str, notification: Notification) -> str:
        if agent == "claude":
            return self._deliver_claude(notification)
        if agent == "grok":
            return self._deliver_grok(notification)
        if agent == "codex":
            return self._deliver_codex(notification)
        if agent == "kimi":
            return self._deliver_kimi(notification)
        if agent == "dsh":
            return self._deliver_dsh(notification)
        if agent == "agy":
            notifier = self.home / "Applications/Antigravity Notifier.app/Contents/MacOS/agy-notifier"
            args = [str(notifier), "-title", notification.title, "-subtitle", notification.subtitle,
                    "-message", notification.body, "-group", notification.group, "-sound", notification.sound]
            if notification.action:
                args.extend(["-execute", notification.action])
            return "custom-app" if _executable(notifier) and self._run(args, timeout=10) else "failed"
        if agent == "mcode":
            return self._deliver_mcode(notification)
        raise ValueError(f"unsupported notification agent: {agent}")

    def _deliver_claude(self, notification: Notification) -> str:
        notifier = (
            self.home
            / "Applications"
            / "Claude Code Notifier.app"
            / "Contents"
            / "MacOS"
            / "claude-notifier"
        )
        args = ["-title", notification.title]
        if notification.subtitle:
            args.extend(["-subtitle", notification.subtitle])
        args.extend(
            [
                "-message",
                notification.body,
                "-group",
                notification.group,
                "-sound",
                notification.sound,
            ]
        )
        if notification.action:
            args.extend(["-execute", notification.action])
        if _executable(notifier) and self._run([str(notifier), *args], timeout=10):
            return "custom-app"

        print(
            json.dumps({
                "event": "notify_sender_failed",
                "agent": "claude",
                "sender": str(notifier),
                "reason": "sender-failed" if _executable(notifier) else "sender-missing",
                "fallback": "osascript",
            }),
            file=sys.stderr,
        )

        script = (
            'display notification "{}" with title "{}" sound name "{}"'.format(
                _apple_escape(notification.body),
                _apple_escape(notification.title),
                _apple_escape(notification.sound),
            )
        )
        osascript = Path("/usr/bin/osascript")
        command = str(osascript) if osascript.is_file() else "osascript"
        if self._run([command, "-e", script], timeout=5):
            return "osascript"
        return "failed"

    def _deliver_grok(self, notification: Notification) -> str:
        notifier = (
            self.home
            / "Applications"
            / "Grok Notifier.app"
            / "Contents"
            / "MacOS"
            / "terminal-notifier"
        )
        args = [
            "-title",
            notification.title,
            "-subtitle",
            notification.subtitle,
            "-message",
            notification.body,
            "-sound",
            notification.sound,
            "-group",
            notification.group,
        ]
        if notification.action:
            args.extend(["-execute", notification.action])
        if _executable(notifier) and self._run([str(notifier), *args], timeout=7):
            return "custom-app"

        ghostty_script = (
            'tell application id "com.mitchellh.ghostty" to display notification '
            '"{}" with title "{}" subtitle "{}" sound name "{}"'.format(
                _apple_escape(notification.body),
                _apple_escape(notification.title),
                _apple_escape(notification.subtitle),
                _apple_escape(notification.sound),
            )
        )
        osascript = Path("/usr/bin/osascript")
        command = str(osascript) if osascript.is_file() else "osascript"
        if self._run([command, "-e", ghostty_script], timeout=7):
            return "ghostty-osascript"

        script = (
            'display notification "{}" with title "{}" subtitle "{}" '
            'sound name "{}"'.format(
                _apple_escape(notification.body),
                _apple_escape(notification.title),
                _apple_escape(notification.subtitle),
                _apple_escape(notification.sound),
            )
        )
        if self._run([command, "-e", script], timeout=7):
            return "osascript"
        return "failed"

    def _deliver_codex(self, notification: Notification) -> str:
        app = self.home / "Applications" / "Codex Notifier.app"
        notifier = app / "Contents" / "MacOS" / "terminal-notifier"
        args = [
            "-title",
            notification.title,
            "-subtitle",
            notification.subtitle,
            "-message",
            notification.body,
            "-sound",
            notification.sound,
            "-group",
            notification.group,
        ]
        if notification.action:
            args.extend(["-execute", notification.action])
        if _executable(notifier) and self._run(
            [str(notifier), *args],
            timeout=5,
        ):
            return "custom-app"

        print(
            json.dumps({
                "event": "notify_sender_failed",
                "agent": "codex",
                "sender": str(notifier),
                "reason": "sender-failed" if _executable(notifier) else "sender-missing",
                "fallback": "terminal-notifier",
            }),
            file=sys.stderr,
        )

        fallback = Path("/opt/homebrew/bin/terminal-notifier")
        fallback_args = [
            str(fallback),
            "-title",
            notification.title,
            "-subtitle",
            notification.subtitle,
            "-message",
            notification.body,
            "-appIcon",
            "file:///Applications/Ghostty.app/Contents/Resources/Ghostty.icns",
            "-sound",
            notification.sound,
            "-group",
            notification.group,
        ]
        if _executable(fallback) and self._run(fallback_args, timeout=5):
            return "terminal-notifier"

        ghostty_script = (
            'tell application id "com.mitchellh.ghostty" to display notification '
            '"{}" with title "{}" subtitle "{}" sound name "{}"'.format(
                _apple_escape(notification.body),
                _apple_escape(notification.title),
                _apple_escape(notification.subtitle),
                _apple_escape(notification.sound),
            )
        )
        osascript = Path("/usr/bin/osascript")
        command = str(osascript) if osascript.is_file() else "osascript"
        if self._run([command, "-e", ghostty_script], timeout=5):
            return "ghostty-osascript"
        script = (
            'display notification "{}" with title "{}" subtitle "{}" '
            'sound name "{}"'.format(
                _apple_escape(notification.body),
                _apple_escape(notification.title),
                _apple_escape(notification.subtitle),
                _apple_escape(notification.sound),
            )
        )
        if self._run([command, "-e", script], timeout=5):
            return "osascript"
        return "failed"

    def _deliver_kimi(self, notification: Notification) -> str:
        app = Path(
            self.environment.get("AIPANE_KIMI_NOTIFIER_APP")
            or self.home / "Applications" / "Kimi Code Notifier.app"
        ).expanduser()
        notifier = app / "Contents" / "MacOS" / "kimi-notifier"
        if not _executable(notifier):
            return "sender-missing"
        arguments = [
            str(notifier),
            "-title",
            notification.title,
            "-subtitle",
            notification.subtitle,
            "-message",
            notification.body,
            "-group",
            notification.group,
        ]
        if notification.sound:
            arguments.extend(["-sound", notification.sound])
        if notification.action:
            arguments.extend(["-execute", notification.action])
        if self.run_command is not None:
            return "sent" if self._run(arguments, timeout=6) else "sender-error"
        try:
            result = subprocess.run(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=6,
                env=self.environment,
            )
        except subprocess.TimeoutExpired:
            return "sender-timeout"
        except OSError:
            return "sender-error"
        return "sent" if result.returncode == 0 else f"sender-exit-{result.returncode}"

    def _run(self, command: list[str], *, timeout: float) -> bool:
        if self.run_command is not None:
            try:
                return self.run_command(command, timeout)
            except Exception:
                return False
        try:
            subprocess.run(
                command,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                env=self.environment,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def _deliver_dsh(self, notification: Notification) -> str:
        app = Path(
            self.environment.get("AIPANE_DSH_NOTIFIER_APP")
            or self.home / "Applications" / "dsh Notifier.app"
        ).expanduser()
        notifier = app / "Contents" / "MacOS" / "dsh-notifier"
        if not _executable(notifier):
            return "sender-missing"
        arguments = [
            str(notifier),
            "-title", notification.title,
            "-subtitle", notification.subtitle,
            "-message", notification.body,
            "-group", notification.group,
        ]
        if notification.sound:
            arguments.extend(["-sound", notification.sound])
        if notification.action:
            arguments.extend(["-execute", notification.action])
        if self.run_command is not None:
            return "sent" if self._run(arguments, timeout=8) else "sender-error"
        try:
            result = subprocess.run(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8,
                env=self.environment,
            )
        except subprocess.TimeoutExpired:
            return "sender-timeout"
        except OSError:
            return "sender-error"
        return "sent" if result.returncode == 0 else f"sender-exit-{result.returncode}"

    def _deliver_mcode(self, notification: Notification) -> str:
        app = Path(
            self.environment.get("AIPANE_MCODE_NOTIFIER_APP")
            or self.home / "Applications" / "MCode Notifier.app"
        ).expanduser()
        notifier = app / "Contents" / "MacOS" / "mcode-notifier"
        if not _executable(notifier):
            print(
                json.dumps(
                    {
                        "event": "notify_sender_failed",
                        "agent": "mcode",
                        "sender": str(notifier),
                        "reason": "sender-missing",
                    },
                    separators=(",", ":"),
                ),
                file=sys.stderr,
            )
            return "sender-missing"
        arguments = [
            str(notifier),
            "-title",
            notification.title,
            "-subtitle",
            notification.subtitle,
            "-message",
            notification.body,
            "-group",
            notification.group,
        ]
        if notification.sound:
            arguments.extend(["-sound", notification.sound])
        if notification.action:
            arguments.extend(["-execute", notification.action])
        if self.run_command is not None:
            if self._run(arguments, timeout=8):
                return "custom-app"
            print(
                json.dumps(
                    {
                        "event": "notify_sender_failed",
                        "agent": "mcode",
                        "sender": str(notifier),
                        "reason": "sender-error",
                    },
                    separators=(",", ":"),
                ),
                file=sys.stderr,
            )
            return "sender-error"
        try:
            result = subprocess.run(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8,
                env=self.environment,
            )
        except subprocess.TimeoutExpired:
            reason = "sender-timeout"
        except OSError:
            reason = "sender-error"
        else:
            if result.returncode == 0:
                return "custom-app"
            reason = f"sender-exit-{result.returncode}"
        print(
            json.dumps(
                {
                    "event": "notify_sender_failed",
                    "agent": "mcode",
                    "sender": str(notifier),
                    "reason": reason,
                },
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return reason


class AgentNotifications:
    """Own notification adaptation and delivery for supported AI Tools."""

    def __init__(
        self,
        *,
        adapter: NotificationAdapter,
        environment: Mapping[str, str] | None = None,
        choose_sound: Callable[[tuple[str, ...]], str] | None = None,
        tmux_panes_loader: Callable[[Mapping[str, str]], list[dict[str, object]]] | None = None,
        capture_pane: Callable[[str], str] | None = None,
        process_exists: Callable[[int], bool] | None = None,
        process_tty_lookup: Callable[[int], str] | None = None,
    ) -> None:
        self.adapter = adapter
        self.environment = dict(environment or os.environ)
        self.choose_sound = choose_sound or secrets.choice
        self.tmux_panes_loader = tmux_panes_loader
        self.capture_pane = capture_pane
        self.process_exists = process_exists
        self.process_tty_lookup = process_tty_lookup

    def handle(
        self,
        agent: str,
        payload: Mapping[str, object] | None,
        *,
        preview: bool = False,
        phase: str = "ready",
    ) -> NotificationResult:
        normalized = dict(payload) if isinstance(payload, Mapping) else {}
        if agent == "agy":
            return self._handle_agy(normalized, preview=preview)
        if agent == "mcode":
            return self._handle_mcode(normalized, preview=preview)
        if agent == "claude":
            # Other CLIs can import Claude hooks without owning a Claude session.
            if any(
                self.environment.get(name)
                for name in (
                    "GROK_HOOK_EVENT",
                    "CURSOR_PROJECT_DIR",
                    "CURSOR_VERSION",
                )
            ):
                return NotificationResult(
                    outcome="ignored",
                    reason="compatibility_hook",
                )
            if self.environment.get("CLAUDE_CODE_ENTRYPOINT", "").startswith(
                "claude-desktop"
            ):
                return NotificationResult(outcome="ignored", reason="desktop_session")
            if normalized.get("agent_id"):
                return NotificationResult(outcome="ignored", reason="subagent")
            notification = self._claude_notification(normalized)
            if notification is None:
                return NotificationResult(outcome="ignored", reason="unsupported_event")
        elif agent == "grok":
            event = _compact(
                _pick(
                    normalized,
                    "event",
                    "hookEventName",
                    "hook_event_name",
                    "type",
                )
            ).lower()
            if event == "stop":
                reason = _compact(_pick(normalized, "reason")).lower()
                if reason != "end_turn":
                    return NotificationResult(
                        outcome="ignored",
                        reason="observation_only_stop",
                    )
            if phase == "initial" and event in {
                "stop",
                "turn_complete",
                "task_complete",
            }:
                return NotificationResult(
                    outcome="deferred",
                    reason="awaiting_transcript",
                )
            if phase == "deferred":
                self._wait_for_grok_transcript(normalized)
            notification = self._grok_notification(normalized)
        elif agent == "codex":
            if "hook_event_name" in normalized:
                notification = self._codex_question_notification(normalized)
                if notification is None:
                    return NotificationResult(outcome="ignored", reason="unsupported_question")
                return self._handle_codex_question(normalized, notification, preview=preview)
            notification, suppression_reason = self._codex_notification(normalized)
            if suppression_reason:
                if not preview:
                    self._write_codex_log(
                        normalized,
                        notification,
                        suppressed=True,
                        reason=suppression_reason,
                    )
                return NotificationResult(
                    outcome="suppressed",
                    notification=notification,
                    reason=suppression_reason,
                )
        elif agent == "kimi":
            notification = self._kimi_notification(normalized)
            if notification is None:
                return NotificationResult(
                    outcome="ignored",
                    reason="unsupported_event",
                )
        elif agent == "dsh":
            notification = self._dsh_notification(normalized)
            if notification is None:
                return NotificationResult(
                    outcome="ignored",
                    reason="unsupported_event_or_identity",
                )
        else:
            raise ValueError(f"unsupported notification agent: {agent}")
        if preview:
            return NotificationResult(
                outcome="previewed",
                notification=notification,
            )
        if agent == "grok" and self._grok_is_duplicate(normalized, notification):
            self._write_grok_log(normalized, notification, skipped=True)
            return NotificationResult(
                outcome="deduplicated",
                notification=notification,
                reason="duplicate_completion",
            )
        if agent == "kimi" and not self._claim_kimi(notification.group):
            self._write_kimi_log(notification, "deduplicated")
            return NotificationResult(
                outcome="deduplicated",
                notification=notification,
                reason="duplicate_event",
            )
        if agent == "dsh" and not self._claim_dsh(notification.group):
            self._write_dsh_log(notification, "deduplicated")
            return NotificationResult(
                outcome="deduplicated",
                notification=notification,
                reason="duplicate_event",
            )
        if agent == "grok":
            self._write_grok_log(normalized, notification, skipped=False)
        elif agent == "codex":
            self._write_codex_log(
                normalized,
                notification,
                suppressed=False,
                reason="",
            )
        channel = self.adapter.deliver(agent, notification)
        if agent == "claude":
            self._write_claude_log(normalized, notification, channel)
        elif agent == "kimi":
            self._write_kimi_log(notification, channel)
        elif agent == "dsh":
            self._write_dsh_log(notification, channel)
        return NotificationResult(
            outcome="failed" if _delivery_failed(channel) else "delivered",
            notification=notification,
            channel=channel,
        )

    def _handle_agy(self, payload: dict[str, object], *, preview: bool) -> NotificationResult:
        from agy_sessions import state_dir
        event = payload.get("event")
        labels = {"completed": "任务完成", "failed": "任务失败", "interrupted": "任务中断",
                  "question": "等待回答", "approval": "需要批准"}
        if event not in labels or not payload.get("session_id") or not payload.get("token") or payload.get("is_subagent"):
            return NotificationResult(outcome="ignored", reason="unsupported_event_or_identity")
        label = labels[event]
        title = _short_text(_first_plain_line(payload.get("title") or Path(str(payload.get("cwd") or "")).name), 48, "…") or "Antigravity"
        coordinate = _tmux_coordinate(self.environment)
        if coordinate:
            title = coordinate + " · " + title
        if event != "completed":
            title += " · " + label
        body = payload.get("question") or payload.get("error") or payload.get("answer") or label
        prompt = ""
        answer_found = bool(payload.get("answer"))
        if payload.get("transcript_path"):
            try:
                path = Path(str(payload.get("transcript_path") or ""))
                with path.open("rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 2 * 1024 * 1024))
                    rows = stream.read().decode("utf-8", "replace").splitlines()
                for line in reversed(rows):
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if item.get("type") == "USER_INPUT" and item.get("source") == "USER_EXPLICIT" and isinstance(item.get("content"), str):
                        prompt = item["content"]
                        wrapped = re.match(r"\s*<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", prompt, re.S)
                        if wrapped:
                            prompt = wrapped.group(1)
                        break
                    if event == "completed" and not answer_found and item.get("type") in {"PLANNER_RESPONSE", "MODEL_RESPONSE"} and item.get("status", "DONE") == "DONE" and isinstance(item.get("content"), str):
                        body = item["content"]
                        answer_found = True
            except OSError:
                pass
        target = _tmux_focus_target(self.environment)
        focus = Path(__file__).resolve().parents[1] / "bin/aipane-agy-focus"
        action = shlex.join([str(focus), *target, self.environment.get("TMUX", "").rsplit(",", 2)[0]])
        identity = json.dumps([payload["session_id"], payload["token"], event], separators=(",", ":"))
        group = "agy-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        notification = Notification(title=title, subtitle=_short_text(_first_plain_line(prompt), 80, "…") or label,
                                    body=_short_text(_first_plain_line(body), 140, "…"),
                                    sound=self.choose_sound(COMPLETION_SOUNDS) if event == "completed" else "default",
                                    event=str(event), group=group, action=action, pane_id=target[2])
        if preview:
            return NotificationResult(outcome="previewed", notification=notification)
        claims = state_dir(self.environment) / "notifications"
        _ensure_private_directory(claims)
        claim = claims / group
        try:
            descriptor = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return NotificationResult(outcome="deduplicated", notification=notification, reason="duplicate_event")
        with os.fdopen(descriptor, "w") as stream:
            json.dump({"at": time.time(), "event": event}, stream)
        channel = self.adapter.deliver("agy", notification)
        failed = _delivery_failed(channel)
        if failed:
            claim.unlink(missing_ok=True)
        log = state_dir(self.environment) / "notifications.jsonl"
        with log.open("a") as stream:
            log.chmod(0o600)
            stream.write(json.dumps({"at": time.time(), "event": event, "group": group,
                                     "session_id": payload["session_id"], "pane": target[2], "channel": channel}) + "\n")
        return NotificationResult(outcome="failed" if failed else "delivered", notification=notification, channel=channel)

    def _handle_mcode(
        self,
        payload: dict[str, object],
        *,
        preview: bool,
    ) -> NotificationResult:
        from mcode_hook import (
            aipane_state_dir,
            extract_ask_user_question,
            is_subagent_payload,
            parse_mcode_pane_title,
            read_mcode_session_context,
        )

        if is_subagent_payload(payload):
            return NotificationResult(outcome="ignored", reason="subagent")

        raw_event = _compact(payload.get("hook_event_name") or payload.get("event"))
        tool_name = _compact(payload.get("tool_name"))
        sound_override = self.environment.get("MCODE_NOTIFY_SOUND", "").strip()

        if raw_event == "Stop":
            if payload.get("stop_hook_active") is True:
                return NotificationResult(outcome="ignored", reason="stop_hook_active")
            norm_event = "completed"
            label = "任务完成"
            fallback = "当前任务已执行完成。"
            sound = sound_override or self.choose_sound(COMPLETION_SOUNDS)
        elif raw_event == "PermissionRequest":
            if tool_name == "ask_user":
                return NotificationResult(
                    outcome="ignored", reason="duplicate_question_permission"
                )
            norm_event = "approval"
            label = "需要批准"
            fallback = "MCode 正在等待你的批准。"
            sound = sound_override or "default"
        elif raw_event == "PreToolUse" and tool_name == "ask_user":
            norm_event = "question"
            label = "等待回答"
            fallback = "MCode 正在等待你的回答。"
            sound = sound_override or "default"
        else:
            return NotificationResult(outcome="ignored", reason="unsupported_event")

        session_id = _compact(payload.get("session_id"))
        turn_id = _compact(payload.get("turn_id"))
        tool_use_id = _compact(payload.get("tool_use_id"))
        cwd = str(payload.get("cwd") or "")
        session_ctx = (
            read_mcode_session_context(session_id, self.environment)
            if session_id
            else {}
        )
        target = _mcode_tmux_target(self.environment)
        pane_title_info = parse_mcode_pane_title(target.get("pane_title", ""))
        raw_title = (
            _compact(payload.get("session_title") or payload.get("title"))
            or session_ctx.get("title", "")
            or str((pane_title_info or {}).get("title") or "")
        )
        project = _project_title(cwd, "MCode")
        base_title = _dsh_text(raw_title, 48) or _dsh_text(project, 48) or "MCode"
        numeric_session = target.get("session_id", "").removeprefix("$")
        if (
            numeric_session.isdigit()
            and target.get("window_index", "").isdigit()
            and target.get("pane_index", "").isdigit()
        ):
            base_title = (
                f"{numeric_session}:{target['window_index']}:{target['pane_index']}"
                f" · {base_title}"
            )
        title = base_title if norm_event == "completed" else f"{base_title} · {label}"

        prompt_source = payload.get("prompt") or session_ctx.get("prompt") or ""
        subtitle = _dsh_text(str(prompt_source), 80) or label

        if norm_event == "completed":
            body_source = (
                payload.get("last_assistant_message")
                or session_ctx.get("assistant")
                or ""
            )
        elif norm_event == "approval":
            body_source = (
                payload.get("message")
                or (f"MCode 请求执行 {tool_name}" if tool_name else "")
            )
        else:
            body_source = (
                extract_ask_user_question(payload.get("tool_input"))
                or payload.get("question")
                or ""
            )
        body = _dsh_text(str(body_source), 140) or fallback

        action = ""
        focus_override = self.environment.get("AIPANE_MCODE_FOCUS", "").strip()
        if focus_override:
            focus = Path(focus_override).expanduser()
        else:
            home = Path(self.environment.get("HOME", str(Path.home()))).expanduser()
            local_focus = home / ".local" / "bin" / "aipane-mcode-focus"
            repo_focus = Path(__file__).resolve().parents[1] / "bin" / "aipane-mcode-focus"
            focus = local_focus if _executable(local_focus) else repo_focus
        if _executable(focus) and any(
            target.get(key) for key in ("session", "window_id", "pane_id", "window_index")
        ):
            focus_args = [
                str(focus),
                target.get("session", ""),
                target.get("window_id", ""),
                target.get("pane_id", ""),
                target.get("window_index", ""),
            ]
            socket = self.environment.get("TMUX", "").rsplit(",", 2)[0]
            if socket:
                focus_args.append(socket)
            action = shlex.join(focus_args)

        explicit_token = _compact(payload.get("token"))
        if explicit_token:
            token = explicit_token
        elif norm_event == "question":
            token = (
                tool_use_id
                or turn_id
                or hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
            )
        elif norm_event == "approval":
            token = (
                tool_use_id
                or (f"{turn_id}:{tool_name}" if turn_id and tool_name else "")
                or turn_id
                or tool_name
                or hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
            )
        else:
            token = turn_id or hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]

        identity = json.dumps(
            [session_id or "unknown", token, norm_event], separators=(",", ":")
        )
        group = "mcode-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        notification = Notification(
            title=title,
            subtitle=subtitle,
            body=body,
            sound=sound,
            event=norm_event,
            group=group,
            action=action,
            category="main" if norm_event == "completed" else norm_event,
            pane_id=target.get("pane_id", ""),
        )
        if preview:
            return NotificationResult(outcome="previewed", notification=notification)

        mcode_state = aipane_state_dir(self.environment) / "mcode"
        claims = mcode_state / "notifications"
        claim = claims / group
        claimed = False
        try:
            _ensure_private_directory(claims)
            descriptor = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"at": time.time(), "event": norm_event}, stream)
            claimed = True
        except FileExistsError:
            self._write_mcode_log(
                mcode_state,
                notification=notification,
                session_id=session_id,
                turn_id=turn_id,
                tool_use_id=tool_use_id,
                outcome="deduplicated",
                channel="",
            )
            return NotificationResult(
                outcome="deduplicated",
                notification=notification,
                reason="duplicate_event",
            )
        except OSError:
            pass

        channel = self.adapter.deliver("mcode", notification)
        failed = _delivery_failed(channel)
        if failed and claimed:
            try:
                claim.unlink(missing_ok=True)
            except OSError:
                pass
        outcome = "failed" if failed else "delivered"
        self._write_mcode_log(
            mcode_state,
            notification=notification,
            session_id=session_id,
            turn_id=turn_id,
            tool_use_id=tool_use_id,
            outcome=outcome,
            channel=channel,
        )
        return NotificationResult(
            outcome=outcome,
            notification=notification,
            channel=channel,
        )

    @staticmethod
    def _write_mcode_log(
        mcode_state: Path,
        *,
        notification: Notification,
        session_id: str,
        turn_id: str,
        tool_use_id: str,
        outcome: str,
        channel: str,
    ) -> None:
        log = mcode_state / "notifications.jsonl"
        record = {
            "at": time.time(),
            "event": notification.event,
            "group": notification.group,
            "session_id": session_id,
            "turn_id": turn_id,
            "tool_use_id": tool_use_id,
            "pane": notification.pane_id,
            "outcome": outcome,
            "channel": channel,
        }
        try:
            _ensure_private_directory(log.parent)
            descriptor = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def _dsh_notification(self, payload: Mapping[str, object]) -> Notification | None:
        event = payload.get("event")
        if not isinstance(event, str) or event not in {"complete", "failure", "approval", "question"}:
            return None
        if payload.get("is_subagent"):
            return None
        session_id = _compact(payload.get("session_id"))
        turn = payload.get("turn_id")
        turn_id = str(turn) if isinstance(turn, (str, int)) else ""
        event_id = _compact(payload.get("event_id"))
        if not session_id or (not turn_id and not event_id):
            return None
        target = _kimi_tmux_target(self.environment)
        project = _dsh_text(Path(str(payload.get("cwd") or "")).name, 48) or "dsh"
        title = _dsh_text(payload.get("session_title"), 48) or project
        numeric_session = target.get("session_id", "").removeprefix("$")
        if all(
            part.isdigit()
            for part in (
                numeric_session,
                target.get("window_index", ""),
                target.get("pane_index", ""),
            )
        ):
            title = (
                f"{numeric_session}:{target['window_index']}:{target['pane_index']}"
                f" · {title}"
            )
        labels = {
            "complete": ("任务完成", "当前任务已执行完成。"),
            "failure": ("任务失败", "任务执行失败，请返回 dsh 查看。"),
            "approval": ("等待确认", "dsh 需要你的确认。"),
            "question": ("等待输入", "dsh 需要你的回答。"),
        }
        label, fallback = labels[event]
        if event != "complete":
            title = f"{title} · {label}"
        subtitle = _dsh_text(payload.get("prompt"), 80) or label
        body_source = payload.get("answer") if event == "complete" else payload.get("message")
        body = _dsh_text(body_source, 140) or fallback
        home = Path(self.environment.get("HOME", str(Path.home()))).expanduser()
        focus = home / ".local" / "bin" / "aipane-dsh-focus"
        action = ""
        if _executable(focus) and target:
            focus_args = [
                str(focus),
                target.get("session", ""),
                target.get("window_id", ""),
                target.get("pane_id", ""),
                target.get("window_index", ""),
            ]
            socket = self.environment.get("TMUX", "").rsplit(",", 2)[0]
            if socket:
                focus_args.append(socket)
            action = shlex.join(focus_args)
        identity = json.dumps([session_id, turn_id, event, event_id], separators=(",", ":"))
        return Notification(
            title=title,
            subtitle=subtitle,
            body=body,
            sound=self.choose_sound(COMPLETION_SOUNDS) if event == "complete" else "default",
            event=str(event),
            group="dsh-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32],
            action=action,
            pane_id=target.get("pane_id", ""),
        )

    def _claim_dsh(self, group: str) -> bool:
        home = Path(self.environment.get("HOME", str(Path.home()))).expanduser()
        dsh_home = Path(self.environment.get("DSH_HOME") or home / ".dsh").expanduser()
        directory = dsh_home / "notifications" / "dedupe"
        try:
            _ensure_private_directory(directory)
            descriptor = os.open(directory / group, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        except OSError:
            # Notification failures must not interrupt dsh's lifecycle.
            return True
        else:
            os.close(descriptor)
            return True

    def _write_dsh_log(self, notification: Notification, status: str) -> None:
        home = Path(self.environment.get("HOME", str(Path.home()))).expanduser()
        dsh_home = Path(self.environment.get("DSH_HOME") or home / ".dsh").expanduser()
        path = dsh_home / "logs" / "dsh-notify.log"
        record = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "event": notification.event,
            "group": notification.group,
            "pane": notification.pane_id,
            "status": status,
        }
        try:
            _ensure_private_directory(path.parent)
            descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def _claim_kimi(self, group: str) -> bool:
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        kimi_home = Path(
            self.environment.get("KIMI_CODE_HOME") or home / ".kimi-code"
        ).expanduser()
        state_dir = Path(
            self.environment.get("AIPANE_KIMI_NOTIFY_STATE_DIR")
            or kimi_home / "notifications"
        ).expanduser()
        directory = state_dir / "dedupe"
        _ensure_private_directory(directory)
        marker = directory / group
        now = time.time()
        try:
            descriptor = os.open(
                marker,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError:
            try:
                if now - marker.stat().st_mtime < 3.0:
                    return False
                os.utime(marker, (now, now))
                return True
            except OSError:
                return True
        except OSError:
            return True
        else:
            os.close(descriptor)
            return True

    def _write_kimi_log(
        self,
        notification: Notification,
        status: str,
    ) -> None:
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        kimi_home = Path(
            self.environment.get("KIMI_CODE_HOME") or home / ".kimi-code"
        ).expanduser()
        path = kimi_home / "logs" / "kimi-notify.log"
        try:
            _ensure_private_directory(path.parent)
            line = json.dumps(
                {
                    "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "event": notification.event,
                    "group": notification.group,
                    "pane": notification.pane_id,
                    "status": status,
                },
                separators=(",", ":"),
            )
            descriptor = os.open(
                path,
                os.O_CREAT | os.O_APPEND | os.O_WRONLY,
                0o600,
            )
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def _write_claude_log(
        self,
        payload: Mapping[str, object],
        notification: Notification,
        channel: str,
    ) -> None:
        home = Path(self.environment.get("HOME", str(Path.home()))).expanduser()
        path = home / ".claude" / "hooks" / "notify.jsonl"
        record = {
            "ts": time.time(),
            "event": notification.event,
            "notification_type": payload.get("notification_type"),
            "session_id": payload.get("session_id"),
            "prompt_id": payload.get("prompt_id"),
            "group": notification.group,
            "channel": channel,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _claude_notification(
        self, payload: dict[str, object]
    ) -> Notification | None:
        event = str(payload.get("hook_event_name") or "stop")
        tool_name = payload.get("tool_name")
        group = "claude-code-waiting-input"
        if event.lower() == "stop":
            label = "任务完成"
            group = "claude-code-task-complete"
            message = payload.get("last_assistant_message")
            fallback = (
                payload.get("_fallback_message")
                or self.environment.get("CLAUDE_NOTIFY_MESSAGE")
                or "任务已完成"
            )
        elif event == "StopFailure":
            label = "任务失败"
            group = "claude-code-task-failed"
            message = (
                payload.get("error_details")
                or payload.get("last_assistant_message")
                or payload.get("error")
            )
            fallback = "Claude Code 遇到错误，请返回会话查看"
        elif event == "PermissionRequest" and tool_name != "AskUserQuestion":
            label = "需要批准"
            message = f"Claude Code 请求执行 {tool_name}" if tool_name else ""
            fallback = "Claude Code 正在等待你的批准"
        elif event == "PreToolUse" and tool_name == "AskUserQuestion":
            label = "等待回答"
            tool_input = payload.get("tool_input")
            questions = (
                tool_input.get("questions") if isinstance(tool_input, dict) else None
            )
            question = questions[0] if isinstance(questions, list) and questions else None
            message = question.get("question") if isinstance(question, dict) else ""
            fallback = "Claude Code 正在等待你选择或输入"
        elif event == "Notification" and payload.get("notification_type") in {
            "elicitation_dialog",
            "elicitation_url_dialog",
            "agent_needs_input",
        }:
            label = "等待输入"
            message = payload.get("message")
            fallback = "Claude Code 正在等待你选择或输入"
        else:
            # Completion already has Stop; permission and questions have their
            # immediate hooks. Delayed idle/permission notifications would repeat them.
            return None

        tmux_pane = self.environment.get("TMUX_PANE", "").strip()
        bg_job_id = ""
        bg_binding = None
        bg_pane: dict[str, object] | None = None
        bg_worker = None
        if not tmux_pane:
            claude_bg_mod = _claude_bg_module()
            bg_snapshot = claude_bg_mod.load_claude_bg_snapshot(
                self.environment,
                process_exists=self.process_exists,
            )
            bg_job_id = claude_bg_mod.job_id_from_hook(
                payload,
                environment=self.environment,
                snapshot=bg_snapshot,
            )
            if bg_job_id:
                bg_worker = bg_snapshot.workers_by_job.get(bg_job_id)
                if bg_worker is None:
                    low_job_id = bg_job_id.lower()
                    for key, candidate in bg_snapshot.workers_by_job.items():
                        if key.lower() == low_job_id:
                            bg_worker = candidate
                            break
                bg_binding, bg_pane = _resolve_claude_bg_attached_pane(
                    bg_job_id,
                    snapshot=bg_snapshot,
                    environment=self.environment,
                    tmux_panes_loader=self.tmux_panes_loader,
                    capture_pane=self.capture_pane,
                    process_tty_lookup=self.process_tty_lookup,
                )

        canonical_job_id = (
            bg_binding.job_id
            if bg_binding is not None
            else (bg_worker.job_id if bg_worker is not None else bg_job_id)
        )
        cwd = str(payload.get("cwd") or self.environment.get("PWD") or "")
        if not cwd:
            if bg_binding is not None and bg_binding.cwd:
                cwd = bg_binding.cwd
            elif bg_worker is not None and bg_worker.cwd:
                cwd = bg_worker.cwd
        transcript_payload: Mapping[str, object] = payload
        if not payload.get("transcript_path"):
            bg_transcript = (
                (bg_binding.transcript_path if bg_binding is not None else "")
                or (bg_worker.transcript_path if bg_worker is not None else "")
            )
            if bg_transcript:
                transcript_payload = {**payload, "transcript_path": bg_transcript}
        thread_title, prompt = _claude_transcript_content(transcript_payload)
        if not thread_title:
            bg_name = (
                (bg_binding.name if bg_binding is not None else "")
                or (bg_worker.name if bg_worker is not None else "")
            )
            if bg_name:
                thread_title = bg_name
        title = thread_title or self.environment.get("CLAUDE_NOTIFY_TITLE", "Claude Code")
        if not thread_title and cwd:
            title = _project_title(cwd, title)
        title = _short_display_text(_first_plain_line(title), 48)
        if tmux_pane:
            coordinate = _tmux_coordinate(self.environment)
        elif bg_pane is not None:
            coordinate = _pane_coordinate(bg_pane)
        else:
            coordinate = ""
        if coordinate:
            title = f"{coordinate} · {title}"
        if event.lower() != "stop":
            title = f"{title} · {label}"

        subtitle = _notification_subtitle(_first_plain_line(prompt)) or label
        body = _short_text(
            _first_plain_line(message) or _first_plain_line(fallback), 140, "..."
        )
        session_id = _compact(payload.get("session_id"))
        group_identity = session_id or canonical_job_id
        if group_identity:
            # Other panes must not replace this session's notification.
            group += "-" + hashlib.sha256(group_identity.encode()).hexdigest()[:16]
        action = ""
        pane_id = tmux_pane
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        focus_script = _claude_focus_script(self.environment, home)
        if tmux_pane:
            if _executable(focus_script):
                target = _tmux_focus_target(self.environment)
                if any(target):
                    action = shlex.join([str(focus_script), *target])
        elif canonical_job_id:
            if bg_pane is not None:
                pane_id = str(bg_pane.get("pane_id") or "")
            if bg_pane is not None or _executable(focus_script):
                action = _build_claude_bg_focus_action(
                    canonical_job_id,
                    self.environment,
                    home=home,
                )
        return Notification(
            title=title,
            subtitle=subtitle,
            body=body,
            sound=self.environment.get("CLAUDE_NOTIFY_SOUND", "").strip()
            or self.choose_sound(COMPLETION_SOUNDS),
            event=event,
            group=group,
            action=action,
            pane_id=pane_id,
        )

    def _grok_notification(self, payload: dict[str, object]) -> Notification:
        event = _compact(
            _pick(payload, "event", "hookEventName", "hook_event_name", "type")
        ).lower()
        session_id = _compact(
            _pick(payload, "sessionId", "session_id")
            or self.environment.get("GROK_SESSION_ID")
        )
        recorded = _grok_recorded_prompt(session_id, self.environment)
        cwd = str(
            _pick(payload, "cwd", "workspaceRoot", "workspace_root", "workspace")
            or recorded.get("cwd")
            or self.environment.get("GROK_WORKSPACE_ROOT")
            or self.environment.get("CLAUDE_PROJECT_DIR")
            or self.environment.get("PWD")
            or os.getcwd()
        )
        project = _project_title(cwd, "Grok")
        coordinate = _tmux_coordinate(self.environment)
        title = f"{coordinate} · {project}" if coordinate else project

        transcript_prompt, transcript_message = _grok_transcript_messages(
            payload,
            self.environment,
        )
        prompt = transcript_prompt or _grok_user_prompt(payload, recorded)
        subtitle = _notification_subtitle(_first_compact_line(prompt))
        if not subtitle:
            subtitle = _notification_subtitle(_grok_event_subtitle(event))

        body_source = _grok_agent_message(payload) or transcript_message
        if not body_source and payload.get("source") == "env":
            body_source = str(payload.get("message") or "")
        if event in {"approval_required", "notification"} and not _first_compact_line(
            body_source
        ):
            body = _legacy_short_text(
                str(payload.get("message") or "需要你的确认"),
                140,
            )
        elif event in {"agent_error", "stopfailure", "stop_failure"}:
            body = (
                _legacy_short_text(_first_compact_line(body_source), 140)
                or "任务执行出错。"
            )
        else:
            body = (
                _legacy_short_text(_first_compact_line(body_source), 140)
                or "当前任务已执行完成。"
            )

        action = ""
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        focus_script = home / ".grok" / "bin" / "grok-focus-tmux.sh"
        if focus_script.is_file():
            target = _tmux_focus_target(self.environment)
            if any(target):
                action = shlex.join([str(focus_script), *target])
        return Notification(
            title=title,
            subtitle=subtitle,
            body=body,
            sound=self.environment.get("GROK_NOTIFY_SOUND", "").strip()
            or self.choose_sound(COMPLETION_SOUNDS),
            event=event,
            group="grok-agent-turn-complete",
            action=action,
        )

    def _wait_for_grok_transcript(
        self,
        payload: Mapping[str, object],
    ) -> None:
        if _grok_agent_message(payload):
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            _, assistant = _grok_transcript_messages(
                payload,
                self.environment,
            )
            if assistant:
                return
            time.sleep(0.05)

    def _codex_question_notification(self, payload: Mapping[str, object]) -> Notification | None:
        tool = payload.get("tool_name")
        if (
            payload.get("hook_event_name") != "PreToolUse"
            or not isinstance(tool, str)
            or tool not in {"request_user_input", "request_user_input_async"}
            or payload.get("agent_id")
        ):
            return None
        session_id = payload.get("session_id")
        call_id = payload.get("tool_use_id")
        if not all(isinstance(value, str) and value.strip() for value in (session_id, call_id)):
            return None
        arguments = payload.get("tool_input")
        if not isinstance(arguments, dict):
            return None
        questions = arguments.get("questions")
        if not isinstance(questions, list) or not questions:
            return None
        texts = []
        for question in questions:
            if not isinstance(question, dict):
                return None
            value = question.get("title" if tool == "request_user_input_async" else "question")
            if not isinstance(value, str) or not value.strip():
                return None
            texts.append(_plain_notification_text(value))

        title = _short_display_text(_codex_tmux_thread_title(self.environment), 48)
        if not title:
            title = _short_display_text(_codex_root_thread_title(session_id, self.environment), 48)
        title = title or _project_title(str(payload.get("cwd") or ""), "Codex")
        coordinate = _tmux_coordinate(self.environment)
        if coordinate:
            title = f"{coordinate} · {title}"
        action = ""
        focus = _codex_home(self.environment) / "bin" / "codex-focus-tmux.sh"
        if focus.is_file():
            target = _tmux_focus_target(self.environment)
            if any(target):
                action = shlex.join([str(focus), *target])
        identity = json.dumps([session_id, call_id], separators=(",", ":"))
        return Notification(
            title=f"{title} · 等待回答",
            subtitle=f"{len(texts)} 个问题等待回答" if len(texts) > 1 else "有问题需要你回答",
            body=_short_text(texts[0], 140, "…"),
            sound=self.environment.get("CODEX_NOTIFY_SOUND", "").strip()
            or self.choose_sound(COMPLETION_SOUNDS),
            event="question",
            group="codex-question-" + hashlib.sha256(identity.encode()).hexdigest()[:32],
            action=action,
            category="question",
            pane_id=self.environment.get("TMUX_PANE", ""),
        )

    def _handle_codex_question(
        self, payload: Mapping[str, object], notification: Notification, *, preview: bool
    ) -> NotificationResult:
        if preview:
            return NotificationResult(outcome="previewed", notification=notification)
        directory = _codex_home(self.environment) / "notifications" / "questions"
        marker = directory / notification.group
        claimed = False
        try:
            _ensure_private_directory(directory)
            descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            claimed = True
        except FileExistsError:
            return NotificationResult(
                outcome="deduplicated", notification=notification, reason="duplicate_question"
            )
        except OSError:
            # A broken deduplication store must not block the question or delivery.
            print(json.dumps({"event": "codex_question_dedup_failed"}), file=sys.stderr)
        try:
            channel = self.adapter.deliver("codex", notification)
        except Exception as error:
            channel = "failed"
            print(json.dumps({"event": "codex_question_notify_failed",
                              "error": type(error).__name__}), file=sys.stderr)
        failed = _delivery_failed(channel)
        if failed and claimed:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass
        outcome = "failed" if failed else "delivered"
        record = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "event": "question", "group": notification.group,
            "session_id": payload.get("session_id"),
            "turn_id": payload.get("turn_id"),
            "tool_use_id": payload.get("tool_use_id"),
            "tool_name": payload.get("tool_name"),
            "pane": notification.pane_id, "outcome": outcome, "channel": channel,
        }
        try:
            log = _codex_home(self.environment) / "log" / "codex-questions.log"
            _ensure_private_directory(log.parent)
            descriptor = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError:
            pass
        return NotificationResult(outcome=outcome, notification=notification, channel=channel)

    def _codex_notification(
        self,
        payload: dict[str, object],
    ) -> tuple[Notification, str]:
        internal_reason = _codex_internal_task(payload)
        if internal_reason:
            return (
                Notification(
                    title="Codex",
                    subtitle="",
                    body="",
                    sound="",
                    event="agent-turn-complete",
                    group="codex-agent-turn-complete-ghostty-clean",
                    category="internal",
                ),
                internal_reason,
            )
        cwd = str(payload.get("cwd") or payload.get("workspace") or "")
        thread_id = _compact(payload.get("thread-id") or payload.get("thread_id"))
        pane_title = _short_display_text(
            _codex_tmux_thread_title(self.environment),
            48,
        )
        database_title = ""
        if not pane_title:
            database_title = _short_display_text(
                _codex_root_thread_title(thread_id, self.environment),
                48,
            )
        original_title = pane_title or database_title or _project_title(cwd, "Codex")
        coordinate = _tmux_coordinate(self.environment)
        base_title = (
            f"{coordinate} · {original_title}" if coordinate else original_title
        )
        last_message = str(
            payload.get("last_agent_message")
            or payload.get("last-assistant-message")
            or payload.get("message")
            or payload.get("summary")
            or payload.get("raw")
            or ""
        )
        metadata = _codex_thread_metadata(payload, self.environment)
        if metadata.get("is_subagent"):
            depth = metadata.get("depth")
            level = f"L{depth}" if isinstance(depth, int) else ""
            title = " · ".join(
                part for part in (coordinate, level, original_title) if part
            )
            model_label = "/".join(
                part
                for part in (
                    str(metadata.get("model") or ""),
                    str(metadata.get("reasoning_effort") or ""),
                )
                if part
            )
            agent_label = " · ".join(
                part
                for part in (
                    str(metadata.get("task_name") or ""),
                    str(metadata.get("nickname") or ""),
                )
                if part
            )
            subtitle = _notification_subtitle(
                " · ".join(part for part in (model_label, agent_label) if part)
            )
            body = (
                _legacy_short_text(_result_summary(last_message), 140)
                or "当前子任务已执行完成。"
            )
            category = "subagent"
            goal_status = ""
            suppression_reason = ""
        else:
            title = base_title
            turn_id = _compact(payload.get("turn-id") or payload.get("turn_id"))
            goal = _codex_query_goal(thread_id, self.environment)
            if goal and _codex_turn_has_goal_context(
                thread_id,
                turn_id,
                self.environment,
                str(metadata.get("rollout_path") or ""),
            ):
                status = str(goal.get("status") or "")
                status_title = (
                    "Goal 执行中"
                    if status == "active"
                    else _GOAL_NOTIFICATION_TITLES.get(status, "Goal 状态未知")
                )
                title = f"{base_title} · {status_title}"
                subtitle = _notification_subtitle(goal.get("objective") or "")
                body = (
                    _legacy_short_text(_result_summary(last_message), 140)
                    or "当前 Goal 回合已结束。"
                )
                category = "goal"
                goal_status = status
                suppression_reason = "goal_active" if status == "active" else ""
            else:
                subtitle = _notification_subtitle(
                    _first_compact_line(_codex_latest_user_prompt(payload))
                )
                body = (
                    _legacy_short_text(_first_compact_line(last_message), 140)
                    or "当前任务已执行完成。"
                )
                category = "main"
                goal_status = ""
                suppression_reason = ""
        action = ""
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        codex_home = Path(
            self.environment.get("CODEX_HOME") or home / ".codex"
        ).expanduser()
        focus_script = codex_home / "bin" / "codex-focus-tmux.sh"
        if focus_script.exists():
            target = _tmux_focus_target(self.environment)
            if any(target):
                action = shlex.join([str(focus_script), *target])
        return (
            Notification(
                title=title,
                subtitle=subtitle,
                body=body,
                sound=self.environment.get("CODEX_NOTIFY_SOUND", "").strip()
                or self.choose_sound(COMPLETION_SOUNDS),
                event=str(payload.get("type") or "agent-turn-complete"),
                group="codex-agent-turn-complete-ghostty-clean",
                action=action,
                category=category,
                goal_status=goal_status,
            ),
            suppression_reason,
        )

    def _kimi_notification(
        self,
        payload: dict[str, object],
    ) -> Notification | None:
        event = _kimi_compact(
            payload.get("hook_event_name") or payload.get("event"),
            64,
        )
        tool_name = _kimi_compact(payload.get("tool_name"), 80)
        if event == "PermissionRequest" and tool_name == "AskUserQuestion":
            return None
        thread_title, prompt, answer = _kimi_session_content(
            payload,
            self.environment,
        )
        target = _kimi_tmux_target(self.environment)
        project = _kimi_project_name(payload.get("cwd"))
        base_title = thread_title or project
        numeric_session_id = target.get("session_id", "").removeprefix("$")
        if (
            numeric_session_id.isdigit()
            and target.get("window_index", "").isdigit()
            and target.get("pane_index", "").isdigit()
        ):
            coordinate = (
                f"{numeric_session_id}:{target['window_index']}:{target['pane_index']}"
            )
            base_title = f"{coordinate} · {base_title}"
        if event == "Stop":
            title = base_title
            subtitle = prompt or "任务完成"
            body = answer or "当前任务已执行完成。"
            sound = self.choose_sound(COMPLETION_SOUNDS)
            event_key = "complete"
        elif event == "StopFailure":
            title = f"{base_title} · 任务失败"
            subtitle = prompt or project
            error_type = _kimi_compact(payload.get("error_type"), 80)
            error_message = _kimi_compact(payload.get("error_message"))
            body = _kimi_compact(
                ": ".join(
                    part for part in (error_type, error_message) if part
                )
            ) or "任务执行失败。"
            sound = "default"
            event_key = "failure"
        elif event == "PermissionRequest":
            title = f"{base_title} · 等待确认"
            subtitle = prompt or project
            body = (
                _kimi_compact(payload.get("action"))
                or tool_name
                or "Kimi Code 需要你的确认。"
            )
            sound = "default"
            event_key = (
                "approval:"
                + (
                    _kimi_compact(payload.get("tool_call_id"), 120)
                    or tool_name
                )
            )
        elif event == "PreToolUse" and tool_name == "AskUserQuestion":
            title = f"{base_title} · 等待输入"
            subtitle = prompt or project
            body = _kimi_first_question(payload.get("tool_input"))
            sound = "default"
            event_key = (
                "question:"
                + (
                    _kimi_compact(payload.get("tool_call_id"), 120)
                    or "pending"
                )
            )
        else:
            return None
        session_id = _kimi_compact(payload.get("session_id"), 160) or "unknown"
        group_seed = f"{session_id}:{event_key}"
        action = ""
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        focus_script = Path(
            self.environment.get("AIPANE_KIMI_FOCUS")
            or home / ".local" / "bin" / "aipane-kimi-focus"
        ).expanduser()
        if focus_script.is_file() and target:
            action = shlex.join(
                [
                    str(focus_script),
                    target.get("session", ""),
                    target.get("window_id", ""),
                    target.get("pane_id", ""),
                    target.get("window_index", ""),
                ]
            )
        return Notification(
            title=title,
            subtitle=subtitle,
            body=body,
            sound=sound,
            event=event,
            group="kimi-"
            + hashlib.sha256(group_seed.encode("utf-8")).hexdigest()[:24],
            action=action,
            pane_id=target.get("pane_id", ""),
        )

    def _grok_is_duplicate(
        self,
        payload: Mapping[str, object],
        notification: Notification,
    ) -> bool:
        session_id = _compact(
            _pick(payload, "sessionId", "session_id")
            or self.environment.get("GROK_SESSION_ID")
        )
        event_class = (notification.event or "turn").replace("-", "_")
        if event_class in {"stop", "turn_complete", ""}:
            event_class = "turn_complete"
        elif event_class in {"stopfailure", "stop_failure", "agent_error"}:
            event_class = "agent_error"
        material = f"{session_id or notification.title}|{event_class}"
        digest = hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]
        key = _safe_id(session_id or "nosession") + "-" + digest
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        directory = home / ".grok" / "logs" / "notify-dedup"
        path = directory / f"{key}.stamp"
        now = time.time()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if path.is_file() and now - path.stat().st_mtime < 8:
                return True
            path.write_text(
                json.dumps(
                    {
                        "ts": now,
                        "title": notification.title,
                        "subtitle": notification.subtitle,
                        "body": notification.body,
                        "event": notification.event,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            return False
        try:
            for stamp in directory.glob("*.stamp"):
                if now - stamp.stat().st_mtime > 60:
                    stamp.unlink(missing_ok=True)
        except OSError:
            pass
        return False

    def _write_codex_log(
        self,
        payload: Mapping[str, object],
        notification: Notification,
        *,
        suppressed: bool,
        reason: str,
    ) -> None:
        path = _codex_home(self.environment) / "log" / "codex-notify.log"
        logged_payload = dict(payload)
        if notification.category == "internal":
            # Recap inputs embed conversation history; retain only diagnostic IDs.
            logged_payload = {
                key: payload[key]
                for key in (
                    "type", "client", "thread-id", "turn-id", "thread_id", "turn_id"
                )
                if key in payload
            }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "payload": logged_payload,
                            "title": notification.title,
                            "subtitle": notification.subtitle,
                            "body": notification.body,
                            "suppressed": suppressed,
                            "reason": reason,
                            "category": notification.category,
                            "goal_status": notification.goal_status,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except OSError:
            pass

    def _write_grok_log(
        self,
        payload: Mapping[str, object],
        notification: Notification,
        *,
        skipped: bool,
    ) -> None:
        home = Path(
            self.environment.get("HOME", str(Path.home()))
        ).expanduser()
        path = home / ".grok" / "logs" / "grok-notify.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "payload": dict(payload),
                            "title": notification.title,
                            "subtitle": notification.subtitle,
                            "body": notification.body,
                            "skipped_dedup": skipped,
                            "ts": time.time(),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except OSError:
            pass


def _compact(value: object) -> str:
    return " ".join(str(value or "").split())


def _kimi_compact(value: object, limit: int = 140) -> str:
    text = _compact(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _kimi_project_name(value: object) -> str:
    directory = _kimi_compact(value, 240)
    if not directory:
        return "Kimi Code"
    return Path(directory).name or "Kimi Code"


def _kimi_first_question(tool_input: object) -> str:
    fallback = "Kimi Code 正在等待你的回答。"
    if not isinstance(tool_input, dict):
        return fallback
    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions:
        return fallback
    first = questions[0]
    if not isinstance(first, dict):
        return fallback
    return _kimi_compact(first.get("question")) or fallback


def _kimi_first_line(value: object, limit: int) -> str:
    for line in str(value or "").splitlines():
        text = line.strip()
        text = re.sub(r"^#{1,6}\s+", "", text)
        text = re.sub(r"^[-*•]\s+", "", text)
        text = _MARKDOWN_LINK_RE.sub(r"\1", text)
        text = _kimi_compact(text, limit)
        if text:
            return text
    return ""


def _kimi_session_directory(
    session_id: object,
    environment: Mapping[str, str],
) -> Path | None:
    value = _kimi_compact(session_id, 160)
    if not _KIMI_SAFE_SESSION_ID_RE.fullmatch(value):
        return None
    home = Path(environment.get("HOME", str(Path.home()))).expanduser()
    kimi_home = Path(
        environment.get("KIMI_CODE_HOME") or home / ".kimi-code"
    ).expanduser()
    sessions_root = kimi_home / "sessions"
    try:
        resolved_root = sessions_root.resolve(strict=True)
        workspace_dirs = [sessions_root, *sessions_root.iterdir()]
    except OSError:
        return None
    for workspace_dir in workspace_dirs:
        candidate = workspace_dir / value
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_dir() and resolved.is_relative_to(resolved_root):
            return resolved
    return None


def _kimi_session_state(session_dir: Path | None) -> dict[str, object]:
    if session_dir is None:
        return {}
    try:
        value = json.loads((session_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _tail_lines(path: Path, byte_limit: int) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - byte_limit)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return []
    if start:
        newline = data.find(b"\n")
        if newline < 0:
            return []
        data = data[newline + 1 :]
    return data.decode("utf-8", errors="replace").splitlines()


def _kimi_message_text(message: object) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        parts: list[str] = []
        for item in message:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
        return "\n".join(parts)
    if not isinstance(message, dict):
        return ""
    if message.get("type") == "text" and isinstance(message.get("text"), str):
        return str(message["text"])
    return _kimi_message_text(message.get("content"))


def _kimi_latest_turn_content(session_dir: Path | None) -> tuple[str, str]:
    if session_dir is None:
        return "", ""
    paths = (
        session_dir / "agents" / "main" / "wire.jsonl",
        session_dir / "wire.jsonl",
    )
    wire_path = next((path for path in paths if path.is_file()), None)
    if wire_path is None:
        return "", ""
    prompt = ""
    answer = ""
    message_fallback = ""
    for raw_line in reversed(_tail_lines(wire_path, _KIMI_WIRE_TAIL_BYTES)):
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        record_type = record.get("type")
        if not prompt and record_type == "turn.prompt":
            prompt = _kimi_first_line(
                _kimi_message_text(record.get("input")),
                80,
            )
        if not answer and record_type == "context.append_loop_event":
            event = record.get("event")
            if isinstance(event, dict) and event.get("type") == "content.part":
                part = event.get("part")
                if isinstance(part, dict) and part.get("type") == "text":
                    answer = _kimi_first_line(part.get("text"), 140)
        message = (
            record.get("message")
            if record_type == "context.append_message"
            else record
        )
        if isinstance(message, dict) and message.get("role") == "assistant" and not answer:
            answer = _kimi_first_line(_kimi_message_text(message), 140)
        if isinstance(message, dict) and message.get("role") == "user" and not message_fallback:
            fallback = _kimi_first_line(_kimi_message_text(message), 80)
            if not fallback.startswith(("<system-reminder>", "<hook_result")):
                message_fallback = fallback
        if prompt and answer:
            break
    return prompt or message_fallback, answer


def _kimi_session_content(
    payload: Mapping[str, object],
    environment: Mapping[str, str],
) -> tuple[str, str, str]:
    directory = _kimi_session_directory(payload.get("session_id"), environment)
    state = _kimi_session_state(directory)
    title = _kimi_compact(
        payload.get("session_title") or state.get("title"),
        48,
    )
    wire_prompt, answer = _kimi_latest_turn_content(directory)
    prompt = _kimi_first_line(state.get("lastPrompt"), 80)
    return title, prompt or wire_prompt, answer


def _mcode_tmux_target(environment: Mapping[str, str]) -> dict[str, str]:
    pane = environment.get("TMUX_PANE", "")
    if not pane:
        return {}
    from mcode_hook import tmux_command

    command = tmux_command(environment)
    if not command:
        return {}
    try:
        result = subprocess.run(
            [
                *command,
                "display-message",
                "-p",
                "-t",
                pane,
                "#{session_id}\t#{session_name}\t#{window_id}\t#{pane_id}\t"
                "#{window_index}\t#{pane_index}\t#{pane_title}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=1.5,
            env=dict(environment),
        )
    except (OSError, subprocess.SubprocessError):
        return {"pane_id": pane}
    parts = result.stdout.rstrip("\n").split("\t")
    if len(parts) < 6:
        return {"pane_id": pane}
    target = {
        "session_id": parts[0],
        "session": parts[1],
        "window_id": parts[2],
        "pane_id": parts[3],
        "window_index": parts[4],
        "pane_index": parts[5],
    }
    if len(parts) >= 7:
        target["pane_title"] = parts[6]
    return target


def _kimi_tmux_target(environment: Mapping[str, str]) -> dict[str, str]:
    pane = environment.get("TMUX_PANE", "")
    if not pane:
        return {}
    command = shlex.split(environment.get("AIPANE_TMUX", "tmux"))
    if not command:
        return {}
    try:
        result = subprocess.run(
            [
                *command,
                "display-message",
                "-p",
                "-t",
                pane,
                "#{session_id}\t#{session_name}\t#{window_id}\t#{pane_id}\t"
                "#{window_index}\t#{pane_index}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=1.5,
            env=dict(environment),
        )
    except (OSError, subprocess.SubprocessError):
        return {"pane_id": pane}
    parts = result.stdout.strip().split("\t")
    if len(parts) != 6:
        return {"pane_id": pane}
    return dict(
        zip(
            (
                "session_id",
                "session",
                "window_id",
                "pane_id",
                "window_index",
                "pane_index",
            ),
            parts,
            strict=True,
        )
    )


def _dsh_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = "".join(
        character
        for character in value
        if character in "\n\t" or not unicodedata.category(character).startswith("C")
    )
    return _short_text(_first_plain_line(text), limit, "…")


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _delivery_failed(channel: str) -> bool:
    return channel == "failed" or channel in {
        "sender-missing",
        "sender-timeout",
        "sender-error",
        "worker-error",
    } or channel.startswith("sender-exit-")


def _ensure_private_directory(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        directory.chmod(0o700)
    except OSError:
        pass


def _safe_id(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or "")) or "unknown"


def _apple_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _plain_text(value: object) -> str:
    text = _MARKDOWN_LINK_RE.sub(r"\1", str(value or ""))
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text)
    text = re.sub(r"^\s*[-*+]\s+", "", text)
    return _compact(text.replace("`", "").replace("**", "").replace("__", ""))


def _first_plain_line(value: object) -> str:
    for line in str(value or "").splitlines():
        cleaned = _plain_text(line)
        if cleaned:
            return cleaned
    return ""


def _first_compact_line(value: object) -> str:
    for line in str(value or "").splitlines():
        text = _compact(line)
        if text:
            return text
    return ""


def _short_text(value: object, limit: int, suffix: str) -> str:
    text = _compact(value)
    if len(text) <= limit:
        return text
    return text[: limit - len(suffix)] + suffix


def _legacy_short_text(value: object, limit: int) -> str:
    text = _compact(value)
    if not text or len(text) <= limit:
        return text
    return text[: limit - 1] + "..."


def _display_width(value: object) -> int:
    width = 0
    for char in str(value or ""):
        if unicodedata.combining(char) or unicodedata.category(char) in {
            "Mn",
            "Me",
            "Cf",
        }:
            continue
        width += 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
    return width


def _short_display_text(value: object, limit: int) -> str:
    text = _compact(value)
    if not text or limit <= 0:
        return ""
    if _display_width(text) <= limit:
        return text
    suffix = "..."
    budget = max(0, limit - _display_width(suffix))
    result: list[str] = []
    width = 0
    for char in text:
        char_width = _display_width(char)
        if width + char_width > budget:
            break
        result.append(char)
        width += char_width
    return "".join(result) + suffix


def _notification_subtitle(value: object) -> str:
    image_marker = re.compile(r"\[\s*Image\s+#\d+\s*\]", re.IGNORECASE)
    text = _compact(value)
    had_image = bool(image_marker.search(text))
    text = _compact(image_marker.sub("", text))
    if not text and had_image:
        text = "图片请求"
    return _short_display_text(text, 48)


def _pick(payload: Mapping[str, object], *keys: str) -> object | None:
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
    return None


def _grok_recorded_prompt(
    session_id: str,
    environment: Mapping[str, str],
) -> dict[str, object]:
    if not session_id:
        return {}
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id) or "unknown"
    home = Path(environment.get("HOME", str(Path.home()))).expanduser()
    path = home / ".grok" / "hooks" / "state" / f"{safe_id}.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _reverse_jsonl(path: Path, byte_limit: int):
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            start = max(0, end - byte_limit)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return
    if start:
        newline = data.find(b"\n")
        if newline < 0:
            return
        data = data[newline + 1 :]
    for raw_line in reversed(data.splitlines()):
        try:
            item = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(item, dict):
            yield item


def _claude_transcript_content(payload: Mapping[str, object]) -> tuple[str, str]:
    value = payload.get("transcript_path")
    if not isinstance(value, str) or not value.strip():
        return "", ""
    session_id = _compact(payload.get("session_id"))
    prompt_id = _compact(payload.get("prompt_id"))
    custom_title = ""
    generated_title = ""
    prompt = ""
    found_prompt = False
    for item in _reverse_jsonl(Path(value).expanduser(), _CLAUDE_TRANSCRIPT_TAIL_BYTES):
        item_session = _compact(_pick(item, "sessionId", "session_id"))
        if session_id and item_session and item_session != session_id:
            continue
        if item.get("isSidechain"):
            continue
        kind = item.get("type")
        if kind == "custom-title" and not custom_title:
            custom_title = _compact(item.get("customTitle"))
        elif kind == "ai-title" and not generated_title:
            generated_title = _compact(item.get("aiTitle"))
        elif kind == "user" and not found_prompt:
            if item.get("isMeta") or item.get("isCompactSummary"):
                continue
            item_prompt = _compact(item.get("promptId"))
            if prompt_id and item_prompt and item_prompt != prompt_id:
                continue
            message = item.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                prompt = content
            elif isinstance(content, list):
                # Claude also stores tool results as user messages. Only text
                # and images at the top level represent the user's request.
                blocks = [block for block in content if isinstance(block, dict)]
                if any(block.get("type") == "tool_result" for block in blocks):
                    continue
                prompt = "\n".join(
                    str(block["text"]) for block in blocks
                    if block.get("type") == "text" and isinstance(block.get("text"), str)
                )
                if not prompt.strip() and any(block.get("type") == "image" for block in blocks):
                    prompt = "图片请求"
            else:
                continue
            # An empty current request must not fall back to an older turn.
            found_prompt = True
        if custom_title and found_prompt:
            break
    return custom_title or generated_title, _clean_user_prompt(prompt)


def _grok_transcript_messages(
    payload: Mapping[str, object],
    environment: Mapping[str, str],
) -> tuple[str, str]:
    value = _pick(payload, "transcriptPath", "transcript_path", "transcript")
    transcripts: list[Path] = []
    if isinstance(value, str) and value.strip():
        transcripts.append(Path(value).expanduser())
    else:
        session_id = _compact(_pick(payload, "sessionId", "session_id"))
        home = Path(environment.get("HOME", str(Path.home()))).expanduser()
        sessions_dir = home / ".grok" / "sessions"
        if session_id and sessions_dir.is_dir():
            safe_session_id = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
            try:
                transcripts.extend(
                    sorted(
                        sessions_dir.glob(f"*/{safe_session_id}/updates.jsonl"),
                        key=lambda path: path.stat().st_mtime,
                        reverse=True,
                    )
                )
            except OSError:
                pass

    candidates: list[Path] = []
    for transcript in transcripts:
        if transcript not in candidates:
            candidates.append(transcript)
        history = transcript.with_name("chat_history.jsonl")
        if history not in candidates:
            candidates.append(history)

    best_assistant = ""
    for path in candidates:
        if not path.is_file():
            continue
        assistant = ""
        for item in _reverse_jsonl(path, _GROK_TRANSCRIPT_TAIL_BYTES):
            params = item.get("params")
            update = params.get("update") if isinstance(params, dict) else None
            if isinstance(update, dict) and update:
                kind = str(update.get("sessionUpdate") or "")
                if kind == "agent_message_chunk" and not assistant:
                    assistant = _content_text(update.get("content")).strip()
                elif kind == "user_message_chunk":
                    user = _clean_user_prompt(_content_text(update.get("content")))
                    if user:
                        return user, assistant or best_assistant
                    break

            role = str(item.get("role") or item.get("type") or "").lower()
            if role in {"assistant", "agent"} and not assistant:
                assistant = _content_text(item.get("content")).strip()
            elif role in {"user", "human"}:
                user = _clean_user_prompt(_content_text(item.get("content")))
                if user:
                    return user, assistant or best_assistant
                break
        if assistant and not best_assistant:
            best_assistant = assistant
    return "", best_assistant


def _grok_user_prompt(
    payload: Mapping[str, object],
    recorded: Mapping[str, object],
) -> str:
    direct = _pick(
        payload,
        "prompt",
        "userPrompt",
        "user_prompt",
        "last_user_message",
        "lastUserMessage",
    )
    if isinstance(direct, str) and direct.strip():
        return _clean_user_prompt(direct)
    messages = (
        _pick(payload, "input-messages", "input_messages", "userMessages", "messages")
        or []
    )
    if isinstance(messages, list):
        for message in reversed(messages):
            if isinstance(message, str) and message.strip():
                return _clean_user_prompt(message)
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or message.get("type") or "").lower()
            if role not in {"", "user", "human"}:
                continue
            content = (
                message.get("content")
                or message.get("message")
                or message.get("text")
                or message.get("prompt")
            )
            text = _content_text(content)
            if text.strip():
                return _clean_user_prompt(text)
    recorded_prompt = recorded.get("prompt")
    return _clean_user_prompt(recorded_prompt) if isinstance(recorded_prompt, str) else ""


def _grok_agent_message(payload: Mapping[str, object]) -> str:
    value = _pick(
        payload,
        "last_agent_message",
        "last-assistant-message",
        "last_assistant_message",
        "lastAssistantMessage",
        "assistant_message",
        "assistantMessage",
        "message",
        "summary",
        "text",
        "raw",
    )
    return _content_text(value)


def _grok_event_subtitle(event: str) -> str:
    mapping = {
        "turn_complete": "turn complete",
        "stop": "turn complete",
        "approval_required": "需要你的确认",
        "agent_error": "agent error",
        "stopfailure": "agent error",
        "stop_failure": "agent error",
        "task_complete": "task complete",
        "session_ready": "session ready",
        "notification": "notification",
    }
    return mapping.get(event.replace("-", "_"), event or "")


def _codex_internal_task(payload: Mapping[str, object]) -> str:
    """Recognize TUI metadata requests leaked through legacy notify.

    Codex's ephemeral title/recap threads inherit notify even with hooks disabled.
    The legacy payload omits thread_source and these threads have no persisted
    metadata, so match their single generated prompt as well as the TUI client.
    A JSON title/recap response alone is also valid output from a user's task.
    """
    if (
        payload.get("type") != "agent-turn-complete"
        or payload.get("client") != "codex-tui"
    ):
        return ""
    messages = payload.get("input-messages") or payload.get("input_messages")
    if not isinstance(messages, list) or len(messages) != 1:
        return ""
    prompt = messages[0]
    if not isinstance(prompt, str):
        return ""
    instructions, separator, context = prompt.partition("\n\n")
    if not separator:
        return ""
    if (
        instructions.startswith(
            "Write a brief catch-up for a user returning to this Codex task. "
        )
        and instructions.endswith("markdown, lists, and tool chatter.")
        and context.startswith("Recent conversation:\n")
    ):
        return "internal_recap"
    if instructions == (
        "Write a brief catch-up for a user returning to this task. "
        "Return JSON with summary and nullable next_action."
    ):
        # Structured recaps put multiple instruction paragraphs before history.
        recap_instructions, conversation_separator, _ = context.partition(
            "\n\nConversation:\n"
        )
        if (
            conversation_separator
            and recap_instructions.startswith("Summary:")
            and "\n\nNext_action:" in recap_instructions
        ):
            return "internal_recap"
    if (
        instructions.startswith(
            "Generate a concise, single-line task title of at most "
        )
        and "Do not answer the request." in instructions
        and context.startswith(("User prompt:\n", "Recent conversation messages:\n"))
    ):
        return "internal_title"
    return ""


def _codex_latest_user_prompt(payload: Mapping[str, object]) -> str:
    messages = payload.get("input-messages") or payload.get("input_messages") or []
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if isinstance(message, str):
            return message
        if isinstance(message, dict):
            content = (
                message.get("content")
                or message.get("message")
                or message.get("text")
            )
            if isinstance(content, str):
                return content
    return ""


def _codex_home(environment: Mapping[str, str]) -> Path:
    home = Path(environment.get("HOME", str(Path.home()))).expanduser()
    return Path(environment.get("CODEX_HOME") or home / ".codex").expanduser().resolve()


def _parse_json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _codex_normalize_thread_metadata(row: Mapping[str, object]) -> dict[str, object]:
    source = _parse_json_object(row.get("source"))
    subagent_value = source.get("subagent") or source.get("sub_agent") or {}
    subagent = subagent_value if isinstance(subagent_value, dict) else {}
    spawn_value = subagent.get("thread_spawn") or subagent.get("threadSpawn") or {}
    thread_spawn = spawn_value if isinstance(spawn_value, dict) else {}
    agent_path = str(row.get("agent_path") or thread_spawn.get("agent_path") or "")
    nickname = str(
        row.get("agent_nickname") or thread_spawn.get("agent_nickname") or ""
    )
    role = str(row.get("agent_role") or thread_spawn.get("agent_role") or "")
    parent_thread_id = str(
        row.get("parent_thread_id")
        or thread_spawn.get("parent_thread_id")
        or ""
    )
    depth = thread_spawn.get("depth")
    if not isinstance(depth, int) or isinstance(depth, bool):
        parts = [part for part in agent_path.split("/") if part]
        depth = max(0, len(parts) - 1) if parts and parts[0] == "root" else None
    thread_source = str(row.get("thread_source") or "")
    is_subagent = bool(
        thread_source == "subagent"
        or parent_thread_id
        or agent_path
        or thread_spawn
    )
    task_name = agent_path.rstrip("/").rsplit("/", 1)[-1] if agent_path else ""
    return {
        "is_subagent": is_subagent,
        "thread_source": thread_source,
        "parent_thread_id": parent_thread_id,
        "depth": depth,
        "agent_path": agent_path,
        "task_name": task_name,
        "nickname": nickname,
        "role": role,
        "model": str(row.get("model") or ""),
        "reasoning_effort": str(row.get("reasoning_effort") or ""),
        "rollout_path": str(row.get("rollout_path") or ""),
    }


def _codex_query_thread_metadata(
    thread_id: str,
    environment: Mapping[str, str],
) -> dict[str, object]:
    if not thread_id:
        return {}
    codex_home = _codex_home(environment)
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    for path in codex_sessions.find_state_dbs(codex_home):
        if not path.is_file():
            continue
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
                connection.row_factory = sqlite3.Row
                try:
                    row = connection.execute(
                        """
                        SELECT
                            t.thread_source,
                            t.source,
                            t.agent_path,
                            t.agent_nickname,
                            t.agent_role,
                            t.model,
                            t.reasoning_effort,
                            t.rollout_path,
                            e.parent_thread_id
                        FROM threads AS t
                        LEFT JOIN thread_spawn_edges AS e
                          ON e.child_thread_id = t.id
                        WHERE t.id = ?
                        """,
                        (thread_id,),
                    ).fetchone()
                except sqlite3.OperationalError:
                    row = connection.execute(
                        """
                        SELECT
                            t.thread_source,
                            t.source,
                            t.agent_path,
                            t.agent_nickname,
                            t.agent_role,
                            t.model,
                            t.reasoning_effort,
                            t.rollout_path,
                            NULL AS parent_thread_id
                        FROM threads AS t
                        WHERE t.id = ?
                        """,
                        (thread_id,),
                    ).fetchone()
                if row is not None:
                    return _codex_normalize_thread_metadata(dict(row))
        except (OSError, sqlite3.Error):
            continue
    return {}


def _codex_root_thread_title(
    thread_id: str,
    environment: Mapping[str, str],
) -> str:
    if not thread_id:
        return ""
    codex_home = _codex_home(environment)
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    for path in codex_sessions.find_state_dbs(codex_home):
        if not path.is_file():
            continue
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
                connection.row_factory = sqlite3.Row
                try:
                    row = connection.execute(
                        """
                        WITH RECURSIVE ancestry(id, title, depth) AS (
                            SELECT id, title, 0
                            FROM threads
                            WHERE id = ?
                            UNION ALL
                            SELECT parent.id, parent.title, ancestry.depth + 1
                            FROM ancestry
                            JOIN thread_spawn_edges AS edge
                              ON edge.child_thread_id = ancestry.id
                            JOIN threads AS parent
                              ON parent.id = edge.parent_thread_id
                            WHERE ancestry.depth < 32
                        )
                        SELECT title
                        FROM ancestry
                        ORDER BY depth DESC
                        LIMIT 1
                        """,
                        (thread_id,),
                    ).fetchone()
                except sqlite3.OperationalError:
                    row = connection.execute(
                        "SELECT title FROM threads WHERE id = ?",
                        (thread_id,),
                    ).fetchone()
                if row is not None:
                    return _compact(row["title"] or "")
        except (OSError, sqlite3.Error):
            continue
    return ""


def _codex_effective_segments(
    thread_id: str,
    environment: Mapping[str, str],
    rollout_path: str = "",
) -> list[dict[str, object]]:
    """Return verified effective lineage segments (earliest to latest) with bounds.

    Never accepts headerless, oversized, malformed, or foreign-SID files, and when
    a verified committed head exists, follows its effective lineage so uncommitted
    sibling rollouts cannot inject foreign or stale Goal context.
    """
    codex_home = _codex_home(environment)
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    verified_anchor: Path | None = None
    if rollout_path:
        raw_p = Path(rollout_path).expanduser()
        resolved = codex_sessions.resolve_alternate_rollout_path(
            raw_p, codex_home, expected_sid=thread_id or None
        )
        if resolved is not None:
            meta, err = codex_sessions.read_rollout_meta_detailed(resolved, max_lines=1)
            if err is None and meta is not None and (not thread_id or meta.get("sid") == thread_id):
                verified_anchor = resolved

    if not thread_id:
        return (
            [{"path": verified_anchor, "end_ordinal_exclusive": None, "end_byte_offset": None}]
            if verified_anchor is not None
            else []
        )

    if verified_anchor is None:
        committed, conflict = codex_sessions.resolve_committed_head_detailed(
            thread_id, codex_home, verify_header=True
        )
        if conflict:
            return []
        verified_anchor = committed

    dir_rollouts = codex_sessions.find_session_rollouts(
        thread_id,
        codex_home,
        verify_header=True,
    )
    all_cands: list[Path] = list(dir_rollouts)
    if verified_anchor is not None and verified_anchor not in all_cands:
        all_cands.append(verified_anchor)
    if not all_cands:
        return []

    effective, _, _ = codex_sessions.resolve_effective_lineage(
        thread_id,
        all_cands,
        sqlite_path=verified_anchor,
        codex_home=codex_home,
    )
    ordered: list[dict[str, object]] = []
    seen_paths: set[Path] = set()
    for seg in effective:
        seg_path = seg.get("path")
        seg_meta = seg.get("meta")
        if (
            isinstance(seg_path, Path)
            and isinstance(seg_meta, dict)
            and seg_meta.get("sid") == thread_id
            and seg_path not in seen_paths
        ):
            seen_paths.add(seg_path)
            ordered.append(
                {
                    "path": seg_path,
                    "end_ordinal_exclusive": seg.get("end_ordinal_exclusive"),
                    "end_byte_offset": seg.get("end_byte_offset"),
                }
            )
    return ordered


def _codex_rollout_candidates(
    thread_id: str,
    environment: Mapping[str, str],
    rollout_path: str = "",
) -> list[Path]:
    return [
        seg["path"]
        for seg in reversed(_codex_effective_segments(thread_id, environment, rollout_path))
        if isinstance(seg.get("path"), Path)
    ]


def _codex_query_goal(
    thread_id: str,
    environment: Mapping[str, str],
) -> dict[str, object]:
    if not thread_id:
        return {}
    codex_home = _codex_home(environment)
    for path in (
        codex_home / "goals_1.sqlite",
        codex_home / "sqlite" / "goals_1.sqlite",
    ):
        if not path.is_file():
            continue
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
                connection.row_factory = sqlite3.Row
                row = connection.execute(
                    """
                    SELECT goal_id, objective, status
                    FROM thread_goals
                    WHERE thread_id = ?
                    """,
                    (thread_id,),
                ).fetchone()
                if row is not None:
                    return dict(row)
        except (OSError, sqlite3.Error):
            continue
    return {}


def _iter_jsonl_reverse(path: Path, chunk_size: int = 64 * 1024):
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    yield from codex_sessions.iter_rollout_records_reverse(path, chunk_size=chunk_size)


def _codex_response_item_text(payload: Mapping[str, object]) -> str:
    content = payload.get("content") or []
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts: list[str] = []
    for item in content:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            texts.append(str(item["text"]))
    return "\n".join(texts)


def _codex_turn_has_goal_context(
    thread_id: str,
    turn_id: str,
    environment: Mapping[str, str],
    rollout_path: str = "",
) -> bool:
    if not thread_id or not turn_id:
        return False
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    seen: set[Path] = set()
    for seg in reversed(
        _codex_effective_segments(
            thread_id,
            environment,
            rollout_path,
        )
    ):
        candidate = seg.get("path")
        if not isinstance(candidate, Path):
            continue
        end_ord = seg.get("end_ordinal_exclusive")
        end_byte = seg.get("end_byte_offset")
        end_ord_int = end_ord if isinstance(end_ord, int) and not isinstance(end_ord, bool) else None
        end_byte_int = end_byte if isinstance(end_byte, int) and not isinstance(end_byte, bool) else None
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        if codex_sessions.is_compressed_rollout(resolved):
            # Stream compressed rollouts forward in O(1) memory, honoring effective
            # byte/ordinal bounds and resetting on each task_started for turn_id.
            # Use strict=True so corrupt/trailing-garbage zstd streams never suppress alerts.
            found_goal = False
            saw_task_started = False
            byte_pos = 0
            try:
                for raw_b in codex_sessions.iter_rollout_bytes_lines(resolved, strict=True):
                    line_start = byte_pos
                    byte_pos += len(raw_b)
                    if end_byte_int is not None and (
                        line_start >= end_byte_int or (line_start < end_byte_int < byte_pos)
                    ):
                        break
                    line = raw_b.decode("utf-8", errors="replace")
                    if turn_id not in line:
                        continue
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    rec_ord = record.get("ordinal")
                    if (
                        end_ord_int is not None
                        and isinstance(rec_ord, int)
                        and not isinstance(rec_ord, bool)
                        and rec_ord >= end_ord_int
                    ):
                        continue
                    payload = record.get("payload") or {}
                    if not isinstance(payload, dict):
                        continue
                    if (
                        record.get("type") == "event_msg"
                        and payload.get("type") == "task_started"
                        and payload.get("turn_id") == turn_id
                    ):
                        saw_task_started = True
                        found_goal = False
                    elif record.get("type") == "response_item" and payload.get("role") == "user":
                        metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
                        if not isinstance(metadata, dict) or metadata.get("turn_id") != turn_id:
                            continue
                        text = _codex_response_item_text(payload)
                        if _GOAL_CONTEXT_RE.search(text) or "<goal_context>" in text:
                            found_goal = True
            except OSError:
                found_goal = False
                continue
            if found_goal:
                return True
            if saw_task_started:
                # Latest attempt of turn_id started in this segment without Goal context.
                return False
            continue
        for record in codex_sessions.iter_rollout_records_reverse(
            resolved, max_bytes=end_byte_int
        ):
            if not isinstance(record, dict):
                continue
            rec_ord = record.get("ordinal")
            if (
                end_ord_int is not None
                and isinstance(rec_ord, int)
                and not isinstance(rec_ord, bool)
                and rec_ord >= end_ord_int
            ):
                continue
            payload = record.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if record.get("type") == "response_item" and payload.get("role") == "user":
                metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
                if not isinstance(metadata, dict) or metadata.get("turn_id") != turn_id:
                    continue
                text = _codex_response_item_text(payload)
                if _GOAL_CONTEXT_RE.search(text) or "<goal_context>" in text:
                    return True
            if (
                record.get("type") == "event_msg"
                and payload.get("type") == "task_started"
                and payload.get("turn_id") == turn_id
            ):
                # Latest attempt of turn_id started here without Goal context — do not
                # inspect older ancestor segments for a superseded earlier attempt.
                return False
    return False


def _codex_rollout_thread_metadata(
    thread_id: str,
    environment: Mapping[str, str],
    rollout_path: str = "",
) -> dict[str, object]:
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import codex_sessions

    seen: set[Path] = set()
    for candidate in _codex_rollout_candidates(
        thread_id,
        environment,
        rollout_path,
    ):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            for idx, line in enumerate(codex_sessions.iter_rollout_lines(resolved)):
                if idx >= 12:
                    break
                if not line.strip():
                    continue
                record = json.loads(line)
                if not isinstance(record, dict) or record.get("type") != "session_meta":
                    continue
                payload = record.get("payload") or {}
                if not isinstance(payload, dict):
                    break
                if thread_id and payload.get("id") and payload.get("id") != thread_id:
                    break
                metadata = dict(payload)
                metadata["rollout_path"] = str(resolved)
                return _codex_normalize_thread_metadata(metadata)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
    return {}


def _codex_thread_metadata(
    payload: Mapping[str, object],
    environment: Mapping[str, str],
) -> dict[str, object]:
    thread_id = _compact(payload.get("thread-id") or payload.get("thread_id"))
    metadata = _codex_query_thread_metadata(thread_id, environment)
    if metadata.get("is_subagent"):
        return metadata
    rollout = _codex_rollout_thread_metadata(
        thread_id,
        environment,
        str(metadata.get("rollout_path") or ""),
    )
    return rollout if rollout.get("is_subagent") else metadata


def _codex_clean_tmux_thread_title(value: object) -> str:
    text = _compact(value)
    for prefix in _CODEX_TITLE_ACTION_PREFIXES:
        if text == prefix:
            return ""
        marker = f"{prefix} | "
        if text.startswith(marker):
            return _compact(text[len(marker) :])
    if text in _CODEX_TITLE_SPINNER_FRAMES:
        return ""
    for spinner in _CODEX_TITLE_SPINNER_FRAMES:
        marker = f"{spinner} "
        if text.startswith(marker):
            return _compact(text[len(marker) :])
    return text


def _codex_tmux_thread_title(environment: Mapping[str, str]) -> str:
    pane_id = environment.get("TMUX_PANE", "")
    if not pane_id:
        return ""
    configured = environment.get("AIPANE_TMUX") or environment.get("TMUX_BIN")
    command = shlex.split(configured) if configured else ["tmux"]
    if not command:
        return ""
    try:
        result = subprocess.run(
            [*command, "display-message", "-p", "-t", pane_id, "#{pane_title}"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            env=dict(environment),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return _codex_clean_tmux_thread_title(result.stdout)


def _plain_notification_text(value: object) -> str:
    text = _MARKDOWN_LINK_RE.sub(r"\1", str(value or ""))
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text)
    text = re.sub(r"^\s*[-*+]\s+", "", text)
    return _compact(text.replace("`", "").replace("**", "").replace("__", ""))


def _result_summary(value: object) -> str:
    lines = [line for line in str(value or "").splitlines() if line.strip()]
    pairs = [
        (line, _plain_notification_text(line))
        for line in lines
        if _plain_notification_text(line)
    ]
    if not pairs:
        return ""
    while len(pairs) > 1 and pairs[0][1] in {
        "结论",
        "完成内容",
        "验证结果",
        "结果",
    }:
        pairs.pop(0)
    first = pairs[0][1]
    modified = re.match(r"^已完成[，,]\s*仅修改\s*(.*?)[。.]?$", first)
    if modified:
        target = modified.group(1).strip().rstrip("：:")
        if not target:
            targets: list[str] = []
            for raw_line, cleaned_line in pairs[1:]:
                if not re.match(r"^\s*[-*+]\s+", raw_line):
                    break
                for file_name in _FILE_TOKEN_RE.findall(cleaned_line):
                    if file_name not in targets:
                        targets.append(file_name)
            if targets:
                suffix = "等" if len(targets) > 3 else ""
                target = "、".join(targets[:3]) + suffix
        if target:
            return f"已完成 {target} 改造"
    return first


def _content_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_content_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if not isinstance(value, dict):
        return ""
    if value.get("type") == "text" and isinstance(value.get("text"), str):
        return str(value["text"])
    for key in ("text", "content", "message"):
        nested = value.get(key)
        if isinstance(nested, (str, list, dict)):
            text = _content_text(nested)
            if text:
                return text
    return ""


def _clean_user_prompt(value: object) -> str:
    text = str(value or "").strip()
    matches = re.findall(
        r"<user_query(?:\s[^>]*)?>\s*(.*?)\s*</user_query>",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return (matches[-1] if matches else text).strip()


def _project_title(directory: str, fallback: str) -> str:
    if not directory:
        return fallback
    try:
        result = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--show-toplevel"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        root = result.stdout.strip()
        if root:
            return Path(root).name
    except Exception:
        pass
    return Path(directory).name or fallback


def _tmux_focus_target(
    environment: Mapping[str, str],
) -> tuple[str, str, str, str]:
    pane_id = environment.get("TMUX_PANE", "")
    if not pane_id:
        return "", "", "", ""
    configured = environment.get("AIPANE_TMUX") or environment.get("TMUX_BIN")
    if configured:
        command = shlex.split(configured)
    elif Path("/opt/homebrew/bin/tmux").exists():
        command = ["/opt/homebrew/bin/tmux"]
    else:
        command = ["tmux"]
    if not command:
        return "", "", pane_id, ""
    try:
        result = subprocess.run(
            [
                *command,
                "display-message",
                "-p",
                "-t",
                pane_id,
                "#{session_name}\t#{window_id}\t#{pane_id}\t#{window_index}",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            env=dict(environment),
        )
    except (OSError, subprocess.SubprocessError):
        return "", "", pane_id, ""
    parts = result.stdout.strip().split("\t")
    if len(parts) != 4:
        return "", "", pane_id, ""
    return parts[0], parts[1], parts[2], parts[3]


def _tmux_coordinate(environment: Mapping[str, str]) -> str:
    pane_id = environment.get("TMUX_PANE", "")
    if not pane_id:
        return ""
    configured = environment.get("AIPANE_TMUX") or environment.get("TMUX_BIN")
    command = shlex.split(configured) if configured else ["tmux"]
    if not command:
        return ""
    try:
        result = subprocess.run(
            [
                *command,
                "display-message",
                "-p",
                "-t",
                pane_id,
                "#{session_id}\t#{window_index}\t#{pane_index}",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            env=dict(environment),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    parts = result.stdout.strip().split("\t")
    if len(parts) != 3:
        return ""
    session_id = parts[0].removeprefix("$")
    window_index, pane_index = parts[1:]
    if not all(part.isdecimal() for part in (session_id, window_index, pane_index)):
        return ""
    return f"{session_id}:{window_index}:{pane_index}"


_CLAUDE_BG_PANE_SEP = "\x1f"
_CLAUDE_BG_PANE_FORMAT = _CLAUDE_BG_PANE_SEP.join(
    (
        "#{pane_id}",
        "#{session_id}",
        "#{session_name}",
        "#{window_id}",
        "#{window_index}",
        "#{pane_index}",
        "#{pane_active}",
        "#{window_active}",
        "#{pane_current_command}",
        "#{pane_tty}",
        "#{pane_title}",
        "#{@tmux-window-wrap-activity-record}",
    )
)


def _claude_bg_module():
    lib_dir = str(Path(__file__).resolve().parent)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import claude_bg

    return claude_bg


def _claude_tmux_command(environment: Mapping[str, str]) -> list[str]:
    configured = environment.get("AIPANE_TMUX") or environment.get("TMUX_BIN")
    if configured:
        return shlex.split(configured)
    for candidate in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"):
        if Path(candidate).exists():
            return [candidate]
    return ["tmux"]


def _claude_focus_script(environment: Mapping[str, str], home: Path) -> Path:
    default_script = home / ".claude" / "hooks" / "focus-tmux.sh"
    if _executable(default_script):
        return default_script
    cfg = _claude_bg_module().claude_config_dir(environment, home=home)
    alt_script = cfg / "hooks" / "focus-tmux.sh"
    if alt_script != default_script and _executable(alt_script):
        return alt_script
    return default_script


def _claude_notify_executable(home: Path) -> Path:
    local_bin = home / ".local" / "bin" / "aipane-claude-notify"
    if _executable(local_bin):
        return local_bin
    return Path(__file__).resolve().parents[1] / "bin" / "aipane-claude-notify"


def _build_claude_bg_focus_action(
    job_id: str,
    environment: Mapping[str, str],
    *,
    home: Path,
) -> str:
    notify_bin = _claude_notify_executable(home)
    if not _executable(notify_bin):
        return ""
    args = [str(notify_bin), "--focus-bg", job_id]
    raw_config_dir = environment.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw_config_dir:
        args.extend(["--config-dir", raw_config_dir])
    return shlex.join(args)


def _pane_coordinate(pane: Mapping[str, object]) -> str:
    session_id = str(pane.get("session_id") or "").strip().removeprefix("$")
    window_index = str(pane.get("window_index") or "").strip()
    pane_index = str(pane.get("pane_index") or "").strip()
    if not all(part.isdecimal() for part in (session_id, window_index, pane_index)):
        return ""
    return f"{session_id}:{window_index}:{pane_index}"


def _list_tmux_panes_for_claude_bg(
    environment: Mapping[str, str],
) -> list[dict[str, object]]:
    command = _claude_tmux_command(environment)
    if not command:
        return []
    try:
        result = subprocess.run(
            [*command, "list-panes", "-a", "-F", _CLAUDE_BG_PANE_FORMAT],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            env=dict(environment),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    panes: list[dict[str, object]] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        parts = line.split(_CLAUDE_BG_PANE_SEP, 11)
        if len(parts) < 11 or not parts[0]:
            continue
        pane_id, session_id, session_name, window_id, window_index, pane_index = parts[:6]
        panes.append(
            {
                "pane_id": pane_id,
                "session_id": session_id,
                "session_name": session_name,
                "window_id": window_id,
                "window_index": window_index,
                "pane_index": pane_index,
                "pane_active": parts[6] == "1",
                "window_active": parts[7] == "1",
                "current_command": parts[8],
                "pane_tty": parts[9],
                "pane_title": parts[10],
                "activity_record": parts[11] if len(parts) > 11 else "",
                "tmux_target": f"{session_name}:{window_id}.{pane_id}",
            }
        )
    return panes


def _make_tmux_capture_pane(environment: Mapping[str, str]) -> Callable[[str], str]:
    command = _claude_tmux_command(environment)
    env_copy = dict(environment)

    def _capture(pane_id: str) -> str:
        if not pane_id or not command:
            return ""
        try:
            result = subprocess.run(
                [*command, "capture-pane", "-p", "-t", pane_id],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
                env=env_copy,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout or ""

    return _capture


def _bg_previous_bindings(
    panes: list[dict[str, object]],
) -> dict[str, Mapping[str, object]]:
    prev: dict[str, Mapping[str, object]] = {}
    for pane in panes:
        raw_act = pane.get("activity_record")
        rec: Mapping[str, object] | None = None
        if isinstance(raw_act, Mapping):
            rec = raw_act
        elif isinstance(raw_act, str) and raw_act.strip():
            try:
                parsed = json.loads(raw_act)
            except ValueError:
                parsed = None
            if isinstance(parsed, Mapping):
                rec = parsed
        if rec is None:
            continue
        bg = rec.get("claude_bg")
        if not isinstance(bg, Mapping) or not bg:
            bg = rec.get("claude_bg_prior")
        if not isinstance(bg, Mapping) or not bg:
            continue
        pane_id = str(pane.get("pane_id") or "").strip()
        if pane_id:
            prev[pane_id] = bg
    return prev


def _bg_pane_priority(pane: Mapping[str, object]) -> tuple[int, int]:
    pane_active = bool(pane.get("pane_active"))
    window_active = bool(pane.get("window_active"))
    return (
        1 if (window_active and pane_active) else 0,
        1 if window_active else 0,
    )


def _resolve_claude_bg_attached_pane(
    job_id: str,
    *,
    snapshot: object,
    environment: Mapping[str, str],
    tmux_panes_loader: Callable[[Mapping[str, str]], list[dict[str, object]]] | None = None,
    capture_pane: Callable[[str], str] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
) -> tuple[object | None, dict[str, object] | None]:
    raw_panes = (
        tmux_panes_loader(environment)
        if tmux_panes_loader is not None
        else _list_tmux_panes_for_claude_bg(environment)
    )
    if not raw_panes:
        return None, None
    panes: list[dict[str, object]] = []
    for item in raw_panes:
        if not isinstance(item, Mapping):
            continue
        pane = dict(item)
        if not (pane.get("tmux_target") or pane.get("claude_target") or pane.get("target")):
            sess = str(pane.get("session_name") or "").strip()
            win = str(pane.get("window_id") or "").strip()
            pid = str(pane.get("pane_id") or "").strip()
            if sess and win and pid:
                pane["tmux_target"] = f"{sess}:{win}.{pid}"
        panes.append(pane)
    if not panes:
        return None, None

    claude_bg_mod = _claude_bg_module()
    previous_bindings = _bg_previous_bindings(panes)
    effective_capture = capture_pane or _make_tmux_capture_pane(environment)
    tty_cache: dict[int, str] = {}
    base_tty_lookup = (
        claude_bg_mod.default_process_tty
        if process_tty_lookup is None
        else process_tty_lookup
    )

    def _cached_tty_lookup(pid: int) -> str:
        if pid not in tty_cache:
            try:
                tty_cache[pid] = base_tty_lookup(pid)
            except (OSError, subprocess.SubprocessError):
                tty_cache[pid] = ""
        return tty_cache[pid]

    bindings = claude_bg_mod.find_attached_panes_for_job(
        snapshot,
        job_id,
        panes,
        capture_pane=effective_capture,
        previous_bindings=previous_bindings,
        process_tty_lookup=_cached_tty_lookup,
    )
    if not bindings:
        return None, None

    pane_by_id = {
        str(p.get("pane_id") or "").strip(): p
        for p in panes
        if str(p.get("pane_id") or "").strip()
    }
    matched: list[tuple[object, dict[str, object]]] = []
    for binding in bindings:
        pane = pane_by_id.get(binding.pane_id)
        if pane is not None:
            matched.append((binding, pane))
    if not matched:
        return None, None
    return max(matched, key=lambda pair: _bg_pane_priority(pair[1]))


def focus_claude_bg_job(
    job_id: str,
    *,
    environment: Mapping[str, str] | None = None,
    config_dir: str | Path | None = None,
    tmux_panes_loader: Callable[[Mapping[str, str]], list[dict[str, object]]] | None = None,
    capture_pane: Callable[[str], str] | None = None,
    process_exists: Callable[[int], bool] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
    run_command: Callable[[list[str], float], bool] | None = None,
) -> bool:
    """Focus a live tmux pane currently attached to Claude background `job_id`.

    Checks live attachments at click time; returns False without switching focus
    if no pane is currently attached to `job_id`.
    """
    cleaned_job_id = str(job_id or "").strip()
    if not cleaned_job_id:
        return False
    env = dict(os.environ if environment is None else environment)
    if config_dir is not None and str(config_dir).strip():
        env["CLAUDE_CONFIG_DIR"] = str(Path(str(config_dir).strip()).expanduser())

    claude_bg_mod = _claude_bg_module()
    snapshot = claude_bg_mod.load_claude_bg_snapshot(
        env,
        process_exists=process_exists,
    )
    _, preferred_pane = _resolve_claude_bg_attached_pane(
        cleaned_job_id,
        snapshot=snapshot,
        environment=env,
        tmux_panes_loader=tmux_panes_loader,
        capture_pane=capture_pane,
        process_tty_lookup=process_tty_lookup,
    )
    if preferred_pane is None:
        return False

    session_name = str(preferred_pane.get("session_name") or "").strip()
    window_id = str(preferred_pane.get("window_id") or "").strip()
    pane_id = str(preferred_pane.get("pane_id") or "").strip()
    window_index = str(preferred_pane.get("window_index") or "").strip()
    if not any((session_name, window_id, pane_id, window_index)):
        return False

    def _exec(cmd: list[str], timeout: float) -> bool:
        if run_command is not None:
            try:
                return bool(run_command(cmd, timeout))
            except Exception:
                return False
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                env=env,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    home = Path(env.get("HOME", str(Path.home()))).expanduser()
    focus_script = _claude_focus_script(env, home)
    if _executable(focus_script):
        return _exec([str(focus_script), session_name, window_id, pane_id, window_index], 5.0)

    tmux_cmd = _claude_tmux_command(env)
    if tmux_cmd and pane_id:
        target_win = (
            f"{session_name}:{window_index}"
            if (session_name and window_index)
            else window_id
        )
        if target_win:
            _exec([*tmux_cmd, "switch-client", "-t", target_win], 3.0)
            _exec([*tmux_cmd, "select-window", "-t", target_win], 3.0)
        return _exec([*tmux_cmd, "select-pane", "-t", pane_id], 3.0)
    return False

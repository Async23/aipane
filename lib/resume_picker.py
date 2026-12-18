"""Select an exact session for CLIs without a native launch-time picker."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
import sys
from urllib.parse import unquote

import agent_sessions
import agy_sessions
import tui_picker


@dataclass(frozen=True)
class Session:
    sid: str
    updated: float
    title: str


def workspace_logs(agent: str, cwd: Path) -> Iterator[Session]:
    for log in agent_sessions.discover_agent_files(agent):
        title = ""
        if agent == "dsh":
            header = agent_sessions.read_first_json(log.path) or {}
            if (header.get("type") != "session" or header.get("id") != log.session_id
                    or header.get("origin") == "subagent"):
                continue
            workspace = header.get("cwd")
        else:
            try:
                summary = json.loads((log.path.parent / "summary.json").read_text())
            except (OSError, ValueError):
                summary = {}
            if not isinstance(summary, dict):
                summary = {}
            info = summary.get("info")
            workspace = info.get("cwd") if isinstance(info, dict) else None
            workspace = workspace or unquote(log.path.parent.parent.name)
            title = summary.get("generated_title") or summary.get("session_summary") or summary.get("title")
        if not isinstance(workspace, str) or not os.path.isabs(workspace):
            continue
        if Path(workspace).resolve() == cwd:
            yield Session(log.session_id, log.mtime, title or agent_sessions.extract_preview(log))


def antigravity_sessions(cwd: Path) -> Iterator[Session]:
    home = agy_sessions.cli_home()
    index = agy_sessions.conversation_index(home)
    launcher = shlex.split(os.environ.get("AIPANE_AGY_LAUNCH_CMD") or "agy")
    allow_shadowed = agy_sessions.uses_agy_launcher(launcher)
    # A native trajectory may exist before the CLI publishes a transcript or index entry.
    mtimes: dict[str, float] = {}
    for artifact in (home / "conversations").glob("*"):
        if artifact.suffix not in {".db", ".pb"} or not agy_sessions.SID.fullmatch(artifact.stem):
            continue
        try:
            mtimes[artifact.stem] = max(mtimes.get(artifact.stem, 0), artifact.stat().st_mtime)
        except OSError:
            continue
    for sid, mtime in mtimes.items():
        if not agy_sessions.session_exists(sid, str(cwd), home, allow_shadowed=allow_shadowed,
                                           conversations=index):
            continue
        item = index.get(sid)
        summary = item.get("summary") if isinstance(item, dict) else None
        title = (summary.get("Title") or summary.get("Preview")) if isinstance(summary, dict) else None
        if not title:
            path = home / "brain" / sid / ".system_generated/logs/transcript_full.jsonl"
            title = agent_sessions.extract_preview(agent_sessions.SessionFile("antigravity", sid, path, mtime, 0))
        yield Session(sid, mtime, title)


def pick(tool: str, cwd: Path) -> str:
    names = {"d": "dsh-TUI", "g": "Grok", "a": "Antigravity"}
    conflicts = {}
    if tool == "a":
        sessions = list(antigravity_sessions(cwd))
        conflicts = agy_sessions.resume_conflicts({s.sid for s in sessions}, agy_sessions.cli_home())
    else:
        sessions = workspace_logs({"d": "dsh", "g": "grok"}[tool], cwd)
    rows = []
    for session in sorted(sessions, key=lambda s: (-s.updated, s.sid)):
        sid = session.sid
        if not sid.strip() or sid.startswith("-") or not sid.isprintable():
            continue
        date = datetime.fromtimestamp(session.updated).strftime("%Y-%m-%d %H:%M")
        title = agent_sessions.clean_preview(tui_picker.display_text(session.title)) or "无标题"
        if sid in conflicts:
            title = f"[{tui_picker.display_text(conflicts[sid])}] {title}"
        label = f"{date}  {title}  {sid}"
        rows.append(tui_picker.PickerRow(sid, label, label[5:], f"{title}\n{sid}", search_text=sid))
    if not rows:
        raise ValueError(f"{cwd} 中没有可恢复的 {names[tool]} 会话")
    page = tui_picker.PickerPage(
        header_wide="最近活动          标题或首句 · 会话 ID",
        header_narrow="最近活动     标题或首句 · 会话 ID",
        rows=tuple(rows), border_label=f" {names[tool]} 会话 ",
        subtitle=tui_picker.display_text(cwd), ghost="输入标题或 ID 筛选", item_name="会话",
    )
    return tui_picker.select(page)


if __name__ == "__main__":
    try:
        tool = sys.argv[1]
        selected = sys.argv[2] if len(sys.argv) > 2 else pick(tool, Path.cwd().resolve())
        if tool == "a":
            # The session may have been opened or closed while the list was visible.
            agy_sessions.check_manual_resume(selected, agy_sessions.cli_home())
        print(selected)
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError) as exc:
        cmd = os.environ.get("AIPANE_RESUME_CMD") or "air"
        print(f"{cmd}: {exc}", file=sys.stderr)
        sys.exit(1)

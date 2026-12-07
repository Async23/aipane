"""Shared helpers for MiniMax Code (mcode) hook adaptation, tmux recovery, and metadata."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence


MCODE_TITLE_STATUS_MAP: dict[str, tuple[str, str, bool]] = {
    "Working": ("busy", "mcode_title_working", False),
    "Needs approval": ("busy", "mcode_title_needs_approval", True),
    "Needs input": ("busy", "mcode_title_needs_input", True),
    "Needs login": ("busy", "mcode_title_needs_login", True),
    "Ready": ("idle", "mcode_title_ready", False),
    "Done": ("idle", "mcode_title_done", False),
    "Failed": ("idle", "mcode_title_failed", False),
    "Stopped": ("idle", "mcode_title_stopped", False),
    "Error": ("idle", "mcode_title_error", False),
}

_SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder>.*?</system-reminder>",
    re.DOTALL | re.IGNORECASE,
)
_GENERIC_MCODE_TITLES = frozenset({"", "new session", "session", "mcode"})


@dataclass(frozen=True)
class TmuxContext:
    """Resolved tmux targeting metadata for an mcode hook process."""

    pane_id: str
    socket_path: str = ""
    server_pid: str = ""
    tmux_env: str = ""
    pane_tty: str = ""


def _env_home(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    raw = env.get("HOME", "").strip()
    return Path(raw) if raw else Path.home()


def expand_path(raw: str, environment: Mapping[str, str] | None = None) -> Path:
    """Expand leading '~' against environment['HOME'] rather than only os.environ."""
    text = raw.strip()
    if text == "~":
        return _env_home(environment)
    if text.startswith("~/"):
        return _env_home(environment) / text[2:]
    return Path(text).expanduser()


def mcode_data_dir(environment: Mapping[str, str] | None = None) -> Path:
    """Resolve mcode's data root: MINIMAX_DATA_DIR || MAVIS_DATA_DIR || ~/.minimax."""
    env = os.environ if environment is None else environment
    raw = (
        env.get("MINIMAX_DATA_DIR", "").strip()
        or env.get("MAVIS_DATA_DIR", "").strip()
    )
    if raw:
        return expand_path(raw, env).absolute()
    return (_env_home(env) / ".minimax").absolute()


def aipane_state_dir(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    raw = env.get("AIPANE_STATE_DIR", "").strip()
    if raw:
        return expand_path(raw, env).absolute()
    xdg = env.get("XDG_DATA_HOME", "").strip()
    base = expand_path(xdg, env) if xdg else (_env_home(env) / ".local" / "share")
    return (base / "aipane").absolute()


def aipane_registry_path(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    raw = env.get("AIPANE_REGISTRY", "").strip()
    if raw:
        return expand_path(raw, env).absolute()
    return aipane_state_dir(env) / "registry.jsonl"


def tmux_command(environment: Mapping[str, str] | None = None) -> list[str]:
    """Return a runnable tmux command argv, tolerating stripped hook PATH."""
    env = os.environ if environment is None else environment
    configured = (env.get("AIPANE_TMUX") or env.get("TMUX_BIN") or "").strip()
    if configured:
        parsed = shlex.split(configured)
        if parsed:
            return parsed
    found = shutil.which("tmux", path=env.get("PATH"))
    if found:
        return [found]
    for fallback in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux"):
        if Path(fallback).is_file() and os.access(fallback, os.X_OK):
            return [fallback]
    return ["tmux"]


def parse_tmux_env(tmux_value: str) -> tuple[str, str]:
    """Extract (socket_path, server_pid) from a TMUX env value."""
    raw = (tmux_value or "").strip()
    if not raw:
        return "", ""
    parts = raw.rsplit(",", 2)
    if len(parts) == 3:
        return parts[0], parts[1]
    if len(parts) == 2:
        return parts[0], parts[1]
    return raw, ""


def _default_ps_runner(pid: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ps", "-o", "ppid=,tty=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        timeout=1.5,
    )


def find_ancestor_tty(
    pid: int | None = None,
    *,
    ps_runner: Callable[[int], subprocess.CompletedProcess[str]] | None = None,
    max_depth: int = 32,
) -> str:
    """Walk the PPID chain to find the nearest ancestor process with a valid TTY."""
    runner = ps_runner or _default_ps_runner
    cur = os.getpid() if pid is None else pid
    seen: set[int] = set()
    for _ in range(max_depth):
        if cur <= 1 or cur in seen:
            break
        seen.add(cur)
        try:
            completed = runner(cur)
        except (OSError, subprocess.SubprocessError):
            break
        if completed.returncode != 0:
            break
        line = completed.stdout.strip()
        if not line:
            break
        parts = line.split(maxsplit=1)
        if not parts:
            break
        try:
            ppid = int(parts[0])
        except ValueError:
            break
        tty = parts[1].strip() if len(parts) > 1 else ""
        if tty and tty not in {"?", "??", "-"}:
            return tty.removeprefix("/dev/")
        cur = ppid
    return ""


def candidate_tmux_sockets(
    environment: Mapping[str, str] | None = None,
    *,
    uid: int | None = None,
) -> list[Path]:
    """List candidate tmux UNIX socket files for the current user."""
    env = os.environ if environment is None else environment
    user_id = os.getuid() if uid is None else uid
    dirs: list[Path] = []
    tmux_tmpdir = env.get("TMUX_TMPDIR", "").strip()
    if tmux_tmpdir:
        dirs.append(expand_path(tmux_tmpdir, env) / f"tmux-{user_id}")
    dirs.append(Path(f"/private/tmp/tmux-{user_id}"))
    dirs.append(Path(f"/tmp/tmux-{user_id}"))
    tmpdir = env.get("TMPDIR", "").strip()
    if tmpdir:
        dirs.append(expand_path(tmpdir, env) / f"tmux-{user_id}")

    seen_dirs: set[Path] = set()
    sockets: list[Path] = []
    seen_sockets: set[Path] = set()
    for directory in dirs:
        try:
            resolved_dir = directory.resolve(strict=True)
        except OSError:
            continue
        if resolved_dir in seen_dirs or not resolved_dir.is_dir():
            continue
        seen_dirs.add(resolved_dir)
        try:
            entries = sorted(resolved_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat()
            except OSError:
                continue
            if not stat.S_ISSOCK(info.st_mode):
                continue
            try:
                resolved_sock = entry.resolve(strict=True)
            except OSError:
                resolved_sock = entry
            if resolved_sock not in seen_sockets:
                seen_sockets.add(resolved_sock)
                sockets.append(entry)
    return sockets


def _query_tmux_panes(
    argv: Sequence[str],
    environment: Mapping[str, str],
    tmux_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> list[tuple[str, str, str, str]]:
    try:
        if tmux_runner is not None:
            completed = tmux_runner(list(argv))
        else:
            completed = subprocess.run(
                list(argv),
                check=False,
                capture_output=True,
                text=True,
                timeout=1.5,
                env=dict(environment),
            )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0 or not completed.stdout:
        return []
    rows: list[tuple[str, str, str, str]] = []
    for line in completed.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        pane_id = parts[0].strip()
        pane_tty = parts[1].strip()
        socket_path = parts[2].strip()
        server_pid = parts[3].strip() if len(parts) >= 4 else ""
        if pane_id and pane_tty:
            rows.append((pane_id, pane_tty, socket_path, server_pid))
    return rows


def resolve_tmux_context(
    env: Mapping[str, str] | None = None,
    pid: int | None = None,
    *,
    ps_runner: Callable[[int], subprocess.CompletedProcess[str]] | None = None,
    tmux_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    socket_scanner: Callable[[Mapping[str, str]], Sequence[Path]] | None = None,
) -> TmuxContext | None:
    """Resolve (pane_id, socket_path, server_pid, tmux_env) for an mcode hook.

    1) Respects explicit TMUX_PANE / TMUX in ``env`` (for unit tests & CLI dry runs).
       When ``TMUX_PANE`` is explicitly present as an empty string and ``pid`` is
       omitted, treats tmux lookup as intentionally disabled.
    2) Otherwise walks the PPID chain to find the nearest ancestor TTY (e.g.
       ``ttys043``) and matches it via ``tmux list-panes -a`` on the default
       server first, then any user tmux sockets under ``/private/tmp/tmux-<uid>``
       or ``$TMPDIR/tmux-<uid>``.
    """
    environment = dict(os.environ if env is None else env)
    explicit_pane = environment.get("TMUX_PANE")
    if explicit_pane is not None:
        pane_id = explicit_pane.strip()
        if pane_id:
            tmux_env = environment.get("TMUX", "").strip()
            socket_path, server_pid = parse_tmux_env(tmux_env)
            return TmuxContext(
                pane_id=pane_id,
                socket_path=socket_path,
                server_pid=server_pid,
                tmux_env=tmux_env,
            )
        if pid is None:
            return None

    short_tty = find_ancestor_tty(pid, ps_runner=ps_runner)
    if not short_tty:
        return None

    base_cmd = tmux_command(environment)
    fmt = "#{pane_id}\t#{pane_tty}\t#{socket_path}\t#{pid}"
    seen_sockets: set[str] = set()

    def _match_rows(rows: Sequence[tuple[str, str, str, str]]) -> TmuxContext | None:
        for pane_id, pane_tty, socket_path, server_pid in rows:
            if socket_path:
                seen_sockets.add(socket_path)
                try:
                    seen_sockets.add(str(Path(socket_path).resolve()))
                except OSError:
                    pass
            if pane_tty.removeprefix("/dev/") == short_tty:
                if socket_path and server_pid:
                    tmux_env = f"{socket_path},{server_pid},0"
                elif socket_path:
                    tmux_env = f"{socket_path},0,0"
                else:
                    tmux_env = ""
                return TmuxContext(
                    pane_id=pane_id,
                    socket_path=socket_path,
                    server_pid=server_pid,
                    tmux_env=tmux_env,
                    pane_tty=pane_tty,
                )
        return None

    # Try default server (or explicit AIPANE_TMUX) first.
    default_rows = _query_tmux_panes(
        [*base_cmd, "list-panes", "-a", "-F", fmt],
        environment,
        tmux_runner=tmux_runner,
    )
    matched = _match_rows(default_rows)
    if matched is not None:
        return matched

    # Fall back to scanning per-user tmux sockets (e.g. non-default -L servers).
    scanner = socket_scanner or candidate_tmux_sockets
    tmux_bin = base_cmd[0]
    for sock in scanner(environment):
        sock_str = str(sock)
        try:
            resolved_str = str(sock.resolve())
        except OSError:
            resolved_str = sock_str
        if sock_str in seen_sockets or resolved_str in seen_sockets:
            continue
        rows = _query_tmux_panes(
            [tmux_bin, "-S", sock_str, "list-panes", "-a", "-F", fmt],
            environment,
            tmux_runner=tmux_runner,
        )
        matched = _match_rows(rows)
        if matched is not None:
            return matched
    return None


def env_with_tmux_context(
    env: Mapping[str, str] | None,
    ctx: TmuxContext | None,
) -> dict[str, str]:
    """Return a copy of ``env`` enriched with resolved TMUX_PANE and TMUX."""
    merged = dict(os.environ if env is None else env)
    if ctx is None:
        return merged
    if ctx.pane_id:
        merged["TMUX_PANE"] = ctx.pane_id
    if ctx.tmux_env and not merged.get("TMUX"):
        merged["TMUX"] = ctx.tmux_env
    return merged


def parse_payload(raw: str | bytes | Mapping[str, object] | None) -> dict[str, object]:
    """Safely parse an mcode hook JSON payload into a dict."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return {}
    stripped = raw.strip()
    if not stripped:
        return {}
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _str_field(payload: Mapping[str, object], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def extract_fields(payload: Mapping[str, object] | None) -> dict[str, object]:
    """Normalize common mcode hook payload fields."""
    data = payload if isinstance(payload, Mapping) else {}
    tool_input = data.get("tool_input")
    return {
        "hook_event_name": _str_field(data, "hook_event_name", "event"),
        "session_id": _str_field(data, "session_id", "sessionId"),
        "cwd": _str_field(data, "cwd"),
        "turn_id": _str_field(data, "turn_id", "turnId"),
        "tool_name": _str_field(data, "tool_name", "toolName"),
        "tool_use_id": _str_field(data, "tool_use_id", "toolUseId"),
        "tool_input": dict(tool_input) if isinstance(tool_input, Mapping) else {},
        "agent_id": _str_field(data, "agent_id", "agentId"),
        "agent_type": _str_field(data, "agent_type", "agentType"),
        "last_assistant_message": _str_field(
            data, "last_assistant_message", "lastAssistantMessage"
        ),
        "stop_hook_active": data.get("stop_hook_active") is True,
        "prompt": _str_field(data, "prompt"),
        "source": _str_field(data, "source"),
        "reason": _str_field(data, "reason"),
        "transcript_path": _str_field(data, "transcript_path", "transcriptPath"),
    }


def is_subagent_payload(payload: Mapping[str, object] | None) -> bool:
    """Return True when an mcode hook payload comes from a subagent."""
    if not isinstance(payload, Mapping):
        return False
    event = _str_field(payload, "hook_event_name", "event")
    if event in {"SubagentStart", "SubagentStop"}:
        return True
    return bool(_str_field(payload, "agent_id", "agentId"))


def extract_ask_user_question(tool_input: object) -> str:
    """Extract the first user-facing question from mcode's ask_user tool_input."""
    if not isinstance(tool_input, Mapping):
        return ""
    questions = tool_input.get("questions")
    if isinstance(questions, list):
        for item in questions:
            if isinstance(item, Mapping):
                for key in ("question", "title", "prompt"):
                    text = item.get(key)
                    if isinstance(text, str) and text.strip():
                        return text.strip()
            elif isinstance(item, str) and item.strip():
                return item.strip()
    for key in ("question", "prompt", "title"):
        text = tool_input.get(key)
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


def parse_mcode_pane_title(title: str) -> dict[str, object] | None:
    """Parse mcode's native terminal title ``<Status> | [<Title> | ]MCode``.

    Returns ``{"status", "state", "waiting", "reason", "title"}`` or ``None``.
    """
    if not isinstance(title, str) or "MCode" not in title:
        return None
    parts = [segment.strip() for segment in title.split("|")]
    if len(parts) < 2 or "MCode" not in parts:
        return None
    status_idx = -1
    status_name = ""
    for idx, part in enumerate(parts):
        if part in MCODE_TITLE_STATUS_MAP:
            status_idx = idx
            status_name = part
            break
    if not status_name:
        return None
    state, reason, waiting = MCODE_TITLE_STATUS_MAP[status_name]
    session_parts = [
        part
        for idx, part in enumerate(parts)
        if idx != status_idx and part != "MCode" and part
    ]
    session_title = " | ".join(session_parts)
    if session_title.lower() in _GENERIC_MCODE_TITLES:
        session_title = ""
    return {
        "status": status_name,
        "state": state,
        "waiting": waiting,
        "reason": reason,
        "title": session_title,
    }


def record_session_binding(
    pane_id: str,
    session_id: str,
    cwd: str = "",
    *,
    socket_path: str = "",
    server_pid: str = "",
    cmd: str = "mcode",
    environment: Mapping[str, str] | None = None,
    now_sec: int | None = None,
) -> bool:
    """Append a pane->mcode session record to aipane's JSONL registry."""
    if not pane_id or not session_id:
        return False
    env = os.environ if environment is None else environment
    if not socket_path or not server_pid:
        env_sock, env_srv = parse_tmux_env(env.get("TMUX", ""))
        socket_path = socket_path or env_sock
        server_pid = server_pid or env_srv
    registry = aipane_registry_path(env)
    record = {
        "ts": int(time.time()) if now_sec is None else int(now_sec),
        "sock": socket_path,
        "srv": str(server_pid),
        "pane": pane_id,
        "tool": "m",
        "sid": session_id,
        "cwd": cwd,
        "cmd": cmd,
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        registry.parent.mkdir(parents=True, exist_ok=True)
        with registry.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.write(line)
                handle.flush()
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True
    except OSError:
        return False


def _slice_utf16(text: str, start_offset: int, end_offset: int) -> str:
    if start_offset < 0 or end_offset <= start_offset:
        return ""
    encoded = text.encode("utf-16-le")
    byte_start = start_offset * 2
    byte_end = end_offset * 2
    if byte_end > len(encoded):
        return ""
    try:
        return encoded[byte_start:byte_end].decode("utf-16-le").strip()
    except UnicodeDecodeError:
        return ""


def _clean_mcode_user_text(message: Mapping[str, object]) -> str:
    content = message.get("content")
    raw_text = ""
    if isinstance(content, str):
        raw_text = content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, Mapping) and block.get("type") == "text":
                value = block.get("text")
                if isinstance(value, str) and value:
                    raw_text = value
                    break
    if not raw_text:
        return ""
    canonical = message.get("canonicalTextRange")
    if isinstance(canonical, Mapping):
        start = canonical.get("startOffset")
        end = canonical.get("endOffset")
        if (
            isinstance(start, int)
            and not isinstance(start, bool)
            and isinstance(end, int)
            and not isinstance(end, bool)
        ):
            sliced = _slice_utf16(raw_text, start, end)
            if sliced:
                return sliced
    return _SYSTEM_REMINDER_RE.sub("", raw_text).strip()


def _read_tail_jsonl(path: Path, max_bytes: int = 512 * 1024) -> list[dict[str, object]]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return []
    if start:
        newline = data.find(b"\n")
        if newline < 0:
            return []
        data = data[newline + 1 :]
    rows: list[dict[str, object]] = []
    for raw_line in data.splitlines():
        if not raw_line.strip():
            continue
        try:
            item = json.loads(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def read_mcode_session_context(
    session_id: str,
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read-only lookup of mcode session title, latest user prompt, and assistant reply."""
    if not session_id or Path(session_id).name != session_id or session_id in {".", ".."}:
        return {}
    data_dir = mcode_data_dir(environment)
    db_path = data_dir / "v2" / "sqlite" / "runtime-state.sqlite"
    title = ""
    prompt = ""
    assistant = ""
    history_rel = ""

    if db_path.is_file():
        import sqlite3

        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    """
                    SELECT title, history_relative_dir
                    FROM local_runtime_sessions
                    WHERE session_id = ?
                    LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                if row is not None:
                    raw_title = str(row["title"] or "").strip()
                    if raw_title.lower() not in _GENERIC_MCODE_TITLES:
                        title = raw_title
                    history_rel = str(row["history_relative_dir"] or "").strip()
                msg_rows = conn.execute(
                    """
                    SELECT role, data_json
                    FROM local_runtime_message_rows
                    WHERE session_id = ? AND role IN ('user', 'assistant')
                    ORDER BY created_at_ms DESC
                    LIMIT 12
                    """,
                    (session_id,),
                ).fetchall()
                for msg_row in msg_rows:
                    role = str(msg_row["role"] or "")
                    try:
                        data = json.loads(str(msg_row["data_json"] or "{}"))
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    text = data.get("msg_content")
                    if not isinstance(text, str) or not text.strip():
                        continue
                    if role == "user" and not prompt:
                        cleaned = _SYSTEM_REMINDER_RE.sub("", text).strip()
                        if cleaned:
                            prompt = cleaned
                    elif role == "assistant" and not assistant:
                        assistant = text.strip()
                    if prompt and assistant:
                        break
        except (OSError, sqlite3.Error):
            pass

    if (not prompt or not assistant) and history_rel:
        sessions_root = (data_dir / "v2" / "sessions").resolve()
        candidate = (sessions_root / history_rel / "messages.jsonl").resolve()
        try:
            candidate.relative_to(sessions_root)
            within_root = True
        except ValueError:
            within_root = False
        if within_root and candidate.is_file():
            for record in reversed(_read_tail_jsonl(candidate)):
                message = record.get("message")
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role == "user" and not prompt:
                    cleaned = _clean_mcode_user_text(message)
                    if cleaned:
                        prompt = cleaned
                elif role == "assistant" and not assistant:
                    content = message.get("content")
                    if isinstance(content, list):
                        texts = [
                            str(block["text"]).strip()
                            for block in content
                            if isinstance(block, dict)
                            and block.get("type") == "text"
                            and isinstance(block.get("text"), str)
                            and block["text"].strip()
                        ]
                        if texts:
                            assistant = "\n".join(texts)
                if prompt and assistant:
                    break

    return {"title": title, "prompt": prompt, "assistant": assistant}

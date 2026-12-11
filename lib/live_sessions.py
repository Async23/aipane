"""Fast, read-only live tmux pane to authoritative AI session resolution.

Shared narrow waist consumed by aipane-sessions (panes, read --pane, yank,
preview) and bin/tmux-session-picker. Avoids spawning macOS `ps` on hot paths
by combining a single `tmux list-panes` query with batched `lsof` and native
per-agent runtime files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import time
import urllib.parse
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import agent_identity
import claude_bg
import codex_sessions
from agent_activity_contract import (
    ACTIVITY_RECORD_OPTION,
    IDENTITY_OPTIONS,
    PANE_IDENTITY_CHIP_OPTION,
    PANE_IDENTITY_OWNER_OPTION,
    PANE_IDENTITY_RECORD_OPTION,
    PANE_IDENTITY_TONE_OPTION,
)
from agent_tones import NEUTRAL_TONE, TONE_CODES

FIELD_SEP = "\x1f"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CLAUDE_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
GENERIC_TITLES = frozenset(
    {
        "",
        "agy",
        "antigravity",
        "codex",
        "codexx",
        "claude",
        "kimi",
        "dsh",
        "dsh-tui",
        "grok",
        "pi",
        "node",
        "mcode",
        "minimax-code",
    }
)
MCODE_STATUS_PREFIXES = frozenset(
    {
        "ready",
        "working",
        "needs approval",
        "needs input",
        "needs login",
        "done",
        "failed",
        "stopped",
        "error",
    }
)
MCODE_PACKAGE_RE = re.compile(r"(?:^|/)@minimax-ai/code(?:@[^/\s]+)?(?:/|$)")
MCODE_LSOF_PACKAGE_RE = re.compile(r"(?:^|/)@minimax-ai/code(?:/|$)")
NODE_FLAGS_WITH_VALUE = frozenset(
    {
        "-r",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "--conditions",
        "-C",
        "--env-file",
        "--env-file-if-exists",
        "--max-old-space-size",
        "--diagnostic-dir",
        "--redirect-warnings",
        "--title",
    }
)
NODE_INLINE_CODE_FLAGS = frozenset({"-e", "--eval", "-p", "--print"})

CANONICAL_AGENT = {
    "a": "antigravity",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "c": "claude",
    "claude": "claude",
    "x": "codex",
    "codex": "codex",
    "d": "dsh",
    "dsh": "dsh",
    "g": "grok",
    "grok": "grok",
    "k": "kimi",
    "kimi": "kimi",
    "m": "mcode",
    "mcode": "mcode",
    "minimax": "mcode",
    "minimax-code": "mcode",
    "p": "pi",
    "pi": "pi",
}

DISPLAY_AGENT = {
    "antigravity": "agy",
    "claude": "claude",
    "codex": "codex",
    "dsh": "dsh",
    "grok": "grok",
    "kimi": "kimi",
    "mcode": "mcode",
    "pi": "pi",
}


@dataclass(frozen=True)
class RawPane:
    pane_id: str
    session_name: str
    window_id: str
    window_index: str
    window_name: str
    pane_index: str
    pane_active: bool
    window_active: bool
    current_command: str
    cwd: str
    pane_tty: str
    pane_title: str
    socket_path: str
    server_pid: str
    pane_pid: str
    activity_record: str
    pane_in_mode: bool = False
    pane_top: int = 0
    pane_left: int = 0
    activity: str = ""
    ident_owner: str = ""
    ident_chip: str = ""
    ident_record: str = ""
    ident_tone: str = ""

    @property
    def coord(self) -> str:
        return f"{self.session_name}:{self.window_index}.{self.pane_index}"

    @property
    def claude_target(self) -> str:
        return f"{self.session_name}:{self.window_id}.{self.pane_id}"

    @property
    def short_tty(self) -> str:
        return self.pane_tty.removeprefix("/dev/")


@dataclass(frozen=True)
class LivePaneSession:
    pane_id: str
    coord: str
    session_name: str
    window_id: str
    window_index: str
    window_name: str
    pane_index: str
    pane_active: bool
    window_active: bool
    current_command: str
    cwd: str
    pane_tty: str
    pane_title: str
    agent: str
    agent_alias: str
    session_id: str
    title: str
    authority: str
    is_self: bool = False
    pane_in_mode: bool = False
    active_path: str = ""
    storage_root: str = ""
    pane_top: int = 0
    pane_left: int = 0
    activity: str = ""
    model_id: str = ""
    model_display: str = ""
    model_short: str = ""
    effort: str = ""
    identity_chip: str = ""
    identity_source: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "pane_id": self.pane_id,
            "coord": self.coord,
            "session_name": self.session_name,
            "window_id": self.window_id,
            "window_index": self.window_index,
            "window_name": self.window_name,
            "pane_index": self.pane_index,
            "pane_active": self.pane_active,
            "window_active": self.window_active,
            "is_self": self.is_self,
            "current_command": self.current_command,
            "agent": self.agent,
            "agent_alias": self.agent_alias,
            "session_id": self.session_id,
            "ref": f"{self.agent_alias}:{self.session_id}" if (self.agent_alias and self.session_id) else "",
            "title": self.title,
            "cwd": self.cwd,
            "authority": self.authority,
        }
        if self.active_path:
            out["active_path"] = self.active_path
        if self.storage_root:
            out["storage_root"] = self.storage_root
        if self.activity:
            out["activity"] = self.activity
        if self.model_id:
            out["model_id"] = self.model_id
        if self.model_display:
            out["model_display"] = self.model_display
        if self.model_short:
            out["model_short"] = self.model_short
        if self.effort:
            out["effort"] = self.effort
        if self.identity_chip:
            out["identity_chip"] = self.identity_chip
        if self.identity_source:
            out["identity_source"] = self.identity_source
        return out


def _default_process_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_safe_json(path: Path, max_bytes: int = 131072) -> dict[str, Any] | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _is_codex_cmd(cmd: str) -> bool:
    low = cmd.lower()
    return low in {"codex", "codexx"} or low.startswith("codex-")


def is_claude_command(cmd: str) -> bool:
    low = cmd.lower()
    return low in {"claude", "claude-guard"} or bool(CLAUDE_VERSION_RE.match(cmd))


def _is_grok_cmd(cmd: str) -> bool:
    low = cmd.lower()
    return low == "grok" or low.startswith("grok-")


def _is_kimi_cmd(cmd: str) -> bool:
    low = cmd.lower()
    return low == "kimi" or low.startswith("kimi-")


def _is_pi_cmd(cmd: str) -> bool:
    low = cmd.lower()
    return low == "pi" or low.startswith("pi-")


def _is_dsh_cmd(cmd: str) -> bool:
    low = cmd.lower()
    return low in {"dsh", "dsh-tui", "dst"}


def _split_cmd_tokens(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _is_mcode_executable(token: str) -> bool:
    base = os.path.basename((token or "").strip().lower().replace("\\", "/"))
    return (
        base in {"mcode", "minimax-code"}
        or base.startswith("mcode-")
        or base.startswith("minimax-code-")
    )


def _is_mcode_script_token(token: str) -> bool:
    norm = (token or "").strip().lower().replace("\\", "/")
    if not norm:
        return False
    return _is_mcode_executable(norm) or bool(MCODE_PACKAGE_RE.search(norm))


def _find_node_script_token(args: list[str]) -> str:
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            return args[idx + 1] if idx + 1 < len(args) else ""
        if tok in NODE_INLINE_CODE_FLAGS or any(
            tok.startswith(f"{flag}=") for flag in ("--eval", "--print")
        ):
            return ""
        if tok in NODE_FLAGS_WITH_VALUE:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok
    return ""


def _is_mcode_argv(tokens: list[str]) -> bool:
    if not tokens:
        return False
    exe = tokens[0]
    if _is_mcode_executable(exe):
        return True
    exe_base = os.path.basename(exe.lower().replace("\\", "/"))
    if exe_base in {"node", "nodejs"}:
        script = _find_node_script_token(tokens[1:])
        return bool(script and _is_mcode_script_token(script))
    return False


def _is_mcode_cmd(cmd: str) -> bool:
    return _is_mcode_argv(_split_cmd_tokens(cmd))


def _is_mcode_ps_entry(comm_and_args: str) -> bool:
    tokens = _split_cmd_tokens(comm_and_args)
    if not tokens:
        return False
    if _is_mcode_executable(tokens[0]):
        return True
    first_base = os.path.basename(tokens[0].lower().replace("\\", "/"))
    if first_base in {"node", "nodejs"}:
        if len(tokens) >= 2 and os.path.basename(tokens[1].lower().replace("\\", "/")) in {"node", "nodejs"}:
            return _is_mcode_argv(tokens[1:])
        return _is_mcode_argv(tokens) or (len(tokens) >= 2 and _is_mcode_executable(tokens[1]))
    return False


def _extract_mcode_pane_title(raw: str) -> str:
    text = " ".join((raw or "").split()).strip()
    if not text:
        return ""
    if " | " in text:
        parts = [part.strip() for part in text.split(" | ")]
        if parts[-1].lower() in {"mcode", "minimax code", "minimax-code"}:
            if len(parts) >= 3:
                return _clean_title(" | ".join(parts[1:-1]).strip())
            if len(parts) == 2:
                return "" if parts[0].lower() in MCODE_STATUS_PREFIXES else _clean_title(parts[0])
    return _clean_title(text)


def _mcode_data_dir(environment: Mapping[str, str], home: Path) -> Path:
    for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
        val = environment.get(key)
        if val and val.strip():
            return Path(val.strip()).expanduser()
    return (home / ".minimax").expanduser()


def _mcode_data_root_from_sqlite_path(path_str: str) -> str:
    marker = "/v2/sqlite/runtime-state.sqlite"
    idx = path_str.find(marker)
    if idx <= 0:
        return ""
    tail = path_str[idx + len(marker) :]
    if tail not in {"", "-wal", "-shm"}:
        return ""
    return path_str[:idx]


def _norm_dir_key(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return os.path.normpath(os.path.expanduser(text))


def _clean_title(raw: str) -> str:
    text = " ".join((raw or "").split()).strip()
    low = text.lower()
    if low in GENERIC_TITLES or CLAUDE_VERSION_RE.match(text):
        return ""
    # Strip leading Claude busy/idle glyph noise only for emptiness check; keep readable text.
    return text


def _tmux_command(environment: Mapping[str, str]) -> list[str]:
    cmd = shlex.split(environment.get("AIPANE_TMUX", "tmux"))
    return cmd or ["tmux"]


def _make_capture_pane(
    environment: Mapping[str, str],
    *,
    base_cmd: list[str] | None = None,
    tmux_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> Callable[[str], str]:
    cmd = list(base_cmd) if base_cmd else _tmux_command(environment)
    env_copy = dict(environment)

    def _capture(pane_id: str) -> str:
        if not pane_id or not cmd:
            return ""
        args = [*cmd, "capture-pane", "-p", "-t", pane_id]
        try:
            if tmux_runner is not None:
                proc = tmux_runner(args)
            else:
                proc = subprocess.run(
                    args,
                    capture_output=True,
                    text=True,
                    env=env_copy,
                    timeout=2,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError):
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout or ""

    return _capture


def _pane_format() -> str:
    return FIELD_SEP.join(
        (
            "#{pane_id}",
            "#{session_name}",
            "#{window_id}",
            "#{window_index}",
            "#{window_name}",
            "#{pane_index}",
            "#{pane_active}",
            "#{window_active}",
            "#{pane_current_command}",
            "#{pane_tty}",
            "#{pane_title}",
            "#{socket_path}",
            "#{pid}",
            "#{pane_pid}",
            f"#{{{ACTIVITY_RECORD_OPTION}}}",
            "#{pane_in_mode}",
            "#{pane_top}",
            "#{pane_left}",
            "#{E:@aipane-pane-state}",
            f"#{{{PANE_IDENTITY_OWNER_OPTION}}}",
            f"#{{{PANE_IDENTITY_CHIP_OPTION}}}",
            f"#{{{PANE_IDENTITY_RECORD_OPTION}}}",
            f"#{{{PANE_IDENTITY_TONE_OPTION}}}",
            # Keep #{pane_current_path} last: on tmux 3.8+, slow FUSE/cloud-mount
            # cwd lookups exceeding FORMAT_TIME_LIMIT (100ms) truncate trailing tokens.
            "#{pane_current_path}",
        )
    )


def _safe_int(raw: str, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _parse_raw_pane(line: str) -> RawPane | None:
    fields = line.split(FIELD_SEP, 23)
    activity = ""
    ident_owner = ""
    ident_chip = ""
    ident_record = ""
    ident_tone = ""
    if len(fields) == 24 and fields[0]:
        pane_top = _safe_int(fields[16])
        pane_left = _safe_int(fields[17])
        if fields[18] in {"busy", "waiting"}:
            activity = fields[18]
        ident_owner = fields[19]
        ident_chip = fields[20]
        ident_record = fields[21]
        ident_tone = fields[22]
        cwd = fields[23]
    elif len(fields) == 23 and fields[0]:
        pane_top = _safe_int(fields[16])
        pane_left = _safe_int(fields[17])
        if fields[18] in {"busy", "waiting"}:
            activity = fields[18]
        ident_owner = fields[19]
        ident_chip = fields[20]
        ident_record = fields[21]
        cwd = fields[22]
    elif len(fields) in {19, 20} and fields[0]:
        pane_top = _safe_int(fields[16])
        pane_left = _safe_int(fields[17])
        if len(fields) == 20 and fields[18] in {"busy", "waiting"}:
            activity = fields[18]
        cwd = fields[-1]
    elif len(fields) == 17 and fields[0]:
        pane_top = 0
        pane_left = 0
        cwd = fields[16]
    else:
        return None
    return RawPane(
        pane_id=fields[0],
        session_name=fields[1],
        window_id=fields[2],
        window_index=fields[3],
        window_name=fields[4],
        pane_index=fields[5],
        pane_active=fields[6] == "1",
        window_active=fields[7] == "1",
        current_command=fields[8],
        cwd=cwd,
        pane_tty=fields[9],
        pane_title=fields[10],
        socket_path=fields[11],
        server_pid=fields[12],
        pane_pid=fields[13],
        activity_record=fields[14],
        pane_in_mode=fields[15] == "1",
        pane_top=pane_top,
        pane_left=pane_left,
        activity=activity,
        ident_owner=ident_owner,
        ident_chip=ident_chip,
        ident_record=ident_record,
        ident_tone=ident_tone,
    )


def list_raw_panes(
    *,
    target: str | None = None,
    window_id: str | None = None,
    environment: Mapping[str, str] | None = None,
    tmux_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> list[RawPane]:
    env = dict(os.environ if environment is None else environment)
    cmd = _tmux_command(env)
    if target:
        args = [*cmd, "display-message", "-p", "-t", target, _pane_format()]
    elif window_id:
        args = [*cmd, "list-panes", "-t", window_id, "-F", _pane_format()]
    else:
        args = [*cmd, "list-panes", "-a", "-F", _pane_format()]
    try:
        if tmux_runner is not None:
            proc = tmux_runner(args)
        else:
            proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    out: list[RawPane] = []
    for line in proc.stdout.splitlines():
        parsed = _parse_raw_pane(line)
        if parsed is not None:
            out.append(parsed)
    return out


def _state_dir(environment: Mapping[str, str], home: Path) -> Path:
    explicit = environment.get("AIPANE_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    xdg = environment.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else (home / ".local/share")
    return base / "aipane"


def _load_registry_latest(
    socket_path: str,
    server_pid: str,
    environment: Mapping[str, str],
    home: Path,
) -> dict[str, dict[str, str]]:
    registry_path = Path(
        environment.get("AIPANE_REGISTRY") or (_state_dir(environment, home) / "registry.jsonl")
    ).expanduser()
    if not registry_path.is_file():
        return {}
    result: dict[str, dict[str, str]] = {}
    srv_needle = f'"{server_pid}"'.encode("utf-8")
    try:
        with registry_path.open("rb") as fh:
            for raw in fh:
                if srv_needle not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("sock") != socket_path or str(rec.get("srv", "")) != str(server_pid):
                    continue
                pane = rec.get("pane")
                sid = rec.get("sid")
                tool = rec.get("tool")
                if isinstance(pane, str) and pane and isinstance(sid, str) and sid:
                    entry_rec = {
                        "sid": sid,
                        "tool": str(tool or ""),
                        "cwd": str(rec.get("cwd", "")),
                    }
                    ch = rec.get("codex_home")
                    if isinstance(ch, str) and ch:
                        entry_rec["codex_home"] = ch
                    result[pane] = entry_rec
    except OSError:
        return {}
    return result


def _parse_activity_record(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _run_lsof_batch(
    pids: list[int],
    *,
    lsof_runner: Callable[[list[str]], str] | None = None,
) -> dict[int, dict[str, Any]]:
    """Run one batched `lsof` over PIDs, returning {pid: {'ttys': set, 'writable_jsonl': list, 'paths': list}}."""
    if not pids:
        return {}
    pid_arg = ",".join(str(p) for p in sorted(set(pids)))
    args = ["lsof", "-nP", "-a", "-p", pid_arg, "-F", "pfan"]
    try:
        if lsof_runner is not None:
            stdout = lsof_runner(args)
        else:
            res = subprocess.run(args, capture_output=True, text=True, timeout=3, check=False)
            if not res.stdout or res.returncode not in (0, 1):
                return {}
            stdout = res.stdout
    except (OSError, subprocess.SubprocessError):
        return {}

    info: dict[int, dict[str, Any]] = {}
    cur_pid = 0
    writable = False
    for line in stdout.splitlines():
        if line.startswith("p"):
            cur_pid = int(line[1:]) if line[1:].isdigit() else 0
            writable = False
            if cur_pid:
                info.setdefault(
                    cur_pid,
                    {
                        "ttys": set(),
                        "writable_jsonl": [],
                        "paths": [],
                        "mcode_paths": [],
                        "mcode_data_roots": [],
                    },
                )
        elif line.startswith("f"):
            writable = False
        elif line.startswith("a"):
            writable = line[1:] in {"w", "u"}
        elif line.startswith("n") and cur_pid:
            name = line[1:]
            entry = info[cur_pid]
            if name.startswith("/dev/ttys") or name.startswith("/dev/pts/"):
                entry["ttys"].add(name.removeprefix("/dev/"))
            elif writable and name.endswith(".jsonl"):
                entry["writable_jsonl"].append(name)
            if "pi-coding-agent" in name or "/.pi/" in name or "/pi/" in name:
                entry["paths"].append(name)
            mroot = _mcode_data_root_from_sqlite_path(name)
            if mroot or MCODE_LSOF_PACKAGE_RE.search(name.lower().replace("\\", "/")):
                entry["mcode_paths"].append(name)
                if mroot and mroot not in entry["mcode_data_roots"]:
                    entry["mcode_data_roots"].append(mroot)
    return info


def _find_pids_by_name(
    names: tuple[str, ...],
    *,
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
) -> list[int]:
    pids: list[int] = []
    for name in names:
        args = ["pgrep", "-x", name]
        try:
            if pgrep_runner is not None:
                pids.extend(pgrep_runner(args))
            else:
                res = subprocess.run(args, capture_output=True, text=True, timeout=2, check=False)
                if res.returncode == 0:
                    for tok in res.stdout.split():
                        if tok.isdigit():
                            pids.append(int(tok))
        except (OSError, subprocess.SubprocessError):
            continue
    return sorted(set(pids))


def _codex_rollout_meta(path_str: str) -> dict[str, str] | None:
    """Validate a writable JSONL opened by a confirmed Codex PID via its header.

    Does NOT pre-filter on `/sessions/` or `/archived_sessions/` path segments
    so future storage directories (e.g. `future_threads/`) are still detected
    and propagated as `active_path` for completeness verification and doctor.
    """
    path = Path(path_str)
    meta = codex_sessions.read_rollout_meta(path, max_lines=1)
    if not meta:
        return None
    return {
        "sid": str(meta["sid"]),
        "cwd": str(meta["cwd"]),
        "codex_home": str(meta.get("codex_home") or ""),
        "rollout": path_str,
    }


def _process_env_var(pid: int, var_name: str) -> str:
    """Read an environment variable from a live process via kernel envp (never argv)."""
    return codex_sessions.process_env_var(pid, var_name)


def _process_codex_home(pid: int, cwd: str = "") -> str:
    """Resolve verified CODEX_HOME for a live Codex process via kernel envp."""
    return codex_sessions.process_codex_home(pid, cwd=cwd or None)


def _pick_preferred_rollout_rec(
    prev: dict[str, str],
    curr: dict[str, str],
) -> dict[str, str]:
    """Pick the authoritative open rollout when one PID holds multiple writable FDs.

    If state_*.sqlite commits one of the open files, prefer that committed file so
    an uncommitted replacement/rollback FD opened before SQLite switches never
    overrides committed history.
    """
    chome_str = curr.get("codex_home") or prev.get("codex_home") or ""
    sid = curr.get("sid") or prev.get("sid") or ""
    if chome_str and sid:
        chome = Path(chome_str)
        sqlite_res, _ = codex_sessions.resolve_committed_head_detailed(
            sid, chome, verify_header=True, sqlite_only=True
        )
        if sqlite_res is not None:
            skey = codex_sessions.path_identity_key(sqlite_res)
            if codex_sessions.path_identity_key(Path(prev["rollout"])) == skey:
                return prev
            if codex_sessions.path_identity_key(Path(curr["rollout"])) == skey:
                return curr
    try:
        prev_p = Path(prev["rollout"])
        curr_p = Path(curr["rollout"])
        prev_m = codex_sessions.read_rollout_meta(prev_p, max_lines=1)
        curr_m = codex_sessions.read_rollout_meta(curr_p, max_lines=1)
        ordered = codex_sessions.sort_rollout_entries([(prev_m, prev_p), (curr_m, curr_p)])
        return curr if ordered[-1][1] == curr_p else prev
    except OSError:
        return curr


def _collect_codex_tty_state(
    codex_panes: list[RawPane],
    *,
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
    lsof_runner: Callable[[list[str]], str] | None = None,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, list[int]]]:
    if not codex_panes:
        return {}, {}
    names = tuple(sorted({p.current_command for p in codex_panes if p.current_command} | {"codex"}))
    pids = _find_pids_by_name(names, pgrep_runner=pgrep_runner)
    if not pids:
        return {}, {}
    lsof_data = _run_lsof_batch(pids, lsof_runner=lsof_runner)
    tty_map: dict[str, list[dict[str, str]]] = {}
    tty_pids: dict[str, list[int]] = {}
    for pid, entry in lsof_data.items():
        if not entry["ttys"]:
            continue
        for tty in entry["ttys"]:
            pid_bucket = tty_pids.setdefault(tty, [])
            if pid not in pid_bucket:
                pid_bucket.append(pid)
        if not entry["writable_jsonl"]:
            continue
        pid_codex_home: str | None = None
        records: dict[tuple[str, str], dict[str, str]] = {}
        for jpath in entry["writable_jsonl"]:
            meta = _codex_rollout_meta(jpath)
            if meta is not None:
                if not meta["codex_home"]:
                    if pid_codex_home is None:
                        pid_codex_home = _process_env_var(pid, "CODEX_HOME")
                    if pid_codex_home:
                        meta["codex_home"] = str(Path(pid_codex_home).expanduser().resolve())
                key = (meta["codex_home"], meta["sid"])
                prev = records.get(key)
                records[key] = meta if prev is None else _pick_preferred_rollout_rec(prev, meta)
        if not records:
            continue
        for tty in entry["ttys"]:
            bucket = tty_map.setdefault(tty, [])
            for rec in records.values():
                if rec not in bucket:
                    bucket.append(rec)
    return tty_map, tty_pids


def _build_codex_tty_map(
    codex_panes: list[RawPane],
    *,
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
    lsof_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, list[dict[str, str]]]:
    tty_map, _ = _collect_codex_tty_state(
        codex_panes, pgrep_runner=pgrep_runner, lsof_runner=lsof_runner
    )
    return tty_map


def _normalize_short_tty(raw: str) -> str:
    text = (raw or "").strip()
    if not text or text in {"?", "??", "-"}:
        return ""
    return text.removeprefix("/dev/")


def _batch_process_ttys(pids: Iterable[int]) -> dict[int, str]:
    """Query controlling TTYs for multiple live PIDs in a single `ps` call."""
    clean_pids = sorted({pid for pid in pids if type(pid) is int and pid > 0})
    if not clean_pids:
        return {}
    pid_arg = ",".join(str(pid) for pid in clean_pids)
    try:
        proc = subprocess.run(
            ["ps", "-p", pid_arg, "-o", "pid=,tty="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    out: dict[int, str] = {pid: "" for pid in clean_pids} if proc.returncode == 0 else {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        out[pid] = _normalize_short_tty(parts[1])
    return out


def _claude_candidate_list(
    mapping: Mapping[str, Any],
    key: str,
) -> list[dict[str, Any]]:
    raw = mapping.get(key)
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []


def _select_claude_foreground_session(
    pane: RawPane,
    claude_by_target: Mapping[str, Any],
    claude_by_pane: Mapping[str, Any],
    *,
    tty_lookup: Callable[[int], str] | None,
    verify_tty: bool,
) -> dict[str, Any] | None:
    expected_tty = _normalize_short_tty(pane.pane_tty)
    target_cands = _claude_candidate_list(claude_by_target, pane.claude_target)
    pane_cands = _claude_candidate_list(claude_by_pane, pane.pane_id)

    def _matches_tty(cand: Mapping[str, Any]) -> bool:
        if not verify_tty or not expected_tty or tty_lookup is None:
            return True
        pid = cand.get("pid")
        if type(pid) is not int or pid <= 0:
            return False
        cand_tty = _normalize_short_tty(tty_lookup(pid))
        return bool(cand_tty) and cand_tty == expected_tty

    for cand in target_cands:
        if _matches_tty(cand):
            return cand

    # Fallback by bare pane_id (supports moved windows / renamed sessions on the same
    # tmux server). When TTY verification is active, require a known matching pane TTY
    # so another tmux server's pane with the same `%N` ID can never leak across servers.
    if verify_tty and not expected_tty:
        return None
    seen_pids = {cand.get("pid") for cand in target_cands if isinstance(cand.get("pid"), int)}
    for cand in pane_cands:
        if cand.get("pid") in seen_pids:
            continue
        if _matches_tty(cand):
            return cand
    return None


def _load_claude_sessions(
    environment: Mapping[str, str],
    home: Path,
    process_exists: Callable[[int], bool],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Return (by_tmux_target, by_pane_id) candidate lists (newest-first) from ~/.claude/sessions/*.json."""
    config_dir = Path(environment.get("CLAUDE_CONFIG_DIR") or (home / ".claude")).expanduser()
    sessions_dir = config_dir / "sessions"
    by_target_pid: dict[str, dict[int, dict[str, Any]]] = {}
    by_pane_pid: dict[str, dict[int, dict[str, Any]]] = {}
    if not sessions_dir.is_dir():
        return {}, {}
    try:
        entries = list(sessions_dir.glob("*.json"))
    except OSError:
        return {}, {}
    for path in entries:
        rec = _read_safe_json(path)
        if not rec:
            continue
        if str(rec.get("kind") or "").strip().lower() == "bg":
            continue
        pid = rec.get("pid")
        sid = rec.get("sessionId")
        tmux_target = rec.get("tmux")
        updated = rec.get("updatedAt") or rec.get("statusUpdatedAt") or rec.get("startedAt") or 0
        if (
            type(pid) is not int
            or pid <= 0
            or not isinstance(sid, str)
            or not sid
            or not isinstance(tmux_target, str)
            or not tmux_target
            or not process_exists(pid)
        ):
            continue
        item = {"pid": pid, "session_id": sid, "cwd": str(rec.get("cwd", "")), "updated_at": int(updated)}
        target_bucket = by_target_pid.setdefault(tmux_target, {})
        prev = target_bucket.get(pid)
        if prev is None or item["updated_at"] >= prev["updated_at"]:
            target_bucket[pid] = item
        pane_part = ""
        if "." in tmux_target:
            tail = tmux_target.rsplit(".", 1)[1]
            if tail.startswith("%"):
                pane_part = tail
        elif tmux_target.startswith("%"):
            pane_part = tmux_target
        if pane_part:
            pane_bucket = by_pane_pid.setdefault(pane_part, {})
            prev_p = pane_bucket.get(pid)
            if prev_p is None or item["updated_at"] >= prev_p["updated_at"]:
                pane_bucket[pid] = item

    def _sort_buckets(
        buckets: dict[str, dict[int, dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        return {
            key: sorted(
                pid_map.values(),
                key=lambda item: (item["updated_at"], item["pid"]),
                reverse=True,
            )
            for key, pid_map in buckets.items()
        }

    return _sort_buckets(by_target_pid), _sort_buckets(by_pane_pid)


def selected_claude_session(
    pane_id: str, command: str, tty: str, cwd: str, environment: Mapping[str, str],
    *, allow_foreground_child: bool = False,
) -> dict[str, Any] | None:
    """Read the native selection of the foreground Claude process on this pane's TTY."""
    if (not allow_foreground_child and not is_claude_command(command)) or not tty or not os.path.isabs(cwd):
        return None
    try:
        processes = subprocess.run(
            ["ps", "-ww", "-t", tty.removeprefix("/dev/"), "-o", "pid=,stat=,lstart=,args="],
            check=True, capture_output=True, text=True, errors="replace", timeout=2,
            env={**environment, "LC_ALL": "C", "TZ": "UTC"},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    home = Path(environment.get("HOME") or Path.home())
    sessions = Path(environment.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser() / "sessions"
    matches = []
    for line in processes.splitlines():
        fields = line.split(None, 7)
        if len(fields) != 8 or not fields[0].isdigit() or "+" not in fields[1]:
            continue
        executable = Path(fields[7].split(None, 1)[0])
        versioned = (executable.parent.parts[-2:] == ("claude", "versions")
                     and CLAUDE_VERSION_RE.fullmatch(executable.name) is not None)
        if executable.name not in {"claude", "claude-guard"} and not versioned:
            continue
        pid = int(fields[0])
        record = _read_safe_json(sessions / f"{pid}.json")
        if not record or type(record.get("pid")) is not int or record["pid"] != pid:
            continue
        started, target = record.get("procStart"), record.get("tmux")
        sid, native_cwd = record.get("sessionId"), record.get("cwd")
        # Claude records its process start in C locale, UTC. The pane ID
        # survives tmux moves and renames. Its live TTY identifies the server.
        if (not isinstance(started, str) or started.split() != fields[2:7]
                or not isinstance(target, str) or not target.endswith(f".{pane_id}")
                or not isinstance(sid, str) or not UUID_RE.fullmatch(sid)
                or not isinstance(native_cwd, str) or not os.path.isabs(native_cwd)
                or record.get("kind", "interactive") != "interactive"
                or (CLAUDE_VERSION_RE.fullmatch(command) and record.get("version") != command)
                or (versioned and record.get("version") != executable.name)):
            continue
        try:
            if os.path.samefile(native_cwd, cwd):
                matches.append({"pid": pid, "session_id": sid, "cwd": native_cwd})
        except (OSError, ValueError):
            continue
    return matches[0] if len(matches) == 1 else None


def _load_agy_runtime(
    pane: RawPane,
    environment: Mapping[str, str],
    home: Path,
    process_exists: Callable[[int], bool],
) -> dict[str, Any] | None:
    key = hashlib.sha256(f"{pane.socket_path}\0{pane.server_pid}\0{pane.pane_id}".encode()).hexdigest()
    path = _state_dir(environment, home) / "agy" / "runtime" / f"{key}.json"
    rec = _read_safe_json(path)
    if not rec or rec.get("version") != 1:
        return None
    pid = rec.get("pid")
    sid = rec.get("session_id")
    if (
        type(pid) is not int
        or pid <= 0
        or not process_exists(pid)
        or rec.get("pane") != pane.pane_id
        or rec.get("socket") != pane.socket_path
        or str(rec.get("server", "")) != pane.server_pid
        or rec.get("tty") != pane.short_tty
        or not isinstance(sid, str)
        or (sid and not UUID_RE.match(sid))
    ):
        return None
    return rec


def _load_dsh_sessions(
    panes: list[RawPane],
    environment: Mapping[str, str],
    home: Path,
    process_exists: Callable[[int], bool],
) -> dict[str, dict[str, Any]]:
    """Map pane_id -> validated dsh runtime session record."""
    homes: set[Path] = {Path(environment.get("DSH_HOME") or (home / ".dsh")).expanduser()}
    for pane in panes:
        rec = _parse_activity_record(pane.activity_record)
        if rec and isinstance(rec.get("dsh_runtime"), dict):
            ref_path = rec["dsh_runtime"].get("path")
            if isinstance(ref_path, str):
                p = Path(ref_path)
                if p.is_absolute() and p.parent.name == "activity" and p.parent.parent.name == "aipane":
                    homes.add(p.parents[2])

    by_pane: dict[str, list[dict[str, Any]]] = {}
    now_ms = time.time() * 1000 + 60_000
    for dsh_home in homes:
        sdir = dsh_home / "aipane" / "sessions"
        if not sdir.is_dir():
            continue
        try:
            entries = os.scandir(sdir)
        except OSError:
            continue
        with entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                stem = entry.name[:-5]
                if not stem.isdigit():
                    continue
                pid_from_name = int(stem)
                if not process_exists(pid_from_name):
                    continue
                rec = _read_safe_json(Path(entry.path), max_bytes=16384)
                if not rec or rec.get("version") != 1:
                    continue
                pid = rec.get("pid")
                pane_id = rec.get("pane_id")
                sid = rec.get("session_id")
                updated = rec.get("updated_at")
                if (
                    type(pid) is not int
                    or pid != pid_from_name
                    or not isinstance(pane_id, str)
                    or not pane_id
                    or not isinstance(sid, str)
                    or not sid
                    or type(updated) not in (int, float)
                    or not 0 < updated <= now_ms
                ):
                    continue
                by_pane.setdefault(pane_id, []).append(rec)

    resolved: dict[str, dict[str, Any]] = {}
    pane_lookup = {p.pane_id: p for p in panes}
    for pane_id, candidates in by_pane.items():
        pane = pane_lookup.get(pane_id)
        if pane is None:
            continue
        matched = [
            c
            for c in candidates
            if c.get("socket") == pane.socket_path and str(c.get("server_pid", "")) == pane.server_pid
        ]
        if len(matched) == 1:
            resolved[pane_id] = matched[0]
    return resolved


def _load_grok_tty_map(
    grok_panes: list[RawPane],
    environment: Mapping[str, str],
    home: Path,
    process_exists: Callable[[int], bool],
    lsof_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, list[dict[str, str]]]:
    if not grok_panes:
        return {}
    grok_home = Path(environment.get("GROK_HOME") or (home / ".grok")).expanduser()
    active_file = grok_home / "active_sessions.json"
    try:
        records = json.loads(active_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(records, list):
        return {}
    live_recs: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        pid = rec.get("pid")
        sid = rec.get("session_id")
        cwd = rec.get("cwd")
        if (
            type(pid) is not int
            or pid <= 0
            or not isinstance(sid, str)
            or not sid
            or not isinstance(cwd, str)
            or not os.path.isabs(cwd)
            or not process_exists(pid)
        ):
            continue
        try:
            uuid.UUID(sid)
        except ValueError:
            continue
        live_recs.append(rec)
    if not live_recs:
        return {}
    lsof_data = _run_lsof_batch([r["pid"] for r in live_recs], lsof_runner=lsof_runner)
    tty_map: dict[str, list[dict[str, str]]] = {}
    for rec in live_recs:
        ttys = lsof_data.get(rec["pid"], {}).get("ttys", set())
        for tty in ttys:
            tty_map.setdefault(tty, []).append({"sid": rec["session_id"], "cwd": rec["cwd"]})
    return tty_map


def _kimi_session_dir(
    sid: str,
    environment: Mapping[str, str],
    home: Path,
) -> Path | None:
    if not sid:
        return None
    roots: list[Path] = []
    for env_key in ("KIMI_CODE_HOME", "KIMI_HOME"):
        val = environment.get(env_key)
        if val:
            roots.append(Path(val).expanduser())
    if not roots:
        roots = [home / ".kimi-code", home / ".kimi"]
    for root in roots:
        index_path = root / "session_index.jsonl"
        if not index_path.is_file():
            continue
        try:
            lines = index_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            if sid not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if entry.get("sessionId") != sid or entry.get("deleted") is True:
                continue
            sdir = entry.get("sessionDir")
            if isinstance(sdir, str) and sdir:
                return Path(sdir).expanduser()
            break
    return None


def _kimi_state_title(
    sid: str,
    environment: Mapping[str, str],
    home: Path,
) -> str:
    sdir = _kimi_session_dir(sid, environment, home)
    if sdir is None:
        return ""
    state = _read_safe_json(sdir / "state.json")
    if state and isinstance(state.get("title"), str):
        return _clean_title(state["title"])
    return ""


def _claude_transcript_path(
    sid: str,
    cwd: str,
    environment: Mapping[str, str],
    home: Path,
) -> str:
    if not sid or "/" in sid or "\\" in sid or sid in {".", ".."}:
        return ""
    cfg = Path(environment.get("CLAUDE_CONFIG_DIR") or (home / ".claude")).expanduser()
    projects = cfg / "projects"
    if not projects.is_dir():
        return ""
    if cwd:
        slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        cand = projects / slug / f"{sid}.jsonl"
        if cand.is_file():
            return str(cand)
        try:
            resolved_cwd = str(Path(cwd).expanduser().resolve())
        except OSError:
            resolved_cwd = ""
        if resolved_cwd and resolved_cwd != cwd:
            slug2 = re.sub(r"[^A-Za-z0-9]", "-", resolved_cwd)
            cand2 = projects / slug2 / f"{sid}.jsonl"
            if cand2.is_file():
                return str(cand2)
    try:
        with os.scandir(projects) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                cand = Path(entry.path) / f"{sid}.jsonl"
                if cand.is_file():
                    return str(cand)
    except OSError:
        pass
    return ""


def _grok_summary_path(
    sid: str,
    cwd: str,
    environment: Mapping[str, str],
    home: Path,
) -> str:
    if not sid:
        return ""
    grok_home = Path(environment.get("GROK_HOME") or (home / ".grok")).expanduser()
    sessions = grok_home / "sessions"
    if cwd:
        encoded = urllib.parse.quote(cwd, safe="")
        cand = sessions / encoded / sid / "summary.json"
        if cand.is_file():
            return str(cand)
    return ""


def _pi_session_path(
    sid: str,
    cwd: str,
    environment: Mapping[str, str],
    home: Path,
) -> str:
    if not sid:
        return ""
    pi_root = Path(environment.get("PI_CODING_AGENT_DIR") or (home / ".pi" / "agent")).expanduser()
    sessions = pi_root / "sessions"
    if not sessions.is_dir():
        return ""
    if cwd:
        slug = f"--{cwd.lstrip('/').replace('/', '-')}--"
        sdir = sessions / slug
        if sdir.is_dir():
            matches = sorted(sdir.glob(f"*_{sid}.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
            if matches:
                return str(matches[0])
    return ""


def _dsh_session_path(
    sid: str,
    cwd: str,
    dsh_rec: Mapping[str, Any] | None,
    environment: Mapping[str, str],
    home: Path,
) -> str:
    if not sid:
        return ""
    root_str = ""
    if isinstance(dsh_rec, Mapping) and isinstance(dsh_rec.get("session_root"), str):
        root_str = dsh_rec["session_root"]
    if not root_str:
        root_str = environment.get("DSH_TUI_SESSION_ROOT") or str(
            Path(environment.get("DSH_HOME") or (home / ".dsh")).expanduser() / "sessions"
        )
    sroot = Path(root_str).expanduser()
    if cwd:
        slug = f"--{cwd.lstrip('/').replace('/', '-')}--"
        cand = sroot / slug / sid / "session.v4.jsonl.zstd"
        if cand.is_file():
            return str(cand)
    return ""


def _is_primary_cli_argv(args_s: str) -> bool:
    first = args_s.split(None, 1)[0] if args_s else ""
    base = Path(first).name.lower() if first else ""
    if base in {"claude", "codex", "grok", "pi", "kimi", "mcode", "minimax-code"}:
        return True
    if base.startswith(("codex-", "grok-", "pi-", "kimi-")) or CLAUDE_VERSION_RE.match(base):
        return True
    if base == "node" and any(tok in args_s for tok in ("pi-coding-agent", "@earendil-works/pi", "/pi/", "mcode")):
        return True
    return False


def _collect_tty_command_args(
    ttys: set[str],
    ps_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, str]:
    """Return `short_tty -> args` for primary AI CLI processes on requested ttys."""
    clean_ttys = sorted(t for t in ttys if t)
    if not clean_ttys:
        return {}
    cmd = ["ps", "-t", ",".join(clean_ttys), "-o", "tty=,stat=,args="]
    try:
        if ps_runner is not None:
            raw = ps_runner(cmd)
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
            raw = proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return {}
    out: dict[str, str] = {}
    for line in raw.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        tty_raw, stat_s, args_s = parts
        short_tty = tty_raw.removeprefix("/dev/")
        if not _is_primary_cli_argv(args_s):
            continue
        if short_tty not in out or "+" in stat_s:
            out[short_tty] = args_s
    return out


def _resolve_pi_node_pids(
    node_panes: list[RawPane],
    registry: Mapping[str, dict[str, str]],
    *,
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
    lsof_runner: Callable[[list[str]], str] | None = None,
    node_lsof_data: Mapping[int, dict[str, Any]] | None = None,
) -> tuple[set[str], dict[int, dict[str, Any]]]:
    """Return (confirmed Pi short TTYs, cached node lsof data)."""
    candidates = [
        p
        for p in node_panes
        if p.current_command.lower() == "node"
        and (registry.get(p.pane_id) or {}).get("tool") in {"p", "pi"}
    ]
    if not candidates:
        return set(), dict(node_lsof_data or {})
    if node_lsof_data is not None:
        lsof_data = dict(node_lsof_data)
    else:
        pids = _find_pids_by_name(("node",), pgrep_runner=pgrep_runner)
        if not pids:
            return set(), {}
        lsof_data = _run_lsof_batch(pids, lsof_runner=lsof_runner)
    confirmed_ttys: set[str] = set()
    for entry in lsof_data.values():
        if entry["ttys"] and entry["paths"]:
            confirmed_ttys.update(entry["ttys"])
    return confirmed_ttys, lsof_data


def _run_ps_by_ttys(
    ttys: list[str],
    *,
    ps_runner: Callable[[list[str]], str] | None = None,
) -> str:
    clean = sorted({t.removeprefix("/dev/").strip() for t in ttys if t and t.strip()})
    if not clean:
        return ""
    args = ["ps", "-t", ",".join(clean), "-o", "tty=,comm=,args="]
    try:
        if ps_runner is not None:
            return ps_runner(args)
        res = subprocess.run(args, capture_output=True, text=True, timeout=2, check=False)
        if res.returncode != 0:
            return ""
        return res.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _collect_mcode_tty_state(
    mcode_panes: list[RawPane],
    candidate_node_panes: list[RawPane],
    *,
    node_lsof_data: Mapping[int, dict[str, Any]] | None = None,
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
    lsof_runner: Callable[[list[str]], str] | None = None,
    ps_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map confirmed mcode short TTY -> {'data_root': ...} without matching plain node."""
    if not mcode_panes and not candidate_node_panes:
        return {}
    tty_state: dict[str, dict[str, str]] = {}

    # 1. Fast path: mcode sets process.title = "minimax-code" (or runs as "mcode").
    pids = _find_pids_by_name(("minimax-code", "mcode"), pgrep_runner=pgrep_runner)
    if pids:
        lsof_data = _run_lsof_batch(pids, lsof_runner=lsof_runner)
        for entry in lsof_data.values():
            ttys = entry.get("ttys") or set()
            if not ttys:
                continue
            roots = entry.get("mcode_data_roots") or []
            data_root = roots[0] if roots else ""
            for tty in ttys:
                slot = tty_state.setdefault(tty, {})
                if data_root and not slot.get("data_root"):
                    slot["data_root"] = data_root

    # 2. Reuse node lsof data (or query injected runners) to detect early-boot @minimax-ai/code.
    unresolved_nodes = [p for p in candidate_node_panes if p.short_tty and p.short_tty not in tty_state]
    if unresolved_nodes:
        effective_node_lsof = dict(node_lsof_data or {})
        if not effective_node_lsof and (pgrep_runner is not None or lsof_runner is not None):
            node_pids = _find_pids_by_name(("node",), pgrep_runner=pgrep_runner)
            if node_pids:
                effective_node_lsof = _run_lsof_batch(node_pids, lsof_runner=lsof_runner)
        for entry in effective_node_lsof.values():
            ttys = entry.get("ttys") or set()
            mpaths = entry.get("mcode_paths") or []
            if not ttys or not mpaths:
                continue
            roots = entry.get("mcode_data_roots") or []
            data_root = roots[0] if roots else ""
            for tty in ttys:
                slot = tty_state.setdefault(tty, {})
                if data_root and not slot.get("data_root"):
                    slot["data_root"] = data_root

    # 3. Fallback `ps -t` for any remaining node pane (catches early boot or platforms where pgrep misses).
    unresolved_nodes = [p for p in candidate_node_panes if p.short_tty and p.short_tty not in tty_state]
    if unresolved_nodes and (ps_runner is not None or (pgrep_runner is None and lsof_runner is None)):
        ps_out = _run_ps_by_ttys([p.short_tty for p in unresolved_nodes], ps_runner=ps_runner)
        for line in ps_out.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split(None, 1)
            if len(parts) < 2:
                continue
            tty_tok = parts[0].removeprefix("/dev/")
            if _is_mcode_ps_entry(parts[1]):
                tty_state.setdefault(tty_tok, {})

    return tty_state


def _load_mcode_sqlite_rows(data_root: Path) -> list[dict[str, Any]]:
    db_path = data_root / "v2" / "sqlite" / "runtime-state.sqlite"
    if not db_path.is_file():
        return []
    wanted = (
        "session_id",
        "workspace_dir",
        "project_workspace_dir",
        "title",
        "created_at_ms",
        "updated_at_ms",
        "status",
        "archived",
        "visibility",
        "session_kind",
        "parent_session_id",
        "history_relative_dir",
        "extra_data_json",
    )
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            table_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(local_runtime_sessions)").fetchall()
            }
            cols = [c for c in wanted if c in table_cols]
            if "session_id" not in cols:
                return []
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM local_runtime_sessions"
            ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return []

    out: list[dict[str, Any]] = []
    for row in rows:
        item = {col: row[i] for i, col in enumerate(cols)}
        sid = item.get("session_id")
        if isinstance(sid, str) and sid.strip():
            item["session_id"] = sid.strip()
            out.append(item)
    return out


def _resolve_mcode_sqlite_session(
    rows: list[dict[str, Any]],
    cwd: str,
    pane_title: str,
) -> dict[str, Any] | None:
    target_cwd = _norm_dir_key(cwd)
    if not target_cwd or not rows:
        return None
    candidates: list[dict[str, Any]] = []
    for row in rows:
        if row.get("archived"):
            continue
        kind = str(row.get("session_kind") or "conversation").strip().lower()
        if kind != "conversation":
            continue
        ws = _norm_dir_key(str(row.get("workspace_dir") or ""))
        pws = _norm_dir_key(str(row.get("project_workspace_dir") or ""))
        if target_cwd not in {ws, pws}:
            continue
        candidates.append(row)
    if not candidates:
        return None

    pane_mid = _extract_mcode_pane_title(pane_title)
    pane_mid_low = pane_mid.lower() if pane_mid else ""

    def _rank(row: dict[str, Any]) -> tuple[int, int, int]:
        title_clean = _clean_title(str(row.get("title") or ""))
        title_low = title_clean.lower()
        title_score = 0
        if pane_mid_low and title_low:
            if title_low == pane_mid_low:
                title_score = 2
            elif title_low.startswith(pane_mid_low) or pane_mid_low.startswith(title_low):
                title_score = 1
        updated = _safe_int(str(row.get("updated_at_ms") or 0))
        created = _safe_int(str(row.get("created_at_ms") or 0))
        return (title_score, updated, created)

    return max(candidates, key=_rank)


def _resolve_single_raw_pane(
    pane: RawPane,
    *,
    current_pane_id: str,
    registry: Mapping[str, dict[str, str]],
    codex_tty_map: Mapping[str, list[dict[str, str]]],
    codex_tty_pids: Mapping[str, list[int]],
    claude_by_target: Mapping[str, Any],
    claude_by_pane: Mapping[str, Any],
    dsh_by_pane: Mapping[str, dict[str, Any]],
    grok_tty_map: Mapping[str, list[dict[str, str]]],
    pi_node_ttys: set[str],
    environment: Mapping[str, str],
    home: Path,
    process_exists: Callable[[int], bool],
    mcode_tty_map: Mapping[str, dict[str, str]] | None = None,
    mcode_sqlite_cache: dict[Path, list[dict[str, Any]]] | None = None,
    tty_args_map: Mapping[str, str] | None = None,
    claude_bg_snapshot: claude_bg.ClaudeBgSnapshot | None = None,
    capture_pane: Callable[[str], str] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
    verify_claude_tty: bool = False,
) -> LivePaneSession:
    cmd = pane.current_command
    act_rec = _parse_activity_record(pane.activity_record)
    reg_rec = registry.get(pane.pane_id) or {}
    mcode_ttys = mcode_tty_map or {}
    mcode_cache = mcode_sqlite_cache if mcode_sqlite_cache is not None else {}
    tty_args = (tty_args_map or {}).get(pane.short_tty, "")

    agent = ""
    sid = ""
    authority = ""
    title = ""
    cwd = pane.cwd
    active_path = ""
    storage_root = ""
    agy_rt: dict[str, Any] | None = None
    dsh_rec: dict[str, Any] | None = None
    mcode_row: dict[str, Any] | None = None
    mcode_data_root: Path | None = None
    bg_unconfirmed = False

    # 1. Antigravity CLI
    if cmd == "agy":
        agent = "antigravity"
        agy_rt = _load_agy_runtime(pane, environment, home, process_exists)
        if agy_rt:
            sid = str(agy_rt.get("session_id") or "")
            title = _clean_title(str(agy_rt.get("title") or ""))
            if agy_rt.get("cwd"):
                cwd = str(agy_rt["cwd"])
            if sid:
                authority = "agy_runtime"

    # 2. Codex
    elif _is_codex_cmd(cmd):
        agent = "codex"
        preferred = ""
        if act_rec and isinstance(act_rec.get("root"), dict):
            preferred = str(act_rec["root"].get("session_id") or "")
        if not preferred and reg_rec.get("tool") in {"x", "codex"}:
            preferred = reg_rec.get("sid", "")
        cands = codex_tty_map.get(pane.short_tty, [])
        if len(cands) == 1:
            sid = cands[0]["sid"]
            active_path = cands[0].get("rollout", "")
            storage_root = cands[0].get("codex_home", "")
            authority = "codex_lsof"
        elif len(cands) > 1 and preferred:
            matched = [c for c in cands if c["sid"] == preferred]
            if len(matched) == 1:
                sid = matched[0]["sid"]
                active_path = matched[0].get("rollout", "")
                storage_root = matched[0].get("codex_home", "")
                authority = "codex_lsof"
        def _path_is_within(child_s: str, parent_s: str) -> bool:
            if not child_s or not parent_s:
                return True
            try:
                cp = Path(child_s).expanduser().resolve()
                pp = Path(parent_s).expanduser().resolve()
                return cp == pp or pp in cp.parents
            except OSError:
                return False

        def _resolve_root_for_pane(raw_root: str, target_pid: int | None, active_file: str) -> str:
            raw_s = raw_root.strip()
            if not raw_s:
                return ""
            rp = Path(raw_s).expanduser()
            if rp.is_absolute():
                resolved_s = str(rp.resolve())
            else:
                base_cwd = ""
                if target_pid is not None:
                    base_cwd = codex_sessions.process_cwd(target_pid)
                if not base_cwd and pane.cwd and Path(pane.cwd).is_absolute():
                    base_cwd = pane.cwd
                if not base_cwd:
                    return ""
                resolved_s = str((Path(base_cwd) / rp).resolve())
            if active_file and Path(active_file).expanduser().is_absolute():
                if not _path_is_within(active_file, resolved_s):
                    return ""
            return resolved_s

        tty_pids = codex_tty_pids.get(pane.short_tty, [])
        single_pid = tty_pids[0] if len(tty_pids) == 1 else None
        proc_chome = _process_codex_home(single_pid, cwd=pane.cwd) if single_pid is not None else ""

        if (
            authority == "codex_lsof"
            and not storage_root
        ):
            if proc_chome and _path_is_within(active_path, proc_chome):
                storage_root = proc_chome
            if (
                not storage_root
                and act_rec
                and isinstance(act_rec.get("root"), dict)
                and act_rec["root"].get("codex_home")
            ):
                root_info = act_rec["root"]
                if root_info.get("session_id") == sid or (
                    active_path and str(root_info.get("transcript_path") or "") == active_path
                ):
                    storage_root = _resolve_root_for_pane(
                        str(root_info.get("codex_home") or ""), single_pid, active_path
                    )
        if not sid and preferred:
            if act_rec and isinstance(act_rec.get("root"), dict) and act_rec["root"].get("session_id") == preferred:
                sid = preferred
                active_path = str(act_rec["root"].get("transcript_path") or "")
                authority = "codex_activity"
                if proc_chome and _path_is_within(active_path, proc_chome):
                    storage_root = proc_chome
                if not storage_root and active_path and Path(active_path).expanduser().is_absolute():
                    storage_root = codex_sessions.infer_codex_home(Path(active_path).expanduser())
                if not storage_root:
                    storage_root = _resolve_root_for_pane(
                        str(act_rec["root"].get("codex_home") or ""), single_pid, active_path
                    )
                if not storage_root and reg_rec.get("tool") in {"x", "codex"} and reg_rec.get("sid") == preferred:
                    storage_root = _resolve_root_for_pane(
                        str(reg_rec.get("codex_home") or ""), single_pid, active_path
                    )
            elif reg_rec.get("tool") in {"x", "codex"} and reg_rec.get("sid") == preferred:
                sid = preferred
                authority = "registry"
                if proc_chome:
                    storage_root = proc_chome
                else:
                    storage_root = _resolve_root_for_pane(
                        str(reg_rec.get("codex_home") or ""), single_pid, active_path
                    )
            if sid and not storage_root and not active_path:
                if proc_chome:
                    storage_root = proc_chome

    # 3. Claude Code
    elif is_claude_command(cmd):
        agent = "claude"
        bg_attach: claude_bg.ClaudeAttachEntry | None = None
        bg_binding: claude_bg.ClaudeBgBinding | None = None
        if claude_bg_snapshot is not None:
            tty_lookup = (
                claude_bg.default_process_tty
                if process_tty_lookup is None
                else process_tty_lookup
            )
            _, bg_attach = claude_bg.find_pane_bg_attach(
                claude_bg_snapshot,
                pane_id=pane.pane_id,
                tmux_target=pane.claude_target,
                pane_tty=pane.pane_tty,
                process_tty_lookup=tty_lookup,
            )
            if bg_attach is not None:
                prev_bg: Mapping[str, Any] | None = None
                if isinstance(act_rec, dict):
                    cand_bg = act_rec.get("claude_bg")
                    if isinstance(cand_bg, Mapping) and cand_bg:
                        prev_bg = cand_bg
                    else:
                        cand_prior = act_rec.get("claude_bg_prior")
                        if isinstance(cand_prior, Mapping) and cand_prior:
                            prev_bg = cand_prior
                bg_binding = claude_bg.resolve_pane_bg_binding(
                    claude_bg_snapshot,
                    pane_id=pane.pane_id,
                    tmux_target=pane.claude_target,
                    pane_tty=pane.pane_tty,
                    pane_title=pane.pane_title,
                    capture_pane=capture_pane,
                    previous_binding=prev_bg,
                    process_tty_lookup=tty_lookup,
                )
        if bg_binding is not None and bg_binding.session_id:
            sid = bg_binding.session_id
            authority = "claude_bg"
            if bg_binding.cwd:
                cwd = bg_binding.cwd
            if bg_binding.name:
                title = bg_binding.name.strip()
            if bg_binding.transcript_path:
                tp = Path(bg_binding.transcript_path).expanduser()
                if tp.is_file():
                    active_path = str(tp)
        elif bg_attach is not None:
            # Actively attached to a bg job, but the bound job is unconfirmed/ambiguous.
            # Never fall back to the stale parked foreground interactive session.
            sid = ""
            authority = ""
            bg_unconfirmed = True
        else:
            cl = _select_claude_foreground_session(
                pane,
                claude_by_target,
                claude_by_pane,
                tty_lookup=process_tty_lookup,
                verify_tty=verify_claude_tty,
            )
            if cl and cl.get("session_id"):
                sid = cl["session_id"]
                authority = "claude_sessions"
                if cl.get("cwd"):
                    cwd = cl["cwd"]
            elif reg_rec.get("tool") in {"c", "claude"} and reg_rec.get("sid"):
                sid = reg_rec["sid"]
                authority = "registry"

    # 4. Kimi Code
    elif _is_kimi_cmd(cmd):
        agent = "kimi"
        if act_rec and isinstance(act_rec.get("session"), dict) and act_rec["session"].get("id"):
            sid = str(act_rec["session"]["id"])
            authority = "kimi_activity"
        elif reg_rec.get("tool") in {"k", "kimi"} and reg_rec.get("sid"):
            sid = reg_rec["sid"]
            authority = "registry"
        if sid:
            title = _kimi_state_title(sid, environment, home)

    # 5. Grok
    elif _is_grok_cmd(cmd):
        agent = "grok"
        cands = grok_tty_map.get(pane.short_tty, [])
        if len(cands) == 1:
            sid = cands[0]["sid"]
            authority = "grok_active"
            if cands[0].get("cwd"):
                cwd = cands[0]["cwd"]

    # 6. dsh-TUI (may appear as node or dsh/dsh-tui)
    elif _is_dsh_cmd(cmd) or pane.pane_id in dsh_by_pane:
        agent = "dsh"
        dsh_rec = dsh_by_pane.get(pane.pane_id)
        if dsh_rec and dsh_rec.get("session_id"):
            sid = str(dsh_rec["session_id"])
            authority = "dsh_channel"
            if dsh_rec.get("cwd"):
                cwd = str(dsh_rec["cwd"])

    # 7. Pi (explicit pi binary or verified node running pi)
    elif _is_pi_cmd(cmd) or (cmd.lower() == "node" and pane.short_tty in pi_node_ttys):
        agent = "pi"
        if reg_rec.get("tool") in {"p", "pi"} and reg_rec.get("sid"):
            sid = reg_rec["sid"]
            authority = "registry"

    # 8. MiniMax Code (explicit mcode/minimax-code binary or verified node running mcode)
    elif _is_mcode_cmd(cmd) or (cmd.lower() == "node" and pane.short_tty in mcode_ttys):
        agent = "mcode"
        tty_info = mcode_ttys.get(pane.short_tty) or {}
        mcode_act = act_rec.get("mcode") if (isinstance(act_rec, dict) and isinstance(act_rec.get("mcode"), dict)) else None
        data_root_str = ""
        if mcode_act and isinstance(mcode_act.get("data_dir"), str) and mcode_act["data_dir"].strip():
            data_root_str = mcode_act["data_dir"].strip()
        elif tty_info.get("data_root"):
            data_root_str = tty_info["data_root"]
        data_root = Path(data_root_str).expanduser() if data_root_str else _mcode_data_dir(environment, home)
        mcode_data_root = data_root

        if mcode_act and isinstance(mcode_act.get("session_id"), str) and mcode_act["session_id"].strip():
            sid = mcode_act["session_id"].strip()
            authority = "mcode_activity"
            if isinstance(mcode_act.get("cwd"), str) and mcode_act["cwd"].strip():
                cwd = mcode_act["cwd"].strip()
            if data_root_str:
                storage_root = str(data_root)
        elif (
            isinstance(act_rec, dict)
            and act_rec.get("agent") == "mcode"
            and isinstance(act_rec.get("session"), dict)
            and isinstance(act_rec["session"].get("id"), str)
            and act_rec["session"]["id"].strip()
        ):
            sid = act_rec["session"]["id"].strip()
            authority = "mcode_activity"
            if data_root_str:
                storage_root = str(data_root)
        elif reg_rec.get("tool") in {"m", "mcode"} and reg_rec.get("sid"):
            sid = reg_rec["sid"]
            authority = "registry"
            if reg_rec.get("cwd") and not cwd:
                cwd = reg_rec["cwd"]
            if data_root_str:
                storage_root = str(data_root)
        elif not cwd and mcode_act and isinstance(mcode_act.get("cwd"), str) and mcode_act["cwd"].strip():
            cwd = mcode_act["cwd"].strip()

        sqlite_rows = mcode_cache.get(data_root)
        if sqlite_rows is None:
            sqlite_rows = _load_mcode_sqlite_rows(data_root)
            mcode_cache[data_root] = sqlite_rows

        if not sid and sqlite_rows:
            matched_row = _resolve_mcode_sqlite_session(sqlite_rows, cwd, pane.pane_title)
            if matched_row:
                mcode_row = matched_row
                sid = str(matched_row["session_id"])
                authority = "mcode_sqlite"
                title = _clean_title(str(matched_row.get("title") or ""))
                storage_root = str(data_root)
        elif sid and sqlite_rows:
            for row in sqlite_rows:
                if row.get("session_id") == sid:
                    mcode_row = row
                    title = _clean_title(str(row.get("title") or ""))
                    if not storage_root:
                        storage_root = str(data_root)
                    break

        if not title:
            title = _extract_mcode_pane_title(pane.pane_title)

    if not title and agent != "mcode":
        title = _clean_title(pane.pane_title)

    # Resolve pane identity (harness / model / effort)
    model_id = ""
    model_display = ""
    model_short = ""
    effort = ""
    identity_chip = ""
    identity_source = ""

    if agent:
        stored = agent_identity.PaneIdentity.from_record_json(pane.ident_record)
        if bg_unconfirmed:
            sid_compatible = False
        elif authority == "claude_bg":
            sid_compatible = bool(stored and stored.session_id and stored.session_id == sid)
        else:
            sid_compatible = not sid or not (stored and stored.session_id) or (stored.session_id == sid)
        stored_valid = (
            stored is not None
            and stored.harness == agent
            and sid_compatible
            and stored.matches_pane(
                pane_id=pane.pane_id,
                current_command=cmd,
                socket_path=pane.socket_path,
                server_pid=pane.server_pid,
                pane_tty=pane.pane_tty,
            )
        )
        raw_mid = ""
        raw_disp = ""
        raw_eff = ""
        raw_src = ""

        if agent == "antigravity":
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_agy_identity(agy_rt)
        elif agent == "claude":
            if bg_unconfirmed:
                pass
            elif authority == "claude_bg":
                tpath = active_path or _claude_transcript_path(sid, cwd, environment, home)
                raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_claude_identity(
                    transcript_path=tpath,
                    process_args="",
                    home=home,
                )
            elif stored_valid and stored is not None and stored.source == "claude_statusline" and stored.model_id:
                raw_mid, raw_disp, raw_eff, raw_src = (
                    stored.model_id,
                    stored.model_display,
                    stored.effort,
                    stored.source,
                )
            else:
                tpath = _claude_transcript_path(sid, cwd, environment, home)
                raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_claude_identity(
                    transcript_path=tpath,
                    process_args=tty_args,
                    home=home,
                )
        elif agent == "codex":
            chome = storage_root or environment.get("CODEX_HOME") or str(home / ".codex")
            rollout = active_path
            if not rollout and act_rec and isinstance(act_rec.get("root"), dict):
                rollout = str(act_rec["root"].get("transcript_path") or "")
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_codex_identity(
                rollout_path=rollout,
                process_args=tty_args,
                codex_home=chome,
            )
        elif agent == "grok":
            spath = _grok_summary_path(sid, cwd, environment, home)
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_grok_identity(
                summary_path=spath,
                process_args=tty_args,
            )
        elif agent == "pi":
            ppath = _pi_session_path(sid, cwd, environment, home)
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_pi_identity(
                session_path=ppath,
                process_args=tty_args,
            )
        elif agent == "dsh":
            dsh_act_rt: Mapping[str, Any] | None = None
            if act_rec and isinstance(act_rec.get("dsh_runtime"), dict):
                ref_p = act_rec["dsh_runtime"].get("path")
                if isinstance(ref_p, str) and ref_p:
                    dsh_act_rt = _read_safe_json(Path(ref_p))
            dpath = _dsh_session_path(sid, cwd, dsh_rec, environment, home)
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_dsh_identity(
                runtime_record=dsh_act_rt or dsh_rec,
                session_path=dpath,
                session_id=sid,
            )
        elif agent == "kimi":
            kdir = _kimi_session_dir(sid, environment, home)
            wpath = str(kdir / "agents" / "main" / "wire.jsonl") if kdir is not None else ""
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_kimi_identity(
                wire_path=wpath,
            )
        elif agent == "mcode":
            extra_json = str(mcode_row.get("extra_data_json") or "") if isinstance(mcode_row, dict) else ""
            db_file = (mcode_data_root / "v2" / "sqlite" / "runtime-state.sqlite") if mcode_data_root else None
            raw_mid, raw_disp, raw_eff, raw_src = agent_identity.extract_mcode_identity(
                extra_data_json=extra_json,
                db_path=db_file,
                session_id=sid,
            )

        if not raw_mid and stored_valid and stored is not None and stored.model_id:
            raw_mid = stored.model_id
            raw_disp = raw_disp or stored.model_display
            raw_eff = raw_eff or stored.effort
            raw_src = raw_src or stored.source
        elif (
            raw_mid
            and not raw_eff
            and raw_src not in agent_identity._AUTHORITATIVE_EFFORT_SOURCES
            and stored_valid
            and stored is not None
            and stored.model_id == raw_mid
        ):
            raw_eff = stored.effort

        model_id = raw_mid
        model_short, model_display = agent_identity.format_model_names(agent, raw_mid, raw_disp)
        effort = agent_identity.normalize_effort(raw_eff)
        identity_chip = agent_identity.format_chip(agent, model_short)
        identity_source = raw_src

    return LivePaneSession(
        pane_id=pane.pane_id,
        coord=pane.coord,
        session_name=pane.session_name,
        window_id=pane.window_id,
        window_index=pane.window_index,
        window_name=pane.window_name,
        pane_index=pane.pane_index,
        pane_active=pane.pane_active,
        window_active=pane.window_active,
        current_command=cmd,
        cwd=cwd,
        pane_tty=pane.pane_tty,
        pane_title=pane.pane_title,
        agent=agent,
        agent_alias=DISPLAY_AGENT.get(agent, ""),
        session_id=sid,
        title=title,
        authority=authority,
        is_self=(bool(current_pane_id) and pane.pane_id == current_pane_id),
        pane_in_mode=pane.pane_in_mode,
        active_path=active_path,
        storage_root=storage_root,
        pane_top=pane.pane_top,
        pane_left=pane.pane_left,
        activity=pane.activity,
        model_id=model_id,
        model_display=model_display,
        model_short=model_short,
        effort=effort,
        identity_chip=identity_chip,
        identity_source=identity_source,
    )


def _resolve_raw_panes(
    raw_panes: list[RawPane],
    *,
    only_agents: bool = False,
    env: Mapping[str, str],
    resolved_home: Path,
    exists_fn: Callable[[int], bool],
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
    lsof_runner: Callable[[list[str]], str] | None = None,
    ps_runner: Callable[[list[str]], str] | None = None,
    capture_pane: Callable[[str], str] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
) -> list[LivePaneSession]:
    if not raw_panes:
        return []

    current_pane_id = env.get("TMUX_PANE", "")
    socket_path = raw_panes[0].socket_path
    server_pid = raw_panes[0].server_pid

    codex_panes = [p for p in raw_panes if _is_codex_cmd(p.current_command)]
    grok_panes = [p for p in raw_panes if _is_grok_cmd(p.current_command)]
    claude_panes = [p for p in raw_panes if is_claude_command(p.current_command)]
    kimi_panes = [p for p in raw_panes if _is_kimi_cmd(p.current_command)]
    pi_explicit = [p for p in raw_panes if _is_pi_cmd(p.current_command)]
    mcode_explicit = [p for p in raw_panes if _is_mcode_cmd(p.current_command)]
    node_or_dsh = [p for p in raw_panes if _is_dsh_cmd(p.current_command) or p.current_command.lower() == "node"]

    codex_tty_map, codex_tty_pids = _collect_codex_tty_state(
        codex_panes, pgrep_runner=pgrep_runner, lsof_runner=lsof_runner
    )
    claude_by_target, claude_by_pane = (
        _load_claude_sessions(env, resolved_home, exists_fn) if claude_panes else ({}, {})
    )
    claude_bg_snapshot = (
        claude_bg.load_claude_bg_snapshot(env, home=resolved_home, process_exists=exists_fn)
        if claude_panes
        else None
    )
    verify_claude_tty = (process_tty_lookup is not None) or (exists_fn is _default_process_exists)
    claude_tty_cache: dict[int, str] = {}
    if claude_panes and process_tty_lookup is None and exists_fn is _default_process_exists:
        candidate_pids: set[int] = set()
        for p in claude_panes:
            for cand in _claude_candidate_list(claude_by_target, p.claude_target):
                pid_val = cand.get("pid")
                if type(pid_val) is int and pid_val > 0:
                    candidate_pids.add(pid_val)
            for cand in _claude_candidate_list(claude_by_pane, p.pane_id):
                pid_val = cand.get("pid")
                if type(pid_val) is int and pid_val > 0:
                    candidate_pids.add(pid_val)
        if claude_bg_snapshot is not None:
            candidate_pids.update(claude_bg_snapshot.attaches_by_pid.keys())
        if candidate_pids:
            claude_tty_cache.update(_batch_process_ttys(candidate_pids))
    base_claude_tty_lookup = (
        claude_bg.default_process_tty
        if process_tty_lookup is None
        else process_tty_lookup
    )

    def _cached_claude_tty_lookup(pid: int) -> str:
        if pid not in claude_tty_cache:
            try:
                claude_tty_cache[pid] = base_claude_tty_lookup(pid)
            except (OSError, subprocess.SubprocessError):
                claude_tty_cache[pid] = ""
        return claude_tty_cache[pid]
    dsh_by_pane = (
        _load_dsh_sessions(node_or_dsh, env, resolved_home, exists_fn) if node_or_dsh else {}
    )
    grok_tty_map = (
        _load_grok_tty_map(grok_panes, env, resolved_home, exists_fn, lsof_runner=lsof_runner)
        if grok_panes
        else {}
    )
    non_dsh_nodes = [p for p in node_or_dsh if p.pane_id not in dsh_by_pane]

    needs_registry = bool(pi_explicit or mcode_explicit or non_dsh_nodes) or any(
        len(codex_tty_map.get(p.short_tty, [])) != 1 for p in codex_panes
    ) or any(
        _select_claude_foreground_session(
            p,
            claude_by_target,
            claude_by_pane,
            tty_lookup=_cached_claude_tty_lookup,
            verify_tty=verify_claude_tty,
        )
        is None
        for p in claude_panes
    ) or any(
        not ((_parse_activity_record(p.activity_record) or {}).get("session") or {}).get("id")
        for p in kimi_panes
    )
    registry = (
        _load_registry_latest(socket_path, server_pid, env, resolved_home)
        if needs_registry
        else {}
    )
    pi_node_ttys, node_lsof_data = _resolve_pi_node_pids(
        non_dsh_nodes, registry, pgrep_runner=pgrep_runner, lsof_runner=lsof_runner
    )
    candidate_mcode_nodes = [
        p
        for p in non_dsh_nodes
        if p.current_command.lower() == "node" and p.short_tty not in pi_node_ttys
    ]
    mcode_tty_map = _collect_mcode_tty_state(
        mcode_explicit,
        candidate_mcode_nodes,
        node_lsof_data=node_lsof_data,
        pgrep_runner=pgrep_runner,
        lsof_runner=lsof_runner,
        ps_runner=ps_runner,
    )
    mcode_sqlite_cache: dict[Path, list[dict[str, Any]]] = {}
    tty_args_map: dict[str, str] = {}
    if ps_runner is None:
        argv_ttys = {
            p.short_tty
            for p in (*claude_panes, *codex_panes, *grok_panes, *pi_explicit)
            if p.short_tty
        }
        argv_ttys.update(pi_node_ttys)
        if argv_ttys:
            tty_args_map = _collect_tty_command_args(argv_ttys)

    resolved = [
        _resolve_single_raw_pane(
            pane,
            current_pane_id=current_pane_id,
            registry=registry,
            codex_tty_map=codex_tty_map,
            codex_tty_pids=codex_tty_pids,
            claude_by_target=claude_by_target,
            claude_by_pane=claude_by_pane,
            dsh_by_pane=dsh_by_pane,
            grok_tty_map=grok_tty_map,
            pi_node_ttys=pi_node_ttys,
            mcode_tty_map=mcode_tty_map,
            mcode_sqlite_cache=mcode_sqlite_cache,
            tty_args_map=tty_args_map,
            claude_bg_snapshot=claude_bg_snapshot,
            capture_pane=capture_pane,
            process_tty_lookup=_cached_claude_tty_lookup,
            verify_claude_tty=verify_claude_tty,
            environment=env,
            home=resolved_home,
            process_exists=exists_fn,
        )
        for pane in raw_panes
    ]
    if only_agents:
        return [item for item in resolved if item.agent]
    return resolved


def list_live_panes(
    *,
    target: str | None = None,
    window_id: str | None = None,
    only_agents: bool = False,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
    tmux_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    pgrep_runner: Callable[[list[str]], list[int]] | None = None,
    lsof_runner: Callable[[list[str]], str] | None = None,
    process_exists: Callable[[int], bool] | None = None,
    ps_runner: Callable[[list[str]], str] | None = None,
    capture_pane: Callable[[str], str] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
) -> list[LivePaneSession]:
    """Resolve live tmux panes to their current authoritative AI session IDs."""
    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME", str(Path.home())))).expanduser()
    exists_fn = process_exists or _default_process_exists
    raw_panes = list_raw_panes(target=target, window_id=window_id, environment=env, tmux_runner=tmux_runner)
    effective_capture = capture_pane or _make_capture_pane(env, tmux_runner=tmux_runner)
    return _resolve_raw_panes(
        raw_panes,
        only_agents=only_agents,
        env=env,
        resolved_home=resolved_home,
        exists_fn=exists_fn,
        pgrep_runner=pgrep_runner,
        lsof_runner=lsof_runner,
        ps_runner=ps_runner,
        capture_pane=effective_capture,
        process_tty_lookup=process_tty_lookup,
    )


def sync_live_pane_identities(
    *,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
    socket_name: str | None = None,
    tmux_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    process_exists: Callable[[int], bool] | None = None,
    capture_pane: Callable[[str], str] | None = None,
    process_tty_lookup: Callable[[int], str] | None = None,
    refresh: bool = True,
) -> bool:
    """Reconcile `@aipane-ident-*` tmux pane options across all live panes.

    Strict Mode 2026 guard: uses ONE single `list_raw_panes` snapshot, issues
    ZERO tmux `set-option` writes when no pane's semantic identity changed, and
    guards each pane's mutation in tmux with an atomic snapshot CAS check so
    concurrent hook updates are never clobbered by a stale sync batch.
    """
    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME", str(Path.home())))).expanduser()
    base_cmd = ["tmux", "-L", socket_name] if socket_name else _tmux_command(env)

    def _run_tmux(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        if tmux_runner is not None and input_text is None:
            return tmux_runner(args)
        return subprocess.run(
            args,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )

    raw_panes = list_raw_panes(
        environment=env,
        tmux_runner=(lambda args: _run_tmux(base_cmd + args[len(_tmux_command(env)):])) if socket_name else tmux_runner,
    )
    if not raw_panes:
        return False

    effective_capture = capture_pane or _make_capture_pane(
        env,
        base_cmd=base_cmd,
        tmux_runner=tmux_runner,
    )
    live = _resolve_raw_panes(
        raw_panes,
        only_agents=False,
        env=env,
        resolved_home=resolved_home,
        exists_fn=process_exists or _default_process_exists,
        capture_pane=effective_capture,
        process_tty_lookup=process_tty_lookup,
    )
    raw_by_id = {p.pane_id: p for p in raw_panes}
    pane_windows = {p.pane_id: p.window_id for p in live}

    desired_map: dict[str, agent_identity.PaneIdentity] = {}
    for item in live:
        if not item.agent:
            continue
        raw = raw_by_id.get(item.pane_id)
        if raw is None:
            continue
        built = agent_identity.build_pane_identity(
            harness=item.agent,
            owner=item.current_command,
            model_id=item.model_id,
            display_name=item.model_display,
            effort=item.effort,
            source=item.identity_source,
            session_id=item.session_id,
            pane_id=item.pane_id,
            pane_tty=item.pane_tty,
            socket_path=raw.socket_path,
            server_pid=raw.server_pid,
            process_pid=int(raw.pane_pid) if raw.pane_pid.isdigit() else 0,
        )
        if built is not None:
            desired_map[item.pane_id] = built

    desired_map = agent_identity.disambiguate_chips(desired_map, pane_windows)

    cas_var = f"_AIPANE_IDENT_CAS_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    cas_actual_fmt = FIELD_SEP.join(
        (
            "#{pane_id}",
            "#{pane_current_command}",
            f"#{{{PANE_IDENTITY_OWNER_OPTION}}}",
            f"#{{{PANE_IDENTITY_CHIP_OPTION}}}",
            f"#{{{PANE_IDENTITY_TONE_OPTION}}}",
            f"#{{{PANE_IDENTITY_RECORD_OPTION}}}",
        )
    )
    cas_cond = f"#{{==:#{{{cas_var}}},{cas_actual_fmt}}}"

    cmds: list[str] = []
    visible_changed = False

    def _append_cas_pane_cmds(raw_pane: RawPane, pane_cmds: list[str]) -> None:
        expected = FIELD_SEP.join(
            (
                raw_pane.pane_id,
                raw_pane.current_command,
                raw_pane.ident_owner,
                raw_pane.ident_chip,
                raw_pane.ident_tone,
                raw_pane.ident_record,
            )
        )
        cmds.append(shlex.join(("set-environment", "-gh", cas_var, expected)))
        cmds.append(shlex.join(("if-shell", "-F", "-t", raw_pane.pane_id, cas_cond, " ; ".join(pane_cmds))))

    for raw in raw_panes:
        desired = desired_map.get(raw.pane_id)
        if desired is None:
            if raw.ident_owner or raw.ident_chip or raw.ident_tone or raw.ident_record:
                if raw.ident_owner or raw.ident_chip or raw.ident_tone:
                    visible_changed = True
                clear_cmds = [
                    shlex.join(("set-option", "-pq", "-u", "-t", raw.pane_id, opt))
                    for opt in IDENTITY_OPTIONS
                ]
                _append_cas_pane_cmds(raw, clear_cmds)
            continue
        existing = agent_identity.PaneIdentity.from_record_json(raw.ident_record)
        same_identity_context = (
            existing is not None
            and existing.harness == desired.harness
            and existing.owner == desired.owner
            and (not desired.session_id or not existing.session_id or existing.session_id == desired.session_id)
            and (not existing.pane_id or not raw.pane_id or existing.pane_id == raw.pane_id)
            and (not existing.socket_path or not raw.socket_path or existing.socket_path == raw.socket_path)
            and (not existing.server_pid or not raw.server_pid or existing.server_pid == raw.server_pid)
            and (not existing.pane_tty or not raw.pane_tty or existing.pane_tty == raw.pane_tty)
        )
        # Preserve live process pid/started_at and previously resolved brand tone
        # for the same session, owner, and model_id (avoids c <-> n oscillation when
        # a long original display_name was compacted in the stored record).
        if same_identity_context and existing is not None:
            keep_proc = bool(existing.process_pid and existing.process_started_at)
            keep_tone = (
                bool(existing.model_id)
                and existing.model_id == desired.model_id
                and desired.tone == NEUTRAL_TONE
                and existing.tone in TONE_CODES
            )
            if keep_proc or keep_tone:
                desired = agent_identity.PaneIdentity(
                    harness=desired.harness,
                    harness_key=desired.harness_key,
                    harness_label=desired.harness_label,
                    owner=desired.owner,
                    chip=desired.chip,
                    model_id=desired.model_id,
                    model_display=desired.model_display,
                    model_short=desired.model_short,
                    effort=desired.effort,
                    source=desired.source,
                    session_id=desired.session_id,
                    pane_id=desired.pane_id,
                    pane_tty=desired.pane_tty,
                    socket_path=desired.socket_path,
                    server_pid=desired.server_pid,
                    process_pid=existing.process_pid if keep_proc else desired.process_pid,
                    process_started_at=existing.process_started_at if keep_proc else desired.process_started_at,
                    updated_at=desired.updated_at,
                    tone=existing.tone if keep_tone else desired.tone,
                )
        if (
            existing is not None
            and raw.ident_owner == desired.owner
            and raw.ident_chip == desired.chip
            and raw.ident_tone == desired.tone
            and existing.semantic_key() == desired.semantic_key()
        ):
            continue
        pane_cmds: list[str] = []
        if raw.ident_owner != desired.owner:
            pane_cmds.append(shlex.join(("set-option", "-pq", "-t", raw.pane_id, PANE_IDENTITY_OWNER_OPTION, desired.owner)))
            visible_changed = True
        if raw.ident_chip != desired.chip:
            pane_cmds.append(shlex.join(("set-option", "-pq", "-t", raw.pane_id, PANE_IDENTITY_CHIP_OPTION, desired.chip)))
            visible_changed = True
        if raw.ident_tone != desired.tone:
            pane_cmds.append(shlex.join(("set-option", "-pq", "-t", raw.pane_id, PANE_IDENTITY_TONE_OPTION, desired.tone)))
            visible_changed = True
        pane_cmds.append(
            shlex.join(("set-option", "-pq", "-t", raw.pane_id, PANE_IDENTITY_RECORD_OPTION, desired.to_record_json()))
        )
        _append_cas_pane_cmds(raw, pane_cmds)

    if not cmds:
        return False
    cmds.append(shlex.join(("set-environment", "-ghu", cas_var)))
    try:
        proc = _run_tmux([*base_cmd, "source-file", "-"], input_text="\n".join(cmds) + "\n")
        wrote = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    if wrote and visible_changed and refresh:
        try:
            subprocess.run(
                [*base_cmd, "run-shell", "-C", agent_identity._REFRESH_CLIENTS_FORMAT],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return wrote


def resolve_pane_spec(
    spec: str,
    panes: list[LivePaneSession],
    *,
    current_pane_id: str = "",
) -> LivePaneSession:
    """Resolve a human/machine pane specifier against live panes.

    Supported forms:
      - '.'                 current pane
      - '%510'              exact tmux pane ID
      - '2'                 pane index in the current window
      - '4.1'               window.pane in the current session
      - '0:4.1'             full session:window.pane coordinate
    """
    raw = spec.strip()
    if not raw:
        raise ValueError("empty pane specifier")

    current = next((p for p in panes if p.pane_id == current_pane_id), None) if current_pane_id else None
    if current is None:
        current = next((p for p in panes if p.window_active and p.pane_active), None)

    if raw == ".":
        if current is None:
            raise ValueError("cannot determine current tmux pane; pass an explicit coordinate or pane ID")
        return current

    if raw.startswith("%"):
        match = next((p for p in panes if p.pane_id == raw), None)
        if match is None:
            raise FileNotFoundError(f"live tmux pane not found: {raw}")
        return match

    if raw.isdigit():
        if current is None:
            raise ValueError(f"pane index {raw!r} requires a current tmux window context")
        matches = [
            p
            for p in panes
            if p.session_name == current.session_name
            and p.window_id == current.window_id
            and p.pane_index == raw
        ]
        if len(matches) == 1:
            return matches[0]
        raise FileNotFoundError(f"pane index {raw} not found in current window {current.session_name}:{current.window_index}")

    if ":" not in raw and "." in raw:
        if current is None:
            raise ValueError(f"relative coordinate {raw!r} requires a current tmux session context")
        full_coord = f"{current.session_name}:{raw}"
        match = next((p for p in panes if p.coord == full_coord), None)
        if match is not None:
            return match
        raise FileNotFoundError(f"live tmux pane not found: {full_coord}")

    match = next((p for p in panes if p.coord == raw), None)
    if match is not None:
        return match
    raise FileNotFoundError(f"live tmux pane not found: {raw}")


def format_yank_banner(item: LivePaneSession) -> str:
    sid = item.session_id
    short_sid = f"{sid[:8]}…{sid[-4:]}" if len(sid) > 15 else sid
    tag = item.agent_alias or item.agent
    label = f"{tag} · {item.coord}"
    if item.title:
        clipped = item.title if len(item.title) <= 36 else item.title[:35] + "…"
        label += f' "{clipped}"'
    return f"Copied [{label}] {short_sid}"


def copy_text_to_clipboard(
    text: str,
    *,
    environment: Mapping[str, str] | None = None,
    tmux_runner: Callable[[list[str], str], bool] | None = None,
    pbcopy_runner: Callable[[str], bool] | None = None,
) -> list[str]:
    """Write text to macOS clipboard (when local) and tmux paste buffer."""
    env = dict(os.environ if environment is None else environment)
    written: list[str] = []

    if not env.get("SSH_CONNECTION"):
        if pbcopy_runner is not None:
            if pbcopy_runner(text):
                written.append("pbcopy")
        else:
            try:
                proc = subprocess.run(["pbcopy"], input=text, text=True, timeout=2, check=False)
                if proc.returncode == 0:
                    written.append("pbcopy")
            except (OSError, subprocess.SubprocessError):
                pass

    cmd = [*_tmux_command(env), "load-buffer", "-"]
    if tmux_runner is not None:
        if tmux_runner(cmd, text):
            written.append("tmux")
    else:
        try:
            proc = subprocess.run(cmd, input=text, text=True, env=env, timeout=2, check=False)
            if proc.returncode == 0:
                written.append("tmux")
        except (OSError, subprocess.SubprocessError):
            pass

    return written

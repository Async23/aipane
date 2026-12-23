"""Zero-index local session discovery, search, and lossless export for 8 AI CLIs.

Supported agents (aligned with aipane/integrations):
  claude, codex, dsh, grok, pi, kimi, antigravity (alias: agy), mcode (alias: minimax, minimax-code)

Primitives:
  list  - Metadata / recency listing pruned by agent + mtime window
  find  - Content search via rg -z on pruned file sets (snippet-windowed)
  read  - Self-contained exact session lookup, child traversal, timeline & export
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import uuid
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import codex_sessions  # noqa: E402
import session_projection  # noqa: E402

ALL_AGENTS = ("claude", "codex", "dsh", "grok", "pi", "kimi", "antigravity", "mcode")
AGENT_ALIASES = {
    "agy": "antigravity",
    "antigravity-cli": "antigravity",
    "antigravity-ide": "antigravity",
    "claude-code": "claude",
    "claude_code": "claude",
    "dsh-tui": "dsh",
    "kimi-code": "kimi",
    "m": "mcode",
    "minimax": "mcode",
    "minimax-code": "mcode",
    "pi_agent": "pi",
    "pi-agent": "pi",
}
MCODE_SYSTEM_REMINDER_RE = re.compile(
    r"<(?:system-reminder|background-task-finished)\b[^>]*>.*?</(?:system-reminder|background-task-finished)>",
    re.S | re.I,
)
MCODE_PTC_PREAMBLE_RE = re.compile(
    r"^\s*PTC is enabled for this turn\.[^\n]*(?:\r?\n)*"
)
UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
DSH_GEN_RE = re.compile(r"^session(?:\.v(\d+))?\.jsonl(?:\.zstd)?$")
DATA_IMAGE_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.S)
ATTACHMENT_HINT_TOKENS = (
    "data:image/",
    '"base64"',
    '"mimeType"',
    '"mime_type"',
    '"media_type"',
    '"inlineData"',
    '"inline_data"',
    '"media"',
)
MIME_EXT_MAP = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "image/avif": "avif",
    "image/heic": "heic",
    "image/bmp": "bmp",
}


@dataclass
class SessionFile:
    agent: str
    session_id: str
    path: Path
    mtime: float
    size_bytes: int
    is_subagent: bool = False
    parent_id: str | None = None
    verified_header: bool = False
    verified_inode: tuple[int, int] | None = None


@dataclass
class LogicalSession:
    """A logical conversation aggregated across one or more physical storage files."""

    agent: str
    session_id: str
    segments: list[SessionFile]
    is_subagent: bool = False
    parent_id: str | None = None

    @property
    def mtime(self) -> float:
        return max(s.mtime for s in self.segments)

    @property
    def size_bytes(self) -> int:
        return sum(s.size_bytes for s in self.segments)

    @property
    def first_segment(self) -> SessionFile:
        return self.segments[0]

    @property
    def latest_segment(self) -> SessionFile:
        return self.segments[-1]


@dataclass
class _SourcePlan:
    sf: SessionFile
    role: str = "effective"  # "effective" | "inherited_prefix" | "superseded"
    end_ordinal_exclusive: int | None = None
    end_byte_offset: int | None = None
    explicit_history_base: bool = False
    inherited_ranges: list[dict[str, Any]] = field(default_factory=list)
    require_header: bool = False
    expected_inode: tuple[int, int] | None = None


def _inode_pair(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _path_cache_key(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _meta_cache_key(path: Path) -> tuple[Path, int, int]:
    return codex_sessions.path_identity_key(path)


def _cached_codex_meta(
    path: Path,
    meta_cache: dict[Any, dict[str, Any] | None] | None,
    *,
    key: tuple[Path, int, int] | None = None,
) -> dict[str, Any] | None:
    if meta_cache is None:
        return codex_sessions.read_rollout_meta(path, max_lines=1)
    resolved_key = key if key is not None else _meta_cache_key(path)
    if resolved_key not in meta_cache:
        meta_cache[resolved_key] = codex_sessions.read_rollout_meta(path, max_lines=1)
    return meta_cache[resolved_key]


def _dedup_session_files(files: list[SessionFile]) -> list[SessionFile]:
    """Deduplicate physical files by (dev, inode) so symlinks never double-count."""
    by_inode: dict[tuple[int, int], SessionFile] = {}

    for sf in files:
        try:
            st = sf.path.stat()
        except OSError:
            continue
        ikey = (st.st_dev, st.st_ino)
        prev = by_inode.get(ikey)
        if prev is None or codex_sessions.rollout_dedup_priority(sf.path) < codex_sessions.rollout_dedup_priority(prev.path):
            by_inode[ikey] = sf
    return list(by_inode.values())


def group_logical_sessions(
    files: list[SessionFile],
    *,
    sort_segments: bool = True,
    meta_cache: dict[Path, dict[str, Any] | None] | None = None,
) -> list[LogicalSession]:
    """Group physical storage files by logical (agent, session_id, is_subagent)."""
    deduped = _dedup_session_files(files)
    buckets: dict[tuple[str, str, bool], list[SessionFile]] = {}
    for sf in deduped:
        key = (sf.agent, sf.session_id, sf.is_subagent)
        buckets.setdefault(key, []).append(sf)

    sessions: list[LogicalSession] = []
    for (agent, sid, is_sub), segs in buckets.items():
        if len(segs) > 1:
            if sort_segments and agent == "codex":
                meta_pairs = [(_cached_codex_meta(sf.path, meta_cache), sf.path) for sf in segs]
                by_path = {sf.path: sf for sf in segs}
                segs = [by_path[p] for _, p in codex_sessions.sort_rollout_entries(meta_pairs)]
            else:
                segs = sorted(segs, key=lambda s: (s.mtime, str(s.path)))
        parent_id = next((s.parent_id for s in segs if s.parent_id), None)
        sessions.append(
            LogicalSession(
                agent=agent,
                session_id=sid,
                segments=segs,
                is_subagent=is_sub,
                parent_id=parent_id,
            )
        )
    return sessions


def normalize_agents(raw: list[str] | None) -> list[str]:
    if not raw:
        return list(ALL_AGENTS)
    out: list[str] = []
    for item in raw:
        for part in item.split(","):
            key = part.strip().lower()
            if not key:
                continue
            key = AGENT_ALIASES.get(key, key)
            if key not in ALL_AGENTS:
                raise ValueError(f"unsupported agent: {part!r}")
            if key not in out:
                out.append(key)
    return out


def iso_local(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _codex_home(
    home: Path | None = None,
    *,
    codex_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> Path:
    if codex_home is not None:
        return codex_home.expanduser()
    env = os.environ if environment is None else environment
    if env.get("CODEX_HOME"):
        return Path(env["CODEX_HOME"]).expanduser()
    h = home or Path(env.get("HOME") or str(Path.home()))
    return (h / ".codex").expanduser()


def _mcode_home(
    home: Path | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> Path:
    env = os.environ if environment is None else environment
    for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
        val = env.get(key)
        if val and val.strip():
            return Path(val.strip()).expanduser()
    h = home or Path(env.get("HOME") or str(Path.home()))
    return (h / ".minimax").expanduser()


def _mcode_data_root_from_path(path: Path) -> Path | None:
    cur = path.parent
    for _ in range(10):
        if cur.name == "sessions" and cur.parent.name == "v2":
            return cur.parent.parent
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _load_mcode_sqlite_sessions(data_root: Path) -> dict[str, dict[str, Any]]:
    db_path = data_root / "v2" / "sqlite" / "runtime-state.sqlite"
    if not db_path.is_file():
        return {}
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
                return {}
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM local_runtime_sessions"
            ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return {}

    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = {col: row[i] for i, col in enumerate(cols)}
        sid = item.get("session_id")
        if isinstance(sid, str) and sid.strip():
            out[sid.strip()] = item
    return out


def _mcode_subagent_info(sid: str, row: dict[str, Any] | None) -> tuple[bool, str | None]:
    if not isinstance(row, dict):
        return False, None
    kind = str(row.get("session_kind") or "").strip().lower()
    raw_parent = row.get("parent_session_id")
    parent_sid = raw_parent.strip() if isinstance(raw_parent, str) and raw_parent.strip() else None
    if parent_sid == sid:
        parent_sid = None
    is_sub = kind in ("task", "peek") or bool(parent_sid)
    return is_sub, parent_sid


def _mcode_session_id_from_dir(sdir: Path) -> str:
    manifest = sdir / "manifest.json"
    if manifest.is_file():
        try:
            obj = json.loads(manifest.read_text(encoding="utf-8", errors="replace"))
            if isinstance(obj, dict):
                sid = obj.get("sessionId")
                if isinstance(sid, str) and sid.strip():
                    return sid.strip()
        except (OSError, ValueError):
            pass
    dname = sdir.name
    marker = "-session_"
    if marker in dname:
        enc = dname.split(marker, 1)[1]
        if enc:
            try:
                pad = "=" * ((4 - len(enc) % 4) % 4)
                decoded = base64.urlsafe_b64decode((enc + pad).encode("ascii")).decode("utf-8")
                if decoded and "/" not in decoded and "\x00" not in decoded and decoded.isprintable():
                    return decoded
            except Exception:
                pass
    return dname


def _slice_utf16_range(text: str, start: Any, end: Any) -> str | None:
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or start < 0
        or end < start
    ):
        return None
    encoded = text.encode("utf-16-le")
    total_units = len(encoded) // 2
    if end > total_units:
        return None
    if start == end:
        return ""
    return encoded[start * 2 : end * 2].decode("utf-16-le", errors="replace")


def _extract_mcode_user_text(msg: dict[str, Any]) -> str:
    genuine = msg.get("genuineUserQueryText")
    if isinstance(genuine, str) and genuine.strip():
        return genuine
    content = msg.get("content")
    if isinstance(content, str):
        raw_text = content
    elif isinstance(content, list):
        text_parts = [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        raw_text = "\n".join(text_parts) if text_parts else extract_text_from_content(content)
    elif isinstance(content, dict):
        raw_text = extract_text_from_content(content)
    else:
        raw_text = ""
    if not raw_text:
        return ""
    ctr = msg.get("canonicalTextRange")
    if isinstance(ctr, dict):
        sliced = _slice_utf16_range(raw_text, ctr.get("startOffset"), ctr.get("endOffset"))
        if sliced is not None:
            return sliced
    stripped = MCODE_SYSTEM_REMINDER_RE.sub("", raw_text)
    stripped = MCODE_PTC_PREAMBLE_RE.sub("", stripped)
    return stripped.strip()


def _extract_mcode_assistant_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif (
                isinstance(item, dict)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _mcode_sqlite_preview(session_id: str, transcript_path: Path) -> str:
    data_root = _mcode_data_root_from_path(transcript_path)
    if data_root is None:
        return ""
    db_path = data_root / "v2" / "sqlite" / "runtime-state.sqlite"
    if not db_path.is_file():
        return ""
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            msg_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(local_runtime_message_rows)").fetchall()
            }
            if {"session_id", "role", "data_json"}.issubset(msg_cols):
                order_col = "created_at_ms ASC, id ASC" if {"created_at_ms", "id"}.issubset(msg_cols) else "rowid ASC"
                rows = conn.execute(
                    f"SELECT data_json FROM local_runtime_message_rows "
                    f"WHERE session_id = ? AND role = 'user' ORDER BY {order_col} LIMIT 10",
                    (session_id,),
                ).fetchall()
                for (raw_json,) in rows:
                    if not isinstance(raw_json, str) or not raw_json.strip():
                        continue
                    try:
                        obj = json.loads(raw_json)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        msg_content = obj.get("msg_content")
                        if isinstance(msg_content, str) and msg_content.strip() and not is_noise_user_text(msg_content):
                            return clean_preview(msg_content)
            sess_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(local_runtime_sessions)").fetchall()
            }
            if {"session_id", "title"}.issubset(sess_cols):
                row = conn.execute(
                    "SELECT title FROM local_runtime_sessions WHERE session_id = ? LIMIT 1",
                    (session_id,),
                ).fetchone()
                if row and isinstance(row[0], str) and row[0].strip():
                    return clean_preview(row[0])
    except (sqlite3.Error, OSError, ValueError):
        return ""
    return ""


def _pi_encoded_cwd_name(cwd: Path) -> str:
    resolved = str(cwd.resolve())
    return "--" + re.sub(r"[/\\:]", "-", re.sub(r"^[/\\]", "", resolved)) + "--"


def _read_pi_settings_session_dir(settings_path: Path) -> str:
    if not settings_path.is_file():
        return ""
    try:
        obj = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("sessionDir"), str):
            return obj["sessionDir"].strip()
    except (OSError, ValueError):
        pass
    return ""


def agent_roots(
    agent: str,
    home: Path | None = None,
    *,
    codex_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
    project_cwd: Path | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    env = os.environ if environment is None else environment
    h = home or Path(env.get("HOME") or str(Path.home()))
    if agent == "codex":
        return [
            (root, {})
            for root in codex_sessions.codex_session_roots(
                _codex_home(home, codex_home=codex_home, environment=environment)
            )
        ]
    if agent == "claude":
        base = Path(env.get("CLAUDE_CONFIG_DIR") or (h / ".claude"))
        return [(base / "projects", {})]
    if agent == "antigravity":
        base = Path(env.get("GEMINI_HOME") or (h / ".gemini"))
        return [
            (base / "antigravity-cli" / "brain", {"is_ide": False}),
            (base / "antigravity" / "brain", {"is_ide": True}),
        ]
    if agent == "dsh":
        base = Path(env.get("DSH_HOME") or (h / ".dsh"))
        root = env.get("DSH_TUI_SESSION_ROOT") or env.get("DSH_SESSION_ROOT")
        return [(Path(root).expanduser() if root else base / "sessions", {})]
    if agent == "grok":
        base = Path(env.get("GROK_HOME") or (h / ".grok"))
        return [(base / "sessions", {})]
    if agent == "pi":
        roots: list[tuple[Path, dict[str, Any]]] = []
        seen: set[Path] = set()
        try:
            cwd_base = (project_cwd if project_cwd is not None else Path.cwd()).expanduser().resolve()
        except OSError:
            cwd_base = Path.cwd()

        def _resolve_pi_dir(raw: str) -> Path | None:
            s = raw.strip()
            if not s:
                return None
            p = Path(s).expanduser()
            if not p.is_absolute():
                p = cwd_base / p
            try:
                return p.resolve()
            except OSError:
                return p

        def _push_pi_root(raw: str, priority: int, *, configured: bool) -> None:
            rp = _resolve_pi_dir(raw)
            if rp is not None and rp not in seen:
                seen.add(rp)
                roots.append(
                    (
                        rp,
                        {
                            "pi_priority": priority,
                            "pi_configured": configured,
                            "pi_encoded_cwd": _pi_encoded_cwd_name(cwd_base),
                        },
                    )
                )

        # Match Pi 1.5.2 precedence: env > project .pi/settings.json > global settings.json > default sessions/.
        explicit_dir = env.get("PI_CODING_AGENT_SESSION_DIR") or ""
        if explicit_dir.strip():
            _push_pi_root(explicit_dir, 0, configured=True)
        project_sdir = _read_pi_settings_session_dir(cwd_base / ".pi" / "settings.json")
        if project_sdir:
            _push_pi_root(project_sdir, 1, configured=True)
        base = Path(env.get("PI_CODING_AGENT_DIR") or (h / ".pi" / "agent")).expanduser()
        global_sdir = _read_pi_settings_session_dir(base / "settings.json")
        if global_sdir:
            _push_pi_root(global_sdir, 2, configured=True)
        default_sessions = base / "sessions"
        try:
            default_resolved = default_sessions.resolve()
        except OSError:
            default_resolved = default_sessions
        if default_resolved not in seen:
            seen.add(default_resolved)
            roots.append((default_sessions, {"pi_priority": 3, "pi_configured": False}))
        return roots
    if agent == "kimi":
        roots: list[tuple[Path, dict[str, Any]]] = []
        seen: set[Path] = set()
        for env_key in ("KIMI_CODE_HOME", "KIMI_HOME"):
            val = env.get(env_key)
            if val:
                p = Path(val).expanduser() / "sessions"
                if p not in seen:
                    seen.add(p)
                    roots.append((p, {}))
        if not roots:
            for rel in (".kimi-code", ".kimi"):
                p = h / rel / "sessions"
                if p not in seen:
                    seen.add(p)
                    roots.append((p, {}))
        return roots
    if agent == "mcode":
        base = _mcode_home(home, environment=environment)
        return [(base / "v2" / "sessions", {"data_root": base})]
    return []


def _is_dsh_session_header(hdr: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(hdr, dict)
        and hdr.get("type") == "session"
        and "createdAt" in hdr
        and "timestamp" not in hdr
    )


def discover_agent_files(
    agent: str,
    home: Path | None = None,
    *,
    codex_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
    verify_headers: bool = True,
    meta_cache: dict[Path, dict[str, Any] | None] | None = None,
) -> list[SessionFile]:
    found: list[SessionFile] = []

    if agent == "codex":
        chome = _codex_home(home, codex_home=codex_home, environment=environment)
        collision_sids: dict[Path, str] = {}
        raw_paths = codex_sessions.iter_codex_rollout_files(
            chome,
            verify_cross_dir_collisions=verify_headers,
            collision_sids=collision_sids if verify_headers else None,
        )
        for p in raw_paths:
            try:
                st = p.stat()
            except OSError:
                continue
            fn_sid, _ = codex_sessions.extract_filename_ids(p)
            plain_stem = codex_sessions.rollout_plain_stem(p)
            if not verify_headers:
                sid = fn_sid or plain_stem
            elif p in collision_sids:
                sid = collision_sids[p]
            elif codex_sessions.is_canonical_single_uuid_rollout(p) and fn_sid:
                sid = fn_sid
            else:
                meta = _cached_codex_meta(p, meta_cache)
                sid = meta["sid"] if meta else (fn_sid or plain_stem)
            found.append(SessionFile("codex", sid, p, st.st_mtime, st.st_size))

    elif agent == "claude":
        for root, _ in agent_roots("claude", home, environment=environment):
            if not root.is_dir():
                continue
            for p in root.rglob("*.jsonl"):
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                is_sub = "subagents" in p.parts
                if is_sub:
                    idx = p.parts.index("subagents")
                    parent_sid = p.parts[idx - 1] if idx > 0 else None
                    sid = p.stem
                else:
                    parent_sid = None
                    sid = p.stem
                found.append(
                    SessionFile("claude", sid, p, st.st_mtime, st.st_size, is_sub, parent_sid)
                )

    elif agent == "antigravity":
        for root, meta in agent_roots("antigravity", home, environment=environment):
            if not root.is_dir():
                continue
            is_ide = bool(meta.get("is_ide"))
            try:
                entries = list(root.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                log = entry / ".system_generated" / "logs" / "transcript_full.jsonl"
                try:
                    if not log.is_file():
                        continue
                    st = log.stat()
                except OSError:
                    continue
                sid = f"ide/{entry.name}" if is_ide else entry.name
                found.append(
                    SessionFile("antigravity", sid, log, st.st_mtime, st.st_size)
                )

    elif agent == "dsh":
        for root, _ in agent_roots("dsh", home, environment=environment):
            if not root.is_dir():
                continue
            by_dir: dict[Path, list[tuple[int, int, Path]]] = {}
            for p in root.rglob("session*.jsonl*"):
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                m = DSH_GEN_RE.match(p.name)
                if not m:
                    continue
                gen = int(m.group(1)) if m.group(1) else 0
                by_dir.setdefault(p.parent, []).append((gen, int(st.st_mtime), p))
            for sdir, candidates in by_dir.items():
                candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
                best = candidates[0][2]
                try:
                    st = best.stat()
                except OSError:
                    continue
                found.append(
                    SessionFile("dsh", sdir.name, best, st.st_mtime, st.st_size)
                )

    elif agent == "grok":
        for root, _ in agent_roots("grok", home, environment=environment):
            if not root.is_dir():
                continue
            for p in root.rglob("updates.jsonl"):
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                sid = p.parent.name
                found.append(SessionFile("grok", sid, p, st.st_mtime, st.st_size))

    elif agent == "pi":
        seen_pi_sid_priority: dict[str, int] = {}
        seen_pi_paths: set[tuple[Path, int, int]] = set()
        for root, meta_info in agent_roots("pi", home, environment=environment):
            if not root.is_dir():
                continue
            prio = int(meta_info.get("pi_priority", 3))
            is_configured = bool(meta_info.get("pi_configured", False))
            encoded_cwd = str(meta_info.get("pi_encoded_cwd") or "")
            cand_paths: list[Path] = []
            if is_configured:
                # Native Pi 1.5.2 stores configured sessionDir files directly under
                # the root (or under `<root>/<encoded-cwd>`), never arbitrary nested `backup/`.
                try:
                    for entry in root.iterdir():
                        if entry.name.endswith(".jsonl") and entry.is_file():
                            cand_paths.append(entry)
                except OSError:
                    pass
                if encoded_cwd:
                    enc_dir = root / encoded_cwd
                    if enc_dir.is_dir():
                        try:
                            for entry in enc_dir.iterdir():
                                if entry.name.endswith(".jsonl") and entry.is_file():
                                    cand_paths.append(entry)
                        except OSError:
                            pass
            else:
                try:
                    cand_paths = [p for p in root.rglob("*.jsonl") if p.is_file()]
                except OSError:
                    cand_paths = []
            for p in cand_paths:
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                pkey = _meta_cache_key(p)
                if pkey in seen_pi_paths:
                    continue
                seen_pi_paths.add(pkey)
                is_dsh_name = bool(DSH_GEN_RE.match(p.name))
                m = UUID_RE.findall(p.stem)
                verified_hdr = False
                verified_ino: tuple[int, int] | None = None
                if is_dsh_name:
                    # Distinguish genuine Pi files renamed to `session.jsonl` from DSH logs by header.
                    hdr = read_first_json(p)
                    if _is_dsh_session_header(hdr):
                        continue
                    hdr_id = hdr.get("id") if (hdr and hdr.get("type") == "session") else None
                    if isinstance(hdr_id, str) and hdr_id:
                        sid = hdr_id
                        verified_hdr = True
                        verified_ino = (st.st_dev, st.st_ino)
                    else:
                        sid = m[0] if m else p.stem
                elif not verify_headers:
                    sid = m[0] if m else p.stem
                elif len(m) == 1:
                    sid = m[0]
                else:
                    hdr = read_first_json(p)
                    if _is_dsh_session_header(hdr):
                        continue
                    hdr_id = hdr.get("id") if (hdr and hdr.get("type") == "session") else None
                    if isinstance(hdr_id, str) and hdr_id:
                        sid = hdr_id
                        verified_hdr = True
                        verified_ino = (st.st_dev, st.st_ino)
                    else:
                        sid = m[0] if m else p.stem
                prev_prio = seen_pi_sid_priority.get(sid)
                if prev_prio is not None and prev_prio < prio:
                    # Shadow dormant lower-priority duplicates (e.g. global/default) when
                    # an active higher-priority root (e.g. project .pi/settings.json) owns `sid`.
                    continue
                seen_pi_sid_priority.setdefault(sid, prio)
                found.append(
                    SessionFile(
                        "pi",
                        sid,
                        p,
                        st.st_mtime,
                        st.st_size,
                        verified_header=verified_hdr,
                        verified_inode=verified_ino,
                    )
                )

    elif agent == "kimi":
        for root, _ in agent_roots("kimi", home, environment=environment):
            if not root.is_dir():
                continue
            for p in root.rglob("wire.jsonl"):
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                is_sub = False
                parent_sid: str | None = None
                sid = p.parent.name
                # Kimi Code 2.x layout: .../session_<uuid>/agents/<agent>/wire.jsonl
                if len(p.parts) >= 4 and p.parents[1].name == "agents":
                    agent_slot = p.parent.name
                    session_dir_name = p.parents[2].name
                    if agent_slot == "main":
                        sid = session_dir_name
                    else:
                        is_sub = True
                        parent_sid = session_dir_name
                        sid = f"{session_dir_name}/{agent_slot}"
                else:
                    for part in reversed(p.parts):
                        if part.startswith("session_"):
                            sid = part
                            break
                        m = UUID_RE.search(part)
                        if m:
                            sid = m.group(1)
                            break
                found.append(
                    SessionFile("kimi", sid, p, st.st_mtime, st.st_size, is_sub, parent_sid)
                )

    elif agent == "mcode":
        for root, meta_info in agent_roots("mcode", home, environment=environment):
            data_root = meta_info.get("data_root")
            if not isinstance(data_root, Path):
                data_root = root.parent.parent
            sqlite_rows = _load_mcode_sqlite_sessions(data_root)
            seen_mcode_keys: set[tuple[Path, int, int]] = set()
            if not root.is_dir():
                continue
            try:
                root_resolved = root.resolve()
            except OSError:
                root_resolved = root
            for sid, row in sqlite_rows.items():
                rel = row.get("history_relative_dir")
                if not isinstance(rel, str) or not rel.strip():
                    continue
                rel_path = Path(rel.strip())
                if rel_path.is_absolute() or ".." in rel_path.parts:
                    continue
                cand = root / rel_path / "messages.jsonl"
                try:
                    if not cand.is_file():
                        continue
                    cand_resolved = cand.resolve()
                    try:
                        within = cand_resolved.is_relative_to(root_resolved)
                    except (ValueError, AttributeError):
                        within = str(cand_resolved).startswith(str(root_resolved) + os.sep)
                    if not within:
                        continue
                    st = cand.stat()
                except OSError:
                    continue
                pkey = _meta_cache_key(cand)
                if pkey in seen_mcode_keys:
                    continue
                seen_mcode_keys.add(pkey)
                is_sub, parent_sid = _mcode_subagent_info(sid, row)
                found.append(
                    SessionFile("mcode", sid, cand, st.st_mtime, st.st_size, is_sub, parent_sid)
                )
            for p in root.rglob("messages.jsonl"):
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                pkey = _meta_cache_key(p)
                if pkey in seen_mcode_keys:
                    continue
                seen_mcode_keys.add(pkey)
                sid = _mcode_session_id_from_dir(p.parent)
                row = sqlite_rows.get(sid)
                is_sub, parent_sid = _mcode_subagent_info(sid, row)
                found.append(
                    SessionFile("mcode", sid, p, st.st_mtime, st.st_size, is_sub, parent_sid)
                )

    return _dedup_session_files(found)


def prune_by_time(
    files: list[Any], days: int, scan_all: bool, now: float | None = None
) -> tuple[list[Any], int]:
    files.sort(key=lambda s: s.mtime, reverse=True)
    if scan_all or days <= 0:
        return files, 0
    cutoff = (now if now is not None else time.time()) - days * 86400
    hot = [s for s in files if s.mtime >= cutoff]
    skipped = len(files) - len(hot)
    return hot, skipped


def extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        t = content.get("text") or content.get("content")
        return t if isinstance(t, str) else ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("content")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def clean_preview(text: str, limit: int = 160) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def is_noise_user_text(text: str) -> bool:
    s = text.lstrip()
    if not s:
        return True
    prefixes = (
        "# AGENTS.md",
        "<INSTRUCTIONS>",
        "<system-reminder>",
        "Current runtime context.",
        "<environment_context>",
        "<permissions instructions>",
    )
    return s.startswith(prefixes)


def zstd_binary() -> str:
    return codex_sessions.zstd_binary()


def _is_zstd_path(path: Path) -> bool:
    return codex_sessions.is_compressed_rollout(path)


def iter_head_lines(
    path: Path, max_lines: int = 80, max_bytes: int = 8 * 1024 * 1024
) -> Iterator[str]:
    """Stream up to `max_lines` / `max_bytes` from the head of a session log.

    Streaming line-by-line avoids over-decompressing `.zstd`/`.zst` logs or
    buffering full chunks on normal sessions while still tolerating opening
    turns that embed multi-hundred-KB base64 screenshots.
    """
    if _is_zstd_path(path):
        cap = min(max_bytes, 4 * 1024 * 1024)
        if codex_sessions._stdlib_zstd is not None:
            read_bytes = 0
            try:
                with codex_sessions._stdlib_zstd.open(path, "rb") as fh:
                    for _ in range(max_lines):
                        remaining = cap - read_bytes
                        if remaining <= 0:
                            break
                        raw = fh.readline(remaining + 1)
                        if not raw:
                            break
                        read_bytes += len(raw)
                        if len(raw) > remaining:
                            break
                        yield raw.decode("utf-8", errors="replace")
            except Exception:
                return
            return
        try:
            with path.open("rb") as fh:
                proc = subprocess.Popen(
                    [zstd_binary(), "-dcq"],
                    stdin=fh,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            return
        assert proc.stdout is not None
        read_bytes = 0
        try:
            for _ in range(max_lines):
                remaining = cap - read_bytes
                if remaining <= 0:
                    break
                raw = proc.stdout.readline(remaining + 1)
                if not raw:
                    break
                read_bytes += len(raw)
                if len(raw) > remaining:
                    break
                yield raw.decode("utf-8", errors="replace")
        except Exception:
            return
        finally:
            codex_sessions._reap_zstd_proc(proc, terminate=True)
        return
    try:
        read_bytes = 0
        with path.open("rb") as f:
            for _ in range(max_lines):
                remaining = max_bytes - read_bytes
                if remaining <= 0:
                    break
                raw = f.readline(remaining + 1)
                if not raw:
                    break
                read_bytes += len(raw)
                if len(raw) > remaining:
                    # Line exceeded remaining byte budget; stop to avoid truncated JSON.
                    break
                yield raw.decode("utf-8", errors="replace")
    except Exception:
        return


def read_head_lines(path: Path, max_lines: int = 80, max_bytes: int = 262144) -> list[str]:
    return [line.rstrip("\r\n") for line in iter_head_lines(path, max_lines=max_lines, max_bytes=max_bytes)]


def iter_raw_bytes_lines(path: Path) -> Iterator[bytes]:
    """Yield raw line bytes (preserving exact CRLF/LF line endings) for plain or zstd files."""
    if _is_zstd_path(path):
        if codex_sessions._stdlib_zstd is not None:
            try:
                with codex_sessions._stdlib_zstd.open(path, "rb") as fh:
                    for raw in fh:
                        yield raw
            except codex_sessions._ZSTD_DECODE_ERRORS as exc:
                raise RuntimeError(f"zstd decode failed for {path}: {exc}") from exc
            return
        with path.open("rb") as fh:
            proc = subprocess.Popen(
                [zstd_binary(), "-dcq"],
                stdin=fh,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        assert proc.stdout is not None
        completed = False
        try:
            for raw in proc.stdout:
                yield raw
            completed = True
        finally:
            if not completed:
                codex_sessions._reap_zstd_proc(proc, terminate=True)
                if proc.stderr:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass
            else:
                rc = codex_sessions._reap_zstd_proc(proc, terminate=False)
                stderr_bytes = proc.stderr.read() if proc.stderr else b""
                if proc.stderr:
                    proc.stderr.close()
                if rc != 0:
                    stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"zstd decode failed for {path}: {stderr}")
    else:
        with path.open("rb") as f:
            for raw in f:
                yield raw


def iter_decoded_lines(path: Path) -> Iterator[str]:
    for raw in iter_raw_bytes_lines(path):
        yield raw.decode("utf-8", errors="replace")


def _projected_first_user_preview(sf: SessionFile) -> str:
    """Return the first effective non-noise user prompt via single-file projection."""
    try:
        projection = session_projection.project_source_file(
            sf.agent,
            sf.path,
            sf.session_id,
            is_live_active=False,
        )
        evs, _, _, _, _ = _parse_timeline_events_with_stats(
            sf.agent,
            sf.path,
            full=False,
            projection=projection,
            include_superseded=False,
            expected_sid=sf.session_id,
            for_reader=True,
        )
    except (OSError, RuntimeError):
        return ""
    for ev in evs:
        if ev.get("kind") == "user":
            txt = str(ev.get("text") or "").strip()
            if txt and not is_noise_user_text(txt):
                return clean_preview(txt)
    return ""


def extract_preview(
    sf: SessionFile,
    *,
    max_ordinal_exclusive: int | None = None,
    max_byte_offset_exclusive: int | None = None,
) -> str:
    can_project = (
        sf.agent in session_projection.INTRA_FILE_PROJECTION_AGENTS
        and max_ordinal_exclusive is None
        and max_byte_offset_exclusive is None
    )
    if sf.agent == "grok":
        summary = sf.path.parent / "summary.json"
        if summary.is_file():
            try:
                d = json.loads(summary.read_text(errors="replace"))
                title = d.get("title") or d.get("first_user_message") or d.get("summary")
                if isinstance(title, str) and title.strip():
                    return clean_preview(title)
            except Exception:
                pass
    elif sf.agent == "kimi":
        sdir = (
            sf.path.parents[2]
            if len(sf.path.parts) >= 4 and sf.path.parents[1].name == "agents"
            else sf.path.parent
        )
        state = sdir / "state.json"
        if state.is_file():
            try:
                d = json.loads(state.read_text(errors="replace"))
                title = d.get("title") or d.get("lastPrompt")
                if isinstance(title, str) and title.strip():
                    return clean_preview(title)
            except Exception:
                pass
    elif sf.agent == "antigravity":
        stack: list[tuple[int, str]] = []
        fallback_texts: list[str] = []
        saw_step_index = False
        saw_rewind = False
        head_lines_read = 0
        byte_offset = 0
        for line in iter_head_lines(sf.path):
            head_lines_read += 1
            line_bytes = len(line.encode("utf-8", errors="replace"))
            if max_byte_offset_exclusive is not None and byte_offset >= max_byte_offset_exclusive:
                break
            byte_offset += line_bytes
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            text = ""
            if rec.get("type") == "USER_INPUT":
                raw_txt = str(rec.get("content") or "")
                m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw_txt, re.S)
                if m:
                    raw_txt = m.group(1)
                if raw_txt.strip() and not is_noise_user_text(raw_txt):
                    text = raw_txt
            si = rec.get("step_index")
            if type(si) is int and si >= 0:
                saw_step_index = True
                while stack and stack[-1][0] >= si:
                    stack.pop()
                    saw_rewind = True
                stack.append((si, text))
            elif text:
                fallback_texts.append(text)
        if can_project and saw_rewind:
            return _projected_first_user_preview(sf)
        if saw_step_index:
            for _, text in stack:
                if text:
                    return clean_preview(text)
        if fallback_texts:
            return clean_preview(fallback_texts[0])
        if can_project and (head_lines_read >= 80 or byte_offset >= 262144):
            return _projected_first_user_preview(sf)
        return ""

    byte_offset = 0
    head_lines_read = 0
    first_proj_preview = ""
    needs_projection = False
    seen_pi_parents: set[str | None] = set()
    seen_claude_user_parents: set[str | None] = set()
    first_claude_user_parent_set = False
    first_claude_user_parent: str | None = None

    for line in iter_head_lines(sf.path):
        head_lines_read += 1
        line_bytes = len(line.encode("utf-8", errors="replace"))
        if max_byte_offset_exclusive is not None and byte_offset >= max_byte_offset_exclusive:
            break
        byte_offset += line_bytes
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if (
            sf.agent == "codex"
            and max_ordinal_exclusive is not None
            and isinstance(rec.get("ordinal"), int)
            and not isinstance(rec.get("ordinal"), bool)
            and rec["ordinal"] >= max_ordinal_exclusive
        ):
            continue

        text = ""
        if sf.agent == "codex":
            if rec.get("type") == "response_item":
                p = rec.get("payload")
                if isinstance(p, dict) and p.get("type") == "message" and p.get("role") == "user":
                    text = extract_text_from_content(p.get("content"))
            elif rec.get("type") == "event_msg":
                p = rec.get("payload")
                if isinstance(p, dict) and p.get("type") == "user_message":
                    text = str(p.get("message", ""))
        elif sf.agent == "claude":
            t = rec.get("type")
            is_sidechain = rec.get("isSidechain") is True
            uid = rec.get("uuid")
            has_uid = isinstance(uid, str) and bool(uid)
            raw_pid = rec.get("parentUuid")
            has_valid_pid = raw_pid is None or (isinstance(raw_pid, str) and bool(raw_pid))
            is_real_user = False
            if t == "user" and not rec.get("isMeta") and not is_sidechain:
                msg = rec.get("message")
                if isinstance(msg, dict):
                    content = msg.get("content")
                    is_pure_tool_result = isinstance(content, list) and bool(content) and all(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
                    )
                    if not is_pure_tool_result:
                        is_real_user = True
                        text = extract_text_from_content(content)
            if can_project and not is_sidechain and has_uid and has_valid_pid:
                if is_real_user:
                    if raw_pid in seen_claude_user_parents:
                        needs_projection = True
                        break
                    seen_claude_user_parents.add(raw_pid)
                    if not first_claude_user_parent_set:
                        first_claude_user_parent = raw_pid
                        first_claude_user_parent_set = True
                elif (
                    first_claude_user_parent_set
                    and t in ("assistant", "system")
                    and not (t == "system" and rec.get("subtype") == "compact_boundary")
                    and raw_pid == first_claude_user_parent
                ):
                    needs_projection = True
                    break
        elif sf.agent == "pi":
            if can_project and rec.get("type") != "session":
                eid = rec.get("id")
                if isinstance(eid, str) and eid:
                    raw_pid = rec.get("parentId")
                    if raw_pid is None or raw_pid == "" or isinstance(raw_pid, str):
                        norm_pid = None if (raw_pid is None or raw_pid == "") else raw_pid
                        if norm_pid in seen_pi_parents:
                            needs_projection = True
                            break
                        seen_pi_parents.add(norm_pid)
            if rec.get("type") == "message":
                msg = rec.get("message")
                if isinstance(msg, dict) and msg.get("role") == "user":
                    text = extract_text_from_content(msg.get("content"))
        elif sf.agent == "dsh":
            if rec.get("type") == "user/message":
                data = rec.get("data")
                if isinstance(data, dict):
                    src = data.get("source")
                    if isinstance(src, dict) and src.get("kind") == "user":
                        text = extract_text_from_content(data.get("content"))
        elif sf.agent == "grok":
            params = rec.get("params")
            upd = params.get("update") if isinstance(params, dict) else None
            if isinstance(upd, dict):
                su = upd.get("sessionUpdate")
                if can_project and su == "rewind_marker":
                    needs_projection = True
                    break
                if su == "user_message_chunk":
                    text = extract_text_from_content(upd.get("content"))
        elif sf.agent == "kimi":
            t = rec.get("type")
            if can_project and t in ("agent.switched", "context.undo"):
                needs_projection = True
                break
            if t == "context.append_message":
                msg = rec.get("message")
                if isinstance(msg, dict) and msg.get("role") == "user":
                    origin = (
                        msg.get("origin")
                        if msg.get("origin") is not None
                        else rec.get("origin")
                    )
                    if origin is None or (isinstance(origin, dict) and origin.get("kind") == "user"):
                        text = extract_text_from_content(msg.get("content"))
            elif t == "turn.prompt":
                origin = rec.get("origin")
                if origin is None or (isinstance(origin, dict) and origin.get("kind") == "user"):
                    text = extract_text_from_content(rec.get("input"))
            elif rec.get("role") == "user":
                text = extract_text_from_content(rec.get("content"))
        elif sf.agent == "mcode":
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") == "user":
                text = _extract_mcode_user_text(msg)

        if text and not is_noise_user_text(text):
            if can_project:
                if not first_proj_preview:
                    first_proj_preview = clean_preview(text)
            else:
                return clean_preview(text)

    if can_project:
        if needs_projection or (
            not first_proj_preview and (head_lines_read >= 80 or byte_offset >= 262144)
        ):
            return _projected_first_user_preview(sf)
        return first_proj_preview
    if sf.agent == "mcode":
        return _mcode_sqlite_preview(sf.session_id, sf.path)
    return ""


def read_first_json(path: Path, max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any] | None:
    for line in iter_head_lines(path, max_lines=3, max_bytes=max_bytes):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            if isinstance(d, dict):
                return d
        except Exception:
            return None
    return None


def parse_session_ref(
    raw_ref: str,
    explicit_agent: str | None = None,
) -> tuple[str, str | None]:
    """Parse '<agent>:<session_id>' or bare '<session_id>'.

    Recognizes canonical agent names and aliases (e.g. 'agy:ide/<id>',
    'codex:<uuid>', 'kimi:session_<uuid>') without mangling bare IDs.
    """
    ref = raw_ref.strip()
    if ":" in ref:
        prefix, rest = ref.split(":", 1)
        key = prefix.strip().lower()
        canonical = AGENT_ALIASES.get(key, key)
        if canonical in ALL_AGENTS and rest.strip():
            if explicit_agent:
                norm_explicit = normalize_agents([explicit_agent])[0]
                if norm_explicit != canonical:
                    raise ValueError(
                        f"conflicting agent specifier: prefix {prefix!r} vs --agent {explicit_agent!r}"
                    )
            return rest.strip(), canonical
    return ref, explicit_agent


def _kimi_id_matches(file_sid: str, query_sid: str) -> bool:
    if file_sid == query_sid:
        return True
    f_bare = file_sid[len("session_") :] if file_sid.startswith("session_") else file_sid
    q_bare = query_sid[len("session_") :] if query_sid.startswith("session_") else query_sid
    return bool(f_bare) and f_bare == q_bare


def _populate_rollout_index_from_files(
    codex_home: Path,
    files: list[SessionFile],
    rollout_index: dict[str, Any],
) -> None:
    sentinel = f"__scanned__:{codex_home}"
    for sf in files:
        if not codex_sessions.is_canonical_rollout_name(sf.path):
            continue
        fn_sid, rid = codex_sessions.extract_filename_ids(sf.path)
        if rid:
            codex_sessions._add_rollout_index_candidate(rollout_index, rid, sf.path)
        if fn_sid:
            codex_sessions._add_rollout_sid_candidate(rollout_index, fn_sid, sf.path)
        codex_sessions._add_rollout_stem_candidate(
            rollout_index, codex_sessions.rollout_plain_stem(sf.path), sf.path
        )
    rollout_index[sentinel] = codex_home


def _collect_codex_children_by_sid(
    seed_sids: list[str],
    all_codex_files: list[SessionFile],
    seen_keys: set[tuple[Path, int, int]],
    meta_cache: dict[Any, dict[str, Any] | None],
) -> list[SessionFile]:
    """Discover child Codex SIDs via BFS and collect ALL segments for each child SID."""
    files_by_sid: dict[str, list[tuple[dict[str, Any] | None, SessionFile]]] = {}
    child_sids_by_parent: dict[str, list[str]] = {}
    parent_for_child: dict[str, str] = {}

    for sf in all_codex_files:
        skey = _meta_cache_key(sf.path)
        if skey in seen_keys:
            continue
        meta = _cached_codex_meta(sf.path, meta_cache, key=skey)
        if not meta:
            continue
        actual_sid = meta["sid"]
        files_by_sid.setdefault(actual_sid, []).append((meta, sf))
        pid = meta.get("parent_id")
        if isinstance(pid, str) and pid and pid != actual_sid:
            bucket = child_sids_by_parent.setdefault(pid, [])
            if actual_sid not in bucket:
                bucket.append(actual_sid)
            parent_for_child.setdefault(actual_sid, pid)

    discovered: list[SessionFile] = []
    queue = list(dict.fromkeys(seed_sids))
    visited_sids = set(queue)
    while queue:
        cur = queue.pop(0)
        child_sids = child_sids_by_parent.get(cur, [])
        if not child_sids:
            continue
        # Order child SIDs by their earliest segment creation time
        child_order_entries: list[tuple[dict[str, Any] | None, Path, str]] = []
        for csid in child_sids:
            segs = files_by_sid.get(csid, [])
            if not segs:
                continue
            ordered_segs = codex_sessions.sort_rollout_entries([(m, sf.path) for m, sf in segs])
            first_meta, first_path = ordered_segs[0]
            child_order_entries.append((first_meta, first_path, csid))
        ordered_firsts = codex_sessions.sort_rollout_entries([(m, p) for m, p, _ in child_order_entries])
        first_path_to_csid = {p: csid for _, p, csid in child_order_entries}
        for _, first_path in ordered_firsts:
            csid = first_path_to_csid[first_path]
            if csid in visited_sids:
                continue
            visited_sids.add(csid)
            queue.append(csid)
            segs = files_by_sid.get(csid, [])
            by_path = {sf.path: sf for _, sf in segs}
            pid = parent_for_child.get(csid, cur)
            for _, seg_path in codex_sessions.sort_rollout_entries([(m, sf.path) for m, sf in segs]):
                orig_sf = by_path[seg_path]
                skey = _meta_cache_key(orig_sf.path)
                if skey in seen_keys:
                    continue
                seen_keys.add(skey)
                discovered.append(
                    SessionFile("codex", csid, orig_sf.path, orig_sf.mtime, orig_sf.size_bytes, True, pid)
                )
    return discovered


def resolve_session_sources(
    session_id: str,
    agent: str | None = None,
    include_children: bool = True,
    home: Path | None = None,
    *,
    codex_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
    meta_cache: dict[Any, dict[str, Any] | None] | None = None,
    rollout_index: dict[str, Path] | None = None,
    include_superseded: bool = False,
) -> list[SessionFile]:
    session_id, agent = parse_session_ref(session_id, agent)
    agents = normalize_agents([agent]) if agent else list(ALL_AGENTS)
    matches: list[SessionFile] = []
    by_agent: dict[str, list[SessionFile]] = {}
    cache = meta_cache if meta_cache is not None else {}

    for ag in agents:
        if ag == "codex" and not include_children:
            chome = _codex_home(home, codex_home=codex_home, environment=environment)
            raw_files = discover_agent_files(
                "codex",
                home=home,
                codex_home=chome,
                environment=environment,
                verify_headers=False,
            )
            by_agent[ag] = raw_files
            local_rindex: dict[str, Path] = rollout_index if rollout_index is not None else {}
            _populate_rollout_index_from_files(chome, raw_files, local_rindex)

            # Fast path when not requesting superseded files: if SQLite commits a
            # verified head whose explicit `history_base` chain resolves completely via
            # `local_rindex` (or it is the initial ordinal-0 segment), collect only
            # filename matches and the verified chain without decompressing unrelated
            # cold double-UUID archives.
            fast_resolved = False
            if not include_superseded:
                sqlite_head_path, sqlite_conflict = codex_sessions.resolve_committed_head_detailed(
                    session_id,
                    chome,
                    rollout_index=local_rindex,
                    verify_header=True,
                    meta_cache=cache,
                    sqlite_only=True,
                )
                if sqlite_head_path is not None and not sqlite_conflict:
                    head_meta = _cached_codex_meta(sqlite_head_path, cache)
                    if head_meta is not None and head_meta["sid"] == session_id:
                        chain_paths: list[Path] = [sqlite_head_path]
                        chain_complete = True
                        seen_chain_rids: set[str] = set()
                        cur_m: dict[str, Any] | None = head_meta
                        cur_p: Path = sqlite_head_path
                        if cur_m.get("history_base") is not None:
                            while cur_m is not None and cur_m.get("history_base") is not None:
                                cur_rid = (
                                    cur_m.get("rollout_id")
                                    or codex_sessions.extract_filename_ids(cur_p)[1]
                                    or str(cur_p)
                                )
                                if cur_rid in seen_chain_rids:
                                    chain_complete = False
                                    break
                                seen_chain_rids.add(cur_rid)
                                hb = cur_m["history_base"]
                                base_rid = hb["rollout_id"]
                                base_cands = codex_sessions.find_rollouts_by_rollout_id(
                                    base_rid, chome, rollout_index=local_rindex
                                )
                                if not base_cands:
                                    chain_complete = False
                                    break
                                resolved_bases: list[tuple[Path, dict[str, Any]]] = []
                                for bc in base_cands:
                                    bp = (
                                        codex_sessions.resolve_alternate_rollout_path(
                                            bc, chome, rollout_index=local_rindex
                                        )
                                        or bc
                                    )
                                    if not bp.is_file():
                                        continue
                                    bm = _cached_codex_meta(bp, cache)
                                    if bm is not None:
                                        resolved_bases.append((bp, bm))
                                if not resolved_bases:
                                    chain_complete = False
                                    break
                                cur_seg_sid = cur_m["sid"]
                                same_sid_bases = [x for x in resolved_bases if x[1]["sid"] == cur_seg_sid]
                                if len(same_sid_bases) == 1:
                                    base_p, base_m = same_sid_bases[0]
                                elif len(resolved_bases) == 1:
                                    base_p, base_m = resolved_bases[0]
                                else:
                                    chain_complete = False
                                    break
                                if base_m["sid"] == session_id:
                                    chain_paths.append(base_p)
                                cur_p = base_p
                                cur_m = base_m
                        elif cur_m.get("ordinal") == 0 and not any(
                            not codex_sessions.is_canonical_single_uuid_rollout(sf.path)
                            and _meta_cache_key(sf.path) != _meta_cache_key(sqlite_head_path)
                            for sf in raw_files
                        ):
                            chain_complete = True
                        else:
                            chain_complete = False

                        if chain_complete:
                            fast_resolved = True
                            seen_match_keys: set[tuple[Path, int, int]] = set()
                            raw_by_key = {_meta_cache_key(sf.path): sf for sf in raw_files}
                            for cp in chain_paths:
                                ck = _meta_cache_key(cp)
                                if ck in seen_match_keys:
                                    continue
                                seen_match_keys.add(ck)
                                sf = raw_by_key.get(ck)
                                if sf is None:
                                    try:
                                        st = cp.stat()
                                        sf = SessionFile("codex", session_id, cp, st.st_mtime, st.st_size)
                                    except OSError:
                                        continue
                                else:
                                    sf = SessionFile(
                                        "codex",
                                        session_id,
                                        sf.path,
                                        sf.mtime,
                                        sf.size_bytes,
                                        sf.is_subagent,
                                        sf.parent_id,
                                    )
                                matches.append(sf)
                            for sf in raw_files:
                                if sf.session_id == session_id or f"-{session_id}" in sf.path.name:
                                    sk = _meta_cache_key(sf.path)
                                    if sk not in seen_match_keys:
                                        seen_match_keys.add(sk)
                                        matches.append(sf)

            if not fast_resolved:
                by_ckey: dict[Any, list[SessionFile]] = {}
                by_single_fn_sid: dict[str, list[SessionFile]] = {}
                for sf in raw_files:
                    ckey = codex_sessions.rollout_canonical_key(sf.path, codex_home=chome)
                    by_ckey.setdefault(ckey, []).append(sf)
                    if codex_sessions.is_canonical_single_uuid_rollout(sf.path):
                        fn_sid_s, _ = codex_sessions.extract_filename_ids(sf.path)
                        if fn_sid_s:
                            by_single_fn_sid.setdefault(fn_sid_s, []).append(sf)
                colliding_keys: set[tuple[Path, int, int]] = set()
                for group in by_ckey.values():
                    if len(group) > 1:
                        for sf in group:
                            colliding_keys.add(_meta_cache_key(sf.path))
                for group in by_single_fn_sid.values():
                    if len(group) > 1:
                        for sf in group:
                            colliding_keys.add(_meta_cache_key(sf.path))

                for sf in raw_files:
                    if sf.session_id == session_id or f"-{session_id}" in sf.path.name:
                        matches.append(sf)
                    elif (
                        not codex_sessions.is_canonical_single_uuid_rollout(sf.path)
                        or _meta_cache_key(sf.path) in colliding_keys
                    ):
                        meta = _cached_codex_meta(sf.path, cache)
                        if meta is not None and meta["sid"] == session_id:
                            matches.append(
                                SessionFile(
                                    "codex",
                                    session_id,
                                    sf.path,
                                    sf.mtime,
                                    sf.size_bytes,
                                    sf.is_subagent,
                                    sf.parent_id,
                                )
                            )
            continue
        files = discover_agent_files(
            ag,
            home=home,
            codex_home=codex_home,
            environment=environment,
            verify_headers=True,
            meta_cache=cache,
        )
        by_agent[ag] = files
        if ag == "codex" and rollout_index is not None:
            chome = _codex_home(home, codex_home=codex_home, environment=environment)
            _populate_rollout_index_from_files(chome, files, rollout_index)
        for sf in files:
            if sf.session_id == session_id or (
                ag == "kimi" and not sf.is_subagent and _kimi_id_matches(sf.session_id, session_id)
            ):
                matches.append(sf)

    if not matches:
        raise FileNotFoundError(f"session not found: {session_id}")

    matched_agents = sorted({m.agent for m in matches})
    if len(matched_agents) > 1:
        raise ValueError(
            f"ambiguous session_id {session_id!r} matched multiple agents: {', '.join(matched_agents)}; pass --agent"
        )

    target_agent = matched_agents[0]
    if target_agent == "codex":
        verified_pairs: list[tuple[dict[str, Any] | None, SessionFile]] = []
        seen_keys: set[tuple[Path, int, int]] = set()
        for m in matches:
            mkey = _meta_cache_key(m.path)
            if mkey in seen_keys:
                continue
            meta = _cached_codex_meta(m.path, cache)
            if meta is not None and meta["sid"] != session_id:
                continue
            seen_keys.add(mkey)
            verified_pairs.append(
                (
                    meta,
                    SessionFile(
                        "codex",
                        session_id,
                        m.path,
                        m.mtime,
                        m.size_bytes,
                        m.is_subagent,
                        m.parent_id,
                    ),
                )
            )
        if not verified_pairs:
            raise FileNotFoundError(f"session not found: {session_id}")
        path_to_sf = {sf.path: sf for _, sf in verified_pairs}
        ordered = codex_sessions.sort_rollout_entries([(meta, sf.path) for meta, sf in verified_pairs])
        matches = [path_to_sf[p] for _, p in ordered]
    else:
        matches.sort(key=lambda s: (s.is_subagent, str(s.path)))
    result: list[SessionFile] = list(matches)
    seen_paths: set[Path] = set()
    seen_inode_keys: set[tuple[Path, int, int]] = set()
    for m in result:
        seen_paths.add(m.path)
        seen_paths.add(_path_cache_key(m.path))
        seen_inode_keys.add(_meta_cache_key(m.path))

    if not include_children:
        return result

    all_agent_files = by_agent[target_agent]

    if target_agent == "claude":
        for sf in all_agent_files:
            if sf.is_subagent and sf.parent_id == session_id and sf.path not in seen_paths:
                result.append(sf)
                seen_paths.add(sf.path)

    elif target_agent == "dsh":
        parent_map: dict[str, list[SessionFile]] = {}
        for sf in all_agent_files:
            if sf.path in seen_paths:
                continue
            hdr = read_first_json(sf.path)
            if hdr and hdr.get("type") == "session":
                is_seeded = hdr.get("isSeeded") is True
                depth = hdr.get("delegationDepth")
                is_delegated = isinstance(depth, int) and not isinstance(depth, bool) and depth > 0
                if is_seeded and not is_delegated:
                    continue
                pid = hdr.get("parentSession")
                if isinstance(pid, str) and pid:
                    sf.parent_id = pid
                    parent_map.setdefault(pid, []).append(sf)
        queue = [m.session_id for m in matches]
        while queue:
            cur = queue.pop(0)
            for child in parent_map.get(cur, []):
                if child.path not in seen_paths:
                    result.append(child)
                    seen_paths.add(child.path)
                    queue.append(child.session_id)

    elif target_agent == "codex":
        result.extend(
            _collect_codex_children_by_sid(
                [m.session_id for m in matches],
                all_agent_files,
                seen_inode_keys,
                cache,
            )
        )

    elif target_agent == "pi":
        candidate_dirs = {m.path.parent for m in matches}
        queue_paths = [str(m.path) for m in matches]
        dir_files = [
            sf for sf in all_agent_files if sf.path.parent in candidate_dirs and sf.path not in seen_paths
        ]
        headers = []
        for sf in dir_files:
            hdr = read_first_json(sf.path)
            if hdr and hdr.get("type") == "session":
                p_ref = hdr.get("parentSession")
                if isinstance(p_ref, str) and p_ref:
                    headers.append((sf, p_ref))
        while queue_paths:
            cur_p = queue_paths.pop(0)
            for sf, p_ref in headers:
                if p_ref == cur_p and sf.path not in seen_paths:
                    sf.parent_id = session_id
                    result.append(sf)
                    seen_paths.add(sf.path)
                    queue_paths.append(str(sf.path))

    elif target_agent == "kimi":
        parent_ids = {m.session_id for m in matches}
        for sf in all_agent_files:
            if sf.is_subagent and sf.parent_id and any(
                _kimi_id_matches(sf.parent_id, pid) for pid in parent_ids
            ) and sf.path not in seen_paths:
                result.append(sf)
                seen_paths.add(sf.path)

    elif target_agent == "mcode":
        parent_map: dict[str, list[SessionFile]] = {}
        for sf in all_agent_files:
            if sf.path in seen_paths or _path_cache_key(sf.path) in seen_paths:
                continue
            if sf.parent_id:
                parent_map.setdefault(sf.parent_id, []).append(sf)
        queue = [m.session_id for m in matches]
        visited_sids = set(queue)
        while queue:
            cur = queue.pop(0)
            for child in sorted(parent_map.get(cur, []), key=lambda s: (s.mtime, str(s.path))):
                ck = _path_cache_key(child.path)
                if child.path not in seen_paths and ck not in seen_paths:
                    result.append(child)
                    seen_paths.add(child.path)
                    seen_paths.add(ck)
                    if child.session_id not in visited_sids:
                        visited_sids.add(child.session_id)
                        queue.append(child.session_id)

    return result


def _ext_for_mime(mime: str) -> str:
    clean = mime.split(";", 1)[0].strip().lower()
    if clean in MIME_EXT_MAP:
        return MIME_EXT_MAP[clean]
    if "/" in clean:
        sub = re.sub(r"[^a-z0-9]", "", clean.split("/", 1)[1].split("+", 1)[0])
        if sub:
            return sub
    return "bin"


def _decode_base64_bytes(b64: str) -> bytes | None:
    cleaned = re.sub(r"\s+", "", b64)
    if not cleaned:
        return None
    pad = (-len(cleaned)) % 4
    padded = cleaned + ("=" * pad)
    try:
        return base64.b64decode(padded, validate=True)
    except Exception:
        return None


def _resolve_local_media_path(uri: str) -> Path | None:
    if uri.startswith("file://"):
        parsed = urllib.parse.urlparse(uri)
        if parsed.netloc not in ("", "localhost"):
            return None
        path_str = urllib.parse.unquote(parsed.path)
        if not path_str:
            return None
        return Path(path_str)
    if uri.startswith("/"):
        return Path(uri)
    return None


def _iter_record_attachments(
    obj: Any,
) -> Iterator[tuple[str, bytes | None, Path | None, str | None]]:
    """Yield (mime_type, raw_bytes, local_path, source_uri) for embedded/linked media."""
    if isinstance(obj, list):
        for item in obj:
            yield from _iter_record_attachments(item)
        return
    if not isinstance(obj, dict):
        return

    btype = obj.get("type")

    # 1. Codex / OpenAI style: {"type": "input_image"|"image_url", "image_url": "data:image/..."}
    if btype in ("input_image", "image_url", "image"):
        img_url = obj.get("image_url")
        url_str = img_url.get("url") if isinstance(img_url, dict) else img_url
        if isinstance(url_str, str):
            m = DATA_IMAGE_RE.match(url_str)
            if m:
                raw = _decode_base64_bytes(m.group(2))
                if raw is not None:
                    yield (m.group(1).lower(), raw, None, None)
                    return

    # 2. Claude / Anthropic style: {"type": "image", "source": {"type": "base64", "media_type": ..., "data": ...}}
    if btype == "image" and isinstance(obj.get("source"), dict):
        src = obj["source"]
        if src.get("type") == "base64" and isinstance(src.get("data"), str):
            mime = src.get("media_type") or src.get("mime_type") or src.get("mimeType")
            if isinstance(mime, str) and mime.lower().startswith("image/"):
                raw = _decode_base64_bytes(src["data"])
                if raw is not None:
                    yield (mime.lower(), raw, None, None)
                    return

    # 3. Pi / DSH / generic inline image block: {"type": "image", "data": "...", "mimeType": "image/..."}
    if btype == "image" and isinstance(obj.get("data"), str):
        mime = obj.get("mimeType") or obj.get("mime_type") or obj.get("media_type")
        if isinstance(mime, str) and mime.lower().startswith("image/"):
            raw = _decode_base64_bytes(obj["data"])
            if raw is not None:
                yield (mime.lower(), raw, None, None)
                return

    # 4. Gemini inlineData / inline_data block
    for inline_key in ("inlineData", "inline_data"):
        inline = obj.get(inline_key)
        if isinstance(inline, dict) and isinstance(inline.get("data"), str):
            mime = inline.get("mimeType") or inline.get("mime_type") or inline.get("media_type")
            if isinstance(mime, str) and mime.lower().startswith("image/"):
                raw = _decode_base64_bytes(inline["data"])
                if raw is not None:
                    yield (mime.lower(), raw, None, None)
                    return

    # 5. Antigravity media array: [{"mime_type": "image/jpeg", "uri": "file:///..."}]
    handled_media = False
    media_list = obj.get("media")
    if isinstance(media_list, list):
        handled_media = True
        for item in media_list:
            if not isinstance(item, dict):
                continue
            mime = item.get("mime_type") or item.get("mimeType") or item.get("media_type")
            uri = item.get("uri")
            if isinstance(mime, str) and mime.lower().startswith("image/") and isinstance(uri, str):
                m = DATA_IMAGE_RE.match(uri)
                if m:
                    raw = _decode_base64_bytes(m.group(2))
                    if raw is not None:
                        yield (m.group(1).lower(), raw, None, None)
                        continue
                local_path = _resolve_local_media_path(uri)
                if local_path is not None and local_path.is_file():
                    yield (mime.lower(), None, local_path, uri)

    for k, v in obj.items():
        if handled_media and k == "media":
            continue
        if isinstance(v, (dict, list)):
            yield from _iter_record_attachments(v)


def _extract_line_attachments(
    line: str,
    source_idx: int,
    line_no: int,
    attachments_dir: Path,
) -> list[dict[str, Any]]:
    if not any(tok in line for tok in ATTACHMENT_HINT_TOKENS):
        return []
    try:
        rec = json.loads(line)
    except Exception:
        return []

    extracted: list[dict[str, Any]] = []
    att_seq = 0
    for mime, raw_bytes, src_path, source_uri in _iter_record_attachments(rec):
        data: bytes | None = raw_bytes
        if data is None and src_path is not None:
            try:
                data = src_path.read_bytes()
            except Exception:
                continue
        if data is None:
            continue

        att_seq += 1
        attachments_dir.mkdir(parents=True, exist_ok=True)
        ext = _ext_for_mime(mime)
        att_path = attachments_dir / f"{source_idx:03d}-L{line_no}-{att_seq:02d}.{ext}"
        att_path.write_bytes(data)
        entry: dict[str, Any] = {
            "line": line_no,
            "mime_type": mime,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "path": str(att_path.resolve()),
        }
        if source_uri:
            entry["source_uri"] = source_uri
        extracted.append(entry)
    return extracted


def _validate_anchor_identity(
    path: Path,
    agent: str,
    expected_sid: str,
    *,
    meta_cache: dict[Any, dict[str, Any] | None] | None = None,
) -> tuple[bool, str | None]:
    """Verify that a runtime/SQLite anchor file actually belongs to `(agent, expected_sid)`."""
    if agent == "codex":
        key = _meta_cache_key(path)
        if meta_cache is not None and key in meta_cache and meta_cache[key] is not None:
            meta = meta_cache[key]
        else:
            meta, err = codex_sessions.read_rollout_meta_detailed(path, max_lines=1)
            if err is not None or meta is None:
                return False, f"unverifiable_header ({err or 'missing_meta'})"
            if meta_cache is not None:
                meta_cache[key] = meta
        if meta["sid"] != expected_sid:
            return False, f"sid_conflict (expected {expected_sid}, header declares {meta['sid']})"
        return True, None
    if agent == "pi":
        hdr = read_first_json(path)
        if not hdr or hdr.get("type") != "session" or _is_dsh_session_header(hdr):
            return False, "unverifiable_header (not a Pi session header)"
        if hdr.get("id") != expected_sid:
            return False, f"sid_conflict (expected {expected_sid}, header declares {hdr.get('id')})"
        return True, None
    return True, None


def _plan_codex_sid_sources(
    sid: str,
    static_files: list[SessionFile],
    *,
    codex_home: Path | None,
    expected_active_path: Path | None,
    is_subagent: bool,
    parent_id: str | None,
    include_superseded: bool,
    meta_cache: dict[Any, dict[str, Any] | None],
    rollout_index: dict[str, Path],
    covered_plan_by_key: dict[tuple[Path, int, int], _SourcePlan],
) -> tuple[list[_SourcePlan], list[str]]:
    """Verify anchors & resolve the authoritative Codex lineage for one SID."""
    warnings: list[str] = []
    known_keys: set[tuple[Path, int, int]] = {_meta_cache_key(sf.path) for sf in static_files}
    candidate_paths: list[Path] = [sf.path for sf in static_files]
    sf_by_key: dict[tuple[Path, int, int], SessionFile] = {_meta_cache_key(sf.path): sf for sf in static_files}

    def _check_anchor(
        raw_path: Path | None,
        *,
        missing_code: str,
        missed_code: str,
        conflict_code: str,
        label: str,
    ) -> Path | None:
        if raw_path is None:
            return None
        resolved_cand = codex_sessions.resolve_alternate_rollout_path(
            raw_path, codex_home, rollout_index=rollout_index, expected_sid=sid
        )
        if resolved_cand is None:
            warnings.append(f"{missing_code}: {label} path {raw_path} does not exist")
            return None
        ok, err_reason = _validate_anchor_identity(
            resolved_cand, "codex", sid, meta_cache=meta_cache
        )
        if not ok:
            warnings.append(
                f"{conflict_code}: {label} path {resolved_cand} failed identity check ({err_reason})"
            )
            return None
        cand_key = _meta_cache_key(resolved_cand)
        if cand_key not in known_keys:
            warnings.append(
                f"{missed_code}: {label} path {resolved_cand} was not covered by static discovery"
            )
            known_keys.add(cand_key)
            candidate_paths.append(resolved_cand)
            try:
                st = resolved_cand.stat()
                sf_by_key[cand_key] = SessionFile(
                    "codex", sid, resolved_cand, st.st_mtime, st.st_size, is_subagent, parent_id
                )
            except OSError as exc:
                warnings.append(f"unreadable_source: {resolved_cand} ({exc})")
                return None
        return resolved_cand

    verified_active = _check_anchor(
        expected_active_path,
        missing_code="active_file_missing",
        missed_code="active_file_missed_by_discovery",
        conflict_code="active_file_sid_conflict",
        label="live pane active",
    )

    verified_sqlite: Path | None = None
    if codex_home is not None:
        sqlite_rows, sqlite_errs = codex_sessions.query_sqlite_rollout_paths_detailed(
            sid, codex_home
        )
        for sqlite_err in sqlite_errs:
            warnings.append(f"codex_sqlite_query_failed: {sqlite_err}")
        for _, sqlite_raw in sqlite_rows:
            cand_sqlite = _check_anchor(
                sqlite_raw,
                missing_code="sqlite_rollout_missing",
                missed_code="sqlite_rollout_missed_by_discovery",
                conflict_code="sqlite_rollout_sid_conflict",
                label="state sqlite rollout",
            )
            if cand_sqlite is not None:
                verified_sqlite = cand_sqlite
                break

    if not candidate_paths:
        return [], warnings

    effective, unlinked, lineage_warnings = codex_sessions.resolve_effective_lineage(
        sid,
        candidate_paths,
        active_path=verified_active,
        sqlite_path=verified_sqlite,
        codex_home=codex_home,
        meta_cache=meta_cache,
        rollout_index=rollout_index,
    )
    warnings.extend(lineage_warnings)

    plans: list[_SourcePlan] = []
    for seg in effective:
        p = seg["path"]
        pkey = _meta_cache_key(p)
        role = str(seg.get("role") or "effective")
        if seg.get("meta") is None:
            _, hdr_err = codex_sessions.read_rollout_meta_detailed(p, max_lines=1)
            warnings.append(
                f"codex_header_{hdr_err or 'missing_meta'}: unable to verify session_meta header in {p}"
            )
        # If an inherited prefix is ALREADY covered by an ancestor SID in this read
        # (e.g., reading a parent together with its forked children), record the
        # inherited range on the ancestor plan instead of duplicating the file.
        if role == "inherited_prefix" and pkey in covered_plan_by_key:
            existing = covered_plan_by_key[pkey]
            existing.inherited_ranges.append(
                {
                    "inherited_by": sid,
                    "end_ordinal_exclusive": seg.get("end_ordinal_exclusive"),
                    "end_byte_offset": seg.get("end_byte_offset"),
                }
            )
            continue
        sf = sf_by_key.get(pkey)
        if sf is None:
            try:
                st = p.stat()
            except OSError as exc:
                warnings.append(f"unreadable_source: {p} ({exc})")
                continue
            seg_sid = str(seg.get("segment_sid") or sid)
            if role == "inherited_prefix":
                seg_parent = (seg.get("meta") or {}).get("parent_id")
                if seg_parent == seg_sid:
                    seg_parent = None
                sf = SessionFile("codex", seg_sid, p, st.st_mtime, st.st_size, False, seg_parent)
            else:
                sf = SessionFile("codex", seg_sid, p, st.st_mtime, st.st_size, is_subagent, parent_id)
        plan = _SourcePlan(
            sf=sf,
            role=role,
            end_ordinal_exclusive=seg.get("end_ordinal_exclusive"),
            end_byte_offset=seg.get("end_byte_offset"),
            explicit_history_base=bool(seg.get("explicit_history_base")),
            require_header=(seg.get("meta") is not None),
            expected_inode=_inode_pair(p),
        )
        plans.append(plan)
        covered_plan_by_key.setdefault(pkey, plan)
    if include_superseded:
        for up in unlinked:
            ukey = _meta_cache_key(up)
            if ukey in covered_plan_by_key:
                continue
            sf = sf_by_key.get(ukey)
            if sf is None:
                try:
                    st = up.stat()
                except OSError:
                    continue
                sf = SessionFile("codex", sid, up, st.st_mtime, st.st_size, is_subagent, parent_id)
            up_meta = _cached_codex_meta(up, meta_cache)
            plan = _SourcePlan(
                sf=sf,
                role="superseded",
                require_header=(up_meta is not None),
                expected_inode=_inode_pair(up),
            )
            plans.append(plan)
            covered_plan_by_key.setdefault(ukey, plan)
    return plans, warnings


def _plan_session_sources(
    session_id: str,
    target_agent: str,
    sources: list[SessionFile],
    *,
    home: Path | None = None,
    codex_home: Path | None = None,
    unknown_codex_home: bool = False,
    environment: Mapping[str, str] | None = None,
    expected_active_path: Path | None = None,
    include_superseded: bool = False,
    meta_cache: dict[Any, dict[str, Any] | None] | None = None,
    rollout_index: dict[str, Path] | None = None,
) -> tuple[bool, list[str], list[_SourcePlan]]:
    """Build verified, lineage-ordered source plans for `read_session`."""
    warnings: list[str] = []
    cache = meta_cache if meta_cache is not None else {}

    if target_agent != "codex":
        plans = []
        for sf in sources:
            req_hdr = False
            exp_inode = _inode_pair(sf.path)
            if target_agent == "pi":
                if sf.verified_header:
                    req_hdr = True
                    if sf.verified_inode is not None:
                        exp_inode = sf.verified_inode
                else:
                    hdr = read_first_json(sf.path)
                    req_hdr = bool(
                        hdr
                        and hdr.get("type") == "session"
                        and not _is_dsh_session_header(hdr)
                        and hdr.get("id") == sf.session_id
                    )
            plans.append(
                _SourcePlan(
                    sf=sf,
                    require_header=req_hdr,
                    expected_inode=exp_inode,
                )
            )
        if expected_active_path is not None:
            known = {_meta_cache_key(sf.path) for sf in sources}
            if not expected_active_path.is_file():
                warnings.append(
                    f"active_file_missing: live pane active path {expected_active_path} does not exist"
                )
            else:
                ok, err_reason = _validate_anchor_identity(
                    expected_active_path, target_agent, session_id, meta_cache=cache
                )
                if not ok:
                    warnings.append(
                        f"active_file_sid_conflict: live pane active path {expected_active_path} failed identity check ({err_reason})"
                    )
                elif _meta_cache_key(expected_active_path) not in known:
                    warnings.append(
                        f"active_file_missed_by_discovery: live pane active path {expected_active_path} was not covered by static discovery"
                    )
                    try:
                        st = expected_active_path.stat()
                        plans.append(
                            _SourcePlan(
                                sf=SessionFile(
                                    target_agent, session_id, expected_active_path, st.st_mtime, st.st_size
                                ),
                                require_header=(target_agent == "pi"),
                                expected_inode=(st.st_dev, st.st_ino),
                            )
                        )
                    except OSError as exc:
                        warnings.append(f"unreadable_source: {expected_active_path} ({exc})")
        return (len(warnings) == 0), warnings, plans

    chome: Path | None = (
        None if unknown_codex_home else _codex_home(home, codex_home=codex_home, environment=environment)
    )
    if unknown_codex_home:
        detail_target = (
            f"active path {expected_active_path}"
            if expected_active_path is not None
            else f"session {session_id}"
        )
        warnings.append(
            f"unknown_pane_storage_root: could not confirm CODEX_HOME for live pane {detail_target}"
        )

    sid_order: list[str] = []
    sid_files: dict[str, list[SessionFile]] = {}
    sid_meta: dict[str, tuple[bool, str | None]] = {}
    for sf in sources:
        if sf.session_id not in sid_files:
            sid_order.append(sf.session_id)
            sid_files[sf.session_id] = []
            sid_meta[sf.session_id] = (sf.is_subagent, sf.parent_id)
        sid_files[sf.session_id].append(sf)
    if session_id not in sid_files:
        sid_order.insert(0, session_id)
        sid_files[session_id] = []
        sid_meta[session_id] = (False, None)

    rindex: dict[str, Path] = rollout_index if rollout_index is not None else {}
    for sf in sources:
        if not codex_sessions.is_canonical_rollout_name(sf.path):
            continue
        _, rid = codex_sessions.extract_filename_ids(sf.path)
        if rid and rid not in rindex:
            rindex[rid] = sf.path

    all_plans: list[_SourcePlan] = []
    covered_plan_by_key: dict[tuple[Path, int, int], _SourcePlan] = {}
    for sid in sid_order:
        is_sub, pid = sid_meta[sid]
        sid_plans, sid_warnings = _plan_codex_sid_sources(
            sid,
            sid_files[sid],
            codex_home=chome,
            expected_active_path=expected_active_path if sid == session_id else None,
            is_subagent=is_sub,
            parent_id=pid,
            include_superseded=include_superseded,
            meta_cache=cache,
            rollout_index=rindex,
            covered_plan_by_key=covered_plan_by_key,
        )
        warnings.extend(sid_warnings)
        all_plans.extend(sid_plans)

    return (len(warnings) == 0), warnings, all_plans


def _check_stream_header_sid(
    agent: str,
    rec: dict[str, Any],
    expected_sid: str | None,
    *,
    strict: bool = False,
) -> str | None:
    """Return an error reason if an open stream's header SID conflicts with `expected_sid`.

    When `strict=True` (used for verified Codex/Pi files or when a file's inode
    changed since planning), the first non-empty record MUST explicitly be a valid
    session header for `(agent, expected_sid)`.
    """
    if not expected_sid:
        return None
    if agent == "codex":
        if rec.get("type") == "session_meta":
            payload = rec.get("payload")
            actual = payload.get("id") if isinstance(payload, dict) else None
            if isinstance(actual, str) and actual == expected_sid:
                return None
            if isinstance(actual, str) and actual:
                return f"expected {expected_sid}, stream header declares {actual}"
            return f"expected {expected_sid}, stream session_meta missing payload.id"
        if strict:
            return f"expected {expected_sid}, first record is not Codex session_meta"
    elif agent == "pi":
        if rec.get("type") == "session" and not _is_dsh_session_header(rec):
            actual = rec.get("id")
            if isinstance(actual, str) and actual == expected_sid:
                return None
            if isinstance(actual, str) and actual:
                return f"expected {expected_sid}, stream header declares {actual}"
            return f"expected {expected_sid}, stream Pi header missing id"
        if strict:
            return f"expected {expected_sid}, first record is not a Pi session header"
    return None


def _record_in_range(
    line_start: int,
    line_end: int,
    ord_v: int | None,
    end_ord: int | None,
    end_byte: int | None,
    *,
    is_codex: bool,
) -> bool:
    if end_byte is not None:
        if line_start >= end_byte or (line_start < end_byte < line_end):
            return False
    if is_codex and end_ord is not None and ord_v is not None and ord_v >= end_ord:
        return False
    return True


@dataclass
class _RangeCheck:
    end_ord: int | None
    end_byte: int | None
    is_explicit: bool
    misaligned: bool = False
    bounds_mismatch: bool = False
    max_ord_before_eb: int | None = None
    prev_ord_before_eb: int | None = None
    saw_ord_at_or_after_eb: bool = False
    max_ord_seen: int | None = None
    prev_ord_seen: int | None = None
    has_interior_gap: bool = False


def _build_range_checks(
    validation_ranges: list[tuple[int | None, int | None, bool]],
) -> list[_RangeCheck]:
    merged: dict[tuple[int | None, int | None], bool] = {}
    for eo, eb, is_exp in validation_ranges:
        if eo is None and eb is None:
            continue
        key = (eo, eb)
        merged[key] = bool(merged.get(key, False) or is_exp)
    return [_RangeCheck(eo, eb, is_exp) for (eo, eb), is_exp in merged.items()]


def _observe_range_checks(
    checks: list[_RangeCheck],
    line_start: int,
    line_end: int,
    ord_v: int | None,
    *,
    is_codex: bool,
) -> None:
    for chk in checks:
        eb = chk.end_byte
        if eb is not None and line_start < eb < line_end:
            chk.misaligned = True
        if not (is_codex and chk.is_explicit and chk.end_ord is not None):
            continue
        if ord_v is None:
            continue
        eo = chk.end_ord
        if eb is not None:
            if line_end <= eb:
                if chk.prev_ord_before_eb is not None and ord_v != chk.prev_ord_before_eb + 1:
                    chk.has_interior_gap = True
                chk.prev_ord_before_eb = ord_v
                if chk.max_ord_before_eb is None or ord_v > chk.max_ord_before_eb:
                    chk.max_ord_before_eb = ord_v
                if ord_v >= eo:
                    chk.bounds_mismatch = True
            elif line_start >= eb:
                chk.saw_ord_at_or_after_eb = True
                if ord_v < eo:
                    chk.bounds_mismatch = True
        else:
            if ord_v < eo:
                if chk.prev_ord_seen is not None and ord_v != chk.prev_ord_seen + 1:
                    chk.has_interior_gap = True
                chk.prev_ord_seen = ord_v
            if chk.max_ord_seen is None or ord_v > chk.max_ord_seen:
                chk.max_ord_seen = ord_v


def _finalize_range_checks(
    checks: list[_RangeCheck],
    byte_count: int,
    record_count: int,
    path: Path,
    *,
    is_codex: bool,
) -> list[str]:
    warnings: list[str] = []
    seen_misaligned: set[int] = set()
    seen_truncated_eb: set[int] = set()
    for chk in checks:
        eb = chk.end_byte
        eo = chk.end_ord
        if chk.misaligned and eb is not None and eb not in seen_misaligned:
            seen_misaligned.add(eb)
            warnings.append(
                f"history_base_byte_boundary_misaligned: end_byte_offset={eb} "
                f"falls inside a JSONL line in {path}"
            )
        if eb is not None and byte_count < eb and eb not in seen_truncated_eb:
            seen_truncated_eb.add(eb)
            warnings.append(
                f"history_base_parent_truncated: expected at least {eb} bytes "
                f"in {path}, got {byte_count}"
            )
        if not (is_codex and chk.is_explicit and eo is not None):
            continue
        if chk.bounds_mismatch:
            warnings.append(
                f"history_base_bounds_mismatch: end_ordinal_exclusive={eo} "
                f"disagrees with end_byte_offset={eb} in {path}"
            )
        elif chk.has_interior_gap:
            warnings.append(
                f"history_base_ordinal_truncated: missing interior ordinal(s) "
                f"before end_ordinal_exclusive={eo} in {path}"
            )
        elif eb is not None:
            if byte_count >= eb and not chk.misaligned and eo > 0:
                if chk.max_ord_before_eb is not None and chk.max_ord_before_eb + 1 < eo:
                    warnings.append(
                        f"history_base_ordinal_truncated: expected ordinal up to {eo - 1} "
                        f"before end_byte_offset={eb} in {path}, max observed ordinal was {chk.max_ord_before_eb}"
                    )
                elif chk.max_ord_before_eb is None and record_count == 0 and eo > 0:
                    warnings.append(
                        f"history_base_ordinal_truncated: expected ordinal up to {eo - 1} "
                        f"in empty file {path}"
                    )
        else:
            if chk.max_ord_seen is not None and chk.max_ord_seen + 1 < eo:
                warnings.append(
                    f"history_base_ordinal_truncated: expected ordinal up to {eo - 1} "
                    f"in {path}, max observed ordinal was {chk.max_ord_seen}"
                )
            elif chk.max_ord_seen is None and record_count == 0 and eo > 0:
                warnings.append(
                    f"history_base_ordinal_truncated: expected ordinal up to {eo - 1} "
                    f"in empty file {path}"
                )
    return warnings


def export_sources(
    session_id: str,
    sources: list[SessionFile],
    output_dir: Path,
    include_children: bool,
    *,
    complete: bool = True,
    warnings: list[str] | None = None,
    source_plans: list[_SourcePlan] | None = None,
    is_live_active: bool = False,
) -> dict[str, Any]:
    if output_dir.exists():
        raise FileExistsError(f"output directory already exists: {output_dir}")

    plans = source_plans if source_plans is not None else [_SourcePlan(sf=sf) for sf in sources]
    out_warnings = list(warnings or [])
    out_complete = bool(complete)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = output_dir.parent / f".tmp-{output_dir.name}-{uuid.uuid4().hex[:8]}"
    tmp_dir.mkdir(parents=True, exist_ok=False)

    final_dir_resolved = output_dir.resolve()
    tmp_attachments_dir = tmp_dir / "attachments"
    final_attachments_dir = final_dir_resolved / "attachments"

    try:
        manifest_sources: list[dict[str, Any]] = []
        for idx, plan in enumerate(plans, 1):
            sf = plan.sf
            out_name = f"{idx:03d}-{sf.agent}.jsonl"
            tmp_out_path = tmp_dir / out_name
            final_out_path = final_dir_resolved / out_name
            hasher = hashlib.sha256()
            byte_count = 0
            record_count = 0
            malformed_lines = 0
            attachments_meta: list[dict[str, Any]] = []
            ordinal_start: int | None = None
            ordinal_end: int | None = None
            sid_conflict_reason: str | None = None
            checked_header = False
            projection: session_projection.LineProjection | None = None
            non_empty_lines: list[int] = []
            if sf.agent in session_projection.INTRA_FILE_PROJECTION_AGENTS:
                projection = session_projection.project_source_file(
                    sf.agent,
                    sf.path,
                    sf.session_id,
                    is_live_active=(is_live_active and sf.session_id == session_id),
                )
                if projection.warnings:
                    out_complete = False
                    out_warnings.extend(projection.warnings)

            cur_inode = _inode_pair(sf.path)
            inode_changed = (
                plan.expected_inode is not None
                and cur_inode is not None
                and cur_inode != plan.expected_inode
            )
            strict_header = bool(
                (plan.require_header or inode_changed) and sf.agent in ("codex", "pi")
            )

            if plan.role == "superseded":
                # A superseded segment has no effective primary range for its own SID;
                # only records covered by forked children's `inherited_ranges` are effective.
                effective_ranges: list[tuple[int | None, int | None]] = [
                    (r.get("end_ordinal_exclusive"), r.get("end_byte_offset"))
                    for r in plan.inherited_ranges
                ]
                has_any_bound = True
            else:
                effective_ranges = [
                    (plan.end_ordinal_exclusive, plan.end_byte_offset),
                    *(
                        (r.get("end_ordinal_exclusive"), r.get("end_byte_offset"))
                        for r in plan.inherited_ranges
                    ),
                ]
                has_any_bound = any(eo is not None or eb is not None for eo, eb in effective_ranges)

            val_ranges: list[tuple[int | None, int | None, bool]] = []
            if plan.end_ordinal_exclusive is not None or plan.end_byte_offset is not None:
                val_ranges.append(
                    (plan.end_ordinal_exclusive, plan.end_byte_offset, plan.explicit_history_base)
                )
            for r in plan.inherited_ranges:
                if r.get("end_ordinal_exclusive") is not None or r.get("end_byte_offset") is not None:
                    val_ranges.append(
                        (r.get("end_ordinal_exclusive"), r.get("end_byte_offset"), True)
                    )
            range_checks = _build_range_checks(val_ranges)

            with tmp_out_path.open("wb") as dst:
                for line_no, raw_bytes in enumerate(iter_raw_bytes_lines(sf.path), 1):
                    line_start = byte_count
                    line_end = line_start + len(raw_bytes)
                    line = raw_bytes.decode("utf-8", errors="replace")
                    stripped = line.strip()
                    rec_obj: dict[str, Any] | None = None
                    if stripped:
                        try:
                            parsed = json.loads(stripped)
                            if isinstance(parsed, dict):
                                rec_obj = parsed
                            else:
                                malformed_lines += 1
                        except Exception:
                            malformed_lines += 1

                    # Open-stream SID check prevents TOCTOU `os.replace` from exporting foreign or unverified content.
                    if not checked_header and stripped:
                        checked_header = True
                        if strict_header and rec_obj is None:
                            sid_conflict_reason = (
                                f"expected {sf.session_id}, first record is malformed instead of a session header"
                            )
                            break
                        if rec_obj is not None:
                            conflict = _check_stream_header_sid(
                                sf.agent, rec_obj, sf.session_id, strict=strict_header
                            )
                            if conflict is not None:
                                sid_conflict_reason = conflict
                                break

                    dst.write(raw_bytes)
                    hasher.update(raw_bytes)
                    byte_count = line_end

                    ord_v: int | None = None
                    if stripped:
                        record_count += 1
                        raw_ord = (
                            rec_obj.get("ordinal")
                            if (sf.agent == "codex" and isinstance(rec_obj, dict))
                            else None
                        )
                        if isinstance(raw_ord, int) and not isinstance(raw_ord, bool):
                            ord_v = raw_ord
                            if ordinal_start is None or ord_v < ordinal_start:
                                ordinal_start = ord_v
                            if ordinal_end is None or ord_v > ordinal_end:
                                ordinal_end = ord_v

                    _observe_range_checks(
                        range_checks,
                        line_start,
                        line_end,
                        ord_v,
                        is_codex=(sf.agent == "codex"),
                    )

                    if stripped:
                        if projection is not None and projection.effective_lines is None:
                            non_empty_lines.append(line_no)
                        within_range = (
                            any(
                                _record_in_range(
                                    line_start,
                                    line_end,
                                    ord_v,
                                    eo,
                                    eb,
                                    is_codex=(sf.agent == "codex"),
                                )
                                for eo, eb in effective_ranges
                            )
                            if has_any_bound
                            else True
                        )

                        extracted = _extract_line_attachments(line, idx, line_no, tmp_attachments_dir)
                        for entry in extracted:
                            rel_name = Path(entry["path"]).name
                            entry["path"] = str(final_attachments_dir / rel_name)
                            if projection is not None:
                                proj_within = (
                                    (line_no in projection.effective_lines)
                                    if projection.effective_lines is not None
                                    else True
                                )
                                entry["within_effective_range"] = (
                                    (within_range and proj_within) if has_any_bound else proj_within
                                )
                            elif has_any_bound:
                                entry["within_effective_range"] = within_range
                        attachments_meta.extend(extracted)

            if sid_conflict_reason is None and strict_header and not checked_header:
                sid_conflict_reason = (
                    f"expected {sf.session_id}, stream was empty or missing session header"
                )

            if sid_conflict_reason is not None:
                tmp_out_path.unlink(missing_ok=True)
                out_complete = False
                out_warnings.append(
                    f"source_sid_changed_during_read: skipped {sf.path} ({sid_conflict_reason})"
                )
                continue

            if malformed_lines > 0:
                out_complete = False
                out_warnings.append(
                    f"malformed_record_lines: found {malformed_lines} malformed/truncated line(s) in {sf.path}"
                )
            range_warnings = _finalize_range_checks(
                range_checks,
                byte_count,
                record_count,
                sf.path,
                is_codex=(sf.agent == "codex"),
            )
            if range_warnings:
                out_complete = False
                out_warnings.extend(range_warnings)

            source_entry: dict[str, Any] = {
                "source": {
                    "agent": sf.agent,
                    "session_id": sf.session_id,
                    "path": str(sf.path),
                    "parent": sf.parent_id,
                    "role": plan.role,
                },
                "exported": str(final_out_path),
                "bytes": byte_count,
                "records": record_count,
                "sha256": hasher.hexdigest(),
                "attachments": attachments_meta,
            }
            if ordinal_start is not None:
                source_entry["ordinal_start"] = ordinal_start
                source_entry["ordinal_end"] = ordinal_end
            if plan.end_ordinal_exclusive is not None:
                source_entry["superseded_from_ordinal"] = plan.end_ordinal_exclusive
            if plan.end_byte_offset is not None:
                source_entry["end_byte_offset"] = plan.end_byte_offset
            if plan.inherited_ranges:
                source_entry["inherited_ranges"] = plan.inherited_ranges
            if projection is not None:
                source_entry["verification"] = projection.verification
                source_entry["effective_line_ranges"] = (
                    projection.effective_line_ranges
                    if projection.effective_lines is not None
                    else session_projection.coalesce_line_ranges(non_empty_lines)
                )
                if projection.superseded_records > 0:
                    source_entry["superseded_records"] = projection.superseded_records
                if projection.unknown_records > 0:
                    source_entry["unknown_records"] = projection.unknown_records
            manifest_sources.append(source_entry)

        manifest = {
            "version": 1,
            "session_id": session_id,
            "include_children": include_children,
            "complete": out_complete,
            "warnings": out_warnings,
            "sources": manifest_sources,
        }
        (tmp_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        if output_dir.exists():
            raise FileExistsError(f"output directory already exists: {output_dir}")
        tmp_dir.replace(output_dir)
        return manifest
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


_NON_TEXT_BLOCK_TYPES = frozenset(
    {
        "thinking",
        "redacted_thinking",
        "think",
        "reasoning",
        "toolCall",
        "tool_call",
        "tool-call",
        "tool_use",
        "server_tool_use",
        "toolResult",
        "tool_result",
        "tool-result",
        "web_search_tool_result",
    }
)
_READER_MANAGED_FILE_RE = re.compile(
    r"^[a-z0-9_]+-[A-Za-z0-9_]+-(?:last|session)-[0-9a-f]{8}\.md$"
)
_READER_LIVE_SLOT_NAMES: dict[str, str] = {
    "last": "aipane-last.md",
    "session": "aipane-session.md",
}
_READER_LIVE_SLOT_SET = frozenset(_READER_LIVE_SLOT_NAMES.values())
_READER_PINS_SUBDIR = "pins"
_READER_FILE_MODE = 0o644

_READER_CLAUDE_NOISE_PREFIXES = (
    "<task-notification>",
    "<command-name>",
    "<local-command-stdout>",
    "<local-command-caveat>",
)
_READER_CLAUDE_INTERRUPTED_TEXTS = frozenset(
    {
        "[Request interrupted by user]",
        "[Request interrupted by user for tool use]",
    }
)
_READER_CLAUDE_COMMAND_MSG_RE = re.compile(
    r"^\s*<command-message>\s*(.*?)\s*</command-message>\s*"
    r"<command-name>\s*(.*?)\s*</command-name>\s*"
    r"(?:<command-args>\s*(.*?)\s*</command-args>\s*)?$",
    re.S,
)
_READER_CODEX_NOISE_PREFIXES = (
    "<skill>",
    "<codex_internal_context",
    "<hook_prompt",
)
_READER_CODEX_IMAGE_WRAPPER_RE = re.compile(r"^\s*(?:<image\b[^>]*>|</image>)\s*$")
_READER_CODEX_QUESTION_REPLY_RE = re.compile(
    r"<send_user_message_question_reply>(.*)</send_user_message_question_reply>", re.S
)
_READER_KIMI_SYSTEM_BLOCK_RE = re.compile(r"<system>.*?</system>", re.S)
_READER_PI_LEADING_SKILL_RE = re.compile(r"^\s*<skill\b([^>]*)>.*?</skill>\s*", re.S)
_READER_SKILL_NAME_ATTR_RE = re.compile(r'(?:^|\s)name\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')

_READER_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_READER_HTML_COMMENT_OPEN_RE = re.compile(r"^ {0,3}<!--")
_READER_HTML_TYPE1_OPEN_RE = re.compile(
    r"^ {0,3}<(pre|script|style|textarea)(?:[ \t>]|$)", re.I
)
_READER_DETAILS_TAG_RE = re.compile(r"(?i)<(/?details)(?=\s|>|/|$)")
_READER_ATX_HEADING_RE = re.compile(r"^( {0,3})(#{1,6})(?=[ \t]|$)(.*)$")
_READER_ATX_CLOSING_HASHES_RE = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_READER_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_READER_THEMATIC_BREAK_RE = re.compile(
    r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$"
)
_READER_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)")
_READER_HTML_BLOCK_START_RE = re.compile(r"^ {0,3}</?[A-Za-z]")
_READER_BLOCKQUOTE_RE = re.compile(r"^ {0,3}>")
_READER_LINK_REF_DEF_RE = re.compile(r"^ {0,3}\[[^\]]+\]:")
_READER_GFM_TABLE_DELIM_RE = re.compile(
    r"^ {0,3}(?:\|[ \t]*:?-{1,}:?[ \t]*\|[ \t]*|\|?[ \t]*:?-{1,}:?[ \t]*(?:\|[ \t]*:?-{1,}:?[ \t]*)+\|?[ \t]*)$"
)
_READER_PIPE_LINE_RE = re.compile(r"^ {0,3}\|")
_READER_INDENTED_CODE_RE = re.compile(r"^(?: {4,}|\t)")

_READER_AGENT_HEADING_LABELS: dict[str, str] = {
    "claude": "Claude",
    "codex": "Codex",
    "antigravity": "AGY",
    "agy": "AGY",
    "dsh": "DSH",
    "grok": "Grok",
    "kimi": "Kimi",
    "mcode": "MiniMax",
    "minimax": "MiniMax",
    "pi": "Pi",
}

_READER_TOPIC_MEDIA_PREFIX_RE = re.compile(
    r"^(?:\[(?:Image|Attachment)(?:\s*#\d+)?\][ \t]*)+", re.I
)
_READER_TOPIC_BLOCKQUOTE_PREFIX_RE = re.compile(r"^(?:>[ \t]*)+")
_READER_TOPIC_LIST_PREFIX_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])[ \t]+")
_READER_TOPIC_CHECKBOX_PREFIX_RE = re.compile(r"^\[[ xX]\][ \t]+")
_READER_TOPIC_ATX_PREFIX_RE = re.compile(r"^#{1,6}(?:[ \t]+|$)")
_READER_TOPIC_IMG_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_READER_TOPIC_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_READER_TOPIC_HTML_TAG_RE = re.compile(
    r"</?(?:a|b|i|u|s|em|strong|code|span|div|p|br|hr|details|summary|pre|script|style|textarea|img|sub|sup|mark|kbd|del|ins|small|h[1-6])\b[^>]*>",
    re.I,
)
_READER_TOPIC_STRIP_CHARS_RE = re.compile(r"(?:\*\*|__|~~|[`*<>#\[\]])")
_READER_TOPIC_DANGLING_PUNCT = " \t：:，,、;；([{\"'“‘"


def _reader_media_placeholder(
    content: Any,
    *,
    image_types: frozenset[str],
    attachment_types: frozenset[str],
) -> str:
    """Return '*(image)*', '*(attachment)*', or '' for non-text media blocks."""
    items: Sequence[Any]
    if isinstance(content, dict):
        items = (content,)
    elif isinstance(content, list):
        items = content
    else:
        return ""
    saw_image = False
    saw_other = False
    for block in items:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in image_types:
            saw_image = True
        elif btype in attachment_types:
            saw_other = True
    if saw_other:
        return "*(attachment)*"
    if saw_image:
        return "*(image)*"
    return ""


def _extract_kimi_reader_user_content(content: Any) -> str | None:
    placeholder = _reader_media_placeholder(
        content,
        image_types=frozenset({"image_url", "image"}),
        attachment_types=frozenset({"file", "document"}),
    )
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                cleaned = _READER_KIMI_SYSTEM_BLOCK_RE.sub("", item)
                if cleaned.strip():
                    parts.append(cleaned)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("content")
                if isinstance(t, str):
                    cleaned = _READER_KIMI_SYSTEM_BLOCK_RE.sub("", t)
                    if cleaned.strip():
                        parts.append(cleaned)
        txt = "\n".join(parts)
    else:
        txt = _READER_KIMI_SYSTEM_BLOCK_RE.sub("", extract_text_from_content(content))
    if txt.strip():
        if is_noise_user_text(txt):
            return None
        return txt.strip()
    return placeholder or None


def _format_codex_reader_prompt(text: str) -> str:
    """Mirror Codex's quoted questions without exposing the reply envelope or tool IDs."""
    match = _READER_CODEX_QUESTION_REPLY_RE.fullmatch(text)
    if not match:
        return text
    try:
        replies = json.loads(match.group(1))
    except (ValueError, RecursionError):
        return text
    if not isinstance(replies, list) or not replies:
        return text

    # Preserve the whole message if any item has an unfamiliar shape.
    blocks: list[str] = []
    for reply in replies:
        if not isinstance(reply, dict):
            return text
        question = reply.get("question")
        answer = reply.get("answer")
        if not isinstance(question, str) or not isinstance(answer, str):
            return text
        question, answer = question.strip(), answer.strip()
        if question:
            blocks.append("\n".join(f"> {line}" if line else ">" for line in question.splitlines()))
        if answer:
            blocks.append(_close_unclosed_markdown_blocks(answer))
    return "\n\n".join(blocks) or text


def _extract_reader_user_info(agent: str, rec: dict[str, Any]) -> tuple[str, bool] | None:
    """Extract normalized user prompt text for reader views (`for_reader=True`).

    Returns `(text, False)` for a genuine non-empty prompt or media placeholder,
    `("", True)` for a genuine empty user-turn boundary, or `None` when the
    record is not a genuine user prompt or is filtered reader noise.
    """
    if agent == "claude":
        if (
            rec.get("type") != "user"
            or rec.get("isMeta")
            or rec.get("isSidechain")
            or rec.get("isCompactSummary")
        ):
            return None
        origin = rec.get("origin")
        origin_kind = origin.get("kind") if isinstance(origin, dict) else None
        if isinstance(origin, dict) and origin_kind not in (None, "human"):
            return None
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return None
        content = msg.get("content")
        if isinstance(content, dict) and content.get("type") == "tool_result":
            return None
        if isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            return None
        txt = _extract_claude_user_text(content)
        if txt.strip():
            if is_noise_user_text(txt):
                return None
            stripped = txt.strip()
            lstripped = txt.lstrip()
            if origin_kind != "human" and (
                lstripped.startswith(_READER_CLAUDE_NOISE_PREFIXES)
                or stripped in _READER_CLAUDE_INTERRUPTED_TEXTS
            ):
                return None
            if lstripped.startswith("<command-message>"):
                m = _READER_CLAUDE_COMMAND_MSG_RE.match(txt)
                if m:
                    cmd_name = m.group(2).strip()
                    cmd_args = (m.group(3) or "").strip()
                    if cmd_name:
                        stripped = f"{cmd_name} {cmd_args}".strip()
            return (stripped, False)
        placeholder = _reader_media_placeholder(
            content,
            image_types=frozenset({"image"}),
            attachment_types=frozenset({"document", "file"}),
        )
        if placeholder:
            return (placeholder, False)
        if origin_kind == "human" or (isinstance(content, str) and content == ""):
            return ("", True)
        return None

    if agent == "codex":
        if rec.get("type") != "response_item":
            return None
        p = rec.get("payload")
        if not isinstance(p, dict) or p.get("type") != "message" or p.get("role") != "user":
            return None
        content = p.get("content")
        placeholder = _reader_media_placeholder(
            content,
            image_types=frozenset({"input_image", "image"}),
            attachment_types=frozenset({"input_file"}),
        )
        if placeholder and isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    bt = block.get("text") or block.get("content")
                    if isinstance(bt, str):
                        if block.get("type") == "input_text" and _READER_CODEX_IMAGE_WRAPPER_RE.match(bt):
                            continue
                        parts.append(bt)
            txt = "\n".join(parts)
        else:
            txt = extract_text_from_content(content)
        if txt.strip():
            if is_noise_user_text(txt) or txt.lstrip().startswith(_READER_CODEX_NOISE_PREFIXES):
                return None
            return (_format_codex_reader_prompt(txt.strip()), False)
        if placeholder:
            return (placeholder, False)
        return None

    if agent == "antigravity":
        if rec.get("type") != "USER_INPUT":
            return None
        src = rec.get("source")
        if src is not None and src != "USER_EXPLICIT":
            return None
        txt = str(rec.get("content") or "")
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", txt, re.S)
        if m:
            txt = m.group(1)
        if txt.strip():
            if is_noise_user_text(txt):
                return None
            return (txt.strip(), False)
        media = rec.get("media")
        if isinstance(media, list) and media:
            if all(
                isinstance(it, dict)
                and isinstance(it.get("mime_type"), str)
                and it["mime_type"].strip().lower().startswith("image/")
                for it in media
            ):
                return ("*(image)*", False)
            return ("*(attachment)*", False)
        if media:
            return ("*(attachment)*", False)
        return None

    if agent == "pi":
        if rec.get("type") != "message":
            return None
        msg = rec.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return None
        content = msg.get("content")
        txt = extract_text_from_content(content)
        if txt.strip():
            m = _READER_PI_LEADING_SKILL_RE.match(txt)
            if m:
                attrs = m.group(1) or ""
                nm = _READER_SKILL_NAME_ATTR_RE.search(attrs)
                raw_name = (nm.group(1) if nm.group(1) is not None else nm.group(2)) if nm else ""
                skill_name = raw_name.strip()
                trailing = txt[m.end() :].strip()
                if skill_name:
                    prefix = skill_name if skill_name.startswith("/") else f"/{skill_name}"
                    txt = f"{prefix}\n\n{trailing}" if trailing else prefix
                else:
                    txt = trailing
            if txt.strip():
                if is_noise_user_text(txt):
                    return None
                return (txt.strip(), False)
        placeholder = _reader_media_placeholder(
            content,
            image_types=frozenset({"image", "input_image", "image_url"}),
            attachment_types=frozenset({"file", "document"}),
        )
        if placeholder:
            return (placeholder, False)
        return None

    if agent == "dsh":
        if rec.get("type") != "user/message":
            return None
        data = rec.get("data")
        if not isinstance(data, dict):
            return None
        src = data.get("source")
        if not (isinstance(src, dict) and src.get("kind") == "user"):
            return None
        content = data.get("content")
        txt = extract_text_from_content(content)
        if txt.strip():
            if is_noise_user_text(txt):
                return None
            return (txt.strip(), False)
        placeholder = _reader_media_placeholder(
            content,
            image_types=frozenset({"image", "input_image", "image_url"}),
            attachment_types=frozenset({"file", "document"}),
        )
        if placeholder:
            return (placeholder, False)
        return None

    if agent == "kimi":
        t = rec.get("type")
        if t == "context.append_message":
            msg = rec.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "user":
                return None
            origin = msg.get("origin") if msg.get("origin") is not None else rec.get("origin")
            if origin is not None and not (isinstance(origin, dict) and origin.get("kind") == "user"):
                return None
            cleaned = _extract_kimi_reader_user_content(msg.get("content"))
            return (cleaned, False) if cleaned else None
        if t == "turn.prompt":
            origin = rec.get("origin")
            if origin is not None and not (isinstance(origin, dict) and origin.get("kind") == "user"):
                return None
            cleaned = _extract_kimi_reader_user_content(rec.get("input"))
            return (cleaned, False) if cleaned else None
        if rec.get("role") == "user":
            origin = rec.get("origin")
            if origin is not None and not (isinstance(origin, dict) and origin.get("kind") == "user"):
                return None
            cleaned = _extract_kimi_reader_user_content(rec.get("content"))
            return (cleaned, False) if cleaned else None
        return None

    if agent == "mcode":
        msg = rec.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return None
        txt = _extract_mcode_user_text(msg)
        if txt.strip():
            if is_noise_user_text(txt):
                return None
            return (txt.strip(), False)
        placeholder = _reader_media_placeholder(
            msg.get("content"),
            image_types=frozenset({"image", "input_image", "image_url"}),
            attachment_types=frozenset({"document", "file", "input_file"}),
        )
        if placeholder:
            return (placeholder, False)
        return None

    return None


@dataclass(frozen=True)
class _MdHeading:
    kind: str  # "atx" | "setext"
    start_line: int
    end_line: int
    level: int
    prefix: str
    rest: str


@dataclass
class _SessionTurn:
    turn_number: int
    user_text: str = ""
    user_ts: str = ""
    pre_agent_folded: list[str] = field(default_factory=list)
    assistant_items: list[tuple[str, Any]] = field(default_factory=list)


def _format_agent_heading_label(item: Any) -> str:
    """Return concise harness-only heading label for the agent (never model names)."""
    agent_raw = str(getattr(item, "agent", "") or "").strip().lower()
    if agent_raw in _READER_AGENT_HEADING_LABELS:
        return _READER_AGENT_HEADING_LABELS[agent_raw]
    alias_raw = str(getattr(item, "agent_alias", "") or "").strip().lower()
    if alias_raw in _READER_AGENT_HEADING_LABELS:
        return _READER_AGENT_HEADING_LABELS[alias_raw]
    tag = str(getattr(item, "agent_alias", "") or getattr(item, "agent", "") or "").strip()
    if not tag:
        return "Assistant"
    return tag.title()


def _scan_markdown_blocks(
    text: str,
) -> tuple[list[str], list[_MdHeading], list[int | None], list[bool], str | None]:
    """Scan CommonMark top-level (`^ {0,3}`) blocks, headings, escape spans, and unclosed EOF state."""
    if not text:
        return [], [], [], [], None
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    headings: list[_MdHeading] = []
    escape_from: list[int | None] = []
    protected: list[bool] = []
    fence_char: str | None = None
    fence_len = 0
    in_html_comment = False
    html_type1_tag: str | None = None
    para_buf: list[int] = []
    in_list = False
    in_blockquote = False
    in_table = False

    for idx, line in enumerate(lines):
        if fence_char is not None:
            stripped = line.rstrip(" \t")
            lead = len(stripped) - len(stripped.lstrip(" "))
            rest = stripped[lead:]
            if lead <= 3 and len(rest) >= fence_len and set(rest) == {fence_char}:
                fence_char = None
                fence_len = 0
            escape_from.append(None)
            protected.append(True)
            continue

        if in_html_comment:
            close_idx = line.find("-->")
            if close_idx != -1:
                in_html_comment = False
                escape_from.append(close_idx + 3)
            else:
                escape_from.append(None)
            protected.append(True)
            continue

        if html_type1_tag is not None:
            if re.search(rf"</{html_type1_tag}[ \t]*>", line, re.I):
                html_type1_tag = None
            escape_from.append(0)
            protected.append(True)
            continue

        if not line.strip():
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            escape_from.append(0)
            protected.append(False)
            continue

        fm = _READER_FENCE_OPEN_RE.match(line)
        if fm:
            marker, info = fm.group(1), fm.group(2)
            if marker[0] == "~" or "`" not in info:
                fence_char = marker[0]
                fence_len = len(marker)
                para_buf.clear()
                in_list = False
                in_blockquote = False
                in_table = False
                escape_from.append(None)
                protected.append(True)
                continue

        cm = _READER_HTML_COMMENT_OPEN_RE.match(line)
        if cm:
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            close_idx = line.find("-->", cm.end())
            if close_idx == -1:
                in_html_comment = True
                escape_from.append(None)
            else:
                escape_from.append(close_idx + 3)
            protected.append(True)
            continue

        t1 = _READER_HTML_TYPE1_OPEN_RE.match(line)
        if t1:
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            tag_name = t1.group(1).lower()
            if not re.search(rf"</{tag_name}[ \t]*>", line[t1.end() :], re.I):
                html_type1_tag = tag_name
            escape_from.append(0)
            protected.append(True)
            continue

        if para_buf:
            sm = _READER_SETEXT_UNDERLINE_RE.match(line)
            if sm:
                lvl = 1 if sm.group(1)[0] == "=" else 2
                joined = " ".join(lines[k].strip() for k in para_buf)
                headings.append(
                    _MdHeading(
                        kind="setext",
                        start_line=para_buf[0],
                        end_line=idx,
                        level=lvl,
                        prefix="",
                        rest=joined,
                    )
                )
                para_buf.clear()
                in_list = False
                in_blockquote = False
                in_table = False
                escape_from.append(0)
                protected.append(False)
                continue

        am = _READER_ATX_HEADING_RE.match(line)
        if am:
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            headings.append(
                _MdHeading(
                    kind="atx",
                    start_line=idx,
                    end_line=idx,
                    level=len(am.group(2)),
                    prefix=am.group(1),
                    rest=am.group(3),
                )
            )
            escape_from.append(0)
            protected.append(False)
            continue

        if _READER_THEMATIC_BREAK_RE.match(line):
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            escape_from.append(0)
            protected.append(False)
            continue

        if _READER_BLOCKQUOTE_RE.match(line):
            para_buf.clear()
            in_list = False
            in_blockquote = True
            in_table = False
            escape_from.append(0)
            protected.append(False)
            continue

        if _READER_LIST_ITEM_RE.match(line):
            para_buf.clear()
            in_list = True
            in_blockquote = False
            in_table = False
            escape_from.append(0)
            protected.append(False)
            continue

        if _READER_HTML_BLOCK_START_RE.match(line):
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            escape_from.append(0)
            protected.append(False)
            continue

        if _READER_LINK_REF_DEF_RE.match(line):
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = False
            escape_from.append(0)
            protected.append(False)
            continue

        if _READER_GFM_TABLE_DELIM_RE.match(line) or _READER_PIPE_LINE_RE.match(line):
            para_buf.clear()
            in_list = False
            in_blockquote = False
            in_table = True
            escape_from.append(0)
            protected.append(False)
            continue

        if not para_buf and _READER_INDENTED_CODE_RE.match(line):
            escape_from.append(0)
            protected.append(False)
            continue

        if in_list or in_blockquote:
            escape_from.append(0)
            protected.append(False)
            continue

        if in_table:
            if "|" in line:
                escape_from.append(0)
                protected.append(False)
                continue
            in_table = False

        para_buf.append(idx)
        escape_from.append(0)
        protected.append(False)

    eof_close: str | None = None
    if fence_char is not None:
        eof_close = fence_char * fence_len
    elif in_html_comment:
        eof_close = "-->"
    elif html_type1_tag is not None:
        eof_close = f"</{html_type1_tag}>"

    return lines, headings, escape_from, protected, eof_close


def _close_unclosed_markdown_blocks(text: str) -> str:
    """Normalize line endings and auto-close any unclosed fence, HTML comment, or Type-1 HTML block."""
    if not text:
        return ""
    lines, _, _, _, eof_close = _scan_markdown_blocks(text)
    if eof_close is not None:
        lines.append(eof_close)
    return "\n".join(lines)


def _apply_heading_level_map(
    lines: list[str],
    headings: Sequence[_MdHeading],
    level_map: Mapping[int, int],
    eof_close: str | None,
) -> str:
    if not lines:
        return ""
    by_start = {h.start_line: h for h in headings}
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        h = by_start.get(i)
        if h is not None and h.level in level_map:
            mapped = level_map[h.level]
            if h.kind == "atx":
                out.append(f"{h.prefix}{'#' * mapped}{h.rest}")
                i += 1
            else:
                out.append(f"{'#' * mapped} {h.rest}")
                i = h.end_line + 1
            continue
        out.append(lines[i])
        i += 1
    if eof_close is not None:
        out.append(eof_close)
    return "\n".join(out)


def _rebase_markdown_headings(text: str, target_base: int) -> str:
    """Rebase top-level headings via rank-compression starting at `target_base` and close unclosed EOF blocks."""
    if not text:
        return ""
    lines, headings, _, _, eof_close = _scan_markdown_blocks(text)
    distinct = sorted({h.level for h in headings})
    level_map = {lvl: min(6, target_base + idx) for idx, lvl in enumerate(distinct)}
    return _apply_heading_level_map(lines, headings, level_map, eof_close)


def _neutralize_folded_markdown(text: str) -> str:
    """Neutralize top-level headings, escape <details> outside fences/comments, and close unclosed EOF blocks."""
    if not text:
        return ""
    lines, headings, escape_from, _, eof_close = _scan_markdown_blocks(text)
    by_start = {h.start_line: h for h in headings}
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        h = by_start.get(i)
        if h is not None:
            if h.kind == "atx":
                raw_title = h.rest.strip()
                title = _READER_ATX_CLOSING_HASHES_RE.sub("", raw_title).strip()
                i += 1
            else:
                title = h.rest.strip()
                i = h.end_line + 1
            title = _READER_DETAILS_TAG_RE.sub(r"&lt;\1", title)
            if not title:
                out.append("")
            elif "**" in title:
                out.append(title)
            else:
                out.append(f"**{title}**")
            continue
        line = lines[i]
        ef = escape_from[i]
        if ef is None:
            out.append(line)
        elif ef == 0:
            out.append(_READER_DETAILS_TAG_RE.sub(r"&lt;\1", line))
        else:
            out.append(line[:ef] + _READER_DETAILS_TAG_RE.sub(r"&lt;\1", line[ef:]))
        i += 1
    if eof_close is not None:
        out.append(eof_close)
    return "\n".join(out)


def _char_display_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _text_display_width(text: str) -> int:
    return sum(_char_display_width(ch) for ch in text)


def _sanitize_topic_line(line: str) -> str:
    s = (line or "").strip()
    if not s:
        return ""
    while True:
        prev = s
        s = _READER_TOPIC_MEDIA_PREFIX_RE.sub("", s).strip()
        s = _READER_TOPIC_BLOCKQUOTE_PREFIX_RE.sub("", s).strip()
        s = _READER_TOPIC_LIST_PREFIX_RE.sub("", s).strip()
        s = _READER_TOPIC_CHECKBOX_PREFIX_RE.sub("", s).strip()
        if _READER_TOPIC_ATX_PREFIX_RE.match(s):
            s = _READER_TOPIC_ATX_PREFIX_RE.sub("", s, count=1).strip()
            s = _READER_ATX_CLOSING_HASHES_RE.sub("", s).strip()
        if s == prev:
            break
    if not s:
        return ""
    s = _READER_TOPIC_IMG_RE.sub(r"\1", s)
    s = _READER_TOPIC_LINK_RE.sub(r"\1", s)
    s = _READER_TOPIC_HTML_TAG_RE.sub("", s)
    s = _READER_TOPIC_STRIP_CHARS_RE.sub("", s)
    return " ".join(s.split())


def _truncate_topic(text: str, max_cols: int) -> str:
    s = " ".join((text or "").split())
    if not s or max_cols <= 0:
        return ""
    if _text_display_width(s) <= max_cols:
        return s

    w = 0
    for idx, ch in enumerate(s):
        w += _char_display_width(ch)
        if w > max_cols:
            break
        if w >= 10:
            if ch in "。？！":
                return s[: idx + 1].rstrip()
            if ch in ".?!" and (idx + 1 == len(s) or s[idx + 1].isspace()):
                return s[: idx + 1].rstrip()

    budget = max(1, max_cols - 1)
    w = 0
    cut = 0
    for idx, ch in enumerate(s):
        cw = _char_display_width(ch)
        if w + cw > budget:
            break
        w += cw
        cut = idx + 1

    prefix = s[:cut]
    if (
        cut < len(s)
        and prefix
        and not prefix[-1].isspace()
        and not s[cut].isspace()
        and _char_display_width(prefix[-1]) == 1
        and _char_display_width(s[cut]) == 1
    ):
        sp = prefix.rfind(" ")
        if sp > 0 and _text_display_width(prefix[:sp]) >= max(6, max_cols // 2):
            prefix = prefix[:sp]

    trimmed = prefix.rstrip(_READER_TOPIC_DANGLING_PUNCT)
    if not trimmed:
        trimmed = prefix.rstrip()
    return f"{trimmed}…" if trimmed else ""


def _extract_turn_topic(user_text: str, assistant_text: str, *, max_cols: int) -> str:
    """Derive a concise, heading-safe topic string bounded by display width `max_cols`."""
    user_stripped = (user_text or "").strip()
    media_fallback = ""
    if user_stripped == "*(image)*":
        media_fallback = "Image"
    elif user_stripped == "*(attachment)*":
        media_fallback = "Attachment"
    elif user_stripped:
        lines, _, _, protected, _ = _scan_markdown_blocks(user_stripped)
        for idx, line in enumerate(lines):
            if protected[idx] or not line.strip():
                continue
            if (
                _READER_THEMATIC_BREAK_RE.match(line)
                or _READER_SETEXT_UNDERLINE_RE.match(line)
                or _READER_GFM_TABLE_DELIM_RE.match(line)
                or _READER_LINK_REF_DEF_RE.match(line)
            ):
                continue
            cleaned = _sanitize_topic_line(line)
            if cleaned:
                return _truncate_topic(cleaned, max_cols)

    asst_stripped = (assistant_text or "").strip()
    if asst_stripped:
        lines, headings, _, protected, _ = _scan_markdown_blocks(asst_stripped)
        for h in headings:
            raw_h = (
                _READER_ATX_CLOSING_HASHES_RE.sub("", h.rest.strip()).strip()
                if h.kind == "atx"
                else h.rest.strip()
            )
            cleaned = _sanitize_topic_line(raw_h)
            if cleaned:
                return _truncate_topic(cleaned, max_cols)
        for idx, line in enumerate(lines):
            if protected[idx] or not line.strip():
                continue
            if (
                _READER_THEMATIC_BREAK_RE.match(line)
                or _READER_SETEXT_UNDERLINE_RE.match(line)
                or _READER_GFM_TABLE_DELIM_RE.match(line)
                or _READER_LINK_REF_DEF_RE.match(line)
            ):
                continue
            cleaned = _sanitize_topic_line(line)
            if cleaned:
                return _truncate_topic(cleaned, max_cols)

    return media_fallback


def _join_text_blocks(parts: Sequence[str], *, strip: bool = True) -> str:
    """Join discrete text blocks without duplicating existing newline boundaries."""
    out = ""
    for raw in parts:
        if not raw or not raw.strip():
            continue
        if not out:
            out = raw
        elif out.endswith("\n") or raw.startswith("\n"):
            out = out + raw
        else:
            out = out + "\n\n" + raw
    return out.strip() if strip else out


def _extract_claude_user_text(content: Any) -> str:
    """Extract genuine user text from a Claude user message, skipping tool_result blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "tool_result":
            return ""
        t = content.get("text")
        return t if isinstance(t, str) else ""
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return ""
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif (
                isinstance(item, dict)
                and item.get("type") in (None, "text", "input_text")
                and isinstance(item.get("text"), str)
            ):
                parts.append(item["text"])
        return _join_text_blocks(parts)
    return ""


def _extract_claude_assistant_text(content: Any) -> str:
    """Extract assistant reply text from a Claude message, skipping thinking/tool_use."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") in (None, "text") and isinstance(content.get("text"), str):
            return content["text"]
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif (
                isinstance(item, dict)
                and item.get("type") in (None, "text")
                and isinstance(item.get("text"), str)
            ):
                parts.append(item["text"])
        return _join_text_blocks(parts)
    return ""


def _extract_non_thinking_text(content: Any) -> str:
    """Extract text blocks while skipping thinking and tool blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") in _NON_TEXT_BLOCK_TYPES:
            return ""
        t = content.get("text") or content.get("content")
        return t if isinstance(t, str) else ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in _NON_TEXT_BLOCK_TYPES:
                    continue
                t = item.get("text") or item.get("content")
                if isinstance(t, str):
                    parts.append(t)
        return _join_text_blocks(parts)
    return ""


def _extract_record_timestamp(agent: str, rec: dict[str, Any]) -> str:
    ts: Any = rec.get("timestamp") or rec.get("created_at") or rec.get("time") or ""
    if not ts and agent in ("mcode", "pi"):
        msg = rec.get("message")
        if isinstance(msg, dict):
            ts = msg.get("timestamp") or ""
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        sec = ts / 1000.0 if ts > 1e12 else float(ts)
        return iso_local(sec)
    if isinstance(ts, str):
        return ts.strip()
    return ""


def _parse_timestamp_local(ts: Any) -> dt.datetime | None:
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        sec = ts / 1000.0 if ts > 1e12 else float(ts)
        try:
            return dt.datetime.fromtimestamp(sec).astimezone()
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(ts, str):
        s = ts.strip()
        if not s:
            return None
        try:
            num = float(s)
            sec = num / 1000.0 if num > 1e12 else num
            return dt.datetime.fromtimestamp(sec).astimezone()
        except (OSError, OverflowError, ValueError):
            pass
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(s)
        except ValueError:
            return None
        return parsed.astimezone()
    return None


def _format_local_datetime(ts: Any, fallback_mtime: float | None = None) -> str:
    parsed = _parse_timestamp_local(ts)
    if parsed is None and fallback_mtime is not None:
        parsed = _parse_timestamp_local(fallback_mtime)
    if parsed is None:
        return ""
    return parsed.strftime("%Y-%m-%d %H:%M")


def _format_local_hhmm(ts: Any) -> str:
    parsed = _parse_timestamp_local(ts)
    if parsed is None:
        return ""
    return parsed.strftime("%H:%M")


def _parse_timeline_events_with_stats(
    agent: str,
    path: Path,
    full: bool = False,
    *,
    max_ordinal_exclusive: int | None = None,
    max_byte_offset_exclusive: int | None = None,
    extra_ranges: list[dict[str, Any]] | None = None,
    validation_ranges: list[tuple[int | None, int | None, bool]] | None = None,
    expected_sid: str | None = None,
    require_header: bool = False,
    expected_inode: tuple[int, int] | None = None,
    for_reader: bool = False,
    projection: session_projection.LineProjection | None = None,
    include_superseded: bool = False,
) -> tuple[list[dict[str, Any]], int, int, int, list[str]]:
    events: list[dict[str, Any]] = []
    total_records = 0
    superseded_records = 0
    malformed_lines = 0
    parse_warnings: list[str] = list(projection.warnings) if (projection is not None and projection.warnings) else []
    last_claude_mid: str | None = None
    last_claude_state: tuple[bool, bool] | None = None
    grok_chunk_open = False
    grok_user_is_placeholder = False
    last_grok_state: tuple[bool, bool] | None = None
    last_kimi_part_open = False
    last_kimi_turn_id: str | None = None
    last_kimi_prompt_text: str | None = None
    last_kimi_state: tuple[bool, bool] | None = None
    seen_dsh_call_ids: set[str] = set()

    def _reset_merge_state() -> None:
        nonlocal last_claude_mid, last_claude_state
        nonlocal grok_chunk_open, grok_user_is_placeholder, last_grok_state
        nonlocal last_kimi_part_open, last_kimi_turn_id, last_kimi_prompt_text, last_kimi_state
        last_claude_mid = None
        last_claude_state = None
        grok_chunk_open = False
        grok_user_is_placeholder = False
        last_grok_state = None
        last_kimi_part_open = False
        last_kimi_turn_id = None
        last_kimi_prompt_text = None
        last_kimi_state = None

    def fmt(text: str) -> str:
        return text.strip() if full else clean_preview(text, 300)

    cur_inode = _inode_pair(path)
    inode_changed = (
        expected_inode is not None and cur_inode is not None and cur_inode != expected_inode
    )
    strict_header = bool(
        (require_header or inode_changed) and agent in ("codex", "pi") and expected_sid
    )

    all_ranges: list[tuple[int | None, int | None]] = [
        (max_ordinal_exclusive, max_byte_offset_exclusive),
        *(
            (r.get("end_ordinal_exclusive"), r.get("end_byte_offset"))
            for r in (extra_ranges or [])
        ),
    ]
    filter_byte_bounds = sorted({eb for _, eb in all_ranges if eb is not None})
    if validation_ranges is None:
        val_ranges: list[tuple[int | None, int | None, bool]] = [
            (max_ordinal_exclusive, max_byte_offset_exclusive, False),
            *(
                (r.get("end_ordinal_exclusive"), r.get("end_byte_offset"), True)
                for r in (extra_ranges or [])
            ),
        ]
    else:
        val_ranges = validation_ranges
    range_checks = _build_range_checks(val_ranges)
    needs_ord_after_filter = agent == "codex" and any(
        chk.is_explicit and chk.end_ord is not None for chk in range_checks
    )

    byte_offset = 0
    checked_header = False
    for idx, raw_bytes in enumerate(iter_raw_bytes_lines(path), 1):
        line_start = byte_offset
        byte_offset += len(raw_bytes)
        line = raw_bytes.decode("utf-8", errors="replace").strip()
        if not line:
            _observe_range_checks(
                range_checks, line_start, byte_offset, None, is_codex=(agent == "codex")
            )
            continue
        total_records += 1

        if (
            not include_superseded
            and checked_header
            and all(eb is not None for _, eb in all_ranges)
            and filter_byte_bounds
            and line_start >= filter_byte_bounds[-1]
        ):
            ord_after: int | None = None
            if needs_ord_after_filter and (b'"ordinal"' in raw_bytes or b"\\u" in raw_bytes):
                try:
                    rec_after = json.loads(line)
                    if isinstance(rec_after, dict):
                        ro = rec_after.get("ordinal")
                        if isinstance(ro, int) and not isinstance(ro, bool):
                            ord_after = ro
                except Exception:
                    pass
            _observe_range_checks(
                range_checks, line_start, byte_offset, ord_after, is_codex=(agent == "codex")
            )
            superseded_records += 1
            continue

        try:
            rec = json.loads(line)
        except Exception:
            rec = None
        if not isinstance(rec, dict):
            if not checked_header:
                checked_header = True
                if strict_header:
                    parse_warnings.append(
                        f"source_sid_changed_during_read: skipped {path} "
                        f"(expected {expected_sid}, first record is malformed instead of a session header)"
                    )
                    return [], total_records, superseded_records, malformed_lines, parse_warnings
            _observe_range_checks(
                range_checks, line_start, byte_offset, None, is_codex=(agent == "codex")
            )
            malformed_lines += 1
            continue

        if not checked_header:
            checked_header = True
            conflict = _check_stream_header_sid(agent, rec, expected_sid, strict=strict_header)
            if conflict is not None:
                parse_warnings.append(
                    f"source_sid_changed_during_read: skipped {path} ({conflict})"
                )
                return [], total_records, superseded_records, malformed_lines, parse_warnings

        raw_ord = rec.get("ordinal") if agent == "codex" else None
        ord_v = raw_ord if (isinstance(raw_ord, int) and not isinstance(raw_ord, bool)) else None
        _observe_range_checks(
            range_checks, line_start, byte_offset, ord_v, is_codex=(agent == "codex")
        )
        range_superseded = not any(
            _record_in_range(
                line_start,
                byte_offset,
                ord_v,
                eo,
                eb,
                is_codex=(agent == "codex"),
            )
            for eo, eb in all_ranges
        )
        if range_superseded and not include_superseded:
            superseded_records += 1
            _reset_merge_state()
            continue

        proj_superseded = False
        proj_unverified = False
        if projection is not None and projection.effective_lines is not None:
            if idx in projection.superseded_lines:
                if not include_superseded:
                    superseded_records += 1
                    _reset_merge_state()
                    continue
                proj_superseded = True
            elif idx in projection.unknown_lines or idx not in projection.effective_lines:
                if not include_superseded:
                    _reset_merge_state()
                    continue
                proj_unverified = True

        mark_superseded = include_superseded and (range_superseded or proj_superseded)
        mark_unverified = include_superseded and proj_unverified and not mark_superseded
        cur_state = (mark_superseded, mark_unverified)
        same_last_state = (
            bool(events)
            and bool(events[-1].get("superseded")) == bool(mark_superseded)
            and bool(events[-1].get("unverified")) == bool(mark_unverified)
        )
        ev_start = len(events)

        ts = rec.get("timestamp") or rec.get("created_at") or rec.get("time") or ""
        if isinstance(ts, (int, float)):
            sec = ts / 1000.0 if ts > 1e12 else float(ts)
            ts = iso_local(sec)

        if agent == "codex":
            if rec.get("type") == "response_item":
                p = rec.get("payload")
                if not isinstance(p, dict):
                    continue
                pt = p.get("type")
                if pt == "message" and p.get("role") in ("user", "assistant"):
                    if for_reader and p.get("role") == "user":
                        uinfo = _extract_reader_user_info("codex", rec)
                        if uinfo is not None:
                            utxt, is_boundary = uinfo
                            if utxt:
                                events.append(
                                    {
                                        "line": idx,
                                        "ts": ts,
                                        "kind": "user",
                                        "text": fmt(utxt),
                                    }
                                )
                            elif is_boundary:
                                events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                    else:
                        txt = extract_text_from_content(p.get("content"))
                        if p.get("role") == "user" and is_noise_user_text(txt):
                            continue
                        if txt.strip():
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": p["role"],
                                    "text": fmt(txt),
                                }
                            )
                elif pt in (
                    ("function_call", "custom_tool_call", "web_search_call", "local_shell_call")
                    if for_reader
                    else ("function_call", "custom_tool_call")
                ):
                    events.append(
                        {
                            "line": idx,
                            "ts": ts,
                            "kind": "tool_call",
                            "tool": p.get("name") or pt,
                        }
                    )

        elif agent == "antigravity":
            t = rec.get("type")
            if t == "USER_INPUT":
                if for_reader:
                    uinfo = _extract_reader_user_info("antigravity", rec)
                    if uinfo is not None:
                        utxt, is_boundary = uinfo
                        if utxt:
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "user",
                                    "text": fmt(utxt),
                                }
                            )
                        elif is_boundary:
                            events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                else:
                    txt = str(rec.get("content") or "")
                    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", txt, re.S)
                    if m:
                        txt = m.group(1)
                    if txt.strip():
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "user",
                                "text": fmt(txt),
                            }
                        )
            elif t == "PLANNER_RESPONSE":
                txt = str(rec.get("content") or "")
                tcs = rec.get("tool_calls")
                if txt.strip():
                    events.append(
                        {
                            "line": idx,
                            "ts": ts,
                            "kind": "assistant",
                            "text": fmt(txt),
                        }
                    )
                if isinstance(tcs, list):
                    for tc in tcs:
                        if isinstance(tc, dict):
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "tool_call",
                                    "tool": tc.get("name") or tc.get("tool_name"),
                                }
                            )

        elif agent == "claude":
            t = rec.get("type")
            if t in ("user", "assistant"):
                if last_claude_state is not None and last_claude_state != cur_state:
                    last_claude_mid = None
                last_claude_state = cur_state
            if t == "user" and for_reader:
                uinfo = _extract_reader_user_info("claude", rec)
                if uinfo is not None:
                    utxt, is_boundary = uinfo
                    last_claude_mid = None
                    if utxt:
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "user",
                                "text": fmt(utxt),
                            }
                        )
                    elif is_boundary:
                        events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
            elif t == "user" and not rec.get("isMeta"):
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                txt = extract_text_from_content(msg.get("content"))
                if txt.strip() and not is_noise_user_text(txt):
                    last_claude_mid = None
                    events.append(
                        {
                            "line": idx,
                            "ts": ts,
                            "kind": "user",
                            "text": fmt(txt),
                        }
                    )
            elif t == "assistant":
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content") or []
                txt = (
                    _extract_claude_assistant_text(content)
                    if for_reader
                    else extract_text_from_content(content)
                )
                msg_id = msg.get("id") if isinstance(msg.get("id"), str) else ""
                if txt.strip():
                    if (
                        for_reader
                        and msg_id
                        and last_claude_mid == msg_id
                        and events
                        and events[-1]["kind"] == "assistant"
                        and same_last_state
                    ):
                        events[-1]["text"] = _join_text_blocks([events[-1]["text"], fmt(txt)])
                        if ts:
                            events[-1]["ts"] = ts
                    else:
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "assistant",
                                "text": fmt(txt),
                            }
                        )
                        last_claude_mid = msg_id or None
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            last_claude_mid = None
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "tool_call",
                                    "tool": block.get("name"),
                                }
                            )

        elif agent == "pi":
            if rec.get("type") == "message":
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                if for_reader and not ts:
                    msg_ts = msg.get("timestamp")
                    if isinstance(msg_ts, (int, float)) and not isinstance(msg_ts, bool):
                        sec = msg_ts / 1000.0 if msg_ts > 1e12 else float(msg_ts)
                        ts = iso_local(sec)
                    elif isinstance(msg_ts, str):
                        ts = msg_ts
                role = msg.get("role")
                content = msg.get("content")
                if role == "user":
                    if for_reader:
                        uinfo = _extract_reader_user_info("pi", rec)
                        if uinfo is not None:
                            utxt, is_boundary = uinfo
                            if utxt:
                                events.append(
                                    {
                                        "line": idx,
                                        "ts": ts,
                                        "kind": "user",
                                        "text": fmt(utxt),
                                    }
                                )
                            elif is_boundary:
                                events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                    else:
                        txt = extract_text_from_content(content)
                        if txt.strip() and not is_noise_user_text(txt):
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "user",
                                    "text": fmt(txt),
                                }
                            )
                elif role == "assistant":
                    txt = (
                        _extract_non_thinking_text(content)
                        if for_reader
                        else extract_text_from_content(content)
                    )
                    if txt.strip():
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "assistant",
                                "text": fmt(txt),
                            }
                        )
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "toolCall":
                                events.append(
                                    {
                                        "line": idx,
                                        "ts": ts,
                                        "kind": "tool_call",
                                        "tool": block.get("name"),
                                    }
                                )

        elif agent == "dsh":
            t = rec.get("type")
            data = rec.get("data")
            if not isinstance(data, dict):
                continue
            if t == "user/message":
                if for_reader:
                    uinfo = _extract_reader_user_info("dsh", rec)
                    if uinfo is not None:
                        utxt, is_boundary = uinfo
                        if utxt:
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "user",
                                    "text": fmt(utxt),
                                }
                            )
                        elif is_boundary:
                            events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                else:
                    src = data.get("source")
                    if isinstance(src, dict) and src.get("kind") == "user":
                        txt = extract_text_from_content(data.get("content"))
                        if txt.strip() and not is_noise_user_text(txt):
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "user",
                                    "text": fmt(txt),
                                }
                            )
            elif t == "assistant/message":
                raw_msg = data.get("message")
                msg = raw_msg if isinstance(raw_msg, dict) else data
                content = msg.get("content")
                txt = (
                    _extract_non_thinking_text(content)
                    if for_reader
                    else extract_text_from_content(content)
                )
                if txt.strip():
                    events.append(
                        {
                            "line": idx,
                            "ts": ts,
                            "kind": "assistant",
                            "text": fmt(txt),
                        }
                    )
                if for_reader and isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") in (
                            "tool-call",
                            "tool_call",
                            "toolCall",
                            "tool_use",
                        ):
                            raw_cid = (
                                block.get("id")
                                or block.get("callId")
                                or block.get("toolCallId")
                            )
                            cid = str(raw_cid) if raw_cid not in (None, "") else ""
                            if cid:
                                if cid in seen_dsh_call_ids:
                                    continue
                                seen_dsh_call_ids.add(cid)
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "tool_call",
                                    "tool": block.get("toolName") or block.get("name"),
                                }
                            )
            elif t in ("tool/call", "tool/start"):
                if for_reader:
                    raw_cid = (
                        data.get("callId")
                        or data.get("id")
                        or data.get("toolCallId")
                    )
                    cid = str(raw_cid) if raw_cid not in (None, "") else ""
                    if cid:
                        if cid in seen_dsh_call_ids:
                            continue
                        seen_dsh_call_ids.add(cid)
                events.append(
                    {
                        "line": idx,
                        "ts": ts,
                        "kind": "tool_call",
                        "tool": data.get("name") or data.get("tool"),
                    }
                )

        elif agent == "grok":
            params = rec.get("params")
            upd = params.get("update") if isinstance(params, dict) else None
            if not isinstance(upd, dict):
                continue
            su = upd.get("sessionUpdate")
            if su in ("rewind_marker", "compaction_checkpoint"):
                grok_chunk_open = False
                grok_user_is_placeholder = False
                last_grok_state = None
            elif su in ("user_message_chunk", "agent_message_chunk"):
                if last_grok_state is not None and last_grok_state != cur_state:
                    grok_chunk_open = False
                    grok_user_is_placeholder = False
                kind = "user" if su == "user_message_chunk" else "assistant"
                if for_reader and kind == "user":
                    meta = upd.get("_meta")
                    if isinstance(meta, dict) and (meta.get("hostTurn") or meta.get("hideFromScrollback")):
                        grok_chunk_open = False
                        grok_user_is_placeholder = False
                        continue
                last_grok_state = cur_state
                raw_content = upd.get("content")
                txt = extract_text_from_content(raw_content)
                placeholder = (
                    _reader_media_placeholder(
                        raw_content,
                        image_types=frozenset({"image"}),
                        attachment_types=frozenset({"file", "document"}),
                    )
                    if (for_reader and kind == "user" and not txt.strip())
                    else ""
                )
                if placeholder:
                    if (
                        grok_chunk_open
                        and events
                        and events[-1]["kind"] == "user"
                        and same_last_state
                    ):
                        if grok_user_is_placeholder and placeholder == "*(attachment)*":
                            events[-1]["text"] = placeholder
                        if ts and not events[-1]["ts"]:
                            events[-1]["ts"] = ts
                    else:
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "user",
                                "text": placeholder,
                            }
                        )
                        grok_chunk_open = True
                        grok_user_is_placeholder = True
                elif full:
                    if (
                        grok_chunk_open
                        and events
                        and events[-1]["kind"] == kind
                        and same_last_state
                    ):
                        if kind == "user" and grok_user_is_placeholder:
                            if txt.strip() and not is_noise_user_text(txt):
                                events[-1]["text"] = txt
                                grok_user_is_placeholder = False
                        else:
                            events[-1]["text"] += txt
                        if for_reader and ts and not events[-1]["ts"]:
                            events[-1]["ts"] = ts
                    elif txt.strip():
                        if for_reader and kind == "user" and is_noise_user_text(txt):
                            continue
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": kind,
                                "text": txt,
                            }
                        )
                        grok_chunk_open = True
                        grok_user_is_placeholder = False
                elif txt.strip():
                    if (
                        grok_chunk_open
                        and events
                        and events[-1]["kind"] == kind
                        and same_last_state
                    ):
                        if kind == "user" and grok_user_is_placeholder:
                            if not is_noise_user_text(txt):
                                events[-1]["text"] = clean_preview(txt, 300)
                                grok_user_is_placeholder = False
                        elif len(events[-1]["text"]) < 300:
                            events[-1]["text"] = clean_preview(
                                events[-1]["text"] + txt, 300
                            )
                    else:
                        if for_reader and kind == "user" and is_noise_user_text(txt):
                            continue
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": kind,
                                "text": clean_preview(txt, 300),
                            }
                        )
                        grok_chunk_open = True
                        grok_user_is_placeholder = False
            elif su == "tool_call":
                grok_chunk_open = False
                grok_user_is_placeholder = False
                last_grok_state = cur_state
                events.append(
                    {
                        "line": idx,
                        "ts": ts,
                        "kind": "tool_call",
                        "tool": upd.get("title") or upd.get("toolName"),
                    }
                )

        elif agent == "kimi":
            t = rec.get("type")
            if t in ("agent.switched", "context.undo", "context.undone", "context.clear"):
                last_kimi_part_open = False
                last_kimi_turn_id = None
                last_kimi_prompt_text = None
                last_kimi_state = None
            else:
                if last_kimi_state is not None and last_kimi_state != cur_state:
                    last_kimi_part_open = False
                    last_kimi_turn_id = None
                    last_kimi_prompt_text = None
                last_kimi_state = cur_state
            if t == "context.append_message":
                last_kimi_part_open = False
                last_kimi_turn_id = None
                msg = rec.get("message")
                if isinstance(msg, dict):
                    role = msg.get("role")
                    if role in ("user", "assistant"):
                        if for_reader and role == "user":
                            uinfo = _extract_reader_user_info("kimi", rec)
                            if uinfo is None:
                                continue
                            utxt, is_boundary = uinfo
                            if utxt:
                                formatted = fmt(utxt)
                                if (
                                    last_kimi_prompt_text is not None
                                    and events
                                    and events[-1]["kind"] == "user"
                                    and events[-1]["text"] == formatted
                                    and same_last_state
                                ):
                                    last_kimi_prompt_text = None
                                else:
                                    last_kimi_prompt_text = None
                                    events.append(
                                        {
                                            "line": idx,
                                            "ts": ts,
                                            "kind": "user",
                                            "text": formatted,
                                        }
                                    )
                            elif is_boundary:
                                last_kimi_prompt_text = None
                                events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                        else:
                            txt = (
                                _extract_non_thinking_text(msg.get("content"))
                                if (for_reader and role == "assistant")
                                else extract_text_from_content(msg.get("content"))
                            )
                            if txt.strip() and (role != "user" or not is_noise_user_text(txt)):
                                last_kimi_prompt_text = None
                                events.append(
                                    {
                                        "line": idx,
                                        "ts": ts,
                                        "kind": role,
                                        "text": fmt(txt),
                                    }
                                )
            elif t == "context.append_loop_event":
                ev = rec.get("event")
                if isinstance(ev, dict):
                    et = ev.get("type")
                    if et == "content.part":
                        part = ev.get("part")
                        if isinstance(part, dict) and part.get("type") == "text":
                            last_kimi_prompt_text = None
                            txt = str(part.get("text") or "")
                            if txt.strip():
                                turn_id = (
                                    str(ev.get("turnId"))
                                    if ev.get("turnId") not in (None, "")
                                    else None
                                )
                                same_turn = (
                                    last_kimi_turn_id is None
                                    or turn_id is None
                                    or last_kimi_turn_id == turn_id
                                )
                                if (
                                    for_reader
                                    and last_kimi_part_open
                                    and same_turn
                                    and events
                                    and events[-1]["kind"] == "assistant"
                                    and same_last_state
                                ):
                                    events[-1]["text"] = _join_text_blocks(
                                        [events[-1]["text"], txt], strip=False
                                    )
                                    if ts:
                                        events[-1]["ts"] = ts
                                    if turn_id is not None:
                                        last_kimi_turn_id = turn_id
                                else:
                                    events.append(
                                        {
                                            "line": idx,
                                            "ts": ts,
                                            "kind": "assistant",
                                            "text": txt if (for_reader and full) else fmt(txt),
                                        }
                                    )
                                    last_kimi_part_open = True
                                    last_kimi_turn_id = turn_id
                    elif et == "tool.call":
                        last_kimi_part_open = False
                        last_kimi_turn_id = None
                        last_kimi_prompt_text = None
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "tool_call",
                                "tool": ev.get("name"),
                            }
                        )
            elif for_reader and t == "turn.prompt":
                last_kimi_part_open = False
                last_kimi_turn_id = None
                uinfo = _extract_reader_user_info("kimi", rec)
                if uinfo is not None:
                    utxt, is_boundary = uinfo
                    if utxt:
                        formatted = fmt(utxt)
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "user",
                                "text": formatted,
                            }
                        )
                        last_kimi_prompt_text = formatted
                    elif is_boundary:
                        last_kimi_prompt_text = None
                        events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
            elif for_reader and t in ("turn.ended", "agent.turn.ended", "agent.turn.started"):
                last_kimi_part_open = False
                last_kimi_turn_id = None
                last_kimi_prompt_text = None
            else:
                role = rec.get("role")
                if role in ("user", "assistant"):
                    last_kimi_part_open = False
                    last_kimi_turn_id = None
                    last_kimi_prompt_text = None
                    if for_reader and role == "user":
                        uinfo = _extract_reader_user_info("kimi", rec)
                        if uinfo is not None:
                            utxt, is_boundary = uinfo
                            if utxt:
                                events.append(
                                    {
                                        "line": idx,
                                        "ts": ts,
                                        "kind": "user",
                                        "text": fmt(utxt),
                                    }
                                )
                            elif is_boundary:
                                events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                    else:
                        txt = extract_text_from_content(rec.get("content"))
                        if txt.strip():
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": role,
                                    "text": fmt(txt),
                                }
                            )

        elif agent == "mcode":
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            if not ts:
                msg_ts = msg.get("timestamp")
                if isinstance(msg_ts, (int, float)):
                    sec = msg_ts / 1000.0 if msg_ts > 1e12 else float(msg_ts)
                    ts = iso_local(sec)
                elif isinstance(msg_ts, str):
                    ts = msg_ts
            if role == "user":
                if for_reader:
                    uinfo = _extract_reader_user_info("mcode", rec)
                    if uinfo is not None:
                        utxt, is_boundary = uinfo
                        if utxt:
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "user",
                                    "text": fmt(utxt),
                                }
                            )
                        elif is_boundary:
                            events.append({"line": idx, "ts": ts, "kind": "user_boundary"})
                else:
                    txt = _extract_mcode_user_text(msg)
                    if txt.strip() and not is_noise_user_text(txt):
                        events.append(
                            {
                                "line": idx,
                                "ts": ts,
                                "kind": "user",
                                "text": fmt(txt),
                            }
                        )
            elif role == "assistant":
                content = msg.get("content")
                txt = _extract_mcode_assistant_text(content)
                if txt.strip():
                    events.append(
                        {
                            "line": idx,
                            "ts": ts,
                            "kind": "assistant",
                            "text": fmt(txt),
                        }
                    )
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "toolCall":
                            events.append(
                                {
                                    "line": idx,
                                    "ts": ts,
                                    "kind": "tool_call",
                                    "tool": block.get("name"),
                                }
                            )

        if mark_superseded and len(events) > ev_start:
            for ev in events[ev_start:]:
                ev["superseded"] = True
        elif mark_unverified and len(events) > ev_start:
            for ev in events[ev_start:]:
                ev["unverified"] = True

    if full and (agent == "grok" or (agent == "kimi" and for_reader)):
        for ev in events:
            if "text" in ev:
                ev["text"] = ev["text"].strip()

    if strict_header and not checked_header:
        parse_warnings.append(
            f"source_sid_changed_during_read: skipped {path} "
            f"(expected {expected_sid}, stream was empty or missing session header)"
        )
        return [], total_records, superseded_records, malformed_lines, parse_warnings

    parse_warnings.extend(
        _finalize_range_checks(
            range_checks,
            byte_offset,
            total_records,
            path,
            is_codex=(agent == "codex"),
        )
    )

    return events, total_records, superseded_records, malformed_lines, parse_warnings


def parse_timeline_events(
    agent: str,
    path: Path,
    full: bool = False,
    *,
    max_ordinal_exclusive: int | None = None,
    max_byte_offset_exclusive: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    events, total_records, _, _, _ = _parse_timeline_events_with_stats(
        agent,
        path,
        full=full,
        max_ordinal_exclusive=max_ordinal_exclusive,
        max_byte_offset_exclusive=max_byte_offset_exclusive,
    )
    return events, total_records


def window_snippet(line: str, start: int, end: int, radius: int = 120) -> str:
    s = max(0, start - radius)
    e = min(len(line), end + radius)
    frag = line[s:e]
    frag = re.sub(r"\s+", " ", frag).strip()
    if s > 0:
        frag = "…" + frag
    if e < len(line):
        frag = frag + "…"
    return frag


def _verify_session_file_header(
    sf: SessionFile,
    meta_cache: dict[Any, dict[str, Any] | None],
) -> SessionFile | None:
    """Verify authoritative header SID for non-canonical/multi-UUID Codex or Pi files."""
    if sf.agent == "codex":
        if not codex_sessions.is_canonical_single_uuid_rollout(sf.path):
            meta = _cached_codex_meta(sf.path, meta_cache)
            if meta and meta["sid"] != sf.session_id:
                return SessionFile(
                    "codex", meta["sid"], sf.path, sf.mtime, sf.size_bytes, sf.is_subagent, sf.parent_id
                )
    elif sf.agent == "pi":
        m = UUID_RE.findall(sf.path.stem)
        if len(m) != 1:
            hdr = read_first_json(sf.path)
            if _is_dsh_session_header(hdr):
                return None
            hdr_id = hdr.get("id") if (hdr and hdr.get("type") == "session") else None
            if isinstance(hdr_id, str) and hdr_id and hdr_id != sf.session_id:
                return SessionFile(
                    "pi", hdr_id, sf.path, sf.mtime, sf.size_bytes, sf.is_subagent, sf.parent_id
                )
    return sf


def _pull_misnamed_cold_predecessors(
    target_sessions: list[LogicalSession],
    cold_rough: list[LogicalSession],
    meta_cache: dict[Any, dict[str, Any] | None],
    *,
    all_files: list[SessionFile] | None = None,
    codex_home: Path | None = None,
    rollout_index: dict[str, Any] | None = None,
    sqlite_rows_by_sid: dict[str, list[Path]] | None = None,
) -> tuple[list[LogicalSession], int]:
    """Attach cold segments belonging to hot Codex sessions without scanning unrelated cold headers.

    1. Reuses ONE batch SQLite lookup across all hot Codex SIDs (1 connection per DB,
       checking DB versions highest-to-lowest) and only resolves/reads headers for cold
       files not already attached.
    2. Follows explicit `history_base` physical rollout IDs directly through an
       in-memory `cold_by_rid` index (O(chain)) for hot sessions with non-single-UUID
       segments (even when the cold predecessor itself is canonical single-UUID), while
       keeping single-UUID hot `.zst` archives at 0 header reads.
    3. Falls back to scanning cold non-canonical files only for hot sessions with
       `min_ord > 0` that lack a known `history_base` when cold non-canonical files exist.

    Returns `(merged_sessions, absorbed_cold_session_count)`.
    """
    if not cold_rough or not target_sessions:
        return target_sessions, 0

    hot_codex = [ls for ls in target_sessions if ls.agent == "codex"]
    if not hot_codex:
        return target_sessions, 0

    cold_codex_files: list[SessionFile] = []
    cold_by_key: dict[tuple[Path, int, int], SessionFile] = {}
    cold_by_rid: dict[str, list[SessionFile]] = {}
    cold_noncanonical: list[SessionFile] = []
    for cls in cold_rough:
        if cls.agent != "codex":
            continue
        for sf in cls.segments:
            cold_codex_files.append(sf)
            cold_by_key[_meta_cache_key(sf.path)] = sf
            if codex_sessions.is_canonical_rollout_name(sf.path):
                _, rid = codex_sessions.extract_filename_ids(sf.path)
                if rid:
                    cold_by_rid.setdefault(rid, []).append(sf)
            if not codex_sessions.is_canonical_single_uuid_rollout(sf.path):
                cold_noncanonical.append(sf)

    if not cold_codex_files:
        return target_sessions, 0

    rindex: dict[str, Any] = rollout_index if rollout_index is not None else {}
    if codex_home is not None and f"__scanned__:{codex_home}" not in rindex:
        idx_source = (
            all_files
            if all_files is not None
            else [*(sf for ls in hot_codex for sf in ls.segments), *cold_codex_files]
        )
        _populate_rollout_index_from_files(
            codex_home,
            [sf for sf in idx_source if sf.agent == "codex"],
            rindex,
        )

    extra_by_sid: dict[str, list[SessionFile]] = {}
    hot_seg_keys: dict[str, set[tuple[Path, int, int]]] = {}
    pulled_cold_keys: set[tuple[Path, int, int]] = set()

    if sqlite_rows_by_sid is not None:
        sqlite_map = sqlite_rows_by_sid
    elif codex_home is not None:
        sqlite_map = codex_sessions.query_sqlite_rollout_paths_batch_all(
            [ls.session_id for ls in hot_codex], codex_home
        )
    else:
        sqlite_map = {}

    for ls in hot_codex:
        seg_keys = {_meta_cache_key(sf.path) for sf in ls.segments}
        hot_seg_keys[ls.session_id] = seg_keys
        for sqlite_raw in sqlite_map.get(ls.session_id, ()):
            raw_key = _meta_cache_key(sqlite_raw) if sqlite_raw.is_file() else None
            if raw_key is not None and raw_key in seg_keys:
                break
            resolved = codex_sessions.resolve_alternate_rollout_path(
                sqlite_raw, codex_home, rollout_index=rindex, expected_sid=ls.session_id
            )
            if resolved is None:
                continue
            rkey = _meta_cache_key(resolved)
            if rkey in seg_keys:
                break
            rmeta = _cached_codex_meta(resolved, meta_cache)
            if rmeta and rmeta["sid"] == ls.session_id:
                csf = cold_by_key.get(rkey)
                if csf is not None:
                    extra_by_sid.setdefault(ls.session_id, []).append(
                        SessionFile(
                            "codex",
                            ls.session_id,
                            csf.path,
                            csf.mtime,
                            csf.size_bytes,
                            csf.is_subagent,
                            csf.parent_id,
                        )
                    )
                    seg_keys.add(rkey)
                    pulled_cold_keys.add(rkey)
                break

    hot_with_non_single = [
        ls
        for ls in hot_codex
        if any(not codex_sessions.is_canonical_single_uuid_rollout(sf.path) for sf in ls.segments)
        or ls.session_id in extra_by_sid
    ]
    hot_to_inspect = hot_codex if cold_noncanonical else hot_with_non_single

    if hot_to_inspect:
        known_rids: set[str] = set(cold_by_rid.keys())
        if all_files is not None:
            for sf in all_files:
                if sf.agent == "codex" and codex_sessions.is_canonical_rollout_name(sf.path):
                    _, rid = codex_sessions.extract_filename_ids(sf.path)
                    if rid:
                        known_rids.add(rid)
        else:
            for ls in hot_codex:
                for sf in ls.segments:
                    if codex_sessions.is_canonical_rollout_name(sf.path):
                        _, rid = codex_sessions.extract_filename_ids(sf.path)
                        if rid:
                            known_rids.add(rid)

        orphan_sids: set[str] = set()
        for ls in hot_to_inspect:
            seg_keys = hot_seg_keys[ls.session_id]
            ords: list[int] = []
            has_known_hb = False
            queue_segs: list[SessionFile] = list(ls.segments)
            if ls.session_id in extra_by_sid:
                queue_segs.extend(extra_by_sid[ls.session_id])
            visited_chain: set[tuple[Path, int, int]] = set()
            while queue_segs:
                sf = queue_segs.pop(0)
                skey = _meta_cache_key(sf.path)
                if skey in visited_chain:
                    continue
                visited_chain.add(skey)
                meta = _cached_codex_meta(sf.path, meta_cache)
                if not meta:
                    continue
                if isinstance(meta.get("ordinal"), int):
                    ords.append(meta["ordinal"])
                hb = meta.get("history_base")
                if not isinstance(hb, dict):
                    continue
                base_rid = hb.get("rollout_id")
                if not isinstance(base_rid, str) or not base_rid:
                    continue
                if base_rid in known_rids:
                    has_known_hb = True
                for cand in cold_by_rid.get(base_rid, ()):
                    ckey = _meta_cache_key(cand.path)
                    if ckey in seg_keys:
                        continue
                    cmeta = _cached_codex_meta(cand.path, meta_cache)
                    if cmeta and cmeta["sid"] == ls.session_id:
                        attached = SessionFile(
                            "codex",
                            ls.session_id,
                            cand.path,
                            cand.mtime,
                            cand.size_bytes,
                            cand.is_subagent,
                            cand.parent_id,
                        )
                        extra_by_sid.setdefault(ls.session_id, []).append(attached)
                        seg_keys.add(ckey)
                        pulled_cold_keys.add(ckey)
                        queue_segs.append(attached)
            if ords and min(ords) > 0 and not has_known_hb:
                orphan_sids.add(ls.session_id)

        if orphan_sids and cold_noncanonical:
            for sf in cold_noncanonical:
                meta = _cached_codex_meta(sf.path, meta_cache)
                if meta and meta["sid"] in orphan_sids:
                    skey = _meta_cache_key(sf.path)
                    if skey not in hot_seg_keys.get(meta["sid"], set()):
                        extra_by_sid.setdefault(meta["sid"], []).append(
                            SessionFile(
                                "codex",
                                meta["sid"],
                                sf.path,
                                sf.mtime,
                                sf.size_bytes,
                                sf.is_subagent,
                                sf.parent_id,
                            )
                        )
                        hot_seg_keys.setdefault(meta["sid"], set()).add(skey)
                        pulled_cold_keys.add(skey)

    if not extra_by_sid:
        return target_sessions, 0

    absorbed_cold_sessions = 0
    for cls in cold_rough:
        if cls.agent == "codex" and cls.segments and all(
            _meta_cache_key(sf.path) in pulled_cold_keys for sf in cls.segments
        ):
            absorbed_cold_sessions += 1

    merged: list[LogicalSession] = []
    for ls in target_sessions:
        extras = extra_by_sid.get(ls.session_id) if ls.agent == "codex" else None
        if extras:
            segs = _dedup_session_files([*ls.segments, *extras])
            merged.append(
                LogicalSession(ls.agent, ls.session_id, segs, ls.is_subagent, ls.parent_id)
            )
        else:
            merged.append(ls)
    return merged, absorbed_cold_sessions


def _verify_hot_logical_sessions(
    hot_rough: list[LogicalSession],
    *,
    meta_cache: dict[Any, dict[str, Any] | None],
    cold_rough: list[LogicalSession] | None = None,
    all_files: list[SessionFile] | None = None,
    codex_home: Path | None = None,
    rollout_index: dict[str, Any] | None = None,
    sqlite_rows_by_sid: dict[str, list[Path]] | None = None,
    days: int = 14,
    scan_all: bool = False,
    now: float | None = None,
) -> tuple[list[LogicalSession], int, int, int]:
    """Verify hot headers, collapse hot same-SID mirrors, and re-prune after splitting.

    Returns `(sessions, total_hot, net_delta_skipped_sessions, dedup_dropped_files)`.
    """
    raw_hot_files = [sf for ls in hot_rough for sf in ls.segments]
    verified_files: list[SessionFile] = []

    codex_stem_groups: dict[Any, list[SessionFile]] = {}
    single_uuid_by_fn_sid: dict[str, list[SessionFile]] = {}
    other_hot_files: list[SessionFile] = []
    for sf in raw_hot_files:
        if sf.agent == "codex":
            ckey = codex_sessions.rollout_canonical_key(sf.path, codex_home=codex_home)
            codex_stem_groups.setdefault(ckey, []).append(sf)
            if codex_sessions.is_canonical_single_uuid_rollout(sf.path):
                fn_sid_s, _ = codex_sessions.extract_filename_ids(sf.path)
                if fn_sid_s:
                    single_uuid_by_fn_sid.setdefault(fn_sid_s, []).append(sf)
        else:
            other_hot_files.append(sf)

    dup_single_keys: set[tuple[Path, int, int]] = set()
    for sgrp in single_uuid_by_fn_sid.values():
        if len(sgrp) > 1:
            for sf in sgrp:
                dup_single_keys.add(_meta_cache_key(sf.path))

    dedup_dropped = 0
    for group in codex_stem_groups.values():
        if len(group) == 1:
            sf0 = group[0]
            if _meta_cache_key(sf0.path) in dup_single_keys:
                meta = _cached_codex_meta(sf0.path, meta_cache)
                if meta and meta["sid"] != sf0.session_id:
                    verified_files.append(
                        SessionFile(
                            "codex",
                            meta["sid"],
                            sf0.path,
                            sf0.mtime,
                            sf0.size_bytes,
                            sf0.is_subagent,
                            sf0.parent_id,
                        )
                    )
                else:
                    verified_files.append(sf0)
            else:
                vsf = _verify_session_file_header(sf0, meta_cache)
                if vsf is not None:
                    verified_files.append(vsf)
            continue
        # Multiple hot files share a plain/zst stem (same-dir or cross-dir canonical):
        # verify headers so same-SID mirrors collapse by priority while different-SID
        # collisions (or verified vs unverifiable twins) both survive under verified SIDs.
        by_slot: dict[tuple[str, bool], SessionFile] = {}
        for sf in group:
            meta = _cached_codex_meta(sf.path, meta_cache)
            verified = meta is not None
            sid = meta["sid"] if meta else sf.session_id
            cand = (
                sf
                if sid == sf.session_id
                else SessionFile(
                    "codex", sid, sf.path, sf.mtime, sf.size_bytes, sf.is_subagent, sf.parent_id
                )
            )
            slot = (sid, verified)
            prev = by_slot.get(slot)
            if prev is None:
                by_slot[slot] = cand
            else:
                dedup_dropped += 1
                if codex_sessions.rollout_dedup_priority(
                    cand.path
                ) < codex_sessions.rollout_dedup_priority(prev.path):
                    by_slot[slot] = cand
        verified_files.extend(by_slot.values())

    for sf in other_hot_files:
        vsf = _verify_session_file_header(sf, meta_cache)
        if vsf is not None:
            verified_files.append(vsf)

    # Re-attribute hot canonical single-UUID files transitively when referenced by
    # another hot Codex segment's `history_base` (e.g. multi-hop chains under `--all`
    # or all-hot windows).
    hot_codex_by_rid: dict[str, list[int]] = {}
    for idx_v, sf in enumerate(verified_files):
        if sf.agent == "codex" and codex_sessions.is_canonical_rollout_name(sf.path):
            _, rid = codex_sessions.extract_filename_ids(sf.path)
            if rid:
                hot_codex_by_rid.setdefault(rid, []).append(idx_v)
    if hot_codex_by_rid:
        worklist: deque[int] = deque(
            idx_v
            for idx_v, sf in enumerate(verified_files)
            if sf.agent == "codex" and not codex_sessions.is_canonical_single_uuid_rollout(sf.path)
        )
        visited_work: set[int] = set()
        while worklist:
            idx_v = worklist.popleft()
            if idx_v in visited_work:
                continue
            visited_work.add(idx_v)
            sf = verified_files[idx_v]
            meta = _cached_codex_meta(sf.path, meta_cache)
            if not meta:
                continue
            hb = meta.get("history_base")
            if not isinstance(hb, dict):
                continue
            base_rid = hb.get("rollout_id")
            if not isinstance(base_rid, str) or not base_rid:
                continue
            for cand_idx in hot_codex_by_rid.get(base_rid, ()):
                cand_sf = verified_files[cand_idx]
                cmeta = _cached_codex_meta(cand_sf.path, meta_cache)
                if cmeta and cmeta["sid"] == meta["sid"]:
                    if cand_sf.session_id != meta["sid"]:
                        verified_files[cand_idx] = SessionFile(
                            "codex",
                            meta["sid"],
                            cand_sf.path,
                            cand_sf.mtime,
                            cand_sf.size_bytes,
                            cand_sf.is_subagent,
                            cand_sf.parent_id,
                        )
                    if cand_idx not in visited_work:
                        worklist.append(cand_idx)

    all_verified = group_logical_sessions(verified_files, sort_segments=False, meta_cache=meta_cache)
    all_verified.sort(key=lambda s: s.mtime, reverse=True)
    sessions, extra_skipped = prune_by_time(all_verified, days, scan_all, now=now)
    effective_cold = list(cold_rough or [])
    if extra_skipped > 0:
        effective_cold.extend(all_verified[len(sessions) :])
    absorbed_cold = 0
    if effective_cold:
        sessions, absorbed_cold = _pull_misnamed_cold_predecessors(
            sessions,
            effective_cold,
            meta_cache,
            all_files=all_files,
            codex_home=codex_home,
            rollout_index=rollout_index,
            sqlite_rows_by_sid=sqlite_rows_by_sid,
        )
    return sessions, len(sessions), (extra_skipped - absorbed_cold), dedup_dropped


def _pick_verified_sqlite_head_from_rows(
    sid: str,
    raw_paths: list[Path],
    codex_home: Path,
    *,
    meta_cache: dict[Any, dict[str, Any] | None] | None = None,
    rollout_index: dict[str, Any] | None = None,
) -> Path | None:
    for raw_p in raw_paths:
        resolved = codex_sessions.resolve_alternate_rollout_path(
            raw_p, codex_home, rollout_index=rollout_index, expected_sid=sid
        )
        if resolved is None:
            continue
        meta = _cached_codex_meta(resolved, meta_cache)
        if meta is not None and meta["sid"] == sid:
            return resolved
    return None


def _extract_logical_preview(
    ls: LogicalSession,
    *,
    home: Path | None = None,
    meta_cache: dict[Any, dict[str, Any] | None] | None = None,
    rollout_index: dict[str, Any] | None = None,
    sqlite_rows_by_sid: dict[str, list[Path]] | None = None,
) -> str:
    if ls.agent == "codex":
        chome = _codex_home(home)
        raw_sqlite_paths = (
            sqlite_rows_by_sid.get(ls.session_id, [])
            if sqlite_rows_by_sid is not None
            else None
        )
        need_lineage = len(ls.segments) > 1
        if not need_lineage and len(ls.segments) == 1 and raw_sqlite_paths:
            seg0_key = _meta_cache_key(ls.segments[0].path)
            first_raw = raw_sqlite_paths[0]
            if not (first_raw.is_file() and _meta_cache_key(first_raw) == seg0_key):
                need_lineage = True
        if need_lineage:
            if sqlite_rows_by_sid is not None:
                sqlite_path = _pick_verified_sqlite_head_from_rows(
                    ls.session_id,
                    raw_sqlite_paths or [],
                    chome,
                    meta_cache=meta_cache,
                    rollout_index=rollout_index,
                )
            else:
                sqlite_path, _ = codex_sessions.resolve_committed_head_detailed(
                    ls.session_id,
                    chome,
                    verify_header=True,
                    rollout_index=rollout_index,
                    meta_cache=meta_cache,
                    sqlite_only=True,
                )
            cand_paths = [s.path for s in ls.segments]
            if sqlite_path is not None:
                skey = _meta_cache_key(sqlite_path)
                if all(_meta_cache_key(p) != skey for p in cand_paths):
                    cand_paths.append(sqlite_path)
            effective, _, _ = codex_sessions.resolve_effective_lineage(
                ls.session_id,
                cand_paths,
                sqlite_path=sqlite_path,
                codex_home=chome,
                meta_cache=meta_cache,
                rollout_index=rollout_index,
            )
            by_key = {_meta_cache_key(s.path): s for s in ls.segments}
            for seg in effective:
                p = seg["path"]
                sf = by_key.get(_meta_cache_key(p))
                if sf is None:
                    try:
                        st = p.stat()
                        sf = SessionFile("codex", ls.session_id, p, st.st_mtime, st.st_size)
                    except OSError:
                        continue
                preview = extract_preview(
                    sf,
                    max_ordinal_exclusive=seg.get("end_ordinal_exclusive"),
                    max_byte_offset_exclusive=seg.get("end_byte_offset"),
                )
                if preview:
                    return preview
            # Effective lineage is authoritative: if all opening prompts were rolled
            # back, return "" instead of falling back to superseded segments.
            return ""
    for seg in ls.segments:
        preview = extract_preview(seg)
        if preview:
            return preview
    return ""


def list_sessions(
    agents: list[str] | None = None,
    days: int = 14,
    scan_all: bool = False,
    limit: int = 20,
    home: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    norm_agents = normalize_agents(agents)
    meta_cache: dict[Any, dict[str, Any] | None] = {}
    all_files: list[SessionFile] = []
    for ag in norm_agents:
        for sf in discover_agent_files(ag, home=home, verify_headers=False):
            if not sf.is_subagent:
                all_files.append(sf)

    # First prune by logical-session mtime with zero header reads on cold files.
    rough_logical = group_logical_sessions(all_files, sort_segments=False)
    hot_rough, skipped = prune_by_time(rough_logical, days, scan_all, now=now)
    cold_rough = rough_logical[len(hot_rough) :] if skipped > 0 else []
    chome = _codex_home(home) if "codex" in norm_agents else None
    rindex: dict[str, Any] = {}
    if chome is not None:
        _populate_rollout_index_from_files(
            chome,
            [sf for sf in all_files if sf.agent == "codex"],
            rindex,
        )
    # Query all hot Codex SIDs in a single batch SQLite pass (1 connection per DB),
    # reused across cold-predecessor attachment and committed-head previews.
    hot_codex_sids_rough = [ls.session_id for ls in hot_rough if ls.agent == "codex"]
    sqlite_rows_by_sid: dict[str, list[Path]] | None = None
    if chome is not None and hot_codex_sids_rough:
        sqlite_rows_by_sid = codex_sessions.query_sqlite_rollout_paths_batch_all(
            hot_codex_sids_rough, chome
        )

    selected, total_hot, delta_skipped, _ = _verify_hot_logical_sessions(
        hot_rough,
        meta_cache=meta_cache,
        cold_rough=cold_rough,
        all_files=all_files,
        codex_home=chome,
        rollout_index=rindex,
        sqlite_rows_by_sid=sqlite_rows_by_sid,
        days=days,
        scan_all=scan_all,
        now=now,
    )
    skipped = max(0, skipped + delta_skipped)
    selected = selected[:limit]
    # If header verification introduced a newly split hot SID not in the rough
    # batch, query ONLY those missing selected SIDs in one batch.
    if chome is not None:
        missing_selected_sids = [
            ls.session_id
            for ls in selected
            if ls.agent == "codex"
            and (sqlite_rows_by_sid is None or ls.session_id not in sqlite_rows_by_sid)
        ]
        if missing_selected_sids:
            extra_rows = codex_sessions.query_sqlite_rollout_paths_batch_all(
                missing_selected_sids, chome
            )
            if sqlite_rows_by_sid is None:
                sqlite_rows_by_sid = extra_rows
            else:
                sqlite_rows_by_sid.update(extra_rows)

    items: list[dict[str, Any]] = []
    for ls in selected:
        if len(ls.segments) > 1 and ls.agent == "codex":
            meta_pairs = [(_cached_codex_meta(sf.path, meta_cache), sf.path) for sf in ls.segments]
            by_path = {sf.path: sf for sf in ls.segments}
            ls = LogicalSession(
                agent=ls.agent,
                session_id=ls.session_id,
                segments=[by_path[p] for _, p in codex_sessions.sort_rollout_entries(meta_pairs)],
                is_subagent=ls.is_subagent,
                parent_id=ls.parent_id,
            )
        item: dict[str, Any] = {
            "agent": ls.agent,
            "session_id": ls.session_id,
            "mtime": iso_local(ls.mtime),
            "size_bytes": ls.size_bytes,
            "preview": _extract_logical_preview(
                ls,
                home=home,
                meta_cache=meta_cache,
                rollout_index=rindex,
                sqlite_rows_by_sid=sqlite_rows_by_sid,
            ),
            "path": str(ls.latest_segment.path),
            "segment_count": len(ls.segments),
        }
        if len(ls.segments) > 1:
            item["paths"] = [str(seg.path) for seg in ls.segments]
        items.append(item)
    return {
        "command": "list",
        "count": len(items),
        "truncated": total_hot > len(items),
        "scanned_scope": {
            "agents": norm_agents,
            "days": None if scan_all else days,
            "all": scan_all,
            "matched_sessions_in_window": total_hot,
            "skipped_cold_sessions": skipped,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        },
        "sessions": items,
    }


def _parse_rg_match_hit(
    raw: str,
    sf: SessionFile,
    public_path: str,
    logical_mtime_by_path: dict[str, float],
) -> tuple[tuple[float, float], dict[str, Any]] | None:
    try:
        ev = json.loads(raw)
    except Exception:
        return None
    if ev.get("type") != "match":
        return None
    data = ev.get("data") or {}
    line_num = data.get("line_number")
    line_text = (data.get("lines") or {}).get("text", "")
    subs = data.get("submatches") or []
    if subs:
        b_start = subs[0].get("start", 0)
        b_end = subs[0].get("end", b_start)
        b_line = line_text.encode("utf-8", errors="replace")
        c_start = len(b_line[:b_start].decode("utf-8", errors="replace"))
        c_end = len(b_line[:b_end].decode("utf-8", errors="replace"))
        snippet = window_snippet(line_text, c_start, c_end)
    else:
        snippet = clean_preview(line_text, 240)
    rank_key = (logical_mtime_by_path.get(public_path, sf.mtime), sf.mtime)
    return (
        rank_key,
        {
            "agent": sf.agent,
            "session_id": sf.session_id,
            "mtime": iso_local(sf.mtime),
            "line": line_num,
            "snippet": snippet,
            "path": public_path,
        },
    )


def _annotate_find_hits_superseded(
    hits: list[dict[str, Any]],
    *,
    logical_by_path: Mapping[str, LogicalSession],
    codex_home: Path | None,
    meta_cache: dict[Any, dict[str, Any] | None],
    rollout_index: dict[str, Path],
) -> None:
    """Attach post-search ``superseded`` boolean flags without filtering hits."""
    if not hits:
        return

    proj_cache: dict[tuple[str, str, str], session_projection.LineProjection | None] = {}
    codex_hit_sids = [
        h["session_id"]
        for h in hits
        if h.get("agent") == "codex" and isinstance(h.get("session_id"), str) and h["session_id"]
    ]
    sqlite_rows_by_sid: dict[str, list[Path]] | None = None
    if codex_home is not None and codex_hit_sids:
        sqlite_rows_by_sid = codex_sessions.query_sqlite_rollout_paths_batch_all(
            codex_hit_sids, codex_home
        )

    codex_lineage_cache: dict[
        tuple[str, bool],
        dict[tuple[Path, int, int], tuple[int | None, int | None]] | None,
    ] = {}
    bounded_codex_checks: dict[
        tuple[str, int | None, int | None],
        list[tuple[dict[str, Any], int]],
    ] = {}

    for h in hits:
        agent = str(h.get("agent") or "")
        path_str = str(h.get("path") or "")
        sid = str(h.get("session_id") or "")
        line_num = h.get("line")
        valid_line = isinstance(line_num, int) and not isinstance(line_num, bool) and line_num > 0

        if agent in session_projection.INTRA_FILE_PROJECTION_AGENTS:
            ckey = (agent, path_str, sid)
            if ckey not in proj_cache:
                try:
                    proj_cache[ckey] = session_projection.project_source_file(
                        agent,
                        Path(path_str),
                        sid,
                        is_live_active=False,
                        timeout_s=0.05,
                    )
                except OSError:
                    proj_cache[ckey] = None
            proj = proj_cache[ckey]
            h["superseded"] = bool(
                proj is not None
                and valid_line
                and line_num in proj.superseded_lines
            )
            continue

        if agent == "codex" and codex_home is not None:
            ls = logical_by_path.get(path_str)
            if ls is None:
                h["superseded"] = False
                continue
            lkey = (ls.session_id, ls.is_subagent)
            if lkey not in codex_lineage_cache:
                raw_sqlite_paths = (
                    sqlite_rows_by_sid.get(ls.session_id, [])
                    if sqlite_rows_by_sid is not None
                    else []
                )
                need_lineage = len(ls.segments) > 1
                if not need_lineage and len(ls.segments) == 1 and raw_sqlite_paths:
                    seg0_key = _meta_cache_key(ls.segments[0].path)
                    first_raw = raw_sqlite_paths[0]
                    if not (first_raw.is_file() and _meta_cache_key(first_raw) == seg0_key):
                        need_lineage = True
                if not need_lineage:
                    codex_lineage_cache[lkey] = None
                else:
                    sqlite_path = _pick_verified_sqlite_head_from_rows(
                        ls.session_id,
                        raw_sqlite_paths,
                        codex_home,
                        meta_cache=meta_cache,
                        rollout_index=rollout_index,
                    )
                    cand_paths = [s.path for s in ls.segments]
                    if sqlite_path is not None:
                        skey = _meta_cache_key(sqlite_path)
                        if all(_meta_cache_key(p) != skey for p in cand_paths):
                            cand_paths.append(sqlite_path)
                    effective, _, _ = codex_sessions.resolve_effective_lineage(
                        ls.session_id,
                        cand_paths,
                        sqlite_path=sqlite_path,
                        codex_home=codex_home,
                        meta_cache=meta_cache,
                        rollout_index=rollout_index,
                    )
                    if not effective:
                        codex_lineage_cache[lkey] = None
                    else:
                        codex_lineage_cache[lkey] = {
                            _meta_cache_key(seg["path"]): (
                                seg.get("end_ordinal_exclusive"),
                                seg.get("end_byte_offset"),
                            )
                            for seg in effective
                        }
            eff_map = codex_lineage_cache[lkey]
            if eff_map is None:
                h["superseded"] = False
                continue
            hit_key = _meta_cache_key(Path(path_str))
            if hit_key not in eff_map:
                h["superseded"] = True
                continue
            end_ord, end_byte = eff_map[hit_key]
            if (end_ord is None and end_byte is None) or not valid_line:
                h["superseded"] = False
                continue
            h["superseded"] = False
            bounded_codex_checks.setdefault((path_str, end_ord, end_byte), []).append((h, line_num))
            continue

        h["superseded"] = False

    for (path_str, end_ord, end_byte), entries in bounded_codex_checks.items():
        targets = {ln for _, ln in entries}
        max_target = max(targets)
        line_superseded: dict[int, bool] = {}
        byte_offset = 0
        try:
            for idx, raw_bytes in enumerate(iter_raw_bytes_lines(Path(path_str)), 1):
                line_start = byte_offset
                byte_offset += len(raw_bytes)
                if idx in targets:
                    ord_v: int | None = None
                    try:
                        rec = json.loads(raw_bytes.decode("utf-8", errors="replace").strip())
                        if isinstance(rec, dict):
                            ro = rec.get("ordinal")
                            if isinstance(ro, int) and not isinstance(ro, bool):
                                ord_v = ro
                    except Exception:
                        pass
                    line_superseded[idx] = not _record_in_range(
                        line_start,
                        byte_offset,
                        ord_v,
                        end_ord,
                        end_byte,
                        is_codex=True,
                    )
                if idx >= max_target:
                    break
        except (OSError, RuntimeError):
            continue
        for h, ln in entries:
            if ln in line_superseded:
                h["superseded"] = line_superseded[ln]


def find_sessions(
    pattern: str,
    agents: list[str] | None = None,
    days: int = 14,
    scan_all: bool = False,
    limit: int = 20,
    fixed: bool = False,
    case_sensitive: bool = False,
    all_matches_per_session: bool = False,
    home: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    norm_agents = normalize_agents(agents)
    meta_cache: dict[Any, dict[str, Any] | None] = {}
    all_files: list[SessionFile] = []
    for ag in norm_agents:
        all_files.extend(discover_agent_files(ag, home=home, verify_headers=False))

    # Prune at logical-session granularity without opening cold files.
    rough_logical = group_logical_sessions(all_files, sort_segments=False)
    hot_rough, skipped_sessions = prune_by_time(rough_logical, days, scan_all, now=now)
    cold_rough = rough_logical[len(hot_rough) :] if skipped_sessions > 0 else []
    chome = _codex_home(home) if "codex" in norm_agents else None
    rindex: dict[str, Path] = {}
    if chome is not None:
        _populate_rollout_index_from_files(
            chome,
            [sf for sf in all_files if sf.agent == "codex"],
            rindex,
        )
    hot_logical, _, _, dedup_dropped = _verify_hot_logical_sessions(
        hot_rough,
        meta_cache=meta_cache,
        cold_rough=cold_rough,
        all_files=all_files,
        codex_home=chome,
        rollout_index=rindex,
        days=days,
        scan_all=scan_all,
        now=now,
    )
    logical_mtime_by_path: dict[str, float] = {}
    logical_by_path: dict[str, LogicalSession] = {}
    hot: list[SessionFile] = []
    for ls in hot_logical:
        lm = ls.mtime
        for sf in ls.segments:
            hot.append(sf)
            logical_mtime_by_path[str(sf.path)] = lm
            logical_by_path[str(sf.path)] = ls
    # Order search batches by logical-session recency so active sessions with hits
    # in older segments still rank ahead of stale sessions.
    hot.sort(key=lambda s: (logical_mtime_by_path.get(str(s.path), s.mtime), s.mtime), reverse=True)
    skipped = max(0, len(all_files) - dedup_dropped - len(hot))

    hits: list[dict[str, Any]] = []
    seen_sessions: set[tuple[str, str]] = set()
    rg_bin = shutil.which("rg") or "/opt/homebrew/bin/rg"

    if hot:
        batch_size = 200
        for i in range(0, len(hot), batch_size):
            if len(hits) >= limit:
                break
            batch_sfs = hot[i : i + batch_size]
            rg_entries: list[tuple[str, SessionFile]] = []
            piped_zst_sfs: list[SessionFile] = []
            for sf in batch_sfs:
                if _is_zstd_path(sf.path):
                    low = sf.path.name.lower()
                    if low.endswith((".zst", ".zstd")):
                        rg_entries.append((str(sf.path), sf))
                    else:
                        try:
                            resolved_p = sf.path.resolve()
                        except OSError:
                            resolved_p = sf.path
                        if resolved_p.name.lower().endswith((".zst", ".zstd")):
                            rg_entries.append((str(resolved_p), sf))
                        else:
                            piped_zst_sfs.append(sf)
                else:
                    rg_entries.append((str(sf.path), sf))

            batch_hits: list[tuple[tuple[float, float], dict[str, Any]]] = []
            if rg_entries:
                rg_by_arg: dict[str, SessionFile] = {arg: sf for arg, sf in rg_entries}
                cmd = [rg_bin, "--json", "-z", "--no-heading", "--max-count", "3"]
                if fixed:
                    cmd.append("-F")
                if not case_sensitive:
                    cmd.append("-i")
                cmd.extend(["--", pattern, *[arg for arg, _ in rg_entries]])

                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    errors="replace",
                )
                for raw in proc.stdout.splitlines():
                    try:
                        ev = json.loads(raw)
                    except Exception:
                        continue
                    if ev.get("type") != "match":
                        continue
                    data = ev.get("data") or {}
                    path_str = (data.get("path") or {}).get("text")
                    if not path_str or path_str not in rg_by_arg:
                        continue
                    sf = rg_by_arg[path_str]
                    parsed_hit = _parse_rg_match_hit(
                        raw, sf, str(sf.path), logical_mtime_by_path
                    )
                    if parsed_hit is not None:
                        batch_hits.append(parsed_hit)

            if piped_zst_sfs:
                # Pipe raw-zstd files without a `.zst` suffix through `zstd -dcq` into
                # the exact same `rg` engine so Unicode/POSIX regex semantics stay identical.
                zstd_bin = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
                rg_stdin_cmd = [rg_bin, "--json", "--no-heading", "--max-count", "3"]
                if fixed:
                    rg_stdin_cmd.append("-F")
                if not case_sensitive:
                    rg_stdin_cmd.append("-i")
                rg_stdin_cmd.extend(["--", pattern, "-"])
                for sf in piped_zst_sfs:
                    public_path = str(sf.path)
                    try:
                        with sf.path.open("rb") as zfh:
                            zproc = subprocess.Popen(
                                [zstd_bin, "-dcq"],
                                stdin=zfh,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                            )
                        try:
                            rproc = subprocess.Popen(
                                rg_stdin_cmd,
                                stdin=zproc.stdout,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                text=True,
                                errors="replace",
                            )
                        finally:
                            if zproc.stdout is not None:
                                zproc.stdout.close()
                        rg_out, _ = rproc.communicate()
                        try:
                            zproc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            zproc.kill()
                            zproc.wait()
                    except OSError:
                        continue
                    for raw in rg_out.splitlines():
                        parsed_hit = _parse_rg_match_hit(
                            raw, sf, public_path, logical_mtime_by_path
                        )
                        if parsed_hit is not None:
                            batch_hits.append(parsed_hit)

            batch_hits.sort(key=lambda x: x[0], reverse=True)
            for _, h in batch_hits:
                key = (h["agent"], h["session_id"])
                if not all_matches_per_session and key in seen_sessions:
                    continue
                seen_sessions.add(key)
                hits.append(h)
                if len(hits) >= limit:
                    break

    _annotate_find_hits_superseded(
        hits,
        logical_by_path=logical_by_path,
        codex_home=chome,
        meta_cache=meta_cache,
        rollout_index=rindex,
    )

    return {
        "command": "find",
        "pattern": pattern,
        "count": len(hits),
        "truncated": len(hits) >= limit,
        "scanned_scope": {
            "agents": norm_agents,
            "days": None if scan_all else days,
            "all": scan_all,
            "scanned_files": len(hot),
            "skipped_cold_files": skipped,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        },
        "hits": hits,
    }


def read_session(
    session_id: str | None = None,
    agent: str | None = None,
    view: str = "timeline",
    include_children: bool = True,
    output_dir: str | None = None,
    max_events: int | None = None,
    full: bool = False,
    home: Path | None = None,
    pane: str | None = None,
    environment: dict[str, str] | None = None,
    include_superseded: bool = False,
) -> dict[str, Any]:
    resolved_pane_info: dict[str, Any] | None = None
    pane_is_active = False
    expected_active_path: Path | None = None
    pane_codex_home: Path | None = None
    unknown_pane_codex_home = False
    env = dict(os.environ if environment is None else environment)

    if pane:
        import live_sessions

        panes = live_sessions.list_live_panes(environment=env, home=home)
        target_pane = live_sessions.resolve_pane_spec(
            pane, panes, current_pane_id=env.get("TMUX_PANE", "")
        )
        if not target_pane.agent:
            raise ValueError(
                f"pane {target_pane.coord} ({target_pane.current_command}) is not a supported AI agent"
            )
        if not target_pane.session_id:
            raise FileNotFoundError(
                f"{target_pane.agent_alias or target_pane.agent} in {target_pane.coord} has no active session yet"
            )
        if agent:
            norm_explicit = normalize_agents([agent])[0]
            if norm_explicit != target_pane.agent:
                raise ValueError(
                    f"conflicting agent specifier: pane {target_pane.coord} runs {target_pane.agent!r}, got --agent {agent!r}"
                )
        session_id = target_pane.session_id
        agent = target_pane.agent
        if target_pane.active_path:
            expected_active_path = Path(target_pane.active_path).expanduser()
        if target_pane.agent == "codex":
            if target_pane.storage_root:
                pane_codex_home = Path(target_pane.storage_root).expanduser()
            elif expected_active_path is not None:
                inferred = codex_sessions.infer_codex_home(expected_active_path)
                if inferred:
                    pane_codex_home = Path(inferred)
                else:
                    # Do NOT fall back to default ~/.codex and risk mixing another
                    # CODEX_HOME's same-SID history with this pane's active file.
                    unknown_pane_codex_home = True
            else:
                # Registry-only or unanchored Codex pane without a verified storage_root:
                # never silently fall back to default ~/.codex and return another
                # profile's same-SID history as complete.
                unknown_pane_codex_home = True
        if target_pane.agent == "mcode" and target_pane.storage_root:
            env["MINIMAX_DATA_DIR"] = target_pane.storage_root
        pane_is_active = target_pane.activity in ("busy", "waiting")
        resolved_pane_info = target_pane.as_dict()

    if not session_id:
        raise ValueError("session_id or --pane is required")

    session_id, agent = parse_session_ref(session_id, agent)
    meta_cache: dict[Any, dict[str, Any] | None] = {}
    rollout_index: dict[str, Path] = {}

    if unknown_pane_codex_home:
        sources: list[SessionFile] = []
        target_agent = "codex"
    else:
        try:
            sources = resolve_session_sources(
                session_id=session_id,
                agent=agent,
                include_children=include_children,
                home=home,
                codex_home=pane_codex_home,
                environment=env,
                meta_cache=meta_cache,
                rollout_index=rollout_index,
                include_superseded=(include_superseded or view == "export"),
            )
        except FileNotFoundError:
            fallback_agent = normalize_agents([agent])[0] if agent else None
            if expected_active_path is not None and fallback_agent:
                sources = []
                target_agent = fallback_agent
            elif fallback_agent in (None, "codex"):
                chome = _codex_home(home, codex_home=pane_codex_home, environment=env)
                alt, _ = codex_sessions.resolve_committed_head_detailed(
                    session_id,
                    chome,
                    verify_header=True,
                    rollout_index=rollout_index,
                    meta_cache=meta_cache,
                    sqlite_only=True,
                )
                if alt is None:
                    sqlite_rows, _ = codex_sessions.query_sqlite_rollout_paths_detailed(
                        session_id, chome
                    )
                    for _, sqlite_cand in sqlite_rows:
                        alt = codex_sessions.resolve_alternate_rollout_path(
                            sqlite_cand, chome, rollout_index=rollout_index, expected_sid=session_id
                        )
                        if alt is not None:
                            break
                if alt is not None:
                    sources = []
                    target_agent = "codex"
                else:
                    raise
            else:
                raise
            # Even when primary was only recovered via SQLite/live anchor, still
            # discover standard-directory children when include_children=True.
            if target_agent == "codex" and include_children:
                chome = _codex_home(home, codex_home=pane_codex_home, environment=env)
                all_codex = discover_agent_files(
                    "codex", home=home, codex_home=chome, environment=env, verify_headers=False
                )
                _populate_rollout_index_from_files(chome, all_codex, rollout_index)
                sources.extend(
                    _collect_codex_children_by_sid([session_id], all_codex, set(), meta_cache)
                )
        else:
            target_agent = sources[0].agent

    complete, warnings, plans = _plan_session_sources(
        session_id,
        target_agent,
        sources,
        home=home,
        codex_home=pane_codex_home,
        unknown_codex_home=unknown_pane_codex_home,
        environment=env,
        expected_active_path=expected_active_path,
        include_superseded=(include_superseded or view == "export"),
        meta_cache=meta_cache,
        rollout_index=rollout_index,
    )
    if not plans:
        detail = f" ({'; '.join(warnings)})" if warnings else ""
        raise FileNotFoundError(f"session not found: {session_id}{detail}")

    planned_sources = [p.sf for p in plans]

    if view == "export":
        if output_dir:
            out_dir = Path(output_dir)
        else:
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            safe_id = session_id.replace("/", "_")
            out_dir = Path(f"/tmp/aipane-sessions-{safe_id}-{stamp}")
        manifest = export_sources(
            session_id,
            planned_sources,
            out_dir,
            include_children,
            complete=complete,
            warnings=warnings,
            source_plans=plans,
            is_live_active=pane_is_active,
        )
        payload: dict[str, Any] = {
            "command": "read",
            "view": "export",
            "output_dir": str(out_dir.resolve()),
            "manifest_path": str((out_dir / "manifest.json").resolve()),
            "complete": manifest["complete"],
            "warnings": manifest["warnings"],
            "manifest": manifest,
        }
        if resolved_pane_info is not None:
            payload["resolved_pane"] = resolved_pane_info
        return payload

    effective_max = max_events if max_events is not None else (None if full else 120)
    all_sources = []
    for plan in plans:
        sf = plan.sf
        # Never clear fork cutoffs on inherited parent prefixes even under --include-superseded:
        # parent messages written after the fork never belonged to the forked session.
        preserve_bounds = plan.role == "inherited_prefix"
        bound_ord = plan.end_ordinal_exclusive if (preserve_bounds or not include_superseded) else None
        bound_byte = plan.end_byte_offset if (preserve_bounds or not include_superseded) else None
        # Always validate declared `history_base` bounds independently of display flags.
        validation_ranges: list[tuple[int | None, int | None, bool]] = []
        if plan.end_ordinal_exclusive is not None or plan.end_byte_offset is not None:
            validation_ranges.append(
                (plan.end_ordinal_exclusive, plan.end_byte_offset, plan.explicit_history_base)
            )
        for ir in plan.inherited_ranges:
            if ir.get("end_ordinal_exclusive") is not None or ir.get("end_byte_offset") is not None:
                validation_ranges.append(
                    (ir.get("end_ordinal_exclusive"), ir.get("end_byte_offset"), True)
                )
        projection: session_projection.LineProjection | None = None
        if sf.agent in session_projection.INTRA_FILE_PROJECTION_AGENTS:
            projection = session_projection.project_source_file(
                sf.agent,
                sf.path,
                sf.session_id,
                is_live_active=(pane_is_active and sf.session_id == session_id),
            )
        try:
            evs, records, superseded_count, malformed_count, parse_warnings = _parse_timeline_events_with_stats(
                sf.agent,
                sf.path,
                full=full,
                max_ordinal_exclusive=plan.end_ordinal_exclusive,
                max_byte_offset_exclusive=plan.end_byte_offset,
                extra_ranges=plan.inherited_ranges,
                validation_ranges=validation_ranges,
                expected_sid=sf.session_id,
                require_header=plan.require_header,
                expected_inode=plan.expected_inode,
                projection=projection,
                include_superseded=(include_superseded and not preserve_bounds),
            )
        except (OSError, RuntimeError) as exc:
            complete = False
            warnings.append(f"unreadable_source: {sf.path} ({exc})")
            continue
        if parse_warnings:
            complete = False
            warnings.extend(parse_warnings)
            if any("source_sid_changed_during_read" in w for w in parse_warnings):
                continue
        if malformed_count > 0:
            complete = False
            warnings.append(
                f"malformed_record_lines: skipped {malformed_count} malformed/truncated line(s) in {sf.path}"
            )
        if include_superseded and plan.role == "superseded":
            for ev in evs:
                ev["superseded"] = True
        if effective_max is not None and effective_max > 0:
            truncated = len(evs) > effective_max
            out_events = evs[:effective_max]
        else:
            truncated = False
            out_events = evs
        src_entry: dict[str, Any] = {
            "agent": sf.agent,
            "session_id": sf.session_id,
            "parent": sf.parent_id,
            "source_path": str(sf.path),
            "records": records,
            "total_timeline_events": len(evs),
            "truncated": truncated,
            "events": out_events,
        }
        if plan.role != "effective":
            src_entry["role"] = plan.role
        if bound_ord is not None:
            src_entry["superseded_from_ordinal"] = bound_ord
        if bound_ord is not None or superseded_count > 0:
            src_entry["superseded_records"] = superseded_count
        if bound_byte is not None:
            src_entry["end_byte_offset"] = bound_byte
        if plan.inherited_ranges:
            src_entry["inherited_ranges"] = plan.inherited_ranges
        if projection is not None and (
            projection.effective_lines is not None
            or projection.superseded_records > 0
            or projection.unknown_records > 0
            or projection.verification != "verified"
            or bool(projection.warnings)
        ):
            proj_info: dict[str, Any] = {
                "verification": projection.verification,
                "effective_line_ranges": projection.effective_line_ranges,
                "superseded_records": projection.superseded_records,
            }
            if projection.unknown_records > 0:
                proj_info["unknown_records"] = projection.unknown_records
            if projection.max_effective_step is not None:
                proj_info["max_effective_step"] = projection.max_effective_step
            if projection.db_status is not None:
                proj_info["db_status"] = projection.db_status
            src_entry["projection"] = proj_info
        all_sources.append(src_entry)
    result: dict[str, Any] = {
        "command": "read",
        "view": "timeline",
        "full": full,
        "session_id": session_id,
        "complete": complete,
        "warnings": warnings,
        "sources": all_sources,
    }
    if resolved_pane_info is not None:
        result["resolved_pane"] = resolved_pane_info
    return result


def list_live_pane_sessions(
    *,
    scope: str = "window",
    pane: str | None = None,
    include_non_agents: bool = False,
    home: Path | None = None,
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    import live_sessions

    t0 = time.monotonic()
    env = dict(os.environ if environment is None else environment)
    current_pane_id = env.get("TMUX_PANE", "")
    all_panes = live_sessions.list_live_panes(environment=env, home=home)

    current = (
        next((p for p in all_panes if p.pane_id == current_pane_id), None)
        if current_pane_id
        else next((p for p in all_panes if p.window_active and p.pane_active), None)
    )

    if pane:
        selected = [live_sessions.resolve_pane_spec(pane, all_panes, current_pane_id=current_pane_id)]
        effective_scope = "pane"
    elif scope == "all" or current is None:
        selected = list(all_panes)
        effective_scope = "all"
    elif scope == "siblings":
        selected = [
            p
            for p in all_panes
            if p.session_name == current.session_name
            and p.window_id == current.window_id
            and p.pane_id != current.pane_id
        ]
        effective_scope = "siblings"
    else:
        selected = [
            p
            for p in all_panes
            if p.session_name == current.session_name and p.window_id == current.window_id
        ]
        effective_scope = "window"

    if not include_non_agents and not pane:
        selected = [p for p in selected if p.agent]

    return {
        "command": "panes",
        "scope": effective_scope,
        "current_pane": current.as_dict() if current else None,
        "count": len(selected),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "panes": [p.as_dict() for p in selected],
    }


def _tmux_display_message(message: str, environment: dict[str, str], duration_ms: int = 2500) -> None:
    import live_sessions

    cmd = [*live_sessions._tmux_command(environment), "display-message", "-d", str(duration_ms), "--", message]
    try:
        subprocess.run(cmd, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def yank_pane_session(
    target: str | None = None,
    *,
    fmt: str = "ref",
    display: bool = True,
    home: Path | None = None,
    environment: dict[str, str] | None = None,
) -> tuple[dict[str, Any], int]:
    import live_sessions

    env = dict(os.environ if environment is None else environment)
    lookup_target = target or env.get("TMUX_PANE") or None
    if lookup_target and (lookup_target.startswith("%") or ":" in lookup_target):
        panes = live_sessions.list_live_panes(target=lookup_target, environment=env, home=home)
        item = panes[0] if panes else None
    else:
        panes = live_sessions.list_live_panes(environment=env, home=home)
        if lookup_target:
            item = live_sessions.resolve_pane_spec(
                lookup_target, panes, current_pane_id=env.get("TMUX_PANE", "")
            )
        else:
            item = next((p for p in panes if p.window_active and p.pane_active), None)

    if item is None:
        msg = f"No live tmux pane found for {target or 'current pane'}"
        if display:
            _tmux_display_message(msg, env)
        return {"command": "yank", "ok": False, "error": msg}, 1

    if not item.agent:
        msg = f"No AI agent in {item.coord} ({item.current_command})"
        if display:
            _tmux_display_message(msg, env)
        return {"command": "yank", "ok": False, "pane": item.as_dict(), "error": msg}, 1

    if not item.session_id:
        tag = item.agent_alias or item.agent
        msg = f"{tag} in {item.coord} has no active session yet"
        if display:
            _tmux_display_message(msg, env)
        return {"command": "yank", "ok": False, "pane": item.as_dict(), "error": msg}, 1

    tag = item.agent_alias or item.agent
    payload_text = (
        f"{tag}:{item.session_id}" if (fmt == "ref" and tag) else item.session_id
    )
    sinks = live_sessions.copy_text_to_clipboard(payload_text, environment=env)
    if not sinks:
        msg = "Failed to copy session ID to clipboard or tmux buffer"
        if display:
            _tmux_display_message(msg, env)
        return {"command": "yank", "ok": False, "pane": item.as_dict(), "error": msg}, 1

    banner = live_sessions.format_yank_banner(item)
    if display:
        _tmux_display_message(banner, env)
    return {
        "command": "yank",
        "ok": True,
        "copied": payload_text,
        "sinks": sinks,
        "banner": banner,
        "pane": item.as_dict(),
    }, 0


@dataclass
class _ReaderRecordInfo:
    has_user: bool = False
    user_text: str = ""
    user_boundary: bool = False
    has_assistant: bool = False
    assistant_text: str = ""
    has_tool_call: bool = False
    has_activity_after_assistant_in_same_record: bool = False
    ts: str = ""
    claude_msg_id: str = ""
    is_claude_assistant: bool = False
    is_kimi_part: bool = False
    kimi_turn_id: str = ""
    is_kimi_boundary: bool = False
    kimi_prompt_user: bool = False


@dataclass
class _LastAssistantResult:
    text: str
    ts: str
    running_from_log: bool
    source_path: Path
    prompt_text: str | None = None
    prompt_ts: str = ""


def _reader_user_record_info(uinfo: tuple[str, bool] | None, ts: str) -> _ReaderRecordInfo | None:
    if uinfo is None:
        return None
    utxt, is_boundary = uinfo
    if utxt:
        return _ReaderRecordInfo(has_user=True, user_text=utxt, ts=ts)
    if is_boundary:
        return _ReaderRecordInfo(user_boundary=True, ts=ts)
    return None


def _classify_reader_record(agent: str, rec: dict[str, Any]) -> _ReaderRecordInfo | None:
    ts = _extract_record_timestamp(agent, rec)

    if agent == "codex":
        if rec.get("type") != "response_item":
            return None
        p = rec.get("payload")
        if not isinstance(p, dict):
            return None
        pt = p.get("type")
        if pt == "message":
            role = p.get("role")
            if role == "user":
                return _reader_user_record_info(_extract_reader_user_info("codex", rec), ts)
            elif role == "assistant":
                txt = extract_text_from_content(p.get("content"))
                if txt.strip():
                    return _ReaderRecordInfo(has_assistant=True, assistant_text=txt.strip(), ts=ts)
        elif pt in ("function_call", "custom_tool_call", "web_search_call", "local_shell_call"):
            return _ReaderRecordInfo(has_tool_call=True, ts=ts)
        return None

    if agent == "antigravity":
        t = rec.get("type")
        if t == "USER_INPUT":
            return _reader_user_record_info(_extract_reader_user_info("antigravity", rec), ts)
        elif t == "PLANNER_RESPONSE":
            txt = str(rec.get("content") or "")
            tcs = rec.get("tool_calls")
            has_tc = isinstance(tcs, list) and any(isinstance(tc, dict) for tc in tcs)
            has_asst = bool(txt.strip())
            if has_asst or has_tc:
                return _ReaderRecordInfo(
                    has_assistant=has_asst,
                    assistant_text=txt.strip() if has_asst else "",
                    has_tool_call=has_tc,
                    has_activity_after_assistant_in_same_record=bool(has_asst and has_tc),
                    ts=ts,
                )
        return None

    if agent == "claude":
        t = rec.get("type")
        if t == "user":
            return _reader_user_record_info(_extract_reader_user_info("claude", rec), ts)
        if t == "assistant":
            msg = rec.get("message")
            if not isinstance(msg, dict):
                return None
            content = msg.get("content") or []
            msg_id = msg.get("id") if isinstance(msg.get("id"), str) else ""
            txt = _extract_claude_assistant_text(content)
            has_tc = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_use" for b in content
            )
            has_asst = bool(txt.strip())
            return _ReaderRecordInfo(
                has_assistant=has_asst,
                assistant_text=txt.strip() if has_asst else "",
                has_tool_call=has_tc,
                has_activity_after_assistant_in_same_record=bool(has_asst and has_tc),
                ts=ts,
                claude_msg_id=msg_id,
                is_claude_assistant=True,
            )
        return None

    if agent == "pi":
        if rec.get("type") != "message":
            return None
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return None
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            return _reader_user_record_info(_extract_reader_user_info("pi", rec), ts)
        elif role == "assistant":
            txt = _extract_non_thinking_text(content)
            has_tc = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "toolCall" for b in content
            )
            has_asst = bool(txt.strip())
            if has_asst or has_tc:
                return _ReaderRecordInfo(
                    has_assistant=has_asst,
                    assistant_text=txt.strip() if has_asst else "",
                    has_tool_call=has_tc,
                    has_activity_after_assistant_in_same_record=bool(has_asst and has_tc),
                    ts=ts,
                )
        return None

    if agent == "dsh":
        t = rec.get("type")
        data = rec.get("data")
        if not isinstance(data, dict):
            return None
        if t == "user/message":
            return _reader_user_record_info(_extract_reader_user_info("dsh", rec), ts)
        elif t == "assistant/message":
            raw_msg = data.get("message")
            msg = raw_msg if isinstance(raw_msg, dict) else data
            content = msg.get("content")
            txt = _extract_non_thinking_text(content)
            has_tc = isinstance(content, list) and any(
                isinstance(b, dict)
                and b.get("type") in ("tool-call", "tool_call", "toolCall", "tool_use")
                for b in content
            )
            has_asst = bool(txt.strip())
            if has_asst or has_tc:
                return _ReaderRecordInfo(
                    has_assistant=has_asst,
                    assistant_text=txt.strip() if has_asst else "",
                    has_tool_call=has_tc,
                    has_activity_after_assistant_in_same_record=bool(has_asst and has_tc),
                    ts=ts,
                )
        elif t in ("tool/call", "tool/start"):
            return _ReaderRecordInfo(has_tool_call=True, ts=ts)
        return None

    if agent == "kimi":
        t = rec.get("type")
        if t == "context.append_message":
            msg = rec.get("message")
            if isinstance(msg, dict):
                role = msg.get("role")
                if role == "user":
                    return _reader_user_record_info(_extract_reader_user_info("kimi", rec), ts)
                elif role == "assistant":
                    txt = _extract_non_thinking_text(msg.get("content"))
                    if txt.strip():
                        return _ReaderRecordInfo(has_assistant=True, assistant_text=txt.strip(), ts=ts)
            return None
        if t == "context.append_loop_event":
            ev = rec.get("event")
            if isinstance(ev, dict):
                et = ev.get("type")
                if et == "content.part":
                    part = ev.get("part")
                    if isinstance(part, dict) and part.get("type") == "text":
                        txt = str(part.get("text") or "")
                        if txt.strip():
                            turn_id = (
                                str(ev.get("turnId"))
                                if ev.get("turnId") not in (None, "")
                                else ""
                            )
                            return _ReaderRecordInfo(
                                has_assistant=True,
                                assistant_text=txt,
                                ts=ts,
                                is_kimi_part=True,
                                kimi_turn_id=turn_id,
                            )
                    return None
                if et == "tool.call":
                    return _ReaderRecordInfo(has_tool_call=True, ts=ts)
            return None
        if t == "turn.prompt":
            uinfo = _extract_reader_user_info("kimi", rec)
            if uinfo is not None:
                return _ReaderRecordInfo(
                    is_kimi_boundary=True,
                    kimi_prompt_user=bool(uinfo[0]),
                    user_text=uinfo[0],
                    user_boundary=uinfo[1],
                    ts=ts,
                )
            return _ReaderRecordInfo(is_kimi_boundary=True, ts=ts)
        if t in ("turn.ended", "agent.turn.ended", "agent.turn.started"):
            return _ReaderRecordInfo(is_kimi_boundary=True, ts=ts)
        role = rec.get("role")
        if role == "user":
            return _reader_user_record_info(_extract_reader_user_info("kimi", rec), ts)
        elif role == "assistant":
            txt = extract_text_from_content(rec.get("content"))
            if txt.strip():
                return _ReaderRecordInfo(has_assistant=True, assistant_text=txt.strip(), ts=ts)
        return None

    if agent == "mcode":
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return None
        role = msg.get("role")
        if role == "user":
            return _reader_user_record_info(_extract_reader_user_info("mcode", rec), ts)
        elif role == "assistant":
            content = msg.get("content")
            txt = _extract_mcode_assistant_text(content)
            has_tc = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "toolCall" for b in content
            )
            has_asst = bool(txt.strip())
            if has_asst or has_tc:
                return _ReaderRecordInfo(
                    has_assistant=has_asst,
                    assistant_text=txt.strip() if has_asst else "",
                    has_tool_call=has_tc,
                    has_activity_after_assistant_in_same_record=bool(has_asst and has_tc),
                    ts=ts,
                )
        return None

    return None


def _scan_last_assistant_backward(
    agent: str,
    path: Path,
    *,
    max_ordinal_exclusive: int | None = None,
    max_byte_offset_exclusive: int | None = None,
    chunk_bytes: int = 512 * 1024,
    max_scan_bytes: int = 16 * 1024 * 1024,
) -> _LastAssistantResult | None:
    """Fast-path backward scan from EOF for the latest untruncated assistant reply."""
    if agent in session_projection.INTRA_FILE_PROJECTION_AGENTS or _is_zstd_path(path):
        return None
    try:
        file_size = path.stat().st_size
    except OSError:
        return None
    end_pos = (
        min(file_size, max_byte_offset_exclusive)
        if max_byte_offset_exclusive is not None
        else file_size
    )
    if end_pos <= 0:
        return None

    saw_trailing_activity = False
    collected_rev: list[str] = []
    result_ts = ""
    claude_target_mid: str | None = None
    kimi_collecting_parts = False
    kimi_turn_id: str | None = None
    group_closed = False
    prompt_resolved = False
    prompt_text: str | None = None
    prompt_ts = ""

    def _record_prompt(info: _ReaderRecordInfo) -> bool:
        nonlocal prompt_resolved, prompt_text, prompt_ts
        if (info.has_user or info.kimi_prompt_user) and info.user_text:
            prompt_resolved = True
            prompt_text = info.user_text
            prompt_ts = info.ts
            return True
        if info.user_boundary:
            prompt_resolved = True
            prompt_text = None
            prompt_ts = ""
            return True
        return False

    def _handle_line(raw: bytes) -> bool:
        nonlocal saw_trailing_activity, result_ts, claude_target_mid
        nonlocal kimi_collecting_parts, kimi_turn_id, group_closed
        stripped_b = raw.strip()
        if not stripped_b:
            return False
        try:
            rec = json.loads(stripped_b.decode("utf-8", errors="replace"))
        except Exception:
            return False
        if not isinstance(rec, dict):
            return False
        if (
            agent == "codex"
            and max_ordinal_exclusive is not None
            and isinstance(rec.get("ordinal"), int)
            and not isinstance(rec.get("ordinal"), bool)
            and rec["ordinal"] >= max_ordinal_exclusive
        ):
            return False

        info = _classify_reader_record(agent, rec)
        if info is None:
            return False

        if not collected_rev:
            if info.has_assistant:
                collected_rev.append(info.assistant_text)
                result_ts = info.ts
                if info.has_activity_after_assistant_in_same_record:
                    saw_trailing_activity = True
                if agent == "claude" and info.claude_msg_id:
                    claude_target_mid = info.claude_msg_id
                    return False
                if agent == "kimi" and info.is_kimi_part:
                    kimi_collecting_parts = True
                    kimi_turn_id = info.kimi_turn_id or None
                    return False
                group_closed = True
                return _record_prompt(info)
            if info.has_user or info.has_tool_call or info.kimi_prompt_user:
                saw_trailing_activity = True
            return False

        if not group_closed and claude_target_mid is not None:
            if info.is_claude_assistant:
                if info.claude_msg_id == claude_target_mid:
                    if info.has_tool_call:
                        claude_target_mid = None
                        group_closed = True
                        return _record_prompt(info)
                    if info.has_assistant:
                        collected_rev.append(info.assistant_text)
                        if not result_ts and info.ts:
                            result_ts = info.ts
                    return False
                claude_target_mid = None
                group_closed = True
                return _record_prompt(info)
            if info.has_user or info.user_boundary or info.has_tool_call:
                claude_target_mid = None
                group_closed = True
                return _record_prompt(info)
            return False

        if not group_closed and kimi_collecting_parts:
            if info.is_kimi_part:
                if kimi_turn_id and info.kimi_turn_id and info.kimi_turn_id != kimi_turn_id:
                    kimi_collecting_parts = False
                    group_closed = True
                    return _record_prompt(info)
                if not kimi_turn_id and info.kimi_turn_id:
                    kimi_turn_id = info.kimi_turn_id
                if info.has_assistant:
                    collected_rev.append(info.assistant_text)
                    if not result_ts and info.ts:
                        result_ts = info.ts
                return False
            if (
                info.has_tool_call
                or info.has_user
                or info.user_boundary
                or info.has_assistant
                or info.is_kimi_boundary
                or info.kimi_prompt_user
            ):
                kimi_collecting_parts = False
                group_closed = True
                return _record_prompt(info)
            return False

        if not group_closed:
            group_closed = True
        return _record_prompt(info)

    scanned = 0
    pos = end_pos
    pending = b""
    done = False
    try:
        with path.open("rb") as fh:
            while pos > 0 and not done:
                if scanned >= max_scan_bytes:
                    break
                step = min(chunk_bytes, pos, max_scan_bytes - scanned)
                pos -= step
                scanned += step
                fh.seek(pos)
                data = fh.read(step) + pending
                parts = data.split(b"\n")
                pending = parts[0]
                for raw in reversed(parts[1:]):
                    if _handle_line(raw):
                        done = True
                        break
            if not done and pos == 0 and pending.strip():
                _handle_line(pending)
    except OSError:
        return None

    if not collected_rev or not prompt_resolved:
        return None

    text = _join_text_blocks(list(reversed(collected_rev)))
    if not text:
        return None
    return _LastAssistantResult(
        text=text,
        ts=result_ts,
        running_from_log=saw_trailing_activity,
        source_path=path,
        prompt_text=prompt_text,
        prompt_ts=prompt_ts,
    )


def _extract_last_assistant_from_events(
    tagged_events: Sequence[tuple[dict[str, Any], Path]],
) -> _LastAssistantResult | None:
    last_idx: int | None = None
    for i in range(len(tagged_events) - 1, -1, -1):
        ev, _ = tagged_events[i]
        if ev.get("superseded") or ev.get("unverified"):
            continue
        if ev.get("kind") == "assistant" and str(ev.get("text") or "").strip():
            last_idx = i
            break
    if last_idx is None:
        return None
    ev, src_path = tagged_events[last_idx]
    running_from_log = any(
        not later_ev.get("superseded")
        and not later_ev.get("unverified")
        and later_ev.get("kind") in ("user", "tool_call")
        for later_ev, _ in tagged_events[last_idx + 1 :]
    )
    prompt_text: str | None = None
    prompt_ts = ""
    for i in range(last_idx - 1, -1, -1):
        pev, _ = tagged_events[i]
        if pev.get("superseded") or pev.get("unverified"):
            continue
        pkind = pev.get("kind")
        if pkind == "user":
            ptxt = str(pev.get("text") or "").strip()
            if ptxt:
                prompt_text = ptxt
                prompt_ts = str(pev.get("ts") or "")
                break
        elif pkind == "user_boundary":
            break
    return _LastAssistantResult(
        text=str(ev.get("text") or "").strip(),
        ts=str(ev.get("ts") or ""),
        running_from_log=running_from_log,
        source_path=src_path,
        prompt_text=prompt_text,
        prompt_ts=prompt_ts,
    )


def _resolve_pane_source_plans(
    item: Any,
    *,
    env: dict[str, str],
    home: Path | None = None,
    include_superseded: bool = False,
) -> tuple[list[_SourcePlan], list[str]]:
    session_id = item.session_id
    agent = item.agent
    expected_active_path = Path(item.active_path).expanduser() if item.active_path else None
    pane_codex_home: Path | None = None
    unknown_pane_codex_home = False
    local_env = dict(env)

    if agent == "codex":
        if item.storage_root:
            pane_codex_home = Path(item.storage_root).expanduser()
        elif expected_active_path is not None:
            inferred = codex_sessions.infer_codex_home(expected_active_path)
            if inferred:
                pane_codex_home = Path(inferred)
            else:
                unknown_pane_codex_home = True
        else:
            unknown_pane_codex_home = True
    elif agent == "mcode" and item.storage_root:
        local_env["MINIMAX_DATA_DIR"] = item.storage_root

    meta_cache: dict[Any, dict[str, Any] | None] = {}
    rollout_index: dict[str, Path] = {}

    if unknown_pane_codex_home:
        sources: list[SessionFile] = []
        target_agent = "codex"
    else:
        try:
            sources = resolve_session_sources(
                session_id=session_id,
                agent=agent,
                include_children=False,
                home=home,
                codex_home=pane_codex_home,
                environment=local_env,
                meta_cache=meta_cache,
                rollout_index=rollout_index,
                include_superseded=include_superseded,
            )
            target_agent = sources[0].agent
        except FileNotFoundError:
            if expected_active_path is not None and agent:
                sources = []
                target_agent = agent
            elif agent == "codex":
                chome = _codex_home(home, codex_home=pane_codex_home, environment=local_env)
                alt, _ = codex_sessions.resolve_committed_head_detailed(
                    session_id,
                    chome,
                    verify_header=True,
                    rollout_index=rollout_index,
                    meta_cache=meta_cache,
                    sqlite_only=True,
                )
                if alt is None:
                    sqlite_rows, _ = codex_sessions.query_sqlite_rollout_paths_detailed(
                        session_id, chome
                    )
                    for _, sqlite_cand in sqlite_rows:
                        alt = codex_sessions.resolve_alternate_rollout_path(
                            sqlite_cand, chome, rollout_index=rollout_index, expected_sid=session_id
                        )
                        if alt is not None:
                            break
                if alt is not None:
                    sources = []
                    target_agent = "codex"
                else:
                    return [], []
            else:
                return [], []

    _, warnings, plans = _plan_session_sources(
        session_id,
        target_agent,
        sources,
        home=home,
        codex_home=pane_codex_home,
        unknown_codex_home=unknown_pane_codex_home,
        environment=local_env,
        expected_active_path=expected_active_path,
        include_superseded=include_superseded,
        meta_cache=meta_cache,
        rollout_index=rollout_index,
    )
    return plans, warnings


def _codex_active_path_fast_scan_safe(item: Any, expected_active_path: Path) -> bool:
    """Return True only when Codex `expected_active_path` matches SQLite or SQLite has no row/errors."""
    chome: Path | None = None
    if item.storage_root:
        chome = Path(item.storage_root).expanduser()
    else:
        inferred = codex_sessions.infer_codex_home(expected_active_path)
        if inferred:
            chome = Path(inferred)
    if chome is None:
        return False

    sqlite_rows, sqlite_errs = codex_sessions.query_sqlite_rollout_paths_detailed(
        item.session_id, chome
    )
    if sqlite_errs:
        return False
    if not sqlite_rows:
        return True

    committed, sqlite_conflict = codex_sessions.resolve_committed_head_detailed(
        item.session_id,
        chome,
        verify_header=True,
        sqlite_only=True,
    )
    if sqlite_conflict or committed is None:
        return False

    active_inode = _inode_pair(expected_active_path)
    committed_inode = _inode_pair(committed)
    if active_inode is not None and committed_inode is not None:
        return active_inode == committed_inode
    return _path_cache_key(committed) == _path_cache_key(expected_active_path)


def _collect_planned_reader_events(
    plans: Sequence[_SourcePlan],
    *,
    is_live_active: bool = False,
    include_superseded: bool = False,
    active_session_id: str | None = None,
) -> tuple[list[tuple[dict[str, Any], Path]], list[str], list[str]]:
    tagged: list[tuple[dict[str, Any], Path]] = []
    warnings: list[str] = []
    degraded_notices: list[str] = []
    for plan in plans:
        sf = plan.sf
        preserve_bounds = plan.role == "inherited_prefix"
        validation_ranges: list[tuple[int | None, int | None, bool]] = []
        if plan.end_ordinal_exclusive is not None or plan.end_byte_offset is not None:
            validation_ranges.append(
                (plan.end_ordinal_exclusive, plan.end_byte_offset, plan.explicit_history_base)
            )
        for ir in plan.inherited_ranges:
            if ir.get("end_ordinal_exclusive") is not None or ir.get("end_byte_offset") is not None:
                validation_ranges.append(
                    (ir.get("end_ordinal_exclusive"), ir.get("end_byte_offset"), True)
                )
        projection: session_projection.LineProjection | None = None
        if sf.agent in session_projection.INTRA_FILE_PROJECTION_AGENTS:
            projection = session_projection.project_source_file(
                sf.agent,
                sf.path,
                sf.session_id,
                is_live_active=(
                    is_live_active
                    and (active_session_id is None or sf.session_id == active_session_id)
                ),
            )
            if projection.degraded_notice and projection.degraded_notice not in degraded_notices:
                degraded_notices.append(projection.degraded_notice)
        try:
            evs, _, _, _, parse_warnings = _parse_timeline_events_with_stats(
                sf.agent,
                sf.path,
                full=True,
                max_ordinal_exclusive=plan.end_ordinal_exclusive,
                max_byte_offset_exclusive=plan.end_byte_offset,
                extra_ranges=plan.inherited_ranges,
                validation_ranges=validation_ranges,
                expected_sid=sf.session_id,
                require_header=plan.require_header,
                expected_inode=plan.expected_inode,
                for_reader=True,
                projection=projection,
                include_superseded=(include_superseded and not preserve_bounds),
            )
        except (OSError, RuntimeError) as exc:
            warnings.append(f"unreadable_source: {sf.path} ({exc})")
            continue
        if parse_warnings:
            warnings.extend(parse_warnings)
            if any("source_sid_changed_during_read" in w for w in parse_warnings):
                continue
        if include_superseded and plan.role == "superseded":
            for ev in evs:
                ev["superseded"] = True
        for ev in evs:
            tagged.append((ev, sf.path))
    return tagged, warnings, degraded_notices


def _short_sid_display(sid: str) -> str:
    s = sid.strip()
    if len(s) <= 12:
        return s
    if s.startswith("session_") and len(s) > 16:
        return s[:16]
    return s[:8]


def _short_sid_filename(sid: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_]+", "_", sid.strip()).strip("_")
    if not safe:
        return "session"
    if safe.startswith("session_") and len(safe) > 16:
        return safe[:16].rstrip("_") or "session"
    return safe[:12].rstrip("_") or "session"


def _safe_agent_filename(tag: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", tag.strip().lower()).strip("_") or "agent"


def _clean_md_inline(text: str, max_len: int = 80) -> str:
    cleaned = " ".join((text or "").split()).replace("`", "'")
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _safe_file_mtime(path: Path | None) -> float | None:
    if path is None:
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _format_relative_local_dt(
    parsed: dt.datetime,
    ref_date: dt.date | None,
) -> str:
    if ref_date is None or parsed.date() == ref_date:
        return parsed.strftime("%H:%M")
    if parsed.year == ref_date.year:
        return parsed.strftime("%m-%d %H:%M")
    return parsed.strftime("%Y-%m-%d %H:%M")


def _format_merged_agent_ts(
    dts: Sequence[dt.datetime],
    turn_date: dt.date | None,
) -> str:
    if not dts:
        return ""
    first = dts[0]
    last = dts[-1]
    if first.date() == last.date() and first.strftime("%H:%M") == last.strftime("%H:%M"):
        return _format_relative_local_dt(first, turn_date)
    first_str = _format_relative_local_dt(first, turn_date)
    if first.date() == last.date():
        return f"{first_str}–{last.strftime('%H:%M')}"
    last_str = _format_relative_local_dt(last, first.date())
    return f"{first_str}–{last_str}"


def _render_last_reply_markdown(
    item: Any,
    text: str,
    *,
    ts: str,
    fallback_mtime: float | None,
    running: bool,
    degraded_notice: str | None = None,
    prompt_text: str | None = None,
    prompt_ts: str = "",
) -> str:
    tag = item.agent_alias or item.agent
    short_sid = _short_sid_display(item.session_id)
    agent_label = _format_agent_heading_label(item)
    parts = [f"`{tag}:{short_sid}`", f"`{item.coord}`"]
    dt_str = _format_local_datetime(ts, fallback_mtime)
    if dt_str:
        parts.append(f"`{dt_str}`")
    title = _clean_md_inline(item.title or "")
    if title:
        parts.append(f"`{title}`")
    if running:
        parts.append("`running (latest)`")
    header = "> " + " · ".join(parts)
    if degraded_notice:
        header = f"{header}\n\n> Note: {degraded_notice}"

    reply_body = text.strip()
    prompt_stripped = (prompt_text or "").strip()
    topic = _extract_turn_topic(prompt_stripped, reply_body, max_cols=32)
    h1 = f"# Last Turn · {topic}" if topic else "# Last Turn"

    sections: list[str] = [h1, header, "---"]
    if prompt_stripped:
        prompt_dt = _parse_timestamp_local(prompt_ts)
        if prompt_dt is not None:
            reply_dt = _parse_timestamp_local(ts)
            if reply_dt is None and fallback_mtime is not None:
                reply_dt = _parse_timestamp_local(fallback_mtime)
            if reply_dt is not None and prompt_dt.date() != reply_dt.date():
                prompt_ts_str = prompt_dt.strftime("%Y-%m-%d %H:%M")
            else:
                prompt_ts_str = prompt_dt.strftime("%H:%M")
            user_heading = f"## User `{prompt_ts_str}`"
        else:
            user_heading = "## User"
        sections.append(user_heading)
        sections.append(_rebase_markdown_headings(prompt_stripped, target_base=3))

    reply_hhmm = _format_local_hhmm(ts)
    agent_heading = f"## {agent_label} `{reply_hhmm}`" if reply_hhmm else f"## {agent_label}"
    sections.append(agent_heading)
    sections.append(_rebase_markdown_headings(reply_body, target_base=3))

    return "\n\n".join(sections) + "\n"


def _render_folded_events_block(
    summary_label: str,
    folded_events: Sequence[dict[str, Any]],
    *,
    agent_label: str = "Assistant",
) -> str | None:
    inner: list[str] = []
    pending_tc = 0
    has_msg = False
    for ev in folded_events:
        kind = ev.get("kind")
        if kind == "tool_call":
            pending_tc += 1
            continue
        txt = str(ev.get("text") or "").strip()
        if not txt:
            continue
        if has_msg and pending_tc > 0:
            tc_word = "tool call" if pending_tc == 1 else "tool calls"
            inner.append(f"*({pending_tc} {tc_word})*")
        pending_tc = 0
        hhmm = _format_local_hhmm(ev.get("ts"))
        ts_suffix = f" `{hhmm}`" if hhmm else ""
        neutralized = _neutralize_folded_markdown(txt)
        if kind == "user":
            has_msg = True
            inner.append(f"**User**{ts_suffix}\n\n{neutralized}")
        elif kind == "assistant":
            has_msg = True
            inner.append(f"**{agent_label}**{ts_suffix}\n\n{neutralized}")
    if pending_tc > 0:
        tc_word = "tool call" if pending_tc == 1 else "tool calls"
        inner.append(f"*({pending_tc} {tc_word})*")
    if not inner:
        return None
    body = "\n\n".join(inner)
    return f"<details>\n<summary>{summary_label}</summary>\n\n{body}\n\n</details>"


def _render_session_markdown(
    item: Any,
    events: Sequence[dict[str, Any]],
    *,
    fallback_mtime: float | None,
    running: bool,
    include_superseded: bool = False,
    degraded_notice: str | None = None,
) -> tuple[str, int]:
    tag = item.agent_alias or item.agent
    short_sid = _short_sid_display(item.session_id)
    agent_label = _format_agent_heading_label(item)
    raw_title = " ".join((item.title or "").split())
    heading = raw_title if raw_title else f"{tag}:{short_sid}"

    latest_ts = ""
    for ev in reversed(events):
        if ev.get("superseded") or ev.get("unverified"):
            continue
        if ev.get("kind") in ("user", "assistant") and ev.get("ts"):
            if _parse_timestamp_local(ev.get("ts")) is not None:
                latest_ts = str(ev["ts"])
                break
    if not latest_ts and include_superseded:
        for ev in reversed(events):
            if ev.get("kind") in ("user", "assistant") and ev.get("ts"):
                if _parse_timestamp_local(ev.get("ts")) is not None:
                    latest_ts = str(ev["ts"])
                    break

    timeline_items: list[_SessionTurn | str] = []
    turn_count = 0
    current_turn: _SessionTurn | None = None
    pending_tool_calls = 0
    pending_folded: list[str] = []
    folded_kind: str | None = None
    folded_buf: list[dict[str, Any]] = []

    def _flush_folded() -> None:
        nonlocal folded_kind
        if not folded_buf:
            folded_kind = None
            return
        label = (
            "Superseded (rewound)"
            if folded_kind == "superseded"
            else "Unverified (active tail)"
        )
        block = _render_folded_events_block(label, folded_buf, agent_label=agent_label)
        if block:
            if current_turn is None:
                timeline_items.append(block)
            else:
                pending_folded.append(block)
        folded_buf.clear()
        folded_kind = None

    def _flush_pending_folded_top() -> None:
        if pending_folded:
            timeline_items.extend(pending_folded)
            pending_folded.clear()

    for ev in events:
        is_sup = bool(ev.get("superseded"))
        is_unv = bool(ev.get("unverified")) and not is_sup
        if is_sup or is_unv:
            if not include_superseded:
                continue
            ev_fold = "superseded" if is_sup else "unverified"
            if folded_kind is not None and folded_kind != ev_fold:
                _flush_folded()
            folded_kind = ev_fold
            folded_buf.append(ev)
            continue

        if folded_buf:
            _flush_folded()

        kind = ev.get("kind")
        if kind == "tool_call":
            if current_turn is not None and any(
                k == "chunk" for k, _ in current_turn.assistant_items
            ):
                pending_tool_calls += 1
            continue
        if kind == "user_boundary":
            _flush_pending_folded_top()
            current_turn = None
            pending_tool_calls = 0
            continue
        txt = str(ev.get("text") or "").strip()
        if not txt:
            continue
        ev_ts = str(ev.get("ts") or "")
        if kind == "user":
            _flush_pending_folded_top()
            turn_count += 1
            current_turn = _SessionTurn(
                turn_number=turn_count,
                user_text=txt,
                user_ts=ev_ts,
            )
            pending_tool_calls = 0
            timeline_items.append(current_turn)
        elif kind == "assistant":
            if current_turn is None:
                _flush_pending_folded_top()
                turn_count += 1
                current_turn = _SessionTurn(turn_number=turn_count)
                pending_tool_calls = 0
                timeline_items.append(current_turn)
            else:
                has_chunks = any(k == "chunk" for k, _ in current_turn.assistant_items)
                if has_chunks and pending_tool_calls > 0:
                    current_turn.assistant_items.append(("tool_calls", pending_tool_calls))
                pending_tool_calls = 0
                if pending_folded:
                    if not has_chunks:
                        current_turn.pre_agent_folded.extend(pending_folded)
                    else:
                        for fb in pending_folded:
                            current_turn.assistant_items.append(("folded", fb))
                    pending_folded.clear()
            current_turn.assistant_items.append(("chunk", (txt, ev_ts)))

    if folded_buf:
        _flush_folded()
    _flush_pending_folded_top()

    # Determine session-wide date span across all effective turn events.
    effective_dts: list[dt.datetime] = []
    for entry in timeline_items:
        if not isinstance(entry, _SessionTurn):
            continue
        u_dt = _parse_timestamp_local(entry.user_ts)
        if u_dt is not None:
            effective_dts.append(u_dt)
        for akind, aval in entry.assistant_items:
            if akind == "chunk":
                a_dt = _parse_timestamp_local(aval[1])
                if a_dt is not None:
                    effective_dts.append(a_dt)
    effective_dates = {d.date() for d in effective_dts}
    effective_years = {d.year for d in effective_dts}
    if len(effective_years) > 1:
        turn_ts_fmt = "%Y-%m-%d %H:%M"
    elif len(effective_dates) > 1:
        turn_ts_fmt = "%m-%d %H:%M"
    else:
        turn_ts_fmt = "%H:%M"

    rendered_blocks: list[str] = []
    for entry in timeline_items:
        if isinstance(entry, str):
            rendered_blocks.append(entry)
            continue

        # Close unclosed fences / comments / Type-1 HTML per chunk BEFORE merging
        # so an unclosed block in chunk 1 cannot swallow *(N tool calls)* or chunk 2.
        closed_chunks: list[str] = []
        chunk_dts: list[dt.datetime] = []
        for akind, aval in entry.assistant_items:
            if akind == "chunk":
                closed_chunks.append(_close_unclosed_markdown_blocks(aval[0]))
                c_dt = _parse_timestamp_local(aval[1])
                if c_dt is not None:
                    chunk_dts.append(c_dt)

        merged_for_topic = "\n\n".join(closed_chunks)
        topic = _extract_turn_topic(entry.user_text, merged_for_topic, max_cols=24)

        user_dt = _parse_timestamp_local(entry.user_ts)
        first_agent_dt = chunk_dts[0] if chunk_dts else None
        turn_dt = user_dt or first_agent_dt
        turn_date = turn_dt.date() if turn_dt is not None else None
        turn_ts_str = turn_dt.strftime(turn_ts_fmt) if turn_dt is not None else ""

        turn_h2 = f"## Turn {entry.turn_number}"
        if topic:
            turn_h2 = f"{turn_h2} · {topic}"
        if turn_ts_str:
            turn_h2 = f"{turn_h2} `{turn_ts_str}`"

        turn_parts: list[str] = [turn_h2]
        if entry.user_text:
            user_ts_str = (
                _format_relative_local_dt(user_dt, turn_date) if user_dt is not None else ""
            )
            user_h3 = f"### User `{user_ts_str}`" if user_ts_str else "### User"
            turn_parts.append(user_h3)
            turn_parts.append(_rebase_markdown_headings(entry.user_text, target_base=4))

        if entry.pre_agent_folded:
            turn_parts.extend(entry.pre_agent_folded)

        if closed_chunks:
            agent_ts_str = _format_merged_agent_ts(chunk_dts, turn_date)
            agent_h3 = (
                f"### {agent_label} `{agent_ts_str}`"
                if agent_ts_str
                else f"### {agent_label}"
            )
            turn_parts.append(agent_h3)

            # Compute ONE shared rank-compression level_map across all chunks in this Turn.
            scanned_chunks = [_scan_markdown_blocks(c) for c in closed_chunks]
            all_levels = sorted(
                {h.level for _, hs, _, _, _ in scanned_chunks for h in hs}
            )
            level_map = {lvl: min(6, 4 + idx) for idx, lvl in enumerate(all_levels)}

            agent_body_parts: list[str] = []
            chunk_idx = 0
            for akind, aval in entry.assistant_items:
                if akind == "chunk":
                    c_lines, c_headings, _, _, c_eof = scanned_chunks[chunk_idx]
                    chunk_idx += 1
                    agent_body_parts.append(
                        _apply_heading_level_map(c_lines, c_headings, level_map, c_eof)
                    )
                elif akind == "tool_calls":
                    tc_word = "tool call" if aval == 1 else "tool calls"
                    agent_body_parts.append(f"*({aval} {tc_word})*")
                elif akind == "folded":
                    agent_body_parts.append(aval)
            turn_parts.append("\n\n".join(agent_body_parts))

        rendered_blocks.append("\n\n".join(turn_parts))

    turn_word = "turn" if turn_count == 1 else "turns"
    meta_parts = [
        f"`{tag}:{item.session_id}`",
        f"`{item.coord}`",
        f"`{turn_count} {turn_word}`",
    ]
    dt_str = _format_local_datetime(latest_ts, fallback_mtime)
    if dt_str:
        meta_parts.append(f"`{dt_str}`")
    if running:
        meta_parts.append("`running`")

    meta_line = "> " + " · ".join(meta_parts)
    if degraded_notice:
        meta_line = f"{meta_line}\n\n> Note: {degraded_notice}"
    body = "\n\n".join(rendered_blocks)
    return f"# {heading}\n\n{meta_line}\n\n---\n\n{body}\n", turn_count


def _resolve_reader_output_dir(
    output_dir: str | Path | None,
    env: Mapping[str, str],
    home: Path,
) -> Path:
    chosen: Path | None = None
    if output_dir is not None:
        raw = str(output_dir).strip()
        if raw:
            chosen = Path(raw).expanduser()
    if chosen is None:
        env_dir = (env.get("AIPANE_READER_DIR") or "").strip()
        if env_dir:
            chosen = Path(env_dir).expanduser()
    if chosen is None:
        xdg_cache = (env.get("XDG_CACHE_HOME") or "").strip()
        if xdg_cache:
            chosen = Path(xdg_cache).expanduser() / "aipane" / "reader"
    if chosen is None:
        chosen = home / ".cache" / "aipane" / "reader"
    try:
        return chosen.resolve()
    except OSError:
        return Path(os.path.abspath(str(chosen)))


def _prune_reader_cache(
    out_dir: Path,
    *,
    keep_path: Path | None = None,
    now: float | None = None,
    max_age_days: int = 7,
    max_files: int = 50,
) -> None:
    """Best-effort pruning of managed reader Markdown files only."""
    try:
        entries = list(out_dir.iterdir())
    except OSError:
        return

    now_ts = time.time() if now is None else now
    cutoff = now_ts - max_age_days * 86400
    keep_resolved = _path_cache_key(keep_path) if keep_path is not None else None

    managed: list[tuple[float, Path]] = []
    for entry in entries:
        name = entry.name
        if not _READER_MANAGED_FILE_RE.fullmatch(name):
            continue
        try:
            if not entry.is_file() or entry.is_symlink():
                continue
            st = entry.stat()
        except OSError:
            continue
        if keep_resolved is not None and _path_cache_key(entry) == keep_resolved:
            managed.append((st.st_mtime, entry))
            continue
        if st.st_mtime < cutoff:
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        managed.append((st.st_mtime, entry))

    if len(managed) <= max_files:
        return

    managed.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    to_keep: set[Path] = set()
    if keep_resolved is not None:
        to_keep.add(keep_resolved)
    for _, path in managed:
        if len(to_keep) >= max_files:
            break
        to_keep.add(_path_cache_key(path))
    for _, path in managed:
        if _path_cache_key(path) not in to_keep:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _parse_file_uri_to_path(uri: str) -> Path | None:
    """Decode a local file:// URI into a filesystem Path, or return None."""
    raw = (uri or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    decoded = urllib.parse.unquote(parsed.path)
    if not decoded or not decoded.startswith("/"):
        return None
    return Path(decoded)


def _classify_reader_path(path: Path, out_dir: Path) -> str | None:
    """Classify a path strictly inside out_dir as 'live', 'legacy', 'pin', or None."""
    try:
        if path.is_symlink():
            return None
    except OSError:
        return None
    base = _path_cache_key(out_dir)
    parent = _path_cache_key(path.parent)
    name = path.name
    if not name or name in (".", ".."):
        return None
    if parent == base:
        if name in _READER_LIVE_SLOT_SET:
            return "live"
        if _READER_MANAGED_FILE_RE.fullmatch(name):
            return "legacy"
        return None
    if parent == base / _READER_PINS_SUBDIR:
        if _READER_MANAGED_FILE_RE.fullmatch(name):
            return "pin"
        return None
    return None


def _write_reader_markdown(
    out_dir: Path,
    *,
    agent_tag: str,
    session_id: str,
    mode: str,
    markdown_text: str,
    pinned: bool = False,
    now: float | None = None,
) -> Path:
    md_bytes = markdown_text.encode("utf-8")
    if pinned:
        target_dir = out_dir / _READER_PINS_SUBDIR
        digest8 = hashlib.sha256(md_bytes).hexdigest()[:8]
        filename = f"{_safe_agent_filename(agent_tag)}-{_short_sid_filename(session_id)}-{mode}-{digest8}.md"
    else:
        target_dir = out_dir
        filename = _READER_LIVE_SLOT_NAMES[mode]

    target_dir.mkdir(parents=True, exist_ok=True)
    md_path = target_dir / filename

    needs_write = True
    if md_path.is_file() and not md_path.is_symlink():
        try:
            st = md_path.stat()
            if (st.st_mode & 0o200) != 0 and md_path.read_bytes() == md_bytes:
                needs_write = False
        except OSError:
            needs_write = True

    if needs_write:
        tmp_path = target_dir / f".tmp-{filename}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        try:
            tmp_path.write_bytes(md_bytes)
            os.chmod(tmp_path, _READER_FILE_MODE)
            os.replace(tmp_path, md_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    try:
        if now is not None:
            os.utime(md_path, (now, now))
        elif not needs_write:
            os.utime(md_path, None)
    except OSError:
        pass

    _prune_reader_cache(out_dir, keep_path=md_path, now=now)
    return md_path


def _resolve_markdown_app(
    app: str | None,
    env: Mapping[str, str],
) -> str:
    raw = (app or "").strip()
    if raw:
        return raw
    return (env.get("AIPANE_MARKDOWN_APP") or "").strip()


def _build_opener_command(
    md_path: Path,
    app: str,
    *,
    platform: str | None = None,
) -> list[str]:
    plat = sys.platform if platform is None else platform
    target = str(md_path)
    if plat == "darwin":
        if app:
            return ["open", "-a", app, target]
        return ["open", target]
    if app:
        return [app, target]
    return ["xdg-open", target]


def _format_open_banner(
    item: Any,
    *,
    mode: str,
    app: str,
    opened: bool,
    running: bool,
    turns: int,
    pinned: bool = False,
    degraded_notice: str | None = None,
) -> str:
    tag = item.agent_alias or item.agent
    if pinned:
        verb = "Pinned" if opened else "Saved pinned"
    else:
        verb = "Opened" if opened else "Saved"
    if mode == "session":
        turn_word = "turn" if turns == 1 else "turns"
        detail = f"{turns} {turn_word}, running" if running else f"{turns} {turn_word}"
        what = f"session ({detail})"
    else:
        what = "last reply (running)" if running else "last reply"
    via = f" in {app}" if (opened and app) else ""
    base = f"{verb} [{tag} · {item.coord}] {what}{via}"
    if degraded_notice:
        return f"{base} — {degraded_notice}"
    return base


def open_pane_session(
    target: str | None = None,
    *,
    mode: str = "last",
    pinned: bool = False,
    include_superseded: bool = False,
    app: str | None = None,
    output_dir: str | Path | None = None,
    open_viewer: bool = True,
    display: bool = True,
    home: Path | None = None,
    environment: dict[str, str] | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any], int]:
    """Export a live tmux AI pane's last reply or full session to Markdown and open it."""
    import live_sessions

    if mode not in ("last", "session"):
        raise ValueError(f"unsupported mode: {mode!r}")
    if include_superseded and mode != "session":
        raise ValueError("--include-superseded is only supported with --mode session")

    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME") or str(Path.home()))).expanduser()
    raw_target = (target or "").strip()
    if raw_target == ".":
        lookup_target = env.get("TMUX_PANE") or "."
    else:
        lookup_target = raw_target or env.get("TMUX_PANE") or None

    if lookup_target and (lookup_target.startswith("%") or ":" in lookup_target):
        panes = live_sessions.list_live_panes(target=lookup_target, environment=env, home=home)
        item = panes[0] if panes else None
    else:
        panes = live_sessions.list_live_panes(environment=env, home=home)
        if lookup_target:
            try:
                item = live_sessions.resolve_pane_spec(
                    lookup_target, panes, current_pane_id=env.get("TMUX_PANE", "")
                )
            except (FileNotFoundError, ValueError):
                item = None
        else:
            item = next((p for p in panes if p.window_active and p.pane_active), None)

    def _fail(
        msg: str,
        *,
        pane_obj: Any = None,
        warnings: list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int]:
        if display:
            _tmux_display_message(msg, env)
        payload: dict[str, Any] = {
            "command": "open",
            "ok": False,
            "mode": mode,
            "banner": msg,
            "error": msg,
        }
        if pane_obj is not None:
            payload["pane"] = pane_obj.as_dict()
        if extra:
            payload.update(extra)
        if warnings:
            payload["warnings"] = warnings
        return payload, 1

    if item is None:
        return _fail(f"No live tmux pane found for {target or 'current pane'}")

    if not item.agent:
        return _fail(f"No AI agent in {item.coord} ({item.current_command})", pane_obj=item)

    tag = item.agent_alias or item.agent
    if not item.session_id:
        return _fail(f"{tag} in {item.coord} has no active session yet", pane_obj=item)

    warnings: list[str] = []
    degraded_notice: str | None = None
    expected_active_path = Path(item.active_path).expanduser() if item.active_path else None
    pane_is_active = item.activity in ("busy", "waiting")

    if mode == "last":
        last_res: _LastAssistantResult | None = None
        tried_active_path = False

        if (
            item.agent not in session_projection.INTRA_FILE_PROJECTION_AGENTS
            and expected_active_path is not None
            and expected_active_path.is_file()
            and not _is_zstd_path(expected_active_path)
        ):
            id_ok, _ = _validate_anchor_identity(
                expected_active_path, item.agent, item.session_id
            )
            if id_ok and (
                item.agent != "codex"
                or _codex_active_path_fast_scan_safe(item, expected_active_path)
            ):
                tried_active_path = True
                last_res = _scan_last_assistant_backward(item.agent, expected_active_path)

        if last_res is None:
            plans, plan_warnings = _resolve_pane_source_plans(item, env=env, home=home)
            warnings.extend(plan_warnings)
            if not plans:
                return _fail(
                    f"{tag} in {item.coord} session log not found",
                    pane_obj=item,
                    warnings=warnings,
                )

            if not tried_active_path:
                tail_plan = plans[-1]
                if (
                    tail_plan.sf.agent not in session_projection.INTRA_FILE_PROJECTION_AGENTS
                    and not _is_zstd_path(tail_plan.sf.path)
                    and not tail_plan.inherited_ranges
                    and not tail_plan.explicit_history_base
                ):
                    last_res = _scan_last_assistant_backward(
                        tail_plan.sf.agent,
                        tail_plan.sf.path,
                        max_ordinal_exclusive=tail_plan.end_ordinal_exclusive,
                        max_byte_offset_exclusive=tail_plan.end_byte_offset,
                    )

            if last_res is None:
                tagged_events, parse_warnings, degraded_notices = _collect_planned_reader_events(
                    plans,
                    is_live_active=pane_is_active,
                    active_session_id=item.session_id,
                )
                warnings.extend(parse_warnings)
                if degraded_notices:
                    degraded_notice = "; ".join(degraded_notices)
                last_res = _extract_last_assistant_from_events(tagged_events)

        if last_res is None:
            return _fail(
                f"{tag} in {item.coord} has no assistant reply yet",
                pane_obj=item,
                warnings=warnings,
            )

        running = pane_is_active or last_res.running_from_log
        fallback_mtime = _safe_file_mtime(last_res.source_path)
        markdown_text = _render_last_reply_markdown(
            item,
            last_res.text,
            ts=last_res.ts,
            fallback_mtime=fallback_mtime,
            running=running,
            degraded_notice=degraded_notice,
            prompt_text=last_res.prompt_text,
            prompt_ts=last_res.prompt_ts,
        )
        turns_count = 1
    else:
        plans, plan_warnings = _resolve_pane_source_plans(
            item, env=env, home=home, include_superseded=include_superseded
        )
        warnings.extend(plan_warnings)
        if not plans:
            return _fail(
                f"{tag} in {item.coord} session log not found",
                pane_obj=item,
                warnings=warnings,
            )

        tagged_events, parse_warnings, degraded_notices = _collect_planned_reader_events(
            plans,
            is_live_active=pane_is_active,
            include_superseded=include_superseded,
            active_session_id=item.session_id,
        )
        warnings.extend(parse_warnings)
        if degraded_notices:
            degraded_notice = "; ".join(degraded_notices)
        all_events = [ev for ev, _ in tagged_events]
        has_any_msg = any(
            ev.get("kind") in ("user", "assistant") and str(ev.get("text") or "").strip()
            for ev in all_events
        )
        if not has_any_msg:
            return _fail(
                f"{tag} in {item.coord} has no messages yet",
                pane_obj=item,
                warnings=warnings,
            )

        effective_events = [
            ev for ev in all_events if not ev.get("superseded") and not ev.get("unverified")
        ]
        has_effective_msg = any(
            ev.get("kind") in ("user", "assistant") and str(ev.get("text") or "").strip()
            for ev in effective_events
        )
        if not has_effective_msg:
            running_from_log = False
        else:
            last_asst_idx: int | None = None
            for i in range(len(effective_events) - 1, -1, -1):
                if (
                    effective_events[i].get("kind") == "assistant"
                    and str(effective_events[i].get("text") or "").strip()
                ):
                    last_asst_idx = i
                    break
            if last_asst_idx is None:
                running_from_log = True
            else:
                running_from_log = any(
                    ev.get("kind") in ("user", "tool_call")
                    for ev in effective_events[last_asst_idx + 1 :]
                )
        running = pane_is_active or running_from_log

        mtimes = [m for m in (_safe_file_mtime(p.sf.path) for p in plans) if m is not None]
        fallback_mtime = max(mtimes) if mtimes else None
        markdown_text, turns_count = _render_session_markdown(
            item,
            all_events,
            fallback_mtime=fallback_mtime,
            running=running,
            include_superseded=include_superseded,
            degraded_notice=degraded_notice,
        )

    resolved_app = _resolve_markdown_app(app, env)
    out_dir = _resolve_reader_output_dir(output_dir, env, resolved_home)
    try:
        md_path = _write_reader_markdown(
            out_dir,
            agent_tag=tag,
            session_id=item.session_id,
            mode=mode,
            markdown_text=markdown_text,
            pinned=pinned,
            now=now,
        )
    except OSError as exc:
        err_msg = f"Failed to write Markdown to {out_dir}: {clean_preview(str(exc), 120)}"
        return _fail(
            err_msg,
            pane_obj=item,
            warnings=warnings,
            extra={
                "app": resolved_app,
                "pinned": pinned,
                "opened": False,
                "running": running,
                "chars": len(markdown_text),
                "turns": turns_count,
            },
        )

    opened = False
    if open_viewer:
        cmd = _build_opener_command(md_path, resolved_app)
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            err_msg = f"Failed to open {resolved_app or cmd[0]}: {clean_preview(str(exc), 120)}"
            return _fail(
                err_msg,
                pane_obj=item,
                warnings=warnings,
                extra={
                    "path": str(md_path),
                    "app": resolved_app,
                    "pinned": pinned,
                    "opened": False,
                    "running": running,
                    "chars": len(markdown_text),
                    "turns": turns_count,
                },
            )
        if proc.returncode != 0:
            err_detail = clean_preview(proc.stderr or proc.stdout or "", 120)
            if err_detail:
                err_msg = f"Failed to open {resolved_app or cmd[0]}: {err_detail}"
            else:
                err_msg = f"Failed to open {resolved_app or cmd[0]} (exit {proc.returncode})"
            return _fail(
                err_msg,
                pane_obj=item,
                warnings=warnings,
                extra={
                    "path": str(md_path),
                    "app": resolved_app,
                    "pinned": pinned,
                    "opened": False,
                    "running": running,
                    "chars": len(markdown_text),
                    "turns": turns_count,
                },
            )
        opened = True

    banner = _format_open_banner(
        item,
        mode=mode,
        app=resolved_app,
        opened=opened,
        running=running,
        turns=turns_count,
        pinned=pinned,
        degraded_notice=degraded_notice,
    )
    if display:
        _tmux_display_message(banner, env)

    result: dict[str, Any] = {
        "command": "open",
        "ok": True,
        "mode": mode,
        "pinned": pinned,
        "path": str(md_path),
        "app": resolved_app,
        "opened": opened,
        "running": running,
        "chars": len(markdown_text),
        "turns": turns_count,
        "banner": banner,
        "pane": item.as_dict(),
    }
    if warnings:
        result["warnings"] = warnings
    return result, 0


_JXA_LIST_APP_WINDOWS = r"""
function run(argv) {
  const appName = argv[0];
  const se = Application("System Events");
  const procs = se.processes.whose({name: appName});
  if (procs.length === 0) {
    return JSON.stringify({running: false, windows: []});
  }
  const proc = procs[0];
  const wins = proc.windows();
  const rows = [];
  for (let i = 0; i < wins.length; i++) {
    const w = wins[i];
    let subrole = "";
    let docUri = "";
    let title = "";
    let edited = null;
    let hasClose = false;
    try { subrole = String(w.attributes.byName("AXSubrole").value() || ""); } catch (e) {}
    try { docUri = String(w.attributes.byName("AXDocument").value() || ""); } catch (e) {}
    try { title = String(w.name() || ""); } catch (e) {}
    try {
      const cb = w.attributes.byName("AXCloseButton").value();
      if (cb !== null && cb !== undefined) {
        hasClose = true;
        try {
          const ev = cb.attributes.byName("AXEdited").value();
          if (typeof ev === "boolean") edited = ev;
        } catch (e) {}
      }
    } catch (e) {}
    rows.push({subrole, doc_uri: docUri, title, edited, has_close: hasClose});
  }
  return JSON.stringify({running: true, windows: rows});
}
"""

_JXA_CLOSE_APP_WINDOWS = r"""
function run(argv) {
  const appName = argv[0];
  const targetList = JSON.parse(argv[1]);
  const targets = new Set(targetList);
  const se = Application("System Events");
  const procs = se.processes.whose({name: appName});
  if (procs.length === 0) {
    return JSON.stringify({running: false, closed_uris: [], failed_uris: []});
  }
  const proc = procs[0];
  const wins = proc.windows();
  const closed = [];
  const failed = [];
  for (let i = wins.length - 1; i >= 0; i--) {
    const w = wins[i];
    let subrole = "";
    let docUri = "";
    try { subrole = String(w.attributes.byName("AXSubrole").value() || ""); } catch (e) {}
    if (subrole !== "AXStandardWindow") continue;
    try { docUri = String(w.attributes.byName("AXDocument").value() || ""); } catch (e) {}
    if (!targets.has(docUri)) continue;
    try {
      const cb = w.attributes.byName("AXCloseButton").value();
      const edited = cb.attributes.byName("AXEdited").value();
      if (edited !== false) {
        failed.push(docUri);
        continue;
      }
      cb.actions.byName("AXPress").perform();
      closed.push(docUri);
    } catch (e) {
      failed.push(docUri);
    }
  }
  return JSON.stringify({running: true, closed_uris: closed, failed_uris: failed});
}
"""


def _run_jxa_json(script: str, args: Sequence[str], env: Mapping[str, str]) -> dict[str, Any]:
    proc = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", script, *args],
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        detail = clean_preview(proc.stderr or proc.stdout or f"exit {proc.returncode}", 160)
        raise RuntimeError(f"Accessibility query failed: {detail}")
    raw = (proc.stdout or "").strip()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid Accessibility response: {clean_preview(raw, 120)}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected Accessibility response format")
    return data


def _list_macos_app_windows(app_name: str, env: Mapping[str, str]) -> tuple[bool, list[dict[str, Any]]]:
    data = _run_jxa_json(_JXA_LIST_APP_WINDOWS, [app_name], env)
    running = bool(data.get("running"))
    windows = data.get("windows")
    if not isinstance(windows, list):
        windows = []
    return running, [w for w in windows if isinstance(w, dict)]


def _close_macos_app_windows(
    app_name: str, target_uris: Sequence[str], env: Mapping[str, str]
) -> tuple[list[str], list[str]]:
    if not target_uris:
        return [], []
    data = _run_jxa_json(
        _JXA_CLOSE_APP_WINDOWS,
        [app_name, json.dumps(list(target_uris), ensure_ascii=False)],
        env,
    )
    closed = [str(u) for u in (data.get("closed_uris") or []) if isinstance(u, str)]
    failed = [str(u) for u in (data.get("failed_uris") or []) if isinstance(u, str)]
    return closed, failed


def clean_reader_windows(
    *,
    app: str | None = None,
    output_dir: str | Path | None = None,
    include_pins: bool = False,
    dry_run: bool = False,
    display: bool = True,
    home: Path | None = None,
    environment: dict[str, str] | None = None,
    platform: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Close managed reader windows in the viewer app (macOS) and remove orphaned legacy snapshots."""
    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME") or str(Path.home()))).expanduser()
    resolved_app = _resolve_markdown_app(app, env)
    out_dir = _resolve_reader_output_dir(output_dir, env, resolved_home)
    plat = sys.platform if platform is None else platform

    def _fail(msg: str, *, extra: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
        if display:
            _tmux_display_message(msg, env)
        payload: dict[str, Any] = {
            "command": "open",
            "action": "clean",
            "ok": False,
            "app": resolved_app,
            "output_dir": str(out_dir),
            "include_pins": include_pins,
            "dry_run": dry_run,
            "banner": msg,
            "error": msg,
        }
        if extra:
            payload.update(extra)
        return payload, 1

    app_running = False
    matched_uris: list[str] = []
    matched_paths: list[str] = []
    closed_uris: list[str] = []
    failed_uris: list[str] = []
    still_open_keys: set[Path] = set()
    skipped_edited = 0
    skipped_unverified = 0
    skipped_pins = 0

    if plat == "darwin":
        if not resolved_app:
            return _fail(
                "No Markdown viewer app configured for --clean (set --app or AIPANE_MARKDOWN_APP)"
            )
        try:
            app_running, raw_windows = _list_macos_app_windows(resolved_app, env)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return _fail(
                f"Cannot inspect {resolved_app} windows: {clean_preview(str(exc), 120)}"
            )

        uri_to_key: dict[str, Path] = {}
        seen_target_uris: set[str] = set()
        for win in raw_windows:
            if win.get("subrole") != "AXStandardWindow":
                continue
            doc_uri = str(win.get("doc_uri") or "")
            parsed_path = _parse_file_uri_to_path(doc_uri)
            if parsed_path is None:
                continue
            kind = _classify_reader_path(parsed_path, out_dir)
            if kind is None:
                continue
            key = _path_cache_key(parsed_path.parent) / parsed_path.name
            if kind == "pin" and not include_pins:
                skipped_pins += 1
                still_open_keys.add(key)
                continue
            edited = win.get("edited")
            has_close = bool(win.get("has_close"))
            if edited is True:
                skipped_edited += 1
                still_open_keys.add(key)
                continue
            if edited is not False or not has_close:
                skipped_unverified += 1
                still_open_keys.add(key)
                continue
            uri_to_key[doc_uri] = key
            if doc_uri not in seen_target_uris:
                seen_target_uris.add(doc_uri)
                matched_uris.append(doc_uri)
                matched_paths.append(str(key))

        if not dry_run and matched_uris:
            try:
                closed_uris, failed_uris = _close_macos_app_windows(
                    resolved_app, matched_uris, env
                )
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                return _fail(
                    f"Cannot close {resolved_app} windows: {clean_preview(str(exc), 120)}",
                    extra={"matched_windows": len(matched_uris)},
                )
            closed_set = set(closed_uris)
            for uri in matched_uris:
                if uri not in closed_set:
                    still_open_keys.add(uri_to_key[uri])

    # Identify and remove orphaned legacy hashed snapshots (and pins only if include_pins).
    # Never delete files that still have an open/skipped window behind them.
    files_to_remove: list[Path] = []
    if out_dir.is_dir():
        try:
            for entry in out_dir.iterdir():
                if not entry.is_file() or entry.is_symlink():
                    continue
                if _classify_reader_path(entry, out_dir) != "legacy":
                    continue
                key = _path_cache_key(entry.parent) / entry.name
                if key in still_open_keys:
                    continue
                files_to_remove.append(entry)
        except OSError:
            pass
        if include_pins:
            pins_dir = out_dir / _READER_PINS_SUBDIR
            if pins_dir.is_dir() and not pins_dir.is_symlink():
                try:
                    for entry in pins_dir.iterdir():
                        if not entry.is_file() or entry.is_symlink():
                            continue
                        if _classify_reader_path(entry, out_dir) != "pin":
                            continue
                        key = _path_cache_key(entry.parent) / entry.name
                        if key in still_open_keys:
                            continue
                        files_to_remove.append(entry)
                except OSError:
                    pass

    removed_files: list[str] = []
    if not dry_run:
        for path in files_to_remove:
            try:
                path.unlink(missing_ok=True)
                removed_files.append(str(path))
            except OSError:
                pass

    win_count = len(matched_uris) if dry_run else len(closed_uris)
    file_count = len(files_to_remove) if dry_run else len(removed_files)
    win_word = "window" if win_count == 1 else "windows"
    file_word = "cached file" if file_count == 1 else "cached files"

    notes: list[str] = []
    if skipped_edited:
        notes.append(f"skipped {skipped_edited} edited")
    if skipped_unverified:
        notes.append(f"skipped {skipped_unverified} unverified")
    if failed_uris:
        notes.append(f"{len(failed_uris)} close failed")
    note_suffix = f" ({', '.join(notes)})" if notes else ""

    if dry_run:
        if win_count == 0 and file_count == 0:
            banner = f"Nothing to clean for {resolved_app or 'reader'}{note_suffix}"
        else:
            parts: list[str] = []
            if win_count:
                parts.append(f"{win_count} reader {win_word} in {resolved_app}")
            if file_count:
                parts.append(f"{file_count} {file_word}")
            banner = f"Would clean {' and '.join(parts)}{note_suffix}"
    else:
        if win_count == 0 and file_count == 0:
            banner = f"No reader windows or legacy files to clean{note_suffix}"
        else:
            parts = []
            if win_count:
                parts.append(f"{win_count} reader {win_word} in {resolved_app}")
            if file_count:
                parts.append(f"{file_count} {file_word}")
            banner = f"Cleaned {' and '.join(parts)}{note_suffix}"

    if display:
        _tmux_display_message(banner, env)

    result: dict[str, Any] = {
        "command": "open",
        "action": "clean",
        "ok": True,
        "app": resolved_app,
        "app_running": app_running,
        "output_dir": str(out_dir),
        "include_pins": include_pins,
        "dry_run": dry_run,
        "windows_matched": len(matched_uris),
        "windows_closed": len(closed_uris),
        "windows_failed": len(failed_uris),
        "skipped_edited": skipped_edited,
        "skipped_unverified": skipped_unverified,
        "skipped_pins": skipped_pins,
        "files_matched": len(files_to_remove),
        "files_removed": len(removed_files),
        "matched_paths": matched_paths,
        "removed_files": removed_files,
        "banner": banner,
    }
    return result, 0


def _extract_turn_from_record(agent: str, rec: dict[str, Any], line_no: int) -> dict[str, Any] | None:
    """Extract a single compact user/assistant preview turn from a decoded JSONL record."""
    if agent == "codex":
        if rec.get("type") == "response_item":
            p = rec.get("payload")
            if isinstance(p, dict) and p.get("type") == "message" and p.get("role") in ("user", "assistant"):
                txt = extract_text_from_content(p.get("content"))
                if p.get("role") == "user" and is_noise_user_text(txt):
                    return None
                if txt.strip():
                    return {"line": line_no, "kind": p["role"], "text": clean_preview(txt, 300)}
    elif agent == "antigravity":
        t = rec.get("type")
        if t == "USER_INPUT":
            txt = str(rec.get("content", ""))
            m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", txt, re.S)
            if m:
                txt = m.group(1)
            if txt.strip():
                return {"line": line_no, "kind": "user", "text": clean_preview(txt, 300)}
        elif t == "PLANNER_RESPONSE":
            txt = str(rec.get("content", ""))
            if txt.strip():
                return {"line": line_no, "kind": "assistant", "text": clean_preview(txt, 300)}
    elif agent == "claude":
        t = rec.get("type")
        msg = rec.get("message")
        if isinstance(msg, dict):
            if t == "user" and not rec.get("isMeta"):
                txt = extract_text_from_content(msg.get("content"))
                if txt.strip() and not is_noise_user_text(txt):
                    return {"line": line_no, "kind": "user", "text": clean_preview(txt, 300)}
            elif t == "assistant":
                txt = extract_text_from_content(msg.get("content") or [])
                if txt.strip():
                    return {"line": line_no, "kind": "assistant", "text": clean_preview(txt, 300)}
    elif agent == "pi":
        if rec.get("type") == "message":
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                txt = extract_text_from_content(msg.get("content"))
                if msg.get("role") == "user" and is_noise_user_text(txt):
                    return None
                if txt.strip():
                    return {"line": line_no, "kind": msg["role"], "text": clean_preview(txt, 300)}
    elif agent == "dsh":
        t = rec.get("type")
        data = rec.get("data")
        if isinstance(data, dict):
            if t == "user/message":
                src = data.get("source")
                if isinstance(src, dict) and src.get("kind") == "user":
                    txt = extract_text_from_content(data.get("content"))
                    if txt.strip() and not is_noise_user_text(txt):
                        return {"line": line_no, "kind": "user", "text": clean_preview(txt, 300)}
            elif t == "assistant/message":
                raw_msg = data.get("message")
                msg = raw_msg if isinstance(raw_msg, dict) else data
                txt = extract_text_from_content(msg.get("content"))
                if txt.strip():
                    return {"line": line_no, "kind": "assistant", "text": clean_preview(txt, 300)}
    elif agent == "kimi":
        t = rec.get("type")
        if t == "context.append_message":
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                txt = extract_text_from_content(msg.get("content"))
                if txt.strip() and (msg.get("role") != "user" or not is_noise_user_text(txt)):
                    return {"line": line_no, "kind": msg["role"], "text": clean_preview(txt, 300)}
        elif t == "context.append_loop_event":
            ev = rec.get("event")
            if isinstance(ev, dict) and ev.get("type") == "content.part":
                part = ev.get("part")
                if isinstance(part, dict) and part.get("type") == "text":
                    txt = str(part.get("text") or "")
                    if txt.strip():
                        return {"line": line_no, "kind": "assistant", "text": clean_preview(txt, 300)}
        else:
            role = rec.get("role")
            if role in ("user", "assistant"):
                txt = extract_text_from_content(rec.get("content"))
                if txt.strip() and (role != "user" or not is_noise_user_text(txt)):
                    return {"line": line_no, "kind": role, "text": clean_preview(txt, 300)}
    elif agent == "mcode":
        msg = rec.get("message")
        if isinstance(msg, dict):
            role = msg.get("role")
            if role == "user":
                txt = _extract_mcode_user_text(msg)
                if txt.strip() and not is_noise_user_text(txt):
                    return {"line": line_no, "kind": "user", "text": clean_preview(txt, 300)}
            elif role == "assistant":
                txt = _extract_mcode_assistant_text(msg.get("content"))
                if txt.strip():
                    return {"line": line_no, "kind": "assistant", "text": clean_preview(txt, 300)}
    return None


def _read_bounded_head_turns(
    plan: _SourcePlan,
    limit: int,
    *,
    max_lines: int = 4000,
) -> tuple[list[dict[str, Any]], bool]:
    """Read up to `limit` opening turns, returning `(turns, hit_eof)`."""
    sf = plan.sf
    if sf.agent == "grok":
        evs, _, _, _, _ = _parse_timeline_events_with_stats(sf.agent, sf.path, full=False)
        turns = [e for e in evs if e.get("kind") in ("user", "assistant")]
        return turns[:limit], len(turns) <= limit

    turns: list[dict[str, Any]] = []
    byte_offset = 0
    hit_eof = True
    for idx, raw in enumerate(iter_raw_bytes_lines(sf.path), 1):
        line_start = byte_offset
        byte_offset += len(raw)
        if plan.end_byte_offset is not None and line_start >= plan.end_byte_offset:
            break
        if plan.end_byte_offset is not None and line_start < plan.end_byte_offset < byte_offset:
            break
        if idx > max_lines:
            hit_eof = False
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if (
            sf.agent == "codex"
            and plan.end_ordinal_exclusive is not None
            and isinstance(rec.get("ordinal"), int)
            and not isinstance(rec.get("ordinal"), bool)
            and rec["ordinal"] >= plan.end_ordinal_exclusive
        ):
            continue
        ev = _extract_turn_from_record(sf.agent, rec, idx)
        if ev is not None:
            turns.append(ev)
            if len(turns) >= limit:
                hit_eof = False
                break
    return turns, hit_eof


_ESCAPED_FIELD_VALUE_RE = re.compile(
    rb'"(?:type|role|sessionUpdate)"\s*:\s*"[^"]*\\u'
)


def _line_may_be_turn(agent: str, raw: bytes) -> bool:
    """Cheap byte-level candidate pre-filter so trailing metadata lines do not evict turns."""
    if agent == "codex":
        if b'"response_item"' in raw and b'"message"' in raw:
            return True
    elif agent == "dsh":
        if (
            b'"user/message"' in raw
            or b'"assistant/message"' in raw
            or b'"user\\/message"' in raw
            or b'"assistant\\/message"' in raw
        ):
            return True
    elif agent == "claude":
        if b'"user"' in raw or b'"assistant"' in raw:
            return True
    elif agent == "pi":
        if b'"message"' in raw and (b'"user"' in raw or b'"assistant"' in raw):
            return True
    elif agent == "antigravity":
        if b'"USER_INPUT"' in raw or b'"PLANNER_RESPONSE"' in raw:
            return True
    elif agent == "kimi":
        if b'"user"' in raw or b'"assistant"' in raw or b'"content.part"' in raw:
            return True
    elif agent == "mcode":
        if b'"message"' in raw and (b'"user"' in raw or b'"assistant"' in raw):
            return True
    else:
        return True
    # Only fall back to JSON decoding for `\uXXXX` escapes inside structural
    # type/role fields, so ANSI escapes (`\u001b`) inside tool output never flood
    # the bounded candidate ring and evict real turns.
    return bool(b"\\u" in raw and _ESCAPED_FIELD_VALUE_RE.search(raw))


def _read_bounded_tail_turns(
    plan: _SourcePlan,
    limit: int,
    *,
    chunk_bytes: int = 512 * 1024,
    max_scan_bytes: int = 16 * 1024 * 1024,
) -> tuple[list[dict[str, Any]], bool]:
    """Read up to `limit` latest effective turns, returning `(turns, truncated_by_budget)`."""
    sf = plan.sf
    if limit <= 0:
        return [], False

    if sf.agent == "grok":
        evs, _, _, _, _ = _parse_timeline_events_with_stats(
            sf.agent,
            sf.path,
            full=False,
            max_ordinal_exclusive=plan.end_ordinal_exclusive,
            max_byte_offset_exclusive=plan.end_byte_offset,
        )
        turns = [e for e in evs if e.get("kind") in ("user", "assistant")]
        return turns[-limit:], False

    if _is_zstd_path(sf.path):
        # Keep a fixed-size deque of trailing candidate turn lines so metadata bursts
        # (e.g. hundreds of token_count lines) never evict real user/assistant turns,
        # while large compressed logs still stay bounded to O(limit) JSON parses.
        ring_cap = max(limit * 16, 128)
        ring: deque[tuple[int, bytes]] = deque(maxlen=ring_cap)
        evicted = False
        byte_offset = 0
        try:
            for idx, raw in enumerate(iter_raw_bytes_lines(sf.path), 1):
                line_start = byte_offset
                byte_offset += len(raw)
                if plan.end_byte_offset is not None and line_start >= plan.end_byte_offset:
                    break
                if plan.end_byte_offset is not None and line_start < plan.end_byte_offset < byte_offset:
                    break
                if not raw.strip() or not _line_may_be_turn(sf.agent, raw):
                    continue
                if len(ring) == ring_cap:
                    evicted = True
                ring.append((idx, raw))
        except (OSError, RuntimeError):
            return [], False
        rev_turns: list[dict[str, Any]] = []
        for idx, raw in reversed(ring):
            line = raw.decode("utf-8", errors="replace").strip()
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if (
                sf.agent == "codex"
                and plan.end_ordinal_exclusive is not None
                and isinstance(rec.get("ordinal"), int)
                and not isinstance(rec.get("ordinal"), bool)
                and rec["ordinal"] >= plan.end_ordinal_exclusive
            ):
                continue
            ev = _extract_turn_from_record(sf.agent, rec, idx)
            if ev is not None:
                rev_turns.append(ev)
                if len(rev_turns) >= limit:
                    break
        rev_turns.reverse()
        return rev_turns, (evicted and len(rev_turns) < limit)

    try:
        file_size = sf.path.stat().st_size
    except OSError:
        return [], False
    end_pos = min(file_size, plan.end_byte_offset) if plan.end_byte_offset is not None else file_size
    if end_pos <= 0:
        return [], False

    # Step backwards in bounded chunks so a huge trailing metadata/screenshot line
    # (e.g. 5 MiB token_count) is stepped cleanly without parsing the entire file.
    rev_turns = []
    scanned = 0
    pos = end_pos
    pending = b""
    truncated_by_budget = False
    try:
        with sf.path.open("rb") as fh:
            while pos > 0 and len(rev_turns) < limit:
                if scanned >= max_scan_bytes:
                    truncated_by_budget = True
                    break
                step = min(chunk_bytes, pos, max_scan_bytes - scanned)
                pos -= step
                scanned += step
                fh.seek(pos)
                data = fh.read(step) + pending
                parts = data.split(b"\n")
                pending = parts[0]
                for raw in reversed(parts[1:]):
                    stripped_b = raw.strip()
                    if not stripped_b:
                        continue
                    try:
                        rec = json.loads(stripped_b.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if (
                        sf.agent == "codex"
                        and plan.end_ordinal_exclusive is not None
                        and isinstance(rec.get("ordinal"), int)
                        and not isinstance(rec.get("ordinal"), bool)
                        and rec["ordinal"] >= plan.end_ordinal_exclusive
                    ):
                        continue
                    ev = _extract_turn_from_record(sf.agent, rec, 0)
                    if ev is not None:
                        rev_turns.append(ev)
                        if len(rev_turns) >= limit:
                            break
            if pos == 0 and len(rev_turns) < limit and pending.strip():
                try:
                    rec = json.loads(pending.decode("utf-8", errors="replace").strip())
                    if isinstance(rec, dict) and not (
                        sf.agent == "codex"
                        and plan.end_ordinal_exclusive is not None
                        and isinstance(rec.get("ordinal"), int)
                        and not isinstance(rec.get("ordinal"), bool)
                        and rec["ordinal"] >= plan.end_ordinal_exclusive
                    ):
                        ev = _extract_turn_from_record(sf.agent, rec, 1)
                        if ev is not None:
                            rev_turns.append(ev)
                except Exception:
                    pass
    except OSError:
        return [], False

    rev_turns.reverse()
    return rev_turns[-limit:], (truncated_by_budget and len(rev_turns) < limit)


def _shorten_home(path_str: str, home: Path) -> str:
    if not path_str:
        return ""
    home_str = str(home)
    if path_str == home_str:
        return "~"
    if path_str.startswith(home_str + os.sep):
        return "~" + path_str[len(home_str):]
    return path_str


def _valid_abs_cwd(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s.startswith("file://"):
        s = urllib.parse.unquote(urllib.parse.urlparse(s).path)
    if s and os.path.isabs(s):
        return s
    return None


def resolve_session_cwd(
    agent: str,
    session_id: str,
    *,
    path: Path | str | None = None,
    home: Path | None = None,
    environment: dict[str, str] | None = None,
) -> str | None:
    """Resolve a closed CLI session's workspace cwd lazily on demand."""
    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME", str(Path.home())))).expanduser()
    try:
        sid_clean, norm_hint = parse_session_ref(session_id, agent or None)
    except ValueError:
        return None
    if not sid_clean or sid_clean.startswith("ide/"):
        return None
    try:
        norm_agent = normalize_agents([norm_hint])[0] if norm_hint else ""
    except ValueError:
        return None
    if not norm_agent:
        return None

    direct_path: Path | None = None
    if path:
        cand = Path(path).expanduser()
        if cand.is_file():
            direct_path = cand

    if norm_agent == "antigravity":
        try:
            import agy_sessions
        except ImportError:
            return None
        agy_home = (
            (resolved_home / ".gemini" / "antigravity-cli")
            if home is not None
            else agy_sessions.cli_home(env)
        )
        try:
            binding = agy_sessions._read(agy_sessions.session_path(sid_clean, agy_home))
            if isinstance(binding, dict):
                cwd = _valid_abs_cwd(binding.get("cwd"))
                if cwd:
                    return cwd
        except Exception:
            pass
        try:
            index = agy_sessions.conversation_index(agy_home)
            item = index.get(sid_clean)
            summary = item.get("summary") if isinstance(item, dict) else None
            if isinstance(summary, dict):
                raw_paths = (
                    summary.get("WorkspaceURIs")
                    or summary.get("workspaces")
                    or summary.get("workspacePaths")
                    or []
                )
                if isinstance(raw_paths, list):
                    cands: list[str] = []
                    for entry in raw_paths:
                        raw_val = (
                            entry.get("workspaceFolderAbsoluteUri")
                            or entry.get("workspacePath")
                            or entry.get("path")
                            if isinstance(entry, dict)
                            else entry
                        )
                        parsed = _valid_abs_cwd(raw_val)
                        if parsed:
                            cands.append(parsed)
                    for c in cands:
                        if Path(c).is_dir():
                            return c
                    if cands:
                        return cands[0]
        except Exception:
            pass
        return None

    if norm_agent == "mcode":
        data_root = (
            (_mcode_data_root_from_path(direct_path) if direct_path else None)
            or _mcode_home(resolved_home, environment=env)
        )
        rows = _load_mcode_sqlite_sessions(data_root)
        row = rows.get(sid_clean)
        if isinstance(row, dict):
            for key in ("workspace_dir", "project_workspace_dir"):
                cwd = _valid_abs_cwd(row.get(key))
                if cwd:
                    return cwd
        if direct_path is not None:
            manifest = direct_path.parent / "manifest.json"
            if manifest.is_file():
                try:
                    obj = json.loads(manifest.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(obj, dict):
                        for key in ("workspaceDir", "workspace_dir", "cwd"):
                            cwd = _valid_abs_cwd(obj.get(key))
                            if cwd:
                                return cwd
                except (OSError, ValueError):
                    pass
        return None

    if norm_agent == "kimi":
        if direct_path is not None:
            state_cands: list[Path] = []
            if len(direct_path.parts) >= 3 and direct_path.parents[1].name == "agents":
                state_cands.append(direct_path.parents[2] / "state.json")
            state_cands.append(direct_path.parent / "state.json")
            for sp in state_cands:
                if sp.is_file():
                    try:
                        obj = json.loads(sp.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(obj, dict):
                            for key in ("cwd", "workDir", "work_dir"):
                                cwd = _valid_abs_cwd(obj.get(key))
                                if cwd:
                                    return cwd
                    except (OSError, ValueError):
                        pass
        roots: list[Path] = []
        for env_key in ("KIMI_CODE_HOME", "KIMI_HOME"):
            val = env.get(env_key)
            if val:
                roots.append(Path(val).expanduser())
        if not roots:
            roots = [resolved_home / ".kimi-code", resolved_home / ".kimi"]
        for root in roots:
            index_path = root / "session_index.jsonl"
            if not index_path.is_file():
                continue
            try:
                raw_lines = index_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for raw in reversed(raw_lines):
                if sid_clean not in raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("deleted") is True:
                    continue
                if not _kimi_id_matches(str(entry.get("sessionId") or ""), sid_clean):
                    continue
                for key in ("cwd", "workDir", "work_dir"):
                    cwd = _valid_abs_cwd(entry.get(key))
                    if cwd:
                        return cwd
                sdir = entry.get("sessionDir")
                if isinstance(sdir, str) and sdir:
                    sp = Path(sdir).expanduser() / "state.json"
                    if sp.is_file():
                        try:
                            obj = json.loads(sp.read_text(encoding="utf-8", errors="replace"))
                            if isinstance(obj, dict):
                                for key in ("cwd", "workDir", "work_dir"):
                                    cwd = _valid_abs_cwd(obj.get(key))
                                    if cwd:
                                        return cwd
                        except (OSError, ValueError):
                            pass
                break
        return None

    # File-backed agents: codex, claude, dsh, grok, pi
    if direct_path is None:
        if norm_agent == "codex":
            chome = _codex_home(resolved_home, environment=env)
            try:
                sqlite_rows, _ = codex_sessions.query_sqlite_rollout_paths_detailed(sid_clean, chome)
                for _, cand in sqlite_rows:
                    if cand.is_file():
                        direct_path = cand
                        break
            except Exception:
                pass
        if direct_path is None:
            try:
                sources = resolve_session_sources(
                    session_id=sid_clean,
                    agent=norm_agent,
                    include_children=False,
                    home=resolved_home,
                    environment=env,
                )
                if sources and sources[0].path.is_file():
                    direct_path = sources[0].path
            except Exception:
                return None

    if direct_path is None or not direct_path.is_file():
        return None

    if norm_agent == "codex":
        try:
            meta, _ = codex_sessions.read_rollout_meta_detailed(direct_path, max_lines=5)
            if isinstance(meta, dict):
                return _valid_abs_cwd(meta.get("cwd"))
        except Exception:
            pass
        return None

    if norm_agent in ("dsh", "pi"):
        hdr = read_first_json(direct_path)
        if isinstance(hdr, dict):
            return _valid_abs_cwd(hdr.get("cwd"))
        return None

    if norm_agent == "grok":
        summary_path = direct_path.parent / "summary.json"
        if summary_path.is_file():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(summary, dict):
                    info = summary.get("info")
                    if isinstance(info, dict):
                        cwd = _valid_abs_cwd(info.get("cwd"))
                        if cwd:
                            return cwd
                    cwd = _valid_abs_cwd(summary.get("cwd"))
                    if cwd:
                        return cwd
            except (OSError, ValueError):
                pass
        return _valid_abs_cwd(urllib.parse.unquote(direct_path.parent.parent.name))

    if norm_agent == "claude":
        for line in iter_head_lines(direct_path, max_lines=40, max_bytes=524288):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(obj, dict):
                cwd = _valid_abs_cwd(obj.get("cwd"))
                if cwd:
                    return cwd
        return None

    return None


def render_preview(
    *,
    kind: str,
    pane_id: str = "",
    agent: str = "",
    session_id: str = "",
    lines: int = 38,
    home: Path | None = None,
    environment: dict[str, str] | None = None,
    columns: int | None = None,
    session_path: Path | str | None = None,
    session_paths: Sequence[Path | str] | None = None,
    subtitle: str | None = None,
) -> str:
    """Render ANSI-friendly human preview text for the fzf session picker."""
    import live_sessions

    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME", str(Path.home())))).expanduser()
    use_color = "NO_COLOR" not in env
    dim = "\033[2m" if use_color else ""
    bold = "\033[1m" if use_color else ""
    cyan = "\033[36m" if use_color else ""
    green = "\033[32m" if use_color else ""
    yellow = "\033[33m" if use_color else ""
    red = "\033[31m" if use_color else ""
    reset = "\033[0m" if use_color else ""
    rule_width = max(16, columns) if (columns is not None and columns > 0) else 56

    header_parts: list[str] = []
    if kind == "live" and pane_id and pane_id != "-":
        panes = live_sessions.list_live_panes(target=pane_id, environment=env, home=home)
        p = panes[0] if panes else None
        if p:
            tag = p.agent_alias or p.agent or p.current_command
            status_suffix = ""
            if p.activity == "waiting":
                status_suffix = f"  {bold}{red}? Needs input{reset}"
            elif p.activity == "busy":
                status_suffix = f"  {bold}{yellow}* Running{reset}"
            header_line1 = f"{bold}{cyan}{tag}{reset}  {bold}{p.coord}{reset} [{p.window_name}]{status_suffix}"
            if columns is not None and columns > 0:
                import tui_picker

                header_line1 = tui_picker.cell(header_line1, max(20, columns - 7)).rstrip()
            header_parts.append(header_line1)
            if p.agent or p.session_id:
                if p.title:
                    header_parts.append(f"{bold}Title:{reset} {p.title}")
                if p.session_id:
                    sid_base = f"SID: {p.session_id}"
                    auth_part = f"  ({p.authority})" if p.authority else ""
                    if columns is not None and columns > 0 and len(sid_base) + len(auth_part) > columns:
                        sid_line = sid_base
                    else:
                        sid_line = sid_base + auth_part
                else:
                    sid_line = "SID: (pending)"
                header_parts.append(f"{dim}{sid_line}{reset}")
            else:
                header_parts.append(f"{dim}CMD: {p.current_command or tag}{reset}")
            header_parts.append(f"{dim}CWD: {_shorten_home(p.cwd, resolved_home)}{reset}")
        else:
            header_parts.append(f"{bold}{cyan}{agent}{reset}  {pane_id}")
            if session_id:
                header_parts.append(f"{dim}SID: {session_id}{reset}")
        header_parts.append(f"{dim}{'─' * rule_width}{reset}")

        cap_cmd = [*live_sessions._tmux_command(env), "capture-pane", "-ep", "-t", pane_id]
        try:
            proc = subprocess.run(cap_cmd, capture_output=True, text=True, env=env, timeout=2, check=False)
            if proc.returncode == 0:
                raw_lines = proc.stdout.splitlines()
                while raw_lines and not re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw_lines[-1]).strip():
                    raw_lines.pop()
                body = raw_lines[-lines:] if raw_lines else [f"{dim}(empty screen){reset}"]
            else:
                body = [f"{dim}(pane capture unavailable){reset}"]
        except (OSError, subprocess.SubprocessError):
            body = [f"{dim}(pane capture timed out){reset}"]
        return "\n".join([*header_parts, *body])

    # Disk / IDE session preview
    sid_clean, norm_agent = parse_session_ref(session_id, agent or None)
    if subtitle:
        header_line1 = f"{bold}{cyan}{agent or norm_agent or 'session'}{reset}  {dim}{subtitle}{reset}"
        if columns is not None and columns > 0:
            import tui_picker

            header_line1 = tui_picker.cell(header_line1, max(20, columns - 7)).rstrip()
        header_parts.append(header_line1)
        header_parts.append(f"{dim}SID: {sid_clean}{reset}")
    else:
        label = f"{agent or norm_agent or 'session'}  {sid_clean}"
        header_parts.append(f"{bold}{cyan}{label}{reset}")
    header_parts.append(f"{dim}{'─' * rule_width}{reset}")
    try:
        plans: list[_SourcePlan] = []
        direct_candidates: list[Path] = []
        if session_paths:
            direct_candidates = [Path(p).expanduser() for p in session_paths if p]
        elif session_path:
            direct_candidates = [Path(session_path).expanduser()]

        target_agent_fast = normalize_agents([norm_agent])[0] if norm_agent else ""
        if direct_candidates and target_agent_fast:
            for sp in direct_candidates:
                try:
                    if not sp.is_file():
                        continue
                    st = sp.stat()
                except OSError:
                    continue
                sf = SessionFile(target_agent_fast, sid_clean, sp, st.st_mtime, st.st_size)
                plans.append(_SourcePlan(sf=sf, expected_inode=(st.st_dev, st.st_ino)))

        if not plans:
            meta_cache: dict[Any, dict[str, Any] | None] = {}
            rollout_index: dict[str, Path] = {}
            try:
                primary_sources = resolve_session_sources(
                    session_id=sid_clean,
                    agent=norm_agent,
                    include_children=False,
                    home=home,
                    environment=env,
                    meta_cache=meta_cache,
                    rollout_index=rollout_index,
                )
                target_agent = primary_sources[0].agent
            except FileNotFoundError:
                fallback_agent = normalize_agents([norm_agent])[0] if norm_agent else None
                if fallback_agent in (None, "codex"):
                    chome = _codex_home(home, environment=env)
                    alt, _ = codex_sessions.resolve_committed_head_detailed(
                        sid_clean,
                        chome,
                        verify_header=True,
                        rollout_index=rollout_index,
                        meta_cache=meta_cache,
                        sqlite_only=True,
                    )
                    if alt is None:
                        sqlite_rows, _ = codex_sessions.query_sqlite_rollout_paths_detailed(
                            sid_clean, chome
                        )
                        for _, sqlite_cand in sqlite_rows:
                            alt = codex_sessions.resolve_alternate_rollout_path(
                                sqlite_cand, chome, rollout_index=rollout_index, expected_sid=sid_clean
                            )
                            if alt is not None:
                                break
                    if alt is not None:
                        primary_sources = []
                        target_agent = "codex"
                    else:
                        raise
                else:
                    raise
            _, _, plans = _plan_session_sources(
                sid_clean,
                target_agent,
                primary_sources,
                home=home,
                environment=env,
                include_superseded=False,
                meta_cache=meta_cache,
                rollout_index=rollout_index,
            )
        body_lines: list[str] = []
        shown: list[dict[str, Any]] = []
        tail_truncated = False
        if plans and all(
            p.sf.agent in session_projection.INTRA_FILE_PROJECTION_AGENTS for p in plans
        ):
            turns: list[dict[str, Any]] = []
            for plan in plans:
                sf = plan.sf
                projection = session_projection.project_source_file(
                    sf.agent, sf.path, sf.session_id, is_live_active=False
                )
                evs, _, _, _, _ = _parse_timeline_events_with_stats(
                    sf.agent,
                    sf.path,
                    full=False,
                    projection=projection,
                    include_superseded=False,
                    expected_sid=sf.session_id,
                    require_header=plan.require_header,
                    expected_inode=plan.expected_inode,
                )
                turns.extend(e for e in evs if e.get("kind") in ("user", "assistant"))
            if len(turns) <= 10:
                shown = turns
            else:
                shown = [
                    *turns[:3],
                    {"kind": "gap", "text": f"… {len(turns) - 8} turns omitted …"},
                    *turns[-5:],
                ]
        elif len(plans) == 1:
            head_turns, hit_eof = _read_bounded_head_turns(plans[0], 11)
            if hit_eof:
                shown = head_turns
                if len(shown) > 10:
                    shown = [*shown[:3], {"kind": "gap", "text": f"… {len(shown) - 8} turns omitted …"}, *shown[-5:]]
            else:
                tail_turns, tail_truncated = _read_bounded_tail_turns(plans[0], 5)
                gap_msg = "… tail preview truncated (large non-text records) …" if tail_truncated else "… middle turns omitted …"
                shown = [*head_turns[:3], {"kind": "gap", "text": gap_msg}, *tail_turns]
        elif plans:
            head_turns = []
            hit_eof_all = True
            for plan in plans:
                need = 11 - len(head_turns)
                if need <= 0:
                    hit_eof_all = False
                    break
                seg_head, seg_eof = _read_bounded_head_turns(plan, need)
                head_turns.extend(seg_head)
                if not seg_eof:
                    hit_eof_all = False
                    break

            if hit_eof_all:
                if len(head_turns) <= 10:
                    shown = head_turns
                else:
                    shown = [
                        *head_turns[:3],
                        {"kind": "gap", "text": f"… {len(head_turns) - 8} turns omitted …"},
                        *head_turns[-5:],
                    ]
            else:
                tail_turns = []
                for plan in reversed(plans):
                    need = 5 - len(tail_turns)
                    if need <= 0:
                        break
                    seg_tail, seg_trunc = _read_bounded_tail_turns(plan, need)
                    if seg_trunc:
                        tail_truncated = True
                    tail_turns = [*seg_tail, *tail_turns]
                gap_text = (
                    f"… across {len(plans)} segments (tail preview truncated) …"
                    if tail_truncated
                    else f"… across {len(plans)} segments …"
                )
                shown = [*head_turns[:3], {"kind": "gap", "text": gap_text}, *tail_turns[-5:]]

        for ev in shown:
            ek = ev.get("kind")
            txt = str(ev.get("text") or "").strip()
            if ek == "user":
                body_lines.append(f"{bold}{green}USER{reset}  {txt}")
            elif ek == "assistant":
                body_lines.append(f"{bold}{yellow}ASST{reset}  {txt}")
            elif ek == "gap":
                body_lines.append(f"{dim}{txt}{reset}")
        if not body_lines:
            body_lines.append(f"{dim}(no text messages recorded yet){reset}")
    except Exception as exc:
        body_lines = [f"{dim}(preview unavailable: {exc}){reset}"]
    return "\n".join([*header_parts, *body_lines])


def audit_session_storage_drift(
    *,
    home: Path | None = None,
    days: int = 14,
    environment: dict[str, str] | None = None,
    check_live_panes: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Read-only storage-layout drift check for aipane-doctor.

    Independently compares filename-derived IDs against authoritative headers,
    flags unreadable/oversized/malformed headers and SQLite query failures,
    verifies Codex state_*.sqlite rollout coverage (including compressed or
    archived counterparts and missing recent rows), validates Pi headers, and
    optionally checks live tmux panes against their own storage_root.
    """
    env = dict(os.environ if environment is None else environment)
    resolved_home = (home or Path(env.get("HOME", str(Path.home())))).expanduser()
    issues: list[dict[str, str]] = []
    meta_cache: dict[Any, dict[str, Any] | None] = {}

    codex_home = _codex_home(resolved_home, environment=env)
    codex_files = discover_agent_files(
        "codex",
        home=resolved_home,
        codex_home=codex_home,
        environment=env,
        verify_headers=False,
    )
    hot_codex, _ = prune_by_time(list(codex_files), days, False, now=now)

    codex_by_resolved: dict[Path, SessionFile] = {}
    codex_by_canonical: dict[Path, SessionFile] = {}
    rollout_index: dict[str, Path] = {}
    _populate_rollout_index_from_files(codex_home, codex_files, rollout_index)
    for sf in codex_files:
        codex_by_resolved[_path_cache_key(sf.path)] = sf
        codex_by_canonical[codex_sessions.rollout_canonical_key(sf.path, codex_home=codex_home)] = sf

    for sf in hot_codex:
        fn_sid, _ = codex_sessions.extract_filename_ids(sf.path)
        meta, err = codex_sessions.read_rollout_meta_detailed(sf.path, max_lines=1)
        if err is not None or meta is None:
            issues.append(
                {
                    "severity": "error",
                    "code": f"codex_header_{err or 'missing_meta'}",
                    "message": f"{sf.path}: failed to verify Codex session_meta header ({err or 'missing_meta'})",
                }
            )
            continue
        meta_cache[_meta_cache_key(sf.path)] = meta
        if fn_sid is not None and meta["sid"] != fn_sid:
            issues.append(
                {
                    "severity": "error",
                    "code": "codex_sid_drift",
                    "message": (
                        f"{sf.path}: filename session_id={fn_sid} "
                        f"differs from session_meta.payload.id={meta['sid']}"
                    ),
                }
            )

    recent_sqlite, sqlite_errors = codex_sessions.query_recent_sqlite_rollouts_detailed(
        codex_home, days=days, now=now
    )
    for err_msg in sqlite_errors:
        issues.append(
            {
                "severity": "error",
                "code": "codex_sqlite_query_failed",
                "message": f"Codex state sqlite query failed: {err_msg}",
            }
        )

    codex_roots_resolved = [
        _path_cache_key(r) for r in codex_sessions.codex_session_roots(codex_home, existing_only=True)
    ]

    def _in_codex_roots(p: Path) -> bool:
        rp = _path_cache_key(p)
        for root_p in codex_roots_resolved:
            try:
                if rp.is_relative_to(root_p):
                    return True
            except (ValueError, AttributeError):
                if str(rp).startswith(str(root_p) + os.sep):
                    return True
        return False

    checked_sqlite = 0
    for tid, rpath in recent_sqlite:
        checked_sqlite += 1
        actual = (
            rpath
            if rpath.is_file()
            else codex_sessions.resolve_alternate_rollout_path(
                rpath, codex_home, rollout_index=rollout_index
            )
        )
        if actual is None:
            issues.append(
                {
                    "severity": "error",
                    "code": "codex_sqlite_rollout_missing",
                    "message": (
                        f"Codex state sqlite thread {tid} points to missing rollout {rpath} "
                        "(no plain, compressed, or archived counterpart found)"
                    ),
                }
            )
            continue
        r_resolved = _path_cache_key(actual)
        matched = codex_by_resolved.get(r_resolved)
        if matched is None and _in_codex_roots(actual):
            r_canonical = codex_sessions.rollout_canonical_key(actual, codex_home=codex_home)
            matched = codex_by_canonical.get(r_canonical)
        if matched is None:
            issues.append(
                {
                    "severity": "error",
                    "code": "codex_sqlite_rollout_uncovered",
                    "message": (
                        f"Codex state sqlite thread {tid} points to existing file {actual} "
                        "not discovered by aipane-sessions"
                    ),
                }
            )
        # Always verify the header of the actual file SQLite points to directly —
        # never substitute another file's header or fall back to filename SID.
        akey = _meta_cache_key(actual)
        if akey in meta_cache and meta_cache[akey] is not None:
            meta, hdr_err = meta_cache[akey], None
        else:
            meta, hdr_err = codex_sessions.read_rollout_meta_detailed(actual, max_lines=1)
            if hdr_err is None and meta is not None:
                meta_cache[akey] = meta
        if hdr_err is not None or meta is None:
            issues.append(
                {
                    "severity": "error",
                    "code": "codex_sqlite_rollout_header_invalid",
                    "message": (
                        f"Codex state sqlite thread {tid} points to rollout {actual} "
                        f"with unverifiable header ({hdr_err or 'missing_meta'})"
                    ),
                }
            )
        elif meta["sid"] != tid:
            issues.append(
                {
                    "severity": "error",
                    "code": "codex_sqlite_sid_mismatch",
                    "message": (
                        f"Codex state sqlite thread {tid} rollout {actual} "
                        f"has authoritative session_id={meta['sid']}"
                    ),
                }
            )

    pi_files = discover_agent_files("pi", home=resolved_home, environment=env, verify_headers=False)
    hot_pi, _ = prune_by_time(list(pi_files), days, False, now=now)
    for sf in hot_pi:
        fn_uuids = UUID_RE.findall(sf.path.stem)
        fn_sid = fn_uuids[0] if fn_uuids else None
        hdr = read_first_json(sf.path)
        if _is_dsh_session_header(hdr):
            continue
        if not hdr or hdr.get("type") != "session" or not isinstance(hdr.get("id"), str) or not hdr.get("id"):
            issues.append(
                {
                    "severity": "error",
                    "code": "pi_header_invalid",
                    "message": f"{sf.path}: missing or invalid Pi session header",
                }
            )
            continue
        hdr_id = hdr["id"]
        if fn_sid and hdr_id != fn_sid:
            issues.append(
                {
                    "severity": "error",
                    "code": "pi_sid_drift",
                    "message": (
                        f"{sf.path}: filename session_id={fn_sid} "
                        f"differs from session header id={hdr_id}"
                    ),
                }
            )

    checked_live = 0
    if check_live_panes:
        import live_sessions

        panes = live_sessions.list_live_panes(
            only_agents=True, environment=env, home=resolved_home
        )
        codex_root_maps: dict[Path, dict[Path, SessionFile]] = {
            _path_cache_key(codex_home): codex_by_resolved
        }
        other_agent_maps: dict[str, dict[Path, SessionFile]] = {}

        for pane in panes:
            if not pane.active_path:
                continue
            ap = Path(pane.active_path).expanduser()
            if not ap.is_file():
                continue
            checked_live += 1
            ap_res = _path_cache_key(ap)
            if pane.agent == "codex":
                pane_chome = (
                    Path(pane.storage_root).expanduser()
                    if pane.storage_root
                    else codex_home
                )
                chome_key = _path_cache_key(pane_chome)
                if chome_key not in codex_root_maps:
                    root_map: dict[Path, SessionFile] = {}
                    for sf in discover_agent_files(
                        "codex",
                        home=resolved_home,
                        codex_home=pane_chome,
                        environment=env,
                        verify_headers=False,
                    ):
                        root_map[_path_cache_key(sf.path)] = sf
                    codex_root_maps[chome_key] = root_map
                matched = codex_root_maps[chome_key].get(ap_res)
                if matched is not None:
                    meta = _cached_codex_meta(matched.path, meta_cache)
                    matched_sid = meta["sid"] if meta else matched.session_id
                else:
                    matched_sid = ""
            else:
                if pane.agent not in other_agent_maps:
                    agent_map: dict[Path, SessionFile] = {}
                    for sf in discover_agent_files(
                        pane.agent, home=resolved_home, environment=env, verify_headers=True
                    ):
                        agent_map[_path_cache_key(sf.path)] = sf
                    other_agent_maps[pane.agent] = agent_map
                matched = other_agent_maps[pane.agent].get(ap_res)
                matched_sid = matched.session_id if matched is not None else ""

            if matched is None:
                issues.append(
                    {
                        "severity": "error",
                        "code": "live_pane_active_path_uncovered",
                        "message": (
                            f"Live pane {pane.coord} ({pane.agent}:{pane.session_id}) writes {ap} "
                            "which is not covered by static discovery"
                        ),
                    }
                )
            elif pane.session_id and matched_sid != pane.session_id:
                issues.append(
                    {
                        "severity": "error",
                        "code": "live_pane_sid_mismatch",
                        "message": (
                            f"Live pane {pane.coord} active file {ap} resolved to {pane.session_id} "
                            f"via runtime but {matched_sid} via static discovery"
                        ),
                    }
                )

    return {
        "checked_codex_files": len(hot_codex),
        "checked_sqlite_rollouts": checked_sqlite,
        "checked_pi_files": len(hot_pi),
        "checked_live_panes": checked_live,
        "issues": issues,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aipane-sessions",
        description="Zero-index local session discovery, live tmux topology, search, and export across 8 AI CLIs.",
    )
    sub = p.add_subparsers(dest="subcmd", required=True)

    p_panes = sub.add_parser("panes", help="List live tmux panes with resolved AI session IDs")
    scope_group = p_panes.add_mutually_exclusive_group()
    scope_group.add_argument("--window", action="store_true", help="List panes in the current tmux window (default)")
    scope_group.add_argument("--siblings", action="store_true", help="List other AI panes in the current tmux window")
    scope_group.add_argument("--all", action="store_true", help="List all live AI panes across the tmux server")
    p_panes.add_argument("--pane", help="Resolve one pane specifier ('.', '1', '4.1', '0:4.1', '%%510')")
    p_panes.add_argument("--include-non-agents", action="store_true", help="Include non-AI panes (shell, yazi, etc.)")

    p_list = sub.add_parser("list", help="List recent sessions by mtime")
    p_list.add_argument("--agent", action="append", help="Filter by agent (repeatable or comma-separated)")
    p_list.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    p_list.add_argument("--all", action="store_true", help="Include all historical sessions")
    p_list.add_argument("--limit", type=int, default=20, help="Max sessions to return (default: 20)")

    p_find = sub.add_parser("find", help="Search session content with time-window pruning")
    p_find.add_argument("pattern", help="Regex pattern (or literal with --fixed)")
    p_find.add_argument("--agent", action="append", help="Filter by agent (repeatable or comma-separated)")
    p_find.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    p_find.add_argument("--all", action="store_true", help="Scan full cold history")
    p_find.add_argument("--limit", type=int, default=20, help="Max hits to return (default: 20)")
    p_find.add_argument("--fixed", action="store_true", help="Treat pattern as literal string (-F)")
    p_find.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    p_find.add_argument("--all-matches-per-session", action="store_true", help="Return multiple hits per session")

    p_read = sub.add_parser("read", help="Read timeline or export full logs for a session ID or live pane")
    p_read.add_argument("session_id", nargs="?", help="Exact session ID, '<agent>:<id>', or omit with --pane")
    p_read.add_argument("--pane", help="Resolve live tmux pane ('.', '1', '4.1', '0:4.1', '%%510') instead of passing session_id")
    p_read.add_argument("--agent", help="Optional agent disambiguator")
    p_read.add_argument("--view", choices=("timeline", "export"), default="timeline", help="Output mode (default: timeline)")
    p_read.add_argument("--full", action="store_true", help="Include full untruncated timeline text and all events")
    p_read.add_argument("--no-children", action="store_true", help="Do not follow child sessions")
    p_read.add_argument(
        "--include-superseded",
        action="store_true",
        help="Include superseded records from rolled-back or branched sessions (Codex, Antigravity, Grok, Kimi, Pi, Claude)",
    )
    p_read.add_argument("--output-dir", help="Target export directory (must not exist)")
    p_read.add_argument(
        "--max-events",
        type=int,
        default=None,
        help="Max timeline events per source (default: 120; unlimited with --full)",
    )

    p_yank = sub.add_parser("yank", help="Copy a live tmux pane's current AI session ref ('<agent>:<id>') to the clipboard")
    p_yank.add_argument("target", nargs="?", help="Optional pane ID or coordinate (defaults to current pane)")
    p_yank.add_argument("--format", choices=("ref", "raw"), default="ref", help="Copy '<agent>:<id>' or raw ID (default: ref)")
    p_yank.add_argument("--no-display", action="store_true", help="Suppress tmux status-line confirmation message")

    p_open = sub.add_parser(
        "open",
        help="Export a live tmux AI pane's last reply or full session to Markdown and open it",
    )
    p_open.add_argument("target", nargs="?", help="Optional pane ID or coordinate (defaults to current pane)")
    p_open.add_argument(
        "--mode",
        choices=("last", "session"),
        default="last",
        help="Export paired last prompt and assistant reply, or full session conversation (default: last)",
    )
    p_open.add_argument(
        "--pin",
        action="store_true",
        help="Write to a separate writable pinned snapshot in pins/ instead of reusing the live slot",
    )
    p_open.add_argument(
        "--include-superseded",
        action="store_true",
        help="With --mode session, include superseded/rewound turns (Codex, Antigravity, Grok, Kimi, Pi, Claude) in folded <details> blocks",
    )
    p_open.add_argument(
        "--clean",
        action="store_true",
        help="Close managed reader windows in the viewer app (macOS) and remove orphaned legacy snapshots",
    )
    p_open.add_argument(
        "--include-pins",
        action="store_true",
        help="With --clean, also close pinned snapshot windows and delete clean pinned files",
    )
    p_open.add_argument(
        "--dry-run",
        action="store_true",
        help="With --clean, report what would be closed/removed without making changes",
    )
    p_open.add_argument(
        "--app",
        default=None,
        help="Markdown viewer app name (defaults to AIPANE_MARKDOWN_APP or OS default opener)",
    )
    p_open.add_argument(
        "--output-dir",
        default=None,
        help="Directory for generated Markdown files (defaults to AIPANE_READER_DIR or ~/.cache/aipane/reader)",
    )
    p_open.add_argument(
        "--no-open",
        action="store_true",
        help="Write the Markdown file without launching a viewer app",
    )
    p_open.add_argument(
        "--no-display",
        action="store_true",
        help="Suppress tmux status-line confirmation message",
    )

    p_preview = sub.add_parser("preview", help=argparse.SUPPRESS)
    p_preview.add_argument("--kind", choices=("live", "disk"), default="live")
    p_preview.add_argument("--pane", default="")
    p_preview.add_argument("--agent", default="")
    p_preview.add_argument("--sid", default="")
    p_preview.add_argument("--lines", type=int, default=None)
    p_preview.add_argument("--columns", type=int, default=None)
    p_preview.add_argument("--path", default="")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcmd == "panes":
            scope = "all" if args.all else ("siblings" if args.siblings else "window")
            result = list_live_pane_sessions(
                scope=scope,
                pane=args.pane,
                include_non_agents=args.include_non_agents,
            )
        elif args.subcmd == "list":
            result = list_sessions(
                agents=args.agent, days=args.days, scan_all=args.all, limit=args.limit
            )
        elif args.subcmd == "find":
            result = find_sessions(
                pattern=args.pattern,
                agents=args.agent,
                days=args.days,
                scan_all=args.all,
                limit=args.limit,
                fixed=args.fixed,
                case_sensitive=args.case_sensitive,
                all_matches_per_session=args.all_matches_per_session,
            )
        elif args.subcmd == "yank":
            result, code = yank_pane_session(
                target=args.target,
                fmt=args.format,
                display=not args.no_display,
            )
            print(json.dumps(result, ensure_ascii=False))
            return code
        elif args.subcmd == "open":
            if args.clean:
                if args.pin:
                    raise ValueError("--clean cannot be combined with --pin")
                if args.include_superseded:
                    raise ValueError("--clean cannot be combined with --include-superseded")
                if args.target:
                    raise ValueError("--clean does not accept a pane target")
                result, code = clean_reader_windows(
                    app=args.app,
                    output_dir=args.output_dir,
                    include_pins=args.include_pins,
                    dry_run=args.dry_run,
                    display=not args.no_display,
                )
            else:
                if args.include_pins or args.dry_run:
                    raise ValueError("--include-pins and --dry-run require --clean")
                result, code = open_pane_session(
                    target=args.target,
                    mode=args.mode,
                    pinned=args.pin,
                    include_superseded=args.include_superseded,
                    app=args.app,
                    output_dir=args.output_dir,
                    open_viewer=not args.no_open,
                    display=not args.no_display,
                )
            print(json.dumps(result, ensure_ascii=False))
            return code
        elif args.subcmd == "preview":
            env_cols_raw = os.environ.get("FZF_PREVIEW_COLUMNS", "")
            env_lines_raw = os.environ.get("FZF_PREVIEW_LINES", "")
            preview_cols = args.columns
            if preview_cols is None and env_cols_raw.isdigit():
                preview_cols = int(env_cols_raw)
            preview_lines = args.lines
            if preview_lines is None:
                if env_lines_raw.isdigit() and int(env_lines_raw) > 0:
                    raw_pl = int(env_lines_raw)
                    preview_lines = max(8, raw_pl - 6) if args.kind == "live" else raw_pl
                else:
                    preview_lines = 38
            print(
                render_preview(
                    kind=args.kind,
                    pane_id=args.pane,
                    agent=args.agent,
                    session_id=args.sid,
                    lines=preview_lines,
                    columns=preview_cols,
                    session_path=args.path or None,
                )
            )
            return 0
        else:
            result = read_session(
                session_id=args.session_id,
                agent=args.agent,
                view=args.view,
                include_children=not args.no_children,
                output_dir=args.output_dir,
                max_events=args.max_events,
                full=args.full,
                pane=args.pane,
                include_superseded=args.include_superseded,
            )
    except (FileNotFoundError, FileExistsError, ValueError, RuntimeError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

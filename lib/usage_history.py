"""Fast, mtime-cached local usage history scanner across aipane's 8 AI CLIs.

Counts recently used `(tool, route, model)` pairs within a rolling window (default
30 days) using aipane's existing session discovery and identity parsers, without
reading message bodies or triggering network calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
from typing import Any

import agent_identity as aid
import agent_sessions as ases
import agy_catalog
import agy_sessions
import model_catalog as mc


DEFAULT_DAYS = 30
DEFAULT_PER_AGENT_LIMIT = 80
_CACHE_VERSION = 2
_CACHE_MAX_ENTRIES = 2500
_TAIL_BYTES = 131_072
_HEAD_BYTES = 65_536

_TOOL_TO_AGENT: dict[str, str] = {
    "c": "claude",
    "x": "codex",
    "d": "dsh",
    "g": "grok",
    "p": "pi",
    "k": "kimi",
    "a": "antigravity",
    "m": "mcode",
}


@dataclass(frozen=True)
class UsageStats:
    """Aggregated recent usage for a single launchable candidate."""

    count: int
    last_used: float


def cache_path(env: Mapping[str, str] | None = None) -> Path:
    return mc.state_root(env) / "all" / "usage-cache.json"


def _load_cache(env: Mapping[str, str]) -> dict[str, list[Any]]:
    try:
        data = json.loads(cache_path(env).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    cleaned: dict[str, list[Any]] = {}
    for k, v in entries.items():
        if isinstance(k, str) and isinstance(v, list) and len(v) == 4:
            cleaned[k] = v
    return cleaned


def _save_cache(entries: Mapping[str, list[Any]], env: Mapping[str, str]) -> None:
    items = sorted(entries.items(), key=lambda kv: int(kv[1][0] or 0), reverse=True)
    trimmed = dict(items[:_CACHE_MAX_ENTRIES])
    try:
        agy_catalog.atomic_write_json(
            cache_path(env),
            {"version": _CACHE_VERSION, "entries": trimmed},
        )
    except OSError:
        pass


def _home_dir(env: Mapping[str, str]) -> Path:
    raw = (env.get("HOME") or "").strip()
    return Path(raw) if raw else Path.home()


def _expand_home(raw: str, home: Path) -> Path:
    text = raw.strip()
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    return Path(os.path.expandvars(text))


def _discover_codex_recent(
    home: Path,
    env: Mapping[str, str],
    *,
    cutoff: float,
    now: float,
    days: int,
) -> list[tuple[str, Path, float]]:
    """Walk only `sessions/YYYY/MM/DD` directories covering the requested window."""
    cfg_raw = (env.get("CODEX_HOME") or "").strip()
    codex_home = _expand_home(cfg_raw, home) if cfg_raw else home / ".codex"
    sessions_root = codex_home / "sessions"
    if not sessions_root.is_dir():
        return []
    found: list[tuple[str, Path, float]] = []
    # Cover local and UTC date boundaries with a 1-day buffer on each side.
    end_dt = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=1)
    for offset in range(days + 3):
        day = end_dt - timedelta(days=offset)
        day_dir = sessions_root / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        if not day_dir.is_dir():
            continue
        try:
            with os.scandir(day_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".jsonl") or not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if st.st_mtime >= cutoff:
                        found.append((entry.name[:-6], Path(entry.path), st.st_mtime))
        except OSError:
            continue
    return found


def _parse_codex_fast(path: Path) -> tuple[str, str]:
    """Scan a Codex rollout JSONL in reverse, stopping at the first model line."""
    route = ""
    try:
        with path.open("rb") as stream:
            # The first event embeds instructions and may exceed the normal
            # head budget. Avoid reading any subsequent prompt into memory.
            first = stream.readline(1_048_576)
    except OSError:
        return "", ""
    if b'"session_meta"' in first:
        try:
            meta = json.loads(first)
        except ValueError:
            meta = {}
        if isinstance(meta, dict) and meta.get("type") == "session_meta":
            payload = meta.get("payload")
            if isinstance(payload, dict):
                route = str(payload.get("model_provider") or "")
    for line in aid._iter_lines_reverse(path):  # type: ignore[attr-defined]
        if "thread_settings_applied" not in line and '"turn_context"' not in line:
            continue
        mid = _codex_model_from_line(line)
        if mid:
            return ("" if route == "openai" else route), mid
    return "", ""


def _codex_model_from_line(line: str) -> str:
    try:
        obj = json.loads(line)
    except ValueError:
        return ""
    if not isinstance(obj, dict):
        return ""
    etype = obj.get("type")
    pl = obj.get("payload")
    if not isinstance(pl, dict):
        return ""
    if etype == "event_msg" and pl.get("type") == "thread_settings_applied":
        ts = pl.get("thread_settings")
        if isinstance(ts, dict) and isinstance(ts.get("model"), str):
            return ts["model"].strip()
    elif etype == "turn_context":
        if isinstance(pl.get("model"), str):
            return pl["model"].strip()
    return ""


def _parse_pi_fast(path: Path) -> tuple[str, str]:
    """Extract `(provider, modelId)` from the latest `model_change` event."""
    for line in reversed(aid._read_tail_lines(path, max_bytes=_TAIL_BYTES)):  # type: ignore[attr-defined]
        if '"model_change"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "model_change":
            mid = obj.get("modelId") or obj.get("model")
            prov = obj.get("provider") or ""
            if isinstance(mid, str) and mid.strip():
                return (prov.strip() if isinstance(prov, str) else ""), mid.strip()
    # Fallback to head when a long session had only one initial model_change.
    for line in aid._read_head_lines(path, max_bytes=_HEAD_BYTES):  # type: ignore[attr-defined]
        if '"model_change"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "model_change":
            mid = obj.get("modelId") or obj.get("model")
            prov = obj.get("provider") or ""
            if isinstance(mid, str) and mid.strip():
                return (prov.strip() if isinstance(prov, str) else ""), mid.strip()
    return "", ""


def _parse_agy_fast(sid: str, path: Path, home: Path, env: Mapping[str, str]) -> tuple[str, str]:
    """Read `(route, model)` from aipane's agy session binding, then compact transcript tail."""
    env_dict = dict(env)
    env_dict.setdefault("HOME", str(home))
    cli_home = agy_sessions.cli_home(env_dict)
    route = ""
    if sid and agy_sessions.SID.fullmatch(sid):
        binding = agy_sessions._read(agy_sessions.session_path(sid, cli_home, env_dict)) or {}  # type: ignore[attr-defined]
        if isinstance(binding, dict):
            raw_r = binding.get("route")
            if isinstance(raw_r, str):
                route = raw_r.strip().lower()
            raw_m = binding.get("model")
            if isinstance(raw_m, str) and raw_m.strip():
                return route or "plan", raw_m.strip()

    transcript = cli_home / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
    target = transcript if transcript.is_file() else path
    if not target.is_file():
        return route or "plan", ""
    for line in reversed(aid._read_tail_lines(target, max_bytes=262_144)):  # type: ignore[attr-defined]
        if "PLANNER_RESPONSE" not in line or '"model"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
            cand = obj.get("model")
            if isinstance(cand, str) and cand.strip():
                return route or "plan", cand.strip()
    return route or "plan", ""


def _parse_session_model(
    tool: str,
    sid: str,
    path: Path,
    *,
    home: Path,
    env: Mapping[str, str],
    mcode_db: Path,
) -> tuple[str, str]:
    if tool == "c":
        mid, _, _ = aid._parse_claude_transcript(path)  # type: ignore[attr-defined]
        return "", mid
    if tool == "x":
        return _parse_codex_fast(path)
    if tool == "g":
        mid, _, _ = aid._parse_grok_summary(path.parent / "summary.json")  # type: ignore[attr-defined]
        return "", mid
    if tool == "p":
        return _parse_pi_fast(path)
    if tool == "k":
        mid, _, _ = aid._parse_kimi_wire(path)  # type: ignore[attr-defined]
        return "", mid
    if tool == "d":
        mid, route, _ = aid._parse_dsh_session_zstd(path, include_provider=True)  # type: ignore[attr-defined]
        return route, mid
    if tool == "a":
        return _parse_agy_fast(sid, path, home, env)
    if tool == "m":
        mid, _, _, _ = aid.extract_mcode_identity(db_path=mcode_db, session_id=sid, prefer_usage=True)
        return "", mid
    return "", ""


def _stat_target(tool: str, sid: str, path: Path, home: Path, env: Mapping[str, str], mcode_db: Path) -> Path:
    if tool == "g":
        summary = path.parent / "summary.json"
        if summary.is_file():
            return summary
    if tool == "m" and mcode_db.is_file():
        wal = Path(str(mcode_db) + "-wal")
        try:
            if wal.stat().st_size:
                return wal
        except OSError:
            pass
        return mcode_db
    return path


def _mcode_db_path(env: Mapping[str, str], home: Path) -> Path:
    for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
        raw = (env.get(key) or "").strip()
        if raw:
            return _expand_home(raw, home) / "v2" / "sqlite" / "runtime-state.sqlite"
    return home / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"


def _match_candidate(
    tool: str,
    route: str,
    raw_model: str,
    by_tool: Mapping[str, Sequence[mc.ModelCandidate]],
) -> mc.ModelCandidate | None:
    cands = by_tool.get(tool)
    if not cands or not raw_model:
        return None
    norm_route = route.strip().lower()
    raw_low = raw_model.strip().lower()
    canon = mc.canonicalize_model_id(
        raw_model,
        provider=route,
        strip_max_effort=(tool == "a"),
    )

    def _route_matches(cand: mc.ModelCandidate) -> bool:
        if not norm_route:
            return cand.is_default_route
        return (
            cand.route.lower() == norm_route
            or cand.provider.lower() == norm_route
            or cand.route_label.lower() == norm_route
        )

    # 1. Exact model_id + matching route
    for c in cands:
        if c.model_id.lower() == raw_low and _route_matches(c):
            return c
    # For a known foreign route, never charge a namesake on another
    # provider for this session, even if an old model has been removed.
    if tool in ("x", "d", "m") and norm_route:
        return next((c for c in cands if c.canonical_id == canon and _route_matches(c)), None)
    # 2. Exact model_id (any route, default route preferred)
    exact_any = [c for c in cands if c.model_id.lower() == raw_low]
    if exact_any:
        return sorted(exact_any, key=lambda c: (0 if c.is_default_route else 1, c.key))[0]
    # 3. Canonical ID + matching route (merges agy slug vs display name, e.g. Neon variants)
    if canon:
        for c in cands:
            if c.canonical_id == canon and _route_matches(c):
                return c
        # 4. Canonical ID (any route, default route preferred)
        canon_any = [c for c in cands if c.canonical_id == canon]
        if canon_any:
            return sorted(canon_any, key=lambda c: (0 if c.is_default_route else 1, c.key))[0]
    return None


def scan_usage(
    catalog: mc.AggregatedCatalog,
    *,
    env: Mapping[str, str] | None = None,
    days: int = DEFAULT_DAYS,
    per_agent_limit: int = DEFAULT_PER_AGENT_LIMIT,
    now: float | None = None,
    use_cache: bool = True,
) -> dict[str, UsageStats]:
    """Return `{candidate.key: UsageStats}` for sessions in the last `days` days."""
    src_env = os.environ if env is None else env
    home = _home_dir(src_env)
    current = time.time() if now is None else now
    window_days = max(1, int(days))
    cutoff = current - window_days * 86400.0
    mcode_db = _mcode_db_path(src_env, home)

    by_tool: dict[str, list[mc.ModelCandidate]] = {}
    for group in catalog.groups:
        for cand in group.candidates:
            by_tool.setdefault(cand.tool, []).append(cand)

    cache: dict[str, list[Any]] = _load_cache(src_env) if use_cache else {}
    cache_dirty = False

    def _scan_one_tool(tool: str) -> tuple[str, list[tuple[str, str, float]], dict[str, list[Any]]]:
        agent = _TOOL_TO_AGENT.get(tool)
        if not agent or tool not in by_tool:
            return tool, [], {}
        records: list[tuple[str, Path, float]] = []
        if tool == "x":
            records = _discover_codex_recent(home, src_env, cutoff=cutoff, now=current, days=window_days)
        else:
            try:
                discovered = ases.discover_agent_files(
                    agent,
                    home=home,
                    environment=src_env,
                    verify_headers=False,
                )
            except Exception:
                return tool, [], {}
            for sf in discovered:
                if sf.mtime >= cutoff:
                    records.append((sf.session_id, sf.path, sf.mtime))
        records.sort(key=lambda item: item[2], reverse=True)
        records = records[:per_agent_limit]

        hits: list[tuple[str, str, float]] = []
        new_cache: dict[str, list[Any]] = {}
        for sid, path, mtime in records:
            target = _stat_target(tool, sid, path, home, src_env, mcode_db)
            cache_key = f"{tool}:{sid}:{target}"
            try:
                st = target.stat()
                mtime_ns = st.st_mtime_ns
                size = st.st_size
            except OSError:
                continue
            cached = cache.get(cache_key)
            if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                route, mid = str(cached[2]), str(cached[3])
            else:
                try:
                    route, mid = _parse_session_model(
                        tool, sid, path, home=home, env=src_env, mcode_db=mcode_db
                    )
                except Exception:
                    continue
                new_cache[cache_key] = [mtime_ns, size, route, mid]
            if mid:
                hits.append((route, mid, mtime))
        return tool, hits, new_cache

    tools = [t for t in catalog.installed_tools if t in by_tool]
    if not tools:
        return {}

    counts: dict[str, int] = {}
    last_seen: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(tools))) as pool:
        for tool, hits, updates in pool.map(_scan_one_tool, tools):
            if updates:
                cache.update(updates)
                cache_dirty = True
            for route, raw_model, mtime in hits:
                matched = _match_candidate(tool, route, raw_model, by_tool)
                if matched is None:
                    continue
                key = matched.key
                counts[key] = counts.get(key, 0) + 1
                if mtime > last_seen.get(key, 0.0):
                    last_seen[key] = mtime

    if use_cache and cache_dirty:
        _save_cache(cache, src_env)

    return {key: UsageStats(counts[key], last_seen[key]) for key in counts}


def format_relative_age(timestamp: float, *, now: float | None = None) -> str:
    if timestamp <= 0:
        return ""
    current = time.time() if now is None else now
    delta = max(0.0, current - timestamp)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)}m前"
    if delta < 86400:
        return f"{int(delta // 3600)}h前"
    return f"{int(delta // 86400)}d前"

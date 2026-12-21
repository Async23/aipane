#!/usr/bin/env python3
"""Deterministic 8-CLI + Swarm + Subagent + Git telemetry collector for aip-postmortem.

Pure Python 3.9+ standard library only (imports sibling ``schema`` only; zero repo-root
``lib/`` imports and zero third-party dependencies). Optional subprocess integrations
(``aipane-sessions``, ``aipane-identity``, ``git``, ``zstd``) are discovered strictly via
``shutil.which()`` with graceful pure-Python fallbacks.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence
from urllib.parse import unquote

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import schema  # noqa: E402

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class CollectionError(schema.PostmortemError):
    """Raised when telemetry collection fails for a fatal reason (exit 1)."""


_BASE_NOT_FOUND = getattr(schema, "TargetNotFoundError", CollectionError)


class TargetNotFoundError(_BASE_NOT_FOUND):  # type: ignore[misc,valid-type]
    """Raised when the requested target cannot be found or has no activity (exit 2)."""

    def __init__(
        self,
        message: str,
        candidates: Sequence[Any] | None = None,
    ) -> None:
        self.candidates = list(candidates or [])
        super().__init__(message)


class AmbiguousTargetError(CollectionError):
    """Raised when the root target cannot be uniquely resolved (exit 2)."""

    def __init__(
        self,
        candidates: Sequence[Any],
        message: str | None = None,
    ) -> None:
        self.candidates = list(candidates)
        if message is None:
            if not self.candidates:
                message = "Could not resolve a root session; specify --session or --pane."
            else:
                message = (
                    f"Ambiguous target ({len(self.candidates)} candidates); "
                    "specify --session <harness>:<id> or --pane <id>."
                )
        super().__init__(message)


# ---------------------------------------------------------------------------
# Constants & Harness Normalization
# ---------------------------------------------------------------------------

EPISODE_IDLE_GAP_S = 15 * 60  # >15 min idle gap partitions episodes
ROOT_BURST_IDLE_GAP_S = 5 * 60  # >5 min gap splits coordinator active bursts
SWARM_BURST_IDLE_GAP_S = 120.0  # >=2 min idle/wait splits swarm rounds cleanly
CACHE_MISS_SPIKE_THRESHOLD = 20_000
MAX_ERROR_SAMPLES = 5
MAX_SCAN_FILE_BYTES = 128 * 1024 * 1024  # 128 MiB safety cap per file

HARNESS_ALIASES: dict[str, str] = {
    "agy": "agy",
    "antigravity": "agy",
    "a": "agy",
    "codex": "codex",
    "x": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "c": "claude",
    "grok": "grok",
    "g": "grok",
    "kimi": "kimi",
    "kimi-code": "kimi",
    "k": "kimi",
    "dsh": "dsh",
    "deepseek": "dsh",
    "d": "dsh",
    "pi": "pi",
    "p": "pi",
    "mcode": "mcode",
    "minimax": "mcode",
    "minimax-code": "mcode",
    "m": "mcode",
    "other": "other",
}

ALL_PRIMARY_HARNESSES: tuple[str, ...] = (
    "agy",
    "codex",
    "claude",
    "grok",
    "kimi",
    "dsh",
    "pi",
    "mcode",
)

_AGY_EFFORT_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)-(?P<effort>xhigh|high|medium|low|max|minimal)$",
    re.IGNORECASE,
)
_AGY_STATUSLINE_EFFORT_RE = re.compile(
    r"^(?P<base>.+?)\s*\((?P<effort>xhigh|high|medium|low|max|minimal)\)\s*$",
    re.IGNORECASE,
)
_CLAUDE_EFFORT_CMD_RE = re.compile(
    r"<command-name>\s*/effort\s*</command-name>.*?<command-args>\s*([^<\s]+)",
    re.DOTALL | re.IGNORECASE,
)
_EXPLICIT_REF_RE = re.compile(
    r"\b(antigravity|agy|codex|claude|grok|kimi|dsh|pi|mcode):([A-Za-z0-9][A-Za-z0-9_-]{7,})\b",
    re.IGNORECASE,
)
_CODEX_RESUME_RE = re.compile(
    r"\bcodex\s+(?:exec\s+)?resume\s+([0-9a-f]{8,}(?:-[0-9a-f]{4,})+)\b",
    re.IGNORECASE,
)
_AIPANE_READ_RE = re.compile(
    r"\baipane-sessions\s+read\s+(?:--\S+\s+)*([A-Za-z0-9_.:-]{8,})\b"
)
# P2-05: Strict postmortem trigger detection (explicit command or direct invocation only,
# never arbitrary engineering tasks that merely mention "aip-postmortem" or "aipane-postmortem" in passing!)
_POSTMORTEM_CMD_RE = re.compile(
    r"^\s*(?:请用\s*|运行\s*|执行\s*|run\s+)?(?:/|\$)(?:aip|aipane)-postmortem(?:\b|$)",
    re.IGNORECASE,
)
_POSTMORTEM_DIRECT_ZH_RE = re.compile(
    r"^\s*(?:帮我|请帮我|麻烦|请|现在|直接|来)?(?:做个|做一次|写个|生成|跑个|跑一下)?(?:复盘(?:这次|刚才|本轮|一下|报告)?|给(?:这次|刚才|本轮)[^。\n]{0,16}复盘)",
    re.IGNORECASE,
)
_POSTMORTEM_DIRECT_EN_RE = re.compile(
    r"^\s*(?:please\s+)?(?:run|do|generate|write|create)\s+(?:a\s+|the\s+)?(?:aip-|aipane-)?postmortem\b",
    re.IGNORECASE,
)
_STEP_RANGE_RE = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*$")
_AGY_CREATED_RE = re.compile(r"Created At:\s*(\S+)")
_AGY_COMPLETED_RE = re.compile(r"Completed At:\s*(\S+)")
_EXIT_CODE_RE = re.compile(r"(?:Command exited with code|Process exited with code|exit code[:\s]+)\s*(-?\d+)", re.I)
_REDIRECT_PATH_RE = re.compile(
    r"(?:>>?|tee(?:\s+-a)?)\s+[\"']?((?:/|~/)[^\s\"'`|;&><\\\u3000-\u303f\uff00-\uffef]+)[\"']?"
)
_ARTIFACT_PATH_RE = re.compile(
    r"(?:^|[\s\"'`(])((?:/|~/)[^\s\"'`(),;<>\\\u3000-\u303f\uff00-\uffef]+?"
    r"(?:scratch/[^\s\"'`(),;<>\\\u3000-\u303f\uff00-\uffef]+|"
    r"brief[^\s\"'`(),;<>\\\u3000-\u303f\uff00-\uffef]*\.md|"
    r"panel_[^\s\"'`(),;<>\\\u3000-\u303f\uff00-\uffef]*\.(?:md|json)|"
    r"spec[^\s\"'`(),;<>\\\u3000-\u303f\uff00-\uffef]*\.md|"
    r"review[^\s\"'`(),;<>\\\u3000-\u303f\uff00-\uffef]*\.md))"
)
_POLLING_CMD_RE = re.compile(
    r"(?:\bsleep\s+\d+|\bwhile\s+.*sleep|\baipane-activity\s+inspect|\btmux\s+capture-pane)",
    re.IGNORECASE,
)
_FALLBACK_SECRET_RE = re.compile(
    r"(?:Authorization:\s*Bearer\s+\S{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{16,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AIzaSy[0-9A-Za-z_-]{16,}|"
    r"gh[po]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
    r"xox[baprs]-[0-9A-Za-z-]{10,}|\bAKIA[0-9A-Z]{16}\b|"
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----)",
    re.IGNORECASE,
)
_SWARM_MENTION_RE = re.compile(r"@([a-z0-9][a-z0-9_-]{0,23})\b")
_SWARM_ROLE_RE = re.compile(r"Swarm Worker\s*\(([^)]+)\)", re.IGNORECASE)
_UUID_LIKE_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
_CODEX_ROLLOUT_TS_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$"
)
_AGY_BRAIN_PATH_RE = re.compile(
    r"brain/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/(?:scratch|\.system_generated)/",
    re.IGNORECASE,
)
_CODEX_CONTEXT_PREFIXES = (
    "# agents.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<instructions>",
    "<collaboration_mode>",
)
_GIT_COMMIT_SHA_RE = re.compile(r"\[[^\]]+\s+([0-9a-f]{7,40})\]")
_REVIEW_CUE_RE = re.compile(r"(?:\breview\b|\baudit\b|\bcritique\b|代码审查|审查|复查|评审)", re.IGNORECASE)


def normalize_harness(raw: str | None) -> str:
    if not raw:
        return "other"
    return HARNESS_ALIASES.get(raw.strip().lower(), "other")


def _sanitize_text(text: str, home_dir: str | None = None) -> str:
    fn = getattr(schema, "sanitize_text", None)
    if callable(fn):
        return str(fn(text, home_dir=home_dir))
    cleaned = _FALLBACK_SECRET_RE.sub("[REDACTED]", str(text))
    if home_dir:
        cleaned = str(schema.redact_obj(cleaned, home_dir=home_dir))
    return cleaned


def _sanitize_obj(obj: Any, home_dir: str | None = None) -> Any:
    fn = getattr(schema, "sanitize_obj", None)
    if callable(fn):
        return fn(obj, home_dir=home_dir)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _sanitize_text(node, home_dir=home_dir)
        if isinstance(node, list):
            return [_walk(x) for x in node]
        if isinstance(node, tuple):
            return tuple(_walk(x) for x in node)
        if isinstance(node, dict):
            return {(_sanitize_text(k, home_dir=home_dir) if isinstance(k, str) else k): _walk(v) for k, v in node.items()}
        return node

    return _walk(obj)


# ---------------------------------------------------------------------------
# Environment & CLI Root Paths (P2-13)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class CLIRoots:
    home: Path
    agy: Path
    codex: Path
    claude: Path
    grok: Path
    kimi: Path
    dsh_sessions: Path
    pi_sessions: Path
    mcode: Path
    isolated: bool  # True only for test isolation (HOME overridden or AIPANE_POSTMORTEM_ISOLATED=1)
    custom_roots_set: bool  # True when non-default CLI home overrides are active (for find scan)


def _build_effective_env(env: Mapping[str, str] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    eff: dict[str, str] = {}
    if "PATH" in os.environ:
        eff["PATH"] = os.environ["PATH"]
    for k, v in env.items():
        if v is not None:
            eff[str(k)] = str(v)
    return eff


def _expand_env_path(val: str, home: Path) -> Path:
    s = val.strip()
    if s == "~":
        return home
    if s.startswith("~/"):
        return home / s[2:]
    return Path(s)


def resolve_cli_roots(env: Mapping[str, str]) -> CLIRoots:
    home_str = (env.get("HOME") or "").strip()
    home = Path(home_str) if home_str else Path.home()
    custom_any = False

    def _pick_first(vars_and_suffix: Sequence[tuple[str, tuple[str, ...]]], default_rel: tuple[str, ...]) -> Path:
        nonlocal custom_any
        for var_name, rel_suffix in vars_and_suffix:
            val = (env.get(var_name) or "").strip()
            if val:
                custom_any = True
                p = _expand_env_path(val, home)
                for part in rel_suffix:
                    p = p / part
                return p
        p = home
        for part in default_rel:
            p = p / part
        return p

    # Agy: AIPANE_POSTMORTEM_AGY_HOME > GEMINI_HOME(/antigravity-cli or direct brain/) > ~/.gemini/antigravity-cli
    agy_override = (env.get("AIPANE_POSTMORTEM_AGY_HOME") or "").strip()
    gemini_override = (env.get("GEMINI_HOME") or "").strip()
    if agy_override:
        custom_any = True
        agy = _expand_env_path(agy_override, home)
    elif gemini_override:
        custom_any = True
        gbase = _expand_env_path(gemini_override, home)
        if (gbase / "antigravity-cli").is_dir() or not (gbase / "brain").is_dir():
            agy = gbase / "antigravity-cli"
        else:
            agy = gbase
    else:
        agy = home / ".gemini" / "antigravity-cli"

    codex = _pick_first([("CODEX_HOME", ())], (".codex",))
    claude = _pick_first([("CLAUDE_CONFIG_DIR", ())], (".claude",))
    grok = _pick_first([("GROK_HOME", ())], (".grok",))
    kimi = _pick_first([("KIMI_CODE_HOME", ()), ("KIMI_HOME", ())], (".kimi-code",))
    dsh_sessions = _pick_first(
        [
            ("DSH_TUI_SESSION_ROOT", ()),
            ("DSH_SESSION_ROOT", ()),
            ("DSH_HOME", ("sessions",)),
        ],
        (".dsh", "sessions"),
    )
    pi_sessions = _pick_first(
        [
            ("PI_CODING_AGENT_SESSION_DIR", ()),
            ("PI_CODING_AGENT_DIR", ("sessions",)),
            ("PI_HOME", ("sessions",)),
        ],
        (".pi", "agent", "sessions"),
    )
    mcode = _pick_first([("MINIMAX_DATA_DIR", ())], (".minimax",))

    host_home = os.environ.get("HOME", "")
    home_overridden = bool(home_str and host_home and str(home) != host_home)
    explicit_isolated = (env.get("AIPANE_POSTMORTEM_ISOLATED") or "").strip().lower() in ("1", "true", "yes")
    # P2-13: Setting CODEX_HOME in production must NOT disable live sibling discovery!
    isolated = home_overridden or explicit_isolated

    return CLIRoots(
        home=home,
        agy=agy,
        codex=codex,
        claude=claude,
        grok=grok,
        kimi=kimi,
        dsh_sessions=dsh_sessions,
        pi_sessions=pi_sessions,
        mcode=mcode,
        isolated=isolated,
        custom_roots_set=custom_any,
    )


# ---------------------------------------------------------------------------
# Timestamp, Event-Date Local TZ & Sub-Second Helpers (P2-16, P2-17, Dogfood #2)
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _naive_local_to_utc(naive_dt: datetime) -> datetime:
    """Convert naive local datetime using its EXACT event-date DST rules (P2-16)."""
    return naive_dt.astimezone().astimezone(timezone.utc)


def _to_utc(dt: datetime | None, assume_local_if_naive: bool = False) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        if assume_local_if_naive:
            return _naive_local_to_utc(dt)
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_ts(value: Any, assume_local_if_naive: bool = False) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        if num > 1e14:  # microseconds
            num = num / 1e6
        elif num > 1e11:  # milliseconds
            num = num / 1e3
        try:
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        dt = schema.parse_iso_ts(value)
        if dt is not None:
            return _to_utc(dt, assume_local_if_naive=assume_local_if_naive)
    return None


def _fmt_iso(dt: datetime | None, *, local_tz: bool = True) -> str:
    """Format timezone-aware ISO-8601 timestamp preserving sub-second precision (P2-17, Dogfood #2)."""
    if dt is None:
        dt = _utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    target = dt.astimezone() if local_tz else dt.astimezone(timezone.utc)
    if target.microsecond:
        # Round to milliseconds cleanly
        return target.isoformat(timespec="milliseconds")
    return target.isoformat(timespec="seconds")


def _duration_seconds(start_ts: datetime, end_ts: datetime) -> int | float:
    """Compute exact non-negative duration preserving sub-second precision when needed (P2-17)."""
    raw = max(0.0, (end_ts - start_ts).total_seconds())
    rounded_ms = round(raw, 3)
    if abs(rounded_ms - round(rounded_ms)) < 1e-6:
        return int(round(rounded_ms))
    return rounded_ms


def _parse_board_ts_in_window(
    raw: Any,
    window_start: datetime,
    window_end: datetime,
) -> tuple[datetime | None, bool]:
    """Parse swarm board timestamp using exact event-date DST rules (P2-16)."""
    if not isinstance(raw, str) or not raw.strip():
        dt = _parse_ts(raw)
        if dt is None:
            return None, False
        ok = (window_start - timedelta(seconds=10)) <= dt <= (window_end + timedelta(seconds=120))
        return dt, ok
    parsed = schema.parse_iso_ts(raw)
    if parsed is None:
        return None, False
    if parsed.tzinfo is not None:
        utc_dt = parsed.astimezone(timezone.utc)
        ok = (window_start - timedelta(seconds=10)) <= utc_dt <= (window_end + timedelta(seconds=120))
        return utc_dt, ok
    # Naive local clock: use event-date local timezone (handles summer/winter DST accurately!)
    dt_local = _naive_local_to_utc(parsed)
    if (window_start - timedelta(seconds=10)) <= dt_local <= (window_end + timedelta(seconds=120)):
        return dt_local, True
    # Fallback UTC only if local TZ did not match (synthetic naive UTC fixtures)
    dt_utc = parsed.replace(tzinfo=timezone.utc)
    if (window_start - timedelta(seconds=10)) <= dt_utc <= (window_end + timedelta(seconds=120)):
        return dt_utc, True
    return dt_local, False


def _merge_intervals(intervals: Sequence[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Compute sorted disjoint interval union (P1-17)."""
    clean = sorted([(s, e) for s, e in intervals if e > s], key=lambda pair: (pair[0], pair[1]))
    if not clean:
        return []
    merged: list[tuple[datetime, datetime]] = [clean[0]]
    for s, e in clean[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            if e > pe:
                merged[-1] = (ps, e)
        else:
            merged.append((s, e))
    return merged


def _subtract_intervals(
    active: Sequence[tuple[datetime, datetime]],
    waits: Sequence[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Subtract wait intervals from merged active intervals (P1-16, P1-17)."""
    result = _merge_intervals(active)
    cuts = _merge_intervals(waits)
    if not result or not cuts:
        return result
    for ws, we in cuts:
        nxt: list[tuple[datetime, datetime]] = []
        for s, e in result:
            if we <= s or ws >= e:
                nxt.append((s, e))
            else:
                if ws > s:
                    nxt.append((s, ws))
                if we < e:
                    nxt.append((we, e))
        result = nxt
    return result


def _sum_intervals_s(intervals: Sequence[tuple[datetime, datetime]]) -> float:
    return sum((e - s).total_seconds() for s, e in _merge_intervals(intervals))


def _make_gap(code: str, actor_id: str | None, impact: str) -> dict[str, Any]:
    """Build canonical coverage_gaps[] entry using 'impact' (P1-09)."""
    return {
        "code": code,
        "actor_id": actor_id,
        "impact": impact,
    }


def _add_opt_int(acc: int | None, val: int | None) -> int | None:
    if val is None:
        return acc
    return (acc or 0) + val


def _opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _iter_jsonl_lines(
    path: Path,
    eff_env: Mapping[str, str],
    coverage_gaps: list[dict[str, Any]] | None = None,
    actor_hint: str | None = None,
    unreadable_out: list[str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON objects from a `.jsonl` or `.jsonl.zst`/`.jsonl.zstd` file."""
    if not path.is_file():
        return
    suffix = path.suffix.lower()
    if suffix in (".zst", ".zstd"):
        zstd_bin = shutil.which("zstd", path=eff_env.get("PATH"))
        if not zstd_bin:
            if unreadable_out is not None:
                unreadable_out.append(f"zstd_missing:{path.name}")
            if coverage_gaps is not None:
                coverage_gaps.append(
                    _make_gap(
                        "zstd_binary_unavailable",
                        actor_hint,
                        f"Cannot decompress {path.name}: 'zstd' not found on PATH",
                    )
                )
            return
        try:
            proc = subprocess.run(
                [zstd_bin, "-dc", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
                env=dict(eff_env),
                check=False,
            )
            if proc.returncode != 0:
                if unreadable_out is not None:
                    unreadable_out.append(f"zstd_failed:{path.name}")
                return
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
        except (OSError, subprocess.SubprocessError):
            if unreadable_out is not None:
                unreadable_out.append(f"zstd_error:{path.name}")
            return
        return

    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        if unreadable_out is not None:
            unreadable_out.append(f"io_error:{path.name}")
        return


def _read_json_file(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None


def _connect_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        uri = f"file:{db_path}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return None


def _split_agy_model_effort(raw_model: str | None) -> tuple[str | None, str | None]:
    if not raw_model or not isinstance(raw_model, str):
        return None, None
    text = raw_model.strip()
    if not text:
        return None, None
    m = _AGY_STATUSLINE_EFFORT_RE.match(text)
    if m:
        return m.group("base").strip(), m.group("effort").lower()
    m2 = _AGY_EFFORT_SUFFIX_RE.match(text)
    if m2:
        return m2.group("base").strip(), m2.group("effort").lower()
    return text, None


def _expand_user_path(raw: str, home: Path) -> str:
    if raw == "~":
        return str(home)
    if raw.startswith("~/"):
        return str(home / raw[2:])
    return raw


def _is_postmortem_prompt(text: str | None) -> bool:
    """Strict explicit postmortem trigger check (P2-05)."""
    if not text:
        return False
    cleaned = re.sub(r"</?USER_REQUEST>", "", text, flags=re.IGNORECASE).strip()
    if not cleaned:
        return False
    first_line = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")
    if not first_line:
        return False
    if _POSTMORTEM_CMD_RE.search(first_line):
        return True
    if len(cleaned) <= 220 and (
        _POSTMORTEM_DIRECT_ZH_RE.search(first_line) or _POSTMORTEM_DIRECT_EN_RE.search(first_line)
    ):
        return True
    return False


def _is_codex_injected_context(text: str) -> bool:
    low = text.lstrip().lower()
    return any(low.startswith(pref) for pref in _CODEX_CONTEXT_PREFIXES)


def _canonical_path(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p


# ---------------------------------------------------------------------------
# Internal Data Structures
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class WaitInterval:
    start_ts: datetime
    end_ts: datetime
    kind: str  # "human_wait" | "agent_wait" | "idle_gap"


@dataclasses.dataclass
class SessionRef:
    harness: str
    session_id: str
    paths: list[Path]
    session_dir: Path | None = None
    pane_id: str | None = None
    window_id: str | None = None
    label_hint: str | None = None
    parent_key: tuple[str, str] | None = None
    provenance: str = "root"
    model_hint: str | None = None
    effort_hint: str | None = None
    cwd_hint: str | None = None
    role_hint: str | None = None
    spawn_step_index: int | None = None
    matched_turn_indices: set[int] = dataclasses.field(default_factory=set)
    is_kimi_subagent: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.harness, self.session_id)

    @property
    def canonical_primary_path(self) -> Path | None:
        return _canonical_path(self.paths[0]) if self.paths else None


@dataclasses.dataclass
class StepMetric:
    """Fine-grained step/event metric for episode & wait-burst slicing (P1-12, P1-16)."""

    step_index: int | None
    ts: datetime
    end_ts: datetime
    step_type: str = "step"
    raw_input: int | None = None
    raw_cache_read: int | None = None
    raw_cache_write: int | None = None
    raw_output: int | None = None
    raw_reasoning: int | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    error_samples: list[str] = dataclasses.field(default_factory=list)
    polling_calls: int = 0
    wait_intervals: list[WaitInterval] = dataclasses.field(default_factory=list)
    cache_miss_spikes: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    model: str | None = None
    effort: str | None = None
    cwd: str | None = None
    written_paths: list[str] = dataclasses.field(default_factory=list)
    artifacts: list[str] = dataclasses.field(default_factory=list)
    dispatch_blobs: list[str] = dataclasses.field(default_factory=list)
    prose_blobs: list[str] = dataclasses.field(default_factory=list)
    text_blobs: list[str] = dataclasses.field(default_factory=list)
    user_text: str = ""
    ended_with_error: bool = False
    aborted: bool = False
    is_wait_call: str | None = None


@dataclasses.dataclass
class ParsedTurn:
    turn_idx: int
    start_ts: datetime
    end_ts: datetime
    step_start: int | None = None
    step_end: int | None = None
    user_text: str = ""
    raw_input: int | None = None
    raw_cache_read: int | None = None
    raw_cache_write: int | None = None
    raw_output: int | None = None
    raw_reasoning: int | None = None
    tokens_observed: bool = False
    tool_calls: int = 0
    tool_errors: int = 0
    error_samples: list[str] = dataclasses.field(default_factory=list)
    polling_calls: int = 0
    wait_intervals: list[WaitInterval] = dataclasses.field(default_factory=list)
    api_duration_s: float | None = None
    cost_usd: float | None = None
    cost_provenance: str = "unavailable"
    cache_miss_spikes: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    model: str | None = None
    effort: str | None = None
    cwd: str | None = None
    extra_cwds: list[str] = dataclasses.field(default_factory=list)
    rate_limit_snapshot: dict[str, Any] | None = None
    written_paths: list[str] = dataclasses.field(default_factory=list)
    artifacts: list[str] = dataclasses.field(default_factory=list)
    dispatch_blobs: list[str] = dataclasses.field(default_factory=list)
    prose_blobs: list[str] = dataclasses.field(default_factory=list)
    text_blobs: list[str] = dataclasses.field(default_factory=list)
    ended_with_error: bool = False
    aborted: bool = False
    evidenced_commit_shas: list[str] = dataclasses.field(default_factory=list)
    steps: list[StepMetric] = dataclasses.field(default_factory=list)
    turn_id_str: str | None = None


@dataclasses.dataclass
class ParsedSession:
    ref: SessionRef
    turns: list[ParsedTurn]
    model: str | None = None
    effort: str | None = None
    cwd: str | None = None
    git_root_dir: str | None = None
    head_commit: str | None = None
    title: str | None = None
    artifacts: list[str] = dataclasses.field(default_factory=list)
    written_paths: list[str] = dataclasses.field(default_factory=list)
    extra_cwds: list[str] = dataclasses.field(default_factory=list)
    coverage_gaps: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    parent_session_id: str | None = None
    parent_session_path: str | None = None
    agent_nickname: str | None = None
    agent_role: str | None = None
    agent_path: str | None = None
    cost_usd_session: float | None = None
    cost_provenance_session: str = "unavailable"
    claude_provider: str | None = None
    unreadable_reasons: list[str] = dataclasses.field(default_factory=list)


# ---------------------------------------------------------------------------
# Session Inventory / Locator Across All 8 CLIs (P2-11, P2-12, P2-13)
# ---------------------------------------------------------------------------


def _extract_codex_sid_from_name(name: str) -> str | None:
    stem = name
    for ext in (".zstd", ".zst", ".jsonl"):
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
    m = _UUID_LIKE_RE.search(stem)
    if m:
        return m.group(1)
    m2 = _CODEX_ROLLOUT_TS_RE.match(stem)
    if m2:
        return m2.group(1)
    if stem.startswith("rollout-"):
        parts = stem.split("-")
        if len(parts) >= 2:
            return parts[-1]
    return stem or None


def _codex_rollout_stem(path: Path) -> str:
    name = path.name
    for ext in (".zstd", ".zst", ".jsonl"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def _dedup_codex_rollout_paths(paths: Sequence[Path]) -> list[Path]:
    """Deduplicate identical rollout stems preferring uncompressed .jsonl over .zst/.zstd (P2-11)."""
    by_stem: dict[str, Path] = {}
    for p in paths:
        stem = _codex_rollout_stem(p)
        existing = by_stem.get(stem)
        if existing is None:
            by_stem[stem] = p
        else:
            # Prefer uncompressed .jsonl over compressed .zst/.zstd, then sessions/ over archived_sessions/
            def _rank(cand: Path) -> tuple[int, int, str]:
                comp_rank = 0 if cand.suffix.lower() == ".jsonl" else 1
                arch_rank = 1 if "archived_sessions" in cand.parts else 0
                return (comp_rank, arch_rank, str(cand))

            if _rank(p) < _rank(existing):
                by_stem[stem] = p
    return sorted(by_stem.values(), key=lambda x: (_codex_rollout_stem(x), x.name))


def _extract_pi_sid_from_name(name: str) -> str:
    stem = name[:-6] if name.endswith(".jsonl") else name
    if "_" in stem:
        return stem.rsplit("_", 1)[-1]
    return stem


def _normalize_kimi_sid(raw_sid: str) -> str:
    s = raw_sid.strip()
    if s.startswith("session_"):
        return s[len("session_") :]
    return s


def _list_cli_session_refs(
    roots: CLIRoots,
    harnesses: Sequence[str] | None = None,
    min_mtime: float | None = None,
) -> list[SessionRef]:
    """Enumerate session artifacts across requested CLIs (fast filesystem walk)."""
    target_harnesses = list(harnesses) if harnesses else list(ALL_PRIMARY_HARNESSES)
    results: list[SessionRef] = []

    def _mtime_ok(p: Path) -> bool:
        if min_mtime is None:
            return True
        try:
            return p.stat().st_mtime >= min_mtime
        except OSError:
            return False

    for h in target_harnesses:
        if h == "agy":
            brain = roots.agy / "brain"
            if not brain.is_dir():
                continue
            try:
                entries = list(brain.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                logs_dir = entry / ".system_generated" / "logs"
                tf = logs_dir / "transcript_full.jsonl"
                tl = logs_dir / "transcript.jsonl"
                chosen = tf if tf.is_file() else (tl if tl.is_file() else None)
                if chosen is None or not _mtime_ok(chosen):
                    continue
                results.append(
                    SessionRef(
                        harness="agy",
                        session_id=entry.name,
                        paths=[chosen],
                        session_dir=entry,
                    )
                )

        elif h == "codex":
            # P2-11: Scan BOTH sessions/ AND archived_sessions/, deduplicating .jsonl/.zst twins
            by_sid: dict[str, list[Path]] = {}
            for subdir_name in ("sessions", "archived_sessions"):
                sess_root = roots.codex / subdir_name
                if not sess_root.is_dir():
                    continue
                for pattern in ("rollout-*.jsonl", "rollout-*.jsonl.zst", "rollout-*.jsonl.zstd"):
                    try:
                        for p in sess_root.rglob(pattern):
                            if not p.is_file() or not _mtime_ok(p):
                                continue
                            sid = _extract_codex_sid_from_name(p.name)
                            if sid:
                                by_sid.setdefault(sid, []).append(p)
                    except OSError:
                        continue
            for sid, plist in by_sid.items():
                deduped = _dedup_codex_rollout_paths(plist)
                results.append(
                    SessionRef(
                        harness="codex",
                        session_id=sid,
                        paths=deduped,
                        session_dir=deduped[0].parent,
                    )
                )

        elif h == "claude":
            proj_root = roots.claude / "projects"
            if not proj_root.is_dir():
                continue
            try:
                proj_dirs = list(proj_root.iterdir())
            except OSError:
                continue
            for pdir in proj_dirs:
                if not pdir.is_dir():
                    continue
                try:
                    files = list(pdir.iterdir())
                except OSError:
                    continue
                for f in files:
                    if not f.is_file() or f.suffix != ".jsonl" or not _mtime_ok(f):
                        continue
                    results.append(
                        SessionRef(
                            harness="claude",
                            session_id=f.stem,
                            paths=[f],
                            session_dir=pdir,
                        )
                    )

        elif h == "grok":
            sess_root = roots.grok / "sessions"
            if not sess_root.is_dir():
                continue
            try:
                cwd_dirs = list(sess_root.iterdir())
            except OSError:
                continue
            for cdir in cwd_dirs:
                if not cdir.is_dir():
                    continue
                try:
                    sdirs = list(cdir.iterdir())
                except OSError:
                    continue
                for sdir in sdirs:
                    if not sdir.is_dir():
                        continue
                    cand_files = [
                        sdir / fn
                        for fn in ("events.jsonl", "updates.jsonl", "summary.json", "signals.json")
                        if (sdir / fn).is_file()
                    ]
                    if not cand_files:
                        continue
                    if min_mtime is not None and not any(_mtime_ok(cf) for cf in cand_files):
                        continue
                    results.append(
                        SessionRef(
                            harness="grok",
                            session_id=sdir.name,
                            paths=cand_files,
                            session_dir=sdir,
                        )
                    )

        elif h == "kimi":
            sess_root = roots.kimi / "sessions"
            if not sess_root.is_dir():
                continue
            try:
                for wire in sess_root.rglob("agents/main/wire.jsonl"):
                    if not wire.is_file() or not _mtime_ok(wire):
                        continue
                    session_dir = wire.parent.parent.parent
                    sid = _normalize_kimi_sid(session_dir.name)
                    results.append(
                        SessionRef(
                            harness="kimi",
                            session_id=sid,
                            paths=[wire],
                            session_dir=session_dir,
                        )
                    )
            except OSError:
                continue

        elif h == "dsh":
            sess_root = roots.dsh_sessions
            if not sess_root.is_dir():
                continue
            by_dir: dict[Path, list[Path]] = {}
            for pattern in ("session.v4.jsonl", "session.v4.jsonl.zst", "session.v4.jsonl.zstd"):
                try:
                    for p in sess_root.rglob(pattern):
                        if not p.is_file() or not _mtime_ok(p):
                            continue
                        by_dir.setdefault(p.parent, []).append(p)
                except OSError:
                    continue
            for sdir, plist in by_dir.items():
                plist.sort(key=lambda x: (0 if x.suffix == ".jsonl" else 1, x.name))
                results.append(
                    SessionRef(
                        harness="dsh",
                        session_id=sdir.name,
                        paths=[plist[0]],
                        session_dir=sdir,
                    )
                )

        elif h == "pi":
            sess_root = roots.pi_sessions
            if not sess_root.is_dir():
                continue
            try:
                for p in sess_root.rglob("*.jsonl"):
                    if not p.is_file() or not _mtime_ok(p):
                        continue
                    sid = _extract_pi_sid_from_name(p.name)
                    results.append(
                        SessionRef(
                            harness="pi",
                            session_id=sid,
                            paths=[p],
                            session_dir=p.parent,
                        )
                    )
            except OSError:
                continue

        elif h == "mcode":
            sess_root = roots.mcode / "v2" / "sessions"
            if not sess_root.is_dir():
                continue
            try:
                for msg_path in sess_root.rglob("messages.jsonl"):
                    if not msg_path.is_file() or not _mtime_ok(msg_path):
                        continue
                    sdir = msg_path.parent
                    manifest = _read_json_file(sdir / "manifest.json")
                    sid = None
                    if isinstance(manifest, dict):
                        sid = manifest.get("sessionId") or manifest.get("session_id") or manifest.get("id")
                    if not sid:
                        dname = sdir.name
                        sid = dname.split("session_", 1)[1] if "session_" in dname else dname
                    files = [msg_path]
                    for extra in ("manifest.json", "llm-call.json"):
                        ep = sdir / extra
                        if ep.is_file():
                            files.append(ep)
                    results.append(
                        SessionRef(
                            harness="mcode",
                            session_id=str(sid),
                            paths=files,
                            session_dir=sdir,
                        )
                    )
            except OSError:
                continue

    return results


def _find_session_by_ref(
    raw_ref: str,
    roots: CLIRoots,
    allow_prefix: bool = True,
) -> list[SessionRef]:
    """Locate session(s) matching ``<harness>:<id>`` or bare ``<id>``/prefix (P2-13)."""
    text = raw_ref.strip()
    if not text:
        return []
    harness_filter: list[str] | None = None
    needle = text
    if ":" in text:
        left, right = text.split(":", 1)
        if left.strip().lower() in HARNESS_ALIASES and right.strip():
            harness_filter = [normalize_harness(left)]
            needle = right.strip()

    # P2-13: Normalize Kimi `session_<uuid>` prefix on query side too
    norm_needle = _normalize_kimi_sid(needle) if (not harness_filter or "kimi" in harness_filter) else needle

    all_refs = _list_cli_session_refs(roots, harnesses=harness_filter)
    needle_low = needle.lower()
    norm_low = norm_needle.lower()

    exact = [
        r
        for r in all_refs
        if r.session_id.lower() == needle_low
        or (r.harness == "kimi" and r.session_id.lower() == norm_low)
    ]
    if exact:
        return exact
    if not allow_prefix or len(norm_low) < 6:
        return []
    return [
        r
        for r in all_refs
        if r.session_id.lower().startswith(needle_low)
        or (r.harness == "kimi" and r.session_id.lower().startswith(norm_low))
    ]


def _resolve_session_from_pane_payload(
    payload: Mapping[str, Any],
    roots: CLIRoots,
) -> SessionRef | None:
    """Resolve SessionRef from aipane-sessions pane dict, honoring active_path/storage_root (P1-14)."""
    harness = normalize_harness(payload.get("agent") or payload.get("agent_alias"))
    sid = str(payload.get("session_id") or "").strip()
    if not sid:
        return None
    if harness == "kimi":
        sid = _normalize_kimi_sid(sid)

    # 1. Honor explicit active_path (supports isolated profiles outside default roots!)
    active_raw = payload.get("active_path") or payload.get("path")
    if isinstance(active_raw, str) and active_raw.strip():
        ap = _expand_env_path(active_raw, roots.home)
        if ap.is_file():
            if harness == "grok":
                sdir = ap.parent
                files = [
                    sdir / fn
                    for fn in ("events.jsonl", "updates.jsonl", "summary.json", "signals.json")
                    if (sdir / fn).is_file()
                ] or [ap]
                return SessionRef(harness=harness, session_id=sid, paths=files, session_dir=sdir)
            if harness == "agy":
                # active_path may be .../brain/<sid>/.system_generated/logs/transcript_full.jsonl
                sdir = ap.parent.parent.parent if ap.parent.name == "logs" else ap.parent
                return SessionRef(harness=harness, session_id=sid, paths=[ap], session_dir=sdir)
            if harness == "kimi":
                sdir = ap.parent.parent.parent if ap.name == "wire.jsonl" else ap.parent
                return SessionRef(harness=harness, session_id=sid, paths=[ap], session_dir=sdir)
            return SessionRef(harness=harness, session_id=sid, paths=[ap], session_dir=ap.parent)

    # 2. Honor explicit storage_root
    sroot_raw = payload.get("storage_root")
    if isinstance(sroot_raw, str) and sroot_raw.strip():
        sr = _expand_env_path(sroot_raw, roots.home)
        if sr.is_dir():
            alt_env = {"HOME": str(roots.home)}
            key_map = {
                "agy": "AIPANE_POSTMORTEM_AGY_HOME",
                "codex": "CODEX_HOME",
                "claude": "CLAUDE_CONFIG_DIR",
                "grok": "GROK_HOME",
                "kimi": "KIMI_CODE_HOME",
                "dsh": "DSH_SESSION_ROOT",
                "pi": "PI_CODING_AGENT_SESSION_DIR",
                "mcode": "MINIMAX_DATA_DIR",
            }
            if harness in key_map:
                alt_env[key_map[harness]] = str(sr)
                alt_roots = resolve_cli_roots(alt_env)
                found_alt = _find_session_by_ref(f"{harness}:{sid}", alt_roots, allow_prefix=True)
                if found_alt:
                    return found_alt[0]

    # 3. Standard configured roots
    found = _find_session_by_ref(f"{harness}:{sid}", roots, allow_prefix=True)
    return found[0] if found else None


def _check_claude_history_expired(sid: str, roots: CLIRoots) -> bool:
    hist = roots.claude / "history.jsonl"
    if not hist.is_file():
        return False
    low = sid.lower()
    try:
        with hist.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if low in line.lower():
                    return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# Stage 0: Root Anchor Resolution (CLI / Pane / Fallback) (P1-11, P1-14, P2-03)
# ---------------------------------------------------------------------------


def _run_external_json(
    cmd: list[str],
    eff_env: Mapping[str, str],
    timeout_s: int = 10,
) -> Any:
    binary = shutil.which(cmd[0], path=eff_env.get("PATH"))
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, *cmd[1:]],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(eff_env),
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        return json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def _resolve_pane_via_cli(
    pane_spec: str,
    eff_env: Mapping[str, str],
    coverage_gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    has_sessions = bool(shutil.which("aipane-sessions", path=eff_env.get("PATH")))
    if not has_sessions:
        coverage_gaps.append(
            _make_gap(
                "no_aipane_sessions_on_path",
                None,
                "aipane-sessions binary not found on PATH; using direct log discovery / aipane-identity fallback",
            )
        )
    else:
        data = _run_external_json(["aipane-sessions", "panes", "--pane", pane_spec], eff_env)
        if isinstance(data, dict):
            panes = data.get("panes")
            if isinstance(panes, list) and panes:
                return [p for p in panes if isinstance(p, dict)]
            cp = data.get("current_pane")
            if isinstance(cp, dict) and cp.get("session_id"):
                return [cp]

    ident_data = _run_external_json(
        ["aipane-identity", "inspect", "--pane", pane_spec, "--json"],
        eff_env,
    )
    if isinstance(ident_data, dict):
        ident = ident_data.get("identity")
        if isinstance(ident, dict) and ident.get("session_id"):
            return [
                {
                    "pane_id": ident_data.get("pane_id") or (ident.get("pane") or {}).get("id"),
                    "agent": ident.get("harness") or ident.get("owner"),
                    "session_id": ident.get("session_id"),
                    "model_id": ident.get("model_id"),
                    "effort": ident.get("effort"),
                }
            ]
    return []


def _resolve_root_session(
    *,
    pane: str | None,
    session: str | None,
    since_dt: datetime | None,
    until_dt: datetime | None,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
    coverage_gaps: list[dict[str, Any]],
) -> tuple[SessionRef, list[SessionRef]]:
    """Stage 0: Resolve root SessionRef (raising TargetNotFoundError/AmbiguousTargetError -> exit 2)."""
    extra_seeds: list[SessionRef] = []

    if session:
        matches = _find_session_by_ref(session, roots, allow_prefix=True)
        if not matches:
            clean_sid = session.split(":", 1)[-1] if ":" in session else session
            if _check_claude_history_expired(clean_sid, roots):
                raise TargetNotFoundError(
                    f"Claude session {session} log appears expired (>30d cleanup); only history.jsonl remains.",
                    candidates=[],
                )
            recent = [f"{r.harness}:{r.session_id}" for r in _list_cli_session_refs(roots)[:8]]
            raise TargetNotFoundError(f"Root session not found: {session}", candidates=recent)
        if len(matches) > 1:
            cands = [f"{m.harness}:{m.session_id}" for m in matches]
            raise AmbiguousTargetError(
                cands,
                f"Session reference '{session}' matched multiple sessions: {', '.join(cands)}",
            )
        root_ref = matches[0]
        root_ref.provenance = "root"
        # Do NOT borrow caller's $TMUX_PANE for a historical --session; only attach pane if explicitly passed
        if pane:
            root_ref.pane_id = pane.split(",")[0].strip()
        return root_ref, extra_seeds

    target_pane = pane or (eff_env.get("TMUX_PANE") or "").strip() or None
    if target_pane:
        specs = [s.strip() for s in target_pane.split(",") if s.strip()]
        resolved_panes: list[dict[str, Any]] = []
        for sp in specs:
            resolved_panes.extend(_resolve_pane_via_cli(sp, eff_env, coverage_gaps))
        valid_panes = [p for p in resolved_panes if p.get("session_id")]
        if not valid_panes:
            raise TargetNotFoundError(
                f"Could not resolve live AI session for pane '{target_pane}'. Specify --session <harness>:<id>.",
                candidates=[],
            )
        if len(specs) == 1 and len(valid_panes) > 1:
            cands = [
                f"{normalize_harness(p.get('agent') or p.get('agent_alias'))}:{p.get('session_id')} ({p.get('pane_id')})"
                for p in valid_panes
            ]
            raise AmbiguousTargetError(cands)

        primary = valid_panes[0]
        root_ref = _resolve_session_from_pane_payload(primary, roots)
        if root_ref is None:
            p_harness = normalize_harness(primary.get("agent") or primary.get("agent_alias"))
            raise TargetNotFoundError(
                f"Pane {primary.get('pane_id') or target_pane} resolved to {p_harness}:{primary.get('session_id')}, "
                "but no log file was found on disk.",
                candidates=[],
            )
        root_ref.provenance = "root"
        root_ref.pane_id = str(primary.get("pane_id") or specs[0])
        root_ref.window_id = str(primary.get("window_id")) if primary.get("window_id") else None
        root_ref.model_hint = primary.get("model_id")
        root_ref.effort_hint = primary.get("effort")
        root_ref.cwd_hint = primary.get("cwd")

        for extra_p in valid_panes[1:]:
            er = _resolve_session_from_pane_payload(extra_p, roots)
            if er is not None and er.key != root_ref.key:
                er.provenance = "manual"
                er.pane_id = str(extra_p.get("pane_id")) if extra_p.get("pane_id") else None
                er.window_id = str(extra_p.get("window_id")) if extra_p.get("window_id") else None
                extra_seeds.append(er)
        return root_ref, extra_seeds

    min_mtime = None
    if since_dt is not None and since_dt.timestamp() <= time.time() + 300:
        min_mtime = since_dt.timestamp() - 60
    all_refs = _list_cli_session_refs(roots, min_mtime=min_mtime)
    if since_dt is not None or until_dt is not None:
        w_start = since_dt or datetime(1970, 1, 1, tzinfo=timezone.utc)
        w_end = until_dt or (datetime.now(timezone.utc) + timedelta(days=3650))
        overlapping: list[SessionRef] = []
        for r in all_refs:
            parsed = parse_session(r, roots, eff_env)
            if any(_intervals_overlap(t.start_ts, t.end_ts, w_start, w_end) for t in parsed.turns):
                if not parsed.parent_session_id:
                    overlapping.append(r)
        if len(overlapping) == 1:
            overlapping[0].provenance = "root"
            return overlapping[0], extra_seeds
        if not overlapping:
            raise TargetNotFoundError(
                "No sessions overlapped the specified time window.",
                candidates=[],
            )
        raise AmbiguousTargetError(
            [f"{r.harness}:{r.session_id}" for r in overlapping],
            f"Time window matched {len(overlapping)} top-level session(s); specify --session <harness>:<id>.",
        )

    cands = [f"{r.harness}:{r.session_id}" for r in all_refs[:10]]
    raise AmbiguousTargetError(
        cands,
        "No --session, --pane, or $TMUX_PANE specified; cannot choose root session unambiguously.",
    )


# ---------------------------------------------------------------------------
# Shared Extraction Helpers (P1-02, P2-07)
# ---------------------------------------------------------------------------


def _extract_paths_from_text(text: str, home: Path) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for regex in (_REDIRECT_PATH_RE, _ARTIFACT_PATH_RE):
        for m in regex.finditer(text):
            raw = m.group(1).rstrip(".,;:)]}'\"")
            exp = _expand_user_path(raw, home)
            if exp not in seen:
                seen.add(exp)
                found.append(exp)
    return found


def _looks_like_polling_tool(name: str, args: Any) -> bool:
    lname = (name or "").strip().lower()
    if lname in ("schedule", "sleep", "wait"):
        return True
    if lname == "manage_task" and isinstance(args, dict):
        act = str(args.get("Action") or args.get("action") or "").lower()
        if act in ("status", "list"):
            return True
    if lname in ("run_command", "bash", "shell", "exec_command", "run_terminal_command"):
        cmd_text = ""
        if isinstance(args, dict):
            cmd_text = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "")
        elif isinstance(args, str):
            cmd_text = args
        if _POLLING_CMD_RE.search(cmd_text):
            return True
    return False


def _extract_written_path_from_tool(name: str, args: Any, home: Path) -> list[str]:
    lname = (name or "").strip().lower()
    paths: list[str] = []
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            pass
    if isinstance(args, dict):
        if lname in (
            "write_file",
            "edit_file",
            "write",
            "edit",
            "create_file",
            "apply_patch",
            "write_to_file",
            "replace_file_content",
        ):
            for key in ("Path", "path", "file_path", "target_file", "TargetFile", "filePath"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(_expand_user_path(val.strip(), home))
        if lname in ("run_command", "bash", "shell", "exec_command", "run_terminal_command"):
            cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "")
            paths.extend(_extract_paths_from_text(cmd, home))
    return paths


def _append_unique(target: list[str], items: Iterable[str]) -> None:
    existing = set(target)
    for item in items:
        if item and item not in existing:
            existing.add(item)
            target.append(item)


def _safe_error_summary(
    tool_or_kind: str,
    *,
    exit_code: int | None = None,
    detail: str | None = None,
    home_dir: str | None = None,
    limit: int = 120,
) -> str:
    """Build sanitized, secret-free error sample without copying raw commands (P1-02)."""
    parts = [tool_or_kind.strip() or "tool"]
    if exit_code is not None:
        parts.append(f"exit={exit_code}")
    if detail:
        clean = " ".join(_sanitize_text(str(detail), home_dir=home_dir).split())
        if clean:
            parts.append(clean)
    joined = ": ".join(parts[:2]) + (f" ({parts[2]})" if len(parts) > 2 else "")
    if len(joined) > limit:
        return joined[: limit - 3] + "..."
    return joined


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("input_text") or item.get("output_text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _clean_title_from_prompt(prompt: str, home_dir: str | None = None) -> str:
    text = re.sub(r"</?USER_REQUEST>", "", prompt, flags=re.IGNORECASE)
    for line in text.splitlines():
        clean = " ".join(_sanitize_text(line, home_dir=home_dir).split()).strip()
        if clean:
            return clean[:80]
    return ""


def _parse_workspace_uris(raw: Any) -> list[str]:
    uris: list[str] = []
    items: list[str] = []
    if isinstance(raw, list):
        items = [str(x) for x in raw]
    elif isinstance(raw, str):
        s = raw.strip()
        if s.startswith("["):
            try:
                arr = json.loads(s)
                if isinstance(arr, list):
                    items = [str(x) for x in arr]
            except json.JSONDecodeError:
                items = [s]
        elif s:
            items = [x.strip() for x in s.split(",") if x.strip()]
    for u in items:
        if u.startswith("file://"):
            u = unquote(u[len("file://") :])
        if u:
            uris.append(u)
    return uris


# ---------------------------------------------------------------------------
# Stage 3: Per-CLI Raw Telemetry Extractors (All 8 CLIs)
# ---------------------------------------------------------------------------


def _parse_agy_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    path = ref.paths[0]
    home_str = str(roots.home)
    turns: list[ParsedTurn] = []
    cur: ParsedTurn | None = None
    planner_count_in_turn = 0
    pending_wait: tuple[str, datetime] | None = None  # ("human_wait"|"agent_wait", start_ts)
    last_tool_names: list[str] = []
    model_seen: str | None = None
    effort_seen: str | None = None
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []
    title: str | None = None
    had_planner_response = False

    def _start_turn(ts: datetime, step_idx: int | None, user_text: str) -> ParsedTurn:
        nonlocal planner_count_in_turn, pending_wait
        planner_count_in_turn = 0
        pending_wait = None
        t = ParsedTurn(
            turn_idx=len(turns),
            start_ts=ts,
            end_ts=ts,
            step_start=step_idx,
            step_end=step_idx,
            user_text=user_text,
            cost_usd=None,
            cost_provenance="unavailable",
        )
        st = StepMetric(
            step_index=step_idx,
            ts=ts,
            end_ts=ts,
            step_type="user",
            user_text=user_text,
            dispatch_blobs=[user_text] if user_text else [],
            text_blobs=[user_text] if user_text else [],
        )
        if user_text:
            t.text_blobs.append(user_text)
            t.dispatch_blobs.append(user_text)
        t.steps.append(st)
        turns.append(t)
        return t

    for rec in _iter_jsonl_lines(path, eff_env, gaps, f"agy:{ref.session_id[:8]}", unreadable):
        rtype = str(rec.get("type") or "")
        source = str(rec.get("source") or "")
        step_idx = rec.get("step_index")
        if not isinstance(step_idx, int):
            step_idx = None
        ts = _parse_ts(rec.get("created_at"))
        if ts is None:
            continue

        if rtype == "USER_INPUT" and source != "SYSTEM":
            content = str(rec.get("content") or "")
            if title is None and content.strip():
                title = _clean_title_from_prompt(content, home_str)
            cur = _start_turn(ts, step_idx, content)
            last_tool_names = []
            continue

        if cur is None:
            cur = _start_turn(ts, step_idx, "")

        if step_idx is not None:
            if cur.step_start is None or step_idx < cur.step_start:
                cur.step_start = step_idx
            if cur.step_end is None or step_idx > cur.step_end:
                cur.step_end = step_idx

        # If a pending swarm_wait / ask_question had no GENERIC before the next step arrived,
        # pair it with the wake step timestamp (P1-16)
        if pending_wait is not None and rtype != "GENERIC":
            wkind, wstart = pending_wait
            if ts > wstart:
                wi = WaitInterval(wstart, ts, wkind)
                cur.wait_intervals.append(wi)
                if cur.steps:
                    cur.steps[-1].wait_intervals.append(wi)
            pending_wait = None

        if ts > cur.end_ts:
            cur.end_ts = ts
        if ts < cur.start_ts:
            cur.start_ts = ts

        if rtype == "PLANNER_RESPONSE":
            had_planner_response = True
            m_base, m_eff = _split_agy_model_effort(rec.get("model"))
            if m_base:
                model_seen = m_base
                cur.model = m_base
            if m_eff:
                effort_seen = m_eff
                cur.effort = m_eff

            inp = _opt_int(rec.get("input_tokens"))
            cr = _opt_int(rec.get("cache_read_tokens"))
            out = _opt_int(rec.get("output_tokens"))
            if inp is not None or cr is not None or out is not None:
                cur.tokens_observed = True
                cur.raw_input = _add_opt_int(cur.raw_input, inp)
                cur.raw_cache_read = _add_opt_int(cur.raw_cache_read, cr)
                cur.raw_output = _add_opt_int(cur.raw_output, out)

            step_spikes: list[dict[str, Any]] = []
            if (
                planner_count_in_turn > 0
                and (cr or 0) == 0
                and (inp or 0) > CACHE_MISS_SPIKE_THRESHOLD
            ):
                spike = {
                    "step_or_turn": step_idx if step_idx is not None else planner_count_in_turn,
                    "ts": _fmt_iso(ts),
                    "input_uncached": inp,
                }
                cur.cache_miss_spikes.append(spike)
                step_spikes.append(spike)
            planner_count_in_turn += 1

            tcalls = rec.get("tool_calls") or []
            if not isinstance(tcalls, list):
                tcalls = []
            cur.tool_calls += len(tcalls)
            step_polling = 0
            step_written: list[str] = []
            step_artifacts: list[str] = []
            step_dispatch: list[str] = []
            step_text: list[str] = []
            step_cwd: str | None = None
            step_wait_call: str | None = None
            last_tool_names = []

            for tc in tcalls:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "")
                targs = tc.get("args")
                last_tool_names.append(tname)
                lname = tname.lower()
                if lname == "ask_question":
                    pending_wait = ("human_wait", ts)
                    step_wait_call = "ask_question"
                elif lname == "swarm_wait":
                    pending_wait = ("agent_wait", ts)
                    step_wait_call = "swarm_wait"
                if _looks_like_polling_tool(tname, targs):
                    cur.polling_calls += 1
                    step_polling += 1
                wpaths = _extract_written_path_from_tool(tname, targs, roots.home)
                if wpaths:
                    _append_unique(step_written, wpaths)
                    _append_unique(cur.written_paths, wpaths)
                    _append_unique(all_written, wpaths)
                    for wp in wpaths:
                        if "/scratch/" in wp or wp.endswith((".md", ".json")):
                            _append_unique(step_artifacts, [wp])
                            _append_unique(cur.artifacts, [wp])
                            _append_unique(all_artifacts, [wp])
                if isinstance(targs, dict):
                    blob = json.dumps(targs, ensure_ascii=False)
                    step_dispatch.append(blob)
                    step_text.append(blob)
                    cur.dispatch_blobs.append(blob)
                    cur.text_blobs.append(blob)
                    for key in ("Path", "path", "Cwd", "cwd"):
                        pv = targs.get(key)
                        if isinstance(pv, str) and pv.startswith(("/", "~/")):
                            exp = _expand_user_path(pv, roots.home)
                            parent = str(Path(exp).parent)
                            if step_cwd is None:
                                step_cwd = parent
                            _append_unique(cur.extra_cwds, [parent])
                            _append_unique(extra_cwds, [parent])

            content = str(rec.get("content") or "")
            step_prose: list[str] = []
            if content:
                step_prose.append(content)
                step_text.append(content)
                cur.prose_blobs.append(content)
                cur.text_blobs.append(content)

            status = str(rec.get("status") or "").upper()
            step_errs = 0
            step_err_samples: list[str] = []
            step_ended_err = False
            step_aborted = False
            if status in ("ERROR", "CANCELED"):
                step_ended_err = True
                step_aborted = status == "CANCELED"
                cur.ended_with_error = True
                cur.aborted = step_aborted
                if status == "ERROR":
                    cur.tool_errors += 1
                    step_errs += 1
                    err_txt = _safe_error_summary(
                        "planner",
                        detail=str(rec.get("error") or "PLANNER_RESPONSE ERROR"),
                        home_dir=home_str,
                    )
                    if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                        cur.error_samples.append(err_txt)
                    step_err_samples.append(err_txt)
            else:
                cur.ended_with_error = False
                cur.aborted = False

            cur.steps.append(
                StepMetric(
                    step_index=step_idx,
                    ts=ts,
                    end_ts=ts,
                    step_type="planner",
                    raw_input=inp,
                    raw_cache_read=cr,
                    raw_output=out,
                    raw_reasoning=None,
                    tool_calls=len(tcalls),
                    tool_errors=step_errs,
                    error_samples=step_err_samples,
                    polling_calls=step_polling,
                    cache_miss_spikes=step_spikes,
                    model=m_base,
                    effort=m_eff,
                    cwd=step_cwd,
                    written_paths=step_written,
                    artifacts=step_artifacts,
                    dispatch_blobs=step_dispatch,
                    prose_blobs=step_prose,
                    text_blobs=step_text,
                    ended_with_error=step_ended_err,
                    aborted=step_aborted,
                    is_wait_call=step_wait_call,
                )
            )

        elif rtype == "GENERIC":
            content = str(rec.get("content") or "")
            err_msg = rec.get("error")
            status = str(rec.get("status") or "").upper()
            step_text_g = [content] if content else []
            step_artifacts_g: list[str] = []
            step_waits: list[WaitInterval] = []
            step_end_ts = ts

            if content:
                cur.text_blobs.append(content)
                for m_sha in _GIT_COMMIT_SHA_RE.finditer(content):
                    _append_unique(cur.evidenced_commit_shas, [m_sha.group(1)])
                m_comp = _AGY_COMPLETED_RE.search(content)
                m_crea = _AGY_CREATED_RE.search(content)
                comp_dt = _parse_ts(m_comp.group(1)) if m_comp else None
                crea_dt = _parse_ts(m_crea.group(1)) if m_crea else None
                if comp_dt is not None and comp_dt > cur.end_ts:
                    cur.end_ts = comp_dt

                if pending_wait is not None:
                    wkind, wstart = pending_wait
                    ws = crea_dt or wstart
                    we = comp_dt or ts
                    if we > ws:
                        wi = WaitInterval(ws, we, wkind)
                        step_waits.append(wi)
                        cur.wait_intervals.append(wi)
                    # IMPORTANT (P1-16): Do NOT stretch step_end_ts across wait interval!
                    # Active work before the wait ended at ws (ts), NOT we!
                    step_end_ts = ts
                    pending_wait = None
                elif comp_dt is not None and comp_dt > step_end_ts:
                    # For non-wait commands (e.g. run_command), Completed At is true command end
                    step_end_ts = comp_dt

            is_err = False
            err_snippet = ""
            tool_label = last_tool_names[-1] if last_tool_names else "generic"
            if status in ("ERROR", "CANCELED") or err_msg:
                is_err = True
                err_snippet = _safe_error_summary(
                    tool_label,
                    detail=str(err_msg or f"status={status}"),
                    home_dir=home_str,
                )
            else:
                m_ec = _EXIT_CODE_RE.search(content)
                if m_ec and int(m_ec.group(1)) != 0:
                    is_err = True
                    # P1-02: never echo raw command line into error_samples
                    err_snippet = _safe_error_summary(
                        tool_label,
                        exit_code=int(m_ec.group(1)),
                        home_dir=home_str,
                    )

            if is_err:
                cur.tool_errors += 1
                if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                    cur.error_samples.append(err_snippet)
                if "artifact directory" in (str(err_msg or "") + " " + content).lower():
                    for rp in _extract_paths_from_text(str(err_msg or "") + " " + content, roots.home):
                        _append_unique(step_artifacts_g, [rp])
                        _append_unique(cur.artifacts, [rp])
                        _append_unique(all_artifacts, [rp])

            cur.steps.append(
                StepMetric(
                    step_index=step_idx,
                    ts=ts,
                    end_ts=step_end_ts,
                    step_type="generic",
                    tool_errors=1 if is_err else 0,
                    error_samples=[err_snippet] if is_err else [],
                    wait_intervals=step_waits,
                    artifacts=step_artifacts_g,
                    text_blobs=step_text_g,
                )
            )
            last_tool_names = []

        elif rtype == "SYSTEM_MESSAGE":
            content = str(rec.get("content") or "")
            if content:
                cur.text_blobs.append(content)
            cur.steps.append(
                StepMetric(
                    step_index=step_idx,
                    ts=ts,
                    end_ts=ts,
                    step_type="system",
                    text_blobs=[content] if content else [],
                )
            )

    cwd: str | None = ref.cwd_hint
    parent_sid: str | None = None
    db_path = roots.agy / "conversation_summaries.db"
    con = _connect_sqlite_ro(db_path)
    if con is not None:
        try:
            row = con.execute(
                "SELECT title, workspace_uris, parent_conversation_id "
                "FROM conversation_summaries WHERE conversation_id = ?",
                (ref.session_id,),
            ).fetchone()
            if row:
                if row[0] and not title:
                    title = _clean_title_from_prompt(str(row[0]), home_str)
                if row[1]:
                    for uri in _parse_workspace_uris(row[1]):
                        if cwd is None:
                            cwd = uri
                        _append_unique(extra_cwds, [uri])
                if row[2]:
                    parent_sid = str(row[2]).strip() or None
        except sqlite3.Error:
            pass
        finally:
            con.close()

    if had_planner_response:
        gaps.append(
            _make_gap(
                "agy_reasoning_tokens_unavailable",
                f"agy:{ref.session_id[:8]}",
                "Antigravity transcripts do not emit separate reasoning_output token counts",
            )
        )

    if model_seen is None and ref.model_hint:
        model_seen, h_eff = _split_agy_model_effort(ref.model_hint)
        if effort_seen is None:
            effort_seen = ref.effort_hint or h_eff
    elif effort_seen is None and ref.effort_hint:
        effort_seen = ref.effort_hint

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        parent_session_id=parent_sid,
        unreadable_reasons=unreadable,
    )


def _query_codex_thread_meta(roots: CLIRoots, sid: str) -> dict[str, Any]:
    dbs = sorted(roots.codex.glob("state_*.sqlite"), reverse=True)
    for db in dbs:
        con = _connect_sqlite_ro(db)
        if con is None:
            continue
        try:
            cols_info = con.execute("PRAGMA table_info(threads)").fetchall()
            cols = {c[1] for c in cols_info}
            wanted = [
                c
                for c in (
                    "id",
                    "rollout_path",
                    "cwd",
                    "title",
                    "model",
                    "reasoning_effort",
                    "agent_nickname",
                    "agent_role",
                    "agent_path",
                    "git_sha",
                    "git_branch",
                )
                if c in cols
            ]
            if not wanted:
                continue
            row = con.execute(
                f"SELECT {', '.join(wanted)} FROM threads WHERE id = ?",
                (sid,),
            ).fetchone()
            if row:
                return dict(zip(wanted, row))
        except sqlite3.Error:
            pass
        finally:
            con.close()
    return {}


_CODEX_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _parse_codex_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    home_str = str(roots.home)
    meta = _query_codex_thread_meta(roots, ref.session_id)
    model_seen: str | None = meta.get("model") or ref.model_hint
    effort_seen: str | None = meta.get("reasoning_effort") or ref.effort_hint
    cwd: str | None = meta.get("cwd") or ref.cwd_hint
    head_commit: str | None = meta.get("git_sha")
    title: str | None = _clean_title_from_prompt(str(meta["title"]), home_str) if meta.get("title") else None
    parent_sid: str | None = None
    agent_nickname: str | None = meta.get("agent_nickname")
    agent_role: str | None = meta.get("agent_role")
    agent_path: str | None = meta.get("agent_path")
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []

    turns: list[ParsedTurn] = []
    cur: ParsedTurn | None = None

    # P1-20 & P1-21: Per-field cumulative baseline & fallback tracking
    settled_tot: dict[str, int] = {k: 0 for k in _CODEX_TOKEN_FIELDS}
    cur_tot: dict[str, int | None] = {k: None for k in _CODEX_TOKEN_FIELDS}
    fallback_sum: dict[str, int | None] = {k: None for k in _CODEX_TOKEN_FIELDS}
    seen_any_token_in_turn = False
    token_events_in_turn = 0
    # P2-14: per-turn wait binding (cleared on task_complete / turn_aborted / new task_started)
    pending_user_wait_start: datetime | None = None
    # P2-15: per-turn tool error dedup by call_id
    errored_call_ids: set[str] = set()
    call_name_by_id: dict[str, str] = {}

    def _finalize_turn() -> None:
        nonlocal cur, cur_tot, fallback_sum, seen_any_token_in_turn, token_events_in_turn
        nonlocal pending_user_wait_start, errored_call_ids, call_name_by_id
        if cur is None:
            return
        pending_user_wait_start = None
        errored_call_ids = set()
        call_name_by_id = {}
        if seen_any_token_in_turn:
            cur.tokens_observed = True
            field_vals: dict[str, int | None] = {}
            counter_reset = False
            for k in _CODEX_TOKEN_FIELDS:
                ct = cur_tot[k]
                fb = fallback_sum[k]
                if ct is not None:
                    if ct < settled_tot[k]:
                        # Counter reset mid-session
                        counter_reset = True
                        delta = fb if fb is not None else ct
                        settled_tot[k] = ct
                    else:
                        delta = ct - settled_tot[k]
                        settled_tot[k] = ct
                    field_vals[k] = max(0, delta)
                elif fb is not None:
                    # P1-21: Advance cumulative baseline when turn only emitted last_token_usage!
                    field_vals[k] = max(0, fb)
                    settled_tot[k] += max(0, fb)
                else:
                    field_vals[k] = None
            if counter_reset:
                gaps.append(
                    _make_gap(
                        "codex_token_counter_reset",
                        f"codex:{ref.session_id[:8]}",
                        "Codex cumulative token counter reset between turns; delta recovered from turn usage",
                    )
                )
            cur.raw_input = field_vals["input_tokens"]
            cur.raw_cache_read = field_vals["cached_input_tokens"]
            cur.raw_cache_write = field_vals["cache_write_input_tokens"]
            cur.raw_output = field_vals["output_tokens"]
            cur.raw_reasoning = field_vals["reasoning_output_tokens"]
        if cur.model is None:
            cur.model = model_seen
        if cur.effort is None:
            cur.effort = effort_seen
        if cur.cwd is None:
            cur.cwd = cwd
        cur_tot = {k: None for k in _CODEX_TOKEN_FIELDS}
        fallback_sum = {k: None for k in _CODEX_TOKEN_FIELDS}
        seen_any_token_in_turn = False
        token_events_in_turn = 0

    def _start_turn(ts: datetime, user_text: str = "", turn_id_str: str | None = None) -> ParsedTurn:
        nonlocal cur, cur_tot, fallback_sum, seen_any_token_in_turn, token_events_in_turn
        nonlocal pending_user_wait_start, errored_call_ids, call_name_by_id
        if cur is not None:
            _finalize_turn()
        cur = ParsedTurn(
            turn_idx=len(turns),
            start_ts=ts,
            end_ts=ts,
            user_text=user_text,
            cost_usd=None,
            cost_provenance="unavailable",
            turn_id_str=turn_id_str,
        )
        if user_text:
            cur.text_blobs.append(user_text)
            cur.dispatch_blobs.append(user_text)
        turns.append(cur)
        cur_tot = {k: None for k in _CODEX_TOKEN_FIELDS}
        fallback_sum = {k: None for k in _CODEX_TOKEN_FIELDS}
        seen_any_token_in_turn = False
        token_events_in_turn = 0
        pending_user_wait_start = None
        errored_call_ids = set()
        call_name_by_id = {}
        return cur

    for path in ref.paths:
        for rec in _iter_jsonl_lines(path, eff_env, gaps, f"codex:{ref.session_id[:8]}", unreadable):
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            ts = _parse_ts(rec.get("timestamp"))

            if rtype == "session_meta":
                if payload.get("cwd"):
                    cwd = str(payload["cwd"])
                    _append_unique(extra_cwds, [cwd])
                git_meta = payload.get("git")
                if isinstance(git_meta, dict) and git_meta.get("commit_hash"):
                    head_commit = str(git_meta["commit_hash"])
                src = payload.get("source")
                if isinstance(src, dict):
                    sub = src.get("subagent")
                    if isinstance(sub, dict):
                        ts_spawn = sub.get("thread_spawn")
                        if isinstance(ts_spawn, dict):
                            if ts_spawn.get("parent_thread_id"):
                                parent_sid = str(ts_spawn["parent_thread_id"])
                            if ts_spawn.get("agent_nickname"):
                                agent_nickname = str(ts_spawn["agent_nickname"])
                            if ts_spawn.get("agent_role"):
                                agent_role = str(ts_spawn["agent_role"])
                            if ts_spawn.get("agent_path"):
                                agent_path = str(ts_spawn["agent_path"])
                continue

            if rtype == "turn_context":
                if payload.get("model"):
                    model_seen = str(payload["model"])
                    if cur is not None:
                        cur.model = model_seen
                if payload.get("effort"):
                    effort_seen = str(payload["effort"])
                    if cur is not None:
                        cur.effort = effort_seen
                if payload.get("cwd"):
                    tcwd = str(payload["cwd"])
                    if cwd is None:
                        cwd = tcwd
                    if cur is not None:
                        cur.cwd = tcwd
                        _append_unique(cur.extra_cwds, [tcwd])
                    _append_unique(extra_cwds, [tcwd])
                continue

            if rtype == "token_usage_record":
                if payload.get("model"):
                    model_seen = str(payload["model"])
                    if cur is not None:
                        cur.model = model_seen
                continue

            if rtype == "event_msg":
                ptype = payload.get("type")
                if ptype == "thread_settings_applied":
                    if payload.get("reasoning_effort"):
                        effort_seen = str(payload["reasoning_effort"])
                        if cur is not None:
                            cur.effort = effort_seen
                    if payload.get("model"):
                        model_seen = str(payload["model"])
                        if cur is not None:
                            cur.model = model_seen
                    continue

                if ptype == "task_started":
                    t_start = ts or _parse_ts(payload.get("started_at"))
                    if t_start is not None:
                        _start_turn(t_start, turn_id_str=payload.get("turn_id"))
                    continue

                if ptype == "user_message":
                    # P2-05: Real user message event in Codex (distinct from injected AGENTS context!)
                    umsg = str(payload.get("message") or payload.get("text") or "")
                    if cur is None and ts is not None:
                        _start_turn(ts, umsg)
                    elif cur is not None and umsg:
                        cur.user_text = umsg
                        cur.text_blobs.append(umsg)
                        cur.dispatch_blobs.append(umsg)
                        if ts is not None and ts > cur.end_ts:
                            cur.end_ts = ts
                        if pending_user_wait_start is not None and ts is not None and ts > pending_user_wait_start:
                            cur.wait_intervals.append(WaitInterval(pending_user_wait_start, ts, "human_wait"))
                            pending_user_wait_start = None
                    if title is None and umsg.strip():
                        title = _clean_title_from_prompt(umsg, home_str)
                    continue

                if ptype == "task_complete":
                    t_end = ts or _parse_ts(payload.get("completed_at"))
                    if cur is None and t_end is not None:
                        dur_ms = payload.get("duration_ms")
                        t_start = (
                            t_end - timedelta(milliseconds=float(dur_ms))
                            if isinstance(dur_ms, (int, float))
                            else t_end
                        )
                        _start_turn(t_start, turn_id_str=payload.get("turn_id"))
                    if cur is not None and t_end is not None:
                        if t_end > cur.end_ts:
                            cur.end_ts = t_end
                        msg = payload.get("last_agent_message")
                        if isinstance(msg, str) and msg:
                            cur.prose_blobs.append(msg)
                            cur.text_blobs.append(msg)
                    _finalize_turn()
                    cur = None
                    continue

                if ptype == "turn_aborted":
                    # P2-15: Preserve abort end timestamp and aborted outcome!
                    if cur is not None:
                        if ts is not None and ts > cur.end_ts:
                            cur.end_ts = ts
                        cur.ended_with_error = True
                        cur.aborted = True
                        _finalize_turn()
                        cur = None
                    continue

                if ptype == "token_count":
                    if cur is None and ts is not None:
                        _start_turn(ts)
                    if cur is not None and ts is not None and ts > cur.end_ts:
                        cur.end_ts = ts
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    tot = info.get("total_token_usage")
                    last = info.get("last_token_usage")
                    if isinstance(tot, dict):
                        seen_any_token_in_turn = True
                        for k in _CODEX_TOKEN_FIELDS:
                            v = _opt_int(tot.get(k))
                            if v is not None:
                                cur_tot[k] = v
                    if isinstance(last, dict):
                        seen_any_token_in_turn = True
                        for k in _CODEX_TOKEN_FIELDS:
                            v = _opt_int(last.get(k))
                            if v is not None:
                                fallback_sum[k] = _add_opt_int(fallback_sum[k], v)
                        li = _opt_int(last.get("input_tokens")) or 0
                        lc = _opt_int(last.get("cached_input_tokens")) or 0
                        lcw = _opt_int(last.get("cache_write_input_tokens")) or 0
                        uncached = max(0, li - lc - lcw)
                        if (
                            cur is not None
                            and token_events_in_turn > 0
                            and lc == 0
                            and uncached > CACHE_MISS_SPIKE_THRESHOLD
                        ):
                            cur.cache_miss_spikes.append(
                                {
                                    "step_or_turn": token_events_in_turn,
                                    "ts": _fmt_iso(ts),
                                    "input_uncached": uncached,
                                }
                            )
                        token_events_in_turn += 1
                    rl = payload.get("rate_limits")
                    if cur is not None and isinstance(rl, dict):
                        cur.rate_limit_snapshot = rl
                    continue

                if ptype == "item_completed":
                    if cur is not None and ts is not None and ts > cur.end_ts:
                        cur.end_ts = ts
                    item = payload.get("item") if isinstance(payload.get("item"), dict) else payload
                    if isinstance(item, dict):
                        ec = item.get("exit_code")
                        cid = str(item.get("call_id") or item.get("id") or "")
                        if isinstance(ec, int) and ec != 0 and cur is not None:
                            if not cid or cid not in errored_call_ids:
                                if cid:
                                    errored_call_ids.add(cid)
                                cur.tool_errors += 1
                                if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                                    tname = call_name_by_id.get(cid) or str(item.get("type") or "command")
                                    # P1-02: Never echo raw command line into error_samples!
                                    cur.error_samples.append(
                                        _safe_error_summary(tname, exit_code=ec, home_dir=home_str)
                                    )
                    continue

                if ptype in ("request_user_input", "waiting_for_plan_input"):
                    if cur is not None and ts is not None:
                        pending_user_wait_start = ts
                    continue

            if rtype == "response_item":
                ptype = payload.get("type")
                if cur is None and ts is not None:
                    _start_turn(ts)
                if cur is not None and ts is not None and ts > cur.end_ts:
                    cur.end_ts = ts
                if (
                    pending_user_wait_start is not None
                    and ts is not None
                    and ptype == "message"
                    and payload.get("role") == "user"
                ):
                    txt_chk = _extract_content_text(payload.get("content"))
                    if not _is_codex_injected_context(txt_chk):
                        if cur is not None and ts > pending_user_wait_start:
                            cur.wait_intervals.append(WaitInterval(pending_user_wait_start, ts, "human_wait"))
                        pending_user_wait_start = None
                if ptype == "message":
                    role = payload.get("role")
                    txt = _extract_content_text(payload.get("content"))
                    if txt and cur is not None:
                        cur.text_blobs.append(txt)
                        if role == "user":
                            # P2-05: Skip injected AGENTS.md / environment_context blocks!
                            if not _is_codex_injected_context(txt):
                                cur.dispatch_blobs.append(txt)
                                if not cur.user_text:
                                    cur.user_text = txt
                                if title is None:
                                    title = _clean_title_from_prompt(txt, home_str)
                        else:
                            cur.prose_blobs.append(txt)
                elif ptype in ("function_call", "custom_tool_call"):
                    if cur is not None:
                        cur.tool_calls += 1
                        tname = str(payload.get("name") or "")
                        cid = str(payload.get("call_id") or payload.get("id") or "")
                        if cid and tname:
                            call_name_by_id[cid] = tname
                        targs = payload.get("arguments") or payload.get("input")
                        if _looks_like_polling_tool(tname, targs):
                            cur.polling_calls += 1
                        wpaths = _extract_written_path_from_tool(tname, targs, roots.home)
                        if wpaths:
                            _append_unique(cur.written_paths, wpaths)
                            _append_unique(all_written, wpaths)
                            _append_unique(cur.artifacts, wpaths)
                            _append_unique(all_artifacts, wpaths)
                        arg_str = targs if isinstance(targs, str) else (json.dumps(targs, ensure_ascii=False) if isinstance(targs, dict) else "")
                        if arg_str:
                            cur.text_blobs.append(arg_str)
                            cur.dispatch_blobs.append(arg_str)
                elif ptype in ("function_call_output", "custom_tool_call_output"):
                    out_s = str(payload.get("output") or "")
                    cid = str(payload.get("call_id") or payload.get("id") or "")
                    if out_s and cur is not None:
                        for m_sha in _GIT_COMMIT_SHA_RE.finditer(out_s):
                            _append_unique(cur.evidenced_commit_shas, [m_sha.group(1)])
                        m_ec = _EXIT_CODE_RE.search(out_s)
                        if m_ec and int(m_ec.group(1)) != 0:
                            # P2-15: Deduplicate tool error by call_id!
                            if not cid or cid not in errored_call_ids:
                                if cid:
                                    errored_call_ids.add(cid)
                                cur.tool_errors += 1
                                if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                                    tname = call_name_by_id.get(cid) or "tool"
                                    cur.error_samples.append(
                                        _safe_error_summary(tname, exit_code=int(m_ec.group(1)), home_dir=home_str)
                                    )

    if cur is not None:
        _finalize_turn()

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        head_commit=head_commit,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        parent_session_id=parent_sid,
        agent_nickname=agent_nickname,
        agent_role=agent_role,
        agent_path=agent_path,
        unreadable_reasons=unreadable,
    )


def _parse_claude_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    path = ref.paths[0]
    home_str = str(roots.home)
    model_seen: str | None = ref.model_hint
    effort_seen: str | None = ref.effort_hint
    effort_from_api: str | None = None
    effort_from_cmd: str | None = None
    provider: str | None = None
    cwd: str | None = ref.cwd_hint
    parent_sid: str | None = None
    title: str | None = None
    total_cost_usd: float | None = None
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []

    turns: list[ParsedTurn] = []
    cur: ParsedTurn | None = None
    # P1-22: Separate seen_msg_ids from msg_usage_by_id so initial chunks without usage never duplicate!
    seen_msg_ids: set[str] = set()
    msg_order: list[str] = []
    msg_usage_by_id: dict[str, dict[str, Any]] = {}
    msg_ts_by_id: dict[str, datetime] = {}
    seen_tool_use_ids: set[str] = set()
    ask_user_pending: dict[str, datetime] = {}

    def _finalize_turn() -> None:
        nonlocal cur, seen_msg_ids, msg_order, msg_usage_by_id, msg_ts_by_id, seen_tool_use_ids, ask_user_pending
        if cur is None:
            return
        usage_idx = 0
        for mid in msg_order:
            usage = msg_usage_by_id.get(mid)
            if not isinstance(usage, dict):
                continue
            inp = _opt_int(usage.get("input_tokens"))
            cr = _opt_int(usage.get("cache_read_input_tokens"))
            cw = _opt_int(usage.get("cache_creation_input_tokens"))
            out = _opt_int(usage.get("output_tokens"))
            if inp is not None or cr is not None or cw is not None or out is not None:
                cur.tokens_observed = True
                cur.raw_input = _add_opt_int(cur.raw_input, inp)
                cur.raw_cache_read = _add_opt_int(cur.raw_cache_read, cr)
                cur.raw_cache_write = _add_opt_int(cur.raw_cache_write, cw)
                cur.raw_output = _add_opt_int(cur.raw_output, out)
            details = usage.get("output_tokens_details")
            if isinstance(details, dict):
                rt = _opt_int(details.get("thinking_tokens"))
                if rt is not None:
                    cur.raw_reasoning = _add_opt_int(cur.raw_reasoning, rt)
            if usage_idx > 0 and (cr or 0) == 0 and (inp or 0) > CACHE_MISS_SPIKE_THRESHOLD:
                cur.cache_miss_spikes.append(
                    {
                        "step_or_turn": usage_idx,
                        "ts": _fmt_iso(msg_ts_by_id.get(mid) or cur.end_ts),
                        "input_uncached": inp,
                    }
                )
            usage_idx += 1
        if cur.model is None:
            cur.model = model_seen
        if cur.effort is None:
            cur.effort = effort_from_api or effort_from_cmd or effort_seen
        if cur.cwd is None:
            cur.cwd = cwd
        seen_msg_ids = set()
        msg_order = []
        msg_usage_by_id = {}
        msg_ts_by_id = {}
        seen_tool_use_ids = set()
        ask_user_pending = {}

    def _start_turn(ts: datetime, user_text: str, turn_cwd: str | None = None) -> ParsedTurn:
        nonlocal cur
        if cur is not None:
            _finalize_turn()
        cur = ParsedTurn(
            turn_idx=len(turns),
            start_ts=ts,
            end_ts=ts,
            user_text=user_text,
            cost_usd=None,
            cost_provenance="unavailable",
            cwd=turn_cwd or cwd,
        )
        if turn_cwd:
            _append_unique(cur.extra_cwds, [turn_cwd])
        if user_text:
            cur.text_blobs.append(user_text)
            cur.dispatch_blobs.append(user_text)
        turns.append(cur)
        return cur

    for rec in _iter_jsonl_lines(path, eff_env, gaps, f"claude:{ref.session_id[:8]}", unreadable):
        rtype = rec.get("type")
        rec_cwd = str(rec["cwd"]) if rec.get("cwd") else None
        if rec_cwd:
            if cwd is None:
                cwd = rec_cwd
            _append_unique(extra_cwds, [rec_cwd])
            if cur is not None:
                if cur.cwd is None:
                    cur.cwd = rec_cwd
                _append_unique(cur.extra_cwds, [rec_cwd])
        if rec.get("parentSessionId") and parent_sid is None:
            parent_sid = str(rec["parentSessionId"])

        # Shutdown flush records: NEVER touch turn timestamps!
        if rtype == "cost-state":
            if rec.get("totalCostUSD") is not None:
                try:
                    total_cost_usd = float(rec["totalCostUSD"])
                except (TypeError, ValueError):
                    pass
            continue
        if rtype == "last-prompt":
            continue

        if rtype == "api-request-route":
            if rec.get("provider"):
                provider = str(rec["provider"])
            continue

        if rtype == "api-request":
            params = rec.get("params") if isinstance(rec.get("params"), dict) else {}
            if params.get("model"):
                model_seen = str(params["model"])
                if cur is not None:
                    cur.model = model_seen
            oc = params.get("output_config")
            if isinstance(oc, dict) and oc.get("effort"):
                effort_from_api = str(oc["effort"]).strip().lower()
                if cur is not None:
                    cur.effort = effort_from_api
            continue

        ts = _parse_ts(rec.get("timestamp"))

        if rtype == "user":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            content = msg.get("content")
            is_meta = rec.get("isMeta") is True
            is_tool_result_only = False
            if isinstance(content, list) and content:
                if all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    is_tool_result_only = True
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    tuid = str(b.get("tool_use_id") or "")
                    if tuid and tuid in ask_user_pending and ts is not None and cur is not None:
                        wstart = ask_user_pending.pop(tuid)
                        if ts > wstart:
                            cur.wait_intervals.append(WaitInterval(wstart, ts, "human_wait"))
                    tr_txt = _extract_content_text(b.get("content"))
                    if tr_txt and cur is not None:
                        for m_sha in _GIT_COMMIT_SHA_RE.finditer(tr_txt):
                            _append_unique(cur.evidenced_commit_shas, [m_sha.group(1)])
                    if b.get("is_error") is True and cur is not None:
                        cur.tool_errors += 1
                        if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                            cur.error_samples.append(
                                _safe_error_summary("tool_result", detail="is_error=true", home_dir=home_str)
                            )
                    if cur is not None and ts is not None and ts > cur.end_ts:
                        cur.end_ts = ts

            if is_tool_result_only:
                continue

            text = _extract_content_text(content)
            m_eff = _CLAUDE_EFFORT_CMD_RE.search(text)
            if m_eff:
                effort_from_cmd = m_eff.group(1).strip().lower()
            if is_meta:
                if cur is not None:
                    if text:
                        cur.text_blobs.append(text)
                    if ts is not None and ts > cur.end_ts:
                        cur.end_ts = ts
                continue
            if ts is not None:
                if title is None and text.strip():
                    title = _clean_title_from_prompt(text, home_str)
                _start_turn(ts, text, turn_cwd=rec_cwd)
            continue

        if rtype == "assistant":
            if cur is None and ts is not None:
                _start_turn(ts, "", turn_cwd=rec_cwd)
            if cur is not None and ts is not None and ts > cur.end_ts:
                cur.end_ts = ts
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            raw_req_model = rec.get("requestedModel")
            req_model = raw_req_model.strip() if isinstance(raw_req_model, str) else ""
            raw_msg_model = msg.get("model")
            msg_model = raw_msg_model.strip() if isinstance(raw_msg_model, str) else ""
            cand_model = (
                req_model
                if req_model and req_model not in ("<synthetic>", "unknown")
                else (msg_model if msg_model and msg_model not in ("<synthetic>", "unknown") else "")
            )
            if cand_model:
                model_seen = cand_model
                if cur is not None:
                    cur.model = model_seen
            mid = str(msg.get("id") or rec.get("uuid") or f"anon-{len(msg_order)}")
            # P1-22: Track membership via seen_msg_ids, independent of whether this chunk had usage!
            if mid not in seen_msg_ids:
                seen_msg_ids.add(mid)
                msg_order.append(mid)
            if isinstance(msg.get("usage"), dict):
                msg_usage_by_id[mid] = msg["usage"]
            if ts is not None:
                msg_ts_by_id[mid] = ts

            if rec.get("isApiErrorMessage") is True and cur is not None:
                cur.tool_errors += 1
                if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                    cur.error_samples.append(
                        _safe_error_summary("api_error", detail=f"status={rec.get('apiErrorStatus')}", home_dir=home_str)
                    )

            content = msg.get("content")
            if isinstance(content, list) and cur is not None:
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype == "text" and isinstance(b.get("text"), str):
                        cur.prose_blobs.append(b["text"])
                        cur.text_blobs.append(b["text"])
                    elif btype == "tool_use":
                        tuid = str(b.get("id") or f"{mid}:{b.get('name')}:{len(seen_tool_use_ids)}")
                        if tuid in seen_tool_use_ids:
                            continue
                        seen_tool_use_ids.add(tuid)
                        cur.tool_calls += 1
                        tname = str(b.get("name") or "")
                        tinput = b.get("input")
                        if _looks_like_polling_tool(tname, tinput):
                            cur.polling_calls += 1
                        if tname.lower() in ("askuserquestion", "ask_user_question") and ts is not None:
                            ask_user_pending[tuid] = ts
                        wpaths = _extract_written_path_from_tool(tname, tinput, roots.home)
                        if wpaths:
                            _append_unique(cur.written_paths, wpaths)
                            _append_unique(all_written, wpaths)
                            _append_unique(cur.artifacts, wpaths)
                            _append_unique(all_artifacts, wpaths)
                        if isinstance(tinput, dict):
                            blob = json.dumps(tinput, ensure_ascii=False)
                            # P2-07: Claude tool_use inputs (e.g. Bash) go into dispatch_blobs!
                            cur.dispatch_blobs.append(blob)
                            cur.text_blobs.append(blob)
            continue

        if rtype == "system":
            sub = rec.get("subtype")
            if sub == "turn_duration" and cur is not None:
                dur_ms = rec.get("durationMs")
                if ts is not None:
                    cur.end_ts = ts
                    if isinstance(dur_ms, (int, float)) and dur_ms >= 0:
                        computed_start = ts - timedelta(milliseconds=float(dur_ms))
                        if computed_start < cur.start_ts:
                            cur.start_ts = computed_start
                _finalize_turn()
                cur = None
            elif sub == "api_error" and cur is not None:
                cur.tool_errors += 1
                if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                    cur.error_samples.append(
                        _safe_error_summary("api_error", detail="system api_error", home_dir=home_str)
                    )

    if cur is not None:
        _finalize_turn()

    effort_seen = effort_from_api or effort_from_cmd or effort_seen
    for t in turns:
        if t.effort is None:
            t.effort = effort_seen

    # P1-23: Honest Claude cost-state provenance — NEVER prorate session totalCostUSD across
    # individual turns as provider_reported!
    cost_prov = "unavailable"
    if total_cost_usd is not None:
        if provider == "customEndpoint":
            cost_prov = "client_estimated"
            gaps.append(
                _make_gap(
                    "cost_synthetic_custom_endpoint",
                    f"claude:{ref.session_id[:8]}",
                    f"Claude cost-state (${total_cost_usd:.4f}) is a synthetic client estimate under provider=customEndpoint; tagged client_estimated",
                )
            )
        elif provider:
            cost_prov = "provider_reported"
        else:
            # Missing api-request-route: cost-state is still client-computed, cannot assert provider_reported
            cost_prov = "client_estimated"
            gaps.append(
                _make_gap(
                    "claude_cost_route_unknown",
                    f"claude:{ref.session_id[:8]}",
                    "Claude cost-state lacks api-request-route provider metadata; tagged client_estimated",
                )
            )

        if len(turns) == 1:
            turns[0].cost_usd = round(total_cost_usd, 6)
            turns[0].cost_provenance = cost_prov
        elif len(turns) > 1:
            # Do NOT fabricate per-turn bills by prorating session totalCostUSD!
            gaps.append(
                _make_gap(
                    "claude_session_cost_not_per_turn",
                    f"claude:{ref.session_id[:8]}",
                    f"Claude only logs session-level cost-state (${total_cost_usd:.4f}) across {len(turns)} turns; per-turn USD left unavailable",
                )
            )

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        parent_session_id=parent_sid,
        cost_usd_session=total_cost_usd,
        cost_provenance_session=cost_prov,
        claude_provider=provider,
        unreadable_reasons=unreadable,
    )


def _parse_grok_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    home_str = str(roots.home)
    sdir = ref.session_dir or ref.paths[0].parent
    summary = _read_json_file(sdir / "summary.json")
    signals = _read_json_file(sdir / "signals.json")
    summary = summary if isinstance(summary, dict) else {}
    signals = signals if isinstance(signals, dict) else {}

    model_seen: str | None = (
        summary.get("current_model_id")
        or signals.get("primaryModelId")
        or (signals.get("modelsUsed")[0] if isinstance(signals.get("modelsUsed"), list) and signals.get("modelsUsed") else None)
        or ref.model_hint
    )
    effort_seen: str | None = summary.get("reasoning_effort") or ref.effort_hint
    info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
    cwd: str | None = info.get("cwd") or ref.cwd_hint
    git_root: str | None = summary.get("git_root_dir")
    if isinstance(git_root, str):
        git_root = git_root.rstrip("/") or None
    head_commit: str | None = summary.get("head_commit")
    raw_title = summary.get("generated_title") or summary.get("session_summary")
    title: str | None = _clean_title_from_prompt(str(raw_title), home_str) if raw_title else None
    extra_cwds: list[str] = []
    if cwd:
        _append_unique(extra_cwds, [cwd])
    if git_root:
        _append_unique(extra_cwds, [git_root])

    # 1. Parse events.jsonl
    event_turns: list[dict[str, Any]] = []
    cur_ev: dict[str, Any] | None = None
    perm_req_ts: datetime | None = None

    events_path = sdir / "events.jsonl"
    if events_path.is_file():
        for rec in _iter_jsonl_lines(events_path, eff_env, gaps, f"grok:{ref.session_id[:8]}", unreadable):
            etype = rec.get("type")
            ts = _parse_ts(rec.get("ts") or rec.get("timestamp"))
            if etype == "turn_started":
                if cur_ev is not None:
                    event_turns.append(cur_ev)
                if rec.get("model_id"):
                    model_seen = str(rec["model_id"])
                cur_ev = {
                    "start_ts": ts,
                    "end_ts": ts,
                    "prompt_id": rec.get("prompt_id"),
                    "turn_number": rec.get("turn_number"),
                    "model": rec.get("model_id") or model_seen,
                    "tool_calls": 0,
                    "tool_errors": 0,
                    "error_samples": [],
                    "wait_intervals": [],
                    "ended_with_error": False,
                    "aborted": False,
                }
                perm_req_ts = None
            elif etype == "turn_ended":
                if cur_ev is None:
                    cur_ev = {
                        "start_ts": ts,
                        "end_ts": ts,
                        "prompt_id": rec.get("prompt_id"),
                        "turn_number": rec.get("turn_number"),
                        "model": model_seen,
                        "tool_calls": 0,
                        "tool_errors": 0,
                        "error_samples": [],
                        "wait_intervals": [],
                        "ended_with_error": False,
                        "aborted": False,
                    }
                if ts is not None:
                    cur_ev["end_ts"] = ts
                outcome = str(rec.get("outcome") or "").lower()
                if outcome in ("error", "failed", "canceled", "cancelled", "aborted"):
                    cur_ev["ended_with_error"] = True
                    cur_ev["aborted"] = outcome in ("canceled", "cancelled", "aborted")
                event_turns.append(cur_ev)
                cur_ev = None
                perm_req_ts = None
            elif etype == "permission_requested":
                perm_req_ts = ts
            elif etype == "permission_resolved":
                if cur_ev is not None and ts is not None:
                    wait_ms = rec.get("wait_ms")
                    if isinstance(wait_ms, (int, float)) and wait_ms > 0:
                        ws = ts - timedelta(milliseconds=float(wait_ms))
                        cur_ev["wait_intervals"].append(WaitInterval(ws, ts, "human_wait"))
                    elif perm_req_ts is not None and ts > perm_req_ts:
                        cur_ev["wait_intervals"].append(WaitInterval(perm_req_ts, ts, "human_wait"))
                perm_req_ts = None
            elif etype == "tool_completed":
                if cur_ev is not None:
                    cur_ev["tool_calls"] += 1
                    if ts is not None and (cur_ev["end_ts"] is None or ts > cur_ev["end_ts"]):
                        cur_ev["end_ts"] = ts
                    outcome_t = str(rec.get("outcome") or "success").lower()
                    if outcome_t not in ("success", "ok", ""):
                        cur_ev["tool_errors"] += 1
                        if len(cur_ev["error_samples"]) < MAX_ERROR_SAMPLES:
                            cur_ev["error_samples"].append(
                                _safe_error_summary(str(rec.get("tool_name") or "tool"), detail=outcome_t, home_dir=home_str)
                            )
        if cur_ev is not None:
            event_turns.append(cur_ev)

    # 2. Parse updates.jsonl
    update_turns: list[dict[str, Any]] = []
    cur_upd: dict[str, Any] = {
        "user_chunks": [],
        "dispatch_blobs": [],
        "prose_blobs": [],
        "text_blobs": [],
        "written_paths": [],
        "artifacts": [],
        "polling_calls": 0,
        "tool_calls": 0,
        "seen_tool_ids": set(),
    }
    all_written: list[str] = []
    all_artifacts: list[str] = []

    updates_path = sdir / "updates.jsonl"
    if updates_path.is_file():
        for rec in _iter_jsonl_lines(updates_path, eff_env, gaps, f"grok:{ref.session_id[:8]}", unreadable):
            params = rec.get("params") if isinstance(rec.get("params"), dict) else {}
            upd = params.get("update") if isinstance(params.get("update"), dict) else {}
            su = upd.get("sessionUpdate")
            ts = _parse_ts(rec.get("timestamp_us") or rec.get("timestamp"))

            if su == "user_message_chunk":
                chunk = upd.get("content")
                txt = chunk.get("text") if isinstance(chunk, dict) else (chunk if isinstance(chunk, str) else "")
                if txt:
                    cur_upd["user_chunks"].append(txt)
                    cur_upd["dispatch_blobs"].append(txt)
                    cur_upd["text_blobs"].append(txt)
            elif su in ("agent_message_chunk", "agent_thought_chunk"):
                chunk = upd.get("content")
                txt = chunk.get("text") if isinstance(chunk, dict) else (chunk if isinstance(chunk, str) else "")
                if txt:
                    cur_upd["prose_blobs"].append(txt)
                    cur_upd["text_blobs"].append(txt)
            elif su in ("tool_call", "tool_call_update"):
                tcid = str(upd.get("toolCallId") or "")
                tname = str(upd.get("title") or "")
                meta_tool = ((upd.get("_meta") or {}).get("x.ai/tool") or {}) if isinstance(upd.get("_meta"), dict) else {}
                if isinstance(meta_tool, dict) and meta_tool.get("name"):
                    tname = str(meta_tool["name"])
                raw_in = upd.get("rawInput")
                if tcid and tcid not in cur_upd["seen_tool_ids"]:
                    cur_upd["seen_tool_ids"].add(tcid)
                    cur_upd["tool_calls"] += 1
                    if _looks_like_polling_tool(tname, raw_in):
                        cur_upd["polling_calls"] += 1
                wpaths = _extract_written_path_from_tool(tname, raw_in, roots.home)
                if wpaths:
                    _append_unique(cur_upd["written_paths"], wpaths)
                    _append_unique(all_written, wpaths)
                    _append_unique(cur_upd["artifacts"], wpaths)
                    _append_unique(all_artifacts, wpaths)
                if raw_in is not None:
                    blob = json.dumps(raw_in, ensure_ascii=False)
                    cur_upd["dispatch_blobs"].append(blob)
                    cur_upd["text_blobs"].append(blob)
            elif su == "turn_completed":
                usage = upd.get("usage") if isinstance(upd.get("usage"), dict) else {}
                elapsed_ms = upd.get("elapsed_ms")
                end_ts = ts
                if end_ts is None:
                    meta_u = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
                    end_ts = _parse_ts(meta_u.get("agentTimestampMs"))
                start_ts = (
                    end_ts - timedelta(milliseconds=float(elapsed_ms))
                    if (end_ts is not None and isinstance(elapsed_ms, (int, float)))
                    else end_ts
                )
                cur_upd["start_ts"] = start_ts
                cur_upd["end_ts"] = end_ts
                cur_upd["prompt_id"] = upd.get("prompt_id")
                cur_upd["usage"] = usage
                cur_upd["elapsed_ms"] = elapsed_ms
                update_turns.append(cur_upd)
                cur_upd = {
                    "user_chunks": [],
                    "dispatch_blobs": [],
                    "prose_blobs": [],
                    "text_blobs": [],
                    "written_paths": [],
                    "artifacts": [],
                    "polling_calls": 0,
                    "tool_calls": 0,
                    "seen_tool_ids": set(),
                }

    # P2-10: Align event_turns and update_turns by prompt_id or 1-to-1 timestamp proximity
    # (NEVER naive array index `i`, so a failed turn without turn_completed never shifts later bills!)
    matched_pairs: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
    used_upd: set[int] = set()

    for ev in event_turns:
        ev_pid = ev.get("prompt_id")
        ev_start = ev.get("start_ts")
        ev_end = ev.get("end_ts") or ev_start
        best_j: int | None = None
        best_dist = float("inf")

        for j, up in enumerate(update_turns):
            if j in used_upd:
                continue
            up_pid = up.get("prompt_id")
            if ev_pid and up_pid and ev_pid == up_pid:
                best_j = j
                break
            up_start = up.get("start_ts")
            up_end = up.get("end_ts") or up_start
            if ev_end is None or up_end is None:
                continue
            end_diff = abs((ev_end - up_end).total_seconds())
            overlaps = (
                ev_start is not None
                and up_start is not None
                and _intervals_overlap(ev_start, ev_end, up_start, up_end)
            )
            if end_diff <= 15.0 or overlaps:
                if end_diff < best_dist:
                    best_dist = end_diff
                    best_j = j

        if best_j is not None:
            used_upd.add(best_j)
            matched_pairs.append((ev, update_turns[best_j]))
        else:
            matched_pairs.append((ev, None))

    for j, up in enumerate(update_turns):
        if j not in used_upd:
            matched_pairs.append((None, up))

    matched_pairs.sort(
        key=lambda pair: (
            (pair[0] or {}).get("start_ts")
            or (pair[1] or {}).get("start_ts")
            or datetime(1970, 1, 1, tzinfo=timezone.utc)
        )
    )

    turns: list[ParsedTurn] = []
    for i, (ev, up) in enumerate(matched_pairs):
        ev_d = ev or {}
        up_d = up or {}
        start_ts = ev_d.get("start_ts") or up_d.get("start_ts")
        end_ts = ev_d.get("end_ts") or up_d.get("end_ts") or start_ts
        if start_ts is None or end_ts is None:
            continue
        if end_ts < start_ts:
            end_ts = start_ts

        usage = up_d.get("usage") if isinstance(up_d.get("usage"), dict) else None
        tokens_obs = isinstance(usage, dict) and any(
            usage.get(k) is not None for k in ("inputTokens", "outputTokens", "cachedReadTokens", "cacheCreationTokens")
        )
        raw_inp = _opt_int(usage.get("inputTokens")) if tokens_obs and usage else None
        raw_cr = _opt_int(usage.get("cachedReadTokens")) if tokens_obs and usage else None
        raw_cw = _opt_int(usage.get("cacheCreationTokens")) if tokens_obs and usage else None
        raw_out = _opt_int(usage.get("outputTokens")) if tokens_obs and usage else None
        raw_reas = _opt_int(usage.get("reasoningTokens")) if tokens_obs and usage else None

        cost_usd: float | None = None
        cost_prov = "unavailable"
        ticks = usage.get("costUsdTicks") if isinstance(usage, dict) else None
        if isinstance(ticks, (int, float)) and not isinstance(ticks, bool):
            cost_usd = round(float(ticks) / 1e10, 6)
            cost_prov = "provider_reported"

        api_ms = usage.get("apiDurationMs") if isinstance(usage, dict) else None
        api_s = round(float(api_ms) / 1000.0, 3) if isinstance(api_ms, (int, float)) else None

        tc_count = int(ev_d.get("tool_calls") or 0) or int(up_d.get("tool_calls") or 0)
        te_count = int(ev_d.get("tool_errors") or 0)
        if len(matched_pairs) == 1 and tc_count == 0 and isinstance(signals.get("toolCallCount"), int):
            tc_count = int(signals["toolCallCount"])
        if len(matched_pairs) == 1 and te_count == 0:
            sig_err = int(signals.get("toolFailureCount") or 0) + int(signals.get("errorCount") or 0)
            if sig_err > 0:
                te_count = sig_err

        user_txt = "".join(up_d.get("user_chunks") or [])
        if title is None and user_txt.strip():
            title = _clean_title_from_prompt(user_txt, home_str)

        turns.append(
            ParsedTurn(
                turn_idx=i,
                start_ts=start_ts,
                end_ts=end_ts,
                user_text=user_txt,
                raw_input=raw_inp,
                raw_cache_read=raw_cr,
                raw_cache_write=raw_cw,
                raw_output=raw_out,
                raw_reasoning=raw_reas,
                tokens_observed=tokens_obs,
                tool_calls=tc_count,
                tool_errors=te_count,
                error_samples=list(ev_d.get("error_samples") or [])[:MAX_ERROR_SAMPLES],
                polling_calls=int(up_d.get("polling_calls") or 0),
                wait_intervals=list(ev_d.get("wait_intervals") or []),
                api_duration_s=api_s,
                cost_usd=cost_usd,
                cost_provenance=cost_prov,
                model=ev_d.get("model") or model_seen,
                effort=effort_seen,
                cwd=cwd,
                extra_cwds=list(extra_cwds),
                written_paths=list(up_d.get("written_paths") or []),
                artifacts=list(up_d.get("artifacts") or []),
                dispatch_blobs=list(up_d.get("dispatch_blobs") or []),
                prose_blobs=list(up_d.get("prose_blobs") or []),
                text_blobs=list(up_d.get("text_blobs") or []),
                ended_with_error=bool(ev_d.get("ended_with_error")),
                aborted=bool(ev_d.get("aborted")),
            )
        )

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        git_root_dir=git_root,
        head_commit=head_commit,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        unreadable_reasons=unreadable,
    )


def _parse_kimi_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    path = ref.paths[0]
    home_str = str(roots.home)
    model_seen: str | None = ref.model_hint
    effort_seen: str | None = ref.effort_hint
    cwd: str | None = ref.cwd_hint
    title: str | None = None
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []

    turns: list[ParsedTurn] = []
    cur: ParsedTurn | None = None
    usage_idx_in_turn = 0

    def _start_turn(ts: datetime, user_text: str = "") -> ParsedTurn:
        nonlocal cur, usage_idx_in_turn
        usage_idx_in_turn = 0
        cur = ParsedTurn(
            turn_idx=len(turns),
            start_ts=ts,
            end_ts=ts,
            user_text=user_text,
            cost_usd=None,
            cost_provenance="unavailable",
            model=model_seen,
            effort=effort_seen,
            cwd=cwd,
        )
        if user_text:
            cur.text_blobs.append(user_text)
            cur.dispatch_blobs.append(user_text)
        turns.append(cur)
        return cur

    for rec in _iter_jsonl_lines(path, eff_env, gaps, f"kimi:{ref.session_id[:8]}", unreadable):
        rtype = str(rec.get("type") or "")
        ts = _parse_ts(rec.get("time") or rec.get("created_at"))

        if rtype == "profile.bind":
            if rec.get("modelAlias"):
                model_seen = str(rec["modelAlias"])
            if rec.get("thinkingEffort"):
                effort_seen = str(rec["thinkingEffort"]).lower()
            env_disc = rec.get("environmentDisclosure")
            if isinstance(env_disc, dict) and env_disc.get("cwd"):
                cwd = str(env_disc["cwd"])
                _append_unique(extra_cwds, [cwd])
            continue

        if rtype in ("agent.turn.started", "turn.started"):
            if ts is not None:
                _start_turn(ts)
            continue

        if rtype == "turn.prompt":
            txt = _extract_content_text(rec.get("input"))
            if cur is None and ts is not None:
                _start_turn(ts, txt)
            elif cur is not None:
                if txt and not cur.user_text:
                    cur.user_text = txt
                if txt:
                    cur.text_blobs.append(txt)
                    cur.dispatch_blobs.append(txt)
            if title is None and txt.strip():
                title = _clean_title_from_prompt(txt, home_str)
            continue

        if rtype == "usage.record":
            if cur is None and ts is not None:
                _start_turn(ts)
            if cur is not None:
                if ts is not None and ts > cur.end_ts:
                    cur.end_ts = ts
                if rec.get("model"):
                    model_seen = str(rec["model"])
                    cur.model = model_seen
                u = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
                inp = _opt_int(u.get("inputOther") if "inputOther" in u else u.get("input"))
                cr = _opt_int(u.get("inputCacheRead"))
                cw = _opt_int(u.get("inputCacheCreation"))
                out = _opt_int(u.get("output"))
                if inp is not None or cr is not None or cw is not None or out is not None:
                    cur.tokens_observed = True
                    cur.raw_input = _add_opt_int(cur.raw_input, inp)
                    cur.raw_cache_read = _add_opt_int(cur.raw_cache_read, cr)
                    cur.raw_cache_write = _add_opt_int(cur.raw_cache_write, cw)
                    cur.raw_output = _add_opt_int(cur.raw_output, out)
                if usage_idx_in_turn > 0 and (cr or 0) == 0 and (inp or 0) > CACHE_MISS_SPIKE_THRESHOLD:
                    cur.cache_miss_spikes.append(
                        {
                            "step_or_turn": usage_idx_in_turn,
                            "ts": _fmt_iso(ts or cur.end_ts),
                            "input_uncached": inp,
                        }
                    )
                usage_idx_in_turn += 1
            continue

        if rtype in ("message", "context.append_message", "agent.message.appended"):
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
            tcalls = msg.get("toolCalls") or msg.get("tool_calls") or []
            if isinstance(tcalls, list) and cur is not None:
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    cur.tool_calls += 1
                    tname = str(tc.get("name") or (tc.get("function") or {}).get("name") or "")
                    targs = tc.get("arguments") or (tc.get("function") or {}).get("arguments")
                    if _looks_like_polling_tool(tname, targs):
                        cur.polling_calls += 1
                    wpaths = _extract_written_path_from_tool(tname, targs, roots.home)
                    if wpaths:
                        _append_unique(cur.written_paths, wpaths)
                        _append_unique(all_written, wpaths)
                        _append_unique(cur.artifacts, wpaths)
                        _append_unique(all_artifacts, wpaths)
                    if isinstance(targs, str) and targs:
                        cur.dispatch_blobs.append(targs)
                        cur.text_blobs.append(targs)
                    elif isinstance(targs, dict):
                        b = json.dumps(targs, ensure_ascii=False)
                        cur.dispatch_blobs.append(b)
                        cur.text_blobs.append(b)
            txt = _extract_content_text(msg.get("content"))
            if txt and cur is not None:
                cur.prose_blobs.append(txt)
                cur.text_blobs.append(txt)
            continue

        if rtype in ("tool.result", "turn.step.retrying", "turn.step.interrupted", "prompt.aborted"):
            if cur is not None:
                if ts is not None and ts > cur.end_ts:
                    cur.end_ts = ts
                if rtype == "prompt.aborted":
                    cur.ended_with_error = True
                    cur.aborted = True
                if rtype != "tool.result" or rec.get("isError") or rec.get("error"):
                    cur.tool_errors += 1
                    if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                        cur.error_samples.append(_safe_error_summary(rtype, detail=str(rec.get("error") or ""), home_dir=home_str))
            continue

        if rtype in ("turn.ended", "agent.turn.ended"):
            if cur is not None and ts is not None:
                if ts > cur.end_ts:
                    cur.end_ts = ts
                dur_ms = rec.get("durationMs")
                if isinstance(dur_ms, (int, float)) and dur_ms >= 0:
                    computed_start = ts - timedelta(milliseconds=float(dur_ms))
                    if computed_start < cur.start_ts:
                        cur.start_ts = computed_start
                reason = str(rec.get("reason") or "").lower()
                if reason in ("error", "failed", "aborted"):
                    cur.ended_with_error = True
                    cur.aborted = reason == "aborted"
                cur = None

    for t in turns:
        if t.model is None:
            t.model = model_seen
        if t.effort is None:
            t.effort = effort_seen
        if t.cwd is None:
            t.cwd = cwd

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        unreadable_reasons=unreadable,
    )


def _parse_dsh_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    path = ref.paths[0]
    home_str = str(roots.home)
    model_seen: str | None = ref.model_hint
    effort_seen: str | None = ref.effort_hint
    cwd: str | None = ref.cwd_hint
    parent_sid: str | None = None
    title: str | None = None
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []

    turns: list[ParsedTurn] = []
    cur: ParsedTurn | None = None
    # P2-14: Bind ask_user_question pending waits strictly to current turn!
    ask_pending: dict[str, datetime] = {}
    msg_idx_in_turn = 0

    def _start_turn(ts: datetime, user_text: str = "") -> ParsedTurn:
        nonlocal cur, msg_idx_in_turn, ask_pending
        msg_idx_in_turn = 0
        ask_pending = {}
        cur = ParsedTurn(
            turn_idx=len(turns),
            start_ts=ts,
            end_ts=ts,
            user_text=user_text,
            cost_usd=None,
            cost_provenance="unavailable",
            model=model_seen,
            effort=effort_seen,
            cwd=cwd,
        )
        if user_text:
            cur.text_blobs.append(user_text)
            cur.dispatch_blobs.append(user_text)
        turns.append(cur)
        return cur

    for rec in _iter_jsonl_lines(path, eff_env, gaps, f"dsh:{ref.session_id[:8]}", unreadable):
        rtype = str(rec.get("type") or "")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        ts = _parse_ts(rec.get("time") or rec.get("createdAt"))

        if rtype == "session":
            if rec.get("cwd"):
                cwd = str(rec["cwd"])
                _append_unique(extra_cwds, [cwd])
            if rec.get("parentSession"):
                parent_sid = str(rec["parentSession"])
            continue

        if rtype == "request/header":
            cfg = ((data.get("header") or {}).get("config") or {}) if isinstance(data.get("header"), dict) else {}
            if isinstance(cfg, dict):
                if cfg.get("model"):
                    model_seen = str(cfg["model"])
                    if cur is not None:
                        cur.model = model_seen
                if cfg.get("reasoningEffort"):
                    effort_seen = str(cfg["reasoningEffort"]).lower()
                    if cur is not None:
                        cur.effort = effort_seen
            continue

        if rtype == "turn/start":
            if ts is not None:
                _start_turn(ts)
            continue

        if rtype in ("user/message", "turn/input"):
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            txt = _extract_content_text(msg.get("content") or msg.get("text"))
            if cur is None and ts is not None:
                _start_turn(ts, txt)
            elif cur is not None and txt:
                if not cur.user_text:
                    cur.user_text = txt
                cur.text_blobs.append(txt)
                cur.dispatch_blobs.append(txt)
            if title is None and txt.strip():
                title = _clean_title_from_prompt(txt, home_str)
            continue

        if rtype == "assistant/message":
            if cur is None and ts is not None:
                _start_turn(ts)
            if cur is not None:
                if ts is not None and ts > cur.end_ts:
                    cur.end_ts = ts
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
                if src.get("model"):
                    model_seen = str(src["model"])
                    cur.model = model_seen
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                if usage:
                    inp = _opt_int(usage.get("inputTokens"))
                    cr = _opt_int(usage.get("cacheReadTokens"))
                    cw = _opt_int(usage.get("cacheWriteTokens"))
                    out = _opt_int(usage.get("outputTokens"))
                    reas = _opt_int(usage.get("reasoningTokens"))
                    if inp is not None or cr is not None or cw is not None or out is not None:
                        cur.tokens_observed = True
                        cur.raw_input = _add_opt_int(cur.raw_input, inp)
                        cur.raw_cache_read = _add_opt_int(cur.raw_cache_read, cr)
                        cur.raw_cache_write = _add_opt_int(cur.raw_cache_write, cw)
                        cur.raw_output = _add_opt_int(cur.raw_output, out)
                    if reas is not None:
                        cur.raw_reasoning = _add_opt_int(cur.raw_reasoning, reas)
                    if msg_idx_in_turn > 0 and (cr or 0) == 0 and (inp or 0) > CACHE_MISS_SPIKE_THRESHOLD:
                        cur.cache_miss_spikes.append(
                            {
                                "step_or_turn": msg_idx_in_turn,
                                "ts": _fmt_iso(ts or cur.end_ts),
                                "input_uncached": inp,
                            }
                        )
                    msg_idx_in_turn += 1
                txt = _extract_content_text(msg.get("content"))
                if txt:
                    # P2-07: Assistant prose stays in prose_blobs, NOT dispatch_blobs!
                    cur.prose_blobs.append(txt)
                    cur.text_blobs.append(txt)
            continue

        if rtype == "tool/call":
            if cur is None and ts is not None:
                _start_turn(ts)
            if cur is not None:
                cur.tool_calls += 1
                tname = str(data.get("name") or "")
                targs = data.get("arguments")
                if _looks_like_polling_tool(tname, targs):
                    cur.polling_calls += 1
                if tname.lower() == "ask_user_question" and data.get("callId") and ts is not None:
                    ask_pending[str(data["callId"])] = ts
                wpaths = _extract_written_path_from_tool(tname, targs, roots.home)
                if wpaths:
                    _append_unique(cur.written_paths, wpaths)
                    _append_unique(all_written, wpaths)
                    _append_unique(cur.artifacts, wpaths)
                    _append_unique(all_artifacts, wpaths)
                if isinstance(targs, str) and targs:
                    cur.dispatch_blobs.append(targs)
                    cur.text_blobs.append(targs)
                elif isinstance(targs, dict):
                    b = json.dumps(targs, ensure_ascii=False)
                    cur.dispatch_blobs.append(b)
                    cur.text_blobs.append(b)
            continue

        if rtype == "tool/result":
            if cur is not None:
                if ts is not None and ts > cur.end_ts:
                    cur.end_ts = ts
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                cid = str(msg.get("toolCallId") or data.get("callId") or "")
                # P2-14: Only resolve wait if callId was opened in THIS turn!
                if cid and cid in ask_pending and ts is not None:
                    wstart = ask_pending.pop(cid)
                    if ts > wstart:
                        cur.wait_intervals.append(WaitInterval(wstart, ts, "human_wait"))
                if msg.get("isError") is True or data.get("error") or data.get("interrupted"):
                    cur.tool_errors += 1
                    if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                        cur.error_samples.append(
                            _safe_error_summary("tool/result", detail=str(data.get("error") or "error"), home_dir=home_str)
                        )
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                if meta.get("cwd"):
                    _append_unique(cur.extra_cwds, [str(meta["cwd"])])
                    _append_unique(extra_cwds, [str(meta["cwd"])])
            continue

        if rtype == "turn/end":
            # P2-14: Clear unresolved waits when turn ends or is interrupted!
            ask_pending = {}
            if cur is not None:
                if ts is not None and ts > cur.end_ts:
                    cur.end_ts = ts
                reason = data.get("reason")
                rkind = reason.get("kind") if isinstance(reason, dict) else str(reason or "")
                rlow = str(rkind).lower()
                if rlow in ("error", "failed", "aborted", "interrupted"):
                    cur.ended_with_error = True
                    cur.aborted = rlow in ("aborted", "interrupted")
                cur = None

    for t in turns:
        if t.model is None:
            t.model = model_seen
        if t.effort is None:
            t.effort = effort_seen
        if t.cwd is None:
            t.cwd = cwd

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        parent_session_id=parent_sid,
        unreadable_reasons=unreadable,
    )


def _resolve_pi_parent_value(raw_parent: str) -> tuple[str | None, str | None]:
    """Return (parent_sid, parent_path_if_path) from Pi header parentSession (P2-12)."""
    s = raw_parent.strip()
    if not s:
        return None, None
    if "/" in s or s.endswith(".jsonl"):
        return _extract_pi_sid_from_name(Path(s).name), s
    return s, None


def _parse_pi_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    path = ref.paths[0]
    home_str = str(roots.home)
    model_seen: str | None = ref.model_hint
    effort_seen: str | None = ref.effort_hint
    cwd: str | None = ref.cwd_hint
    parent_sid: str | None = None
    parent_path: str | None = None
    title: str | None = None
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []

    turns: list[ParsedTurn] = []
    cur: ParsedTurn | None = None
    msg_idx_in_turn = 0

    for rec in _iter_jsonl_lines(path, eff_env, gaps, f"pi:{ref.session_id[:8]}", unreadable):
        rtype = str(rec.get("type") or "")
        ts = _parse_ts(rec.get("timestamp"))

        if rtype == "session":
            if rec.get("cwd"):
                cwd = str(rec["cwd"])
                _append_unique(extra_cwds, [cwd])
            if rec.get("parentSession"):
                parent_sid, parent_path = _resolve_pi_parent_value(str(rec["parentSession"]))
            continue

        if rtype == "model_change":
            if rec.get("modelId"):
                model_seen = str(rec["modelId"])
                if cur is not None:
                    cur.model = model_seen
            continue

        if rtype == "thinking_level_change":
            if rec.get("thinkingLevel"):
                effort_seen = str(rec["thinkingLevel"]).lower()
                if cur is not None:
                    cur.effort = effort_seen
            continue

        if rtype == "message":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            role = msg.get("role")
            mts = _parse_ts(msg.get("timestamp")) or ts
            if mts is None:
                continue

            if role == "user":
                txt = _extract_content_text(msg.get("content"))
                if title is None and txt.strip():
                    title = _clean_title_from_prompt(txt, home_str)
                msg_idx_in_turn = 0
                cur = ParsedTurn(
                    turn_idx=len(turns),
                    start_ts=mts,
                    end_ts=mts,
                    user_text=txt,
                    cost_usd=None,
                    cost_provenance="unavailable",
                    model=model_seen,
                    effort=effort_seen,
                    cwd=cwd,
                )
                if txt:
                    cur.text_blobs.append(txt)
                    cur.dispatch_blobs.append(txt)
                turns.append(cur)
                continue

            if cur is None:
                msg_idx_in_turn = 0
                cur = ParsedTurn(
                    turn_idx=len(turns),
                    start_ts=mts,
                    end_ts=mts,
                    model=model_seen,
                    effort=effort_seen,
                    cwd=cwd,
                )
                turns.append(cur)

            if mts > cur.end_ts:
                cur.end_ts = mts
            if ts is not None and ts > cur.end_ts:
                cur.end_ts = ts

            if role == "assistant":
                if msg.get("model"):
                    model_seen = str(msg["model"])
                    cur.model = model_seen
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                if usage:
                    inp = _opt_int(usage.get("input"))
                    cr = _opt_int(usage.get("cacheRead"))
                    cw = _opt_int(usage.get("cacheWrite"))
                    out = _opt_int(usage.get("output"))
                    reas = _opt_int(usage.get("reasoning"))
                    if inp is not None or cr is not None or cw is not None or out is not None:
                        cur.tokens_observed = True
                        cur.raw_input = _add_opt_int(cur.raw_input, inp)
                        cur.raw_cache_read = _add_opt_int(cur.raw_cache_read, cr)
                        cur.raw_cache_write = _add_opt_int(cur.raw_cache_write, cw)
                        cur.raw_output = _add_opt_int(cur.raw_output, out)
                    if reas is not None:
                        cur.raw_reasoning = _add_opt_int(cur.raw_reasoning, reas)
                    if msg_idx_in_turn > 0 and (cr or 0) == 0 and (inp or 0) > CACHE_MISS_SPIKE_THRESHOLD:
                        cur.cache_miss_spikes.append(
                            {
                                "step_or_turn": msg_idx_in_turn,
                                "ts": _fmt_iso(mts),
                                "input_uncached": inp,
                            }
                        )
                    msg_idx_in_turn += 1

                    cost = usage.get("cost")
                    if isinstance(cost, dict):
                        ctot = cost.get("total")
                        if cost.get("totalFromProvider") is True and isinstance(ctot, (int, float)) and ctot > 0:
                            cur.cost_usd = round((cur.cost_usd or 0.0) + float(ctot), 6)
                            cur.cost_provenance = "provider_reported"

                content = msg.get("content")
                if isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "text" and isinstance(b.get("text"), str):
                            cur.prose_blobs.append(b["text"])
                            cur.text_blobs.append(b["text"])
                        elif b.get("type") in ("toolCall", "tool_call"):
                            cur.tool_calls += 1
                            tname = str(b.get("name") or "")
                            targs = b.get("arguments") or b.get("input")
                            if _looks_like_polling_tool(tname, targs):
                                cur.polling_calls += 1
                            wpaths = _extract_written_path_from_tool(tname, targs, roots.home)
                            if wpaths:
                                _append_unique(cur.written_paths, wpaths)
                                _append_unique(all_written, wpaths)
                                _append_unique(cur.artifacts, wpaths)
                                _append_unique(all_artifacts, wpaths)
                            if isinstance(targs, str) and targs:
                                cur.dispatch_blobs.append(targs)
                                cur.text_blobs.append(targs)
                            elif isinstance(targs, dict):
                                blob = json.dumps(targs, ensure_ascii=False)
                                cur.dispatch_blobs.append(blob)
                                cur.text_blobs.append(blob)

                # P2-15: Distinguish assistant termination error (stopReason=error/aborted) from tool errors!
                stop_r = str(msg.get("stopReason") or "").lower()
                if msg.get("isError") is True or stop_r in ("error", "aborted", "cancelled", "canceled"):
                    cur.ended_with_error = True
                    cur.aborted = stop_r in ("aborted", "cancelled", "canceled")
                else:
                    cur.ended_with_error = False
                    cur.aborted = False
            elif role == "toolResult":
                if msg.get("isError") is True:
                    cur.tool_errors += 1
                    if len(cur.error_samples) < MAX_ERROR_SAMPLES:
                        cur.error_samples.append(
                            _safe_error_summary("toolResult", detail="isError=true", home_dir=home_str)
                        )

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        parent_session_id=parent_sid,
        parent_session_path=parent_path,
        unreadable_reasons=unreadable,
    )


def _parse_mcode_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    gaps: list[dict[str, Any]] = []
    unreadable: list[str] = []
    home_str = str(roots.home)
    sdir = ref.session_dir or ref.paths[0].parent
    msg_path = sdir / "messages.jsonl"
    manifest = _read_json_file(sdir / "manifest.json")
    manifest = manifest if isinstance(manifest, dict) else {}
    llm_call = _read_json_file(sdir / "llm-call.json")
    llm_call = llm_call if isinstance(llm_call, dict) else {}

    model_seen: str | None = llm_call.get("model") or ref.model_hint
    effort_seen: str | None = ref.effort_hint
    cwd: str | None = manifest.get("workspaceDir") or manifest.get("cwd") or ref.cwd_hint
    raw_title = manifest.get("title")
    title: str | None = _clean_title_from_prompt(str(raw_title), home_str) if raw_title else None
    parent_sid: str | None = manifest.get("parentSessionId")
    all_written: list[str] = []
    all_artifacts: list[str] = []
    extra_cwds: list[str] = []

    db_path = roots.mcode / "v2" / "sqlite" / "runtime-state.sqlite"
    db_tokens_by_turn: dict[str, list[dict[str, Any]]] = {}
    q_intervals: list[tuple[datetime, datetime]] = []
    con = _connect_sqlite_ro(db_path)
    if con is not None:
        try:
            row = con.execute(
                "SELECT parent_session_id, workspace_dir, project_workspace_dir, title, extra_data_json "
                "FROM local_runtime_sessions WHERE session_id = ?",
                (ref.session_id,),
            ).fetchone()
            if row:
                if row[0]:
                    parent_sid = str(row[0])
                for cval in (row[1], row[2]):
                    if cval:
                        if cwd is None:
                            cwd = str(cval)
                        _append_unique(extra_cwds, [str(cval)])
                if row[3] and not title:
                    title = _clean_title_from_prompt(str(row[3]), home_str)
                if row[4]:
                    try:
                        extra = json.loads(row[4])
                        if isinstance(extra, dict):
                            eff = extra.get("reasoningEffort") or extra.get("thinkingEffort")
                            if eff:
                                effort_seen = str(eff).lower()
                    except json.JSONDecodeError:
                        pass
            for trow in con.execute(
                "SELECT turn_id, model, ts, input_tokens, output_tokens, reasoning_tokens, "
                "cache_read_tokens, cache_write_tokens, cost_usd "
                "FROM local_runtime_token_usage WHERE session_id = ? ORDER BY ts ASC",
                (ref.session_id,),
            ).fetchall():
                tid = str(trow[0] or "")
                db_tokens_by_turn.setdefault(tid, []).append(
                    {
                        "model": trow[1],
                        "ts": trow[2],
                        "input": _opt_int(trow[3]),
                        "output": _opt_int(trow[4]),
                        "reasoning": _opt_int(trow[5]),
                        "cache_read": _opt_int(trow[6]),
                        "cache_write": _opt_int(trow[7]),
                        "cost_usd": float(trow[8]) if trow[8] is not None else None,
                    }
                )
            for qrow in con.execute(
                "SELECT created_at, answered_at, dismissed_at "
                "FROM questionnaire_requests WHERE session_id = ?",
                (ref.session_id,),
            ).fetchall():
                c_dt = _parse_ts(qrow[0])
                a_dt = _parse_ts(qrow[1] or qrow[2])
                if c_dt and a_dt and a_dt > c_dt:
                    q_intervals.append((c_dt, a_dt))
        except sqlite3.Error:
            pass
        finally:
            con.close()

    turns_by_id: dict[str, ParsedTurn] = {}
    # P1-24: Track message token presence & cost presence separately by field presence!
    msg_has_tokens: dict[str, bool] = {}
    msg_has_cost: dict[str, bool] = {}
    turns: list[ParsedTurn] = []

    if msg_path.is_file():
        for rec in _iter_jsonl_lines(msg_path, eff_env, gaps, f"mcode:{ref.session_id[:8]}", unreadable):
            tid = str(rec.get("turn_id") or f"turn-{len(turns)}")
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
            role = msg.get("role")
            ts = _parse_ts(msg.get("timestamp") or rec.get("timestamp"))
            if ts is None:
                continue

            t = turns_by_id.get(tid)
            if t is None:
                t = ParsedTurn(
                    turn_idx=len(turns),
                    start_ts=ts,
                    end_ts=ts,
                    cost_usd=None,
                    cost_provenance="unavailable",
                    model=model_seen,
                    effort=effort_seen,
                    cwd=cwd,
                    turn_id_str=tid,
                )
                turns_by_id[tid] = t
                msg_has_tokens[tid] = False
                msg_has_cost[tid] = False
                turns.append(t)
            else:
                if ts < t.start_ts:
                    t.start_ts = ts
                if ts > t.end_ts:
                    t.end_ts = ts

            if role == "user":
                txt = _extract_content_text(msg.get("content"))
                if txt:
                    if not t.user_text:
                        t.user_text = txt
                    t.text_blobs.append(txt)
                    t.dispatch_blobs.append(txt)
                    if title is None:
                        title = _clean_title_from_prompt(txt, home_str)
            elif role == "assistant":
                if msg.get("model"):
                    model_seen = str(msg["model"])
                    t.model = model_seen
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                if usage:
                    inp = _opt_int(usage.get("input"))
                    cr = _opt_int(usage.get("cacheRead"))
                    cw = _opt_int(usage.get("cacheWrite"))
                    out = _opt_int(usage.get("output"))
                    reas = _opt_int(usage.get("reasoning"))
                    if any(v is not None for v in (inp, cr, cw, out, reas)):
                        msg_has_tokens[tid] = True
                        t.tokens_observed = True
                        t.raw_input = _add_opt_int(t.raw_input, inp)
                        t.raw_cache_read = _add_opt_int(t.raw_cache_read, cr)
                        t.raw_cache_write = _add_opt_int(t.raw_cache_write, cw)
                        t.raw_output = _add_opt_int(t.raw_output, out)
                        t.raw_reasoning = _add_opt_int(t.raw_reasoning, reas)
                    cost = usage.get("cost")
                    if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)) and cost["total"] > 0:
                        msg_has_cost[tid] = True
                        t.cost_usd = round((t.cost_usd or 0.0) + float(cost["total"]), 6)
                        t.cost_provenance = "provider_reported"
                content = msg.get("content")
                if isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "text" and isinstance(b.get("text"), str):
                            t.prose_blobs.append(b["text"])
                            t.text_blobs.append(b["text"])
                        elif b.get("type") in ("toolCall", "tool_call", "tool_use"):
                            t.tool_calls += 1
                            tname = str(b.get("name") or "")
                            targs = b.get("arguments") or b.get("input")
                            if _looks_like_polling_tool(tname, targs):
                                t.polling_calls += 1
                            wpaths = _extract_written_path_from_tool(tname, targs, roots.home)
                            if wpaths:
                                _append_unique(t.written_paths, wpaths)
                                _append_unique(all_written, wpaths)
                                _append_unique(t.artifacts, wpaths)
                                _append_unique(all_artifacts, wpaths)
                            if isinstance(targs, str) and targs:
                                t.dispatch_blobs.append(targs)
                                t.text_blobs.append(targs)
                            elif isinstance(targs, dict):
                                blob = json.dumps(targs, ensure_ascii=False)
                                t.dispatch_blobs.append(blob)
                                t.text_blobs.append(blob)
            elif role == "toolResult":
                if msg.get("isError") is True:
                    t.tool_errors += 1
                    if len(t.error_samples) < MAX_ERROR_SAMPLES:
                        t.error_samples.append(
                            _safe_error_summary("toolResult", detail="isError=true", home_dir=home_str)
                        )

    # P1-24: Deduplicate message vs SQLite tokens and cost INDEPENDENTLY by field presence!
    for tid, t in turns_by_id.items():
        if tid not in db_tokens_by_turn:
            continue
        items = db_tokens_by_turn[tid]
        if not msg_has_tokens.get(tid, False):
            for item in items:
                if any(item[k] is not None for k in ("input", "output", "cache_read", "cache_write", "reasoning")):
                    t.tokens_observed = True
                    t.raw_input = _add_opt_int(t.raw_input, item["input"])
                    t.raw_output = _add_opt_int(t.raw_output, item["output"])
                    t.raw_cache_read = _add_opt_int(t.raw_cache_read, item["cache_read"])
                    t.raw_cache_write = _add_opt_int(t.raw_cache_write, item["cache_write"])
                    t.raw_reasoning = _add_opt_int(t.raw_reasoning, item["reasoning"])
                if item["model"] and not t.model:
                    t.model = item["model"]
                    model_seen = item["model"]
        # Independently fill missing cost from SQLite (even when messages.jsonl already provided tokens!)
        if not msg_has_cost.get(tid, False):
            for item in items:
                if item["cost_usd"] is not None and item["cost_usd"] > 0:
                    t.cost_usd = round((t.cost_usd or 0.0) + item["cost_usd"], 6)
                    t.cost_provenance = "provider_reported"

    # P1-24: Match questionnaire_requests intervals to overlapping turns by interval (NEVER dump onto turns[-1]!)
    for qs, qe in q_intervals:
        for t in turns:
            if _intervals_overlap(t.start_ts, t.end_ts, qs, qe):
                clipped_s = max(t.start_ts, qs)
                clipped_e = min(t.end_ts, qe)
                if clipped_e > clipped_s:
                    t.wait_intervals.append(WaitInterval(clipped_s, clipped_e, "human_wait"))

    return ParsedSession(
        ref=ref,
        turns=turns,
        model=model_seen,
        effort=effort_seen,
        cwd=cwd,
        title=title,
        artifacts=all_artifacts,
        written_paths=all_written,
        extra_cwds=extra_cwds,
        coverage_gaps=gaps,
        parent_session_id=parent_sid,
        unreadable_reasons=unreadable,
    )


def parse_session(
    ref: SessionRef,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
) -> ParsedSession:
    if ref.harness == "agy":
        return _parse_agy_session(ref, roots, eff_env)
    if ref.harness == "codex":
        return _parse_codex_session(ref, roots, eff_env)
    if ref.harness == "claude":
        return _parse_claude_session(ref, roots, eff_env)
    if ref.harness == "grok":
        return _parse_grok_session(ref, roots, eff_env)
    if ref.harness == "kimi":
        return _parse_kimi_session(ref, roots, eff_env)
    if ref.harness == "dsh":
        return _parse_dsh_session(ref, roots, eff_env)
    if ref.harness == "pi":
        return _parse_pi_session(ref, roots, eff_env)
    if ref.harness == "mcode":
        return _parse_mcode_session(ref, roots, eff_env)
    return ParsedSession(ref=ref, turns=[])


# ---------------------------------------------------------------------------
# Episode Partitioning & Step/Burst Slicing (P1-11, P1-12, P1-16, P1-17)
# ---------------------------------------------------------------------------


def _intervals_overlap(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
) -> bool:
    return a_start <= b_end and b_start <= a_end


def _partition_episodes(
    turns: Sequence[ParsedTurn],
    gap_s: float = EPISODE_IDLE_GAP_S,
) -> list[list[ParsedTurn]]:
    if not turns:
        return []
    episodes: list[list[ParsedTurn]] = [[turns[0]]]
    for t in turns[1:]:
        prev_end = episodes[-1][-1].end_ts
        if (t.start_ts - prev_end).total_seconds() > gap_s:
            episodes.append([t])
        else:
            episodes[-1].append(t)
    return episodes


def _aggregate_steps_to_turn(
    base: ParsedTurn,
    steps: Sequence[StepMetric],
    turn_idx_override: int | None = None,
) -> ParsedTurn:
    """Rebuild turn metrics & metadata strictly from the selected steps (P1-12)."""
    start_ts = min(st.ts for st in steps)
    end_ts = max(st.end_ts for st in steps)
    step_indices = [st.step_index for st in steps if st.step_index is not None]
    err_samples: list[str] = []
    spikes: list[dict[str, Any]] = []
    waits: list[WaitInterval] = []
    written: list[str] = []
    artifacts: list[str] = []
    dispatch: list[str] = []
    prose: list[str] = []
    texts: list[str] = []
    extra_cwds: list[str] = []
    user_text = ""
    model = None
    effort = None
    cwd = None
    raw_in: int | None = None
    raw_cr: int | None = None
    raw_cw: int | None = None
    raw_out: int | None = None
    raw_reas: int | None = None
    tokens_obs = False
    ended_err = False
    aborted = False

    for st in steps:
        for es in st.error_samples:
            if len(err_samples) < MAX_ERROR_SAMPLES:
                err_samples.append(es)
        spikes.extend(st.cache_miss_spikes)
        waits.extend(st.wait_intervals)
        _append_unique(written, st.written_paths)
        _append_unique(artifacts, st.artifacts)
        dispatch.extend(st.dispatch_blobs)
        prose.extend(st.prose_blobs)
        texts.extend(st.text_blobs)
        if st.user_text and not user_text:
            user_text = st.user_text
        if st.model:
            model = st.model
        if st.effort:
            effort = st.effort
        if st.cwd:
            if cwd is None:
                cwd = st.cwd
            _append_unique(extra_cwds, [st.cwd])
        if any(v is not None for v in (st.raw_input, st.raw_cache_read, st.raw_cache_write, st.raw_output)):
            tokens_obs = True
            raw_in = _add_opt_int(raw_in, st.raw_input)
            raw_cr = _add_opt_int(raw_cr, st.raw_cache_read)
            raw_cw = _add_opt_int(raw_cw, st.raw_cache_write)
            raw_out = _add_opt_int(raw_out, st.raw_output)
        raw_reas = _add_opt_int(raw_reas, st.raw_reasoning)
        if st.step_type == "planner":
            ended_err = st.ended_with_error
            aborted = st.aborted

    return ParsedTurn(
        turn_idx=base.turn_idx if turn_idx_override is None else turn_idx_override,
        start_ts=start_ts,
        end_ts=end_ts,
        step_start=min(step_indices) if step_indices else base.step_start,
        step_end=max(step_indices) if step_indices else base.step_end,
        user_text=user_text,
        raw_input=raw_in,
        raw_cache_read=raw_cr,
        raw_cache_write=raw_cw,
        raw_output=raw_out,
        raw_reasoning=raw_reas,
        tokens_observed=tokens_obs,
        tool_calls=sum(st.tool_calls for st in steps),
        tool_errors=sum(st.tool_errors for st in steps),
        error_samples=err_samples,
        polling_calls=sum(st.polling_calls for st in steps),
        wait_intervals=waits,
        api_duration_s=base.api_duration_s if len(steps) == len(base.steps) else None,
        cost_usd=base.cost_usd if len(steps) == len(base.steps) else None,
        cost_provenance=base.cost_provenance if len(steps) == len(base.steps) else "unavailable",
        cache_miss_spikes=spikes,
        model=model or base.model,
        effort=effort or base.effort,
        cwd=cwd or base.cwd,
        extra_cwds=extra_cwds,
        rate_limit_snapshot=base.rate_limit_snapshot,
        written_paths=written,
        artifacts=artifacts,
        dispatch_blobs=dispatch,
        prose_blobs=prose,
        text_blobs=texts,
        ended_with_error=ended_err,
        aborted=aborted,
        evidenced_commit_shas=list(base.evidenced_commit_shas) if len(steps) == len(base.steps) else [],
        steps=list(steps),
        turn_id_str=base.turn_id_str,
    )


def _slice_turn_by_step_range(
    turn: ParsedTurn,
    s0: int,
    s1: int,
) -> ParsedTurn | None:
    if not turn.steps:
        if turn.step_start is not None and turn.step_end is not None:
            if turn.step_end < s0 or turn.step_start > s1:
                return None
        return turn
    kept = [st for st in turn.steps if st.step_index is None or (s0 <= st.step_index <= s1)]
    if not kept:
        return None
    return _aggregate_steps_to_turn(turn, kept)


def _split_steps_into_active_bursts(
    steps: Sequence[StepMetric],
    *,
    idle_gap_s: float = ROOT_BURST_IDLE_GAP_S,
    split_on_agent_wait: bool = True,
) -> list[list[StepMetric]]:
    """Split step sequence into active bursts separated by wait intervals or idle gaps (P1-16, Dogfood #1/#4)."""
    if not steps:
        return []
    ordered = sorted(steps, key=lambda st: (st.ts, st.step_index if st.step_index is not None else 0))
    bursts: list[list[StepMetric]] = [[ordered[0]]]
    for st in ordered[1:]:
        prev = bursts[-1][-1]
        gap = (st.ts - prev.end_ts).total_seconds()
        had_agent_wait = split_on_agent_wait and any(
            w.kind == "agent_wait" and (w.end_ts - w.start_ts).total_seconds() >= 5.0
            for w in prev.wait_intervals
        )
        had_long_human_wait = any(
            w.kind == "human_wait" and (w.end_ts - w.start_ts).total_seconds() >= 60.0
            for w in prev.wait_intervals
        )
        if had_agent_wait or had_long_human_wait or gap >= idle_gap_s:
            bursts.append([st])
        else:
            bursts[-1].append(st)
    return bursts


def _select_root_episode(
    parsed: ParsedSession,
    episode: str,
    since_dt: datetime | None,
    until_dt: datetime | None,
) -> tuple[list[ParsedTurn], datetime, datetime, list[int] | None]:
    """Select root episode turns, rejecting empty/unreadable/non-overlapping windows (P1-11)."""
    if parsed.unreadable_reasons and not parsed.turns:
        raise TargetNotFoundError(
            f"Root session {parsed.ref.harness}:{parsed.ref.session_id} log could not be read "
            f"({', '.join(parsed.unreadable_reasons)}).",
            candidates=[],
        )
    turns = list(parsed.turns)
    if not turns:
        raise TargetNotFoundError(
            f"Root session {parsed.ref.harness}:{parsed.ref.session_id} contains no recorded turns.",
            candidates=[],
        )

    # P1-11: Apply --since / --until time bounds BEFORE episode selection!
    if since_dt is not None or until_dt is not None:
        w_start = since_dt or datetime(1970, 1, 1, tzinfo=timezone.utc)
        w_end = until_dt or (datetime.now(timezone.utc) + timedelta(days=3650))
        in_window: list[ParsedTurn] = []
        for t in turns:
            if not _intervals_overlap(t.start_ts, t.end_ts, w_start, w_end):
                continue
            if t.steps:
                kept_steps = [st for st in t.steps if _intervals_overlap(st.ts, st.end_ts, w_start, w_end)]
                if kept_steps:
                    in_window.append(_aggregate_steps_to_turn(t, kept_steps))
            else:
                in_window.append(t)
        if not in_window:
            raise TargetNotFoundError(
                f"Root session {parsed.ref.harness}:{parsed.ref.session_id} has zero turns overlapping "
                f"the requested window [{_fmt_iso(w_start) if since_dt else '-inf'}, {_fmt_iso(w_end) if until_dt else '+inf'}].",
                candidates=[],
            )
        turns = in_window

    step_range: list[int] | None = None
    m_range = _STEP_RANGE_RE.match(episode or "")
    if m_range:
        s0, s1 = int(m_range.group(1)), int(m_range.group(2))
        if s0 > s1:
            raise CollectionError(f"Invalid episode range '{episode}': start > end")
        if parsed.ref.harness == "agy":
            selected: list[ParsedTurn] = []
            for t in turns:
                sliced = _slice_turn_by_step_range(t, s0, s1)
                if sliced is not None:
                    selected.append(sliced)
            step_range = [s0, s1]
        else:
            selected = [t for t in turns if s0 <= t.turn_idx <= s1]
            step_range = [s0, s1]
        if not selected:
            raise TargetNotFoundError(
                f"No root activity found in episode range '{episode}'.",
                candidates=[],
            )
    elif episode == "all":
        selected = turns
    elif episode == "last" or not episode:
        episodes = _partition_episodes(turns, EPISODE_IDLE_GAP_S)
        if (
            len(episodes) >= 2
            and len(episodes[-1]) == 1
            and _is_postmortem_prompt(episodes[-1][0].user_text)
        ):
            episodes = episodes[:-1]
        selected = list(episodes[-1])
        if len(selected) >= 2 and _is_postmortem_prompt(selected[-1].user_text):
            selected = selected[:-1]
    else:
        raise CollectionError(
            f"Unsupported --episode value '{episode}'; expected 'last', 'all', or '<s0>:<s1>'."
        )

    if not selected:
        raise TargetNotFoundError("Selected episode contains zero turns.", candidates=[])

    t_start = min(t.start_ts for t in selected)
    t_end = max(t.end_ts for t in selected)
    if since_dt is not None and since_dt > t_start:
        t_start = since_dt
    if until_dt is not None and until_dt < t_end:
        t_end = until_dt
    if t_end < t_start:
        t_end = t_start

    if step_range is None and parsed.ref.harness == "agy":
        starts = [t.step_start for t in selected if t.step_start is not None]
        ends = [t.step_end for t in selected if t.step_end is not None]
        if starts and ends:
            step_range = [min(starts), max(ends)]

    return selected, t_start, t_end, step_range


# ---------------------------------------------------------------------------
# Stage 1 & BFS Native Child Discovery (All 8 CLIs) (P1-14, P1-15, P2-12)
# ---------------------------------------------------------------------------


def _discover_native_children(
    parent_parsed: ParsedSession,
    roots: CLIRoots,
    window_start: datetime,
    window_end: datetime,
    eff_env: Mapping[str, str],
    step_range: list[int] | None = None,
) -> tuple[list[SessionRef], list[dict[str, Any]]]:
    """Discover direct native structural children for a participant."""
    pref = parent_parsed.ref
    children: dict[tuple[str, str], SessionRef] = {}
    board_events: list[dict[str, Any]] = []

    def _window_ok(child_ref: SessionRef) -> bool:
        cp = parse_session(child_ref, roots, eff_env)
        if not cp.turns:
            return False
        return any(
            _intervals_overlap(
                t.start_ts,
                t.end_ts,
                window_start - timedelta(seconds=5),
                window_end + timedelta(seconds=120),
            )
            for t in cp.turns
        )

    if pref.harness == "agy":
        sysgen = (pref.session_dir or (roots.agy / "brain" / pref.session_id)) / ".system_generated"
        sub_meta_by_cid: dict[str, dict[str, Any]] = {}
        sub_dir = sysgen / "subagents"
        if sub_dir.is_dir():
            for jf in sorted(sub_dir.glob("*.json")):
                data = _read_json_file(jf)
                if not isinstance(data, dict):
                    continue
                cid = str(data.get("conversationId") or "").strip()
                if not cid or cid == pref.session_id:
                    continue
                sub_meta_by_cid[cid] = data

        active_board_members: set[str] = set()
        board_path = sysgen / "swarm" / "board.jsonl"
        if board_path.is_file():
            for rec in _iter_jsonl_lines(board_path, eff_env):
                bdt, in_win = _parse_board_ts_in_window(rec.get("time"), window_start, window_end)
                if not in_win:
                    continue
                agent_name = str(rec.get("agent") or "").strip()
                text = str(rec.get("text") or "")
                mentions = _SWARM_MENTION_RE.findall(text)
                if agent_name and agent_name != "coordinator":
                    active_board_members.add(agent_name)
                for m in mentions:
                    if m not in ("coordinator", "all"):
                        active_board_members.add(m)
                board_events.append(
                    {
                        "seq": rec.get("seq"),
                        "agent": agent_name,
                        "time": _fmt_iso(bdt),
                        "kind": rec.get("kind"),
                        "mentions": mentions,
                    }
                )

        swarm_cid_to_name: dict[str, str] = {}
        members_path = sysgen / "swarm" / "members.json"
        members_data = _read_json_file(members_path)
        if isinstance(members_data, dict):
            members_map = members_data.get("members")
            if isinstance(members_map, dict):
                for mname, minfo in members_map.items():
                    if not isinstance(minfo, dict):
                        continue
                    cid = str(minfo.get("conversation_id") or "").strip()
                    if not cid or cid == pref.session_id or minfo.get("role") == "coordinator":
                        continue
                    swarm_cid_to_name[cid] = mname
                    smeta = sub_meta_by_cid.get(cid, {})
                    spawn_step = smeta.get("spawnStepIndex")
                    if step_range is not None and isinstance(spawn_step, int):
                        if not (step_range[0] <= spawn_step <= step_range[1]):
                            continue
                    found = _find_session_by_ref(f"agy:{cid}", roots, allow_prefix=False)
                    if not found:
                        continue
                    cref = found[0]
                    if not _window_ok(cref):
                        if mname not in active_board_members:
                            continue
                        cp_check = parse_session(cref, roots, eff_env)
                        if cp_check.turns:
                            continue
                    cref.provenance = "swarm_member"
                    cref.parent_key = pref.key
                    cref.label_hint = mname
                    cref.model_hint = minfo.get("applied_model") or minfo.get("model") or minfo.get("desired_model")
                    cref.spawn_step_index = spawn_step if isinstance(spawn_step, int) else None
                    cref.role_hint = _infer_role_from_name(mname, default="implementer")
                    children[cref.key] = cref

        for cid, smeta in sub_meta_by_cid.items():
            if ("agy", cid) in children or cid in swarm_cid_to_name:
                continue
            spawn_step = smeta.get("spawnStepIndex")
            if step_range is not None and isinstance(spawn_step, int):
                if not (step_range[0] <= spawn_step <= step_range[1]):
                    continue
            found = _find_session_by_ref(f"agy:{cid}", roots, allow_prefix=False)
            if not found:
                continue
            cref = found[0]
            if step_range is None or not isinstance(spawn_step, int):
                if not _window_ok(cref):
                    continue
            desc = smeta.get("subagentDescriptor") if isinstance(smeta.get("subagentDescriptor"), dict) else {}
            role_str = str(desc.get("role") or desc.get("typeName") or "subagent")
            m_sw = _SWARM_ROLE_RE.search(role_str)
            if m_sw:
                cref.provenance = "swarm_member"
                cref.label_hint = m_sw.group(1).strip()
                cref.role_hint = _infer_role_from_name(cref.label_hint, default="implementer")
            else:
                cref.provenance = "native_child"
                cref.label_hint = role_str
                cref.role_hint = "subagent"
            cref.parent_key = pref.key
            cref.spawn_step_index = spawn_step if isinstance(spawn_step, int) else None
            uris = _parse_workspace_uris(smeta.get("workspaceUris"))
            if uris:
                cref.cwd_hint = uris[0]
            children[cref.key] = cref

        con = _connect_sqlite_ro(roots.agy / "conversation_summaries.db")
        if con is not None:
            try:
                rows = con.execute(
                    "SELECT conversation_id, title, workspace_uris, agent_name "
                    "FROM conversation_summaries WHERE parent_conversation_id = ?",
                    (pref.session_id,),
                ).fetchall()
                for row in rows:
                    cid = str(row[0] or "").strip()
                    if not cid or cid == pref.session_id or ("agy", cid) in children:
                        continue
                    if cid in sub_meta_by_cid:
                        sp = sub_meta_by_cid[cid].get("spawnStepIndex")
                        if step_range is not None and isinstance(sp, int) and not (step_range[0] <= sp <= step_range[1]):
                            continue
                    found = _find_session_by_ref(f"agy:{cid}", roots, allow_prefix=False)
                    if not found:
                        continue
                    cref = found[0]
                    if not _window_ok(cref):
                        continue
                    cref.provenance = "native_child"
                    cref.parent_key = pref.key
                    cref.label_hint = str(row[3] or row[1] or f"subagent:{cid[:8]}")
                    cref.role_hint = "subagent"
                    uris = _parse_workspace_uris(row[2])
                    if uris:
                        cref.cwd_hint = uris[0]
                    children[cref.key] = cref
            except sqlite3.Error:
                pass
            finally:
                con.close()

    elif pref.harness == "codex":
        child_ids: dict[str, dict[str, Any]] = {}
        for db in sorted(roots.codex.glob("state_*.sqlite"), reverse=True):
            con = _connect_sqlite_ro(db)
            if con is None:
                continue
            try:
                rows = con.execute(
                    "SELECT child_thread_id, status FROM thread_spawn_edges WHERE parent_thread_id = ?",
                    (pref.session_id,),
                ).fetchall()
                for cid, _status in rows:
                    cid_s = str(cid or "").strip()
                    if cid_s and cid_s != pref.session_id:
                        child_ids.setdefault(cid_s, {})
                if child_ids:
                    break
            except sqlite3.Error:
                pass
            finally:
                con.close()

        min_mt = window_start.timestamp() - 60 if window_start.timestamp() <= time.time() + 300 else None
        for cand in _list_cli_session_refs(roots, harnesses=["codex"], min_mtime=min_mt):
            if cand.session_id == pref.session_id:
                continue
            if cand.session_id in child_ids:
                child_ids[cand.session_id]["ref"] = cand
                continue
            for rec in _iter_jsonl_lines(cand.paths[0], eff_env):
                if rec.get("type") == "session_meta":
                    payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                    src = payload.get("source") if isinstance(payload.get("source"), dict) else {}
                    sub = src.get("subagent") if isinstance(src.get("subagent"), dict) else {}
                    ts_sp = sub.get("thread_spawn") if isinstance(sub.get("thread_spawn"), dict) else {}
                    if ts_sp.get("parent_thread_id") == pref.session_id:
                        child_ids[cand.session_id] = {
                            "ref": cand,
                            "nickname": ts_sp.get("agent_nickname"),
                            "role": ts_sp.get("agent_role"),
                            "path": ts_sp.get("agent_path"),
                        }
                break

        for cid, info in child_ids.items():
            cref = info.get("ref")
            if cref is None:
                found = _find_session_by_ref(f"codex:{cid}", roots, allow_prefix=False)
                if found:
                    cref = found[0]
            if cref is None:
                meta = _query_codex_thread_meta(roots, cid)
                rp = meta.get("rollout_path")
                if rp and Path(rp).is_file():
                    cref = SessionRef(harness="codex", session_id=cid, paths=[Path(rp)], session_dir=Path(rp).parent)
            if cref is None or not _window_ok(cref):
                continue
            meta = _query_codex_thread_meta(roots, cid)
            nick = info.get("nickname") or meta.get("agent_nickname")
            apath = info.get("path") or meta.get("agent_path")
            cref.provenance = "native_child"
            cref.parent_key = pref.key
            cref.label_hint = nick or apath or f"codex-sub:{cid[:8]}"
            cref.role_hint = "subagent"
            children[cref.key] = cref

    elif pref.harness == "claude":
        pdir = pref.session_dir or pref.paths[0].parent
        sub_dir = pdir / pref.session_id / "subagents"
        if sub_dir.is_dir():
            for jf in sorted(sub_dir.glob("agent-*.jsonl")):
                if not jf.is_file():
                    continue
                cid = jf.stem
                cref = SessionRef(
                    harness="claude",
                    session_id=cid,
                    paths=[jf],
                    session_dir=sub_dir,
                    parent_key=pref.key,
                    provenance="native_child",
                    label_hint=cid,
                    role_hint="subagent",
                )
                if _window_ok(cref):
                    children[cref.key] = cref

    elif pref.harness == "kimi":
        # P1-15: Only Kimi `main` session enumerates sibling agent directories!
        # Subagents share the same session_dir and must never re-enumerate sibling agents.
        if not pref.is_kimi_subagent:
            sdir = pref.session_dir
            if sdir is not None and (sdir / "agents").is_dir():
                for agent_dir in sorted((sdir / "agents").iterdir()):
                    if not agent_dir.is_dir() or agent_dir.name == "main":
                        continue
                    wire = agent_dir / "wire.jsonl"
                    if not wire.is_file():
                        continue
                    cid = f"{pref.session_id}/{agent_dir.name}"
                    cref = SessionRef(
                        harness="kimi",
                        session_id=cid,
                        paths=[wire],
                        session_dir=sdir,
                        parent_key=pref.key,
                        provenance="native_child",
                        label_hint=agent_dir.name,
                        role_hint="subagent",
                        is_kimi_subagent=True,
                    )
                    if _window_ok(cref):
                        children[cref.key] = cref

    elif pref.harness == "dsh":
        min_mt = window_start.timestamp() - 60 if window_start.timestamp() <= time.time() + 300 else None
        for cand in _list_cli_session_refs(roots, harnesses=["dsh"], min_mtime=min_mt):
            if cand.session_id == pref.session_id:
                continue
            for rec in _iter_jsonl_lines(cand.paths[0], eff_env):
                if rec.get("type") == "session":
                    if rec.get("parentSession") == pref.session_id:
                        cand.provenance = "native_child"
                        cand.parent_key = pref.key
                        cand.label_hint = f"dsh-sub:{cand.session_id[:8]}"
                        cand.role_hint = "subagent"
                        if _window_ok(cand):
                            children[cand.key] = cand
                break

    elif pref.harness == "pi":
        # P2-12: Match BOTH bare parentSession ID AND full file path parentSession!
        parent_canon = _canonical_path(pref.paths[0]) if pref.paths else None
        pdir = pref.session_dir or pref.paths[0].parent
        scan_dirs = [pdir]
        if roots.pi_sessions.is_dir() and roots.pi_sessions not in scan_dirs:
            scan_dirs.append(roots.pi_sessions)
        seen_files: set[Path] = set()
        for sdir in scan_dirs:
            if not sdir.is_dir():
                continue
            try:
                jfiles = sorted(sdir.rglob("*.jsonl")) if sdir == roots.pi_sessions else sorted(sdir.glob("*.jsonl"))
            except OSError:
                continue
            for jf in jfiles:
                c_jf = _canonical_path(jf)
                if c_jf in seen_files or (parent_canon is not None and c_jf == parent_canon):
                    continue
                seen_files.add(c_jf)
                sid = _extract_pi_sid_from_name(jf.name)
                if sid == pref.session_id:
                    continue
                for rec in _iter_jsonl_lines(jf, eff_env):
                    if rec.get("type") == "session":
                        raw_ps = rec.get("parentSession")
                        if isinstance(raw_ps, str) and raw_ps.strip():
                            ps_sid, ps_path = _resolve_pi_parent_value(raw_ps)
                            matched_parent = ps_sid == pref.session_id
                            if not matched_parent and ps_path and parent_canon is not None:
                                matched_parent = _canonical_path(_expand_env_path(ps_path, roots.home)) == parent_canon
                            if matched_parent:
                                cref = SessionRef(
                                    harness="pi",
                                    session_id=sid,
                                    paths=[jf],
                                    session_dir=jf.parent,
                                    parent_key=pref.key,
                                    provenance="native_child",
                                    label_hint=f"pi-sub:{sid[:8]}",
                                    role_hint="subagent",
                                )
                                if _window_ok(cref):
                                    children[cref.key] = cref
                    break

    elif pref.harness == "mcode":
        con = _connect_sqlite_ro(roots.mcode / "v2" / "sqlite" / "runtime-state.sqlite")
        if con is not None:
            try:
                rows = con.execute(
                    "SELECT session_id, agent_name, title, workspace_dir "
                    "FROM local_runtime_sessions WHERE parent_session_id = ?",
                    (pref.session_id,),
                ).fetchall()
                for row in rows:
                    cid = str(row[0] or "").strip()
                    if not cid or cid == pref.session_id:
                        continue
                    found = _find_session_by_ref(f"mcode:{cid}", roots, allow_prefix=False)
                    if not found:
                        continue
                    cref = found[0]
                    if not _window_ok(cref):
                        continue
                    cref.provenance = "native_child"
                    cref.parent_key = pref.key
                    cref.label_hint = str(row[1] or row[2] or f"mcode-sub:{cid[:8]}")
                    cref.role_hint = "subagent"
                    if row[3]:
                        cref.cwd_hint = str(row[3])
                    children[cref.key] = cref
            except sqlite3.Error:
                pass
            finally:
                con.close()

    return list(children.values()), board_events


def _discover_live_siblings(
    root_ref: SessionRef,
    roots: CLIRoots,
    window_start: datetime,
    window_end: datetime,
    eff_env: Mapping[str, str],
) -> list[SessionRef]:
    """Stage 1 live sibling pane discovery anchored strictly to root_ref.pane_id/window_id (P1-14)."""
    # NEVER borrow caller's $TMUX_PANE when collecting a headless historical --session!
    if roots.isolated or not root_ref.pane_id:
        return []
    if not shutil.which("aipane-sessions", path=eff_env.get("PATH")):
        return []

    # Anchor TMUX_PANE to the resolved root pane so --siblings queries the ROOT's window, not caller's!
    sib_env = dict(eff_env)
    sib_env["TMUX_PANE"] = root_ref.pane_id
    data = _run_external_json(["aipane-sessions", "panes", "--siblings"], sib_env)
    if not isinstance(data, dict):
        return []

    # Determine confirmed root window_id from payload or root_ref
    root_win_id = root_ref.window_id
    cp = data.get("current_pane")
    if not root_win_id and isinstance(cp, dict) and cp.get("pane_id") == root_ref.pane_id:
        root_win_id = str(cp.get("window_id")) if cp.get("window_id") else None

    panes = data.get("panes")
    if not isinstance(panes, list):
        return []

    siblings: list[SessionRef] = []
    for p in panes:
        if not isinstance(p, dict) or not p.get("session_id"):
            continue
        if p.get("pane_id") == root_ref.pane_id:
            continue
        # P1-14: Reject cross-window panes if window_id is known and mismatched!
        p_win = str(p.get("window_id")) if p.get("window_id") else None
        if root_win_id and p_win and p_win != root_win_id:
            continue
        sref = _resolve_session_from_pane_payload(p, roots)
        if sref is None or sref.key == root_ref.key:
            continue
        parsed = parse_session(sref, roots, eff_env)
        if any(
            _intervals_overlap(
                t.start_ts,
                t.end_ts,
                window_start - timedelta(seconds=5),
                window_end + timedelta(seconds=60),
            )
            for t in parsed.turns
        ):
            sref.provenance = "live_sibling"
            sref.pane_id = str(p.get("pane_id")) if p.get("pane_id") else None
            sref.window_id = p_win
            sref.model_hint = p.get("model_id")
            sref.effort_hint = p.get("effort")
            sref.cwd_hint = p.get("cwd")
            siblings.append(sref)
    return siblings


# ---------------------------------------------------------------------------
# Stage 2: Tier-2 Evidence-Graph Back-Linking & Optional Receipt Enrichment
# ---------------------------------------------------------------------------


def _is_distinctive_brief_path(path_str: str, root_sid: str) -> bool:
    low = path_str.lower()
    if root_sid and len(root_sid) >= 8 and root_sid.lower() in low:
        return True
    if "/scratch/" in low and low.endswith((".md", ".txt", ".json")):
        return True
    name = Path(path_str).name.lower()
    if any(tok in name for tok in ("brief", "panel_", "critique", "prompt_", "review_prompt")):
        return True
    if path_str.startswith(("/tmp/", "/private/tmp/")) and name.endswith((".md", ".txt", ".json")):
        return True
    return False


def _extract_tier2_anchors(
    root_parsed: ParsedSession,
    root_turns: Sequence[ParsedTurn],
    roots: CLIRoots,
) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """Extract (explicit_refs, brief_needles, cross_brain_refs) strictly from selected root episode (P1-12, P2-07)."""
    explicit_refs: list[str] = []
    needles: list[str] = []
    cross_brain_refs: list[tuple[str, str]] = []
    seen_cross: set[tuple[str, str]] = set()
    root_sid = root_parsed.ref.session_id

    if len(root_sid) >= 8:
        _append_unique(needles, [root_sid])

    for t in root_turns:
        for wp in t.written_paths:
            if _is_distinctive_brief_path(wp, root_sid):
                _append_unique(needles, [wp])
        # P2-07: Scan ONLY dispatch_blobs (real user prompts & tool-call args), NEVER falling back to assistant prose!
        for blob in t.dispatch_blobs:
            for m in _EXPLICIT_REF_RE.finditer(blob):
                h = normalize_harness(m.group(1))
                sid = m.group(2)
                if (h, sid) != root_parsed.ref.key:
                    _append_unique(explicit_refs, [f"{h}:{sid}"])
            for m in _CODEX_RESUME_RE.finditer(blob):
                _append_unique(explicit_refs, [f"codex:{m.group(1)}"])
            for m in _AIPANE_READ_RE.finditer(blob):
                ref_tok = m.group(1).strip()
                if ref_tok and ref_tok != root_sid:
                    _append_unique(explicit_refs, [ref_tok])
            for m in _AGY_BRAIN_PATH_RE.finditer(blob):
                other_sid = m.group(1)
                if other_sid.lower() != root_sid.lower():
                    pair = (other_sid, m.group(0))
                    if pair not in seen_cross:
                        seen_cross.add(pair)
                        cross_brain_refs.append(pair)
        for blob in t.text_blobs:
            for pstr in _extract_paths_from_text(blob, roots.home):
                if _is_distinctive_brief_path(pstr, root_sid):
                    _append_unique(needles, [pstr])

    return explicit_refs, needles, cross_brain_refs


def _file_contains_any_needle(
    path: Path,
    needles_bytes: Sequence[bytes],
    eff_env: Mapping[str, str],
) -> bool:
    if not needles_bytes or not path.is_file():
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size == 0 or size > MAX_SCAN_FILE_BYTES:
        return False
    suffix = path.suffix.lower()
    if suffix in (".zst", ".zstd"):
        zstd_bin = shutil.which("zstd", path=eff_env.get("PATH"))
        if not zstd_bin:
            return False
        try:
            proc = subprocess.run(
                [zstd_bin, "-dc", str(path)],
                capture_output=True,
                timeout=20,
                env=dict(eff_env),
                check=False,
            )
            data = proc.stdout
            return any(n in data for n in needles_bytes)
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        max_len = max(len(n) for n in needles_bytes)
        overlap = max_len + 16
        prev_tail = b""
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                buf = prev_tail + chunk
                for n in needles_bytes:
                    if n in buf:
                        return True
                prev_tail = buf[-overlap:] if len(buf) > overlap else buf
    except OSError:
        return False
    return False


def _search_brief_backlinks(
    needles: Sequence[str],
    existing_keys: set[tuple[str, str]],
    roots: CLIRoots,
    window_start: datetime,
    window_end: datetime,
    eff_env: Mapping[str, str],
) -> list[SessionRef]:
    """Time-pruned fixed-string search with per-turn matching provenance (P1-13)."""
    if not needles:
        return []
    found_map: dict[tuple[str, str], SessionRef] = {}

    if (
        not roots.isolated
        and not roots.custom_roots_set
        and shutil.which("aipane-sessions", path=eff_env.get("PATH"))
    ):
        age_days = max(1, int((_utc_now() - window_start).total_seconds() // 86400) + 2)
        for needle in needles[:6]:
            res = _run_external_json(
                [
                    "aipane-sessions",
                    "find",
                    "--days",
                    str(age_days),
                    "--fixed",
                    needle,
                    "--limit",
                    "40",
                ],
                eff_env,
                timeout_s=15,
            )
            if not isinstance(res, dict):
                continue
            for hit in res.get("hits") or []:
                if not isinstance(hit, dict):
                    continue
                h = normalize_harness(hit.get("agent"))
                sid = str(hit.get("session_id") or "").strip()
                if h == "kimi":
                    sid = _normalize_kimi_sid(sid)
                if not sid or (h, sid) in existing_keys or (h, sid) in found_map:
                    continue
                refs = _find_session_by_ref(f"{h}:{sid}", roots, allow_prefix=False)
                if refs:
                    r = refs[0]
                    r.provenance = "brief_backlink"
                    found_map[r.key] = r

    needles_bytes: list[bytes] = []
    needle_strs: list[str] = []
    for n in needles[:12]:
        if len(n) < 8:
            continue
        _append_unique(needle_strs, [n])
        b = n.encode("utf-8", errors="ignore")
        if b not in needles_bytes:
            needles_bytes.append(b)
        red = schema.redact_path(n, str(roots.home))
        if red and red != n:
            _append_unique(needle_strs, [red])
            rb = red.encode("utf-8", errors="ignore")
            if rb not in needles_bytes:
                needles_bytes.append(rb)

    min_mtime = window_start.timestamp() - 60 if window_start.timestamp() <= time.time() + 300 else None
    all_refs = _list_cli_session_refs(roots, min_mtime=min_mtime)
    for cand in all_refs:
        if cand.key in existing_keys or cand.key in found_map:
            continue
        if any(_file_contains_any_needle(p, needles_bytes, eff_env) for p in cand.paths):
            cand.provenance = "brief_backlink"
            found_map[cand.key] = cand

    # P1-13: Record exact matched_turn_indices per candidate!
    verified: list[SessionRef] = []
    for cand in found_map.values():
        parsed = parse_session(cand, roots, eff_env)
        matched_idxs: set[int] = set()
        for t in parsed.turns:
            if not _intervals_overlap(
                t.start_ts,
                t.end_ts,
                window_start - timedelta(seconds=5),
                window_end + timedelta(seconds=60),
            ):
                continue
            haystack = t.user_text if t.user_text else "\n".join(t.dispatch_blobs + t.written_paths + t.artifacts)
            if any(ns in haystack for ns in needle_strs):
                matched_idxs.add(t.turn_idx)
        if matched_idxs:
            cand.matched_turn_indices = matched_idxs
            verified.append(cand)
    return verified


def _load_optional_receipt_hints(
    root_parsed: ParsedSession,
    root_turns: Sequence[ParsedTurn],
    roots: CLIRoots,
) -> list[dict[str, Any]]:
    """Anchor C: Load optional receipt JSON files strictly from root's episode scratch/written files."""
    hints: list[dict[str, Any]] = []
    candidate_dirs: list[Path] = []
    if root_parsed.ref.harness == "agy":
        sdir = (root_parsed.ref.session_dir or (roots.agy / "brain" / root_parsed.ref.session_id)) / "scratch"
        if sdir.is_dir():
            candidate_dirs.append(sdir)
    for t in root_turns:
        for wp in t.written_paths:
            p = Path(wp)
            if p.suffix.lower() == ".json" and p.is_file():
                candidate_dirs.append(p.parent)

    seen_files: set[Path] = set()
    for d in candidate_dirs:
        if not d.is_dir():
            continue
        try:
            jfiles = sorted(d.glob("*.json"))
        except OSError:
            continue
        for jf in jfiles:
            if jf in seen_files:
                continue
            seen_files.add(jf)
            data = _read_json_file(jf)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        hints.append(item)
            elif isinstance(data, dict):
                if isinstance(data.get("panes"), list):
                    for item in data["panes"]:
                        if isinstance(item, dict):
                            hints.append(item)
                elif isinstance(data.get("participants"), list):
                    for item in data["participants"]:
                        if isinstance(item, dict):
                            hints.append(item)
                elif any(k in data for k in ("pane_id", "session_id", "reply_path", "output_file")):
                    hints.append(data)
                elif data and all(
                    isinstance(k, str) and isinstance(v, str) and re.match(r"^%\d+$", v.strip())
                    for k, v in data.items()
                ):
                    for alias_k, pid_v in data.items():
                        hints.append({"alias_key": alias_k, "pane_id": pid_v.strip()})
    return hints


def _alias_key_matches_session(alias_key: str, ps: ParsedSession) -> bool:
    if ":" not in alias_key:
        return False
    h_raw, rest = alias_key.split(":", 1)
    if normalize_harness(h_raw) != ps.ref.harness:
        return False
    model_tok, eff_tok = (rest.split("@", 1) + [""])[:2]
    if eff_tok and ps.effort and eff_tok.strip().lower() != ps.effort.strip().lower():
        return False
    m_low = (ps.model or "").lower()
    mt = model_tok.strip().lower()
    if not mt or not m_low:
        return False
    if mt in m_low:
        return True
    m_alnum = re.sub(r"[^a-z0-9]", "", m_low)
    t_alnum = re.sub(r"[^a-z0-9]", "", mt)
    if t_alnum and t_alnum in m_alnum:
        return True
    if t_alnum and any(re.sub(r"[^a-z0-9]", "", part) == t_alnum for part in m_low.split("-")):
        return True
    return False


def _apply_receipt_hints(
    participants: Mapping[tuple[str, str], ParsedSession],
    hints: Sequence[dict[str, Any]],
    roots: CLIRoots,
) -> None:
    """Apply optional receipt hints cleanly with strict ID priority & unique full-path ownership (P2-08)."""
    if not hints:
        return
    assigned_pane_ids: set[str] = {ps.ref.pane_id for ps in participants.values() if ps.ref.pane_id}
    external_provs = {"brief_backlink", "explicit_ref", "live_sibling", "manual"}

    def _norm_path(raw: str) -> str:
        return os.path.normpath(_expand_user_path(raw.strip(), roots.home))

    def _apply(ps: ParsedSession, h: Mapping[str, Any]) -> None:
        if h.get("pane_id") and not ps.ref.pane_id:
            pid_val = str(h["pane_id"]).strip()
            if pid_val not in assigned_pane_ids:
                ps.ref.pane_id = pid_val
                assigned_pane_ids.add(pid_val)
        if h.get("label") and not ps.ref.label_hint:
            ps.ref.label_hint = str(h["label"])
        elif h.get("name") and not ps.ref.label_hint:
            ps.ref.label_hint = str(h["name"])
        for pkey in ("reply_path", "output_file", "artifact"):
            rp = str(h.get(pkey) or "").strip()
            if rp:
                _append_unique(ps.artifacts, [rp])

    # Pass 1: Hints with explicit session_id -> match ONLY by exact session_id (or unique prefix).
    # If session_id is present and unmatched/conflicting, NEVER fall back to path or filename! (P2-08)
    remaining_hints: list[dict[str, Any]] = []
    for h in hints:
        h_sid = str(h.get("session_id") or "").strip()
        if h_sid:
            exact = [ps for ps in participants.values() if ps.ref.session_id == h_sid]
            if len(exact) == 1:
                _apply(exact[0], h)
            elif not exact and len(h_sid) >= 8:
                pref = [ps for ps in participants.values() if ps.ref.session_id.startswith(h_sid)]
                if len(pref) == 1:
                    _apply(pref[0], h)
            continue
        remaining_hints.append(h)

    # Pass 2: Hints without session_id -> normalized full path against non-root writers first, uniquely!
    for h in remaining_hints:
        rpaths = [
            _norm_path(str(h[pk]))
            for pk in ("reply_path", "output_file", "artifact", "path")
            if isinstance(h.get(pk), str) and h.get(pk).strip()
        ]
        if rpaths:
            writers = [
                ps
                for ps in participants.values()
                if ps.ref.provenance != "root"
                and any(_norm_path(wp) in rpaths for wp in (ps.written_paths + ps.artifacts))
            ]
            if len(writers) == 1:
                _apply(writers[0], h)
                continue
            if len(writers) > 1:
                continue  # Ambiguous -> leave unassigned
            # Fallback: exact normalized full path mentioned in a single external participant's prompt
            mentioners = [
                ps
                for ps in participants.values()
                if ps.ref.provenance in external_provs
                and any(rp in "\n".join(t.dispatch_blobs for t in ps.turns) for rp in rpaths)
            ]
            if len(mentioners) == 1:
                _apply(mentioners[0], h)
            continue

        alias_k = h.get("alias_key")
        if isinstance(alias_k, str):
            pid_cand = str(h.get("pane_id") or "").strip()
            if pid_cand and pid_cand in assigned_pane_ids:
                continue
            matched_ext = [
                ps
                for ps in participants.values()
                if ps.ref.provenance in external_provs
                and not ps.ref.pane_id
                and _alias_key_matches_session(alias_k, ps)
            ]
            if len(matched_ext) == 1:
                _apply(matched_ext[0], h)


# ---------------------------------------------------------------------------
# Stage 4: Read-Only Git Linking & Unlinked Same-Repo Candidates (P1-04, P2-09)
# ---------------------------------------------------------------------------


def _run_git(
    repo_dir: str | Path,
    args: Sequence[str],
    eff_env: Mapping[str, str],
) -> tuple[int, str]:
    """Execute strictly read-only git command with --no-optional-locks & GIT_OPTIONAL_LOCKS=0 (P1-04)."""
    git_bin = shutil.which("git", path=eff_env.get("PATH"))
    if not git_bin:
        return 127, ""
    git_env = dict(eff_env)
    git_env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            [git_bin, "--no-optional-locks", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=15,
            env=git_env,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _parse_porcelain_z(raw_stdout: str) -> list[str]:
    """Parse ``git status --porcelain -z`` preserving non-ASCII paths & splitting renames (P2-09)."""
    if not raw_stdout:
        return []
    entries = raw_stdout.split("\0")
    out: list[str] = []
    idx = 0
    while idx < len(entries):
        rec = entries[idx]
        idx += 1
        if len(rec) < 4:
            continue
        status_xy = rec[:2]
        path1 = rec[3:]
        if path1:
            out.append(path1)
        # Rename or copy records are followed by an extra NUL-terminated source path
        if ("R" in status_xy or "C" in status_xy) and idx < len(entries):
            orig_path = entries[idx]
            idx += 1
            if orig_path and orig_path not in out:
                out.append(orig_path)
    return out


def _collect_git_repos(
    explicit_repos: Sequence[str] | None,
    participants: Mapping[tuple[str, str], ParsedSession],
    included_turns_by_key: Mapping[tuple[str, str], Sequence[ParsedTurn]],
    window_start: datetime,
    window_end: datetime,
    roots: CLIRoots,
    eff_env: Mapping[str, str],
    coverage_gaps: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[Path]]:
    """Infer touched git repositories strictly from selected episode turns (P1-04, P1-12, P2-09)."""
    candidate_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    evidenced_shas: set[str] = set()

    def _add_dir(raw: str | None) -> None:
        if not raw:
            return
        exp = _expand_user_path(str(raw).strip(), roots.home)
        p = Path(exp)
        if p.is_file():
            p = p.parent
        if p.is_dir():
            rp = _canonical_path(p)
            if rp not in seen_dirs:
                seen_dirs.add(rp)
                candidate_dirs.append(rp)

    for r in explicit_repos or ():
        _add_dir(r)
    for key, ps in participants.items():
        inc_turns = included_turns_by_key.get(key) or ()
        # P1-12: Pull cwds/written_paths strictly from included turns (fallback to session cwd if turn lacks cwd)
        turn_cwds_found = False
        for t in inc_turns:
            if t.cwd:
                _add_dir(t.cwd)
                turn_cwds_found = True
            for ec in t.extra_cwds:
                _add_dir(ec)
                turn_cwds_found = True
            for wp in t.written_paths:
                _add_dir(wp)
            for sha in t.evidenced_commit_shas:
                evidenced_shas.add(sha.lower())
        if ps.git_root_dir:
            _add_dir(ps.git_root_dir)
        if not turn_cwds_found and ps.cwd:
            _add_dir(ps.cwd)
        if ps.head_commit:
            evidenced_shas.add(ps.head_commit.lower())

    if not shutil.which("git", path=eff_env.get("PATH")):
        if candidate_dirs:
            coverage_gaps.append(
                _make_gap(
                    "git_binary_unavailable",
                    None,
                    "git binary not found on PATH; repository commits and dirty state omitted",
                )
            )
        return [], []

    repo_roots: list[Path] = []
    seen_roots: set[Path] = set()
    home_resolved = _canonical_path(roots.home)

    for d in candidate_dirs:
        rc, out = _run_git(d, ["rev-parse", "--show-toplevel"], eff_env)
        if rc != 0 or not out.strip():
            continue
        rroot = _canonical_path(Path(out.strip()))
        if rroot == home_resolved and not explicit_repos:
            continue
        if rroot not in seen_roots:
            seen_roots.add(rroot)
            repo_roots.append(rroot)

    repos_out: list[dict[str, Any]] = []
    # P2-09: Tight core window [t_start - 5s, t_end + 5s]; only admit commits in grace tail
    # (t_end + 5s .. t_end + 120s] if SHA is explicitly evidenced in session logs!
    after_iso = _fmt_iso(window_start - timedelta(seconds=5), local_tz=False)
    before_grace_iso = _fmt_iso(window_end + timedelta(seconds=120), local_tz=False)
    strict_start = window_start - timedelta(seconds=5)
    strict_end = window_end + timedelta(seconds=5)

    for rroot in repo_roots:
        rc_br, out_br = _run_git(rroot, ["rev-parse", "--abbrev-ref", "HEAD"], eff_env)
        branch = out_br.strip() if rc_br == 0 and out_br.strip() else "HEAD"

        rc_log, out_log = _run_git(
            rroot,
            [
                "log",
                f"--after={after_iso}",
                f"--before={before_grace_iso}",
                "--numstat",
                "--format=__COMMIT__%n%H%x1f%h%x1f%aI%x1f%s",
            ],
            eff_env,
        )
        commits: list[dict[str, Any]] = []
        if rc_log == 0 and out_log.strip():
            blocks = out_log.split("__COMMIT__\n")
            for blk in blocks:
                lines = [ln for ln in blk.splitlines() if ln.strip()]
                if not lines:
                    continue
                header_parts = lines[0].split("\x1f")
                if len(header_parts) < 4:
                    continue
                full_sha, short_sha, cts, subj = header_parts[0], header_parts[1], header_parts[2], header_parts[3]
                cdt = _parse_ts(cts)
                in_strict = cdt is not None and strict_start <= cdt <= strict_end
                sha_evidenced = any(
                    full_sha.lower().startswith(ev) or ev.startswith(short_sha.lower())
                    for ev in evidenced_shas
                    if len(ev) >= 7
                )
                if not in_strict and not sha_evidenced:
                    continue
                files_n = 0
                ins_n = 0
                del_n = 0
                for stat_line in lines[1:]:
                    parts = stat_line.split("\t")
                    if len(parts) < 3:
                        continue
                    files_n += 1
                    if parts[0].isdigit():
                        ins_n += int(parts[0])
                    if parts[1].isdigit():
                        del_n += int(parts[1])
                commits.append(
                    {
                        "sha": short_sha,
                        "ts": _fmt_iso(cdt) if cdt else cts,
                        "subject": _sanitize_text(subj, home_dir=str(roots.home)),
                        "files": files_n,
                        "insertions": ins_n,
                        "deletions": del_n,
                    }
                )

        # P2-09: Use -z for unescaped UTF-8 filenames and structured rename splitting
        rc_st, out_st = _run_git(rroot, ["status", "--porcelain", "-z"], eff_env)
        dirty_files = _parse_porcelain_z(out_st) if rc_st == 0 else []
        if dirty_files:
            coverage_gaps.append(
                _make_gap(
                    "uncommitted_dirty_tree",
                    None,
                    f"Repository {rroot.name} has {len(dirty_files)} uncommitted path(s)",
                )
            )

        repos_out.append(
            {
                "name": rroot.name,
                "root": str(rroot),
                "branch": branch,
                "commits": commits,
                "dirty_files": dirty_files,
            }
        )

    return repos_out, repo_roots


def _path_inside_any_repo(cwd_str: str | None, repo_roots: Sequence[Path]) -> bool:
    if not cwd_str or not repo_roots:
        return False
    cp = _canonical_path(Path(cwd_str))
    for rr in repo_roots:
        try:
            cp.relative_to(rr)
            return True
        except ValueError:
            continue
    return False


def _collect_unlinked_candidates(
    linked_keys: set[tuple[str, str]],
    repo_roots: Sequence[Path],
    roots: CLIRoots,
    window_start: datetime,
    window_end: datetime,
    eff_env: Mapping[str, str],
) -> list[dict[str, Any]]:
    if not repo_roots:
        return []
    min_mtime = window_start.timestamp() - 60 if window_start.timestamp() <= time.time() + 300 else None
    candidates: list[dict[str, Any]] = []
    for cand_ref in _list_cli_session_refs(roots, min_mtime=min_mtime):
        if cand_ref.key in linked_keys:
            continue
        ps = parse_session(cand_ref, roots, eff_env)
        if not ps.turns:
            continue
        overlapping = [
            t
            for t in ps.turns
            if _intervals_overlap(
                t.start_ts,
                t.end_ts,
                window_start - timedelta(seconds=5),
                window_end + timedelta(seconds=60),
            )
        ]
        if not overlapping:
            continue
        if not (
            _path_inside_any_repo(ps.cwd, repo_roots)
            or _path_inside_any_repo(ps.git_root_dir, repo_roots)
            or any(_path_inside_any_repo(c, repo_roots) for c in ps.extra_cwds)
        ):
            continue
        ep_model = next((t.model for t in reversed(overlapping) if t.model), ps.model)
        ep_effort = next((t.effort for t in reversed(overlapping) if t.effort), ps.effort)
        candidates.append(
            {
                "harness": cand_ref.harness,
                "session_id": cand_ref.session_id,
                "canonical_key": schema.canonical_model_key(cand_ref.harness, ep_model, ep_effort),
                "cwd": ps.cwd or ps.git_root_dir,
                "started_at": _fmt_iso(min(t.start_ts for t in overlapping)),
                "ended_at": _fmt_iso(max(t.end_ts for t in overlapping)),
                "provenance": "time_cwd_candidate",
                "included": False,
                "reason": "same_repo_overlapping_window_no_explicit_link",
            }
        )
    return candidates


# ---------------------------------------------------------------------------
# Topology, Actor/Span Assembly & Timing Math (P1-12, P1-16..P1-20, P1-23, P2-06, P2-17)
# ---------------------------------------------------------------------------


def _infer_role_from_name(name: str | None, default: str = "other") -> str:
    if not name:
        return default
    low = name.lower()
    if any(k in low for k in ("verif", "qa", "test")):
        return "verifier"
    if any(k in low for k in ("review", "audit", "critic")):
        return "reviewer"
    if any(k in low for k in ("research", "scout", "explor")):
        return "researcher"
    if any(k in low for k in ("coord", "lead", "orchestr")):
        return "coordinator"
    if any(k in low for k in ("panel", "roundtable", "design")):
        return "roundtable_designer"
    if any(k in low for k in ("impl", "build", "render", "fix", "worker", "coder", "author")):
        return "implementer"
    return default


def _assign_unique_lane_keys(
    ordered_keys: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], str]:
    def _short_base(h: str, sid: str) -> str:
        if "/" in sid:
            left, right = sid.split("/", 1)
            return f"{h}:{left[:8]}/{right}"
        return f"{h}:{sid[:8]}"

    counts: dict[str, int] = {}
    for h, sid in ordered_keys:
        base = _short_base(h, sid)
        counts[base] = counts.get(base, 0) + 1
    out: dict[tuple[str, str], str] = {}
    used: set[str] = set()
    for h, sid in ordered_keys:
        base = _short_base(h, sid)
        aid = base if counts[base] == 1 else f"{h}:{sid[:16]}"
        if aid in used:
            aid = f"{h}:{sid}"
        used.add(aid)
        out[(h, sid)] = aid
    return out


def _turns_to_telemetry(
    harness: str,
    turns: Sequence[ParsedTurn],
    actor_id: str,
    coverage_gaps: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[WaitInterval]]:
    """Normalize turn(s) telemetry preserving None for unobserved tokens & honest cost provenance (P1-20, P1-23)."""
    obs_count = sum(1 for t in turns if t.tokens_observed)
    if obs_count == 0:
        tok = schema.normalize_tokens(harness, None, None, None, None, None)
        coverage_gaps.append(
            _make_gap(
                "tokens_unavailable",
                actor_id,
                f"No token usage records observed in {len(turns)} turn(s) for {actor_id}",
            )
        )
    else:
        if obs_count < len(turns):
            coverage_gaps.append(
                _make_gap(
                    "tokens_partial_coverage",
                    actor_id,
                    f"Token usage observed in only {obs_count}/{len(turns)} turn(s) for {actor_id}",
                )
            )
        raw_inp: int | None = None
        raw_cr: int | None = None
        raw_cw: int | None = None
        raw_out: int | None = None
        raw_reas: int | None = None
        for t in turns:
            if not t.tokens_observed:
                continue
            raw_inp = _add_opt_int(raw_inp, t.raw_input)
            raw_cr = _add_opt_int(raw_cr, t.raw_cache_read)
            raw_cw = _add_opt_int(raw_cw, t.raw_cache_write)
            raw_out = _add_opt_int(raw_out, t.raw_output)
            raw_reas = _add_opt_int(raw_reas, t.raw_reasoning)
        tok = schema.normalize_tokens(harness, raw_inp, raw_cr, raw_cw, raw_out, raw_reas)

    spikes: list[dict[str, Any]] = []
    err_samples: list[str] = []
    all_waits: list[WaitInterval] = []
    for t in turns:
        spikes.extend(t.cache_miss_spikes)
        all_waits.extend(t.wait_intervals)
        for es in t.error_samples:
            if len(err_samples) < MAX_ERROR_SAMPLES:
                err_samples.append(es)
    tok["cache_miss_spikes"] = spikes

    # Wait seconds for this span: union of evidenced human_wait + agent_wait intervals
    wait_pairs = [(w.start_ts, w.end_ts) for w in all_waits if w.kind in ("human_wait", "agent_wait")]
    wait_s_val = round(_sum_intervals_s(wait_pairs), 3) if wait_pairs else None

    # P1-23: Never promote mixed client_estimated + provider_reported to provider_reported!
    priced = [(t.cost_usd, t.cost_provenance) for t in turns if t.cost_usd is not None]
    if not priced:
        cost_usd = None
        cprov = "unavailable"
    else:
        cost_usd = round(sum(c for c, _ in priced), 6)
        provs = {p for _, p in priced}
        if provs == {"provider_reported"}:
            cprov = "provider_reported"
        elif "client_estimated" in provs:
            cprov = "client_estimated"
        else:
            cprov = "unavailable"

    cost_obj: dict[str, Any] = {"usd": cost_usd, "provenance": cprov}
    rl = next((t.rate_limit_snapshot for t in reversed(turns) if t.rate_limit_snapshot), None)
    if rl is not None:
        cost_obj["rate_limit_snapshot"] = rl

    tel = {
        "turns": len(turns),
        "tool_calls": sum(t.tool_calls for t in turns),
        "tool_errors": sum(t.tool_errors for t in turns),
        "error_samples": err_samples,
        "polling_calls": sum(t.polling_calls for t in turns),
        "wait_s": wait_s_val,
        "tokens": tok,
        "cost": cost_obj,
    }
    return tel, all_waits


def _compute_sweep_line_max_width(
    spans: Sequence[dict[str, Any]],
    actor_map: Mapping[str, dict[str, Any]],
    root_lane_key: str,
) -> int:
    """Exact sweep-line maximum simultaneous non-root peer concurrency (P1-18)."""
    events: list[tuple[datetime, int]] = []
    for s in spans:
        a = actor_map[s["actor_id"]]
        if a["lane_key"] == root_lane_key:
            continue
        # Include root direct children and external/swarm peers; exclude deeper nested subagents
        if a["provenance"] == "native_child" and a.get("parent_actor_id") and actor_map.get(a["parent_actor_id"], {}).get("lane_key") != root_lane_key:
            continue
        st = _parse_ts(s["started_at"])
        en = _parse_ts(s["ended_at"])
        if st is None or en is None or en <= st:
            continue
        events.append((st, 1))
        events.append((en, -1))
    if not events:
        return 1
    # Process end (-1) before start (+1) at equal timestamps so touching [0,10],[10,20] -> width 1
    events.sort(key=lambda ev: (ev[0], ev[1]))
    cur = 0
    best = 1
    for _, delta in events:
        cur += delta
        if cur > best:
            best = cur
    return best


def _select_participant_turns(
    ps: ParsedSession,
    window_start: datetime,
    window_end: datetime,
    root_needles: Sequence[str],
) -> list[ParsedTurn]:
    """Select only genuinely belonging turns for a non-root participant (P1-13)."""
    prov = ps.ref.provenance
    matched_idxs = ps.ref.matched_turn_indices

    selected: list[ParsedTurn] = []
    for t in ps.turns:
        if prov == "brief_backlink" and matched_idxs:
            if t.turn_idx in matched_idxs:
                selected.append(t)
                continue
            # Follow-up turn on reused external session: MUST start inside root's active window
            # AND either reference a root needle OR finish before root wrapped up (+60s)!
            if (window_start - timedelta(seconds=5)) <= t.start_ts <= window_end:
                haystack = "\n".join(t.dispatch_blobs + t.written_paths + t.artifacts + ([t.user_text] if t.user_text else []))
                cites_root = any(n in haystack for n in root_needles if len(n) >= 8)
                finished_during_run = t.end_ts <= (window_end + timedelta(seconds=60))
                if cites_root or finished_during_run:
                    selected.append(t)
        else:
            # Native children, swarm members, explicit refs, live siblings, manual seeds:
            # require turn start inside [window_start - 5s, window_end + 30s] or overlap with episode
            if _intervals_overlap(
                t.start_ts,
                t.end_ts,
                window_start - timedelta(seconds=5),
                window_end + timedelta(seconds=30),
            ):
                # Do not admit turns that started AFTER window_end + 30s
                if t.start_ts <= window_end + timedelta(seconds=30):
                    selected.append(t)
    return selected


def _build_actors_phases_and_spans(
    root_parsed: ParsedSession,
    root_turns: Sequence[ParsedTurn],
    participants: Mapping[tuple[str, str], ParsedSession],
    ordered_keys: Sequence[tuple[str, str]],
    window_start: datetime,
    window_end: datetime,
    root_needles: Sequence[str],
    coverage_gaps: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, Any],
    dict[tuple[str, str], list[ParsedTurn]],
    str,
]:
    """Assemble cross-model-aware actors, wait-sliced spans, phases, edges, and timing math."""
    lane_keys = _assign_unique_lane_keys(ordered_keys)
    root_lane_key = lane_keys[root_parsed.ref.key]

    # Select turns strictly per participant (P1-12, P1-13)
    included_turns_by_key: dict[tuple[str, str], list[ParsedTurn]] = {
        root_parsed.ref.key: list(root_turns)
    }
    for key in ordered_keys:
        if key == root_parsed.ref.key:
            continue
        ps = participants[key]
        included_turns_by_key[key] = _select_participant_turns(ps, window_start, window_end, root_needles)

    # P1-12: Build actors with cross-model splitting while preserving persistent lane_key!
    actors: list[dict[str, Any]] = []
    actor_map: dict[str, dict[str, Any]] = {}
    # Map (session_key, canonical_key) -> actor_id, plus primary actor_id per session_key
    actor_id_for_key_ckey: dict[tuple[tuple[str, str], str], str] = {}
    primary_actor_id_for_key: dict[tuple[str, str], str] = {}

    for key in ordered_keys:
        ps = participants[key]
        inc_turns = included_turns_by_key.get(key) or []
        if key != root_parsed.ref.key and not inc_turns:
            continue
        lkey = lane_keys[key]

        # Collect ordered distinct (model, effort) combinations observed in INCLUDED turns ONLY (P1-12)
        combos: list[tuple[str | None, str | None, str]] = []
        seen_ckeys: set[str] = set()
        for t in inc_turns:
            m = t.model if t.model is not None else ps.model
            e = t.effort if t.effort is not None else ps.effort
            ck = schema.canonical_model_key(ps.ref.harness, m, e)
            if ck not in seen_ckeys:
                seen_ckeys.add(ck)
                combos.append((m, e, ck))
        if not combos:
            ck = schema.canonical_model_key(ps.ref.harness, ps.model, ps.effort)
            combos.append((ps.model, ps.effort, ck))

        # Collect artifacts strictly from included turns (P1-12)
        inc_artifacts: list[str] = []
        for t in inc_turns:
            _append_unique(inc_artifacts, t.artifacts)
        # Preserve receipt-injected artifacts on non-root participants
        if key != root_parsed.ref.key:
            _append_unique(inc_artifacts, ps.artifacts)

        for idx_c, (m, e, ck) in enumerate(combos):
            aid = lkey if idx_c == 0 else f"{lkey}#{idx_c + 1}"
            if idx_c == 0:
                primary_actor_id_for_key[key] = aid
            actor_id_for_key_ckey[(key, ck)] = aid

            if key == root_parsed.ref.key:
                base_label = ps.ref.label_hint or "Coordinator"
            elif ps.ref.label_hint:
                base_label = ps.ref.label_hint
            elif ps.agent_nickname:
                base_label = ps.agent_nickname
            else:
                base_label = f"{ps.ref.harness}:{ps.ref.session_id[:8]}"
            label = base_label if len(combos) == 1 else f"{base_label} ({m or 'unknown'})"

            parent_aid = primary_actor_id_for_key.get(ps.ref.parent_key) if ps.ref.parent_key else None
            actor_obj = {
                "actor_id": aid,
                "lane_key": lkey,
                "label": label,
                "harness": ps.ref.harness,
                "model": m,
                "effort": e,
                "canonical_key": ck,
                "session_id": ps.ref.session_id,
                "pane_id": ps.ref.pane_id,
                "parent_actor_id": parent_aid,
                "provenance": ps.ref.provenance,
                "artifacts": list(inc_artifacts) if idx_c == 0 else [],
            }
            actors.append(actor_obj)
            actor_map[aid] = actor_obj

        for gap in ps.coverage_gaps:
            gcopy = dict(gap)
            if gcopy.get("actor_id") is not None:
                gcopy["actor_id"] = primary_actor_id_for_key[key]
            coverage_gaps.append(gcopy)

    # Second pass: resolve any parent_actor_id whose parent appeared later in ordered_keys
    for key in ordered_keys:
        ps = participants[key]
        if ps.ref.parent_key and key in primary_actor_id_for_key:
            parent_aid = primary_actor_id_for_key.get(ps.ref.parent_key)
            for a in actors:
                if a["lane_key"] == lane_keys[key] and a["parent_actor_id"] is None and parent_aid:
                    a["parent_actor_id"] = parent_aid

    root_aid = primary_actor_id_for_key[root_parsed.ref.key]

    def _actor_id_for_turn(key: tuple[str, str], ps: ParsedSession, t: ParsedTurn) -> str:
        m = t.model if t.model is not None else ps.model
        e = t.effort if t.effort is not None else ps.effort
        ck = schema.canonical_model_key(ps.ref.harness, m, e)
        return actor_id_for_key_ckey.get((key, ck), primary_actor_id_for_key[key])

    # Build non-root execution units (P1-16, Dogfood #1: split Swarm workers on swarm_wait/idle gaps!)
    non_root_units: list[dict[str, Any]] = []
    seen_external_lanes: set[str] = set()

    for key in ordered_keys:
        if key == root_parsed.ref.key:
            continue
        ps = participants[key]
        inc_turns = included_turns_by_key.get(key) or []
        if not inc_turns:
            continue
        prov = ps.ref.provenance
        parent_aid = primary_actor_id_for_key.get(ps.ref.parent_key) if ps.ref.parent_key else None

        if prov == "swarm_member":
            # Dogfood #1 & P1-16: Split Swarm worker into separate Round 1 / Round 2 active bursts!
            all_steps = [st for t in inc_turns for st in t.steps]
            if all_steps:
                bursts = _split_steps_into_active_bursts(
                    all_steps, idle_gap_s=SWARM_BURST_IDLE_GAP_S, split_on_agent_wait=True
                )
                burst_turns = [_aggregate_steps_to_turn(inc_turns[0], b, turn_idx_override=bi) for bi, b in enumerate(bursts)]
            else:
                burst_turns = inc_turns
            for b_idx, bt in enumerate(burst_turns):
                aid = _actor_id_for_turn(key, ps, bt)
                tel, wints = _turns_to_telemetry(ps.ref.harness, [bt], aid, coverage_gaps)
                role = ps.ref.role_hint or "implementer"
                if role not in schema.ROLES:
                    role = "other"
                non_root_units.append(
                    {
                        "actor_id": aid,
                        "lane_key": lane_keys[key],
                        "harness": ps.ref.harness,
                        "provenance": prov,
                        "parent_actor_id": parent_aid,
                        "role": role,
                        "start_ts": bt.start_ts,
                        "end_ts": bt.end_ts,
                        "duration_s": _duration_seconds(bt.start_ts, bt.end_ts),
                        "telemetry": tel,
                        "wait_intervals": wints,
                        "is_reused_turn": b_idx > 0,
                        "has_review_cue": False,
                    }
                )
        elif prov == "native_child":
            # Keep native child's turns grouped only when contiguous (gap < 120s) and same model
            for t in inc_turns:
                aid = _actor_id_for_turn(key, ps, t)
                tel, wints = _turns_to_telemetry(ps.ref.harness, [t], aid, coverage_gaps)
                role = ps.ref.role_hint or "subagent"
                if role not in schema.ROLES:
                    role = "subagent"
                non_root_units.append(
                    {
                        "actor_id": aid,
                        "lane_key": lane_keys[key],
                        "harness": ps.ref.harness,
                        "provenance": prov,
                        "parent_actor_id": parent_aid,
                        "role": role,
                        "start_ts": t.start_ts,
                        "end_ts": t.end_ts,
                        "duration_s": _duration_seconds(t.start_ts, t.end_ts),
                        "telemetry": tel,
                        "wait_intervals": wints,
                        "is_reused_turn": False,
                        "has_review_cue": False,
                    }
                )
        else:
            for t_idx, t in enumerate(inc_turns):
                lkey = lane_keys[key]
                reused = (lkey in seen_external_lanes) or (t_idx > 0)
                seen_external_lanes.add(lkey)
                aid = _actor_id_for_turn(key, ps, t)
                tel, wints = _turns_to_telemetry(ps.ref.harness, [t], aid, coverage_gaps)
                has_review = bool(_REVIEW_CUE_RE.search(t.user_text or ""))
                if ps.ref.role_hint:
                    role = ps.ref.role_hint
                elif reused and has_review:
                    role = "reviewer"
                elif reused:
                    role = "other"
                else:
                    role = "roundtable_designer"
                if role not in schema.ROLES:
                    role = "other"
                non_root_units.append(
                    {
                        "actor_id": aid,
                        "lane_key": lkey,
                        "harness": ps.ref.harness,
                        "provenance": prov,
                        "parent_actor_id": parent_aid,
                        "role": role,
                        "start_ts": t.start_ts,
                        "end_ts": t.end_ts,
                        "duration_s": _duration_seconds(t.start_ts, t.end_ts),
                        "telemetry": tel,
                        "wait_intervals": wints,
                        "is_reused_turn": reused,
                        "has_review_cue": has_review,
                    }
                )

    # P1-18: Root's direct native children ARE peer units (can form parallel fanout!);
    # ONLY children whose parent is a non-root actor are nested_child_units!
    peer_units = [
        u
        for u in non_root_units
        if not (
            u["provenance"] == "native_child"
            and u["parent_actor_id"] is not None
            and actor_map.get(u["parent_actor_id"], {}).get("lane_key") != root_lane_key
        )
    ]
    nested_child_units = [
        u
        for u in non_root_units
        if u["provenance"] == "native_child"
        and u["parent_actor_id"] is not None
        and actor_map.get(u["parent_actor_id"], {}).get("lane_key") != root_lane_key
    ]

    peer_units.sort(key=lambda u: (u["start_ts"], u["end_ts"], u["actor_id"]))

    # P1-18: Cluster peer_units strictly on TRUE interval overlap (ZERO 60s merge tolerance!)
    waves: list[dict[str, Any]] = []
    for u in peer_units:
        if u["provenance"] == "swarm_member":
            group = "swarm"
        elif u["provenance"] == "native_child":
            group = "root_child"
        else:
            group = "ext"
        placed = False
        if waves:
            last = waves[-1]
            # Strictly overlapping intervals (or simultaneous start), same group, not same lane reused
            overlaps_wave = (u["start_ts"] < last["end_ts"]) or (u["start_ts"] == last["start_ts"])
            if last["group"] == group and overlaps_wave:
                if not any(x["lane_key"] == u["lane_key"] for x in last["units"]):
                    last["units"].append(u)
                    if u["end_ts"] > last["end_ts"]:
                        last["end_ts"] = u["end_ts"]
                    placed = True
        if not placed:
            waves.append(
                {
                    "group": group,
                    "start_ts": u["start_ts"],
                    "end_ts": u["end_ts"],
                    "units": [u],
                }
            )

    # P2-06: Attach each nested child to its OWN parent's span with MAXIMUM interval overlap!
    # Never apply +60s premature tolerance before checking true overlap, and NEVER fall back across parents!
    for cu in nested_child_units:
        parent_lane = actor_map[cu["parent_actor_id"]]["lane_key"]
        best_wave: dict[str, Any] | None = None
        best_overlap_s = -1.0
        for w in waves:
            for wu in w["units"]:
                if wu["lane_key"] != parent_lane:
                    continue
                ov_start = max(cu["start_ts"], wu["start_ts"])
                ov_end = min(cu["end_ts"], wu["end_ts"])
                ov_s = (ov_end - ov_start).total_seconds()
                if ov_s > 0 and ov_s > best_overlap_s:
                    best_overlap_s = ov_s
                    best_wave = w
        if best_wave is None:
            # Last resort: nearest span of THAT SAME parent only (never another actor's phase!)
            best_dist = float("inf")
            for w in waves:
                for wu in w["units"]:
                    if wu["lane_key"] != parent_lane:
                        continue
                    dist = min(
                        abs((cu["start_ts"] - wu["end_ts"]).total_seconds()),
                        abs((wu["start_ts"] - cu["end_ts"]).total_seconds()),
                    )
                    if dist < best_dist:
                        best_dist = dist
                        best_wave = w
        if best_wave is not None:
            best_wave["units"].append(cu)
            if cu["end_ts"] > best_wave["end_ts"]:
                best_wave["end_ts"] = cu["end_ts"]
            if cu["start_ts"] < best_wave["start_ts"]:
                best_wave["start_ts"] = cu["start_ts"]
        else:
            waves.append(
                {
                    "group": "child",
                    "start_ts": cu["start_ts"],
                    "end_ts": cu["end_ts"],
                    "units": [cu],
                }
            )

    # Build Coordinator active bursts (P1-16, P1-17, Dogfood #4):
    # - For agy (has steps): split on swarm_wait / long human_wait / >5m idle gaps
    # - For non-agy multi-turn sessions: keep each turn as its own active burst (never merge across 2000s idle gaps!)
    root_bursts: list[ParsedTurn] = []
    for rt in root_turns:
        if rt.steps:
            sb = _split_steps_into_active_bursts(
                rt.steps, idle_gap_s=ROOT_BURST_IDLE_GAP_S, split_on_agent_wait=True
            )
            for bi, bsteps in enumerate(sb):
                root_bursts.append(_aggregate_steps_to_turn(rt, bsteps, turn_idx_override=len(root_bursts)))
        else:
            root_bursts.append(rt)

    # Track ALL wait intervals per actor (for active_compute_s & human_wait_s union!)
    span_waits_by_actor: dict[str, list[WaitInterval]] = {}
    all_human_wait_intervals: list[tuple[datetime, datetime]] = []
    for rt in root_turns:
        for wi in rt.wait_intervals:
            if wi.kind == "human_wait":
                all_human_wait_intervals.append((wi.start_ts, wi.end_ts))

    phases: list[dict[str, Any]] = []
    spans: list[dict[str, Any]] = []
    span_seq = 0

    def _next_span_id(prefix: str = "sp") -> str:
        nonlocal span_seq
        span_seq += 1
        return f"{prefix}_{span_seq}"

    def _emit_root_burst_span(bt: ParsedTurn, phase_id: str, is_crit: bool = False) -> str:
        aid = _actor_id_for_turn(root_parsed.ref.key, root_parsed, bt)
        tel, wints = _turns_to_telemetry(root_parsed.ref.harness, [bt], aid, coverage_gaps)
        span_waits_by_actor.setdefault(aid, []).extend(wints)
        for wi in wints:
            if wi.kind == "human_wait":
                all_human_wait_intervals.append((wi.start_ts, wi.end_ts))
        sp_id = _next_span_id("sp_root")
        spans.append(
            {
                "span_id": sp_id,
                "actor_id": aid,
                "phase_id": phase_id,
                "role": "coordinator",
                "started_at": _fmt_iso(bt.start_ts),
                "ended_at": _fmt_iso(bt.end_ts),
                "duration_s": _duration_seconds(bt.start_ts, bt.end_ts),
                "is_critical": is_crit,
                "is_straggler": False,
                "telemetry": tel,
                "eval": None,
            }
        )
        return sp_id

    if not waves:
        # Single-agent run: emit 1 phase (or per-burst phases if multi-turn with large gaps so active_compute_s excludes idle!)
        if len(root_bursts) == 1:
            pid = "p1"
            bt = root_bursts[0]
            sp_id = _emit_root_burst_span(bt, pid, is_crit=True)
            phases.append(
                {
                    "id": pid,
                    "index": 1,
                    "label": "Main execution",
                    "category": "build",
                    "topology": "serial",
                    "started_at": _fmt_iso(bt.start_ts),
                    "ended_at": _fmt_iso(bt.end_ts),
                    "duration_s": _duration_seconds(bt.start_ts, bt.end_ts),
                    "span_ids": [sp_id],
                    "rework_from_phase": None,
                }
            )
        else:
            for idx_b, bt in enumerate(root_bursts):
                pid = f"p{idx_b + 1}"
                sp_id = _emit_root_burst_span(bt, pid, is_crit=True)
                phases.append(
                    {
                        "id": pid,
                        "index": idx_b + 1,
                        "label": f"Turn {idx_b + 1}",
                        "category": "build",
                        "topology": "serial",
                        "started_at": _fmt_iso(bt.start_ts),
                        "ended_at": _fmt_iso(bt.end_ts),
                        "duration_s": _duration_seconds(bt.start_ts, bt.end_ts),
                        "span_ids": [sp_id],
                        "rework_from_phase": None,
                    }
                )
    else:
        waves.sort(key=lambda w: (w["start_ts"], w["end_ts"]))
        first_wave_start = waves[0]["start_ts"]
        last_wave_end = max(w["end_ts"] for w in waves)

        # Partition root_bursts cleanly without stretching across waves (P1-16)!
        # If a single root burst spans across wave boundaries (e.g. agy steps without swarm_wait),
        # slice its steps at wave boundaries; if bursts are already split by swarm_wait, assign cleanly!
        prep_bursts: list[ParsedTurn] = []
        mid_bursts_by_wave: dict[int, list[ParsedTurn]] = {i: [] for i in range(len(waves))}
        ship_bursts: list[ParsedTurn] = []

        for bt in root_bursts:
            spans_multiple = bt.steps and (
                (bt.start_ts < first_wave_start < bt.end_ts)
                or (bt.start_ts < last_wave_end < bt.end_ts)
                or sum(1 for w in waves if _intervals_overlap(bt.start_ts, bt.end_ts, w["start_ts"], w["end_ts"])) > 1
            )
            if spans_multiple:
                # Slice steps cleanly across [prep, wave_i, ship] without stretching any phase!
                p_st = [st for st in bt.steps if st.ts < first_wave_start]
                if p_st:
                    prep_bursts.append(_aggregate_steps_to_turn(bt, p_st))
                for wi_idx, w in enumerate(waves):
                    s_from = w["start_ts"]
                    s_to = waves[wi_idx + 1]["start_ts"] if wi_idx + 1 < len(waves) else last_wave_end
                    if s_to > s_from:
                        m_st = [st for st in bt.steps if s_from <= st.ts < s_to]
                        if m_st:
                            mid_bursts_by_wave[wi_idx].append(_aggregate_steps_to_turn(bt, m_st))
                sh_st = [st for st in bt.steps if st.ts >= last_wave_end]
                if sh_st:
                    ship_bursts.append(_aggregate_steps_to_turn(bt, sh_st))
            else:
                if bt.end_ts <= first_wave_start or (bt.start_ts < first_wave_start and bt.end_ts < last_wave_end):
                    prep_bursts.append(bt)
                elif bt.start_ts >= last_wave_end:
                    ship_bursts.append(bt)
                else:
                    # Assign to the wave with greatest overlap (or earliest wave starting <= bt.start_ts)
                    best_wi = 0
                    best_ov = -1.0
                    for wi_idx, w in enumerate(waves):
                        ov = (min(bt.end_ts, w["end_ts"]) - max(bt.start_ts, w["start_ts"])).total_seconds()
                        if ov > best_ov:
                            best_ov = ov
                            best_wi = wi_idx
                    mid_bursts_by_wave[best_wi].append(bt)

        # Prep phase
        if prep_bursts:
            pid = f"p{len(phases) + 1}"
            p_span_ids = [_emit_root_burst_span(bt, pid, is_crit=False) for bt in prep_bursts]
            ps_start = min(bt.start_ts for bt in prep_bursts)
            ps_end = max(bt.end_ts for bt in prep_bursts)
            phases.append(
                {
                    "id": pid,
                    "index": len(phases) + 1,
                    "label": "Prep & dispatch",
                    "category": "prep",
                    "topology": "serial",
                    "started_at": _fmt_iso(ps_start),
                    "ended_at": _fmt_iso(ps_end),
                    "duration_s": _duration_seconds(ps_start, ps_end),
                    "span_ids": p_span_ids,
                    "rework_from_phase": None,
                }
            )

        # Track prior swarm & review phases for Dogfood #1 rework detection
        seen_swarm_lanes: set[str] = set()
        last_review_phase_id: str | None = None

        for w_idx, w in enumerate(waves):
            pid = f"p{len(phases) + 1}"
            units = w["units"]
            peer_count = sum(
                1
                for u in units
                if not (
                    u["provenance"] == "native_child"
                    and u["parent_actor_id"] is not None
                    and actor_map.get(u["parent_actor_id"], {}).get("lane_key") != root_lane_key
                )
            )
            rework_from: str | None = None
            if w["group"] == "swarm":
                w_lanes = {u["lane_key"] for u in units if u["provenance"] == "swarm_member"}
                if last_review_phase_id is not None and (w_lanes & seen_swarm_lanes):
                    cat = "build"
                    topo = "rework"
                    label = f"Swarm rework ({peer_count})"
                    rework_from = last_review_phase_id
                else:
                    cat = "build"
                    topo = "swarm"
                    label = f"Swarm execution ({peer_count})"
                seen_swarm_lanes.update(w_lanes)
            elif peer_count >= 2:
                cat = "think" if w["group"] == "ext" else "build"
                topo = "fanout"
                label = f"Parallel fanout ({peer_count})"
            elif any(u["is_reused_turn"] and u["has_review_cue"] for u in units):
                cat = "review"
                topo = "review"
                label = "Review"
                last_review_phase_id = pid
            elif any(u["has_review_cue"] for u in units):
                cat = "review"
                topo = "review"
                label = "Review"
                last_review_phase_id = pid
            else:
                cat = "build"
                topo = "serial"
                label = "Delegated execution"

            wave_span_ids: list[str] = []
            ph_starts = [w["start_ts"]]
            ph_ends = [w["end_ts"]]

            for bt in mid_bursts_by_wave.get(w_idx, []):
                wave_span_ids.append(_emit_root_burst_span(bt, pid, is_crit=False))
                ph_starts.append(bt.start_ts)
                ph_ends.append(bt.end_ts)

            for u in units:
                sp_id = _next_span_id("sp")
                role = u["role"]
                if topo == "review" and u["provenance"] != "native_child":
                    role = "reviewer"
                span_waits_by_actor.setdefault(u["actor_id"], []).extend(u["wait_intervals"])
                for wi in u["wait_intervals"]:
                    if wi.kind == "human_wait":
                        all_human_wait_intervals.append((wi.start_ts, wi.end_ts))
                spans.append(
                    {
                        "span_id": sp_id,
                        "actor_id": u["actor_id"],
                        "phase_id": pid,
                        "role": role,
                        "started_at": _fmt_iso(u["start_ts"]),
                        "ended_at": _fmt_iso(u["end_ts"]),
                        "duration_s": u["duration_s"],
                        "is_critical": False,
                        "is_straggler": False,
                        "telemetry": u["telemetry"],
                        "eval": None,
                    }
                )
                wave_span_ids.append(sp_id)

            ph_start = min(ph_starts)
            ph_end = max(ph_ends)
            phases.append(
                {
                    "id": pid,
                    "index": len(phases) + 1,
                    "label": label,
                    "category": cat,
                    "topology": topo,
                    "started_at": _fmt_iso(ph_start),
                    "ended_at": _fmt_iso(ph_end),
                    "duration_s": _duration_seconds(ph_start, ph_end),
                    "span_ids": wave_span_ids,
                    "rework_from_phase": rework_from,
                }
            )

        # Ship phase
        if ship_bursts:
            pid = f"p{len(phases) + 1}"
            sh_span_ids = [_emit_root_burst_span(bt, pid, is_crit=False) for bt in ship_bursts]
            ss_start = min(bt.start_ts for bt in ship_bursts)
            ss_end = max(bt.end_ts for bt in ship_bursts)
            phases.append(
                {
                    "id": pid,
                    "index": len(phases) + 1,
                    "label": "Wrap-up & delivery",
                    "category": "ship",
                    "topology": "serial",
                    "started_at": _fmt_iso(ss_start),
                    "ended_at": _fmt_iso(ss_end),
                    "duration_s": _duration_seconds(ss_start, ss_end),
                    "span_ids": sh_span_ids,
                    "rework_from_phase": None,
                }
            )

    # Edges between phases (including rework edges!)
    edges: list[dict[str, Any]] = []
    for i in range(len(phases) - 1):
        p_from = phases[i]
        p_to = phases[i + 1]
        if p_to.get("rework_from_phase") == p_from["id"] or p_to["topology"] == "rework":
            ekind = "rework"
        elif p_to["topology"] in ("fanout", "swarm"):
            ekind = "fan_out"
        elif p_from["topology"] in ("fanout", "swarm", "rework"):
            ekind = "fan_in"
        else:
            ekind = "sequence"
        edges.append(
            {
                "from_phase": p_from["id"],
                "to_phase": p_to["id"],
                "kind": ekind,
                "label": "",
            }
        )

    # Critical path (P1-18: blocking latest-finishing span!) & strict stragglers (P1-19: ZERO ties!)
    span_by_id = {s["span_id"]: s for s in spans}
    critical_path: list[str] = []
    stragglers: list[dict[str, Any]] = []

    for ph in phases:
        ph_spans = [span_by_id[sid] for sid in ph["span_ids"] if sid in span_by_id]
        if not ph_spans:
            continue
        non_root_peers = [
            s
            for s in ph_spans
            if actor_map[s["actor_id"]]["lane_key"] != root_lane_key
            and not (
                actor_map[s["actor_id"]]["provenance"] == "native_child"
                and actor_map[s["actor_id"]].get("parent_actor_id")
                and actor_map.get(actor_map[s["actor_id"]]["parent_actor_id"], {}).get("lane_key") != root_lane_key
            )
        ]
        crit_pool = non_root_peers or ph_spans
        # P1-18: Blocking span = latest ended_at (tie-break by longest duration_s)!
        blocking = max(
            crit_pool,
            key=lambda s: (
                _parse_ts(s["ended_at"]) or datetime(1970, 1, 1, tzinfo=timezone.utc),
                float(s["duration_s"]),
            ),
        )
        blocking["is_critical"] = True
        critical_path.append(blocking["span_id"])

        # P1-19: Straggler ONLY when max_s > median_s AND tail_over_median_s >= 1 (zero stragglers on ties!)
        if ph["topology"] in ("fanout", "swarm", "rework") and len(non_root_peers) >= 2:
            durs = sorted(float(s["duration_s"]) for s in non_root_peers)
            max_s = durs[-1]
            min_s = durs[0]
            med_s = float(statistics.median(durs))
            tail_raw = max_s - med_s
            if tail_raw >= 1.0:
                longest_candidates = [s for s in non_root_peers if float(s["duration_s"]) == max_s]
                # Require unique strictly slowest (not a top tie where everyone tied)
                if len(longest_candidates) == 1:
                    slowest = longest_candidates[0]
                    slowest["is_straggler"] = True
                    tail_val = int(round(tail_raw)) if abs(tail_raw - round(tail_raw)) < 1e-6 else round(tail_raw, 3)
                    max_val = int(round(max_s)) if abs(max_s - round(max_s)) < 1e-6 else round(max_s, 3)
                    med_val = int(round(med_s)) if abs(med_s - round(med_s)) < 1e-6 else round(med_s, 3)
                    min_val = int(round(min_s)) if abs(min_s - round(min_s)) < 1e-6 else round(min_s, 3)
                    stragglers.append(
                        {
                            "phase_id": ph["id"],
                            "slowest_actor_id": slowest["actor_id"],
                            "canonical_key": actor_map[slowest["actor_id"]]["canonical_key"],
                            "max_s": max_val,
                            "median_s": med_val,
                            "min_s": min_val,
                            "tail_over_median_s": tail_val,
                        }
                    )

    # Global wall clock, per-actor merged active_compute_s minus wait intervals (P1-16, P1-17, P2-17)
    all_starts = [_parse_ts(s["started_at"]) for s in spans]
    all_ends = [_parse_ts(s["ended_at"]) for s in spans]
    valid_starts = [d for d in all_starts if d is not None]
    valid_ends = [d for d in all_ends if d is not None]
    run_start = min(valid_starts) if valid_starts else window_start
    run_end = max(valid_ends) if valid_ends else window_end
    if run_end < run_start:
        run_end = run_start

    wall_s = _duration_seconds(run_start, run_end)

    # P1-16 & P1-17: Per-actor merged active intervals MINUS known wait intervals!
    active_by_lane: dict[str, list[tuple[datetime, datetime]]] = {}
    waits_by_lane: dict[str, list[tuple[datetime, datetime]]] = {}
    for s in spans:
        st = _parse_ts(s["started_at"])
        en = _parse_ts(s["ended_at"])
        lk = actor_map[s["actor_id"]]["lane_key"]
        if st is not None and en is not None and en > st:
            active_by_lane.setdefault(lk, []).append((st, en))
    for aid, wlist in span_waits_by_actor.items():
        lk = actor_map[aid]["lane_key"]
        for wi in wlist:
            if wi.kind in ("human_wait", "agent_wait") and wi.end_ts > wi.start_ts:
                waits_by_lane.setdefault(lk, []).append((wi.start_ts, wi.end_ts))

    active_compute_float = 0.0
    for lk, act_ints in active_by_lane.items():
        net = _subtract_intervals(act_ints, waits_by_lane.get(lk, []))
        active_compute_float += _sum_intervals_s(net)

    active_compute_s: int | float = (
        int(round(active_compute_float))
        if abs(active_compute_float - round(active_compute_float)) < 1e-3
        else round(active_compute_float, 3)
    )
    parallel_speedup = round(active_compute_float / float(wall_s), 2) if float(wall_s) > 0 else 1.0

    # P1-17: human_wait_s = strictly interval UNION of evidenced human_wait intervals (NEVER unlabeled gaps!)
    human_wait_float = _sum_intervals_s(all_human_wait_intervals)
    human_wait_s: int | float = (
        int(round(human_wait_float))
        if abs(human_wait_float - round(human_wait_float)) < 1e-3
        else round(human_wait_float, 3)
    )

    timing = {
        "started_at": _fmt_iso(run_start),
        "ended_at": _fmt_iso(run_end),
        "wall_s": wall_s,
        "active_compute_s": active_compute_s,
        "parallel_speedup": parallel_speedup,
        "human_wait_s": human_wait_s,
        "critical_path": critical_path,
        "stragglers": stragglers,
    }

    return (
        actors,
        actor_map,
        phases,
        edges,
        spans,
        timing,
        included_turns_by_key,
        root_lane_key,
    )


def _build_shape_signature(
    phases: Sequence[dict[str, Any]],
    actor_map: Mapping[str, dict[str, Any]],
    spans: Sequence[dict[str, Any]],
    root_lane_key: str,
) -> str:
    span_by_id = {s["span_id"]: s for s in spans}
    parts: list[str] = []
    for ph in phases:
        topo = ph["topology"]
        cat = ph["category"]
        ph_spans = [span_by_id[sid] for sid in ph["span_ids"] if sid in span_by_id]
        peer_n = sum(
            1
            for s in ph_spans
            if actor_map[s["actor_id"]]["lane_key"] != root_lane_key
            and not (
                actor_map[s["actor_id"]]["provenance"] == "native_child"
                and actor_map[s["actor_id"]].get("parent_actor_id")
                and actor_map.get(actor_map[s["actor_id"]]["parent_actor_id"], {}).get("lane_key") != root_lane_key
            )
        )
        if topo == "fanout":
            parts.append(f"fanout({cat},{peer_n or len(ph_spans)})")
        elif topo == "swarm":
            parts.append(f"swarm({cat}={peer_n or len(ph_spans)})")
        elif topo == "review":
            parts.append("review")
        elif topo == "rework":
            parts.append(f"rework({peer_n or len(ph_spans)})")
        else:
            parts.append(cat)
    return " => ".join(parts) if parts else "serial"


def _compute_deterministic_run_id(
    root_ref: SessionRef,
    root_turns: Sequence[ParsedTurn],
    episode_step_range: list[int] | None,
    root_start_dt: datetime,
    root_end_dt: datetime,
) -> str:
    """Build collision-free deterministic run_id (P1-06, P0-01 safe regex)."""
    local_start = root_start_dt.astimezone()
    ts_prefix = local_start.strftime("%Y%m%d-%H%M%S")
    short8 = re.sub(r"[^A-Za-z0-9]", "", root_ref.session_id)[:8] or "run"
    bounds_payload = json.dumps(
        {
            "harness": root_ref.harness,
            "session_id": root_ref.session_id,
            "step_range": episode_step_range,
            "turn_indices": [t.turn_idx for t in root_turns],
            "root_start": _fmt_iso(root_start_dt, local_tz=False),
            "root_end": _fmt_iso(root_end_dt, local_tz=False),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    scope6 = hashlib.sha256(bounds_payload.encode("utf-8")).hexdigest()[:6]
    return f"{ts_prefix}-{short8}-{scope6}"


# ---------------------------------------------------------------------------
# Public Entrypoint: collect_run(...)
# ---------------------------------------------------------------------------


def collect_run(
    pane: str | None = None,
    session: str | None = None,
    episode: str = "last",
    since: str | None = None,
    until: str | None = None,
    repos: Sequence[str] | None = None,
    include: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Deterministically collect an ``aipane.postmortem.run.v1`` document."""
    eff_env = _build_effective_env(env)
    roots = resolve_cli_roots(eff_env)
    coverage_gaps: list[dict[str, Any]] = []

    since_dt = _parse_ts(since) if since else None
    if since and since_dt is None:
        raise CollectionError(f"Unparseable --since timestamp: {since!r}")
    until_dt = _parse_ts(until) if until else None
    if until and until_dt is None:
        raise CollectionError(f"Unparseable --until timestamp: {until!r}")
    # P1-11: Reject reversed --since > --until immediately (exit 1)!
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise CollectionError(
            f"Reversed time window: --since ({since}) is later than --until ({until})."
        )

    if not shutil.which("aipane-sessions", path=eff_env.get("PATH")):
        coverage_gaps.append(
            _make_gap(
                "no_aipane_sessions_on_path",
                None,
                "aipane-sessions not found on PATH; using pure-Python log discovery",
            )
        )

    # ---------------- Stage 0: Root Anchor & Episode Windowing ----------------
    root_ref, pane_extra_seeds = _resolve_root_session(
        pane=pane,
        session=session,
        since_dt=since_dt,
        until_dt=until_dt,
        roots=roots,
        eff_env=eff_env,
        coverage_gaps=coverage_gaps,
    )
    root_parsed = parse_session(root_ref, roots, eff_env)
    root_turns, window_start, window_end, episode_step_range = _select_root_episode(
        root_parsed, episode, since_dt, until_dt
    )

    participants: dict[tuple[str, str], ParsedSession] = {root_ref.key: root_parsed}
    ordered_keys: list[tuple[str, str]] = [root_ref.key]
    visited_phys_paths: set[Path] = set()
    if root_ref.canonical_primary_path is not None:
        visited_phys_paths.add(root_ref.canonical_primary_path)

    _PROV_PRIORITY = {
        "root": 100,
        "swarm_member": 90,
        "native_child": 80,
        "live_sibling": 60,
        "manual": 55,
        "explicit_ref": 50,
        "brief_backlink": 40,
        "time_cwd_candidate": 10,
    }

    def _register(sref: SessionRef, parsed_obj: ParsedSession | None = None) -> tuple[ParsedSession, bool]:
        if sref.key in participants:
            existing = participants[sref.key]
            if _PROV_PRIORITY.get(sref.provenance, 0) > _PROV_PRIORITY.get(existing.ref.provenance, 0):
                existing.ref.provenance = sref.provenance
                if sref.parent_key:
                    existing.ref.parent_key = sref.parent_key
                if sref.role_hint:
                    existing.ref.role_hint = sref.role_hint
            if sref.pane_id and not existing.ref.pane_id:
                existing.ref.pane_id = sref.pane_id
            if sref.label_hint and not existing.ref.label_hint:
                existing.ref.label_hint = sref.label_hint
            if sref.matched_turn_indices:
                existing.ref.matched_turn_indices.update(sref.matched_turn_indices)
            return existing, False
        cpath = sref.canonical_primary_path
        if cpath is not None and cpath in visited_phys_paths:
            # Physical log already registered under another key (prevents cycle / Kimi duplicates!)
            for existing in participants.values():
                if existing.ref.canonical_primary_path == cpath:
                    return existing, False
        ps = parsed_obj if parsed_obj is not None else parse_session(sref, roots, eff_env)
        participants[sref.key] = ps
        ordered_keys.append(sref.key)
        if cpath is not None:
            visited_phys_paths.add(cpath)
        return ps, True

    # ---------------- Stage 1: Root Native Children + Live Siblings + Initial Seeds ----------------
    root_direct_children, _root_board_evs = _discover_native_children(
        root_parsed,
        roots,
        window_start,
        window_end,
        eff_env,
        step_range=episode_step_range,
    )
    for cref in root_direct_children:
        _register(cref)

    live_siblings = _discover_live_siblings(root_ref, roots, window_start, window_end, eff_env)
    for sref in live_siblings:
        _register(sref)
    for sref in pane_extra_seeds:
        _register(sref)

    # ---------------- Stage 2: Tier-2 Evidence-Graph Back-Linking ----------------
    explicit_refs, brief_needles, cross_brain_refs = _extract_tier2_anchors(
        root_parsed, root_turns, roots
    )

    # Anchor A: explicit <harness>:<id> refs (strictly from dispatch_blobs!)
    for eref_str in explicit_refs:
        matches = _find_session_by_ref(eref_str, roots, allow_prefix=True)
        if len(matches) == 1 and matches[0].key not in participants:
            cand = matches[0]
            cp = parse_session(cand, roots, eff_env)
            if any(
                _intervals_overlap(
                    t.start_ts,
                    t.end_ts,
                    window_start - timedelta(seconds=60),
                    window_end + timedelta(seconds=60),
                )
                for t in cp.turns
            ):
                cand.provenance = "explicit_ref"
                _register(cand, cp)

    # Anchor D: cross-session artifact redirect
    for other_sid, _marker in cross_brain_refs:
        if ("agy", other_sid) in participants:
            continue
        matches = _find_session_by_ref(f"agy:{other_sid}", roots, allow_prefix=False)
        if len(matches) != 1:
            continue
        cand = matches[0]
        cp = parse_session(cand, roots, eff_env)
        wrote_in_window = False
        for t in cp.turns:
            if not _intervals_overlap(
                t.start_ts,
                t.end_ts,
                window_start - timedelta(seconds=60),
                window_end + timedelta(seconds=60),
            ):
                continue
            if any(other_sid in wp for wp in t.written_paths) or (
                t.user_text and any(n in t.user_text for n in brief_needles if len(n) >= 8)
            ):
                wrote_in_window = True
                break
        if wrote_in_window:
            cand.provenance = "explicit_ref"
            _register(cand, cp)

    # Manual --include seeds
    for inc_str in include or ():
        matches = _find_session_by_ref(inc_str, roots, allow_prefix=True)
        if not matches:
            coverage_gaps.append(
                _make_gap(
                    "include_target_not_found",
                    None,
                    f"Requested --include ref '{inc_str}' not found in configured CLI roots",
                )
            )
            continue
        if len(matches) > 1:
            raise AmbiguousTargetError(
                [f"{m.harness}:{m.session_id}" for m in matches],
                f"--include reference '{inc_str}' is ambiguous",
            )
        cand = matches[0]
        if cand.key not in participants:
            cand.provenance = "manual"
            _register(cand)

    # Anchor B: time-pruned shared brief / root UUID fixed-string back-linking
    backlinked = _search_brief_backlinks(
        brief_needles,
        set(participants.keys()),
        roots,
        window_start,
        window_end,
        eff_env,
    )
    for bref in backlinked:
        _register(bref)

    # ---------------- P1-15: Deduplicated BFS Native-Child Traversal ----------------
    # Traverse native children from ALL confirmed participants (root already expanded above;
    # now expand Swarm members + native children + live siblings + Tier-2 + --include).
    bfs_expanded: set[tuple[str, str]] = {root_ref.key}
    bfs_queue: list[tuple[tuple[str, str], list[int] | None]] = [
        (k, None) for k in ordered_keys if k != root_ref.key
    ]
    q_idx = 0
    while q_idx < len(bfs_queue):
        cur_key, cur_step_range = bfs_queue[q_idx]
        q_idx += 1
        if cur_key in bfs_expanded:
            continue
        bfs_expanded.add(cur_key)
        cur_ps = participants[cur_key]
        found_children, _board_evs = _discover_native_children(
            cur_ps,
            roots,
            window_start,
            window_end,
            eff_env,
            step_range=cur_step_range,
        )
        for ch_ref in found_children:
            _ch_ps, is_new = _register(ch_ref)
            if is_new and ch_ref.key not in bfs_expanded:
                bfs_queue.append((ch_ref.key, None))

    # Reconcile native parent links (including Pi full-path parentSession -> P2-12!)
    pi_path_to_key: dict[Path, tuple[str, str]] = {}
    for k, ps in participants.items():
        if ps.ref.harness == "pi" and ps.ref.canonical_primary_path is not None:
            pi_path_to_key[ps.ref.canonical_primary_path] = k

    for key, ps in participants.items():
        if key == root_ref.key or ps.ref.provenance == "swarm_member":
            continue
        resolved_parent_key: tuple[str, str] | None = None
        if ps.ref.harness == "pi" and ps.parent_session_path:
            c_pp = _canonical_path(_expand_env_path(ps.parent_session_path, roots.home))
            if c_pp in pi_path_to_key and pi_path_to_key[c_pp] != key:
                resolved_parent_key = pi_path_to_key[c_pp]
        if resolved_parent_key is None and ps.parent_session_id:
            pkey = (ps.ref.harness, ps.parent_session_id)
            if pkey in participants and pkey != key:
                resolved_parent_key = pkey
        if resolved_parent_key is not None:
            ps.ref.parent_key = resolved_parent_key
            ps.ref.provenance = "native_child"
            ps.ref.role_hint = "subagent"

    # Anchor C: optional receipt JSON enrichment AFTER parent reconciliation (P2-08)
    receipt_hints = _load_optional_receipt_hints(root_parsed, root_turns, roots)
    _apply_receipt_hints(participants, receipt_hints, roots)

    # ---------------- Stage 3: Build Actors, Spans, Topology, Timing ----------------
    (
        actors,
        actor_map,
        phases,
        edges,
        spans,
        timing,
        included_turns_by_key,
        root_lane_key,
    ) = _build_actors_phases_and_spans(
        root_parsed,
        root_turns,
        participants,
        ordered_keys,
        window_start,
        window_end,
        brief_needles,
        coverage_gaps,
    )

    # ---------------- Stage 4: Git, Candidates, Coverage Gaps, Sanitization ----------------
    repos_out, repo_roots = _collect_git_repos(
        repos,
        participants,
        included_turns_by_key,
        window_start,
        window_end,
        roots,
        eff_env,
        coverage_gaps,
    )

    candidates = _collect_unlinked_candidates(
        set(participants.keys()),
        repo_roots,
        roots,
        window_start,
        window_end,
        eff_env,
    )

    dedup_gaps: list[dict[str, Any]] = []
    seen_gap_keys: set[tuple[str, str | None, str]] = set()
    for g in coverage_gaps:
        gk = (str(g.get("code") or ""), g.get("actor_id"), str(g.get("impact") or ""))
        if gk not in seen_gap_keys:
            seen_gap_keys.add(gk)
            dedup_gaps.append(g)

    # P1-18: Exact sweep-line fanout_width_max!
    fanout_width_max = _compute_sweep_line_max_width(spans, actor_map, root_lane_key)
    review_fix_cycles = sum(1 for e in edges if e["kind"] == "rework")

    # Count distinct external/swarm/subagent lanes (so cross-model splitting doesn't inflate pane counts!)
    external_lanes = {
        a["lane_key"]
        for a in actors
        if a["provenance"] in ("brief_backlink", "live_sibling", "explicit_ref", "manual")
    }
    swarm_lanes = {a["lane_key"] for a in actors if a["provenance"] == "swarm_member"}
    subagent_lanes = {a["lane_key"] for a in actors if a["provenance"] == "native_child"}

    # P1-06: Deterministic, collision-free run_id from root episode bounds ONLY
    root_start_dt = min(t.start_ts for t in root_turns)
    root_end_dt = max(t.end_ts for t in root_turns)
    run_id = _compute_deterministic_run_id(
        root_ref, root_turns, episode_step_range, root_start_dt, root_end_dt
    )

    # P1-12: Derive root_session title, model, effort, outcome strictly from selected root_turns!
    home_str = str(roots.home)
    ep_model = next((t.model for t in reversed(root_turns) if t.model), root_parsed.model)
    ep_effort = next((t.effort for t in reversed(root_turns) if t.effort), root_parsed.effort)
    ep_title = next(
        (_clean_title_from_prompt(t.user_text, home_str) for t in root_turns if t.user_text.strip()),
        "",
    )
    short_sid = re.sub(r"[^A-Za-z0-9]", "", root_ref.session_id)[:8] or "run"
    title = ep_title or (root_parsed.title or f"{root_ref.harness}:{short_sid}")
    title = _sanitize_text(title, home_dir=home_str)

    has_commits = any(r.get("commits") for r in repos_out)
    task_kind = "feature_design_and_ship" if has_commits else "other"
    last_rt = root_turns[-1]
    if last_rt.aborted:
        outcome = "aborted"
    elif last_rt.ended_with_error:
        outcome = "failed"
    else:
        outcome = "completed"

    root_ckey = schema.canonical_model_key(root_ref.harness, ep_model, ep_effort)
    run_doc: dict[str, Any] = {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": _fmt_iso(_utc_now()),
        "title": title,
        "task_kind": task_kind,
        "outcome": outcome,
        "root_session": {
            "harness": root_ref.harness,
            "session_id": root_ref.session_id,
            "model": ep_model,
            "effort": ep_effort,
            "canonical_key": root_ckey,
            "pane_id": root_ref.pane_id,
            "episode_step_range": episode_step_range,
        },
        "repos": repos_out,
        "timing": timing,
        "topology": {
            "shape_signature": _build_shape_signature(phases, actor_map, spans, root_lane_key),
            "fanout_width_max": fanout_width_max,
            "review_fix_cycles": review_fix_cycles,
            "external_panes": len(external_lanes),
            "swarm_workers": len(swarm_lanes),
            "nested_subagents": len(subagent_lanes),
            "phases": phases,
            "edges": edges,
            "crystallization": {
                "reusability_tier": "one_off",
                "hard_constraints": [],
                "soft_guardrails": [],
                "overridden_defaults": [],
                "suggestion": "",
            },
        },
        "actors": actors,
        "spans": spans,
        "decisions": [],
        "friction": [],
        "takeaways": [],
        "candidates": candidates,
        "coverage_gaps": dedup_gaps,
    }

    # P1-02: Sanitize secrets AND redact $HOME (+ resolved symlink home) across entire output!
    sanitized = _sanitize_obj(run_doc, home_dir=str(roots.home))
    resolved_home = str(_canonical_path(roots.home))
    if resolved_home and resolved_home != str(roots.home):
        sanitized = _sanitize_obj(sanitized, home_dir=resolved_home)
    return sanitized


# ---------------------------------------------------------------------------
# Standalone CLI Entrypoint
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect deterministic multi-agent telemetry into aipane.postmortem.run.v1 JSON."
    )
    parser.add_argument("--pane", "--panes", dest="pane", default=None, help="tmux pane specifier (e.g. %%10 or .)")
    parser.add_argument("--session", "--root", dest="session", default=None, help="Root session (<harness>:<id> or <id>)")
    parser.add_argument("--episode", default="last", help="Episode selection: last | all | <s0>:<s1>")
    parser.add_argument("--since", default=None, help="Hard start ISO timestamp override")
    parser.add_argument("--until", default=None, help="Hard end ISO timestamp override")
    parser.add_argument("--repo", dest="repos", action="append", default=None, help="Explicit repo path (repeatable)")
    parser.add_argument("--include", action="append", default=None, help="Additional seed session ref (repeatable)")
    parser.add_argument("--out", default=None, help="Write run.json atomically to this path")
    parser.add_argument("--out-dir", default=None, help="Write <run_id>.run.json into this directory")
    parser.add_argument("--json", action="store_true", help="Print JSON output to stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        run_doc = collect_run(
            pane=args.pane,
            session=args.session,
            episode=args.episode,
            since=args.since,
            until=args.until,
            repos=args.repos,
            include=args.include,
        )
    except (AmbiguousTargetError, TargetNotFoundError) as exc:
        payload = {"ok": False, "error": str(exc), "candidates": getattr(exc, "candidates", [])}
        sys.stderr.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return schema.EXIT_AMBIGUOUS
    except CollectionError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return schema.EXIT_ERROR

    out_path: Path | None = None
    if args.out:
        out_path = Path(args.out)
    elif args.out_dir:
        out_path = Path(args.out_dir) / f"{run_doc['run_id']}.run.json"

    if out_path is not None:
        schema.atomic_write_json(out_path, run_doc)
        if args.json:
            sys.stdout.write(json.dumps({"ok": True, "run_id": run_doc["run_id"], "out": str(out_path)}, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(f"{out_path}\n")
    else:
        sys.stdout.write(json.dumps(run_doc, ensure_ascii=False, indent=2) + "\n")
    return schema.EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

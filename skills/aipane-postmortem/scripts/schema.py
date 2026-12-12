"""Shared schema, enums, sanitization, path-safety helpers, and validator for aipane-postmortem (v1.0).

Pure Python 3.9+ stdlib only. Zero imports from repo-root ``lib/``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

SCHEMA_VERSION = "aipane.postmortem.run.v1"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AMBIGUOUS = 2
EXIT_INVALID = 3
EXIT_NO_RASTERIZER = 4

HARNESSES = ("agy", "codex", "claude", "grok", "kimi", "dsh", "pi", "mcode", "other")
TASK_KINDS = (
    "feature_design_and_ship",
    "bug_investigation",
    "research_and_design",
    "refactor",
    "ops_or_automation",
    "other",
)
OUTCOMES = ("completed", "partial", "failed", "aborted")
PHASE_CATEGORIES = ("prep", "think", "build", "review", "ship", "wait")
PHASE_TOPOLOGIES = ("serial", "fanout", "swarm", "review", "rework")
EDGE_KINDS = ("sequence", "fan_out", "fan_in", "rework")
PROVENANCE_VALUES = (
    "root",
    "swarm_member",
    "native_child",
    "live_sibling",
    "brief_backlink",
    "explicit_ref",
    "manual",
    "time_cwd_candidate",
)
ROLES = (
    "coordinator",
    "roundtable_designer",
    "researcher",
    "implementer",
    "reviewer",
    "verifier",
    "subagent",
    "other",
)
RIGOR_LEVELS = (
    "L0_armchair",
    "L1_code_cited",
    "L2_calc_or_static",
    "L3_runtime_probed",
)
CONTRIBUTION_CLASSES = (
    "anchor",
    "strong_complement",
    "solid_baseline",
    "mixed_risk",
    "low_yield",
)
COST_PROVENANCES = ("provider_reported", "client_estimated", "unavailable")
BADGE_KINDS = ("adopt", "bug", "flaw", "speed")
REUSABILITY_TIERS = ("one_off", "emerging", "template_candidate")

INCLUSIVE_INPUT_HARNESSES = frozenset({"codex", "grok"})
EXCLUSIVE_INPUT_HARNESSES = frozenset(
    {"agy", "claude", "kimi", "dsh", "pi", "mcode", "other"}
)

_HARNESS_SET = frozenset(HARNESSES)
_TASK_KIND_SET = frozenset(TASK_KINDS)
_OUTCOME_SET = frozenset(OUTCOMES)
_PHASE_CATEGORY_SET = frozenset(PHASE_CATEGORIES)
_PHASE_TOPOLOGY_SET = frozenset(PHASE_TOPOLOGIES)
_EDGE_KIND_SET = frozenset(EDGE_KINDS)
_PROVENANCE_SET = frozenset(PROVENANCE_VALUES)
_ROLE_SET = frozenset(ROLES)
_RIGOR_SET = frozenset(RIGOR_LEVELS)
_CONTRIBUTION_SET = frozenset(CONTRIBUTION_CLASSES)
_COST_PROVENANCE_SET = frozenset(COST_PROVENANCES)
_BADGE_KIND_SET = frozenset(BADGE_KINDS)
_REUSABILITY_SET = frozenset(REUSABILITY_TIERS)

SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [^\n-]*PRIVATE KEY-----[\s\S]*?-----END [^\n-]*PRIVATE KEY-----"
)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Bearer", re.compile(r"(?i)Authorization\s*:\s*Bearer\s+[^\s\"'`,;]{8,}")),
    ("sk-ant-", re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}")),
    ("sk-proj-", re.compile(r"sk-proj-[A-Za-z0-9_-]{8,}")),
    ("sk-", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}")),
    ("AIzaSy", re.compile(r"AIzaSy[0-9A-Za-z_-]{16,}")),
    ("gh_token", re.compile(r"(?<![A-Za-z0-9_])gh[po]_[A-Za-z0-9]{16,}")),
    ("github_pat_", re.compile(r"github_pat_[A-Za-z0-9_]{16,}")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[0-9A-Za-z-]{10,}")),
    ("AKIA", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [^\n-]*PRIVATE KEY-----")),
)
_SECRET_PATTERNS = SECRET_PATTERNS

_FRACTIONAL_SEC_RE = re.compile(r"\.(\d+)")
_COMPACT_TZ_RE = re.compile(r"([+-])(\d{2})(\d{2})$")

_EVAL_INT_METRIC_KEYS = frozenset(
    {
        "unique_adopted",
        "unique_adopted_ideas",
        "unique_catches",
        "fatal_flaws",
        "factual_slips",
        "shared_consensus_hits",
        "findings_total",
        "review_findings_total",
        "findings_p0_p1",
        "findings_p2",
        "factual_hits",
        "review_factual_hits",
        "findings_factually_valid",
        "accepted_fixes",
        "review_accepted_fixes",
        "findings_accepted_fixed",
        "findings_deferred_with_reason",
        "findings_false_positive_or_defensive",
        "findings_runtime_reproduced",
        "files_owned_count",
        "loc_added",
        "loc_deleted",
        "review_escapes_caused",
        "test_cases_run",
        "e2e_probes_run",
        "bugs_caught_pre_review",
        "false_alarms",
        "review_escapes_missed",
        "manual_poll_commands",
        "harness_errors_recovered",
        "tasks_completed",
    }
)

_FINDINGS_TOTAL_KEYS = ("review_findings_total", "findings_total")
_FACTUAL_HITS_KEYS = ("review_factual_hits", "factual_hits", "findings_factually_valid")
_ACCEPTED_FIXES_KEYS = ("review_accepted_fixes", "accepted_fixes", "findings_accepted_fixed")


class PostmortemError(Exception):
    """Base exception for aipane-postmortem errors."""


class ValidationError(PostmortemError):
    """Raised when a run document fails schema validation."""

    def __init__(
        self,
        errors: list[str],
        warnings: list[str] | None = None,
    ) -> None:
        self.errors = list(errors)
        self.warnings = list(warnings or [])
        summary = "; ".join(self.errors) if self.errors else "run validation failed"
        super().__init__(summary)


class TargetNotFoundError(PostmortemError):
    """Raised when no target session or matching activity is found."""

    def __init__(
        self,
        message: str = "target session not found",
        candidates: list[Any] | None = None,
    ) -> None:
        self.candidates = list(candidates or [])
        super().__init__(message)


def is_safe_run_id(value: Any) -> bool:
    """Return True iff ``value`` is a single safe filename token matching SAFE_RUN_ID_RE."""
    return (
        isinstance(value, str)
        and bool(SAFE_RUN_ID_RE.fullmatch(value))
        and ".." not in value
    )


def safe_child_path(base_dir: Path | str, filename: str) -> Path:
    """Resolve ``base_dir / filename`` while strictly preventing traversal or absolute escapes."""
    if (
        not isinstance(filename, str)
        or not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or ".." in filename
    ):
        raise ValueError("unsafe child filename")
    base = Path(base_dir).resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base or candidate.name != filename:
        raise ValueError("path escapes target base directory")
    return candidate


def _expand_path(raw: str | Path, env: Mapping[str, str] | None = None) -> Path:
    text = str(raw).strip()
    if env is not None and (text == "~" or text.startswith("~/")):
        home = (env.get("HOME") or "").strip()
        if home:
            return Path(home) if text == "~" else Path(home) / text[2:]
    return Path(text).expanduser()


def resolve_ledger_root(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve ledger root directory.

    Priority: explicit > AIPANE_POSTMORTEM_DIR > $XDG_DATA_HOME/aipane/postmortems
    > ~/.local/share/aipane/postmortems.
    """
    env_map = os.environ if env is None else env
    if explicit is not None and str(explicit).strip():
        return _expand_path(explicit, env_map)

    override = (env_map.get("AIPANE_POSTMORTEM_DIR") or "").strip()
    if override:
        return _expand_path(override, env_map)

    xdg_data = (env_map.get("XDG_DATA_HOME") or "").strip()
    if xdg_data:
        return _expand_path(xdg_data, env_map) / "aipane" / "postmortems"

    home_override = (env_map.get("HOME") or "").strip()
    home_base = Path(home_override) if home_override else Path.home()
    return home_base / ".local" / "share" / "aipane" / "postmortems"


def resolve_report_mirror_dir(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve optional report mirror directory.

    Priority: explicit > AIPANE_POSTMORTEM_REPORT_DIR > None.
    """
    env_map = os.environ if env is None else env
    if explicit is not None and str(explicit).strip():
        return _expand_path(explicit, env_map)

    override = (env_map.get("AIPANE_POSTMORTEM_REPORT_DIR") or "").strip()
    if override:
        return _expand_path(override, env_map)

    return None


def _clean_home(home_dir: str | None) -> str:
    raw = str(Path.home()) if home_dir is None else str(home_dir)
    return raw.rstrip("/")


def _compile_home_patterns(
    home: str,
) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    if not home:
        return None, None
    escaped = re.escape(home)
    file_uri_pat = re.compile(
        r"file://" + escaped + r"(?=/|$|[\s\"'`),:;\]>])"
    )
    path_pat = re.compile(
        r"(?<![A-Za-z0-9_./-])" + escaped + r"(?=/|$|[\s\"'`),:;\]>])"
    )
    return file_uri_pat, path_pat


def redact_path(path_str: str | None, home_dir: str | None = None) -> str | None:
    """Normalize a ``$HOME`` or ``file://$HOME`` prefix in ``path_str`` to ``~``."""
    if path_str is None:
        return None
    if not isinstance(path_str, str):
        return path_str
    home = _clean_home(home_dir)
    if not home:
        return path_str
    if path_str == home:
        return "~"
    if path_str.startswith(home + "/"):
        return "~" + path_str[len(home) :]
    file_prefix = "file://" + home
    if path_str == file_prefix:
        return "file://~"
    if path_str.startswith(file_prefix + "/"):
        return "file://~" + path_str[len(file_prefix) :]
    return path_str


def _redact_string(
    value: str,
    home: str,
    file_uri_pat: re.Pattern[str] | None,
    path_pat: re.Pattern[str] | None,
) -> str:
    if not home or home not in value:
        return value
    if value == home:
        return "~"
    if value.startswith(home + "/"):
        value = "~" + value[len(home) :]
    if file_uri_pat is not None and "file://" in value:
        value = file_uri_pat.sub("file://~", value)
    if path_pat is not None and home in value:
        value = path_pat.sub("~", value)
    return value


def redact_obj(obj: Any, home_dir: str | None = None) -> Any:
    """Recursively normalize ``$HOME`` and ``file://$HOME`` paths to ``~`` without mutating ``obj``."""
    home = _clean_home(home_dir)
    file_uri_pat, path_pat = _compile_home_patterns(home)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _redact_string(node, home, file_uri_pat, path_pat)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        if isinstance(node, dict):
            return {
                (_redact_string(k, home, file_uri_pat, path_pat) if isinstance(k, str) else k): _walk(v)
                for k, v in node.items()
            }
        return node

    return _walk(obj)


def _strip_secrets(text: str) -> str:
    cleaned = _PEM_BLOCK_RE.sub("[REDACTED]", text)
    for _label, pattern in SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def sanitize_text(text: str | None, home_dir: str | None = None) -> str | None:
    """Replace secrets with ``[REDACTED]`` and normalize ``$HOME`` / ``file://$HOME`` paths."""
    if text is None:
        return None
    if not isinstance(text, str):
        return text
    cleaned = _strip_secrets(text)
    home = _clean_home(home_dir)
    file_uri_pat, path_pat = _compile_home_patterns(home)
    return _redact_string(cleaned, home, file_uri_pat, path_pat)


def sanitize_obj(obj: Any, home_dir: str | None = None) -> Any:
    """Recursively sanitize secrets and normalize ``$HOME`` / ``file://$HOME`` paths without mutating ``obj``."""
    home = _clean_home(home_dir)
    file_uri_pat, path_pat = _compile_home_patterns(home)

    def _clean_str(value: str) -> str:
        return _redact_string(_strip_secrets(value), home, file_uri_pat, path_pat)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _clean_str(node)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        if isinstance(node, dict):
            return {
                (_clean_str(k) if isinstance(k, str) else k): _walk(v)
                for k, v in node.items()
            }
        return node

    return _walk(obj)


def canonical_model_key(
    harness: str,
    model: str | None,
    effort: str | None = None,
) -> str:
    """Build canonical ``<harness>:<model>@<effort>`` identifier."""
    h = (harness or "other").strip().lower() or "other"
    m = (model or "").strip()
    if not m:
        return f"{h}:unknown"
    e = (effort or "").strip()
    if e:
        return f"{h}:{m}@{e}"
    return f"{h}:{m}"


def normalize_tokens(
    harness: str,
    raw_input: int | None,
    raw_cache_read: int | None,
    raw_cache_write: int | None,
    raw_output: int | None,
    raw_reasoning: int | None = None,
) -> dict[str, Any]:
    """Normalize prompt/cache/output token telemetry across inclusive & exclusive CLIs.

    Strictly preserves ``None`` for unobserved fields (never turning ``None`` into ``0``).
    - Inclusive (``codex``, ``grok``): ``raw_input`` includes cache_read (+ cache_write).
    - Exclusive (``agy``, ``claude``, ``kimi``, ``dsh``, ``pi``, ``mcode``, ``other``):
      ``raw_input`` excludes cache.
    """
    h = (harness or "other").strip().lower() or "other"
    ri = max(0, int(raw_input)) if raw_input is not None else None
    cr = max(0, int(raw_cache_read)) if raw_cache_read is not None else None
    cw = max(0, int(raw_cache_write)) if raw_cache_write is not None else None
    output_total = max(0, int(raw_output)) if raw_output is not None else None
    reasoning_output = max(0, int(raw_reasoning)) if raw_reasoning is not None else None

    prompt_total: int | None
    input_uncached: int | None
    if h in INCLUSIVE_INPUT_HARNESSES:
        prompt_total = ri
        if ri is not None and (cr is not None or cw is not None):
            input_uncached = max(0, ri - (cr or 0) - (cw or 0))
        else:
            input_uncached = None
    else:
        input_uncached = ri
        if ri is not None:
            prompt_total = ri + (cr or 0) + (cw or 0)
        else:
            prompt_total = None

    cache_hit_ratio: float | None
    if cr is not None and prompt_total is not None and prompt_total > 0:
        cache_hit_ratio = round(min(1.0, cr / prompt_total), 4)
    else:
        cache_hit_ratio = None

    return {
        "prompt_total": prompt_total,
        "input_uncached": input_uncached,
        "cache_read": cr,
        "cache_write": cw,
        "output_total": output_total,
        "reasoning_output": reasoning_output,
        "cache_hit_ratio": cache_hit_ratio,
        "cache_miss_spikes": [],
    }


def parse_iso_ts(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string safely on Python 3.9+."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    else:
        text = _COMPACT_TZ_RE.sub(r"\1\2:\3", text)

    def _norm_frac(match: re.Match[str]) -> str:
        digits = match.group(1)
        if len(digits) > 6:
            return "." + digits[:6]
        return "." + digits.ljust(6, "0")

    text = _FRACTIONAL_SEC_RE.sub(_norm_frac, text, count=1)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _parse_aware_iso_ts(value: Any) -> datetime | None:
    dt = parse_iso_ts(value)
    if dt is None or dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt


def format_duration(seconds: float | int | None) -> str:
    """Format a duration in seconds as compact human text (e.g. ``58m10s``, ``59s``, ``1h05m``)."""
    if seconds is None or isinstance(seconds, bool):
        return "—"
    try:
        total = int(round(max(0.0, float(seconds))))
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return f"{minutes}m{secs:02d}s"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"{hours}h{minutes:02d}m"


def sample_band(count: int) -> str:
    """Return statistical confidence band for cross-run sample count."""
    if count < 3:
        return "insufficient_data"
    if count <= 7:
        return "early_signal"
    return "calibrated"


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``path`` via sibling temp file + ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write pretty-printed UTF-8 JSON to ``path``."""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_nonneg_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value >= 0
    )


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _in_enum(value: Any, allowed: frozenset[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _lookup_eval_int(ev: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    role_metrics = ev.get("role_metrics")
    if isinstance(role_metrics, dict):
        for key in keys:
            if key in role_metrics and role_metrics[key] is not None:
                val = role_metrics[key]
                return val if _is_nonneg_int(val) else None
    for key in keys:
        if key in ev and ev[key] is not None:
            val = ev[key]
            return val if _is_nonneg_int(val) else None
    return None


def extract_review_metrics(ev: dict[str, Any] | None) -> dict[str, int | None]:
    """Extract canonical review counters from ``span.eval`` (nested ``role_metrics`` or flat aliases).

    Strictly preserves ``None`` when a counter is unobserved.
    """
    if not isinstance(ev, dict):
        return {
            "findings_total": None,
            "factual_hits": None,
            "accepted_fixes": None,
        }
    return {
        "findings_total": _lookup_eval_int(ev, _FINDINGS_TOTAL_KEYS),
        "factual_hits": _lookup_eval_int(ev, _FACTUAL_HITS_KEYS),
        "accepted_fixes": _lookup_eval_int(ev, _ACCEPTED_FIXES_KEYS),
    }


def _validate_interval(
    prefix: str,
    started_raw: Any,
    ended_raw: Any,
    duration_raw: Any,
    *,
    required: bool,
    errors: list[str],
) -> tuple[datetime | None, datetime | None]:
    has_start = started_raw is not None
    has_end = ended_raw is not None
    if not required and not has_start and not has_end:
        return None, None

    started_dt = _parse_aware_iso_ts(started_raw)
    ended_dt = _parse_aware_iso_ts(ended_raw)
    if started_dt is None:
        errors.append(f"{prefix}.started_at must be a timezone-aware ISO-8601 timestamp")
    if ended_dt is None:
        errors.append(f"{prefix}.ended_at must be a timezone-aware ISO-8601 timestamp")
    if started_dt is not None and ended_dt is not None:
        elapsed = (ended_dt - started_dt).total_seconds()
        if elapsed < 0:
            errors.append(f"{prefix}.ended_at must be >= {prefix}.started_at")
        elif _is_nonneg_number(duration_raw) and abs(float(duration_raw) - elapsed) > 2.0:
            errors.append(
                f"{prefix}.duration_s must be within 2.0s of (ended_at - started_at)"
            )
    return started_dt, ended_dt


def validate_run(run: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """Validate a canonical ``aipane.postmortem.run.v1`` dict.

    Returns ``(ok, errors, warnings)``. Never echoes raw untrusted string values
    in errors or warnings.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(run, dict):
        return False, ["run document must be a JSON object"], []

    # 1. Core header fields and root_session
    if run.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}'")

    run_id = run.get("run_id")
    if not is_safe_run_id(run_id):
        errors.append(
            "run_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ without '..'"
        )

    gen_at = run.get("generated_at")
    if gen_at is not None and _parse_aware_iso_ts(gen_at) is None:
        errors.append("generated_at must be a timezone-aware ISO-8601 timestamp or null")

    if not _is_nonempty_str(run.get("title")):
        errors.append("title must be a non-empty string")

    root_session = run.get("root_session")
    if not isinstance(root_session, dict):
        errors.append("root_session must be an object")
    else:
        rs_harness = root_session.get("harness")
        if not _is_nonempty_str(rs_harness):
            errors.append("root_session.harness must be a non-empty string")
        elif not _in_enum(rs_harness, _HARNESS_SET):
            errors.append("root_session.harness is not a valid harness enum value")
        if not _is_nonempty_str(root_session.get("session_id")):
            errors.append("root_session.session_id must be a non-empty string")

    # 2. Controlled top-level enums
    if not _in_enum(run.get("outcome"), _OUTCOME_SET):
        errors.append(f"outcome must be one of {OUTCOMES}")

    if not _in_enum(run.get("task_kind"), _TASK_KIND_SET):
        errors.append(f"task_kind must be one of {TASK_KINDS}")

    # Top-level container type checks (P1-08)
    repos = run.get("repos")
    if repos is not None:
        if not isinstance(repos, list):
            errors.append("repos must be a list")
        else:
            for idx, repo in enumerate(repos):
                if not isinstance(repo, dict):
                    errors.append(f"repos[{idx}] must be an object")
                    continue
                if repo.get("name") is not None and not isinstance(repo.get("name"), str):
                    errors.append(f"repos[{idx}].name must be a string")
                if repo.get("root") is not None and not isinstance(repo.get("root"), str):
                    errors.append(f"repos[{idx}].root must be a string")
                if repo.get("commits") is not None and not isinstance(repo.get("commits"), list):
                    errors.append(f"repos[{idx}].commits must be a list")
                if repo.get("dirty_files") is not None and not isinstance(repo.get("dirty_files"), list):
                    errors.append(f"repos[{idx}].dirty_files must be a list")

    takeaways = run.get("takeaways")
    if takeaways is not None:
        if not isinstance(takeaways, list):
            errors.append("takeaways must be a list")
        else:
            for idx, item in enumerate(takeaways):
                if not isinstance(item, (str, dict)):
                    errors.append(f"takeaways[{idx}] must be a string or object")

    candidates = run.get("candidates")
    if candidates is not None:
        if not isinstance(candidates, list):
            errors.append("candidates must be a list")
        else:
            for idx, item in enumerate(candidates):
                if not isinstance(item, dict):
                    errors.append(f"candidates[{idx}] must be an object")

    coverage_gaps = run.get("coverage_gaps")
    if coverage_gaps is not None:
        if not isinstance(coverage_gaps, list):
            errors.append("coverage_gaps must be a list")
        else:
            for idx, item in enumerate(coverage_gaps):
                if isinstance(item, str):
                    if not item.strip():
                        errors.append(f"coverage_gaps[{idx}] must be a non-empty string")
                elif isinstance(item, dict):
                    code = item.get("code")
                    if code is not None and not _is_nonempty_str(code):
                        errors.append(f"coverage_gaps[{idx}].code must be a non-empty string")
                    impact = item.get("impact")
                    detail = item.get("detail")
                    if impact is not None and not isinstance(impact, str):
                        errors.append(f"coverage_gaps[{idx}].impact must be a string")
                    if detail is not None and not isinstance(detail, str):
                        errors.append(f"coverage_gaps[{idx}].detail must be a string")
                    actor_ref = item.get("actor_id")
                    if actor_ref is not None and not isinstance(actor_ref, str):
                        errors.append(f"coverage_gaps[{idx}].actor_id must be a string or null")
                else:
                    errors.append(f"coverage_gaps[{idx}] must be a string or object")

    # 3. Timing
    timing = run.get("timing")
    wall_s: float | None = None
    critical_path_refs: list[tuple[int, str]] = []
    straggler_refs: list[tuple[int, Any, Any]] = []
    if not isinstance(timing, dict):
        errors.append("timing must be an object")
    else:
        raw_wall = timing.get("wall_s")
        if not _is_nonneg_number(raw_wall):
            errors.append("timing.wall_s must be a non-negative number")
        else:
            wall_s = float(raw_wall)
        started_dt = _parse_aware_iso_ts(timing.get("started_at"))
        ended_dt = _parse_aware_iso_ts(timing.get("ended_at"))
        if started_dt is None:
            errors.append("timing.started_at must be a timezone-aware ISO-8601 timestamp")
        if ended_dt is None:
            errors.append("timing.ended_at must be a timezone-aware ISO-8601 timestamp")
        if started_dt is not None and ended_dt is not None:
            elapsed = (ended_dt - started_dt).total_seconds()
            if elapsed < 0:
                errors.append("timing.ended_at must be >= timing.started_at")
            elif wall_s is not None and abs(wall_s - elapsed) > 2.0:
                errors.append(
                    "timing.wall_s must be within 2.0s of (timing.ended_at - timing.started_at)"
                )

        for field in ("active_compute_s", "parallel_speedup", "human_wait_s"):
            val = timing.get(field)
            if val is not None and not _is_nonneg_number(val):
                errors.append(f"timing.{field} must be a non-negative number or null")

        cp = timing.get("critical_path")
        if cp is not None:
            if not isinstance(cp, list):
                errors.append("timing.critical_path must be a list")
            else:
                for idx, item in enumerate(cp):
                    if not _is_nonempty_str(item):
                        errors.append(
                            f"timing.critical_path[{idx}] must be a non-empty string"
                        )
                    else:
                        critical_path_refs.append((idx, item))

        stragglers = timing.get("stragglers")
        if stragglers is not None:
            if not isinstance(stragglers, list):
                errors.append("timing.stragglers must be a list")
            else:
                for idx, item in enumerate(stragglers):
                    if not isinstance(item, dict):
                        errors.append(f"timing.stragglers[{idx}] must be an object")
                        continue
                    for nfield in ("max_s", "median_s", "min_s", "tail_over_median_s"):
                        nval = item.get(nfield)
                        if nval is not None and not _is_number(nval):
                            errors.append(
                                f"timing.stragglers[{idx}].{nfield} must be a number or null"
                            )
                    straggler_refs.append(
                        (idx, item.get("phase_id"), item.get("slowest_actor_id"))
                    )

    # 4. Topology
    phase_ids: set[str] = set()
    phase_span_refs: list[tuple[int, int, str]] = []
    topology = run.get("topology")
    if not isinstance(topology, dict):
        errors.append("topology must be an object")
    else:
        sig = topology.get("shape_signature")
        if sig is not None and not isinstance(sig, str):
            errors.append("topology.shape_signature must be a string or null")

        phases = topology.get("phases")
        if not isinstance(phases, list):
            errors.append("topology.phases must be a list")
        else:
            rework_refs: list[tuple[int, str]] = []
            for idx, phase in enumerate(phases):
                if not isinstance(phase, dict):
                    errors.append(f"topology.phases[{idx}] must be an object")
                    continue
                pid = phase.get("id")
                if not _is_nonempty_str(pid):
                    errors.append(f"topology.phases[{idx}].id must be a non-empty string")
                elif pid in phase_ids:
                    errors.append(f"topology.phases[{idx}].id duplicates an earlier phase id")
                else:
                    phase_ids.add(pid)
                if not _in_enum(phase.get("category"), _PHASE_CATEGORY_SET):
                    errors.append(f"topology.phases[{idx}].category is invalid")
                if not _in_enum(phase.get("topology"), _PHASE_TOPOLOGY_SET):
                    errors.append(f"topology.phases[{idx}].topology is invalid")

                pdur = phase.get("duration_s")
                if pdur is not None and not _is_nonneg_number(pdur):
                    errors.append(f"topology.phases[{idx}].duration_s must be a non-negative number")
                _validate_interval(
                    f"topology.phases[{idx}]",
                    phase.get("started_at"),
                    phase.get("ended_at"),
                    pdur,
                    required=False,
                    errors=errors,
                )

                pspan_ids = phase.get("span_ids")
                if pspan_ids is not None:
                    if not isinstance(pspan_ids, list):
                        errors.append(f"topology.phases[{idx}].span_ids must be a list")
                    else:
                        for s_idx, sp_ref in enumerate(pspan_ids):
                            if not _is_nonempty_str(sp_ref):
                                errors.append(
                                    f"topology.phases[{idx}].span_ids[{s_idx}] must be a non-empty string"
                                )
                            else:
                                phase_span_refs.append((idx, s_idx, sp_ref))

                rw_from = phase.get("rework_from_phase")
                if rw_from is not None:
                    if not _is_nonempty_str(rw_from):
                        errors.append(
                            f"topology.phases[{idx}].rework_from_phase must be a non-empty string or null"
                        )
                    else:
                        rework_refs.append((idx, rw_from))
            for idx, rw_from in rework_refs:
                if rw_from not in phase_ids:
                    errors.append(
                        f"topology.phases[{idx}].rework_from_phase references an unknown phase"
                    )

        edges = topology.get("edges", [])
        if not isinstance(edges, list):
            errors.append("topology.edges must be a list")
        else:
            for idx, edge in enumerate(edges):
                if not isinstance(edge, dict):
                    errors.append(f"topology.edges[{idx}] must be an object")
                    continue
                fp = edge.get("from_phase")
                tp = edge.get("to_phase")
                if not isinstance(fp, str) or fp not in phase_ids:
                    errors.append(
                        f"topology.edges[{idx}].from_phase references an unknown phase"
                    )
                if not isinstance(tp, str) or tp not in phase_ids:
                    errors.append(
                        f"topology.edges[{idx}].to_phase references an unknown phase"
                    )
                ekind = edge.get("kind")
                if ekind is not None and not _in_enum(ekind, _EDGE_KIND_SET):
                    errors.append(f"topology.edges[{idx}].kind is invalid")

        cryst = topology.get("crystallization")
        if cryst is not None:
            if not isinstance(cryst, dict):
                errors.append("topology.crystallization must be an object or null")
            else:
                tier = cryst.get("reusability_tier")
                if tier is not None and not _in_enum(tier, _REUSABILITY_SET):
                    errors.append(
                        "topology.crystallization.reusability_tier is invalid"
                    )

    # 5. Actors
    actor_ids: set[str] = set()
    parent_actor_refs: list[tuple[int, str, str]] = []
    actors = run.get("actors")
    if not isinstance(actors, list):
        errors.append("actors must be a list")
    else:
        if not actors:
            warnings.append("actors list is empty")
        for idx, actor in enumerate(actors):
            if not isinstance(actor, dict):
                errors.append(f"actors[{idx}] must be an object")
                continue
            aid = actor.get("actor_id")
            if not _is_nonempty_str(aid):
                errors.append(f"actors[{idx}].actor_id must be a non-empty string")
            elif aid in actor_ids:
                errors.append(f"actors[{idx}].actor_id duplicates an earlier actor_id")
            else:
                actor_ids.add(aid)
            if not _in_enum(actor.get("harness"), _HARNESS_SET):
                errors.append(f"actors[{idx}].harness is invalid")
            if not _is_nonempty_str(actor.get("canonical_key")):
                errors.append(
                    f"actors[{idx}].canonical_key must be a non-empty string"
                )
            prov = actor.get("provenance")
            if prov is not None and not _in_enum(prov, _PROVENANCE_SET):
                errors.append(f"actors[{idx}].provenance is invalid")
            if actor.get("artifacts") is not None and not isinstance(actor.get("artifacts"), list):
                errors.append(f"actors[{idx}].artifacts must be a list")
            paid = actor.get("parent_actor_id")
            if paid is not None:
                if not _is_nonempty_str(paid):
                    errors.append(
                        f"actors[{idx}].parent_actor_id must be a non-empty string or null"
                    )
                elif isinstance(aid, str):
                    parent_actor_refs.append((idx, aid, paid))

        for idx, aid, paid in parent_actor_refs:
            if paid == aid:
                errors.append(f"actors[{idx}].parent_actor_id cannot reference itself")
            elif paid not in actor_ids:
                errors.append(
                    f"actors[{idx}].parent_actor_id references an unknown actor"
                )

    # 6. Spans and Anti-sycophancy / Evidence Anchor rule
    span_ids: set[str] = set()
    spans = run.get("spans")
    evaluated_spans = 0
    if not isinstance(spans, list):
        errors.append("spans must be a list")
    else:
        if not spans:
            warnings.append("spans list is empty")
        for idx, span in enumerate(spans):
            if not isinstance(span, dict):
                errors.append(f"spans[{idx}] must be an object")
                continue
            sid = span.get("span_id")
            if not _is_nonempty_str(sid):
                errors.append(f"spans[{idx}].span_id must be a non-empty string")
            elif sid in span_ids:
                errors.append(f"spans[{idx}].span_id duplicates an earlier span_id")
            else:
                span_ids.add(sid)

            aid = span.get("actor_id")
            if not isinstance(aid, str) or aid not in actor_ids:
                errors.append(
                    f"spans[{idx}].actor_id references an unknown actor"
                )

            if not _in_enum(span.get("role"), _ROLE_SET):
                errors.append(f"spans[{idx}].role is invalid")

            dur = span.get("duration_s")
            if not _is_nonneg_number(dur):
                errors.append(f"spans[{idx}].duration_s must be a non-negative number")
            elif wall_s is not None and wall_s > 0 and float(dur) > wall_s * 1.05:
                warnings.append(
                    f"spans[{idx}].duration_s exceeds timing.wall_s"
                )

            _validate_interval(
                f"spans[{idx}]",
                span.get("started_at"),
                span.get("ended_at"),
                dur,
                required=False,
                errors=errors,
            )

            pid = span.get("phase_id")
            if pid is not None and (not isinstance(pid, str) or pid not in phase_ids):
                errors.append(
                    f"spans[{idx}].phase_id references an unknown phase"
                )

            for bfield in ("is_critical", "is_straggler"):
                bval = span.get(bfield)
                if bval is not None and not isinstance(bval, bool):
                    errors.append(f"spans[{idx}].{bfield} must be a boolean")

            telemetry = span.get("telemetry")
            if telemetry is not None:
                if not isinstance(telemetry, dict):
                    errors.append(f"spans[{idx}].telemetry must be an object or null")
                else:
                    for int_field in ("turns", "tool_calls", "tool_errors", "polling_calls"):
                        val = telemetry.get(int_field)
                        if val is not None and not _is_nonneg_int(val):
                            errors.append(
                                f"spans[{idx}].telemetry.{int_field} must be a non-negative integer or null"
                            )
                    if telemetry.get("wait_s") is not None and not _is_nonneg_number(
                        telemetry.get("wait_s")
                    ):
                        errors.append(
                            f"spans[{idx}].telemetry.wait_s must be a non-negative number or null"
                        )
                    if telemetry.get("error_samples") is not None and not isinstance(
                        telemetry.get("error_samples"), list
                    ):
                        errors.append(f"spans[{idx}].telemetry.error_samples must be a list")

                    tokens = telemetry.get("tokens")
                    if tokens is not None:
                        if not isinstance(tokens, dict):
                            errors.append(f"spans[{idx}].telemetry.tokens must be an object or null")
                        else:
                            for tfield in (
                                "prompt_total",
                                "input_uncached",
                                "cache_read",
                                "cache_write",
                                "output_total",
                                "reasoning_output",
                            ):
                                tval = tokens.get(tfield)
                                if tval is not None and not _is_nonneg_int(tval):
                                    errors.append(
                                        f"spans[{idx}].telemetry.tokens.{tfield} must be a non-negative integer or null"
                                    )
                            ratio = tokens.get("cache_hit_ratio")
                            if ratio is not None and (
                                not _is_number(ratio) or float(ratio) < 0.0 or float(ratio) > 1.0
                            ):
                                errors.append(
                                    f"spans[{idx}].telemetry.tokens.cache_hit_ratio must be between 0 and 1"
                                )
                            if tokens.get("cache_miss_spikes") is not None and not isinstance(
                                tokens.get("cache_miss_spikes"), list
                            ):
                                errors.append(
                                    f"spans[{idx}].telemetry.tokens.cache_miss_spikes must be a list"
                                )

                    cost = telemetry.get("cost")
                    if cost is not None:
                        if not isinstance(cost, dict):
                            errors.append(f"spans[{idx}].telemetry.cost must be an object or null")
                        else:
                            usd = cost.get("usd")
                            if usd is not None and not _is_nonneg_number(usd):
                                errors.append(
                                    f"spans[{idx}].telemetry.cost.usd must be a non-negative number or null"
                                )
                            cprov = cost.get("provenance")
                            if cprov is not None and not _in_enum(cprov, _COST_PROVENANCE_SET):
                                errors.append(
                                    f"spans[{idx}].telemetry.cost.provenance is invalid"
                                )

            # 7. Anti-sycophancy / Evidence Anchor Rule (P1-25)
            ev = span.get("eval")
            if ev is not None:
                if not isinstance(ev, dict):
                    errors.append(f"spans[{idx}].eval must be an object or null")
                else:
                    needs_evidence = False

                    cclass = ev.get("contribution_class")
                    if cclass is not None:
                        needs_evidence = True
                        evaluated_spans += 1
                        if not _in_enum(cclass, _CONTRIBUTION_SET):
                            errors.append(
                                f"spans[{idx}].eval.contribution_class is invalid"
                            )

                    rigor = ev.get("verification_rigor")
                    if rigor is not None:
                        needs_evidence = True
                        if not _in_enum(rigor, _RIGOR_SET):
                            errors.append(
                                f"spans[{idx}].eval.verification_rigor is invalid"
                            )

                    badges = ev.get("badges")
                    if badges is not None:
                        if not isinstance(badges, list):
                            errors.append(f"spans[{idx}].eval.badges must be a list")
                        else:
                            if badges:
                                needs_evidence = True
                            for b_idx, badge in enumerate(badges):
                                if not isinstance(badge, dict):
                                    errors.append(
                                        f"spans[{idx}].eval.badges[{b_idx}] must be an object"
                                    )
                                    continue
                                if not _in_enum(badge.get("kind"), _BADGE_KIND_SET):
                                    errors.append(
                                        f"spans[{idx}].eval.badges[{b_idx}].kind is invalid"
                                    )
                                if not _is_nonempty_str(badge.get("text")):
                                    errors.append(
                                        f"spans[{idx}].eval.badges[{b_idx}].text must be a non-empty string"
                                    )

                    for tag_field in ("strength_tags", "weakness_tags"):
                        tags = ev.get(tag_field)
                        if tags is not None:
                            if not isinstance(tags, list):
                                errors.append(f"spans[{idx}].eval.{tag_field} must be a list")
                            else:
                                if tags:
                                    needs_evidence = True
                                for t_idx, tag in enumerate(tags):
                                    if not _is_nonempty_str(tag):
                                        errors.append(
                                            f"spans[{idx}].eval.{tag_field}[{t_idx}] must be a non-empty string"
                                        )

                    # Validate flat count metrics on eval
                    for key in sorted(_EVAL_INT_METRIC_KEYS):
                        if key in ev and ev[key] is not None:
                            needs_evidence = True
                            if not _is_nonneg_int(ev[key]):
                                errors.append(
                                    f"spans[{idx}].eval.{key} must be a non-negative integer"
                                )

                    role_metrics = ev.get("role_metrics")
                    if role_metrics is not None:
                        if not isinstance(role_metrics, dict):
                            errors.append(
                                f"spans[{idx}].eval.role_metrics must be an object or null"
                            )
                        else:
                            if any(v is not None for v in role_metrics.values()):
                                needs_evidence = True
                            for key, val in role_metrics.items():
                                if val is not None and key in _EVAL_INT_METRIC_KEYS:
                                    if not _is_nonneg_int(val):
                                        errors.append(
                                            f"spans[{idx}].eval.role_metrics.{key} must be a non-negative integer"
                                        )

                    # Review numerator <= denominator bounds (P1-25)
                    rm = extract_review_metrics(ev)
                    ft = rm["findings_total"]
                    fh = rm["factual_hits"]
                    af = rm["accepted_fixes"]
                    if fh is not None:
                        if ft is None:
                            errors.append(
                                f"spans[{idx}].eval factual hits requires findings_total"
                            )
                        elif fh > ft:
                            errors.append(
                                f"spans[{idx}].eval factual hits cannot exceed findings_total"
                            )
                    if af is not None:
                        if ft is None:
                            errors.append(
                                f"spans[{idx}].eval accepted fixes requires findings_total"
                            )
                        elif af > ft:
                            errors.append(
                                f"spans[{idx}].eval accepted fixes cannot exceed findings_total"
                            )
                    if ft is not None and isinstance(role_metrics, dict):
                        for sub_key in (
                            "findings_p0_p1",
                            "findings_p2",
                            "findings_deferred_with_reason",
                            "findings_false_positive_or_defensive",
                            "findings_runtime_reproduced",
                        ):
                            sub_val = role_metrics.get(sub_key)
                            if _is_nonneg_int(sub_val) and sub_val > ft:
                                errors.append(
                                    f"spans[{idx}].eval.role_metrics.{sub_key} cannot exceed findings_total"
                                )

                    evidence = ev.get("evidence")
                    if evidence is not None:
                        if not isinstance(evidence, list):
                            errors.append(f"spans[{idx}].eval.evidence must be a list")
                        else:
                            if needs_evidence and len(evidence) == 0:
                                errors.append(
                                    f"spans[{idx}].eval.evidence must be a non-empty list when qualitative eval fields are set"
                                )
                            for e_idx, item in enumerate(evidence):
                                if not isinstance(item, dict):
                                    errors.append(
                                        f"spans[{idx}].eval.evidence[{e_idx}] must be an object"
                                    )
                                    continue
                                if not _is_nonempty_str(item.get("summary")):
                                    errors.append(
                                        f"spans[{idx}].eval.evidence[{e_idx}].summary must be a non-empty string"
                                    )
                                if not _is_nonempty_str(item.get("ref")):
                                    errors.append(
                                        f"spans[{idx}].eval.evidence[{e_idx}].ref must be a non-empty string"
                                    )
                    elif needs_evidence:
                        errors.append(
                            f"spans[{idx}].eval.evidence must be a non-empty list when qualitative eval fields are set"
                        )

        if spans and evaluated_spans == 0:
            warnings.append("no spans carry qualitative eval.contribution_class yet")

    # Cross-object referential integrity pass (P1-09)
    for p_idx, s_idx, sp_ref in phase_span_refs:
        if sp_ref not in span_ids:
            errors.append(
                f"topology.phases[{p_idx}].span_ids[{s_idx}] references an unknown span"
            )

    for c_idx, sp_ref in critical_path_refs:
        if sp_ref not in span_ids:
            errors.append(
                f"timing.critical_path[{c_idx}] references an unknown span"
            )

    for st_idx, st_phase, st_actor in straggler_refs:
        if not isinstance(st_phase, str) or st_phase not in phase_ids:
            errors.append(
                f"timing.stragglers[{st_idx}].phase_id references an unknown phase"
            )
        if not isinstance(st_actor, str) or st_actor not in actor_ids:
            errors.append(
                f"timing.stragglers[{st_idx}].slowest_actor_id references an unknown actor"
            )

    # 8. Decisions
    decisions = run.get("decisions", [])
    if not isinstance(decisions, list):
        errors.append("decisions must be a list")
    else:
        for idx, dec in enumerate(decisions):
            if not isinstance(dec, dict):
                errors.append(f"decisions[{idx}] must be an object")
                continue
            for field in ("topic", "winning_choice", "evidence_ref"):
                if not _is_nonempty_str(dec.get(field)):
                    errors.append(
                        f"decisions[{idx}].{field} must be a non-empty string"
                    )

    # 9. Friction
    friction = run.get("friction", [])
    if not isinstance(friction, list):
        errors.append("friction must be a list")
    else:
        for idx, fric in enumerate(friction):
            if not isinstance(fric, dict):
                errors.append(f"friction[{idx}] must be an object")
                continue
            for field in ("category", "summary", "evidence_ref"):
                if not _is_nonempty_str(fric.get(field)):
                    errors.append(
                        f"friction[{idx}].{field} must be a non-empty string"
                    )
            occ = fric.get("occurrences")
            if occ is not None and not _is_nonneg_int(occ):
                errors.append(
                    f"friction[{idx}].occurrences must be a non-negative integer"
                )
            for wfield in ("est_wasted_s", "wasted_s"):
                wval = fric.get(wfield)
                if wval is not None and not _is_nonneg_number(wval):
                    errors.append(
                        f"friction[{idx}].{wfield} must be a non-negative number"
                    )

    # 10. Secret pattern scan on serialized JSON (never echo secret text!)
    try:
        serialized = json.dumps(run, ensure_ascii=False, default=str)
    except Exception:
        errors.append("run document is not JSON-serializable")
    else:
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(serialized):
                errors.append(
                    f"detected potential secret pattern ({label}) in serialized run document"
                )

    if isinstance(coverage_gaps, list) and coverage_gaps:
        warnings.append(f"run reports {len(coverage_gaps)} coverage gap(s)")

    return (len(errors) == 0), errors, warnings

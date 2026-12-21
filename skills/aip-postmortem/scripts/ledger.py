"""Canonical run ledger, atomic index management, and read-only cross-run rollup.

Pure Python 3.9+ stdlib only. Imports only sibling ``schema`` module.
"""

from __future__ import annotations

import json
import math
import statistics
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

import schema
from schema import ValidationError

__all__ = [
    "ValidationError",
    "build_index_entry",
    "commit_run",
    "rebuild_index",
    "rollup_ledger",
]

_EPOCH_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _month_bucket(run: dict[str, Any]) -> str:
    timing = run.get("timing")
    if isinstance(timing, dict):
        dt = schema.parse_iso_ts(timing.get("started_at"))
        if dt is not None:
            return f"{dt.year:04d}-{dt.month:02d}"
    run_id = str(run.get("run_id") or "")
    if len(run_id) >= 6 and run_id[:6].isdigit():
        return f"{run_id[:4]}-{run_id[4:6]}"
    return "unknown"


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _run_recency_utc(run: dict[str, Any]) -> datetime:
    for raw in (
        run.get("generated_at"),
        (run.get("timing") or {}).get("ended_at") if isinstance(run.get("timing"), dict) else None,
        (run.get("timing") or {}).get("started_at") if isinstance(run.get("timing"), dict) else None,
    ):
        dt = schema.parse_iso_ts(raw)
        if dt is not None:
            return _to_utc(dt)
    return _EPOCH_MIN_UTC


def _extract_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, list):
        return len(value)
    return 0


def _extract_nonneg_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    return 0.0


def _eval_metric_int(ev: dict[str, Any], *keys: str) -> int:
    role_metrics = ev.get("role_metrics")
    if isinstance(role_metrics, dict):
        for key in keys:
            if key in role_metrics and role_metrics[key] is not None:
                return _extract_nonneg_int(role_metrics[key])
    for key in keys:
        if key in ev and ev[key] is not None:
            return _extract_nonneg_int(ev[key])
    return 0


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    val = sorted_vals[lo] + (pos - lo) * (sorted_vals[hi] - sorted_vals[lo])
    return round(val, 2)


@contextmanager
def _ledger_lock(root: Path) -> Iterator[None]:
    """Acquire an advisory exclusive lock for ledger mutations (POSIX flock)."""
    root.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    lock_path = root / ".ledger.lock"
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _iter_literal_run_files(root: Path) -> list[Path]:
    """List ``runs/<bucket>/*.run.json`` without interpolating untrusted patterns into globs."""
    runs_dir = root / "runs"
    if not runs_dir.is_dir():
        return []
    found: list[Path] = []
    try:
        buckets = sorted(runs_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in buckets:
        if entry.is_file() and entry.name.endswith(".run.json"):
            found.append(entry)
            continue
        if not entry.is_dir() or entry.is_symlink():
            continue
        try:
            children = sorted(entry.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if child.is_file() and child.name.endswith(".run.json"):
                found.append(child)
    return found


def build_index_entry(run: dict[str, Any], rel_path: str) -> dict[str, Any]:
    """Derive a compact, deterministic ``index.jsonl`` row from a canonical run dict."""
    timing = run.get("timing") if isinstance(run.get("timing"), dict) else {}
    topology = run.get("topology") if isinstance(run.get("topology"), dict) else {}
    root_session = run.get("root_session") if isinstance(run.get("root_session"), dict) else {}
    actors = run.get("actors") if isinstance(run.get("actors"), list) else []
    spans = run.get("spans") if isinstance(run.get("spans"), list) else []
    repos = run.get("repos") if isinstance(run.get("repos"), list) else []
    decisions = run.get("decisions") if isinstance(run.get("decisions"), list) else []
    friction = run.get("friction") if isinstance(run.get("friction"), list) else []
    coverage_gaps = run.get("coverage_gaps") if isinstance(run.get("coverage_gaps"), list) else []

    models = sorted(
        {
            str(a.get("canonical_key"))
            for a in actors
            if isinstance(a, dict) and a.get("canonical_key")
        }
    )
    repo_names = sorted(
        {
            str(r.get("name"))
            for r in repos
            if isinstance(r, dict) and r.get("name")
        }
    )
    root_key = root_session.get("canonical_key") or schema.canonical_model_key(
        str(root_session.get("harness") or "other"),
        root_session.get("model"),
        root_session.get("effort"),
    )
    cryst = topology.get("crystallization")
    reusability_tier = (
        cryst.get("reusability_tier") if isinstance(cryst, dict) else None
    )

    return {
        "schema_version": run.get("schema_version", schema.SCHEMA_VERSION),
        "run_id": run["run_id"],
        "rel_path": rel_path,
        "title": run.get("title", ""),
        "task_kind": run.get("task_kind", "other"),
        "outcome": run.get("outcome", "completed"),
        "started_at": timing.get("started_at"),
        "ended_at": timing.get("ended_at"),
        "wall_s": timing.get("wall_s"),
        "active_compute_s": timing.get("active_compute_s"),
        "parallel_speedup": timing.get("parallel_speedup"),
        "shape_signature": topology.get("shape_signature") or "",
        "reusability_tier": reusability_tier,
        "root_canonical_key": root_key,
        "repos": repo_names,
        "models": models,
        "actor_count": len(actors),
        "span_count": len(spans),
        "decision_count": len(decisions),
        "friction_count": len(friction),
        "coverage_gap_count": len(coverage_gaps),
    }


def _index_sort_key(row: dict[str, Any]) -> tuple[datetime, str]:
    dt = schema.parse_iso_ts(row.get("started_at"))
    ts_key = _to_utc(dt) if dt is not None else _EPOCH_MIN_UTC
    return (ts_key, str(row.get("run_id") or ""))


def _sort_index_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=_index_sort_key)


def _write_index(index_path: Path, entries: list[dict[str, Any]]) -> None:
    ordered = _sort_index_entries(entries)
    lines = [
        json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        for row in ordered
    ]
    content = ("\n".join(lines) + "\n") if lines else ""
    schema.atomic_write_text(index_path, content)


def _read_existing_index(index_path: Path) -> dict[str, dict[str, Any]] | None:
    if not index_path.is_file():
        return None
    rows: dict[str, dict[str, Any]] = {}
    try:
        text = index_path.read_text(encoding="utf-8")
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or not schema.is_safe_run_id(item.get("run_id")):
                return None
            rows[str(item["run_id"])] = item
    except (OSError, json.JSONDecodeError):
        return None
    return rows


def _scan_run_files(
    root: Path,
) -> tuple[dict[str, tuple[Path, dict[str, Any]]], list[dict[str, str]]]:
    """Scan and validate all literal ``runs/*/*.run.json`` files (strictly read-only).

    Invalid, corrupt, or secret-bearing files are recorded in ``skipped`` with redacted
    reasons and never overshadow valid records. Duplicate valid ``run_id`` entries are
    deduplicated by parsed UTC timestamp.
    """
    found: dict[str, tuple[Path, dict[str, Any]]] = {}
    skipped: list[dict[str, str]] = []

    for path in _iter_literal_run_files(root):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            reason = schema.sanitize_text(str(exc)) or "unreadable run file"
            skipped.append({"path": str(path), "error": reason})
            continue
        if not isinstance(data, dict):
            skipped.append({"path": str(path), "error": "run JSON root must be an object"})
            continue

        ok, errors, _warnings = schema.validate_run(data)
        if not ok:
            reason = schema.sanitize_text("; ".join(errors[:3])) or "validation failed"
            skipped.append({"path": str(path), "error": reason})
            continue

        rid = str(data["run_id"])
        if rid in found:
            prev_path, prev_data = found[rid]
            prev_key = (_run_recency_utc(prev_data), prev_path.as_posix())
            curr_key = (_run_recency_utc(data), path.as_posix())
            if curr_key >= prev_key:
                found[rid] = (path, data)
        else:
            found[rid] = (path, data)
    return found, skipped


def rebuild_index(root_dir: Path) -> dict[str, Any]:
    """Rebuild ``index.jsonl`` deterministically from validated ``runs/*/*.run.json`` files."""
    root = Path(root_dir)
    index_path = root / "index.jsonl"
    with _ledger_lock(root):
        found, skipped = _scan_run_files(root)
        entries: list[dict[str, Any]] = []
        for _rid, (path, run_data) in found.items():
            rel = path.relative_to(root).as_posix()
            entries.append(build_index_entry(run_data, rel))
        _write_index(index_path, entries)
    return {
        "root_dir": str(root),
        "index_path": str(index_path),
        "runs_indexed": len(entries),
        "skipped": skipped,
    }


def _find_stale_run_copies(root: Path, run_id: str, keep_path: Path) -> list[Path]:
    """Find literal stale ``<run_id>.run.json`` files in other month buckets."""
    expected_name = f"{run_id}.run.json"
    keep_resolved = keep_path.resolve()
    stale: list[Path] = []
    for path in _iter_literal_run_files(root):
        if path.name != expected_name:
            continue
        if path.resolve() == keep_resolved:
            continue
        # Double-check literal run_id inside if readable, otherwise skip unrelated files
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("run_id") == run_id:
            stale.append(path)
    return stale


def commit_run(
    run: dict[str, Any],
    root_dir: Path,
    *,
    home_dir: str | None = None,
) -> dict[str, Any]:
    """Validate, redact ``$HOME`` paths, persist ``runs/YYYY-MM/<run_id>.run.json``, and upsert ``index.jsonl``.

    Cross-month moves write the new canonical record and update ``index.jsonl`` BEFORE
    unlinking any stale copy from another month bucket, so a write failure never loses
    the sole copy on disk.
    """
    redacted = schema.redact_obj(run, home_dir=home_dir)
    ok, errors, warnings = schema.validate_run(redacted)
    if not ok:
        raise ValidationError(errors, warnings)

    root = Path(root_dir)
    run_id = str(redacted["run_id"])
    bucket = _month_bucket(redacted)
    month_dir = root / "runs" / bucket
    try:
        run_path = schema.safe_child_path(month_dir, f"{run_id}.run.json")
    except ValueError as exc:
        raise ValidationError([f"unsafe run_id path: {exc}"], warnings) from exc

    rel_path = f"runs/{bucket}/{run_id}.run.json"
    # Build index row BEFORE any disk writes (P1-07 / P1-08)
    new_entry = build_index_entry(redacted, rel_path)
    index_path = root / "index.jsonl"
    out_warnings = list(warnings)

    with _ledger_lock(root):
        stale_copies = _find_stale_run_copies(root, run_id, run_path)

        # 1. Atomically persist new canonical file first
        schema.atomic_write_json(run_path, redacted)

        # 2. Atomically upsert/rebuild index.jsonl pointing to the new file
        existing_rows = _read_existing_index(index_path)
        if existing_rows is None:
            found, _skipped = _scan_run_files(root)
            entries = [
                build_index_entry(data, path.relative_to(root).as_posix())
                for path, data in found.values()
            ]
            # Ensure the just-committed entry wins for run_id
            by_id = {str(e["run_id"]): e for e in entries}
            by_id[run_id] = new_entry
            _write_index(index_path, list(by_id.values()))
        else:
            existing_rows[run_id] = new_entry
            _write_index(index_path, list(existing_rows.values()))

        # 3. Only after both new run file and index succeeded, clean up old-month copies
        for old_path in stale_copies:
            try:
                old_path.unlink()
            except OSError as exc:
                out_warnings.append(
                    f"failed to remove stale cross-month copy {old_path.name}: {exc}"
                )

    return {
        "run_id": run_id,
        "run_path": str(run_path),
        "index_path": str(index_path),
        "warnings": out_warnings,
    }


def _straggler_positive_tails(run: dict[str, Any]) -> dict[tuple[str | None, str], float]:
    """Map ``(phase_id, slowest_actor_id)`` -> positive ``tail_over_median_s`` (> 0)."""
    result: dict[tuple[str | None, str], float] = {}
    timing = run.get("timing")
    if not isinstance(timing, dict):
        return result
    stragglers = timing.get("stragglers")
    if not isinstance(stragglers, list):
        return result
    for entry in stragglers:
        if not isinstance(entry, dict):
            continue
        actor_id = entry.get("slowest_actor_id")
        phase_id = entry.get("phase_id")
        tail = entry.get("tail_over_median_s")
        if (
            isinstance(actor_id, str)
            and actor_id
            and isinstance(tail, (int, float))
            and not isinstance(tail, bool)
            and float(tail) > 0.0
        ):
            key = (phase_id if isinstance(phase_id, str) else None, actor_id)
            prev = result.get(key, 0.0)
            if float(tail) > prev:
                result[key] = float(tail)
    return result


def _run_has_rework(run: dict[str, Any]) -> bool:
    topology = run.get("topology")
    if not isinstance(topology, dict):
        return False
    cycles = topology.get("review_fix_cycles")
    if isinstance(cycles, (int, float)) and not isinstance(cycles, bool) and cycles > 0:
        return True
    phases = topology.get("phases")
    if isinstance(phases, list):
        for phase in phases:
            if not isinstance(phase, dict):
                continue
            if phase.get("topology") == "rework" or phase.get("rework_from_phase") is not None:
                return True
    edges = topology.get("edges")
    if isinstance(edges, list):
        for edge in edges:
            if isinstance(edge, dict) and edge.get("kind") == "rework":
                return True
    return False


def _new_group_acc(key: str, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": key,
        "meta": meta,
        "run_ids": set(),
        "run_outcomes": {},
        "rework_run_ids": set(),
        "span_count": 0,
        "durations": [],
        "straggler_count": 0,
        "contribution_counts": {c: 0 for c in schema.CONTRIBUTION_CLASSES},
        "unique_adopted_total": 0,
        "fatal_flaws_total": 0,
        "findings_total": 0,
        "factual_hits": 0,
        "factual_denom": 0,
        "accepted_fixes": 0,
        "accepted_denom": 0,
        "cache_ratios": [],
        "tool_calls_total": 0,
        "tool_errors_total": 0,
    }


def _record_run_meta(acc: dict[str, Any], run_id: str, outcome: str, has_rework: bool) -> None:
    acc["run_ids"].add(run_id)
    acc["run_outcomes"][run_id] = outcome
    if has_rework:
        acc["rework_run_ids"].add(run_id)


def _accumulate_span(
    acc: dict[str, Any],
    run_id: str,
    outcome: str,
    has_rework: bool,
    span: dict[str, Any],
    is_straggler: bool,
    *,
    record_span_duration: bool,
) -> None:
    _record_run_meta(acc, run_id, outcome, has_rework)
    acc["span_count"] += 1

    if record_span_duration:
        dur = span.get("duration_s")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
            acc["durations"].append(float(dur))

    if is_straggler:
        acc["straggler_count"] += 1

    telemetry = span.get("telemetry")
    if isinstance(telemetry, dict):
        tc = telemetry.get("tool_calls")
        te = telemetry.get("tool_errors")
        if isinstance(tc, (int, float)) and not isinstance(tc, bool) and tc > 0:
            acc["tool_calls_total"] += int(tc)
            if isinstance(te, (int, float)) and not isinstance(te, bool) and te >= 0:
                acc["tool_errors_total"] += int(te)
        tokens = telemetry.get("tokens")
        if isinstance(tokens, dict):
            ratio = tokens.get("cache_hit_ratio")
            if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
                acc["cache_ratios"].append(float(ratio))
            else:
                pt = tokens.get("prompt_total")
                cr = tokens.get("cache_read")
                if (
                    isinstance(pt, (int, float))
                    and not isinstance(pt, bool)
                    and pt > 0
                    and isinstance(cr, (int, float))
                    and not isinstance(cr, bool)
                ):
                    acc["cache_ratios"].append(min(1.0, max(0.0, float(cr) / float(pt))))

    ev = span.get("eval")
    if isinstance(ev, dict):
        cclass = ev.get("contribution_class")
        if cclass in acc["contribution_counts"]:
            acc["contribution_counts"][cclass] += 1
        acc["unique_adopted_total"] += _eval_metric_int(
            ev, "unique_adopted", "unique_adopted_ideas"
        )
        acc["fatal_flaws_total"] += _eval_metric_int(ev, "fatal_flaws")

        # Unified review metrics: only add denominator for spans where numerator is observed (P1-26)
        rm = schema.extract_review_metrics(ev)
        ft = rm["findings_total"]
        fh = rm["factual_hits"]
        af = rm["accepted_fixes"]
        if ft is not None:
            acc["findings_total"] += ft
            if ft > 0 and fh is not None:
                acc["factual_hits"] += fh
                acc["factual_denom"] += ft
            if ft > 0 and af is not None:
                acc["accepted_fixes"] += af
                acc["accepted_denom"] += ft


def _finalize_group(acc: dict[str, Any]) -> dict[str, Any]:
    run_count = len(acc["run_ids"])
    span_count = acc["span_count"]
    sorted_durs = sorted(acc["durations"])
    avg_dur = round(sum(sorted_durs) / len(sorted_durs), 2) if sorted_durs else None
    median_dur = round(statistics.median(sorted_durs), 2) if sorted_durs else None
    p90_dur = _percentile(sorted_durs, 90.0)
    straggler_rate = round(acc["straggler_count"] / span_count, 4) if span_count > 0 else 0.0

    outcome_counts = {o: 0 for o in schema.OUTCOMES}
    for out in acc["run_outcomes"].values():
        if out in outcome_counts:
            outcome_counts[out] += 1
    success_rate = (
        round(outcome_counts["completed"] / run_count, 4) if run_count > 0 else None
    )
    rework_rate = (
        round(len(acc["rework_run_ids"]) / run_count, 4) if run_count > 0 else None
    )

    factual_precision = (
        round(acc["factual_hits"] / acc["factual_denom"], 4)
        if acc["factual_denom"] > 0
        else None
    )
    review_acceptance_rate = (
        round(acc["accepted_fixes"] / acc["accepted_denom"], 4)
        if acc["accepted_denom"] > 0
        else None
    )
    avg_cache_hit_ratio = (
        round(sum(acc["cache_ratios"]) / len(acc["cache_ratios"]), 4)
        if acc["cache_ratios"]
        else None
    )
    tool_error_rate = (
        round(acc["tool_errors_total"] / acc["tool_calls_total"], 4)
        if acc["tool_calls_total"] > 0
        else None
    )

    row: dict[str, Any] = {
        "key": acc["key"],
        **acc["meta"],
        "run_count": run_count,
        "span_count": span_count,
        "sample_band": schema.sample_band(run_count),
        "avg_duration_s": avg_dur,
        "median_duration_s": median_dur,
        "p90_duration_s": p90_dur,
        "outcome_counts": outcome_counts,
        "success_rate": success_rate,
        "rework_rate": rework_rate,
        "straggler_count": acc["straggler_count"],
        "straggler_rate": straggler_rate,
        "contribution_counts": dict(acc["contribution_counts"]),
        "unique_adopted_total": acc["unique_adopted_total"],
        "fatal_flaws_total": acc["fatal_flaws_total"],
        "findings_total": acc["findings_total"],
        "factual_hits": acc["factual_hits"],
        "accepted_fixes": acc["accepted_fixes"],
        "factual_precision": factual_precision,
        "review_acceptance_rate": review_acceptance_rate,
        "review_precision": review_acceptance_rate,
        "avg_cache_hit_ratio": avg_cache_hit_ratio,
        "tool_error_rate": tool_error_rate,
    }
    return row


def rollup_ledger(
    root_dir: Path,
    group_by: str = "model",
    role: str | None = None,
    days: int | None = 90,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Strictly read-only cross-run aggregation grouped by ``model``, ``role``, or ``shape``."""
    if group_by not in ("model", "role", "shape"):
        raise ValueError(
            f"invalid group_by {group_by!r}; expected 'model', 'role', or 'shape'"
        )
    if role is not None and role not in schema.ROLES:
        raise ValueError(f"invalid role {role!r}; expected one of {schema.ROLES}")

    root = Path(root_dir)
    found, skipped = _scan_run_files(root)

    cutoff: datetime | None = None
    if days is not None and days > 0:
        ref = _to_utc(now) if now is not None else datetime.now(timezone.utc)
        cutoff = ref - timedelta(days=days)

    groups: dict[str, dict[str, Any]] = {}
    friction_acc: dict[str, dict[str, Any]] = {}
    included_run_ids: set[str] = set()
    runs_in_window = 0
    total_spans = 0

    for run_id, (_path, run) in sorted(found.items()):
        timing = run.get("timing") if isinstance(run.get("timing"), dict) else {}
        if cutoff is not None:
            started_dt = schema.parse_iso_ts(timing.get("started_at"))
            if started_dt is not None and _to_utc(started_dt) < cutoff:
                continue

        runs_in_window += 1
        outcome = str(run.get("outcome") or "completed")
        has_rework = _run_has_rework(run)

        actors = run.get("actors") if isinstance(run.get("actors"), list) else []
        actor_key_map: dict[str, str] = {}
        for actor in actors:
            if not isinstance(actor, dict):
                continue
            aid = actor.get("actor_id")
            if isinstance(aid, str) and aid:
                ck = actor.get("canonical_key") or schema.canonical_model_key(
                    str(actor.get("harness") or "other"),
                    actor.get("model"),
                    actor.get("effort"),
                )
                actor_key_map[aid] = str(ck)

        straggler_tails = _straggler_positive_tails(run)
        spans = run.get("spans") if isinstance(run.get("spans"), list) else []
        matching_spans: list[dict[str, Any]] = []
        for span in spans:
            if not isinstance(span, dict):
                continue
            if role is not None and span.get("role") != role:
                continue
            matching_spans.append(span)

        if role is not None and not matching_spans:
            continue

        included_run_ids.add(run_id)
        total_spans += len(matching_spans)

        if group_by == "shape":
            topology = run.get("topology") if isinstance(run.get("topology"), dict) else {}
            shape_sig = str(topology.get("shape_signature") or "").strip() or "unknown"
            acc = groups.get(shape_sig)
            if acc is None:
                acc = _new_group_acc(shape_sig, {"shape_signature": shape_sig})
                groups[shape_sig] = acc
            _record_run_meta(acc, run_id, outcome, has_rework)
            wall_s = timing.get("wall_s")
            if isinstance(wall_s, (int, float)) and not isinstance(wall_s, bool) and wall_s >= 0:
                acc["durations"].append(float(wall_s))
            for span in matching_spans:
                aid = str(span.get("actor_id") or "")
                is_straggler = (
                    span.get("is_straggler") is True
                    and straggler_tails.get((span.get("phase_id"), aid), 0.0) > 0.0
                )
                _accumulate_span(
                    acc,
                    run_id,
                    outcome,
                    has_rework,
                    span,
                    is_straggler,
                    record_span_duration=False,
                )
        else:
            for span in matching_spans:
                aid = str(span.get("actor_id") or "")
                canonical_key = actor_key_map.get(aid, "other:unknown")
                span_role = str(span.get("role") or "other")
                if group_by == "model":
                    gkey = canonical_key
                    meta = {"canonical_key": canonical_key}
                else:
                    gkey = f"{span_role} | {canonical_key}"
                    meta = {"role": span_role, "canonical_key": canonical_key}

                acc = groups.get(gkey)
                if acc is None:
                    acc = _new_group_acc(gkey, meta)
                    groups[gkey] = acc

                is_straggler = (
                    span.get("is_straggler") is True
                    and straggler_tails.get((span.get("phase_id"), aid), 0.0) > 0.0
                )
                _accumulate_span(
                    acc,
                    run_id,
                    outcome,
                    has_rework,
                    span,
                    is_straggler,
                    record_span_duration=True,
                )

        # Accumulate global friction across included runs
        friction_items = run.get("friction") if isinstance(run.get("friction"), list) else []
        for item in friction_items:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("category") or "").strip()
            if not cat:
                continue
            facc = friction_acc.get(cat)
            if facc is None:
                facc = {
                    "category": cat,
                    "run_ids": set(),
                    "occurrences": 0,
                    "est_wasted_s": 0.0,
                    "sample_summaries": [],
                    "backlog_actions": [],
                }
                friction_acc[cat] = facc
            facc["run_ids"].add(run_id)
            occ = item.get("occurrences")
            facc["occurrences"] += (
                _extract_nonneg_int(occ) if occ is not None else 1
            )
            wasted = item.get("est_wasted_s")
            if wasted is None:
                wasted = item.get("wasted_s")
            facc["est_wasted_s"] += _extract_nonneg_float(wasted)
            summary = str(item.get("summary") or "").strip()
            if summary and summary not in facc["sample_summaries"] and len(facc["sample_summaries"]) < 3:
                facc["sample_summaries"].append(summary)
            action = str(item.get("backlog_action") or item.get("action") or "").strip()
            if action and action not in facc["backlog_actions"] and len(facc["backlog_actions"]) < 3:
                facc["backlog_actions"].append(action)

    finalized_groups = [_finalize_group(acc) for acc in groups.values()]
    finalized_groups.sort(
        key=lambda row: (-row["run_count"], -row["span_count"], row["key"])
    )

    top_friction: list[dict[str, Any]] = []
    for facc in friction_acc.values():
        wasted_rounded = round(facc["est_wasted_s"], 2)
        if wasted_rounded.is_integer():
            wasted_val: int | float = int(wasted_rounded)
        else:
            wasted_val = wasted_rounded
        top_friction.append(
            {
                "category": facc["category"],
                "runs_affected": len(facc["run_ids"]),
                "occurrences": facc["occurrences"],
                "est_wasted_s": wasted_val,
                "sample_summaries": facc["sample_summaries"],
                "backlog_actions": facc["backlog_actions"],
            }
        )
    top_friction.sort(
        key=lambda row: (
            -row["occurrences"],
            -row["est_wasted_s"],
            -row["runs_affected"],
            row["category"],
        )
    )

    return {
        "root_dir": str(root),
        "group_by": group_by,
        "role_filter": role,
        "days": days,
        "total_runs": len(included_run_ids),
        "runs_in_window": runs_in_window,
        "total_spans": total_spans,
        "groups": finalized_groups,
        "top_friction": top_friction,
        "skipped_files": skipped,
    }

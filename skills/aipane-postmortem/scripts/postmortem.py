#!/usr/bin/env python3
"""Unified CLI entrypoint for aipane-postmortem (v1.0).

Pure Python 3.9+ stdlib only. Lazy-imports sibling modules from ``scripts/``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NoReturn

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import schema


class _PostmortemArgumentParser(argparse.ArgumentParser):
    """ArgumentParser returning EXIT_ERROR (1) on argument errors so exit 2 stays reserved for missing/ambiguous targets."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(schema.EXIT_ERROR, f"{self.prog}: error: {message}\n")


def _emit_json(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")


def _emit_error(message: str, *, as_json: bool, extra: dict[str, Any] | None = None) -> None:
    safe_msg = schema.sanitize_text(message) or "error"
    if as_json:
        body: dict[str, Any] = {"ok": False, "error": safe_msg}
        if extra:
            body.update(extra)
        _emit_json(body)
    else:
        sys.stderr.write(f"error: {safe_msg}\n")


def _load_run_file(run_arg: str) -> dict[str, Any]:
    if run_arg == "-":
        raw = sys.stdin.read()
    else:
        path = Path(run_arg).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"run file not found: {path}")
        raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("run JSON root must be an object")
    return data


def _month_bucket_from_run(run: dict[str, Any]) -> str:
    timing = run.get("timing")
    if isinstance(timing, dict):
        dt = schema.parse_iso_ts(timing.get("started_at"))
        if dt is not None:
            return f"{dt.year:04d}-{dt.month:02d}"
    run_id = str(run.get("run_id") or "")
    if len(run_id) >= 6 and run_id[:6].isdigit():
        return f"{run_id[:4]}-{run_id[4:6]}"
    return "unknown"


def _is_target_exit_2(exc: Exception, collect_mod: Any) -> bool:
    for cls in (
        schema.TargetNotFoundError,
        getattr(collect_mod, "TargetNotFoundError", None),
        getattr(collect_mod, "AmbiguousTargetError", None),
    ):
        if cls is not None and isinstance(exc, cls):
            return True
    return type(exc).__name__ in ("AmbiguousTargetError", "TargetNotFoundError")


def _cmd_collect(args: argparse.Namespace) -> int:
    try:
        import collect as collect_mod
    except Exception as exc:
        _emit_error(f"failed to import collector module: {exc}", as_json=args.json)
        return schema.EXIT_ERROR

    collection_cls = getattr(collect_mod, "CollectionError", None)

    try:
        run = collect_mod.collect_run(
            pane=args.pane,
            session=args.session,
            episode=args.episode,
            since=args.since,
            until=args.until,
            repos=args.repo,
            include=args.include,
        )
    except Exception as exc:
        if _is_target_exit_2(exc, collect_mod):
            raw_candidates = getattr(exc, "candidates", [])
            candidates = schema.sanitize_obj(raw_candidates) if raw_candidates else []
            if args.json:
                _emit_error(str(exc), as_json=True, extra={"candidates": candidates})
            else:
                safe_msg = schema.sanitize_text(str(exc)) or "target not found or ambiguous"
                sys.stderr.write(f"error: {safe_msg}\n")
                if candidates:
                    sys.stderr.write("candidates:\n")
                    for idx, cand in enumerate(candidates, 1):
                        sys.stderr.write(f"  {idx}. {cand}\n")
            return schema.EXIT_AMBIGUOUS
        if (collection_cls is not None and isinstance(exc, collection_cls)) or (
            type(exc).__name__ == "CollectionError"
        ):
            _emit_error(str(exc), as_json=args.json)
            return schema.EXIT_ERROR
        _emit_error(f"collect failed: {exc}", as_json=args.json)
        return schema.EXIT_ERROR

    # P1-02: Always sanitize secrets and $HOME / file://$HOME paths before writing drafts or stdout
    run = schema.sanitize_obj(run)

    run_id = str(run.get("run_id") or "")
    if args.out == "-":
        _emit_json(run)
        return schema.EXIT_OK

    if args.out:
        out_path = Path(args.out).expanduser()
    else:
        if not schema.is_safe_run_id(run_id):
            _emit_error("collector produced an unsafe run_id", as_json=args.json)
            return schema.EXIT_INVALID
        base_dir = (
            Path(args.out_dir).expanduser()
            if args.out_dir
            else schema.resolve_ledger_root() / "drafts"
        )
        try:
            out_path = schema.safe_child_path(base_dir, f"{run_id}.run.json")
        except ValueError as exc:
            _emit_error(f"unsafe output path: {exc}", as_json=args.json)
            return schema.EXIT_INVALID

    try:
        schema.atomic_write_json(out_path, run)
    except OSError as exc:
        _emit_error(f"failed to write {out_path}: {exc}", as_json=args.json)
        return schema.EXIT_ERROR

    timing = run.get("timing") or {}
    topology = run.get("topology") or {}
    receipt = {
        "ok": True,
        "run_id": run_id,
        "out_path": str(out_path),
        "wall_s": timing.get("wall_s"),
        "actors": len(run.get("actors") or []),
        "spans": len(run.get("spans") or []),
        "phases": len(topology.get("phases") or []),
        "candidates": len(run.get("candidates") or []),
        "coverage_gaps": run.get("coverage_gaps") or [],
    }
    if args.json:
        _emit_json(receipt)
    else:
        sys.stdout.write(
            f"Collected {run_id} ({schema.format_duration(timing.get('wall_s'))}, "
            f"{receipt['actors']} actors, {receipt['spans']} spans, {receipt['phases']} phases)\n"
            f"Draft written: {out_path}\n"
        )
        if receipt["coverage_gaps"]:
            sys.stdout.write(f"Coverage gaps: {len(receipt['coverage_gaps'])}\n")
    return schema.EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        run = _load_run_file(args.run)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _emit_error(str(exc), as_json=args.json)
        return schema.EXIT_ERROR

    ok, errors, warnings = schema.validate_run(run)
    raw_run_id = run.get("run_id")
    safe_run_id = (
        schema.sanitize_text(raw_run_id)
        if schema.is_safe_run_id(raw_run_id)
        else None
    )
    if args.json:
        _emit_json(
            {
                "ok": ok,
                "run_id": safe_run_id,
                "errors": errors,
                "warnings": warnings,
            }
        )
    else:
        status = "VALID" if ok else "INVALID"
        label = safe_run_id or args.run
        sys.stdout.write(f"{status}: {label}\n")
        for idx, err in enumerate(errors, 1):
            sys.stderr.write(f"  [error {idx}] {err}\n")
        for idx, warn in enumerate(warnings, 1):
            sys.stdout.write(f"  [warn {idx}] {warn}\n")

    return schema.EXIT_OK if ok else schema.EXIT_INVALID


def _cmd_commit(args: argparse.Namespace) -> int:
    import ledger as ledger_mod

    try:
        run = _load_run_file(args.run)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _emit_error(str(exc), as_json=args.json)
        return schema.EXIT_ERROR

    root_dir = schema.resolve_ledger_root(args.root)
    try:
        receipt = ledger_mod.commit_run(run, root_dir)
    except schema.ValidationError as exc:
        if args.json:
            _emit_json(
                {
                    "ok": False,
                    "error": "validation failed",
                    "errors": exc.errors,
                    "warnings": exc.warnings,
                }
            )
        else:
            sys.stderr.write("error: run validation failed\n")
            for idx, err in enumerate(exc.errors, 1):
                sys.stderr.write(f"  [error {idx}] {err}\n")
        return schema.EXIT_INVALID
    except OSError as exc:
        _emit_error(f"commit failed: {exc}", as_json=args.json)
        return schema.EXIT_ERROR

    if args.json:
        _emit_json({"ok": True, **receipt})
    else:
        sys.stdout.write(
            f"Committed {receipt['run_id']}\n"
            f"  run:   {receipt['run_path']}\n"
            f"  index: {receipt['index_path']}\n"
        )
        for warn in receipt.get("warnings") or []:
            sys.stdout.write(f"  [warn] {warn}\n")
    return schema.EXIT_OK


def _cmd_render(args: argparse.Namespace) -> int:
    try:
        run = _load_run_file(args.run)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _emit_error(str(exc), as_json=args.json)
        return schema.EXIT_ERROR

    # P0-02: Validate run document BEFORE creating directories, mirroring, or invoking render
    ok, errors, warnings = schema.validate_run(run)
    if not ok:
        if args.json:
            _emit_json(
                {
                    "ok": False,
                    "error": "validation failed",
                    "errors": errors,
                    "warnings": warnings,
                }
            )
        else:
            sys.stderr.write("error: run validation failed\n")
            for idx, err in enumerate(errors, 1):
                sys.stderr.write(f"  [error {idx}] {err}\n")
        return schema.EXIT_INVALID

    try:
        import render as render_mod
    except Exception as exc:
        _emit_error(f"failed to import render module: {exc}", as_json=args.json)
        return schema.EXIT_ERROR

    if args.out_dir:
        out_dir = Path(args.out_dir).expanduser()
    else:
        out_dir = (
            schema.resolve_ledger_root()
            / "reports"
            / _month_bucket_from_run(run)
        )

    report_dir = schema.resolve_report_mirror_dir(args.report_dir)
    prompt_out = Path(args.prompt_out).expanduser() if args.prompt_out else None
    missing_rast_cls = getattr(render_mod, "MissingRasterizerError", None)

    try:
        receipt = render_mod.render_run(
            run,
            out_dir,
            report_dir=report_dir,
            theme=args.theme,
            rasterizer=args.rasterizer,
            require_png=args.require_png,
            prompt_out=prompt_out,
        )
    except schema.ValidationError as exc:
        if args.json:
            _emit_json(
                {
                    "ok": False,
                    "error": "validation failed",
                    "errors": exc.errors,
                    "warnings": exc.warnings,
                }
            )
        else:
            sys.stderr.write("error: run validation failed\n")
            for idx, err in enumerate(exc.errors, 1):
                sys.stderr.write(f"  [error {idx}] {err}\n")
        return schema.EXIT_INVALID
    except Exception as exc:
        if (missing_rast_cls is not None and isinstance(exc, missing_rast_cls)) or (
            type(exc).__name__ == "MissingRasterizerError"
        ):
            _emit_error(str(exc), as_json=args.json)
            return schema.EXIT_NO_RASTERIZER
        _emit_error(f"render failed: {exc}", as_json=args.json)
        return schema.EXIT_ERROR

    if args.json:
        _emit_json({"ok": True, **receipt})
    else:
        sys.stdout.write(
            f"Rendered {run.get('run_id') or args.run}\n"
            f"  svg: {receipt.get('svg_path')}\n"
            f"  png: {receipt.get('png_path') or receipt.get('png_status')}\n"
            f"  md:  {receipt.get('md_path')}\n"
        )
        mirrors = receipt.get("mirror_paths") or []
        if mirrors:
            sys.stdout.write(f"  mirror: {', '.join(str(p) for p in mirrors)}\n")
        geom = receipt.get("geometry") or {}
        if geom:
            sys.stdout.write(
                f"  audit: {geom.get('width')}x{geom.get('height')} "
                f"mode={geom.get('density_mode')} "
                f"clipped={geom.get('clipped_labels')} "
                f"overlap={geom.get('overlapping_boxes')}\n"
            )
    return schema.EXIT_OK


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def _md_cell(value: Any) -> str:
    text = str(value if value is not None else "—")
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _print_rollup_human(summary: dict[str, Any]) -> None:
    total_runs = summary.get("total_runs", 0)
    group_by = summary.get("group_by", "model")
    days = summary.get("days")
    role_filter = summary.get("role_filter")

    header_parts = [
        f"group_by={group_by}",
        f"runs={total_runs}",
        f"spans={summary.get('total_spans', 0)}",
    ]
    if days is not None and days > 0:
        header_parts.append(f"days={days}")
    else:
        header_parts.append("days=all")
    if role_filter:
        header_parts.append(f"role={role_filter}")
    sys.stdout.write(f"Postmortem Rollup ({', '.join(header_parts)})\n")

    rebuilt = summary.get("rebuilt_index")
    if isinstance(rebuilt, dict):
        sys.stdout.write(
            f"Rebuilt index: {rebuilt.get('runs_indexed', 0)} run(s) -> {rebuilt.get('index_path')}\n"
        )

    groups = summary.get("groups") or []
    if not groups:
        sys.stdout.write("No matching runs found in ledger.\n")
        return

    if group_by == "role":
        sys.stdout.write(
            "\n| 序号 | Role | Model | Runs | Spans | Band | Avg | Median | P90 | Success | Rework | Straggler | Cache | ToolErr | FactPrec | AccRate |\n"
            "| ---: | :--- | :--- | ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        )
        for idx, row in enumerate(groups, 1):
            sys.stdout.write(
                f"| {idx} | {_md_cell(row.get('role'))} | {_md_cell(row.get('canonical_key'))} | "
                f"{row['run_count']} | {row['span_count']} | {_md_cell(row['sample_band'])} | "
                f"{schema.format_duration(row.get('avg_duration_s'))} | "
                f"{schema.format_duration(row.get('median_duration_s'))} | "
                f"{schema.format_duration(row.get('p90_duration_s'))} | "
                f"{_fmt_pct(row.get('success_rate'))} | {_fmt_pct(row.get('rework_rate'))} | "
                f"{_fmt_pct(row.get('straggler_rate'))} | {_fmt_pct(row.get('avg_cache_hit_ratio'))} | "
                f"{_fmt_pct(row.get('tool_error_rate'))} | {_fmt_pct(row.get('factual_precision'))} | "
                f"{_fmt_pct(row.get('review_acceptance_rate'))} |\n"
            )
    else:
        group_col = "Shape" if group_by == "shape" else "Model"
        sys.stdout.write(
            f"\n| 序号 | {group_col} | Runs | Spans | Band | Avg | Median | P90 | Success | Rework | Straggler | Cache | ToolErr | FactPrec | AccRate |\n"
            "| ---: | :--- | ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        )
        for idx, row in enumerate(groups, 1):
            sys.stdout.write(
                f"| {idx} | {_md_cell(row.get('key'))} | {row['run_count']} | {row['span_count']} | "
                f"{_md_cell(row['sample_band'])} | "
                f"{schema.format_duration(row.get('avg_duration_s'))} | "
                f"{schema.format_duration(row.get('median_duration_s'))} | "
                f"{schema.format_duration(row.get('p90_duration_s'))} | "
                f"{_fmt_pct(row.get('success_rate'))} | {_fmt_pct(row.get('rework_rate'))} | "
                f"{_fmt_pct(row.get('straggler_rate'))} | {_fmt_pct(row.get('avg_cache_hit_ratio'))} | "
                f"{_fmt_pct(row.get('tool_error_rate'))} | {_fmt_pct(row.get('factual_precision'))} | "
                f"{_fmt_pct(row.get('review_acceptance_rate'))} |\n"
            )

    friction = summary.get("top_friction") or []
    if friction:
        sys.stdout.write(
            "\nTop Friction (Pareto):\n"
            "| 序号 | Category | Occurrences | Runs | Est. Waste |\n"
            "| ---: | :--- | ---: | ---: | ---: |\n"
        )
        for idx, item in enumerate(friction, 1):
            sys.stdout.write(
                f"| {idx} | {_md_cell(item['category'])} | {item['occurrences']} | "
                f"{item['runs_affected']} | {schema.format_duration(item['est_wasted_s'])} |\n"
            )


def _cmd_rollup(args: argparse.Namespace) -> int:
    import ledger as ledger_mod

    root_dir = schema.resolve_ledger_root(args.root)
    rebuilt: dict[str, Any] | None = None
    if args.rebuild_index:
        try:
            rebuilt = ledger_mod.rebuild_index(root_dir)
        except OSError as exc:
            _emit_error(f"rebuild-index failed: {exc}", as_json=args.json)
            return schema.EXIT_ERROR

    try:
        summary = ledger_mod.rollup_ledger(
            root_dir,
            group_by=args.group_by,
            role=args.role,
            days=args.days,
        )
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), as_json=args.json)
        return schema.EXIT_ERROR

    if rebuilt is not None:
        summary["rebuilt_index"] = rebuilt

    if args.json:
        _emit_json(summary)
    else:
        _print_rollup_human(summary)
    return schema.EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = _PostmortemArgumentParser(
        prog="postmortem.py",
        description="Deterministic multi-agent postmortem telemetry, ledger, visualization, and rollup CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # collect
    p_collect = sub.add_parser(
        "collect",
        help="Collect deterministic telemetry from agent session logs into a draft run.json.",
    )
    p_collect.add_argument("--pane", default=None, help="Target tmux pane ID (e.g. %%372).")
    p_collect.add_argument(
        "--session",
        default=None,
        help="Target session ref (<harness>:<id> or bare session ID).",
    )
    p_collect.add_argument(
        "--episode",
        default="last",
        help="Episode selector: last, all, or <s0>:<s1> (default: last).",
    )
    p_collect.add_argument("--since", default=None, help="Start ISO-8601 timestamp override.")
    p_collect.add_argument("--until", default=None, help="End ISO-8601 timestamp override.")
    p_collect.add_argument(
        "--repo",
        action="extend",
        nargs="+",
        default=None,
        help="Git repo path(s) to inspect read-only.",
    )
    p_collect.add_argument(
        "--include",
        action="extend",
        nargs="+",
        default=None,
        help="Additional session ref(s) to include explicitly.",
    )
    out_group = p_collect.add_mutually_exclusive_group()
    out_group.add_argument(
        "--out",
        default=None,
        help="Output run.json path (use '-' for stdout).",
    )
    out_group.add_argument(
        "--out-dir",
        default=None,
        help="Directory to write <run_id>.run.json.",
    )
    p_collect.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_collect.set_defaults(func=_cmd_collect)

    # validate
    p_validate = sub.add_parser(
        "validate",
        help="Validate a run.json file against aipane.postmortem.run.v1.",
    )
    p_validate.add_argument("--run", required=True, help="Path to run.json (or '-' for stdin).")
    p_validate.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_validate.set_defaults(func=_cmd_validate)

    # commit
    p_commit = sub.add_parser(
        "commit",
        help="Validate, redact $HOME paths, write canonical runs/YYYY-MM/<run_id>.run.json, and upsert index.jsonl.",
    )
    p_commit.add_argument("--run", required=True, help="Path to run.json (or '-' for stdin).")
    p_commit.add_argument("--root", default=None, help="Ledger root directory override.")
    p_commit.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_commit.set_defaults(func=_cmd_commit)

    # render
    p_render = sub.add_parser(
        "render",
        help="Render 4-band SVG, optional 2x PNG, and Markdown report from a run.json.",
    )
    p_render.add_argument("--run", required=True, help="Path to run.json (or '-' for stdin).")
    p_render.add_argument("--out-dir", default=None, help="Output directory for .svg/.png/.md.")
    p_render.add_argument(
        "--report-dir",
        default=None,
        help="Optional mirror directory for report copy (overrides AIPANE_POSTMORTEM_REPORT_DIR).",
    )
    p_render.add_argument(
        "--theme",
        choices=("light", "dark"),
        default="light",
        help="Visual palette theme (default: light).",
    )
    p_render.add_argument(
        "--rasterizer",
        choices=("auto", "rsvg", "resvg", "chrome", "inkscape", "none"),
        default="auto",
        help="SVG-to-PNG rasterizer backend (default: auto).",
    )
    p_render.add_argument(
        "--require-png",
        action="store_true",
        help="Exit 4 if no rasterizer is available instead of degrading gracefully to SVG.",
    )
    p_render.add_argument(
        "--prompt-out",
        default=None,
        help="Optional path to export a grounded AI-poster brief.",
    )
    p_render.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_render.set_defaults(func=_cmd_render)

    # rollup
    p_rollup = sub.add_parser(
        "rollup",
        help="Run read-only cross-run rollup queries across the ledger.",
    )
    p_rollup.add_argument("--root", default=None, help="Ledger root directory override.")
    p_rollup.add_argument(
        "--group-by",
        choices=("model", "role", "shape"),
        default="model",
        help="Grouping axis (default: model).",
    )
    p_rollup.add_argument(
        "--role",
        choices=schema.ROLES,
        default=None,
        help="Filter spans to a single role.",
    )
    p_rollup.add_argument(
        "--days",
        type=int,
        default=90,
        help="Trailing window in days (0 for all time; default: 90).",
    )
    p_rollup.add_argument(
        "--rebuild-index",
        action="store_true",
        help="Rebuild index.jsonl from runs/**/*.run.json before rolling up.",
    )
    p_rollup.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_rollup.set_defaults(func=_cmd_rollup)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

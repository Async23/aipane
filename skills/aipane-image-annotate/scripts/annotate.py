#!/usr/bin/env python3
"""Unified CLI for aipane-image-annotate.

Subcommands:
  probe      Inspect base/sketch headers and enforce asymmetric fidelity gate (pure stdlib)
  clipboard  Extract lossless image from OS clipboard and run fidelity gate (pure stdlib)
  recent     List recent screenshot candidates without silently choosing (pure stdlib)
  propose    Detect rough sketch mark regions mapped to base pixel space (requires Pillow)
  snap       Snap rough pixel boxes to tight ink bounds (requires Pillow)
  render     Render declarative spec.json with tiled 4x SSAA + crops + verify (requires Pillow)
  verify     Disk re-read per-channel pixel integrity verification (requires Pillow)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, NoReturn, Sequence

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import intake  # noqa: E402
import locate  # noqa: E402
import render  # noqa: E402

VALID_ORIGINS = (
    "path",
    "clipboard-file",
    "clipboard-png",
    "clipboard-tiff",
    "clipboard-jpeg",
    "screenshot",
)

# BUG-25: Pre-bind signed integer boxes (`--box -5,0,10,20` -> `--box=-5,0,10,20`)
# so Python 3.9–3.13 argparse never misparses a leading negative coordinate as an option flag.
_SIGNED_BOX_RE = re.compile(r"^-?\d+,-?\d+,-?\d+,-?\d+$")


def _preprocess_argv(raw_argv: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    n = len(raw_argv)
    while i < n:
        tok = raw_argv[i]
        if tok == "--box" and i + 1 < n and _SIGNED_BOX_RE.match(raw_argv[i + 1]):
            out.append(f"--box={raw_argv[i + 1]}")
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


class _AnnotateArgError(Exception):
    """Internal exception raised by `_AnnotateArgumentParser.error()` so CLI arg errors exit 1."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _AnnotateArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass ensuring argument errors always map to exit code 1 (BUG-27)."""

    def error(self, message: str) -> NoReturn:
        raise _AnnotateArgError(message)


def _emit_json(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _emit_error(
    message: str,
    exit_code: int,
    as_json: bool,
    payload: dict[str, Any] | None = None,
) -> int:
    if as_json:
        out = dict(payload) if payload is not None else {"ok": False, "exit_code": exit_code}
        out.setdefault("ok", False)
        out.setdefault("exit_code", exit_code)
        if "error" not in out or out["error"] is None:
            out["error"] = message
        _emit_json(out)
    print(f"error (exit {exit_code}): {message}", file=sys.stderr)
    return exit_code


def _print_gate_dict_human(gate_dict: dict[str, Any]) -> None:
    base = gate_dict.get("base") or {}
    dims = f"{base.get('width')}x{base.get('height')}" if base.get("width") and base.get("height") else "unknown"
    print(f"status: {gate_dict.get('status')} (exit {gate_dict.get('exit_code')})")
    print(
        f"base:   {base.get('path')} [{base.get('format')} {dims}, "
        f"lossy={base.get('is_lossy')}, origin={gate_dict.get('origin')}]"
    )
    if base.get("sha256"):
        print(f"sha256: {base.get('sha256')}")
    sketch = gate_dict.get("sketch")
    if isinstance(sketch, dict):
        sdims = f"{sketch.get('width')}x{sketch.get('height')}" if sketch.get("width") and sketch.get("height") else "unknown"
        print(f"sketch: {sketch.get('path')} [{sketch.get('format')} {sdims}, lossy={sketch.get('is_lossy')}]")
    for r in gate_dict.get("hard_reasons") or []:
        print(f"  [REJECT] {r}", file=sys.stderr)
    for s in gate_dict.get("soft_signals") or []:
        print(f"  [WARN]   {s}")
    ok = bool(gate_dict.get("ok"))
    for rem in gate_dict.get("remediation") or []:
        print(f"  [FIX]    {rem}", file=sys.stderr if not ok else sys.stdout)


def _print_gate_human(gate: intake.GateResult) -> None:
    _print_gate_dict_human(gate.to_dict())


def _cmd_probe(args: argparse.Namespace, as_json: bool) -> int:
    gate = intake.evaluate_fidelity_gate(
        args.base,
        sketch_path=args.sketch,
        origin=args.origin,
        allow_lossy=args.allow_lossy,
    )
    if as_json:
        _emit_json(gate.to_dict())
    else:
        _print_gate_human(gate)
    if not gate.ok and as_json and gate.hard_reasons:
        print(f"error (exit {gate.exit_code}): {'; '.join(gate.hard_reasons)}", file=sys.stderr)
    return gate.exit_code


def _cmd_clipboard(args: argparse.Namespace, as_json: bool) -> int:
    # BUG-2/BUG-4/BUG-11: extract_clipboard_image runs the fidelity gate on a temp file
    # and atomically replaces --out only on success (never clobbering existing --out on failure).
    clip = intake.extract_clipboard_image(args.out, allow_lossy=args.allow_lossy)
    existing_gate = clip.get("gate")

    if not clip.get("ok"):
        code = int(clip.get("exit_code") or intake.EXIT_CAPTURE_FAILED)
        err = clip.get("error") or "No usable image found in clipboard"
        payload = {
            "ok": False,
            "exit_code": code,
            "origin": clip.get("origin"),
            "source_path": clip.get("source_file"),
            "saved_path": clip.get("saved_path"),
            "saved_sha256": clip.get("saved_sha256"),
            "converted_from_tiff": bool(clip.get("converted_from_tiff", False)),
            "probe": existing_gate,
            "error": err,
        }
        if clip.get("source_gate") is not None:
            payload["source_gate"] = clip["source_gate"]
        return _emit_error(err, code, as_json, payload=payload)

    saved_path = clip["saved_path"]
    origin = clip.get("origin") or "clipboard-png"

    if isinstance(existing_gate, dict):
        gate_dict = dict(existing_gate)
        gate_ok = bool(gate_dict.get("ok", False))
        gate_exit = int(gate_dict.get("exit_code", intake.EXIT_OK if gate_ok else intake.EXIT_GATE_REJECTED))
        hard_reasons = list(gate_dict.get("hard_reasons") or [])
    else:
        gate = intake.evaluate_fidelity_gate(
            saved_path,
            origin=origin,
            allow_lossy=args.allow_lossy,
        )
        gate_dict = gate.to_dict()
        gate_ok = gate.ok
        gate_exit = gate.exit_code
        hard_reasons = list(gate.hard_reasons)

    saved_sha256 = clip.get("saved_sha256")
    if not saved_sha256 and isinstance(gate_dict.get("base"), dict):
        saved_sha256 = gate_dict["base"].get("sha256")
    if saved_sha256 and isinstance(gate_dict.get("base"), dict):
        gate_base = dict(gate_dict["base"])
        gate_base["sha256"] = saved_sha256
        if saved_path:
            gate_base["path"] = saved_path
        gate_dict["base"] = gate_base

    result: dict[str, Any] = {
        "ok": gate_ok,
        "exit_code": gate_exit,
        "origin": origin,
        "source_path": clip.get("source_file"),
        "saved_path": saved_path,
        "saved_sha256": saved_sha256,
        "converted_from_tiff": bool(clip.get("converted_from_tiff", False)),
        "probe": gate_dict,
    }
    if clip.get("source_gate") is not None:
        result["source_gate"] = clip["source_gate"]
    if as_json:
        _emit_json(result)
    else:
        print(f"saved:  {saved_path} (origin={origin})")
        if saved_sha256:
            print(f"sha256: {saved_sha256}")
        if clip.get("source_file"):
            print(f"source: {clip['source_file']}")
        _print_gate_dict_human(gate_dict)
    if not gate_ok and hard_reasons:
        print(f"error (exit {gate_exit}): {'; '.join(hard_reasons)}", file=sys.stderr)
    return gate_exit


def _cmd_recent(args: argparse.Namespace, as_json: bool) -> int:
    res = intake.list_recent_screenshots(
        directory=args.dir,
        limit=args.limit,
        minutes=args.minutes,
    )
    candidates = res.get("candidates") or []
    if not res.get("ok") or len(candidates) == 0:
        err = res.get("error") or f"No screenshot candidates found in {res.get('directory', '')}"
        payload = {
            "ok": False,
            "exit_code": intake.EXIT_CAPTURE_FAILED,
            "directory": res.get("directory"),
            "candidates": candidates,
            "error": err,
        }
        return _emit_error(err, intake.EXIT_CAPTURE_FAILED, as_json, payload=payload)

    out = {
        "ok": True,
        "exit_code": intake.EXIT_OK,
        "directory": res.get("directory"),
        "count": len(candidates),
        "candidates": candidates,
    }
    if as_json:
        _emit_json(out)
    else:
        print(f"directory: {out['directory']} ({len(candidates)} candidate(s))")
        for idx, c in enumerate(candidates, start=1):
            dims = f"{c.get('width')}x{c.get('height')}" if c.get("width") else "?"
            print(
                f"  {idx}. {c.get('path')}  [{c.get('format')} {dims}, "
                f"{c.get('size_bytes')}B, {c.get('mtime_iso')}]"
            )
    return intake.EXIT_OK


def _cmd_propose(args: argparse.Namespace, as_json: bool) -> int:
    gate = intake.evaluate_fidelity_gate(
        args.base,
        sketch_path=args.sketch,
        origin="path",
        allow_lossy=args.allow_lossy,
    )
    if not gate.ok:
        err = "; ".join(gate.hard_reasons) or "Base image rejected by fidelity gate"
        return _emit_error(
            err,
            gate.exit_code,
            as_json,
            payload={"ok": False, "exit_code": gate.exit_code, "gate": gate.to_dict()},
        )

    try:
        res = locate.propose_regions(args.base, args.sketch)
    except locate.LocateError as exc:
        return _emit_error(str(exc), exc.exit_code, as_json)

    res["ok"] = True
    res["exit_code"] = intake.EXIT_OK
    res["gate"] = gate.to_dict()

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if as_json:
        _emit_json(res)
    else:
        b = res["base"]
        sk = res["sketch"]
        sc = res["scale"]
        print(
            f"base: {b['width']}x{b['height']} | sketch: {sk['width']}x{sk['height']} "
            f"| scale: ({sc['sx']}, {sc['sy']}) | proposals: {len(res['proposals'])}"
        )
        for p in res["proposals"]:
            print(
                f"  {p['id']}: bbox={p['bbox']} kind={p['kind_guess']} "
                f"rgb={p['dominant_rgb']} area={p['area']}"
            )
    return intake.EXIT_OK


def _load_regions_file(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise locate.LocateError(
            f"Failed to read regions file '{path}': {exc}",
            exit_code=intake.EXIT_ERROR,
        ) from exc

    if isinstance(raw, dict):
        if isinstance(raw.get("proposals"), list):
            items = raw["proposals"]
        elif isinstance(raw.get("regions"), list):
            items = raw["regions"]
        else:
            raise locate.LocateError(
                f"Regions JSON object in '{path}' must contain 'proposals' or 'regions' list",
                exit_code=intake.EXIT_ERROR,
            )
    elif isinstance(raw, list):
        items = raw
    else:
        raise locate.LocateError(
            f"Unsupported regions JSON root type in '{path}'",
            exit_code=intake.EXIT_ERROR,
        )

    parsed: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        if isinstance(item, (list, tuple)) and len(item) == 4:
            parsed.append({"id": f"r{idx}", "box": [int(round(v)) for v in item]})
        elif isinstance(item, dict):
            box = item.get("box") or item.get("bbox")
            if not (isinstance(box, (list, tuple)) and len(box) == 4):
                raise locate.LocateError(
                    f"Region #{idx} in '{path}' missing 4-element 'box' or 'bbox'",
                    exit_code=intake.EXIT_ERROR,
                )
            parsed.append(
                {
                    "id": str(item.get("id") or f"r{idx}"),
                    "box": [int(round(v)) for v in box],
                    "mode": item.get("mode"),
                    "search_pad": item.get("search_pad"),
                }
            )
        else:
            raise locate.LocateError(
                f"Invalid region #{idx} in '{path}'",
                exit_code=intake.EXIT_ERROR,
            )
    return parsed


def _cmd_snap(args: argparse.Namespace, as_json: bool) -> int:
    if not args.box and not args.regions:
        return _emit_error(
            "snap requires at least one --box X0,Y0,X1,Y1 or --regions PATH",
            intake.EXIT_ERROR,
            as_json,
        )

    gate = intake.evaluate_fidelity_gate(
        args.base,
        origin="path",
        allow_lossy=args.allow_lossy,
    )
    if not gate.ok:
        err = "; ".join(gate.hard_reasons) or "Base image rejected by fidelity gate"
        return _emit_error(
            err,
            gate.exit_code,
            as_json,
            payload={"ok": False, "exit_code": gate.exit_code, "gate": gate.to_dict()},
        )

    try:
        targets: list[dict[str, Any]] = []
        if args.regions:
            targets.extend(_load_regions_file(Path(args.regions)))
        if args.box:
            for idx, b_str in enumerate(args.box, start=1):
                targets.append({"id": f"b{idx}", "box": locate.parse_box_arg(b_str)})

        Image, _, _, _ = locate._require_pil()
        with Image.open(args.base) as opened:
            locate.load_image_checked(opened, args.base, error_cls=locate.LocateError)
            # BUG-1 & BUG-21: Shared decoder preserves sub-8-bit gray tRNS + RGBA transparency
            base_img, _ = locate.decode_image_with_transparency(opened, source_path=args.base)

        is_single = (args.regions is None) and (len(targets) == 1)
        if is_single:
            t = targets[0]
            res = locate.snap_region(
                base_img,
                t["box"],
                mode=t.get("mode") or args.mode,
                search_pad=t.get("search_pad") if t.get("search_pad") is not None else args.search_pad,
            )
            if as_json:
                _emit_json(res)
            else:
                print(
                    f"mode={res['mode']} snapped={res['snapped']} "
                    f"input={res['input_box']} -> snapped={res['snapped_box']} "
                    f"bg={res['bg_rgb']} ink={res['ink_pixels']}"
                )
                if "tokens" in res:
                    print(f"tokens ({len(res['tokens'])}): {res['tokens']}")
            return intake.EXIT_OK

        results: list[dict[str, Any]] = []
        for t in targets:
            r = locate.snap_region(
                base_img,
                t["box"],
                mode=t.get("mode") or args.mode,
                search_pad=t.get("search_pad") if t.get("search_pad") is not None else args.search_pad,
            )
            r["id"] = t["id"]
            results.append(r)
        out = {
            "ok": True,
            "exit_code": intake.EXIT_OK,
            "base": str(args.base),
            "mode": args.mode,
            "count": len(results),
            "results": results,
        }
        if as_json:
            _emit_json(out)
        else:
            for r in results:
                print(
                    f"  {r['id']}: {r['input_box']} -> {r['snapped_box']} "
                    f"(snapped={r['snapped']}, ink={r['ink_pixels']})"
                )
        return intake.EXIT_OK
    except locate.LocateError as exc:
        return _emit_error(str(exc), exc.exit_code, as_json)


def _cmd_render(args: argparse.Namespace, as_json: bool) -> int:
    try:
        manifest = render.render_spec(
            args.spec,
            args.out_dir,
            allow_lossy=args.allow_lossy,
        )
    except render.RenderError as exc:
        return _emit_error(str(exc), exc.exit_code, as_json, payload=exc.payload)

    if as_json:
        _emit_json(manifest)
    else:
        v = manifest["verification"]
        out_info = manifest["output"]
        print(f"output:   {out_info['path']} ({v['output_size'][0]}x{v['output_size'][1]} {out_info['mode']})")
        print(f"resolved: {manifest['resolved_path']}")
        print(f"manifest: {manifest['manifest_path']}")
        print(
            f"verify:   ok={v['ok']} outside_changed={v['outside_changed_pixels']} "
            f"total_changed={v['total_changed_pixels']} checks={len(manifest['checks'])}"
        )
        for w in manifest.get("warnings", []):
            print(f"  [WARN] {w}")
    return intake.EXIT_OK


def _cmd_verify(args: argparse.Namespace, as_json: bool) -> int:
    # BUG-12: Load resolved.json first and enforce recorded base.sha256 in fidelity gate
    try:
        resolved_doc = json.loads(Path(args.resolved).read_text(encoding="utf-8"))
        if not isinstance(resolved_doc, dict):
            raise ValueError("resolved.json root must be a JSON object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return _emit_error(f"Failed to read resolved.json '{args.resolved}': {exc}", intake.EXIT_ERROR, as_json)

    base_meta = resolved_doc.get("base")
    expected_sha256 = base_meta.get("sha256") if isinstance(base_meta, dict) else None
    if not isinstance(expected_sha256, str) or not expected_sha256.strip():
        expected_sha256 = None

    gate = intake.evaluate_fidelity_gate(
        args.base,
        origin="path",
        allow_lossy=args.allow_lossy,
        expected_sha256=expected_sha256,
    )
    if not gate.ok:
        err = "; ".join(gate.hard_reasons) or "Base image rejected by fidelity gate"
        return _emit_error(
            err,
            gate.exit_code,
            as_json,
            payload={"ok": False, "exit_code": gate.exit_code, "gate": gate.to_dict()},
        )

    try:
        res = render.verify_output(args.base, args.output, resolved_doc)
    except render.RenderError as exc:
        return _emit_error(str(exc), exc.exit_code, as_json, payload=exc.payload)
    except OSError as exc:
        return _emit_error(f"Failed to load inputs for verify: {exc}", intake.EXIT_ERROR, as_json)

    if not res["ok"]:
        err = res.get("error") or "Pixel integrity verification failed"
        return _emit_error(err, int(res["exit_code"]), as_json, payload=res)

    if as_json:
        _emit_json(res)
    else:
        print(
            f"verify: ok=True size={res['output_size'][0]}x{res['output_size'][1]} "
            f"channels={','.join(res['channels_checked'])} "
            f"outside_changed={res['outside_changed_pixels']} "
            f"total_changed={res['total_changed_pixels']}"
        )
        for w in res.get("warnings", []):
            print(f"  [WARN] {w}")
    return intake.EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = _AnnotateArgumentParser(
        prog="annotate.py",
        description="Lossless screenshot annotation CLI with fidelity gate, ink snap, tiled 4x SSAA render, and pixel verification.",
    )
    parser.add_argument(
        "--json",
        dest="json_global",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON on stdout",
    )

    sub = parser.add_subparsers(
        dest="command",
        required=True,
        parser_class=_AnnotateArgumentParser,
    )

    def add_json_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--json",
            dest="json_sub",
            action="store_true",
            default=False,
            help="Emit machine-readable JSON on stdout",
        )

    # 1. probe
    p_probe = sub.add_parser("probe", help="Inspect base/sketch headers and run fidelity gate")
    p_probe.add_argument("--base", required=True, help="Path to original base image")
    p_probe.add_argument("--sketch", default=None, help="Optional path to user rough sketch image")
    p_probe.add_argument(
        "--origin",
        default="path",
        choices=VALID_ORIGINS,
        help="Source provenance of base image",
    )
    p_probe.add_argument(
        "--allow-lossy",
        action="store_true",
        default=False,
        help="Waive lossy JPEG/WebP base rejection only when user confirmed original is lossy",
    )
    add_json_flag(p_probe)

    # 2. clipboard
    p_clip = sub.add_parser("clipboard", help="Extract lossless image from OS clipboard")
    p_clip.add_argument("--out", required=True, help="Destination path for extracted image")
    p_clip.add_argument("--allow-lossy", action="store_true", default=False)
    add_json_flag(p_clip)

    # 3. recent
    p_recent = sub.add_parser("recent", help="List recent screenshot candidates")
    p_recent.add_argument("--dir", default=None, help="Override screenshot directory")
    p_recent.add_argument("--limit", type=int, default=10, help="Maximum candidates to return")
    p_recent.add_argument(
        "--minutes",
        type=int,
        default=None,
        help="Only include files modified within the last M minutes",
    )
    add_json_flag(p_recent)

    # 4. propose
    p_prop = sub.add_parser("propose", help="Detect rough sketch annotations mapped to base pixels")
    p_prop.add_argument("--base", required=True, help="Path to original base image")
    p_prop.add_argument("--sketch", required=True, help="Path to rough sketch image")
    p_prop.add_argument("--out", default=None, help="Optional path to write proposals JSON")
    p_prop.add_argument("--allow-lossy", action="store_true", default=False)
    add_json_flag(p_prop)

    # 5. snap
    p_snap = sub.add_parser("snap", help="Snap rough box(es) to tight ink bounds")
    p_snap.add_argument("--base", required=True, help="Path to original base image")
    p_snap.add_argument(
        "--box",
        action="append",
        default=None,
        help="Pixel box X0,Y0,X1,Y1 (repeatable)",
    )
    p_snap.add_argument(
        "--regions",
        default=None,
        help="Path to proposals or regions JSON for batch snapping",
    )
    p_snap.add_argument(
        "--mode",
        default="ink-union",
        choices=locate.VALID_SNAP_MODES,
        help="Ink snap mode",
    )
    p_snap.add_argument("--search-pad", type=int, default=None, help="Search window expansion in px")
    p_snap.add_argument("--allow-lossy", action="store_true", default=False)
    add_json_flag(p_snap)

    # 6. render
    p_render = sub.add_parser("render", help="Render spec.json with tiled 4x SSAA and verify")
    p_render.add_argument("--spec", required=True, help="Path to declarative spec.json")
    p_render.add_argument("--out-dir", required=True, help="Output directory for artifacts")
    p_render.add_argument("--allow-lossy", action="store_true", default=False)
    add_json_flag(p_render)

    # 7. verify
    p_ver = sub.add_parser("verify", help="Standalone disk re-read per-channel pixel verification")
    p_ver.add_argument("--base", required=True, help="Path to original base image")
    p_ver.add_argument("--output", required=True, help="Path to annotated PNG output")
    p_ver.add_argument("--resolved", required=True, help="Path to resolved.json")
    p_ver.add_argument("--allow-lossy", action="store_true", default=False)
    add_json_flag(p_ver)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = _preprocess_argv(list(sys.argv[1:] if argv is None else argv))
    as_json_hint = "--json" in raw_argv
    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except _AnnotateArgError as exc:
        return _emit_error(exc.message, intake.EXIT_ERROR, as_json_hint)

    as_json = bool(getattr(args, "json_global", False) or getattr(args, "json_sub", False))

    dispatch = {
        "probe": _cmd_probe,
        "clipboard": _cmd_clipboard,
        "recent": _cmd_recent,
        "propose": _cmd_propose,
        "snap": _cmd_snap,
        "render": _cmd_render,
        "verify": _cmd_verify,
    }
    try:
        return dispatch[args.command](args, as_json)
    except Exception as exc:
        return _emit_error(f"Unexpected error: {exc}", intake.EXIT_ERROR, as_json)


if __name__ == "__main__":
    raise SystemExit(main())

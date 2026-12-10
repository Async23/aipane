#!/usr/bin/env python3
"""Sketch-to-base coordinate mapping, diff proposals, adaptive snap-to-ink, and group alignment.

Pure Python 3.9+ stdlib helpers can be imported and tested without Pillow.
Image analysis functions (`propose_regions`, `snap_region`) lazily import Pillow
and fail with exit code 5 (`EXIT_MISSING_DEPENDENCY`) when Pillow is unavailable.
"""

from __future__ import annotations

from collections import deque
from fractions import Fraction
import math
from pathlib import Path
import statistics
import sys
from typing import Any, Sequence

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

try:
    import intake as _intake

    EXIT_OK = _intake.EXIT_OK
    EXIT_ERROR = _intake.EXIT_ERROR
    EXIT_GATE_REJECTED = _intake.EXIT_GATE_REJECTED
    EXIT_CAPTURE_FAILED = _intake.EXIT_CAPTURE_FAILED
    EXIT_ALIGNMENT_FAILED = _intake.EXIT_ALIGNMENT_FAILED
    EXIT_MISSING_DEPENDENCY = _intake.EXIT_MISSING_DEPENDENCY
    EXIT_VERIFY_FAILED = _intake.EXIT_VERIFY_FAILED
except ImportError:
    EXIT_OK = 0
    EXIT_ERROR = 1
    EXIT_GATE_REJECTED = 2
    EXIT_CAPTURE_FAILED = 3
    EXIT_ALIGNMENT_FAILED = 4
    EXIT_MISSING_DEPENDENCY = 5
    EXIT_VERIFY_FAILED = 6

VALID_SNAP_MODES = ("none", "ink-union", "ink-line", "ink-token")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_ALPHA_MODES = ("RGBA", "LA", "PA", "RGBa", "La")


def is_missing_decoder_error(exc: BaseException) -> bool:
    """Return True if an OSError indicates a missing native image codec/decoder (BUG-11)."""
    if not isinstance(exc, OSError):
        return False
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "decoder",
            "codec",
            "compression",
            "webp",
            "cannot decode",
            "not available",
            "unsupported",
        )
    )


def load_image_checked(img: Any, path: str | Path | None = None, *, error_cls: type[Exception] | None = None) -> None:
    """Call `img.load()`, translating missing codec/libtiff decoder failures into exit code 5 (BUG-11)."""
    cls = error_cls if error_cls is not None else LocateError
    try:
        img.load()
    except OSError as exc:
        if is_missing_decoder_error(exc):
            loc = f" '{path}'" if path else ""
            raise cls(
                f"Unable to decode image{loc} due to missing Pillow/libtiff codec support ({exc}). "
                "Install a Pillow/libtiff build with WebP support or losslessly convert to PNG first.",
                exit_code=EXIT_MISSING_DEPENDENCY,
            ) from exc
        raise cls(f"Failed to decode image '{path or ''}': {exc}", exit_code=EXIT_ERROR) from exc


class LocateError(Exception):
    """Structured error carrying a uniform CLI exit code."""

    def __init__(self, message: str, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _require_pil() -> tuple[Any, Any, Any, Any]:
    """Lazily import Pillow modules or fail with EXIT_MISSING_DEPENDENCY."""
    try:
        from PIL import Image, ImageChops, ImageFilter, ImageOps
    except ImportError as exc:
        raise LocateError(
            "Pillow is required for image analysis/snapping. "
            "Install it with: python3 -m pip install pillow",
            exit_code=EXIT_MISSING_DEPENDENCY,
        ) from exc
    return Image, ImageChops, ImageFilter, ImageOps


def _resampling(image_mod: Any, name: str) -> Any:
    resampling = getattr(image_mod, "Resampling", image_mod)
    return getattr(resampling, name)


def _image_has_transparency(img: Any) -> bool:
    """Return True if a Pillow image carries an alpha mode or PNG/GIF tRNS transparency (BUG-16).

    Explicitly checks alpha modes instead of `'A' in img.getbands()` so opaque CIELAB TIFFs
    (`mode == 'LAB'`, bands `('L', 'A', 'B')`) are never misclassified as having alpha.
    """
    return img.mode in _ALPHA_MODES or "transparency" in img.info


def _read_png_ihdr_depth_and_color(source_path: str | Path | None) -> tuple[int | None, int | None]:
    """Read raw PNG IHDR (bit_depth, color_type) from a file path if it is a PNG."""
    if not source_path:
        return None, None
    try:
        with open(source_path, "rb") as fh:
            head = fh.read(26)
    except OSError:
        return None, None
    if len(head) < 26 or head[:8] != _PNG_SIG or head[12:16] != b"IHDR":
        return None, None
    bit_depth = head[24]
    color_type = head[25]
    return bit_depth, color_type


def decode_image_with_transparency(
    img: Any,
    *,
    source_path: str | Path | None = None,
    force_rgba: bool = False,
) -> tuple[Any, bool]:
    """Decode an opened Pillow image into RGB or RGBA while accurately honoring sub-8-bit gray tRNS.

    Pillow leaves `info['transparency']` as the unscaled 1/2/4-bit sample for sub-8-bit grayscale
    PNGs (`IHDR color_type=0, bit_depth in (1,2,4)`) while expanding pixel data to 8-bit `L`, so
    naive `.convert('RGBA')` misses the color-key match (BUG-1). This shared helper scales
    `trns` via `(255 * trns) // ((1 << bit_depth) - 1)` before building the alpha band.
    """
    Image, _, _, _ = _require_pil()
    has_alpha = _image_has_transparency(img)
    eff_path = source_path if source_path is not None else getattr(img, "filename", None)

    if img.mode == "L" and isinstance(img.info.get("transparency"), int):
        bd, ct = _read_png_ihdr_depth_and_color(eff_path)
        if ct == 0 and bd in (1, 2, 4):
            trns_raw = int(img.info["transparency"])
            max_sample = (1 << bd) - 1
            if 0 <= trns_raw <= max_sample:
                scaled_trns = (255 * trns_raw) // max_sample
                alpha = img.point(lambda p, k=scaled_trns: 0 if p == k else 255)
                rgba = Image.merge("RGBA", (img, img, img, alpha))
                for k, v in img.info.items():
                    if k != "transparency":
                        rgba.info[k] = v
                return rgba, True

    if has_alpha or force_rgba:
        out = img if img.mode == "RGBA" else img.convert("RGBA")
        return out, has_alpha
    out = img if img.mode == "RGB" else img.convert("RGB")
    return out, False


# ---------------------------------------------------------------------------
# Pure stdlib geometry, validation, and group alignment helpers
# ---------------------------------------------------------------------------


def parse_box_arg(raw: str) -> list[int]:
    """Parse 'X0,Y0,X1,Y1' into a validated half-open integer box [x0, y0, x1, y1]."""
    cleaned = raw.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    parts = [p.strip() for p in cleaned.split(",")]
    if len(parts) != 4:
        raise LocateError(
            f"Invalid box '{raw}': expected 4 comma-separated integers X0,Y0,X1,Y1",
            exit_code=EXIT_ERROR,
        )
    try:
        vals = [int(p) for p in parts]
    except ValueError as exc:
        raise LocateError(
            f"Invalid box '{raw}': all coordinates must be integers",
            exit_code=EXIT_ERROR,
        ) from exc
    x0, y0, x1, y1 = vals
    if x1 <= x0 or y1 <= y0:
        raise LocateError(
            f"Invalid box '{raw}': require x1 > x0 and y1 > y0",
            exit_code=EXIT_ERROR,
        )
    return [x0, y0, x1, y1]


def clamp_box(box: Sequence[int | float], base_size: tuple[int, int]) -> list[int]:
    """Intersect half-open box [x0, y0, x1, y1) with canvas [0, 0, bw, bh).

    Raises LocateError(exit_code=EXIT_ERROR) when the box is inverted or has an empty
    intersection with the canvas (never clamps an out-of-bounds box into a 1px edge strip).
    """
    bw, bh = int(base_size[0]), int(base_size[1])
    if bw <= 0 or bh <= 0:
        raise LocateError(
            f"Invalid base image size: {base_size}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    if len(box) != 4:
        raise LocateError(f"Box must have 4 coordinates, got {len(box)}", exit_code=EXIT_ERROR)
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    if x1 <= x0 or y1 <= y0:
        raise LocateError(
            f"Empty or inverted box [{x0}, {y0}, {x1}, {y1}]",
            exit_code=EXIT_ERROR,
        )
    ix0 = max(0, x0)
    iy0 = max(0, y0)
    ix1 = min(bw, x1)
    iy1 = min(bh, y1)
    if ix1 <= ix0 or iy1 <= iy0:
        raise LocateError(
            f"Box [{x0}, {y0}, {x1}, {y1}] does not intersect canvas {bw}x{bh}",
            exit_code=EXIT_ERROR,
        )
    return [ix0, iy0, ix1, iy1]


def validate_aspect_ratio(
    base_size: tuple[int, int],
    sketch_size: tuple[int, int],
    tol: float = 0.01,
) -> dict[str, float]:
    """Verify sketch and base aspect ratios agree within exact rational tolerance `tol`."""
    bw, bh = int(base_size[0]), int(base_size[1])
    sw, sh = int(sketch_size[0]), int(sketch_size[1])
    if bw <= 0 or bh <= 0 or sw <= 0 or sh <= 0:
        raise LocateError(
            f"Image dimensions must be positive: base={base_size}, sketch={sketch_size}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    base_ar = Fraction(bw, bh)
    sketch_ar = Fraction(sw, sh)
    rel_diff = abs(base_ar - sketch_ar) / base_ar
    tol_frac = Fraction(str(tol))
    if rel_diff > tol_frac:
        raise LocateError(
            f"Sketch-to-base aspect ratio mismatch: base={bw}x{bh} ({float(base_ar):.5f}) "
            f"vs sketch={sw}x{sh} ({float(sketch_ar):.5f}), "
            f"rel_diff={float(rel_diff):.4%} > {tol:.2%}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    return {
        "sx": bw / sw,
        "sy": bh / sh,
        "base_aspect": float(base_ar),
        "sketch_aspect": float(sketch_ar),
        "rel_diff": float(rel_diff),
    }


def _scale_box_direct(
    box: Sequence[float | int],
    src_size: tuple[int, int],
    dst_size: tuple[int, int],
) -> list[int]:
    """Linearly scale box from `src_size` to `dst_size` without re-validating aspect ratio."""
    sw, sh = int(src_size[0]), int(src_size[1])
    dw, dh = int(dst_size[0]), int(dst_size[1])
    x0, y0, x1, y1 = (float(v) for v in box)
    sx = dw / float(sw)
    sy = dh / float(sh)
    bx0 = max(0, min(dw - 1, int(round(x0 * sx))))
    by0 = max(0, min(dh - 1, int(round(y0 * sy))))
    bx1 = max(bx0 + 1, min(dw, int(round(x1 * sx))))
    by1 = max(by0 + 1, min(dh, int(round(y1 * sy))))
    return [bx0, by0, bx1, by1]


def map_box_to_base(
    box: Sequence[float | int],
    sketch_size: tuple[int, int],
    base_size: tuple[int, int],
    *,
    tol: float = 0.01,
) -> list[int]:
    """Map a half-open box [x0, y0, x1, y1) from sketch coordinates to base integer pixels."""
    if len(box) != 4:
        raise LocateError(f"Expected 4 coordinates in box, got {len(box)}", exit_code=EXIT_ERROR)
    validate_aspect_ratio(base_size, sketch_size, tol=tol)
    x0, y0, x1, y1 = (float(v) for v in box)
    if x1 <= x0 or y1 <= y0:
        raise LocateError(
            f"Invalid sketch box {list(box)}: require x1 > x0 and y1 > y0",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    return _scale_box_direct(box, sketch_size, base_size)


def norm_to_pixel_box(
    norm_box: Sequence[float | int],
    base_size: tuple[int, int],
) -> list[int]:
    """Map normalized [nx0, ny0, nx1, ny1] in [0.0, 1.0] to base integer pixels [x0, y0, x1, y1)."""
    bw, bh = int(base_size[0]), int(base_size[1])
    if bw <= 0 or bh <= 0:
        raise LocateError(f"Invalid base size: {base_size}", exit_code=EXIT_ALIGNMENT_FAILED)
    if len(norm_box) != 4:
        raise LocateError(
            f"norm_box must have 4 numbers, got {len(norm_box)}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    try:
        nx0, ny0, nx1, ny1 = (float(v) for v in norm_box)
    except (TypeError, ValueError) as exc:
        raise LocateError(
            f"norm_box values must be numeric: {norm_box}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        ) from exc
    if any(math.isnan(v) or math.isinf(v) or v < 0.0 or v > 1.0 for v in (nx0, ny0, nx1, ny1)):
        raise LocateError(
            f"norm_box values must lie in [0.0, 1.0]: {list(norm_box)}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    if nx1 <= nx0 or ny1 <= ny0:
        raise LocateError(
            f"norm_box must satisfy nx1 > nx0 and ny1 > ny0: {list(norm_box)}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    x0 = max(0, min(bw - 1, int(round(nx0 * bw))))
    y0 = max(0, min(bh - 1, int(round(ny0 * bh))))
    x1 = max(x0 + 1, min(bw, int(round(nx1 * bw))))
    y1 = max(y0 + 1, min(bh, int(round(ny1 * bh))))
    return [x0, y0, x1, y1]


def norm_to_pixel_point(
    norm_pt: Sequence[float | int],
    base_size: tuple[int, int],
) -> list[int]:
    """Map normalized point [nx, ny] in [0.0, 1.0] to base integer pixels [x, y]."""
    bw, bh = int(base_size[0]), int(base_size[1])
    if bw <= 0 or bh <= 0:
        raise LocateError(f"Invalid base size: {base_size}", exit_code=EXIT_ALIGNMENT_FAILED)
    if len(norm_pt) != 2:
        raise LocateError(
            f"Normalized point must have 2 numbers, got {len(norm_pt)}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    try:
        nx, ny = float(norm_pt[0]), float(norm_pt[1])
    except (TypeError, ValueError) as exc:
        raise LocateError(
            f"Normalized point values must be numeric: {norm_pt}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        ) from exc
    if any(math.isnan(v) or math.isinf(v) or v < 0.0 or v > 1.0 for v in (nx, ny)):
        raise LocateError(
            f"Normalized point values must lie in [0.0, 1.0]: {list(norm_pt)}",
            exit_code=EXIT_ALIGNMENT_FAILED,
        )
    x = max(0, min(bw - 1, int(round(nx * bw))))
    y = max(0, min(bh - 1, int(round(ny * bh))))
    return [x, y]


def box_to_norm(box: Sequence[int | float], base_size: tuple[int, int]) -> list[float]:
    """Convert pixel box [x0, y0, x1, y1) to rounded normalized [nx0, ny0, nx1, ny1]."""
    bw, bh = int(base_size[0]), int(base_size[1])
    if bw <= 0 or bh <= 0:
        raise LocateError(f"Invalid base size: {base_size}", exit_code=EXIT_ALIGNMENT_FAILED)
    x0, y0, x1, y1 = box
    return [
        round(float(x0) / bw, 6),
        round(float(y0) / bh, 6),
        round(float(x1) / bw, 6),
        round(float(y1) / bh, 6),
    ]


def expand_padding(
    padding: int | Sequence[int] | None,
    default_pad: tuple[int, int] = (0, 0),
) -> tuple[int, int, int, int]:
    """Normalize padding spec (None | int | [px, py] | [l, t, r, b]) to (left, top, right, bottom)."""
    if padding is None:
        return (int(default_pad[0]), int(default_pad[1]), int(default_pad[0]), int(default_pad[1]))
    if isinstance(padding, bool):
        raise LocateError("padding cannot be a boolean", exit_code=EXIT_ERROR)
    if isinstance(padding, int):
        if padding < 0:
            raise LocateError(f"padding must be >= 0, got {padding}", exit_code=EXIT_ERROR)
        return (padding, padding, padding, padding)
    if isinstance(padding, (list, tuple)):
        if len(padding) == 2:
            px, py = int(padding[0]), int(padding[1])
            if px < 0 or py < 0:
                raise LocateError(f"padding values must be >= 0: {padding}", exit_code=EXIT_ERROR)
            return (px, py, px, py)
        if len(padding) == 4:
            vals = tuple(int(v) for v in padding)
            if any(v < 0 for v in vals):
                raise LocateError(f"padding values must be >= 0: {padding}", exit_code=EXIT_ERROR)
            return (vals[0], vals[1], vals[2], vals[3])
    raise LocateError(
        f"Invalid padding {padding!r}: expected int, [px, py], or [left, top, right, bottom]",
        exit_code=EXIT_ERROR,
    )


def apply_padding(
    box: Sequence[int],
    padding: tuple[int, int, int, int],
    base_size: tuple[int, int],
) -> list[int]:
    """Expand [x0, y0, x1, y1) outward by (left, top, right, bottom) and clamp to canvas."""
    bw, bh = int(base_size[0]), int(base_size[1])
    pl, pt, pr, pb = padding
    x0 = max(0, int(box[0]) - pl)
    y0 = max(0, int(box[1]) - pt)
    x1 = min(bw, int(box[2]) + pr)
    y1 = min(bh, int(box[3]) + pb)
    return clamp_box([x0, y0, x1, y1], (bw, bh))


def apply_group_alignment(
    items: list[dict[str, Any]],
    groups: dict[str, dict[str, Any]] | None,
    base_size: tuple[int, int],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Apply deterministic group alignment (`align_left`, `align_right`, `equal_height`).

    Same-column anti-overlap uses pre-padding `raw_box` (when present, else `box`) to distinguish
    separate adjacent rows from intentionally layered same-row marks (BUG-19), preventing
    equal_height/padding collisions between neighboring rows while preserving raw target spans.
    """
    bw, bh = int(base_size[0]), int(base_size[1])
    out: list[dict[str, Any]] = []
    for item in items:
        copied = dict(item)
        if "box" in copied and copied["box"] is not None:
            copied["box"] = [int(v) for v in copied["box"]]
        if "raw_box" in copied and copied["raw_box"] is not None:
            copied["raw_box"] = [int(v) for v in copied["raw_box"]]
        out.append(copied)

    warnings: list[str] = []
    if not groups:
        return out, warnings

    by_group: dict[str, list[int]] = {}
    for idx, item in enumerate(out):
        gname = item.get("group")
        if gname and item.get("box") is not None:
            if gname not in groups:
                warnings.append(
                    f"Item '{item.get('id', idx)}' references undefined group '{gname}'"
                )
                continue
            by_group.setdefault(gname, []).append(idx)

    for gname, indices in by_group.items():
        if len(indices) < 2:
            continue
        cfg = groups.get(gname) or {}
        align_left = bool(cfg.get("align_left", False))
        align_right = bool(cfg.get("align_right", False))
        equal_height = bool(cfg.get("equal_height", False))

        orig_boxes = {idx: list(out[idx]["box"]) for idx in indices}
        raw_boxes = {
            idx: list(out[idx]["raw_box"]) if out[idx].get("raw_box") is not None else list(orig_boxes[idx])
            for idx in indices
        }

        if align_left:
            min_x0 = min(orig_boxes[i][0] for i in indices)
            for i in indices:
                out[i]["box"][0] = min_x0

        if align_right:
            max_x1 = max(orig_boxes[i][2] for i in indices)
            for i in indices:
                out[i]["box"][2] = max_x1

        if equal_height:
            max_h = max(orig_boxes[i][3] - orig_boxes[i][1] for i in indices)
            for i in indices:
                _, oy0, _, oy1 = orig_boxes[i]
                cy = (oy0 + oy1) / 2.0
                ny0 = int(round(cy - max_h / 2.0))
                ny1 = ny0 + max_h
                if ny0 < 0:
                    ny1 = min(bh, ny1 - ny0)
                    ny0 = 0
                if ny1 > bh:
                    ny0 = max(0, ny0 - (ny1 - bh))
                    ny1 = bh
                out[i]["box"][1] = ny0
                out[i]["box"][3] = ny1

            # BUG-19: Use pre-padding raw_box to distinguish separate adjacent rows from
            # intentionally layered marks on the same row.
            sorted_idx = sorted(indices, key=lambda i: (raw_boxes[i][1], raw_boxes[i][0]))
            for pos_a in range(len(sorted_idx)):
                ia = sorted_idx[pos_a]
                for pos_b in range(pos_a + 1, len(sorted_idx)):
                    ib = sorted_idx[pos_b]
                    ra = raw_boxes[ia]
                    rb = raw_boxes[ib]
                    # Only guard pairs whose pre-padding raw targets are vertically separate
                    if ra[3] > rb[1]:
                        continue
                    ba = out[ia]["box"]
                    bb = out[ib]["box"]
                    if min(ba[2], bb[2]) <= max(ba[0], bb[0]):
                        continue
                    if ba[3] > bb[1]:
                        mid = (ra[3] + rb[1]) // 2
                        new_a_y1 = max(ra[3], min(ba[3], mid))
                        new_b_y0 = min(rb[1], max(bb[1], mid))
                        if new_a_y1 > new_b_y0:
                            new_a_y1 = ra[3]
                            new_b_y0 = rb[1]
                        ba[3] = new_a_y1
                        bb[1] = new_b_y0
                        id_a = out[ia].get("id", str(ia))
                        id_b = out[ib].get("id", str(ib))
                        warnings.append(
                            f"group '{gname}': clamped equal_height between '{id_a}' and '{id_b}' "
                            f"to prevent same-column vertical overlap"
                        )

        for i in indices:
            out[i]["box"] = clamp_box(out[i]["box"], (bw, bh))

    return out, warnings


# ---------------------------------------------------------------------------
# Pillow-backed sketch proposal detection & adaptive snap-to-ink
# ---------------------------------------------------------------------------


def _hist_percentile(hist: Sequence[int], frac: float) -> int:
    """Return value in 0..255 at cumulative fraction `frac` of a 256-bin histogram."""
    total = sum(hist)
    if total <= 0:
        return 0
    target = total * frac
    acc = 0
    for val, count in enumerate(hist):
        acc += count
        if acc >= target:
            return val
    return 255


def _hist_robust_noise(hist: Sequence[int], cap: int) -> int:
    """Estimate background noise floor using median + 2*MAD from a 256-bin histogram."""
    total = sum(hist)
    if total <= 0:
        return 0
    med = _hist_percentile(hist, 0.50)
    dev_hist = [0] * 256
    for val, count in enumerate(hist):
        if count:
            dev_hist[abs(val - med)] += count
    mad = _hist_percentile(dev_hist, 0.50)
    return min(cap, med + 2 * mad)


def _connected_components_rle(
    group_bytes: bytes,
    raw_bytes: bytes,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    """Fast row run-length union-find connected components on `group_bytes`,
    accumulating exact tight bounds and pixel lists from `raw_bytes`.
    """
    parent: list[int] = []

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> int:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
                return ra
            parent[ra] = rb
            return rb
        return ra

    row_runs: list[list[tuple[int, int, int]]] = [[] for _ in range(height)]
    prev_runs: list[tuple[int, int, int]] = []

    for y in range(height):
        row_off = y * width
        row_slice = group_bytes[row_off : row_off + width]
        if not any(row_slice):
            prev_runs = []
            continue

        cur_runs: list[tuple[int, int, int]] = []
        x = 0
        while x < width:
            if row_slice[x]:
                x0 = x
                x += 1
                while x < width and row_slice[x]:
                    x += 1
                lbl = len(parent)
                parent.append(lbl)
                cur_runs.append((x0, x, lbl))
            else:
                x += 1

        pi = 0
        plen = len(prev_runs)
        for rx0, rx1, rlbl in cur_runs:
            while pi < plen and prev_runs[pi][1] < rx0:
                pi += 1
            j = pi
            while j < plen and prev_runs[j][0] <= rx1:
                union(rlbl, prev_runs[j][2])
                j += 1

        row_runs[y] = cur_runs
        prev_runs = cur_runs

    comps: dict[int, dict[str, Any]] = {}
    for y in range(height):
        runs = row_runs[y]
        if not runs:
            continue
        row_off = y * width
        for rx0, rx1, rlbl in runs:
            root = find(rlbl)
            for x in range(rx0, rx1):
                if raw_bytes[row_off + x]:
                    c = comps.get(root)
                    if c is None:
                        comps[root] = {
                            "min_x": x,
                            "min_y": y,
                            "max_x": x,
                            "max_y": y,
                            "count": 1,
                            "pixels": [(x, y)],
                        }
                    else:
                        if x < c["min_x"]:
                            c["min_x"] = x
                        if x > c["max_x"]:
                            c["max_x"] = x
                        if y < c["min_y"]:
                            c["min_y"] = y
                        if y > c["max_y"]:
                            c["max_y"] = y
                        c["count"] += 1
                        c["pixels"].append((x, y))

    return list(comps.values())


def _classify_component(comp: dict[str, Any]) -> str:
    """Heuristically classify a diff component into 'frame', 'highlight', or 'stroke'."""
    x0, y0 = comp["min_x"], comp["min_y"]
    x1, y1 = comp["max_x"] + 1, comp["max_y"] + 1
    w = x1 - x0
    h = y1 - y0
    bbox_area = max(1, w * h)
    count = comp["count"]
    fill_ratio = count / bbox_area

    ix0 = x0 + w * 0.25
    ix1 = x1 - w * 0.25
    iy0 = y0 + h * 0.25
    iy1 = y1 - h * 0.25
    inner_area = max(1.0, (ix1 - ix0) * (iy1 - iy0))

    band_x = max(2.0, w * 0.2)
    band_y = max(2.0, h * 0.2)
    inner_hits = 0
    top_hits = 0
    bot_hits = 0
    left_hits = 0
    right_hits = 0
    for px, py in comp["pixels"]:
        if ix0 <= px < ix1 and iy0 <= py < iy1:
            inner_hits += 1
        if py < y0 + band_y:
            top_hits += 1
        if py >= y1 - band_y:
            bot_hits += 1
        if px < x0 + band_x:
            left_hits += 1
        if px >= x1 - band_x:
            right_hits += 1

    inner_density = inner_hits / inner_area

    if fill_ratio >= 0.55 or (fill_ratio >= 0.45 and inner_density >= 0.45):
        return "highlight"

    min_edge_hits = max(2, int(round(min(w, h) * 0.15)))
    encloses_box = (
        w >= 14
        and h >= 14
        and inner_density < 0.25
        and top_hits >= min_edge_hits
        and bot_hits >= min_edge_hits
        and left_hits >= min_edge_hits
        and right_hits >= min_edge_hits
    )
    if encloses_box:
        return "frame"
    return "stroke"


def _dominant_rgb_for_component(
    comp: dict[str, Any],
    sketch_rgb: Any,
    energy_bytes: bytes,
    width: int,
) -> list[int]:
    """Compute robust median RGB of the strongest diff pixels in a component."""
    pixels = comp["pixels"]
    if not pixels:
        return [220, 38, 38]

    step = max(1, len(pixels) // 600)
    sampled = pixels[::step]
    scored = [(energy_bytes[py * width + px], px, py) for px, py in sampled]
    scored.sort(key=lambda t: t[0], reverse=True)
    top_n = max(1, len(scored) // 2)
    pix_access = sketch_rgb.load()
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    for _, px, py in scored[:top_n]:
        r, g, b = pix_access[px, py]
        rs.append(r)
        gs.append(g)
        bs.append(b)
    return [
        int(round(statistics.median(rs))),
        int(round(statistics.median(gs))),
        int(round(statistics.median(bs))),
    ]


def _estimate_sketch_backdrop_rgb(
    base_alpha_at_work: Any,
    sketch_work_rgb: Any,
    sketch_work_alpha: Any | None,
) -> tuple[int, int, int]:
    """Infer the visible RGB backdrop under transparent regions of `base` from `sketch`."""
    ww, wh = sketch_work_rgb.size
    ba = base_alpha_at_work.tobytes()
    srgb = sketch_work_rgb.tobytes()
    sa = sketch_work_alpha.tobytes() if sketch_work_alpha is not None else None

    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []

    total = ww * wh
    step = max(1, total // 2500)
    for i in range(0, total, step):
        if ba[i] == 0 and (sa is None or sa[i] >= 250):
            off = i * 3
            rs.append(srgb[off])
            gs.append(srgb[off + 1])
            bs.append(srgb[off + 2])

    if not rs:
        for x in range(0, ww, max(1, ww // 200)):
            for y in (0, wh - 1):
                if sa is None or sa[y * ww + x] >= 250:
                    off = (y * ww + x) * 3
                    rs.append(srgb[off])
                    gs.append(srgb[off + 1])
                    bs.append(srgb[off + 2])
        for y in range(0, wh, max(1, wh // 200)):
            for x in (0, ww - 1):
                if sa is None or sa[y * ww + x] >= 250:
                    off = (y * ww + x) * 3
                    rs.append(srgb[off])
                    gs.append(srgb[off + 1])
                    bs.append(srgb[off + 2])

    if not rs:
        return (255, 255, 255)
    return (
        int(round(statistics.median(rs))),
        int(round(statistics.median(gs))),
        int(round(statistics.median(bs))),
    )


def _apply_exif_orientation(img: Any, orientation: int, image_mod: Any) -> Any:
    """Apply a single EXIF/XMP orientation transform (2..8) cleanly without double-transposing."""
    transpose_enum = getattr(image_mod, "Transpose", image_mod)
    mapping = {
        2: getattr(transpose_enum, "FLIP_LEFT_RIGHT"),
        3: getattr(transpose_enum, "ROTATE_180"),
        4: getattr(transpose_enum, "FLIP_TOP_BOTTOM"),
        5: getattr(transpose_enum, "TRANSPOSE"),
        6: getattr(transpose_enum, "ROTATE_270"),
        7: getattr(transpose_enum, "TRANSVERSE"),
        8: getattr(transpose_enum, "ROTATE_90"),
    }
    op = mapping.get(int(orientation))
    if op is None:
        return img
    return img.transpose(op)


def _premultiply_rgba_image(img_rgba: Any, image_mod: Any) -> tuple[Any, Any]:
    """Return `(premultiplied_rgb_img, alpha_band_l)` for an RGBA image (BUG-13)."""
    raw = img_rgba.tobytes()
    n = len(raw) // 4
    rgb_out = bytearray(n * 3)
    for i in range(n):
        off4 = i * 4
        a = raw[off4 + 3]
        if a == 255:
            off3 = i * 3
            rgb_out[off3] = raw[off4]
            rgb_out[off3 + 1] = raw[off4 + 1]
            rgb_out[off3 + 2] = raw[off4 + 2]
        elif a > 0:
            off3 = i * 3
            rgb_out[off3] = (raw[off4] * a) // 255
            rgb_out[off3 + 1] = (raw[off4 + 1] * a) // 255
            rgb_out[off3 + 2] = (raw[off4 + 2] * a) // 255
    pm_rgb = image_mod.frombytes("RGB", img_rgba.size, bytes(rgb_out))
    return pm_rgb, img_rgba.getchannel("A")


def propose_regions(
    base_path: str | Path,
    sketch_path: str | Path,
    *,
    tol: float = 0.01,
    min_area_ratio: float = 0.00004,
) -> dict[str, Any]:
    """Detect user-drawn annotation proposals on `sketch_path` and map to `base_path` pixel boxes."""
    Image, ImageChops, ImageFilter, ImageOps = _require_pil()
    base_p = Path(base_path)
    sketch_p = Path(sketch_path)

    with Image.open(base_p) as b_raw:
        load_image_checked(b_raw, base_p, error_cls=LocateError)
        base_size = b_raw.size
        base_loaded, base_has_alpha = decode_image_with_transparency(b_raw, source_path=base_p)

    with Image.open(sketch_p) as s_raw:
        # BUG-14: Handle both native EXIF orientation AND XMP-only sketch orientation
        # with at most ONE transpose total.
        try:
            native_ori = s_raw.getexif().get(274)
        except Exception:
            native_ori = None
        if native_ori is None:
            tag_v2 = getattr(s_raw, "tag_v2", None)
            if tag_v2 is not None:
                try:
                    native_ori = tag_v2.get(274)
                except Exception:
                    native_ori = None

        load_image_checked(s_raw, sketch_p, error_cls=LocateError)
        if native_ori not in (None, 1):
            s_transposed = ImageOps.exif_transpose(s_raw)
        else:
            xmp_ori = None
            try:
                xmp_ori = _intake.inspect_image_header(sketch_p).exif_orientation
            except Exception:
                xmp_ori = None
            if xmp_ori in (2, 3, 4, 5, 6, 7, 8):
                s_transposed = _apply_exif_orientation(s_raw, xmp_ori, Image)
            else:
                s_transposed = s_raw
        sketch_size = s_transposed.size
        sketch_loaded, sketch_has_alpha = decode_image_with_transparency(
            s_transposed, source_path=sketch_p
        )

    scale = validate_aspect_ratio(base_size, sketch_size, tol=tol)
    sw, sh = sketch_size

    max_work_pixels = 1_500_000
    if sw * sh > max_work_pixels:
        factor = math.sqrt(max_work_pixels / float(sw * sh))
        work_size = (max(1, int(round(sw * factor))), max(1, int(round(sh * factor))))
        sketch_work_raw = sketch_loaded.resize(work_size, _resampling(Image, "LANCZOS"))
    else:
        work_size = (sw, sh)
        sketch_work_raw = sketch_loaded

    base_work_raw = base_loaded.resize(work_size, _resampling(Image, "LANCZOS"))
    ww, wh = work_size

    def env_diff(bc: Any, sc: Any) -> Any:
        lo = bc.filter(ImageFilter.MinFilter(3))
        hi = bc.filter(ImageFilter.MaxFilter(3))
        return ImageChops.add(ImageChops.subtract(sc, hi), ImageChops.subtract(lo, sc))

    # BUG-13: When BOTH base and sketch carry alpha, compare premultiplied RGBA + alpha directly
    # so opaque strokes drawn on a transparent sketch are never mistaken for the backdrop color!
    # Exception: if `sketch` is an opaque-everywhere RGBA (e.g., flattened screenshot of a
    # transparent base saved as 32-bit RGBA with alpha=255 everywhere and >=10% transparent base),
    # treat sketch as opaque RGB and composite base onto the inferred backdrop.
    alpha_diff: Any | None = None
    sketch_effectively_opaque = False
    if base_has_alpha and sketch_has_alpha:
        sa_min, _ = sketch_work_raw.getchannel("A").getextrema()
        if sa_min >= 250:
            ba_bytes = base_work_raw.getchannel("A").tobytes()
            base_trans_frac = ba_bytes.count(0) / float(max(1, len(ba_bytes)))
            if base_trans_frac >= 0.10:
                sketch_effectively_opaque = True

    if base_has_alpha and sketch_has_alpha and not sketch_effectively_opaque:
        base_work, base_a = _premultiply_rgba_image(base_work_raw, Image)
        sketch_work, sketch_a = _premultiply_rgba_image(sketch_work_raw, Image)
        alpha_diff = env_diff(base_a, sketch_a)
        sketch_rgb_for_color = sketch_work_raw.convert("RGB")
    elif base_has_alpha and (not sketch_has_alpha or sketch_effectively_opaque):
        sketch_rgb_tmp = sketch_work_raw.convert("RGB") if sketch_has_alpha else sketch_work_raw
        backdrop = _estimate_sketch_backdrop_rgb(
            base_work_raw.getchannel("A"), sketch_rgb_tmp, None
        )
        bg_tile = Image.new("RGBA", work_size, (*backdrop, 255))
        base_work = Image.alpha_composite(bg_tile, base_work_raw).convert("RGB")
        sketch_work = sketch_rgb_tmp
        sketch_rgb_for_color = sketch_work
    elif not base_has_alpha and sketch_has_alpha:
        bg_tile_s = base_work_raw.convert("RGBA")
        sketch_work = Image.alpha_composite(bg_tile_s, sketch_work_raw).convert("RGB")
        base_work = base_work_raw
        sketch_rgb_for_color = sketch_work
    else:
        base_work = base_work_raw
        sketch_work = sketch_work_raw
        sketch_rgb_for_color = sketch_work

    by, bcb, bcr = base_work.convert("YCbCr").split()
    sy, scb, scr = sketch_work.convert("YCbCr").split()

    dy = env_diff(by, sy)
    if alpha_diff is not None:
        dy = ImageChops.lighter(dy, alpha_diff)
    dcb = env_diff(bcb, scb)
    dcr = env_diff(bcr, scr)
    dchroma = ImageChops.add(dcb, dcr)

    noise_c = _hist_robust_noise(dchroma.histogram(), cap=8)
    noise_y = _hist_robust_noise(dy.histogram(), cap=14)
    t_chroma = max(12, min(28, int(round(noise_c * 2.5 + 12))))
    t_luma = max(26, min(48, int(round(noise_y * 2.5 + 24))))

    chroma_mask = dchroma.point(lambda p, t=t_chroma: 255 if p >= t else 0)
    luma_mask = dy.point(lambda p, t=t_luma: 255 if p >= t else 0)
    raw_mask = ImageChops.lighter(chroma_mask, luma_mask)

    group_mask = raw_mask.filter(ImageFilter.MaxFilter(3))

    energy_img = ImageChops.lighter(dchroma, dy)
    raw_bytes = raw_mask.tobytes()
    group_bytes = group_mask.tobytes()
    energy_bytes = energy_img.tobytes()

    raw_comps = _connected_components_rle(group_bytes, raw_bytes, ww, wh)

    min_pixels = max(12, int(round(ww * wh * min_area_ratio)))
    kept: list[dict[str, Any]] = []
    for comp in raw_comps:
        cw = comp["max_x"] - comp["min_x"] + 1
        ch = comp["max_y"] - comp["min_y"] + 1
        if comp["count"] < min_pixels or (cw < 4 and ch < 4):
            continue
        wbox = [comp["min_x"], comp["min_y"], comp["max_x"] + 1, comp["max_y"] + 1]
        base_box = _scale_box_direct(wbox, work_size, base_size)
        bx0, by0, bx1, by1 = base_box
        kept.append(
            {
                "bbox": base_box,
                "norm_bbox": box_to_norm(base_box, base_size),
                "area": (bx1 - bx0) * (by1 - by0),
                "kind_guess": _classify_component(comp),
                "dominant_rgb": _dominant_rgb_for_component(comp, sketch_rgb_for_color, energy_bytes, ww),
                "_sort": (by0 // 16, bx0, by0),
            }
        )

    kept.sort(key=lambda item: item["_sort"])
    proposals: list[dict[str, Any]] = []
    for idx, item in enumerate(kept, start=1):
        proposals.append(
            {
                "id": f"p{idx}",
                "bbox": item["bbox"],
                "norm_bbox": item["norm_bbox"],
                "area": item["area"],
                "kind_guess": item["kind_guess"],
                "dominant_rgb": item["dominant_rgb"],
            }
        )

    return {
        "base": {"path": str(base_p), "width": base_size[0], "height": base_size[1]},
        "sketch": {"path": str(sketch_p), "width": sketch_size[0], "height": sketch_size[1]},
        "scale": {"sx": round(scale["sx"], 6), "sy": round(scale["sy"], 6)},
        "proposals": proposals,
    }


def _crop_bytes_for_snap(
    img: Any,
    rect: tuple[int, int, int, int],
    n_ch: int,
) -> bytes:
    """Return raw crop bytes; for RGBA (`n_ch == 4`), premultiply RGB by alpha (BUG-16).

    Premultiplied `(r*a//255, g*a//255, b*a//255, a)` cleanly distinguishes transparent black
    from opaque black while completely eliminating hidden RGB noise in alpha==0 pixels.
    """
    raw = img.crop(rect).tobytes()
    if n_ch != 4:
        return raw
    out = bytearray(len(raw))
    for off in range(0, len(raw), 4):
        a = raw[off + 3]
        if a == 255:
            out[off] = raw[off]
            out[off + 1] = raw[off + 1]
            out[off + 2] = raw[off + 2]
            out[off + 3] = 255
        elif a > 0:
            out[off] = (raw[off] * a) // 255
            out[off + 1] = (raw[off + 1] * a) // 255
            out[off + 2] = (raw[off + 2] * a) // 255
            out[off + 3] = a
        # a == 0 stays (0, 0, 0, 0)
    return bytes(out)


def _strip_stats(
    img: Any,
    rect: tuple[int, int, int, int],
    n_ch: int,
) -> tuple[float, tuple[int, ...], float] | None:
    """Compute (total_channel_variance, median_tuple, p90_max_channel_dev) for an RGB or RGBA strip."""
    x0, y0, x1, y1 = rect
    if x1 <= x0 or y1 <= y0:
        return None
    raw = _crop_bytes_for_snap(img, (x0, y0, x1, y1), n_ch)
    n = len(raw) // n_ch
    if n <= 0:
        return None
    chans = [list(raw[c::n_ch]) for c in range(n_ch)]
    var = 0.0
    meds: list[int] = []
    for ch in chans:
        mean = sum(ch) / n
        var += sum((v - mean) ** 2 for v in ch) / n
        meds.append(int(round(statistics.median(ch))))
    med = tuple(meds)
    devs = sorted(
        max(abs(chans[c][i] - med[c]) for c in range(n_ch))
        for i in range(n)
    )
    # Robust MAD (50th-percentile deviation) resists stray glyphs overlapping the outer ring
    mad = float(devs[n // 2])
    return var, med, mad


def _input_perimeter_pixels(
    img: Any,
    input_box: tuple[int, int, int, int],
    n_ch: int,
) -> list[tuple[int, ...]]:
    """Sample premultiplied pixel tuples along the 1px inner perimeter of `input_box`."""
    ix0, iy0, ix1, iy1 = input_box
    w = ix1 - ix0
    h = iy1 - iy0
    if w <= 0 or h <= 0:
        return []
    raw = _crop_bytes_for_snap(img, (ix0, iy0, ix1, iy1), n_ch)
    pts: list[tuple[int, ...]] = []
    for x in range(w):
        o_top = x * n_ch
        pts.append(tuple(raw[o_top : o_top + n_ch]))
        if h > 1:
            o_bot = ((h - 1) * w + x) * n_ch
            pts.append(tuple(raw[o_bot : o_bot + n_ch]))
    for y in range(1, h - 1):
        o_l = (y * w) * n_ch
        pts.append(tuple(raw[o_l : o_l + n_ch]))
        if w > 1:
            o_r = (y * w + w - 1) * n_ch
            pts.append(tuple(raw[o_r : o_r + n_ch]))
    return pts


def _estimate_local_background(
    img: Any,
    search_box: tuple[int, int, int, int],
    input_box: tuple[int, int, int, int],
    n_ch: int,
) -> tuple[tuple[int, ...], float]:
    """Estimate local background (RGB or premultiplied RGBA) via lowest-variance 4px outer ring."""
    bw, bh = img.size
    ix0, iy0, ix1, iy1 = input_box
    ring = 4

    top_rect = (ix0, max(0, iy0 - ring), ix1, iy0)
    if top_rect[3] <= top_rect[1]:
        top_rect = (ix0, iy0, ix1, min(iy1, iy0 + ring))

    bot_rect = (ix0, iy1, ix1, min(bh, iy1 + ring))
    if bot_rect[3] <= bot_rect[1]:
        bot_rect = (ix0, max(iy0, iy1 - ring), ix1, iy1)

    left_rect = (max(0, ix0 - ring), iy0, ix0, iy1)
    if left_rect[2] <= left_rect[0]:
        left_rect = (ix0, iy0, min(ix1, ix0 + ring), iy1)

    right_rect = (ix1, iy0, min(bw, ix1 + ring), iy1)
    if right_rect[2] <= right_rect[0]:
        right_rect = (max(ix0, ix1 - ring), iy0, ix1, iy1)

    candidates: list[tuple[float, tuple[int, ...], float]] = []
    for rect in (top_rect, bot_rect, left_rect, right_rect):
        st = _strip_stats(img, rect, n_ch)
        if st is not None:
            candidates.append(st)

    # If every immediate 4px ring around input_box sits on high-variance text strokes
    # (e.g., a tiny box placed inside a word's x-height), also probe clean strips above/below
    # within the same horizontal span so we recover the true line background.
    if candidates and min(c[0] for c in candidates) > 250.0:
        for extra_pad in (max(8, (iy1 - iy0)), max(16, (iy1 - iy0) * 2)):
            etop = (ix0, max(0, iy0 - extra_pad - ring), ix1, max(0, iy0 - extra_pad))
            ebot = (ix0, min(bh, iy1 + extra_pad), ix1, min(bh, iy1 + extra_pad + ring))
            for rect in (etop, ebot):
                st = _strip_stats(img, rect, n_ch)
                if st is not None:
                    candidates.append(st)
            if min(c[0] for c in candidates) <= 250.0:
                break

    if not candidates:
        fallback = _strip_stats(img, search_box, n_ch)
        if fallback is None:
            return tuple([255] * n_ch), 0.0
        return fallback[1], fallback[2]

    perim = _input_perimeter_pixels(img, input_box, n_ch)
    n_perim = max(1, len(perim))

    def perim_match_frac(med: tuple[int, ...]) -> float:
        if not perim:
            return 0.0
        hits = sum(
            1
            for px in perim
            if max(abs(px[c] - med[c]) for c in range(n_ch)) <= 18
        )
        return hits / n_perim

    scored_fracs = [(cand, perim_match_frac(cand[1])) for cand in candidates]
    if any(frac >= 0.35 for _, frac in scored_fracs):
        plausible = [cand for cand, frac in scored_fracs if frac >= 0.15]
        if plausible:
            candidates = plausible

    min_var = min(c[0] for c in candidates)
    near_best = [c for c in candidates if c[0] <= min_var + 25.0]
    if len(near_best) == 1:
        return near_best[0][1], near_best[0][2]

    def tiebreak_score(cand: tuple[float, tuple[int, ...], float]) -> tuple[int, float, float]:
        var, med, _ = cand
        consensus = sum(
            1
            for _, other_med, _ in near_best
            if max(abs(other_med[c] - med[c]) for c in range(n_ch)) <= 12
        )
        return (consensus, perim_match_frac(med), -var)

    best = max(near_best, key=tiebreak_score)
    return best[1], best[2]


def _extract_ink_grid(
    img: Any,
    rect: tuple[int, int, int, int],
    bg_val: tuple[int, ...],
    ink_thresh: int,
    n_ch: int,
) -> tuple[list[bytearray], int, bytes]:
    """Return (binary_grid, ink_count, premultiplied_crop_bytes) for `rect` over `n_ch` channels."""
    x0, y0, x1, y1 = rect
    w = x1 - x0
    h = y1 - y0
    raw = _crop_bytes_for_snap(img, (x0, y0, x1, y1), n_ch)
    grid: list[bytearray] = []
    total = 0
    if n_ch == 4:
        br, bg, bb, ba = bg_val
        for r_idx in range(h):
            row = bytearray(w)
            base_off = r_idx * w * 4
            for c_idx in range(w):
                off = base_off + c_idx * 4
                if (
                    abs(raw[off] - br) >= ink_thresh
                    or abs(raw[off + 1] - bg) >= ink_thresh
                    or abs(raw[off + 2] - bb) >= ink_thresh
                    or abs(raw[off + 3] - ba) >= ink_thresh
                ):
                    row[c_idx] = 1
                    total += 1
            grid.append(row)
    else:
        br, bg, bb = bg_val
        for r_idx in range(h):
            row = bytearray(w)
            base_off = r_idx * w * 3
            for c_idx in range(w):
                off = base_off + c_idx * 3
                if (
                    abs(raw[off] - br) >= ink_thresh
                    or abs(raw[off + 1] - bg) >= ink_thresh
                    or abs(raw[off + 2] - bb) >= ink_thresh
                ):
                    row[c_idx] = 1
                    total += 1
            grid.append(row)
    return grid, total, raw


def _column_persists_vertically(
    img: Any,
    x_col: int,
    sy0: int,
    sy1: int,
    bg_val: tuple[int, ...],
    ink_thresh: int,
    n_ch: int,
) -> bool:
    """Return True if column `x_col` stays non-background well beyond `[sy0, sy1)`.

    Distinguishes a real vertical sidebar/panel seam from a text glyph stem (e.g. 't', 'l', 'I')
    that happens to touch the left/right boundary of a vertically narrow search window.
    """
    bw, bh = img.size
    if not (0 <= x_col < bw):
        return False
    sh = max(1, sy1 - sy0)
    v_ext = max(14, sh // 2)
    ey0 = max(0, sy0 - v_ext)
    ey1 = min(bh, sy1 + v_ext)
    eh = max(1, ey1 - ey0)
    raw = _crop_bytes_for_snap(img, (x_col, ey0, x_col + 1, ey1), n_ch)
    hits = 0
    for r in range(eh):
        off = r * n_ch
        if any(abs(raw[off + k] - bg_val[k]) >= ink_thresh for k in range(n_ch)):
            hits += 1
    return (hits / float(eh)) >= 0.80


def _exclude_foreign_panels(
    grid: list[bytearray],
    raw: bytes,
    sw: int,
    sh: int,
    n_ch: int,
    input_local_box: tuple[int, int, int, int],
    total_ink: int,
    *,
    img: Any | None = None,
    search_box: tuple[int, int, int, int] | None = None,
    bg_val: tuple[int, ...] | None = None,
    ink_thresh: int = 22,
) -> tuple[int, int, int]:
    """Identify and zero out boundary-anchored uniform foreign panels/dividers in `grid`.

    Returns `(remaining_ink, excl_left_cols, excl_right_cols)` where `excl_left_cols` is the
    first non-excluded local column after any excluded full-height left sidebar (0 if none),
    and `excl_right_cols` is the exclusive local column before any excluded full-height right
    sidebar (`sw` if none) — preserving panel seam boundaries for downstream scans (BUG-12).
    """
    if total_ink <= 0 or sw <= 2 or sh <= 2:
        return total_ink, 0, sw

    ilx0, ily0, ilx1, ily1 = input_local_box
    in_area = max(1, (ilx1 - ilx0) * (ily1 - ily0))
    visited = [bytearray(sw) for _ in range(sh)]

    def px_at(r: int, c: int) -> tuple[int, ...]:
        off = (r * sw + c) * n_ch
        return tuple(raw[off : off + n_ch])

    seeds: list[tuple[int, int]] = []
    for c in range(sw):
        if grid[0][c]:
            seeds.append((0, c))
        if grid[sh - 1][c]:
            seeds.append((sh - 1, c))
    for r in range(1, sh - 1):
        if grid[r][0]:
            seeds.append((r, 0))
        if grid[r][sw - 1]:
            seeds.append((r, sw - 1))

    remaining = total_ink
    excl_left = 0
    excl_right = sw
    for sr, sc in seeds:
        if visited[sr][sc] or not grid[sr][sc]:
            continue
        seed_px = px_at(sr, sc)
        q: deque[tuple[int, int]] = deque([(sr, sc)])
        visited[sr][sc] = 1
        comp: list[tuple[int, int]] = []
        min_r = max_r = sr
        min_c = max_c = sc
        in_overlap = 0

        while q:
            r, c = q.popleft()
            comp.append((r, c))
            if r < min_r:
                min_r = r
            if r > max_r:
                max_r = r
            if c < min_c:
                min_c = c
            if c > max_c:
                max_c = c
            if ilx0 <= c < ilx1 and ily0 <= r < ily1:
                in_overlap += 1
            cur_px = px_at(r, c)
            for nr, nc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
                if 0 <= nr < sh and 0 <= nc < sw and not visited[nr][nc] and grid[nr][nc]:
                    npx = px_at(nr, nc)
                    if (
                        max(abs(npx[k] - cur_px[k]) for k in range(n_ch)) <= 18
                        and max(abs(npx[k] - seed_px[k]) for k in range(n_ch)) <= 24
                    ):
                        visited[nr][nc] = 1
                        q.append((nr, nc))

        span_h = max_r - min_r + 1
        span_w = max_c - min_c + 1
        fill_ratio = len(comp) / float(max(1, span_h * span_w))
        left_edge_hits = sum(1 for _, c in comp if c == 0)
        right_edge_hits = sum(1 for _, c in comp if c == sw - 1)
        top_edge_hits = sum(1 for r, _ in comp if r == 0)
        bot_edge_hits = sum(1 for r, _ in comp if r == sh - 1)

        min_v_edge = max(3, int(round(sh * 0.85)))
        min_h_edge = max(3, int(round(sw * 0.85)))

        is_left_panel = (
            min_c == 0
            and max_c < sw - 1
            and left_edge_hits >= min_v_edge
            and fill_ratio >= 0.72
        )
        if is_left_panel and img is not None and search_box is not None and bg_val is not None:
            is_left_panel = _column_persists_vertically(
                img, search_box[0], search_box[1], search_box[3], bg_val, ink_thresh, n_ch
            )

        is_right_panel = (
            max_c == sw - 1
            and min_c > 0
            and right_edge_hits >= min_v_edge
            and fill_ratio >= 0.72
        )
        if is_right_panel and img is not None and search_box is not None and bg_val is not None:
            is_right_panel = _column_persists_vertically(
                img, search_box[2] - 1, search_box[1], search_box[3], bg_val, ink_thresh, n_ch
            )

        is_top_or_bot_panel = fill_ratio >= 0.72 and (
            (min_r == 0 and max_r < sh - 1 and top_edge_hits >= min_h_edge)
            or (max_r == sh - 1 and min_r > 0 and bot_edge_hits >= min_h_edge)
        )
        is_full_edge_panel = is_left_panel or is_right_panel or is_top_or_bot_panel
        is_outside_panel_block = (
            in_overlap == 0
            and len(comp) >= max(8, min(sw, sh) // 2)
            and fill_ratio >= 0.72
            and (span_h >= int(sh * 0.5) or span_w >= int(sw * 0.5))
        )

        if (is_full_edge_panel or is_outside_panel_block) and in_overlap <= in_area * 0.45:
            for r, c in comp:
                grid[r][c] = 0
            remaining -= len(comp)
            if is_left_panel:
                excl_left = max(excl_left, max_c + 1)
            if is_right_panel:
                excl_right = min(excl_right, min_c)

    return remaining, excl_left, excl_right


def _find_line_bands(row_counts: list[int]) -> list[tuple[int, int]]:
    """Group non-empty rows into text line bands [ry0, ry1), keeping tiny i/j dot bands attached."""
    raw_bands: list[tuple[int, int]] = []
    h = len(row_counts)
    r = 0
    while r < h:
        if row_counts[r] > 0:
            r0 = r
            r += 1
            while r < h and row_counts[r] > 0:
                r += 1
            raw_bands.append((r0, r))
        else:
            r += 1

    if len(raw_bands) <= 1:
        return raw_bands

    merged: list[tuple[int, int]] = [raw_bands[0]]
    for b0, b1 in raw_bands[1:]:
        p0, p1 = merged[-1]
        gap = b0 - p1
        prev_h = p1 - p0
        cur_h = b1 - b0
        if gap <= 3 and (prev_h <= 4 or cur_h <= 4):
            merged[-1] = (p0, b1)
        else:
            merged.append((b0, b1))
    return merged


def _select_primary_line(
    bands: list[tuple[int, int]],
    sy0: int,
    input_y0: int,
    input_y1: int,
) -> tuple[int, int]:
    """Select the band (in local search-window row coordinates) with maximum overlap with input."""
    in_cy = (input_y0 + input_y1) / 2.0

    def key(band: tuple[int, int]) -> tuple[int, float]:
        ly0, ly1 = sy0 + band[0], sy0 + band[1]
        overlap = max(0, min(ly1, input_y1) - max(ly0, input_y0))
        cy = (ly0 + ly1) / 2.0
        return (overlap, -abs(cy - in_cy))

    return max(bands, key=key)


def _tight_y_in_cols(
    grid: list[bytearray],
    ry0: int,
    ry1: int,
    cx0: int,
    cx1: int,
) -> tuple[int, int] | None:
    """Find tight vertical [ty0, ty1) ink bounds within local rows [ry0, ry1) and cols [cx0, cx1)."""
    min_r = None
    max_r = None
    for r in range(ry0, ry1):
        row = grid[r]
        if any(row[cx0:cx1]):
            if min_r is None:
                min_r = r
            max_r = r
    if min_r is None or max_r is None:
        return None
    return (min_r, max_r + 1)


def _split_runs_by_gap(
    col_has_ink: list[bool],
    gap_thresh: int,
) -> list[tuple[int, int]]:
    """Split boolean column-ink array into contiguous [c0, c1) segments separated by >= gap_thresh."""
    raw_runs: list[tuple[int, int]] = []
    w = len(col_has_ink)
    c = 0
    while c < w:
        if col_has_ink[c]:
            c0 = c
            c += 1
            while c < w and col_has_ink[c]:
                c += 1
            raw_runs.append((c0, c))
        else:
            c += 1

    if not raw_runs:
        return []

    merged: list[tuple[int, int]] = [raw_runs[0]]
    for c0, c1 in raw_runs[1:]:
        p0, p1 = merged[-1]
        if c0 - p1 < gap_thresh:
            merged[-1] = (p0, c1)
        else:
            merged.append((c0, c1))
    return merged


def _panel_safe_line_x_bounds(
    img: Any,
    ly0: int,
    ly1: int,
    anchor_x0: int,
    anchor_x1: int,
    bg_val: tuple[int, ...],
    ink_thresh: int,
    n_ch: int,
    max_extend: int | None,
) -> tuple[int, int]:
    """Expand horizontally along line [ly0, ly1) without crossing a solid vertical seam or panel."""
    bw, bh = img.size
    ext_y0 = max(0, ly0 - 6)
    ext_y1 = min(bh, ly1 + 6)
    ext_h = max(1, ext_y1 - ext_y0)
    if max_extend is None:
        scan_x0 = 0
        scan_x1 = bw
    else:
        scan_x0 = max(0, anchor_x0 - max_extend)
        scan_x1 = min(bw, anchor_x1 + max_extend)
    raw = _crop_bytes_for_snap(img, (scan_x0, ext_y0, scan_x1, ext_y1), n_ch)
    sw = scan_x1 - scan_x0

    def col_non_bg_frac(col: int) -> float:
        hits = 0
        for r in range(ext_h):
            off = (r * sw + col) * n_ch
            if any(abs(raw[off + k] - bg_val[k]) >= ink_thresh for k in range(n_ch)):
                hits += 1
        return hits / ext_h

    left_limit = scan_x0
    dense_run = 0
    for c in range(anchor_x0 - scan_x0 - 1, -1, -1):
        frac = col_non_bg_frac(c)
        if frac >= 0.95:
            left_limit = scan_x0 + c + 1
            break
        if frac >= 0.80:
            dense_run += 1
            if dense_run >= 6:
                left_limit = scan_x0 + c + dense_run
                break
        else:
            dense_run = 0

    right_limit = scan_x1
    dense_run = 0
    for c in range(anchor_x1 - scan_x0, sw):
        frac = col_non_bg_frac(c)
        if frac >= 0.95:
            right_limit = scan_x0 + c
            break
        if frac >= 0.80:
            dense_run += 1
            if dense_run >= 6:
                right_limit = scan_x0 + c - dense_run + 1
                break
        else:
            dense_run = 0

    return (min(left_limit, anchor_x0), max(right_limit, anchor_x1))


def _expand_vertical_band_for_x_span(
    img: Any,
    x0: int,
    x1: int,
    seed_y0: int,
    seed_y1: int,
    bg_val: tuple[int, ...],
    ink_thresh: int,
    n_ch: int,
    v_pad: int,
) -> tuple[int, int]:
    """Re-project vertically across [x0, x1) within [seed_y0 - v_pad, seed_y1 + v_pad) to recover
    full ascenders & descenders (e.g. DejaVu Sans 'g', 't', 'f', 'y') without crossing blank
    inter-line gaps into adjacent text lines (BUG-9).
    """
    _, bh = img.size
    if x1 <= x0:
        return seed_y0, seed_y1
    vy0 = max(0, seed_y0 - v_pad)
    vy1 = min(bh, seed_y1 + v_pad)
    vgrid, vink, _ = _extract_ink_grid(img, (x0, vy0, x1, vy1), bg_val, ink_thresh, n_ch)
    if vink == 0:
        return seed_y0, seed_y1
    row_counts = [sum(row) for row in vgrid]
    bands = _find_line_bands(row_counts)
    if not bands:
        return seed_y0, seed_y1
    b0, b1 = _select_primary_line(bands, vy0, seed_y0, seed_y1)
    return vy0 + b0, vy0 + b1


def _extend_word_span_horizontally(
    img: Any,
    line_y0: int,
    line_y1: int,
    seed_x0: int,
    seed_x1: int,
    panel_x0: int,
    panel_x1: int,
    bg_val: tuple[int, ...],
    ink_thresh: int,
    n_ch: int,
    token_gap: int,
) -> tuple[int, int]:
    """Extend a word span [seed_x0, seed_x1) left/right inside [panel_x0, panel_x1) until a real
    `token_gap`-wide blank column gap is found.
    """
    lh = max(1, line_y1 - line_y0)

    def _cols_have_ink(rx0: int, rx1: int) -> list[bool]:
        if rx1 <= rx0:
            return []
        raw = _crop_bytes_for_snap(img, (rx0, line_y0, rx1, line_y1), n_ch)
        rw = rx1 - rx0
        out = [False] * rw
        for c in range(rw):
            for r in range(lh):
                off = (r * rw + c) * n_ch
                if any(abs(raw[off + k] - bg_val[k]) >= ink_thresh for k in range(n_ch)):
                    out[c] = True
                    break
        return out

    wx0 = max(panel_x0, seed_x0)
    wx1 = min(panel_x1, seed_x1)

    if wx0 > panel_x0:
        blanks = 0
        cur = wx0
        while cur > panel_x0:
            nxt = max(panel_x0, cur - 128)
            cols = _cols_have_ink(nxt, cur)
            stopped = False
            for off in range(len(cols) - 1, -1, -1):
                if cols[off]:
                    blanks = 0
                    wx0 = nxt + off
                else:
                    blanks += 1
                    if blanks >= token_gap:
                        stopped = True
                        break
            if stopped:
                break
            cur = nxt

    if wx1 < panel_x1:
        blanks = 0
        cur = wx1
        while cur < panel_x1:
            nxt = min(panel_x1, cur + 128)
            cols = _cols_have_ink(cur, nxt)
            stopped = False
            for off, has in enumerate(cols):
                if has:
                    blanks = 0
                    wx1 = cur + off + 1
                else:
                    blanks += 1
                    if blanks >= token_gap:
                        stopped = True
                        break
            if stopped:
                break
            cur = nxt

    return wx0, wx1


def snap_region(
    base_img: Any,
    box: Sequence[int | float],
    mode: str = "ink-union",
    search_pad: int | None = None,
) -> dict[str, Any]:
    """Snap a rough pixel box `[x0, y0, x1, y1)` to tight ink bounds on `base_img`.

    `base_img` may be an already-opened `PIL.Image.Image` or a filesystem path (`str | Path`).
    Preserves 4-channel premultiplied RGBA comparison when the image carries transparency
    (including 1/2/4-bit grayscale PNGs with `tRNS`).
    """
    if mode not in VALID_SNAP_MODES:
        raise LocateError(
            f"Unsupported snap mode '{mode}': expected one of {', '.join(VALID_SNAP_MODES)}",
            exit_code=EXIT_ERROR,
        )

    Image, _, _, _ = _require_pil()
    owns_image = isinstance(base_img, (str, Path))
    if owns_image:
        with Image.open(base_img) as opened:
            load_image_checked(opened, base_img, error_cls=LocateError)
            img, has_alpha = decode_image_with_transparency(opened, source_path=base_img)
    else:
        img, has_alpha = decode_image_with_transparency(base_img)

    n_ch = 4 if has_alpha else 3
    bw, bh = img.size
    clamped = clamp_box(box, (bw, bh))
    x0, y0, x1, y1 = clamped

    if mode == "none":
        return {
            "mode": "none",
            "input_box": clamped,
            "snapped_box": list(clamped),
            "bg_rgb": None,
            "ink_pixels": 0,
            "snapped": False,
        }

    if search_pad is None:
        pad = max(4, min(14, int(round(min(x1 - x0, y1 - y0) * 0.2))))
    else:
        if search_pad < 0:
            raise LocateError(f"search_pad must be >= 0, got {search_pad}", exit_code=EXIT_ERROR)
        pad = int(search_pad)

    sx0 = max(0, x0 - pad)
    sy0 = max(0, y0 - pad)
    sx1 = min(bw, x1 + pad)
    sy1 = min(bh, y1 + pad)

    bg_val, noise_floor = _estimate_local_background(
        img, (sx0, sy0, sx1, sy1), (x0, y0, x1, y1), n_ch
    )
    ink_thresh = max(22, min(64, int(round(noise_floor * 3.0 + 18))))

    grid, ink_pixels, raw_crop = _extract_ink_grid(
        img, (sx0, sy0, sx1, sy1), bg_val, ink_thresh, n_ch
    )
    sw = sx1 - sx0
    sh = sy1 - sy0

    ink_pixels, excl_left_c, excl_right_c = _exclude_foreign_panels(
        grid,
        raw_crop,
        sw,
        sh,
        n_ch,
        (x0 - sx0, y0 - sy0, x1 - sx0, y1 - sy0),
        ink_pixels,
        img=img,
        search_box=(sx0, sy0, sx1, sy1),
        bg_val=bg_val,
        ink_thresh=ink_thresh,
    )
    excl_left_x = sx0 + excl_left_c if excl_left_c > 0 else 0
    excl_right_x = sx0 + excl_right_c if excl_right_c < sw else bw

    bg_rgb_list = [bg_val[0], bg_val[1], bg_val[2]]

    def _base_result(snapped_box: list[int], count: int, snapped: bool) -> dict[str, Any]:
        res: dict[str, Any] = {
            "mode": mode,
            "input_box": clamped,
            "snapped_box": snapped_box,
            "bg_rgb": bg_rgb_list,
            "ink_pixels": count,
            "snapped": snapped,
        }
        if has_alpha:
            res["bg_rgba"] = list(bg_val)
        return res

    if ink_pixels == 0:
        res_zero = _base_result(list(clamped), 0, False)
        if mode == "ink-token":
            res_zero["tokens"] = []
        return res_zero

    if mode == "ink-union":
        min_x, max_x = sw, -1
        min_y, max_y = sh, -1
        for r in range(sh):
            row = grid[r]
            if any(row):
                if r < min_y:
                    min_y = r
                if r > max_y:
                    max_y = r
                for c in range(sw):
                    if row[c]:
                        if c < min_x:
                            min_x = c
                        break
                for c in range(sw - 1, -1, -1):
                    if row[c]:
                        if c > max_x:
                            max_x = c
                        break
        snapped_box = [sx0 + min_x, sy0 + min_y, sx0 + max_x + 1, sy0 + max_y + 1]
        return _base_result(snapped_box, ink_pixels, True)

    row_counts = [sum(row) for row in grid]
    bands = _find_line_bands(row_counts)
    if not bands:
        res_empty = _base_result(list(clamped), 0, False)
        if mode == "ink-token":
            res_empty["tokens"] = []
        return res_empty

    band_r0, band_r1 = _select_primary_line(bands, sy0, y0, y1)
    line_y0 = sy0 + band_r0
    line_y1 = sy0 + band_r1
    line_h = max(1, line_y1 - line_y0)

    if mode == "ink-line":
        col_has_ink = [
            any(grid[r][c] for r in range(band_r0, band_r1)) for c in range(sw)
        ]
        char_bridge = max(3, int(round(line_h * 0.25)))
        clusters = _split_runs_by_gap(col_has_ink, char_bridge)
        selected = [
            (c0, c1)
            for c0, c1 in clusters
            if min(sx0 + c1, x1) > max(sx0 + c0, x0)
        ]
        if not selected:
            in_cx = (x0 + x1) / 2.0
            nearest = min(
                clusters,
                key=lambda cl: abs(((sx0 + cl[0]) + (sx0 + cl[1])) / 2.0 - in_cx),
            )
            selected = [nearest]

        cx0 = min(c0 for c0, _ in selected)
        cx1 = max(c1 for _, c1 in selected)
        ty = _tight_y_in_cols(grid, band_r0, band_r1, cx0, cx1)
        if ty is None:
            snapped_box = [sx0 + cx0, line_y0, sx0 + cx1, line_y1]
        else:
            snapped_box = [sx0 + cx0, sy0 + ty[0], sx0 + cx1, sy0 + ty[1]]
        line_ink = sum(
            grid[r][c]
            for r in range(snapped_box[1] - sy0, snapped_box[3] - sy0)
            for c in range(cx0, cx1)
        )
        return _base_result(snapped_box, line_ink, True)

    # mode == "ink-token" (BUG-7, BUG-9, BUG-12, BUG-18, BUG-25)
    # 1. Anchor inside the filtered (post-sidebar-exclusion) ink span so an input box crossing
    #    1px into a contrasting sidebar never drags the sidebar back into downstream scans (BUG-12).
    filt_cols = [
        c for c in range(sw) if any(grid[r][c] for r in range(band_r0, band_r1))
    ]
    if filt_cols:
        anchor_x0 = max(excl_left_x, sx0 + filt_cols[0])
        anchor_x1 = min(excl_right_x, sx0 + filt_cols[-1] + 1)
    else:
        anchor_x0 = max(excl_left_x, x0)
        anchor_x1 = min(excl_right_x, x1)
    if anchor_x1 <= anchor_x0:
        anchor_x0, anchor_x1 = x0, x1

    # 2. Fixed-point vertical + horizontal word expansion (BUG-7 / BUG-9):
    #    Recover full ascenders/descenders AND re-extend horizontally with the updated line_h
    #    and token_gap until (line_y0, line_y1, word_x0, word_x1) converges, so DejaVu Sans
    #    + RAQM narrow slices over x-height chars never chop leading/trailing letters like 'g'!
    word_x0, word_x1 = anchor_x0, anchor_x1
    panel_x0, panel_x1 = excl_left_x, excl_right_x
    for _ in range(4):
        prev_state = (line_y0, line_y1, word_x0, word_x1)
        cur_h = max(1, line_y1 - line_y0)
        v_pad = max(14, cur_h * 2)
        exp_y0, exp_y1 = _expand_vertical_band_for_x_span(
            img, word_x0, word_x1, line_y0, line_y1, bg_val, ink_thresh, n_ch, v_pad
        )
        line_y0 = min(line_y0, exp_y0)
        line_y1 = max(line_y1, exp_y1)
        cur_h = max(1, line_y1 - line_y0)
        cur_gap = max(4, int(round(cur_h * 0.28)))

        p0, p1 = _panel_safe_line_x_bounds(
            img, line_y0, line_y1, anchor_x0, anchor_x1, bg_val, ink_thresh, n_ch, max_extend=None
        )
        panel_x0 = max(excl_left_x, p0)
        panel_x1 = min(excl_right_x, p1)
        if panel_x1 <= panel_x0:
            panel_x0, panel_x1 = p0, p1

        word_x0, word_x1 = _extend_word_span_horizontally(
            img, line_y0, line_y1, word_x0, word_x1, panel_x0, panel_x1, bg_val, ink_thresh, n_ch, cur_gap
        )
        exp_y0, exp_y1 = _expand_vertical_band_for_x_span(
            img, word_x0, word_x1, line_y0, line_y1, bg_val, ink_thresh, n_ch, v_pad
        )
        line_y0 = min(line_y0, exp_y0)
        line_y1 = max(line_y1, exp_y1)
        if (line_y0, line_y1, word_x0, word_x1) == prev_state:
            break

    # 3. Recompute full-line column projection, token_gap, and tokens using the converged
    #    full line band [line_y0, line_y1) within panel bounds [panel_x0, panel_x1) (BUG-7 / BUG-18).
    def _split_line_tokens(ly0: int, ly1: int) -> tuple[list[list[int]], int, int]:
        lh_cur = max(1, ly1 - ly0)
        tgap = max(4, int(round(lh_cur * 0.28)))
        p0, p1 = _panel_safe_line_x_bounds(
            img, ly0, ly1, anchor_x0, anchor_x1, bg_val, ink_thresh, n_ch, max_extend=None
        )
        px0 = max(excl_left_x, p0)
        px1 = min(excl_right_x, p1)
        if px1 <= px0:
            px0, px1 = p0, p1
        lgrid, _, _ = _extract_ink_grid(img, (px0, ly0, px1, ly1), bg_val, ink_thresh, n_ch)
        lw_cur = px1 - px0
        col_ink = [any(lgrid[r][c] for r in range(lh_cur)) for c in range(lw_cur)]
        spans = _split_runs_by_gap(col_ink, tgap)
        tok_v_pad = max(8, lh_cur // 2)
        toks: list[list[int]] = []
        min_ty0, max_ty1 = ly0, ly1
        for c0, c1 in spans:
            tx0 = px0 + c0
            tx1 = px0 + c1
            ty0, ty1 = _expand_vertical_band_for_x_span(
                img, tx0, tx1, ly0, ly1, bg_val, ink_thresh, n_ch, tok_v_pad
            )
            toks.append([tx0, ty0, tx1, ty1])
            if ty0 < min_ty0:
                min_ty0 = ty0
            if ty1 > max_ty1:
                max_ty1 = ty1
        return toks, min_ty0, max_ty1

    tokens, full_y0, full_y1 = _split_line_tokens(line_y0, line_y1)
    if full_y0 < line_y0 or full_y1 > line_y1:
        # Another token on the line had taller ascenders/descenders: re-run column projection &
        # token_gap once with the full line band so horizontal splits stay consistent!
        tokens, _, _ = _split_line_tokens(full_y0, full_y1)

    if not tokens:
        res_none = _base_result(list(clamped), 0, False)
        res_none["tokens"] = []
        return res_none

    sel_x0 = max(excl_left_x, x0)
    sel_x1 = min(excl_right_x, x1)
    if sel_x1 <= sel_x0:
        sel_x0, sel_x1 = anchor_x0, anchor_x1
    overlapping = [t for t in tokens if min(t[2], sel_x1) > max(t[0], sel_x0)]
    if overlapping:
        snapped_box = [
            min(t[0] for t in overlapping),
            min(t[1] for t in overlapping),
            max(t[2] for t in overlapping),
            max(t[3] for t in overlapping),
        ]
    else:
        in_cx = (sel_x0 + sel_x1) / 2.0
        nearest_tok = min(tokens, key=lambda t: abs((t[0] + t[2]) / 2.0 - in_cx))
        snapped_box = list(nearest_tok)

    # Compute exact ink pixel count inside final snapped_box
    _, tok_ink, _ = _extract_ink_grid(
        img,
        (snapped_box[0], snapped_box[1], snapped_box[2], snapped_box[3]),
        bg_val,
        ink_thresh,
        n_ch,
    )
    out = _base_result(snapped_box, tok_ink, True)
    out["tokens"] = tokens
    return out

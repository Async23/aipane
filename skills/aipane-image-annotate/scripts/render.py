#!/usr/bin/env python3
"""Tiled 4x SSAA Pillow renderer, CJK font resolver, disk re-read per-channel verifier, and check crops.

Pure Python 3.9+ stdlib helpers (`parse_color`, `compute_adaptive_defaults`, `contains_cjk`,
`validate_spec_schema`) can be imported and tested without Pillow. All pixel operations
lazily import Pillow and exit with code 5 (`EXIT_MISSING_DEPENDENCY`) if absent.
"""

from __future__ import annotations

import glob
import io
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from typing import Any, Sequence

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import locate  # noqa: E402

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
    _intake = None  # type: ignore[assignment]
    EXIT_OK = 0
    EXIT_ERROR = 1
    EXIT_GATE_REJECTED = 2
    EXIT_CAPTURE_FAILED = 3
    EXIT_ALIGNMENT_FAILED = 4
    EXIT_MISSING_DEPENDENCY = 5
    EXIT_VERIFY_FAILED = 6

SSAA = 4
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_CHUNKS = (b"gAMA", b"cHRM", b"sRGB", b"cICP")

SUPPORTED_MARK_TYPES = (
    "frame",
    "highlight",
    "arrow",
    "badge",
    "label",
    "redact",
    "spotlight",
)

VALID_HIGHLIGHT_BLENDS = ("auto", "multiply", "screen", "alpha")
VALID_REDACT_STYLES = ("mosaic", "solid")
VALID_LABEL_ANCHORS = (
    "left",
    "right",
    "center",
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
    "top-center",
    "bottom-center",
)

MACOS_CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
)

LINUX_CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc",
    "/usr/share/fonts/adobe-source-han-sans/SourceHanSansCN-Regular.otf",
)

LATIN_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)

_CJK_GLYPH_CACHE: dict[tuple[str, int, int, str], bool] = {}


class RenderError(Exception):
    """Structured error carrying uniform CLI exit code and optional JSON payload."""

    def __init__(
        self,
        message: str,
        exit_code: int = EXIT_ERROR,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.payload = payload


def _require_pil() -> tuple[Any, Any, Any, Any]:
    """Lazily import Pillow modules or fail with EXIT_MISSING_DEPENDENCY."""
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont
    except ImportError as exc:
        raise RenderError(
            "Pillow is required for rendering and pixel verification. "
            "Install it with: python3 -m pip install pillow",
            exit_code=EXIT_MISSING_DEPENDENCY,
        ) from exc
    return Image, ImageChops, ImageDraw, ImageFont


def _resampling(image_mod: Any, name: str) -> Any:
    resampling = getattr(image_mod, "Resampling", image_mod)
    return getattr(resampling, name)


def _normalize_dpi(raw_dpi: Any) -> tuple[float, float] | None:
    """Convert Pillow/TIFF IFDRational or numeric 2-tuple DPI into pure (float, float)."""
    if raw_dpi is None or not isinstance(raw_dpi, (tuple, list)) or len(raw_dpi) != 2:
        return None
    try:
        dx = float(raw_dpi[0])
        dy = float(raw_dpi[1])
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if not (math.isfinite(dx) and math.isfinite(dy) and dx > 0 and dy > 0):
        return None
    return (dx, dy)


def _extract_png_color_chunks(source_path: Path, b_img: Any) -> dict[bytes, bytes]:
    """Extract raw PNG `gAMA`, `cHRM`, and `sRGB` chunk payloads before `IDAT` (BUG-5)."""
    found: dict[bytes, bytes] = {}
    try:
        with open(source_path, "rb") as fh:
            sig = fh.read(8)
            if sig == _PNG_SIG:
                while True:
                    hdr = fh.read(8)
                    if len(hdr) < 8:
                        break
                    length, ctype = struct.unpack(">I4s", hdr)
                    if ctype == b"IDAT" or ctype == b"IEND":
                        break
                    if ctype in _PNG_COLOR_CHUNKS and length <= 256:
                        payload = fh.read(length)
                        fh.read(4)  # CRC
                        if len(payload) == length:
                            found[ctype] = payload
                    else:
                        fh.seek(length + 4, os.SEEK_CUR)
    except OSError:
        pass

    # Fallback to Pillow info dict if chunks were not directly read from file
    if b"gAMA" not in found and isinstance(b_img.info.get("gamma"), (int, float)):
        gamma = float(b_img.info["gamma"])
        if math.isfinite(gamma) and gamma > 0:
            found[b"gAMA"] = struct.pack(">I", max(1, int(round(gamma * 100000.0))))
    if b"sRGB" not in found and isinstance(b_img.info.get("srgb"), int):
        intent = int(b_img.info["srgb"])
        if 0 <= intent <= 3:
            found[b"sRGB"] = bytes([intent])
    if b"cHRM" not in found and isinstance(b_img.info.get("chromaticity"), (tuple, list)):
        chrm = b_img.info["chromaticity"]
        if len(chrm) == 8:
            try:
                vals = [max(0, int(round(float(v) * 100000.0))) for v in chrm]
                found[b"cHRM"] = struct.pack(">8I", *vals)
            except (TypeError, ValueError):
                pass
    return found


def _build_pnginfo(color_chunks: dict[bytes, bytes]) -> Any | None:
    """Build Pillow `PngInfo` preserving `gAMA`, `cHRM`, and `sRGB` chunks."""
    if not color_chunks:
        return None
    from PIL import PngImagePlugin

    pi = PngImagePlugin.PngInfo()
    for ctype in _PNG_COLOR_CHUNKS:
        if ctype in color_chunks:
            pi.add(ctype, color_chunks[ctype])
    return pi


# ---------------------------------------------------------------------------
# Pure stdlib spec helpers (no Pillow required)
# ---------------------------------------------------------------------------


def parse_color(
    value: str | Sequence[int] | None,
    default: tuple[int, int, int] = (220, 38, 38),
) -> tuple[int, int, int]:
    """Parse '#RGB', '#RRGGBB', or [R, G, B] into an (r, g, b) tuple in 0..255."""
    if value is None:
        return default
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("#"):
            hex_part = s[1:]
            if len(hex_part) == 3:
                try:
                    return (
                        int(hex_part[0] * 2, 16),
                        int(hex_part[1] * 2, 16),
                        int(hex_part[2] * 2, 16),
                    )
                except ValueError as exc:
                    raise RenderError(f"Invalid hex color: {value!r}", exit_code=EXIT_ERROR) from exc
            if len(hex_part) == 6:
                try:
                    return (
                        int(hex_part[0:2], 16),
                        int(hex_part[2:4], 16),
                        int(hex_part[4:6], 16),
                    )
                except ValueError as exc:
                    raise RenderError(f"Invalid hex color: {value!r}", exit_code=EXIT_ERROR) from exc
        raise RenderError(
            f"Invalid color string {value!r}: expected '#RGB' or '#RRGGBB'",
            exit_code=EXIT_ERROR,
        )
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            rgb = tuple(int(c) for c in value)
        except (TypeError, ValueError) as exc:
            raise RenderError(f"Invalid RGB color {value!r}", exit_code=EXIT_ERROR) from exc
        if any(isinstance(c, bool) for c in value) or any(c < 0 or c > 255 for c in rgb):
            raise RenderError(f"RGB channels must be integers in 0..255: {value!r}", exit_code=EXIT_ERROR)
        return (rgb[0], rgb[1], rgb[2])
    raise RenderError(f"Invalid color {value!r}: expected '#RRGGBB' or [R, G, B]", exit_code=EXIT_ERROR)


def color_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(rgb[0], rgb[1], rgb[2])


def compute_adaptive_defaults(width: int, height: int) -> dict[str, Any]:
    """Deterministic adaptive defaults keyed off `short = min(width, height)`."""
    if width <= 0 or height <= 0:
        raise RenderError(f"Invalid dimensions: {width}x{height}", exit_code=EXIT_ERROR)
    short = min(int(width), int(height))
    stroke_width = max(2, int(round(short * 0.0028)))
    radius = max(4, stroke_width * 2)
    font_size = max(14, int(round(short * 0.018)))
    padding = [max(6, int(round(short * 0.007))), max(5, int(round(short * 0.005)))]
    block_size = max(8, int(round(short / 150.0)))
    return {
        "stroke_width": stroke_width,
        "radius": radius,
        "font_size": font_size,
        "padding": padding,
        "block_size": block_size,
    }


def _is_cjk_char(ch: str) -> bool:
    """Return True for CJK ideographs, kana, Bopomofo, Hangul Jamo/Syllables, and CJK punctuation (BUG-23)."""
    cp = ord(ch)
    return (
        0x1100 <= cp <= 0x11FF   # Hangul Jamo
        or 0x3000 <= cp <= 0x303F  # CJK Symbols & Punctuation
        or 0x3040 <= cp <= 0x30FF  # Hiragana & Katakana
        or 0x3100 <= cp <= 0x312F  # Bopomofo
        or 0x3130 <= cp <= 0x318F  # Hangul Compatibility Jamo
        or 0x31A0 <= cp <= 0x31BF  # Bopomofo Extended
        or 0x3400 <= cp <= 0x4DBF  # CJK Unified Ideographs Ext A
        or 0x4E00 <= cp <= 0x9FFF  # CJK Unified Ideographs
        or 0xAC00 <= cp <= 0xD7AF  # Hangul Syllables
        or 0xF900 <= cp <= 0xFAFF  # CJK Compatibility Ideographs
        or 0xFF00 <= cp <= 0xFFEF  # Halfwidth and Fullwidth Forms
        or 0x20000 <= cp <= 0x2EBEF  # CJK Unified Ideographs Ext B-F
    )


def contains_cjk(text: str) -> bool:
    """Return True if `text` contains any CJK/Bopomofo/Hangul/Kana character."""
    return any(_is_cjk_char(ch) for ch in text)


def validate_spec_schema(spec: Any) -> None:
    """Validate declarative spec.json v1 schema using pure stdlib."""
    if not isinstance(spec, dict):
        raise RenderError("Spec root must be a JSON object", exit_code=EXIT_ERROR)
    if spec.get("version") != 1:
        raise RenderError(
            f"Unsupported or missing spec version {spec.get('version')!r}: expected 1",
            exit_code=EXIT_ERROR,
        )
    base = spec.get("base")
    if not isinstance(base, str) or not base.strip():
        raise RenderError("Spec 'base' must be a non-empty file path string", exit_code=EXIT_ERROR)

    defaults = spec.get("defaults")
    if defaults is not None and not isinstance(defaults, dict):
        raise RenderError("Spec 'defaults' must be an object when provided", exit_code=EXIT_ERROR)

    groups = spec.get("groups")
    if groups is not None:
        if not isinstance(groups, dict):
            raise RenderError("Spec 'groups' must be an object when provided", exit_code=EXIT_ERROR)
        for gname, gcfg in groups.items():
            if not isinstance(gname, str) or not isinstance(gcfg, dict):
                raise RenderError(
                    f"Invalid group definition for {gname!r}: expected object",
                    exit_code=EXIT_ERROR,
                )

    marks = spec.get("marks")
    if not isinstance(marks, list):
        raise RenderError("Spec 'marks' must be a list", exit_code=EXIT_ERROR)

    seen_ids: set[str] = set()
    for idx, mark in enumerate(marks):
        if not isinstance(mark, dict):
            raise RenderError(f"marks[{idx}] must be an object", exit_code=EXIT_ERROR)
        mid = mark.get("id")
        if mid is not None:
            if not isinstance(mid, str) or not mid.strip():
                raise RenderError(
                    f"marks[{idx}].id must be a non-empty string when provided",
                    exit_code=EXIT_ERROR,
                )
            if mid in seen_ids:
                raise RenderError(f"Duplicate mark id: {mid!r}", exit_code=EXIT_ERROR)
            seen_ids.add(mid)

        mtype = mark.get("type")
        if mtype not in SUPPORTED_MARK_TYPES:
            raise RenderError(
                f"marks[{idx}] has unsupported type {mtype!r}; "
                f"expected one of {', '.join(SUPPORTED_MARK_TYPES)}",
                exit_code=EXIT_ERROR,
            )

        if mtype in ("frame", "highlight", "redact"):
            if "box" not in mark and "norm_box" not in mark:
                raise RenderError(
                    f"marks[{idx}] ({mtype}) requires 'box' or 'norm_box'",
                    exit_code=EXIT_ERROR,
                )
            snap_mode = mark.get("snap", "none")
            if snap_mode not in locate.VALID_SNAP_MODES:
                raise RenderError(
                    f"marks[{idx}] invalid snap mode {snap_mode!r}",
                    exit_code=EXIT_ERROR,
                )
            if mtype == "highlight":
                blend = mark.get("blend", "auto")
                if blend not in VALID_HIGHLIGHT_BLENDS:
                    raise RenderError(
                        f"marks[{idx}] invalid highlight blend {blend!r}",
                        exit_code=EXIT_ERROR,
                    )
            if mtype == "redact":
                # BUG-1 & BUG-3: redact MUST NOT participate in group alignment or snap shrinking
                if mark.get("group") is not None:
                    raise RenderError(
                        f"marks[{idx}] (redact) does not support 'group'; redact bounds must remain exact",
                        exit_code=EXIT_ERROR,
                    )
                if snap_mode != "none":
                    raise RenderError(
                        f"marks[{idx}] (redact) does not support snap={snap_mode!r}; "
                        "redact bounds must remain exact (use snap='none')",
                        exit_code=EXIT_ERROR,
                    )
                style = mark.get("style", "mosaic")
                if style not in VALID_REDACT_STYLES:
                    raise RenderError(
                        f"marks[{idx}] invalid redact style {style!r}",
                        exit_code=EXIT_ERROR,
                    )
                if mark.get("block_size") is not None:
                    bs = mark["block_size"]
                    if isinstance(bs, bool) or not isinstance(bs, int) or bs < 1:
                        raise RenderError(
                            f"marks[{idx}] (redact) block_size must be a positive integer (>= 1), got {bs!r}",
                            exit_code=EXIT_ERROR,
                        )
        elif mtype == "arrow":
            has_from_to = ("from" in mark and "to" in mark) or (
                "norm_from" in mark and "norm_to" in mark
            )
            has_points = "points" in mark or "norm_points" in mark
            if not (has_from_to or has_points):
                raise RenderError(
                    f"marks[{idx}] (arrow) requires 'from'+'to', 'points', or 'norm_points'",
                    exit_code=EXIT_ERROR,
                )
            for hkey in ("head_length", "head_width"):
                if mark.get(hkey) is not None:
                    hv = mark[hkey]
                    if isinstance(hv, bool) or not isinstance(hv, int) or hv < 1:
                        raise RenderError(
                            f"marks[{idx}] (arrow) {hkey} must be a positive integer (>= 1), got {hv!r}",
                            exit_code=EXIT_ERROR,
                        )
        elif mtype in ("badge", "label"):
            if not isinstance(mark.get("text"), str) or mark.get("text") == "":
                raise RenderError(
                    f"marks[{idx}] ({mtype}) requires non-empty string 'text'",
                    exit_code=EXIT_ERROR,
                )
            if "at" not in mark and "norm_at" not in mark:
                raise RenderError(
                    f"marks[{idx}] ({mtype}) requires 'at' or 'norm_at'",
                    exit_code=EXIT_ERROR,
                )
            if mtype == "label":
                anchor = mark.get("anchor", "left")
                if anchor not in VALID_LABEL_ANCHORS:
                    raise RenderError(
                        f"marks[{idx}] invalid label anchor {anchor!r}",
                        exit_code=EXIT_ERROR,
                    )
                if mark.get("max_width") is not None:
                    mw = mark["max_width"]
                    if isinstance(mw, bool) or not isinstance(mw, (int, float)) or mw <= 0:
                        raise RenderError(
                            f"marks[{idx}] (label) max_width must be positive, got {mw!r}",
                            exit_code=EXIT_ERROR,
                        )
        elif mtype == "spotlight":
            holes = mark.get("holes")
            norm_holes = mark.get("norm_holes")
            if not (
                (isinstance(holes, list) and len(holes) > 0)
                or (isinstance(norm_holes, list) and len(norm_holes) > 0)
            ):
                raise RenderError(
                    f"marks[{idx}] (spotlight) requires non-empty 'holes' or 'norm_holes'",
                    exit_code=EXIT_ERROR,
                )


# ---------------------------------------------------------------------------
# CJK & Latin font resolution chain
# ---------------------------------------------------------------------------


def _discover_macos_asset_pingfang() -> list[str]:
    """Locate PingFang.ttc under macOS MobileAsset directories (Sequoia/Tahoe+)."""
    pattern = "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*.asset/AssetData/PingFang.ttc"
    return sorted(glob.glob(pattern))


def _fc_match_font(lang: str) -> str | None:
    """Query fontconfig (`fc-match`) for a font matching `lang` (e.g. 'zh' or 'en')."""
    try:
        proc = subprocess.run(
            ["fc-match", f":lang={lang}", "-f", "%{file}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    path = proc.stdout.strip()
    if path and os.path.isfile(path):
        return path
    return None


def _select_ttc_face_index(image_font_mod: Any, font_path: str, size: int) -> int:
    """For TTC collections (like PingFang.ttc / STHeiti / NotoSansCJK), prefer SC Regular."""
    if not font_path.lower().endswith(".ttc"):
        return 0
    best_idx = 0
    best_score = -1
    for idx in range(16):
        try:
            f = image_font_mod.truetype(font_path, size, index=idx)
        except Exception:
            break
        try:
            family, style = f.getname()
        except Exception:
            family, style = ("", "")
        fam_u = (family or "").upper()
        sty_u = (style or "").upper()
        score = 0
        if "SC" in fam_u or "CN" in fam_u or "HANS" in fam_u or "GB" in fam_u:
            score += 20
        if "REGULAR" in sty_u or "NORMAL" in sty_u or "W3" in sty_u:
            score += 10
        elif "MEDIUM" in sty_u or "W4" in sty_u:
            score += 7
        elif "LIGHT" in sty_u:
            score += 5
        if fam_u.startswith("."):
            score -= 5
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _font_supports_cjk(
    font: Any,
    text: str,
    *,
    font_path: str = "",
    face_index: int = 0,
) -> bool:
    """Verify the loaded FreeType font renders non-.notdef glyphs for ALL distinct CJK chars in `text`."""
    cjk_chars: list[str] = []
    seen: set[str] = set()
    for ch in text:
        if _is_cjk_char(ch) and not ch.isspace() and ch not in seen:
            seen.add(ch)
            cjk_chars.append(ch)
    if not cjk_chars:
        cjk_chars = ["中", "文"]

    mtime_ns = 0
    if font_path:
        try:
            mtime_ns = os.stat(font_path).st_mtime_ns
        except OSError:
            mtime_ns = 0

    notdef_mask: bytes | None = None
    for ch in cjk_chars:
        cache_key = (font_path, face_index, mtime_ns, ch) if font_path else None
        if cache_key is not None and cache_key in _CJK_GLYPH_CACHE:
            if not _CJK_GLYPH_CACHE[cache_key]:
                return False
            continue

        if notdef_mask is None:
            try:
                notdef_mask = bytes(font.getmask("\u0378"))
            except Exception:
                return False

        try:
            mask = bytes(font.getmask(ch))
        except Exception:
            if cache_key is not None:
                _CJK_GLYPH_CACHE[cache_key] = False
            return False

        ok = len(mask) > 0 and mask != notdef_mask
        if cache_key is not None:
            _CJK_GLYPH_CACHE[cache_key] = ok
        if not ok:
            return False

    return True


def resolve_font(
    size: int,
    *,
    text: str = "",
    spec_font_path: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Resolve a Pillow font at `size` pixels along the CJK-safe font chain."""
    _, _, _, ImageFont = _require_pil()
    needs_cjk = contains_cjk(text)

    ordered: list[str] = []
    env_font = os.environ.get("ANNOTATE_FONT", "").strip()
    if env_font:
        ordered.append(os.path.expanduser(env_font))
    if spec_font_path and str(spec_font_path).strip():
        ordered.append(os.path.expanduser(str(spec_font_path).strip()))

    for p in MACOS_CJK_FONT_CANDIDATES:
        ordered.append(p)
        if p == "/System/Library/Fonts/PingFang.ttc":
            ordered.extend(_discover_macos_asset_pingfang())

    zh_fc = _fc_match_font("zh")
    if zh_fc:
        ordered.append(zh_fc)
    ordered.extend(LINUX_CJK_FONT_CANDIDATES)

    if not needs_cjk:
        en_fc = _fc_match_font("en")
        if en_fc:
            ordered.append(en_fc)
        ordered.extend(LATIN_FONT_CANDIDATES)

    deduped: list[str] = []
    seen_paths: set[str] = set()
    for p in ordered:
        if p and p not in seen_paths:
            seen_paths.add(p)
            deduped.append(p)

    for candidate in deduped:
        if not os.path.isfile(candidate):
            continue
        idx = _select_ttc_face_index(ImageFont, candidate, size)
        try:
            font = ImageFont.truetype(candidate, size, index=idx)
        except Exception:
            continue
        if needs_cjk and not _font_supports_cjk(
            font, text, font_path=candidate, face_index=idx
        ):
            continue
        try:
            family, style = font.getname()
        except Exception:
            family, style = ("", "")
        return font, {
            "path": candidate,
            "index": idx,
            "family": family,
            "style": style,
            "cjk_verified": needs_cjk,
        }

    if needs_cjk:
        raise RenderError(
            "Text contains CJK characters, but no usable CJK font covering all characters "
            "was found in the font chain. Set ANNOTATE_FONT or defaults.font_path to a valid "
            "CJK font (e.g. PingFang, Hiragino Sans GB, or Noto Sans CJK).",
            exit_code=EXIT_MISSING_DEPENDENCY,
        )

    try:
        font = ImageFont.load_default(size=size)
    except TypeError:
        font = ImageFont.load_default()
    return font, {
        "path": "<pillow-default>",
        "index": 0,
        "family": "PillowDefault",
        "style": "Regular",
        "cjk_verified": False,
    }


# ---------------------------------------------------------------------------
# Color space & ICC handling (BUG-14, BUG-17)
# ---------------------------------------------------------------------------


def _icc_color_space(icc_profile: bytes | None) -> bytes | None:
    if icc_profile is None or len(icc_profile) < 20:
        return None
    return icc_profile[16:20]


def _prepare_canvas_and_icc(
    b_img: Any,
    decoded_img: Any,
    has_alpha: bool,
    image_mod: Any,
) -> tuple[Any, bytes | None, str, str | None]:
    """Build working `RGB`/`RGBA` canvas while enforcing strict ICC color-space compatibility.

    - Only passes through `icc_profile` verbatim when source is non-grayscale AND
      `icc_profile[16:20] == b"RGB "` (BUG-14).
    - For `GRAY` / `Lab ` / other non-RGB ICC profiles, attempts `ImageCms` conversion to sRGB
      and embeds the sRGB profile; if conversion is unsupported or fails, drops the incompatible
      ICC profile and records a clear manifest note (never embeds Lab/Gray ICC into RGB PNG).
    """
    icc_profile = b_img.info.get("icc_profile")
    target_mode = "RGBA" if has_alpha else "RGB"
    is_gray_src = b_img.mode in ("L", "LA")
    icc_cs = _icc_color_space(icc_profile)

    if icc_profile is None:
        canvas = decoded_img.copy()
        canvas.info.pop("icc_profile", None)
        return canvas, None, "none", None

    # Strict passthrough ONLY when source is not grayscale and ICC header is explicitly b"RGB "
    if not is_gray_src and b_img.mode != "LAB" and icc_cs == b"RGB ":
        canvas = decoded_img.copy()
        return canvas, icc_profile, "passthrough", None

    # Attempt ImageCms conversion to sRGB for GRAY, LAB, or non-RGB ICC profiles
    cs_label = icc_cs.decode("ascii", errors="replace").strip() if icc_cs else "UNKNOWN"
    try:
        from PIL import ImageCms

        src_prof = ImageCms.ImageCmsProfile(io.BytesIO(icc_profile))
        dst_prof = ImageCms.createProfile("sRGB")
        srgb_bytes = ImageCms.ImageCmsProfile(dst_prof).tobytes()

        if is_gray_src:
            l_band = b_img if b_img.mode == "L" else b_img.convert("L")
            rgb_conv = ImageCms.profileToProfile(l_band, src_prof, dst_prof, outputMode="RGB")
            if has_alpha:
                a_band = decoded_img.getchannel("A")
                canvas = image_mod.merge("RGBA", (*rgb_conv.split(), a_band))
            else:
                canvas = rgb_conv
        elif b_img.mode == "LAB":
            rgb_conv = ImageCms.profileToProfile(b_img, src_prof, dst_prof, outputMode="RGB")
            if has_alpha:
                a_band = decoded_img.getchannel("A")
                canvas = image_mod.merge("RGBA", (*rgb_conv.split(), a_band))
            else:
                canvas = rgb_conv
        else:
            # Non-RGB ICC attached to an RGB/RGBA/P image -> try converting via ImageCms
            rgb_src = decoded_img.convert("RGB")
            rgb_conv = ImageCms.profileToProfile(rgb_src, src_prof, dst_prof, outputMode="RGB")
            if has_alpha:
                a_band = decoded_img.getchannel("A")
                canvas = image_mod.merge("RGBA", (*rgb_conv.split(), a_band))
            else:
                canvas = rgb_conv

        canvas.info["icc_profile"] = srgb_bytes
        action = "converted_gray_to_srgb" if is_gray_src else "converted_to_srgb"
        return (
            canvas,
            srgb_bytes,
            action,
            f"Converted {b_img.mode} ({cs_label}) ICC profile to sRGB for {target_mode} output",
        )
    except Exception as exc:
        canvas = decoded_img.copy()
        canvas.info.pop("icc_profile", None)
        action = "dropped_mismatched_gray_icc" if (is_gray_src or icc_cs == b"GRAY") else "dropped_incompatible_icc"
        return (
            canvas,
            None,
            action,
            f"Dropped incompatible {cs_label} ICC profile when writing {target_mode} PNG: {exc}",
        )


# ---------------------------------------------------------------------------
# Tiled 4x SSAA geometry helpers (shared between renderer & verifier)
# ---------------------------------------------------------------------------


def _draw_rrect(draw: Any, rect: tuple[int, int, int, int], radius: int, **kwargs: Any) -> None:
    """Draw rounded or sharp rectangle (inclusive coordinates)."""
    x0, y0, x1, y1 = rect
    if x1 < x0 or y1 < y0:
        return
    r = max(0, min(int(radius), (x1 - x0 + 1) // 2, (y1 - y0 + 1) // 2))
    if r <= 0:
        draw.rectangle([x0, y0, x1, y1], **kwargs)
    else:
        draw.rounded_rectangle([x0, y0, x1, y1], radius=r, **kwargs)


def _downsample_mask_4x(
    tile_l: Any,
    target_size: tuple[int, int],
    image_mod: Any,
    chops_mod: Any,
) -> Any:
    """Downsample a 4x 'L' mask with LANCZOS clipped to exact 4x4 BOX non-zero support."""
    lz = tile_l.resize(target_size, _resampling(image_mod, "LANCZOS"))
    bx = tile_l.resize(target_size, _resampling(image_mod, "BOX"))
    support = bx.point(lambda p: 255 if p > 0 else 0)
    return chops_mod.darker(lz, support)


def _downsample_rgba_4x(
    tile_rgba: Any,
    target_size: tuple[int, int],
    image_mod: Any,
    chops_mod: Any,
) -> Any:
    """Downsample a 4x 'RGBA' tile with LANCZOS and clip alpha to exact 4x4 BOX support."""
    lz = tile_rgba.resize(target_size, _resampling(image_mod, "LANCZOS"))
    bx_a = tile_rgba.getchannel("A").resize(target_size, _resampling(image_mod, "BOX"))
    support = bx_a.point(lambda p: 255 if p > 0 else 0)
    lz_a = chops_mod.darker(lz.getchannel("A"), support)
    lz.putalpha(lz_a)
    return lz


def _max_channel_diff(img_a: Any, img_b: Any, chops_mod: Any) -> Any:
    """Return 1-band 'L' image of per-pixel max absolute difference across all bands (R,G,B[,A])."""
    bands_a = img_a.split()
    bands_b = img_b.split()
    diffs = [chops_mod.difference(ba, bb) for ba, bb in zip(bands_a, bands_b)]
    max_d = diffs[0]
    for d in diffs[1:]:
        max_d = chops_mod.lighter(max_d, d)
    return max_d


def _rrect_perimeter_points(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    radius: float,
) -> list[tuple[float, float]]:
    """Sample a closed polyline along a rounded rectangle perimeter."""
    r = max(0.0, min(radius, (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    pts: list[tuple[float, float]] = []
    if r <= 0.5:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]

    steps = max(8, int(round(r * 0.5)))
    corners = [
        (x1 - r, y0 + r, -math.pi / 2.0, 0.0),
        (x1 - r, y1 - r, 0.0, math.pi / 2.0),
        (x0 + r, y1 - r, math.pi / 2.0, math.pi),
        (x0 + r, y0 + r, math.pi, 3.0 * math.pi / 2.0),
    ]
    for cx, cy, a0, a1 in corners:
        for i in range(steps + 1):
            ang = a0 + (a1 - a0) * (i / steps)
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append(pts[0])
    return pts


def _draw_dashed_polyline(
    draw: Any,
    points: Sequence[tuple[float, float]],
    dash_len: float,
    gap_len: float,
    width: int,
    fill: Any,
) -> None:
    """Draw a dashed polyline along `points` using exact arc-length stepping."""
    if len(points) < 2:
        return
    dash = max(1.0, float(dash_len))
    gap = max(1.0, float(gap_len))
    drawing = True
    rem = dash

    for idx in range(len(points) - 1):
        ax, ay = points[idx]
        bx, by = points[idx + 1]
        seg_len = math.hypot(bx - ax, by - ay)
        if seg_len <= 1e-6:
            continue
        ux = (bx - ax) / seg_len
        uy = (by - ay) / seg_len
        pos = 0.0
        while pos < seg_len - 1e-6:
            step = min(rem, seg_len - pos)
            sx = ax + ux * pos
            sy = ay + uy * pos
            ex = ax + ux * (pos + step)
            ey = ay + uy * (pos + step)
            if drawing:
                draw.line([(sx, sy), (ex, ey)], fill=fill, width=width)
            pos += step
            rem -= step
            if rem <= 1e-6:
                drawing = not drawing
                rem = dash if drawing else gap


def _composite_solid_mask_on_canvas(
    canvas: Any,
    tile_box: tuple[int, int, int, int],
    color: tuple[int, int, int],
    mask_l: Any,
    image_mod: Any,
) -> None:
    """Alpha-composite solid `color` modulated by `mask_l` onto `canvas` at `tile_box`."""
    tx0, ty0, tx1, ty1 = tile_box
    tw, th = tx1 - tx0, ty1 - ty0
    if tw <= 0 or th <= 0:
        return
    if canvas.mode == "RGBA":
        ov = image_mod.new("RGBA", (tw, th), (*color, 0))
        ov.putalpha(mask_l)
        bg = canvas.crop(tile_box)
        merged = image_mod.alpha_composite(bg, ov)
        canvas.paste(merged, (tx0, ty0))
    else:
        solid = image_mod.new("RGB", (tw, th), color)
        bg = canvas.crop(tile_box)
        merged = image_mod.composite(solid, bg, mask_l)
        canvas.paste(merged, (tx0, ty0))


def _composite_rgba_tile_on_canvas(
    canvas: Any,
    tile_box: tuple[int, int, int, int],
    tile_rgba: Any,
    image_mod: Any,
) -> None:
    """Alpha-composite a 1x RGBA tile onto `canvas` at `tile_box` without touching zero-alpha px."""
    tx0, ty0, tx1, ty1 = tile_box
    if tx1 <= tx0 or ty1 <= ty0:
        return
    if canvas.mode == "RGBA":
        bg = canvas.crop(tile_box)
        merged = image_mod.alpha_composite(bg, tile_rgba)
        canvas.paste(merged, (tx0, ty0))
    else:
        bg = canvas.crop(tile_box).convert("RGBA")
        merged = image_mod.alpha_composite(bg, tile_rgba).convert("RGB")
        canvas.paste(merged, (tx0, ty0))


def _hist_median(hist: Sequence[int], total: int) -> float:
    """Exact median from a 256-bin histogram, averaging middle two order statistics when even (BUG-20)."""
    if total <= 0:
        return 255.0
    k1 = (total - 1) // 2
    k2 = total // 2
    acc = 0
    v1: int | None = None
    v2: int | None = None
    for val, count in enumerate(hist):
        if count <= 0:
            continue
        acc += count
        if v1 is None and acc > k1:
            v1 = val
        if v2 is None and acc > k2:
            v2 = val
            break
    if v1 is None:
        return 255.0
    if v2 is None:
        v2 = v1
    return (v1 + v2) / 2.0


def _median_luma_of_box(base_img: Any, box: Sequence[int]) -> float:
    """Compute exact BT.601 median luminance Y in [0, 255] inside `box` (BUG-17, BUG-20).

    Uses Pillow's identical BT.601 `RGB -> L` quantization for both RGB and RGBA inputs so
    opaque colors like `#00EE00` always select the exact same `blend="auto"` mode.
    """
    crop = base_img.crop((box[0], box[1], box[2], box[3]))
    if crop.mode == "RGBA":
        luma_bytes = crop.convert("RGB").convert("L").tobytes()
        alpha_bytes = crop.getchannel("A").tobytes()
        hist = [0] * 256
        opaque = 0
        for y_val, a_val in zip(luma_bytes, alpha_bytes):
            if a_val >= 128:
                hist[y_val] += 1
                opaque += 1
        if opaque == 0:
            return 0.0
        return _hist_median(hist, opaque)

    crop_l = crop.convert("RGB").convert("L")
    hist = crop_l.histogram()
    return _hist_median(hist, sum(hist))


def _wrap_text_lines(text: str, font_4x: Any, max_content_w: float | None) -> list[str]:
    """Wrap text into lines respecting explicit newlines and optional `max_content_w` (1x px)."""
    raw_paragraphs = text.split("\n")
    if max_content_w is None or max_content_w <= 0:
        return raw_paragraphs

    def measure_1x(s: str) -> float:
        if not s:
            return 0.0
        try:
            return float(font_4x.getlength(s)) / SSAA
        except AttributeError:
            bb = font_4x.getbbox(s)
            return float(bb[2] - bb[0]) / SSAA if bb else 0.0

    token_re = re.compile(
        r"\s+|[\u1100-\u11ff\u3000-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]"
        r"|[^\s\u1100-\u11ff\u3000-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]+"
    )

    lines: list[str] = []
    for para in raw_paragraphs:
        if not para:
            lines.append("")
            continue
        tokens = token_re.findall(para)
        cur = ""
        for tok in tokens:
            if not cur and tok.isspace():
                continue
            cand = cur + tok
            if measure_1x(cand) <= max_content_w:
                cur = cand
                continue
            if cur:
                lines.append(cur.rstrip())
                cur = ""
            if tok.isspace():
                continue
            if measure_1x(tok) <= max_content_w:
                cur = tok
            else:
                for ch in tok:
                    if cur and measure_1x(cur + ch) > max_content_w:
                        lines.append(cur)
                        cur = ch
                    else:
                        cur += ch
        if cur:
            lines.append(cur.rstrip())
    return lines or [""]


def _arrow_geometry(
    points: Sequence[Sequence[float | int]],
    stroke_width: int,
    head_length: int,
    head_width: int,
) -> dict[str, Any]:
    """Compute arrow shaft points and solid triangle head vertices in 1x pixel coordinates."""
    pts = [(float(p[0]), float(p[1])) for p in points]
    if len(pts) < 2:
        raise RenderError("Arrow requires at least 2 points", exit_code=EXIT_ERROR)

    tip = pts[-1]
    prev_idx = len(pts) - 2
    while prev_idx > 0 and math.hypot(tip[0] - pts[prev_idx][0], tip[1] - pts[prev_idx][1]) < 1e-6:
        prev_idx -= 1
    prev = pts[prev_idx]
    dx = tip[0] - prev[0]
    dy = tip[1] - prev[1]
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-6:
        ux, uy = 1.0, 0.0
    else:
        ux, uy = dx / seg_len, dy / seg_len
    px, py = -uy, ux

    hl = float(head_length)
    hw = float(head_width)
    base_cx = tip[0] - ux * hl
    base_cy = tip[1] - uy * hl
    head_tri = [
        tip,
        (base_cx + px * (hw / 2.0), base_cy + py * (hw / 2.0)),
        (base_cx - px * (hw / 2.0), base_cy - py * (hw / 2.0)),
    ]

    shaft_pts = list(pts[: prev_idx + 1])
    tuck = hl * 0.82
    if seg_len > tuck:
        shaft_pts.append((tip[0] - ux * tuck, tip[1] - uy * tuck))
    else:
        shaft_pts.append(prev)

    all_x = [p[0] for p in pts] + [p[0] for p in head_tri]
    all_y = [p[1] for p in pts] + [p[1] for p in head_tri]
    pad = max(3, int(math.ceil(stroke_width / 2.0)) + 2)
    bounds = [
        int(math.floor(min(all_x) - pad)),
        int(math.floor(min(all_y) - pad)),
        int(math.ceil(max(all_x) + pad)),
        int(math.ceil(max(all_y) + pad)),
    ]
    return {
        "shaft_pts": shaft_pts,
        "head_tri": head_tri,
        "bounds": bounds,
    }


# ---------------------------------------------------------------------------
# Shared exact 1x final-alpha tile/mask builders (BUG-8, BUG-10, BUG-11, BUG-13)
# ---------------------------------------------------------------------------


def _load_resolved_font_4x(mark: dict[str, Any], image_font_mod: Any) -> Any:
    font_size = int(mark["font_size"])
    fmeta = mark["font"]
    if fmeta["path"] == "<pillow-default>":
        try:
            return image_font_mod.load_default(size=font_size * SSAA)
        except TypeError:
            return image_font_mod.load_default()
    return image_font_mod.truetype(fmeta["path"], font_size * SSAA, index=int(fmeta.get("index", 0)))


def _build_frame_1x_mask(mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> Any:
    """Build exact 1x alpha mask for solid or dashed `frame` (shared by render & verify)."""
    Image, ImageChops, ImageDraw, _ = pil
    x0, y0, x1, y1 = mark["render_box"]
    tw, th = x1 - x0, y1 - y0
    sw = mark["stroke_width"]
    r = mark["radius"]

    tile_l = Image.new("L", (tw * SSAA, th * SSAA), 0)
    d = ImageDraw.Draw(tile_l)
    _draw_rrect(d, (0, 0, tw * SSAA - 1, th * SSAA - 1), r * SSAA, fill=255)
    in_x0 = sw * SSAA
    in_y0 = sw * SSAA
    in_x1 = (tw - sw) * SSAA - 1
    in_y1 = (th - sw) * SSAA - 1
    if in_x1 >= in_x0 and in_y1 >= in_y0:
        inner_r = max(0, (r - sw) * SSAA)
        _draw_rrect(d, (in_x0, in_y0, in_x1, in_y1), inner_r, fill=0)

    if mark.get("dashed"):
        dash_px, gap_px = mark["dash_pattern"]
        dash_mask = Image.new("L", (tw * SSAA, th * SSAA), 0)
        dd = ImageDraw.Draw(dash_mask)
        inset = (sw * SSAA) / 2.0
        pts = _rrect_perimeter_points(
            inset,
            inset,
            tw * SSAA - 1 - inset,
            th * SSAA - 1 - inset,
            max(0.0, r * SSAA - inset),
        )
        _draw_dashed_polyline(dd, pts, dash_px * SSAA, gap_px * SSAA, sw * SSAA + 4, fill=255)
        tile_l = ImageChops.darker(tile_l, dash_mask)

    return _downsample_mask_4x(tile_l, (tw, th), Image, ImageChops)


def _build_arrow_1x_mask(mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> Any:
    """Build exact 1x final alpha mask for solid or dashed `arrow` (BUG-8, BUG-10)."""
    Image, ImageChops, ImageDraw, _ = pil
    tx0, ty0, tx1, ty1 = mark["render_box"]
    tw, th = tx1 - tx0, ty1 - ty0
    sw = mark["stroke_width"]
    geom = _arrow_geometry(mark["points"], sw, mark["head_length"], mark["head_width"])

    tile_l = Image.new("L", (tw * SSAA, th * SSAA), 0)
    d = ImageDraw.Draw(tile_l)
    shaft_4x = [((p[0] - tx0) * SSAA, (p[1] - ty0) * SSAA) for p in geom["shaft_pts"]]
    head_4x = [((p[0] - tx0) * SSAA, (p[1] - ty0) * SSAA) for p in geom["head_tri"]]
    w4 = sw * SSAA
    rad4 = w4 / 2.0

    if mark.get("dashed"):
        dash_px, gap_px = mark["dash_pattern"]
        _draw_dashed_polyline(d, shaft_4x, dash_px * SSAA, gap_px * SSAA, w4, fill=255)
    else:
        if len(shaft_4x) >= 2:
            d.line(shaft_4x, fill=255, width=w4)
        for vx, vy in shaft_4x[:-1]:
            d.ellipse([vx - rad4, vy - rad4, vx + rad4, vy + rad4], fill=255)

    d.polygon(head_4x, fill=255)
    return _downsample_mask_4x(tile_l, (tw, th), Image, ImageChops)


def _build_badge_1x_tile(mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> Any:
    """Build exact 1x RGBA tile for `badge` (shared by render & verify)."""
    Image, ImageChops, ImageDraw, ImageFont = pil
    tx0, ty0, tx1, ty1 = mark["render_box"]
    tw, th = tx1 - tx0, ty1 - ty0
    ix0, iy0, ix1, iy1 = mark["ideal_box"]
    bg = tuple(mark["bg"])
    fg = tuple(mark["fg"])
    border = tuple(mark["border"]) if mark["border"] is not None else None
    bw = mark["border_width"]
    r = mark["radius"]
    text = mark["text"]
    font_size = mark["font_size"]
    font_4x = _load_resolved_font_4x(mark, ImageFont)

    tile_rgba = Image.new("RGBA", (tw * SSAA, th * SSAA), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile_rgba)

    ox0 = (ix0 - tx0) * SSAA
    oy0 = (iy0 - ty0) * SSAA
    ox1 = (ix1 - tx0) * SSAA - 1
    oy1 = (iy1 - ty0) * SSAA - 1

    _draw_rrect(d, (ox0, oy0, ox1, oy1), r * SSAA, fill=(*bg, 255))
    if border is not None and bw > 0:
        _draw_rrect(
            d,
            (ox0, oy0, ox1, oy1),
            r * SSAA,
            outline=(*border, 255),
            width=bw * SSAA,
        )

    bb = font_4x.getbbox(text) or (0, 0, font_size * SSAA, font_size * SSAA)
    box_w4 = (ix1 - ix0) * SSAA
    box_h4 = (iy1 - iy0) * SSAA
    draw_x = ox0 + (box_w4 - (bb[2] - bb[0])) / 2.0 - bb[0]
    draw_y = oy0 + (box_h4 - (bb[3] - bb[1])) / 2.0 - bb[1]
    d.text((draw_x, draw_y), text, fill=(*fg, 255), font=font_4x)

    pill_mask = Image.new("L", (tw * SSAA, th * SSAA), 0)
    pm_draw = ImageDraw.Draw(pill_mask)
    _draw_rrect(pm_draw, (ox0, oy0, ox1, oy1), r * SSAA, fill=255)
    clipped_a = ImageChops.darker(tile_rgba.getchannel("A"), pill_mask)
    tile_rgba.putalpha(clipped_a)

    return _downsample_rgba_4x(tile_rgba, (tw, th), Image, ImageChops)


def _build_label_1x_tile(mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> Any:
    """Build exact 1x RGBA tile for `label` (shared by render & verify — BUG-8)."""
    Image, ImageChops, ImageDraw, ImageFont = pil
    tx0, ty0, tx1, ty1 = mark["render_box"]
    tw, th = tx1 - tx0, ty1 - ty0
    ix0, iy0, ix1, iy1 = mark["ideal_box"]
    bg = tuple(mark["bg"]) if mark["bg"] is not None else None
    fg = tuple(mark["fg"])
    border = tuple(mark["border"]) if mark["border"] is not None else None
    bw = mark["border_width"]
    pl, pt, pr, pb = mark["padding"]
    r = mark["radius"]
    lines = mark["lines"]
    font_size = mark["font_size"]
    line_gap = mark["line_gap"]
    font_4x = _load_resolved_font_4x(mark, ImageFont)

    tile_rgba = Image.new("RGBA", (tw * SSAA, th * SSAA), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile_rgba)

    ox0 = (ix0 - tx0) * SSAA
    oy0 = (iy0 - ty0) * SSAA
    ox1 = (ix1 - tx0) * SSAA - 1
    oy1 = (iy1 - ty0) * SSAA - 1

    if bg is not None:
        _draw_rrect(d, (ox0, oy0, ox1, oy1), r * SSAA, fill=(*bg, 255))
    if border is not None and bw > 0:
        _draw_rrect(
            d,
            (ox0, oy0, ox1, oy1),
            r * SSAA,
            outline=(*border, 255),
            width=bw * SSAA,
        )

    cur_y = oy0 + pt * SSAA
    for ln in lines:
        bb = font_4x.getbbox(ln) or (0, 0, 0, font_size * SSAA)
        lh4 = max(font_size * SSAA, bb[3] - bb[1])
        draw_x = ox0 + pl * SSAA - bb[0]
        draw_y = cur_y + (lh4 - (bb[3] - bb[1])) / 2.0 - bb[1]
        if ln:
            d.text((draw_x, draw_y), ln, fill=(*fg, 255), font=font_4x)
        cur_y += lh4 + line_gap * SSAA

    # BUG-18: Only clip against rounded-rect frame when bg or border exists; transparent
    # borderless text labels keep raw glyph alpha so padding=0 strokes (e.g. 'W') are never clipped!
    if bg is not None or border is not None:
        clip_mask = Image.new("L", (tw * SSAA, th * SSAA), 0)
        cm_draw = ImageDraw.Draw(clip_mask)
        _draw_rrect(cm_draw, (ox0, oy0, ox1, oy1), r * SSAA, fill=255)
        clipped_a = ImageChops.darker(tile_rgba.getchannel("A"), clip_mask)
        tile_rgba.putalpha(clipped_a)

    return _downsample_rgba_4x(tile_rgba, (tw, th), Image, ImageChops)


def _build_highlight_eff_mask(mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> Any:
    """Build exact 1x effective-alpha mask for `highlight` (0 everywhere when alpha == 0)."""
    Image, ImageChops, ImageDraw, _ = pil
    x0, y0, x1, y1 = mark["render_box"]
    tw, th = x1 - x0, y1 - y0
    alpha = int(mark["alpha"])
    if alpha <= 0:
        return Image.new("L", (tw, th), 0)

    tile_l = Image.new("L", (tw * SSAA, th * SSAA), 0)
    d = ImageDraw.Draw(tile_l)
    _draw_rrect(d, (0, 0, tw * SSAA - 1, th * SSAA - 1), mark["radius"] * SSAA, fill=255)
    mask_1x = _downsample_mask_4x(tile_l, (tw, th), Image, ImageChops)
    if alpha < 255:
        mask_1x = mask_1x.point(lambda p, a=alpha: (p * a + 127) // 255)
    return mask_1x


def _cluster_overlapping_holes(
    holes: list[list[int]],
    bw: int,
    bh: int,
) -> list[list[list[int]]]:
    """Group spotlight holes whose AA-padded local tiles intersect."""
    n = len(holes)
    if n <= 1:
        return [holes] if n == 1 else []

    padded = [
        (max(0, h[0] - 2), max(0, h[1] - 2), min(bw, h[2] + 2), min(bh, h[3] + 2))
        for h in holes
    ]
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        ax0, ay0, ax1, ay1 = padded[i]
        for j in range(i + 1, n):
            bx0, by0, bx1, by1 = padded[j]
            if min(ax1, bx1) > max(ax0, bx0) and min(ay1, by1) > max(ay0, by0):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    groups: dict[int, list[list[int]]] = {}
    for idx, h in enumerate(holes):
        groups.setdefault(find(idx), []).append(h)
    return list(groups.values())


def _build_spotlight_eff_mask(
    mark: dict[str, Any],
    canvas_size: tuple[int, int],
    pil: tuple[Any, Any, Any, Any],
) -> Any:
    """Build exact 1x effective-alpha mask for `spotlight` (shared by render & verify)."""
    Image, ImageChops, ImageDraw, _ = pil
    bw, bh = canvas_size
    dim_alpha = int(mark["dim_alpha"])
    if dim_alpha <= 0:
        return Image.new("L", (bw, bh), 0)

    radius = int(mark["radius"])
    spot_mask = Image.new("L", (bw, bh), 255)
    clusters = _cluster_overlapping_holes(mark["holes"], bw, bh)
    max_chunk = 512

    for cluster in clusters:
        cx0 = max(0, min(h[0] for h in cluster) - 2)
        cy0 = max(0, min(h[1] for h in cluster) - 2)
        cx1 = min(bw, max(h[2] for h in cluster) + 2)
        cy1 = min(bh, max(h[3] for h in cluster) + 2)
        if cx1 <= cx0 or cy1 <= cy0:
            continue

        for qy0 in range(cy0, cy1, max_chunk):
            qy1 = min(cy1, qy0 + max_chunk)
            for qx0 in range(cx0, cx1, max_chunk):
                qx1 = min(cx1, qx0 + max_chunk)
                px0 = max(0, qx0 - 4)
                py0 = max(0, qy0 - 4)
                px1 = min(bw, qx1 + 4)
                py1 = min(bh, qy1 + 4)
                pw, ph = px1 - px0, py1 - py0
                if pw <= 0 or ph <= 0:
                    continue

                tile_l = Image.new("L", (pw * SSAA, ph * SSAA), 255)
                d = ImageDraw.Draw(tile_l)
                carved_any = False
                for hx0, hy0, hx1, hy1 in cluster:
                    if min(hx1, px1) <= max(hx0, px0) or min(hy1, py1) <= max(hy0, py0):
                        continue
                    _draw_rrect(
                        d,
                        (
                            (hx0 - px0) * SSAA,
                            (hy0 - py0) * SSAA,
                            (hx1 - px0) * SSAA - 1,
                            (hy1 - py0) * SSAA - 1,
                        ),
                        radius * SSAA,
                        fill=0,
                    )
                    carved_any = True
                if not carved_any:
                    continue

                clean_1x = _downsample_mask_4x(tile_l, (pw, ph), Image, ImageChops)
                inner = clean_1x.crop((qx0 - px0, qy0 - py0, qx1 - px0, qy1 - py0))
                existing = spot_mask.crop((qx0, qy0, qx1, qy1))
                spot_mask.paste(ImageChops.darker(existing, inner), (qx0, qy0))

    return spot_mask.point(lambda p, a=dim_alpha: (p * a + 127) // 255)


# ---------------------------------------------------------------------------
# Spec resolution pipeline
# ---------------------------------------------------------------------------


def _resolve_base_path(base_str: str, spec_dir: Path | None) -> Path:
    p = Path(base_str).expanduser()
    if p.is_absolute():
        return p
    if spec_dir is not None:
        candidate = spec_dir / p
        if candidate.exists():
            return candidate.resolve()
    return p.resolve()


def _resolve_mark_box(
    mark: dict[str, Any],
    base_for_snap: Any,
    base_size: tuple[int, int],
    defaults: dict[str, Any],
    adaptive: dict[str, Any],
    *,
    allow_padding: bool = True,
) -> tuple[list[int], list[int], dict[str, Any] | None]:
    """Resolve `norm_box`/`box` -> optional `snap` -> `padding`.

    Returns `(padded_box, raw_box_pre_padding, snap_info)`.
    """
    if "box" in mark and mark["box"] is not None:
        raw_box = locate.clamp_box(mark["box"], base_size)
    else:
        raw_box = locate.norm_to_pixel_box(mark["norm_box"], base_size)

    snap_mode = mark.get("snap", "none")
    snap_info: dict[str, Any] | None = None
    if snap_mode != "none":
        snap_info = locate.snap_region(
            base_for_snap,
            raw_box,
            mode=snap_mode,
            search_pad=mark.get("search_pad"),
        )
        cur_box = snap_info["snapped_box"]
    else:
        cur_box = raw_box

    if not allow_padding:
        clamped = locate.clamp_box(cur_box, base_size)
        return clamped, list(clamped), snap_info

    if "padding" in mark and mark["padding"] is not None:
        pad_4 = locate.expand_padding(mark["padding"])
    elif defaults.get("padding") is not None:
        pad_4 = locate.expand_padding(defaults["padding"])
    else:
        pad_4 = locate.expand_padding(adaptive["padding"])

    padded_box = locate.apply_padding(cur_box, pad_4, base_size)
    return padded_box, list(cur_box), snap_info


def _resolve_all_marks(
    spec: dict[str, Any],
    base_for_analysis: Any,
) -> tuple[list[dict[str, Any]], list[str], dict[str, dict[str, Any]]]:
    """Resolve every mark's geometry, group alignment, colors, and fonts."""
    bw, bh = base_for_analysis.size
    base_size = (bw, bh)
    adaptive = compute_adaptive_defaults(bw, bh)
    defaults = spec.get("defaults") or {}
    groups = spec.get("groups") or {}
    spec_font_path = defaults.get("font_path")

    def pick_default(mark: dict[str, Any], key: str, fallback: Any) -> Any:
        if key in mark and mark[key] is not None:
            return mark[key]
        if key in defaults and defaults[key] is not None:
            return defaults[key]
        return fallback

    warnings: list[str] = []
    fonts_used: dict[str, dict[str, Any]] = {}
    resolved_marks: list[dict[str, Any]] = []
    group_candidates: list[dict[str, Any]] = []

    used_ids: set[str] = {
        m["id"] for m in spec["marks"] if isinstance(m.get("id"), str) and m["id"].strip()
    }
    auto_seq = 1

    for raw_mark in spec["marks"]:
        mid = raw_mark.get("id")
        if not mid:
            while f"m{auto_seq}" in used_ids:
                auto_seq += 1
            mid = f"m{auto_seq}"
            used_ids.add(mid)
            auto_seq += 1

        mtype = raw_mark["type"]
        entry: dict[str, Any] = {"id": mid, "type": mtype}

        if mtype == "frame":
            box, pre_pad_box, snap_info = _resolve_mark_box(
                raw_mark, base_for_analysis, base_size, defaults, adaptive, allow_padding=True
            )
            sw = max(1, int(pick_default(raw_mark, "stroke_width", adaptive["stroke_width"])))
            derived_radius = max(4, sw * 2)
            radius = max(0, int(pick_default(raw_mark, "radius", derived_radius)))
            color = parse_color(raw_mark.get("color"), (220, 38, 38))
            dashed = bool(raw_mark.get("dashed", False))
            dp = raw_mark.get("dash_pattern")
            if dp is not None:
                if not (isinstance(dp, (list, tuple)) and len(dp) == 2):
                    raise RenderError(f"Mark '{mid}': dash_pattern must be [dash, gap]", exit_code=EXIT_ERROR)
                dash_pattern = [max(1, int(dp[0])), max(1, int(dp[1]))]
            else:
                dash_pattern = [sw * 3, sw * 2]
            entry.update(
                {
                    "box": box,
                    "raw_box": pre_pad_box,
                    "render_box": box,
                    "group": raw_mark.get("group"),
                    "color": list(color),
                    "color_hex": color_to_hex(color),
                    "stroke_width": sw,
                    "radius": radius,
                    "dashed": dashed,
                    "dash_pattern": dash_pattern,
                    "snap": snap_info,
                }
            )
            group_candidates.append(entry)

        elif mtype == "highlight":
            box, pre_pad_box, snap_info = _resolve_mark_box(
                raw_mark, base_for_analysis, base_size, defaults, adaptive, allow_padding=True
            )
            eff_sw = max(1, int(pick_default(raw_mark, "stroke_width", adaptive["stroke_width"])))
            derived_radius = max(4, eff_sw * 2)
            radius = max(0, int(pick_default(raw_mark, "radius", derived_radius)))
            color = parse_color(raw_mark.get("color"), (254, 240, 138))
            blend = raw_mark.get("blend", "auto")
            alpha_spec = raw_mark.get("alpha")
            entry.update(
                {
                    "box": box,
                    "raw_box": pre_pad_box,
                    "render_box": box,
                    "group": raw_mark.get("group"),
                    "color": list(color),
                    "color_hex": color_to_hex(color),
                    "blend": blend,
                    "alpha_spec": None if alpha_spec is None else max(0, min(255, int(alpha_spec))),
                    "radius": radius,
                    "snap": snap_info,
                }
            )
            group_candidates.append(entry)

        elif mtype == "redact":
            # BUG-1, BUG-3, BUG-8: redact never snaps, never pads, never joins groups; BUG-24: block_size >= 1
            if "box" in raw_mark and raw_mark["box"] is not None:
                box = locate.clamp_box(raw_mark["box"], base_size)
            else:
                box = locate.norm_to_pixel_box(raw_mark["norm_box"], base_size)
            style = raw_mark.get("style", "mosaic")
            color = parse_color(raw_mark.get("color"), (15, 23, 42))
            if raw_mark.get("block_size") is not None:
                block_size = max(1, int(raw_mark["block_size"]))
            else:
                block_size = adaptive["block_size"]
            entry.update(
                {
                    "box": box,
                    "render_box": box,
                    "style": style,
                    "color": list(color),
                    "color_hex": color_to_hex(color),
                    "block_size": block_size,
                    "snap": None,
                }
            )

        elif mtype == "arrow":
            if "points" in raw_mark and raw_mark["points"] is not None:
                pts = [[int(round(p[0])), int(round(p[1]))] for p in raw_mark["points"]]
            elif "norm_points" in raw_mark and raw_mark["norm_points"] is not None:
                pts = [locate.norm_to_pixel_point(p, base_size) for p in raw_mark["norm_points"]]
            elif "from" in raw_mark and "to" in raw_mark:
                pts = [
                    [int(round(raw_mark["from"][0])), int(round(raw_mark["from"][1]))],
                    [int(round(raw_mark["to"][0])), int(round(raw_mark["to"][1]))],
                ]
            else:
                pts = [
                    locate.norm_to_pixel_point(raw_mark["norm_from"], base_size),
                    locate.norm_to_pixel_point(raw_mark["norm_to"], base_size),
                ]
            if len(pts) < 2:
                raise RenderError(f"Mark '{mid}' (arrow) requires at least 2 points", exit_code=EXIT_ERROR)
            sw = max(1, int(pick_default(raw_mark, "stroke_width", adaptive["stroke_width"])))
            # BUG-24: honor explicit head_length / head_width >= 1 without clamping up to 4
            if raw_mark.get("head_length") is not None:
                head_length = max(1, int(raw_mark["head_length"]))
            else:
                head_length = max(10, sw * 4)
            if raw_mark.get("head_width") is not None:
                head_width = max(1, int(raw_mark["head_width"]))
            else:
                head_width = max(8, sw * 3)
            color = parse_color(raw_mark.get("color"), (220, 38, 38))
            dashed = bool(raw_mark.get("dashed", False))
            dp = raw_mark.get("dash_pattern")
            dash_pattern = (
                [max(1, int(dp[0])), max(1, int(dp[1]))]
                if (isinstance(dp, (list, tuple)) and len(dp) == 2)
                else [sw * 3, sw * 2]
            )
            geom = _arrow_geometry(pts, sw, head_length, head_width)
            b = geom["bounds"]
            if b[0] < 0 or b[1] < 0 or b[2] > bw or b[3] > bh:
                warnings.append(
                    f"Mark '{mid}' (arrow) extends beyond canvas ({bw}x{bh}): bounds={b}"
                )
            clipped = [
                max(0, min(bw, b[0])),
                max(0, min(bh, b[1])),
                max(0, min(bw, b[2])),
                max(0, min(bh, b[3])),
            ]
            entry.update(
                {
                    "points": pts,
                    "color": list(color),
                    "color_hex": color_to_hex(color),
                    "stroke_width": sw,
                    "head_length": head_length,
                    "head_width": head_width,
                    "dashed": dashed,
                    "dash_pattern": dash_pattern,
                    "ideal_box": b,
                    "render_box": clipped,
                }
            )

        elif mtype == "badge":
            text = raw_mark["text"]
            at = (
                [int(round(raw_mark["at"][0])), int(round(raw_mark["at"][1]))]
                if "at" in raw_mark and raw_mark["at"] is not None
                else locate.norm_to_pixel_point(raw_mark["norm_at"], base_size)
            )
            font_size = max(8, int(pick_default(raw_mark, "font_size", adaptive["font_size"])))
            bg = parse_color(raw_mark.get("bg"), (220, 38, 38))
            fg = parse_color(raw_mark.get("fg"), (255, 255, 255))
            border = (
                parse_color(raw_mark["border"])
                if raw_mark.get("border") is not None
                else None
            )
            border_width = (
                max(1, int(raw_mark.get("border_width") or max(1, round(font_size * 0.1))))
                if border is not None
                else 0
            )
            min_radius = max(6, int(raw_mark.get("min_radius") or max(12, round(font_size * 0.72))))

            font_4x, font_meta = resolve_font(font_size * SSAA, text=text, spec_font_path=spec_font_path)
            fonts_used[mid] = font_meta

            bb = font_4x.getbbox(text) or (0, 0, font_size * SSAA, font_size * SSAA)
            text_w = (bb[2] - bb[0]) / float(SSAA)
            text_h = (bb[3] - bb[1]) / float(SSAA)

            diameter = max(min_radius * 2, int(math.ceil(text_h + font_size * 0.55)))
            if text_w + font_size * 0.6 <= diameter:
                box_w = diameter
                box_h = diameter
            else:
                box_h = diameter
                box_w = int(math.ceil(text_w + font_size * 0.9))
            radius = box_h // 2

            x0 = int(round(at[0] - box_w / 2.0))
            y0 = int(round(at[1] - box_h / 2.0))
            ideal_box = [x0, y0, x0 + box_w, y0 + box_h]
            if ideal_box[0] < 0 or ideal_box[1] < 0 or ideal_box[2] > bw or ideal_box[3] > bh:
                warnings.append(
                    f"Mark '{mid}' (badge) extends beyond canvas ({bw}x{bh}): box={ideal_box}"
                )
            clipped = [
                max(0, min(bw, ideal_box[0])),
                max(0, min(bh, ideal_box[1])),
                max(0, min(bw, ideal_box[2])),
                max(0, min(bh, ideal_box[3])),
            ]
            entry.update(
                {
                    "text": text,
                    "at": at,
                    "bg": list(bg),
                    "fg": list(fg),
                    "border": list(border) if border is not None else None,
                    "border_width": border_width,
                    "font_size": font_size,
                    "font": font_meta,
                    "min_radius": min_radius,
                    "radius": radius,
                    "ideal_box": ideal_box,
                    "render_box": clipped,
                }
            )

        elif mtype == "label":
            text = raw_mark["text"]
            at = (
                [int(round(raw_mark["at"][0])), int(round(raw_mark["at"][1]))]
                if "at" in raw_mark and raw_mark["at"] is not None
                else locate.norm_to_pixel_point(raw_mark["norm_at"], base_size)
            )
            anchor = raw_mark.get("anchor", "left")
            font_size = max(8, int(pick_default(raw_mark, "font_size", adaptive["font_size"])))
            bg = (
                None
                if ("bg" in raw_mark and raw_mark["bg"] is None)
                else parse_color(raw_mark.get("bg"), (255, 255, 255))
            )
            fg = parse_color(raw_mark.get("fg"), (15, 23, 42))
            if "border" in raw_mark:
                border = None if raw_mark["border"] is None else parse_color(raw_mark["border"])
            else:
                border = (203, 213, 225)
            border_width = (
                max(1, int(raw_mark.get("border_width") or 1)) if border is not None else 0
            )
            pad_raw = raw_mark.get("padding")
            pad_4 = locate.expand_padding(pad_raw, default_pad=(10, 6))
            pl, pt, pr, pb = pad_4
            radius = max(0, int(raw_mark["radius"])) if raw_mark.get("radius") is not None else 6
            max_width = raw_mark.get("max_width")
            # BUG-24: use actual available inner width without forcing up to font_size
            max_content_w = (
                max(1.0, float(max_width) - pl - pr)
                if max_width is not None
                else None
            )

            font_4x, font_meta = resolve_font(font_size * SSAA, text=text, spec_font_path=spec_font_path)
            fonts_used[mid] = font_meta

            lines = _wrap_text_lines(text, font_4x, max_content_w)
            line_bboxes = [font_4x.getbbox(ln) or (0, 0, 0, font_size * SSAA) for ln in lines]
            line_widths = [(bb[2] - bb[0]) / float(SSAA) for bb in line_bboxes]
            line_heights = [max(float(font_size), (bb[3] - bb[1]) / float(SSAA)) for bb in line_bboxes]
            line_gap = max(3.0, font_size * 0.28)
            content_w = max(line_widths) if line_widths else float(font_size)
            content_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)

            box_w = int(math.ceil(content_w + pl + pr))
            box_h = int(math.ceil(content_h + pt + pb))

            ax, ay = at
            if anchor == "left":
                x0, y0 = ax, int(round(ay - box_h / 2.0))
            elif anchor == "right":
                x0, y0 = ax - box_w, int(round(ay - box_h / 2.0))
            elif anchor == "center":
                x0, y0 = int(round(ax - box_w / 2.0)), int(round(ay - box_h / 2.0))
            elif anchor == "top-left":
                x0, y0 = ax, ay
            elif anchor == "top-right":
                x0, y0 = ax - box_w, ay
            elif anchor == "bottom-left":
                x0, y0 = ax, ay - box_h
            elif anchor == "bottom-right":
                x0, y0 = ax - box_w, ay - box_h
            elif anchor == "top-center":
                x0, y0 = int(round(ax - box_w / 2.0)), ay
            else:
                x0, y0 = int(round(ax - box_w / 2.0)), ay - box_h

            ideal_box = [x0, y0, x0 + box_w, y0 + box_h]
            if ideal_box[0] < 0 or ideal_box[1] < 0 or ideal_box[2] > bw or ideal_box[3] > bh:
                warnings.append(
                    f"Mark '{mid}' (label) extends beyond canvas ({bw}x{bh}): box={ideal_box}"
                )
            clipped = [
                max(0, min(bw, ideal_box[0])),
                max(0, min(bh, ideal_box[1])),
                max(0, min(bw, ideal_box[2])),
                max(0, min(bh, ideal_box[3])),
            ]
            entry.update(
                {
                    "text": text,
                    "lines": lines,
                    "at": at,
                    "anchor": anchor,
                    "bg": list(bg) if bg is not None else None,
                    "fg": list(fg),
                    "border": list(border) if border is not None else None,
                    "border_width": border_width,
                    "font_size": font_size,
                    "font": font_meta,
                    "padding": list(pad_4),
                    "radius": radius,
                    "max_width": max_width,
                    "line_gap": round(line_gap, 2),
                    "ideal_box": ideal_box,
                    "render_box": clipped,
                }
            )

        elif mtype == "spotlight":
            if "holes" in raw_mark and raw_mark["holes"] is not None:
                holes = [locate.clamp_box(h, base_size) for h in raw_mark["holes"]]
            else:
                holes = [locate.norm_to_pixel_box(h, base_size) for h in raw_mark["norm_holes"]]
            if raw_mark.get("padding") is not None:
                pad_4 = locate.expand_padding(raw_mark["padding"])
                holes = [locate.apply_padding(h, pad_4, base_size) for h in holes]
            radius = max(0, int(raw_mark["radius"])) if raw_mark.get("radius") is not None else 8
            dim_color = parse_color(raw_mark.get("dim_color"), (15, 23, 42))
            dim_alpha = max(0, min(255, int(raw_mark.get("dim_alpha", 115))))
            union_holes = [
                min(h[0] for h in holes),
                min(h[1] for h in holes),
                max(h[2] for h in holes),
                max(h[3] for h in holes),
            ]
            entry.update(
                {
                    "holes": holes,
                    "radius": radius,
                    "dim_color": list(dim_color),
                    "dim_color_hex": color_to_hex(dim_color),
                    "dim_alpha": dim_alpha,
                    "render_box": [0, 0, bw, bh],
                    "focus_box": union_holes,
                }
            )

        resolved_marks.append(entry)

    if group_candidates and groups:
        aligned, grp_warnings = locate.apply_group_alignment(group_candidates, groups, base_size)
        warnings.extend(grp_warnings)
        aligned_by_id = {item["id"]: item["box"] for item in aligned}
        for m in resolved_marks:
            if m["id"] in aligned_by_id:
                m["box"] = aligned_by_id[m["id"]]
                m["render_box"] = aligned_by_id[m["id"]]

    for m in resolved_marks:
        if m["type"] == "highlight":
            med_y = _median_luma_of_box(base_for_analysis, m["render_box"])
            m["median_luma"] = round(med_y, 2)
            req_blend = m["blend"]
            if req_blend == "auto":
                resolved_blend = "multiply" if med_y >= 140.0 else "screen"
            else:
                resolved_blend = req_blend
            m["resolved_blend"] = resolved_blend
            if m["alpha_spec"] is not None:
                m["alpha"] = m["alpha_spec"]
            else:
                m["alpha"] = 255 if resolved_blend == "multiply" else 96

    return resolved_marks, warnings, fonts_used


# ---------------------------------------------------------------------------
# Per-primitive tiled 4x SSAA renderers
# ---------------------------------------------------------------------------


def _render_frame(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, _, _, _ = pil
    x0, y0, x1, y1 = mark["render_box"]
    if x1 <= x0 or y1 <= y0:
        return
    mask_1x = _build_frame_1x_mask(mark, pil)
    _composite_solid_mask_on_canvas(canvas, (x0, y0, x1, y1), tuple(mark["color"]), mask_1x, Image)


def _render_highlight(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, ImageChops, _, _ = pil
    x0, y0, x1, y1 = mark["render_box"]
    tw, th = x1 - x0, y1 - y0
    if tw <= 0 or th <= 0 or int(mark["alpha"]) <= 0:
        return
    color = tuple(mark["color"])
    blend = mark["resolved_blend"]
    mask_1x = _build_highlight_eff_mask(mark, pil)

    bg_crop = canvas.crop((x0, y0, x1, y1))
    color_img = Image.new("RGB", (tw, th), color)

    if canvas.mode == "RGBA":
        bg_rgb = bg_crop.convert("RGB")
        bg_a = bg_crop.getchannel("A")
        if blend == "multiply":
            blended_rgb = ImageChops.multiply(bg_rgb, color_img)
            eff_src_rgb = Image.composite(blended_rgb, color_img, bg_a)
        elif blend == "screen":
            blended_rgb = ImageChops.screen(bg_rgb, color_img)
            eff_src_rgb = Image.composite(blended_rgb, color_img, bg_a)
        else:
            eff_src_rgb = color_img
        ov_rgba = Image.merge("RGBA", (*eff_src_rgb.split(), mask_1x))
        out_rgba = Image.alpha_composite(bg_crop, ov_rgba)
        canvas.paste(out_rgba, (x0, y0))
    else:
        if blend == "multiply":
            blended_rgb = ImageChops.multiply(bg_crop, color_img)
        elif blend == "screen":
            blended_rgb = ImageChops.screen(bg_crop, color_img)
        else:
            blended_rgb = color_img
        out_rgb = Image.composite(blended_rgb, bg_crop, mask_1x)
        canvas.paste(out_rgb, (x0, y0))


def _render_arrow(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, _, _, _ = pil
    tx0, ty0, tx1, ty1 = mark["render_box"]
    if tx1 <= tx0 or ty1 <= ty0:
        return
    mask_1x = _build_arrow_1x_mask(mark, pil)
    _composite_solid_mask_on_canvas(canvas, (tx0, ty0, tx1, ty1), tuple(mark["color"]), mask_1x, Image)


def _render_badge(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, _, _, _ = pil
    tx0, ty0, tx1, ty1 = mark["render_box"]
    if tx1 <= tx0 or ty1 <= ty0:
        return
    tile_1x = _build_badge_1x_tile(mark, pil)
    _composite_rgba_tile_on_canvas(canvas, (tx0, ty0, tx1, ty1), tile_1x, Image)


def _render_label(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, _, _, _ = pil
    tx0, ty0, tx1, ty1 = mark["render_box"]
    if tx1 <= tx0 or ty1 <= ty0:
        return
    tile_1x = _build_label_1x_tile(mark, pil)
    _composite_rgba_tile_on_canvas(canvas, (tx0, ty0, tx1, ty1), tile_1x, Image)


def _render_redact(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, _, ImageDraw, _ = pil
    x0, y0, x1, y1 = mark["render_box"]
    rw, rh = x1 - x0, y1 - y0
    if rw <= 0 or rh <= 0:
        return

    if mark["style"] == "solid":
        color = tuple(mark["color"])
        fill_val = (*color, 255) if canvas.mode == "RGBA" else color
        patch = Image.new(canvas.mode, (rw, rh), fill_val)
        canvas.paste(patch, (x0, y0))
        return

    region = canvas.crop((x0, y0, x1, y1))
    bs = mark["block_size"]
    n_ch = len(region.getbands())
    raw = region.tobytes()
    out_img = Image.new(region.mode, (rw, rh))
    draw = ImageDraw.Draw(out_img)

    for by in range(0, rh, bs):
        by1 = min(rh, by + bs)
        for bx in range(0, rw, bs):
            bx1 = min(rw, bx + bs)
            count = (bx1 - bx) * (by1 - by)
            if n_ch == 4:
                # BUG-13: Alpha-weighted RGB mean prevents hidden RGB of alpha==0 pixels from leaking
                sum_ra = 0
                sum_ga = 0
                sum_ba = 0
                sum_a = 0
                for py in range(by, by1):
                    row_off = (py * rw + bx) * 4
                    for px_off in range(row_off, row_off + (bx1 - bx) * 4, 4):
                        a = raw[px_off + 3]
                        if a > 0:
                            sum_ra += raw[px_off] * a
                            sum_ga += raw[px_off + 1] * a
                            sum_ba += raw[px_off + 2] * a
                            sum_a += a
                mean_a = (sum_a + count // 2) // count
                if sum_a == 0:
                    mean_px: tuple[int, ...] = (0, 0, 0, 0)
                else:
                    # BUG-19: Exact integer truncation `sum(c * a) // sum(a)` per spec.md
                    mean_px = (
                        sum_ra // sum_a,
                        sum_ga // sum_a,
                        sum_ba // sum_a,
                        mean_a,
                    )
            else:
                sums = [0] * n_ch
                for py in range(by, by1):
                    row_off = (py * rw + bx) * n_ch
                    for px_off in range(row_off, row_off + (bx1 - bx) * n_ch, n_ch):
                        for c in range(n_ch):
                            sums[c] += raw[px_off + c]
                mean_px = tuple((s + count // 2) // count for s in sums)
            draw.rectangle([bx, by, bx1 - 1, by1 - 1], fill=mean_px)

    canvas.paste(out_img, (x0, y0))


def _render_spotlight(canvas: Any, mark: dict[str, Any], pil: tuple[Any, Any, Any, Any]) -> None:
    Image, _, _, _ = pil
    bw, bh = canvas.size
    if int(mark["dim_alpha"]) <= 0:
        return
    alpha_mask = _build_spotlight_eff_mask(mark, (bw, bh), pil)
    _composite_solid_mask_on_canvas(canvas, (0, 0, bw, bh), tuple(mark["dim_color"]), alpha_mask, Image)


_MARK_RENDERERS = {
    "frame": _render_frame,
    "highlight": _render_highlight,
    "arrow": _render_arrow,
    "badge": _render_badge,
    "label": _render_label,
    "redact": _render_redact,
    "spotlight": _render_spotlight,
}


# ---------------------------------------------------------------------------
# Disk re-read per-channel pixel-integrity verification
# ---------------------------------------------------------------------------


def _build_mark_dirty_tile(
    mark: dict[str, Any],
    canvas_size: tuple[int, int],
    pil: tuple[Any, Any, Any, Any],
) -> tuple[tuple[int, int, int, int], Any] | None:
    """Return `(tile_box, mask_1x)` (0 or 255 'L') of exact rendered alpha>0 pixels (BUG-8/10/11)."""
    Image, _, _, _ = pil
    bw, bh = canvas_size
    mtype = mark["type"]

    if mtype == "frame":
        x0, y0, x1, y1 = mark["render_box"]
        if x1 <= x0 or y1 <= y0:
            return None
        eff = _build_frame_1x_mask(mark, pil)
        return (x0, y0, x1, y1), eff.point(lambda p: 255 if p > 0 else 0)

    if mtype == "highlight":
        x0, y0, x1, y1 = mark["render_box"]
        if x1 <= x0 or y1 <= y0:
            return None
        eff = _build_highlight_eff_mask(mark, pil)
        return (x0, y0, x1, y1), eff.point(lambda p: 255 if p > 0 else 0)

    if mtype == "arrow":
        tx0, ty0, tx1, ty1 = mark["render_box"]
        if tx1 <= tx0 or ty1 <= ty0:
            return None
        eff = _build_arrow_1x_mask(mark, pil)
        return (tx0, ty0, tx1, ty1), eff.point(lambda p: 255 if p > 0 else 0)

    if mtype == "badge":
        tx0, ty0, tx1, ty1 = mark["render_box"]
        if tx1 <= tx0 or ty1 <= ty0:
            return None
        tile_1x = _build_badge_1x_tile(mark, pil)
        return (tx0, ty0, tx1, ty1), tile_1x.getchannel("A").point(lambda p: 255 if p > 0 else 0)

    if mtype == "label":
        tx0, ty0, tx1, ty1 = mark["render_box"]
        if tx1 <= tx0 or ty1 <= ty0:
            return None
        tile_1x = _build_label_1x_tile(mark, pil)
        return (tx0, ty0, tx1, ty1), tile_1x.getchannel("A").point(lambda p: 255 if p > 0 else 0)

    if mtype == "redact":
        x0, y0, x1, y1 = mark["render_box"]
        tw, th = x1 - x0, y1 - y0
        if tw <= 0 or th <= 0:
            return None
        return (x0, y0, x1, y1), Image.new("L", (tw, th), 255)

    if mtype == "spotlight":
        eff = _build_spotlight_eff_mask(mark, (bw, bh), pil)
        return (0, 0, bw, bh), eff.point(lambda p: 255 if p > 0 else 0)

    return None


def _compute_step_changed_by_replay(
    base_cmp: Any,
    marks: list[dict[str, Any]],
    pil: tuple[Any, Any, Any, Any],
) -> tuple[Any, dict[str, int]]:
    """Replay resolved marks in order on a copy of `base_cmp`.

    Returns `(replayed_canvas, step_counts)` so standalone `verify_output` can BOTH compute
    accurate sequential per-mark changes AND assert the disk output actually matches the replay (BUG-2).
    """
    _, ImageChops, _, _ = pil
    bw, bh = base_cmp.size
    work = base_cmp.copy()
    step_counts: dict[str, int] = {}
    for mark in marks:
        mid = mark["id"]
        mtype = mark["type"]
        renderer = _MARK_RENDERERS.get(mtype)
        if renderer is None:
            step_counts[mid] = 0
            continue
        tbox = (0, 0, bw, bh) if mtype == "spotlight" else tuple(mark.get("render_box") or [0, 0, 0, 0])
        if tbox[2] > tbox[0] and tbox[3] > tbox[1]:
            before = work.crop(tbox)
            renderer(work, mark, pil)
            after = work.crop(tbox)
            diff = _max_channel_diff(before, after, ImageChops)
            step_counts[mid] = sum(diff.histogram()[1:])
        else:
            step_counts[mid] = 0
    return work, step_counts


def verify_output(
    base_path: str | Path,
    output_path: str | Path,
    resolved: dict[str, Any] | str | Path,
    *,
    step_changed_by_id: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Re-open `base_path` and `output_path` from disk and verify zero pixel degradation."""
    pil = _require_pil()
    Image, ImageChops, _, _ = pil

    if isinstance(resolved, (str, Path)):
        resolved_data = json.loads(Path(resolved).read_text(encoding="utf-8"))
    else:
        resolved_data = resolved

    with Image.open(base_path) as b_img:
        locate.load_image_checked(b_img, base_path, error_cls=RenderError)
        base_size = b_img.size
        base_mode = b_img.mode
        base_info_copy = dict(b_img.info)
        base_raw_copy = b_img.copy()
        base_raw_copy.info.update(base_info_copy)
        base_decoded, base_has_alpha = locate.decode_image_with_transparency(
            b_img, source_path=base_path
        )

    with Image.open(output_path) as o_img:
        locate.load_image_checked(o_img, output_path, error_cls=RenderError)
        out_size = o_img.size
        out_mode = o_img.mode
        out_decoded, out_has_alpha = locate.decode_image_with_transparency(
            o_img, source_path=output_path
        )

    if out_size != base_size:
        return {
            "ok": False,
            "exit_code": EXIT_VERIFY_FAILED,
            "error": f"Dimension mismatch: base={base_size} vs output={out_size}",
            "base_size": list(base_size),
            "output_size": list(out_size),
            "base_mode": base_mode,
            "output_mode": out_mode,
            "channels_checked": [],
            "total_changed_pixels": None,
            "dirty_mask_pixels": None,
            "outside_changed_pixels": None,
            "outside_max_delta": None,
            "outside_bbox": None,
            "per_mark": [],
            "warnings": [],
        }

    bw, bh = base_size
    has_alpha = base_has_alpha or out_has_alpha
    cmp_mode = "RGBA" if has_alpha else "RGB"

    if has_alpha and base_decoded.mode != "RGBA":
        base_decoded = base_decoded.convert("RGBA")
    if has_alpha and out_decoded.mode != "RGBA":
        out_decoded = out_decoded.convert("RGBA")

    icc_action = (resolved_data.get("output") or {}).get("icc_action")
    if icc_action in ("converted_gray_to_srgb", "converted_to_srgb"):
        base_cmp, _, _, _ = _prepare_canvas_and_icc(base_raw_copy, base_decoded, has_alpha, Image)
    else:
        base_cmp = base_decoded.convert(cmp_mode) if base_decoded.mode != cmp_mode else base_decoded
    out_cmp = out_decoded.convert(cmp_mode) if out_decoded.mode != cmp_mode else out_decoded

    max_diff = _max_channel_diff(base_cmp, out_cmp, ImageChops)
    total_hist = max_diff.histogram()
    total_changed = sum(total_hist[1:])

    marks = list(resolved_data.get("marks", []))
    union_dirty = Image.new("L", (bw, bh), 0)
    mark_tiles: list[tuple[dict[str, Any], tuple[int, int, int, int] | None, Any | None]] = []
    has_overlap = False

    for mark in marks:
        tile_res = _build_mark_dirty_tile(mark, (bw, bh), pil)
        if tile_res is None:
            mark_tiles.append((mark, None, None))
            continue
        tbox, m_mask = tile_res
        tx0, ty0, tx1, ty1 = tbox
        existing = union_dirty.crop(tbox)
        if not has_overlap:
            overlap_img = ImageChops.darker(existing, m_mask)
            if overlap_img.getbbox() is not None:
                has_overlap = True
        union_dirty.paste(ImageChops.lighter(existing, m_mask), (tx0, ty0))
        mark_tiles.append((mark, tbox, m_mask))

    # BUG-2 & BUG-10: When standalone verify runs on overlapping marks, replay sequential steps
    # AND verify the disk output matches the replayed final raster (rejecting unannotated base spoofing!).
    effective_step_changed = step_changed_by_id
    replay_mismatch_pixels = 0
    replay_max_delta = 0
    if effective_step_changed is None and has_overlap:
        replay_canvas, effective_step_changed = _compute_step_changed_by_replay(
            base_cmp, marks, pil
        )
        replay_diff = _max_channel_diff(replay_canvas, out_cmp, ImageChops)
        r_hist = replay_diff.histogram()
        replay_mismatch_pixels = sum(r_hist[1:])
        replay_max_delta = max((i for i, c in enumerate(r_hist) if c > 0), default=0)

    per_mark_stats: list[dict[str, Any]] = []
    warnings: list[str] = []

    for mark, tbox, m_mask in mark_tiles:
        mid = mark.get("id")
        mtype = mark.get("type")
        if tbox is None or m_mask is None:
            m_changed_px = (
                int(effective_step_changed[mid])
                if (effective_step_changed is not None and mid in effective_step_changed)
                else 0
            )
            per_mark_stats.append(
                {"id": mid, "type": mtype, "dirty_pixels": 0, "changed_pixels": m_changed_px}
            )
            warnings.append(f"Mark '{mid}' ({mtype}) had empty dirty mask (no-op)")
            continue

        m_dirty_px = sum(m_mask.histogram()[1:])
        if effective_step_changed is not None and mid in effective_step_changed:
            m_changed_px = int(effective_step_changed[mid])
        else:
            diff_crop = max_diff.crop(tbox)
            in_mark_diff = ImageChops.darker(diff_crop, m_mask)
            m_changed_px = sum(in_mark_diff.histogram()[1:])

        per_mark_stats.append(
            {
                "id": mid,
                "type": mtype,
                "dirty_pixels": m_dirty_px,
                "changed_pixels": m_changed_px,
            }
        )
        if m_changed_px == 0:
            warnings.append(f"Mark '{mid}' ({mtype}) produced 0 visible changed pixels")

    dirty_pixels = sum(union_dirty.histogram()[1:])
    clean_mask = ImageChops.invert(union_dirty)
    outside_diff = ImageChops.darker(max_diff, clean_mask)
    out_hist = outside_diff.histogram()
    outside_changed = sum(out_hist[1:])
    outside_max_delta = max((i for i, c in enumerate(out_hist) if c > 0), default=0)
    outside_bbox = outside_diff.getbbox()

    ok = (outside_changed == 0) and (replay_mismatch_pixels == 0)
    error_msg: str | None = None
    if outside_changed > 0:
        error_msg = (
            f"Pixel integrity failure: {outside_changed} pixels mutated outside declared dirty mask "
            f"(max channel delta={outside_max_delta}, bbox={list(outside_bbox) if outside_bbox else None})"
        )
    elif replay_mismatch_pixels > 0:
        error_msg = (
            f"Pixel integrity failure: output image differs from replayed resolved marks on "
            f"{replay_mismatch_pixels} pixel(s) (max channel delta={replay_max_delta})"
        )

    return {
        "ok": ok,
        "exit_code": EXIT_OK if ok else EXIT_VERIFY_FAILED,
        "error": error_msg,
        "base_size": [bw, bh],
        "output_size": [out_size[0], out_size[1]],
        "base_mode": base_mode,
        "output_mode": out_mode,
        "channels_checked": list(base_cmp.getbands()),
        "total_changed_pixels": total_changed,
        "dirty_mask_pixels": dirty_pixels,
        "outside_changed_pixels": outside_changed,
        "outside_max_delta": outside_max_delta,
        "outside_bbox": list(outside_bbox) if outside_bbox else None,
        "replay_mismatch_pixels": replay_mismatch_pixels,
        "per_mark": per_mark_stats,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Full render pipeline + check crops + stale cleanup + manifest
# ---------------------------------------------------------------------------


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "mark"


def _paths_collide(base_path: Path, candidate: Path) -> bool:
    """Return True if `candidate` resolves to or is the same file as `base_path`."""
    try:
        if candidate.resolve() == base_path.resolve():
            return True
    except OSError:
        pass
    try:
        if candidate.exists() and base_path.exists() and os.path.samefile(candidate, base_path):
            return True
    except OSError:
        pass
    return False


def _read_previous_check_paths(manifest_path: Path, checks_dir: Path) -> list[Path]:
    """Read previously recorded check crop basenames mapped onto current `checks_dir` (BUG-3).

    Using `Path(raw).name` mapped onto the current `checks_dir` ensures stale crop cleanup still
    works cleanly even if the output directory was moved/renamed since the previous render.
    """
    if not manifest_path.is_file():
        return []
    try:
        old = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(old, dict) or not isinstance(old.get("checks"), list):
        return []
    checks_root = checks_dir.resolve()
    paths: list[Path] = []
    seen_names: set[str] = set()
    for item in old["checks"]:
        if not isinstance(item, dict):
            continue
        for fname_key, path_key in (("filename", "path"), ("filename_2x", "path_2x")):
            raw_name = item.get(fname_key)
            if not (isinstance(raw_name, str) and raw_name):
                raw_p = item.get(path_key)
                if isinstance(raw_p, str) and raw_p:
                    raw_name = Path(raw_p).name
            if not (isinstance(raw_name, str) and raw_name):
                continue
            # Reject traversal or nested separators
            if raw_name in (".", "..") or "/" in raw_name or "\\" in raw_name:
                continue
            if raw_name in seen_names:
                continue
            seen_names.add(raw_name)
            candidate = checks_root / raw_name
            if candidate.parent == checks_root:
                paths.append(candidate)
    return paths


def _is_same_as_any(candidate: Path, targets: Sequence[Path]) -> bool:
    """Case-insensitive / symlink-safe identity check via `os.path.samefile` (BUG-9)."""
    return any(_paths_collide(candidate, t) for t in targets)


def _planned_check_paths(
    checks_dir: Path,
    marks: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], Path, Path]]:
    """Build deterministic collision-free 1-based prefixed check crop paths (BUG-19)."""
    planned: list[tuple[dict[str, Any], Path, Path]] = []
    for idx, mark in enumerate(marks, start=1):
        mid = mark["id"]
        safe_id = _safe_filename(mid)
        prefix = f"{idx:02d}_{safe_id}"
        planned.append((mark, checks_dir / f"{prefix}.png", checks_dir / f"{prefix}@2x.png"))
    return planned


def _generate_check_crops(
    annotated_path: Path,
    checks_dir: Path,
    planned_checks: list[tuple[dict[str, Any], Path, Path]],
    pil: tuple[Any, Any, Any, Any],
    *,
    out_icc: bytes | None = None,
    png_color_chunks: dict[bytes, bytes] | None = None,
) -> list[dict[str, Any]]:
    Image, _, _, _ = pil
    checks_dir.mkdir(parents=True, exist_ok=True)
    checks: list[dict[str, Any]] = []
    with Image.open(annotated_path) as ann:
        ann.load()
        bw, bh = ann.size
        ctx_pad = max(24, int(round(min(bw, bh) * 0.04)))
        for mark, p1x, p2x in planned_checks:
            mid = mark["id"]
            mtype = mark["type"]
            focus = mark.get("focus_box") if mtype == "spotlight" else mark.get("render_box")
            if not focus or focus[2] <= focus[0] or focus[3] <= focus[1]:
                continue
            cx0 = max(0, focus[0] - ctx_pad)
            cy0 = max(0, focus[1] - ctx_pad)
            cx1 = min(bw, focus[2] + ctx_pad)
            cy1 = min(bh, focus[3] + ctx_pad)
            crop = ann.crop((cx0, cy0, cx1, cy1))

            crop_save_kwargs: dict[str, Any] = {"optimize": True}
            if out_icc is not None:
                crop_save_kwargs["icc_profile"] = out_icc
            else:
                crop.info.pop("icc_profile", None)
            if png_color_chunks:
                crop_save_kwargs["pnginfo"] = _build_pnginfo(png_color_chunks)

            crop.save(p1x, format="PNG", **crop_save_kwargs)
            zoom2x = crop.resize((crop.width * 2, crop.height * 2), _resampling(Image, "NEAREST"))
            if out_icc is None:
                zoom2x.info.pop("icc_profile", None)
            zoom2x.save(p2x, format="PNG", **crop_save_kwargs)
            checks.append(
                {
                    "id": mid,
                    "type": mtype,
                    "crop_box": [cx0, cy0, cx1, cy1],
                    "filename": p1x.name,
                    "filename_2x": p2x.name,
                    "path": str(p1x),
                    "path_2x": str(p2x),
                    "magnification": 2,
                    "resampling": "nearest",
                }
            )
    return checks


def render_spec(
    spec_source: dict[str, Any] | str | Path,
    out_dir: str | Path,
    *,
    allow_lossy: bool = False,
) -> dict[str, Any]:
    """Execute the complete render + check-crop + disk-reread verify + stale-crop-cleanup pipeline."""
    spec_dir: Path | None = None
    if isinstance(spec_source, (str, Path)):
        spec_p = Path(spec_source)
        try:
            spec = json.loads(spec_p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RenderError(f"Failed to read spec '{spec_p}': {exc}", exit_code=EXIT_ERROR) from exc
        spec_dir = spec_p.resolve().parent
    else:
        spec = spec_source

    validate_spec_schema(spec)
    base_path = _resolve_base_path(spec["base"], spec_dir)

    out_path = Path(out_dir).resolve()
    if out_path.exists() and out_path.is_file():
        raise RenderError(
            f"Output directory '{out_path}' is an existing file",
            exit_code=EXIT_ERROR,
        )

    annotated_path = out_path / "annotated.png"
    resolved_path = out_path / "resolved.json"
    manifest_path = out_path / "manifest.json"
    checks_dir = out_path / "checks"

    # BUG-1: Refuse to overwrite base image with top-level artifacts before doing any work
    for artifact in (annotated_path, resolved_path, manifest_path):
        if _paths_collide(base_path, artifact):
            raise RenderError(
                f"Refusing to overwrite base image '{base_path}' with output artifact '{artifact}'",
                exit_code=EXIT_ERROR,
            )

    # BUG-2: Snapshot previous manifest check crop paths before overwriting manifest
    old_check_paths = _read_previous_check_paths(manifest_path, checks_dir)

    if _intake is None:
        raise RenderError(
            "Internal module 'intake.py' is missing from scripts directory",
            exit_code=EXIT_ERROR,
        )
    gate = _intake.evaluate_fidelity_gate(
        base_path,
        origin=str(spec.get("origin", "path")),
        allow_lossy=allow_lossy,
        expected_sha256=spec.get("base_sha256"),
    )
    if not gate.ok:
        raise RenderError(
            "; ".join(gate.hard_reasons) or "Base image rejected by fidelity gate",
            exit_code=gate.exit_code,
            payload={"ok": False, "exit_code": gate.exit_code, "gate": gate.to_dict()},
        )

    pil = _require_pil()
    Image, ImageChops, _, _ = pil

    with Image.open(base_path) as b_img:
        # BUG-5 & BUG-7: Check multi-frame & EXIF orientation BEFORE calling b_img.load()
        # (Pillow's TIFF decoder can auto-apply orientation during load() and clear tag 274!)
        if getattr(b_img, "n_frames", 1) > 1 or getattr(b_img, "is_animated", False):
            raise RenderError(
                f"Base image contains multiple frames (n_frames={getattr(b_img, 'n_frames', 'unknown')}); "
                "extract a single lossless frame before annotating.",
                exit_code=EXIT_GATE_REJECTED,
            )
        try:
            decoded_ori = b_img.getexif().get(274)
        except Exception:
            decoded_ori = None
        if decoded_ori is None:
            tag_v2 = getattr(b_img, "tag_v2", None)
            if tag_v2 is not None:
                try:
                    decoded_ori = tag_v2.get(274)
                except Exception:
                    decoded_ori = None
        if decoded_ori not in (None, 1):
            raise RenderError(
                f"Base image has non-trivial EXIF orientation ({decoded_ori}); "
                "losslessly bake orientation before annotating.",
                exit_code=EXIT_GATE_REJECTED,
            )

        # BUG-11: Translate missing libtiff WebP decoder OSError into EXIT_MISSING_DEPENDENCY (5)
        locate.load_image_checked(b_img, base_path, error_cls=RenderError)

        base_mode = b_img.mode
        base_size = b_img.size
        # BUG-1: Shared sub-8-bit grayscale tRNS + RGBA decoder
        decoded_img, has_alpha = locate.decode_image_with_transparency(b_img, source_path=base_path)
        # BUG-15: Prefer header/EXIF-parsed two-axis gate.base.dpi over Pillow's info.get("dpi")
        dpi = _normalize_dpi(gate.base.dpi) or _normalize_dpi(b_img.info.get("dpi"))
        # BUG-14 & BUG-17: Strict RGB ICC check + safe Gray/Lab -> sRGB conversion or drop
        canvas, out_icc, icc_action, icc_note = _prepare_canvas_and_icc(
            b_img, decoded_img, has_alpha, Image
        )
        # BUG-5: Preserve source PNG gAMA/cHRM/sRGB chunks when no color-space conversion occurred
        png_color_chunks = (
            _extract_png_color_chunks(base_path, b_img)
            if icc_action in ("none", "passthrough")
            else {}
        )
        base_for_analysis = canvas.copy()

    try:
        resolved_marks, warnings, fonts_used = _resolve_all_marks(spec, base_for_analysis)
    except locate.LocateError as exc:
        raise RenderError(str(exc), exit_code=exc.exit_code) from exc

    if icc_note:
        warnings.append(icc_note)

    # BUG-1: Check every planned checks/ path against base_path before writing anything
    planned_checks = _planned_check_paths(checks_dir, resolved_marks)
    for _, p1x, p2x in planned_checks:
        for cp in (p1x, p2x):
            if _paths_collide(base_path, cp):
                raise RenderError(
                    f"Refusing to overwrite base image '{base_path}' with check crop '{cp}'",
                    exit_code=EXIT_ERROR,
                )

    step_changed_by_id: dict[str, int] = {}
    bw, bh = base_size
    for mark in resolved_marks:
        mid = mark["id"]
        mtype = mark["type"]
        tbox = (0, 0, bw, bh) if mtype == "spotlight" else tuple(mark.get("render_box") or [0, 0, 0, 0])
        if tbox[2] > tbox[0] and tbox[3] > tbox[1]:
            before_crop = canvas.crop(tbox)
            _MARK_RENDERERS[mtype](canvas, mark, pil)
            after_crop = canvas.crop(tbox)
            step_diff = _max_channel_diff(before_crop, after_crop, ImageChops)
            step_changed_by_id[mid] = sum(step_diff.histogram()[1:])
        else:
            _MARK_RENDERERS[mtype](canvas, mark, pil)
            step_changed_by_id[mid] = 0

    out_path.mkdir(parents=True, exist_ok=True)

    save_kwargs: dict[str, Any] = {"optimize": True}
    if out_icc is not None:
        save_kwargs["icc_profile"] = out_icc
    else:
        canvas.info.pop("icc_profile", None)
    if png_color_chunks:
        save_kwargs["pnginfo"] = _build_pnginfo(png_color_chunks)
    if dpi is not None:
        save_kwargs["dpi"] = dpi
    canvas.save(annotated_path, format="PNG", **save_kwargs)

    resolved_doc = {
        "version": 1,
        "base": {
            "path": str(base_path),
            "width": base_size[0],
            "height": base_size[1],
            "mode": base_mode,
            "sha256": gate.base.sha256,
        },
        "output": {
            "path": str(annotated_path),
            "mode": canvas.mode,
            "dpi": [dpi[0], dpi[1]] if dpi is not None else None,
            "has_icc_profile": out_icc is not None,
            "icc_action": icc_action,
            "icc_note": icc_note,
            "preserved_png_chunks": sorted(c.decode("ascii") for c in png_color_chunks),
        },
        "adaptive_defaults": compute_adaptive_defaults(base_size[0], base_size[1]),
        "marks": resolved_marks,
        "warnings": warnings,
    }
    resolved_path.write_text(
        json.dumps(resolved_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    checks = _generate_check_crops(
        annotated_path,
        checks_dir,
        planned_checks,
        pil,
        out_icc=out_icc,
        png_color_chunks=png_color_chunks,
    )
    verification = verify_output(
        base_path,
        annotated_path,
        resolved_doc,
        step_changed_by_id=step_changed_by_id,
    )

    all_warnings = list(warnings) + list(verification.get("warnings", []))
    manifest = {
        "ok": verification["ok"],
        "exit_code": verification["exit_code"],
        "base": resolved_doc["base"],
        "output": resolved_doc["output"],
        "resolved_path": str(resolved_path),
        "manifest_path": str(manifest_path),
        "gate": gate.to_dict(),
        "fonts": fonts_used,
        "warnings": all_warnings,
        "checks": checks,
        "verification": verification,
    }
    if not verification["ok"]:
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        raise RenderError(
            verification.get("error") or "Pixel verification failed",
            exit_code=EXIT_VERIFY_FAILED,
            payload=manifest,
        )

    # BUG-2, BUG-3, BUG-4, BUG-9: Delete stale check crops BEFORE writing new manifest.json
    # using os.path.samefile (macOS case-insensitive safe!) and fail exit 1 if any stale
    # file cannot be deleted (keeping old manifest intact so retry can clean it up!).
    new_check_paths: list[Path] = []
    for c in checks:
        new_check_paths.append(Path(c["path"]))
        new_check_paths.append(Path(c["path_2x"]))

    failed_removals: list[str] = []
    for stale_p in old_check_paths:
        if _is_same_as_any(stale_p, new_check_paths) or _paths_collide(base_path, stale_p):
            continue
        try:
            stale_p.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed_removals.append(f"{stale_p}: {exc}")

    if failed_removals:
        raise RenderError(
            "Failed to remove stale check crop(s) from previous render "
            "(preserved previous manifest.json for retry): " + "; ".join(failed_removals),
            exit_code=EXIT_ERROR,
        )

    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return manifest

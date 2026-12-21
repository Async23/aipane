#!/usr/bin/env python3
"""Pure-stdlib image header inspection, fidelity gate, clipboard, and screenshot intake.

Zero third-party dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, BinaryIO, Callable
from urllib.parse import unquote, urlparse
import xml.etree.ElementTree as ET
import zlib

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_GATE_REJECTED = 2
EXIT_CAPTURE_FAILED = 3
EXIT_ALIGNMENT_FAILED = 4
EXIT_MISSING_DEPENDENCY = 5
EXIT_VERIFY_FAILED = 6

CLIENT_RESIZE_LONG_EDGES: tuple[int, ...] = (1568, 2000, 2048)

_CLIPBOARD_TIMEOUT_SECONDS = 10
_COMMAND_TIMEOUT_SECONDS = 5
_READ_CHUNK_BYTES = 65536
_MAX_METADATA_READ_BYTES = 4 * 1024 * 1024

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_TYPES: dict[int, str] = {
    0: "L",
    2: "RGB",
    3: "P",
    4: "LA",
    6: "RGBA",
}

# ITU-T T.81 (Annex K) Table K.1 standard luminance quantization table in natural 8x8 order.
_ANNEX_K_LUMA_NATURAL: tuple[int, ...] = (
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
)

# JPEG zigzag scan order mapping zigzag index -> natural 8x8 index.
_JPEG_ZIGZAG_ORDER: tuple[int, ...] = (
    0, 1, 8, 16, 9, 2, 3, 10,
    17, 24, 32, 25, 18, 11, 4, 5,
    12, 19, 26, 33, 40, 48, 41, 34,
    27, 20, 13, 6, 7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36,
    29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46,
    53, 60, 61, 54, 47, 55, 62, 63,
)

_ANNEX_K_LUMA_ZIGZAG: tuple[int, ...] = tuple(
    _ANNEX_K_LUMA_NATURAL[idx] for idx in _JPEG_ZIGZAG_ORDER
)


def _build_ijg_luma_table(quality: int, *, max_val: int = 255) -> tuple[int, ...]:
    q = max(1, min(100, quality))
    scale = (5000 // q) if q < 50 else (200 - 2 * q)
    return tuple(
        max(1, min(max_val, (base * scale + 50) // 100))
        for base in _ANNEX_K_LUMA_ZIGZAG
    )


_IJG_LUMA_TABLES_8BIT: tuple[tuple[int, ...], ...] = tuple(
    _build_ijg_luma_table(q, max_val=255) for q in range(1, 101)
)

_HEIF_BRANDS: frozenset[bytes] = frozenset(
    {
        b"heic",
        b"heix",
        b"hevc",
        b"hevx",
        b"heim",
        b"heis",
        b"hevm",
        b"hevs",
        b"mif1",
        b"msf1",
        b"avif",
        b"avis",
        b"avic",
    }
)
_HEIF_SEQUENCE_BRANDS: frozenset[bytes] = frozenset(
    {b"msf1", b"avis", b"hevs", b"hevx"}
)

_TIFF_TYPE_SIZES: dict[int, int] = {
    1: 1,   # BYTE
    2: 1,   # ASCII
    3: 2,   # SHORT
    4: 4,   # LONG
    5: 8,   # RATIONAL
    6: 1,   # SBYTE
    7: 1,   # UNDEFINED
    8: 2,   # SSHORT
    9: 4,   # SLONG
    10: 8,  # SRATIONAL
    11: 4,  # FLOAT
    12: 8,  # DOUBLE
    13: 4,  # IFD
}

_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".tif",
        ".tiff",
        ".bmp",
        ".gif",
        ".heic",
        ".heif",
        ".avif",
    }
)

_SUSPECT_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("attachments", re.compile(r"(^|/)attachments(/|$)", re.IGNORECASE)),
    ("pasted-image", re.compile(r"pasted[-_ ]?image", re.IGNORECASE)),
    ("uploaded_media", re.compile(r"uploaded[-_]?media", re.IGNORECASE)),
    (".user_uploaded", re.compile(r"\.user_uploaded", re.IGNORECASE)),
    ("/tmp/", re.compile(r"(^|/)(private/)?tmp/", re.IGNORECASE)),
    ("/var/folders/", re.compile(r"(^|/)(private/)?var/folders/", re.IGNORECASE)),
    ("Caches", re.compile(r"(^|/)(\.?cache|caches)(/|$)", re.IGNORECASE)),
)

_LINUX_SCREENSHOT_SUBDIRS: tuple[str, ...] = (
    "Screenshots",
    "截图",
    "截屏",
    "屏幕截图",
    "螢幕截圖",
    "螢幕擷取畫面",
    "スクリーンショット",
    "스크린샷",
    "Captures d’écran",
    "Captures d'écran",
    "Bildschirmfotos",
    "Capturas de pantalla",
    "Снимки экрана",
)

_MACOS_CLIPBOARD_JXA = r"""
ObjC.import("AppKit");
ObjC.import("Foundation");

function _hasData(item, uti) {
  var d = item.dataForType(uti);
  return Boolean(d && !d.isNil() && Number(d.length) > 0);
}

function run(argv) {
  var outPath = argv.length > 0 ? argv[0] : "";
  var tiffPath = argv.length > 1 ? argv[1] : "";
  var pb = $.NSPasteboard.generalPasteboard;

  var filePaths = [];
  var bitmapItems = [];
  var items = pb.pasteboardItems;
  if (items && !items.isNil()) {
    var count = Number(items.count);
    for (var i = 0; i < count; i++) {
      var item = items.objectAtIndex(i);
      var urlStr = item.stringForType("public.file-url");
      var foundFile = false;
      if (urlStr && !urlStr.isNil()) {
        var nsurl = $.NSURL.URLWithString(urlStr);
        if (nsurl && !nsurl.isNil() && nsurl.isFileURL) {
          var fp = nsurl.filePathURL;
          var resolved = (fp && !fp.isNil()) ? fp.path : nsurl.path;
          if (resolved && !resolved.isNil()) {
            filePaths.push(ObjC.unwrap(resolved));
            foundFile = true;
          }
        }
      }
      if (!foundFile) {
        if (
          _hasData(item, "public.png") ||
          _hasData(item, "public.tiff") ||
          _hasData(item, "public.jpeg")
        ) {
          bitmapItems.push(item);
        }
      }
    }
  }

  if (filePaths.length === 0) {
    var filenames = pb.propertyListForType("NSFilenamesPboardType");
    if (filenames && !filenames.isNil()) {
      var unwrapped = ObjC.unwrap(filenames);
      if (Array.isArray(unwrapped)) {
        for (var j = 0; j < unwrapped.length; j++) {
          var entry = unwrapped[j];
          if (typeof entry === "string" && entry.length > 0) {
            filePaths.push(entry);
          } else if (entry && !entry.isNil()) {
            filePaths.push(ObjC.unwrap(entry));
          }
        }
      }
    }
  }

  if (bitmapItems.length > 1) {
    return JSON.stringify({
      kind: "multiple",
      count: bitmapItems.length + filePaths.length
    });
  }

  if (filePaths.length > 0) {
    return JSON.stringify({
      kind: "file",
      paths: filePaths,
      bitmap_count: bitmapItems.length
    });
  }

  var src = bitmapItems.length === 1 ? bitmapItems[0] : pb;

  var pngData = src.dataForType("public.png");
  if (pngData && !pngData.isNil() && Number(pngData.length) > 0) {
    var okPng = pngData.writeToFileAtomically(outPath, true);
    return JSON.stringify({kind: "png", written: Boolean(okPng)});
  }

  var tiffData = src.dataForType("public.tiff");
  if (tiffData && !tiffData.isNil() && Number(tiffData.length) > 0) {
    var okTiff = tiffData.writeToFileAtomically(tiffPath, true);
    return JSON.stringify({kind: "tiff", written: Boolean(okTiff)});
  }

  var jpegData = src.dataForType("public.jpeg");
  if (jpegData && !jpegData.isNil() && Number(jpegData.length) > 0) {
    var okJpeg = jpegData.writeToFileAtomically(outPath, true);
    return JSON.stringify({kind: "jpeg", written: Boolean(okJpeg)});
  }

  var types = [];
  var rawTypes = pb.types;
  if (rawTypes && !rawTypes.isNil()) {
    var tCount = Number(rawTypes.count);
    for (var k = 0; k < tCount; k++) {
      types.push(ObjC.unwrap(rawTypes.objectAtIndex(k)));
    }
  }
  return JSON.stringify({kind: "empty", types: types});
}
""".strip()


@dataclass(frozen=True)
class ImageHeaderInfo:
    path: str
    exists: bool
    size_bytes: int
    sha256: str
    format: str                  # "PNG" | "JPEG" | "WEBP" | "TIFF" | "GIF" | "BMP" | "HEIC" | "DNG" | "UNKNOWN"
    width: int | None
    height: int | None
    bit_depth: int | None        # PNG IHDR bit depth (e.g., 8, 16) or None
    color_type: str | None       # e.g. "RGB", "RGBA", "L", "LA", "P", "CMYK", "LAB"
    is_lossy: bool               # True for JPEG, lossy WEBP ("VP8 "), HEIC, lossy TIFF
    jpeg_subsampling: str | None # "4:4:4" | "4:2:2" | "4:2:0" | "grayscale" | "other" | None
    jpeg_est_quality: int | None # Estimated quality 1..100 from DQT luma table
    dpi: tuple[float, float] | None
    exif_orientation: int | None # 1..8 if present in JPEG/TIFF/PNG/WebP EXIF or XMP
    is_animated: bool            # True for animated GIF / APNG / animated WebP / multi-page TIFF / MPO JPEG
    webp_codec: str | None       # "VP8 " | "VP8L" | "VP8X" | None
    parse_error: str | None
    tiff_compression: int | None = None
    is_subifd_preview: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "exists": self.exists,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "format": self.format,
            "width": self.width,
            "height": self.height,
            "bit_depth": self.bit_depth,
            "color_type": self.color_type,
            "is_lossy": self.is_lossy,
            "jpeg_subsampling": self.jpeg_subsampling,
            "jpeg_est_quality": self.jpeg_est_quality,
            "dpi": [self.dpi[0], self.dpi[1]] if self.dpi is not None else None,
            "exif_orientation": self.exif_orientation,
            "is_animated": self.is_animated,
            "webp_codec": self.webp_codec,
            "parse_error": self.parse_error,
            "tiff_compression": self.tiff_compression,
            "is_subifd_preview": self.is_subifd_preview,
        }


@dataclass(frozen=True)
class GateResult:
    ok: bool                     # True if allowed to proceed (either clean or waived)
    status: str                  # "pass" | "warn" | "waived" | "rejected"
    exit_code: int               # 0 or EXIT_GATE_REJECTED (2)
    origin: str
    waived: bool
    hard_reasons: list[str]
    soft_signals: list[str]
    remediation: list[str]
    base: ImageHeaderInfo
    sketch: ImageHeaderInfo | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "exit_code": self.exit_code,
            "origin": self.origin,
            "waived": self.waived,
            "hard_reasons": list(self.hard_reasons),
            "soft_signals": list(self.soft_signals),
            "remediation": list(self.remediation),
            "base": self.base.to_dict(),
            "sketch": self.sketch.to_dict() if self.sketch is not None else None,
        }


def _hash_and_size(fh: BinaryIO) -> tuple[str, int]:
    fh.seek(0)
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = fh.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
        total += len(chunk)
    fh.seek(0)
    return digest.hexdigest(), total


def _read_exact(fh: BinaryIO, n: int) -> bytes | None:
    if n < 0:
        return None
    data = fh.read(n)
    if len(data) != n:
        return None
    return data


def _estimate_jpeg_quality(luma_table: list[int]) -> int | None:
    if len(luma_table) != 64:
        return None
    if any(v <= 0 for v in luma_table):
        return None

    use_16bit = max(luma_table) > 255
    best_q = 1
    best_err: int | None = None
    for idx in range(100):
        q = idx + 1
        ref = (
            _build_ijg_luma_table(q, max_val=65535)
            if use_16bit
            else _IJG_LUMA_TABLES_8BIT[idx]
        )
        err = sum(abs(obs - exp) for obs, exp in zip(luma_table, ref))
        if best_err is None or err <= best_err:
            best_err = err
            best_q = q
    return best_q


def _parse_tiff_ifd0_stream(
    fh: BinaryIO,
    base_offset: int,
    max_len: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "width": None,
        "height": None,
        "bit_depth": None,
        "color_type": None,
        "dpi": None,
        "exif_orientation": None,
        "is_lossy": False,
        "has_next_ifd": False,
        "tiff_compression": None,
        "is_dng": False,
        "is_subifd_preview": False,
        "parse_error": None,
    }
    if max_len < 8:
        result["parse_error"] = "Truncated TIFF header"
        return result

    fh.seek(base_offset)
    hdr = _read_exact(fh, 8)
    if hdr is None:
        result["parse_error"] = "Truncated TIFF header"
        return result

    byte_order = hdr[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        result["parse_error"] = "Invalid TIFF byte order marker"
        return result

    magic = struct.unpack(endian + "H", hdr[2:4])[0]
    if magic != 42:
        result["parse_error"] = f"Unsupported TIFF magic {magic}"
        return result

    ifd0_offset = struct.unpack(endian + "I", hdr[4:8])[0]
    if ifd0_offset < 8 or ifd0_offset + 2 > max_len:
        result["parse_error"] = "Invalid TIFF IFD0 offset"
        return result

    fh.seek(base_offset + ifd0_offset)
    count_bytes = _read_exact(fh, 2)
    if count_bytes is None:
        result["parse_error"] = "Truncated TIFF IFD0 entry count"
        return result
    num_entries = struct.unpack(endian + "H", count_bytes)[0]

    entries_bytes_len = num_entries * 12
    truncated_ifd = ifd0_offset + 2 + entries_bytes_len > max_len
    if truncated_ifd:
        # Clamp to available complete entries rather than crashing.
        num_entries = max(0, (max_len - ifd0_offset - 2) // 12)
        entries_bytes_len = num_entries * 12

    raw_entries = _read_exact(fh, entries_bytes_len)
    if raw_entries is None:
        result["parse_error"] = "Truncated TIFF IFD0 entries"
        return result

    if not truncated_ifd and ifd0_offset + 2 + entries_bytes_len + 4 <= max_len:
        next_ifd_bytes = _read_exact(fh, 4)
        if next_ifd_bytes is not None:
            next_ifd_offset = struct.unpack(endian + "I", next_ifd_bytes)[0]
            result["has_next_ifd"] = next_ifd_offset != 0

    def read_tag_bytes(
        field_type: int,
        count: int,
        value_or_offset: bytes,
        *,
        max_bytes: int = 4096,
    ) -> bytes | None:
        elem_size = _TIFF_TYPE_SIZES.get(field_type)
        if elem_size is None or count <= 0:
            return None
        total = elem_size * count
        if total <= 4:
            return value_or_offset[:total]
        if total > max_bytes:
            return None
        offset = struct.unpack(endian + "I", value_or_offset)[0]
        if offset + total > max_len:
            return None
        fh.seek(base_offset + offset)
        return _read_exact(fh, total)

    def parse_uints(field_type: int, count: int, value_or_offset: bytes) -> list[int] | None:
        raw = read_tag_bytes(field_type, count, value_or_offset)
        if raw is None:
            return None
        if field_type == 1:
            return list(raw)
        if field_type == 3:
            return list(struct.unpack(endian + f"{count}H", raw))
        if field_type in (4, 13):
            return list(struct.unpack(endian + f"{count}I", raw))
        return None

    def parse_all_uints(
        field_type: int,
        count: int,
        value_or_offset: bytes,
        *,
        max_count: int = 65536,
    ) -> list[int] | None:
        """Read all elements of a BYTE/SHORT/LONG/IFD tag array safely."""
        if count <= 0 or count > max_count or field_type not in (1, 3, 4, 13):
            return None
        raw = read_tag_bytes(
            field_type,
            count,
            value_or_offset,
            max_bytes=_MAX_METADATA_READ_BYTES,
        )
        if raw is None:
            return None
        if field_type == 1:
            return list(raw)
        if field_type == 3:
            return list(struct.unpack(endian + f"{count}H", raw))
        return list(struct.unpack(endian + f"{count}I", raw))

    def parse_rational(field_type: int, count: int, value_or_offset: bytes) -> float | None:
        if field_type != 5 or count < 1:
            return None
        raw = read_tag_bytes(field_type, 1, value_or_offset)
        if raw is None or len(raw) < 8:
            return None
        num, den = struct.unpack(endian + "II", raw[:8])
        if den == 0:
            return None
        return num / den

    def classify_webp_strip_lossy(payload_offset: int) -> bool:
        """Inspect WebP payload inside a TIFF strip/tile (Compression=50001).

        Returns False only when clearly lossless VP8L; fails closed (True) for VP8 / unknown.
        """
        if payload_offset <= 0 or payload_offset + 4 > max_len:
            return True
        fh.seek(base_offset + payload_offset)
        head = _read_exact(fh, min(32, max_len - payload_offset))
        if head is None or len(head) < 4:
            return True
        if head[:4] == b"VP8L":
            return False
        if head[:4] == b"VP8 ":
            return True
        if len(head) >= 16 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            fourcc = head[12:16]
            if fourcc == b"VP8L":
                return False
            if fourcc == b"VP8 ":
                return True
            if fourcc == b"VP8X" and len(head) >= 20:
                riff_size = struct.unpack("<I", head[4:8])[0]
                riff_end = min(max_len, payload_offset + 8 + riff_size)
                vp8x_size = struct.unpack("<I", head[16:20])[0]
                pos = payload_offset + 20 + vp8x_size + (vp8x_size & 1)
                saw_vp8l = False
                sub_count = 0
                while pos + 8 <= riff_end and sub_count < 256:
                    sub_count += 1
                    fh.seek(base_offset + pos)
                    sub_hdr = _read_exact(fh, 8)
                    if sub_hdr is None:
                        break
                    sub_cc = sub_hdr[:4]
                    sub_sz = struct.unpack("<I", sub_hdr[4:8])[0]
                    if sub_cc == b"VP8 ":
                        return True
                    if sub_cc == b"VP8L":
                        saw_vp8l = True
                    pos += 8 + sub_sz + (sub_sz & 1)
                return not saw_vp8l
        return True

    new_subfile_type: int | None = None
    has_subifds = False
    compression: int | None = None
    strip_offsets: list[int] | None = None
    tile_offsets: list[int] | None = None
    photometric: int | None = None
    samples_per_pixel: int | None = None
    has_extra_samples = False
    exif_orient: int | None = None
    xmp_orient: int | None = None
    x_res: float | None = None
    y_res: float | None = None
    res_unit: int = 2  # TIFF default is inch (2).

    for i in range(num_entries):
        entry = raw_entries[i * 12 : (i + 1) * 12]
        tag, field_type, count = struct.unpack(endian + "HHI", entry[:8])
        val_bytes = entry[8:12]

        if tag == 254:  # NewSubfileType
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                new_subfile_type = vals[0]
        elif tag == 256:  # ImageWidth
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                result["width"] = vals[0]
        elif tag == 257:  # ImageLength
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                result["height"] = vals[0]
        elif tag == 258:  # BitsPerSample
            vals = parse_uints(field_type, min(count, 16), val_bytes)
            if vals:
                result["bit_depth"] = max(vals)
                if samples_per_pixel is None:
                    samples_per_pixel = len(vals)
        elif tag == 259:  # Compression
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                compression = vals[0]
                result["tiff_compression"] = compression
                if compression in (6, 7, 34892):
                    result["is_lossy"] = True
        elif tag == 262:  # PhotometricInterpretation
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                photometric = vals[0]
        elif tag == 273:  # StripOffsets
            strip_offsets = parse_all_uints(field_type, count, val_bytes)
        elif tag == 274:  # Orientation
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals and 1 <= vals[0] <= 8:
                exif_orient = vals[0]
        elif tag == 277:  # SamplesPerPixel
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                samples_per_pixel = vals[0]
        elif tag == 282:  # XResolution
            x_res = parse_rational(field_type, count, val_bytes)
        elif tag == 283:  # YResolution
            y_res = parse_rational(field_type, count, val_bytes)
        elif tag == 296:  # ResolutionUnit
            vals = parse_uints(field_type, min(count, 1), val_bytes)
            if vals:
                res_unit = vals[0]
        elif tag == 324:  # TileOffsets
            tile_offsets = parse_all_uints(field_type, count, val_bytes)
        elif tag == 330:  # SubIFDs
            if count >= 1:
                has_subifds = True
        elif tag == 338:  # ExtraSamples
            vals = parse_uints(field_type, min(count, 4), val_bytes)
            if vals:
                has_extra_samples = True
        elif tag == 700:  # XMLPacket (XMP)
            if field_type in (1, 2, 7) and count > 0 and xmp_orient is None:
                raw_xmp = read_tag_bytes(
                    field_type,
                    count,
                    val_bytes,
                    max_bytes=_MAX_METADATA_READ_BYTES,
                )
                if raw_xmp is not None:
                    xmp_orient = _parse_xmp_orientation(
                        raw_xmp.decode("utf-8", errors="replace")
                    )
        elif tag == 50706:  # DNGVersion
            if count >= 1:
                result["is_dng"] = True

    if exif_orient is not None:
        result["exif_orientation"] = exif_orient
    elif xmp_orient is not None:
        result["exif_orientation"] = xmp_orient

    if new_subfile_type is not None and (new_subfile_type & 1) == 1 and has_subifds:
        result["is_subifd_preview"] = True

    if compression == 50001:  # COMPRESSION_WEBP
        offsets = strip_offsets if strip_offsets is not None else tile_offsets
        if not offsets:
            result["is_lossy"] = True
        else:
            result["is_lossy"] = any(classify_webp_strip_lossy(off) for off in offsets)

    if photometric == 5:
        result["color_type"] = "CMYK"
    elif photometric in (8, 9, 10):
        result["color_type"] = "LAB"
    elif photometric == 2:
        if (samples_per_pixel is not None and samples_per_pixel >= 4) or has_extra_samples:
            result["color_type"] = "RGBA"
        else:
            result["color_type"] = "RGB"
    elif photometric in (0, 1):
        if (samples_per_pixel is not None and samples_per_pixel >= 2) or has_extra_samples:
            result["color_type"] = "LA"
        else:
            result["color_type"] = "L"
    elif photometric == 3:
        result["color_type"] = "P"
    elif photometric == 6:
        result["color_type"] = "YCbCr"

    if x_res is not None and y_res is not None and x_res > 0 and y_res > 0:
        if res_unit == 2:
            result["dpi"] = (round(x_res, 2), round(y_res, 2))
        elif res_unit == 3:
            result["dpi"] = (round(x_res * 2.54, 2), round(y_res * 2.54, 2))

    return result


def _parse_exif_orientation_blob(blob: bytes) -> tuple[int | None, tuple[float, float] | None]:
    payload = blob[6:] if blob.startswith(b"Exif\x00\x00") else blob
    if len(payload) < 8:
        return None, None
    parsed = _parse_tiff_ifd0_stream(io.BytesIO(payload), 0, len(payload))
    return parsed["exif_orientation"], parsed["dpi"]


_XMP_TIFF_ORIENT_TAG = "{http://ns.adobe.com/tiff/1.0/}Orientation"
_XMP_ORIENT_ATTR_RE = re.compile(
    r"""\btiff:Orientation\s*=\s*["']\s*([1-8])\s*["']"""
)
_XMP_ORIENT_ELEM_RE = re.compile(
    r"""<tiff:Orientation\b[^>]*>\s*([1-8])\s*</tiff:Orientation>"""
)
_HEX_LINE_RE = re.compile(r"^[0-9a-fA-F]+$")
_PNG_ORIENT_TEXT_KEYWORDS: frozenset[str] = frozenset(
    {"xml:com.adobe.xmp", "raw profile type exif"}
)


def _decompress_zlib_bounded(data: bytes, max_bytes: int = _MAX_METADATA_READ_BYTES) -> bytes | None:
    try:
        decomp = zlib.decompressobj()
        out = decomp.decompress(data, max_bytes + 1)
        if len(out) > max_bytes or decomp.unconsumed_tail:
            return None
        tail = decomp.flush(max_bytes + 1 - len(out))
        if len(out) + len(tail) > max_bytes:
            return None
        return out + tail
    except zlib.error:
        return None


def _decode_png_text_chunk(chunk_type: bytes, data: bytes) -> tuple[str, str] | None:
    """Decode PNG tEXt/zTXt/iTXt chunks only for orientation-relevant keywords."""
    nul1 = data.find(b"\x00")
    if nul1 <= 0:
        return None
    keyword = data[:nul1].decode("latin-1", errors="replace")
    keyword_lower = keyword.lower()
    if keyword_lower not in _PNG_ORIENT_TEXT_KEYWORDS:
        return None

    if chunk_type == b"tEXt":
        raw_text = data[nul1 + 1 :]
        return keyword_lower, raw_text.decode("latin-1", errors="replace")

    if chunk_type == b"zTXt":
        if nul1 + 2 > len(data):
            return None
        comp_method = data[nul1 + 1]
        if comp_method != 0:
            return None
        decompressed = _decompress_zlib_bounded(data[nul1 + 2 :])
        if decompressed is None:
            return None
        return keyword_lower, decompressed.decode("latin-1", errors="replace")

    if chunk_type == b"iTXt":
        if nul1 + 3 > len(data):
            return None
        comp_flag = data[nul1 + 1]
        comp_method = data[nul1 + 2]
        nul2 = data.find(b"\x00", nul1 + 3)
        if nul2 < 0:
            return None
        nul3 = data.find(b"\x00", nul2 + 1)
        if nul3 < 0:
            return None
        raw_text = data[nul3 + 1 :]
        if comp_flag == 1:
            if comp_method != 0:
                return None
            decompressed = _decompress_zlib_bounded(raw_text)
            if decompressed is None:
                return None
            raw_text = decompressed
        elif comp_flag != 0:
            return None
        return keyword_lower, raw_text.decode("utf-8", errors="replace")

    return None


def _parse_xmp_orientation(xmp_text: str) -> int | None:
    if not xmp_text:
        return None
    if "<!ENTITY" not in xmp_text.upper():
        try:
            root = ET.fromstring(xmp_text.strip())
            for elem in root.iter():
                raw_val: str | None = None
                if elem.tag == _XMP_TIFF_ORIENT_TAG and elem.text:
                    raw_val = elem.text.strip()
                elif _XMP_TIFF_ORIENT_TAG in elem.attrib:
                    raw_val = elem.attrib[_XMP_TIFF_ORIENT_TAG].strip()
                if raw_val and raw_val.isdigit():
                    val = int(raw_val)
                    if 1 <= val <= 8:
                        return val
        except ET.ParseError:
            pass

    for pattern in (_XMP_ORIENT_ATTR_RE, _XMP_ORIENT_ELEM_RE):
        match = pattern.search(xmp_text)
        if match:
            val = int(match.group(1))
            if 1 <= val <= 8:
                return val
    return None


def _parse_raw_exif_profile(text: str) -> tuple[int | None, tuple[float, float] | None]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None, None
    if len(lines) >= 3 and lines[0].lower() == "exif" and lines[1].isdigit():
        hex_str = "".join(lines[2:])
    elif len(lines) >= 2 and lines[0].isdigit():
        hex_str = "".join(lines[1:])
    else:
        hex_str = "".join(ln for ln in lines if _HEX_LINE_RE.match(ln))
    hex_str = "".join(hex_str.split())
    if len(hex_str) < 16 or (len(hex_str) % 2) != 0:
        return None, None
    try:
        raw_bytes = bytes.fromhex(hex_str)
    except ValueError:
        return None, None
    return _parse_exif_orientation_blob(raw_bytes)


def _parse_png(fh: BinaryIO, file_size: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "format": "PNG",
        "width": None,
        "height": None,
        "bit_depth": None,
        "color_type": None,
        "is_lossy": False,
        "dpi": None,
        "exif_orientation": None,
        "is_animated": False,
        "parse_error": None,
    }
    fh.seek(8)
    saw_ihdr = False
    saw_actl = False
    actl_num_frames: int | None = None
    saw_idat = False
    saw_fctl_before_idat = False
    exif_chunk_orient: int | None = None
    raw_exif_orient: int | None = None
    xmp_orient: int | None = None
    chunk_count = 0

    while fh.tell() < file_size and chunk_count < 100000:
        chunk_count += 1
        header = _read_exact(fh, 8)
        if header is None:
            if not saw_ihdr:
                out["parse_error"] = "Truncated PNG chunk header before IHDR"
            break
        length, chunk_type = struct.unpack(">I4s", header)
        pos = fh.tell()
        if pos + length + 4 > file_size:
            if not saw_ihdr:
                out["parse_error"] = f"Truncated PNG {chunk_type!r} chunk"
            break

        if chunk_type == b"IHDR":
            if length < 13:
                out["parse_error"] = f"Invalid PNG IHDR length {length}"
                break
            data = _read_exact(fh, length)
            if data is None:
                out["parse_error"] = "Truncated PNG IHDR data"
                break
            width, height, bit_depth, color_code = struct.unpack(">IIBB", data[:10])
            out["width"] = width
            out["height"] = height
            out["bit_depth"] = bit_depth
            out["color_type"] = _PNG_COLOR_TYPES.get(color_code, f"UNKNOWN({color_code})")
            saw_ihdr = True
            fh.seek(4, os.SEEK_CUR)  # CRC
        elif chunk_type == b"pHYs" and length >= 9:
            data = _read_exact(fh, length)
            if data is not None:
                ppu_x, ppu_y, unit = struct.unpack(">IIB", data[:9])
                if unit == 1 and ppu_x > 0 and ppu_y > 0:
                    out["dpi"] = (
                        round(ppu_x * 0.0254, 2),
                        round(ppu_y * 0.0254, 2),
                    )
            fh.seek(4, os.SEEK_CUR)
        elif chunk_type == b"acTL":
            saw_actl = True
            data = _read_exact(fh, min(length, 8))
            if length > 8:
                fh.seek(length - 8, os.SEEK_CUR)
            if data is not None and len(data) >= 4:
                actl_num_frames = struct.unpack(">I", data[:4])[0]
            fh.seek(4, os.SEEK_CUR)
        elif chunk_type == b"fcTL":
            if not saw_idat:
                saw_fctl_before_idat = True
            fh.seek(length + 4, os.SEEK_CUR)
        elif chunk_type == b"IDAT":
            saw_idat = True
            fh.seek(length + 4, os.SEEK_CUR)
        elif chunk_type == b"eXIf" and length <= _MAX_METADATA_READ_BYTES:
            data = _read_exact(fh, length)
            if data is not None:
                orient, exif_dpi = _parse_exif_orientation_blob(data)
                if orient is not None:
                    exif_chunk_orient = orient
                if out["dpi"] is None and exif_dpi is not None:
                    out["dpi"] = exif_dpi
            fh.seek(4, os.SEEK_CUR)
        elif chunk_type in (b"tEXt", b"zTXt", b"iTXt") and length <= _MAX_METADATA_READ_BYTES:
            data = _read_exact(fh, length)
            if data is not None:
                decoded = _decode_png_text_chunk(chunk_type, data)
                if decoded is not None:
                    kw, text_val = decoded
                    if kw == "xml:com.adobe.xmp" and xmp_orient is None:
                        xmp_orient = _parse_xmp_orientation(text_val)
                    elif kw == "raw profile type exif":
                        orient, exif_dpi = _parse_raw_exif_profile(text_val)
                        if orient is not None and raw_exif_orient is None:
                            raw_exif_orient = orient
                        if out["dpi"] is None and exif_dpi is not None:
                            out["dpi"] = exif_dpi
            fh.seek(4, os.SEEK_CUR)
        elif chunk_type == b"IEND":
            break
        else:
            fh.seek(length + 4, os.SEEK_CUR)

    if saw_actl:
        if actl_num_frames is None or actl_num_frames == 0 or actl_num_frames > 1:
            out["is_animated"] = True
        elif actl_num_frames >= 1 and not saw_fctl_before_idat:
            # Independent default cover image (IDAT) + at least 1 animation frame (>= 2 frames total).
            out["is_animated"] = True

    if exif_chunk_orient is not None:
        out["exif_orientation"] = exif_chunk_orient
    elif raw_exif_orient is not None:
        out["exif_orientation"] = raw_exif_orient
    elif xmp_orient is not None:
        out["exif_orientation"] = xmp_orient

    if not saw_ihdr and out["parse_error"] is None:
        out["parse_error"] = "PNG missing IHDR chunk"
    return out


_JPEG_XMP_PREFIX = b"http://ns.adobe.com/xap/1.0/\x00"


def _parse_mpf_image_count(mpf_tiff: bytes) -> int | None:
    """Parse NumberOfImages (Tag 0xB001) from a JPEG APP2 MPF header."""
    if len(mpf_tiff) < 10:
        return None
    byte_order = mpf_tiff[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return None
    magic = struct.unpack(endian + "H", mpf_tiff[2:4])[0]
    if magic != 42:
        return None
    ifd0_offset = struct.unpack(endian + "I", mpf_tiff[4:8])[0]
    if ifd0_offset < 8 or ifd0_offset + 2 > len(mpf_tiff):
        return None
    num_entries = struct.unpack(endian + "H", mpf_tiff[ifd0_offset : ifd0_offset + 2])[0]
    entries_start = ifd0_offset + 2
    max_entries = min(num_entries, (len(mpf_tiff) - entries_start) // 12)
    for idx in range(max_entries):
        pos = entries_start + idx * 12
        tag, field_type, count = struct.unpack(endian + "HHI", mpf_tiff[pos : pos + 8])
        val_bytes = mpf_tiff[pos + 8 : pos + 12]
        if tag == 0xB001 and count >= 1:  # NumberOfImages
            if field_type == 4:
                return struct.unpack(endian + "I", val_bytes)[0]
            if field_type == 3:
                return struct.unpack(endian + "H", val_bytes[:2])[0]
    return None


def _parse_jpeg(fh: BinaryIO, file_size: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "format": "JPEG",
        "width": None,
        "height": None,
        "bit_depth": None,
        "color_type": None,
        "is_lossy": True,
        "jpeg_subsampling": None,
        "jpeg_est_quality": None,
        "dpi": None,
        "exif_orientation": None,
        "is_animated": False,
        "parse_error": None,
    }
    fh.seek(2)  # After SOI (FF D8)

    dqt_tables: dict[int, list[int]] = {}
    luma_qtable_id: int | None = None
    exif_dpi: tuple[float, float] | None = None
    exif_orient: int | None = None
    xmp_orient: int | None = None
    segments_seen = 0

    while fh.tell() < file_size and segments_seen < 10000:
        segments_seen += 1
        prefix = fh.read(1)
        if not prefix:
            break
        if prefix != b"\xff":
            # Scan forward defensively only if padding before marker; otherwise break.
            out["parse_error"] = "Invalid JPEG marker alignment"
            break

        # Skip any fill 0xFF bytes per ITU-T T.81 B.1.1.2.
        marker_b = fh.read(1)
        while marker_b == b"\xff":
            marker_b = fh.read(1)
        if not marker_b:
            break
        marker = marker_b[0]

        if marker == 0x00:
            out["parse_error"] = "Unexpected stuffed zero byte in JPEG header"
            break
        if marker in (0xD9, 0xDA):  # EOI or SOS (entropy scan data begins)
            break
        if marker == 0xD8 or marker == 0x01 or (0xD0 <= marker <= 0xD7):
            continue

        len_bytes = _read_exact(fh, 2)
        if len_bytes is None:
            out["parse_error"] = "Truncated JPEG segment length"
            break
        seg_len = struct.unpack(">H", len_bytes)[0]
        if seg_len < 2:
            out["parse_error"] = f"Invalid JPEG segment length {seg_len}"
            break
        payload_len = seg_len - 2
        if fh.tell() + payload_len > file_size:
            out["parse_error"] = "Truncated JPEG segment payload"
            break

        if marker == 0xE0:  # APP0 (JFIF)
            payload = _read_exact(fh, payload_len)
            if payload and payload.startswith(b"JFIF\x00") and len(payload) >= 12:
                units = payload[7]
                x_dens, y_dens = struct.unpack(">HH", payload[8:12])
                if x_dens > 0 and y_dens > 0:
                    if units == 1:
                        out["dpi"] = (float(x_dens), float(y_dens))
                    elif units == 2:
                        out["dpi"] = (round(x_dens * 2.54, 2), round(y_dens * 2.54, 2))
        elif marker == 0xE1:  # APP1 (Exif or Adobe XMP)
            payload = _read_exact(fh, payload_len)
            if payload and payload.startswith(b"Exif\x00\x00"):
                orient, parsed_dpi = _parse_exif_orientation_blob(payload)
                if orient is not None and exif_orient is None:
                    exif_orient = orient
                if parsed_dpi is not None and exif_dpi is None:
                    exif_dpi = parsed_dpi
            elif payload and payload.startswith(_JPEG_XMP_PREFIX):
                if xmp_orient is None:
                    xmp_text = payload[len(_JPEG_XMP_PREFIX) :].decode("utf-8", errors="replace")
                    xmp_orient = _parse_xmp_orientation(xmp_text)
        elif marker == 0xE2:  # APP2 (MPF / Multi-Picture Format MPO)
            payload = _read_exact(fh, payload_len)
            if payload and payload.startswith(b"MPF\x00"):
                mpf_images = _parse_mpf_image_count(payload[4:])
                if mpf_images is not None and mpf_images > 1:
                    out["is_animated"] = True
        elif marker == 0xDB:  # DQT
            payload = _read_exact(fh, payload_len)
            if payload is not None:
                pos = 0
                while pos < len(payload):
                    pq_tq = payload[pos]
                    pos += 1
                    precision_flag = (pq_tq >> 4) & 0x0F
                    table_id = pq_tq & 0x0F
                    if precision_flag == 0:
                        if pos + 64 > len(payload):
                            break
                        dqt_tables[table_id] = list(payload[pos : pos + 64])
                        pos += 64
                    elif precision_flag == 1:
                        if pos + 128 > len(payload):
                            break
                        dqt_tables[table_id] = list(
                            struct.unpack(">64H", payload[pos : pos + 128])
                        )
                        pos += 128
                    else:
                        break
        elif marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            payload = _read_exact(fh, payload_len)
            if payload is None or len(payload) < 6:
                out["parse_error"] = "Truncated JPEG SOF segment"
                break
            precision = payload[0]
            height, width = struct.unpack(">HH", payload[1:5])
            num_comp = payload[5]
            out["bit_depth"] = precision
            out["width"] = width
            out["height"] = height
            if marker in (0xC3, 0xC7, 0xCB, 0xCF):
                # Lossless JPEG SOF variants (rare).
                out["is_lossy"] = False

            factors: list[tuple[int, int]] = []
            if len(payload) >= 6 + num_comp * 3:
                for idx in range(num_comp):
                    sampling = payload[6 + idx * 3 + 1]
                    q_id = payload[6 + idx * 3 + 2]
                    factors.append(((sampling >> 4) & 0x0F, sampling & 0x0F))
                    if idx == 0:
                        luma_qtable_id = q_id

            if num_comp == 1:
                out["color_type"] = "L"
                out["jpeg_subsampling"] = "grayscale"
            elif num_comp == 3:
                out["color_type"] = "RGB"
                if len(factors) == 3:
                    (h0, v0), (h1, v1), (h2, v2) = factors
                    if h1 == h2 and v1 == v2 and h1 > 0 and v1 > 0:
                        if h0 == h1 and v0 == v1:
                            out["jpeg_subsampling"] = "4:4:4"
                        elif h0 == 2 * h1 and v0 == v1:
                            out["jpeg_subsampling"] = "4:2:2"
                        elif h0 == 2 * h1 and v0 == 2 * v1:
                            out["jpeg_subsampling"] = "4:2:0"
                        else:
                            out["jpeg_subsampling"] = "other"
                    else:
                        out["jpeg_subsampling"] = "other"
            elif num_comp == 4:
                out["color_type"] = "CMYK"
                out["jpeg_subsampling"] = "other"
            else:
                out["color_type"] = f"UNKNOWN({num_comp})"
                out["jpeg_subsampling"] = "other"
        else:
            fh.seek(payload_len, os.SEEK_CUR)

    if exif_orient is not None:
        out["exif_orientation"] = exif_orient
    elif xmp_orient is not None:
        out["exif_orientation"] = xmp_orient

    if out["dpi"] is None and exif_dpi is not None:
        out["dpi"] = exif_dpi

    luma_table = (
        dqt_tables.get(luma_qtable_id)
        if luma_qtable_id is not None
        else dqt_tables.get(0)
    )
    if luma_table is None and 0 in dqt_tables:
        luma_table = dqt_tables[0]
    if luma_table is not None:
        out["jpeg_est_quality"] = _estimate_jpeg_quality(luma_table)

    if out["width"] is None or out["height"] is None:
        if out["parse_error"] is None:
            out["parse_error"] = "JPEG missing SOF frame header"
    return out


def _scan_webp_anmf_lossy(payload: bytes) -> bool | None:
    """Inspect sub-chunks inside a WebP ANMF frame payload (after 16-byte header)."""
    if len(payload) < 24:
        return None
    pos = 16
    found_vp8l = False
    while pos + 8 <= len(payload):
        fourcc = payload[pos : pos + 4]
        size = struct.unpack("<I", payload[pos + 4 : pos + 8])[0]
        pos += 8
        if fourcc == b"VP8 ":
            return True
        if fourcc == b"VP8L":
            found_vp8l = True
        pos += size + (size & 1)
    return False if found_vp8l else None


def _parse_webp(fh: BinaryIO, file_size: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "format": "WEBP",
        "width": None,
        "height": None,
        "bit_depth": 8,
        "color_type": None,
        "is_lossy": False,
        "dpi": None,
        "exif_orientation": None,
        "is_animated": False,
        "webp_codec": None,
        "parse_error": None,
    }
    if file_size < 20:
        out["parse_error"] = "Truncated WebP file"
        return out

    fh.seek(12)
    first_hdr = _read_exact(fh, 8)
    if first_hdr is None:
        out["parse_error"] = "Truncated WebP primary chunk header"
        return out

    fourcc = first_hdr[:4]
    chunk_size = struct.unpack("<I", first_hdr[4:8])[0]

    if fourcc == b"VP8 ":
        out["webp_codec"] = "VP8 "
        out["is_lossy"] = True
        out["color_type"] = "RGB"
        vp8_hdr = _read_exact(fh, 10)
        if vp8_hdr is None or len(vp8_hdr) < 10:
            out["parse_error"] = "Truncated WebP VP8 header"
            return out
        if vp8_hdr[3:6] != b"\x9d\x01\x2a":
            out["parse_error"] = "Invalid WebP VP8 keyframe start code"
            return out
        raw_w, raw_h = struct.unpack("<HH", vp8_hdr[6:10])
        out["width"] = raw_w & 0x3FFF
        out["height"] = raw_h & 0x3FFF
        return out

    if fourcc == b"VP8L":
        out["webp_codec"] = "VP8L"
        out["is_lossy"] = False
        vp8l_hdr = _read_exact(fh, 5)
        if vp8l_hdr is None or len(vp8l_hdr) < 5 or vp8l_hdr[0] != 0x2F:
            out["parse_error"] = "Invalid WebP VP8L header"
            return out
        bits = struct.unpack("<I", vp8l_hdr[1:5])[0]
        out["width"] = (bits & 0x3FFF) + 1
        out["height"] = ((bits >> 14) & 0x3FFF) + 1
        has_alpha = bool((bits >> 28) & 1)
        out["color_type"] = "RGBA" if has_alpha else "RGB"
        return out

    if fourcc == b"VP8X":
        out["webp_codec"] = "VP8X"
        if chunk_size < 10:
            out["parse_error"] = f"Invalid WebP VP8X chunk size {chunk_size}"
            return out
        vp8x_data = _read_exact(fh, 10)
        if vp8x_data is None:
            out["parse_error"] = "Truncated WebP VP8X header"
            return out
        flags = vp8x_data[0]
        out["is_animated"] = bool(flags & 0x02)
        has_alpha = bool(flags & 0x10)
        out["color_type"] = "RGBA" if has_alpha else "RGB"
        out["width"] = int.from_bytes(vp8x_data[4:7], "little") + 1
        out["height"] = int.from_bytes(vp8x_data[7:10], "little") + 1

        # Advance to end of VP8X chunk (even-padded).
        padded_remaining = (chunk_size - 10) + (chunk_size & 1)
        if padded_remaining > 0:
            fh.seek(padded_remaining, os.SEEK_CUR)

        saw_vp8 = False
        saw_vp8l = False
        exif_orient: int | None = None
        xmp_orient: int | None = None
        sub_count = 0
        while fh.tell() + 8 <= file_size and sub_count < 10000:
            sub_count += 1
            sub_hdr = _read_exact(fh, 8)
            if sub_hdr is None:
                break
            sub_cc = sub_hdr[:4]
            sub_size = struct.unpack("<I", sub_hdr[4:8])[0]
            sub_start = fh.tell()
            padded_size = sub_size + (sub_size & 1)

            if sub_cc == b"VP8 ":
                saw_vp8 = True
            elif sub_cc == b"VP8L":
                saw_vp8l = True
            elif sub_cc == b"ANIM":
                out["is_animated"] = True
            elif sub_cc == b"ANMF":
                out["is_animated"] = True
                if not saw_vp8 and sub_size <= _MAX_METADATA_READ_BYTES and sub_start + sub_size <= file_size:
                    anmf_bytes = _read_exact(fh, min(sub_size, 4096))
                    if anmf_bytes is not None:
                        anmf_lossy = _scan_webp_anmf_lossy(anmf_bytes)
                        if anmf_lossy is True:
                            saw_vp8 = True
                        elif anmf_lossy is False:
                            saw_vp8l = True
            elif sub_cc == b"EXIF" and sub_size <= _MAX_METADATA_READ_BYTES and sub_start + sub_size <= file_size:
                exif_bytes = _read_exact(fh, sub_size)
                if exif_bytes is not None:
                    orient, exif_dpi = _parse_exif_orientation_blob(exif_bytes)
                    if orient is not None and exif_orient is None:
                        exif_orient = orient
                    if out["dpi"] is None and exif_dpi is not None:
                        out["dpi"] = exif_dpi
            elif sub_cc == b"XMP " and sub_size <= _MAX_METADATA_READ_BYTES and sub_start + sub_size <= file_size:
                xmp_bytes = _read_exact(fh, sub_size)
                if xmp_bytes is not None and xmp_orient is None:
                    xmp_orient = _parse_xmp_orientation(xmp_bytes.decode("utf-8", errors="replace"))

            next_pos = sub_start + padded_size
            if next_pos > file_size:
                break
            fh.seek(next_pos)

        if exif_orient is not None:
            out["exif_orientation"] = exif_orient
        elif xmp_orient is not None:
            out["exif_orientation"] = xmp_orient

        if saw_vp8:
            out["is_lossy"] = True
        elif saw_vp8l:
            out["is_lossy"] = False
        return out

    out["parse_error"] = f"Unknown WebP primary chunk {fourcc!r}"
    return out


def _parse_tiff(fh: BinaryIO, file_size: int) -> dict[str, Any]:
    parsed = _parse_tiff_ifd0_stream(fh, 0, file_size)
    parsed["format"] = "DNG" if parsed.get("is_dng") else "TIFF"
    parsed["is_animated"] = bool(parsed.get("has_next_ifd", False))
    return parsed


def _parse_gif(fh: BinaryIO, file_size: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "format": "GIF",
        "width": None,
        "height": None,
        "bit_depth": 8,
        "color_type": "P",
        "is_lossy": False,
        "dpi": None,
        "exif_orientation": None,
        "is_animated": False,
        "parse_error": None,
    }
    if file_size < 13:
        out["parse_error"] = "Truncated GIF header"
        return out

    fh.seek(6)
    lsd = _read_exact(fh, 7)
    if lsd is None:
        out["parse_error"] = "Truncated GIF logical screen descriptor"
        return out
    width, height, packed = struct.unpack("<HHB", lsd[:5])
    out["width"] = width
    out["height"] = height

    if packed & 0x80:
        gct_size = 3 * (1 << ((packed & 0x07) + 1))
        fh.seek(gct_size, os.SEEK_CUR)

    def skip_sub_blocks() -> bool:
        while fh.tell() < file_size:
            sz_b = fh.read(1)
            if not sz_b:
                return False
            sz = sz_b[0]
            if sz == 0:
                return True
            if fh.tell() + sz > file_size:
                return False
            fh.seek(sz, os.SEEK_CUR)
        return False

    frame_count = 0
    blocks_seen = 0
    while fh.tell() < file_size and blocks_seen < 100000:
        blocks_seen += 1
        intro = fh.read(1)
        if not intro:
            break
        b = intro[0]
        if b == 0x3B:  # Trailer
            break
        if b == 0x2C:  # Image Descriptor
            frame_count += 1
            if frame_count >= 2:
                out["is_animated"] = True
                break
            desc = _read_exact(fh, 9)
            if desc is None:
                break
            img_packed = desc[8]
            if img_packed & 0x80:
                lct_size = 3 * (1 << ((img_packed & 0x07) + 1))
                fh.seek(lct_size, os.SEEK_CUR)
            if not fh.read(1):  # LZW minimum code size
                break
            if not skip_sub_blocks():
                break
        elif b == 0x21:  # Extension
            if not fh.read(1):  # Extension label
                break
            if not skip_sub_blocks():
                break
        else:
            break

    return out


def _parse_bmp(fh: BinaryIO, file_size: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "format": "BMP",
        "width": None,
        "height": None,
        "bit_depth": None,
        "color_type": None,
        "is_lossy": False,
        "dpi": None,
        "exif_orientation": None,
        "is_animated": False,
        "parse_error": None,
    }
    if file_size < 26:
        out["parse_error"] = "Truncated BMP header"
        return out

    fh.seek(0)
    hdr = fh.read(min(file_size, 54))
    dib_size = struct.unpack("<I", hdr[14:18])[0]
    bpp: int | None = None

    if dib_size == 12 and len(hdr) >= 26:
        w, h = struct.unpack("<HH", hdr[18:22])
        bpp = struct.unpack("<H", hdr[24:26])[0]
        out["width"] = w
        out["height"] = h
    elif dib_size >= 40 and len(hdr) >= 30:
        w, raw_h = struct.unpack("<ii", hdr[18:26])
        bpp = struct.unpack("<H", hdr[28:30])[0]
        out["width"] = w
        out["height"] = abs(raw_h)
        if len(hdr) >= 46:
            x_ppm, y_ppm = struct.unpack("<ii", hdr[38:46])
            if x_ppm > 0 and y_ppm > 0:
                out["dpi"] = (
                    round(x_ppm * 0.0254, 2),
                    round(y_ppm * 0.0254, 2),
                )
    else:
        out["parse_error"] = f"Unsupported BMP DIB header size {dib_size}"
        return out

    if bpp == 32:
        out["color_type"] = "RGBA"
        out["bit_depth"] = 8
    elif bpp == 24:
        out["color_type"] = "RGB"
        out["bit_depth"] = 8
    elif bpp == 16:
        out["color_type"] = "RGB"
        out["bit_depth"] = 5
    elif bpp in (1, 4, 8):
        out["color_type"] = "P"
        out["bit_depth"] = bpp

    return out


def _iter_isobmff_boxes(
    fh: BinaryIO,
    start: int,
    end: int,
    *,
    max_boxes: int = 4096,
) -> list[tuple[bytes, int, int]]:
    boxes: list[tuple[bytes, int, int]] = []
    pos = start
    while pos + 8 <= end and len(boxes) < max_boxes:
        fh.seek(pos)
        hdr = _read_exact(fh, 8)
        if hdr is None:
            break
        size, btype = struct.unpack(">I4s", hdr)
        header_len = 8
        if size == 1:
            ext = _read_exact(fh, 8)
            if ext is None:
                break
            size = struct.unpack(">Q", ext)[0]
            header_len = 16
        elif size == 0:
            size = end - pos
        if size < header_len or pos + size > end:
            break
        boxes.append((btype, pos + header_len, pos + size))
        pos += size
    return boxes


def _parse_heif_ipma(data: bytes, item_props: dict[int, list[int]]) -> None:
    if len(data) < 8:
        return
    version = data[0]
    flags = int.from_bytes(data[1:4], "big")
    entry_count = struct.unpack(">I", data[4:8])[0]
    cur = 8
    for _ in range(entry_count):
        if version < 1:
            if cur + 2 > len(data):
                break
            item_id = struct.unpack(">H", data[cur : cur + 2])[0]
            cur += 2
        else:
            if cur + 4 > len(data):
                break
            item_id = struct.unpack(">I", data[cur : cur + 4])[0]
            cur += 4
        if cur + 1 > len(data):
            break
        assoc_count = data[cur]
        cur += 1
        props = item_props.setdefault(item_id, [])
        for _ in range(assoc_count):
            if flags & 1:
                if cur + 2 > len(data):
                    return
                val = struct.unpack(">H", data[cur : cur + 2])[0]
                cur += 2
                prop_idx = val & 0x7FFF
            else:
                if cur + 1 > len(data):
                    return
                val = data[cur]
                cur += 1
                prop_idx = val & 0x7F
            if prop_idx > 0:
                props.append(prop_idx)


def _extract_heif_primary_ispe(
    fh: BinaryIO,
    start: int,
    file_size: int,
) -> tuple[int | None, int | None]:
    """Resolve the primary image's ispe dimensions via meta -> pitm + iprp(ipco/ipma)."""
    for btype, payload_start, payload_end in _iter_isobmff_boxes(fh, start, file_size):
        if btype != b"meta":
            continue
        if payload_end - payload_start < 4:
            continue

        primary_item_id: int | None = None
        ispe_by_index: dict[int, tuple[int, int]] = {}
        item_props: dict[int, list[int]] = {}

        # meta is a FullBox: 4 bytes version+flags precede child boxes.
        for mtype, mstart, mend in _iter_isobmff_boxes(fh, payload_start + 4, payload_end):
            mlen = mend - mstart
            if mtype == b"pitm" and mlen >= 6 and mlen <= 64:
                fh.seek(mstart)
                pitm_data = _read_exact(fh, mlen)
                if pitm_data is not None:
                    version = pitm_data[0]
                    if version == 0 and len(pitm_data) >= 6:
                        primary_item_id = struct.unpack(">H", pitm_data[4:6])[0]
                    elif version >= 1 and len(pitm_data) >= 8:
                        primary_item_id = struct.unpack(">I", pitm_data[4:8])[0]
            elif mtype == b"iprp":
                for rtype, rstart, rend in _iter_isobmff_boxes(fh, mstart, mend):
                    rlen = rend - rstart
                    if rtype == b"ipco":
                        prop_idx = 0
                        for ctype, cstart, cend in _iter_isobmff_boxes(fh, rstart, rend):
                            prop_idx += 1
                            if ctype == b"ispe" and (cend - cstart) >= 12:
                                fh.seek(cstart + 4)  # skip FullBox version+flags
                                wh = _read_exact(fh, 8)
                                if wh is not None:
                                    w, h = struct.unpack(">II", wh)
                                    if w > 0 and h > 0:
                                        ispe_by_index[prop_idx] = (w, h)
                    elif rtype == b"ipma" and rlen <= _MAX_METADATA_READ_BYTES:
                        fh.seek(rstart)
                        ipma_data = _read_exact(fh, rlen)
                        if ipma_data is not None:
                            _parse_heif_ipma(ipma_data, item_props)

        if primary_item_id is not None:
            for prop_idx in item_props.get(primary_item_id, ()):
                if prop_idx in ispe_by_index:
                    return ispe_by_index[prop_idx]
        return None, None
    return None, None


def _parse_heif(fh: BinaryIO, file_size: int) -> dict[str, Any] | None:
    if file_size < 16:
        return None
    fh.seek(0)
    head = _read_exact(fh, 16)
    if head is None or head[4:8] != b"ftyp":
        return None

    box_size = struct.unpack(">I", head[0:4])[0]
    offset_major = 8
    if box_size == 1:
        if file_size < 24:
            return None
        fh.seek(8)
        ext = _read_exact(fh, 16)
        if ext is None:
            return None
        box_size = struct.unpack(">Q", ext[0:8])[0]
        offset_major = 16
    elif box_size == 0:
        box_size = file_size

    if box_size < offset_major + 8 or box_size > file_size:
        return None

    read_len = min(box_size, 4096)
    fh.seek(offset_major)
    ftyp_body = _read_exact(fh, read_len - offset_major)
    if ftyp_body is None or len(ftyp_body) < 8:
        return None

    major_brand = ftyp_body[0:4]
    compat_raw = ftyp_body[8:]
    compat_brands = [
        compat_raw[i : i + 4] for i in range(0, len(compat_raw) - 3, 4)
    ]

    if major_brand not in _HEIF_BRANDS and not any(
        b in _HEIF_BRANDS for b in compat_brands
    ):
        return None

    w, h = _extract_heif_primary_ispe(fh, box_size, file_size)
    return {
        "format": "HEIC",
        "width": w,
        "height": h,
        "bit_depth": None,
        "color_type": None,
        "is_lossy": True,
        "dpi": None,
        "exif_orientation": None,
        "is_animated": major_brand in _HEIF_SEQUENCE_BRANDS,
        "parse_error": None,
    }


def inspect_image_header(path: str | Path) -> ImageHeaderInfo:
    """Inspect image container headers and compute SHA-256 using pure stdlib."""
    path_obj = Path(path)
    path_str = str(path_obj)

    if not path_obj.exists():
        return ImageHeaderInfo(
            path=path_str,
            exists=False,
            size_bytes=0,
            sha256="",
            format="UNKNOWN",
            width=None,
            height=None,
            bit_depth=None,
            color_type=None,
            is_lossy=False,
            jpeg_subsampling=None,
            jpeg_est_quality=None,
            dpi=None,
            exif_orientation=None,
            is_animated=False,
            webp_codec=None,
            parse_error="File does not exist",
        )

    if path_obj.is_dir():
        return ImageHeaderInfo(
            path=path_str,
            exists=True,
            size_bytes=0,
            sha256="",
            format="UNKNOWN",
            width=None,
            height=None,
            bit_depth=None,
            color_type=None,
            is_lossy=False,
            jpeg_subsampling=None,
            jpeg_est_quality=None,
            dpi=None,
            exif_orientation=None,
            is_animated=False,
            webp_codec=None,
            parse_error="Path is a directory",
        )

    try:
        with path_obj.open("rb") as fh:
            sha256, size_bytes = _hash_and_size(fh)
            sig = fh.read(16)
            fh.seek(0)

            parsed: dict[str, Any] | None = None
            if len(sig) >= 8 and sig[:8] == _PNG_SIGNATURE:
                parsed = _parse_png(fh, size_bytes)
            elif len(sig) >= 2 and sig[:2] == b"\xff\xd8":
                parsed = _parse_jpeg(fh, size_bytes)
            elif len(sig) >= 12 and sig[:4] == b"RIFF" and sig[8:12] == b"WEBP":
                parsed = _parse_webp(fh, size_bytes)
            elif len(sig) >= 4 and sig[:4] in (b"II\x2a\x00", b"MM\x00\x2a"):
                parsed = _parse_tiff(fh, size_bytes)
            elif len(sig) >= 6 and sig[:6] in (b"GIF87a", b"GIF89a"):
                parsed = _parse_gif(fh, size_bytes)
            elif len(sig) >= 2 and sig[:2] == b"BM":
                parsed = _parse_bmp(fh, size_bytes)
            elif len(sig) >= 12 and sig[4:8] == b"ftyp":
                parsed = _parse_heif(fh, size_bytes)

            if parsed is None:
                return ImageHeaderInfo(
                    path=path_str,
                    exists=True,
                    size_bytes=size_bytes,
                    sha256=sha256,
                    format="UNKNOWN",
                    width=None,
                    height=None,
                    bit_depth=None,
                    color_type=None,
                    is_lossy=False,
                    jpeg_subsampling=None,
                    jpeg_est_quality=None,
                    dpi=None,
                    exif_orientation=None,
                    is_animated=False,
                    webp_codec=None,
                    parse_error="Unrecognized image signature",
                )

            return ImageHeaderInfo(
                path=path_str,
                exists=True,
                size_bytes=size_bytes,
                sha256=sha256,
                format=parsed["format"],
                width=parsed.get("width"),
                height=parsed.get("height"),
                bit_depth=parsed.get("bit_depth"),
                color_type=parsed.get("color_type"),
                is_lossy=bool(parsed.get("is_lossy", False)),
                jpeg_subsampling=parsed.get("jpeg_subsampling"),
                jpeg_est_quality=parsed.get("jpeg_est_quality"),
                dpi=parsed.get("dpi"),
                exif_orientation=parsed.get("exif_orientation"),
                is_animated=bool(parsed.get("is_animated", False)),
                webp_codec=parsed.get("webp_codec"),
                parse_error=parsed.get("parse_error"),
                tiff_compression=parsed.get("tiff_compression"),
                is_subifd_preview=bool(parsed.get("is_subifd_preview", False)),
            )
    except OSError as exc:
        return ImageHeaderInfo(
            path=path_str,
            exists=path_obj.exists(),
            size_bytes=0,
            sha256="",
            format="UNKNOWN",
            width=None,
            height=None,
            bit_depth=None,
            color_type=None,
            is_lossy=False,
            jpeg_subsampling=None,
            jpeg_est_quality=None,
            dpi=None,
            exif_orientation=None,
            is_animated=False,
            webp_codec=None,
            parse_error=f"Failed to read file: {exc}",
        )


def _match_suspect_path_patterns(path_str: str) -> list[str]:
    normalized = path_str.replace("\\", "/")
    matched: list[str] = []
    for label, pattern in _SUSPECT_PATH_PATTERNS:
        if pattern.search(normalized):
            matched.append(label)
    return matched


def evaluate_fidelity_gate(
    base_path: str | Path,
    *,
    sketch_path: str | Path | None = None,
    origin: str = "path",
    allow_lossy: bool = False,
    expected_sha256: str | None = None,
) -> GateResult:
    """Enforce asymmetric base-image fidelity gate without rejecting lossy sketches."""
    base = inspect_image_header(base_path)
    sketch = inspect_image_header(sketch_path) if sketch_path is not None else None

    non_waivable: list[str] = []
    waivable: list[str] = []
    soft_signals: list[str] = []
    remediation: list[str] = []

    def add_remediation(msg: str) -> None:
        if msg not in remediation:
            remediation.append(msg)

    # 1. Non-waivable structural & integrity checks on base.
    if not base.exists:
        non_waivable.append(f"Base image does not exist: {base.path}")
        add_remediation(
            "Provide an existing lossless original image path via --base, or capture from OS clipboard/recent screenshots."
        )
    elif base.format == "UNKNOWN":
        detail = f" ({base.parse_error})" if base.parse_error else ""
        non_waivable.append(f"Base image format is unknown or unreadable{detail}")
        add_remediation(
            "Provide a valid lossless PNG/TIFF/lossless WebP image file."
        )
    else:
        if expected_sha256 is not None:
            want = expected_sha256.strip().lower()
            if want != base.sha256.lower():
                non_waivable.append(
                    f"Base image SHA-256 mismatch: expected {want}, got {base.sha256}"
                )
                add_remediation(
                    "Verify the base file has not been modified or swapped, or update base_sha256 in spec.json."
                )

        if base.format == "HEIC":
            non_waivable.append(
                "Base image is HEIC/AVIF container; direct lossless annotation is unsupported."
            )
            add_remediation(
                "Convert the HEIC/AVIF source to an 8-bit lossless PNG first (for example on macOS: sips -s format png <input> --out <output.png>)."
            )
        elif base.format == "DNG":
            non_waivable.append(
                "Base image is a DNG camera RAW container (IFD0 may be a low-resolution preview rather than full-resolution pixels); direct annotation is unsupported."
            )
            add_remediation(
                "Export the full-resolution image as an 8-bit lossless sRGB PNG before annotating."
            )
        elif base.width is None or base.height is None or base.width <= 0 or base.height <= 0:
            detail = f" ({base.parse_error})" if base.parse_error else ""
            non_waivable.append(
                f"Base image dimensions could not be parsed{detail}"
            )
            add_remediation(
                "Re-export or verify the base image file is not truncated or corrupted."
            )

        if base.is_subifd_preview and base.format != "DNG":
            non_waivable.append(
                "Base TIFF IFD0 is a reduced-resolution preview thumbnail (NewSubfileType bit 0 = 1) with full-resolution SubIFDs; annotating IFD0 would silently use a low-resolution preview."
            )
            add_remediation(
                "Export the full-resolution image as an 8-bit lossless sRGB PNG before annotating."
            )

        if base.bit_depth is not None and base.bit_depth > 8:
            non_waivable.append(
                f"Base image has {base.bit_depth}-bit channel depth; only 8-bit lossless bases are supported to prevent silent bit-depth truncation."
            )
            add_remediation(
                "Convert the 16-bit image to an 8-bit lossless PNG before annotating."
            )

        if base.color_type == "CMYK":
            non_waivable.append(
                "Base image uses CMYK color space; annotating CMYK directly causes lossy color-space conversion."
            )
            add_remediation(
                "Convert the CMYK source to an 8-bit sRGB PNG with explicit color management before annotating."
            )

        if base.is_animated:
            non_waivable.append(
                f"Base image is animated ({base.format}); a static single-frame image is required to avoid dropping frames."
            )
            add_remediation(
                "Extract the specific static frame as a lossless PNG before annotating."
            )

        if base.exif_orientation not in (None, 1):
            non_waivable.append(
                f"Base image has non-trivial EXIF orientation ({base.exif_orientation}); display orientation differs from stored pixels and transposing would alter base coordinates/pixels."
            )
            add_remediation(
                "Bake the EXIF orientation into a new lossless upright PNG base (orientation=1) before annotating."
            )

        # 2. Waivable lossy-format gate (bypassed ONLY by allow_lossy=True).
        if base.is_lossy and base.format not in ("HEIC", "DNG"):
            dims = (
                f"{base.width}x{base.height}"
                if base.width is not None and base.height is not None
                else "unknown dimensions"
            )
            if base.format == "JPEG":
                details: list[str] = [dims]
                if base.jpeg_subsampling:
                    details.append(base.jpeg_subsampling)
                if base.jpeg_est_quality is not None:
                    details.append(f"est. Q{base.jpeg_est_quality}")
                waivable.append(
                    f"Base image is lossy JPEG ({', '.join(details)}); chat clients frequently re-encode pasted images to lossy JPEG."
                )
            elif base.format == "WEBP":
                waivable.append(
                    f"Base image is lossy WebP (codec={base.webp_codec}, {dims})."
                )
            elif base.format == "TIFF" and base.tiff_compression is not None:
                waivable.append(
                    f"Base image uses lossy TIFF encoding (compression={base.tiff_compression}, {dims})."
                )
            else:
                waivable.append(f"Base image uses lossy {base.format} encoding ({dims}).")

            if base.jpeg_subsampling == "4:2:0":
                waivable.append(
                    "Detected 4:2:0 chroma subsampling, a strong signature of chat-client or screenshot recompression."
                )

            if base.width is not None and base.height is not None:
                long_edge = max(base.width, base.height)
                if long_edge in CLIENT_RESIZE_LONG_EDGES:
                    waivable.append(
                        f"Base long edge is {long_edge}px, matching common client resize targets {CLIENT_RESIZE_LONG_EDGES}."
                    )

            if (
                sketch is not None
                and sketch.exists
                and base.format == "JPEG"
                and sketch.format == "JPEG"
                and base.jpeg_subsampling == "4:2:0"
                and sketch.jpeg_subsampling == "4:2:0"
                and base.width is not None
                and base.height is not None
                and base.width == sketch.width
                and base.height == sketch.height
            ):
                waivable.append(
                    f"Base and sketch are both 4:2:0 JPEG with identical dimensions ({base.width}x{base.height}), indicating both were likely compressed by a chat client."
                )

            add_remediation(
                "Ask the user for the original lossless file path, or retrieve the original via `annotate.py clipboard` or `annotate.py recent`."
            )
            add_remediation(
                "Only if the user explicitly confirms the true original is natively lossy (e.g., a camera photo), re-run with --allow-lossy and note the waiver in the response."
            )

        # 3. Soft warning signals (do not reject).
        if (
            not base.is_lossy
            and base.format in ("PNG", "TIFF", "WEBP", "BMP", "GIF")
            and base.width is not None
            and base.height is not None
            and max(base.width, base.height) in CLIENT_RESIZE_LONG_EDGES
        ):
            long_edge = max(base.width, base.height)
            soft_signals.append(
                f"Lossless {base.format} long edge is {long_edge}px, matching common client resize targets {CLIENT_RESIZE_LONG_EDGES}; verify this is the original unscaled image."
            )
            add_remediation(
                "Confirm the lossless image has not been resized before sending."
            )

    if origin == "path":
        matched_patterns = _match_suspect_path_patterns(base.path)
        if matched_patterns:
            soft_signals.append(
                f"Base path matches generic attachment/cache pattern(s): {', '.join(matched_patterns)}; verify it is the original unedited capture."
            )
            add_remediation(
                "Prefer the original local screenshot/source path rather than a temporary attachment or cache directory copy."
            )

    if sketch is not None and not sketch.exists:
        soft_signals.append(f"Sketch path does not exist: {sketch.path}")

    # 4. Final gate decision.
    if non_waivable:
        reasons = list(non_waivable)
        if not allow_lossy:
            reasons.extend(waivable)
        return GateResult(
            ok=False,
            status="rejected",
            exit_code=EXIT_GATE_REJECTED,
            origin=origin,
            waived=False,
            hard_reasons=reasons,
            soft_signals=soft_signals,
            remediation=remediation,
            base=base,
            sketch=sketch,
        )

    if waivable:
        if allow_lossy:
            return GateResult(
                ok=True,
                status="waived",
                exit_code=EXIT_OK,
                origin=origin,
                waived=True,
                hard_reasons=waivable,
                soft_signals=soft_signals,
                remediation=remediation,
                base=base,
                sketch=sketch,
            )
        return GateResult(
            ok=False,
            status="rejected",
            exit_code=EXIT_GATE_REJECTED,
            origin=origin,
            waived=False,
            hard_reasons=waivable,
            soft_signals=soft_signals,
            remediation=remediation,
            base=base,
            sketch=sketch,
        )

    status = "warn" if soft_signals else "pass"
    return GateResult(
        ok=True,
        status=status,
        exit_code=EXIT_OK,
        origin=origin,
        waived=False,
        hard_reasons=[],
        soft_signals=soft_signals,
        remediation=remediation,
        base=base,
        sketch=sketch,
    )


def _clipboard_fail(
    error: str,
    *,
    origin: str = "clipboard",
    source_file: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "exit_code": EXIT_CAPTURE_FAILED,
        "origin": origin,
        "saved_path": None,
        "source_file": source_file,
        "error": error,
        "converted_from_tiff": False,
    }


def _gate_and_commit_staged_file(
    staged_path: Path,
    out: Path,
    *,
    origin: str,
    allow_lossy: bool,
    source_file: str | None = None,
) -> dict[str, Any]:
    """Run fidelity gate on staged temp file and atomically replace out only on pass/waiver."""
    gate = evaluate_fidelity_gate(
        staged_path,
        origin=origin,
        allow_lossy=allow_lossy,
    )
    gate_dict = gate.to_dict()
    if not gate.ok:
        return {
            "ok": False,
            "exit_code": EXIT_GATE_REJECTED,
            "origin": origin,
            "saved_path": None,
            "source_file": source_file,
            "error": "; ".join(gate.hard_reasons)
            or f"Clipboard image ({origin}) rejected by fidelity gate",
            "converted_from_tiff": False,
            "gate": gate_dict,
        }

    try:
        if staged_path.resolve() != out.resolve():
            os.replace(staged_path, out)
    except OSError as exc:
        return _clipboard_fail(
            f"Failed to save clipboard image atomically to {out}: {exc}",
            origin=origin,
            source_file=source_file,
        )

    gate_dict["base"]["path"] = str(out)
    return {
        "ok": True,
        "exit_code": EXIT_OK,
        "origin": origin,
        "saved_path": str(out),
        "saved_sha256": gate.base.sha256,
        "source_file": source_file,
        "error": None,
        "converted_from_tiff": False,
        "gate": gate_dict,
    }


def _copy_clipboard_file_candidates(
    paths: list[str],
    out: Path,
    *,
    allow_lossy: bool = False,
    extra_bitmap_count: int = 0,
) -> dict[str, Any]:
    unique_paths: list[str] = []
    seen: set[str] = set()
    for p in paths:
        cleaned = p.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_paths.append(cleaned)

    if not unique_paths:
        return _clipboard_fail("Clipboard file URL list was empty")

    image_paths: list[str] = []
    missing_paths: list[str] = []
    non_image_paths: list[str] = []
    for p in unique_paths:
        p_obj = Path(p)
        if not p_obj.is_file():
            missing_paths.append(p)
            continue
        info = inspect_image_header(p_obj)
        if info.format != "UNKNOWN":
            image_paths.append(p)
        else:
            non_image_paths.append(p)

    total_image_items = len(image_paths) + max(0, extra_bitmap_count)
    if total_image_items > 1:
        return _clipboard_fail(
            f"Clipboard contains multiple independent image items ({total_image_items}); pass --base explicitly"
        )
    if len(image_paths) == 0:
        if non_image_paths:
            return _clipboard_fail(
                f"Clipboard file is not a recognized image: {non_image_paths[0]}",
                source_file=non_image_paths[0],
            )
        return _clipboard_fail(
            f"Clipboard file does not exist: {missing_paths[0]}",
            source_file=missing_paths[0],
        )

    source = Path(image_paths[0])
    out.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() == out.resolve():
        return _gate_and_commit_staged_file(
            source,
            out,
            origin="clipboard-file",
            allow_lossy=allow_lossy,
            source_file=str(source),
        )

    with tempfile.TemporaryDirectory(prefix=".aipane_clip_", dir=str(out.parent)) as stage_dir:
        staged_copy = Path(stage_dir) / "clipboard_file"
        try:
            shutil.copyfile(source, staged_copy)
        except OSError as exc:
            return _clipboard_fail(
                f"Failed to copy clipboard image file to staging area: {exc}",
                origin="clipboard-file",
                source_file=str(source),
            )
        return _gate_and_commit_staged_file(
            staged_copy,
            out,
            origin="clipboard-file",
            allow_lossy=allow_lossy,
            source_file=str(source),
        )


def _extract_clipboard_macos(
    out: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    which_fn: Callable[[str], str | None],
    *,
    allow_lossy: bool = False,
) -> dict[str, Any]:
    osascript_bin = which_fn("osascript") or "/usr/bin/osascript"
    out.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".aipane_clip_", dir=str(out.parent)) as tmpdir:
        staged_raw = Path(tmpdir) / "clipboard_raw"
        staged_tiff = Path(tmpdir) / "clipboard.tiff"
        staged_png = Path(tmpdir) / "clipboard.png"
        cmd = [
            osascript_bin,
            "-l",
            "JavaScript",
            "-e",
            _MACOS_CLIPBOARD_JXA,
            str(staged_raw),
            str(staged_tiff),
        ]
        try:
            proc = run(
                cmd,
                capture_output=True,
                timeout=_CLIPBOARD_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return _clipboard_fail(
                f"Timed out reading macOS clipboard via osascript after {_CLIPBOARD_TIMEOUT_SECONDS}s"
            )
        except OSError as exc:
            return _clipboard_fail(f"Failed to execute osascript: {exc}")

        if proc.returncode != 0:
            err_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            return _clipboard_fail(
                f"osascript clipboard inspection failed (rc={proc.returncode}): {err_text}"
            )

        raw_stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        try:
            payload = json.loads(raw_stdout) if raw_stdout else {}
        except json.JSONDecodeError as exc:
            return _clipboard_fail(f"Invalid JSON from osascript clipboard helper: {exc}")

        kind = payload.get("kind")
        if kind == "multiple":
            count = payload.get("count", 2)
            return _clipboard_fail(
                f"Clipboard contains multiple independent image items ({count}); pass --base explicitly"
            )

        if kind == "file":
            paths = payload.get("paths") or []
            if not isinstance(paths, list):
                return _clipboard_fail("Invalid file paths returned by clipboard helper")
            extra_bmps = int(payload.get("bitmap_count") or 0)
            return _copy_clipboard_file_candidates(
                [str(p) for p in paths],
                out,
                allow_lossy=allow_lossy,
                extra_bitmap_count=extra_bmps,
            )

        if kind == "png":
            if not payload.get("written") or not staged_raw.is_file() or staged_raw.stat().st_size == 0:
                return _clipboard_fail("Failed to write public.png clipboard payload to staging file")
            return _gate_and_commit_staged_file(
                staged_raw,
                out,
                origin="clipboard-png",
                allow_lossy=allow_lossy,
            )

        if kind == "tiff":
            if not payload.get("written") or not staged_tiff.is_file() or staged_tiff.stat().st_size == 0:
                return _clipboard_fail("Failed to write public.tiff clipboard payload to temporary file")

            # Run fidelity gate on the original TIFF BEFORE any sips conversion so
            # JPEG/WebP-compressed / CMYK / 16-bit / multi-page / rotated TIFFs are never whitewashed.
            tiff_gate = evaluate_fidelity_gate(
                staged_tiff,
                origin="clipboard-tiff",
                allow_lossy=allow_lossy,
            )
            source_gate = tiff_gate.to_dict()
            if not tiff_gate.ok:
                return {
                    "ok": False,
                    "exit_code": EXIT_GATE_REJECTED,
                    "origin": "clipboard-tiff",
                    "saved_path": None,
                    "source_file": None,
                    "error": "; ".join(tiff_gate.hard_reasons)
                    or "Clipboard TIFF rejected by fidelity gate",
                    "converted_from_tiff": False,
                    "gate": source_gate,
                    "source_gate": source_gate,
                }

            sips_bin = which_fn("sips") or "/usr/bin/sips"
            try:
                conv = run(
                    [sips_bin, "-s", "format", "png", str(staged_tiff), "--out", str(staged_png)],
                    capture_output=True,
                    timeout=_CLIPBOARD_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return _clipboard_fail(
                    f"Timed out converting clipboard TIFF to PNG via sips after {_CLIPBOARD_TIMEOUT_SECONDS}s",
                    origin="clipboard-tiff",
                )
            except OSError as exc:
                return _clipboard_fail(
                    f"Failed to execute sips for lossless TIFF->PNG conversion: {exc}",
                    origin="clipboard-tiff",
                )
            if conv.returncode != 0 or not staged_png.is_file() or staged_png.stat().st_size == 0:
                err_text = (conv.stderr or b"").decode("utf-8", errors="replace").strip()
                return _clipboard_fail(
                    f"sips TIFF->PNG conversion failed (rc={conv.returncode}): {err_text}",
                    origin="clipboard-tiff",
                )

            saved_info = inspect_image_header(staged_png)
            try:
                os.replace(staged_png, out)
            except OSError as exc:
                return _clipboard_fail(
                    f"Failed to save converted PNG atomically to {out}: {exc}",
                    origin="clipboard-tiff",
                )

            saved_base = saved_info.to_dict()
            saved_base["path"] = str(out)
            saved_base["source_format"] = "TIFF"
            saved_base["source_sha256"] = tiff_gate.base.sha256

            merged_gate = dict(source_gate)
            merged_gate["base"] = saved_base
            merged_gate["source_format"] = "TIFF"

            return {
                "ok": True,
                "exit_code": EXIT_OK,
                "origin": "clipboard-tiff",
                "saved_path": str(out),
                "saved_sha256": saved_info.sha256,
                "source_file": None,
                "error": None,
                "converted_from_tiff": True,
                "gate": merged_gate,
                "source_gate": source_gate,
            }

        if kind == "jpeg":
            if not payload.get("written") or not staged_raw.is_file() or staged_raw.stat().st_size == 0:
                return _clipboard_fail(
                    "Failed to write public.jpeg clipboard payload to staging file",
                    origin="clipboard-jpeg",
                )
            return _gate_and_commit_staged_file(
                staged_raw,
                out,
                origin="clipboard-jpeg",
                allow_lossy=allow_lossy,
            )

        return _clipboard_fail("Clipboard does not contain an image or local image file")


def _parse_uri_list(raw: bytes) -> list[str]:
    text = raw.decode("utf-8", errors="replace")
    paths: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parsed = urlparse(stripped)
        if parsed.scheme.lower() == "file" and parsed.netloc in ("", "localhost"):
            local_path = unquote(parsed.path)
            if local_path:
                paths.append(local_path)
    return paths


def _extract_clipboard_linux(
    out: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    which_fn: Callable[[str], str | None],
    *,
    allow_lossy: bool = False,
) -> dict[str, Any]:
    wl_paste = which_fn("wl-paste")
    xclip = which_fn("xclip")
    has_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    has_x11 = bool(os.environ.get("DISPLAY"))

    tool_kind: str | None = None
    tool_bin: str | None = None
    if has_wayland and wl_paste:
        tool_kind, tool_bin = "wl-paste", wl_paste
    elif has_x11 and xclip:
        tool_kind, tool_bin = "xclip", xclip
    elif wl_paste:
        tool_kind, tool_bin = "wl-paste", wl_paste
    elif xclip:
        tool_kind, tool_bin = "xclip", xclip

    if tool_kind is None or tool_bin is None:
        return _clipboard_fail(
            "No Linux clipboard utility found (install wl-clipboard for Wayland or xclip for X11)"
        )

    def run_cmd(cmd: list[str]) -> tuple[subprocess.CompletedProcess[bytes] | None, str | None]:
        try:
            proc = run(
                cmd,
                capture_output=True,
                timeout=_CLIPBOARD_TIMEOUT_SECONDS,
                check=False,
            )
            return proc, None
        except subprocess.TimeoutExpired:
            return None, f"Timed out running {tool_kind} after {_CLIPBOARD_TIMEOUT_SECONDS}s"
        except OSError as exc:
            return None, f"Failed to execute {tool_kind}: {exc}"

    list_cmd = (
        [tool_bin, "--list-types"]
        if tool_kind == "wl-paste"
        else [tool_bin, "-selection", "clipboard", "-t", "TARGETS", "-o"]
    )
    list_proc, err = run_cmd(list_cmd)
    if err is not None:
        return _clipboard_fail(err)
    assert list_proc is not None
    if list_proc.returncode != 0:
        stderr_text = (list_proc.stderr or b"").decode("utf-8", errors="replace").strip()
        return _clipboard_fail(
            f"Failed to list Linux clipboard MIME types via {tool_kind}: {stderr_text or f'rc={list_proc.returncode}'}"
        )

    mime_types = [
        line.strip()
        for line in (list_proc.stdout or b"").decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    mime_set = set(mime_types)

    def fetch_mime(mime: str) -> tuple[bytes | None, str | None]:
        cmd = (
            [tool_bin, "--type", mime]
            if tool_kind == "wl-paste"
            else [tool_bin, "-selection", "clipboard", "-t", mime, "-o"]
        )
        proc, run_err = run_cmd(cmd)
        if run_err is not None:
            return None, run_err
        assert proc is not None
        if proc.returncode != 0:
            stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            return None, f"{tool_kind} failed reading {mime}: {stderr_text or f'rc={proc.returncode}'}"
        return proc.stdout or b"", None

    # Priority 1: local file:// URIs via text/uri-list.
    if "text/uri-list" in mime_set:
        uri_raw, uri_err = fetch_mime("text/uri-list")
        if uri_err is not None:
            return _clipboard_fail(uri_err)
        assert uri_raw is not None
        file_paths = _parse_uri_list(uri_raw)
        if file_paths:
            return _copy_clipboard_file_candidates(
                file_paths,
                out,
                allow_lossy=allow_lossy,
            )

    # Priority 2: raw lossless image/png.
    if "image/png" in mime_set:
        png_raw, png_err = fetch_mime("image/png")
        if png_err is not None:
            return _clipboard_fail(png_err)
        if not png_raw:
            return _clipboard_fail("Clipboard image/png payload was empty")
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".aipane_clip_", dir=str(out.parent)) as stage_dir:
            staged_png = Path(stage_dir) / "clipboard.png"
            staged_png.write_bytes(png_raw)
            return _gate_and_commit_staged_file(
                staged_png,
                out,
                origin="clipboard-png",
                allow_lossy=allow_lossy,
            )

    # Priority 3: raw image/jpeg (written to staging and gated honestly as clipboard-jpeg).
    if "image/jpeg" in mime_set:
        jpg_raw, jpg_err = fetch_mime("image/jpeg")
        if jpg_err is not None:
            return _clipboard_fail(jpg_err, origin="clipboard-jpeg")
        if not jpg_raw:
            return _clipboard_fail("Clipboard image/jpeg payload was empty", origin="clipboard-jpeg")
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".aipane_clip_", dir=str(out.parent)) as stage_dir:
            staged_jpg = Path(stage_dir) / "clipboard.jpg"
            staged_jpg.write_bytes(jpg_raw)
            return _gate_and_commit_staged_file(
                staged_jpg,
                out,
                origin="clipboard-jpeg",
                allow_lossy=allow_lossy,
            )

    return _clipboard_fail("Clipboard does not contain an image or local image file")


def extract_clipboard_image(
    out_path: str | Path,
    *,
    allow_lossy: bool = False,
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """
    Extract an image from the OS clipboard without lossy re-encoding.

    Stages writes into a sibling temp file, enforces the fidelity gate before moving
    into place atomically via os.replace, and never overwrites an existing out_path on failure.
    """
    plat = (platform_name or sys.platform).lower()
    run = runner or subprocess.run
    which_fn = which or shutil.which
    out = Path(out_path)

    if plat.startswith("darwin") or plat == "macos":
        return _extract_clipboard_macos(out, run, which_fn, allow_lossy=allow_lossy)
    if plat.startswith("linux"):
        return _extract_clipboard_linux(out, run, which_fn, allow_lossy=allow_lossy)
    return _clipboard_fail(f"Unsupported platform for clipboard image extraction: {plat}")


def _resolve_default_screenshot_dirs(
    platform_name: str,
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> list[Path]:
    if platform_name.startswith("darwin") or platform_name == "macos":
        try:
            proc = run(
                ["defaults", "read", "com.apple.screencapture", "location"],
                capture_output=True,
                text=True,
                timeout=_COMMAND_TIMEOUT_SECONDS,
                check=False,
            )
            if proc.returncode == 0:
                raw = (proc.stdout or "").strip()
                if raw:
                    candidate = Path(raw).expanduser()
                    if candidate.is_dir():
                        return [candidate]
        except (OSError, subprocess.TimeoutExpired):
            pass
        return [Path.home() / "Desktop"]

    if platform_name.startswith("linux"):
        base_pictures = Path.home() / "Pictures"
        try:
            proc = run(
                ["xdg-user-dir", "PICTURES"],
                capture_output=True,
                text=True,
                timeout=_COMMAND_TIMEOUT_SECONDS,
                check=False,
            )
            if proc.returncode == 0:
                raw = (proc.stdout or "").strip()
                if raw:
                    resolved = Path(raw).expanduser()
                    if resolved.is_dir():
                        base_pictures = resolved
        except (OSError, subprocess.TimeoutExpired):
            pass

        dirs: list[Path] = []
        seen_dirs: set[Path] = set()
        candidates = [base_pictures / sub for sub in _LINUX_SCREENSHOT_SUBDIRS] + [base_pictures]
        for candidate in candidates:
            if candidate.is_dir():
                try:
                    resolved_dir = candidate.resolve()
                except OSError:
                    resolved_dir = candidate
                if resolved_dir not in seen_dirs:
                    seen_dirs.add(resolved_dir)
                    dirs.append(candidate)
        return dirs if dirs else [base_pictures]

    for fallback in (
        Path.home() / "Pictures" / "Screenshots",
        Path.home() / "Pictures",
        Path.home() / "Desktop",
    ):
        if fallback.is_dir():
            return [fallback]
    return [Path.home() / "Desktop"]


def list_recent_screenshots(
    *,
    directory: str | Path | None = None,
    limit: int = 10,
    minutes: int | None = None,
    platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """
    List recent screenshot image candidates sorted by mtime descending.

    Returns dict with keys:
      ok: bool, directory: str, candidates: list[dict[str, Any]], error: str | None
    """
    plat = (platform_name or sys.platform).lower()
    run = runner or subprocess.run

    if directory is not None:
        target_dirs = [Path(directory).expanduser()]
    else:
        target_dirs = _resolve_default_screenshot_dirs(plat, run)

    existing_dirs = [d for d in target_dirs if d.exists() and d.is_dir()]
    primary_dir_str = str(existing_dirs[0] if existing_dirs else target_dirs[0])

    if not existing_dirs:
        return {
            "ok": False,
            "directory": primary_dir_str,
            "candidates": [],
            "error": f"Screenshot directory does not exist: {primary_dir_str}",
        }

    cutoff_ts: float | None = None
    if minutes is not None:
        cutoff_ts = time.time() - max(0.0, float(minutes)) * 60.0

    entries: list[tuple[float, Path]] = []
    seen_files: set[Path] = set()
    scan_errors: list[str] = []
    for scan_dir in existing_dirs:
        try:
            for child in scan_dir.iterdir():
                if child.name.startswith("."):
                    continue
                if child.suffix.lower() not in _IMAGE_EXTENSIONS:
                    continue
                try:
                    st = child.stat()
                except OSError:
                    continue
                if not child.is_file():
                    continue
                if cutoff_ts is not None and st.st_mtime < cutoff_ts:
                    continue
                try:
                    resolved_file = child.resolve()
                except OSError:
                    resolved_file = child
                if resolved_file in seen_files:
                    continue
                seen_files.add(resolved_file)
                entries.append((st.st_mtime, child))
        except OSError as exc:
            scan_errors.append(f"Failed to scan screenshot directory {scan_dir}: {exc}")

    if scan_errors and not entries and len(scan_errors) == len(existing_dirs):
        return {
            "ok": False,
            "directory": primary_dir_str,
            "candidates": [],
            "error": "; ".join(scan_errors),
        }

    entries.sort(key=lambda item: (-item[0], item[1].name, str(item[1])))

    max_items = max(0, int(limit))
    candidates: list[dict[str, Any]] = []
    for mtime, file_path in entries:
        if len(candidates) >= max_items:
            break
        info = inspect_image_header(file_path)
        if info.format == "UNKNOWN":
            continue
        mtime_iso = (
            datetime.fromtimestamp(mtime, tz=timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        candidates.append(
            {
                "path": str(file_path),
                "width": info.width,
                "height": info.height,
                "format": info.format,
                "size_bytes": info.size_bytes,
                "mtime_iso": mtime_iso,
                "is_lossy": info.is_lossy,
                "bit_depth": info.bit_depth,
                "color_type": info.color_type,
                "sha256": info.sha256,
            }
        )

    return {
        "ok": True,
        "directory": primary_dir_str,
        "directories": [str(d) for d in existing_dirs],
        "candidates": candidates,
        "error": None,
    }

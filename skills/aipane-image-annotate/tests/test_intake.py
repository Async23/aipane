#!/usr/bin/env python3
"""Pure-stdlib offline unit tests for scripts/intake.py."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import zlib

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import intake  # noqa: E402


# ---------------------------------------------------------------------------
# Pure-stdlib synthetic binary image fixture builders
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def build_tiff_bytes(
    *,
    width: int = 100,
    height: int = 80,
    endian: str = "<",
    bits_per_sample: tuple[int, ...] = (8, 8, 8),
    photometric: int = 2,
    samples_per_pixel: int | None = None,
    orientation: int | None = 1,
    dpi: tuple[int, int] | None = None,
    res_unit: int = 2,
    compression: int = 1,
    multipage: bool = False,
    strip_payload: bytes | None = None,
    strip_payloads: list[bytes] | None = None,
    tile_payload: bytes | None = None,
    tile_payloads: list[bytes] | None = None,
    multi_strip_offsets: bool = False,
    new_subfile_type: int | None = None,
    has_subifds: bool = False,
    subifd_type: int = 4,
    xmp_bytes: bytes | None = None,
    xmp_field_type: int = 1,
    dng_version: bytes | None = None,
) -> bytes:
    byte_order = b"II" if endian == "<" else b"MM"
    if samples_per_pixel is None:
        samples_per_pixel = len(bits_per_sample)

    # Entries list of (tag, field_type, count, raw_value_bytes)
    entries: list[tuple[int, int, int, bytes]] = []
    if new_subfile_type is not None:
        entries.append((254, 4, 1, struct.pack(endian + "I", new_subfile_type)))
    entries.append((256, 4, 1, struct.pack(endian + "I", width)))
    entries.append((257, 4, 1, struct.pack(endian + "I", height)))
    entries.append(
        (
            258,
            3,
            len(bits_per_sample),
            b"".join(struct.pack(endian + "H", b) for b in bits_per_sample),
        )
    )
    entries.append((259, 3, 1, struct.pack(endian + "H", compression)))
    entries.append((262, 3, 1, struct.pack(endian + "H", photometric)))
    if orientation is not None:
        entries.append((274, 3, 1, struct.pack(endian + "H", orientation)))
    entries.append((277, 3, 1, struct.pack(endian + "H", samples_per_pixel)))
    if dpi is not None:
        entries.append((282, 5, 1, struct.pack(endian + "II", dpi[0], 1)))
        entries.append((283, 5, 1, struct.pack(endian + "II", dpi[1], 1)))
        entries.append((296, 3, 1, struct.pack(endian + "H", res_unit)))
    if has_subifds:
        entries.append((330, subifd_type, 1, struct.pack(endian + "I", 0)))
    if xmp_bytes is not None:
        entries.append((700, xmp_field_type, len(xmp_bytes), xmp_bytes))
    if dng_version is not None:
        entries.append((50706, 1, len(dng_version), dng_version))

    # Placeholder entries for StripOffsets (273) or TileOffsets (324) whose actual offsets
    # are resolved once the IFD + overflow length is known.
    offset_tag: int | None = None
    chunks: list[bytes] = []
    if strip_payloads is not None:
        offset_tag = 273
        chunks = list(strip_payloads)
    elif strip_payload is not None:
        offset_tag = 273
        chunks = [strip_payload, strip_payload] if multi_strip_offsets else [strip_payload]
    elif tile_payloads is not None:
        offset_tag = 324
        chunks = list(tile_payloads)
    elif tile_payload is not None:
        offset_tag = 324
        chunks = [tile_payload, tile_payload] if multi_strip_offsets else [tile_payload]

    if offset_tag is not None and chunks:
        entries.append((offset_tag, 4, len(chunks), b"\x00" * (4 * len(chunks))))

    entries.sort(key=lambda item: item[0])
    ifd_offset = 8
    header = byte_order + struct.pack(endian + "HI", 42, ifd_offset)
    ifd_header = struct.pack(endian + "H", len(entries))
    overflow_start = ifd_offset + 2 + len(entries) * 12 + 4

    # First pass to measure overflow bytes.
    overflow_len = 0
    for _, _, _, raw_val in entries:
        if len(raw_val) > 4:
            overflow_len += len(raw_val)
    payload_offset = overflow_start + overflow_len

    # Fill actual payload offsets for StripOffsets / TileOffsets (and SubIFDs placeholder).
    data_blob = b"".join(chunks)
    if offset_tag is not None and chunks:
        chunk_offsets: list[int] = []
        cursor = payload_offset
        for ch in chunks:
            chunk_offsets.append(cursor)
            cursor += len(ch)
        updated: list[tuple[int, int, int, bytes]] = []
        for tag, ftype, count, raw_val in entries:
            if tag == offset_tag:
                raw_val = b"".join(struct.pack(endian + "I", off) for off in chunk_offsets)
            updated.append((tag, ftype, count, raw_val))
        entries = updated

    if has_subifds:
        subifd_offset = payload_offset + len(data_blob)
        entries = [
            (tag, ftype, count, struct.pack(endian + "I", subifd_offset) if tag == 330 else raw_val)
            for tag, ftype, count, raw_val in entries
        ]
        data_blob += struct.pack(endian + "HI", 0, 0)

    overflow = bytearray()
    entry_blobs = bytearray()
    for tag, ftype, count, raw_val in entries:
        if len(raw_val) <= 4:
            padded = raw_val + b"\x00" * (4 - len(raw_val))
            entry_blobs += struct.pack(endian + "HHI", tag, ftype, count) + padded
        else:
            offset = overflow_start + len(overflow)
            overflow += raw_val
            entry_blobs += struct.pack(endian + "HHII", tag, ftype, count, offset)

    if multipage:
        ifd1_offset = payload_offset + len(data_blob)
        next_ifd = struct.pack(endian + "I", ifd1_offset)
        ifd1 = struct.pack(endian + "HI", 0, 0)
        return header + ifd_header + bytes(entry_blobs) + next_ifd + bytes(overflow) + data_blob + ifd1

    next_ifd = struct.pack(endian + "I", 0)
    return header + ifd_header + bytes(entry_blobs) + next_ifd + bytes(overflow) + data_blob


def build_mpf_app2_segment(num_images: int, endian: str = "<") -> bytes:
    byte_order = b"II" if endian == "<" else b"MM"
    mpf_hdr = byte_order + struct.pack(endian + "HI", 42, 8)
    entries = (
        struct.pack(endian + "HHI", 0xB000, 7, 4)
        + b"0100"
        + struct.pack(endian + "HHII", 0xB001, 4, 1, num_images)
    )
    mpf_body = b"MPF\x00" + mpf_hdr + struct.pack(endian + "H", 2) + entries + struct.pack(endian + "I", 0)
    return b"\xff\xe2" + struct.pack(">H", len(mpf_body) + 2) + mpf_body


def build_exif_orientation_tiff(
    orientation: int,
    endian: str = "<",
    *,
    with_ifd1_thumbnail: bool = False,
) -> bytes:
    byte_order = b"II" if endian == "<" else b"MM"
    header = byte_order + struct.pack(endian + "HI", 42, 8)
    count = struct.pack(endian + "H", 1)
    val = struct.pack(endian + "H", orientation) + b"\x00\x00"
    entry = struct.pack(endian + "HHI", 274, 3, 1) + val
    if with_ifd1_thumbnail:
        # IFD1 starts immediately at offset 8 + 2 + 12 + 4 = 26
        next_ifd = struct.pack(endian + "I", 26)
        ifd1 = struct.pack(endian + "HI", 0, 0)
        return header + count + entry + next_ifd + ifd1
    next_ifd = struct.pack(endian + "I", 0)
    return header + count + entry + next_ifd


def build_png_bytes(
    *,
    width: int = 320,
    height: int = 200,
    bit_depth: int = 8,
    color_type: int = 6,
    phys_ppm: tuple[int, int, int] | None = None,
    actl_frames: int | None = None,
    include_fctl_before_idat: bool = False,
    exif_orientation: int | None = None,
    exif_after_idat: bool = False,
    exif_with_prefix: bool = False,
    extra_chunks: list[tuple[bytes, bytes]] | None = None,
) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    chunks = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr_data)]
    if phys_ppm is not None:
        chunks.append(_png_chunk(b"pHYs", struct.pack(">IIB", *phys_ppm)))
    if actl_frames is not None:
        chunks.append(_png_chunk(b"acTL", struct.pack(">II", actl_frames, 0)))
    if include_fctl_before_idat:
        fctl_data = struct.pack(">IIIIIHHBB", 0, width, height, 0, 0, 1, 30, 0, 0)
        chunks.append(_png_chunk(b"fcTL", fctl_data))

    exif_chunk: bytes | None = None
    if exif_orientation is not None:
        tiff_blob = build_exif_orientation_tiff(exif_orientation, endian="<")
        if exif_with_prefix:
            tiff_blob = b"Exif\x00\x00" + tiff_blob
        exif_chunk = _png_chunk(b"eXIf", tiff_blob)

    if exif_chunk is not None and not exif_after_idat:
        chunks.append(exif_chunk)
    if extra_chunks:
        for ctype, cdata in extra_chunks:
            chunks.append(_png_chunk(ctype, cdata))

    chunks.append(_png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")))
    if exif_chunk is not None and exif_after_idat:
        chunks.append(exif_chunk)
    chunks.append(_png_chunk(b"IEND", b""))
    return b"".join(chunks)


def build_raw_exif_profile_text(tiff_bytes: bytes, *, with_exif_header: bool = True) -> str:
    blob = (b"Exif\x00\x00" + tiff_bytes) if with_exif_header else tiff_bytes
    hex_str = blob.hex()
    wrapped = "\n".join(hex_str[i : i + 72] for i in range(0, len(hex_str), 72))
    return f"\nexif\n{len(blob):8d}\n{wrapped}\n"


def build_jpeg_bytes(
    *,
    width: int = 800,
    height: int = 600,
    sof_marker: int = 0xC0,
    quality: int | None = 85,
    subsampling: str = "4:2:0",
    exif_orientation: int | None = None,
    exif_endian: str = "<",
    jfif_dpi: tuple[int, int] | None = None,
) -> bytes:
    parts = [b"\xff\xd8"]

    if jfif_dpi is not None:
        app0 = b"JFIF\x00" + struct.pack(">BBBHHBB", 1, 1, 1, jfif_dpi[0], jfif_dpi[1], 0, 0)
        parts.append(b"\xff\xe0" + struct.pack(">H", len(app0) + 2) + app0)

    if exif_orientation is not None:
        app1 = b"Exif\x00\x00" + build_exif_orientation_tiff(exif_orientation, endian=exif_endian)
        parts.append(b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1)

    if quality is not None:
        table = intake._build_ijg_luma_table(quality, max_val=255)
        dqt_payload = bytes([0]) + bytes(table)
        parts.append(b"\xff\xdb" + struct.pack(">H", len(dqt_payload) + 2) + dqt_payload)

    if subsampling == "4:2:0":
        comps = [(1, 0x22, 0), (2, 0x11, 1), (3, 0x11, 1)]
    elif subsampling == "4:2:2":
        comps = [(1, 0x21, 0), (2, 0x11, 1), (3, 0x11, 1)]
    elif subsampling == "4:4:4":
        comps = [(1, 0x11, 0), (2, 0x11, 1), (3, 0x11, 1)]
    elif subsampling == "grayscale":
        comps = [(1, 0x11, 0)]
    elif subsampling == "cmyk":
        comps = [(1, 0x11, 0), (2, 0x11, 0), (3, 0x11, 0), (4, 0x11, 0)]
    else:
        comps = [(1, 0x12, 0), (2, 0x11, 1), (3, 0x11, 1)]

    sof_payload = bytearray(struct.pack(">BHHB", 8, height, width, len(comps)))
    for cid, hv, qid in comps:
        sof_payload += bytes([cid, hv, qid])
    parts.append(bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_payload) + 2) + bytes(sof_payload))

    # Minimal SOS + EOI
    sos_payload = b"\x01\x01\x00\x00\x3f\x00"
    parts.append(b"\xff\xda" + struct.pack(">H", len(sos_payload) + 2) + sos_payload)
    parts.append(b"\x00\xff\xd9")
    return b"".join(parts)


def _riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if (len(payload) & 1) else b""
    return fourcc + struct.pack("<I", len(payload)) + payload + pad


def build_webp_vp8_bytes(width: int = 640, height: int = 480) -> bytes:
    # 3-byte frame tag (keyframe bit0=0), 3-byte start code 9d 01 2a, 2B w, 2B h
    vp8_payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width & 0x3FFF, height & 0x3FFF)
    body = b"WEBP" + _riff_chunk(b"VP8 ", vp8_payload)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def build_webp_vp8l_bytes(width: int = 640, height: int = 480, *, has_alpha: bool = True) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14) | ((1 if has_alpha else 0) << 28)
    vp8l_payload = b"\x2f" + struct.pack("<I", bits) + b"\x00\x00\x00"
    body = b"WEBP" + _riff_chunk(b"VP8L", vp8l_payload)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def build_webp_vp8x_bytes(
    width: int = 1024,
    height: int = 768,
    *,
    animated: bool = False,
    has_alpha: bool = True,
    inner_codec: bytes = b"VP8L",
    exif_orientation: int | None = None,
) -> bytes:
    flags = 0
    if animated:
        flags |= 0x02
    if exif_orientation is not None:
        flags |= 0x08
    if has_alpha:
        flags |= 0x10
    vp8x_payload = (
        bytes([flags, 0, 0, 0])
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunks = [_riff_chunk(b"VP8X", vp8x_payload)]
    if animated:
        chunks.append(_riff_chunk(b"ANIM", b"\x00\x00\x00\x00\x00\x00"))
    if inner_codec == b"VP8 ":
        chunks.append(_riff_chunk(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)))
    elif inner_codec == b"VP8L":
        bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
        chunks.append(_riff_chunk(b"VP8L", b"\x2f" + struct.pack("<I", bits)))
    if exif_orientation is not None:
        chunks.append(_riff_chunk(b"EXIF", build_exif_orientation_tiff(exif_orientation)))
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def build_gif_bytes(width: int = 120, height: int = 90, *, frames: int = 1) -> bytes:
    out = bytearray(b"GIF89a")
    out += struct.pack("<HHBBB", width, height, 0x00, 0, 0)
    for _ in range(frames):
        # Image descriptor (0x2C) + 9B geometry + 1B LZW min code size + 1B sub-block (size 1) + 0x00 terminator
        out += b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0x00)
        out += b"\x02\x01\x00\x00"
    out += b"\x3b"
    return bytes(out)


def build_bmp_bytes(
    width: int = 200,
    height: int = 150,
    *,
    bpp: int = 24,
    top_down: bool = False,
    ppm: int = 3780,
) -> bytes:
    signed_h = -height if top_down else height
    file_header = struct.pack("<2sIHHI", b"BM", 54, 0, 0, 54)
    dib_header = struct.pack("<IiiHHIIiiII", 40, width, signed_h, 1, bpp, 0, 0, ppm, ppm, 0, 0)
    return file_header + dib_header


def _iso_box(btype: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), btype) + body


def build_heif_bytes(
    *,
    major_brand: bytes = b"heic",
    compat_brands: tuple[bytes, ...] = (b"mif1", b"heic"),
    ispe_size: tuple[int, int] | None = None,
) -> bytes:
    ftyp_body = major_brand + struct.pack(">I", 0) + b"".join(compat_brands)
    ftyp = _iso_box(b"ftyp", ftyp_body)
    if ispe_size is None:
        return ftyp
    return build_grid_heif_bytes(
        major_brand=major_brand,
        compat_brands=compat_brands,
        ipco_boxes=[(b"ispe", struct.pack(">III", 0, ispe_size[0], ispe_size[1]))],
        primary_item_id=1,
        ipma_entries=[(1, [1])],
    )


def build_grid_heif_bytes(
    *,
    major_brand: bytes = b"heic",
    compat_brands: tuple[bytes, ...] = (b"mif1", b"heic"),
    ipco_boxes: list[tuple[bytes, bytes]],
    primary_item_id: int | None = 37,
    ipma_entries: list[tuple[int, list[int]]] | None = None,
    pitm_version: int = 0,
    ipma_version: int = 0,
    ipma_flags: int = 0,
    meta_after_mdat: bool = False,
) -> bytes:
    ftyp_body = major_brand + struct.pack(">I", 0) + b"".join(compat_brands)
    ftyp = _iso_box(b"ftyp", ftyp_body)

    meta_children: list[bytes] = []
    if primary_item_id is not None:
        if pitm_version == 0:
            pitm_body = struct.pack(">BBBBH", 0, 0, 0, 0, primary_item_id)
        else:
            pitm_body = struct.pack(">BBBBI", pitm_version, 0, 0, 0, primary_item_id)
        meta_children.append(_iso_box(b"pitm", pitm_body))

    ipco = _iso_box(b"ipco", b"".join(_iso_box(bt, bd) for bt, bd in ipco_boxes))
    iprp_children = [ipco]

    if ipma_entries is not None:
        ipma_body = bytearray(
            bytes([ipma_version])
            + ipma_flags.to_bytes(3, "big")
            + struct.pack(">I", len(ipma_entries))
        )
        for item_id, prop_indices in ipma_entries:
            if ipma_version < 1:
                ipma_body += struct.pack(">H", item_id)
            else:
                ipma_body += struct.pack(">I", item_id)
            ipma_body.append(len(prop_indices))
            for pidx in prop_indices:
                if ipma_flags & 1:
                    ipma_body += struct.pack(">H", 0x8000 | (pidx & 0x7FFF))
                else:
                    ipma_body.append(0x80 | (pidx & 0x7F))
        iprp_children.append(_iso_box(b"ipma", bytes(ipma_body)))

    meta_children.append(_iso_box(b"iprp", b"".join(iprp_children)))
    meta = _iso_box(b"meta", b"\x00\x00\x00\x00" + b"".join(meta_children))
    if meta_after_mdat:
        mdat = _iso_box(b"mdat", b"\x00" * 64)
        return ftyp + mdat + meta
    return ftyp + meta


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestInspectImageHeader(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, data: bytes) -> Path:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_pure_stdlib_no_pil_import(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; "
                    f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
                    "import intake; "
                    "assert 'PIL' not in sys.modules, 'PIL imported by intake'"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_png_ihdr_phys_and_sha256(self) -> None:
        # 5669 pixels/meter ~= 143.99 DPI (Retina 2x)
        raw = build_png_bytes(width=1920, height=1080, bit_depth=8, color_type=6, phys_ppm=(5669, 5669, 1))
        path = self._write("clean.png", raw)
        info = intake.inspect_image_header(path)

        self.assertTrue(info.exists)
        self.assertEqual(info.size_bytes, len(raw))
        self.assertEqual(info.sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual(info.format, "PNG")
        self.assertEqual((info.width, info.height), (1920, 1080))
        self.assertEqual(info.bit_depth, 8)
        self.assertEqual(info.color_type, "RGBA")
        self.assertFalse(info.is_lossy)
        self.assertFalse(info.is_animated)
        self.assertIsNotNone(info.dpi)
        assert info.dpi is not None
        self.assertAlmostEqual(info.dpi[0], 143.99, places=2)
        self.assertAlmostEqual(info.dpi[1], 143.99, places=2)
        self.assertIsNone(info.exif_orientation)
        self.assertIsNone(info.parse_error)

        # Ensure to_dict is JSON-clean.
        roundtrip = json.loads(json.dumps(info.to_dict()))
        self.assertEqual(roundtrip["format"], "PNG")
        self.assertEqual(roundtrip["dpi"], [143.99, 143.99])

    def test_png_16bit_apng_and_exif(self) -> None:
        p16 = self._write("deep.png", build_png_bytes(width=64, height=64, bit_depth=16, color_type=2))
        info16 = intake.inspect_image_header(p16)
        self.assertEqual(info16.bit_depth, 16)
        self.assertEqual(info16.color_type, "RGB")

        apng = self._write("anim.png", build_png_bytes(width=64, height=64, actl_frames=3, include_fctl_before_idat=True))
        info_apng = intake.inspect_image_header(apng)
        self.assertTrue(info_apng.is_animated)

        # BUG-5: acTL(1) WITH fcTL before IDAT is a genuine single-frame APNG (not animated).
        static_actl = self._write(
            "static_actl.png",
            build_png_bytes(width=64, height=64, actl_frames=1, include_fctl_before_idat=True),
        )
        self.assertFalse(intake.inspect_image_header(static_actl).is_animated)

        # BUG-5: acTL(1) WITHOUT fcTL before IDAT has an independent cover + 1 frame (>=2 frames -> animated).
        cover_apng = self._write(
            "cover_apng.png",
            build_png_bytes(width=64, height=64, actl_frames=1, include_fctl_before_idat=False),
        )
        self.assertTrue(intake.inspect_image_header(cover_apng).is_animated)
        cover_gate = intake.evaluate_fidelity_gate(cover_apng, origin="screenshot", allow_lossy=True)
        self.assertFalse(cover_gate.ok)
        self.assertEqual(cover_gate.exit_code, intake.EXIT_GATE_REJECTED)

        exif_after = self._write(
            "rotated.png",
            build_png_bytes(width=100, height=50, exif_orientation=6, exif_after_idat=True),
        )
        self.assertEqual(intake.inspect_image_header(exif_after).exif_orientation, 6)

        exif_prefixed = self._write(
            "rotated_prefixed.png",
            build_png_bytes(width=100, height=50, exif_orientation=8, exif_with_prefix=True),
        )
        self.assertEqual(intake.inspect_image_header(exif_prefixed).exif_orientation, 8)

    def test_png_xmp_and_raw_exif_orientation_carriers(self) -> None:
        # BUG-4: iTXt uncompressed Adobe XMP attribute form
        xmp_attr = (
            '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6"/>'
            "</rdf:RDF></x:xmpmeta>"
            '<?xpacket end="w"?>'
        )
        itxt_uncomp = b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + xmp_attr.encode("utf-8")
        p_itxt = self._write("xmp_itxt.png", build_png_bytes(extra_chunks=[(b"iTXt", itxt_uncomp)]))
        self.assertEqual(intake.inspect_image_header(p_itxt).exif_orientation, 6)
        gate_itxt = intake.evaluate_fidelity_gate(p_itxt, origin="screenshot", allow_lossy=True)
        self.assertFalse(gate_itxt.ok)
        self.assertEqual(gate_itxt.exit_code, intake.EXIT_GATE_REJECTED)

        # BUG-4: iTXt compressed Adobe XMP element form with custom namespace prefix
        xmp_elem = (
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:t="http://ns.adobe.com/tiff/1.0/">'
            "<t:Orientation>3</t:Orientation>"
            "</rdf:Description></rdf:RDF></x:xmpmeta>"
        )
        itxt_comp = b"XML:com.adobe.xmp\x00\x01\x00\x00\x00" + zlib.compress(xmp_elem.encode("utf-8"))
        p_itxt_c = self._write("xmp_itxt_z.png", build_png_bytes(extra_chunks=[(b"iTXt", itxt_comp)]))
        self.assertEqual(intake.inspect_image_header(p_itxt_c).exif_orientation, 3)

        # BUG-4: tEXt Adobe XMP fragment without xmlns declaration (regex fallback)
        text_xmp = b"XML:com.adobe.xmp\x00<rdf:Description tiff:Orientation='8'/>"
        p_text_xmp = self._write("xmp_text.png", build_png_bytes(extra_chunks=[(b"tEXt", text_xmp)]))
        self.assertEqual(intake.inspect_image_header(p_text_xmp).exif_orientation, 8)

        # BUG-4: zTXt ImageMagick Raw profile type exif
        raw_profile = build_raw_exif_profile_text(build_exif_orientation_tiff(6, endian=">"))
        ztxt_raw = b"Raw profile type exif\x00\x00" + zlib.compress(raw_profile.encode("latin-1"))
        p_ztxt = self._write("raw_exif_ztxt.png", build_png_bytes(extra_chunks=[(b"zTXt", ztxt_raw)]))
        self.assertEqual(intake.inspect_image_header(p_ztxt).exif_orientation, 6)
        gate_ztxt = intake.evaluate_fidelity_gate(p_ztxt, origin="screenshot", allow_lossy=True)
        self.assertFalse(gate_ztxt.ok)
        self.assertEqual(gate_ztxt.exit_code, intake.EXIT_GATE_REJECTED)

        # BUG-4: tEXt ImageMagick Raw profile type exif (without Exif\0\0 header)
        raw_profile_no_hdr = build_raw_exif_profile_text(
            build_exif_orientation_tiff(5, endian="<"), with_exif_header=False
        )
        text_raw = b"Raw profile type exif\x00" + raw_profile_no_hdr.encode("latin-1")
        p_text_raw = self._write("raw_exif_text.png", build_png_bytes(extra_chunks=[(b"tEXt", text_raw)]))
        self.assertEqual(intake.inspect_image_header(p_text_raw).exif_orientation, 5)

    def test_jpeg_sof0_420_q85_exif_orientation_and_dpi(self) -> None:
        raw = build_jpeg_bytes(
            width=2000,
            height=1250,
            sof_marker=0xC0,
            quality=85,
            subsampling="4:2:0",
            exif_orientation=6,
            exif_endian=">",
            jfif_dpi=(72, 72),
        )
        info = intake.inspect_image_header(self._write("pasted.jpg", raw))
        self.assertEqual(info.format, "JPEG")
        self.assertTrue(info.is_lossy)
        self.assertEqual((info.width, info.height), (2000, 1250))
        self.assertEqual(info.bit_depth, 8)
        self.assertEqual(info.color_type, "RGB")
        self.assertEqual(info.jpeg_subsampling, "4:2:0")
        self.assertEqual(info.jpeg_est_quality, 85)
        self.assertEqual(info.exif_orientation, 6)
        self.assertEqual(info.dpi, (72.0, 72.0))
        self.assertIsNone(info.parse_error)

    def test_jpeg_variants_subsampling_quality_and_cmyk(self) -> None:
        cases = [
            ("444.jpg", 0xC2, 95, "4:4:4", "RGB", "4:4:4"),
            ("422.jpg", 0xC1, 75, "4:2:2", "RGB", "4:2:2"),
            ("gray.jpg", 0xC0, 50, "grayscale", "L", "grayscale"),
            ("cmyk.jpg", 0xC0, 90, "cmyk", "CMYK", "other"),
        ]
        for fname, marker, q, subs, expected_ct, expected_subs in cases:
            with self.subTest(fname=fname):
                path = self._write(
                    fname,
                    build_jpeg_bytes(width=300, height=200, sof_marker=marker, quality=q, subsampling=subs),
                )
                info = intake.inspect_image_header(path)
                self.assertEqual(info.format, "JPEG")
                self.assertEqual(info.color_type, expected_ct)
                self.assertEqual(info.jpeg_subsampling, expected_subs)
                self.assertEqual(info.jpeg_est_quality, q)

    def test_jpeg_mpo_and_xmp_orientation(self) -> None:
        # BUG-7: Multi-picture MPO JPEG (APP2 MPF\x00, NumberOfImages > 1) -> is_animated=True (non-waivable).
        base_jpg = build_jpeg_bytes(width=800, height=600, quality=85, subsampling="4:2:0")
        for endian, label in (("<", "le"), (">", "be")):
            with self.subTest(endian=label):
                mpo_bytes = base_jpg[:2] + build_mpf_app2_segment(2, endian=endian) + base_jpg[2:]
                p_mpo = self._write(f"mpo_{label}.jpg", mpo_bytes)
                info = intake.inspect_image_header(p_mpo)
                self.assertEqual(info.format, "JPEG")
                self.assertTrue(info.is_animated)
                gate = intake.evaluate_fidelity_gate(p_mpo, origin="screenshot", allow_lossy=True)
                self.assertFalse(gate.ok)
                self.assertEqual(gate.exit_code, intake.EXIT_GATE_REJECTED)
                self.assertFalse(gate.waived)

        # Single-image MPF (NumberOfImages == 1) is NOT animated.
        mpo1_bytes = base_jpg[:2] + build_mpf_app2_segment(1, endian="<") + base_jpg[2:]
        p_mpo1 = self._write("mpo_single.jpg", mpo1_bytes)
        self.assertFalse(intake.inspect_image_header(p_mpo1).is_animated)

        # BUG-12: JPEG APP1 XMP orientation parsed when EXIF absent; EXIF wins when both present.
        xmp_xml = (
            b"http://ns.adobe.com/xap/1.0/\x00"
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6"/>'
            b"</rdf:RDF></x:xmpmeta>"
        )
        xmp_seg = b"\xff\xe1" + struct.pack(">H", len(xmp_xml) + 2) + xmp_xml
        p_xmp = self._write("jpeg_xmp_only.jpg", base_jpg[:2] + xmp_seg + base_jpg[2:])
        self.assertEqual(intake.inspect_image_header(p_xmp).exif_orientation, 6)
        gate_xmp = intake.evaluate_fidelity_gate(p_xmp, origin="screenshot", allow_lossy=True)
        self.assertFalse(gate_xmp.ok)
        self.assertEqual(gate_xmp.exit_code, intake.EXIT_GATE_REJECTED)

        # XMP placed BEFORE EXIF orientation=1 -> EXIF still takes precedence over XMP!
        jpg_with_exif1 = build_jpeg_bytes(width=800, height=600, quality=85, exif_orientation=1)
        p_both = self._write("jpeg_xmp_before_exif.jpg", jpg_with_exif1[:2] + xmp_seg + jpg_with_exif1[2:])
        self.assertEqual(intake.inspect_image_header(p_both).exif_orientation, 1)

    def test_webp_vp8_vp8l_and_vp8x(self) -> None:
        vp8_info = intake.inspect_image_header(self._write("lossy.webp", build_webp_vp8_bytes(800, 500)))
        self.assertEqual(vp8_info.format, "WEBP")
        self.assertEqual(vp8_info.webp_codec, "VP8 ")
        self.assertTrue(vp8_info.is_lossy)
        self.assertFalse(vp8_info.is_animated)
        self.assertEqual((vp8_info.width, vp8_info.height), (800, 500))

        vp8l_info = intake.inspect_image_header(
            self._write("lossless.webp", build_webp_vp8l_bytes(1024, 600, has_alpha=True))
        )
        self.assertEqual(vp8l_info.format, "WEBP")
        self.assertEqual(vp8l_info.webp_codec, "VP8L")
        self.assertFalse(vp8l_info.is_lossy)
        self.assertEqual(vp8l_info.color_type, "RGBA")
        self.assertEqual((vp8l_info.width, vp8l_info.height), (1024, 600))

        vp8x_lossy = intake.inspect_image_header(
            self._write(
                "vp8x_lossy.webp",
                build_webp_vp8x_bytes(900, 450, animated=False, inner_codec=b"VP8 ", exif_orientation=3),
            )
        )
        self.assertEqual(vp8x_lossy.webp_codec, "VP8X")
        self.assertTrue(vp8x_lossy.is_lossy)
        self.assertFalse(vp8x_lossy.is_animated)
        self.assertEqual(vp8x_lossy.exif_orientation, 3)
        self.assertEqual((vp8x_lossy.width, vp8x_lossy.height), (900, 450))

        vp8x_anim = intake.inspect_image_header(
            self._write(
                "vp8x_anim.webp",
                build_webp_vp8x_bytes(500, 300, animated=True, inner_codec=b"VP8L"),
            )
        )
        self.assertEqual(vp8x_anim.webp_codec, "VP8X")
        self.assertFalse(vp8x_anim.is_lossy)
        self.assertTrue(vp8x_anim.is_animated)

        # BUG-12: WebP VP8X XMP chunk orientation parsed (EXIF still takes precedence over XMP).
        xmp_payload = (
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/">'
            b"<tiff:Orientation>8</tiff:Orientation>"
            b"</rdf:Description></rdf:RDF></x:xmpmeta>"
        )
        vp8x_hdr = bytes([0x04, 0, 0, 0]) + (399).to_bytes(3, "little") + (299).to_bytes(3, "little")
        vp8l_bits = (399 & 0x3FFF) | ((299 & 0x3FFF) << 14)
        body_xmp = (
            b"WEBP"
            + _riff_chunk(b"VP8X", vp8x_hdr)
            + _riff_chunk(b"VP8L", b"\x2f" + struct.pack("<I", vp8l_bits))
            + _riff_chunk(b"XMP ", xmp_payload)
        )
        p_wxmp = self._write("webp_xmp.webp", b"RIFF" + struct.pack("<I", len(body_xmp)) + body_xmp)
        wxmp_info = intake.inspect_image_header(p_wxmp)
        self.assertEqual(wxmp_info.exif_orientation, 8)
        self.assertFalse(wxmp_info.is_lossy)
        gate_wxmp = intake.evaluate_fidelity_gate(p_wxmp, origin="screenshot", allow_lossy=True)
        self.assertFalse(gate_wxmp.ok)
        self.assertEqual(gate_wxmp.exit_code, intake.EXIT_GATE_REJECTED)

        # WebP with XMP (8) before EXIF (1) -> EXIF wins.
        body_both = (
            b"WEBP"
            + _riff_chunk(b"VP8X", bytes([0x0C, 0, 0, 0]) + (399).to_bytes(3, "little") + (299).to_bytes(3, "little"))
            + _riff_chunk(b"VP8L", b"\x2f" + struct.pack("<I", vp8l_bits))
            + _riff_chunk(b"XMP ", xmp_payload)
            + _riff_chunk(b"EXIF", build_exif_orientation_tiff(1))
        )
        p_wboth = self._write("webp_xmp_and_exif.webp", b"RIFF" + struct.pack("<I", len(body_both)) + body_both)
        self.assertEqual(intake.inspect_image_header(p_wboth).exif_orientation, 1)

    def test_tiff_le_and_be(self) -> None:
        le_info = intake.inspect_image_header(
            self._write(
                "le.tiff",
                build_tiff_bytes(width=400, height=300, endian="<", bits_per_sample=(8, 8, 8), photometric=2, orientation=1, dpi=(144, 144)),
            )
        )
        self.assertEqual(le_info.format, "TIFF")
        self.assertEqual((le_info.width, le_info.height), (400, 300))
        self.assertEqual(le_info.bit_depth, 8)
        self.assertEqual(le_info.color_type, "RGB")
        self.assertEqual(le_info.exif_orientation, 1)
        self.assertEqual(le_info.dpi, (144.0, 144.0))
        self.assertFalse(le_info.is_lossy)

        be_info = intake.inspect_image_header(
            self._write(
                "be.tiff",
                build_tiff_bytes(width=512, height=256, endian=">", bits_per_sample=(16, 16, 16, 16), photometric=5, orientation=6),
            )
        )
        self.assertEqual(be_info.format, "TIFF")
        self.assertEqual((be_info.width, be_info.height), (512, 256))
        self.assertEqual(be_info.bit_depth, 16)
        self.assertEqual(be_info.color_type, "CMYK")
        self.assertEqual(be_info.exif_orientation, 6)
        self.assertFalse(be_info.is_animated)

        # BUG-2 & BUG-5: multi-page TIFF (next_ifd_offset != 0) & JPEG-compressed TIFF (Compression=6/7)
        multi_info = intake.inspect_image_header(
            self._write("multi.tiff", build_tiff_bytes(width=400, height=300, multipage=True))
        )
        self.assertTrue(multi_info.is_animated)
        multi_gate = intake.evaluate_fidelity_gate(self.root / "multi.tiff", origin="screenshot", allow_lossy=True)
        self.assertFalse(multi_gate.ok)
        self.assertEqual(multi_gate.exit_code, intake.EXIT_GATE_REJECTED)

        for comp_code in (6, 7):
            with self.subTest(compression=comp_code):
                jtiff = self._write(
                    f"jpeg_comp_{comp_code}.tiff",
                    build_tiff_bytes(width=400, height=300, compression=comp_code),
                )
                jt_info = intake.inspect_image_header(jtiff)
                self.assertEqual(jt_info.format, "TIFF")
                self.assertTrue(jt_info.is_lossy)
                self.assertFalse(jt_info.is_animated)

        # JPEG with EXIF IFD1 thumbnail (non-zero next_ifd_offset in APP1) must NOT be marked animated.
        app1 = b"Exif\x00\x00" + build_exif_orientation_tiff(1, with_ifd1_thumbnail=True)
        jpg_thumb = (
            b"\xff\xd8"
            + b"\xff\xe1"
            + struct.pack(">H", len(app1) + 2)
            + app1
            + build_jpeg_bytes(width=400, height=300, quality=85)[2:]
        )
        jpg_thumb_info = intake.inspect_image_header(self._write("with_thumb.jpg", jpg_thumb))
        self.assertEqual(jpg_thumb_info.format, "JPEG")
        self.assertFalse(jpg_thumb_info.is_animated)
        self.assertEqual(jpg_thumb_info.exif_orientation, 1)

        # BUG-6: TIFF WebP compression (Tag 259 = 50001) distinguishes VP8L (lossless) vs VP8 (lossy),
        # across both single/multi StripOffsets (273) and TileOffsets (324), plus Photometric=8 -> LAB.
        webp_lossless_strip = build_webp_vp8l_bytes(64, 48)
        webp_lossy_strip = build_webp_vp8_bytes(64, 48)

        t_vp8l = self._write(
            "webp_vp8l_strip.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, strip_payload=webp_lossless_strip),
        )
        self.assertFalse(intake.inspect_image_header(t_vp8l).is_lossy)
        self.assertTrue(intake.evaluate_fidelity_gate(t_vp8l, origin="screenshot").ok)

        t_vp8_multi = self._write(
            "webp_vp8_multistrip.tiff",
            build_tiff_bytes(
                width=64,
                height=48,
                compression=50001,
                strip_payload=webp_lossy_strip,
                multi_strip_offsets=True,
            ),
        )
        self.assertTrue(intake.inspect_image_header(t_vp8_multi).is_lossy)
        self.assertFalse(intake.evaluate_fidelity_gate(t_vp8_multi, origin="screenshot").ok)
        self.assertTrue(intake.evaluate_fidelity_gate(t_vp8_multi, origin="screenshot", allow_lossy=True).ok)

        t_tile_vp8l = self._write(
            "webp_vp8l_tile.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, tile_payload=b"VP8L\x00\x00\x00\x00"),
        )
        self.assertFalse(intake.inspect_image_header(t_tile_vp8l).is_lossy)

        t_tile_vp8 = self._write(
            "webp_vp8_tile.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, tile_payload=b"VP8 \x00\x00\x00\x00"),
        )
        self.assertTrue(intake.inspect_image_header(t_tile_vp8).is_lossy)

        t_lab = self._write(
            "cielab.tiff",
            build_tiff_bytes(width=64, height=48, photometric=8, bits_per_sample=(8, 8, 8)),
        )
        self.assertEqual(intake.inspect_image_header(t_lab).color_type, "LAB")

    def test_tiff_xmp_tag700_dng_subifd_and_multistrip_webp(self) -> None:
        # Round 3 BUG-5: TIFF Tag 700 (XMLPacket / XMP) orientation parsed when Tag 274 absent,
        # including > 4KB padded XMP packets; native Tag 274 takes precedence when both present.
        xmp_packet = (
            b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>'
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6"/>'
            b"</rdf:RDF></x:xmpmeta>"
            + b" " * 5000
            + b'<?xpacket end="w"?>'
        )
        for ftype, suffix in ((1, "byte"), (7, "undef")):
            with self.subTest(xmp_field_type=suffix):
                p_xmp = self._write(
                    f"tiff_xmp_{suffix}.tiff",
                    build_tiff_bytes(
                        width=400,
                        height=300,
                        orientation=None,
                        xmp_bytes=xmp_packet,
                        xmp_field_type=ftype,
                    ),
                )
                info = intake.inspect_image_header(p_xmp)
                self.assertEqual(info.format, "TIFF")
                self.assertEqual(info.exif_orientation, 6)
                gate = intake.evaluate_fidelity_gate(p_xmp, origin="screenshot", allow_lossy=True)
                self.assertFalse(gate.ok)
                self.assertEqual(gate.exit_code, intake.EXIT_GATE_REJECTED)

        # Native Tag 274=1 overrides Tag 700 XMP=6.
        p_native = self._write(
            "tiff_tag274_wins.tiff",
            build_tiff_bytes(width=400, height=300, orientation=1, xmp_bytes=xmp_packet),
        )
        self.assertEqual(intake.inspect_image_header(p_native).exif_orientation, 1)
        self.assertTrue(intake.evaluate_fidelity_gate(p_native, origin="screenshot").ok)

        # Round 3 BUG-6: DNG (Tag 50706 DNGVersion) -> format="DNG", non-waivable hard reject exit 2.
        p_dng = self._write(
            "camera.dng",
            build_tiff_bytes(width=256, height=192, dng_version=b"\x01\x04\x00\x00"),
        )
        dng_info = intake.inspect_image_header(p_dng)
        self.assertEqual(dng_info.format, "DNG")
        dng_gate = intake.evaluate_fidelity_gate(p_dng, origin="screenshot", allow_lossy=True)
        self.assertFalse(dng_gate.ok)
        self.assertEqual(dng_gate.exit_code, intake.EXIT_GATE_REJECTED)
        self.assertFalse(dng_gate.waived)

        # Round 3 BUG-6: Reduced-resolution thumbnail IFD0 (NewSubfileType bit 0 = 1) + SubIFDs (Tag 330)
        # -> non-waivable hard reject exit 2 (tested with both LONG type 4 and IFD type 13).
        for sub_type in (4, 13):
            with self.subTest(subifd_type=sub_type):
                p_preview = self._write(
                    f"preview_subifd_{sub_type}.tiff",
                    build_tiff_bytes(
                        width=256,
                        height=192,
                        new_subfile_type=1,
                        has_subifds=True,
                        subifd_type=sub_type,
                    ),
                )
                prev_info = intake.inspect_image_header(p_preview)
                self.assertEqual(prev_info.format, "TIFF")
                self.assertTrue(prev_info.is_subifd_preview)
                prev_gate = intake.evaluate_fidelity_gate(p_preview, origin="screenshot", allow_lossy=True)
                self.assertFalse(prev_gate.ok)
                self.assertEqual(prev_gate.exit_code, intake.EXIT_GATE_REJECTED)
                self.assertFalse(prev_gate.waived)

        # Full-resolution IFD0 (NewSubfileType=0) with SubIFDs passes cleanly.
        p_full = self._write(
            "fullres_subifd.tiff",
            build_tiff_bytes(width=1200, height=800, new_subfile_type=0, has_subifds=True),
        )
        self.assertFalse(intake.inspect_image_header(p_full).is_subifd_preview)
        self.assertTrue(intake.evaluate_fidelity_gate(p_full, origin="screenshot").ok)

        # Round 3 BUG-10: Multi-strip & multi-tile WebP TIFF (Tag 259 = 50001) inspects ALL strips/tiles.
        vp8l_strip = build_webp_vp8l_bytes(64, 24)
        vp8_strip = build_webp_vp8_bytes(64, 24)

        p_all_vp8l = self._write(
            "webp_2strips_all_vp8l.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, strip_payloads=[vp8l_strip, vp8l_strip]),
        )
        all_vp8l_info = intake.inspect_image_header(p_all_vp8l)
        self.assertFalse(all_vp8l_info.is_lossy)
        self.assertEqual(all_vp8l_info.tiff_compression, 50001)
        self.assertTrue(intake.evaluate_fidelity_gate(p_all_vp8l, origin="screenshot").ok)

        # Strip 0 is VP8L, Strip 1 is VP8 -> MUST detect lossy!
        p_mixed_strips = self._write(
            "webp_2strips_mixed.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, strip_payloads=[vp8l_strip, vp8_strip]),
        )
        mixed_info = intake.inspect_image_header(p_mixed_strips)
        self.assertTrue(mixed_info.is_lossy)
        self.assertEqual(mixed_info.tiff_compression, 50001)
        mixed_gate = intake.evaluate_fidelity_gate(p_mixed_strips, origin="screenshot")
        self.assertFalse(mixed_gate.ok)
        self.assertEqual(mixed_gate.exit_code, intake.EXIT_GATE_REJECTED)
        self.assertTrue(any("50001" in r for r in mixed_gate.hard_reasons))
        self.assertTrue(intake.evaluate_fidelity_gate(p_mixed_strips, origin="screenshot", allow_lossy=True).ok)

        # Multi-tile: Tile 0 is VP8L, Tile 1 is VP8 -> MUST detect lossy!
        p_mixed_tiles = self._write(
            "webp_2tiles_mixed.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, tile_payloads=[b"VP8L\x00\x00\x00\x00", b"VP8 \x00\x00\x00\x00"]),
        )
        self.assertTrue(intake.inspect_image_header(p_mixed_tiles).is_lossy)

        p_all_vp8l_tiles = self._write(
            "webp_2tiles_all_vp8l.tiff",
            build_tiff_bytes(width=64, height=48, compression=50001, tile_payloads=[b"VP8L\x00\x00\x00\x00", b"VP8L\x00\x00\x00\x00"]),
        )
        self.assertFalse(intake.inspect_image_header(p_all_vp8l_tiles).is_lossy)

    def test_gif_bmp_and_heif_avif(self) -> None:
        g1 = intake.inspect_image_header(self._write("single.gif", build_gif_bytes(64, 48, frames=1)))
        self.assertEqual(g1.format, "GIF")
        self.assertEqual((g1.width, g1.height), (64, 48))
        self.assertFalse(g1.is_animated)

        g2 = intake.inspect_image_header(self._write("multi.gif", build_gif_bytes(64, 48, frames=2)))
        self.assertTrue(g2.is_animated)

        bmp = intake.inspect_image_header(self._write("topdown.bmp", build_bmp_bytes(320, 240, bpp=32, top_down=True)))
        self.assertEqual(bmp.format, "BMP")
        self.assertEqual((bmp.width, bmp.height), (320, 240))
        self.assertEqual(bmp.color_type, "RGBA")
        self.assertEqual(bmp.bit_depth, 8)
        self.assertFalse(bmp.is_lossy)

        for brand in (b"heic", b"heix", b"mif1", b"avif"):
            with self.subTest(brand=brand):
                heif_path = self._write(
                    f"sample_{brand.decode()}.heic",
                    build_heif_bytes(major_brand=brand, compat_brands=(brand, b"mif1"), ispe_size=(1200, 900)),
                )
                info = intake.inspect_image_header(heif_path)
                self.assertEqual(info.format, "HEIC")
                self.assertTrue(info.is_lossy)
                self.assertEqual((info.width, info.height), (1200, 900))

        # Minimal ftyp-only HEIC (no ispe box) still recognized cleanly.
        heic_min = intake.inspect_image_header(self._write("min.heic", build_heif_bytes(major_brand=b"heic", ispe_size=None)))
        self.assertEqual(heic_min.format, "HEIC")
        self.assertIsNone(heic_min.width)
        self.assertIsNone(heic_min.parse_error)

        # MP4 video ftyp must NOT be misclassified as HEIC.
        mp4_ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"mp42")
        mp4_info = intake.inspect_image_header(self._write("clip.mp4", mp4_ftyp))
        self.assertEqual(mp4_info.format, "UNKNOWN")

    def test_grid_heic_primary_ispe_and_ambiguous_fallback(self) -> None:
        # BUG-6: Grid HEIC where tile ispe (1024x1024) precedes primary grid ispe (6016x6016).
        grid_bytes = build_grid_heif_bytes(
            ipco_boxes=[
                (b"colr", b"nclx\x00\x01\x00\x01\x00\x01\x00"),  # idx 1
                (b"hvcC", b"\x01\x00\x00\x00"),                  # idx 2
                (b"ispe", struct.pack(">III", 0, 1024, 1024)),   # idx 3 (tile!)
                (b"ispe", struct.pack(">III", 0, 6016, 6016)),   # idx 4 (primary!)
            ],
            primary_item_id=37,
            ipma_entries=[
                (1, [2, 3]),
                (2, [2, 3]),
                (37, [1, 4]),
            ],
        )
        grid_info = intake.inspect_image_header(self._write("grid.heic", grid_bytes))
        self.assertEqual(grid_info.format, "HEIC")
        self.assertEqual((grid_info.width, grid_info.height), (6016, 6016))

        # BUG-6: pitm v1 (32-bit item_id) + ipma v1 flags=1 (15-bit prop idx) + meta after mdat.
        grid_v1 = build_grid_heif_bytes(
            ipco_boxes=[
                (b"ispe", struct.pack(">III", 0, 512, 512)),    # idx 1 (tile)
                (b"ispe", struct.pack(">III", 0, 4032, 3024)),  # idx 2 (primary)
            ],
            primary_item_id=70000,
            ipma_entries=[(10, [1]), (70000, [2])],
            pitm_version=1,
            ipma_version=1,
            ipma_flags=1,
            meta_after_mdat=True,
        )
        v1_info = intake.inspect_image_header(self._write("grid_v1.heic", grid_v1))
        self.assertEqual(v1_info.format, "HEIC")
        self.assertEqual((v1_info.width, v1_info.height), (4032, 3024))

        # BUG-6: Ambiguous HEIC without pitm or ipma must return (None, None), NOT tile ispe.
        no_pitm = build_grid_heif_bytes(
            ipco_boxes=[(b"ispe", struct.pack(">III", 0, 512, 512))],
            primary_item_id=None,
            ipma_entries=[(1, [1])],
        )
        no_pitm_info = intake.inspect_image_header(self._write("no_pitm.heic", no_pitm))
        self.assertEqual(no_pitm_info.format, "HEIC")
        self.assertIsNone(no_pitm_info.width)
        self.assertIsNone(no_pitm_info.height)

        no_ipma = build_grid_heif_bytes(
            ipco_boxes=[(b"ispe", struct.pack(">III", 0, 512, 512))],
            primary_item_id=1,
            ipma_entries=None,
        )
        no_ipma_info = intake.inspect_image_header(self._write("no_ipma.heic", no_ipma))
        self.assertEqual(no_ipma_info.format, "HEIC")
        self.assertIsNone(no_ipma_info.width)
        self.assertIsNone(no_ipma_info.height)

    def test_missing_directory_and_corrupt_files(self) -> None:
        missing = intake.inspect_image_header(self.root / "does_not_exist.png")
        self.assertFalse(missing.exists)
        self.assertEqual(missing.format, "UNKNOWN")
        self.assertIsNotNone(missing.parse_error)

        dir_info = intake.inspect_image_header(self.root)
        self.assertEqual(dir_info.format, "UNKNOWN")
        self.assertIsNotNone(dir_info.parse_error)

        trunc_png = self._write("trunc.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00")
        t_info = intake.inspect_image_header(trunc_png)
        self.assertEqual(t_info.format, "PNG")
        self.assertIsNone(t_info.width)
        self.assertIsNotNone(t_info.parse_error)


class TestEvaluateFidelityGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_lossless_base_with_lossy_sketch_passes_asymmetrically(self) -> None:
        base = self._write("base.png", build_png_bytes(width=1440, height=900))
        sketch = self._write(
            "sketch.jpg",
            build_jpeg_bytes(width=1000, height=625, quality=70, subsampling="4:2:0", exif_orientation=6),
        )
        gate = intake.evaluate_fidelity_gate(base, sketch_path=sketch, origin="screenshot")
        self.assertTrue(gate.ok)
        self.assertEqual(gate.status, "pass")
        self.assertEqual(gate.exit_code, intake.EXIT_OK)
        self.assertFalse(gate.waived)
        self.assertEqual(gate.hard_reasons, [])
        self.assertEqual(gate.soft_signals, [])
        self.assertIsNotNone(gate.sketch)
        assert gate.sketch is not None
        self.assertTrue(gate.sketch.is_lossy)

        # Ensure GateResult.to_dict() is JSON serializable.
        serialized = json.loads(json.dumps(gate.to_dict()))
        self.assertEqual(serialized["status"], "pass")
        self.assertEqual(serialized["sketch"]["format"], "JPEG")

    def test_non_waivable_hard_rejects_even_with_allow_lossy(self) -> None:
        base_png = self._write("good.png", build_png_bytes(width=800, height=600))
        cases: list[tuple[str, Path, str | None]] = [
            ("missing", self.root / "missing.png", None),
            ("unknown", self._write("bad.bin", b"not-an-image"), None),
            ("sha256_mismatch", base_png, "0" * 64),
            ("16bit_png", self._write("p16.png", build_png_bytes(width=400, height=300, bit_depth=16, color_type=2)), None),
            ("cmyk_jpeg", self._write("cmyk.jpg", build_jpeg_bytes(width=400, height=300, subsampling="cmyk")), None),
            ("cmyk_tiff", self._write("cmyk.tiff", build_tiff_bytes(width=400, height=300, photometric=5, bits_per_sample=(8, 8, 8, 8))), None),
            ("apng", self._write("anim.png", build_png_bytes(width=400, height=300, actl_frames=2)), None),
            ("anim_gif", self._write("anim.gif", build_gif_bytes(400, 300, frames=2)), None),
            ("anim_webp", self._write("anim.webp", build_webp_vp8x_bytes(400, 300, animated=True)), None),
            ("exif_rot_jpeg", self._write("rot.jpg", build_jpeg_bytes(width=400, height=300, exif_orientation=6)), None),
            ("exif_rot_png", self._write("rot.png", build_png_bytes(width=400, height=300, exif_orientation=8)), None),
            ("heic", self._write("photo.heic", build_heif_bytes(major_brand=b"heic")), None),
            ("avif", self._write("photo.avif", build_heif_bytes(major_brand=b"avif")), None),
        ]
        for name, path, expected_sha in cases:
            with self.subTest(case=name):
                gate = intake.evaluate_fidelity_gate(
                    path,
                    origin="screenshot",
                    allow_lossy=True,
                    expected_sha256=expected_sha,
                )
                self.assertFalse(gate.ok)
                self.assertEqual(gate.status, "rejected")
                self.assertEqual(gate.exit_code, intake.EXIT_GATE_REJECTED)
                self.assertFalse(gate.waived)
                self.assertTrue(len(gate.hard_reasons) >= 1)
                self.assertTrue(len(gate.remediation) >= 1)

    def test_expected_sha256_matching_passes(self) -> None:
        raw = build_png_bytes(width=640, height=480)
        p = self._write("exact.png", raw)
        gate = intake.evaluate_fidelity_gate(
            p,
            origin="screenshot",
            expected_sha256=hashlib.sha256(raw).hexdigest().upper(),
        )
        self.assertTrue(gate.ok)
        self.assertEqual(gate.status, "pass")

    def test_lossy_jpeg_diagnostics_and_allow_lossy_waiver(self) -> None:
        base_jpg = self._write(
            "base_2000.jpg",
            build_jpeg_bytes(width=2000, height=1200, quality=85, subsampling="4:2:0"),
        )
        sketch_jpg = self._write(
            "sketch_2000.jpg",
            build_jpeg_bytes(width=2000, height=1200, quality=85, subsampling="4:2:0"),
        )

        rejected = intake.evaluate_fidelity_gate(base_jpg, sketch_path=sketch_jpg, origin="screenshot")
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(rejected.exit_code, intake.EXIT_GATE_REJECTED)
        self.assertFalse(rejected.waived)
        joined = "\n".join(rejected.hard_reasons)
        self.assertIn("4:2:0", joined)
        self.assertIn("2000", joined)
        self.assertIn("Q85", joined)
        self.assertIn("identical dimensions", joined)

        waived = intake.evaluate_fidelity_gate(
            base_jpg,
            sketch_path=sketch_jpg,
            origin="screenshot",
            allow_lossy=True,
        )
        self.assertTrue(waived.ok)
        self.assertEqual(waived.status, "waived")
        self.assertEqual(waived.exit_code, intake.EXIT_OK)
        self.assertTrue(waived.waived)
        self.assertTrue(len(waived.hard_reasons) >= 1)

    def test_webp_lossy_vs_lossless_gate(self) -> None:
        lossy_w = self._write("lossy.webp", build_webp_vp8_bytes(800, 600))
        lossless_w = self._write("lossless.webp", build_webp_vp8l_bytes(800, 600))

        g_lossy = intake.evaluate_fidelity_gate(lossy_w, origin="screenshot")
        self.assertFalse(g_lossy.ok)
        self.assertEqual(g_lossy.exit_code, intake.EXIT_GATE_REJECTED)

        g_lossy_waived = intake.evaluate_fidelity_gate(lossy_w, origin="screenshot", allow_lossy=True)
        self.assertTrue(g_lossy_waived.ok)
        self.assertEqual(g_lossy_waived.status, "waived")

        g_lossless = intake.evaluate_fidelity_gate(lossless_w, origin="screenshot")
        self.assertTrue(g_lossless.ok)
        self.assertEqual(g_lossless.status, "pass")

    def test_soft_signals_resize_edge_and_origin_scoped_path_check(self) -> None:
        # Lossless PNG hitting client resize edge 2048px -> soft warn
        p_2048 = self._write("exact_2048.png", build_png_bytes(width=2048, height=1152))
        g_edge = intake.evaluate_fidelity_gate(p_2048, origin="screenshot")
        self.assertTrue(g_edge.ok)
        self.assertEqual(g_edge.status, "warn")
        self.assertEqual(g_edge.exit_code, intake.EXIT_OK)
        self.assertTrue(any("2048" in sig for sig in g_edge.soft_signals))

        # Generic attachment/cache path triggers soft signal ONLY when origin=="path".
        p_attach = self._write("attachments/pasted-image-1.png", build_png_bytes(width=1280, height=720))
        g_path = intake.evaluate_fidelity_gate(p_attach, origin="path")
        self.assertTrue(g_path.ok)
        self.assertEqual(g_path.status, "warn")
        self.assertTrue(any("attachments" in sig for sig in g_path.soft_signals))
        self.assertTrue(any("pasted-image" in sig for sig in g_path.soft_signals))

        # Same path under clipboard-png must NOT self-trigger path warning!
        g_clip = intake.evaluate_fidelity_gate(p_attach, origin="clipboard-png")
        self.assertTrue(g_clip.ok)
        self.assertEqual(g_clip.status, "pass")
        self.assertEqual(g_clip.soft_signals, [])


class TestExtractClipboardImage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_macos_priority_file_url_zero_reencode(self) -> None:
        src = self.root / "original.png"
        src_bytes = build_png_bytes(width=1280, height=720)
        src.write_bytes(src_bytes)
        out = self.root / "out" / "base.png"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            self.assertEqual(cmd[1:3], ["-l", "JavaScript"])
            payload = json.dumps({"kind": "file", "paths": [str(src)]}).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr=b"")

        res = intake.extract_clipboard_image(
            out,
            platform_name="darwin",
            runner=fake_runner,
            which=lambda name: f"/usr/bin/{name}",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["exit_code"], intake.EXIT_OK)
        self.assertEqual(res["origin"], "clipboard-file")
        self.assertEqual(res["source_file"], str(src))
        self.assertEqual(res["saved_path"], str(out))
        self.assertFalse(res["converted_from_tiff"])
        self.assertEqual(out.read_bytes(), src_bytes)

    def test_macos_file_url_non_image_fails_without_icon_fallback(self) -> None:
        txt = self.root / "notes.txt"
        txt.write_text("hello", encoding="utf-8")
        out = self.root / "out.png"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            payload = json.dumps({"kind": "file", "paths": [str(txt)]}).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr=b"")

        res = intake.extract_clipboard_image(out, platform_name="darwin", runner=fake_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["exit_code"], intake.EXIT_CAPTURE_FAILED)
        self.assertFalse(out.exists())

    def test_macos_public_png_direct_write(self) -> None:
        png_bytes = build_png_bytes(width=600, height=400)
        out = self.root / "clip_png.png"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            target_out = Path(cmd[-2])
            target_out.write_bytes(png_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"png","written":true}', stderr=b"")

        res = intake.extract_clipboard_image(out, platform_name="darwin", runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["origin"], "clipboard-png")
        self.assertFalse(res["converted_from_tiff"])
        self.assertEqual(out.read_bytes(), png_bytes)

    def test_macos_public_tiff_converts_losslessly_via_sips(self) -> None:
        tiff_bytes = build_tiff_bytes(width=500, height=300)
        png_bytes = build_png_bytes(width=500, height=300)
        out = self.root / "from_tiff.png"
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(cmd)
            if "osascript" in cmd[0]:
                tmp_tiff = Path(cmd[-1])
                tmp_tiff.write_bytes(tiff_bytes)
                return subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"tiff","written":true}', stderr=b"")
            if "sips" in cmd[0]:
                self.assertIn("png", cmd)
                out_idx = cmd.index("--out") + 1
                Path(cmd[out_idx]).write_bytes(png_bytes)
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = intake.extract_clipboard_image(
            out,
            platform_name="darwin",
            runner=fake_runner,
            which=lambda name: f"/usr/bin/{name}",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["origin"], "clipboard-tiff")
        self.assertTrue(res["converted_from_tiff"])
        self.assertEqual(len(seen_cmds), 2)
        self.assertEqual(out.read_bytes(), png_bytes)
        expected_png_sha = hashlib.sha256(png_bytes).hexdigest()
        expected_tiff_sha = hashlib.sha256(tiff_bytes).hexdigest()
        # BUG-11: saved_sha256 and gate.base.sha256 match the saved PNG, while preserving source_gate & source_format.
        self.assertEqual(res["saved_sha256"], expected_png_sha)
        self.assertIn("gate", res)
        self.assertEqual(res["gate"]["status"], "pass")
        self.assertEqual(res["gate"]["source_format"], "TIFF")
        self.assertEqual(res["gate"]["base"]["format"], "PNG")
        self.assertEqual(res["gate"]["base"]["sha256"], expected_png_sha)
        self.assertEqual(res["gate"]["base"]["path"], str(out))
        self.assertEqual(res["gate"]["base"]["source_format"], "TIFF")
        self.assertEqual(res["source_gate"]["base"]["format"], "TIFF")
        self.assertEqual(res["source_gate"]["base"]["sha256"], expected_tiff_sha)
        # Re-checking saved PNG with probe.base.sha256 succeeds with zero hash mismatch.
        recheck = intake.evaluate_fidelity_gate(
            out,
            origin="clipboard-tiff",
            expected_sha256=res["gate"]["base"]["sha256"],
        )
        self.assertTrue(recheck.ok)

    def test_macos_public_tiff_gated_before_sips_rejects_bad_tiffs(self) -> None:
        # BUG-2: Bad TIFFs (JPEG-compressed, CMYK, 16-bit, multi-page, rotated) are rejected
        # BEFORE sips runs so conversion cannot whitewash fidelity violations.
        bad_cases: list[tuple[str, bytes, bool]] = [
            ("jpeg_tiff_no_waiver", build_tiff_bytes(width=500, height=300, compression=7), False),
            ("old_jpeg_tiff_no_waiver", build_tiff_bytes(width=500, height=300, compression=6), False),
            ("cmyk_tiff_even_with_waiver", build_tiff_bytes(width=500, height=300, photometric=5, bits_per_sample=(8, 8, 8, 8)), True),
            ("16bit_tiff_even_with_waiver", build_tiff_bytes(width=500, height=300, bits_per_sample=(16, 16, 16)), True),
            ("multipage_tiff_even_with_waiver", build_tiff_bytes(width=500, height=300, multipage=True), True),
            ("rotated_tiff_even_with_waiver", build_tiff_bytes(width=500, height=300, orientation=6), True),
        ]
        for label, tiff_bytes, allow_lossy in bad_cases:
            with self.subTest(case=label):
                out = self.root / f"{label}.png"
                seen_cmds: list[list[str]] = []

                def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                    seen_cmds.append(cmd)
                    if "osascript" in cmd[0]:
                        Path(cmd[-1]).write_bytes(tiff_bytes)
                        return subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"tiff","written":true}', stderr=b"")
                    raise AssertionError(f"sips must not be called for rejected TIFF: {cmd}")

                res = intake.extract_clipboard_image(
                    out,
                    allow_lossy=allow_lossy,
                    platform_name="darwin",
                    runner=fake_runner,
                    which=lambda name: f"/usr/bin/{name}",
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["exit_code"], intake.EXIT_GATE_REJECTED)
                self.assertEqual(res["origin"], "clipboard-tiff")
                self.assertIsNone(res["saved_path"])
                self.assertFalse(res["converted_from_tiff"])
                self.assertFalse(out.exists())
                self.assertEqual(len(seen_cmds), 1)
                self.assertIn("gate", res)
                self.assertEqual(res["gate"]["status"], "rejected")
                self.assertEqual(res["gate"]["base"]["format"], "TIFF")

    def test_macos_public_tiff_jpeg_waived_with_allow_lossy_preserves_gate(self) -> None:
        # BUG-2: JPEG-compressed TIFF with allow_lossy=True converts via sips while preserving waived gate.
        tiff_bytes = build_tiff_bytes(width=500, height=300, compression=7)
        png_bytes = build_png_bytes(width=500, height=300)
        out = self.root / "waived_tiff.png"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "osascript" in cmd[0]:
                Path(cmd[-1]).write_bytes(tiff_bytes)
                return subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"tiff","written":true}', stderr=b"")
            if "sips" in cmd[0]:
                out_idx = cmd.index("--out") + 1
                Path(cmd[out_idx]).write_bytes(png_bytes)
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = intake.extract_clipboard_image(
            out,
            allow_lossy=True,
            platform_name="darwin",
            runner=fake_runner,
            which=lambda name: f"/usr/bin/{name}",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["exit_code"], intake.EXIT_OK)
        self.assertEqual(res["origin"], "clipboard-tiff")
        self.assertTrue(res["converted_from_tiff"])
        self.assertEqual(out.read_bytes(), png_bytes)
        expected_png_sha = hashlib.sha256(png_bytes).hexdigest()
        self.assertEqual(res["saved_sha256"], expected_png_sha)
        self.assertEqual(res["gate"]["status"], "waived")
        self.assertTrue(res["gate"]["waived"])
        self.assertEqual(res["gate"]["source_format"], "TIFF")
        self.assertEqual(res["gate"]["base"]["sha256"], expected_png_sha)
        self.assertEqual(res["gate"]["base"]["format"], "PNG")
        self.assertEqual(res["source_gate"]["base"]["format"], "TIFF")
        self.assertTrue(res["source_gate"]["base"]["is_lossy"])

    def test_macos_public_jpeg_marked_clipboard_jpeg_and_caught_by_gate(self) -> None:
        # BUG-4: Clipboard JPEG rejected without allow_lossy MUST NOT overwrite pre-existing --out.
        jpg_bytes = build_jpeg_bytes(width=1000, height=700, quality=85, subsampling="4:2:0")
        out = self.root / "clip_jpg.bin"
        sentinel = b"EXISTING_GOOD_BASE_DO_NOT_OVERWRITE"
        out.write_bytes(sentinel)

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            Path(cmd[-2]).write_bytes(jpg_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"jpeg","written":true}', stderr=b"")

        res = intake.extract_clipboard_image(out, platform_name="darwin", runner=fake_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["exit_code"], intake.EXIT_GATE_REJECTED)
        self.assertEqual(res["origin"], "clipboard-jpeg")
        self.assertIsNone(res["saved_path"])
        self.assertFalse(res["converted_from_tiff"])
        self.assertEqual(res["gate"]["base"]["format"], "JPEG")
        self.assertEqual(out.read_bytes(), sentinel)

        # With allow_lossy=True, clean JPEG is atomically written and gate status is waived.
        res_waived = intake.extract_clipboard_image(
            out,
            allow_lossy=True,
            platform_name="darwin",
            runner=fake_runner,
        )
        self.assertTrue(res_waived["ok"])
        self.assertEqual(res_waived["exit_code"], intake.EXIT_OK)
        self.assertEqual(res_waived["origin"], "clipboard-jpeg")
        self.assertEqual(out.read_bytes(), jpg_bytes)
        self.assertEqual(res_waived["saved_sha256"], hashlib.sha256(jpg_bytes).hexdigest())
        self.assertEqual(res_waived["gate"]["status"], "waived")
        self.assertTrue(res_waived["gate"]["waived"])

    def test_clipboard_failure_never_overwrites_existing_out_macos_and_linux(self) -> None:
        # BUG-4: Across macOS (file/png/tiff/sips-error) and Linux (uri/png/jpeg),
        # pre-existing --out MUST remain intact on any extraction or gate failure.
        sentinel = b"KEEP_THIS_EXISTING_FILE"

        # 1. macOS 16-bit PNG rejected by gate
        out1 = self.root / "keep1.png"
        out1.write_bytes(sentinel)
        p16_bytes = build_png_bytes(width=100, height=80, bit_depth=16, color_type=2)
        res1 = intake.extract_clipboard_image(
            out1,
            platform_name="darwin",
            runner=lambda cmd, **kw: (
                Path(cmd[-2]).write_bytes(p16_bytes),
                subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"png","written":true}', stderr=b""),
            )[1],
        )
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["exit_code"], intake.EXIT_GATE_REJECTED)
        self.assertEqual(out1.read_bytes(), sentinel)

        # 2. macOS file:// pointing to lossy JPEG rejected by gate
        src_jpg = self.root / "copied_lossy.jpg"
        src_jpg.write_bytes(build_jpeg_bytes(width=600, height=400, quality=85))
        out2 = self.root / "keep2.png"
        out2.write_bytes(sentinel)
        res2 = intake.extract_clipboard_image(
            out2,
            platform_name="darwin",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"kind": "file", "paths": [str(src_jpg)]}).encode("utf-8"),
                stderr=b"",
            ),
        )
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["exit_code"], intake.EXIT_GATE_REJECTED)
        self.assertEqual(out2.read_bytes(), sentinel)

        # 3. macOS TIFF passes gate, then sips fails -> existing out preserved
        out3 = self.root / "keep3.png"
        out3.write_bytes(sentinel)
        good_tiff = build_tiff_bytes(width=200, height=100)

        def fail_sips_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
            if "osascript" in cmd[0]:
                Path(cmd[-1]).write_bytes(good_tiff)
                return subprocess.CompletedProcess(cmd, 0, stdout=b'{"kind":"tiff","written":true}', stderr=b"")
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"sips error")

        res3 = intake.extract_clipboard_image(
            out3,
            platform_name="darwin",
            runner=fail_sips_runner,
            which=lambda name: f"/usr/bin/{name}",
        )
        self.assertFalse(res3["ok"])
        self.assertEqual(res3["exit_code"], intake.EXIT_CAPTURE_FAILED)
        self.assertEqual(out3.read_bytes(), sentinel)

        # 4. Linux wl-paste image/jpeg rejected without allow_lossy -> existing out preserved
        out4 = self.root / "keep4.png"
        out4.write_bytes(sentinel)
        jpg_bytes = build_jpeg_bytes(width=640, height=480, quality=85)

        def linux_jpg_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
            if "--list-types" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"image/jpeg\n", stderr=b"")
            return subprocess.CompletedProcess(cmd, 0, stdout=jpg_bytes, stderr=b"")

        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False):
            res4 = intake.extract_clipboard_image(
                out4,
                platform_name="linux",
                runner=linux_jpg_runner,
                which=lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None,
            )
        self.assertFalse(res4["ok"])
        self.assertEqual(res4["exit_code"], intake.EXIT_GATE_REJECTED)
        self.assertEqual(out4.read_bytes(), sentinel)

    def test_macos_multiple_independent_bitmap_items_returns_exit_3(self) -> None:
        # BUG-21: Multiple independent image NSPasteboardItems return exit 3 (ambiguous).
        out = self.root / "multi_clip.png"
        sentinel = b"KEEP_ON_MULTI"
        out.write_bytes(sentinel)

        res_multi = intake.extract_clipboard_image(
            out,
            platform_name="darwin",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=b'{"kind":"multiple","count":2}', stderr=b""
            ),
        )
        self.assertFalse(res_multi["ok"])
        self.assertEqual(res_multi["exit_code"], intake.EXIT_CAPTURE_FAILED)
        self.assertEqual(out.read_bytes(), sentinel)

        # Also mixed: 1 valid image file + 1 separate bitmap item -> exit 3
        img_file = self.root / "one.png"
        img_file.write_bytes(build_png_bytes(width=100, height=100))
        res_mixed = intake.extract_clipboard_image(
            out,
            platform_name="darwin",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"kind": "file", "paths": [str(img_file)], "bitmap_count": 1}).encode("utf-8"),
                stderr=b"",
            ),
        )
        self.assertFalse(res_mixed["ok"])
        self.assertEqual(res_mixed["exit_code"], intake.EXIT_CAPTURE_FAILED)
        self.assertEqual(out.read_bytes(), sentinel)

    def test_macos_empty_and_timeout(self) -> None:
        out = self.root / "empty.png"
        res_empty = intake.extract_clipboard_image(
            out,
            platform_name="darwin",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=b'{"kind":"empty","types":["public.utf8-plain-text"]}', stderr=b""
            ),
        )
        self.assertFalse(res_empty["ok"])
        self.assertEqual(res_empty["exit_code"], intake.EXIT_CAPTURE_FAILED)

        def timeout_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

        res_to = intake.extract_clipboard_image(out, platform_name="darwin", runner=timeout_runner)
        self.assertFalse(res_to["ok"])
        self.assertEqual(res_to["exit_code"], intake.EXIT_CAPTURE_FAILED)

    def test_linux_wayland_uri_list_and_png(self) -> None:
        src = self.root / "my screen shot.png"
        png_bytes = build_png_bytes(width=800, height=600)
        src.write_bytes(png_bytes)
        out_uri = self.root / "wl_uri.png"

        def uri_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
            if "--list-types" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"text/uri-list\nimage/png\n", stderr=b"")
            if "text/uri-list" in cmd:
                encoded = str(src).replace(" ", "%20")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"file://{encoded}\r\n".encode("utf-8"), stderr=b"")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False):
            res = intake.extract_clipboard_image(
                out_uri,
                platform_name="linux",
                runner=uri_runner,
                which=lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["origin"], "clipboard-file")
        self.assertEqual(res["source_file"], str(src))
        self.assertEqual(out_uri.read_bytes(), png_bytes)

        # Fallback to image/png when no text/uri-list
        out_png = self.root / "wl_png.png"

        def png_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
            if "--list-types" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"image/png\n", stderr=b"")
            if "image/png" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=png_bytes, stderr=b"")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False):
            res2 = intake.extract_clipboard_image(
                out_png,
                platform_name="linux",
                runner=png_runner,
                which=lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None,
            )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["origin"], "clipboard-png")
        self.assertEqual(out_png.read_bytes(), png_bytes)

    def test_linux_x11_xclip_and_missing_tools(self) -> None:
        png_bytes = build_png_bytes(width=400, height=300)
        out = self.root / "x11.png"

        def xclip_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
            if "TARGETS" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"UTF8_STRING\nimage/png\n", stderr=b"")
            if "image/png" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=png_bytes, stderr=b"")
            raise AssertionError(f"unexpected cmd: {cmd}")

        env = {"DISPLAY": ":0"}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            res = intake.extract_clipboard_image(
                out,
                platform_name="linux",
                runner=xclip_runner,
                which=lambda name: "/usr/bin/xclip" if name == "xclip" else None,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["origin"], "clipboard-png")
        self.assertEqual(out.read_bytes(), png_bytes)

        # No clipboard tools installed -> exit 3
        res_missing = intake.extract_clipboard_image(
            self.root / "none.png",
            platform_name="linux",
            which=lambda name: None,
        )
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["exit_code"], intake.EXIT_CAPTURE_FAILED)


class TestListRecentScreenshots(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_explicit_dir_sorting_filtering_and_metadata(self) -> None:
        now = time.time()
        old_png = self.root / "old.png"
        mid_jpg = self.root / "mid.jpg"
        new_png = self.root / "new.png"
        hidden = self.root / ".hidden.png"
        note = self.root / "readme.txt"
        corrupt = self.root / "corrupt.png"

        old_png.write_bytes(build_png_bytes(width=800, height=600))
        mid_jpg.write_bytes(build_jpeg_bytes(width=1000, height=500, quality=85))
        new_png.write_bytes(build_png_bytes(width=2560, height=1440))
        hidden.write_bytes(build_png_bytes(width=100, height=100))
        note.write_text("ignore me", encoding="utf-8")
        corrupt.write_bytes(b"not really png")

        os.utime(old_png, (now - 3600, now - 3600))
        os.utime(mid_jpg, (now - 120, now - 120))
        os.utime(new_png, (now - 10, now - 10))
        os.utime(hidden, (now - 5, now - 5))
        os.utime(corrupt, (now - 2, now - 2))

        res = intake.list_recent_screenshots(directory=self.root, limit=10)
        self.assertTrue(res["ok"])
        self.assertEqual(res["directory"], str(self.root))
        self.assertIsNone(res["error"])
        paths = [c["path"] for c in res["candidates"]]
        self.assertEqual(paths, [str(new_png), str(mid_jpg), str(old_png)])

        first = res["candidates"][0]
        self.assertEqual((first["width"], first["height"]), (2560, 1440))
        self.assertEqual(first["format"], "PNG")
        self.assertEqual(first["size_bytes"], new_png.stat().st_size)
        self.assertTrue(first["mtime_iso"].endswith("Z"))

        # Respect minutes filter and limit
        res_recent = intake.list_recent_screenshots(directory=self.root, minutes=10, limit=1)
        self.assertEqual([c["path"] for c in res_recent["candidates"]], [str(new_png)])

    def test_macos_defaults_and_linux_xdg_discovery(self) -> None:
        mac_dir = self.root / "MacShots"
        mac_dir.mkdir()
        shot = mac_dir / "shot.png"
        shot.write_bytes(build_png_bytes(width=640, height=400))

        def mac_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd, ["defaults", "read", "com.apple.screencapture", "location"])
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{mac_dir}\n", stderr="")

        mac_res = intake.list_recent_screenshots(platform_name="darwin", runner=mac_runner)
        self.assertTrue(mac_res["ok"])
        self.assertEqual(mac_res["directory"], str(mac_dir))
        self.assertEqual(len(mac_res["candidates"]), 1)

        linux_pics = self.root / "Pictures"
        linux_shots = linux_pics / "Screenshots"
        linux_shots.mkdir(parents=True)
        lshot = linux_shots / "gnome_shot.png"
        lshot.write_bytes(build_png_bytes(width=1280, height=800))

        def linux_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd, ["xdg-user-dir", "PICTURES"])
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{linux_pics}\n", stderr="")

        linux_res = intake.list_recent_screenshots(platform_name="linux", runner=linux_runner)
        self.assertTrue(linux_res["ok"])
        self.assertEqual(linux_res["directory"], str(linux_shots))
        self.assertEqual([c["path"] for c in linux_res["candidates"]], [str(lshot)])

    def test_linux_recent_merges_screenshots_and_pictures_deduped_and_sorted(self) -> None:
        # BUG-7: Without explicit --dir, Linux merges Pictures/Screenshots and Pictures,
        # deduplicates by Path.resolve(), sorts globally by mtime desc, then applies limit.
        now = time.time()
        linux_pics = self.root / "LinuxPictures"
        linux_shots = linux_pics / "Screenshots"
        linux_shots.mkdir(parents=True)

        shot_old = linux_shots / "shot_old.png"
        shot_mid = linux_shots / "shot_mid.png"
        pic_newest = linux_pics / "pic_newest.png"
        dup_link = linux_shots / "dup_newest.png"

        shot_old.write_bytes(build_png_bytes(width=800, height=600))
        shot_mid.write_bytes(build_png_bytes(width=1024, height=768))
        pic_newest.write_bytes(build_png_bytes(width=1920, height=1080))
        dup_link.symlink_to(pic_newest)

        os.utime(shot_old, (now - 300, now - 300))
        os.utime(shot_mid, (now - 60, now - 60))
        os.utime(pic_newest, (now - 5, now - 5))

        def linux_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd, ["xdg-user-dir", "PICTURES"])
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{linux_pics}\n", stderr="")

        merged = intake.list_recent_screenshots(platform_name="linux", runner=linux_runner, limit=10)
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["directories"], [str(linux_shots), str(linux_pics)])
        resolved_paths = [Path(c["path"]).resolve() for c in merged["candidates"]]
        self.assertEqual(
            resolved_paths,
            [pic_newest.resolve(), shot_mid.resolve(), shot_old.resolve()],
        )

        # Global mtime sort precedes limit truncation.
        top2 = intake.list_recent_screenshots(platform_name="linux", runner=linux_runner, limit=2)
        self.assertEqual(
            [Path(c["path"]).resolve() for c in top2["candidates"]],
            [pic_newest.resolve(), shot_mid.resolve()],
        )

        # Explicit --dir still scans ONLY that single directory.
        only_pics = intake.list_recent_screenshots(directory=linux_pics, platform_name="linux", limit=10)
        self.assertEqual([c["path"] for c in only_pics["candidates"]], [str(pic_newest)])

    def test_linux_recent_localized_screenshot_subdirs(self) -> None:
        # BUG-22: Localized Chinese/CJK screenshot subdirs (e.g. 截图 / 截屏 / 螢幕截圖)
        # under XDG PICTURES are discovered and merged with PICTURES root.
        now = time.time()
        linux_pics = self.root / "LocalizedPictures"
        cn_dir = linux_pics / "截图"
        tw_dir = linux_pics / "螢幕截圖"
        cn_dir.mkdir(parents=True)
        tw_dir.mkdir(parents=True)

        cn_shot = cn_dir / "gnome_cn.png"
        tw_shot = tw_dir / "gnome_tw.png"
        root_shot = linux_pics / "root_shot.png"

        cn_shot.write_bytes(build_png_bytes(width=1280, height=720))
        tw_shot.write_bytes(build_png_bytes(width=1440, height=900))
        root_shot.write_bytes(build_png_bytes(width=800, height=600))

        os.utime(root_shot, (now - 200, now - 200))
        os.utime(tw_shot, (now - 50, now - 50))
        os.utime(cn_shot, (now - 5, now - 5))

        def linux_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{linux_pics}\n", stderr="")

        res = intake.list_recent_screenshots(platform_name="linux", runner=linux_runner, limit=10)
        self.assertTrue(res["ok"])
        self.assertEqual(res["directories"], [str(cn_dir), str(tw_dir), str(linux_pics)])
        self.assertEqual(
            [Path(c["path"]).resolve() for c in res["candidates"]],
            [cn_shot.resolve(), tw_shot.resolve(), root_shot.resolve()],
        )

    def test_missing_directory_returns_error(self) -> None:
        missing = self.root / "no_such_dir"
        res = intake.list_recent_screenshots(directory=missing)
        self.assertFalse(res["ok"])
        self.assertEqual(res["candidates"], [])
        self.assertIsNotNone(res["error"])


if __name__ == "__main__":
    unittest.main()

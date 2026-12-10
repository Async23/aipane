#!/usr/bin/env python3
"""Offline unit tests for render.py and annotate.py CLI (pure-stdlib schema + Pillow pixel tests)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
ANNOTATE_CLI = SCRIPTS_DIR / "annotate.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import annotate  # noqa: E402
import intake  # noqa: E402
import render  # noqa: E402

# Detect Pillow without importing PIL at module load time (preserves stdlib-only discovery tests)
HAS_PIL = importlib.util.find_spec("PIL") is not None
REQUIRE_PIL = os.environ.get("AIPANE_IMAGE_ANNOTATE_REQUIRE_PIL") == "1"


def _has_usable_cjk_font() -> bool:
    if not HAS_PIL:
        return False
    try:
        render.resolve_font(20, text="核心入口")
        return True
    except render.RenderError:
        return False


def _read_png_chunk_types(path: Path) -> list[bytes]:
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return []
    pos = 8
    out: list[bytes] = []
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        out.append(ctype)
        pos += 12 + length
    return out


def _make_2bit_gray_trns_png(w: int, h: int, trns_val: int = 1) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 2, 0, 0, 0, 0)
    trns = struct.pack(">H", trns_val)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        bits: list[int] = []
        for x in range(w):
            sample = 3 if (20 <= x < w - 20 and 20 <= y < h - 20) else trns_val
            bits.append((sample >> 1) & 1)
            bits.append(sample & 1)
        while len(bits) % 8:
            bits.append(0)
        for i in range(0, len(bits), 8):
            byte = 0
            for b in bits[i : i + 8]:
                byte = (byte << 1) | b
            raw.append(byte)
    idat = zlib.compress(bytes(raw))
    return sig + chunk(b"IHDR", ihdr) + chunk(b"tRNS", trns) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class RenderStdlibTests(unittest.TestCase):
    """Pure stdlib tests — run unconditionally without Pillow."""

    def test_parse_color_valid_and_invalid(self) -> None:
        self.assertEqual(render.parse_color("#DC2626"), (220, 38, 38))
        self.assertEqual(render.parse_color("#0fA"), (0, 255, 170))
        self.assertEqual(render.parse_color([15, 23, 42]), (15, 23, 42))
        self.assertEqual(render.parse_color(None, (1, 2, 3)), (1, 2, 3))

        for bad in ("red", "#12345", "#GGGGGG", [256, 0, 0], [-1, 0, 0], [1, 2]):
            with self.assertRaises(render.RenderError) as ctx:
                render.parse_color(bad)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.exit_code, render.EXIT_ERROR)

    def test_compute_adaptive_defaults(self) -> None:
        d = render.compute_adaptive_defaults(2000, 1255)
        self.assertEqual(d["stroke_width"], 4)
        self.assertEqual(d["radius"], 8)
        self.assertEqual(d["font_size"], 23)
        self.assertEqual(d["padding"], [9, 6])
        self.assertEqual(d["block_size"], 8)

        d_small = render.compute_adaptive_defaults(320, 200)
        self.assertEqual(d_small["stroke_width"], 2)
        self.assertEqual(d_small["radius"], 4)
        self.assertEqual(d_small["font_size"], 14)
        self.assertEqual(d_small["padding"], [6, 5])
        self.assertEqual(d_small["block_size"], 8)

    def test_contains_cjk(self) -> None:
        self.assertTrue(render.contains_cjk("核心入口"))
        self.assertTrue(render.contains_cjk("Step 1: 中文说明"))
        self.assertTrue(render.contains_cjk("テスト"))
        # BUG-23: Bopomofo & Hangul Jamo / Compatibility Jamo
        self.assertTrue(render.contains_cjk("ㄅㄆㄇ"))
        self.assertTrue(render.contains_cjk("\u31a0"))
        self.assertTrue(render.contains_cjk("\u1100"))
        self.assertTrue(render.contains_cjk("ㄱㄴㄷ"))
        self.assertTrue(render.contains_cjk("한글"))
        self.assertFalse(render.contains_cjk("Hello World 123 !@#"))

    def test_validate_spec_schema(self) -> None:
        valid = {
            "version": 1,
            "base": "/tmp/base.png",
            "marks": [
                {"id": "f1", "type": "frame", "box": [10, 10, 100, 50]},
                {"id": "h1", "type": "highlight", "norm_box": [0.1, 0.1, 0.5, 0.2], "blend": "auto"},
                {"id": "a1", "type": "arrow", "from": [10, 10], "to": [80, 40]},
                {"id": "b1", "type": "badge", "text": "1", "at": [20, 20]},
                {"id": "l1", "type": "label", "text": "Title", "at": [40, 20], "anchor": "left"},
                {"id": "r1", "type": "redact", "box": [10, 60, 80, 90], "style": "mosaic"},
                {"id": "s1", "type": "spotlight", "holes": [[10, 10, 100, 50]]},
            ],
        }
        render.validate_spec_schema(valid)

        invalid_cases = [
            {"version": 2, "base": "a.png", "marks": []},
            {"version": 1, "base": "", "marks": []},
            {"version": 1, "base": "a.png", "marks": [{"type": "unknown"}]},
            {"version": 1, "base": "a.png", "marks": [{"id": "d", "type": "frame", "box": [0, 0, 10, 10]}, {"id": "d", "type": "frame", "box": [0, 0, 10, 10]}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "frame"}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "highlight", "box": [0, 0, 10, 10], "blend": "bogus"}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "label", "text": "hi", "at": [1, 1], "anchor": "sideways"}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "spotlight", "holes": []}]},
            # BUG-1 & BUG-3: redact MUST NOT accept group or non-'none' snap
            {"version": 1, "base": "a.png", "marks": [{"type": "redact", "box": [0, 0, 20, 20], "group": "g1"}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "redact", "box": [0, 0, 20, 20], "snap": "ink-union"}]},
            # BUG-24: invalid non-positive geometry params rejected
            {"version": 1, "base": "a.png", "marks": [{"type": "redact", "box": [0, 0, 20, 20], "block_size": 0}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "arrow", "from": [0, 0], "to": [10, 10], "head_length": 0}]},
            {"version": 1, "base": "a.png", "marks": [{"type": "label", "text": "a", "at": [5, 5], "max_width": 0}]},
        ]
        for bad in invalid_cases:
            with self.assertRaises(render.RenderError) as ctx:
                render.validate_spec_schema(bad)
            self.assertEqual(ctx.exception.exit_code, render.EXIT_ERROR)

    def test_cli_arg_error_exits_1_and_emits_valid_json(self) -> None:
        # BUG-27: argparse failures MUST exit 1 (never 2!) and emit valid JSON when --json is passed
        for argv in (
            ["probe", "--json"],
            ["render", "--spec", "x.json", "--json"],
            ["--json", "--no-such-flag"],
            ["snap", "--base", "a.png", "--mode", "bogus", "--json"],
        ):
            p = subprocess.run(
                [sys.executable, str(ANNOTATE_CLI), *argv],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p.returncode, 1, f"argv={argv} stderr={p.stderr}")
            parsed = json.loads(p.stdout)
            self.assertFalse(parsed["ok"])
            self.assertEqual(parsed["exit_code"], 1)
            self.assertTrue(parsed.get("error"))

    def test_cli_clipboard_forwards_allow_lossy_and_preserves_tiff_gate(self) -> None:
        # BUG-2 coordination: clipboard preserves pre-conversion TIFF gate without re-probing PNG
        fake_tiff_gate = {
            "ok": True,
            "status": "waived",
            "exit_code": 0,
            "origin": "clipboard-tiff",
            "waived": True,
            "hard_reasons": ["JPEG-compressed TIFF"],
            "soft_signals": [],
            "remediation": [],
            "base": {"path": "/tmp/raw.tiff", "format": "TIFF", "is_lossy": True},
            "sketch": None,
        }
        seen_kwargs: dict[str, object] = {}

        def fake_extract(out_path, *, allow_lossy=False, **kwargs):
            seen_kwargs["allow_lossy"] = allow_lossy
            return {
                "ok": True,
                "exit_code": 0,
                "origin": "clipboard-tiff",
                "saved_path": str(out_path),
                "source_file": None,
                "error": None,
                "converted_from_tiff": True,
                "gate": fake_tiff_gate,
            }

        buf_out = io.StringIO()
        with (
            mock.patch.object(intake, "extract_clipboard_image", side_effect=fake_extract),
            mock.patch.object(intake, "evaluate_fidelity_gate") as mock_eval,
            mock.patch("sys.stdout", buf_out),
        ):
            rc = annotate.main(["clipboard", "--out", "/tmp/out.png", "--allow-lossy", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(seen_kwargs.get("allow_lossy"))
        mock_eval.assert_not_called()
        payload = json.loads(buf_out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["converted_from_tiff"])
        self.assertTrue(payload["probe"]["waived"])
        self.assertEqual(payload["probe"]["status"], "waived")


@unittest.skipUnless(HAS_PIL or REQUIRE_PIL, "Pillow not installed")
class RenderPillowTests(unittest.TestCase):
    """Pixel-level rendering, metadata passthrough, and disk-reread audit tests."""

    def setUp(self) -> None:
        self.assertTrue(
            HAS_PIL,
            "AIPANE_IMAGE_ANNOTATE_REQUIRE_PIL=1 requires Pillow to be installed",
        )
        from PIL import Image, ImageDraw

        self.Image = Image
        self.ImageDraw = ImageDraw
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_seven_primitives_and_disk_reread_verify_and_mosaic_isolation(self) -> None:
        base = self.Image.new("RGB", (640, 480), (248, 250, 252))
        d = self.ImageDraw.Draw(base)
        d.rectangle([90, 90, 280, 112], fill=(15, 23, 42))
        d.rectangle([79, 339, 200, 380], outline=(255, 0, 255), width=1)
        d.rectangle([80, 340, 199, 379], fill=(40, 60, 80))
        for my in range(340, 380, 4):
            for mx in range(80, 200, 4):
                if ((mx // 4) + (my // 4)) % 2 == 0:
                    d.rectangle([mx, my, mx + 3, my + 3], fill=(120, 140, 160))

        base_path = self.tmp_dir / "base.png"
        base.save(base_path, format="PNG")

        label_text = "核心入口 Key Entry Wrapped" if _has_usable_cjk_font() else "Key Entry Wrapped Label"
        spec = {
            "version": 1,
            "base": str(base_path),
            "groups": {
                "rows": {"align_left": True, "equal_height": True},
            },
            "marks": [
                {
                    "id": "spot1",
                    "type": "spotlight",
                    "holes": [[50, 50, 590, 430]],
                    "radius": 10,
                    "dim_color": "#0F172A",
                    "dim_alpha": 115,
                },
                {
                    "id": "hl1",
                    "type": "highlight",
                    "box": [85, 85, 290, 118],
                    "padding": [6, 4],
                    "group": "rows",
                    "color": "#80DAF7",
                    "blend": "auto",
                    "radius": 6,
                },
                {
                    "id": "fr1",
                    "type": "frame",
                    "box": [85, 85, 190, 118],
                    "padding": [6, 4],
                    "group": "rows",
                    "color": "#3848C0",
                    "stroke_width": 3,
                    "radius": 6,
                },
                {
                    "id": "fr_dash",
                    "type": "frame",
                    "box": [80, 170, 260, 230],
                    "padding": 0,
                    "color": "#DC2626",
                    "stroke_width": 3,
                    "radius": 8,
                    "dashed": True,
                    "dash_pattern": [10, 6],
                },
                {
                    "id": "arr1",
                    "type": "arrow",
                    "points": [[420, 150], [360, 102], [305, 102]],
                    "color": "#DC2626",
                    "stroke_width": 3,
                    "head_length": 14,
                    "head_width": 10,
                },
                {
                    "id": "b1",
                    "type": "badge",
                    "text": "1",
                    "at": [440, 150],
                    "bg": "#DC2626",
                    "fg": "#FFFFFF",
                    "border": "#FFFFFF",
                    "font_size": 18,
                },
                {
                    "id": "lbl1",
                    "type": "label",
                    "text": label_text,
                    "at": [465, 150],
                    "anchor": "left",
                    "bg": "#FFFFFF",
                    "fg": "#0F172A",
                    "border": "#CBD5E1",
                    "font_size": 18,
                    "padding": [10, 6],
                    "max_width": 110,
                },
                {
                    "id": "red_mosaic",
                    "type": "redact",
                    "box": [80, 340, 200, 380],
                    "style": "mosaic",
                    "block_size": 10,
                },
                {
                    "id": "red_solid",
                    "type": "redact",
                    "box": [240, 340, 340, 380],
                    "style": "solid",
                    "color": "#0F172A",
                },
            ],
        }

        out_dir = self.tmp_dir / "out"
        manifest = render.render_spec(spec, out_dir)
        self.assertTrue(manifest["ok"])
        self.assertEqual(manifest["exit_code"], 0)
        ver = manifest["verification"]
        self.assertEqual(ver["outside_changed_pixels"], 0)
        self.assertGreater(ver["total_changed_pixels"], 0)
        for pm in ver["per_mark"]:
            self.assertGreater(pm["changed_pixels"], 0, f"Mark {pm['id']} had 0 changed pixels")

        self.assertTrue((out_dir / "annotated.png").is_file())
        self.assertTrue((out_dir / "resolved.json").is_file())
        self.assertTrue((out_dir / "manifest.json").is_file())
        self.assertEqual(len(manifest["checks"]), len(spec["marks"]))
        for idx, chk in enumerate(manifest["checks"], start=1):
            self.assertTrue(Path(chk["path"]).name.startswith(f"{idx:02d}_"))
            self.assertEqual(chk["magnification"], 2)
            self.assertEqual(chk["resampling"], "nearest")
            with self.Image.open(chk["path"]) as c1, self.Image.open(chk["path_2x"]) as c2:
                self.assertEqual(c2.size, (c1.width * 2, c1.height * 2))

        with self.Image.open(out_dir / "annotated.png") as ann:
            self.assertEqual(ann.getpixel((79, 360)), (255, 0, 255))
            self.assertEqual(ann.getpixel((200, 360)), (255, 0, 255))
            in_px = ann.getpixel((80, 340))
            self.assertLess(abs(in_px[0] - 80), 25)
            self.assertLess(abs(in_px[1] - 100), 25)
            self.assertLess(abs(in_px[2] - 120), 25)

    def test_render_refuses_to_overwrite_base_image_exit_1(self) -> None:
        # BUG-1: base image path colliding with annotated.png or planned checks/ must fail exit 1
        out_dir = self.tmp_dir / "collide_out"
        out_dir.mkdir(parents=True)
        base_p = out_dir / "annotated.png"
        self.Image.new("RGB", (200, 120), (240, 240, 240)).save(base_p, format="PNG")
        orig_bytes = base_p.read_bytes()

        with self.assertRaises(render.RenderError) as ctx:
            render.render_spec(
                {
                    "version": 1,
                    "base": str(base_p),
                    "marks": [{"id": "m1", "type": "frame", "box": [20, 20, 100, 80]}],
                },
                out_dir,
            )
        self.assertEqual(ctx.exception.exit_code, render.EXIT_ERROR)
        self.assertEqual(base_p.read_bytes(), orig_bytes)

        # Also check collision with planned checks/01_m1.png
        checks_dir = out_dir / "checks"
        checks_dir.mkdir(parents=True)
        chk_base = checks_dir / "01_m1.png"
        self.Image.new("RGB", (200, 120), (240, 240, 240)).save(chk_base, format="PNG")
        chk_bytes = chk_base.read_bytes()
        with self.assertRaises(render.RenderError) as ctx2:
            render.render_spec(
                {
                    "version": 1,
                    "base": str(chk_base),
                    "marks": [{"id": "m1", "type": "frame", "box": [20, 20, 100, 80]}],
                },
                out_dir,
            )
        self.assertEqual(ctx2.exception.exit_code, render.EXIT_ERROR)
        self.assertEqual(chk_base.read_bytes(), chk_bytes)

    def test_tiff_ifdrational_dpi_and_webp_dpi_fallback_and_exif_doublecheck(self) -> None:
        # BUG-3: TIFF IFDRational DPI serializes cleanly to JSON floats and writes PNG DPI
        tiff_p = self.tmp_dir / "base.tiff"
        self.Image.new("RGB", (240, 160), (255, 255, 255)).save(
            tiff_p, format="TIFF", dpi=(144.0, 144.0)
        )
        out_tiff = self.tmp_dir / "out_tiff"
        m_tiff = render.render_spec(
            {
                "version": 1,
                "base": str(tiff_p),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 180, 120], "padding": 0}],
            },
            out_tiff,
        )
        self.assertTrue(m_tiff["ok"])
        self.assertAlmostEqual(m_tiff["output"]["dpi"][0], 144.0, delta=0.1)
        with self.Image.open(out_tiff / "annotated.png") as ann:
            self.assertAlmostEqual(ann.info["dpi"][0], 144.0, delta=0.2)

        # BUG-3 & BUG-26: WebP lossless with EXIF DPI -> unconditional assertion of [144.0, 144.0]
        webp_p = self.tmp_dir / "base_lossless.webp"
        exif = self.Image.Exif()
        exif[282] = 144  # XResolution
        exif[283] = 144  # YResolution
        exif[296] = 2    # inches
        self.Image.new("RGB", (240, 160), (255, 255, 255)).save(
            webp_p, format="WEBP", lossless=True, exif=exif
        )
        out_webp = self.tmp_dir / "out_webp"
        m_webp = render.render_spec(
            {
                "version": 1,
                "base": str(webp_p),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 180, 120], "padding": 0}],
            },
            out_webp,
        )
        self.assertTrue(m_webp["ok"])
        self.assertEqual(m_webp["gate"]["base"]["dpi"], [144.0, 144.0])
        self.assertEqual(m_webp["output"]["dpi"], [144.0, 144.0])
        with self.Image.open(out_webp / "annotated.png") as ann_w:
            self.assertAlmostEqual(ann_w.info["dpi"][0], 144.0, delta=0.2)
            self.assertAlmostEqual(ann_w.info["dpi"][1], 144.0, delta=0.2)

        # BUG-15: Anisotropic JPEG EXIF DPI (300 x 150) prefers exact two-axis gate.base.dpi over Pillow
        jpg_aniso = self.tmp_dir / "aniso.jpg"
        a_exif = self.Image.Exif()
        a_exif[282] = 300
        a_exif[283] = 150
        a_exif[296] = 2
        self.Image.new("RGB", (240, 160), (255, 255, 255)).save(
            jpg_aniso, format="JPEG", quality=92, exif=a_exif
        )
        out_aniso = self.tmp_dir / "out_aniso"
        m_aniso = render.render_spec(
            {
                "version": 1,
                "base": str(jpg_aniso),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 180, 120], "padding": 0}],
            },
            out_aniso,
            allow_lossy=True,
        )
        self.assertTrue(m_aniso["ok"])
        self.assertEqual(m_aniso["output"]["dpi"], [300.0, 150.0])
        with self.Image.open(out_aniso / "annotated.png") as ann_a:
            self.assertAlmostEqual(ann_a.info["dpi"][0], 300.0, delta=0.2)
            self.assertAlmostEqual(ann_a.info["dpi"][1], 150.0, delta=0.2)

        # BUG-4 render double-check: Pillow getexif()[274] != 1 rejected with exit 2 even if intake passed
        png_ori = self.tmp_dir / "ori6.png"
        ori_exif = self.Image.Exif()
        ori_exif[274] = 6
        self.Image.new("RGB", (120, 80), (255, 255, 255)).save(png_ori, format="PNG", exif=ori_exif)
        fake_pass_gate = intake.evaluate_fidelity_gate(tiff_p)
        with mock.patch.object(intake, "evaluate_fidelity_gate", return_value=fake_pass_gate):
            with self.assertRaises(render.RenderError) as ctx_ori:
                render.render_spec(
                    {
                        "version": 1,
                        "base": str(png_ori),
                        "marks": [{"id": "f1", "type": "frame", "box": [10, 10, 80, 60], "padding": 0}],
                    },
                    self.tmp_dir / "out_ori6",
                )
        self.assertEqual(ctx_ori.exception.exit_code, render.EXIT_GATE_REJECTED)

        # BUG-7 render double-check: multi-frame image (n_frames > 1) rejected with exit 2 even with allow_lossy
        mp_tiff = self.tmp_dir / "multipage.tiff"
        f1 = self.Image.new("RGB", (120, 80), (255, 255, 255))
        f2 = self.Image.new("RGB", (120, 80), (200, 200, 200))
        f1.save(mp_tiff, format="TIFF", save_all=True, append_images=[f2])
        with mock.patch.object(intake, "evaluate_fidelity_gate", return_value=fake_pass_gate):
            with self.assertRaises(render.RenderError) as ctx_mp:
                render.render_spec(
                    {
                        "version": 1,
                        "base": str(mp_tiff),
                        "marks": [{"id": "f1", "type": "frame", "box": [10, 10, 80, 60], "padding": 0}],
                    },
                    self.tmp_dir / "out_mp",
                    allow_lossy=True,
                )
        self.assertEqual(ctx_mp.exception.exit_code, render.EXIT_GATE_REJECTED)

    def test_redact_no_padding_inheritance_and_oob_box_exits_1_and_frame_defaults(self) -> None:
        base_p = self.tmp_dir / "defaults_base.png"
        self.Image.new("RGB", (400, 300), (255, 255, 255)).save(base_p, format="PNG")

        # BUG-8 & BUG-20:
        # - redact MUST NOT inherit defaults.padding or adaptive padding
        # - frame omitting padding inherits defaults.padding (or adaptive when defaults.padding omitted)
        # - frame omitting radius derives radius = max(4, stroke_width * 2) from mark's own stroke_width
        out_d = self.tmp_dir / "out_defaults"
        m = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "defaults": {"padding": [20, 15]},
                "marks": [
                    {"id": "red", "type": "redact", "box": [100, 100, 180, 140], "style": "solid"},
                    {"id": "fr_sw6", "type": "frame", "box": [50, 200, 150, 240], "stroke_width": 6},
                    {"id": "fr_p0", "type": "frame", "box": [220, 200, 320, 240], "padding": 0},
                ],
            },
            out_d,
        )
        self.assertTrue(m["ok"])
        res = json.loads((out_d / "resolved.json").read_text(encoding="utf-8"))
        by_id = {mk["id"]: mk for mk in res["marks"]}
        self.assertEqual(by_id["red"]["render_box"], [100, 100, 180, 140])
        self.assertEqual(by_id["fr_sw6"]["render_box"], [30, 185, 170, 255])
        self.assertEqual(by_id["fr_sw6"]["radius"], 12)
        self.assertEqual(by_id["fr_p0"]["render_box"], [220, 200, 320, 240])

        # Also check adaptive padding when defaults.padding is NOT set (BUG-20)
        out_ad = self.tmp_dir / "out_adaptive"
        m_ad = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {"id": "fr_auto", "type": "frame", "box": [100, 100, 200, 140]},
                    {"id": "hl_auto", "type": "highlight", "box": [100, 180, 200, 220]},
                    {"id": "red_exact", "type": "redact", "box": [250, 100, 310, 140], "style": "solid"},
                ],
            },
            out_ad,
        )
        self.assertTrue(m_ad["ok"])
        res_ad = json.loads((out_ad / "resolved.json").read_text(encoding="utf-8"))
        ad_pad = res_ad["adaptive_defaults"]["padding"]
        ad_by_id = {mk["id"]: mk for mk in res_ad["marks"]}
        self.assertEqual(
            ad_by_id["fr_auto"]["render_box"],
            [100 - ad_pad[0], 100 - ad_pad[1], 200 + ad_pad[0], 140 + ad_pad[1]],
        )
        self.assertEqual(
            ad_by_id["hl_auto"]["render_box"],
            [100 - ad_pad[0], 180 - ad_pad[1], 200 + ad_pad[0], 220 + ad_pad[1]],
        )
        self.assertEqual(ad_by_id["red_exact"]["render_box"], [250, 100, 310, 140])

        # BUG-26: Out-of-bounds box with empty canvas intersection fails with exit 1
        with self.assertRaises(render.RenderError) as ctx_oob:
            render.render_spec(
                {
                    "version": 1,
                    "base": str(base_p),
                    "marks": [{"id": "bad", "type": "redact", "box": [500, 10, 550, 50]}],
                },
                self.tmp_dir / "out_oob",
            )
        self.assertEqual(ctx_oob.exception.exit_code, render.EXIT_ERROR)

    def test_png_trns_colorkey_rendered_and_verified_as_rgba(self) -> None:
        # BUG-9: RGB PNG with tRNS color-key chunk must expand to RGBA in render and audit A channel
        trns_p = self.tmp_dir / "trns_rgb.png"
        img = self.Image.new("RGB", (200, 140), (255, 0, 255))
        self.ImageDraw.Draw(img).rectangle([40, 30, 160, 110], fill=(240, 240, 240))
        img.save(trns_p, format="PNG", transparency=(255, 0, 255))

        out_dir = self.tmp_dir / "out_trns"
        m = render.render_spec(
            {
                "version": 1,
                "base": str(trns_p),
                "marks": [{"id": "f1", "type": "frame", "box": [50, 40, 150, 100], "padding": 0}],
            },
            out_dir,
        )
        self.assertTrue(m["ok"])
        self.assertEqual(m["output"]["mode"], "RGBA")
        self.assertEqual(m["verification"]["channels_checked"], ["R", "G", "B", "A"])

        # Tamper ONLY the alpha channel of a transparent corner pixel (10, 10): 0 -> 1 -> MUST fail exit 6
        tampered_a = self.tmp_dir / "tampered_trns_a.png"
        with self.Image.open(out_dir / "annotated.png") as ann:
            t_img = ann.copy()
            r, g, b, a = t_img.getpixel((10, 10))
            self.assertEqual(a, 0)
            t_img.putpixel((10, 10), (r, g, b, 1))
            t_img.save(tampered_a, format="PNG")

        v = render.verify_output(trns_p, tampered_a, out_dir / "resolved.json")
        self.assertFalse(v["ok"])
        self.assertEqual(v["exit_code"], render.EXIT_VERIFY_FAILED)
        self.assertEqual(v["outside_changed_pixels"], 1)

    def test_dashed_arrow_and_dashed_frame_exact_dirty_mask_and_gap_protection(self) -> None:
        # BUG-10: Diagonal dashed arrow & dashed frame pass verify cleanly AND gaps remain protected!
        base_p = self.tmp_dir / "dash_base.png"
        self.Image.new("RGB", (320, 240), (255, 255, 255)).save(base_p, format="PNG")
        out_dir = self.tmp_dir / "out_dash"
        m = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {
                        "id": "df",
                        "type": "frame",
                        "box": [20, 20, 180, 120],
                        "padding": 0,
                        "stroke_width": 4,
                        "radius": 0,
                        "dashed": True,
                        "dash_pattern": [12, 12],
                    },
                    {
                        "id": "da",
                        "type": "arrow",
                        "from": [40, 210],
                        "to": [280, 140],
                        "stroke_width": 4,
                        "dashed": True,
                        "dash_pattern": [14, 12],
                    },
                ],
            },
            out_dir,
        )
        self.assertTrue(m["ok"])
        self.assertEqual(m["verification"]["outside_changed_pixels"], 0)

        # Find a pixel right on the top edge of the dashed frame that is inside a dash GAP (still white!)
        ann_p = out_dir / "annotated.png"
        with self.Image.open(ann_p) as ann:
            gap_x = None
            for x in range(30, 170):
                if ann.getpixel((x, 21)) == (255, 255, 255):
                    gap_x = x
                    break
            self.assertIsNotNone(gap_x, "Expected to find a dash gap pixel along top border of dashed frame")
            t_img = ann.copy()
            t_img.putpixel((gap_x, 21), (0, 0, 255))
            tampered_gap = self.tmp_dir / "tampered_gap.png"
            t_img.save(tampered_gap, format="PNG")

        v_gap = render.verify_output(base_p, tampered_gap, out_dir / "resolved.json")
        self.assertFalse(v_gap["ok"])
        self.assertEqual(v_gap["exit_code"], render.EXIT_VERIFY_FAILED)
        self.assertEqual(v_gap["outside_changed_pixels"], 1)

    def test_zero_alpha_protection_and_overlapping_spotlight_holes_and_per_mark_isolation(self) -> None:
        base_p = self.tmp_dir / "spot_base.png"
        self.Image.new("RGB", (320, 220), (240, 244, 248)).save(base_p, format="PNG")

        # BUG-11: alpha=0 highlight and dim_alpha=0 spotlight leave 0 dirty pixels (all protected!)
        out_zero = self.tmp_dir / "out_zero"
        m0 = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {"id": "h0", "type": "highlight", "box": [40, 40, 140, 100], "padding": 0, "alpha": 0},
                    {"id": "s0", "type": "spotlight", "holes": [[50, 50, 120, 90]], "dim_alpha": 0},
                ],
            },
            out_zero,
        )
        self.assertTrue(m0["ok"])
        self.assertEqual(m0["verification"]["dirty_mask_pixels"], 0)
        self.assertEqual(m0["verification"]["total_changed_pixels"], 0)

        tampered0 = self.tmp_dir / "tampered_zero.png"
        with self.Image.open(out_zero / "annotated.png") as ann:
            t = ann.copy()
            t.putpixel((80, 70), (255, 0, 0))
            t.save(tampered0, format="PNG")
        v0 = render.verify_output(base_p, tampered0, out_zero / "resolved.json")
        self.assertFalse(v0["ok"])
        self.assertEqual(v0["exit_code"], render.EXIT_VERIFY_FAILED)

        # BUG-13 + BUG-14: Overlapping rounded spotlight holes unioned at 4x + per-mark step isolation
        out_ov = self.tmp_dir / "out_overlap"
        mov = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {
                        "id": "spot_ov",
                        "type": "spotlight",
                        "holes": [[50, 40, 160, 150], [130, 40, 240, 150]],
                        "radius": 16,
                        "dim_alpha": 130,
                    },
                    {
                        # Placed over dimmed exterior with alpha=0 -> true step changed_pixels MUST be 0!
                        "id": "noop_hl",
                        "type": "highlight",
                        "box": [10, 10, 40, 35],
                        "padding": 0,
                        "alpha": 0,
                    },
                ],
            },
            out_ov,
        )
        self.assertTrue(mov["ok"])
        self.assertEqual(mov["verification"]["outside_changed_pixels"], 0)
        pm_map = {p["id"]: p for p in mov["verification"]["per_mark"]}
        self.assertGreater(pm_map["spot_ov"]["changed_pixels"], 0)
        self.assertEqual(pm_map["noop_hl"]["changed_pixels"], 0)
        self.assertTrue(any("noop_hl" in w and "0 visible" in w for w in mov["warnings"]))

        # Pixel right inside the overlap zone (where hole1's rounded corner meets hole2) MUST be 0-changed
        with self.Image.open(out_ov / "annotated.png") as ann_ov:
            self.assertEqual(ann_ov.getpixel((155, 42)), (240, 244, 248))
            t_ov = ann_ov.copy()
            t_ov.putpixel((155, 42), (239, 244, 248))
            t_ov_p = self.tmp_dir / "tampered_ov_hole.png"
            t_ov.save(t_ov_p, format="PNG")
        v_ov = render.verify_output(base_p, t_ov_p, out_ov / "resolved.json")
        self.assertFalse(v_ov["ok"])
        self.assertEqual(v_ov["exit_code"], render.EXIT_VERIFY_FAILED)

        # BUG-10: Standalone verify_output (no step_changed_by_id) matches render per_mark on overlapping marks
        out_ol = self.tmp_dir / "out_overlap_verify"
        m_ol = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {"id": "spot_bg", "type": "spotlight", "holes": [[120, 60, 260, 160]], "dim_alpha": 120},
                    # Redact solid matching spotlight-dimmed exterior? Even simpler: two identical solid redacts!
                    {"id": "r_first", "type": "redact", "box": [20, 20, 90, 70], "style": "solid", "color": "#0F172A"},
                    {"id": "r_dup", "type": "redact", "box": [20, 20, 90, 70], "style": "solid", "color": "#0F172A"},
                ],
            },
            out_ol,
        )
        self.assertTrue(m_ol["ok"])
        v_standalone = render.verify_output(base_p, out_ol / "annotated.png", out_ol / "resolved.json")
        self.assertTrue(v_standalone["ok"])
        pm_render = {p["id"]: p["changed_pixels"] for p in m_ol["verification"]["per_mark"]}
        pm_verify = {p["id"]: p["changed_pixels"] for p in v_standalone["per_mark"]}
        self.assertEqual(pm_render["r_dup"], 0)
        self.assertEqual(pm_verify, pm_render)
        self.assertTrue(any("r_dup" in w for w in v_standalone["warnings"]))

        # BUG-2: Passing unannotated original base as --output on overlapping marks MUST fail exit 6!
        v_spoof = render.verify_output(base_p, base_p, out_ol / "resolved.json")
        self.assertFalse(v_spoof["ok"])
        self.assertEqual(v_spoof["exit_code"], render.EXIT_VERIFY_FAILED)
        self.assertGreater(v_spoof["replay_mismatch_pixels"], 0)

    def test_rgba_highlight_src_over_visible_on_transparent_region(self) -> None:
        # BUG-15: RGBA highlight over transparent (0,0,0,0) pixels must produce visible alpha > 0
        base_p = self.tmp_dir / "trans_hl.png"
        self.Image.new("RGBA", (240, 140), (0, 0, 0, 0)).save(base_p, format="PNG")
        out_dir = self.tmp_dir / "out_trans_hl"
        m = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {
                        "id": "hl_alpha",
                        "type": "highlight",
                        "box": [20, 20, 100, 100],
                        "padding": 0,
                        "color": "#FEF08A",
                        "blend": "alpha",
                        "alpha": 128,
                    },
                    {
                        "id": "hl_auto",
                        "type": "highlight",
                        "box": [130, 20, 210, 100],
                        "padding": 0,
                        "color": "#38BDF8",
                        "blend": "auto",
                    },
                ],
            },
            out_dir,
        )
        self.assertTrue(m["ok"])
        with self.Image.open(out_dir / "annotated.png") as ann:
            px_a = ann.getpixel((60, 60))
            px_auto = ann.getpixel((170, 60))
            self.assertEqual(px_a[3], 128)
            self.assertGreater(px_auto[3], 80)
            # Untouched transparent pixel stays (0, 0, 0, 0)
            self.assertEqual(ann.getpixel((5, 5)), (0, 0, 0, 0))

    def test_grayscale_l_with_gray_icc_never_embeds_gray_icc_in_rgb(self) -> None:
        # BUG-17 Case A: Synthetic unconvertible GRAY ICC -> dropped with manifest note
        gray_bad_p = self.tmp_dir / "gray_bad_icc.png"
        fake_gray_icc = b"\x00" * 16 + b"GRAY" + b"\x00" * 32
        self.Image.new("L", (200, 120), 180).save(gray_bad_p, format="PNG", icc_profile=fake_gray_icc)
        out_bad = self.tmp_dir / "out_gray_drop"
        m_bad = render.render_spec(
            {
                "version": 1,
                "base": str(gray_bad_p),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 140, 90], "padding": 0}],
            },
            out_bad,
        )
        self.assertTrue(m_bad["ok"])
        self.assertEqual(m_bad["output"]["icc_action"], "dropped_mismatched_gray_icc")
        self.assertFalse(m_bad["output"]["has_icc_profile"])
        self.assertTrue(any("ICC" in w for w in m_bad["warnings"]))
        with self.Image.open(out_bad / "annotated.png") as ann:
            self.assertEqual(ann.mode, "RGB")
            self.assertIsNone(ann.info.get("icc_profile"))

        # BUG-14: Non-RGB Lab ICC header on RGB PNG MUST NEVER be passed through verbatim
        lab_icc_p = self.tmp_dir / "rgb_lab_icc.png"
        fake_lab_icc = b"\x00" * 16 + b"Lab " + b"\x00" * 32
        self.Image.new("RGB", (200, 120), (180, 180, 180)).save(
            lab_icc_p, format="PNG", icc_profile=fake_lab_icc
        )
        out_lab = self.tmp_dir / "out_lab_drop"
        m_lab = render.render_spec(
            {
                "version": 1,
                "base": str(lab_icc_p),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 140, 90], "padding": 0}],
            },
            out_lab,
        )
        self.assertTrue(m_lab["ok"])
        self.assertEqual(m_lab["output"]["icc_action"], "dropped_incompatible_icc")
        self.assertFalse(m_lab["output"]["has_icc_profile"])
        with self.Image.open(out_lab / "annotated.png") as ann_lab:
            self.assertIsNone(ann_lab.info.get("icc_profile"))

        # BUG-17 Case B: Real macOS Gray ICC (when present) -> converted to sRGB & embeds RGB ICC
        real_gray_prof = "/System/Library/ColorSync/Profiles/Generic Gray Gamma 2.2 Profile.icc"
        if os.path.isfile(real_gray_prof):
            gray_real_p = self.tmp_dir / "gray_real_icc.png"
            raw_gray_icc = Path(real_gray_prof).read_bytes()
            self.Image.new("L", (200, 120), 180).save(
                gray_real_p, format="PNG", icc_profile=raw_gray_icc
            )
            out_real = self.tmp_dir / "out_gray_srgb"
            m_real = render.render_spec(
                {
                    "version": 1,
                    "base": str(gray_real_p),
                    "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 140, 90], "padding": 0}],
                },
                out_real,
            )
            self.assertTrue(m_real["ok"])
            self.assertEqual(m_real["output"]["icc_action"], "converted_gray_to_srgb")
            with self.Image.open(out_real / "annotated.png") as ann_r:
                out_icc = ann_r.info.get("icc_profile")
                self.assertIsNotNone(out_icc)
                self.assertEqual(out_icc[16:20], b"RGB ")

    def test_cjk_checks_all_distinct_chars_and_numbered_check_crop_names(self) -> None:
        # BUG-18: Verify _font_supports_cjk checks BEYOND the 8th distinct CJK character
        class FakePartialFont:
            def getmask(self, ch: str) -> bytes:
                if ch == "\u0378" or ch == "十":  # 10th distinct CJK char missing -> maps to .notdef
                    return b"NOTDEF"
                return f"GLYPH:{ch}".encode("utf-8")

        twelve_chars = "一二三四五六七八九十甲乙"
        self.assertFalse(render._font_supports_cjk(FakePartialFont(), twelve_chars))
        self.assertTrue(render._font_supports_cjk(FakePartialFont(), "一二三四五六七八九甲乙"))

        # BUG-19: Non-ASCII / Chinese mark IDs produce unique prefixed check files (no overwrite!)
        base_p = self.tmp_dir / "cjk_ids_base.png"
        self.Image.new("RGB", (300, 200), (255, 255, 255)).save(base_p, format="PNG")
        out_ids = self.tmp_dir / "out_cjk_ids"
        m = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {"id": "姓名", "type": "frame", "box": [20, 20, 120, 80], "padding": 0},
                    {"id": "电话", "type": "frame", "box": [140, 100, 260, 160], "padding": 0},
                ],
            },
            out_ids,
        )
        self.assertTrue(m["ok"])
        paths = [c["path"] for c in m["checks"]]
        self.assertEqual(len(paths), 2)
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual(Path(paths[0]).name, "01_mark.png")
        self.assertEqual(Path(paths[1]).name, "02_mark.png")
        self.assertTrue(Path(paths[0]).is_file())
        self.assertTrue(Path(paths[1]).is_file())

    def test_highlight_auto_blend_light_vs_dark(self) -> None:
        light = self.Image.new("RGB", (300, 120), (255, 255, 255))
        self.ImageDraw.Draw(light).rectangle([60, 45, 200, 65], fill=(10, 10, 10))
        light_p = self.tmp_dir / "light.png"
        light.save(light_p, format="PNG")
        m_light = render.render_spec(
            {
                "version": 1,
                "base": str(light_p),
                "marks": [
                    {"id": "hl", "type": "highlight", "box": [40, 30, 240, 85], "padding": 0, "color": "#80DAF7", "blend": "auto"}
                ],
            },
            self.tmp_dir / "out_light",
        )
        self.assertTrue(m_light["ok"])
        res_l = json.loads((self.tmp_dir / "out_light" / "resolved.json").read_text(encoding="utf-8"))
        self.assertEqual(res_l["marks"][0]["resolved_blend"], "multiply")
        self.assertEqual(res_l["marks"][0]["alpha"], 255)
        with self.Image.open(self.tmp_dir / "out_light" / "annotated.png") as ann_l:
            self.assertEqual(ann_l.getpixel((50, 40)), (128, 218, 247))
            self.assertLess(ann_l.getpixel((100, 55))[0], 20)

        dark = self.Image.new("RGB", (300, 120), (22, 27, 34))
        self.ImageDraw.Draw(dark).rectangle([60, 45, 200, 65], fill=(240, 244, 248))
        dark_p = self.tmp_dir / "dark.png"
        dark.save(dark_p, format="PNG")
        m_dark = render.render_spec(
            {
                "version": 1,
                "base": str(dark_p),
                "marks": [
                    {"id": "hl", "type": "highlight", "box": [40, 30, 240, 85], "padding": 0, "color": "#38BDF8", "blend": "auto"}
                ],
            },
            self.tmp_dir / "out_dark",
        )
        self.assertTrue(m_dark["ok"])
        res_d = json.loads((self.tmp_dir / "out_dark" / "resolved.json").read_text(encoding="utf-8"))
        self.assertEqual(res_d["marks"][0]["resolved_blend"], "screen")
        self.assertEqual(res_d["marks"][0]["alpha"], 96)
        with self.Image.open(self.tmp_dir / "out_dark" / "annotated.png") as ann_d:
            txt_px = ann_d.getpixel((100, 55))
            self.assertGreater(txt_px[0], 235)
            self.assertGreater(txt_px[2], 245)
            bg_px = ann_d.getpixel((50, 40))
            self.assertGreater(bg_px[2], 80)

    def test_verify_catches_tampered_rgba_opaque_rgb_frame_interior_spotlight_hole_and_swapped_sha(self) -> None:
        base_rgba = self.Image.new("RGBA", (300, 200), (100, 120, 140, 255))
        base_rgba_p = self.tmp_dir / "base_rgba.png"
        base_rgba.save(base_rgba_p, format="PNG")

        out_rgba = self.tmp_dir / "out_rgba"
        m = render.render_spec(
            {
                "version": 1,
                "base": str(base_rgba_p),
                "marks": [
                    {"id": "f1", "type": "frame", "box": [60, 40, 240, 160], "padding": 0, "stroke_width": 4, "radius": 6}
                ],
            },
            out_rgba,
        )
        self.assertTrue(m["ok"])
        self.assertEqual(m["output"]["mode"], "RGBA")

        ann_path = out_rgba / "annotated.png"
        res_path = out_rgba / "resolved.json"

        # 1. RGBA opaque pixel RGB tampering outside frame -> exit 6
        tampered_ext = self.tmp_dir / "tampered_rgba_ext.png"
        with self.Image.open(ann_path) as img:
            t_img = img.copy()
            r, g, b, a = t_img.getpixel((10, 10))
            t_img.putpixel((10, 10), (r + 1, g, b, a))
            t_img.save(tampered_ext, format="PNG")

        v_ext = render.verify_output(base_rgba_p, tampered_ext, res_path)
        self.assertFalse(v_ext["ok"])
        self.assertEqual(v_ext["exit_code"], render.EXIT_VERIFY_FAILED)
        self.assertEqual(v_ext["outside_changed_pixels"], 1)

        proc = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "verify",
                "--base",
                str(base_rgba_p),
                "--output",
                str(tampered_ext),
                "--resolved",
                str(res_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertFalse(json.loads(proc.stdout)["ok"])

        # BUG-12: Standalone CLI verify rejects swapped base image whose SHA-256 differs -> exit 2
        other_base_p = self.tmp_dir / "other_base.png"
        self.Image.new("RGBA", (300, 200), (101, 120, 140, 255)).save(other_base_p, format="PNG")
        proc_sha = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "verify",
                "--base",
                str(other_base_p),
                "--output",
                str(ann_path),
                "--resolved",
                str(res_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_sha.returncode, 2, proc_sha.stderr)

        # 2. Tamper 1 pixel strictly INSIDE the hollow frame interior -> exit 6
        tampered_in = self.tmp_dir / "tampered_frame_in.png"
        with self.Image.open(ann_path) as img:
            t_img = img.copy()
            r, g, b, a = t_img.getpixel((150, 100))
            t_img.putpixel((150, 100), (r, g + 1, b, a))
            t_img.save(tampered_in, format="PNG")

        v_in = render.verify_output(base_rgba_p, tampered_in, res_path)
        self.assertFalse(v_in["ok"])
        self.assertEqual(v_in["exit_code"], render.EXIT_VERIFY_FAILED)
        self.assertEqual(v_in["outside_changed_pixels"], 1)

        # 3. Tamper 1 pixel strictly INSIDE a spotlight focus hole -> exit 6
        out_spot = self.tmp_dir / "out_spot"
        ms = render.render_spec(
            {
                "version": 1,
                "base": str(base_rgba_p),
                "marks": [
                    {"id": "s1", "type": "spotlight", "holes": [[80, 50, 220, 150]], "radius": 8, "dim_alpha": 120}
                ],
            },
            out_spot,
        )
        self.assertTrue(ms["ok"])
        tampered_hole = self.tmp_dir / "tampered_hole.png"
        with self.Image.open(out_spot / "annotated.png") as img:
            t_img = img.copy()
            r, g, b, a = t_img.getpixel((150, 100))
            t_img.putpixel((150, 100), (r, g, b + 1, a))
            t_img.save(tampered_hole, format="PNG")

        v_hole = render.verify_output(base_rgba_p, tampered_hole, out_spot / "resolved.json")
        self.assertFalse(v_hole["ok"])
        self.assertEqual(v_hole["exit_code"], render.EXIT_VERIFY_FAILED)
        self.assertEqual(v_hole["outside_changed_pixels"], 1)

        # 4. Dimension mismatch -> exit 6
        wrong_sz = self.tmp_dir / "wrong_size.png"
        self.Image.new("RGBA", (299, 200), (100, 120, 140, 255)).save(wrong_sz, format="PNG")
        v_sz = render.verify_output(base_rgba_p, wrong_sz, res_path)
        self.assertFalse(v_sz["ok"])
        self.assertEqual(v_sz["exit_code"], render.EXIT_VERIFY_FAILED)

    def test_metadata_passthrough_dpi_icc_and_rgb_vs_rgba(self) -> None:
        base_rgb = self.Image.new("RGB", (240, 160), (255, 255, 255))
        base_rgb_p = self.tmp_dir / "dpi_base.png"
        fake_icc = b"\x00" * 16 + b"RGB " + b"TEST_ICC_PROFILE"
        base_rgb.save(base_rgb_p, format="PNG", dpi=(144, 144), icc_profile=fake_icc)

        out_rgb = self.tmp_dir / "out_dpi"
        manifest = render.render_spec(
            {
                "version": 1,
                "base": str(base_rgb_p),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 200, 140], "padding": 0}],
            },
            out_rgb,
        )
        self.assertTrue(manifest["ok"])
        self.assertEqual(manifest["output"]["icc_action"], "passthrough")
        with self.Image.open(out_rgb / "annotated.png") as out_img:
            self.assertEqual(out_img.mode, "RGB")
            self.assertIn("dpi", out_img.info)
            self.assertAlmostEqual(out_img.info["dpi"][0], 144.0, delta=0.2)
            self.assertAlmostEqual(out_img.info["dpi"][1], 144.0, delta=0.2)
            self.assertEqual(out_img.info.get("icc_profile"), fake_icc)

    def test_missing_cjk_font_exits_5_while_latin_still_succeeds(self) -> None:
        base_p = self.tmp_dir / "cjk_base.png"
        self.Image.new("RGB", (320, 160), (255, 255, 255)).save(base_p, format="PNG")

        spec_cjk = {
            "version": 1,
            "base": str(base_p),
            "marks": [{"id": "l1", "type": "label", "text": "中文必须有字体", "at": [20, 80]}],
        }
        spec_latin = {
            "version": 1,
            "base": str(base_p),
            "marks": [{"id": "l1", "type": "label", "text": "ASCII Label OK", "at": [20, 80]}],
        }

        with (
            mock.patch.object(render, "MACOS_CJK_FONT_CANDIDATES", ()),
            mock.patch.object(render, "LINUX_CJK_FONT_CANDIDATES", ()),
            mock.patch.object(render, "_discover_macos_asset_pingfang", return_value=[]),
            mock.patch.object(render, "_fc_match_font", return_value=None),
            mock.patch.dict(os.environ, {"ANNOTATE_FONT": ""}, clear=False),
        ):
            with self.assertRaises(render.RenderError) as ctx:
                render.render_spec(spec_cjk, self.tmp_dir / "out_cjk_fail")
            self.assertEqual(ctx.exception.exit_code, render.EXIT_MISSING_DEPENDENCY)

            m_lat = render.render_spec(spec_latin, self.tmp_dir / "out_latin_ok")
            self.assertTrue(m_lat["ok"])

    def test_round2_sub8bit_trns_stale_checks_png_chunks_transparent_label_rgba_mosaic_and_params(self) -> None:
        # BUG-1: 2-bit grayscale PNG with tRNS=1 renders as RGBA preserving (85,85,85,0) & passes verify
        gray2_p = self.tmp_dir / "gray2.png"
        gray2_p.write_bytes(_make_2bit_gray_trns_png(160, 120, trns_val=1))
        out_g2 = self.tmp_dir / "out_gray2"
        m_g2 = render.render_spec(
            {
                "version": 1,
                "base": str(gray2_p),
                "marks": [{"id": "f1", "type": "frame", "box": [30, 30, 130, 90], "padding": 0}],
            },
            out_g2,
        )
        self.assertTrue(m_g2["ok"])
        self.assertEqual(m_g2["output"]["mode"], "RGBA")
        with self.Image.open(out_g2 / "annotated.png") as ann_g2:
            self.assertEqual(ann_g2.getpixel((5, 5)), (85, 85, 85, 0))
            self.assertEqual(ann_g2.getpixel((80, 60)), (255, 255, 255, 255))

        # BUG-2: Re-rendering into same out_dir cleans up stale check crops from previous run
        out_reuse = self.tmp_dir / "out_reuse"
        base_p = self.tmp_dir / "reuse_base.png"
        self.Image.new("RGB", (300, 200), (255, 255, 255)).save(base_p, format="PNG")
        m1 = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {"id": "acct", "type": "frame", "box": [20, 20, 120, 80], "padding": 0},
                    {"id": "phone", "type": "frame", "box": [140, 20, 260, 80], "padding": 0},
                ],
            },
            out_reuse,
        )
        self.assertTrue(m1["ok"])
        old_p1 = Path(m1["checks"][0]["path"])
        old_p2 = Path(m1["checks"][1]["path"])
        old_p2_2x = Path(m1["checks"][1]["path_2x"])
        self.assertTrue(old_p1.is_file() and old_p2.is_file() and old_p2_2x.is_file())

        m2 = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [{"id": "redacted", "type": "redact", "box": [20, 20, 120, 80], "style": "solid"}],
            },
            out_reuse,
        )
        self.assertTrue(m2["ok"])
        self.assertFalse(old_p1.exists())
        self.assertFalse(old_p2.exists())
        self.assertFalse(old_p2_2x.exists())
        self.assertTrue(Path(m2["checks"][0]["path"]).is_file())

        # BUG-5 & BUG-15: PNG gAMA / cHRM / sRGB / cICP chunks preserved in annotated.png AND checks/ crops
        from PIL import PngImagePlugin

        color_p = self.tmp_dir / "color_chunks.png"
        pi = PngImagePlugin.PngInfo()
        pi.add(b"gAMA", struct.pack(">I", 45455))
        pi.add(b"sRGB", b"\x00")
        pi.add(b"cHRM", struct.pack(">8I", 31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000))
        pi.add(b"cICP", b"\x09\x10\x00\x01")
        self.Image.new("RGB", (200, 140), (240, 240, 240)).save(color_p, format="PNG", pnginfo=pi)
        out_cc = self.tmp_dir / "out_chunks"
        m_cc = render.render_spec(
            {
                "version": 1,
                "base": str(color_p),
                "marks": [{"id": "f1", "type": "frame", "box": [20, 20, 150, 100], "padding": 0}],
            },
            out_cc,
        )
        self.assertTrue(m_cc["ok"])
        for target_png in (out_cc / "annotated.png", Path(m_cc["checks"][0]["path"])):
            chunks = _read_png_chunk_types(target_png)
            idat_idx = chunks.index(b"IDAT")
            for tag in (b"gAMA", b"sRGB", b"cHRM", b"cICP"):
                self.assertIn(tag, chunks)
                self.assertLess(chunks.index(tag), idat_idx)

        # BUG-8: Transparent label (bg=None, border=None) protects empty padding pixels from mutation!
        out_tlbl = self.tmp_dir / "out_tlbl"
        m_tl = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {
                        "id": "tl",
                        "type": "label",
                        "text": "Hi",
                        "at": [40, 80],
                        "anchor": "top-left",
                        "bg": None,
                        "border": None,
                        "padding": [20, 20],
                        "font_size": 16,
                    }
                ],
            },
            out_tlbl,
        )
        self.assertTrue(m_tl["ok"])
        # Pixel (42, 82) sits inside the 20px top-left padding of transparent label -> alpha == 0 -> protected!
        tampered_pad = self.tmp_dir / "tampered_tlbl_pad.png"
        with self.Image.open(out_tlbl / "annotated.png") as ann_tl:
            self.assertEqual(ann_tl.getpixel((42, 82)), (255, 255, 255))
            t = ann_tl.copy()
            t.putpixel((42, 82), (255, 0, 0))
            t.save(tampered_pad, format="PNG")
        v_tl = render.verify_output(base_p, tampered_pad, out_tlbl / "resolved.json")
        self.assertFalse(v_tl["ok"])
        self.assertEqual(v_tl["exit_code"], render.EXIT_VERIFY_FAILED)

        # BUG-13 & BUG-19: RGBA mosaic alpha-weighted RGB uses exact integer truncation sum(c*a)//sum(a)
        rgba_mos_p = self.tmp_dir / "rgba_mos.png"
        rm = self.Image.new("RGBA", (120, 80), (255, 255, 255, 255))
        rmd = self.ImageDraw.Draw(rm)
        # Left half of [20,20,40,40) is opaque blue (0,0,255,255); right half is transparent hidden red (255,0,0,0)
        rmd.rectangle([20, 20, 29, 39], fill=(0, 0, 255, 255))
        rmd.rectangle([30, 20, 39, 39], fill=(255, 0, 0, 0))
        # Fully transparent block [60,20,80,40) with hidden green (0,255,0,0) -> must zero RGB to (0,0,0,0)
        rmd.rectangle([60, 20, 79, 39], fill=(0, 255, 0, 0))
        # Half-integer RGB block [20,50,22,52): 2px of (1,10,20,255) + 2px of (2,11,21,255) -> floor = (1,10,20,255)
        rm.putpixel((20, 50), (1, 10, 20, 255))
        rm.putpixel((21, 50), (1, 10, 20, 255))
        rm.putpixel((20, 51), (2, 11, 21, 255))
        rm.putpixel((21, 51), (2, 11, 21, 255))
        rm.save(rgba_mos_p, format="PNG")
        out_rm = self.tmp_dir / "out_rgba_mos"
        m_rm = render.render_spec(
            {
                "version": 1,
                "base": str(rgba_mos_p),
                "marks": [
                    {"id": "m_half", "type": "redact", "box": [20, 20, 40, 40], "style": "mosaic", "block_size": 20},
                    {"id": "m_zero", "type": "redact", "box": [60, 20, 80, 40], "style": "mosaic", "block_size": 20},
                    {"id": "m_trunc", "type": "redact", "box": [20, 50, 22, 52], "style": "mosaic", "block_size": 2},
                ],
            },
            out_rm,
        )
        self.assertTrue(m_rm["ok"])
        with self.Image.open(out_rm / "annotated.png") as ann_rm:
            self.assertEqual(ann_rm.getpixel((25, 25)), (0, 0, 255, 128))
            self.assertEqual(ann_rm.getpixel((65, 25)), (0, 0, 0, 0))
            self.assertEqual(ann_rm.getpixel((20, 50)), (1, 10, 20, 255))

        # BUG-20: Exact even-count median luminance (2px at 100, 2px at 180 -> exact 140.0 -> multiply)
        even_rgb = self.Image.new("RGB", (2, 2))
        even_rgb.putpixel((0, 0), (100, 100, 100))
        even_rgb.putpixel((1, 0), (100, 100, 100))
        even_rgb.putpixel((0, 1), (180, 180, 180))
        even_rgb.putpixel((1, 1), (180, 180, 180))
        self.assertEqual(render._median_luma_of_box(even_rgb, [0, 0, 2, 2]), 140.0)
        self.assertEqual(render._median_luma_of_box(even_rgb.convert("RGBA"), [0, 0, 2, 2]), 140.0)

        # BUG-24: Respect explicit small positive geometry params (head_length=2, block_size=1, narrow max_width)
        out_p24 = self.tmp_dir / "out_params"
        m_p24 = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {"id": "a_small", "type": "arrow", "from": [20, 20], "to": [80, 20], "stroke_width": 1, "head_length": 2, "head_width": 2},
                    {"id": "r_bs1", "type": "redact", "box": [20, 40, 40, 60], "style": "mosaic", "block_size": 1},
                    {"id": "l_nar", "type": "label", "text": "ABCD", "at": [120, 100], "font_size": 16, "padding": [10, 6], "max_width": 24},
                ],
            },
            out_p24,
        )
        self.assertTrue(m_p24["ok"])
        res_p24 = json.loads((out_p24 / "resolved.json").read_text(encoding="utf-8"))
        by_id24 = {mk["id"]: mk for mk in res_p24["marks"]}
        self.assertEqual(by_id24["a_small"]["head_length"], 2)
        self.assertEqual(by_id24["a_small"]["head_width"], 2)
        self.assertEqual(by_id24["r_bs1"]["block_size"], 1)
        # Inner max_content_w = 24 - 20 = 4px -> wraps each character to its own line!
        self.assertGreaterEqual(len(by_id24["l_nar"]["lines"]), 4)

    def test_round3_stale_cleanup_relocated_case_perm_luma_consistency_unclipped_label_and_decoder_exit5(self) -> None:
        base_p = self.tmp_dir / "r3_base.png"
        self.Image.new("RGB", (260, 180), (255, 255, 255)).save(base_p, format="PNG")

        # BUG-3: Relocated output directory still cleans up stale check crops via basename mapping
        out_a = self.tmp_dir / "reloc_a"
        m_a = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [{"id": "old_secret", "type": "frame", "box": [20, 20, 100, 80], "padding": 0}],
            },
            out_a,
        )
        self.assertTrue(m_a["ok"])
        out_b = self.tmp_dir / "reloc_b"
        out_a.rename(out_b)
        self.assertTrue((out_b / "checks" / "01_old_secret.png").is_file())
        m_b = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [{"id": "new_red", "type": "redact", "box": [20, 20, 100, 80], "style": "solid"}],
            },
            out_b,
        )
        self.assertTrue(m_b["ok"])
        self.assertFalse((out_b / "checks" / "01_old_secret.png").exists())
        self.assertFalse((out_b / "checks" / "01_old_secret@2x.png").exists())
        self.assertTrue((out_b / "checks" / "01_new_red.png").is_file())

        # BUG-9: Case-variant ID ('User' -> 'user') MUST NOT self-delete newly written crop on macOS!
        out_case = self.tmp_dir / "out_case"
        render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [{"id": "User", "type": "frame", "box": [20, 20, 100, 80], "padding": 0}],
            },
            out_case,
        )
        m_lower = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [{"id": "user", "type": "frame", "box": [20, 20, 100, 80], "padding": 0}],
            },
            out_case,
        )
        self.assertTrue(m_lower["ok"])
        self.assertTrue(Path(m_lower["checks"][0]["path"]).is_file())
        self.assertTrue(Path(m_lower["checks"][0]["path_2x"]).is_file())

        # BUG-4: PermissionError removing stale crop fails exit 1 AND preserves previous manifest.json!
        out_perm = self.tmp_dir / "out_perm"
        render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [{"id": "stale_id", "type": "frame", "box": [20, 20, 100, 80], "padding": 0}],
            },
            out_perm,
        )
        old_manifest_text = (out_perm / "manifest.json").read_text(encoding="utf-8")
        real_unlink = Path.unlink

        def fail_stale_unlink(path_self: Path, *args, **kwargs):
            if "stale_id" in path_self.name:
                raise PermissionError("Locked stale crop")
            return real_unlink(path_self, *args, **kwargs)

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_stale_unlink):
            with self.assertRaises(render.RenderError) as ctx_perm:
                render.render_spec(
                    {
                        "version": 1,
                        "base": str(base_p),
                        "marks": [{"id": "fresh_id", "type": "frame", "box": [30, 30, 120, 90], "padding": 0}],
                    },
                    out_perm,
                )
        self.assertEqual(ctx_perm.exception.exit_code, render.EXIT_ERROR)
        self.assertIn("stale_id", str(ctx_perm.exception))
        # Old manifest MUST remain intact so retry can still clean up stale_id!
        self.assertEqual((out_perm / "manifest.json").read_text(encoding="utf-8"), old_manifest_text)

        # BUG-17: RGB and RGBA yield identical BT.601 luma for #00EE00 (both == 140.0 -> multiply!)
        g_rgb = self.Image.new("RGB", (20, 20), (0, 238, 0))
        g_rgba = self.Image.new("RGBA", (20, 20), (0, 238, 0, 255))
        luma_rgb = render._median_luma_of_box(g_rgb, [0, 0, 20, 20])
        luma_rgba = render._median_luma_of_box(g_rgba, [0, 0, 20, 20])
        self.assertEqual(luma_rgb, luma_rgba)
        self.assertEqual(luma_rgb, 140.0)

        # BUG-18: Transparent borderless label (bg=None, border=None, padding=0) does NOT clip 'W' corners
        out_w_r6 = self.tmp_dir / "out_w_r6"
        out_w_r0 = self.tmp_dir / "out_w_r0"
        m_r6 = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {
                        "id": "w_lbl",
                        "type": "label",
                        "text": "W",
                        "at": [40, 40],
                        "anchor": "top-left",
                        "bg": None,
                        "border": None,
                        "padding": 0,
                        "radius": 10,
                        "font_size": 24,
                    }
                ],
            },
            out_w_r6,
        )
        m_r0 = render.render_spec(
            {
                "version": 1,
                "base": str(base_p),
                "marks": [
                    {
                        "id": "w_lbl",
                        "type": "label",
                        "text": "W",
                        "at": [40, 40],
                        "anchor": "top-left",
                        "bg": None,
                        "border": None,
                        "padding": 0,
                        "radius": 0,
                        "font_size": 24,
                    }
                ],
            },
            out_w_r0,
        )
        self.assertTrue(m_r6["ok"] and m_r0["ok"])
        with self.Image.open(out_w_r6 / "annotated.png") as a6, self.Image.open(out_w_r0 / "annotated.png") as a0:
            self.assertEqual(a6.tobytes(), a0.tobytes())

        # BUG-5: Check orientation BEFORE b_img.load() (even if load() clears orientation!)
        ori_tiff = self.tmp_dir / "ori6.tiff"
        ex = self.Image.Exif()
        ex[274] = 6
        self.Image.new("RGB", (80, 60), (255, 255, 255)).save(ori_tiff, format="TIFF", exif=ex)
        fake_pass = intake.evaluate_fidelity_gate(base_p)
        call_order: list[str] = []
        orig_load = self.Image.Image.load

        def tracking_load(im_self):
            call_order.append("load")
            return orig_load(im_self)

        with (
            mock.patch.object(intake, "evaluate_fidelity_gate", return_value=fake_pass),
            mock.patch.object(self.Image.Image, "load", autospec=True, side_effect=tracking_load),
        ):
            with self.assertRaises(render.RenderError) as ctx_o5:
                render.render_spec(
                    {
                        "version": 1,
                        "base": str(ori_tiff),
                        "marks": [{"id": "f1", "type": "frame", "box": [10, 10, 50, 40], "padding": 0}],
                    },
                    self.tmp_dir / "out_ori5",
                )
        self.assertEqual(ctx_o5.exception.exit_code, render.EXIT_GATE_REJECTED)
        self.assertEqual(call_order, [], "Orientation check must reject BEFORE calling img.load()!")

        # BUG-11: Missing libtiff WebP decoder OSError translates to EXIT_MISSING_DEPENDENCY (5)
        with mock.patch.object(self.Image.Image, "load", side_effect=OSError("decoder error -2")):
            with self.assertRaises(render.RenderError) as ctx_d5:
                render.render_spec(
                    {
                        "version": 1,
                        "base": str(base_p),
                        "marks": [{"id": "f1", "type": "frame", "box": [10, 10, 80, 60], "padding": 0}],
                    },
                    self.tmp_dir / "out_dec5",
                )
        self.assertEqual(ctx_d5.exception.exit_code, render.EXIT_MISSING_DEPENDENCY)

    def test_cli_render_lossy_gate_and_missing_pil(self) -> None:
        jpg_path = self.tmp_dir / "lossy.jpg"
        self.Image.new("RGB", (300, 200), (255, 255, 255)).save(jpg_path, format="JPEG", quality=85)
        spec_path = self.tmp_dir / "spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "base": str(jpg_path),
                    "marks": [{"id": "f1", "type": "frame", "box": [30, 30, 200, 120], "padding": 0}],
                }
            ),
            encoding="utf-8",
        )

        p_rej = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "render",
                "--spec",
                str(spec_path),
                "--out-dir",
                str(self.tmp_dir / "out_rej"),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_rej.returncode, 2, p_rej.stderr)

        p_ok = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "render",
                "--spec",
                str(spec_path),
                "--out-dir",
                str(self.tmp_dir / "out_waived"),
                "--allow-lossy",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        data = json.loads(p_ok.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["gate"]["waived"])

        blocker = self.tmp_dir / "no_pil"
        (blocker / "PIL").mkdir(parents=True)
        (blocker / "PIL" / "__init__.py").write_text(
            "raise ImportError('Simulated missing Pillow')\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(blocker) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        p_nopil = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "render",
                "--spec",
                str(spec_path),
                "--out-dir",
                str(self.tmp_dir / "out_nopil"),
                "--allow-lossy",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p_nopil.returncode, 5, p_nopil.stderr)
        self.assertIn("pip install pillow", p_nopil.stderr.lower())


if __name__ == "__main__":
    unittest.main()

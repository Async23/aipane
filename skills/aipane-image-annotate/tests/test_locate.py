#!/usr/bin/env python3
"""Offline unit tests for locate.py (pure-stdlib geometry + Pillow diff/snap pixel tests)."""

from __future__ import annotations

import importlib.util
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

import locate  # noqa: E402

# Detect Pillow without importing PIL at module load time (preserves stdlib-only discovery tests)
HAS_PIL = importlib.util.find_spec("PIL") is not None
REQUIRE_PIL = os.environ.get("AIPANE_IMAGE_ANNOTATE_REQUIRE_PIL") == "1"


def _resampling(image_mod, name: str):
    return getattr(getattr(image_mod, "Resampling", image_mod), name)


def _load_test_font(image_font_mod, size: int = 20):
    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ):
        if os.path.isfile(p):
            try:
                return image_font_mod.truetype(p, size)
            except Exception:
                continue
    try:
        return image_font_mod.load_default(size=size)
    except TypeError:
        return image_font_mod.load_default()


def _make_sub8bit_gray_trns_png(bit_depth: int, trns_val: int, rows: list[list[int]]) -> bytes:
    """Build a valid 1/2/4-bit grayscale PNG with a `tRNS` chunk using pure stdlib."""
    h = len(rows)
    w = len(rows[0])
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, bit_depth, 0, 0, 0, 0)
    trns = struct.pack(">H", trns_val)
    raw = bytearray()
    for row in rows:
        raw.append(0)  # filter=0
        bits: list[int] = []
        for p in row:
            for b in range(bit_depth - 1, -1, -1):
                bits.append((p >> b) & 1)
        while len(bits) % 8:
            bits.append(0)
        for i in range(0, len(bits), 8):
            byte = 0
            for b in bits[i : i + 8]:
                byte = (byte << 1) | b
            raw.append(byte)
    idat = zlib.compress(bytes(raw))
    return sig + chunk(b"IHDR", ihdr) + chunk(b"tRNS", trns) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class LocateStdlibTests(unittest.TestCase):
    """Pure stdlib tests — run unconditionally without Pillow."""

    def test_parse_box_arg_valid_and_invalid(self) -> None:
        self.assertEqual(locate.parse_box_arg("10,20,100,200"), [10, 20, 100, 200])
        self.assertEqual(locate.parse_box_arg("[ 5, 10, 50, 60 ]"), [5, 10, 50, 60])

        for bad in ("10,20,30", "10,20,10,40", "10,40,30,20", "a,b,c,d"):
            with self.assertRaises(locate.LocateError) as ctx:
                locate.parse_box_arg(bad)
            self.assertEqual(ctx.exception.exit_code, locate.EXIT_ERROR)

    def test_validate_aspect_ratio_tolerance_and_exact_1_percent_boundary(self) -> None:
        info = locate.validate_aspect_ratio((640, 400), (400, 250))
        self.assertAlmostEqual(info["sx"], 1.6, places=6)
        self.assertAlmostEqual(info["sy"], 1.6, places=6)
        self.assertAlmostEqual(info["rel_diff"], 0.0, places=6)

        # BUG-22: Exact 1% boundary (1010x500 vs 1000x500 -> rel_diff == 1/100 == 0.01) MUST pass
        exact = locate.validate_aspect_ratio((1000, 500), (1010, 500), tol=0.01)
        self.assertAlmostEqual(exact["rel_diff"], 0.01, places=9)

        # Just above 1% (1011x500 vs 1000x500) -> EXIT_ALIGNMENT_FAILED (4)
        with self.assertRaises(locate.LocateError) as ctx_over:
            locate.validate_aspect_ratio((1000, 500), (1011, 500), tol=0.01)
        self.assertEqual(ctx_over.exception.exit_code, locate.EXIT_ALIGNMENT_FAILED)

        # Clearly mismatched -> EXIT_ALIGNMENT_FAILED (4)
        with self.assertRaises(locate.LocateError) as ctx:
            locate.validate_aspect_ratio((640, 400), (400, 300), tol=0.01)
        self.assertEqual(ctx.exception.exit_code, locate.EXIT_ALIGNMENT_FAILED)

    def test_clamp_box_empty_canvas_intersection_exits_1(self) -> None:
        # Partial intersection clips cleanly
        self.assertEqual(locate.clamp_box([-20, 10, 50, 40], (200, 100)), [0, 10, 50, 40])
        self.assertEqual(locate.clamp_box([150, 80, 250, 130], (200, 100)), [150, 80, 200, 100])

        # BUG-26: Empty intersection MUST raise exit code 1 (never clamp to 1px edge strip)
        for oob in ([200, 10, 260, 50], [300, 10, 350, 50], [-40, 10, 0, 50], [10, 120, 50, 150]):
            with self.assertRaises(locate.LocateError) as ctx:
                locate.clamp_box(oob, (200, 100))
            self.assertEqual(ctx.exception.exit_code, locate.EXIT_ERROR)

    def test_map_box_to_base_and_norm_mapping(self) -> None:
        mapped = locate.map_box_to_base([100, 50, 200, 100], (400, 250), (640, 400))
        self.assertEqual(mapped, [160, 80, 320, 160])

        with self.assertRaises(locate.LocateError) as ctx:
            locate.map_box_to_base([10, 10, 50, 50], (400, 300), (640, 400))
        self.assertEqual(ctx.exception.exit_code, locate.EXIT_ALIGNMENT_FAILED)

        px = locate.norm_to_pixel_box([0.25, 0.5, 0.75, 1.0], (800, 400))
        self.assertEqual(px, [200, 200, 600, 400])

        pt = locate.norm_to_pixel_point([0.5, 0.25], (800, 400))
        self.assertEqual(pt, [400, 100])

        for bad_norm in ([-0.1, 0.0, 0.5, 0.5], [0.2, 0.2, 1.2, 0.5], [0.6, 0.2, 0.4, 0.5]):
            with self.assertRaises(locate.LocateError) as ctx2:
                locate.norm_to_pixel_box(bad_norm, (800, 400))
            self.assertEqual(ctx2.exception.exit_code, locate.EXIT_ALIGNMENT_FAILED)

    def test_expand_and_apply_padding(self) -> None:
        self.assertEqual(locate.expand_padding(8), (8, 8, 8, 8))
        self.assertEqual(locate.expand_padding([9, 6]), (9, 6, 9, 6))
        self.assertEqual(locate.expand_padding([1, 2, 3, 4]), (1, 2, 3, 4))
        self.assertEqual(locate.expand_padding(None, (5, 3)), (5, 3, 5, 3))

        padded = locate.apply_padding([4, 4, 98, 98], (10, 10, 10, 10), (100, 100))
        self.assertEqual(padded, [0, 0, 100, 100])

    def test_group_alignment_and_same_column_anti_overlap(self) -> None:
        items = [
            {"id": "a", "box": [120, 50, 300, 70], "group": "col"},
            {"id": "b", "box": [110, 120, 340, 150], "group": "col"},
        ]
        groups = {"col": {"align_left": True, "align_right": True, "equal_height": True}}
        aligned, warns = locate.apply_group_alignment(items, groups, (500, 300))
        self.assertEqual(warns, [])
        self.assertEqual(aligned[0]["box"][0], 110)
        self.assertEqual(aligned[1]["box"][0], 110)
        self.assertEqual(aligned[0]["box"][2], 340)
        self.assertEqual(aligned[1]["box"][2], 340)
        self.assertEqual(aligned[0]["box"][3] - aligned[0]["box"][1], 30)
        self.assertEqual(aligned[1]["box"][3] - aligned[1]["box"][1], 30)

        tight = [
            {"id": "r1", "box": [100, 100, 300, 114], "group": "tight"},
            {"id": "r2", "box": [105, 116, 290, 156], "group": "tight"},
        ]
        aligned_t, warns_t = locate.apply_group_alignment(
            tight, {"tight": {"align_left": True, "equal_height": True}}, (500, 300)
        )
        self.assertLessEqual(aligned_t[0]["box"][3], aligned_t[1]["box"][1])
        self.assertLessEqual(aligned_t[0]["box"][1], 100)
        self.assertGreaterEqual(aligned_t[0]["box"][3], 114)
        self.assertLessEqual(aligned_t[1]["box"][1], 116)
        self.assertGreaterEqual(aligned_t[1]["box"][3], 156)
        self.assertTrue(any("overlap" in w for w in warns_t))

        layered = [
            {"id": "hl", "box": [115, 278, 453, 301], "raw_box": [124, 285, 444, 294], "group": "models"},
            {"id": "fr", "box": [115, 278, 185, 301], "raw_box": [124, 285, 176, 294], "group": "models"},
        ]
        aligned_l, warns_l = locate.apply_group_alignment(
            layered, {"models": {"align_left": True, "equal_height": True}}, (800, 500)
        )
        self.assertEqual(warns_l, [])
        self.assertEqual(aligned_l[0]["box"], [115, 278, 453, 301])
        self.assertEqual(aligned_l[1]["box"], [115, 278, 185, 301])

        # BUG-19: Pre-padding raw_box separates adjacent rows even when padded boxes already overlap!
        padded_adjacent = [
            {"id": "row1", "raw_box": [100, 100, 300, 114], "box": [91, 94, 309, 120], "group": "rows"},
            {"id": "row2", "raw_box": [100, 122, 300, 146], "box": [91, 116, 309, 152], "group": "rows"},
        ]
        aligned_adj, warns_adj = locate.apply_group_alignment(
            padded_adjacent, {"rows": {"align_left": True, "equal_height": True}}, (500, 300)
        )
        self.assertLessEqual(aligned_adj[0]["box"][3], aligned_adj[1]["box"][1])
        self.assertGreaterEqual(aligned_adj[0]["box"][3], 114)
        self.assertLessEqual(aligned_adj[1]["box"][1], 122)
        self.assertTrue(any("overlap" in w for w in warns_adj))


@unittest.skipUnless(HAS_PIL or REQUIRE_PIL, "Pillow not installed")
class LocatePillowTests(unittest.TestCase):
    """Pixel-level proposal detection & ink snapping tests (require Pillow)."""

    def setUp(self) -> None:
        self.assertTrue(
            HAS_PIL,
            "AIPANE_IMAGE_ANNOTATE_REQUIRE_PIL=1 requires Pillow to be installed",
        )
        from PIL import Image, ImageDraw, ImageFont

        self.Image = Image
        self.ImageDraw = ImageDraw
        self.ImageFont = ImageFont
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_propose_cross_size_red_pen_jpeg_and_snap_light_theme(self) -> None:
        base = self.Image.new("RGB", (640, 400), (255, 255, 255))
        d = self.ImageDraw.Draw(base)
        for rx in range(40, 580, 14):
            d.rectangle([rx, 40, rx + 8, 56], fill=(24, 28, 36))
            d.rectangle([rx, 280, rx + 8, 296], fill=(24, 28, 36))
        d.rectangle([160, 120, 319, 151], fill=(20, 24, 32))

        base_path = self.tmp_dir / "base_light.png"
        base.save(base_path, format="PNG")

        sketch = base.resize((400, 250), _resampling(self.Image, "BILINEAR"))
        sd = self.ImageDraw.Draw(sketch)
        sd.rounded_rectangle([92, 67, 208, 103], radius=5, outline=(220, 38, 38), width=3)
        sketch_path = self.tmp_dir / "sketch_light.jpg"
        sketch.save(sketch_path, format="JPEG", quality=85, subsampling=2)

        res = locate.propose_regions(base_path, sketch_path)
        self.assertAlmostEqual(res["scale"]["sx"], 1.6, places=4)
        self.assertAlmostEqual(res["scale"]["sy"], 1.6, places=4)
        self.assertEqual(len(res["proposals"]), 1)

        prop = res["proposals"][0]
        self.assertEqual(prop["kind_guess"], "frame")
        r, g, b = prop["dominant_rgb"]
        self.assertGreater(r, 170)
        self.assertLess(g, 90)
        self.assertLess(b, 90)

        bx0, by0, bx1, by1 = prop["bbox"]
        self.assertLessEqual(bx0, 155)
        self.assertLessEqual(by0, 115)
        self.assertGreaterEqual(bx1, 325)
        self.assertGreaterEqual(by1, 158)

        snapped = locate.snap_region(base, prop["bbox"], mode="ink-union", search_pad=0)
        self.assertTrue(snapped["snapped"])
        self.assertEqual(snapped["snapped_box"], [160, 120, 320, 152])
        self.assertEqual(snapped["bg_rgb"], [255, 255, 255])

    def test_propose_dark_theme_light_gray_pen_jpeg(self) -> None:
        base = self.Image.new("RGB", (640, 400), (22, 27, 34))
        d = self.ImageDraw.Draw(base)
        for rx in range(40, 560, 16):
            d.rectangle([rx, 50, rx + 9, 64], fill=(230, 237, 243))
        d.rectangle([200, 160, 400, 188], fill=(230, 237, 243))
        base_path = self.tmp_dir / "base_dark.png"
        base.save(base_path, format="PNG")

        sketch = base.resize((400, 250), _resampling(self.Image, "BILINEAR"))
        sd = self.ImageDraw.Draw(sketch)
        sd.rounded_rectangle([118, 94, 258, 124], radius=4, outline=(175, 180, 188), width=3)
        sketch_path = self.tmp_dir / "sketch_dark.jpg"
        sketch.save(sketch_path, format="JPEG", quality=85, subsampling=2)

        res = locate.propose_regions(base_path, sketch_path)
        self.assertEqual(len(res["proposals"]), 1)
        prop = res["proposals"][0]
        self.assertEqual(prop["kind_guess"], "frame")
        snapped = locate.snap_region(base, prop["bbox"], mode="ink-union", search_pad=0)
        self.assertTrue(snapped["snapped"])
        self.assertEqual(snapped["snapped_box"], [200, 160, 401, 189])
        self.assertEqual(snapped["bg_rgb"], [22, 27, 34])

    def test_propose_large_pale_highlight_and_long_screenshot_and_transparent_base(self) -> None:
        # BUG-23: Large pale yellow highlight (#FFF8CC) covering ~20% of image must NOT blow out noise floor
        base = self.Image.new("RGB", (500, 400), (255, 255, 255))
        base_path = self.tmp_dir / "pale_base.png"
        base.save(base_path, format="PNG")
        sk_pale = base.copy()
        self.ImageDraw.Draw(sk_pale).rectangle([50, 100, 450, 200], fill=(255, 248, 204))
        sk_pale_path = self.tmp_dir / "pale_sk.jpg"
        sk_pale.save(sk_pale_path, format="JPEG", quality=88)
        res_pale = locate.propose_regions(base_path, sk_pale_path)
        self.assertEqual(len(res_pale["proposals"]), 1)
        self.assertEqual(res_pale["proposals"][0]["kind_guess"], "highlight")

        # BUG-22: Tall long screenshot (260x8000) identical base/sketch must NOT fail internal rounding AR check
        long_base = self.Image.new("RGB", (260, 8000), (255, 255, 255))
        long_base_p = self.tmp_dir / "long_base.png"
        long_base.save(long_base_p, format="PNG")
        long_sk = long_base.copy()
        self.ImageDraw.Draw(long_sk).rounded_rectangle(
            [40, 1200, 220, 1340], radius=8, outline=(220, 38, 38), width=5
        )
        long_sk_p = self.tmp_dir / "long_sk.jpg"
        long_sk.save(long_sk_p, format="JPEG", quality=85)
        res_long = locate.propose_regions(long_base_p, long_sk_p)
        self.assertEqual(len(res_long["proposals"]), 1)
        lb = res_long["proposals"][0]["bbox"]
        self.assertLessEqual(abs(lb[1] - 1200), 12)
        self.assertLessEqual(abs(lb[3] - 1340), 12)

        # BUG-21: Transparent RGBA base flattened onto white viewer backdrop in sketch
        rgba_base = self.Image.new("RGBA", (400, 250), (0, 0, 0, 0))
        self.ImageDraw.Draw(rgba_base).rectangle([80, 90, 240, 130], fill=(20, 24, 32, 255))
        rgba_base_p = self.tmp_dir / "rgba_base.png"
        rgba_base.save(rgba_base_p, format="PNG")
        viewer_bg = self.Image.new("RGBA", (400, 250), (255, 255, 255, 255))
        sk_rgba = self.Image.alpha_composite(viewer_bg, rgba_base).convert("RGB")
        self.ImageDraw.Draw(sk_rgba).rounded_rectangle(
            [70, 80, 250, 140], radius=6, outline=(220, 38, 38), width=3
        )
        sk_rgba_p = self.tmp_dir / "sk_rgba.jpg"
        sk_rgba.save(sk_rgba_p, format="JPEG", quality=88)
        res_rgba = locate.propose_regions(rgba_base_p, sk_rgba_p)
        self.assertEqual(len(res_rgba["proposals"]), 1)
        self.assertEqual(res_rgba["proposals"][0]["kind_guess"], "frame")

    def test_propose_highlight_and_aspect_mismatch_and_exif_transpose(self) -> None:
        base = self.Image.new("RGB", (640, 400), (255, 255, 255))
        base_path = self.tmp_dir / "base.png"
        base.save(base_path, format="PNG")

        sk_hl = base.resize((400, 250), _resampling(self.Image, "LANCZOS"))
        self.ImageDraw.Draw(sk_hl).rectangle([80, 90, 240, 125], fill=(128, 218, 247))
        sk_hl_path = self.tmp_dir / "sk_hl.jpg"
        sk_hl.save(sk_hl_path, format="JPEG", quality=88)
        res = locate.propose_regions(base_path, sk_hl_path)
        self.assertEqual(len(res["proposals"]), 1)
        self.assertEqual(res["proposals"][0]["kind_guess"], "highlight")

        bad_sk = self.Image.new("RGB", (400, 300), (255, 255, 255))
        bad_path = self.tmp_dir / "bad_ar.jpg"
        bad_sk.save(bad_path, format="JPEG", quality=85)
        with self.assertRaises(locate.LocateError) as ctx:
            locate.propose_regions(base_path, bad_path)
        self.assertEqual(ctx.exception.exit_code, locate.EXIT_ALIGNMENT_FAILED)

        rotated = sk_hl.rotate(90, expand=True)
        exif = self.Image.Exif()
        exif[0x0112] = 6
        rot_path = self.tmp_dir / "sk_exif6.jpg"
        rotated.save(rot_path, format="JPEG", quality=88, exif=exif)
        res_rot = locate.propose_regions(base_path, rot_path)
        self.assertEqual(res_rot["sketch"]["width"], 400)
        self.assertEqual(res_rot["sketch"]["height"], 250)
        self.assertEqual(len(res_rot["proposals"]), 1)

    def test_snap_panel_seam_with_default_search_pad_light_and_dark_themes(self) -> None:
        # BUG-24: Default search_pad (None -> ~8px) crosses panel seam at x=100;
        # foreign adjacent panel must be excluded from ink mask & line projection!
        img = self.Image.new("RGB", (400, 200), (255, 255, 255))
        d = self.ImageDraw.Draw(img)
        d.rectangle([0, 0, 99, 199], fill=(30, 41, 59))
        # Target ink inside light panel close to sidebar seam (x=112..210)
        d.rectangle([112, 80, 209, 103], fill=(15, 23, 42))

        res_union = locate.snap_region(img, [104, 72, 220, 112], mode="ink-union")
        self.assertTrue(res_union["snapped"])
        self.assertEqual(res_union["bg_rgb"], [255, 255, 255])
        self.assertEqual(res_union["snapped_box"], [112, 80, 210, 104])

        res_line = locate.snap_region(img, [104, 72, 220, 112], mode="ink-line")
        self.assertTrue(res_line["snapped"])
        self.assertEqual(res_line["snapped_box"], [112, 80, 210, 104])

        # Invert: target inside dark sidebar close to light main panel seam (default search_pad)
        d.rectangle([20, 80, 88, 103], fill=(241, 245, 249))
        res_dark = locate.snap_region(img, [12, 72, 95, 112], mode="ink-union")
        self.assertTrue(res_dark["snapped"])
        self.assertEqual(res_dark["bg_rgb"], [30, 41, 59])
        self.assertEqual(res_dark["snapped_box"], [20, 80, 89, 104])

        # Also test ink-token on real text placed right beside the dark sidebar with default search_pad
        sb_txt = self.Image.new("RGB", (400, 120), (255, 255, 255))
        td = self.ImageDraw.Draw(sb_txt)
        td.rectangle([0, 0, 99, 119], fill=(30, 41, 59))
        font = _load_test_font(self.ImageFont, 20)
        td.text((108, 45), "Claude   Sonnet   v4", fill=(15, 23, 42), font=font)
        res_tok = locate.snap_region(sb_txt, [104, 40, 180, 72], mode="ink-token")
        self.assertTrue(res_tok["snapped"])
        self.assertEqual(res_tok["bg_rgb"], [255, 255, 255])
        self.assertGreaterEqual(res_tok["snapped_box"][0], 106)
        self.assertEqual(len(res_tok["tokens"]), 3)

        # BUG-17: Empty selection next to dark sidebar MUST return snapped=False (not jump to sidebar!)
        empty_sb = self.Image.new("RGB", (300, 120), (255, 255, 255))
        self.ImageDraw.Draw(empty_sb).rectangle([0, 0, 99, 119], fill=(30, 41, 59))
        res_empty = locate.snap_region(empty_sb, [104, 40, 180, 72], mode="ink-union")
        self.assertFalse(res_empty["snapped"])
        self.assertEqual(res_empty["ink_pixels"], 0)
        self.assertEqual(res_empty["snapped_box"], [104, 40, 180, 72])

        # BUG-12: ink-token box crossing 1px INTO the dark sidebar (x=99 vs sidebar x<100)
        # MUST keep sidebar excluded throughout full-line scan and vertical re-projection!
        res_cross = locate.snap_region(sb_txt, [99, 40, 180, 72], mode="ink-token")
        self.assertTrue(res_cross["snapped"])
        self.assertEqual(res_cross["bg_rgb"], [255, 255, 255])
        self.assertGreaterEqual(res_cross["snapped_box"][0], 106)
        self.assertEqual(len(res_cross["tokens"]), 3)

    def test_decode_sub8bit_grayscale_trns_and_premultiplied_rgba_snap(self) -> None:
        # BUG-1: 2-bit grayscale PNG with tRNS=1 -> sample 1 decodes as (85, 85, 85, 0)
        rows = [[1] * 40 for _ in range(30)]
        for y in range(10, 20):
            for x in range(12, 28):
                rows[y][x] = 0  # opaque black target on transparent sample-1 bg
        png_2bit = self.tmp_dir / "gray2_trns.png"
        png_2bit.write_bytes(_make_sub8bit_gray_trns_png(2, 1, rows))
        with self.Image.open(png_2bit) as im:
            im.load()
            dec, has_a = locate.decode_image_with_transparency(im, source_path=png_2bit)
        self.assertTrue(has_a)
        self.assertEqual(dec.mode, "RGBA")
        self.assertEqual(dec.getpixel((0, 0)), (85, 85, 85, 0))
        self.assertEqual(dec.getpixel((15, 15)), (0, 0, 0, 255))
        res_2bit = locate.snap_region(png_2bit, [8, 6, 32, 24], mode="ink-union")
        self.assertTrue(res_2bit["snapped"])
        self.assertEqual(res_2bit["snapped_box"], [12, 10, 28, 20])

        # BUG-16: Premultiplied RGBA snap ignores hidden RGB noise in alpha==0 pixels
        noisy_rgba = self.Image.new("RGBA", (240, 120), (0, 0, 0, 0))
        pix = noisy_rgba.load()
        for y in range(120):
            for x in range(240):
                pix[x, y] = (255, 0, 0, 0) if (x + y) % 2 == 0 else (0, 255, 128, 0)
        self.ImageDraw.Draw(noisy_rgba).rectangle([60, 40, 159, 69], fill=(0, 0, 0, 255))
        res_pm = locate.snap_region(noisy_rgba, [50, 30, 170, 80], mode="ink-union")
        self.assertTrue(res_pm["snapped"])
        self.assertEqual(res_pm["snapped_box"], [60, 40, 160, 70])
        self.assertEqual(res_pm["bg_rgba"], [0, 0, 0, 0])

        # BUG-25: CLI snap accepts negative signed coordinates (`--box -5,30,170,80`)
        p_img = self.tmp_dir / "rgba_black.png"
        noisy_rgba.save(p_img, format="PNG")
        proc = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "snap",
                "--base",
                str(p_img),
                "--box",
                "-5,30,170,80",
                "--mode",
                "ink-union",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["snapped"])
        self.assertEqual(data["snapped_box"], [60, 40, 160, 70])

    def test_snap_ink_token_ascender_descender_and_full_line_enumeration(self) -> None:
        # BUG-9 & BUG-7: Narrow slice over x-height chars ('ee' inside 'greeting') recovers full
        # ascenders/descenders AND leading 'g' under both default layout and RAQM layout!
        from PIL import features as pil_features

        font_paths = [
            p
            for p in (
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/TTF/DejaVuSans.ttf",
                "/System/Library/Fonts/Supplemental/Verdana.ttf",
                "/System/Library/Fonts/Helvetica.ttc",
            )
            if os.path.isfile(p)
        ]
        layout_engines = [None]
        if pil_features.check("raqm") and hasattr(self.ImageFont, "Layout"):
            layout_engines.append(self.ImageFont.Layout.RAQM)

        tested_any = False
        for fp in font_paths[:2]:
            for eng in layout_engines:
                try:
                    font = (
                        self.ImageFont.truetype(fp, 24, layout_engine=eng)
                        if eng is not None
                        else self.ImageFont.truetype(fp, 24)
                    )
                except Exception:
                    continue
                tested_any = True
                img = self.Image.new("RGB", (640, 200), (255, 255, 255))
                d = self.ImageDraw.Draw(img)
                d.text((40, 25), "Header Line Above", fill=(15, 23, 42), font=font)
                d.text((40, 85), "alpha   greeting   omega", fill=(15, 23, 42), font=font)
                d.text((40, 145), "Footer Line Below", fill=(15, 23, 42), font=font)

                full_res = locate.snap_region(img, [20, 75, 500, 125], mode="ink-token")
                self.assertEqual(len(full_res["tokens"]), 3)
                gt_greeting = full_res["tokens"][1]

                gx0, gy0, gx1, gy1 = gt_greeting
                cx = (gx0 + gx1) // 2
                cy = (gy0 + gy1) // 2
                narrow_res = locate.snap_region(
                    img, [cx - 10, cy - 4, cx + 10, cy + 4], mode="ink-token", search_pad=2
                )
                self.assertTrue(narrow_res["snapped"])
                self.assertEqual(
                    narrow_res["snapped_box"],
                    gt_greeting,
                    f"Mismatch for font={fp}, layout={eng}",
                )
                self.assertEqual(narrow_res["tokens"], full_res["tokens"])
        if not tested_any:
            font = _load_test_font(self.ImageFont, 24)
            img = self.Image.new("RGB", (640, 200), (255, 255, 255))
            d = self.ImageDraw.Draw(img)
            d.text((40, 85), "alpha   greeting   omega", fill=(15, 23, 42), font=font)
            full_res = locate.snap_region(img, [20, 75, 500, 125], mode="ink-token")
            gt_greeting = full_res["tokens"][1]
            cx = (gt_greeting[0] + gt_greeting[2]) // 2
            cy = (gt_greeting[1] + gt_greeting[3]) // 2
            narrow_res = locate.snap_region(
                img, [cx - 10, cy - 4, cx + 10, cy + 4], mode="ink-token", search_pad=2
            )
            self.assertEqual(narrow_res["snapped_box"], gt_greeting)

    def test_round3_both_rgba_propose_xmp_orientation_lab_mode_and_missing_decoder(self) -> None:
        # BUG-13: Both base and sketch are transparent RGBA; opaque red frame on transparent bg MUST be detected!
        rgba_base = self.Image.new("RGBA", (320, 200), (0, 0, 0, 0))
        self.ImageDraw.Draw(rgba_base).rectangle([80, 60, 220, 110], fill=(30, 40, 50, 255))
        base_p = self.tmp_dir / "both_rgba_base.png"
        rgba_base.save(base_p, format="PNG")

        rgba_sk = rgba_base.copy()
        self.ImageDraw.Draw(rgba_sk).rounded_rectangle(
            [68, 48, 232, 122], radius=6, outline=(220, 38, 38, 255), width=4
        )
        sk_p = self.tmp_dir / "both_rgba_sk.png"
        rgba_sk.save(sk_p, format="PNG")
        res_both = locate.propose_regions(base_p, sk_p)
        self.assertEqual(len(res_both["proposals"]), 1)
        self.assertEqual(res_both["proposals"][0]["kind_guess"], "frame")

        # Also verify flattened-opaque RGBA sketch (alpha=255 everywhere over white backdrop)
        flat_bg = self.Image.new("RGBA", (320, 200), (255, 255, 255, 255))
        flat_sk = self.Image.alpha_composite(flat_bg, rgba_base)
        self.ImageDraw.Draw(flat_sk).rounded_rectangle(
            [68, 48, 232, 122], radius=6, outline=(220, 38, 38, 255), width=4
        )
        flat_sk_p = self.tmp_dir / "flat_rgba_sk.png"
        flat_sk.save(flat_sk_p, format="PNG")
        res_flat = locate.propose_regions(base_p, flat_sk_p)
        self.assertEqual(len(res_flat["proposals"]), 1)
        self.assertEqual(res_flat["proposals"][0]["kind_guess"], "frame")

        # BUG-14: XMP-only orientation=6 on PNG sketch (no native eXIf chunk) transposes ONCE cleanly
        from PIL import PngImagePlugin

        b_rgb = self.Image.new("RGB", (400, 250), (255, 255, 255))
        b_rgb_p = self.tmp_dir / "xmp_base.png"
        b_rgb.save(b_rgb_p, format="PNG")

        sk_upright = b_rgb.copy()
        self.ImageDraw.Draw(sk_upright).rectangle([100, 80, 240, 140], fill=(128, 218, 247))
        sk_rot = sk_upright.rotate(90, expand=True)  # 250x400 raw; orient=6 rotates 90 CW -> 400x250
        xmp_xml = (
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6"/>'
            "</rdf:RDF></x:xmpmeta>"
        )
        pi = PngImagePlugin.PngInfo()
        pi.add_itxt("XML:com.adobe.xmp", xmp_xml)
        sk_xmp_p = self.tmp_dir / "sk_xmp_ori6.png"
        sk_rot.save(sk_xmp_p, format="PNG", pnginfo=pi)
        res_xmp = locate.propose_regions(b_rgb_p, sk_xmp_p)
        self.assertEqual(res_xmp["sketch"]["width"], 400)
        self.assertEqual(res_xmp["sketch"]["height"], 250)
        self.assertEqual(len(res_xmp["proposals"]), 1)

        # BUG-16: Opaque LAB mode image (`('L','A','B')`) MUST NOT be treated as having alpha!
        lab_img = self.Image.new("LAB", (40, 30), (128, 128, 128))
        dec_lab, has_a = locate.decode_image_with_transparency(lab_img)
        self.assertFalse(has_a)
        self.assertEqual(dec_lab.mode, "RGB")

        # BUG-11: Missing libtiff WebP decoder OSError translates to EXIT_MISSING_DEPENDENCY (5)
        with mock.patch.object(self.Image.Image, "load", side_effect=OSError("decoder error -2")):
            with self.assertRaises(locate.LocateError) as ctx_dec:
                locate.snap_region(b_rgb_p, [10, 10, 50, 50], mode="ink-union")
        self.assertEqual(ctx_dec.exception.exit_code, locate.EXIT_MISSING_DEPENDENCY)

        # BUG-18: Wide line (1200px) enumerates ALL tokens including far-right tokens (past x=900)
        wide_img = self.Image.new("RGB", (1200, 100), (255, 255, 255))
        wide_font = _load_test_font(self.ImageFont, 20)
        wd = self.ImageDraw.Draw(wide_img)
        for idx, xpos in enumerate((30, 170, 310, 450, 590, 730, 870, 1020), start=1):
            wd.text((xpos, 35), f"tok{idx}", fill=(15, 23, 42), font=wide_font)
        res_wide = locate.snap_region(wide_img, [25, 28, 95, 65], mode="ink-token")
        self.assertTrue(res_wide["snapped"])
        self.assertEqual(len(res_wide["tokens"]), 8, f"Expected 8 full-line tokens, got {res_wide['tokens']}")
        self.assertEqual(res_wide["snapped_box"], res_wide["tokens"][0])
        self.assertGreater(res_wide["tokens"][-1][0], 1000)

    def test_snap_rgba_transparent_black_vs_opaque_black(self) -> None:
        # BUG-21: Transparent black (0,0,0,0) vs opaque black (0,0,0,255) requires 4-channel snap
        img = self.Image.new("RGBA", (240, 120), (0, 0, 0, 0))
        self.ImageDraw.Draw(img).rectangle([60, 40, 159, 69], fill=(0, 0, 0, 255))
        res = locate.snap_region(img, [50, 30, 170, 80], mode="ink-union")
        self.assertTrue(res["snapped"])
        self.assertEqual(res["snapped_box"], [60, 40, 160, 70])
        self.assertEqual(res["bg_rgba"], [0, 0, 0, 0])

        # Also verify via CLI annotate.py snap
        p_img = self.tmp_dir / "rgba_black.png"
        img.save(p_img, format="PNG")
        proc = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "snap",
                "--base",
                str(p_img),
                "--box",
                "50,30,170,80",
                "--mode",
                "ink-union",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["snapped"])
        self.assertEqual(data["snapped_box"], [60, 40, 160, 70])

    def test_snap_ink_line_and_ink_token_and_long_sha256_extension(self) -> None:
        font = _load_test_font(self.ImageFont, 22)
        img = self.Image.new("RGB", (600, 180), (248, 250, 252))
        d = self.ImageDraw.Draw(img)
        d.text((40, 30), "Header Alpha Beta", fill=(15, 23, 42), font=font)
        d.text((40, 95), "Model   Claude-3.5   Sonnet   v2", fill=(15, 23, 42), font=font)

        line_res = locate.snap_region(img, [30, 88, 460, 130], mode="ink-line", search_pad=6)
        self.assertTrue(line_res["snapped"])
        lx0, ly0, lx1, ly1 = line_res["snapped_box"]
        self.assertGreaterEqual(ly0, 90)
        self.assertLessEqual(ly1, 130)
        self.assertGreater(lx1 - lx0, 150)

        tok_all = locate.snap_region(img, [30, 88, 520, 130], mode="ink-token", search_pad=6)
        self.assertTrue(tok_all["snapped"])
        tokens = tok_all["tokens"]
        self.assertGreaterEqual(len(tokens), 4, f"Expected >=4 tokens, got {tokens}")

        second = tokens[1]
        rough = [second[0] + 4, second[1] - 4, second[2] - 4, second[3] + 4]
        tok_one = locate.snap_region(img, rough, mode="ink-token")
        self.assertTrue(tok_one["snapped"])
        self.assertEqual(tok_one["snapped_box"], second)
        self.assertGreaterEqual(len(tok_one["tokens"]), 3)

        # BUG-25: Long 64-char SHA-256 token extends completely past narrow input box & search_pad
        sha_font = _load_test_font(self.ImageFont, 18)
        sha_img = self.Image.new("RGB", (1100, 100), (255, 255, 255))
        sha_str = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        self.ImageDraw.Draw(sha_img).text((40, 35), f"sha   {sha_str}   ok", fill=(15, 23, 42), font=sha_font)
        # Ground-truth token span from full-width scan
        full_sha = locate.snap_region(sha_img, [10, 28, 1080, 68], mode="ink-token")
        sha_tokens = [t for t in full_sha["tokens"] if (t[2] - t[0]) > 300]
        self.assertEqual(len(sha_tokens), 1, f"Expected 1 long sha token, got {full_sha['tokens']}")
        gt_sha_box = sha_tokens[0]

        # Pass only a narrow 40px slice right in the middle of the 64-char hash + small search_pad=4
        mid_x = (gt_sha_box[0] + gt_sha_box[2]) // 2
        narrow_res = locate.snap_region(
            sha_img, [mid_x - 20, 28, mid_x + 20, 68], mode="ink-token", search_pad=4
        )
        self.assertTrue(narrow_res["snapped"])
        self.assertEqual(narrow_res["snapped_box"], gt_sha_box)
        self.assertIn(gt_sha_box, narrow_res["tokens"])

        # mode="none" returns input unchanged
        none_res = locate.snap_region(img, [10, 10, 50, 50], mode="none")
        self.assertFalse(none_res["snapped"])
        self.assertEqual(none_res["snapped_box"], [10, 10, 50, 50])

    def test_cli_missing_pil_exits_5_for_propose_while_probe_succeeds(self) -> None:
        base_path = self.tmp_dir / "base.png"
        self.Image.new("RGB", (200, 120), (255, 255, 255)).save(base_path, format="PNG")
        sketch_path = self.tmp_dir / "sketch.jpg"
        self.Image.new("RGB", (200, 120), (255, 255, 255)).save(sketch_path, format="JPEG", quality=85)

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

        p_probe = subprocess.run(
            [sys.executable, str(ANNOTATE_CLI), "probe", "--base", str(base_path), "--json"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p_probe.returncode, 0, p_probe.stderr)
        self.assertTrue(json.loads(p_probe.stdout)["ok"])

        p_prop = subprocess.run(
            [
                sys.executable,
                str(ANNOTATE_CLI),
                "propose",
                "--base",
                str(base_path),
                "--sketch",
                str(sketch_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p_prop.returncode, 5, p_prop.stderr)
        self.assertIn("pip install pillow", p_prop.stderr.lower())


if __name__ == "__main__":
    unittest.main()

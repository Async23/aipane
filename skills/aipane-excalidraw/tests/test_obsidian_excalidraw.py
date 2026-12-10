#!/usr/bin/env python3
"""Offline unit tests for skills/aipane-excalidraw/scripts/obsidian_excalidraw.py."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "obsidian_excalidraw.py"


def load_module():
    spec = importlib.util.spec_from_file_location("obsidian_excalidraw", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOD = load_module()


class ObsidianExcalidrawHelperTests(unittest.TestCase):
    def test_parser_supports_all_subcommands(self) -> None:
        parser = MOD.build_parser()
        for argv in (
            ["summary", "--vault", "Demo", "--path", "Excalidraw/a.excalidraw.md"],
            ["patch", "--vault", "Demo", "--path", "Excalidraw/a.excalidraw.md", "--ops", "[]"],
            ["upsert-zone", "--vault", "Demo", "--path", "Excalidraw/a.excalidraw.md", "--spec", "{}"],
            ["preview", "--vault", "Demo", "--path", "Excalidraw/a.excalidraw.md", "--out-dir", "/tmp/out"],
            ["verify", "--vault", "Demo", "--path", "Excalidraw/a.excalidraw.md"],
            ["get-spec", "--vault", "Demo", "--path", "Excalidraw/a.excalidraw.md", "--zone", "z1"],
        ):
            ns = parser.parse_args(argv)
            self.assertEqual(ns.vault, "Demo")
            self.assertEqual(ns.path, "Excalidraw/a.excalidraw.md")

    def test_palette_and_resolve_theme_colors(self) -> None:
        for name in ("green", "slate", "blue", "purple", "amber", "coral", "teal"):
            root = MOD.resolve_theme_colors(name, role="root")
            leaf = MOD.resolve_theme_colors(name, role="leaf")
            self.assertTrue(root["backgroundColor"].startswith("#"))
            self.assertEqual(leaf["backgroundColor"], "transparent")
            self.assertEqual(root["strokeWidth"], 1.8)
            self.assertEqual(leaf["strokeWidth"], 1.5)
        self.assertEqual(MOD.resolve_theme_colors(None), {})
        with self.assertRaises(ValueError):
            MOD.resolve_theme_colors("nonexistent")

    def test_run_native_cli_formats_params_and_parses_json(self) -> None:
        payload = {"ok": True, "data": {"total": 3}}
        with mock.patch.object(MOD, "run_obsidian", return_value="notice\n" + json.dumps(payload)) as mocked:
            res = MOD.run_native_cli(
                "Demo",
                "read",
                {
                    "path": "Excalidraw/a.excalidraw.md",
                    "source": "live",
                    "selectedOnly": True,
                    "ids": ["abcd1234"],
                    "view": None,
                },
            )
        self.assertEqual(res, payload)
        called_vault, called_argv = mocked.call_args.args[:2]
        self.assertEqual(called_vault, "Demo")
        self.assertEqual(called_argv[0], "obsidian-excalidraw-plugin:read")
        self.assertIn("selectedOnly=true", called_argv)
        self.assertIn('ids=["abcd1234"]', called_argv)
        self.assertFalse(any(a.startswith("view=") for a in called_argv))

    def test_run_eval_js_extracts_marked_json_and_surfaces_plugin_errors(self) -> None:
        ok_out = f"=> {MOD.MARKER_START}{{\"ok\":true,\"n\":42}}{MOD.MARKER_END}\n"
        with mock.patch.object(MOD, "run_obsidian", return_value=ok_out):
            self.assertEqual(MOD.run_eval_js("Demo", "(() => 1)()"), {"ok": True, "n": 42})

        err_out = f"=> {MOD.MARKER_START}{{\"ok\":false,\"error\":\"boom\"}}{MOD.MARKER_END}\n"
        with mock.patch.object(MOD, "run_obsidian", return_value=err_out):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                MOD.run_eval_js("Demo", "(() => 1)()")

    def test_ensure_open_live_opens_and_rereads_fresh_revision(self) -> None:
        responses = [
            {"ok": True, "data": {"source": "disk", "revision": "disk:1"}},
            {"ok": True, "data": {"viewId": "v1", "revision": "open:1"}},
            {"ok": True, "data": {"source": "live", "viewId": "v1", "revision": "live:2"}},
        ]
        with mock.patch.object(MOD, "run_native_cli", side_effect=responses) as mocked, mock.patch.object(MOD.time, "sleep"):
            vid, rev = MOD.ensure_open_live("Demo", "Excalidraw/a.excalidraw.md")
        self.assertEqual((vid, rev), ("v1", "live:2"))
        self.assertEqual([c.args[1] for c in mocked.call_args_list], ["read", "open", "read"])

    def test_load_json_arg_from_inline_and_file(self) -> None:
        self.assertEqual(MOD.load_json_arg('{"a": 1}', None), {"a": 1})
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "spec.json"
            fp.write_text('{"zone": "demo"}', encoding="utf-8")
            self.assertEqual(MOD.load_json_arg(None, str(fp)), {"zone": "demo"})

    def test_composite_bg_if_pillow_installed(self) -> None:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as td:
            png = Path(td) / "t.png"
            Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(png)
            self.assertTrue(MOD.composite_bg(png, "#faf4ed"))
            with Image.open(png) as out:
                self.assertEqual(out.mode, "RGB")
                self.assertEqual(out.getpixel((0, 0)), (0xFA, 0xF4, 0xED))

    def test_upsert_zone_frame_defaults_to_sharp_corners_and_nodes_stay_rounded(self) -> None:
        parser = MOD.build_parser()

        def capture_js(spec: dict) -> str:
            ns = parser.parse_args(
                [
                    "upsert-zone",
                    "--vault",
                    "Demo",
                    "--path",
                    "Excalidraw/a.excalidraw.md",
                    "--spec",
                    json.dumps(spec),
                ]
            )
            captured: list[str] = []

            def fake_eval(vault: str, js_code: str, timeout: int = 45):
                captured.append(js_code)
                return {"ok": True}

            with (
                mock.patch.object(MOD, "ensure_open_live", return_value=("v1", "live:1")),
                mock.patch.object(MOD, "run_eval_js", side_effect=fake_eval),
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                MOD.cmd_upsert_zone(ns)
            self.assertEqual(len(captured), 1)
            return captured[0]

        base_spec = {
            "zone": "demoZone",
            "title": "Demo Zone",
            "layout": "flow",
            "nodes": [{"key": "n1", "text": "Node One", "theme": "blue"}],
            "edges": [],
        }
        default_js = capture_js(base_spec)
        self.assertIn("roundness: SPEC.frameRoundness === undefined ? null : SPEC.frameRoundness", default_js)

        override_js = capture_js({**base_spec, "frameRoundness": {"type": 3}})

        node_bin = shutil.which("node")
        if not node_bin:
            return

        def run_in_node(js_code: str) -> list[dict]:
            harness = f"""
let capturedElements = null;
const view = {{
  file: {{ path: "Excalidraw/a.excalidraw.md" }},
  dirty: false,
  excalidrawAPI: {{ getSceneElements: () => [] }},
  excalidrawData: {{ textElements: new Map(), elementLinks: new Map() }},
  updateScene: async (payload) => {{ capturedElements = payload.elements; }},
  forceSave: async () => {{}},
}};
global.app = {{ workspace: {{ getLeavesOfType: () => [{{ view }}] }} }};
global.ExcalidrawLib = {{
  getFontString: () => "16px Helvetica",
  measureText: (text, _font, lineHeight) => ({{
    width: Math.max(10, String(text).length * 10),
    height: Math.round(16 * (lineHeight || 1.25)),
  }}),
  CaptureUpdateAction: {{ IMMEDIATELY: "IMMEDIATELY" }},
}};
Promise.resolve({js_code.strip().rstrip(";")}).then(() => {{
  process.stdout.write(JSON.stringify(capturedElements));
}}).catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
            proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=True)
            return json.loads(proc.stdout)

        default_els = run_in_node(default_js)
        default_frame = next(e for e in default_els if e.get("customData", {}).get("excalidrawSkill", {}).get("kind") == "frame")
        default_node = next(e for e in default_els if e.get("customData", {}).get("excalidrawSkill", {}).get("kind") == "rect")
        self.assertIsNone(default_frame["roundness"])
        self.assertEqual(default_node["roundness"], {"type": 3})

        override_els = run_in_node(override_js)
        override_frame = next(e for e in override_els if e.get("customData", {}).get("excalidrawSkill", {}).get("kind") == "frame")
        self.assertEqual(override_frame["roundness"], {"type": 3})


if __name__ == "__main__":
    unittest.main()

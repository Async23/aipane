"""Shared c/p/m picker contracts, with real fzf and local stand-in CLIs."""

import io
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "lib"), str(ROOT / "integrations/claude"), str(ROOT / "tests")]
import mcode_launch as ml
import model_catalog as mc
import model_picker as claude
import pi_launch as pi
import tui_picker as ui
from test_tui_picker import PickerPTY

LAUNCHERS = {
    "c": ROOT / "integrations/claude/model-launch.py",
    "p": ROOT / "bin/aipane-pi-launch",
    "m": ROOT / "bin/aipane-mcode-launch",
}
FAKE_CLI = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["HOME"], "argv.json").write_text(json.dumps(sys.argv[1:]))
print("NATIVE_DONE", flush=True)
"""
LEVELS = ["low", "high", "xhigh"]


class PickerParityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.claude = self.home / ".claude"
        self.agent = self.home / ".pi/agent"
        self.config = self.home / ".minimax/config.yaml"
        self.registry = self.home / "models.json"
        self.native = self.home / ".local/bin/claude"
        self.native.parent.mkdir(parents=True)
        self.native.write_text(FAKE_CLI)
        self.native.chmod(0o755)
        self.env = {
            "PYTHONPATH": str(Path(yaml.__file__).resolve().parents[1]),
            "PATH": os.environ["PATH"], "TERM": "xterm-256color", "HOME": tmp.name,
            "CLAUDE_CONFIG_DIR": str(self.claude), "ANTHROPIC_MODEL": "", "CLAUDE_CODE_EFFORT_LEVEL": "",
            "PI_CODING_AGENT_DIR": str(self.agent), "AIPANE_PI_BIN": str(self.native),
            "AIPANE_PI_BILLING_METADATA": "", "AIPANE_MCODE_BIN": str(self.native),
            "AIPANE_STATE_DIR": str(self.home / "state"), "AIPANE_MODELS_CONFIG": str(self.registry),
            "AIPANE_PI_DEFAULT_MODEL": "", "AIPANE_MCODE_DEFAULT_MODEL": "",
            "MINIMAX_DATA_DIR": str(self.config.parent), "MCODE_CONFIG_DIR": "",
            "AIPANE_AUTO_RESUME": "", "PYTHONDONTWRITEBYTECODE": "1",
        }
        clean_env = patch.dict(os.environ, self.env, clear=True)
        clean_env.start()
        self.addCleanup(clean_env.stop)
        self.write_catalog()

    @staticmethod
    def put(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False))

    def write_catalog(self, names=("alpha", "beta"), *, levels=LEVELS):
        self.put(self.claude / "settings.json", {
            "model": "beta", "modelPicker": {"options": [{"model": n, "label": n.title()} for n in names]},
        })
        self.put(self.claude / "model-routing.json", {"models": {
            n: {"context_tokens": 131072, "effort_levels": levels,
                "default_effort": "low", "billing_source": "Lab"} for n in names
        }})
        self.put(self.agent / "settings.json", {
            "defaultModel": "beta", "defaultProvider": "lab", "defaultThinkingLevel": "low",
        })
        self.put(self.agent / "models.json", {"providers": {"lab": {
            "name": "Lab", "api": "openai-completions", "models": [
                {"id": n, "name": n.title(), "contextWindow": 131072, "maxTokens": 16000, "reasoning": True,
                 "input": ["text", "image"], "thinkingLevelMap": {
                     lvl: lvl if lvl in levels else None for lvl in pi.THINKING_ORDER
                 }} for n in names
            ],
        }}})
        self.put(self.config, {
            "defaultModel": "custom_provider:lab/org/beta",
            "contextManagement": {"compactionTriggerAt": 0.8},
            "custom_provider": {"lab": {
                "options": {"apiKey": "private-mcode-token"}, "name": "Lab", "models": {
                    "org/" + n: {"name": n.title(), "limit": {"context": 131072, "output": 16000},
                                 "capabilities": {"support_image": True}, "reasoning": True,
                                 "thinking": {"effortOptions": levels, "defaultEffort": "low"}}
                    for n in names
                },
            }},
        })

    def test_metadata_and_aliases_are_searchable_at_all_sizes(self):
        self.put(self.registry, {"version": 1, "models": [{
            "id": "alpha", "provider": "lab", "targets": "c", "context": 131072,
            "output": 16000, "input": ["text", "image"],
        }]})
        entries = claude._build_entries([{"model": "alpha"}], {
            "alpha": {"context_tokens": 131072, "effort_levels": LEVELS},
        })
        catalog = pi.load_pi_catalog(self.agent)
        items, _ = mc._load_mcode(self.env, self.home)
        for width in (44, 56, 77, 78, 112, 158):
            for expanded in (False, True):
                view = "flat" if expanded else "model"
                pages = (
                    claude.ClaudePickerSession(entries, "alpha", columns=width).build_page(view),
                    pi.build_picker_page(catalog, view=view, thinking_by_model={}, default_key="lab/beta", columns=width),
                    ml.picker_page(items, env=self.env, columns=width, billing={}, expanded=expanded),
                )
                for page in pages:
                    with self.subTest(width=width, view=view, page=page.border_label):
                        self.assertEqual(page.ghost, pages[0].ghost)
                        self.assertLessEqual(ui.cell_width(page.ghost), 27)
                        row = next(r for r in page.rows if "alpha" in r.search_text and "xhigh" in r.search_text)
                        for token in ("xh", "xhigh", "128K", "图片", "image", "16K", "lab"):
                            self.assertIn(token, row.search_text.split())
                        for r in page.rows:
                            label = r.wide_summary if width >= 78 else r.narrow_summary
                            self.assertLessEqual(ui.cell_width(label), width - ui.ROW_CHROME_WIDTH)
                self.assertIn("80%", pages[-1].rows[0].details)
                self.assertEqual(len(pages[-1].rows), len(items))
                self.assertNotIn("private-mcode-token", ui.format_records(pages[-1]))

    def test_preview_and_long_effort_lists_fit_split_panes(self):
        self.write_catalog(levels=["low", "medium", "high", "xhigh", "max", "default"])
        catalog = pi.load_pi_catalog(self.agent)
        items, _ = mc._load_mcode(self.env, self.home)
        for width in (44, 52, 55, 78, 100):
            with self.subTest(width=width):
                page = ml.picker_page(items, env=self.env, columns=width, billing={}, expanded=True)
                row = page.rows[0]
                summary = row.narrow_summary if width < page.wide_threshold else row.wide_summary
                self.assertLessEqual(ui.cell_width(summary), width - ui.ROW_CHROME_WIDTH)
                for level in ("low", "med", "high", "xh", "max", "默认"):
                    self.assertIn(level, ui.strip_ansi(summary).split())
                page = pi.build_picker_page(catalog, view="model", thinking_by_model={},
                                            default_key="lab/beta", columns=width)
                lines = page.rows[0].details.splitlines()
                self.assertIn("上下文 128K", lines[-1])
                self.assertIn("输出 16K", lines[-1])
                for line in lines:
                    self.assertLessEqual(ui.cell_width(line), width - ui.ROW_CHROME_WIDTH)

    def test_mcode_refresh_is_atomic_and_does_not_write_native_config_or_keys(self):
        items, _ = mc._load_mcode(self.env, self.home)
        picker = ml.MCodePicker(self.home, self.env, items, {})
        picker.save()
        before = picker.state_file.read_bytes()
        self.assertNotIn(b"private-mcode-token", before)
        self.config.write_text("provider: [invalid")
        with patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(len(picker.text_input("r").rows), 2)
        self.assertIn("刷新失败", err.getvalue())
        self.assertEqual(picker.state_file.read_bytes(), before)
        self.write_catalog(("gamma", "alpha", "beta"))
        native = self.config.read_bytes()
        self.assertEqual(len(picker.text_input("r").rows), 3)
        self.assertEqual(self.config.read_bytes(), native)
        self.assertFalse(ml.state_path(self.env).exists())

    def test_claude_refresh_preserves_valid_edits_and_only_serializes_public_overrides(self):
        extra = {"env": {"ANTHROPIC_AUTH_TOKEN": "private-token"},
                 "modelSettings": {"beta": {"effortLevel": "high", "secret": "private-token"}}}
        entries = claude._build_entries([{"model": "beta"}], {
            "beta": {"effort_levels": LEVELS, "context_tokens": 131072},
        }, extra=extra)
        session = claude.ClaudePickerSession(entries, "beta", workdir=self.home,
                                             overrides=claude._picker_overrides(extra))
        session.init_workdir_files()
        session.step("m:1", 1, "1", persist=True)
        self.assertNotIn("private-token", session.state_file.read_text())
        self.assertTrue(session.refresh())
        self.assertEqual(session.resolve_selection("m:2").effort, "xhigh")
        self.write_catalog(levels=["low", "high"])
        self.assertTrue(session.refresh())
        self.assertEqual(session.resolve_selection("m:2").effort_source, "extra")
        self.assertEqual(session.resolve_selection("m:2").effort, "high")
        self.assertNotIn("private-token", session.state_file.read_text())
        (self.claude / "settings.json").write_text("{broken")
        self.assertFalse(session.refresh())
        self.assertEqual(len(session.entries), 2)

    def open_picker(self, tool, *, helper=False, text=False, width=114):
        pty = PickerPTY("import os,sys; os.execv(sys.executable,[sys.executable,sys.argv[2]])",
                        [str(LAUNCHERS[tool])], columns=width,
                        extra_env={"AIPANE_PICKER_NO_SOCKET": "1" if helper else "0",
                                   "TERM": "dumb" if text else "xterm-256color"})
        self.addCleanup(pty.close)
        pty.wait_for("q 取消" if text else "Beta")
        return pty

    def launch(self, picker, keys=b"\r"):
        picker.send(keys)
        picker.finish("NATIVE_DONE")
        return json.loads((self.home / "argv.json").read_text())

    def write_version_catalog(self):
        # Put a 32K output limit before the wanted version, as a decoy.
        self.write_catalog(("alpha", "beta", "kimi-k3.2-flash"))
        self.put(self.registry, {
            "version": 1,
            "providers": {"lab": {"base_url": "http://localhost:8888/v1", "api": "openai-completions"}},
            "models": [{"id": "alpha", "name": "Alpha", "provider": "lab", "targets": "c",
                        "context": 131072, "output": 32768, "input": ["text"]}],
        })
        path = self.agent / "models.json"
        pi_models = json.loads(path.read_text())
        pi_models["providers"]["lab"]["models"][0]["maxTokens"] = 32768
        self.put(path, pi_models)
        config = json.loads(self.config.read_text())
        config["custom_provider"]["lab"]["models"]["org/alpha"]["limit"]["output"] = 32768
        self.put(self.config, config)

    def test_compact_version_uses_display_name_or_id_and_keeps_model_sizes(self):
        for name in ("Kimi K3.2 Flash", "org/kimi-k3.2-flash"):
            terms = ui.model_search_aliases(name)
            for query in ("32", "k32", "32 flash", "32f", "32flash", "3.2f"):
                with self.subTest(name=name, query=query):
                    self.assertTrue(ui.matches_terms(terms, query.split()))
        self.assertTrue(ui.matches_terms(ui.model_search_aliases("Qwen 4 35B"), ["35"]))
        self.assertFalse(ui.matches_terms(ui.model_search_aliases("Qwen 4 35B"), ["43"]))
        self.assertFalse(ui.matches_terms(ui.model_search_aliases("Model 3.20"), ["32"]))
        self.assertFalse(ui.matches_terms(ui.model_search_aliases("model · $3.2"), ["32"]))

    def test_text_menu_supports_compact_versions_without_stealing_row_numbers(self):
        self.write_version_catalog()
        for tool in ("c", "p", "m"):
            for term, expected in (("32 flash", "kimi-k3.2-flash"), ("32k", "alpha"), ("2", "beta")):
                with self.subTest(tool=tool, term=term):
                    args = self.launch(self.open_picker(tool, text=True), term.encode() + b"\r")
                    self.assertTrue(args[args.index("--model") + 1].endswith(expected), args[:4])

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_compact_version_is_distinct_from_output_limit(self):
        self.write_version_catalog()
        for tool in ("c", "p", "m"):
            for term, expected in (("32", "kimi-k3.2-flash"), ("32k", "alpha")):
                with self.subTest(tool=tool, term=term):
                    picker = self.open_picker(tool)
                    picker.send(term.encode())
                    picker.wait_for("1/3")
                    # "32" and "32k" both have one result, with different previews.
                    picker.wait_for("输出 32K" if term == "32k" else "kimi-k3.2-flash")
                    args = self.launch(picker)
                    self.assertTrue(args[args.index("--model") + 1].endswith(expected), args[:4])

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_enter_immediately_after_paste_uses_the_new_results(self):
        self.write_version_catalog()
        for tool, flag in (("c", "--effort"), ("p", "--thinking"), ("m", None)):
            with self.subTest(tool=tool, query="32"):
                picker = self.open_picker(tool)
                args = self.launch(picker, b"\x1b[200~32\x1b[201~\r")
                self.assertTrue(args[args.index("--model") + 1].endswith("kimi-k3.2-flash"), args)
            with self.subTest(tool=tool, query="32 flash xh"):
                picker = self.open_picker(tool, helper=True)
                # An unmatched paste must not confirm the previous default.
                picker.send(b"\x1b[200~missing\x1b[201~\r")
                picker.wait_for("0/3")
                args = self.launch(picker, b"\x15\x1b[200~32 flash xh\x1b[201~\r")
                self.assertTrue(args[args.index("--model") + 1].endswith("kimi-k3.2-flash"), args)
                if flag:
                    self.assertEqual(args[args.index(flag) + 1], "xhigh")
                else:
                    self.assertEqual(len(args), 2)

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_compact_version_combines_with_name_and_effort_across_refresh(self):
        for tool, flag in (("c", "--effort"), ("p", "--thinking"), ("m", None)):
            with self.subTest(tool=tool):
                self.write_catalog()
                picker = self.open_picker(tool, helper=True, width=52)
                picker.send(b"32 flash xh")
                picker.wait_for("0/2")
                self.write_version_catalog()
                picker.send(b"\x12")
                picker.wait_for({"c": "1/12", "p": "1/9", "m": "1/3"}[tool])
                args = self.launch(picker)
                self.assertTrue(args[args.index("--model") + 1].endswith("kimi-k3.2-flash"))
                if flag:
                    self.assertEqual(args[args.index(flag) + 1], "xhigh")
                else:
                    self.assertEqual(len(args), 2)

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_refresh_reorders_and_adds_models_without_retargeting_enter(self):
        for tool, target in (("c", "beta"), ("p", "beta"), ("m", "custom_provider:lab/org/beta")):
            for helper in (False, True):
                with self.subTest(tool=tool, helper=helper):
                    self.write_catalog()
                    picker = self.open_picker(tool, helper=helper)
                    self.write_catalog(("gamma", "alpha", "beta"))
                    picker.send(b"\x12")
                    picker.wait_for("Gamma")
                    args = self.launch(picker)
                    self.assertEqual(args[args.index("--model") + 1], target)

    def open_beta_picker(self, tool, *, helper):
        self.write_catalog()
        (self.claude / "model-picker-state.json").unlink(missing_ok=True)
        pi.picker_state_path(environment=self.env).unlink(missing_ok=True)
        ml.state_path(self.env).unlink(missing_ok=True)
        picker = self.open_picker(tool, helper=helper)
        if tool in ("c", "p"):
            picker.send(b"\x1b[C")
            picker.wait_for("[HIGH]")
        return picker

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_selected_level_survives_expanding_and_reordering_the_list(self):
        for tool, flag in (("c", "--effort"), ("p", "--thinking")):
            for helper in (False, True):
                with self.subTest(tool=tool, helper=helper):
                    picker = self.open_beta_picker(tool, helper=helper)
                    picker.send(b"\x14")
                    picker.wait_for("Esc 返回")
                    self.write_catalog(("gamma", "alpha", "beta"))
                    picker.send(b"\x12")
                    picker.wait_for("12/12" if tool == "c" else "9/9")
                    args = self.launch(picker)
                    self.assertEqual(args[args.index("--model") + 1], "beta")
                    self.assertEqual(args[args.index(flag) + 1], "high")

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_batched_toggle_refresh_and_enter_keep_the_selected_model(self):
        for tool, flag in (("c", "--effort"), ("p", "--thinking"), ("m", None)):
            for helper in (False, True):
                with self.subTest(tool=tool, helper=helper):
                    picker = self.open_beta_picker(tool, helper=helper)
                    self.write_catalog(("gamma", "alpha", "beta"))
                    args = self.launch(picker, b"\x14\x12\r")
                    model = "custom_provider:lab/org/beta" if tool == "m" else "beta"
                    self.assertEqual(args[args.index("--model") + 1], model)
                    if flag:
                        self.assertEqual(args[args.index(flag) + 1], "high")

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_refresh_can_find_a_new_model_from_an_empty_search_result(self):
        for tool, target in (("c", "gamma"), ("p", "gamma"), ("m", "custom_provider:lab/org/gamma")):
            for helper in (False, True):
                with self.subTest(tool=tool, helper=helper):
                    self.write_catalog()
                    picker = self.open_picker(tool, helper=helper)
                    picker.send(b"gamma")
                    picker.wait_for("0/2")
                    self.write_catalog(("alpha", "beta", "gamma"))
                    picker.send(b"\x12")
                    picker.wait_for("1/3")
                    args = self.launch(picker)
                    self.assertEqual(args[args.index("--model") + 1], target)

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_refresh_applies_an_effort_query_to_a_new_model(self):
        for tool in ("c", "p", "m"):
            with self.subTest(tool=tool):
                self.write_catalog()
                picker = self.open_picker(tool)
                picker.send(b"gamma xh")
                picker.wait_for("0/2")
                self.write_catalog(("alpha", "beta", "gamma"))
                picker.send(b"\x12")
                picker.wait_for("Gamma")
                picker.wait_for({"c": "1/12", "p": "1/9", "m": "只读"}[tool])
                args = self.launch(picker)
                self.assertTrue(args[args.index("--model") + 1].endswith("gamma"))
                if tool == "m":
                    self.assertEqual(len(args), 2)
                else:
                    flag = "--effort" if tool == "c" else "--thinking"
                    self.assertEqual(args[args.index(flag) + 1], "xhigh")

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_high_does_not_match_xhigh_in_real_and_text_menus(self):
        path = self.claude / "model-routing.json"
        routes = json.loads(path.read_text())
        routes["models"]["alpha"]["effort_levels"] = ["low", "xhigh"]
        self.put(path, routes)
        path = self.agent / "models.json"
        models = json.loads(path.read_text())
        models["providers"]["lab"]["models"][0]["thinkingLevelMap"]["high"] = None
        self.put(path, models)
        native = json.loads(self.config.read_text())
        native["custom_provider"]["lab"]["models"]["org/alpha"]["thinking"]["effortOptions"] = ["low", "xhigh"]
        self.put(self.config, native)
        for tool, target in (("c", "beta"), ("p", "beta"), ("m", "custom_provider:lab/org/beta")):
            with self.subTest(tool=tool):
                picker = self.open_picker(tool)
                picker.send(b"High")
                picker.wait_for("1/2")
                args = self.launch(picker)
                self.assertEqual(args[args.index("--model") + 1], target)
                args = self.launch(self.open_picker(tool, text=True), b"high\r")
                self.assertEqual(args[args.index("--model") + 1], target)

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_mcode_view_search_resize_and_launch_never_send_a_fictitious_effort(self):
        original = self.config.read_bytes()
        for helper in (False, True):
            with self.subTest(helper=helper):
                picker = self.open_picker("m", helper=helper)
                picker.send(b"alpha xh")
                picker.wait_for("只读")
                picker.resize(52, 24)
                os.killpg(picker.proc.pid, signal.SIGWINCH)
                picker.wait_for("只选模型")
                self.assertEqual(self.launch(picker), ["--model", "custom_provider:lab/org/alpha"])
                self.assertEqual(self.config.read_bytes(), original)
                saved = json.loads(ml.state_path(self.env).read_text())
                self.assertEqual(saved["model"], "custom_provider:lab/org/alpha")
                self.assertNotIn("effort", saved)

    @unittest.skipUnless(shutil.which("fzf"), "requires fzf")
    def test_mcode_layered_escape_cancels_without_launch_or_memory(self):
        picker = self.open_picker("m")
        picker.send(b"\x14")
        picker.wait_for("只读")
        picker.send(b"alpha")
        picker.wait_for("Esc 清空")
        picker.send(b"\x1b")
        picker.wait_for("Esc 返回")
        picker.send(b"\x1b")
        picker.wait_for("选择模型")
        picker.send(b"\x1b")
        picker.finish("已取消启动", code=130)
        self.assertFalse((self.home / "argv.json").exists())
        self.assertFalse(ml.state_path(self.env).exists())

    def test_text_reload_and_number_with_effort(self):
        for tool, option in (("c", "--effort"), ("p", "--thinking"), ("m", None)):
            with self.subTest(tool=tool):
                self.write_catalog()
                picker = self.open_picker(tool, text=True)
                self.write_catalog(("gamma", "alpha", "beta"))
                picker.send(b"r\r")
                picker.wait_for("Gamma")
                args = self.launch(picker, b"1 xh\r" if option else b"gamma xh\r")
                if option:
                    self.assertEqual(args[args.index("--model") + 1], "gamma")
                    self.assertEqual(args[args.index(option) + 1], "xhigh")
                else:
                    self.assertEqual(args, ["--model", "custom_provider:lab/org/gamma"])

    def test_bad_configuration_keeps_old_menu_until_repaired(self):
        for tool, path in (("c", self.claude / "settings.json"), ("p", self.agent / "settings.json"),
                           ("m", self.config)):
            with self.subTest(tool=tool):
                self.write_catalog()
                picker = self.open_picker(tool, text=True)
                self.write_catalog(("gamma", "alpha", "beta"))
                path.write_text("{broken")
                picker.send(b"r\r")
                picker.wait_for("刷新失败")
                picker.wait_for("q 取消")
                self.assertNotIn(b"Gamma", picker.output)
                self.write_catalog(("gamma", "alpha", "beta"))
                picker.send(b"r\r")
                picker.wait_for("Gamma")
                args = self.launch(picker, b"1\r")
                self.assertTrue(args[args.index("--model") + 1].endswith("gamma"))


if __name__ == "__main__":
    unittest.main()

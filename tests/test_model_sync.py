"""Isolated projections, inventory management and MCode picker contracts."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import compaction_sync as cs
import mcode_launch as ml
import model_catalog as mc
import model_config as cfg
import model_sync as ms
import tui_picker as ui


class ModelSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, {"HOME": temp.name, "PATH": os.environ["PATH"], "TERM": "xterm"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.paths = cs.resolve_paths()
        self.manifest = cfg.registry_path(os.environ, self.home)
        self.mpath = cfg.mcode_path(os.environ, self.home)
        self.sources = [self.paths.claude_routing_path, self.paths.claude_settings_path,
                        self.paths.pi_models_path, self.paths.pi_settings_path, self.paths.store_path, self.mpath]
        self.put(self.paths.pi_models_path, {"providers": {"gw": {
            "api": "openai-completions", "name": "Local", "baseUrl": "http://localhost:8888/v1",
            "compat": {"supportsDeveloperRole": False}, "models": [
                {"id": "org/test", "name": "Test", "contextWindow": 200000, "maxTokens": 8000,
                 "input": ["text", "image"], "reasoning": True, "thinkingLevelMap": {"high": "high"}},
                {"id": "not-enabled", "contextWindow": 999}, {"id": "antigravity/excluded"}]}}})
        self.put(self.paths.pi_settings_path, {
            "defaultModel": "org/test", "enabledModels": ["gw/org/test"],
            "modelThinkingLevels": {"gw/org/test": "high"},
            "compaction": {"modelOverrides": {"gw/org/test": {"keepRecentTokens": 23000}}}})
        self.put(self.paths.pi_agent_dir / "auth.json", {"gw": {"type": "api_key", "key": "mock-private"}})
        self.put(self.paths.claude_routing_path, {"models": {"org/test": {
            "label": "Claude Label", "context_tokens": 210000, "billing_source": "Plan", "billing_mode": "keep"}}})
        self.put(self.paths.claude_settings_path, {"model": "unmanaged", "hooks": {"test": 1}, "availableModels": ["unmanaged"]})
        self.put(self.paths.store_path, {"version": 1, "models": {"org/test": 170000}})
        self.put(self.mpath, """# must keep
defaultModel: minimax/native
permissionMode: auto
provider:
  minimax:
    models:
      native: {limit: {context: 500000}}
custom_provider:
  mine:
    options: {apiKey: "unrelated-credential"}
    models:
      other: {}
tui: {theme: light}
""")

    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        path.chmod(0o600)

    def cli(self, *args, expected=0):
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            result = ms.main(list(args))
        report = stream.getvalue()
        self.assertEqual(result, expected, report)
        for secret in ("mock-private", "unrelated-credential"):
            self.assertNotIn(secret, report)
        return report

    def init(self):
        self.cli("init", "--provider", "gw")

    def snapshot(self):
        return [(p.stat().st_mtime_ns, p.read_bytes()) for p in self.sources if p.is_file()]

    def test_bootstrap_is_selective_idempotent_and_private(self):
        before = self.snapshot()
        self.cli("init", "--provider", "gw", "--dry-run")
        self.assertFalse(self.manifest.exists())
        self.init()
        inventory = json.loads(self.manifest.read_text())
        self.assertEqual(len(inventory["models"]), 1)
        self.assertNotIn("mock-private", self.manifest.read_text())
        self.assertNotIn("unrelated-credential", self.manifest.read_text())
        self.assertEqual(self.manifest.stat().st_mode & 0o777, 0o600)
        self.cli("init", "--provider", "gw", expected=2)
        self.cli("check", expected=1)
        self.cli("sync", "--dry-run")
        self.assertEqual(self.snapshot(), before)
        self.cli("sync")
        after = self.snapshot()
        self.cli("sync")
        self.cli("check")
        self.assertEqual(self.snapshot(), after)
        text = self.mpath.read_text()
        self.assertTrue(text.startswith("# must keep"))
        native = yaml.safe_load(text)
        self.assertEqual(native["permissionMode"], "auto")
        self.assertEqual(native["defaultModel"], "minimax/native")
        self.assertEqual(native["tui"], {"theme": "light"})
        self.assertEqual(native["custom_provider"]["mine"]["options"]["apiKey"], "unrelated-credential")
        provider = native["custom_provider"]["aipane-gw"]
        self.assertEqual(provider["options"]["apiKey"], "$" + "{AIPANE_MCODE_GW_KEY}")
        self.assertNotIn("mock-private", text)
        row = provider["models"]["org/test"]
        self.assertEqual(row["limit"], {"context": 210000, "output": 8000})
        self.assertEqual(row["thinking"], {"effortOptions": ["high"], "defaultEffort": "high"})
        self.assertTrue(row["capabilities"]["support_image"])
        self.assertFalse(row["compat"]["supportsDeveloperRole"])
        routing = json.loads(self.paths.claude_routing_path.read_text())
        self.assertEqual(routing["models"]["org/test"]["billing_mode"], "keep")
        settings = json.loads(self.paths.claude_settings_path.read_text())
        self.assertEqual(settings["modelSettings"]["org/test"]["autoCompactWindow"], 170000)
        self.assertEqual(settings["modelPicker"]["options"][0]["label"], "Claude Label")
        self.assertEqual(settings["hooks"], {"test": 1})
        self.assertEqual(settings["model"], "unmanaged")
        prefs = json.loads(self.paths.pi_settings_path.read_text())
        self.assertEqual(prefs["compaction"]["modelOverrides"]["gw/org/test"],
                         {"reserveTokens": 30000, "keepRecentTokens": 23000})

    def test_single_gateway_add_and_compaction_edits(self):
        self.init()
        data = {"next": {"limit": {"context": 300000, "output": 32768}, "reasoning": True,
                         "variants": {"high": {"reasoningEffort": "high"}},
                         "options": {"reasoningEffort": "high"}, "modalities": {"input": ["text", "image", "video"]}}}
        with patch.object(ms, "gateway_models", return_value=data):
            self.cli("add", "bad", "--provider", "gw", expected=2)
            for _ in range(2):
                self.cli("add", "next", "--provider", "gw", "--compact", "270000")
        self.assertEqual(json.loads(self.paths.store_path.read_text())["models"]["next"], 270000)
        self.assertEqual(json.loads(self.paths.pi_settings_path.read_text())["enabledModels"].count("gw/next"), 1)
        self.assertIn("next", yaml.safe_load(self.mpath.read_text())["custom_provider"]["aipane-gw"]["models"])
        cs.set_model_compaction("next", 240000, paths=self.paths)
        self.cli("sync")
        self.assertEqual(json.loads(self.paths.store_path.read_text())["models"]["next"], 240000)
        self.assertEqual(json.loads(self.paths.claude_routing_path.read_text())["models"]["next"]["auto_compact_window"], 240000)

    def test_untrusted_endpoint_or_name_conflict_cannot_replace_configuration(self):
        self.init()
        inv = json.loads(self.manifest.read_text())
        before = self.snapshot()
        inv["providers"]["gw"]["base_url"] = "https://example.org/v1"
        self.put(self.manifest, inv)
        self.cli("sync", expected=2)
        self.assertEqual(before, self.snapshot())
        inv["providers"]["gw"]["base_url"] = "http://localhost:8888/v1"
        self.put(self.manifest, inv)
        self.put(self.mpath, self.mpath.read_text().replace("  mine:", "  aipane-gw:"))
        before = self.snapshot()
        self.cli("sync", expected=2)
        self.assertEqual(before, self.snapshot())

    def test_yaml_parse_error_and_atomic_rollback(self):
        self.init()
        before = self.snapshot()
        replace = Path.replace
        def fail_native(path, dest):
            if dest == self.mpath:
                raise OSError("simulated disk failure")
            return replace(path, dest)
        with patch.object(Path, "replace", fail_native):
            self.cli("sync", expected=2)
        self.assertEqual([v for _, v in self.snapshot()], [v for _, v in before])
        self.assertFalse(list(self.home.rglob("*.tmp")))
        for invalid in ("bad: [mock-private", "custom_provider: {}\ncustom_provider: {}\n"):
            self.put(self.mpath, invalid)
            before = self.snapshot()
            self.cli("sync", expected=2)
            self.assertEqual(before, self.snapshot())

    def test_picker_width_selection_resume_and_passthrough(self):
        self.init()
        self.cli("sync")
        items = mc._load_mcode(os.environ, self.home)[0]
        chosen = "custom_provider:aipane-gw/org/test"
        for width in (44, 56, 78, 140):
            page = ml.picker_page(items, env=os.environ, columns=width, billing={chosen: "Plan"})
            for row in page.rows:
                line = row.narrow_summary if width < 78 else row.wide_summary
                self.assertLessEqual(ui.cell_width(ui.strip_ansi(line)), width - ui.ROW_CHROME_WIDTH)
            self.assertIn("Plan", next(row for row in page.rows if row.key == chosen).details)
        with (patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(sys.stderr, "isatty", return_value=True),
              patch.object(sys.stdout, "isatty", return_value=True),
              patch.object(ml.shutil, "which", return_value="/tmp/mcode"),
              patch.object(ml.ui, "select", return_value=chosen) as select,
              patch.object(ml.os, "execve") as run):
            ml.launch([])
            self.assertEqual(ml.preferred(items, os.environ), chosen)
            self.assertEqual(run.call_args.args[1], ["/tmp/mcode", "--model", chosen])
            self.assertEqual(run.call_args.args[2]["AIPANE_MCODE_GW_KEY"], "mock-private")
            state = ml.state_path(os.environ)
            self.assertNotIn("mock-private", state.read_text())
            for argv in (["--session"], ["--session", "test"], ["-c"], ["--model", "minimax/native"],
                         ["exec", "hello"], ["provider", "list"], ["--help"], ["--profile", "alt"]):
                ml.launch(argv)
                self.assertEqual(run.call_args.args[1], ["/tmp/mcode", *argv])
            self.assertNotIn("AIPANE_MCODE_GW_KEY", run.call_args.args[2])
            os.environ["AIPANE_AUTO_RESUME"] = "1"
            ml.launch([])
            self.assertNotIn("AIPANE_AUTO_RESUME", run.call_args.args[2])
            self.assertEqual(select.call_count, 1)
            self.assertEqual(ml.preferred(items, os.environ), chosen)

    def test_external_lock_and_wrong_yaml_type_are_not_overwritten(self):
        self.init()
        lock = Path(str(self.mpath) + ".lock")
        self.put(lock, "native-lock")
        before = self.snapshot()
        self.cli("sync", expected=2)
        self.assertEqual(lock.read_text(), "native-lock")
        self.assertEqual(self.snapshot(), before)
        lock.unlink()
        for data in ("[]", "custom_provider: []", "provider: 123", "custom_provider: {}\ncustom_provider: {}"):
            self.put(self.mpath, data)
            before = self.snapshot()
            self.cli("sync", expected=2)
            self.assertEqual(self.snapshot(), before)

    def test_mcode_only_does_not_create_or_change_shared_windows(self):
        self.init()
        inventory = json.loads(self.manifest.read_text())
        inventory["models"][0]["targets"] = "m"
        self.put(self.manifest, inventory)
        self.paths.store_path.unlink()
        other = {path: path.read_bytes() for path in self.sources if path not in (self.paths.store_path, self.mpath)}
        self.cli("sync")
        self.assertFalse(self.paths.store_path.exists())
        self.assertEqual(other, {path: path.read_bytes() for path in other})
        self.assertIn("aipane-gw", yaml.safe_load(self.mpath.read_text())["custom_provider"])
        self.cli("check")

    def test_metadata_change_updates_all_targets_and_invalid_types_abort(self):
        self.init()
        self.cli("sync")
        inventory = json.loads(self.manifest.read_text())
        entry = inventory["models"][0]
        before = self.snapshot()
        for field, bad in (("reasoning", "false"), ("input", "text"), ("targets", ["p"]), ("context", True)):
            old = entry[field]
            entry[field] = bad
            self.put(self.manifest, inventory)
            self.cli("sync", expected=2)
            self.assertEqual(before, self.snapshot())
            entry[field] = old
        entry.update(context=250000, output=16000, reasoning=False, thinking={})
        self.put(self.manifest, inventory)
        self.cli("sync")
        option = json.loads(self.paths.claude_settings_path.read_text())["modelPicker"]["options"][0]
        self.assertIn("上下文 250K", option["description"])
        model = json.loads(self.paths.pi_models_path.read_text())["providers"]["gw"]["models"][0]
        self.assertEqual((model["contextWindow"], model["maxTokens"]), (200000, 16000))
        native = yaml.safe_load(self.mpath.read_text())["custom_provider"]["aipane-gw"]["models"]["org/test"]
        self.assertNotIn("thinking", native)
        self.assertEqual(native["limit"]["context"], 250000)
        self.cli("check")

    def test_native_recovery_and_help_do_not_require_a_readable_inventory(self):
        self.init()
        self.cli("sync")
        key = "AIPANE_MCODE_GW_KEY"
        os.environ[key] = "inherited"
        with (patch.object(ml.shutil, "which", return_value="/tmp/mcode"),
              patch.object(ml.os, "execve") as run, redirect_stderr(io.StringIO()) as log):
            for args in (["--help"], ["--version"], ["--profile=alternate"]):
                ml.launch(args)
                self.assertNotIn(key, run.call_args.args[2])
            self.manifest.write_text("{invalid")
            ml.launch(["--session", "recover"])
            self.assertEqual(run.call_args.args[1], ["/tmp/mcode", "--session", "recover"])
            self.assertNotIn(key, run.call_args.args[2])
            self.assertNotIn("mock-private", log.getvalue())
            self.assertNotIn("{invalid", log.getvalue())

    def test_cancel_does_not_launch_or_remember(self):
        self.init()
        self.cli("sync")
        with (patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(sys.stderr, "isatty", return_value=True),
              patch.object(sys.stdout, "isatty", return_value=True),
              patch.object(ml.shutil, "which", return_value="/tmp/mcode"),
              patch.object(ml.ui, "select", side_effect=KeyboardInterrupt),
              patch.object(ml.os, "execve") as run):
            with self.assertRaises(KeyboardInterrupt):
                ml.launch([])
            run.assert_not_called()
            self.assertFalse(ml.state_path(os.environ).exists())


if __name__ == "__main__":
    unittest.main()

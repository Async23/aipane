"""Behavioral tests. No real agent or personal skill is read."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/sync.py"
AGENTS = {
    "c": "Claude Code",
    "x": "Codex",
    "d": "dsh-TUI",
    "g": "Grok",
    "p": "Pi",
    "k": "Kimi Code",
    "a": "Antigravity",
    "m": "MiniMax Code",
}


class SyncTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.hub = self.home / ".agents/skills"
        self.claude = self.home / ".claude/skills"
        self.ai = self.home / "ai"
        self.tools(AGENTS)

    def tools(self, agents):
        lines = "".join(f"  {k}  {v}  (never-run-{k})\n" for k, v in agents.items())
        self.ai.write_text('#!/bin/sh\n[ "$*" = --help ] || exit 13\ncat <<EOF\nTools:\n' + lines + "\nEOF\n")
        self.ai.chmod(0o755)

    def put(self, file, text):
        file = self.home / file
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        return file

    def skill(self, root, name, extra="", body="Test"):
        return self.put(
            Path(root) / name / "SKILL.md",
            f"---\nname: {name}\ndescription: >-\n  Local test\n{extra}---\n{body}",
        ).parent

    def run_sync(self, *args, status=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--json", *args],
            env={
                "HOME": str(self.home),
                "PATH": f"{self.home}:{os.defpath}",
                "PYTHONPATH": str(Path(yaml.__file__).parent.parent),
            },
            cwd=self.home,
            capture_output=True,
            text=True,
            check=False,
            timeout=12,
        )
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:512])
        return json.loads(result.stdout) if result.stdout else result.stderr

    def test_audit_then_create_only_missing_links_and_converge(self):
        self.skill(self.hub, "example")
        before = self.run_sync("--check")
        self.assertEqual(before["skills"]["example"]["missing"], ["c"])
        self.assertFalse(self.claude.exists())
        result = self.run_sync("--apply")
        self.assertEqual(result["actions"][0]["action"], "linked")
        self.assertEqual(len(result["skills"]["example"]["visible"]), 8)
        self.assertEqual((self.claude / "example").readlink(), self.hub / "example")
        self.assertFalse((self.home / ".grok/skills").exists())
        self.assertEqual(self.run_sync("--apply")["actions"], [])

    def test_custom_source_is_selective_and_preserves_two_hops(self):
        repo = self.skill("checkout/skills", "fresh")
        self.skill(self.hub, "another")
        args = ["--source", str(repo), "--apply"]
        self.assertEqual(len(self.run_sync(*args)["actions"]), 2)
        self.assertEqual((self.claude / "fresh").readlink(), self.hub / "fresh")
        self.assertEqual((self.hub / "fresh").readlink(), repo)
        self.assertFalse((self.claude / "another").exists())
        self.assertEqual(self.run_sync(*args)["actions"], [])
        other = self.skill("other/skills", "fresh")
        result = self.run_sync("--source", str(other), "--apply", status=1)
        self.assertEqual(result["actions"][0]["action"], "source-conflict")
        self.assertEqual((self.hub / "fresh").readlink(), repo)

    def test_disable_and_manual_are_different(self):
        skill = self.skill(self.hub, "hidden", "disable-model-invocation: true\n")
        path = str(skill / "SKILL.md")
        self.put(".pi/agent/skill-control.json", json.dumps({"blockedPaths": [path]}))
        self.put(".codex/config.toml", f'[[skills.config]]\npath="{path}"\nenabled=false\n')
        self.put(".grok/config.toml", '[skills]\ndisabled=["hidden"]\n')
        r = self.run_sync("--apply")["skills"]["hidden"]
        self.assertEqual(set(r["disabled"]), {"x", "g", "p"})
        self.assertTrue(r["visible"]["c"]["manual"])
        for directory in (".grok", ".pi/agent", ".codex"):
            self.assertFalse((self.home / directory / "skills/hidden").exists())

    def test_manual_codex_policy_and_restricted_minimax(self):
        path = self.skill(self.hub, "explicit")
        self.put(path / "agents/openai.yaml", "policy:\n  allow_implicit_invocation: false\n")
        self.put(".minimax/config.yaml", "skills:\n  external:\n    enabled: false\n")
        r = self.run_sync("--apply")
        self.assertTrue(r["skills"]["explicit"]["visible"]["x"]["manual"])
        self.assertNotIn("m", r["skills"]["explicit"]["visible"])
        self.assertFalse((self.home / ".minimax/skills").exists())

    def test_codex_qualified_name_is_not_a_second_install(self):
        source = self.skill("repo/skills", "sample")
        self.put("repo/.claude-plugin/plugin.json", '{"name":"package"}')
        result = self.run_sync("--apply", "--source", str(source))
        self.assertEqual(
            result["summary"], {"union": 1, "common": 1, "different_text": 0, "different_effective_text": 0}
        )
        visible = result["skills"]["sample"]["visible"]
        self.assertEqual(visible["x"]["command"], "package:sample")
        self.assertEqual(visible["c"]["command"], "sample")
        self.assertEqual(len({r["sha256"] for r in visible.values()}), 1)

    def test_bad_config_does_not_leak_content_or_create_links(self):
        self.skill(self.hub, "untouched")
        self.put(".minimax/config.yaml", "test: [PRIVATE_MARKER")
        error = self.run_sync("--apply", status=1)
        self.assertNotIn("PRIVATE_MARKER", error)
        self.assertIn("config.yaml", error)
        self.assertFalse(self.claude.exists())

    def test_no_install_from_file_symlink_or_alias_of_hub(self):
        source = self.skill("source", "sample")
        self.hub.mkdir(parents=True)
        via = self.hub / "sample"
        via.mkdir()
        (via / "SKILL.md").symlink_to(source / "SKILL.md")
        result = self.run_sync("--apply", status=1)
        self.assertTrue(any(a["action"] == "unsafe-root" for a in result["actions"]))
        for key in ("x", "m"):
            self.assertNotIn(key, result["skills"]["sample"]["visible"])
            self.assertNotIn(key, result["skills"]["sample"]["disabled"])
            self.assertEqual(result["agents"][key]["unsupported"]["sample"], "unsupported-file-symlink")
        self.assertFalse(self.claude.exists())
        (self.home / "else").symlink_to(self.hub)
        self.run_sync("--apply", "--source", "else/sample", status=1)
        self.assertFalse(self.claude.exists())

    def test_codex_last_matching_rule_wins_across_selectors_and_canonical_paths(self):
        target = self.skill("repo/skills", "choice")
        self.hub.mkdir(parents=True)
        (self.hub / "choice").symlink_to(target)
        real = f'path="{target / "SKILL.md"}"'
        logical = f'path="{self.hub / "choice/SKILL.md"}"'
        name = 'name=" choice "'
        for earlier, later in ((name, name), (logical, real), (name, real), (logical, name)):
            for enabled in (False, True):
                with self.subTest(earlier=earlier, later=later, enabled=enabled):
                    self.put(
                        ".codex/config.toml",
                        f"[[skills.config]]\n{earlier}\nenabled={str(not enabled).lower()}\n"
                        f"[[skills.config]]\n{later}\nenabled={str(enabled).lower()}\n",
                    )
                    r = self.run_sync()["skills"]["choice"]
                    self.assertEqual("x" in r["visible"], enabled)
                    self.assertEqual("x" in r["disabled"], not enabled)

    def test_codex_only_matches_the_qualified_name_and_ignores_double_selectors(self):
        target = self.skill("repo/skills", "foo")
        self.put("repo/.claude-plugin/plugin.json", '{"name":"pack"}')
        self.hub.mkdir(parents=True)
        (self.hub / "foo").symlink_to(target)
        config = self.put(
            ".codex/config.toml",
            '[[skills.config]]\nname="foo"\nenabled=false\n'
            f'[[skills.config]]\nname="pack:foo"\npath="{target}/SKILL.md"\nenabled=false\n',
        )
        self.assertIn("x", self.run_sync()["skills"]["foo"]["visible"])
        config.write_text('[[skills.config]]\nname="pack:foo"\nenabled=false\n')
        self.assertEqual(self.run_sync()["skills"]["foo"]["disabled"], ["x"])

    def test_antigravity_prefers_workspace_hub_only_at_or_below_home(self):
        shared = self.skill(self.hub, "choice", body="shared")
        self.skill(".gemini/config/skills", "choice", body="local")
        (self.home / "work").mkdir()
        for path in (self.home, self.home / "work"):
            result = self.run_sync("--workspace", str(path))
            row = result["skills"]["choice"]
            self.assertEqual(row["visible"]["a"]["path"], "~/.agents/skills/choice")
            self.assertTrue(row["different_text"])
            self.assertFalse(row["different_effective_text"])
            self.assertTrue((shared / "SKILL.md").is_file())
        with tempfile.TemporaryDirectory() as outside:
            row = self.run_sync("--workspace", outside)["skills"]["choice"]
            self.assertEqual(row["visible"]["a"]["path"], "~/.gemini/config/skills/choice")
            self.assertTrue(row["different_effective_text"])

    def test_minimax_ignores_claude_invocation_flags(self):
        self.skill(self.hub, "example", "disable-model-invocation: true\nuser-invocable: false\n")
        v = self.run_sync("--apply")["skills"]["example"]["visible"]
        self.assertTrue(v["c"]["manual"])
        self.assertFalse(v["m"]["manual"])
        self.assertFalse(v["m"]["hidden_command"])

    def test_grok_plugin_discovery_is_independent_of_skill_compatibility(self):
        self.skill(self.hub, "shared")
        self.skill("plugin/skills", "shared", body="alternate")
        self.skill("plugin/skills", "other")
        self.put(
            ".claude/plugins/installed_plugins.json",
            json.dumps(
                {"plugins": {"pack@market": [{"scope": "user", "installPath": str(self.home / "plugin")}]}}
            ),
        )
        self.put(".claude/settings.json", '{"enabledPlugins":{"pack@market":true}}')
        config = self.put(".grok/config.toml", "[compat.claude]\nskills=false\n")
        report = self.run_sync()
        g = report["agents"]["g"]
        self.assertFalse(g["plugins"])
        self.assertTrue(g["plugin_entries"]["pack:shared"]["disabled"])
        self.assertTrue(g["plugin_entries"]["pack:shared"]["collision"])
        self.assertFalse(g["plugin_entries"]["pack:other"]["collision"])
        self.assertEqual(report["skills"]["shared"]["visible"]["g"]["invocable_as"], "user:shared")
        self.assertNotIn("g", report["skills"]["shared"]["disabled"])
        config.write_text("[compat.claude]\nskills=true\n")
        g = self.run_sync()["agents"]["g"]
        self.assertEqual(g["plugins"], {"other": "pack:other"})
        self.assertFalse(g["plugin_entries"]["pack:shared"]["disabled"])
        config.write_text('[plugins]\ndisabled=["pack"]\n')
        self.assertFalse(self.run_sync()["agents"]["g"]["plugin_entries"])
        self.put(".claude/settings.json", '{"enabledPlugins":{"pack@market":false}}')
        config.write_text('[plugins]\nenabled=["pack"]\n')
        self.assertEqual(self.run_sync()["agents"]["g"]["plugins"], {"other": "pack:other"})

    def test_disabled_plugin_not_shared_and_active_alias_preserved(self):
        self.skill(self.hub, "alias")
        self.skill("plugin/skills", "alias", body="Claude variant")
        self.skill("plugin/skills", "plugin-only")
        self.put(
            ".claude/plugins/installed_plugins.json",
            json.dumps(
                {"plugins": {"pack@market": [{"scope": "user", "installPath": str(self.home / "plugin")}]}}
            ),
        )
        self.put(".claude/settings.json", '{"enabledPlugins":{"pack@market":true}}')
        r = self.run_sync("--apply")
        self.assertEqual(r["skills"]["alias"]["visible"]["c"]["command"], "pack:alias")
        self.assertTrue(r["skills"]["alias"]["different_text"])
        self.assertNotIn("plugin-only", r["skills"])
        self.assertFalse(self.claude.exists())
        self.put(".claude/settings.json", '{"enabledPlugins":{"pack@market":false}}')
        self.assertEqual(self.run_sync()["skills"]["alias"]["missing"], ["c"])

    def test_host_only_requires_explicit_promotion(self):
        src = self.skill(".codex/skills", "solo")
        self.put(".pi/agent/settings.json", '{"skills":["~/.codex/skills"]}')
        r = self.run_sync("--apply")
        self.assertEqual(set(r["skills"]["solo"]["visible"]), {"x", "p", "m"})
        self.assertFalse(self.hub.exists())
        r = self.run_sync("--apply", "--promote", "solo")
        self.assertEqual(len(r["skills"]["solo"]["visible"]), 8)
        self.assertEqual((self.hub / "solo").readlink(), src)
        self.assertEqual((self.claude / "solo").readlink(), self.hub / "solo")
        self.assertEqual(self.run_sync("--apply", "--promote", "solo")["actions"], [])

    def test_private_collision_and_foreign_link_do_not_get_replaced(self):
        self.skill(".codex/skills", "mixed")
        self.skill(self.claude, "mixed", body="Local")
        self.run_sync("--apply", "--promote", "mixed", status=1)
        self.assertFalse((self.hub / "mixed").exists())
        self.skill(self.hub, "mixed")
        self.skill(self.hub, "broken")
        broken = self.claude / "broken"
        broken.symlink_to("absent")
        r = self.run_sync("--apply", status=1)
        self.assertTrue(r["skills"]["mixed"]["different_text"])
        self.assertFalse((self.claude / "mixed").is_symlink())
        self.assertEqual(str(broken.readlink()), "absent")

    def test_nested_is_optional_and_never_published_twice(self):
        parent = self.skill(self.hub, "bundle")
        child = self.skill(parent / "skills", "leaf")
        self.put(parent / "reference/skill.md", "This is documentation.")
        r = self.run_sync("--apply")
        self.assertEqual(set(r["skills"]["leaf"]["visible"]), {"x", "g"})
        self.assertNotIn("reference", r["skills"])
        self.assertTrue(any(n["path"].endswith("reference/skill.md") for n in r["notes"]))
        r = self.run_sync("--apply", "--include-nested")
        self.assertEqual(len(r["skills"]["leaf"]["visible"]), 8)
        self.assertEqual((self.claude / "leaf").readlink(), child)
        self.assertFalse((self.hub / "leaf").exists())
        self.assertFalse((self.home / ".minimax/skills/leaf").exists())
        self.assertFalse(
            any(a["action"] == "linked" for a in self.run_sync("--apply", "--include-nested")["actions"])
        )

    def test_only_bundle_with_children_preserves_other_entries(self):
        parent = self.skill(self.hub, "pack")
        self.skill(parent / "skills", "part")
        self.skill(self.hub, "another")
        r = self.run_sync("--apply", "--only", "pack", "--include-nested")
        self.assertEqual(len(r["skills"]["part"]["visible"]), 8)
        self.assertEqual(r["skills"]["another"]["missing"], ["c"])
        self.assertEqual((self.claude / "part/../../SKILL.md").resolve(), parent / "SKILL.md")

    def test_projects_builtins_and_invalid_entries_are_scoped(self):
        self.skill("work/.agents/skills", "project")
        self.skill(".codex/skills/.system", "system")
        self.put(self.hub / "bad/SKILL.md", "---\nname: bad\n---")
        self.put(self.hub / "empty/data", "empty")
        r = self.run_sync("--workspace", "work")
        self.assertEqual(r["skills"], {})
        self.assertEqual(r["project_candidates"][0]["name"], "project")
        self.assertEqual(r["agents"]["x"]["builtin_candidates"], ["system"])
        self.assertTrue(r["notes"])
        self.run_sync("--workspace", "work", "--apply", status=2)
        self.assertFalse(self.claude.exists())

    def test_roster_changes_and_invalid_selector_fail_closed(self):
        self.skill(self.hub, "one")
        self.tools({"x": "Codex"})
        self.assertEqual(set(self.run_sync()["agents"]), {"x"})
        self.run_sync("--only", "typo", "--apply", status=1)
        self.tools({"x": "Another tool"})
        self.run_sync("--apply", status=1)
        self.ai.write_text("#!/bin/sh\necho drift\n")
        self.run_sync("--apply", status=1)
        self.assertFalse(self.claude.exists())

    def test_redirected_root_is_not_written_through(self):
        self.skill(self.hub, "example")
        target = self.home / "elsewhere"
        target.mkdir()
        self.claude.parent.mkdir()
        self.claude.symlink_to(target)
        self.run_sync("--apply", status=1)
        self.assertEqual(list(target.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

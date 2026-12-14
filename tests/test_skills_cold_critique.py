#!/usr/bin/env python3
"""Bridge skills/aipane-cold-critique tests and basic skill metadata checks into top-level unittest discovery."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import unittest

try:
    from skill_test_bridge import run_skill_unittest_suite
except ImportError:
    from tests.skill_test_bridge import run_skill_unittest_suite


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
COLD_CRITIQUE_TESTS_DIR = SKILLS_DIR / "aipane-cold-critique" / "tests"
FRONTMATTER_NAME_RE = re.compile(r"^name:\s*['\"]?([a-z0-9-]+)['\"]?\s*$", re.MULTILINE)


class SkillsContractTests(unittest.TestCase):
    def test_all_skills_have_matching_frontmatter_and_readme_entry(self) -> None:
        skill_dirs = sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))
        self.assertGreaterEqual(len(skill_dirs), 8)
        index_readme = (SKILLS_DIR / "README.md").read_text(encoding="utf-8")

        for skill_dir in skill_dirs:
            self.assertTrue(skill_dir.name.startswith("aipane-"), f"unexpected skill prefix: {skill_dir.name}")
            skill_md = skill_dir / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"missing SKILL.md in {skill_dir}")
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), f"missing YAML frontmatter in {skill_md}")
            header = text.split("\n---", 1)[0]
            match = FRONTMATTER_NAME_RE.search(header)
            self.assertIsNotNone(match, f"missing frontmatter name in {skill_md}")
            self.assertEqual(match.group(1), skill_dir.name)
            self.assertIn(f"`{skill_dir.name}`", index_readme)
            self.assertIn(f"({skill_dir.name}/SKILL.md)", index_readme)

    def test_skill_bridges_do_not_use_in_process_loader_discover(self) -> None:
        bridge_files = sorted((REPO_ROOT / "tests").glob("test_skills_*.py"))
        self.assertTrue(bridge_files, "no tests/test_skills_*.py bridge files found")

        for bridge_path in bridge_files:
            rel = bridge_path.relative_to(REPO_ROOT)
            tree = ast.parse(bridge_path.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "load_tests":
                    self.fail(
                        f"{rel}:{node.lineno} defines load_tests(); use skill_test_bridge.run_skill_unittest_suite() instead"
                    )
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "discover"
                ):
                    self.fail(
                        f"{rel}:{node.lineno} calls .discover() in-process; use skill_test_bridge.run_skill_unittest_suite() instead"
                    )

    def test_skill_unittest_suite(self) -> None:
        run_skill_unittest_suite(self, COLD_CRITIQUE_TESTS_DIR)


if __name__ == "__main__":
    unittest.main()

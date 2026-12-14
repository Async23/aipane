#!/usr/bin/env python3
"""Bridge skills/aipane-image-annotate tests and skill contract checks into top-level unittest discovery."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

try:
    from skill_test_bridge import run_skill_unittest_suite
except ImportError:
    from tests.skill_test_bridge import run_skill_unittest_suite


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
SKILL_NAME = "aipane-image-annotate"
SKILL_DIR = SKILLS_DIR / SKILL_NAME
IMAGE_ANNOTATE_TESTS_DIR = SKILL_DIR / "tests"
EXPECTED_SCRIPTS = (
    "annotate.py",
    "intake.py",
    "locate.py",
    "render.py",
)
FRONTMATTER_NAME_RE = re.compile(r"^name:\s*['\"]?([a-z0-9-]+)['\"]?\s*$", re.MULTILINE)
FRONTMATTER_DESC_RE = re.compile(r"^description:\s*\S+", re.MULTILINE)
DISABLE_MODEL_INVOCATION_RE = re.compile(r"^disable-model-invocation:\s*true\s*$", re.MULTILINE)


class ImageAnnotateSkillContractTests(unittest.TestCase):
    def test_skill_files_frontmatter_and_readme_entry(self) -> None:
        skill_md = SKILL_DIR / "SKILL.md"
        spec_md = SKILL_DIR / "references" / "spec.md"

        self.assertTrue(skill_md.is_file(), f"missing {skill_md}")
        self.assertTrue(spec_md.is_file(), f"missing {spec_md}")

        for script_name in EXPECTED_SCRIPTS:
            script_path = SKILL_DIR / "scripts" / script_name
            self.assertTrue(script_path.is_file(), f"missing script {script_path}")

        text = skill_md.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"), f"missing YAML frontmatter in {skill_md}")
        header = text.split("\n---", 1)[0]

        name_match = FRONTMATTER_NAME_RE.search(header)
        self.assertIsNotNone(name_match, f"missing frontmatter name in {skill_md}")
        self.assertEqual(name_match.group(1), SKILL_NAME)
        self.assertIsNotNone(FRONTMATTER_DESC_RE.search(header), f"missing frontmatter description in {skill_md}")
        self.assertIsNone(
            DISABLE_MODEL_INVOCATION_RE.search(header),
            f"{SKILL_NAME} should remain model-invocable",
        )

        index_readme = (SKILLS_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"`{SKILL_NAME}`", index_readme)
        self.assertIn(f"({SKILL_NAME}/SKILL.md)", index_readme)

    def test_skill_unittest_suite(self) -> None:
        run_skill_unittest_suite(self, IMAGE_ANNOTATE_TESTS_DIR)


if __name__ == "__main__":
    unittest.main()

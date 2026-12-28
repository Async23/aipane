"""Run the search skill's isolated tests without requiring a global CLI installation."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from skill_test_bridge import run_skill_unittest_suite
except ImportError:
    from tests.skill_test_bridge import run_skill_unittest_suite

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "aip-web-search"


class WebSearchTests(unittest.TestCase):
    def test_skill_entrypoints(self):
        header = (SKILL / "SKILL.md").read_text(encoding="utf-8").split("\n---", 1)[0]
        self.assertIn(f"\nname: {SKILL.name}\n", header)
        self.assertIn("\ndescription: ", header)
        self.assertTrue((SKILL / "scripts" / "agent_search" / "__main__.py").is_file())
        for index in ("README.md", "README_CN.md", "skills/README.md"):
            content = (ROOT / index).read_text(encoding="utf-8")
            self.assertIn(f"{SKILL.name}/SKILL.md", content)
            for theme in ("dark", "light"):
                image = f"assets/architecture-{theme}.png"
                self.assertTrue((SKILL / image).is_file())
                self.assertIn(f"{SKILL.name}/{image}", content)

    def test_search_suite(self):
        with patch.dict(os.environ, {"PYTHONPATH": str(SKILL / "scripts")}):
            run_skill_unittest_suite(self, SKILL / "tests", timeout=90)


if __name__ == "__main__":
    unittest.main()

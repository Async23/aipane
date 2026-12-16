"""Check both workstation skills and run their isolated suites."""

import unittest
from pathlib import Path

try:
    from skill_test_bridge import run_skill_unittest_suite
except ImportError:
    from tests.skill_test_bridge import run_skill_unittest_suite


SKILLS = Path(__file__).resolve().parents[1] / "skills"


class SkillManagementTests(unittest.TestCase):
    def test_contracts(self):
        index = (SKILLS / "README.md").read_text()
        for action, extra, reference in [("sync", "catalog", "hosts"), ("update", "sources", "providers")]:
            name = f"aipane-skill-{action}"
            with self.subTest(name=name):
                folder = SKILLS / name
                text = (folder / "SKILL.md").read_text()
                self.assertTrue(text.startswith(f"---\nname: {name}\ndescription: "))
                self.assertIn("--check", text)
                self.assertIn("--apply", text)
                self.assertIn(f"({name}/SKILL.md)", index)
                self.assertIn(f"references/{reference}.md", text)
                self.assertTrue((folder / f"references/{reference}.md").is_file())
                for script in [action, extra]:
                    self.assertTrue((folder / f"scripts/{script}.py").is_file())

    def test_sync(self):
        run_skill_unittest_suite(self, SKILLS / "aipane-skill-sync/tests", timeout=90)

    def test_update(self):
        run_skill_unittest_suite(self, SKILLS / "aipane-skill-update/tests", timeout=90)


if __name__ == "__main__":
    unittest.main()

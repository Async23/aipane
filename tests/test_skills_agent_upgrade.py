#!/usr/bin/env python3
"""Bridge skills/aipane-agent-upgrade tests into top-level unittest discovery."""
from __future__ import annotations

from pathlib import Path
import unittest

try:
    from skill_test_bridge import run_skill_unittest_suite
except ImportError:
    from tests.skill_test_bridge import run_skill_unittest_suite


REPO_ROOT = Path(__file__).resolve().parents[1]
AGENT_UPGRADE_TESTS_DIR = REPO_ROOT / "skills" / "aipane-agent-upgrade" / "tests"


class AgentUpgradeSkillSuiteTests(unittest.TestCase):
    def test_skill_unittest_suite(self) -> None:
        run_skill_unittest_suite(self, AGENT_UPGRADE_TESTS_DIR)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Bridge skills/aipane-agent-upgrade tests into top-level unittest discovery."""
from __future__ import annotations

from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
AGENT_UPGRADE_TESTS_DIR = REPO_ROOT / "skills" / "aipane-agent-upgrade" / "tests"


def load_tests(
    loader: unittest.TestLoader,
    standard_tests: unittest.TestSuite,
    pattern: str | None,
) -> unittest.TestSuite:
    suite = unittest.TestSuite()
    suite.addTests(standard_tests)
    skill_suite = loader.discover(
        start_dir=str(AGENT_UPGRADE_TESTS_DIR),
        pattern="test_*.py",
        top_level_dir=str(AGENT_UPGRADE_TESTS_DIR),
    )
    if skill_suite.countTestCases() == 0:
        raise AssertionError(f"no tests discovered under {AGENT_UPGRADE_TESTS_DIR}")
    suite.addTests(skill_suite)
    return suite


if __name__ == "__main__":
    unittest.main()

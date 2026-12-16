#!/usr/bin/env python3
"""Verify repo-wide skill layout and metadata source invariants."""
from __future__ import annotations

import os
from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"


class SkillLayoutTests(unittest.TestCase):
    def test_no_single_host_openai_yaml(self) -> None:
        skill_dirs = [
            entry
            for entry in sorted(SKILLS_DIR.iterdir())
            if entry.is_dir() and not entry.name.startswith(".")
        ]
        self.assertTrue(skill_dirs, f"expected skill directories under {SKILLS_DIR}")

        offending = [
            str((skill_dir / "agents" / "openai.yaml").relative_to(REPO_ROOT))
            for skill_dir in skill_dirs
            if os.path.lexists(skill_dir / "agents" / "openai.yaml")
        ]
        self.assertEqual(
            offending,
            [],
            "Keep SKILL.md as the single metadata source; remove single-host Codex manifests: "
            + ", ".join(offending),
        )


if __name__ == "__main__":
    unittest.main()

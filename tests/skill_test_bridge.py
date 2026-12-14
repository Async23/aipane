"""Subprocess-isolated unittest bridge helper for standalone ``skills/*/tests`` suites.

Kept strictly Python 3.9+ stdlib-only because ``tests/test_skills_postmortem.py``
imports this module under the Linux Python 3.9 compatibility job.
"""
from __future__ import annotations

from pathlib import Path
import re
import shlex
import subprocess
import sys
import unittest


_RAN_TESTS_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


def run_skill_unittest_suite(
    test_case: unittest.TestCase,
    tests_dir: Path,
    *,
    pattern: str = "test_*.py",
    timeout: float | None = None,
) -> int:
    """Execute ``tests_dir`` in an isolated Python subprocess via ``unittest discover``.

    Running each skill suite in its own interpreter process prevents cross-skill
    ``sys.modules``, ``sys.path``, ``TestLoader._top_level_dir``, environment,
    and monkey-patch collisions while verifying standalone skill execution.

    Returns the number of inner test cases executed.
    """
    resolved_dir = Path(tests_dir).resolve()
    test_case.assertTrue(resolved_dir.is_dir(), f"missing skill tests dir: {resolved_dir}")

    cmd = [sys.executable]
    if sys.dont_write_bytecode:
        cmd.append("-B")
    cmd.extend(
        [
            "-m",
            "unittest",
            "discover",
            "-s",
            str(resolved_dir),
            "-p",
            pattern,
            "-t",
            str(resolved_dir),
            "-v",
        ]
    )

    proc = subprocess.run(
        cmd,
        cwd=str(resolved_dir),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )

    if proc.returncode != 0:
        details = [
            f"isolated skill test suite failed (exit {proc.returncode}):",
            f"  cmd: {shlex.join(cmd)}",
        ]
        if proc.stdout.strip():
            details.append("--- stdout ---\n" + proc.stdout.rstrip())
        if proc.stderr.strip():
            details.append("--- stderr ---\n" + proc.stderr.rstrip())
        test_case.fail("\n".join(details))

    match = _RAN_TESTS_RE.search(proc.stderr) or _RAN_TESTS_RE.search(proc.stdout)
    count = int(match.group(1)) if match is not None else 0
    if count <= 0:
        details = [
            f"no tests discovered under {resolved_dir}",
            f"  cmd: {shlex.join(cmd)}",
        ]
        if proc.stderr.strip():
            details.append("--- stderr ---\n" + proc.stderr.rstrip())
        if proc.stdout.strip():
            details.append("--- stdout ---\n" + proc.stdout.rstrip())
        test_case.fail("\n".join(details))
    return count

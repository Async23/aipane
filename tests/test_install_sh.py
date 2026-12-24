#!/usr/bin/env python3
"""Contract tests for ./install.sh."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"
DOCTOR_BIN = REPO_ROOT / "bin" / "aipane-doctor"

EXPECTED_LINKS = (
    "aipane-models",
    "aipane-mcode-launch",
    "aipane-doctor",
    "aipane-sessions",
    "aipane-cleanup",
    "aipane-activity",
    "aipane-identity",
    "ai-restart",
    "aipane-dsh-tui-pill",
    "tmux-window-wrap",
    "tmux-window-jump",
    "tmux-layout-cycle",
    "tmux-pane-sync",
    "tmux-status-autohide",
    "tmux-session-picker",
    "tmux-session-pick",
    "tmux-close-pick",
    "tmux-rename-window-popup",
    "tmux-close-window-popup",
    "tmux-colour-palette",
)


class InstallScriptTests(unittest.TestCase):
    def run_installer(self, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["ZDOTDIR"] = str(home)
        env["PATH"] = f"{home / '.local/bin'}:{env.get('PATH', '')}"
        return subprocess.run(
            ["/bin/sh", str(INSTALL_SH), *args],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_dry_run_makes_zero_filesystem_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            res = self.run_installer(home, "--dry-run", "--zshrc")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("DRY-RUN", res.stdout)
            self.assertFalse((home / ".local/bin").exists())
            self.assertFalse((home / ".zshrc").exists())

    def test_default_install_links_entrypoints_and_passes_doctor_without_touching_zshrc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            res = self.run_installer(home)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((home / ".zshrc").exists())

            bin_dir = home / ".local/bin"
            for name in EXPECTED_LINKS:
                link = bin_dir / name
                self.assertTrue(link.is_symlink(), f"expected symlink: {link}")
                self.assertEqual(link.resolve(), (REPO_ROOT / "bin" / name).resolve())

            # Re-running is idempotent.
            second = self.run_installer(home)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn(f"linked: 0, unchanged: {len(EXPECTED_LINKS)}", second.stdout)

            doctor = subprocess.run(
                ["python3", str(DOCTOR_BIN), "--root", str(REPO_ROOT), "--home", str(home)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
            self.assertIn("PASS aipane doctor", doctor.stdout)

    def test_zshrc_flag_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            first = self.run_installer(home, "--zshrc")
            self.assertEqual(first.returncode, 0, first.stderr)
            zshrc = home / ".zshrc"
            self.assertTrue(zshrc.is_file())
            initial_text = zshrc.read_text(encoding="utf-8")
            self.assertIn("init.zsh", initial_text)

            second = self.run_installer(home, "--zshrc")
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(zshrc.read_text(encoding="utf-8"), initial_text)

    def test_refuses_to_clobber_regular_file_without_force_and_preserves_pinned_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bin_dir = home / ".local/bin"
            bin_dir.mkdir(parents=True)

            # Regular file blocks overwrite unless --force is given.
            regular = bin_dir / "aipane-sessions"
            regular.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
            failed = self.run_installer(home)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(regular.is_symlink())

            forced = self.run_installer(home, "--force")
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertTrue(regular.is_symlink())

            # Pinned aipane-release runtime symlink is preserved without --force.
            runtime_bin = home / ".local/share/aipane/runtime/current/bin"
            runtime_bin.mkdir(parents=True)
            pinned_target = runtime_bin / "ai-restart"
            pinned_target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            pinned_target.chmod(0o755)
            restart_link = bin_dir / "ai-restart"
            restart_link.unlink()
            restart_link.symlink_to(pinned_target)

            preserved = self.run_installer(home)
            self.assertEqual(preserved.returncode, 0, preserved.stderr)
            self.assertIn("SKIP", preserved.stdout)
            self.assertEqual(os.readlink(restart_link), str(pinned_target))


if __name__ == "__main__":
    unittest.main()

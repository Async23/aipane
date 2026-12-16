"""Exercise real Git objects and an isolated skills hub. No external network."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parents[1] / "aipane-skill-sync/scripts"))
import sources
import update
from catalog import Catalog


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "PATH": os.environ["PATH"],
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "unit@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "unit@example.invalid",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        self.hub = self.home / ".agents/skills"
        self.hub.mkdir(parents=True)
        self.lock = self.hub.parent / ".skill-lock.json"
        self.upstream = self.home / "upstream"
        self.clone = self.home / "clone"
        self.upstream.mkdir()
        self.git(self.upstream, "init", "-b", "main")
        self.skill(self.upstream / "skills/foo", "foo", "old")
        self.skill(self.upstream / "skills/bar", "bar", "unchanged")
        self.commit(self.upstream)
        self.git(self.home, "clone", str(self.upstream), str(self.clone))
        self.before = self.git(self.clone, "rev-parse", "HEAD")
        self.skill(self.upstream / "skills/foo", "foo", "new")
        script = self.upstream / "skills/foo/scripts/run"
        script.parent.mkdir()
        script.write_text("example\n")
        script.chmod(0o755)
        self.commit(self.upstream)
        self.after = self.git(self.upstream, "rev-parse", "HEAD")
        self.tree = self.git(self.upstream, "rev-parse", "HEAD:skills/foo")

    @staticmethod
    def git(path, *args):
        return subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()

    @staticmethod
    def skill(path, name, text):
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Test\n---\n{text}")

    def commit(self, path):
        self.git(path, "add", ".")
        self.git(path, "commit", "-m", "test")

    def locked(self):
        self.skill(self.hub / "foo", "foo", "old")
        record = {
            "skillFolderHash": self.git(self.upstream, "rev-parse", "HEAD~:skills/foo"),
            "sourceType": "github",
            "source": "test/example",
            "skillPath": "skills/foo/SKILL.md",
        }
        self.lock.write_text(json.dumps({"version": 3, "skills": {"foo": record}, "other": [1]}))
        return record

    def run_mode(self, mode, selected=None):
        cat = Catalog(self.home, {"c": "Claude Code", "x": "Codex", "g": "Grok"})
        groups, lock = update.ownership(cat)
        return update.execute(cat, groups, lock, mode, selected or set(), self.home)

    def test_git_groups_symlinks_and_updates_only_once(self):
        for name in ("foo", "bar"):
            (self.hub / name).symlink_to(self.clone / "skills" / name)
        self.lock.write_text('{"version":3,"skills":{"foo":{"source":"stale/owner"}}}')
        records = self.run_mode("check")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["names"], ["bar", "foo"])
        self.assertEqual(records[0]["status"], "different")
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.before)
        self.assertFalse((self.clone / ".git/FETCH_HEAD").exists())
        result = self.run_mode("apply")[0]
        self.assertEqual(result["status"], "updated", result)
        self.assertEqual(result["actual"], self.after)
        self.assertTrue((self.hub / "foo").is_symlink())
        self.assertIn("new", (self.hub / "foo/SKILL.md").read_text())
        self.assertEqual(self.run_mode("apply")[0]["status"], "current")
        self.assertIn("stale/owner", self.lock.read_text())

    def test_dirty_diverged_and_untracked_are_not_overwritten(self):
        (self.hub / "foo").symlink_to(self.clone / "skills/foo")
        local = self.clone / "private"
        local.write_text("mine")
        self.assertEqual(self.run_mode("apply")[0]["status"], "blocked")
        self.commit(self.clone)
        head = self.git(self.clone, "rev-parse", "HEAD")
        self.assertEqual(self.run_mode("apply")[0]["status"], "blocked")
        self.assertEqual(head, self.git(self.clone, "rev-parse", "HEAD"))
        self.git(self.clone, "branch", "--unset-upstream")
        self.assertEqual(self.run_mode("offline")[0]["status"], "blocked")
        self.assertEqual(local.read_text(), "mine")

    def test_git_outside_managed_root_is_check_only_unless_named(self):
        (self.hub / "foo").symlink_to(self.clone / "skills/foo")
        cat = Catalog(self.home, {"x": "Codex"})
        groups, lock = update.ownership(cat)
        repos = self.home / "oss"

        def run(mode, allow=None):
            return update.execute(cat, groups, lock, mode, {"foo"}, repos, allow)[0]

        self.assertEqual(run("check")["status"], "different")
        row = run("apply")
        self.assertEqual(row["apply_policy"], "check-only")
        self.assertEqual(row["status"], "blocked")
        self.assertFalse((self.clone / ".git/FETCH_HEAD").exists())
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.before)
        with self.assertRaises(ValueError):
            run("apply", {self.clone / "skills"})
        self.assertEqual(run("apply", {self.clone})["status"], "updated")
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.after)
        self.assertEqual(run("apply")["status"], "current")

    def test_updater_checkout_needs_explicit_opt_in_even_in_managed_root(self):
        (self.hub / "foo").symlink_to(self.clone / "skills/foo")
        with patch.object(update, "__file__", str(self.clone / "scripts/update.py")):
            row = self.run_mode("apply")[0]
        self.assertEqual(row["apply_policy"], "check-only")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.before)

    def test_parent_update_cannot_remove_child(self):
        (self.hub / "foo").symlink_to(self.clone / "skills/foo")
        self.skill(self.upstream / "skills/foo/skills/child", "child", "nested")
        self.commit(self.upstream)
        self.git(self.clone, "pull", "--ff-only")
        self.git(self.upstream, "rm", "-r", "skills/foo/skills")
        self.commit(self.upstream)
        row = self.run_mode("apply", {"child"})[0]
        self.assertEqual(row["status"], "blocked")
        self.assertTrue((self.hub / "foo/skills/child/SKILL.md").is_file())

    def test_refuse_removed_or_renamed_upstream_skill(self):
        (self.hub / "foo").symlink_to(self.clone / "skills/foo")
        self.skill(self.upstream / "skills/foo", "renamed", "new")
        self.commit(self.upstream)
        self.assertEqual(self.run_mode("apply")[0]["status"], "blocked")
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.before)

    def test_metadata_rate_limit_uses_read_only_gh_query(self):
        limited = HTTPError("https://api.github.com/", 403, "limit", {"X-RateLimit-Remaining": "0"}, None)
        with (
            patch.object(sources, "urlopen", side_effect=limited),
            patch("sources.shutil.which", return_value="gh"),
            patch("sources.subprocess.run") as proc,
        ):
            proc.return_value.returncode = 0
            proc.return_value.stdout = json.dumps(
                {"sha": self.after, "tree": [{"path": "skills/foo", "type": "tree", "sha": self.tree}]}
            )
            self.assertEqual(sources.github_trees("example/repo")["skills/foo"], self.tree)
            self.assertEqual(
                proc.call_args.args[0],
                [
                    "gh",
                    "api",
                    "--hostname",
                    "github.com",
                    "--method",
                    "GET",
                    "repos/example/repo/git/trees/HEAD?recursive=1",
                ],
            )

    def test_unchanged_lock_and_check_do_not_fetch_or_write(self):
        record = self.locked()
        before = self.lock.read_bytes()
        with patch.object(sources, "github_trees") as probe:
            self.assertEqual(self.run_mode("offline")[0]["status"], "verified-local")
            probe.assert_not_called()
            probe.return_value = {"skills/foo": record["skillFolderHash"]}
            self.assertEqual(self.run_mode("check")[0]["status"], "current")
            probe.return_value = {"skills/foo": self.tree}
            self.assertEqual(self.run_mode("check")[0]["status"], "different")
        self.assertEqual(self.lock.read_bytes(), before)
        self.assertFalse((self.hub.parent / "backups").exists())

    def test_verified_lock_install_with_real_git_objects_and_backup(self):
        record = self.locked()
        with (
            patch.object(sources, "github_trees", return_value={"skills/foo": self.tree}),
            patch.object(sources, "source_repo", return_value=self.clone),
        ):
            out = self.run_mode("apply")[0]
            self.assertEqual(out["status"], "updated", out)
            self.assertEqual(self.run_mode("apply")[0]["status"], "current")
        old = self.home / out["backup"].removeprefix("~/")
        self.assertEqual(sources.tree_hash(old / "foo"), record["skillFolderHash"])
        self.assertEqual(sources.tree_hash(self.hub / "foo"), self.tree)
        self.assertTrue(os.access(self.hub / "foo/scripts/run", os.X_OK))
        state = json.loads(self.lock.read_text())
        self.assertEqual(state["other"], [1])
        self.assertEqual(state["skills"]["foo"]["skillFolderHash"], self.tree)
        self.assertEqual(self.git(self.clone, "rev-parse", "HEAD"), self.before)

    def test_lock_write_failure_rolls_back_folder(self):
        record = self.locked()
        before = self.lock.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("disk busy")), self.assertRaises(OSError):
            sources.install_locked(self.upstream, self.hub / "foo", record, self.tree, {})
        self.assertEqual(sources.tree_hash(self.hub / "foo"), record["skillFolderHash"])
        self.assertEqual(self.lock.read_bytes(), before)

    def test_install_race_and_missing_child_leave_folder_untouched(self):
        record = self.locked()
        before = self.lock.read_bytes()
        folder = self.hub / "foo"
        with sources.exclusive_install(self.hub.parent), self.assertRaises(sources.Blocked):
            sources.install_locked(self.upstream, folder, record, self.tree, {})
        with self.assertRaises(sources.Blocked):
            sources.install_locked(
                self.upstream, folder, record, self.tree, {}, {"old": folder / "skills/old"}
            )
        self.assertEqual(sources.tree_hash(folder), record["skillFolderHash"])
        self.assertEqual(self.lock.read_bytes(), before)

    def test_refuse_local_edit_or_stale_lock_even_if_skill_text_unchanged(self):
        record = self.locked()
        extra = self.hub / "foo/tool"
        extra.write_text("private change")
        with patch.object(sources, "github_trees") as probe:
            self.assertEqual(self.run_mode("apply")[0]["status"], "blocked")
            probe.assert_not_called()
        extra.unlink()
        self.lock.write_text('{"version":3,"skills":{}}')
        with self.assertRaises(sources.Blocked):
            sources.install_locked(self.upstream, self.hub / "foo", record, self.tree, {})
        self.assertEqual(sources.tree_hash(self.hub / "foo"), record["skillFolderHash"])

    def test_never_restore_missing_entries_or_run_unknown_installers(self):
        self.lock.write_text('{"version":3,"skills":{"missing":{"source":"example/repo"}}}')
        self.skill(self.hub / "private", "private", "Keep me")
        self.skill(self.hub / "private/skills/child", "child", "child")
        self.skill(self.home / ".codex/skills/.system/system", "system", "internal")
        self.skill(self.home / "plugin/skills/foo", "foo", "Claude")
        plugins = self.home / ".claude/plugins"
        plugins.mkdir(parents=True)
        (plugins / "installed_plugins.json").write_text(
            json.dumps(
                {"plugins": {"pack@vendor": [{"scope": "user", "installPath": str(self.home / "plugin")}]}}
            )
        )
        (plugins.parent / "settings.json").write_text('{"enabledPlugins":{"pack@vendor":true}}')
        result = self.run_mode("apply")
        self.assertEqual({r["status"] for r in result}, {"host-managed", "plugin-required", "unverified"})
        self.assertEqual(self.run_mode("offline", {"child"})[0]["names"], ["child", "private"])
        self.assertFalse((self.hub / "missing").exists())
        with self.assertRaises(ValueError):
            self.run_mode("apply", {"missing"})

    def test_tampered_record_path_or_unsupported_ref_is_blocked(self):
        record = self.locked()
        for override in [
            {"skillPath": "../foo/SKILL.md"},
            {"source": "domain.attacker/a/b"},
            {"branch": "dev"},
            {"sourceUrl": "https://example.invalid/test/example"},
        ]:
            with self.subTest(override=override), self.assertRaises(sources.Blocked):
                sources.locked_path(record | override)
        with self.assertRaises(sources.Blocked):
            sources.source_repo(self.home, "test/example")

    def test_vendor_receipt_beats_stale_lock(self):
        self.locked()
        d = self.home / ".bailian/skills"
        d.mkdir(parents=True)
        (d / "skill-lock.json").write_text(
            json.dumps(
                {
                    "skills": {
                        "t1": {
                            "canonicalName": "foo",
                            "installedPath": str(self.hub / "foo"),
                            "scope": "user",
                        }
                    }
                }
            )
        )
        self.assertEqual(self.run_mode("apply")[0]["status"], "vendor-required")

    def test_host_variant_and_plugin_do_not_inflate_primary_counts(self):
        self.locked()
        self.skill(self.home / ".claude/skills/foo", "foo", "local edition")
        result = self.run_mode("offline")
        self.assertEqual({r["kind"] for r in result}, {"manual", "skills-lock"})
        self.assertEqual(
            update.primary_kinds(result + [{"kind": "plugin", "names": ["foo", "z"]}]), {"foo": "skills-lock"}
        )

    def test_matching_copy_remains_independent_until_source_is_confirmed(self):
        folder = self.hub / "foo"
        self.skill(folder, "foo", "old")
        result = self.run_mode("apply")[0]
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["matching_checkouts"], ["~/clone/skills/foo"])
        self.assertFalse(folder.is_symlink())
        (folder / "local").write_text("keep me")
        self.assertNotIn("matching_checkouts", self.run_mode("offline")[0])

    def test_bailian_legacy_install_is_reported_without_becoming_a_portable_skill(self):
        base = self.home / ".bailian/skills"
        self.skill(self.hub / "foo", "foo", "content")
        self.skill(base / "legacy", "legacy", "not published")
        (base / "skill-lock.json").write_text(
            json.dumps(
                {
                    "skills": {
                        "legacy": {"sourceType": "oss"},
                        "universal:foo": {
                            "sourceType": "oss",
                            "scope": "user",
                            "agent": "universal",
                            "installedPath": str(self.hub / "foo"),
                            "canonicalName": "foo",
                        },
                        "absent": {"sourceType": "oss"},
                    }
                }
            )
        )
        cat = Catalog(self.home, {"x": "Codex"})
        with patch("update.shutil.which", return_value="bl"), patch("update.subprocess.run") as probe:
            local = update.bailian_installs(cat, "offline", set())
            probe.assert_not_called()
            self.assertEqual({r["name"]: r["visible"] for r in local}, {"legacy": False, "foo": True})
            probe.return_value.stdout = json.dumps(
                {
                    "skills": [
                        {
                            "source": "oss",
                            "scope": "user",
                            "name": "legacy",
                            "status": "outdated",
                            "installed_path": str(base / "legacy"),
                        },
                        {
                            "source": "oss",
                            "scope": "user",
                            "name": "foo",
                            "status": "outdated",
                            "installed_path": str(self.hub / "foo"),
                            "agent": "universal",
                        },
                    ]
                }
            )
            checked = update.bailian_installs(cat, "check", set())
            self.assertTrue(all(r["status"] == "outdated" for r in checked))
            self.assertEqual(probe.call_args.args[0][:5], ["bl", "skill", "list", "--source", "oss"])
            probe.side_effect = OSError("no connection")
            self.assertEqual(update.bailian_installs(cat, "check", set()), local)
        self.assertEqual(self.run_mode("offline")[0]["names"], ["foo"])
        self.assertNotIn("legacy", cat.portable)
        self.assertFalse((self.hub / "legacy").exists())

    def test_minimax_cache_requires_matching_enabled_install(self):
        cache = self.home / ".minimax/v2/plugin-cache/official"
        for name in ("active", "inactive", "old"):
            folder = cache / name / ".minimax-plugin"
            folder.mkdir(parents=True)
            (folder / "plugin.json").write_text(
                json.dumps({"name": name, "version": "1", "skills": ["skills/sample/SKILL.md"]})
            )
        cat = Catalog(self.home, {"m": "MiniMax Code"})
        self.assertFalse(cat.portable)
        groups, lock = update.ownership(cat)
        data = {
            "installed": [
                {
                    "pluginId": f"{name}@official",
                    "installed": True,
                    "version": "2" if name == "old" else "1",
                    "enabled": name != "inactive",
                }
                for name in ("active", "inactive", "old")
            ]
        }
        with patch("update.shutil.which", return_value="mcode"), patch("update.subprocess.run") as probe:
            probe.return_value.stdout = json.dumps(data)
            update.execute(cat, groups, lock, "offline", set(), self.home)
            probe.assert_not_called()
            result = update.execute(cat, groups, lock, "check", set(), self.home)
        self.assertEqual([row["names"] for row in result if row["kind"] == "plugin"], [["active:sample"]])

    def test_symlink_in_new_locked_tree_is_not_materialized(self):
        record = self.locked()
        (self.upstream / "skills/foo/out").symlink_to(self.home)
        self.commit(self.upstream)
        tree = self.git(self.upstream, "rev-parse", "HEAD:skills/foo")
        with self.assertRaises(sources.Blocked):
            sources.install_locked(self.upstream, self.hub / "foo", record, tree, {})
        self.assertEqual(sources.tree_hash(self.hub / "foo"), record["skillFolderHash"])


if __name__ == "__main__":
    unittest.main()

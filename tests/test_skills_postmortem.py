#!/usr/bin/env python3
"""Bridge skills/aipane-postmortem tests and skill contract checks into top-level unittest discovery."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = REPO_ROOT / "skills"
SKILL_NAME = "aipane-postmortem"
SKILL_DIR = SKILLS_DIR / SKILL_NAME
POSTMORTEM_SCRIPTS_DIR = SKILL_DIR / "scripts"
POSTMORTEM_TESTS_DIR = SKILL_DIR / "tests"
POSTMORTEM_CLI = POSTMORTEM_SCRIPTS_DIR / "postmortem.py"
EXPECTED_SCRIPTS = (
    "schema.py",
    "collect.py",
    "ledger.py",
    "render.py",
    "postmortem.py",
)
EXPECTED_REFERENCES = (
    "schema.md",
    "rubric.md",
    "rollup-and-delivery.md",
)
SIBLING_MODULES = frozenset(Path(name).stem for name in EXPECTED_SCRIPTS)
FORBIDDEN_REPO_MODULES = frozenset(
    {
        "lib",
        "agent_sessions",
        "agent_activity",
        "agent_identity",
        "live_sessions",
        "recovery",
        "recovery_plan",
        "recovery_state",
        "recovery_snapshot",
    }
)

FRONTMATTER_NAME_RE = re.compile(r"^name:\s*['\"]?([a-z0-9-]+)['\"]?\s*$", re.MULTILINE)
FRONTMATTER_DESC_RE = re.compile(r"^description:\s*\S+", re.MULTILINE)
USER_INVOCABLE_RE = re.compile(r"^user-invocable:\s*true\s*$", re.MULTILINE)
ARGUMENT_HINT_RE = re.compile(r"^argument-hint:\s*\S+", re.MULTILINE)
DISABLE_MODEL_INVOCATION_RE = re.compile(r"^disable-model-invocation:\s*true\s*$", re.MULTILINE)

MACOS_USER_PATH_RE = re.compile(r"/Users/")
NON_SYNTHETIC_HOME_RE = re.compile(
    r"/home/(?!alice\d*\b|bob\d*\b|user\d*\b|demo\d*\b|runner\b)[A-Za-z0-9._-]+/"
)
HARDCODED_VAULT_RE = re.compile(r"\bvault\s*=\s*(?!<)[A-Za-z0-9_-]+", re.IGNORECASE)
HARDCODED_OPEN_APP_RE = re.compile(r"\bopen\s+-a\s+['\"]?[A-Za-z0-9_.-]+", re.IGNORECASE)
EXTERNAL_DOMAIN_RE = re.compile(r"\b(?:[a-z0-9][a-z0-9-]+\.)+(?:com|net|org)\b", re.IGNORECASE)
ALLOWED_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "github.com",
        "w3.org",
        "www.w3.org",
    }
)

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
SYNTHETIC_HEADS = frozenset(
    {
        "01234567",
        "12345678",
        "a1b2c3d4",
        "b2c3d4e5",
        "c3d4e5f6",
        "deadbeef",
        "cafebabe",
        "feedface",
    }
)
SYNTHETIC_MID_SEGMENTS = frozenset(
    {
        "0000",
        "1111",
        "2222",
        "3333",
        "4000",
        "4111",
        "4222",
        "4333",
        "4444",
        "4555",
        "4666",
        "4777",
        "4888",
        "4999",
        "4aaa",
        "4bbb",
        "4ccc",
        "4ddd",
        "4eee",
        "4fff",
        "8000",
        "8111",
        "8222",
        "8333",
        "8444",
        "8888",
        "9999",
        "aaaa",
        "bbbb",
        "cccc",
        "dddd",
        "eeee",
        "ffff",
        "1234",
        "2345",
        "3456",
        "4567",
        "5678",
        "6789",
        "abcd",
        "bcde",
        "cdef",
    }
)
SYNTHETIC_NODES = frozenset(
    {
        "0123456789ab",
        "012345678901",
        "123456789012",
        "abcdef012345",
    }
)


def _is_synthetic_uuid(raw_uuid: str) -> bool:
    """Return True iff ``raw_uuid`` clearly follows a synthetic fixture pattern."""
    p0, p1, p2, p3, p4 = raw_uuid.lower().split("-")
    mid_hits = sum(
        1 for seg in (p1, p2, p3) if seg in SYNTHETIC_MID_SEGMENTS or len(set(seg)) <= 2
    )
    if mid_hits < 2:
        return False
    node_synthetic = (
        len(set(p4)) <= 3
        or p4.startswith(("000000", "111111", "aaaaaa", "ffffff"))
        or p4 in SYNTHETIC_NODES
    )
    head_synthetic = (
        len(set(p0)) <= 2
        or p0.startswith(("000000", "111111"))
        or p0 in SYNTHETIC_HEADS
    )
    return node_synthetic or head_synthetic


def _slice_ast_node(lines: list[str], node: ast.AST) -> str:
    lineno = getattr(node, "lineno", None)
    end_lineno = getattr(node, "end_lineno", None)
    col = getattr(node, "col_offset", None)
    end_col = getattr(node, "end_col_offset", None)
    if lineno is None or end_lineno is None or col is None or end_col is None:
        return ""
    if lineno == end_lineno:
        return lines[lineno - 1][col:end_col]
    chunks = [lines[lineno - 1][col:]]
    for idx in range(lineno, end_lineno - 1):
        chunks.append(lines[idx])
    chunks.append(lines[end_lineno - 1][:end_col])
    return "".join(chunks)


def _load_schema_md_example() -> dict:
    schema_md = (SKILL_DIR / "references" / "schema.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)\n```", schema_md, flags=re.DOTALL)
    if not blocks:
        raise AssertionError("no JSON code block found in references/schema.md")
    return json.loads(blocks[-1])


class PostmortemSkillContractTests(unittest.TestCase):
    def test_skill_files_frontmatter_references_and_readme_entry(self) -> None:
        skill_md = SKILL_DIR / "SKILL.md"
        self.assertTrue(skill_md.is_file(), f"missing {skill_md}")

        for script_name in EXPECTED_SCRIPTS:
            script_path = POSTMORTEM_SCRIPTS_DIR / script_name
            self.assertTrue(script_path.is_file(), f"missing script {script_path}")

        for ref_name in EXPECTED_REFERENCES:
            ref_path = SKILL_DIR / "references" / ref_name
            self.assertTrue(ref_path.is_file(), f"missing reference {ref_path}")

        text = skill_md.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(
            len(lines),
            75,
            f"{skill_md} should stay concise (<=75 lines), got {len(lines)}",
        )
        self.assertTrue(text.startswith("---\n"), f"missing YAML frontmatter in {skill_md}")
        header = text.split("\n---", 1)[0]

        name_match = FRONTMATTER_NAME_RE.search(header)
        self.assertIsNotNone(name_match, f"missing frontmatter name in {skill_md}")
        self.assertEqual(name_match.group(1), SKILL_NAME)
        self.assertIsNotNone(
            FRONTMATTER_DESC_RE.search(header),
            f"missing frontmatter description in {skill_md}",
        )
        self.assertIsNotNone(
            USER_INVOCABLE_RE.search(header),
            f"missing user-invocable: true in {skill_md}",
        )
        self.assertIsNotNone(
            ARGUMENT_HINT_RE.search(header),
            f"missing argument-hint in {skill_md}",
        )
        self.assertIsNone(
            DISABLE_MODEL_INVOCATION_RE.search(header),
            f"{SKILL_NAME} should remain model-invocable",
        )

        for ref_name in EXPECTED_REFERENCES:
            self.assertIn(
                f"(references/{ref_name})",
                text,
                f"SKILL.md must link to references/{ref_name}",
            )

        index_readme = (SKILLS_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"`{SKILL_NAME}`", index_readme)
        self.assertIn(f"({SKILL_NAME}/SKILL.md)", index_readme)

    def test_public_zero_private_leakage_guard(self) -> None:
        scanned = sorted(
            p for p in SKILL_DIR.rglob("*") if p.is_file() and p.suffix in {".md", ".py"}
        )
        self.assertTrue(scanned, f"no .md or .py files found under {SKILL_DIR}")

        for path in scanned:
            rel = path.relative_to(REPO_ROOT)
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(
                MACOS_USER_PATH_RE.search(text),
                f"personal macOS home path found in {rel}",
            )
            self.assertIsNone(
                NON_SYNTHETIC_HOME_RE.search(text),
                f"non-synthetic /home/<user>/ path found in {rel}",
            )
            self.assertIsNone(
                HARDCODED_VAULT_RE.search(text),
                f"hardcoded Obsidian vault name found in {rel}",
            )
            self.assertIsNone(
                HARDCODED_OPEN_APP_RE.search(text),
                f"hardcoded macOS app launcher found in {rel}",
            )
            for match in EXTERNAL_DOMAIN_RE.finditer(text):
                domain = match.group(0).lower()
                self.assertIn(
                    domain,
                    ALLOWED_DOMAINS,
                    f"unexpected external/private domain '{domain}' found in {rel}",
                )

    def test_fixture_uuid_hygiene_only_synthetic_uuids(self) -> None:
        scanned = sorted(
            p
            for p in SKILL_DIR.rglob("*")
            if p.is_file() and p.suffix in {".md", ".py"}
        )
        self.assertTrue(scanned)

        for path in scanned:
            rel = path.relative_to(REPO_ROOT)
            text = path.read_text(encoding="utf-8")
            for match in UUID_RE.finditer(text):
                found = match.group(0)
                self.assertTrue(
                    _is_synthetic_uuid(found),
                    f"non-synthetic UUID '{found}' found in {rel}; use clearly synthetic fixture UUIDs",
                )

    def test_python_39_syntax_compatibility(self) -> None:
        py_files = sorted(SKILL_DIR.rglob("*.py")) + [Path(__file__).resolve()]
        self.assertTrue(py_files)

        py310_plus_nodes = tuple(
            cls
            for cls in (
                getattr(ast, "Match", None),
                getattr(ast, "TryStar", None),
                getattr(ast, "TypeAlias", None),
            )
            if cls is not None
        )

        for path in py_files:
            rel = path.relative_to(REPO_ROOT)
            source = path.read_text(encoding="utf-8")
            compile(source, str(rel), "exec")
            tree = ast.parse(source, filename=str(rel))
            lines = source.splitlines(keepends=True)

            for node in ast.walk(tree):
                if py310_plus_nodes and isinstance(node, py310_plus_nodes):
                    self.fail(
                        f"{rel}:{getattr(node, 'lineno', '?')} uses Python 3.10+ syntax {type(node).__name__}"
                    )
                if isinstance(node, ast.FormattedValue):
                    expr_src = _slice_ast_node(lines, node.value)
                    self.assertNotIn(
                        "\\",
                        expr_src,
                        f"{rel}:{getattr(node, 'lineno', '?')} has backslash inside f-string expression (breaks Python 3.9–3.11): {expr_src!r}",
                    )
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id in ("isinstance", "issubclass") and len(node.args) >= 2:
                        for sub in ast.walk(node.args[1]):
                            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                                self.fail(
                                    f"{rel}:{getattr(node, 'lineno', '?')} uses runtime PEP 604 union in {node.func.id}() (breaks Python 3.9)"
                                )

    def test_scripts_zero_repo_lib_or_third_party_imports(self) -> None:
        stdlib_names = getattr(sys, "stdlib_module_names", None)

        for script_name in EXPECTED_SCRIPTS:
            script_path = POSTMORTEM_SCRIPTS_DIR / script_name
            tree = ast.parse(script_path.read_text(encoding="utf-8"), filename=str(script_path))

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotIn(
                            top,
                            FORBIDDEN_REPO_MODULES,
                            f"{script_name} must not import repo module '{alias.name}'",
                        )
                        if stdlib_names is not None:
                            self.assertTrue(
                                top in stdlib_names or top in SIBLING_MODULES,
                                f"{script_name} imports non-stdlib module '{alias.name}'",
                            )
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        if node.module:
                            top = node.module.split(".", 1)[0]
                            self.assertIn(
                                top,
                                SIBLING_MODULES,
                                f"{script_name} has unexpected relative import '{node.module}'",
                            )
                        continue
                    if not node.module:
                        continue
                    top = node.module.split(".", 1)[0]
                    self.assertNotIn(
                        top,
                        FORBIDDEN_REPO_MODULES,
                        f"{script_name} must not import from repo module '{node.module}'",
                    )
                    if stdlib_names is not None:
                        self.assertTrue(
                            top in stdlib_names or top in SIBLING_MODULES,
                            f"{script_name} imports from non-stdlib module '{node.module}'",
                        )

    def test_cross_skill_and_v1_contract_consistency(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")

        # Must never suggest auto-invoking disable-model-invocation skills.
        self.assertNotIn(
            "aipane-cold-critique",
            skill_text,
            "SKILL.md must not suggest invoking manual-only aipane-cold-critique",
        )

        # Must not promise unimplemented v1.1 flags or mismatched env/ledger names.
        for unimplemented in (
            "--html",
            "AIPANE_POSTMORTEM_ALIASES",
            "AIPANE_POSTMORTEM_MD_DIR",
            "runs.jsonl",
        ):
            self.assertNotIn(
                unimplemented,
                skill_text,
                f"SKILL.md must not reference unimplemented/mismatched v1.0 token '{unimplemented}'",
            )

        # Must document the actual v1.0 subcommands and env vars.
        for required in (
            "collect",
            "validate",
            "commit",
            "render",
            "rollup",
            "AIPANE_POSTMORTEM_DIR",
            "AIPANE_POSTMORTEM_REPORT_DIR",
            "--require-png",
        ):
            self.assertIn(
                required,
                skill_text,
                f"SKILL.md missing required v1.0 contract token '{required}'",
            )

    def test_schema_md_minimal_example_and_cli_exit_codes_0_1_2_3_4(self) -> None:
        sample = _load_schema_md_example()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            valid_path = tmp_root / "valid.run.json"
            valid_path.write_text(
                json.dumps(sample, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            ledger_dir = tmp_root / "ledger"
            out_dir = tmp_root / "reports"
            env = dict(os.environ)
            env["HOME"] = str(tmp_root / "empty_home")
            env["AIPANE_POSTMORTEM_DIR"] = str(ledger_dir)
            env.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)
            env.pop("TMUX_PANE", None)
            for var in (
                "CODEX_HOME",
                "CLAUDE_CONFIG_DIR",
                "KIMI_HOME",
                "GEMINI_HOME",
                "MINIMAX_DATA_DIR",
                "DSH_SESSION_ROOT",
                "DSH_TUI_SESSION_ROOT",
                "PI_CODING_AGENT_DIR",
                "PI_CODING_AGENT_SESSION_DIR",
                "GROK_HOME",
            ):
                env[var] = str(tmp_root / "empty_home" / var.lower())

            def run_cli(*args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, str(POSTMORTEM_CLI), *args],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                )

            # Exit 0: validate, commit, render (SVG fallback), rollup
            res_val = run_cli("validate", "--run", str(valid_path), "--json")
            self.assertEqual(res_val.returncode, 0, res_val.stderr or res_val.stdout)
            self.assertTrue(json.loads(res_val.stdout)["ok"])

            res_com = run_cli(
                "commit", "--run", str(valid_path), "--root", str(ledger_dir), "--json"
            )
            self.assertEqual(res_com.returncode, 0, res_com.stderr or res_com.stdout)
            self.assertTrue(json.loads(res_com.stdout)["ok"])

            res_ren = run_cli(
                "render",
                "--run",
                str(valid_path),
                "--out-dir",
                str(out_dir),
                "--rasterizer",
                "none",
                "--json",
            )
            self.assertEqual(res_ren.returncode, 0, res_ren.stderr or res_ren.stdout)
            ren_data = json.loads(res_ren.stdout)
            self.assertTrue(ren_data["ok"])
            self.assertTrue(ren_data["geometry"]["svg_valid_xml"])
            self.assertEqual(ren_data["geometry"]["clipped_labels"], 0)
            self.assertEqual(ren_data["geometry"]["overlapping_boxes"], 0)

            res_rol = run_cli("rollup", "--root", str(ledger_dir), "--json")
            self.assertEqual(res_rol.returncode, 0, res_rol.stderr or res_rol.stdout)
            self.assertEqual(json.loads(res_rol.stdout)["total_runs"], 1)

            # Exit 1: invalid CLI flag and missing --run file
            res_bad_arg = run_cli("--no-such-flag")
            self.assertEqual(res_bad_arg.returncode, 1)
            res_missing_file = run_cli(
                "validate", "--run", str(tmp_root / "missing.run.json"), "--json"
            )
            self.assertEqual(res_missing_file.returncode, 1)

            # Exit 2: missing target session in isolated CLI roots
            res_not_found = run_cli(
                "collect",
                "--session",
                "agy:00000000-0000-4000-8000-000000000099",
                "--out",
                "-",
                "--json",
            )
            self.assertEqual(
                res_not_found.returncode,
                2,
                f"expected exit 2 for missing target, got {res_not_found.returncode}: {res_not_found.stdout} {res_not_found.stderr}",
            )
            self.assertFalse(json.loads(res_not_found.stdout)["ok"])

            # Exit 3: invalid run_id traversal rejected before any write on validate/commit/render
            bad_sample = dict(sample, run_id="../escape")
            bad_path = tmp_root / "bad.run.json"
            bad_path.write_text(json.dumps(bad_sample), encoding="utf-8")
            bad_out = tmp_root / "bad_out"
            bad_ledger = tmp_root / "bad_ledger"

            self.assertEqual(
                run_cli("validate", "--run", str(bad_path), "--json").returncode, 3
            )
            self.assertEqual(
                run_cli(
                    "commit", "--run", str(bad_path), "--root", str(bad_ledger), "--json"
                ).returncode,
                3,
            )
            self.assertFalse(bad_ledger.exists())
            self.assertEqual(
                run_cli(
                    "render",
                    "--run",
                    str(bad_path),
                    "--out-dir",
                    str(bad_out),
                    "--rasterizer",
                    "none",
                    "--json",
                ).returncode,
                3,
            )
            self.assertFalse(bad_out.exists())

            # Exit 4: --require-png with rasterizer=none
            res_no_png = run_cli(
                "render",
                "--run",
                str(valid_path),
                "--out-dir",
                str(tmp_root / "req_png_out"),
                "--rasterizer",
                "none",
                "--require-png",
                "--json",
            )
            self.assertEqual(res_no_png.returncode, 4, res_no_png.stdout or res_no_png.stderr)


def load_tests(
    loader: unittest.TestLoader,
    standard_tests: unittest.TestSuite,
    pattern: str | None,
) -> unittest.TestSuite:
    suite = unittest.TestSuite()
    suite.addTests(standard_tests)
    skill_suite = loader.discover(
        start_dir=str(POSTMORTEM_TESTS_DIR),
        pattern="test_*.py",
        top_level_dir=str(POSTMORTEM_TESTS_DIR),
    )
    if skill_suite.countTestCases() == 0:
        raise AssertionError(f"no tests discovered under {POSTMORTEM_TESTS_DIR}")
    suite.addTests(skill_suite)
    return suite


if __name__ == "__main__":
    unittest.main()

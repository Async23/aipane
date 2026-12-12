"""Unit tests for schema.py, ledger.py, and postmortem.py CLI (pure stdlib unittest).

Uses strictly synthetic UUIDs, synthetic /home/alice paths, and temporary directories.
"""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
POSTMORTEM_CLI = SCRIPTS_DIR / "postmortem.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ledger  # noqa: E402
import postmortem  # noqa: E402
import schema  # noqa: E402

SYNTH_ROOT_UUID = "11111111-2222-4333-8444-555555555555"
SYNTH_REV_UUID = "22222222-3333-4444-8555-666666666666"
SYNTH_DES_UUID = "33333333-4444-4555-8666-777777777777"


def _iso_offset(base_iso: str, delta_s: float) -> str:
    dt = schema.parse_iso_ts(base_iso)
    assert dt is not None
    return (dt + timedelta(seconds=delta_s)).isoformat()


def make_run(
    run_id: str = "20260601-000000-synth001",
    *,
    started_at: str = "2026-06-01T00:00:00+00:00",
    wall_s: int = 1300,
    outcome: str = "completed",
    title: str = "Synthetic postmortem run",
    shape_signature: str = "prep => fanout(think,2) => review => ship",
    review_fix_cycles: int = 1,
    actors: list[dict[str, Any]] | None = None,
    spans: list[dict[str, Any]] | None = None,
    phases: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    critical_path: list[str] | None = None,
    stragglers: list[dict[str, Any]] | None = None,
    friction: list[dict[str, Any]] | None = None,
    decisions: list[dict[str, Any]] | None = None,
    repo_root: str = "~/code/demo/project",
) -> dict[str, Any]:
    ended_at = _iso_offset(started_at, wall_s)
    p1_end = _iso_offset(started_at, min(400, wall_s))
    p2_start = p1_end
    p2_dur = max(0, wall_s - min(400, wall_s))
    p2_end = _iso_offset(p2_start, p2_dur)

    if actors is None:
        actors = [
            {
                "actor_id": "agy:root",
                "lane_key": "agy:root",
                "label": "Coordinator",
                "harness": "agy",
                "model": "demo-pro",
                "effort": "xhigh",
                "canonical_key": "agy:demo-pro@xhigh",
                "session_id": SYNTH_ROOT_UUID,
                "pane_id": "%10",
                "parent_actor_id": None,
                "provenance": "root",
                "artifacts": [],
            },
            {
                "actor_id": "codex:rev",
                "lane_key": "codex:rev",
                "label": "Reviewer",
                "harness": "codex",
                "model": "demo-codex",
                "effort": "max",
                "canonical_key": "codex:demo-codex@max",
                "session_id": SYNTH_REV_UUID,
                "pane_id": "%11",
                "parent_actor_id": "agy:root",
                "provenance": "brief_backlink",
                "artifacts": [],
            },
        ]
    if spans is None:
        spans = [
            {
                "span_id": "sp_coord",
                "actor_id": "agy:root",
                "phase_id": "p1",
                "role": "coordinator",
                "started_at": started_at,
                "ended_at": p1_end,
                "duration_s": min(400, wall_s),
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {
                    "turns": 10,
                    "tool_calls": 20,
                    "tool_errors": 1,
                    "error_samples": [],
                    "polling_calls": 0,
                    "wait_s": None,
                    "tokens": schema.normalize_tokens("agy", 5000, 95000, 0, 2000),
                    "cost": {"usd": None, "provenance": "unavailable"},
                },
                "eval": {
                    "verification_rigor": "L3_runtime_probed",
                    "contribution_class": "anchor",
                    "role_metrics": {
                        "unique_adopted_ideas": 3,
                        "fatal_flaws": 0,
                    },
                    "badges": [{"kind": "adopt", "text": "core spec"}],
                    "evidence": [
                        {"summary": "Synthesized consensus spec", "ref": "docs/spec.md#L1-L40"}
                    ],
                },
            },
            {
                "span_id": "sp_rev",
                "actor_id": "codex:rev",
                "phase_id": "p2",
                "role": "reviewer",
                "started_at": p2_start,
                "ended_at": p2_end,
                "duration_s": p2_dur,
                "is_critical": True,
                "is_straggler": True,
                "telemetry": {
                    "turns": 15,
                    "tool_calls": 50,
                    "tool_errors": 2,
                    "error_samples": [],
                    "polling_calls": 0,
                    "wait_s": None,
                    "tokens": schema.normalize_tokens("codex", 100000, 90000, 0, 3000, 1200),
                    "cost": {"usd": None, "provenance": "unavailable"},
                },
                "eval": {
                    "verification_rigor": "L3_runtime_probed",
                    "contribution_class": "strong_complement",
                    "role_metrics": {
                        "review_findings_total": 6,
                        "review_factual_hits": 6,
                        "review_accepted_fixes": 5,
                    },
                    "badges": [{"kind": "bug", "text": "5 P2 fixes"}],
                    "evidence": [
                        {"summary": "Caught 5 P2 bugs", "ref": "scratch/review.md#L10-L80"}
                    ],
                },
            },
        ]
    if phases is None:
        p1_spans = [s["span_id"] for s in spans if s.get("phase_id") == "p1"]
        p2_spans = [s["span_id"] for s in spans if s.get("phase_id") == "p2"]
        phases = [
            {
                "id": "p1",
                "index": 1,
                "label": "Prep",
                "category": "prep",
                "topology": "serial",
                "started_at": started_at,
                "ended_at": p1_end,
                "duration_s": min(400, wall_s),
                "span_ids": p1_spans,
                "rework_from_phase": None,
            },
            {
                "id": "p2",
                "index": 2,
                "label": "Review",
                "category": "review",
                "topology": "review",
                "started_at": p2_start,
                "ended_at": p2_end,
                "duration_s": p2_dur,
                "span_ids": p2_spans,
                "rework_from_phase": None,
            },
        ]
    if edges is None:
        edges = [{"from_phase": "p1", "to_phase": "p2", "kind": "sequence", "label": ""}]
    if critical_path is None:
        critical_path = [s["span_id"] for s in spans]
    if stragglers is None:
        stragglers = [
            {
                "phase_id": "p2",
                "slowest_actor_id": "codex:rev",
                "canonical_key": "codex:demo-codex@max",
                "max_s": p2_dur,
                "median_s": max(0, p2_dur - 120),
                "min_s": max(0, p2_dur - 200),
                "tail_over_median_s": 120,
            }
        ] if any(s.get("actor_id") == "codex:rev" and s.get("is_straggler") for s in spans) else []

    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": ended_at,
        "title": title,
        "task_kind": "feature_design_and_ship",
        "outcome": outcome,
        "root_session": {
            "harness": "agy",
            "session_id": SYNTH_ROOT_UUID,
            "model": "demo-pro",
            "effort": "xhigh",
            "canonical_key": "agy:demo-pro@xhigh",
            "pane_id": "%10",
            "episode_step_range": [0, 50],
        },
        "repos": [
            {
                "name": "project",
                "root": repo_root,
                "branch": "main",
                "commits": [],
                "dirty_files": [],
            }
        ],
        "timing": {
            "started_at": started_at,
            "ended_at": ended_at,
            "wall_s": wall_s,
            "active_compute_s": wall_s,
            "parallel_speedup": 1.0,
            "human_wait_s": 15,
            "critical_path": critical_path,
            "stragglers": stragglers,
        },
        "topology": {
            "shape_signature": shape_signature,
            "fanout_width_max": 2,
            "review_fix_cycles": review_fix_cycles,
            "external_panes": 1,
            "swarm_workers": 0,
            "nested_subagents": 0,
            "phases": phases,
            "edges": edges,
            "crystallization": {
                "reusability_tier": "template_candidate",
                "hard_constraints": [],
                "soft_guardrails": [],
                "overridden_defaults": [],
                "suggestion": "",
            },
        },
        "actors": actors,
        "spans": spans,
        "decisions": decisions if decisions is not None else [],
        "friction": friction if friction is not None else [],
        "takeaways": [],
        "candidates": [],
        "coverage_gaps": [],
    }


class SchemaTests(unittest.TestCase):
    def test_resolve_ledger_root_priority(self) -> None:
        env = {
            "HOME": "/home/alice",
            "XDG_DATA_HOME": "/home/alice/.xdg",
            "AIPANE_POSTMORTEM_DIR": "/home/alice/custom-pm",
        }
        self.assertEqual(
            schema.resolve_ledger_root("/home/alice/explicit-pm", env=env),
            Path("/home/alice/explicit-pm"),
        )
        self.assertEqual(
            schema.resolve_ledger_root(None, env=env),
            Path("/home/alice/custom-pm"),
        )
        env_xdg = {"HOME": "/home/alice", "XDG_DATA_HOME": "/home/alice/.xdg"}
        self.assertEqual(
            schema.resolve_ledger_root(None, env=env_xdg),
            Path("/home/alice/.xdg/aipane/postmortems"),
        )
        env_default = {"HOME": "/home/alice"}
        self.assertEqual(
            schema.resolve_ledger_root(None, env=env_default),
            Path("/home/alice/.local/share/aipane/postmortems"),
        )
        self.assertEqual(
            schema.resolve_ledger_root("~/my-pm", env=env_default),
            Path("/home/alice/my-pm"),
        )

    def test_resolve_report_mirror_dir_priority(self) -> None:
        env = {"HOME": "/home/alice", "AIPANE_POSTMORTEM_REPORT_DIR": "~/Vault/Reports"}
        self.assertEqual(
            schema.resolve_report_mirror_dir("/home/alice/out", env=env),
            Path("/home/alice/out"),
        )
        self.assertEqual(
            schema.resolve_report_mirror_dir(None, env=env),
            Path("/home/alice/Vault/Reports"),
        )
        self.assertIsNone(schema.resolve_report_mirror_dir(None, env={"HOME": "/home/alice"}))

    def test_safe_run_id_and_safe_child_path_p0(self) -> None:
        self.assertTrue(schema.is_safe_run_id("20260601-000000-synth001"))
        self.assertTrue(schema.is_safe_run_id("run_v1.2"))
        for bad_id in ("*", "a?b", "[ab]", "../AGENTS", "a..b", "a/b", "a\\b", "has space", "", ".hidden"):
            self.assertFalse(schema.is_safe_run_id(bad_id), f"must reject {bad_id!r}")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "reports"
            base.mkdir()
            good = schema.safe_child_path(base, "run1.svg")
            self.assertEqual(good, (base / "run1.svg").resolve())

            for bad_name in ("../AGENTS.svg", "/etc/passwd", "sub/a.svg", "..", "a..b.svg", ""):
                with self.assertRaises(ValueError):
                    schema.safe_child_path(base, bad_name)

            # Symlink pointing outside base_dir must also be rejected
            outside = Path(tmp) / "outside.svg"
            outside.write_text("x", encoding="utf-8")
            link = base / "escape.svg"
            link.symlink_to(outside)
            with self.assertRaises(ValueError):
                schema.safe_child_path(base, "escape.svg")

    def test_canonical_model_key(self) -> None:
        self.assertEqual(
            schema.canonical_model_key("agy", "demo-pro", "xhigh"),
            "agy:demo-pro@xhigh",
        )
        self.assertEqual(schema.canonical_model_key("codex", "gpt-5.4", None), "codex:gpt-5.4")
        self.assertEqual(schema.canonical_model_key("claude", "sonnet-4", ""), "claude:sonnet-4")
        self.assertEqual(schema.canonical_model_key("grok", None, "high"), "grok:unknown")

    def test_normalize_tokens_preserves_none_p1_20(self) -> None:
        for harness in ("codex", "grok"):
            tok = schema.normalize_tokens(harness, 10000, 8000, 500, 600, 250)
            self.assertEqual(tok["prompt_total"], 10000)
            self.assertEqual(tok["input_uncached"], 1500)
            self.assertEqual(tok["cache_read"], 8000)
            self.assertEqual(tok["cache_write"], 500)
            self.assertEqual(tok["output_total"], 600)
            self.assertEqual(tok["reasoning_output"], 250)
            self.assertAlmostEqual(tok["cache_hit_ratio"], 0.8)

            # Unobserved cache_write remains None while cache_read is observed
            tok_no_cw = schema.normalize_tokens(harness, 10000, 8000, None, 600)
            self.assertEqual(tok_no_cw["input_uncached"], 2000)
            self.assertIsNone(tok_no_cw["cache_write"])
            self.assertAlmostEqual(tok_no_cw["cache_hit_ratio"], 0.8)

            # Unobserved cache_read & cache_write MUST NOT turn into 0
            tok_no_cache = schema.normalize_tokens(harness, 10000, None, None, 600)
            self.assertEqual(tok_no_cache["prompt_total"], 10000)
            self.assertIsNone(tok_no_cache["input_uncached"])
            self.assertIsNone(tok_no_cache["cache_read"])
            self.assertIsNone(tok_no_cache["cache_write"])
            self.assertIsNone(tok_no_cache["cache_hit_ratio"])

        for harness in ("agy", "claude", "kimi", "dsh", "pi", "mcode", "other"):
            tok = schema.normalize_tokens(harness, 2000, 7000, 1000, 400, None)
            self.assertEqual(tok["input_uncached"], 2000)
            self.assertEqual(tok["prompt_total"], 10000)
            self.assertEqual(tok["cache_read"], 7000)
            self.assertEqual(tok["cache_write"], 1000)
            self.assertIsNone(tok["reasoning_output"])
            self.assertAlmostEqual(tok["cache_hit_ratio"], 0.7)

            # Real 0 cache_read -> 0.0 ratio; unobserved None -> None ratio
            tok_zero = schema.normalize_tokens(harness, 2000, 0, 0, 400)
            self.assertEqual(tok_zero["cache_read"], 0)
            self.assertEqual(tok_zero["cache_hit_ratio"], 0.0)

            tok_unobs = schema.normalize_tokens(harness, 2000, None, None, 400)
            self.assertEqual(tok_unobs["prompt_total"], 2000)
            self.assertIsNone(tok_unobs["cache_read"])
            self.assertIsNone(tok_unobs["cache_write"])
            self.assertIsNone(tok_unobs["cache_hit_ratio"])

        missing = schema.normalize_tokens("agy", None, None, None, None)
        self.assertIsNone(missing["prompt_total"])
        self.assertIsNone(missing["input_uncached"])
        self.assertIsNone(missing["cache_read"])
        self.assertIsNone(missing["cache_write"])
        self.assertIsNone(missing["output_total"])
        self.assertIsNone(missing["cache_hit_ratio"])

    def test_redact_and_sanitize_file_uri_and_secrets_p1_02(self) -> None:
        home = "/home/alice"
        self.assertEqual(schema.redact_path("/home/alice", home), "~")
        self.assertEqual(schema.redact_path("/home/alice/code/app", home), "~/code/app")
        self.assertEqual(schema.redact_path("file:///home/alice/project", home), "file://~/project")
        self.assertEqual(schema.redact_path("file:///home/alice", home), "file://~")
        self.assertEqual(schema.redact_path("/home/alice2/code/app", home), "/home/alice2/code/app")

        fake_bearer = "Authorization: " + "Bearer " + "FakeBearerToken999999"
        raw_obj = {
            "cmd": "curl -H '" + fake_bearer + "' file:///home/alice/project/a.md",
            "nested": [
                "/home/alice/repo",
                "key " + "sk-" + "X" * 40,
                "gho_" + "1234567890abcdef12345678",
                "xox" + "a-1234567890-abcdef",
            ],
            "unchanged": "/tmp/home/alice/file.txt",
        }
        snapshot = copy.deepcopy(raw_obj)
        cleaned = schema.sanitize_obj(raw_obj, home_dir=home)
        self.assertEqual(raw_obj, snapshot)
        self.assertNotIn("FakeBearerToken999999", cleaned["cmd"])
        self.assertIn("[REDACTED]", cleaned["cmd"])
        self.assertIn("file://~/project/a.md", cleaned["cmd"])
        self.assertEqual(cleaned["nested"][0], "~/repo")
        self.assertEqual(cleaned["nested"][1], "key [REDACTED]")
        self.assertEqual(cleaned["nested"][2], "[REDACTED]")
        self.assertEqual(cleaned["nested"][3], "[REDACTED]")
        self.assertEqual(cleaned["unchanged"], "/tmp/home/alice/file.txt")

    def test_validate_run_accepts_valid_draft_and_coverage_impact(self) -> None:
        run = make_run()
        run["coverage_gaps"] = [
            {
                "code": "agy_reasoning_tokens_unavailable",
                "actor_id": "agy:root",
                "impact": "reasoning_output reported as null",
            }
        ]
        ok, errors, warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)

        # Draft with eval=None is valid
        draft = make_run()
        for sp in draft["spans"]:
            sp["eval"] = None
        ok, errors, warnings = schema.validate_run(draft)
        self.assertTrue(ok, errors)
        self.assertTrue(any("contribution_class" in w for w in warnings))

    def test_validate_run_type_guards_p1_08(self) -> None:
        # Must NEVER raise TypeError on unhashable / wrong container types
        for mutator in (
            lambda r: r.__setitem__("outcome", []),
            lambda r: r.__setitem__("coverage_gaps", 2),
            lambda r: r.__setitem__("repos", True),
            lambda r: r.__setitem__("spans", "bad"),
            lambda r: r.__setitem__("timing", 123),
        ):
            bad = make_run()
            mutator(bad)
            ok, errors, _ = schema.validate_run(bad)
            self.assertFalse(ok)
            self.assertTrue(errors)

    def test_validate_run_time_and_referential_integrity_p1_09(self) -> None:
        # Naive timestamp on span rejected
        r_naive = make_run()
        r_naive["spans"][1]["started_at"] = "2026-06-01T00:06:40"  # no tz offset
        ok, errors, _ = schema.validate_run(r_naive)
        self.assertFalse(ok)
        self.assertTrue(any("timezone-aware" in e for e in errors))

        # Duration mismatch > 2.0s rejected
        r_mismatch = make_run()
        r_mismatch["spans"][1]["duration_s"] = 500
        ok, errors, _ = schema.validate_run(r_mismatch)
        self.assertFalse(ok)
        self.assertTrue(any("within 2.0s" in e for e in errors))

        # Reversed timestamps rejected
        r_rev = make_run()
        r_rev["timing"]["ended_at"] = "2026-05-31T23:00:00+00:00"
        ok, errors, _ = schema.validate_run(r_rev)
        self.assertFalse(ok)
        self.assertTrue(any("ended_at must be >=" in e for e in errors))

        # Dangling phase.span_ids, parent_actor_id, critical_path (phase id instead of span id), stragglers
        r_refs = make_run()
        r_refs["topology"]["phases"][0]["span_ids"] = ["sp_ghost"]
        r_refs["actors"][1]["parent_actor_id"] = "agy:missing"
        r_refs["timing"]["critical_path"] = ["p1", "p2"]  # phase IDs instead of span IDs
        r_refs["timing"]["stragglers"] = [
            {"phase_id": "p_missing", "slowest_actor_id": "actor_missing", "tail_over_median_s": 10}
        ]
        ok, errors, _ = schema.validate_run(r_refs)
        self.assertFalse(ok)
        joined = "\n".join(errors)
        self.assertIn("span_ids[0]", joined)
        self.assertIn("parent_actor_id", joined)
        self.assertIn("critical_path[0]", joined)
        self.assertIn("stragglers[0].phase_id", joined)
        self.assertIn("stragglers[0].slowest_actor_id", joined)

    def test_validate_run_anti_sycophancy_and_bounds_p1_25(self) -> None:
        # Qualitative rigor/badge/role_metrics WITHOUT contribution_class & WITHOUT evidence -> rejected
        for ev in (
            {"verification_rigor": "L3_runtime_probed"},
            {"badges": [{"kind": "bug", "text": "hit"}]},
            {"role_metrics": {"review_findings_total": 3}},
            {"contribution_class": "anchor", "evidence": []},
            {"contribution_class": "anchor", "evidence": [{"summary": "ok", "ref": "  "}]},
        ):
            r = make_run()
            r["spans"][1]["eval"] = ev
            ok, errors, _ = schema.validate_run(r)
            self.assertFalse(ok, f"expected rejection for eval={ev}")
            self.assertTrue(any("evidence" in e for e in errors))

        # Boolean count & numerator > denominator -> rejected
        r_bool = make_run()
        r_bool["spans"][1]["eval"]["role_metrics"]["review_findings_total"] = True
        ok, errors, _ = schema.validate_run(r_bool)
        self.assertFalse(ok)
        self.assertTrue(any("non-negative integer" in e for e in errors))

        r_over = make_run()
        r_over["spans"][1]["eval"]["role_metrics"] = {
            "review_findings_total": 1,
            "review_factual_hits": 3,
            "review_accepted_fixes": 2,
        }
        ok, errors, _ = schema.validate_run(r_over)
        self.assertFalse(ok)
        joined = "\n".join(errors)
        self.assertIn("factual hits cannot exceed", joined)
        self.assertIn("accepted fixes cannot exceed", joined)

    def test_validate_run_rejects_secrets_without_echoing_p1_02(self) -> None:
        secret_samples = [
            "Authorization: " + "Bearer " + "SuperSecretBearerToken1234",
            "sk-" + "X" * 40,
            "sk-" + "ant-api03-ABCDEFGH12345678",
            "sk-" + "proj-1234567890abcdef",
            "AIza" + "SyD1234567890abcdefghijk",
            "ghp_" + "1234567890abcdefABCDEF",
            "gho_" + "1234567890abcdefABCDEF",
            "xox" + "p-1234567890-abcdef",
        ]
        for secret in secret_samples:
            run = make_run()
            # Put secret in BOTH takeaways AND an invalid enum to confirm zero echo!
            run["takeaways"] = [f"Note with {secret}"]
            run["outcome"] = secret
            ok, errors, _ = schema.validate_run(run)
            self.assertFalse(ok, f"expected secret rejection for {secret[:12]}")
            self.assertTrue(any("secret" in e for e in errors))
            for err in errors:
                self.assertNotIn(secret, err)


class LedgerTests(unittest.TestCase):
    def test_wildcard_run_id_cannot_delete_unrelated_runs_p0_01(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            r1 = make_run(run_id="20260501-000000-alpha", started_at="2026-05-01T00:00:00+00:00")
            r2 = make_run(run_id="20260601-000000-beta", started_at="2026-06-01T00:00:00+00:00")
            p1 = Path(ledger.commit_run(r1, root)["run_path"])
            p2 = Path(ledger.commit_run(r2, root)["run_path"])

            for bad_id in ("*", "?", "[ab]", "2026*"):
                evil = make_run(run_id=bad_id)
                with self.assertRaises(ledger.ValidationError):
                    ledger.commit_run(evil, root)
            self.assertTrue(p1.is_file())
            self.assertTrue(p2.is_file())

    def test_cross_month_move_and_fault_injection_p1_07(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            run_v1 = make_run(
                run_id="20260531-235900-move0001",
                started_at="2026-05-31T23:59:00+00:00",
                wall_s=600,
            )
            res1 = ledger.commit_run(run_v1, root)
            old_path = Path(res1["run_path"])
            self.assertTrue(old_path.is_file())

            run_v2 = make_run(
                run_id="20260531-235900-move0001",
                started_at="2026-06-01T00:01:00+00:00",
                wall_s=600,
                title="Moved to June",
            )

            # Fault 1: atomic_write_json fails -> old file MUST still exist and index intact!
            with mock.patch.object(schema, "atomic_write_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    ledger.commit_run(run_v2, root)
            self.assertTrue(old_path.is_file())

            # Fault 2: old copy unlink fails -> new file & index succeed + explicit warning surfaced!
            orig_unlink = Path.unlink

            def _fail_old_unlink(self_path: Path, *a: Any, **kw: Any) -> None:
                if self_path.resolve() == old_path.resolve():
                    raise OSError("permission denied")
                orig_unlink(self_path, *a, **kw)

            with mock.patch.object(Path, "unlink", _fail_old_unlink):
                res_warn = ledger.commit_run(run_v2, root)
            self.assertTrue(Path(res_warn["run_path"]).is_file())
            self.assertTrue(any("stale cross-month copy" in w for w in res_warn["warnings"]))

            # Normal retry cleans up old copy cleanly
            res_ok = ledger.commit_run(run_v2, root)
            self.assertFalse(old_path.exists())
            self.assertTrue(Path(res_ok["run_path"]).is_file())

    def test_scan_validates_skips_corrupt_and_dedups_by_utc_p2_01_p2_02(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            # Valid copy at 02:00Z (10:00+08:00) vs newer valid copy at 03:00Z
            r_early = make_run(
                run_id="20260601-020000-dup00001",
                started_at="2026-06-01T10:00:00+08:00",  # 02:00Z
                wall_s=600,
                title="Earlier UTC copy",
            )
            r_late = make_run(
                run_id="20260601-020000-dup00001",
                started_at="2026-06-01T03:00:00+00:00",  # 03:00Z (actually later!)
                wall_s=600,
                title="Later UTC copy",
            )
            (root / "runs" / "2026-05").mkdir(parents=True, exist_ok=True)
            (root / "runs" / "2026-06").mkdir(parents=True, exist_ok=True)
            (root / "runs" / "2026-05" / "20260601-020000-dup00001.run.json").write_text(
                json.dumps(r_early), encoding="utf-8"
            )
            (root / "runs" / "2026-06" / "20260601-020000-dup00001.run.json").write_text(
                json.dumps(r_late), encoding="utf-8"
            )

            # Corrupt / wrong-type / secret-bearing hand-edited files
            fake_secret = "sk-" + "proj-HANDEDITEDSECRET99999"
            r_secret = make_run(run_id="20260601-050000-secret01", title=f"Leak {fake_secret}")
            (root / "runs" / "2026-06" / "20260601-050000-secret01.run.json").write_text(
                json.dumps(r_secret), encoding="utf-8"
            )
            (root / "runs" / "2026-06" / "bad-timing.run.json").write_text(
                json.dumps({"run_id": "bad-timing", "timing": "bad"}), encoding="utf-8"
            )

            rebuilt = ledger.rebuild_index(root)
            self.assertEqual(rebuilt["runs_indexed"], 1)
            self.assertEqual(len(rebuilt["skipped"]), 2)
            for item in rebuilt["skipped"]:
                self.assertNotIn(fake_secret, item["error"])

            idx_rows = [
                json.loads(line)
                for line in (root / "index.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(idx_rows), 1)
            self.assertEqual(idx_rows[0]["title"], "Later UTC copy")

            # Read-only rollup also skips invalid/secret files cleanly
            summary = ledger.rollup_ledger(root, group_by="model", days=0)
            self.assertEqual(summary["total_runs"], 1)
            self.assertEqual(len(summary["skipped_files"]), 2)

    def test_concurrent_commits_preserve_all_index_rows_p2_02(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    run = make_run(
                        run_id=f"20260601-000{idx:03d}-conc{idx:03d}",
                        started_at=f"2026-06-01T00:{idx:02d}:00+00:00",
                        wall_s=300,
                    )
                    ledger.commit_run(run, root)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            rows = [
                json.loads(line)
                for line in (root / "index.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(rows), 8)

    def test_rollup_straggler_review_precision_and_outcomes_p1_19_p1_26_p2_04(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"

            # Run 1: Example C review (6 total, 6 factual, 5 accepted) + tie straggler (tail=0 -> NOT counted!)
            r1 = make_run(
                run_id="20260601-000000-ex01",
                started_at="2026-06-01T00:00:00+00:00",
                wall_s=1000,
                outcome="completed",
                review_fix_cycles=1,
            )
            r1["spans"][1]["is_straggler"] = False
            r1["timing"]["stragglers"] = [
                {
                    "phase_id": "p2",
                    "slowest_actor_id": "codex:rev",
                    "canonical_key": "codex:demo-codex@max",
                    "max_s": 600,
                    "median_s": 600,
                    "min_s": 600,
                    "tail_over_median_s": 0,
                }
            ]
            ledger.commit_run(r1, root)

            # Run 2: Review span with ONLY findings_total=4 (unobserved numerators -> MUST NOT dilute denominator!)
            # + is_straggler=True WITH positive tail_over_median_s=150 -> counted as 1 straggler!
            r2 = make_run(
                run_id="20260602-000000-ex02",
                started_at="2026-06-02T00:00:00+00:00",
                wall_s=2000,
                outcome="partial",
                review_fix_cycles=0,
            )
            r2["spans"][1]["eval"] = {
                "contribution_class": "solid_baseline",
                "role_metrics": {"review_findings_total": 4},
                "evidence": [{"summary": "4 findings logged", "ref": "review.md#L1"}],
            }
            r2["spans"][1]["is_straggler"] = True
            r2["timing"]["stragglers"] = [
                {
                    "phase_id": "p2",
                    "slowest_actor_id": "codex:rev",
                    "canonical_key": "codex:demo-codex@max",
                    "max_s": 1600,
                    "median_s": 1450,
                    "min_s": 1300,
                    "tail_over_median_s": 150,
                }
            ]
            ledger.commit_run(r2, root)

            # Run 3: Failed run with is_straggler=True but NO positive tail -> NOT counted!
            r3 = make_run(
                run_id="20260603-000000-ex03",
                started_at="2026-06-03T00:00:00+00:00",
                wall_s=3000,
                outcome="failed",
                review_fix_cycles=0,
            )
            r3["spans"][1]["eval"] = None
            r3["spans"][1]["is_straggler"] = True
            r3["timing"]["stragglers"] = []
            ledger.commit_run(r3, root)

            by_model = ledger.rollup_ledger(root, group_by="model", days=0)
            groups = {g["key"]: g for g in by_model["groups"]}
            rev = groups["codex:demo-codex@max"]

            # P1-19: Only Run 2 had is_straggler=True AND tail_over_median_s > 0
            self.assertEqual(rev["straggler_count"], 1)
            self.assertAlmostEqual(rev["straggler_rate"], round(1 / 3, 4))

            # P1-26: Run 1 (6/6 factual, 5/6 accepted); Run 2 (total=4, numerators None) must NOT dilute
            self.assertEqual(rev["findings_total"], 10)
            self.assertAlmostEqual(rev["factual_precision"], 1.0)
            self.assertAlmostEqual(rev["review_acceptance_rate"], round(5 / 6, 4))
            self.assertAlmostEqual(rev["review_precision"], round(5 / 6, 4))

            # P2-04: Shape rollup includes avg_duration_s, success_rate, rework_rate, outcome_counts
            by_shape = ledger.rollup_ledger(root, group_by="shape", days=0)
            shape_row = by_shape["groups"][0]
            self.assertEqual(shape_row["run_count"], 3)
            self.assertEqual(shape_row["sample_band"], "early_signal")
            self.assertAlmostEqual(shape_row["avg_duration_s"], 2000.0)
            self.assertAlmostEqual(shape_row["median_duration_s"], 2000.0)
            self.assertAlmostEqual(shape_row["success_rate"], round(1 / 3, 4))
            self.assertAlmostEqual(shape_row["rework_rate"], round(1 / 3, 4))
            self.assertEqual(shape_row["outcome_counts"]["completed"], 1)
            self.assertEqual(shape_row["outcome_counts"]["partial"], 1)
            self.assertEqual(shape_row["outcome_counts"]["failed"], 1)

    def test_rollup_sample_bands_days_filter_and_friction_pareto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            for i in range(8):
                started = f"2026-06-0{i + 1}T10:00:00+00:00"
                actors = [
                    {
                        "actor_id": "a_coord",
                        "harness": "agy",
                        "model": "model-a",
                        "effort": "xhigh",
                        "canonical_key": "agy:model-a@xhigh",
                        "provenance": "root",
                    }
                ]
                spans = [
                    {
                        "span_id": f"sp_a_{i}",
                        "actor_id": "a_coord",
                        "phase_id": "p1",
                        "role": "coordinator",
                        "started_at": started,
                        "ended_at": _iso_offset(started, 100 + i * 10),
                        "duration_s": 100 + i * 10,
                        "is_straggler": False,
                        "telemetry": {
                            "tool_calls": 10,
                            "tool_errors": 1 if i < 2 else 0,
                            "tokens": schema.normalize_tokens("agy", 1000, 9000, 0, 500),
                        },
                        "eval": {
                            "contribution_class": "anchor",
                            "role_metrics": {"unique_adopted_ideas": 2, "fatal_flaws": 0},
                            "evidence": [{"summary": "Anchored", "ref": f"doc#{i}"}],
                        },
                    }
                ]
                if i < 5:
                    actors.append(
                        {
                            "actor_id": "b_rev",
                            "harness": "codex",
                            "model": "model-b",
                            "effort": "max",
                            "canonical_key": "codex:model-b@max",
                            "provenance": "brief_backlink",
                        }
                    )
                    spans.append(
                        {
                            "span_id": f"sp_b_{i}",
                            "actor_id": "b_rev",
                            "phase_id": "p2",
                            "role": "reviewer",
                            "started_at": _iso_offset(started, 100 + i * 10),
                            "ended_at": _iso_offset(started, 300 + i * 30),
                            "duration_s": 200 + i * 20,
                            "is_straggler": False,
                            "telemetry": {
                                "tool_calls": 20,
                                "tool_errors": 2,
                                "tokens": schema.normalize_tokens("codex", 10000, 8000, 0, 500),
                            },
                            "eval": None,
                        }
                    )
                if i < 2:
                    actors.append(
                        {
                            "actor_id": "c_des",
                            "harness": "claude",
                            "model": "model-c",
                            "effort": "max",
                            "canonical_key": "claude:model-c@max",
                            "provenance": "live_sibling",
                        }
                    )
                    spans.append(
                        {
                            "span_id": f"sp_c_{i}",
                            "actor_id": "c_des",
                            "phase_id": "p2",
                            "role": "roundtable_designer",
                            "started_at": _iso_offset(started, 100 + i * 10),
                            "ended_at": _iso_offset(started, 300 + i * 30),
                            "duration_s": 200 + i * 20,
                            "is_straggler": False,
                            "telemetry": {
                                "tool_calls": 10,
                                "tool_errors": 0,
                                "tokens": schema.normalize_tokens("claude", 2000, 8000, 0, 500),
                            },
                            "eval": {
                                "contribution_class": "mixed_risk",
                                "role_metrics": {"unique_adopted_ideas": 1, "fatal_flaws": 1},
                                "evidence": [{"summary": "Flaw", "ref": f"flaw#{i}"}],
                            },
                        }
                    )

                wall = 300 + i * 30 if i < 5 else 100 + i * 10
                phases = [
                    {
                        "id": "p1",
                        "index": 1,
                        "label": "Prep",
                        "category": "prep",
                        "topology": "serial",
                        "started_at": started,
                        "ended_at": _iso_offset(started, 100 + i * 10),
                        "duration_s": 100 + i * 10,
                        "span_ids": [f"sp_a_{i}"],
                        "rework_from_phase": None,
                    }
                ]
                edges: list[dict[str, Any]] = []
                if i < 5:
                    p2_sids = [s["span_id"] for s in spans if s["phase_id"] == "p2"]
                    phases.append(
                        {
                            "id": "p2",
                            "index": 2,
                            "label": "Review",
                            "category": "review",
                            "topology": "review",
                            "started_at": _iso_offset(started, 100 + i * 10),
                            "ended_at": _iso_offset(started, wall),
                            "duration_s": wall - (100 + i * 10),
                            "span_ids": p2_sids,
                            "rework_from_phase": None,
                        }
                    )
                    edges = [{"from_phase": "p1", "to_phase": "p2", "kind": "sequence", "label": ""}]

                friction = [
                    {
                        "category": "polling_wait_overhead",
                        "occurrences": 3,
                        "est_wasted_s": 40,
                        "summary": "Manual polling",
                        "evidence_ref": f"log#{i}",
                    }
                ]
                if i < 2:
                    friction.append(
                        {
                            "category": "sandbox_boundary",
                            "occurrences": 1,
                            "est_wasted_s": 120,
                            "summary": "Write blocked",
                            "evidence_ref": f"log#{i}",
                        }
                    )
                if i == 0:
                    friction.append(
                        {
                            "category": "rate_limit",
                            "occurrences": 2,
                            "est_wasted_s": 300,
                            "summary": "Upstream 429",
                            "evidence_ref": "log#0",
                        }
                    )

                run = make_run(
                    run_id=f"2026060{i + 1}-100000-r{i}",
                    started_at=started,
                    wall_s=wall,
                    actors=actors,
                    spans=spans,
                    phases=phases,
                    edges=edges,
                    critical_path=[s["span_id"] for s in spans],
                    stragglers=[],
                    friction=friction,
                )
                ledger.commit_run(run, root)

            old_run = make_run(
                run_id="20260201-100000-old",
                started_at="2026-02-01T10:00:00+00:00",
                wall_s=600,
            )
            ledger.commit_run(old_run, root)

            ref_now = datetime(2026, 6, 15, 0, 0, 0, tzinfo=timezone.utc)
            by_model = ledger.rollup_ledger(root, group_by="model", days=30, now=ref_now)
            self.assertEqual(by_model["total_runs"], 8)
            groups = {g["key"]: g for g in by_model["groups"]}
            self.assertEqual(groups["agy:model-a@xhigh"]["sample_band"], "calibrated")
            self.assertEqual(groups["codex:model-b@max"]["sample_band"], "early_signal")
            self.assertEqual(groups["claude:model-c@max"]["sample_band"], "insufficient_data")
            self.assertEqual(
                [f["category"] for f in by_model["top_friction"]],
                ["polling_wait_overhead", "rate_limit", "sandbox_boundary"],
            )

            all_time = ledger.rollup_ledger(root, group_by="model", days=0, now=ref_now)
            self.assertEqual(all_time["total_runs"], 9)

    def test_rollup_empty_ledger_is_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_root = Path(tmp) / "does-not-exist"
            summary = ledger.rollup_ledger(missing_root, group_by="model", days=90)
            self.assertEqual(summary["total_runs"], 0)
            self.assertEqual(summary["groups"], [])
            self.assertFalse(missing_root.exists())


class PostmortemCliTests(unittest.TestCase):
    def _run_cli(
        self,
        *args: str,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(POSTMORTEM_CLI), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_help_and_bad_args_exit_codes(self) -> None:
        res = self._run_cli("--help")
        self.assertEqual(res.returncode, schema.EXIT_OK)
        bad = self._run_cli("validate")
        self.assertEqual(bad.returncode, schema.EXIT_ERROR)

    def test_render_rejects_traversal_and_invalid_before_any_write_p0_02(self) -> None:
        spy_render = types.ModuleType("render")
        called = False

        def _spy_render_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            nonlocal called
            called = True
            return {}

        spy_render.render_run = _spy_render_run  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_run = make_run(run_id="../AGENTS")
            run_file = tmp_path / "bad.run.json"
            run_file.write_text(json.dumps(bad_run), encoding="utf-8")
            out_dir = tmp_path / "reports"
            mirror_dir = tmp_path / "mirror"

            with mock.patch.dict(sys.modules, {"render": spy_render}):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = postmortem.main(
                        [
                            "render",
                            "--run",
                            str(run_file),
                            "--out-dir",
                            str(out_dir),
                            "--report-dir",
                            str(mirror_dir),
                            "--rasterizer",
                            "none",
                            "--json",
                        ]
                    )
            self.assertEqual(rc, schema.EXIT_INVALID)
            self.assertFalse(called)
            self.assertFalse(out_dir.exists())
            self.assertFalse(mirror_dir.exists())
            self.assertFalse(json.loads(buf.getvalue())["ok"])

    def test_collect_sanitizes_before_output_and_exits_2_on_not_found_p1_02_p2_03(self) -> None:
        class FakeAmbiguousError(Exception):
            def __init__(self, candidates: list[str]) -> None:
                self.candidates = candidates
                super().__init__("multiple sessions match")

        fake_collect = types.ModuleType("collect")
        fake_collect.AmbiguousTargetError = FakeAmbiguousError  # type: ignore[attr-defined]
        fake_collect.TargetNotFoundError = schema.TargetNotFoundError  # type: ignore[attr-defined]

        secret = "Authorization: " + "Bearer " + "SuperSecretCollectToken999"
        raw_run = make_run(run_id="20260601-090000-san001", title=f"Cmd {secret}")
        raw_run["repos"][0]["root"] = "file:///home/alice/code/project"

        def _collect_mock(**kwargs: Any) -> dict[str, Any]:
            if kwargs.get("session") == "missing":
                raise schema.TargetNotFoundError("no matching session", candidates=["agy:a1"])
            if kwargs.get("session") == "ambig":
                raise FakeAmbiguousError(["agy:1111", "agy:2222"])
            return copy.deepcopy(raw_run)

        fake_collect.collect_run = _collect_mock  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            draft_out = tmp_path / "draft.run.json"
            with mock.patch.dict(sys.modules, {"collect": fake_collect}), mock.patch.object(
                schema, "_clean_home", return_value="/home/alice"
            ):
                # TargetNotFoundError -> exit 2 with candidates
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = postmortem.main(["collect", "--session", "missing", "--json"])
                self.assertEqual(rc, schema.EXIT_AMBIGUOUS)
                data = json.loads(buf.getvalue())
                self.assertEqual(data["candidates"], ["agy:a1"])

                # AmbiguousTargetError -> exit 2
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = postmortem.main(["collect", "--session", "ambig", "--json"])
                self.assertEqual(rc, schema.EXIT_AMBIGUOUS)

                # --out - sanitizes secret and file://$HOME before stdout
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = postmortem.main(["collect", "--out", "-"])
                self.assertEqual(rc, schema.EXIT_OK)
                out_text = buf.getvalue()
                self.assertNotIn("SuperSecretCollectToken999", out_text)
                self.assertIn("[REDACTED]", out_text)
                self.assertIn("file://~/code/project", out_text)

                # --out <path> sanitizes before disk write
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = postmortem.main(["collect", "--out", str(draft_out), "--json"])
                self.assertEqual(rc, schema.EXIT_OK)
                disk_text = draft_out.read_text(encoding="utf-8")
                self.assertNotIn("SuperSecretCollectToken999", disk_text)
                self.assertIn("file://~/code/project", disk_text)

    def test_validate_commit_and_rollup_role_table_alignment_p2_04(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            valid_path = tmp_path / "valid.run.json"
            bad_type_path = tmp_path / "bad_type.run.json"
            ledger_root = tmp_path / "ledger"

            valid_run = make_run()
            valid_path.write_text(json.dumps(valid_run), encoding="utf-8")

            bad_type_run = make_run()
            bad_type_run["outcome"] = []
            bad_type_path.write_text(json.dumps(bad_type_run), encoding="utf-8")

            # Unhashable outcome=[] -> clean exit 3 JSON, zero writes
            v_bad = self._run_cli("validate", "--run", str(bad_type_path), "--json")
            self.assertEqual(v_bad.returncode, schema.EXIT_INVALID)
            self.assertFalse(json.loads(v_bad.stdout)["ok"])

            # Secret inside run_id -> exit 3 and zero echo in stdout/stderr
            secret_id = "sk-" + "proj-NEVERECHO999999999999"
            sec_run = make_run(run_id=secret_id)
            sec_path = tmp_path / "secret_id.run.json"
            sec_path.write_text(json.dumps(sec_run), encoding="utf-8")
            v_sec = self._run_cli("validate", "--run", str(sec_path), "--json")
            self.assertEqual(v_sec.returncode, schema.EXIT_INVALID)
            self.assertNotIn(secret_id, v_sec.stdout)
            self.assertNotIn(secret_id, v_sec.stderr)

            c_bad = self._run_cli("commit", "--run", str(bad_type_path), "--root", str(ledger_root), "--json")
            self.assertEqual(c_bad.returncode, schema.EXIT_INVALID)
            self.assertFalse(ledger_root.exists())

            # Commit valid & verify role table column alignment (separate Role & Model columns)
            c_ok = self._run_cli("commit", "--run", str(valid_path), "--root", str(ledger_root), "--json")
            self.assertEqual(c_ok.returncode, schema.EXIT_OK, c_ok.stderr)

            r_role = self._run_cli("rollup", "--root", str(ledger_root), "--group-by", "role", "--days", "0")
            self.assertEqual(r_role.returncode, schema.EXIT_OK, r_role.stderr)
            table_lines = [ln for ln in r_role.stdout.splitlines() if ln.startswith("|")]
            self.assertGreaterEqual(len(table_lines), 3)
            # Count unescaped pipes per table row — every row must match header column count!
            col_counts = [len(ln.replace("\\|", "").split("|")) for ln in table_lines]
            self.assertEqual(len(set(col_counts)), 1, f"misaligned table columns: {table_lines}")
            self.assertIn("| Role | Model |", table_lines[0])

    def test_render_missing_rasterizer_exit_4(self) -> None:
        class MissingRasterizerError(Exception):
            pass

        fake_render = types.ModuleType("render")
        fake_render.MissingRasterizerError = MissingRasterizerError  # type: ignore[attr-defined]

        def _render_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise MissingRasterizerError("no rasterizer installed")

        fake_render.render_run = _render_fail  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            run_file = Path(tmp) / "run.json"
            run_file.write_text(json.dumps(make_run()), encoding="utf-8")

            with mock.patch.dict(sys.modules, {"render": fake_render}):
                buf = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(buf), redirect_stderr(err):
                    rc = postmortem.main(
                        ["render", "--run", str(run_file), "--require-png", "--json"]
                    )
                self.assertEqual(rc, schema.EXIT_NO_RASTERIZER)
                self.assertFalse(json.loads(buf.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()

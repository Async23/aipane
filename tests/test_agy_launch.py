"""Unit and end-to-end PTY tests for Antigravity catalog, picker, routes, and recovery."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import agy_catalog
import agy_launch
import agy_sessions
import tui_picker


LAUNCHER = ROOT / "bin/aipane-agy-launch"
SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

PLAN_MODELS_TSV = "\n".join([
    "gemini-4-neon-high\tGemini 4 Neon (High)",
    "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)",
    "gemini-4-neon-medium\tGemini 4 Neon (Medium)",
    "gemini-4-neon-low\tGemini 4 Neon (Low)",
    "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)",
    "gemini-4-carbon-high\tGemini 4 Carbon (High)",
    "gemini-4-carbon-low\tGemini 4 Carbon (Low)",
    "gemini-4-argon-medium\tGemini 4 Argon (Medium)",
    "gemini-4-argon-high\tGemini 4 Argon (High)",
    "gemini-4-argon-low\tGemini 4 Argon (Low)",
    "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)",
    "gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)",
    "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)",
    "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)",
    "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
    "gemini-pro-orchestrator\tOrchestrator (Carbon)",
    "gemini-pro-orchestrator-argon\tOrchestrator (Argon)",
    "gemini-3.8-flash-high\tGemini 3.8 Flash (High)",
    "gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-low\tGemini 3.8 Flash (Low)",
    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)",
    "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)",
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
    "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)",
    "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)",
    "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)",
]) + "\n"

GCP_MODELS_TSV = "\n".join([
    "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)",
    "gemini-4-carbon-high\tGemini 4 Carbon (High)",
    "gemini-4-carbon-low\tGemini 4 Carbon (Low)",
    "gemini-4-neon-high\tGemini 4 Neon (High)",
    "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)",
    "gemini-4-neon-medium\tGemini 4 Neon (Medium)",
    "gemini-4-neon-low\tGemini 4 Neon (Low)",
    "gemini-3.5-flash-medium\tGemini 3.5 Flash (Medium)",
    "gemini-3.5-flash\tGemini 3.5 Flash (High)",
    "gemini-3.5-flash-low\tGemini 3.5 Flash (Low)",
    "gemini-3.1-pro-low-thinking\tGemini 3.1 Pro (Low)",
    "gemini-3.1-flash-lite-preview\tGemini 3.1 Flash Lite",
    "gemini-3-flash-preview\tGemini 3 Flash",
    "claude-opus-5-5-max\tClaude Opus 5.5 (Max)",
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
    "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)",
    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)",
    "claude-sonnet-5-5-max\tClaude Sonnet 5.5 (Max)",
    "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)",
    "gemini-pro-orchestrator\tOrchestrator",
]) + "\n"

FAKE_AGY = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
log_file = os.environ.get("FAKE_AGY_MODELS_LOG")
if "models" in args:
    if log_file:
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(os.environ.get("AGY_ADC_AUTH", "plan") + "\\n")
    if os.environ.get("FAKE_AGY_FAIL_MODELS") == "1":
        print("network unreachable", file=sys.stderr)
        raise SystemExit(1)
    fixture = os.environ["FAKE_AGY_GCP_MODELS"] if os.environ.get("AGY_ADC_AUTH") == "true" else os.environ["FAKE_AGY_PLAN_MODELS"]
    sys.stdout.write(Path(fixture).read_text(encoding="utf-8"))
    raise SystemExit(0)

settings_val = None
for i, a in enumerate(args):
    if a == "--settings" and i + 1 < len(args):
        settings_val = json.loads(args[i + 1])
print("NATIVE=" + json.dumps({
    "args": args,
    "settings": settings_val,
    "route": os.environ.get("AIPANE_AGY_ROUTE"),
    "adc": os.environ.get("AGY_ADC_AUTH"),
    "gcp_project": os.environ.get("GOOGLE_CLOUD_PROJECT"),
    "creds": os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
    "proxy": os.environ.get("HTTPS_PROXY"),
    "auto_resume": os.environ.get("AIPANE_AUTO_RESUME"),
}, ensure_ascii=False), flush=True)
"""


class AgyCatalogUnitTests(unittest.TestCase):
    def test_plan_catalog_factorizes_27_variants_into_9_ordered_families(self):
        rows = agy_catalog.parse_models_output(PLAN_MODELS_TSV)
        self.assertEqual(len(rows), 27)
        catalog = agy_catalog.build_catalog(rows, route="plan")
        self.assertEqual(len(catalog.families), 9)
        by_fam = catalog.by_family()
        self.assertEqual(
            [v.effort for v in by_fam["Gemini 4 Neon"].variants],
            ["low", "medium", "high", "xhigh"],
        )
        self.assertEqual(
            [v.variant_label for v in by_fam["Orchestrator"].variants],
            ["neon", "carbon", "argon"],
        )
        self.assertFalse(by_fam["GPT-OSS 120B"].adjustable)
        self.assertTrue(by_fam["Orchestrator"].adjustable)

    def test_gcp_catalog_handles_unsuffixed_slugs_and_max_effort(self):
        rows = agy_catalog.parse_models_output(GCP_MODELS_TSV)
        catalog = agy_catalog.build_catalog(rows, route="gcp")
        by_fam = catalog.by_family()
        self.assertEqual(
            [v.slug for v in by_fam["Gemini 3.5 Flash"].variants],
            ["gemini-3.5-flash-low", "gemini-3.5-flash-medium", "gemini-3.5-flash"],
        )
        self.assertEqual(
            [v.effort for v in by_fam["Claude Opus 5.5"].variants],
            ["low", "medium", "high", "max"],
        )
        self.assertFalse(by_fam["Gemini 3.1 Flash Lite"].adjustable)
        self.assertFalse(by_fam["Orchestrator"].adjustable)

    def test_quota_formatter_is_honest_after_reset_boundary_and_staleness(self):
        now = 10_000.0
        snap = agy_catalog.normalize_quota_payload(
            {
                "quota": {
                    "gemini-5h": {"remaining_fraction": 0.82, "reset_in_seconds": 3600},
                    "gemini-weekly": {"remaining_fraction": 0.64, "reset_in_seconds": 86400},
                    "gemini-argon-wtu-weekly": {"remaining_fraction": 0.5, "reset_in_seconds": 100},
                }
            },
            now=now,
        )
        compact, detail = agy_catalog.format_quota_for_group("gemini", snap, now=now + 60)
        self.assertIn("82%/64%", compact)
        self.assertIn("↻", detail)
        # Past reset_at: must report 待刷新, never fabricate 100%.
        compact_after, detail_after = agy_catalog.format_quota_for_group("argon", snap, now=now + 200)
        self.assertIn("待刷新", compact_after)
        self.assertNotIn("100%", compact_after)
        self.assertIn("待刷新", detail_after)
        # Beyond staleness horizon: entire group becomes 待刷新.
        stale_compact, _ = agy_catalog.format_quota_for_group("gemini", snap, now=now + 8000)
        self.assertIn("待刷新", stale_compact)

    def test_settings_deep_merge_and_canonical_model_args(self):
        gcp = agy_launch.RouteConfig(name="gcp", label="GCP 按量", project="demo-proj", location="global")
        merged = agy_launch.compose_settings(
            scheme="solarized dark",
            route_cfg=gcp,
            user_settings_list=[{"verbosity": "low", "gcp": {"location": "us"}}],
        )
        self.assertEqual(merged["colorScheme"], "solarized dark")
        self.assertEqual(merged["verbosity"], "low")
        self.assertEqual(merged["gcp"], {"project": "demo-proj", "location": "us"})
        # Explicit user colorScheme wins over auto appearance.
        overridden = agy_launch.compose_settings(
            scheme="solarized dark",
            route_cfg=agy_launch.RouteConfig(name="plan", label="订阅配额"),
            user_settings_list=[{"colorScheme": "tokyo night"}],
        )
        self.assertEqual(overridden["colorScheme"], "tokyo night")
        # Fixed display-name model must never emit conflicting --effort.
        self.assertEqual(
            agy_launch.canonicalize_explicit_model_args("Gemini 4 Neon (XHigh)", "xhigh"),
            ["--model", "Gemini 4 Neon (XHigh)"],
        )
        self.assertEqual(
            agy_launch.canonicalize_explicit_model_args("gemini-4-neon-xhigh", "xhigh"),
            ["--model", "gemini-4-neon-xhigh"],
        )
        self.assertEqual(
            agy_launch.canonicalize_explicit_model_args("gemini-4-neon", "low"),
            ["--model", "gemini-4-neon", "--effort", "low"],
        )

    def test_smart_auto_flat_distinguishes_family_names_from_effort_queries(self):
        plan_cat = agy_catalog.build_catalog(agy_catalog.parse_models_output(PLAN_MODELS_TSV), route="plan")
        gcp_cat = agy_catalog.build_catalog(agy_catalog.parse_models_output(GCP_MODELS_TSV), route="gcp")

        # Multi-word family names must stay in family view so ←/→ effort stepping stays active.
        for query in (
            "claude",
            "claude opus",
            "gemini 4",
            "gemini 4 neon",
            "gemini 4 carbon",
            "gemini 3.8 flash",
            "gemini carbon",
        ):
            self.assertFalse(agy_launch._should_auto_flat(plan_cat, query), f"expected family view for {query!r}")

        # Genuine <family> <effort/variant> queries auto-expand to flat view.
        for query in (
            "neon xh",
            "neon xhigh",
            "opus low",
            "opus high",
            "carbon med",
            "orchestrator carbon",
            "orch neon",
            "gemini 4 xh",
        ):
            self.assertTrue(agy_launch._should_auto_flat(plan_cat, query), f"expected flat view for {query!r}")

        # Effort unsupported on plan stays in family view, but expands on GCP where Max exists.
        self.assertFalse(agy_launch._should_auto_flat(plan_cat, "opus max"))
        self.assertTrue(agy_launch._should_auto_flat(gcp_cat, "opus max"))

    def test_layout_width_budgets_ansi_styling_and_flat_default_fallback(self):
        now = 10_000.0
        snap = agy_catalog.normalize_quota_payload(
            {
                "quota": {
                    "gemini-5h": {"remaining_fraction": 0.86, "reset_in_seconds": 3600},
                    "gemini-weekly": {"remaining_fraction": 0.89, "reset_in_seconds": 86400},
                    "3p-weekly": {"remaining_fraction": 0.0, "reset_in_seconds": 86400},
                }
            },
            now=now,
        )
        plan_cat = agy_catalog.build_catalog(agy_catalog.parse_models_output(PLAN_MODELS_TSV), route="plan", fetched_at=now)
        gcp_cat = agy_catalog.build_catalog(agy_catalog.parse_models_output(GCP_MODELS_TSV), route="gcp", fetched_at=now)
        plan_cfg = agy_launch.RouteConfig(name="plan", label="订阅配额")
        gcp_cfg = agy_launch.RouteConfig(name="gcp", label="GCP 按量", project="demo-gcp-proj", location="global")

        # Plan with quota snapshot: wide rows fit inside 78 - 8 = 70 cols, narrow inside 44 - 8 = 36 cols.
        page_plan = agy_launch.build_picker_page(
            plan_cat,
            route_cfg=plan_cfg,
            view="family",
            efforts={"plan:Gemini 4 Neon": "xhigh"},
            default_slug="gemini-4-neon-xhigh",
            quota_snapshot=snap,
            has_multiple_routes=True,
            scheme="solarized dark",
            columns=78,
            color=True,
        )
        self.assertIn("推理档位 (←/→)", page_plan.header_wide)
        self.assertIn("标记", page_plan.header_wide)
        self.assertIn("配额余量", page_plan.header_wide)
        self.assertNotIn("本次启动使用所选模型", page_plan.subtitle)
        self.assertLessEqual(tui_picker.cell_width(page_plan.ghost), 27)
        self.assertLessEqual(tui_picker.cell_width(page_plan.header_wide), 70)
        self.assertLessEqual(tui_picker.cell_width(page_plan.header_narrow), 36)
        for row in page_plan.rows:
            self.assertLessEqual(tui_picker.cell_width(row.wide_summary), 70)
            self.assertLessEqual(tui_picker.cell_width(row.narrow_summary), 36)
            for line in row.details.splitlines():
                self.assertLessEqual(tui_picker.cell_width(line), 72)
        opus_row = next(r for r in page_plan.rows if r.key == "family:Claude Opus 5.5")
        self.assertIn("\x1b[33m", opus_row.wide_summary)  # 0% quota warning ANSI

        # Plan without quota snapshot hides empty quota column.
        page_no_quota = agy_launch.build_picker_page(
            plan_cat,
            route_cfg=plan_cfg,
            view="family",
            efforts={},
            default_slug="gemini-4-neon-xhigh",
            quota_snapshot=None,
            has_multiple_routes=True,
            scheme="solarized dark",
            columns=78,
            color=False,
        )
        self.assertNotIn("配额余量", page_no_quota.header_wide)
        self.assertNotIn("\x1b[", page_no_quota.rows[0].wide_summary)

        # GCP drops redundant "GCP 按量" column, fits narrow fixed labels without truncation,
        # and marks row 1 as 默认 in flat view even when default_slug is empty.
        page_gcp_fam = agy_launch.build_picker_page(
            gcp_cat,
            route_cfg=gcp_cfg,
            view="family",
            efforts={},
            default_slug="",
            quota_snapshot=snap,
            has_multiple_routes=True,
            scheme="solarized dark",
            columns=78,
            color=False,
        )
        self.assertNotIn("配额余量", page_gcp_fam.header_wide)
        for row in page_gcp_fam.rows:
            self.assertNotIn("GCP 按量", row.wide_summary)
            self.assertLessEqual(tui_picker.cell_width(row.wide_summary), 70)
            self.assertLessEqual(tui_picker.cell_width(row.narrow_summary), 36)
        pro_row = next(r for r in page_gcp_fam.rows if r.key == "family:Gemini 3.1 Pro")
        self.assertIn("固定(low)", pro_row.narrow_summary)

        page_gcp_flat = agy_launch.build_picker_page(
            gcp_cat,
            route_cfg=gcp_cfg,
            view="flat",
            efforts={},
            default_slug="",
            quota_snapshot=snap,
            has_multiple_routes=True,
            scheme="solarized dark",
            columns=78,
            color=False,
        )
        self.assertEqual(page_gcp_flat.default_index, 1)
        self.assertLessEqual(tui_picker.cell_width(page_gcp_flat.header_narrow), 36)
        self.assertLessEqual(tui_picker.cell_width(page_gcp_flat.rows[0].narrow_summary), 36)
        self.assertIn("默认", page_gcp_flat.rows[0].wide_summary)
        self.assertIn("默认", page_gcp_flat.rows[0].narrow_summary)

        # Footer hints stay within 70 (wide) / 36 (narrow at 44 cols) budgets and flat view omits ←/→ 调档.
        for multi in (True, False):
            hints = agy_launch._build_footer_hints(has_multiple_routes=multi)
            self.assertLessEqual(tui_picker.cell_width(hints["empty_query_hint_wide"]), 70)
            self.assertLessEqual(tui_picker.cell_width(hints["active_query_hint_wide"]), 70)
            self.assertLessEqual(tui_picker.cell_width(hints["empty_query_hint_narrow"]), 36)
            self.assertLessEqual(tui_picker.cell_width(hints["active_query_hint_narrow"]), 36)
            self.assertLessEqual(tui_picker.cell_width(hints["flat_empty_hint_narrow"]), 36)
            self.assertLessEqual(tui_picker.cell_width(hints["flat_active_hint_narrow"]), 36)
            self.assertNotIn("←/→", hints["flat_empty_hint_wide"])
            self.assertNotIn("←/→", hints["flat_active_hint_wide"])
            self.assertNotIn("←/→", hints["flat_empty_hint_narrow"])
            self.assertNotIn("←/→", hints["flat_active_hint_narrow"])

    def test_full_family_variant_and_plan_quota_use_available_cells(self):
        family = "Gemini 企业研究工作区 Extended Preview"
        variants = [(level, f"{family} ({level.title()})") for level in ("low", "medium", "high", "xhigh", "max")]
        now = time.time()
        snapshot = {"observed_at": now, "buckets": {
            "gemini-5h": {"reset_at": now - 1}, "gemini-weekly": {"reset_at": now - 1},
        }}
        for route, quota in (("plan", snapshot), ("plan", None), ("gcp", snapshot)):
            catalog = agy_catalog.build_catalog(variants, route=route)
            for cols in (44, 76, 78, 158):
                for view in ("family", "flat"):
                    with self.subTest(route=route, quota=bool(quota), columns=cols, view=view):
                        page = agy_launch.build_picker_page(
                            catalog, view=view, route_cfg=agy_launch.RouteConfig(name=route, label=route),
                            efforts={f"{route}:{family}": "max"}, default_slug="max", quota_snapshot=quota,
                            has_multiple_routes=True, scheme="dark", columns=cols, color=False,
                        )
                        row = page.rows[page.default_index - 1]
                        summary = row.narrow_summary if cols < 78 else row.wide_summary
                        self.assertLessEqual(tui_picker.cell_width(summary), cols - 8)
                        self.assertIn("默认", summary)
                        self.assertIn("(Max)" if view == "flat" else "[MAX]", summary)
                        if cols in (76, 158):
                            self.assertIn(family, summary)
                        if cols == 158 and view == "family":
                            self.assertIn("low · med · high · xh · [MAX]", summary)
                        if cols == 158 and route == "plan" and quota:
                            self.assertIn("Gemini 5h待刷新/周待刷新", summary)
                        elif cols < 78 or route != "plan" or not quota:
                            self.assertNotIn("待刷新", summary)

    def test_resolve_identifier_handles_agy_161_renames_and_rejects_broad_version_stripping(self):
        v161_tsv = "\n".join([
            "gemini-4-neon-xhigh\tGemini Neon (XHigh)",
            "gemini-4-neon-high\tGemini Neon (High)",
            "gemini-4-carbon-high\tGemini Carbon (High)",
            "gemini-4-carbon-medium\tGemini Carbon (Medium)",
            "gemini-4-hydrogen-xhigh\tGemini Hydrogen (XHigh)",
            "gemini-4-argon-high\tGemini Argon (High)",
            "gemini-helium-xhigh\tGemini Helium (XHigh)",
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
            "gemini-pro-orchestrator\tOrchestrator (Carbon)",
            "gemini-3.8-flash-high\tGemini 3.8 Flash (High)",
            "gemini-3.5-flash\tGemini 3.5 Flash (High)",
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
        ]) + "\n"
        cat_161 = agy_catalog.build_catalog(agy_catalog.parse_models_output(v161_tsv), route="plan")
        cat_160 = agy_catalog.build_catalog(agy_catalog.parse_models_output(PLAN_MODELS_TSV), route="plan")

        for raw, expected_slug in (
            ("Gemini 4 Neon (XHigh)", "gemini-4-neon-xhigh"),
            ("Gemini 4 Neon (Extra)", "gemini-4-neon-xhigh"),
            ("Gemini Neon (XHigh)", "gemini-4-neon-xhigh"),
            ("gemini-4-neon-xhigh", "gemini-4-neon-xhigh"),
            ("Gemini 4 Carbon (High)", "gemini-4-carbon-high"),
            ("Gemini 4 Hydrogen (XHigh)", "gemini-4-hydrogen-xhigh"),
            ("Gemini 4 Argon (High)", "gemini-4-argon-high"),
            ("Gemini Helium (XHigh)", "gemini-helium-xhigh"),
            ("Claude Opus 5.5 (High)", "claude-opus-5-5-high"),
            ("Gemini 3.8 Flash (High)", "gemini-3.8-flash-high"),
        ):
            with self.subTest(raw=raw):
                resolved = cat_161.resolve_identifier(raw)
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved.slug, expected_slug)

        # Reverse direction: 1.6.1 label resolves against pre-1.6.1 cached catalog.
        self.assertEqual(cat_160.resolve_identifier("Gemini Neon (XHigh)").slug, "gemini-4-neon-xhigh")
        self.assertEqual(cat_160.resolve_identifier("Gemini Carbon (High)").slug, "gemini-4-carbon-high")

        # Family + effort lookups bridge pre-rename and post-rename family names.
        self.assertEqual(cat_161.resolve_family_and_effort("Gemini 4 Carbon", "high").slug, "gemini-4-carbon-high")
        self.assertEqual(cat_160.resolve_family_and_effort("Gemini Carbon", "high").slug, "gemini-4-carbon-high")

        # Broad version stripping must NEVER equate distinct model versions or custom models.
        for bad in (
            "Gemini 3.7 Flash (High)",
            "Gemini 3 Flash (High)",
            "Claude Opus 4.5 (High)",
            "Gemini 4 Helium (XHigh)",
            "Orchestrator",
            "my-custom-model",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(cat_161.resolve_identifier(bad))

    def test_model_encodes_effort_and_fallback_catalog_defaults(self):
        gcp_cat = agy_catalog.build_catalog(agy_catalog.parse_models_output(GCP_MODELS_TSV), route="gcp")
        plan_cat = agy_catalog.build_catalog(
            [
                ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
                ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
            ],
            route="plan",
        )
        for encoded in (
            "Gemini Neon (XHigh)",
            "Gemini 4 Neon (XHigh)",
            "gemini-4-neon-xhigh",
            "gemini-3.1-pro-low-thinking",
            "gemini-3.5-flash",
        ):
            with self.subTest(encoded=encoded):
                self.assertTrue(agy_catalog.model_encodes_effort(encoded, catalog=gcp_cat))
        for unencoded in (
            "gemini-4-neon",
            "gemini-pro-orchestrator",
            "Orchestrator (Neon)",
            "Orchestrator (Carbon)",
            "my-custom-model",
        ):
            with self.subTest(unencoded=unencoded):
                self.assertFalse(agy_catalog.model_encodes_effort(unencoded, catalog=gcp_cat))
                self.assertFalse(agy_catalog.model_encodes_effort(unencoded, catalog=plan_cat))
        self.assertEqual(
            agy_launch.canonicalize_explicit_model_args("gemini-3.5-flash", "high", catalog=gcp_cat),
            ["--model", "gemini-3.5-flash"],
        )
        fb = agy_catalog.fallback_catalog("plan")
        self.assertEqual((fb.variants[0].slug, fb.variants[0].display_name), ("gemini-4-neon-high", "Gemini Neon (High)"))
        fb_neon = agy_catalog.fallback_catalog("plan", settings_model="Gemini Neon (XHigh)")
        self.assertEqual(fb_neon.variants[0].slug, "gemini-4-neon-xhigh")

    def test_agy_models_equivalent_catalog_and_offline_boundaries(self):
        v161_tsv = "\n".join([
            "gemini-4-neon-xhigh\tGemini Neon (XHigh)",
            "gemini-4-neon-high\tGemini Neon (High)",
            "gemini-4-carbon-high\tGemini Carbon (High)",
            "gemini-4-hydrogen-xhigh\tGemini Hydrogen (XHigh)",
            "gemini-helium-xhigh\tGemini Helium (XHigh)",
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
            "gemini-pro-orchestrator\tOrchestrator (Carbon)",
            "gemini-3.8-flash-high\tGemini 3.8 Flash (High)",
            "gemini-3.5-flash\tGemini 3.5 Flash (High)",
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
        ]) + "\n"
        cat_161 = agy_catalog.build_catalog(agy_catalog.parse_models_output(v161_tsv), route="plan")
        with tempfile.TemporaryDirectory() as empty_dir:
            empty_env = {"AIPANE_STATE_DIR": empty_dir}
            # Equivalent pairs (with catalog and offline).
            for exp, obs, eff_e, eff_o in (
                ("Gemini 4 Neon (XHigh)", "Gemini Neon (XHigh)", "xhigh", "xhigh"),
                ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)", "xhigh", "xhigh"),
                ("Gemini 4 Carbon (High)", "Gemini Carbon (High)", "high", "high"),
                ("Gemini 4 Hydrogen (XHigh)", "Gemini Hydrogen (XHigh)", "xhigh", "xhigh"),
                ("Gemini 4 Argon (High)", "Gemini Argon (High)", "high", "high"),
                ("Gemini 4 Carbon", "Gemini Carbon (High)", "high", "high"),
                ("Gemini Neon (XHigh)", "Gemini Neon (XHigh)", "", "xhigh"),
                ("Orchestrator (Neon)", "Orchestrator (Neon)", "", "high"),
                ("my-custom-model", "my-custom-model", "", ""),
                ("my-custom-model", "my-custom-model", "", "high"),
            ):
                with self.subTest(eq=(exp, obs, eff_e, eff_o)):
                    self.assertTrue(agy_catalog.agy_models_equivalent(
                        exp, obs, expected_effort=eff_e, observed_effort=eff_o, catalog=cat_161,
                    ))
                    self.assertTrue(agy_catalog.agy_models_equivalent(
                        exp, obs, expected_effort=eff_e, observed_effort=eff_o, environment=empty_env,
                    ))
            self.assertTrue(agy_catalog.agy_models_equivalent(
                "gemini-pro-orchestrator", "Orchestrator (Carbon)", catalog=cat_161,
            ))
            self.assertTrue(agy_catalog.agy_models_equivalent(
                "gemini-pro-orchestrator-neon", "Orchestrator (Neon)",
                expected_effort="", observed_effort="high", catalog=cat_161,
            ))
            # Non-equivalent pairs MUST fail closed both with catalog and offline.
            for exp, obs, eff_e, eff_o in (
                ("Gemini 4 Neon (XHigh)", "Gemini Helium (XHigh)", "xhigh", "xhigh"),
                ("Gemini 4 Neon (XHigh)", "Gemini Neon (High)", "xhigh", "high"),
                ("Gemini 4 Neon (High)", "Gemini Neon (High)", "xhigh", "high"),
                ("Gemini 4 Neon (High)", "Gemini 4 Neon (High)", "xhigh", "high"),
                ("Gemini Neon", "Gemini Neon", "xhigh", "high"),
                ("Gemini Neon", "Gemini Neon", "xhigh", ""),
                ("Gemini Neon (XHigh)", "Gemini Neon (XHigh)", "", "high"),
                ("Gemini 4 Neon", "Gemini Neon (XHigh)", "", "xhigh"),
                ("Orchestrator (Neon)", "Orchestrator (Carbon)", "", ""),
                ("Orchestrator (Neon)", "Orchestrator (Neon)", "high", "low"),
                ("Orchestrator (Neon)", "Orchestrator (Neon)", "high", ""),
                ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)", "high", "low"),
                ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)", "high", ""),
                ("Orchestrator", "Orchestrator (Carbon)", "", ""),
                ("Gemini 3.8 Flash (High)", "Gemini 3.5 Flash (High)", "high", "high"),
                ("Gemini 3.8 Flash (High)", "Gemini 3.7 Flash (High)", "high", "high"),
                ("Claude Opus 5.5 (High)", "Claude Opus 4.5 (High)", "high", "high"),
                ("my-custom-model", "my-custom-model", "high", "low"),
                ("my-custom-model", "my-custom-model", "high", ""),
                ("my-custom-model", "Gemini Neon (XHigh)", "", "xhigh"),
            ):
                with self.subTest(neq=(exp, obs, eff_e, eff_o)):
                    self.assertFalse(agy_catalog.agy_models_equivalent(
                        exp, obs, expected_effort=eff_e, observed_effort=eff_o, catalog=cat_161,
                    ))
                    self.assertFalse(agy_catalog.agy_models_equivalent(
                        exp, obs, expected_effort=eff_e, observed_effort=eff_o, environment=empty_env,
                    ))
            # Fixed-effort unsuffixed catalog variant must reject conflicting observed effort.
            self.assertFalse(agy_catalog.agy_models_equivalent(
                "gemini-3.5-flash", "gemini-3.5-flash",
                expected_effort="", observed_effort="low", catalog=cat_161,
            ))

    def test_load_cached_catalog_memoized_invalidates_on_inode_change_with_same_mtime_and_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AIPANE_STATE_DIR": tmp}
            path = agy_catalog.catalog_cache_path("plan", env)
            cat_a = agy_catalog.build_catalog([("gemini-4-neon-high", "Gemini Neon (High)")], route="plan", fetched_at=100.0)
            cat_b = agy_catalog.build_catalog([("gemini-4-aqua-high", "Gemini Aqua (High)")], route="plan", fetched_at=100.0)
            agy_catalog.save_cached_catalog(cat_a, environment=env)
            stat_a = path.stat()
            first = agy_catalog.load_cached_catalog_memoized("plan", environment=env)
            self.assertEqual(first.variants[0].slug, "gemini-4-neon-high")
            # Atomically replace with equal byte length and identical mtime_ns (new inode).
            agy_catalog.save_cached_catalog(cat_b, environment=env)
            os.utime(path, ns=(stat_a.st_atime_ns, stat_a.st_mtime_ns))
            stat_b = path.stat()
            self.assertEqual((stat_b.st_mtime_ns, stat_b.st_size), (stat_a.st_mtime_ns, stat_a.st_size))
            self.assertNotEqual(stat_b.st_ino, stat_a.st_ino)
            second = agy_catalog.load_cached_catalog_memoized("plan", environment=env)
            self.assertEqual(second.variants[0].slug, "gemini-4-aqua-high")


class AgyLauncherEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.state = self.home / "state"
        self.cli_home = self.home / ".gemini/antigravity-cli"
        self.cli_home.mkdir(parents=True)
        (self.cli_home / "settings.json").write_text(
            json.dumps({"model": "Gemini 4 Neon (XHigh)"}), encoding="utf-8"
        )
        self.plan_models = self.home / "plan-models.tsv"
        self.plan_models.write_text(PLAN_MODELS_TSV, encoding="utf-8")
        self.gcp_models = self.home / "gcp-models.tsv"
        self.gcp_models.write_text(GCP_MODELS_TSV, encoding="utf-8")
        self.models_log = self.home / "models-calls.log"
        self.fake_agy = self.home / ".local/bin/agy"
        self.fake_agy.parent.mkdir(parents=True)
        self.fake_agy.write_text(FAKE_AGY, encoding="utf-8")
        self.fake_agy.chmod(0o755)
        self.launch_config = self.home / ".config/aipane/agy-launch.json"
        self.launch_config.parent.mkdir(parents=True)
        self.launch_config.write_text(
            json.dumps({
                "version": 1,
                "routes": {
                    "gcp": {
                        "label": "GCP 按量",
                        "project": "demo-gcp-proj",
                        "location": "global",
                        "credentials": str(self.home / "adc.json"),
                        "https_proxy": "http://127.0.0.1:7897",
                    }
                },
            }),
            encoding="utf-8",
        )
        # Pre-seed fresh catalogs so interactive tests run fast and deterministically.
        env = self.env()
        sig = agy_catalog.binary_signature(self.fake_agy)
        agy_catalog.save_cached_catalog(
            agy_catalog.build_catalog(
                agy_catalog.parse_models_output(PLAN_MODELS_TSV),
                route="plan", fetched_at=time.time(), binary_sig=sig, source="cache",
            ),
            environment=env,
        )
        agy_catalog.save_cached_catalog(
            agy_catalog.build_catalog(
                agy_catalog.parse_models_output(GCP_MODELS_TSV),
                route="gcp", fetched_at=time.time(), binary_sig=sig, source="cache",
            ),
            environment=env,
        )

    def env(self, **extra) -> dict[str, str]:
        base = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "LANG": "en_US.UTF-8",
            "TERM": "xterm-256color",
            "AIPANE_STATE_DIR": str(self.state),
            "AIPANE_AGY_BIN": str(self.fake_agy),
            "AIPANE_AGY_LAUNCH_CONFIG": str(self.launch_config),
            "AGY_APPEARANCE_OVERRIDE": "dark",
            "FAKE_AGY_PLAN_MODELS": str(self.plan_models),
            "FAKE_AGY_GCP_MODELS": str(self.gcp_models),
            "FAKE_AGY_MODELS_LOG": str(self.models_log),
        }
        base.update(extra)
        return base

    def run_direct(self, args: list[str], *, cwd: Path | None = None, **extra_env):
        result = subprocess.run(
            [sys.executable, str(LAUNCHER), *args],
            cwd=cwd or self.home,
            env=self.env(**extra_env),
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("NATIVE=", result.stdout)
        return json.loads(result.stdout.split("NATIVE=", 1)[1].splitlines()[0])

    def spawn_pty(self, args: list[str], *, columns=100, lines=28, cwd: Path | None = None,
                  command: list[str] | None = None, **extra_env):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
        proc = subprocess.Popen(
            [*(command or [sys.executable, str(LAUNCHER)]), *args],
            stdin=slave, stdout=slave, stderr=slave,
            cwd=cwd or self.home,
            env=self.env(**extra_env),
            start_new_session=True,
        )
        def cleanup():
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3)
            os.close(master)
            os.close(slave)
        self.addCleanup(cleanup)
        return proc, master

    def read_until(
        self,
        proc,
        master,
        marker: bytes,
        *more_markers: bytes,
        timeout: float = 6.0,
    ) -> bytes:
        markers = (marker, *more_markers)
        buf = b""
        tail = b""
        deadline = time.monotonic() + timeout

        def missing_markers() -> list[bytes]:
            missing = [m for m in markers if m not in buf]
            if b"NATIVE=" in markers and b"NATIVE=" not in missing:
                if b"\n" not in buf.partition(b"NATIVE=")[2]:
                    missing.append(b"NATIVE=\\n")
            return missing

        while True:
            missing = missing_markers()
            if not missing:
                return buf
            if time.monotonic() >= deadline:
                self.fail(f"timed out waiting for {missing!r}; tail={buf[-600:]!r}")
            if select.select([master], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                pend = tail + chunk
                for _ in range(pend.count(b"\x1b[6n")):
                    os.write(master, b"\x1b[1;1R")
                tail = pend[-3:]
                buf += chunk
            elif proc.poll() is not None:
                break
        missing = missing_markers()
        if missing:
            self.fail(
                f"process exited before showing {missing!r} (rc={proc.poll()}); "
                f"tail={buf[-600:]!r}"
            )
        return buf

    def native_from_pty(self, output: bytes) -> dict:
        self.assertIn(b"NATIVE=", output, output.decode(errors="ignore"))
        return json.loads(output.split(b"NATIVE=", 1)[1].splitlines()[0].decode())

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_resize_keeps_quota_query_without_fetching_the_catalog(self):
        quota = agy_catalog.normalize_quota_payload({"quota": {
            "gemini-5h": {"remaining_fraction": .86, "reset_in_seconds": 3600},
        }}, now=time.time())
        agy_catalog.atomic_write_json(agy_catalog.quota_snapshot_path(self.env()), quota)
        proc, master = self.spawn_pty([], columns=158, AIPANE_PICKER_NO_SOCKET="1")
        self.read_until(proc, master, "配额余量".encode())
        os.write(master, b"86% carbon")
        self.read_until(proc, master, b"gemini-4-carbon-medium")

        agy_catalog.catalog_cache_path("plan", self.env()).unlink()
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 52, 0, 0))
        os.killpg(proc.pid, signal.SIGWINCH)
        self.read_until(proc, master, "Esc 清空 · Enter".encode())
        os.write(master, b"\r")
        native = self.native_from_pty(self.read_until(proc, master, b"NATIVE="))
        self.assertEqual(native["route"], "plan")
        self.assertIn("gemini-4-carbon-medium", native["args"])
        self.assertFalse(self.models_log.exists())

    def test_subcommand_passthrough_and_explicit_model_skip_picker(self):
        # Subcommand `models` passes straight through to native agy without picker.
        res = subprocess.run(
            [sys.executable, str(LAUNCHER), "models"],
            env=self.env(), capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("gemini-4-neon-xhigh", res.stdout)

        # Explicit --model skips picker, merges user --settings with theme, inherits skills.
        project = self.home / "work/sub"
        (self.home / ".agents/skills").mkdir(parents=True)
        (self.home / "work/.agents/skills").mkdir(parents=True)
        project.mkdir(parents=True)
        native = self.run_direct(
            ["--model", "Gemini 4 Neon (XHigh)", "--effort", "xhigh", "--settings", '{"verbosity":"low"}'],
            cwd=project,
        )
        self.assertEqual(native["settings"], {"colorScheme": "solarized dark", "verbosity": "low"})
        self.assertNotIn("--effort", native["args"])
        self.assertIn("--add-dir", native["args"])
        self.assertIn(str(self.home / "work"), native["args"])
        self.assertIn(str(self.home), native["args"])
        self.assertFalse(agy_launch.picker_state_path(self.env()).exists())

    def save_session(self, **fields):
        path = agy_sessions.session_path(SID, self.cli_home, self.env())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(version=1, home=str(self.cli_home), session_id=SID,
                                        cwd=str(self.home), **fields)))

    def resume_without_prompt(self, args, **extra_env):
        proc, master = self.spawn_pty(args, TERM="dumb", **extra_env)
        out = self.read_until(proc, master, b"NATIVE=", timeout=3)
        self.assertNotIn("序号或名称".encode(), out)
        self.assertEqual(proc.wait(timeout=3), 0)
        return self.native_from_pty(out)

    def test_ai_resume_selects_only_the_conversation_and_checks_again_after_selection(self):
        self.save_session(model="Claude Opus 5.5 (High)", effort="high", route="plan")
        (self.cli_home / "conversations").mkdir()
        (self.cli_home / "conversations" / f"{SID}.pb").write_bytes(b"trajectory")
        lock = self.cli_home / "presence" / f"{SID}.lock"
        lock.parent.mkdir()
        command = ["zsh", "-fc", 'source "$1"; shift; ai "$@"', "test", str(ROOT / "init.zsh")]
        for occupied in (True, False):
            with self.subTest(occupied=occupied), lock.open("wb") as stream:
                proc, master = self.spawn_pty(["-r", "a"], command=command, TERM="dumb",
                                               AIPANE_AGY_LAUNCH_CMD=shlex.quote(str(LAUNCHER)))
                self.read_until(proc, master, SID.encode(), b"q ")
                if occupied:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                os.write(master, b"1\n")
                if occupied:
                    self.read_until(proc, master, "已打开".encode())
                    self.assertEqual(proc.wait(timeout=3), 1)
                else:
                    out = self.read_until(proc, master, b"NATIVE=")
                    self.assertNotIn("模型家族".encode(), out)
                    self.assertEqual(self.native_from_pty(out)["args"][-4:],
                                     ["--model", "claude-opus-5-5-high", "--conversation", SID])
                    self.assertEqual(proc.wait(timeout=3), 0)

    def test_synthetic_fallback_catalog_is_not_proof_of_model_availability(self):
        self.save_session(model="Gemini 4 Neon (XHigh)", effort="xhigh", route="plan")
        agy_catalog.catalog_cache_path("plan", self.env()).unlink()
        proc, master = self.spawn_pty(["--conversation", SID], TERM="dumb", FAKE_AGY_FAIL_MODELS="1")
        self.read_until(proc, master, b"q ")
        os.write(master, b"q\n")
        self.assertEqual(proc.wait(timeout=3), 130)
        self.assertEqual(self.models_log.read_text().splitlines(), ["plan"])

    def test_manual_resume_reuses_route_and_exact_variant_without_changing_new_session_defaults(self):
        self.save_session(model="Claude Opus 5.5 (Max)", effort="max", route="gcp")
        memory = agy_launch.picker_state_path(self.env())
        memory.write_text('{"version":1,"last_route":"plan"}')
        before = memory.read_bytes()
        native = self.resume_without_prompt(
            ["--conversation", SID, "--mode", "auto", "--settings", '{"verbosity":"low"}'],
            AIPANE_AGY_DEFAULT_MODEL="gemini-4-neon-medium",
        )
        self.assertEqual(native["route"], "gcp")
        self.assertEqual(native["adc"], "true")
        self.assertEqual(native["settings"]["verbosity"], "low")
        self.assertEqual(native["args"][-6:], ["--model", "claude-opus-5-5-max",
                                              "--conversation", SID, "--mode", "auto"])
        self.assertNotIn("--effort", native["args"])
        self.assertEqual(memory.read_bytes(), before)
        self.assertFalse(self.models_log.exists())

    def test_manual_resume_uses_separate_effort_and_respects_explicit_overrides(self):
        self.save_session(model="Gemini 4 Carbon", effort="high", route="plan")
        native = self.resume_without_prompt([f"--resume={SID}"])
        self.assertEqual(native["args"][-3:], ["--model", "gemini-4-carbon-high", f"--resume={SID}"])
        native = self.resume_without_prompt(["-r", SID, "--effort", "low", "--route", "gcp"])
        self.assertEqual(native["route"], "gcp")
        self.assertEqual(native["args"][-4:], ["--model", "gemini-4-carbon-low", "-r", SID])
        native = self.resume_without_prompt(["--conversation", SID, "--model", "claude-opus-5-5-high"])
        self.assertIn("claude-opus-5-5-high", native["args"])
        self.assertNotIn("--effort", native["args"])

    def test_manual_resume_recovers_exact_model_from_transcript_without_picker_memory(self):
        transcript = self.cli_home / "brain" / SID / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "model": "claude-opus-5-5-high"}) + "\n")
        native = self.resume_without_prompt(["--conversation", SID])
        self.assertEqual(native["route"], "plan")
        self.assertIn("claude-opus-5-5-high", native["args"])
        self.assertFalse(agy_launch.picker_state_path(self.env()).exists())

    def test_manual_resume_prompts_when_model_effort_or_route_cannot_be_restored(self):
        for fields in ({}, {"model": "retired-model"}, {"model": "Gemini 4 Carbon", "effort": "max"},
                       {"model": "Gemini 4 Neon (High)", "route": "missing"}):
            with self.subTest(fields=fields):
                self.save_session(**fields)
                proc, master = self.spawn_pty(["--conversation", SID], TERM="dumb")
                self.read_until(proc, master, b"q ")
                os.write(master, b"q\n")
                self.assertEqual(proc.wait(timeout=3), 130)
                self.assertFalse(agy_launch.picker_state_path(self.env()).exists())

    def test_interactive_resume_rechecks_occupancy_after_picker_before_recording_choice(self):
        lock = self.cli_home / "presence" / f"{SID}.lock"
        lock.parent.mkdir()
        proc, master = self.spawn_pty(["--conversation", SID], TERM="dumb")
        self.read_until(proc, master, b"q ")
        with lock.open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            os.write(master, b"\n")
            out = self.read_until(proc, master, "已打开".encode())
            self.assertNotIn(b"NATIVE=", out)
            self.assertEqual(proc.wait(timeout=3), 1)
            self.assertFalse(agy_launch.picker_state_path(self.env()).exists())
            proc, master = self.spawn_pty(["--conversation", SID, "--model", "gemini-4-neon-high"], TERM="dumb")
            out = self.read_until(proc, master, "已打开".encode())
            self.assertNotIn(b"NATIVE=", out)
            self.assertEqual(proc.wait(timeout=3), 1)

    def test_second_resume_during_native_startup_is_blocked_but_process_exit_releases_it(self):
        self.save_session(model="Claude Opus 5.5 (High)", effort="high", route="plan")
        # A real CLI can spend several seconds starting before publishing a presence lock.
        self.fake_agy.write_text(FAKE_AGY + '\nif os.environ.get("PAUSE_STARTUP"): input()\n')
        args = ["--conversation", SID]
        first, first_fd = self.spawn_pty(args, TERM="dumb", PAUSE_STARTUP="1")
        self.read_until(first, first_fd, b"NATIVE=")
        second, second_fd = self.spawn_pty(args, TERM="dumb")
        out = self.read_until(second, second_fd, "正在打开".encode())
        self.assertNotIn(b"NATIVE=", out)
        self.assertEqual(second.wait(timeout=3), 1)
        os.write(first_fd, b"\n")
        self.assertEqual(first.wait(timeout=3), 0)
        native = self.resume_without_prompt(args)
        self.assertIn("claude-opus-5-5-high", native["args"])

    def test_auto_resume_uses_session_or_transcript_and_preserves_gcp_route(self):
        # Write transcript fallback with PLANNER_RESPONSE model.
        transcript = self.cli_home / "brain" / SID / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "model": "claude-opus-5-5-max"}) + "\n",
            encoding="utf-8",
        )
        native = self.run_direct(
            ["--conversation", SID],
            AIPANE_AUTO_RESUME="1",
            AIPANE_AGY_ROUTE="gcp",
        )
        self.assertEqual(native["route"], "gcp")
        self.assertEqual(native["adc"], "true")
        self.assertEqual(native["gcp_project"], "demo-gcp-proj")
        self.assertEqual(native["settings"]["gcp"], {"project": "demo-gcp-proj", "location": "global"})
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "claude-opus-5-5-max")
        self.assertIsNone(native["auto_resume"])

    def test_auto_resume_and_explicit_model_resolve_renamed_gemini4_online_offline_and_custom(self):
        v161_plan = "\n".join([
            "gemini-4-neon-xhigh\tGemini Neon (XHigh)",
            "gemini-4-carbon-high\tGemini Carbon (High)",
            "gemini-helium-xhigh\tGemini Helium (XHigh)",
            "gemini-4-hydrogen-xhigh\tGemini Hydrogen (XHigh)",
            "gemini-pro-orchestrator\tOrchestrator (Carbon)",
        ]) + "\n"
        self.plan_models.write_text(v161_plan, encoding="utf-8")
        # Simulate upgrading the agy binary on disk (invalidating cached binary_signature).
        self.fake_agy.write_text(FAKE_AGY + "# upgraded to 1.6.1\n", encoding="utf-8")
        self.fake_agy.chmod(0o755)

        first = self.run_direct(
            ["--mode", "auto", "--model", "Gemini 4 Neon (XHigh)", "--conversation", SID],
            AIPANE_AUTO_RESUME="1",
            AIPANE_AGY_ROUTE="plan",
        )
        self.assertEqual(first["args"][first["args"].index("--model") + 1], "gemini-4-neon-xhigh")
        self.assertNotIn("--effort", first["args"])
        self.assertEqual(self.models_log.read_text().splitlines(), ["plan"])

        # Second pane immediately reuses the refreshed cache without calling `agy models` again.
        second = self.run_direct(
            ["--mode", "auto", "--model", "Gemini 4 Carbon (High)", "--conversation", SID],
            AIPANE_AUTO_RESUME="1",
            AIPANE_AGY_ROUTE="plan",
        )
        self.assertEqual(second["args"][second["args"].index("--model") + 1], "gemini-4-carbon-high")
        self.assertEqual(self.models_log.read_text().splitlines(), ["plan"])

        # Custom / unrecognized models pass through verbatim.
        custom = self.run_direct(["--model", "gemini-api://example.invalid/models/custom-v1"])
        self.assertEqual(
            custom["args"][custom["args"].index("--model") + 1],
            "gemini-api://example.invalid/models/custom-v1",
        )

        # Offline cold start (no cache + `agy models` fails): narrow Gemini 4 fallback still emits slugs,
        # while custom/non-Gemini-4 models stay untouched.
        agy_catalog.catalog_cache_path("plan", self.env()).unlink()
        offline_neon = self.run_direct(
            ["--model", "Gemini 4 Neon (XHigh)", "--effort", "xhigh", "--conversation", SID],
            AIPANE_AUTO_RESUME="1",
            FAKE_AGY_FAIL_MODELS="1",
        )
        self.assertEqual(offline_neon["args"][offline_neon["args"].index("--model") + 1], "gemini-4-neon-xhigh")
        self.assertNotIn("--effort", offline_neon["args"])
        offline_argon = self.run_direct(
            ["--model", "Gemini 4 Argon (High)"],
            FAKE_AGY_FAIL_MODELS="1",
        )
        self.assertEqual(offline_argon["args"][offline_argon["args"].index("--model") + 1], "gemini-4-argon-high")
        offline_custom = self.run_direct(
            ["--model", "my-custom-model"],
            FAKE_AGY_FAIL_MODELS="1",
        )
        self.assertEqual(offline_custom["args"][offline_custom["args"].index("--model") + 1], "my-custom-model")

    def test_fetch_live_catalog_double_checked_lock_avoids_thundering_herd(self):
        import threading

        slow_agy = self.home / ".local/bin/agy-slow"
        slow_agy.write_text(
            "#!/usr/bin/env python3\nimport os, sys, time\nfrom pathlib import Path\n"
            "with open(os.environ['FAKE_AGY_MODELS_LOG'], 'a', encoding='utf-8') as fh:\n"
            "    fh.write('hit\\n')\n"
            "time.sleep(0.2)\n"
            "sys.stdout.write(Path(os.environ['FAKE_AGY_PLAN_MODELS']).read_text(encoding='utf-8'))\n",
            encoding="utf-8",
        )
        slow_agy.chmod(0o755)
        env = self.env(AIPANE_AGY_BIN=str(slow_agy))
        agy_catalog.catalog_cache_path("plan", env).unlink(missing_ok=True)
        results: list[agy_catalog.Catalog] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(4)

        def worker():
            try:
                barrier.wait(timeout=3)
                results.append(agy_catalog.fetch_live_catalog(
                    slow_agy,
                    route="plan",
                    env=env,
                    environment_for_cache=env,
                    persist=True,
                    reuse_fresh_cache=True,
                ))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertEqual(self.models_log.read_text().splitlines(), ["hit"])

    def test_manual_resume_reuses_pre_161_saved_model_against_161_catalog(self):
        v161_plan = "\n".join([
            "gemini-4-neon-xhigh\tGemini Neon (XHigh)",
            "gemini-helium-xhigh\tGemini Helium (XHigh)",
        ]) + "\n"
        env = self.env()
        sig = agy_catalog.binary_signature(self.fake_agy)
        agy_catalog.save_cached_catalog(
            agy_catalog.build_catalog(
                agy_catalog.parse_models_output(v161_plan),
                route="plan",
                fetched_at=time.time(),
                binary_sig=sig,
                source="cache",
            ),
            environment=env,
        )
        self.save_session(model="Gemini 4 Neon (XHigh)", effort="xhigh", route="plan")
        native = self.resume_without_prompt(["--conversation", SID])
        self.assertEqual(native["args"][-4:], ["--model", "gemini-4-neon-xhigh", "--conversation", SID])
        self.assertNotIn("--effort", native["args"])

    def test_three_way_reconciliation_respects_native_slash_model_change_only(self):
        # Step 1: user picks Carbon Medium in text fallback -> saved with last_seen_settings_model = Neon XHigh.
        proc, master = self.spawn_pty([], TERM="dumb")
        self.read_until(proc, master, b"q ")
        os.write(master, b"carbon med\n")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-carbon-medium")

        # Step 2: settings.json is rewritten (trustedWorkspaces changed), model unchanged -> keeps Carbon Medium!
        (self.cli_home / "settings.json").write_text(
            json.dumps({"model": "Gemini 4 Neon (XHigh)", "trustedWorkspaces": ["/tmp/x"]}),
            encoding="utf-8",
        )
        proc, master = self.spawn_pty([], TERM="dumb")
        self.read_until(proc, master, b"q ")
        os.write(master, b"\n")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-carbon-medium")

        # Step 3: user changes default via in-session /model -> settings.json#model becomes Argon High -> picker follows!
        (self.cli_home / "settings.json").write_text(
            json.dumps({"model": "Gemini 4 Argon (High)"}),
            encoding="utf-8",
        )
        proc, master = self.spawn_pty([], TERM="dumb")
        self.read_until(proc, master, b"q ")
        os.write(master, b"\n")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-argon-high")

    def test_offline_cold_start_falls_back_gracefully(self):
        # Remove cache and make `agy models` fail.
        agy_catalog.catalog_cache_path("plan", self.env()).unlink()
        proc, master = self.spawn_pty([], TERM="dumb", FAKE_AGY_FAIL_MODELS="1")
        self.read_until(proc, master, b"q ")
        os.write(master, b"\n")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-neon-xhigh")

    def test_text_fallback_refresh_resolves_newly_added_model(self):
        # Seed cached catalog with only Claude Opus 5.5 (High); live PLAN_MODELS_TSV adds Neon (Low).
        env = self.env()
        sig = agy_catalog.binary_signature(self.fake_agy)
        agy_catalog.save_cached_catalog(
            agy_catalog.build_catalog(
                [("claude-opus-5-5-high", "Claude Opus 5.5 (High)")],
                route="plan",
                fetched_at=time.time(),
                binary_sig=sig,
                source="cache",
            ),
            environment=env,
        )
        proc, master = self.spawn_pty([], TERM="dumb")
        self.read_until(proc, master, b"q ")
        os.write(master, b"r\n")
        refreshed = self.read_until(proc, master, b"q ")
        self.assertIn(b"Gemini 4 Neon", refreshed)
        os.write(master, b"neon low\n")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-neon-low")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_g_preserves_narrow_subtitle_and_fits_44x12(self):
        proc, master = self.spawn_pty([], columns=44, lines=12)
        initial = self.read_until(proc, master, "Esc 取消".encode())
        self.assertIn("输入筛选，加档位自动展开".encode(), initial)
        self.assertNotIn("多词按模型筛选".encode(), initial)
        self.assertIn("标记".encode(), initial)
        self.assertIn("默认".encode(), initial)
        # Switch route on narrow pane: must preserve narrow subtitle (never overwrite with wide).
        os.write(master, b"\x07")
        switched = self.read_until(proc, master, "GCP 按量".encode())
        self.assertNotIn("多词按模型筛选".encode(), switched)
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["route"], "gcp")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_family_view_step_effort_and_clear_inherited_adc_on_plan(self):
        # Pollute parent env with AGY_ADC_AUTH=true to verify plan route scrubs it cleanly.
        proc, master = self.spawn_pty([], AGY_ADC_AUTH="true")
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Neon starts at max boundary (xhigh): pressing Right clamps with zero reload/wrap.
        os.write(master, b"\x1b[C")
        time.sleep(0.15)
        # Step left three times: xhigh -> high -> medium -> low.
        os.write(master, b"\x1b[D")
        self.read_until(proc, master, b"gemini-4-neon-high")
        os.write(master, b"\x1b[D")
        self.read_until(proc, master, b"gemini-4-neon-medium")
        os.write(master, b"\x1b[D")
        self.read_until(proc, master, b"gemini-4-neon-low")
        # Pressing Left again clamps at low (never wraps to xhigh), then Right -> medium.
        os.write(master, b"\x1b[D")
        time.sleep(0.15)
        os.write(master, b"\x1b[C")
        self.read_until(proc, master, b"gemini-4-neon-medium")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        native = self.native_from_pty(out)
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "gemini-4-neon-medium")
        self.assertEqual(native["route"], "plan")
        self.assertIsNone(native["adc"])
        self.assertEqual(native["settings"]["colorScheme"], "solarized dark")
        # Zero live `agy models` calls because cache was warm.
        self.assertFalse(self.models_log.exists())

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_auto_expands_on_effort_query_and_collapses_on_esc(self):
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Type "opus low" -> auto expands to flat variants and matches Claude Opus 5.5 (Low).
        os.write(master, b"opus low")
        self.read_until(proc, master, "全部变体".encode(), b"claude-opus-5-5-low")
        # Esc clears query and collapses back to family view.
        os.write(master, b"\x1b")
        self.read_until(proc, master, "模型家族".encode(), b"9/9")
        # Type "neon xh" -> auto expands and immediately launches gemini-4-neon-xhigh on Enter.
        os.write(master, b"neon xh")
        self.read_until(proc, master, "全部变体".encode(), b"gemini-4-neon-xhigh")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        native = self.native_from_pty(out)
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "gemini-4-neon-xhigh")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_multiword_family_stays_in_family_view_and_arrows_step_during_query(self):
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Multi-word family name "claude opus" must stay in family view, and → steps effort!
        os.write(master, b"claude opus")
        self.read_until(proc, master, b"claude-opus-5-5-low")
        os.write(master, b"\x1b[C")
        screen = self.read_until(proc, master, b"claude-opus-5-5-medium")
        self.assertNotIn("全部变体".encode(), screen)
        # Clear query and verify "gemini 3.8 flash" also stays in family view with ← stepping.
        os.write(master, b"\x1b")
        self.read_until(proc, master, b"9/9")
        os.write(master, b"gemini 3.8 flash")
        self.read_until(proc, master, b"gemini-3.8-flash-high")
        os.write(master, b"\x1b[D")
        self.read_until(proc, master, b"gemini-3.8-flash-medium")
        # Clear query and type non-effort variant query "orchestrator carbon" -> auto-expands!
        os.write(master, b"\x1b")
        self.read_until(proc, master, b"9/9")
        os.write(master, b"orchestrator carbon")
        self.read_until(proc, master, "全部变体".encode(), b"1/27")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-pro-orchestrator")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_hidden_slug_search_in_wide_and_narrow_views(self):
        # Wide terminal: hidden slug search matches exact family.
        proc, master = self.spawn_pty([], columns=100, lines=28)
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        os.write(master, b"opus-5-5")
        self.read_until(proc, master, b"claude-opus-5-5-low")
        os.write(master, b"\x1b")
        self.read_until(proc, master, b"9/9")
        os.write(master, b"gemini-4-argon-high")
        self.read_until(proc, master, b"gemini-4-argon-medium")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-argon-medium")

        # Narrow terminal (<78 cols): hidden slug search still works cleanly.
        proc2, master2 = self.spawn_pty([], columns=56, lines=20)
        self.read_until(proc2, master2, b"gemini-4-argon-medium")
        os.write(master2, b"gemini-pro-orchestrator")
        self.read_until(proc2, master2, b"gemini-pro-orchestrator-neon")
        os.write(master2, b"\r")
        out2 = self.read_until(proc2, master2, b"NATIVE=")
        self.assertEqual(proc2.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out2)["args"][-1], "gemini-pro-orchestrator-neon")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_layered_esc_and_ctrl_t_preserves_focus_with_query(self):
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Filter to "gemini" (5 matches), move to row 2 (Gemini 4 Carbon, default medium),
        # and press Ctrl+T -> flat view keeps focus pinned on Carbon (Medium)!
        os.write(master, b"gemini")
        self.read_until(proc, master, b"6/9")
        os.write(master, b"\x1b[B")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        os.write(master, b"\x14")  # Ctrl+T
        flat_screen = self.read_until(
            proc, master, "全部变体".encode(), b"gemini-4-carbon-medium"
        )
        self.assertNotIn("←/→ 调档".encode(), flat_screen)
        # Esc #1 clears query while staying in manual flat view.
        os.write(master, b"\x1b")
        flat_empty = self.read_until(proc, master, b"27/27")
        self.assertIn("Esc 返回".encode(), flat_empty)
        # Esc #2 collapses manual flat view back to family view instead of aborting.
        os.write(master, b"\x1b")
        self.read_until(proc, master, "模型家族".encode(), b"9/9")
        # Esc #3 aborts cleanly with exit 130 and no leading blank newline.
        os.write(master, b"\x1b")
        tail = self.read_until(proc, master, "已取消启动。".encode())
        self.assertEqual(proc.wait(timeout=4), 130)
        self.assertNotIn(b"\n\xe5\xb7\xb2\xe5\x8f\x96\xe6\xb6\x88\xe5\x90\xaf\xe5\x8a\xa8\xe3\x80\x82", tail[-40:])

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_t_exit_auto_flat_does_not_snap_back_on_backspace(self):
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Type "gemini 4 low neon" -> auto-expands to flat view on Gemini 4 Neon (Low) (1/27).
        os.write(master, b"gemini 4 low neon")
        self.read_until(proc, master, "全部变体".encode(), b"1/27")
        # Ctrl+T returns to family view (adopting Neon's highlighted Low effort) while query remains active.
        os.write(master, b"\x14")
        self.read_until(proc, master, "模型家族".encode(), b"gemini-4-neon-low")
        # Backspace 5 times -> "gemini 4 low" (still contains effort token "low"!):
        # must stay in family view instead of snapping back into flat view.
        os.write(master, b"\x7f\x7f\x7f\x7f\x7f")
        time.sleep(0.2)
        # Step right with → (only works in family view!): low -> medium.
        os.write(master, b"\x1b[C")
        stayed_family = self.read_until(proc, master, b"gemini-4-neon-medium")
        self.assertNotIn("全部变体".encode(), stayed_family)
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-neon-medium")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_g_triggers_background_refresh_on_stale_gcp_cache(self):
        # Backdate GCP cache beyond TTL so Ctrl+G switches immediately AND kicks off background refresh.
        env = self.env()
        sig = agy_catalog.binary_signature(self.fake_agy)
        stale_at = time.time() - 7200.0
        agy_catalog.save_cached_catalog(
            agy_catalog.build_catalog(
                agy_catalog.parse_models_output(GCP_MODELS_TSV),
                route="gcp",
                fetched_at=stale_at,
                binary_sig=sig,
                source="cache",
            ),
            environment=env,
        )
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        os.write(master, b"\x07")
        self.read_until(proc, master, "GCP 按量".encode())
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["route"], "gcp")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            refreshed = agy_catalog.load_cached_catalog("gcp", environment=env)
            if refreshed and refreshed.fetched_at > stale_at:
                break
            time.sleep(0.05)
        else:
            self.fail("stale GCP route switch did not save a refreshed catalog")
        self.assertIn("true", self.models_log.read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_effort_lock_propagates_across_ctrl_g_and_ctrl_r_stays_quiet_on_error(self):
        proc, master = self.spawn_pty(["--effort", "low"], FAKE_AGY_FAIL_MODELS="1")
        initial = self.read_until(proc, master, b"gemini-4-neon-low")
        self.assertIn("预置档位 low".encode(), initial)
        # Ctrl+R fails against FAKE_AGY_FAIL_MODELS=1: must stay quiet (no raw stderr leak!)
        # and show offline cache status in preview.
        os.write(master, b"\x12")
        refreshed = self.read_until(proc, master, "离线缓存".encode())
        self.assertNotIn(b"aipane-agy-launch:", refreshed)
        # Ctrl+G switches to GCP and propagates --effort low to GCP families too!
        os.write(master, b"\x07")
        gcp_screen = self.read_until(proc, master, b"gemini-4-carbon-low")
        self.assertIn("GCP 按量".encode(), gcp_screen)
        self.assertNotIn(b"aipane-agy-launch:", gcp_screen)
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        native = self.native_from_pty(out)
        self.assertEqual(native["route"], "gcp")
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "gemini-4-carbon-low")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_g_switches_to_gcp_and_launches_max_variant(self):
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Ctrl+G switches to GCP route.
        os.write(master, b"\x07")
        self.read_until(proc, master, "GCP 按量".encode())
        os.write(master, b"opus max")
        self.read_until(proc, master, b"claude-opus-5-5-max")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        native = self.native_from_pty(out)
        self.assertEqual(native["route"], "gcp")
        self.assertEqual(native["adc"], "true")
        self.assertEqual(native["gcp_project"], "demo-gcp-proj")
        self.assertEqual(native["settings"]["colorScheme"], "solarized dark")
        self.assertEqual(native["settings"]["gcp"], {"project": "demo-gcp-proj", "location": "global"})
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "claude-opus-5-5-max")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_r_refreshes_catalog_and_surfaces_new_model(self):
        # Add a brand new model to the upstream TSV after cache was seeded.
        self.plan_models.write_text(
            PLAN_MODELS_TSV + "gemini-5-nova-xhigh\tGemini 5 Nova (XHigh)\n",
            encoding="utf-8",
        )
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        os.write(master, b"\x12")  # Ctrl+R
        self.read_until(proc, master, b"Gemini 5 Nova")
        os.write(master, b"nova")
        self.read_until(proc, master, b"gemini-5-nova-xhigh")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-5-nova-xhigh")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_t_toggles_flat_and_option_dot_steps_during_query(self):
        proc, master = self.spawn_pty([])
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        # Type single-word query "carbon" (stays in family view, default Carbon Medium).
        os.write(master, b"carbon")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        # Option+. (\x1b.) steps Carbon effort from medium -> high without leaving query!
        os.write(master, b"\x1b.")
        self.read_until(proc, master, b"gemini-4-carbon-high")
        # Clear query, verify Carbon retains High, then Ctrl+T switches to flat view pinned on Carbon High.
        os.write(master, b"\x1b")
        self.read_until(proc, master, b"9/9")
        os.write(master, b"\x1b[B")  # move from Neon (row 1) to Carbon (row 2)
        self.read_until(proc, master, b"gemini-4-carbon-high")
        os.write(master, b"\x14")  # Ctrl+T -> flat view pinned on Carbon (High)
        self.read_until(proc, master, b"27/27", b"gemini-4-carbon-high")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-carbon-high")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_ctrl_hjkl_unified_navigation_and_backspace_editing(self):
        proc, master = self.spawn_pty([])
        initial = self.read_until(proc, master, b"gemini-4-neon-xhigh")
        self.assertNotIn("Opt+h/l".encode(), initial)
        self.assertIn("←/→ 调档".encode(), initial)
        # Ctrl+J moves down from Neon (row 1) to Carbon (row 2, default medium).
        os.write(master, b"\x0a")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        # Empty query: Ctrl+L steps up (medium -> high), Ctrl+H steps down (-> medium), Ctrl+L -> high.
        os.write(master, b"\x0c")
        self.read_until(proc, master, b"gemini-4-carbon-high")
        os.write(master, b"\x08")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        os.write(master, b"\x0c")
        self.read_until(proc, master, b"gemini-4-carbon-high")
        # Active query: physical Delete/Backspace (\x7f) deletes typo 'z', while ←/→ and Ctrl+H/L step effort!
        os.write(master, b"carboz")
        self.read_until(proc, master, b"0/9")
        os.write(master, b"\x7f")
        active_screen = self.read_until(proc, master, b"gemini-4-carbon-high")
        self.assertNotIn("Opt+h/l".encode(), active_screen)
        self.assertIn("←/→ 调档".encode(), active_screen)
        # Active query: ← steps down (high -> medium) and → steps back up (-> high) without erasing query.
        os.write(master, b"\x1b[D")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        os.write(master, b"\x1b[C")
        self.read_until(proc, master, b"gemini-4-carbon-high")
        # Active query: Ctrl+H / Ctrl+L also step cleanly.
        os.write(master, b"\x08")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        os.write(master, b"\x0c")
        self.read_until(proc, master, b"gemini-4-carbon-high")
        # Silent Option+h/l aliases step cleanly and clamp at boundaries (never wrap).
        os.write(master, b"\x1bh")
        self.read_until(proc, master, b"gemini-4-carbon-medium")
        os.write(master, b"\x1bl")
        self.read_until(proc, master, b"gemini-4-carbon-high")
        os.write(master, b"\x1bl")  # clamped at high
        time.sleep(0.15)
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-carbon-high")

    @unittest.skipUnless(shutil.which("fzf"), "fzf is not installed")
    def test_pty_subprocess_fallback_when_socket_disabled(self):
        proc, master = self.spawn_pty([], AIPANE_PICKER_NO_SOCKET="1")
        self.read_until(proc, master, b"gemini-4-neon-xhigh")
        os.write(master, b"neon")
        self.read_until(proc, master, b"2/9")
        os.write(master, b"\x08")
        self.read_until(proc, master, b"gemini-4-neon-high")
        os.write(master, b"\r")
        out = self.read_until(proc, master, b"NATIVE=")
        self.assertEqual(proc.wait(timeout=4), 0)
        self.assertEqual(self.native_from_pty(out)["args"][-1], "gemini-4-neon-high")

    def _seed_shadowed_session(self, sid: str = SID) -> tuple[Path, Path]:
        import sqlite3
        from contextlib import closing
        conv = self.cli_home / "conversations"
        conv.mkdir(parents=True, exist_ok=True)
        db = conv / f"{sid}.db"
        pb = conv / f"{sid}.pb"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE steps(idx INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE trajectory_meta(cascade_id TEXT)")
            conn.execute("INSERT INTO trajectory_meta VALUES(?)", (sid,))
            conn.commit()
        pb.write_bytes(b"real-proto-history" * 10)
        return db, pb

    def test_launch_quarantines_shadowed_db_on_resume_and_continue(self):
        for flag_args in (
            ["--conversation", SID],
            ["-r", SID],
            [f"--resume={SID}"],
        ):
            with self.subTest(flag_args=flag_args):
                db, pb = self._seed_shadowed_session(SID)
                result = subprocess.run(
                    [sys.executable, str(LAUNCHER), "--model", "gemini-4-neon-xhigh", *flag_args],
                    cwd=self.home,
                    env=self.env(),
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("已备份移至", result.stderr)
                self.assertFalse(db.exists())
                self.assertTrue(pb.exists())

        # Also works for -c / --continue via cache/last_conversations.json.
        db, pb = self._seed_shadowed_session(SID)
        last_conv = self.cli_home / "cache/last_conversations.json"
        last_conv.parent.mkdir(parents=True, exist_ok=True)
        last_conv.write_text(json.dumps({str(self.home): SID}), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(LAUNCHER), "--model", "gemini-4-neon-xhigh", "-c"],
            cwd=self.home,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已备份移至", result.stderr)
        self.assertFalse(db.exists())
        self.assertTrue(pb.exists())

    def test_cancelled_interactive_picker_does_not_touch_shadowed_db(self):
        db, pb = self._seed_shadowed_session(SID)
        proc, master = self.spawn_pty(["--conversation", SID], TERM="dumb")
        self.read_until(proc, master, b"q ")
        os.write(master, b"q\n")
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertTrue(db.exists())
        self.assertTrue(pb.exists())

    def test_launch_skips_quarantine_when_native_presence_lock_is_held(self):
        db, pb = self._seed_shadowed_session(SID)
        lock_path = self.cli_home / "presence" / f"{SID}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_bytes(b"")
        with lock_path.open("rb") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                result = subprocess.run(
                    [sys.executable, str(LAUNCHER), "--model", "gemini-4-neon-xhigh", "--conversation", SID],
                    cwd=self.home,
                    env=self.env(),
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("已备份移至", result.stderr)
        self.assertTrue(db.exists())
        self.assertTrue(pb.exists())

    def _run_tmux_session(self):
        tmp = tempfile.TemporaryDirectory(prefix="agy-tmux-", dir="/tmp")
        socket = str(Path(tmp.name) / "tmux.sock")
        server = ["tmux", "-S", socket, "-f", "/dev/null"]
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TMUX", "TMUX_PANE", "COLUMNS", "LINES", "NO_COLOR", "AIPANE_PICKER_NO_SOCKET")
            and not k.startswith("FZF_")
        }

        def tmux(*args: str) -> str:
            return subprocess.check_output([*server, *args], text=True, env=clean_env).rstrip("\n")

        def launch_split(
            session: str,
            *,
            win_cols: int,
            win_lines: int,
            pane_cols: int,
            pane_lines: int,
            args: list[str],
            **extra_env: str,
        ) -> str:
            p0 = tmux(
                "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", session,
                "-x", str(win_cols), "-y", str(win_lines), "sleep", "300",
            )
            tmux("set-option", "-g", "status", "off")
            p1 = tmux(
                "split-window", "-t", p0, "-h", "-l", str(pane_cols),
                "-P", "-F", "#{pane_id}", "sleep", "300",
            )
            p2 = tmux(
                "split-window", "-t", p1, "-v", "-l", str(pane_lines),
                "-P", "-F", "#{pane_id}", "sleep", "300",
            )
            pane_env = self.env(**extra_env)
            env_args = [
                "/usr/bin/env",
                "-u", "COLUMNS", "-u", "LINES", "-u", "NO_COLOR", "-u", "AIPANE_PICKER_NO_SOCKET",
                *(f"{k}={v}" for k, v in pane_env.items()),
                sys.executable, str(LAUNCHER), *args,
            ]
            tmux(
                "respawn-pane", "-k", "-t", p2,
                "/bin/sh", "-c",
                'echo SHELL-BEFORE; "$@"; echo LAUNCH-EXIT-$?; read -r _',
                "agy-tmux", *env_args,
            )
            return p2

        def wait_until(pane: str, predicate, desc: str, *, timeout: float = 6.0, join_lines: bool = False) -> str:
            deadline = time.monotonic() + timeout
            flags = ["-p", "-J", "-t", pane] if join_lines else ["-pt", pane]
            while True:
                screen = tmux("capture-pane", *flags)
                if predicate(screen):
                    return screen
                if time.monotonic() >= deadline:
                    dims = tmux("display-message", "-pt", pane, "#{pane_width}x#{pane_height} alt=#{alternate_on}")
                    self.fail(f"timed out waiting for {desc} ({dims}):\n{screen}")
                time.sleep(0.03)

        def cleanup() -> None:
            subprocess.run([*server, "kill-server"], stderr=subprocess.DEVNULL, env=clean_env)
            tmp.cleanup()

        self.addCleanup(cleanup)
        return tmux, launch_split, wait_until

    def _native_from_tmux(self, screen: str) -> dict:
        idx = screen.rfind("NATIVE=")
        self.assertNotEqual(idx, -1, f"missing NATIVE= in tmux output:\n{screen}")
        line = screen[idx + len("NATIVE="):].splitlines()[0].strip()
        return json.loads(line)

    @unittest.skipUnless(shutil.which("fzf") and shutil.which("tmux"), "fzf and tmux are required")
    def test_tmux_resize_pane_zoom_expands_quota_families_and_preview(self):
        quota = agy_catalog.normalize_quota_payload(
            {
                "quota": {
                    "gemini-5h": {"remaining_fraction": 0.86, "reset_in_seconds": 3600},
                    "gemini-weekly": {"remaining_fraction": 0.72, "reset_in_seconds": 86400},
                    "3p-weekly": {"remaining_fraction": 0.50, "reset_in_seconds": 86400},
                }
            },
            now=time.time(),
        )
        agy_catalog.atomic_write_json(agy_catalog.quota_snapshot_path(self.env()), quota)
        tmux, launch_split, wait_until = self._run_tmux_session()

        pane = launch_split(
            "agy-zoom",
            win_cols=158, win_lines=31,
            pane_cols=52, pane_lines=15,
            args=[],
        )
        small = wait_until(
            pane,
            lambda s: "gemini-4-neon-xhigh" in s and "Esc 取消" in s,
            "initial 52x15 agy picker",
        )
        self.assertNotIn("配额余量", small)
        self.assertNotIn("可选：", small)
        self.assertNotIn("GPT-OSS 120B", small)

        # Zoom 52x15 -> 158x31: wide quota column, all 9 families, and 3rd preview line appear.
        tmux("resize-pane", "-Z", "-t", pane)
        zoomed = wait_until(
            pane,
            lambda s: (
                "配额余量" in s
                and "可选：" in s
                and "GPT-OSS 120B" in s
                and "9/9" in s
                and not any(ch in s for ch in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
            ),
            "zoomed 158x31 agy picker",
        )
        self.assertIn("推理档位 (←/→)", zoomed)
        self.assertIn("86%", zoomed)
        for family in (
            "Gemini 4 Neon",
            "Gemini 4 Carbon",
            "Gemini 4 Argon",
            "Gemini 4 Hydrogen",
            "Orchestrator",
            "Gemini 3.8 Flash",
            "Claude Opus 5.5",
            "Claude Sonnet 5.5",
            "GPT-OSS 120B",
        ):
            self.assertIn(family, zoomed)

        tmux("send-keys", "-t", pane, "Down")
        wait_until(pane, lambda s: "gemini-4-carbon-medium" in s, "Carbon highlight after zoom")
        tmux("send-keys", "-t", pane, "Enter")
        done = wait_until(pane, lambda s: "LAUNCH-EXIT-0" in s, "agy launch exit", join_lines=True)
        native = self._native_from_tmux(done)
        self.assertEqual(native["route"], "plan")
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "gemini-4-carbon-medium")
        self.assertIn("SHELL-BEFORE", done)
        self.assertNotIn("搜索 ›", done)
        self.assertEqual(tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

    @unittest.skipUnless(shutil.which("fzf") and shutil.which("tmux"), "fzf and tmux are required")
    def test_tmux_tiny_pane_text_route_switch_zoom_and_ctrl_t(self):
        tmux, launch_split, wait_until = self._run_tmux_session()

        cases = (
            ("socket", [], {}, "gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
            ("no_socket", [], {"AIPANE_PICKER_NO_SOCKET": "1"}, "gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
            ("effort_lock", ["--effort", "low"], {"AIPANE_PICKER_NO_SOCKET": "1"}, "gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        )
        for name, args, extra_env, expected_slug, expected_gcp_text in cases:
            with self.subTest(case=name):
                agy_launch.picker_state_path(self.env()).unlink(missing_ok=True)
                pane = launch_split(
                    f"agy-{name}",
                    win_cols=158, win_lines=31,
                    pane_cols=39, pane_lines=15,
                    args=args,
                    **extra_env,
                )
                text_plan = wait_until(
                    pane,
                    lambda s: "订阅配额" in s and "q 取消:" in s,
                    f"initial 39x15 text mode ({name})",
                    join_lines=True,
                )
                self.assertNotIn("搜索 ›", text_plan)
                self.assertEqual(tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

                # Switch route to GCP in plain-text mode via `g` + Enter.
                tmux("send-keys", "-t", pane, "g", "Enter")
                text_gcp = wait_until(
                    pane,
                    lambda s: "GCP 按量" in s and expected_gcp_text in s and "q 取消:" in s,
                    f"GCP text menu after g ({name})",
                    join_lines=True,
                )
                self.assertNotIn("搜索 ›", text_gcp)

                # Zoom 39x15 -> 158x31: seamlessly upgrades to fzf on alt screen with GCP route & wide columns.
                tmux("resize-pane", "-Z", "-t", pane)
                fzf_gcp = wait_until(
                    pane,
                    lambda s: (
                        "搜索 ›" in s
                        and "Antigravity · GCP 按量 · 模型家族" in s
                        and "推理档位 (←/→)" in s
                        and expected_slug in s
                        and "可选：" in s
                    ),
                    f"zoomed fzf on GCP route ({name})",
                )
                self.assertEqual(tmux("display-message", "-pt", pane, "#{alternate_on}"), "1")
                self.assertNotIn("订阅配额", fzf_gcp)
                self.assertNotIn("q 取消:", fzf_gcp)

                # Ctrl+T opens flat view showing GCP (not stale Plan) in the flat border label.
                tmux("send-keys", "-t", pane, "C-t")
                flat_gcp = wait_until(
                    pane,
                    lambda s: "Antigravity · GCP 按量 · 全部变体" in s and expected_slug in s,
                    f"GCP flat border label after Ctrl+T ({name})",
                )
                self.assertNotIn("订阅配额", flat_gcp)

                tmux("send-keys", "-t", pane, "Enter")
                done = wait_until(
                    pane,
                    lambda s: "LAUNCH-EXIT-0" in s,
                    f"GCP launch exit ({name})",
                    join_lines=True,
                )
                native = self._native_from_tmux(done)
                self.assertEqual(native["route"], "gcp")
                self.assertEqual(native["adc"], "true")
                self.assertEqual(native["gcp_project"], "demo-gcp-proj")
                self.assertEqual(native["args"][native["args"].index("--model") + 1], expected_slug)
                history = tmux("capture-pane", "-p", "-S", "-", "-t", pane)
                self.assertIn("SHELL-BEFORE", history)
                self.assertEqual(tmux("display-message", "-pt", pane, "#{alternate_on}"), "0")

    @unittest.skipUnless(shutil.which("fzf") and shutil.which("tmux"), "fzf and tmux are required")
    def test_tmux_tiny_pane_route_switch_refreshes_auto_flat_tokens_and_preserves_unsupported_effort_default(self):
        tmux, launch_split, wait_until = self._run_tmux_session()

        # 1. Start from GCP with NO plan cache, press `g` to load Plan, zoom, search `orchestrator carbon`.
        agy_catalog.catalog_cache_path("plan", self.env()).unlink(missing_ok=True)
        pane = launch_split(
            "agy-tokens",
            win_cols=158, win_lines=31,
            pane_cols=39, pane_lines=15,
            args=["--route", "gcp"],
        )
        wait_until(pane, lambda s: "GCP 按量" in s and "q 取消:" in s, "initial GCP text", join_lines=True)
        tmux("send-keys", "-t", pane, "g", "Enter")
        wait_until(pane, lambda s: "订阅配额" in s and "Orchestrator" in s and "q 取消:" in s, "Plan text", join_lines=True)
        tmux("resize-pane", "-Z", "-t", pane)
        wait_until(pane, lambda s: "搜索 ›" in s and "Antigravity · 订阅配额 · 模型家族" in s, "zoomed Plan fzf")
        tmux("send-keys", "-t", pane, "-l", "orchestrator carbon")
        wait_until(
            pane,
            lambda s: (
                "全部变体" in s
                and "Orchestrator (Carbon)" in s
                and "1/27" in s
                and not any(ch in s for ch in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
            ),
            "auto-flat orchestrator carbon after route switch",
        )
        tmux("send-keys", "-t", pane, "Enter")
        done = wait_until(pane, lambda s: "LAUNCH-EXIT-0" in s, "orchestrator carbon launch", join_lines=True)
        native = self._native_from_tmux(done)
        self.assertEqual(native["args"][native["args"].index("--model") + 1], "gemini-pro-orchestrator")

        # 2. Unsupported --effort max from GCP must NOT downgrade Plan's remembered Neon XHigh to High.
        agy_catalog.atomic_write_json(
            agy_launch.picker_state_path(self.env()),
            {
                "version": 1,
                "last_route": "gcp",
                "last_model_by_route": {"plan": "gemini-4-neon-xhigh", "gcp": "gemini-4-carbon-medium"},
                "effort_by_family": {"plan:Gemini 4 Neon": "xhigh"},
                "last_seen_settings_model": "gemini-4-neon-xhigh",
            },
        )
        pane2 = launch_split(
            "agy-lock-keep",
            win_cols=158, win_lines=31,
            pane_cols=39, pane_lines=15,
            args=["--route", "gcp", "--effort", "max"],
        )
        wait_until(pane2, lambda s: "GCP 按量" in s and "q 取消:" in s, "initial GCP max text", join_lines=True)
        tmux("send-keys", "-t", pane2, "g", "Enter")
        wait_until(pane2, lambda s: "订阅配额" in s and "Gemini 4 Neon (XHigh)" in s, "Plan keeps XHigh", join_lines=True)
        tmux("resize-pane", "-Z", "-t", pane2)
        wait_until(pane2, lambda s: "搜索 ›" in s and "gemini-4-neon-xhigh" in s, "zoomed Plan keeps XHigh")
        tmux("send-keys", "-t", pane2, "C-t")
        wait_until(pane2, lambda s: "全部变体" in s and "gemini-4-neon-xhigh" in s, "flat view keeps XHigh default")
        tmux("send-keys", "-t", pane2, "Enter")
        done2 = wait_until(pane2, lambda s: "LAUNCH-EXIT-0" in s, "Plan XHigh launch", join_lines=True)
        native2 = self._native_from_tmux(done2)
        self.assertEqual(native2["args"][native2["args"].index("--model") + 1], "gemini-4-neon-xhigh")


if __name__ == "__main__":
    unittest.main()

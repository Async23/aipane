"""Unit tests for ``skills/aipane-postmortem/scripts/render.py``."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
import zlib

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import render  # noqa: E402
import schema  # noqa: E402

TZ8 = timezone(timedelta(hours=8))


def _iso(base: datetime, offset_s: float) -> str:
    return (base + timedelta(seconds=offset_s)).isoformat()


def _make_minimal_png(width: int, height: int) -> bytes:
    """Create a valid minimal 1-bit grayscale PNG with exact ``(width, height)`` using pure stdlib."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    row_bytes = (width + 7) // 8
    raw = (b"\x00" + b"\x00" * row_bytes) * height
    idat = zlib.compress(raw, level=1)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_compact_run() -> dict:
    base = datetime(2026, 6, 1, 10, 0, 0, tzinfo=TZ8)
    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": "20260601-100000-compact01",
        "generated_at": _iso(base, 400),
        "title": "快速修复 CLI 参数解析回归",
        "task_kind": "bug_investigation",
        "outcome": "completed",
        "root_session": {
            "harness": "codex",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "model": "gpt-5",
            "effort": "high",
            "canonical_key": "codex:gpt-5@high",
            "pane_id": "%10",
            "episode_step_range": [0, 18],
        },
        "repos": [
            {
                "name": "sample-cli",
                "root": "~/code/sample-cli",
                "branch": "main",
                "commits": [
                    {
                        "sha": "a1b2c3d",
                        "ts": _iso(base, 355),
                        "subject": "fix: preserve empty flag values",
                        "files": 2,
                        "insertions": 42,
                        "deletions": 9,
                    }
                ],
                "dirty_files": [],
            }
        ],
        "timing": {
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, 360),
            "wall_s": 360,
            "active_compute_s": 480,
            "parallel_speedup": 1.33,
            "human_wait_s": 10,
            "critical_path": ["sp_c1", "sp_c2", "sp_c3"],
            "stragglers": [],
        },
        "topology": {
            "shape_signature": "prep => build => ship",
            "fanout_width_max": 2,
            "review_fix_cycles": 0,
            "external_panes": 0,
            "swarm_workers": 1,
            "nested_subagents": 0,
            "phases": [
                {
                    "id": "p1",
                    "index": 1,
                    "label": "定位根因",
                    "category": "prep",
                    "topology": "serial",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 110),
                    "duration_s": 110,
                    "span_ids": ["sp_c1"],
                    "rework_from_phase": None,
                },
                {
                    "id": "p2",
                    "index": 2,
                    "label": "修复实现",
                    "category": "build",
                    "topology": "swarm",
                    "started_at": _iso(base, 110),
                    "ended_at": _iso(base, 290),
                    "duration_s": 180,
                    "span_ids": ["sp_c2"],
                    "rework_from_phase": None,
                },
                {
                    "id": "p3",
                    "index": 3,
                    "label": "测试交付",
                    "category": "ship",
                    "topology": "serial",
                    "started_at": _iso(base, 290),
                    "ended_at": _iso(base, 360),
                    "duration_s": 70,
                    "span_ids": ["sp_c3"],
                    "rework_from_phase": None,
                },
            ],
            "edges": [
                {"from_phase": "p1", "to_phase": "p2", "kind": "sequence", "label": ""},
                {"from_phase": "p2", "to_phase": "p3", "kind": "sequence", "label": ""},
            ],
            "crystallization": {
                "reusability_tier": "one_off",
                "hard_constraints": [],
                "soft_guardrails": [],
                "overridden_defaults": [],
                "suggestion": "小型修复无需引入圆桌并行。",
            },
        },
        "actors": [
            {
                "actor_id": "codex:root",
                "lane_key": "codex:root",
                "label": "Coordinator",
                "harness": "codex",
                "model": "gpt-5",
                "effort": "high",
                "canonical_key": "codex:gpt-5@high",
                "session_id": "11111111-1111-4111-8111-111111111111",
                "pane_id": "%10",
                "parent_actor_id": None,
                "provenance": "root",
                "artifacts": [],
            },
            {
                "actor_id": "claude:w1",
                "lane_key": "claude:w1",
                "label": "Implementer",
                "harness": "claude",
                "model": "sonnet-4-5",
                "effort": "med",
                "canonical_key": "claude:sonnet-4-5@med",
                "session_id": "22222222-2222-4222-8222-222222222222",
                "pane_id": "%11",
                "parent_actor_id": "codex:root",
                "provenance": "swarm_member",
                "artifacts": [],
            },
        ],
        "spans": [
            {
                "span_id": "sp_c1",
                "actor_id": "codex:root",
                "phase_id": "p1",
                "role": "coordinator",
                "started_at": _iso(base, 0),
                "ended_at": _iso(base, 110),
                "duration_s": 110,
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {
                    "turns": 4,
                    "tool_calls": 9,
                    "tool_errors": 0,
                    "error_samples": [],
                    "polling_calls": 0,
                    "wait_s": 10,
                    "tokens": {
                        "prompt_total": 24000,
                        "input_uncached": 3000,
                        "cache_read": 21000,
                        "cache_write": 0,
                        "output_total": 800,
                        "reasoning_output": None,
                        "cache_hit_ratio": 0.875,
                        "cache_miss_spikes": [],
                    },
                    "cost": {"usd": None, "provenance": "unavailable"},
                },
                "eval": None,
            },
            {
                "span_id": "sp_c2",
                "actor_id": "claude:w1",
                "phase_id": "p2",
                "role": "implementer",
                "started_at": _iso(base, 110),
                "ended_at": _iso(base, 290),
                "duration_s": 180,
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {
                    "turns": 6,
                    "tool_calls": 14,
                    "tool_errors": 0,
                    "error_samples": [],
                    "polling_calls": 0,
                    "wait_s": None,
                    "tokens": {
                        "prompt_total": 40000,
                        "input_uncached": 4000,
                        "cache_read": 36000,
                        "cache_write": 0,
                        "output_total": 1400,
                        "reasoning_output": None,
                        "cache_hit_ratio": 0.9,
                        "cache_miss_spikes": [],
                    },
                    "cost": {"usd": None, "provenance": "unavailable"},
                },
                "eval": {
                    "contribution_class": "anchor",
                    "verification_rigor": "L3_runtime_probed",
                    "badges": [
                        {"kind": "adopt", "text": "一次通过"},
                        {"kind": "bug", "text": "补齐回归单测"},
                    ],
                    "evidence": [
                        {
                            "summary": "修复空参数分支并补充 4 条单测全绿",
                            "ref": "commit:a1b2c3d",
                        }
                    ],
                },
            },
            {
                "span_id": "sp_c3",
                "actor_id": "codex:root",
                "phase_id": "p3",
                "role": "coordinator",
                "started_at": _iso(base, 290),
                "ended_at": _iso(base, 360),
                "duration_s": 70,
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {
                    "turns": 2,
                    "tool_calls": 4,
                    "tool_errors": 0,
                    "error_samples": [],
                    "polling_calls": 0,
                    "wait_s": None,
                    "tokens": {},
                    "cost": {"usd": None, "provenance": "unavailable"},
                },
                "eval": None,
            },
        ],
        "decisions": [
            {
                "topic": "空标志值解析策略",
                "winning_choice": "保留空字符串而非静默回退默认值",
                "evidence_ref": "commit:a1b2c3d",
            }
        ],
        "friction": [],
        "takeaways": [
            {"label": "核心结论", "text": "6 分钟完成根因定位、修复与回归验证，零返工。"}
        ],
        "candidates": [],
        "coverage_gaps": [],
    }


def _make_standard_11lane_run() -> dict:
    """Synthetic 11-lane Standard run with fanout, swarm lane reuse, review, and rework."""
    base = datetime(2026, 6, 2, 10, 0, 0, tzinfo=TZ8)
    phases = [
        ("p1", 1, "摸底建组", "prep", "serial", 0, 364, None),
        ("p2", 2, "六方圆桌", "think", "fanout", 364, 1322, None),
        ("p3", 3, "收敛共识", "prep", "serial", 1322, 1421, None),
        ("p4", 4, "Swarm 实现", "build", "swarm", 1421, 2191, None),
        ("p5", 5, "独立审查", "review", "review", 2191, 3102, None),
        ("p6", 6, "定向修 P2", "build", "rework", 3102, 3431, "p5"),
        ("p7", 7, "提交发布", "ship", "serial", 3431, 3490, None),
    ]
    phase_objs = [
        {
            "id": pid,
            "index": idx,
            "label": lbl,
            "category": cat,
            "topology": topo,
            "started_at": _iso(base, s0),
            "ended_at": _iso(base, s1),
            "duration_s": s1 - s0,
            "span_ids": [],
            "rework_from_phase": rw,
        }
        for pid, idx, lbl, cat, topo, s0, s1, rw in phases
    ]

    actors = [
        ("agy:coord", "Coordinator", "agy", "gemini-4-neon", "xhigh", "root"),
        ("claude:qwen", "Roundtable", "claude", "qwen4-max", "max", "live_sibling"),
        ("claude:k3", "Roundtable", "claude", "kimi-k3", "max", "live_sibling"),
        ("agy:neon", "Roundtable", "agy", "gemini-4-neon", "xhigh", "live_sibling"),
        ("grok:g47", "Roundtable", "grok", "grok-4.7", "xhigh", "live_sibling"),
        ("codex:astra", "Roundtable", "codex", "gpt-6.2-astra", "max", "live_sibling"),
        ("claude:m4", "Roundtable", "claude", "minimax-m4", "max", "live_sibling"),
        ("swarm:act", "Worker·act", "agy", "gemini-4-neon", "high", "swarm_member"),
        ("swarm:ren", "Worker·ren", "agy", "gemini-4-neon", "high", "swarm_member"),
        ("swarm:ver", "Verifier", "agy", "gemini-4-neon", "med", "swarm_member"),
        ("codex:rev", "Reviewer", "codex", "gpt-6.2-astra", "max", "explicit_ref"),
    ]
    actor_objs = [
        {
            "actor_id": aid,
            "lane_key": aid,
            "label": lbl,
            "harness": h,
            "model": m,
            "effort": e,
            "canonical_key": schema.canonical_model_key(h, m, e),
            "session_id": f"{i + 1:08x}-2222-4333-8444-555555555555",
            "pane_id": f"%{100 + i}",
            "parent_actor_id": None if i == 0 else "agy:coord",
            "provenance": prov,
            "artifacts": [],
        }
        for i, (aid, lbl, h, m, e, prov) in enumerate(actors)
    ]

    def _span(
        sid: str,
        aid: str,
        pid: str,
        role: str,
        s0: float,
        s1: float,
        *,
        crit: bool = False,
        strag: bool = False,
        ev: dict | None = None,
        wait_s: float | None = None,
    ) -> dict:
        return {
            "span_id": sid,
            "actor_id": aid,
            "phase_id": pid,
            "role": role,
            "started_at": _iso(base, s0),
            "ended_at": _iso(base, s1),
            "duration_s": s1 - s0,
            "is_critical": crit,
            "is_straggler": strag,
            "telemetry": {
                "turns": 8,
                "tool_calls": 18,
                "tool_errors": 0,
                "error_samples": [],
                "polling_calls": 0,
                "wait_s": wait_s,
                "tokens": {
                    "prompt_total": 120000,
                    "input_uncached": 12000,
                    "cache_read": 108000,
                    "cache_write": 0,
                    "output_total": 3200,
                    "reasoning_output": 900,
                    "cache_hit_ratio": 0.9,
                    "cache_miss_spikes": [],
                },
                "cost": {"usd": None, "provenance": "unavailable"},
            },
            "eval": ev,
        }

    spans = [
        _span("sp_p1", "agy:coord", "p1", "coordinator", 0, 364, crit=True, wait_s=23),
        _span("sp_p3", "agy:coord", "p3", "coordinator", 1322, 1421, crit=True),
        _span("sp_p7", "agy:coord", "p7", "coordinator", 3431, 3490, crit=True),
        _span(
            "sp_rt_qwen",
            "claude:qwen",
            "p2",
            "roundtable_designer",
            364,
            806,
            ev={
                "contribution_class": "strong_complement",
                "verification_rigor": "L1_code_cited",
                "badges": [
                    {"kind": "speed", "text": "最快"},
                    {"kind": "adopt", "text": "命中测试锁"},
                ],
                "evidence": [{"summary": "最快完成并指出测试并发锁冲突", "ref": "roundtable:qwen#L42"}],
            },
        ),
        _span(
            "sp_rt_k3",
            "claude:k3",
            "p2",
            "roundtable_designer",
            364,
            970,
            ev={
                "contribution_class": "mixed_risk",
                "verification_rigor": "L0_armchair",
                "badges": [{"kind": "flaw", "text": "2项硬伤"}],
                "evidence": [{"summary": "提出高风险对比度冲突方案", "ref": "roundtable:k3#L18"}],
            },
        ),
        _span(
            "sp_rt_neon",
            "agy:neon",
            "p2",
            "roundtable_designer",
            364,
            1051,
            ev={
                "contribution_class": "anchor",
                "verification_rigor": "L2_calc_or_static",
                "badges": [{"kind": "adopt", "text": "主干方案采纳"}],
                "evidence": [{"summary": "暗亮双色胶囊设计被主干全量采纳", "ref": "spec:consensus#L10"}],
            },
        ),
        _span(
            "sp_rt_grok",
            "grok:g47",
            "p2",
            "roundtable_designer",
            364,
            1194,
            ev={
                "contribution_class": "strong_complement",
                "verification_rigor": "L1_code_cited",
                "badges": [{"kind": "adopt", "text": "不变量拆解"}],
                "evidence": [{"summary": "给出状态机正交不变量清单", "ref": "roundtable:grok#L55"}],
            },
        ),
        _span(
            "sp_rt_astra",
            "codex:astra",
            "p2",
            "roundtable_designer",
            364,
            1266,
            ev={
                "contribution_class": "strong_complement",
                "verification_rigor": "L2_calc_or_static",
                "badges": [{"kind": "adopt", "text": "源码实证"}],
                "evidence": [{"summary": "定位真实渲染钩子路径", "ref": "roundtable:astra#L77"}],
            },
        ),
        _span(
            "sp_rt_m4",
            "claude:m4",
            "p2",
            "roundtable_designer",
            364,
            1320,
            crit=True,
            strag=True,
            ev={
                "contribution_class": "low_yield",
                "verification_rigor": "L0_armchair",
                "badges": [{"kind": "flaw", "text": "0独占采纳"}],
                "evidence": [{"summary": "耗时最长且无新增有效建议", "ref": "roundtable:m4#L1"}],
            },
        ),
        _span("sp_sw_act_1", "swarm:act", "p4", "implementer", 1421, 1754),
        _span("sp_sw_ren_1", "swarm:ren", "p4", "implementer", 1421, 1930, crit=True),
        _span(
            "sp_sw_ver_1",
            "swarm:ver",
            "p4",
            "verifier",
            1930,
            2191,
            crit=True,
            ev={
                "contribution_class": "solid_baseline",
                "verification_rigor": "L3_runtime_probed",
                "badges": [{"kind": "bug", "text": "311/311 全绿"}],
                "evidence": [{"summary": "311 项回归测试全部通过", "ref": "pytest:run1"}],
            },
        ),
        _span(
            "sp_rev",
            "codex:rev",
            "p5",
            "reviewer",
            2191,
            3102,
            crit=True,
            ev={
                "contribution_class": "anchor",
                "verification_rigor": "L2_calc_or_static",
                "role_metrics": {
                    "review_findings_total": 6,
                    "review_factual_hits": 6,
                    "review_accepted_fixes": 5,
                },
                "badges": [{"kind": "bug", "text": "5/6 P2 命中"}],
                "evidence": [{"summary": "独立审查 6 条均属实，采纳修复 5 项 P2", "ref": "review:p5#L12"}],
            },
        ),
        _span("sp_sw_act_2", "swarm:act", "p6", "implementer", 3102, 3230),
        _span("sp_sw_ren_2", "swarm:ren", "p6", "implementer", 3102, 3310, crit=True),
        _span(
            "sp_sw_ver_2",
            "swarm:ver",
            "p6",
            "verifier",
            3310,
            3431,
            crit=True,
            ev={
                "contribution_class": "solid_baseline",
                "verification_rigor": "L3_runtime_probed",
                "badges": [{"kind": "bug", "text": "314/314 全绿"}],
                "evidence": [{"summary": "修复后 314 项全绿通过", "ref": "pytest:run2"}],
            },
        ),
    ]

    # Populate phase.span_ids cleanly so schema v2 cross-ref validation passes
    by_phase: dict[str, list[str]] = {}
    for sp in spans:
        by_phase.setdefault(sp["phase_id"], []).append(sp["span_id"])
    for po in phase_objs:
        po["span_ids"] = by_phase.get(po["id"], [])

    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": "20260602-100000-std11syn",
        "generated_at": _iso(base, 3600),
        "title": "窗口状态高亮功能多 Agent 协作复盘",
        "task_kind": "feature_design_and_ship",
        "outcome": "completed",
        "root_session": {
            "harness": "agy",
            "session_id": "00000001-2222-4333-8444-555555555555",
            "model": "gemini-4-neon",
            "effort": "xhigh",
            "canonical_key": "agy:gemini-4-neon@xhigh",
            "pane_id": "%100",
            "episode_step_range": [0, 195],
        },
        "repos": [
            {
                "name": "demo-app",
                "root": "~/code/demo-app",
                "branch": "main",
                "commits": [
                    {
                        "sha": "c0ffee1",
                        "ts": _iso(base, 3480),
                        "subject": "feat: highlight waiting windows",
                        "files": 8,
                        "insertions": 1544,
                        "deletions": 32,
                    }
                ],
                "dirty_files": [],
            }
        ],
        "timing": {
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, 3490),
            "wall_s": 3490,
            "active_compute_s": 9420,
            "parallel_speedup": 2.70,
            "human_wait_s": 23,
            "critical_path": [
                "sp_p1",
                "sp_rt_m4",
                "sp_p3",
                "sp_sw_ren_1",
                "sp_sw_ver_1",
                "sp_rev",
                "sp_sw_ren_2",
                "sp_sw_ver_2",
                "sp_p7",
            ],
            "stragglers": [
                {
                    "phase_id": "p2",
                    "slowest_actor_id": "claude:m4",
                    "canonical_key": "claude:minimax-m4@max",
                    "max_s": 956,
                    "median_s": 765,
                    "min_s": 442,
                    "tail_over_median_s": 191,
                }
            ],
        },
        "topology": {
            "shape_signature": "prep => fanout(think,6) => swarm(build=2 => verify=1) => loop(review => fix) => ship",
            "fanout_width_max": 6,
            "review_fix_cycles": 1,
            "external_panes": 6,
            "swarm_workers": 3,
            "nested_subagents": 2,
            "phases": phase_objs,
            "edges": [
                {"from_phase": "p1", "to_phase": "p2", "kind": "fan_out", "label": ""},
                {"from_phase": "p2", "to_phase": "p3", "kind": "fan_in", "label": ""},
                {"from_phase": "p3", "to_phase": "p4", "kind": "sequence", "label": ""},
                {"from_phase": "p4", "to_phase": "p5", "kind": "sequence", "label": ""},
                {"from_phase": "p5", "to_phase": "p6", "kind": "rework", "label": "5× P2 触发返工"},
                {"from_phase": "p6", "to_phase": "p7", "kind": "sequence", "label": ""},
            ],
            "crystallization": {
                "reusability_tier": "template_candidate",
                "hard_constraints": ["独立审查必须在合并前执行"],
                "soft_guardrails": ["圆桌设置 12m 软超时防长尾"],
                "overridden_defaults": [],
                "suggestion": "将六方圆桌收口为 4 方高信号组合并固定独立审查返工闭环。",
            },
        },
        "actors": actor_objs,
        "spans": spans,
        "decisions": [
            {
                "topic": "等待态胶囊配色",
                "winning_choice": "采用暗亮双色胶囊避免终端撞色",
                "evidence_ref": "spec:consensus#L10",
            },
            {
                "topic": "审查缺陷返工策略",
                "winning_choice": "复用原 Swarm 泳道定向修复 5 项 P2 后全量回归",
                "evidence_ref": "review:p5#L12",
            },
        ],
        "friction": [
            {
                "category": "straggler_tail",
                "summary": "claude:minimax-m4@max 比圆桌中位数慢 191s 且零独占采纳",
                "evidence_ref": "roundtable:m4#L1",
            }
        ],
        "takeaways": [
            {
                "label": "耗时结构",
                "text": "超半数墙钟花在圆桌思考与独立审查，编码加两轮 314 项全绿验证仅约三成。",
            },
            {
                "label": "高信噪比模型",
                "text": "agy:gemini-4-neon@xhigh 主导核心方案；codex:gpt-6.2-astra@max 源码实证与 5/6 P2 审查双优。",
            },
            {
                "label": "摩擦与改进",
                "text": "claude:minimax-m4@max 拖慢长尾 191s 且无独占采纳；claude:kimi-k3@max 含撞色硬伤。",
            },
            {
                "label": "第四条完整结论",
                "text": "该条结论应在完整 Markdown 报告中保留，而在 SVG 底栏卡片上合理收束。",
            },
        ],
        "candidates": [],
        "coverage_gaps": [
            {"code": "missing_reasoning_tokens", "actor_id": "claude:k3", "impact": "未上报 reasoning_output 明细"},
            {"code": "missing_reasoning_tokens", "actor_id": "claude:m4", "impact": "未上报 reasoning_output 明细"},
        ],
    }


def _make_dense_18lane_run() -> dict:
    """Synthetic 18-lane Dense run testing deterministic auto-folding and height <= 1500px."""
    base = datetime(2026, 6, 3, 14, 0, 0, tzinfo=TZ8)
    actors = [
        {
            "actor_id": "agy:coord",
            "lane_key": "agy:coord",
            "label": "Coordinator",
            "harness": "agy",
            "model": "gemini-4-neon",
            "effort": "xhigh",
            "canonical_key": "agy:gemini-4-neon@xhigh",
            "session_id": "33333333-0000-4333-8333-333333333333",
            "pane_id": "%1",
            "parent_actor_id": None,
            "provenance": "root",
            "artifacts": [],
        }
    ]
    spans = [
        {
            "span_id": "sp_d_p1",
            "actor_id": "agy:coord",
            "phase_id": "p1",
            "role": "coordinator",
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, 120),
            "duration_s": 120,
            "is_critical": True,
            "is_straggler": False,
            "telemetry": {},
            "eval": None,
        }
    ]

    for i in range(1, 15):
        aid = f"claude:r{i:02d}"
        dur = 200 + i * 35
        actors.append(
            {
                "actor_id": aid,
                "lane_key": aid,
                "label": f"Research-{i:02d}",
                "harness": "claude",
                "model": f"model-very-long-name-variant-{i:02d}",
                "effort": "max",
                "canonical_key": f"claude:model-very-long-name-variant-{i:02d}@max",
                "session_id": f"33333333-{i:04x}-4333-8333-333333333333",
                "pane_id": f"%{10 + i}",
                "parent_actor_id": "agy:coord",
                "provenance": "swarm_member",
                "artifacts": [],
            }
        )
        ev = None
        if i == 4:
            ev = {
                "contribution_class": "anchor",
                "verification_rigor": "L2_calc_or_static",
                "badges": [{"kind": "adopt", "text": "核心架构采纳"}],
                "evidence": [{"summary": "提出核心解耦方案", "ref": "r04#L1"}],
            }
        spans.append(
            {
                "span_id": f"sp_r{i:02d}",
                "actor_id": aid,
                "phase_id": "p2",
                "role": "researcher",
                "started_at": _iso(base, 120),
                "ended_at": _iso(base, 120 + dur),
                "duration_s": dur,
                "is_critical": i == 14,
                "is_straggler": i == 14,
                "telemetry": {},
                "eval": ev,
            }
        )

    for j in range(1, 4):
        aid = f"codex:w{j}"
        actors.append(
            {
                "actor_id": aid,
                "lane_key": aid,
                "label": f"Worker-{j}",
                "harness": "codex",
                "model": "gpt-5",
                "effort": "high",
                "canonical_key": "codex:gpt-5@high",
                "session_id": f"33333333-{40 + j:04x}-4333-8333-333333333333",
                "pane_id": f"%{40 + j}",
                "parent_actor_id": "agy:coord",
                "provenance": "swarm_member",
                "artifacts": [],
            }
        )
        spans.append(
            {
                "span_id": f"sp_w{j}",
                "actor_id": aid,
                "phase_id": "p3",
                "role": "implementer",
                "started_at": _iso(base, 810),
                "ended_at": _iso(base, 810 + 180 + j * 40),
                "duration_s": 180 + j * 40,
                "is_critical": j == 3,
                "is_straggler": False,
                "telemetry": {},
                "eval": None,
            }
        )

    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": "20260603-140000-dense18",
        "generated_at": _iso(base, 1200),
        "title": "18 泳道超大规模多 Agent 并行调研复盘",
        "task_kind": "research_and_design",
        "outcome": "completed",
        "root_session": {
            "harness": "agy",
            "session_id": "33333333-0000-4333-8333-333333333333",
            "model": "gemini-4-neon",
            "effort": "xhigh",
            "canonical_key": "agy:gemini-4-neon@xhigh",
            "pane_id": "%1",
        },
        "repos": [],
        "timing": {
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, 1110),
            "wall_s": 1110,
            "active_compute_s": 7200,
            "parallel_speedup": 6.49,
            "human_wait_s": 0,
            "critical_path": ["sp_d_p1", "sp_r14", "sp_w3"],
            "stragglers": [
                {
                    "phase_id": "p2",
                    "slowest_actor_id": "claude:r14",
                    "canonical_key": "claude:model-very-long-name-variant-14@max",
                    "max_s": 690,
                    "median_s": 462,
                    "min_s": 235,
                    "tail_over_median_s": 228,
                }
            ],
        },
        "topology": {
            "shape_signature": "prep => fanout(think,14) => swarm(build=3)",
            "fanout_width_max": 14,
            "review_fix_cycles": 0,
            "external_panes": 0,
            "swarm_workers": 17,
            "nested_subagents": 0,
            "phases": [
                {
                    "id": "p1",
                    "index": 1,
                    "label": "初始化",
                    "category": "prep",
                    "topology": "serial",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 120),
                    "duration_s": 120,
                    "span_ids": ["sp_d_p1"],
                    "rework_from_phase": None,
                },
                {
                    "id": "p2",
                    "index": 2,
                    "label": "14 路并行调研",
                    "category": "think",
                    "topology": "fanout",
                    "started_at": _iso(base, 120),
                    "ended_at": _iso(base, 810),
                    "duration_s": 690,
                    "span_ids": [f"sp_r{i:02d}" for i in range(1, 15)],
                    "rework_from_phase": None,
                },
                {
                    "id": "p3",
                    "index": 3,
                    "label": "收敛实现",
                    "category": "build",
                    "topology": "swarm",
                    "started_at": _iso(base, 810),
                    "ended_at": _iso(base, 1110),
                    "duration_s": 300,
                    "span_ids": ["sp_w1", "sp_w2", "sp_w3"],
                    "rework_from_phase": None,
                },
            ],
            "edges": [
                {"from_phase": "p1", "to_phase": "p2", "kind": "fan_out", "label": ""},
                {"from_phase": "p2", "to_phase": "p3", "kind": "fan_in", "label": ""},
            ],
        },
        "actors": actors,
        "spans": spans,
        "decisions": [],
        "friction": [],
        "takeaways": [],
        "candidates": [],
        "coverage_gaps": [],
    }


def _make_long_pause_run() -> dict:
    """Synthetic run with a 30-minute idle pause (>35% wall time & >=600s) triggering axis break."""
    base = datetime(2026, 6, 4, 9, 0, 0, tzinfo=TZ8)
    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": "20260604-090000-longpause",
        "generated_at": _iso(base, 2750),
        "title": "跨午休长时间中断复盘测试",
        "task_kind": "ops_or_automation",
        "outcome": "completed",
        "root_session": {
            "harness": "agy",
            "session_id": "44444444-4444-4444-8444-444444444444",
            "model": "gemini-4-neon",
            "effort": "high",
            "canonical_key": "agy:gemini-4-neon@high",
        },
        "repos": [],
        "timing": {
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, 2700),
            "wall_s": 2700,
            "active_compute_s": 900,
            "parallel_speedup": 0.33,
            "human_wait_s": 1800,
            "critical_path": ["sp_1", "sp_2"],
            "stragglers": [],
        },
        "topology": {
            "shape_signature": "prep => wait => ship",
            "phases": [
                {
                    "id": "p1",
                    "index": 1,
                    "label": "变更预检",
                    "category": "prep",
                    "topology": "serial",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 420),
                    "duration_s": 420,
                    "span_ids": ["sp_1"],
                    "rework_from_phase": None,
                },
                {
                    "id": "p2",
                    "index": 2,
                    "label": "恢复上线",
                    "category": "ship",
                    "topology": "serial",
                    "started_at": _iso(base, 2220),
                    "ended_at": _iso(base, 2700),
                    "duration_s": 480,
                    "span_ids": ["sp_2"],
                    "rework_from_phase": None,
                },
            ],
            "edges": [
                {"from_phase": "p1", "to_phase": "p2", "kind": "sequence", "label": ""}
            ],
        },
        "actors": [
            {
                "actor_id": "agy:root",
                "lane_key": "agy:root",
                "label": "Coordinator",
                "harness": "agy",
                "model": "gemini-4-neon",
                "effort": "high",
                "canonical_key": "agy:gemini-4-neon@high",
                "provenance": "root",
            }
        ],
        "spans": [
            {
                "span_id": "sp_1",
                "actor_id": "agy:root",
                "phase_id": "p1",
                "role": "coordinator",
                "started_at": _iso(base, 0),
                "ended_at": _iso(base, 420),
                "duration_s": 420,
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {},
                "eval": None,
            },
            {
                "span_id": "sp_2",
                "actor_id": "agy:root",
                "phase_id": "p2",
                "role": "coordinator",
                "started_at": _iso(base, 2220),
                "ended_at": _iso(base, 2700),
                "duration_s": 480,
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {},
                "eval": None,
            },
        ],
        "decisions": [],
        "friction": [],
        "takeaways": [],
        "candidates": [],
        "coverage_gaps": [],
    }


def _make_minimal_no_spans_run() -> dict:
    """Minimal run with empty spans[] -> graceful per-phase Gantt + XML escaping."""
    base = datetime(2026, 6, 5, 16, 0, 0, tzinfo=TZ8)
    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": "20260605-160000-nospans",
        "generated_at": _iso(base, 900),
        "title": '仅含阶段遥测的轻量化复盘 <alpha & "beta">',
        "task_kind": "refactor",
        "outcome": "partial",
        "root_session": {
            "harness": "kimi",
            "session_id": "55555555-5555-4555-8555-555555555555",
            "model": "k2.5",
            "effort": None,
            "canonical_key": "kimi:k2.5",
        },
        "repos": [],
        "timing": {
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, 900),
            "wall_s": 900,
        },
        "topology": {
            "shape_signature": "prep => build => review",
            "phases": [
                {
                    "id": "p1",
                    "index": 1,
                    "label": "梳理接口 & 约束",
                    "category": "prep",
                    "topology": "serial",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 240),
                    "duration_s": 240,
                },
                {
                    "id": "p2",
                    "index": 2,
                    "label": "代码重构 <core>",
                    "category": "build",
                    "topology": "serial",
                    "started_at": _iso(base, 240),
                    "ended_at": _iso(base, 660),
                    "duration_s": 420,
                },
                {
                    "id": "p3",
                    "index": 3,
                    "label": "人工复核",
                    "category": "review",
                    "topology": "review",
                    "started_at": _iso(base, 660),
                    "ended_at": _iso(base, 900),
                    "duration_s": 240,
                },
            ],
            "edges": [],
        },
        "actors": [],
        "spans": [],
        "decisions": [],
        "friction": [],
        "takeaways": [],
        "candidates": [],
        "coverage_gaps": ["未采集到子会话 span 级时间明细"],
    }


def _make_13phase_run(*, extra_edges: list[dict] | None = None) -> dict:
    """Stress-test Band 2 multi-row ribbon with 13 phases + rework edges."""
    base = datetime(2026, 6, 6, 18, 0, 0, tzinfo=TZ8)
    cats = ("prep", "think", "build", "review", "ship")
    phases = []
    spans = []
    t = 0
    for i in range(1, 14):
        dur = 90 + (i % 4) * 30
        pid = f"p{i}"
        phases.append(
            {
                "id": pid,
                "index": i,
                "label": f"阶段{i}任务",
                "category": cats[(i - 1) % len(cats)],
                "topology": "rework" if i == 10 else "serial",
                "started_at": _iso(base, t),
                "ended_at": _iso(base, t + dur),
                "duration_s": dur,
                "span_ids": [f"sp_{i}"],
                "rework_from_phase": "p9" if i == 10 else None,
            }
        )
        spans.append(
            {
                "span_id": f"sp_{i}",
                "actor_id": "agy:root",
                "phase_id": pid,
                "role": "coordinator",
                "started_at": _iso(base, t),
                "ended_at": _iso(base, t + dur),
                "duration_s": dur,
                "is_critical": True,
                "is_straggler": False,
                "telemetry": {},
                "eval": None,
            }
        )
        t += dur
    edges = [
        {"from_phase": f"p{i}", "to_phase": f"p{i + 1}", "kind": "sequence", "label": ""}
        for i in range(1, 13)
    ]
    edges.append({"from_phase": "p9", "to_phase": "p10", "kind": "rework", "label": "复测返工"})
    if extra_edges:
        edges.extend(extra_edges)

    return {
        "schema_version": schema.SCHEMA_VERSION,
        "run_id": "20260606-180000-13phases",
        "generated_at": _iso(base, t + 10),
        "title": "13 阶段长链路多行拓扑压力测试",
        "task_kind": "feature_design_and_ship",
        "outcome": "completed",
        "root_session": {
            "harness": "agy",
            "session_id": "66666666-6666-4666-8666-666666666666",
            "model": "gemini-4-neon",
            "effort": "high",
            "canonical_key": "agy:gemini-4-neon@high",
        },
        "repos": [],
        "timing": {
            "started_at": _iso(base, 0),
            "ended_at": _iso(base, t),
            "wall_s": t,
            "critical_path": [f"sp_{i}" for i in range(1, 14)],
            "stragglers": [],
        },
        "topology": {
            "shape_signature": "13-phase-chain",
            "phases": phases,
            "edges": edges,
        },
        "actors": [
            {
                "actor_id": "agy:root",
                "lane_key": "agy:root",
                "label": "Coordinator",
                "harness": "agy",
                "model": "gemini-4-neon",
                "effort": "high",
                "canonical_key": "agy:gemini-4-neon@high",
                "provenance": "root",
            }
        ],
        "spans": spans,
        "decisions": [],
        "friction": [],
        "takeaways": [],
        "candidates": [],
        "coverage_gaps": [],
    }


def _rects_intersect(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    tol: float = 0.05,
) -> bool:
    return (
        (a[2] - tol) > b[0]
        and (a[0] + tol) < b[2]
        and (a[3] - tol) > b[1]
        and (a[1] + tol) < b[3]
    )


def _parse_ortho_path_segments(d: str) -> list[tuple[float, float, float, float]]:
    """Parse ``M x,y V y2 H x2 V y3`` orthogonal SVG path into line segments."""
    tokens = re.findall(r"[MVH]|-?\d+(?:\.\d+)?", d)
    segs: list[tuple[float, float, float, float]] = []
    cx = cy = 0.0
    i = 0
    while i < len(tokens):
        cmd = tokens[i]
        i += 1
        if cmd == "M":
            cx, cy = float(tokens[i]), float(tokens[i + 1])
            i += 2
        elif cmd == "V":
            ny = float(tokens[i])
            i += 1
            segs.append((cx, cy, cx, ny))
            cy = ny
        elif cmd == "H":
            nx = float(tokens[i])
            i += 1
            segs.append((cx, cy, nx, cy))
            cx = nx
    return segs


def _segment_pierces_rect_interior(
    seg: tuple[float, float, float, float],
    rect: tuple[float, float, float, float],
) -> bool:
    """Return True if an orthogonal segment enters the open interior of ``rect``."""
    x1, y1, x2, y2 = seg
    rx0, ry0, rx1, ry1 = rect
    eps = 0.5
    if abs(x1 - x2) < 1e-6:  # vertical
        x = x1
        lo, hi = min(y1, y2), max(y1, y2)
        return (rx0 + eps) < x < (rx1 - eps) and hi > (ry0 + eps) and lo < (ry1 - eps)
    if abs(y1 - y2) < 1e-6:  # horizontal
        y = y1
        lo, hi = min(x1, x2), max(x1, x2)
        return (ry0 + eps) < y < (ry1 - eps) and hi > (rx0 + eps) and lo < (rx1 - eps)
    return False


class TestTextAndHelpers(unittest.TestCase):
    def test_measure_text_px_cjk_and_ascii(self) -> None:
        self.assertAlmostEqual(render.measure_text_px("中", 10.0), 10.6, places=2)
        self.assertAlmostEqual(render.measure_text_px("A", 10.0), 6.8, places=2)
        self.assertAlmostEqual(render.measure_text_px("a", 10.0), 5.8, places=2)
        self.assertAlmostEqual(render.measure_text_px("i", 10.0), 3.4, places=2)
        self.assertAlmostEqual(render.measure_text_px("abc", 10.0, mono=True), 18.6, places=2)

    def test_truncate_model_key_preserves_effort_suffix(self) -> None:
        long_key = "claude:claude-sonnet-4-5-20250929-thinking-preview@xhigh"
        truncated = render.truncate_model_key(long_key, 130.0, 9.5)
        self.assertTrue(truncated.endswith("@xhigh"), truncated)
        self.assertIn("…", truncated)
        self.assertLessEqual(render.measure_text_px(truncated, 9.5, mono=True), 130.0 + 0.01)

    def test_xml_escape_strips_xml10_illegal_chars_including_uffff(self) -> None:
        raw = 'A & B <tag> "quoted" \'single\' \x00\x07\ufffe\uffffok'
        escaped = render.xml_escape(raw)
        self.assertEqual(
            escaped,
            "A &amp; B &lt;tag&gt; &quot;quoted&quot; &#39;single&#39; ok",
        )
        ET.fromstring(f'<root attr="{escaped}">{escaped}</root>')

    def test_python39_syntax_no_backslashes_in_fstring_expressions(self) -> None:
        """P1-05 regression: ensure render.py has zero backslashes inside f-string {...}."""
        src = (SCRIPTS_DIR / "render.py").read_text(encoding="utf-8")
        compile(src, str(SCRIPTS_DIR / "render.py"), "exec")
        lines = src.splitlines(keepends=True)
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.FormattedValue) and node.end_lineno is not None:
                if node.lineno == node.end_lineno:
                    seg = lines[node.lineno - 1][node.col_offset : node.end_col_offset]
                else:
                    parts = [lines[node.lineno - 1][node.col_offset :]]
                    parts.extend(lines[node.lineno : node.end_lineno - 1])
                    parts.append(lines[node.end_lineno - 1][: node.end_col_offset])
                    seg = "".join(parts)
                self.assertNotIn("\\", seg, f"Backslash in f-string expr breaks Python 3.9–3.11: {seg}")


class TestSvgDensityThemesAndGeometry(unittest.TestCase):
    def _assert_clean_geometry(self, svg_text: str, geom: dict) -> ET.Element:
        self.assertTrue(geom["svg_valid_xml"], geom)
        self.assertTrue(geom["no_css_vars"], geom)
        self.assertEqual(geom["clipped_labels"], 0, geom)
        self.assertEqual(geom["overlapping_boxes"], 0, geom)
        self.assertEqual(geom["overflow_warnings"], 0, geom)
        return ET.fromstring(svg_text)

    def test_compact_2lane_light_and_dark(self) -> None:
        run = _make_compact_run()
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_light, geom_light = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_light, geom_light)
        self.assertEqual(geom_light["density_mode"], "compact")
        self.assertEqual(geom_light["width"], 1280)
        self.assertIn("#FAF6EF", svg_light)
        self.assertIn("#26233A", svg_light)

        svg_dark, geom_dark = render.build_svg(run, theme="dark")
        self._assert_clean_geometry(svg_dark, geom_dark)
        self.assertEqual(geom_dark["density_mode"], "compact")
        self.assertIn("#181A20", svg_dark)
        self.assertIn("#22252E", svg_dark)
        self.assertIn("#E6E3DC", svg_dark)

    def test_standard_11lane_workflow_and_nested_role_metrics_kpi(self) -> None:
        """Standard 11-lane layout + P1-26 nested eval.role_metrics KPI (5/6 accepted)."""
        run = _make_standard_11lane_run()
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_text, geom = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_text, geom)
        self.assertEqual(geom["density_mode"], "standard")
        self.assertEqual(geom["width"], 1440)
        self.assertIn('stroke-dasharray="5,3"', svg_text)
        self.assertIn("url(#hatch-straggler)", svg_text)
        self.assertIn("#C87D20", svg_text)
        self.assertIn("#C34043", svg_text)
        self.assertIn("#3B7A8C", svg_text)
        self.assertIn("#5B5EA6", svg_text)
        self.assertIn("#4D8066", svg_text)
        self.assertIn("#6E6A86", svg_text)
        # Rubric Example C nested role_metrics (6 total, 6 factual, 5 accepted) -> KPI shows 5/6
        self.assertIn("审查采纳", svg_text)
        self.assertIn("5/6", svg_text)

    def test_dense_18lane_autofold_and_height_cap(self) -> None:
        run = _make_dense_18lane_run()
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_text, geom = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_text, geom)
        self.assertEqual(geom["density_mode"], "dense")
        self.assertLessEqual(geom["height"], 1500)
        self.assertIn("Research-01", svg_text)
        self.assertIn("Research-04", svg_text)
        self.assertIn("Research-14", svg_text)
        self.assertIn("+11 同质并行", svg_text)
        self.assertNotIn("Research-07", svg_text)

    def test_long_pause_axis_break(self) -> None:
        run = _make_long_pause_run()
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_text, geom = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_text, geom)
        self.assertIn("// 间隔 30m //", svg_text)

    def test_graceful_degradation_empty_spans_and_xml_escaping(self) -> None:
        run = _make_minimal_no_spans_run()
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_text, geom = render.build_svg(run, theme="dark")
        self._assert_clean_geometry(svg_text, geom)
        self.assertIn("&lt;alpha &amp; &quot;beta&quot;&gt;", svg_text)
        self.assertIn("代码重构 &lt;core&gt;", svg_text)

    def test_p1_19_no_fabricated_straggler_hatch_on_ties_or_missing_tail(self) -> None:
        """P1-19: Tied peers (tail_over_median_s=0) or missing stragglers[] get ZERO hatch."""
        base = datetime(2026, 6, 7, 10, 0, 0, tzinfo=TZ8)
        run = {
            "schema_version": schema.SCHEMA_VERSION,
            "run_id": "20260607-100000-notail",
            "title": "并列完成无长尾回归",
            "task_kind": "research_and_design",
            "outcome": "completed",
            "root_session": {
                "harness": "agy",
                "session_id": "77777777-7777-4777-8777-777777777777",
                "model": "gemini-4",
                "canonical_key": "agy:gemini-4",
            },
            "repos": [],
            "timing": {
                "started_at": _iso(base, 0),
                "ended_at": _iso(base, 60),
                "wall_s": 60,
                "critical_path": ["sp_a"],
                "stragglers": [
                    {
                        "phase_id": "p1",
                        "slowest_actor_id": "claude:a",
                        "max_s": 60,
                        "median_s": 60,
                        "min_s": 60,
                        "tail_over_median_s": 0,
                    }
                ],
            },
            "topology": {
                "shape_signature": "fanout(think,2)",
                "phases": [
                    {
                        "id": "p1",
                        "index": 1,
                        "label": "并行",
                        "category": "think",
                        "topology": "fanout",
                        "started_at": _iso(base, 0),
                        "ended_at": _iso(base, 60),
                        "duration_s": 60,
                        "span_ids": ["sp_a", "sp_b"],
                    }
                ],
                "edges": [],
            },
            "actors": [
                {
                    "actor_id": "claude:a",
                    "lane_key": "claude:a",
                    "label": "A",
                    "harness": "claude",
                    "canonical_key": "claude:sonnet@high",
                    "provenance": "live_sibling",
                },
                {
                    "actor_id": "claude:b",
                    "lane_key": "claude:b",
                    "label": "B",
                    "harness": "claude",
                    "canonical_key": "claude:sonnet@high",
                    "provenance": "live_sibling",
                },
            ],
            "spans": [
                {
                    "span_id": "sp_a",
                    "actor_id": "claude:a",
                    "phase_id": "p1",
                    "role": "researcher",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 60),
                    "duration_s": 60,
                    "is_critical": True,
                    "is_straggler": True,  # Even if flagged true, tail_over_median_s==0 -> NO hatch!
                    "telemetry": {},
                    "eval": None,
                },
                {
                    "span_id": "sp_b",
                    "actor_id": "claude:b",
                    "phase_id": "p1",
                    "role": "researcher",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 60),
                    "duration_s": 60,
                    "is_critical": False,
                    "is_straggler": False,
                    "telemetry": {},
                    "eval": None,
                },
            ],
            "decisions": [],
            "friction": [],
            "takeaways": [],
            "candidates": [],
            "coverage_gaps": [],
        }
        svg_text, geom = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_text, geom)
        # Only the legend swatch uses url(#hatch-straggler); zero bar tail hatch or ▲ 长尾 badge!
        self.assertEqual(svg_text.count("url(#hatch-straggler)"), 1)
        self.assertNotIn("▲ 长尾", svg_text)

    def test_p1_27_subpixel_same_lane_bars_zero_xml_overlap(self) -> None:
        """P1-27: 1s, 1s, 3598s consecutive spans on one lane must NOT overlap in parsed SVG XML."""
        base = datetime(2026, 6, 8, 0, 0, 0, tzinfo=TZ8)
        run = {
            "schema_version": schema.SCHEMA_VERSION,
            "run_id": "20260608-000000-subpixel",
            "title": "亚秒与连续极短跨度零重叠回归",
            "task_kind": "ops_or_automation",
            "outcome": "completed",
            "root_session": {
                "harness": "codex",
                "session_id": "88888888-8888-4888-8888-888888888888",
                "model": "gpt-5",
                "canonical_key": "codex:gpt-5",
            },
            "repos": [],
            "timing": {
                "started_at": _iso(base, 0),
                "ended_at": _iso(base, 3600),
                "wall_s": 3600,
                "critical_path": ["sp_1", "sp_2", "sp_3"],
                "stragglers": [],
            },
            "topology": {
                "shape_signature": "prep => build => ship",
                "phases": [
                    {
                        "id": "p1",
                        "index": 1,
                        "label": "短步1",
                        "category": "prep",
                        "topology": "serial",
                        "started_at": _iso(base, 0),
                        "ended_at": _iso(base, 1),
                        "duration_s": 1,
                        "span_ids": ["sp_1"],
                    },
                    {
                        "id": "p2",
                        "index": 2,
                        "label": "短步2",
                        "category": "build",
                        "topology": "serial",
                        "started_at": _iso(base, 1),
                        "ended_at": _iso(base, 2),
                        "duration_s": 1,
                        "span_ids": ["sp_2"],
                    },
                    {
                        "id": "p3",
                        "index": 3,
                        "label": "主任务",
                        "category": "ship",
                        "topology": "serial",
                        "started_at": _iso(base, 2),
                        "ended_at": _iso(base, 3600),
                        "duration_s": 3598,
                        "span_ids": ["sp_3"],
                    },
                ],
                "edges": [],
            },
            "actors": [
                {
                    "actor_id": "codex:root",
                    "lane_key": "codex:root",
                    "label": "Coordinator",
                    "harness": "codex",
                    "canonical_key": "codex:gpt-5",
                    "provenance": "root",
                }
            ],
            "spans": [
                {
                    "span_id": "sp_1",
                    "actor_id": "codex:root",
                    "phase_id": "p1",
                    "role": "coordinator",
                    "started_at": _iso(base, 0),
                    "ended_at": _iso(base, 1),
                    "duration_s": 1,
                    "is_critical": True,
                    "is_straggler": False,
                    "telemetry": {},
                    "eval": None,
                },
                {
                    "span_id": "sp_2",
                    "actor_id": "codex:root",
                    "phase_id": "p2",
                    "role": "coordinator",
                    "started_at": _iso(base, 1),
                    "ended_at": _iso(base, 2),
                    "duration_s": 1,
                    "is_critical": True,
                    "is_straggler": False,
                    "telemetry": {},
                    "eval": None,
                },
                {
                    "span_id": "sp_3",
                    "actor_id": "codex:root",
                    "phase_id": "p3",
                    "role": "coordinator",
                    "started_at": _iso(base, 2),
                    "ended_at": _iso(base, 3600),
                    "duration_s": 3598,
                    "is_critical": True,
                    "is_straggler": False,
                    "telemetry": {},
                    "eval": None,
                },
            ],
            "decisions": [],
            "friction": [],
            "takeaways": [],
            "candidates": [],
            "coverage_gaps": [],
        }

        for theme in ("light", "dark"):
            svg_text, geom = render.build_svg(run, theme=theme)
            root = self._assert_clean_geometry(svg_text, geom)

            # Independent XML check: extract ALL gantt bars & outside labels/badges on same lane
            bars: list[tuple[float, float, float, float]] = []
            outside_items: list[tuple[float, float, float, float]] = []
            for elem in root.iter():
                role = elem.attrib.get("data-audit")
                if role == "gantt-bar":
                    x = float(elem.attrib["x"])
                    y = float(elem.attrib["y"])
                    w = float(elem.attrib["width"])
                    h = float(elem.attrib["height"])
                    bars.append((x, y, x + w, y + h))
                elif role == "bar-badge" and elem.attrib.get("data-placement") != "inside":
                    x = float(elem.attrib["x"])
                    y = float(elem.attrib["y"])
                    w = float(elem.attrib["width"])
                    h = float(elem.attrib["height"])
                    outside_items.append((x, y, x + w, y + h))
                elif role == "bar-label" and elem.attrib.get("data-placement") != "inside":
                    x = float(elem.attrib["x"])
                    y = float(elem.attrib["y"])
                    fs = float(elem.attrib.get("font-size", "10"))
                    tw = render.measure_text_px(elem.text or "", fs, mono=True)
                    outside_items.append((x, y - fs * 0.85, x + tw, y + fs * 0.25))

            self.assertEqual(len(bars), 3)
            for i in range(len(bars)):
                for j in range(i + 1, len(bars)):
                    self.assertFalse(
                        _rects_intersect(bars[i], bars[j]),
                        f"Gantt bars overlap in {theme}: {bars[i]} vs {bars[j]}",
                    )
            for ob in outside_items:
                for br in bars:
                    self.assertFalse(
                        _rects_intersect(ob, br),
                        f"Outside label/badge overlaps bar in {theme}: {ob} vs {br}",
                    )

    def test_p2_20_cross_row_forward_and_backward_rework_arcs_never_pierce_chips(self) -> None:
        """P2-20: Both forward (p3->p10) and backward (p12->p2) cross-row rework stay in corridor."""
        run = _make_13phase_run(
            extra_edges=[
                {"from_phase": "p12", "to_phase": "p2", "kind": "rework", "label": "回退上行"},
                {"from_phase": "p3", "to_phase": "p10", "kind": "rework", "label": "跨行返工"},
            ]
        )
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_text, geom = render.build_svg(run, theme="light")
        root = self._assert_clean_geometry(svg_text, geom)
        self.assertIn("⑬", svg_text)

        chips: list[tuple[str, tuple[float, float, float, float]]] = []
        cross_paths: list[tuple[str, str]] = []
        for elem in root.iter():
            audit_role = elem.attrib.get("data-audit")
            if audit_role == "phase-chip":
                x = float(elem.attrib["x"])
                y = float(elem.attrib["y"])
                w = float(elem.attrib["width"])
                h = float(elem.attrib["height"])
                chips.append((elem.attrib.get("data-phase", ""), (x, y, x + w, y + h)))
            elif audit_role == "rework-arc" and elem.attrib.get("data-edge") in ("p12->p2", "p3->p10"):
                cross_paths.append((elem.attrib["data-edge"], elem.attrib["d"]))

        self.assertEqual(len(chips), 13)
        self.assertEqual(len(cross_paths), 2)
        for edge_name, d_str in cross_paths:
            segs = _parse_ortho_path_segments(d_str)
            self.assertGreaterEqual(len(segs), 3, f"{edge_name}: {d_str}")
            for seg in segs:
                for pid, rect in chips:
                    self.assertFalse(
                        _segment_pierces_rect_interior(seg, rect),
                        f"Rework arc {edge_name} segment {seg} pierces chip {pid} {rect} (d={d_str})",
                    )

    def test_p2_21_css_var_in_prose_allowed_and_uffff_sanitized(self) -> None:
        """P2-21: Title containing 'var(--ink)' and U+FFFF yields valid XML & no_css_vars=True."""
        run = _make_compact_run()
        run["title"] = "审查样式 var(--ink) 回归\uffff测试"
        svg_text, geom = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_text, geom)
        self.assertTrue(geom["no_css_vars"])
        self.assertTrue(geom["svg_valid_xml"])
        self.assertNotIn("\uffff", svg_text)

    def test_p2_18_branching_edges_and_colliding_phase_ids_in_svg_and_mermaid(self) -> None:
        """P2-18: Branching p1->p-2 & p1->p_2 must NOT invent p-2->p_2 or collide Mermaid IDs."""
        base = datetime(2026, 6, 9, 10, 0, 0, tzinfo=TZ8)
        run = {
            "schema_version": schema.SCHEMA_VERSION,
            "run_id": "20260609-100000-branchdag",
            "title": "分支拓扑与碰撞 ID 回归",
            "task_kind": "research_and_design",
            "outcome": "completed",
            "root_session": {
                "harness": "agy",
                "session_id": "99999999-9999-4999-8999-999999999999",
                "model": "gemini-4",
                "canonical_key": "agy:gemini-4",
            },
            "repos": [],
            "timing": {
                "started_at": _iso(base, 0),
                "ended_at": _iso(base, 200),
                "wall_s": 200,
                "critical_path": [],
                "stragglers": [],
            },
            "topology": {
                "shape_signature": "prep => fanout(think,2)",
                "phases": [
                    {
                        "id": "p1",
                        "index": 1,
                        "label": "起点",
                        "category": "prep",
                        "topology": "serial",
                        "started_at": _iso(base, 0),
                        "ended_at": _iso(base, 50),
                        "duration_s": 50,
                    },
                    {
                        "id": "p-2",
                        "index": 2,
                        "label": "分支A",
                        "category": "think",
                        "topology": "fanout",
                        "started_at": _iso(base, 50),
                        "ended_at": _iso(base, 180),
                        "duration_s": 130,
                    },
                    {
                        "id": "p_2",
                        "index": 3,
                        "label": "分支B",
                        "category": "build",
                        "topology": "fanout",
                        "started_at": _iso(base, 60),
                        "ended_at": _iso(base, 200),
                        "duration_s": 140,
                    },
                ],
                "edges": [
                    {"from_phase": "p1", "to_phase": "p-2", "kind": "fan_out", "label": ""},
                    {"from_phase": "p1", "to_phase": "p_2", "kind": "fan_out", "label": ""},
                ],
            },
            "actors": [],
            "spans": [],
            "decisions": [],
            "friction": [],
            "takeaways": [],
            "candidates": [],
            "coverage_gaps": [],
        }
        ok, errors, _warnings = schema.validate_run(run)
        self.assertTrue(ok, errors)

        svg_text, geom = render.build_svg(run, theme="light")
        root = self._assert_clean_geometry(svg_text, geom)

        # SVG Band 2 must contain ONLY p1->p-2 and p1->p_2, NEVER p-2->p_2
        svg_edges = {
            elem.attrib["data-edge"]
            for elem in root.iter()
            if elem.attrib.get("data-audit") == "topo-edge"
        }
        self.assertEqual(svg_edges, {"p1->p-2", "p1->p_2"})

        # Dogfood #4: Overlapping phases p-2 (50..180) and p_2 (60..200) must NOT overlap headers
        hdr_rects = [
            (
                float(elem.attrib["x"]),
                float(elem.attrib["y"]),
                float(elem.attrib["x"]) + float(elem.attrib["width"]),
                float(elem.attrib["y"]) + float(elem.attrib["height"]),
            )
            for elem in root.iter()
            if elem.attrib.get("data-audit") == "phase-header"
        ]
        self.assertEqual(len(hdr_rects), 3)
        for i in range(len(hdr_rects)):
            for j in range(i + 1, len(hdr_rects)):
                self.assertFalse(
                    _rects_intersect(hdr_rects[i], hdr_rects[j], tol=0.5),
                    f"Overlapping Band 3 phase headers: {hdr_rects[i]} vs {hdr_rects[j]}",
                )

        # Mermaid must use collision-free n0/n1/n2 IDs and have NO p-2->p_2 or self-loop
        md_text = render.build_markdown(run, image_filename="20260609-100000-branchdag.svg")
        m = re.search(r"```mermaid\n(.*?)\n```", md_text, flags=re.DOTALL)
        self.assertIsNotNone(m)
        mermaid_body = m.group(1)
        self.assertIn("n0[", mermaid_body)
        self.assertIn("n1[", mermaid_body)
        self.assertIn("n2[", mermaid_body)
        self.assertNotIn("n1 --> n2", mermaid_body)
        self.assertNotIn("p_2 --> p_2", mermaid_body)

        # P2-19: Overlapping phases in Markdown must use wall_s=200 denominator and label overlap
        self.assertIn("墙钟占比（可重叠）", md_text)
        self.assertIn("| 65.0% |", md_text)  # 130 / 200
        self.assertIn("| 70.0% |", md_text)  # 140 / 200

    def test_p2_19_no_fabricated_wait_hatch_without_intervals(self) -> None:
        """P2-19: Scalar wait_s=90 without wait_intervals draws ZERO hatch-wait rects."""
        run = _make_compact_run()
        run["spans"][0]["telemetry"]["wait_s"] = 90
        svg_no_iv, geom1 = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_no_iv, geom1)
        self.assertNotIn("url(#hatch-wait)", svg_no_iv)

        # Adding explicit wait_intervals DOES render exact wait hatch
        base = datetime(2026, 6, 1, 10, 0, 0, tzinfo=TZ8)
        run["spans"][0]["telemetry"]["wait_intervals"] = [
            {"started_at": _iso(base, 20), "ended_at": _iso(base, 80)}
        ]
        svg_with_iv, geom2 = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_with_iv, geom2)
        self.assertIn("url(#hatch-wait)", svg_with_iv)

    def test_dogfood_utc_z_converted_to_local_tz_for_display(self) -> None:
        """Dogfood #2: UTC 'Z' timestamps display in local timezone while explicit offsets stay."""
        utc_dt = datetime(2026, 6, 10, 0, 15, 0, tzinfo=timezone.utc)
        expected_local = utc_dt.astimezone().strftime("%Y-%m-%d %H:%M")
        run = _make_compact_run()
        run["timing"]["started_at"] = "2026-06-10T00:15:00Z"
        run["timing"]["ended_at"] = "2026-06-10T00:21:00Z"
        for p in run["topology"]["phases"]:
            p["started_at"] = None
            p["ended_at"] = None
        for sp in run["spans"]:
            sp["started_at"] = None
            sp["ended_at"] = None

        svg_text, geom = render.build_svg(run, theme="light")
        self._assert_clean_geometry(svg_text, geom)
        self.assertIn(expected_local, svg_text)


class TestSecurityRasterizerAndDelivery(unittest.TestCase):
    def test_p0_02_render_run_rejects_traversal_and_invalid_run_with_zero_writes(self) -> None:
        """P0-02: Invalid run_id or schema errors raise ValidationError BEFORE mkdir or write."""
        run = _make_compact_run()
        for bad_id in ("../AGENTS", "/etc/passwd", "bad*glob", "has space"):
            bad = dict(run, run_id=bad_id)
            with (
                mock.patch.object(Path, "mkdir") as mock_mkdir,
                mock.patch.object(schema, "atomic_write_text") as mock_write,
                mock.patch.object(render, "rasterize_svg") as mock_rast,
            ):
                with self.assertRaises(schema.ValidationError):
                    render.render_run(bad, Path("/synthetic/reports"), rasterizer="none")
                self.assertEqual(mock_mkdir.call_count, 0)
                self.assertEqual(mock_write.call_count, 0)
                self.assertEqual(mock_rast.call_count, 0)

    def test_p2_21_render_run_refuses_write_if_svg_invalid_xml(self) -> None:
        """P2-21: If build_svg reports svg_valid_xml=False, render_run writes zero files."""
        run = _make_compact_run()
        bad_geom = {
            "svg_valid_xml": False,
            "no_css_vars": False,
            "clipped_labels": 0,
            "overlapping_boxes": 0,
            "overflow_warnings": 0,
            "width": 1280,
            "height": 540,
            "density_mode": "compact",
        }
        with (
            mock.patch.object(render, "build_svg", return_value=("<svg><broken>", bad_geom)),
            mock.patch.object(Path, "mkdir") as mock_mkdir,
            mock.patch.object(schema, "atomic_write_text") as mock_write,
        ):
            with self.assertRaises(ValueError):
                render.render_run(run, Path("/synthetic/reports"), rasterizer="none")
            self.assertEqual(mock_mkdir.call_count, 0)
            self.assertEqual(mock_write.call_count, 0)

    def test_p1_03_markdown_image_injection_blocked(self) -> None:
        """P1-03: Untrusted title/decisions/takeaways cannot inject Markdown images, HTML, or wikilinks."""
        run = _make_compact_run()
        run["title"] = (
            "标题 ](https://example.invalid/demo) ![另图](https://example.invalid/x.png) "
            "![[private-note]] <img src=https://example.invalid/x>"
        )
        run["takeaways"] = [
            {"label": "风险", "text": "![remote](https://example.invalid/t.png) [[wikilink]]"}
        ]
        md_text = render.build_markdown(run, image_filename="20260601-100000-compact01.svg")
        _fm, sep, md_body = md_text.partition("\n---\n")
        self.assertEqual(sep, "\n---\n")

        # Only ONE Markdown image syntax may exist in the Markdown body: the safe local embed!
        img_matches = re.findall(r"!\[[^\]]*\]\([^)]+\)", md_body)
        self.assertEqual(img_matches, ["![Postmortem timeline](20260601-100000-compact01.svg)"])
        self.assertNotIn("<img", md_body)
        self.assertNotIn("![[", md_body)
        self.assertNotIn("[[", md_body)

    def test_p1_10_preexisting_dot_tmp_png_never_touched_or_deleted(self) -> None:
        """P1-10: Rendering run_id='case' must never unlink pre-existing 'case.tmp.png'."""
        run = _make_compact_run()
        run["run_id"] = "case"
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            sentinel = out_dir / "case.tmp.png"
            sentinel.write_bytes(b"KEEP-ME-INTACT")

            with (
                mock.patch.object(render, "_locate_rasterizer_exe", return_value=None),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)
                receipt = render.render_run(run, out_dir, rasterizer="auto", require_png=False)

            self.assertIsNone(receipt["png_path"])
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_bytes(), b"KEEP-ME-INTACT")

    def test_p2_23_is_valid_png_rejects_dummy_truncated_and_wrong_size(self) -> None:
        """P2-23: Reject 40-byte dummy blobs, truncated chunks, and 1x dimensions."""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            dummy = tdir / "dummy.png"
            dummy.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            self.assertFalse(render._is_valid_png(dummy, expected_w=20, expected_h=10))

            good = tdir / "good.png"
            good_bytes = _make_minimal_png(20, 10)
            good.write_bytes(good_bytes)
            self.assertTrue(render._is_valid_png(good, expected_w=20, expected_h=10))
            self.assertFalse(render._is_valid_png(good, expected_w=40, expected_h=20))

            trunc = tdir / "trunc.png"
            trunc.write_bytes(good_bytes[:-8])
            self.assertFalse(render._is_valid_png(trunc, expected_w=20, expected_h=10))

    def test_rasterizer_none_vs_require_png(self) -> None:
        run = _make_compact_run()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)
                receipt = render.render_run(
                    run,
                    out_dir,
                    rasterizer="none",
                    require_png=False,
                )
            self.assertIsNone(receipt["png_path"])
            self.assertEqual(receipt["png_status"], "skipped_no_rasterizer")
            self.assertTrue(Path(receipt["svg_path"]).is_file())
            self.assertTrue(Path(receipt["md_path"]).is_file())
            md_content = Path(receipt["md_path"]).read_text(encoding="utf-8")
            self.assertIn(f"![Postmortem timeline]({run['run_id']}.svg)", md_content)

            with self.assertRaises(render.MissingRasterizerError):
                render.render_run(
                    run,
                    out_dir,
                    rasterizer="none",
                    require_png=True,
                )

    def test_rasterizer_auto_all_missing_mock(self) -> None:
        run = _make_compact_run()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            with (
                mock.patch.object(render, "_locate_rasterizer_exe", return_value=None),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)
                receipt = render.render_run(run, out_dir, rasterizer="auto", require_png=False)
                self.assertIsNone(receipt["png_path"])
                self.assertEqual(receipt["png_status"], "skipped_no_rasterizer")

                with self.assertRaises(render.MissingRasterizerError):
                    render.render_run(run, out_dir, rasterizer="auto", require_png=True)

    def test_chrome_rasterizer_flags_real_2x_png_and_profile_cleanup(self) -> None:
        """Verify mandatory Chrome flags, real 2x PNG validation, and temp profile cleanup."""
        run = _make_compact_run()
        _svg, geom = render.build_svg(run, theme="light")
        exp_w, exp_h = int(geom["width"]) * 2, int(geom["height"]) * 2
        valid_png_bytes = _make_minimal_png(exp_w, exp_h)

        captured_cmds: list[list[str]] = []
        created_profiles: list[Path] = []

        def _fake_subprocess_run(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            shot_arg = next(a for a in cmd if a.startswith("--screenshot="))
            shot_path = Path(shot_arg.split("=", 1)[1])
            prof_arg = next(a for a in cmd if a.startswith("--user-data-dir="))
            created_profiles.append(Path(prof_arg.split("=", 1)[1]))
            shot_path.write_bytes(valid_png_bytes)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            with (
                mock.patch.object(render, "_find_headless_chrome", return_value="/usr/bin/chrome-headless-shell"),
                mock.patch.object(render.subprocess, "run", side_effect=_fake_subprocess_run),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)
                receipt = render.render_run(run, out_dir, rasterizer="chrome", require_png=True)

            self.assertIsNotNone(receipt["png_path"])
            self.assertEqual(receipt["png_status"], "ok:chrome")
            self.assertTrue(Path(receipt["png_path"]).is_file())
            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            for required_flag in (
                "--headless",
                "--disable-gpu",
                "--use-mock-keychain",
                "--password-store=basic",
                "--force-device-scale-factor=2",
            ):
                self.assertIn(required_flag, cmd)
            self.assertEqual(len(created_profiles), 1)
            self.assertFalse(created_profiles[0].exists())

            # Dummy 40-byte output from chrome must be REJECTED and raise MissingRasterizerError!
            def _fake_bad_png(cmd, **_kwargs):
                shot_arg = next(a for a in cmd if a.startswith("--screenshot="))
                Path(shot_arg.split("=", 1)[1]).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(render, "_find_headless_chrome", return_value="/usr/bin/chrome-headless-shell"),
                mock.patch.object(render.subprocess, "run", side_effect=_fake_bad_png),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)
                with self.assertRaises(render.MissingRasterizerError):
                    render.render_run(run, out_dir, rasterizer="chrome", require_png=True)

    def test_markdown_frontmatter_mermaid_grouped_gaps_all_takeaways_mirror_and_prompt(self) -> None:
        run = _make_standard_11lane_run()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            mirror_dir = Path(tmp) / "mirror"
            prompt_path = Path(tmp) / "poster_prompt.md"

            rast = "rsvg" if shutil.which("rsvg-convert") else "none"
            receipt = render.render_run(
                run,
                out_dir,
                report_dir=mirror_dir,
                theme="light",
                rasterizer=rast,
                prompt_out=prompt_path,
            )

            md_text = Path(receipt["md_path"]).read_text(encoding="utf-8")
            self.assertTrue(md_text.startswith("---\n"))
            for key in (
                "schema_version:",
                "run_id:",
                "date:",
                "title:",
                "task_kind:",
                "outcome:",
                "wall_s:",
                "parallel_speedup:",
                "shape_signature:",
                "models:",
                "tags:",
            ):
                self.assertIn(key, md_text)

            expected_ext = ".png" if receipt["png_path"] else ".svg"
            self.assertIn(f"![Postmortem timeline]({run['run_id']}{expected_ext})", md_text)

            m = re.search(r"```mermaid\n(.*?)\n```", md_text, flags=re.DOTALL)
            self.assertIsNotNone(m, "missing mermaid block")
            mermaid_lines = m.group(1).splitlines()
            self.assertEqual(mermaid_lines[0], "flowchart LR")
            self.assertLessEqual(len(mermaid_lines), 10)
            self.assertIn('n0["① 摸底建组', m.group(1))
            self.assertIn("-.->", m.group(1))

            # Grouped duplicate coverage_gaps listed once with both actors
            self.assertIn("Coverage Gaps", md_text)
            self.assertEqual(md_text.count("missing_reasoning_tokens"), 1)
            self.assertIn("`claude:k3`", md_text)
            self.assertIn("`claude:m4`", md_text)

            # P1-26: Review table reports BOTH factual precision (6/6) & acceptance (5/6)
            self.assertIn("事实属实 6/6 (100.0%)", md_text)
            self.assertIn("采纳修复 5/6 (83.3%)", md_text)

            # P2-22: All 4 takeaways preserved in Markdown (even though SVG caps to 3)
            self.assertIn("第四条完整结论", md_text)
            svg_text = Path(receipt["svg_path"]).read_text(encoding="utf-8")
            self.assertNotIn("第四条完整结论", svg_text)

            # Mirror dir + prompt export
            self.assertTrue((mirror_dir / f"{run['run_id']}.md").is_file())
            self.assertTrue((mirror_dir / f"{run['run_id']}.svg").is_file())
            if receipt["png_path"]:
                self.assertTrue((mirror_dir / f"{run['run_id']}.png").is_file())
            self.assertEqual(receipt["prompt_path"], str(prompt_path))
            prompt_text = prompt_path.read_text(encoding="utf-8")
            self.assertIn(run["title"], prompt_text)
            self.assertIn("58m10s", prompt_text)

    def test_env_report_mirror_dir_fallback(self) -> None:
        run = _make_compact_run()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            env_mirror = Path(tmp) / "env_mirror"
            with mock.patch.dict(
                os.environ,
                {"AIPANE_POSTMORTEM_REPORT_DIR": str(env_mirror)},
                clear=False,
            ):
                receipt = render.render_run(run, out_dir, rasterizer="none")
            self.assertTrue((env_mirror / f"{run['run_id']}.md").is_file())
            self.assertTrue((env_mirror / f"{run['run_id']}.svg").is_file())
            self.assertEqual(len(receipt["mirror_paths"]), 2)

    def test_cli_postmortem_render_exit_0_exit_3_and_exit_4(self) -> None:
        cli_path = SCRIPTS_DIR / "postmortem.py"
        if not cli_path.is_file():
            self.skipTest("postmortem.py not present")

        run = _make_compact_run()
        with tempfile.TemporaryDirectory() as tmp:
            run_file = Path(tmp) / "run.json"
            bad_file = Path(tmp) / "bad.json"
            out_dir = Path(tmp) / "out"
            bad_out_dir = Path(tmp) / "bad_out"
            run_file.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
            bad_file.write_text(
                json.dumps(dict(run, run_id="../AGENTS"), ensure_ascii=False),
                encoding="utf-8",
            )

            env = dict(os.environ)
            env.pop("AIPANE_POSTMORTEM_REPORT_DIR", None)

            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(cli_path),
                    "render",
                    "--run",
                    str(run_file),
                    "--out-dir",
                    str(out_dir),
                    "--rasterizer",
                    "none",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            payload = json.loads(proc_ok.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["png_status"], "skipped_no_rasterizer")
            self.assertTrue(payload["geometry"]["svg_valid_xml"])
            self.assertTrue(payload["geometry"]["no_css_vars"])

            # P0-02: Invalid run_id exits 3 and writes ZERO files/dirs
            proc_bad = subprocess.run(
                [
                    sys.executable,
                    str(cli_path),
                    "render",
                    "--run",
                    str(bad_file),
                    "--out-dir",
                    str(bad_out_dir),
                    "--rasterizer",
                    "none",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, schema.EXIT_INVALID, proc_bad.stderr)
            self.assertFalse(bad_out_dir.exists())

            # Missing rasterizer with --require-png exits 4
            proc_fail = subprocess.run(
                [
                    sys.executable,
                    str(cli_path),
                    "render",
                    "--run",
                    str(run_file),
                    "--out-dir",
                    str(out_dir),
                    "--rasterizer",
                    "none",
                    "--require-png",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc_fail.returncode, schema.EXIT_NO_RASTERIZER, proc_fail.stderr)


if __name__ == "__main__":
    unittest.main()
